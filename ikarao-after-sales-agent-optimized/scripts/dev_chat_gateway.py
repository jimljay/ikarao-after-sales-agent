#!/usr/bin/env python3
"""Loopback development reverse proxy mimicking deploy/Caddyfile.

Listens on 127.0.0.1:8090 by default and forwards:
  /api/chat/visitor/*, /widget/* -> chat-api (127.0.0.1:8091)
  /api/chat/agent/* -> forward_auth on ikarao-agent, then chat-api
  /workbench, /review/* -> ikarao-agent (127.0.0.1:8082)

It strips credential/identity headers exactly like the Caddy draft and streams
SSE responses without buffering so local two-process development works without
Caddy. There is no secret-bypass mode; missing secrets are forwarded empty and
the upstream services fail closed.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import os
from pathlib import Path
import sys
import urllib.parse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8090
DEFAULT_AGENT = "http://127.0.0.1:8082"
DEFAULT_CHAT = "http://127.0.0.1:8091"
CHAT_COOKIE_NAMES = (
    "__Host-ikarao_chat_session",
    "ikarao_chat_session_dev",
)

KNOWLEDGE_IDENTITY_HEADERS = (
    "x-workbench-user-id",
    "x-workbench-username",
    "x-workbench-role",
    "x-workbench-session-id",
    "x-workbench-session-issued-at",
    "x-workbench-session-expires",
    "x-workbench-display-name",
)
GATEWAY_HEADERS = (
    "x-internal-proxy-secret",
    "x-chat-service-secret",
    "x-cron-secret",
    *KNOWLEDGE_IDENTITY_HEADERS,
)
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def _header_map(headers) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in headers:
        result[str(key).lower()] = str(value)
    return result


def filter_chat_cookies(cookie_header: str | None) -> str:
    """Keep only the isolated Online Chat cookie names; drop everything else."""
    if not cookie_header:
        return ""
    kept = []
    for part in str(cookie_header).split(";"):
        item = part.strip()
        if "=" not in item:
            continue
        name, value = item.split("=", 1)
        if name.strip() in CHAT_COOKIE_NAMES:
            kept.append(f"{name.strip()}={value.strip()}")
    return "; ".join(kept)


def sanitize_chat_headers(headers, *, path: str = "/api/chat/visitor/") -> dict[str, str]:
    """Visitor/widget edge rules: remove operator/gateway headers and secrets.

    Visitor API requests keep only the chat session cookie; widget/static
    requests carry no cookies at all. Client-supplied forwarding headers are
    always removed so the gateway can set trusted edge values itself.
    """
    out = {k: v for k, v in _header_map(headers).items() if k not in HOP_BY_HOP}
    for name in (
        "authorization",
        "x-cron-secret",
        "x-chat-service-secret",
        "x-internal-proxy-secret",
        "x-workbench-actor",
        "x-mailbox-id",
        "x-mailbox-revision",
        *KNOWLEDGE_IDENTITY_HEADERS,
    ):
        out.pop(name, None)
    out.pop("x-forwarded-for", None)
    out.pop("x-forwarded-proto", None)
    if str(path).startswith("/widget/"):
        out.pop("cookie", None)
    elif "cookie" in out:
        filtered = filter_chat_cookies(out.get("cookie"))
        if filtered:
            out["cookie"] = filtered
        else:
            out.pop("cookie", None)
    out.setdefault("host", "chat-api:8090")
    return out


def sanitize_workbench_entry_headers(headers) -> dict[str, str]:
    """Public workbench edge: strip cron + gateway headers, keep actor."""
    out = {k: v for k, v in _header_map(headers).items() if k not in HOP_BY_HOP}
    for name in GATEWAY_HEADERS:
        out.pop(name, None)
    out.pop("x-forwarded-for", None)
    out.pop("x-forwarded-proto", None)
    return out


def forward_auth_headers(entry_headers: dict[str, str], *, method: str) -> dict[str, str]:
    """Headers for the forward_auth subrequest (never carries XFF)."""
    out = {
        "host": entry_headers.get("host", "workbench.ikarao.com"),
        "cookie": entry_headers.get("cookie", ""),
        "x-original-method": str(method or "GET").upper(),
        "x-internal-proxy-secret": os.environ.get("WORKBENCH_FORWARD_AUTH_SECRET", ""),
    }
    actor = entry_headers.get("x-workbench-actor")
    if actor:
        out["x-workbench-actor"] = actor
    out.pop("x-forwarded-for", None)
    out.pop("x-forwarded-proto", None)
    return out


def sanitize_agent_chat_headers(
    entry_headers: dict[str, str],
    auth_headers: dict[str, str],
) -> dict[str, str]:
    """Proxy headers for /api/chat/agent/* after forward_auth succeeded."""
    out = {k: v for k, v in entry_headers.items() if k not in HOP_BY_HOP}
    for name in (
        "cookie",
        "authorization",
        "x-cron-secret",
        "x-chat-service-secret",
        "x-workbench-actor",
        "x-mailbox-id",
        "x-mailbox-revision",
        *KNOWLEDGE_IDENTITY_HEADERS,
    ):
        out.pop(name, None)
    out.pop("x-forwarded-for", None)
    out.pop("x-forwarded-proto", None)
    for name in KNOWLEDGE_IDENTITY_HEADERS:
        if name in auth_headers:
            out[name] = auth_headers[name]
    out["x-internal-proxy-secret"] = os.environ.get("CHAT_INTERNAL_PROXY_SECRET", "")
    out["host"] = "chat-api:8090"
    return out


def _parse_upstream(value: str) -> tuple[str, int, str]:
    parsed = urllib.parse.urlsplit(value if "://" in value else "http://" + value)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("upstream must be http:// or https://")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    prefix = parsed.path.rstrip("/")
    return host, port, prefix


def _parse_host(host_header: str) -> str:
    return (host_header or "").split(":", 1)[0].lower()


class DevChatGatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ikarao-dev-gateway/1"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        if os.environ.get("DEV_CHAT_GATEWAY_QUIET") != "1":
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def _send_buffered(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.send_response(status)
        filtered = []
        for key, value in headers:
            lower = key.lower()
            if lower in HOP_BY_HOP or lower in ("content-length", "server", "date"):
                continue
            if lower.startswith("x-workbench-"):
                continue
            filtered.append((key, value))
        filtered.append(("Content-Length", str(len(body))))
        filtered.append(("Connection", "close"))
        for key, value in filtered:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _stream_response(self, response: http.client.HTTPResponse) -> None:
        self.send_response(response.status, response.reason)
        content_type = response.getheader("Content-Type", "")
        is_sse = "text/event-stream" in content_type.lower()
        for key, value in response.getheaders():
            lower = key.lower()
            if lower in HOP_BY_HOP or lower in ("content-length", "server", "date"):
                continue
            if lower.startswith("x-workbench-"):
                continue
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            if self.command == "HEAD":
                return
            if is_sse:
                while True:
                    chunk = response.read1(4096) if hasattr(response, "read1") else response.readline()
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _request_upstream(
        self,
        upstream: tuple[str, int, str],
        path: str,
        headers: dict[str, str],
        body: bytes,
        *,
        stream: bool = False,
        method: str | None = None,
    ) -> None:
        host, port, prefix = upstream
        connection = http.client.HTTPConnection(host, port, timeout=30)
        try:
            connection.request(
                method or self.command,
                prefix + path,
                body=body if body else None,
                headers=headers,
            )
            response = connection.getresponse()
            if stream:
                self._stream_response(response)
            else:
                payload = response.read()
                self._send_buffered(response.status, response.getheaders(), payload)
        except (OSError, http.client.HTTPException) as exc:
            payload = ("gateway upstream error: %s" % type(exc).__name__).encode("utf-8")
            self._send_buffered(502, [("Content-Type", "text/plain; charset=utf-8")], payload)
        finally:
            try:
                connection.close()
            except Exception:
                pass

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            amount = int(length)
        except ValueError:
            return b""
        if amount <= 0:
            return b""
        return self.rfile.read(amount)

    def _forward_auth(
        self,
        entry_headers: dict[str, str],
        agent: tuple[str, int, str],
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        host, port, prefix = agent
        connection = http.client.HTTPConnection(host, port, timeout=20)
        try:
            connection.request(
                "GET",
                prefix + "/internal/auth/workbench-forward",
                headers=forward_auth_headers(entry_headers, method=self.command),
            )
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            connection.close()

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        host = _parse_host(self.headers.get("Host", ""))
        agent = _parse_upstream(self.server.agent_upstream)
        chat = _parse_upstream(self.server.chat_upstream)
        entry = _header_map(self.headers.items())
        client_ip = self.client_address[0] if self.client_address else "127.0.0.1"

        if host.startswith("chat."):
            self._handle_chat_edge(path, parsed.query, entry, chat, client_ip)
            return
        if host.startswith("workbench."):
            self._handle_workbench_edge(path, parsed.query, entry, agent, chat, client_ip)
            return
        # Local loopback convenience mode: route visitor/widget to chat and
        # workbench/agent paths to the agent while preserving the same stripping.
        if path.startswith("/api/chat/visitor/") or path.startswith("/widget/"):
            self._handle_chat_edge(path, parsed.query, entry, chat, client_ip)
            return
        if path.startswith("/internal/") or path in ("/healthz", "/ready"):
            self._send_buffered(404, [("Content-Type", "text/plain; charset=utf-8")], b"not found\n")
            return
        self._handle_workbench_edge(path, parsed.query, entry, agent, chat, client_ip)

    def _handle_chat_edge(
        self,
        path: str,
        query: str,
        entry: dict[str, str],
        chat: tuple[str, int, str],
        client_ip: str,
    ) -> None:
        if path.startswith("/api/chat/agent") or path.startswith("/api/chat/admin/") or \
                path.startswith("/internal/") or path.startswith("/review/") or path in ("/healthz", "/ready"):
            self._send_buffered(404, [("Content-Type", "text/plain; charset=utf-8")], b"not found\n")
            return
        if not (path.startswith("/api/chat/visitor/") or path.startswith("/widget/")):
            self._send_buffered(404, [("Content-Type", "text/plain; charset=utf-8")], b"not found\n")
            return
        headers = sanitize_chat_headers(self.headers.items(), path=path)
        headers["host"] = "chat-api:8090"
        headers["x-forwarded-for"] = client_ip
        headers["x-forwarded-proto"] = "http"
        body = self._read_body()
        full_path = path + ("?" + query if query else "")
        self._request_upstream(
            chat,
            full_path,
            headers,
            body,
            stream=path.endswith("/events") or "text/event-stream" in self.headers.get("Accept", ""),
        )

    def _handle_workbench_edge(
        self,
        path: str,
        query: str,
        entry: dict[str, str],
        agent: tuple[str, int, str],
        chat: tuple[str, int, str],
        client_ip: str,
    ) -> None:
        if path.startswith("/internal/") or path in ("/healthz", "/ready"):
            self._send_buffered(404, [("Content-Type", "text/plain; charset=utf-8")], b"not found\n")
            return
        sanitized = sanitize_workbench_entry_headers(self.headers.items())
        sanitized["host"] = entry.get("host", "workbench.ikarao.com")
        sanitized["x-forwarded-for"] = client_ip
        sanitized["x-forwarded-proto"] = "http"
        body = self._read_body()
        full_path = path + ("?" + query if query else "")

        if path.startswith("/api/chat/agent/"):
            try:
                status, auth_headers_list, auth_body = self._forward_auth(entry, agent)
            except (OSError, http.client.HTTPException) as exc:
                self._send_buffered(
                    502,
                    [("Content-Type", "text/plain; charset=utf-8")],
                    ("forward_auth error: %s" % type(exc).__name__).encode("utf-8"),
                )
                return
            if status < 200 or status >= 300:
                filtered = [
                    (k, v) for k, v in auth_headers_list
                    if k.lower() not in HOP_BY_HOP and k.lower() not in ("server", "date", "content-length")
                ]
                self._send_buffered(status, filtered, auth_body)
                return
            auth_headers = _header_map(auth_headers_list)
            out_headers = sanitize_agent_chat_headers(entry, auth_headers)
            out_headers["x-forwarded-for"] = client_ip
            out_headers["x-forwarded-proto"] = "http"
            self._request_upstream(
                chat,
                full_path,
                out_headers,
                body,
                stream=path.endswith("/events") or "text/event-stream" in self.headers.get("Accept", ""),
            )
            return
        # Existing /workbench and /review/* routes keep their normal headers.
        self._request_upstream(agent, full_path, sanitized, body)

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_OPTIONS(self):
        self._handle()


def build_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    agent_upstream: str = DEFAULT_AGENT,
    chat_upstream: str = DEFAULT_CHAT,
) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("dev gateway only binds to loopback addresses")
    server = ThreadingHTTPServer((host, port), DevChatGatewayHandler)
    server.agent_upstream = agent_upstream
    server.chat_upstream = chat_upstream
    return server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local Online Chat dev gateway")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--agent", default=os.environ.get("DEV_CHAT_GATEWAY_AGENT", DEFAULT_AGENT))
    parser.add_argument("--chat", default=os.environ.get("DEV_CHAT_GATEWAY_CHAT", DEFAULT_CHAT))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    server = build_server(args.host, args.port, agent_upstream=args.agent, chat_upstream=args.chat)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
