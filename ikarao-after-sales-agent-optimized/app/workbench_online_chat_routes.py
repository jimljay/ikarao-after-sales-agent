"""Workbench account-authenticated Online Chat status/control routes.

No Gmail/mailbox dependency: these remain available before Gmail is
configured and while the mailbox API is unavailable.
"""
from __future__ import annotations

import os
import time
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.chat_config import GATE_TTL_SEC, GateState, GateStateCache, parse_bool
from app.workbench_forward_auth import users_store

router = APIRouter()
COOKIE_NAME = "ikarao_workbench"

# One shared GateStateCache per Agent process (v4.2 §2).
gate_cache = GateStateCache()
_chat_status_cache: dict = {}
_last_probe_mono: float = 0.0


def agent_online_chat_enabled() -> bool:
    return parse_bool(os.getenv("AGENT_ONLINE_CHAT_ENABLED", "false"))


def _chat_api_config() -> tuple[str, str]:
    url = (os.getenv("CHAT_API_INTERNAL_URL") or "").strip().rstrip("/")
    secret = (os.getenv("CHAT_SERVICE_SECRET") or "").strip()
    return url, secret


async def probe_chat_status(url: str, secret: str) -> dict | None:
    """Fetch /internal/chat/status from chat-api; injectable in tests."""
    if not url or not secret:
        return None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(1.5, connect=0.5), trust_env=False
        ) as client:
            response = await client.get(
                url + "/internal/chat/status",
                headers={"X-Chat-Service-Secret": secret},
            )
    except (httpx.HTTPError, OSError, TimeoutError):
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def reset_gate_cache() -> None:
    """Testing helper resetting process-local gate/status cache."""
    global _last_probe_mono
    gate_cache.reset()
    _chat_status_cache.clear()
    _last_probe_mono = 0.0


def _attachment_summary_fields(source: dict | None = None) -> dict:
    data = source if isinstance(source, dict) else {}
    nested = data.get("attachment_limits")
    nested = nested if isinstance(nested, dict) else {}
    return {
        "attachments_enabled": data.get("attachments_enabled") is True,
        "max_image_bytes": int(
            data.get("max_image_bytes", nested.get("max_image_bytes", 10485760))
            or 10485760
        ),
        "max_video_bytes": int(
            data.get("max_video_bytes", nested.get("max_video_bytes", 104857600))
            or 104857600
        ),
        "max_attachments_per_message": int(
            data.get(
                "max_attachments_per_message",
                nested.get("max_attachments_per_message", 5),
            )
            or 5
        ),
        "allowed_mime_types": list(
            data.get("allowed_mime_types")
            or nested.get("allowed_mime_types")
            or [
                "image/jpeg",
                "image/png",
                "image/webp",
                "image/gif",
                "video/mp4",
                "video/quicktime",
                "video/webm",
            ]
        ),
    }


async def online_chat_summary(*, force: bool = False) -> dict:
    global _last_probe_mono
    local_enabled = agent_online_chat_enabled()
    if not local_enabled:
        # Hard deployment off: fail closed with zero external requests.
        gate_cache.reset()
        _chat_status_cache.clear()
        _last_probe_mono = 0.0
        return {
            "enabled": False,
            "state": "disabled",
            "reason": "deployment_disabled",
            "deployment_enabled": False,
            **_attachment_summary_fields(),
        }
    now = time.monotonic()
    should_probe = (
        force
        or not gate_cache.confirmed_once
        or (now - _last_probe_mono) >= 30.0
    )
    if should_probe:
        url, secret = _chat_api_config()
        data = await probe_chat_status(url, secret)
        _last_probe_mono = time.monotonic()
        if data is not None:
            observed = data.get("deploy_enabled")
            if type(observed) is bool:
                gate_cache.on_gate_response(observed, time.monotonic())
                _chat_status_cache.clear()
                _chat_status_cache.update(data)
            else:
                gate_cache.on_gate_failure(time.monotonic())
        else:
            gate_cache.on_gate_failure(time.monotonic())
    gate = gate_cache.resolve_gate(True, time.monotonic())
    if gate == GateState.DISABLED:
        return {
            "enabled": False,
            "state": "disabled",
            "reason": "gate_disabled",
            "deployment_enabled": False,
            **_attachment_summary_fields(),
        }
    if gate == GateState.DEGRADED:
        return {
            "enabled": False,
            "state": "degraded",
            "reason": "gate_timeout",
            "deployment_enabled": True,
            **_attachment_summary_fields(_chat_status_cache),
        }
    state = _chat_status_cache.get("state") or "disabled"
    reason = _chat_status_cache.get("reason") or ""
    if state not in ("online", "offline_message", "degraded", "disabled"):
        state = "disabled"
    return {
        "enabled": state in ("online", "offline_message"),
        "state": state,
        "reason": reason,
        "deployment_enabled": True,
        **_attachment_summary_fields(_chat_status_cache),
    }


def _error(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {"detail": detail, "code": code},
        status_code=status_code,
        headers={"X-Error-Code": code, "Cache-Control": "no-store"},
    )


def _same_origin(request: Request, *, required: bool) -> JSONResponse | None:
    origin = request.headers.get("origin")
    if not origin:
        if required:
            return _error(403, "ORIGIN_REQUIRED", "缺少 Origin")
        return None
    expected = set()
    try:
        expected.add(str(request.base_url).rstrip("/"))
    except Exception:
        pass
    public_origin = (os.getenv("WORKBENCH_PUBLIC_ORIGIN") or "").strip().rstrip("/")
    if public_origin:
        expected.add(public_origin)
    if origin.rstrip("/") not in expected:
        return _error(403, "ORIGIN_FORBIDDEN", "请从当前工作台提交操作。")
    return None


def _authenticate(request: Request):
    raw = request.cookies.get(COOKIE_NAME, "")
    if not raw:
        return None, _error(401, "SESSION_REQUIRED", "请先登录工作台账号。")
    meta = users_store().session_with_meta(raw)
    if meta is None:
        return None, _error(401, "SESSION_INVALID", "工作台登录已失效，请重新登录。")
    actor = meta["actor"]
    if actor.get("role") not in ("staff", "admin") or not actor.get("active"):
        return None, _error(403, "ACCOUNT_FORBIDDEN", "当前账号不允许访问在线聊天。")
    return meta, None


@router.get("/review/online-chat/colleagues", include_in_schema=False)
async def colleagues(request: Request):
    meta, failure = _authenticate(request)
    if failure is not None:
        return failure
    origin_failure = _same_origin(request, required=False)
    if origin_failure is not None:
        return origin_failure
    rows = users_store().list_active_colleagues()
    return JSONResponse(
        {
            "colleagues": [
                {"id": row["id"], "name": row["name"], "role": row["role"]}
                for row in rows
                if row.get("active") and row.get("role") in ("staff", "admin")
            ]
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/review/online-chat/status", include_in_schema=False)
async def online_chat_status(request: Request):
    meta, failure = _authenticate(request)
    if failure is not None:
        return failure
    origin_failure = _same_origin(request, required=False)
    if origin_failure is not None:
        return origin_failure
    summary = await online_chat_summary()
    return JSONResponse(summary, headers={"Cache-Control": "no-store"})


class OnlineChatStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["online", "offline_message", "degraded", "disabled"]
    reason: str = Field(default="", max_length=500)


@router.put("/review/online-chat/state", include_in_schema=False)
async def update_online_chat_state(payload: OnlineChatStateIn, request: Request):
    meta, failure = _authenticate(request)
    if failure is not None:
        return failure
    actor = meta["actor"]
    if actor.get("role") != "admin":
        return _error(403, "ADMIN_REQUIRED", "此操作仅管理员可用。")
    origin_failure = _same_origin(request, required=True)
    if origin_failure is not None:
        return origin_failure
    supplied_actor = request.headers.get("x-workbench-actor")
    if not supplied_actor or supplied_actor != actor["id"]:
        return _error(403, "ACTOR_MISMATCH", "登录账号已变化。")
    if not agent_online_chat_enabled():
        return _error(403, "DEPLOYMENT_DISABLED", "在线聊天部署硬开关未开启。")
    url, secret = _chat_api_config()
    if not url or not secret:
        return _error(503, "CHAT_API_UNAVAILABLE", "在线聊天服务尚未配置。")
    body = {
        "mode": payload.mode,
        "reason": payload.reason,
        "actor_id": actor["id"],
        "actor_session_id": meta["session_id"],
        "actor_session_issued_at": meta["issued_at"],
        "actor_session_expires_at": meta["expires_at"],
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(3.0, connect=1.0), trust_env=False
        ) as client:
            response = await client.put(
                url + "/internal/chat/state",
                headers={"X-Chat-Service-Secret": secret},
                json=body,
            )
    except (httpx.HTTPError, OSError, TimeoutError):
        return _error(503, "CHAT_API_UNAVAILABLE", "在线聊天服务不可达。")
    try:
        data = response.json()
    except Exception:
        data = {"detail": "在线聊天服务响应异常", "code": "CHAT_API_UNAVAILABLE"}
    if response.status_code != 200:
        return JSONResponse(
            data if isinstance(data, dict) else {"detail": "在线聊天状态更新失败"},
            status_code=response.status_code,
            headers={
                "X-Error-Code": str(
                    data.get("code") if isinstance(data, dict) else "CHAT_API_ERROR"
                ),
                "Cache-Control": "no-store",
            },
        )
    # Refresh cached summary after control operation, but never block on failure.
    try:
        await online_chat_summary(force=True)
    except Exception:
        pass
    return JSONResponse(data, headers={"Cache-Control": "no-store"})
