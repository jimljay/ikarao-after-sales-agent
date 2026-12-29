"""Cheap configuration status and explicit, bounded external connection checks."""
from __future__ import annotations

import asyncio
import re
import ssl
import time
from collections.abc import Mapping
from typing import Any

from app.config import Settings
from app.llm_providers import build_llm_provider
from app.mcp_client import RemoteMCPClient
from app.lingxing_client import LingxingClient


def valid_secret(value: str) -> bool:
    return len(value) >= 24 and not value.lower().startswith(("change_me", "your_", "replace_"))


def safe_error(exc: Exception) -> dict[str, str]:
    """Never return provider bodies, bearer tokens, URLs or customer content."""
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return {"code": "timeout", "message": "连接超时，请检查网络或稍后重试。"}
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError)):
        return {"code": "GMAIL_CONNECTION_RESET", "message": "与邮箱服务的连接意外中断，请稍后重试。"}
    known = {"mailbox_mismatch": "授权邮箱与 SUPPORT_EMAIL 不一致，请重新授权。",
             "model_generation_failed": "模型未能生成有效回复，请检查模型连接后重试。",
             "conversation_changed": "生成期间邮件线程有新回复，已停止创建旧草稿，请重试以使用最新对话。",
             "missing_rfc_message_id": "邮件缺少 Message-ID，无法可靠去重，请人工检查该邮件。",
             "worker_lease_lost": "任务处理权已转移，已停止本次处理，稍后会恢复。"}
    text = str(exc)
    if text in known:
        return {"code": text, "message": known[text]}
    match = re.match(r"HTTP (401|403|429|5\d\d)\b", text)
    if match:
        return {"code": "upstream_http_" + match.group(1),
                "message": "上游服务拒绝或暂时无法处理请求，请检查凭证、权限、额度后重试。"}
    return {"code": type(exc).__name__, "message": "操作失败，请检查凭证、权限、服务地址及网络后重试。"}


def _sanitize_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", raw.strip().upper()).strip("_")[:64]


def error_code_for_response(status_code: int, detail: object = None, headers: object = None) -> str:
    """Derive a bounded header token without exposing free-form error messages."""
    fields = {}
    if isinstance(headers, Mapping):
        fields = {k.lower(): v for k, v in headers.items() if isinstance(k, str)}
    explicit = fields.get("x-error-code")
    if isinstance(explicit, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", explicit):
        return explicit
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        code = _sanitize_code(detail["code"])
        if code:
            return code
    for name, prefix in (("x-send-state", "SEND_"), ("x-mailbox-state", "MAILBOX_")):
        state = fields.get(name)
        if isinstance(state, str):
            code = _sanitize_code(state)
            if code:
                return (prefix + code)[:64]
    defaults = {401: "AUTH_REQUIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                409: "CONFLICT", 422: "VALIDATION_ERROR", 429: "RATE_LIMITED"}
    if status_code in (502, 503, 504):
        return f"UPSTREAM_{status_code}"
    return defaults.get(status_code, f"HTTP_{status_code}" if status_code >= 400 else "OK")


def configuration_status(s: Settings) -> dict[str, dict[str, Any]]:
    def entry(required: dict, hint: str) -> dict:
        missing = [key for key, value in required.items() if not value]
        return {"status": "not_configured" if missing else "configured_unchecked",
                "missing": missing, "hint": hint}
    lingxing = ({"LINGXING_MCP_URL": s.lingxing_mcp_url, "LINGXING_MCP_KEY": s.lingxing_mcp_key}
                if s.lingxing_mcp_url or not (s.lingxing_app_id or s.lingxing_app_secret)
                else {"LINGXING_APP_ID": s.lingxing_app_id, "LINGXING_APP_SECRET": s.lingxing_app_secret})
    return {
        "llm": entry({"LLM_API_KEY": s.llm_api_key}, "在 .env 填写模型密钥；可先使用 mock 模式体验流程。"),
        "lingxing": entry(lingxing, "填写领星 MCP 地址和密钥，或 OpenAPI AppID/Secret。"),
        "gmail": entry({"GMAIL_CLIENT_ID": s.gmail_client_id, "GMAIL_CLIENT_SECRET": s.gmail_client_secret,
                        "GMAIL_REFRESH_TOKEN": s.gmail_refresh_token}, "运行 Gmail 授权脚本，使用 SUPPORT_EMAIL 对应邮箱授权。"),
        "access": entry({"CRON_SHARED_SECRET (至少24字符)": valid_secret(s.cron_shared_secret)},
                        "运行 python scripts/init_local.py 生成本地访问密钥；私有接口填 x-cron-secret。"),
        "pubsub": entry({"PUBSUB_AUDIENCE": s.pubsub_audience, "PUBSUB_SERVICE_ACCOUNT": s.pubsub_service_account,
                         "PUBSUB_SUBSCRIPTION": s.pubsub_subscription}, "仅自动推送需要配置；未配置时通知入口关闭。"),
    }


async def check_connection(s: Settings, target: str, gmail_call) -> dict:
    status = configuration_status(s)[target]
    if status["missing"]:
        return status
    started = time.monotonic()
    try:
        if target == "llm":
            reply = await asyncio.wait_for(build_llm_provider(s).ping(), timeout=35)
            if not reply:
                raise RuntimeError("Empty model response")
        elif target == "lingxing":
            if s.lingxing_mode == "mcp":
                from app import erp_order_queue
                if erp_order_queue.enabled(s):
                    return {**status,"hint":"领星后台订单队列统一限速；此处不另发探测请求。"}
                client = RemoteMCPClient(url=s.lingxing_mcp_url, api_key=s.lingxing_mcp_key,
                                         auth_header=s.lingxing_mcp_auth_header, timeout=12)
                await asyncio.wait_for(client.list_tools(force_refresh=True), timeout=35)
            else:
                client = LingxingClient(app_id=s.lingxing_app_id, app_secret=s.lingxing_app_secret,
                                        base_url=s.lingxing_base_url)
                await asyncio.wait_for(client._get_access_token(), timeout=35)
        else:
            profile = await gmail_call("get_profile")
            if str(profile.get("emailAddress", "")).lower() != s.support_email:
                return {"status": "connection_failed", "code": "mailbox_mismatch",
                        "message": "授权邮箱与 SUPPORT_EMAIL 不一致，请重新授权。"}
        return {"status": "connected", "latency_ms": round((time.monotonic() - started) * 1000)}
    except Exception as exc:
        return {"status": "connection_failed", **safe_error(exc)}
