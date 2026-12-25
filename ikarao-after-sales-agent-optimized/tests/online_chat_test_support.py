"""Shared helpers for Online Chat unittest/pytest suites."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.chat_api import create_app
from app.chat_guardrails import token_hash

ORIGIN = "http://testserver"


def base_env(db_path, **overrides):
    env = {
        "CHAT_API_ONLINE_CHAT_ENABLED": "true",
        "ONLINE_CHAT_MODE": "online",
        "ONLINE_CHAT_DB_PATH": str(db_path),
        "CHAT_SUPPORT_EMAIL": "support@ikarao.com",
        "CHAT_PUBLIC_BASE_URL": "https://chat.ikarao.com",
        "CHAT_ALLOWED_ORIGINS": "http://testserver,https://ikarao.com,https://www.ikarao.com",
        "CHAT_COOKIE_NAME": "__Host-ikarao_chat_session",
        "CHAT_COOKIE_SECURE": "false",
        "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "true",
        "CHAT_REQUIRE_HTTPS": "false",
        "CHAT_TRUSTED_PROXY_IPS": "testclient,127.0.0.1",
        "CHAT_TRUSTED_INTERNAL_IPS": "testclient,127.0.0.1",
        "CHAT_INTERNAL_PROXY_SECRET": "internal-proxy-secret",
        "CHAT_SERVICE_SECRET": "service-secret",
        "CHAT_AGENT_INTERNAL_URL": "http://127.0.0.1:1",
        "WORKBENCH_PUBLIC_ORIGIN": ORIGIN,
        "CHAT_SSE_HEARTBEAT_SECONDS": "15",
        "CHAT_SSE_SEND_TIMEOUT_SEC": "1",
        "CHAT_SSE_QUEUE_SIZE": "8",
        "CHAT_VISITOR_RECHECK_INTERVAL_SEC": "30",
        "CHAT_AUTH_RECHECK_INTERVAL_SEC": "30",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return env


@contextmanager
def chat_client(env, *, seed_gate=True):
    app = create_app(env=env)
    with TestClient(app) as client:
        service = app.state.chat_service
        if seed_gate:
            service.gate_cache.on_gate_response(True, time.monotonic())
        yield app, client, service


def dev_cookie_name():
    return "ikarao_chat_session_dev"


def visitor_headers(csrf):
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def control_state_session_kwargs(*, now=None):
    ts = time.time() if now is None else float(now)
    return {
        "actor_session_id": "c" * 64,
        "actor_session_issued_at": ts - 10.0,
        "actor_session_expires_at": ts + 3600.0,
    }


def control_state_payload(mode, reason="", actor_id=None, *, now=None, **extra):
    payload = {
        "mode": mode,
        "reason": reason,
        "actor_id": actor_id or ("a" * 32),
    }
    payload.update(control_state_session_kwargs(now=now))
    payload.update(extra)
    return payload


def create_visitor(client, *, origin=ORIGIN):
    response = client.post(
        "/api/chat/visitor/session", headers={"Origin": origin} if origin else {}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    return data


def create_conversation(client, csrf, *, request_id="req-1", origin=ORIGIN):
    response = client.post(
        "/api/chat/visitor/conversations",
        headers=visitor_headers(csrf) if origin == ORIGIN else {"Origin": origin, "X-CSRF-Token": csrf},
        json={"client_request_id": request_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def agent_headers(
    *,
    user_id=None,
    session_id=None,
    username="alice",
    display_name="Alice",
    role="staff",
    issued_at=None,
    expires_at=None,
    proxy_secret="internal-proxy-secret",
    origin=ORIGIN,
    include_origin=True,
):
    now = int(time.time())
    uid = user_id or ("a" * 32)
    sid = session_id or ("b" * 64)
    headers = {
        "X-Internal-Proxy-Secret": proxy_secret,
        "X-Workbench-User-Id": uid,
        "X-Workbench-Username": username,
        "X-Workbench-Role": role,
        "X-Workbench-Session-Id": sid,
        "X-Workbench-Session-Issued-At": str(now - 100 if issued_at is None else issued_at),
        "X-Workbench-Session-Expires": str(now + 3600 if expires_at is None else expires_at),
        "X-Workbench-Display-Name": display_name,
    }
    if include_origin and origin:
        headers["Origin"] = origin
    return headers


def visitor_session_fixture(client, service, *, request_id="req-1"):
    data = create_visitor(client)
    conv = create_conversation(client, data["csrf_token"], request_id=request_id)
    return data, conv


async def asgi_collect(
    app,
    method,
    path,
    *,
    headers=None,
    body=b"",
    query_string=b"",
    disconnect_event=None,
    receive=None,
    on_message=None,
    timeout=5.0,
):
    """Direct ASGI invocation collecting all response messages (for SSE frames).

    By default the request body is delivered once and then ``receive`` waits
    until the stream finishes (no artificial 3600s sleep). Pass
    ``disconnect_event`` (an ``asyncio.Event``) to make the next ``receive``
    return a real ``http.disconnect`` immediately when the event is set, or
    pass a custom ``receive`` callable for fully scripted ASGI input.
    ``on_message`` is invoked synchronously after every sent ASGI message and
    is useful for triggering a disconnect after a specific frame.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query_string,
        "root_path": "",
        "headers": [
            (k.lower().encode("latin1"), str(v).encode("latin1"))
            for k, v in (headers or {}).items()
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "state": {},
    }
    messages = []
    request_pending = [{"type": "http.request", "body": body, "more_body": False}]

    async def default_receive():
        if request_pending:
            return request_pending.pop()
        if disconnect_event is not None:
            await disconnect_event.wait()
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    receive_fn = receive or default_receive

    async def send(message):
        messages.append(message)
        if on_message is not None:
            outcome = on_message(message)
            if hasattr(outcome, "__await__"):
                await outcome

    await asyncio.wait_for(app(scope, receive_fn, send), timeout=timeout)
    return messages


def split_sse_frames(messages):
    starts = [m for m in messages if m["type"] == "http.response.start"]
    bodies = [m for m in messages if m["type"] == "http.response.body"]
    return starts, bodies


def parse_sse_text(text):
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = {"event": None, "id": None, "data": None, "raw": block}
        for line in block.splitlines():
            if line.startswith("event: "):
                event["event"] = line[7:]
            elif line.startswith("id: "):
                event["id"] = line[4:]
            elif line.startswith("data: "):
                try:
                    event["data"] = json.loads(line[6:])
                except Exception:
                    event["data"] = line[6:]
        events.append(event)
    return events
