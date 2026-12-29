from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.llm_providers import ToolSpec

MCP_PROTOCOL_VERSION = "2025-03-26"

MUTATING_TOOL_PREFIXES = (
    "create_",
    "update_",
    "delete_",
    "remove_",
    "modify_",
    "cancel_",
    "refund_",
    "submit_",
    "send_",
    "write_",
    "set_",
    "edit_",
    "approve_",
    "reject_",
    "add_",
    "post_",
    "put_",
    "patch_",
)

MUTATING_TOOL_TOKENS = (
    "_create",
    "_update",
    "_delete",
    "_remove",
    "_modify",
    "_cancel",
    "_refund",
    "_submit",
    "_write",
    "delete",
    "remove",
)


def is_readonly_tool_name(tool_name: str) -> bool:
    """Heuristic guard blocking obvious write/mutating MCP tools in Phase 1."""
    lower = (tool_name or "").strip().lower()
    if not lower:
        return False
    if lower.startswith(MUTATING_TOOL_PREFIXES):
        return False
    if any(tok in lower for tok in MUTATING_TOOL_TOKENS):
        return False
    return True


def parse_sse_jsonrpc_messages(raw_body: str) -> List[Dict[str, Any]]:
    """Parse one or more JSON-RPC payloads from a text/event-stream (SSE) response body."""
    messages: List[Dict[str, Any]] = []
    data_lines: List[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        payload = "\n".join(data_lines).strip()
        data_lines.clear()
        if not payload or payload == "[DONE]":
            return
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                messages.append(parsed)
        except json.JSONDecodeError:
            pass

    for raw_line in (raw_body or "").splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            _flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    _flush()
    return messages


def _normalize_tool_schema(input_schema: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Ensure MCP tool JSON Schema is clean and compatible with both DeepSeek/OpenAI and Gemini."""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}}
    schema: Dict[str, Any] = {
        "type": input_schema.get("type") or "object",
        "properties": input_schema.get("properties") if isinstance(input_schema.get("properties"), dict) else {},
    }
    if isinstance(input_schema.get("required"), list) and input_schema["required"]:
        schema["required"] = list(input_schema["required"])
    return schema


def _extract_mcp_call_result(result_obj: Any, max_chars: int = 12000) -> Dict[str, Any]:
    """Convert standard MCP tools/call result into concise structured JSON for the LLM."""
    if not isinstance(result_obj, dict):
        return {"status": "ok", "data": str(result_obj)[:max_chars]}

    is_error = bool(result_obj.get("isError"))
    content = result_obj.get("content")
    if isinstance(content, list):
        text_chunks: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text_chunks.append(str(item.get("text") or ""))
            elif isinstance(item, dict):
                text_chunks.append(json.dumps(item, ensure_ascii=False))
        combined = "\n".join(c for c in text_chunks if c).strip()
        if combined:
            try:
                parsed = json.loads(combined)
                return {
                    "status": "error" if is_error else "ok",
                    "data": parsed,
                }
            except json.JSONDecodeError:
                return {
                    "status": "error" if is_error else "ok",
                    "text": combined[:max_chars],
                }

    structured = result_obj.get("structuredContent")
    if structured is not None:
        return {"status": "error" if is_error else "ok", "data": structured}

    raw = json.dumps(result_obj, ensure_ascii=False)
    return {"status": "error" if is_error else "ok", "text": raw[:max_chars]}


class RemoteMCPClient:
    """
    Lightweight Streamable HTTP MCP Client (MCP Spec 2025-03-26).
    Connects directly to Lingxing's official remote MCP Server using X-Mcp-Key
    (or any custom header) with zero mandatory third-party dependencies.
    """

    def __init__(
        self,
        url: str,
        api_key: str = "",
        auth_header: str = "X-Mcp-Key",
        readonly_guard: bool = True,
        tool_allowlist: Optional[Sequence[str]] = None,
        timeout: float = 30.0,
        tools_cache_ttl: int = 300,
        allow_sync_fallback: bool = True,
    ) -> None:
        self.url = (url or "").strip()
        self.api_key = (api_key or "").strip()
        self.auth_header = (auth_header or "X-Mcp-Key").strip()
        self.readonly_guard = readonly_guard
        self.tool_allowlist = {t.strip() for t in (tool_allowlist or []) if t.strip()}
        self.timeout = timeout
        self.tools_cache_ttl = tools_cache_ttl
        self.allow_sync_fallback = allow_sync_fallback

        self._session_id: Optional[str] = None
        self._initialized: bool = False
        self._req_id: int = 0
        self._cached_tools: List[ToolSpec] = []
        self._cached_at: float = 0.0

    def is_configured(self) -> bool:
        return bool(self.url)

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self.api_key:
            headers[self.auth_header] = self.api_key
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post_raw(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, str], str]:
        if not self.url:
            raise RuntimeError("LINGXING_MCP_URL is not configured.")

        headers = self._headers()
        try:
            import httpx  # type: ignore

            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.url, headers=headers, json=payload)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status_code, resp_headers, resp.text
        except ImportError:
            if not self.allow_sync_fallback:
                raise
            def _sync_urllib() -> Tuple[int, Dict[str, str], str]:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        return resp.status, resp_headers, resp.read().decode("utf-8", errors="ignore")
                except urllib.error.HTTPError as err:
                    resp_headers = {k.lower(): v for k, v in (err.headers.items() if err.headers else [])}
                    detail = err.read().decode("utf-8", errors="ignore")
                    return err.code, resp_headers, detail

            return await asyncio.to_thread(_sync_urllib)

    async def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None, is_notification: bool = False) -> Any:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        req_id: Optional[int] = None
        if not is_notification:
            req_id = self._next_id()
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params

        status, resp_headers, body = await self._post_raw(payload)
        if "mcp-session-id" in resp_headers and resp_headers["mcp-session-id"]:
            self._session_id = resp_headers["mcp-session-id"]

        if status >= 400:
            raise RuntimeError(f"MCP HTTP {status} on {method}: {body[:400]}")

        if is_notification or status == 202 or not body.strip():
            return None

        content_type = resp_headers.get("content-type", "").lower()
        if "text/event-stream" in content_type or body.lstrip().startswith("event:") or body.lstrip().startswith("data:"):
            messages = parse_sse_jsonrpc_messages(body)
            target = None
            for msg in messages:
                if req_id is not None and msg.get("id") == req_id:
                    target = msg
                    break
            if target is None and messages:
                target = messages[-1]
            if target is None:
                raise RuntimeError(f"Empty SSE response from MCP server on {method}")
            rpc_resp = target
        else:
            rpc_resp = json.loads(body)

        if "error" in rpc_resp and rpc_resp["error"]:
            raise RuntimeError(f"MCP JSON-RPC error on {method}: {rpc_resp['error']}")

        return rpc_resp.get("result")

    async def initialize(self, force: bool = False) -> Dict[str, Any]:
        if self._initialized and not force:
            return {"status": "already_initialized", "session_id": self._session_id}

        result = await self._rpc(
            "initialize",
            params={
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ikarao-after-sales-agent", "version": "1.0.0"},
            },
        )
        # Best-effort initialized notification
        try:
            await self._rpc("notifications/initialized", params={}, is_notification=True)
        except Exception:
            pass
        self._initialized = True
        return result if isinstance(result, dict) else {"result": result}

    def _is_tool_allowed(self, tool_name: str) -> bool:
        if self.tool_allowlist and tool_name not in self.tool_allowlist:
            return False
        if self.readonly_guard and not is_readonly_tool_name(tool_name):
            return False
        return True

    async def list_tools(self, force_refresh: bool = False) -> List[ToolSpec]:
        now = time.time()
        if not force_refresh and self._cached_tools and (now - self._cached_at < self.tools_cache_ttl):
            return list(self._cached_tools)

        await self.initialize()
        result = await self._rpc("tools/list", params={})
        raw_tools = (result or {}).get("tools") or []

        specs: List[ToolSpec] = []
        for t in raw_tools:
            if not isinstance(t, dict):
                continue
            name = str(t.get("name") or "").strip()
            if not name or not self._is_tool_allowed(name):
                continue
            specs.append(
                ToolSpec(
                    name=name,
                    description=str(t.get("description") or f"Lingxing MCP tool: {name}"),
                    parameters=_normalize_tool_schema(t.get("inputSchema")),
                )
            )

        self._cached_tools = specs
        self._cached_at = now
        return list(specs)

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self._is_tool_allowed(name):
            return {
                "status": "blocked",
                "message": f"Tool '{name}' is blocked by readonly_guard or tool_allowlist.",
            }

        try:
            await self.initialize()
            result = await self._rpc(
                "tools/call",
                params={"name": name, "arguments": arguments or {}},
            )
            return _extract_mcp_call_result(result)
        except Exception as exc:
            # Session might have expired; retry once with fresh initialize
            if self._session_id:
                self._session_id = None
                self._initialized = False
                try:
                    await self.initialize(force=True)
                    result = await self._rpc(
                        "tools/call",
                        params={"name": name, "arguments": arguments or {}},
                    )
                    return _extract_mcp_call_result(result)
                except Exception as retry_exc:
                    return {"status": "mcp_error", "message": str(retry_exc)}
            return {"status": "mcp_error", "message": str(exc)}
