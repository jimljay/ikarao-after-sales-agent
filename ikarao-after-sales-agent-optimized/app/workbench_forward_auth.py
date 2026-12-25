"""Internal forward_auth and service endpoints for the workbench agent.

This module intentionally has no Gmail/mailbox dependency so authentication
and gate checks work even when Gmail is not configured.
"""
from __future__ import annotations

import hmac
import os
from pathlib import Path
import sys
import time
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app.chat_auth import peer_trusted
from app.chat_config import parse_bool
from app.workbench_users import UserStore

router = APIRouter()
COOKIE_NAME = "ikarao_workbench"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _fail(status_code: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {"detail": detail, "code": code},
        status_code=status_code,
        headers={"X-Error-Code": code, "Cache-Control": "no-store"},
    )


def _csv_env(name: str) -> set[str]:
    return {part.strip() for part in (os.getenv(name) or "").split(",") if part.strip()}


def _users_db_path() -> Path:
    review_path = os.getenv("REVIEW_DB_PATH")
    if review_path:
        return Path(review_path).with_name("workbench-users.db")
    main = sys.modules.get("app.main")
    if main is not None:
        settings = getattr(main, "_settings", None)
        if settings is not None:
            operations_path = getattr(settings, "operations_db_path", None)
            if operations_path:
                return Path(operations_path).with_name("workbench-users.db")
    ops_path = os.getenv("OPERATIONS_DB_PATH")
    if ops_path:
        return Path(ops_path).with_name("workbench-users.db")
    return PROJECT_ROOT / ".data" / "workbench-users.db"


def users_path() -> str:
    return str(_users_db_path())


def users_store() -> UserStore:
    return UserStore(users_path(), initialize=False)


def _peer(request: Request) -> str:
    return ((request.scope.get("client") or ("", 0))[0]) or ""


def _require_proxy_secret(request: Request):
    secret = (os.getenv("WORKBENCH_FORWARD_AUTH_SECRET") or "").strip()
    if not secret:
        return _fail(503, "FORWARD_AUTH_NOT_CONFIGURED", "forward_auth 密钥未配置")
    supplied = request.headers.get("x-internal-proxy-secret") or ""
    if not supplied or not hmac.compare_digest(supplied, secret):
        return _fail(403, "PROXY_FORBIDDEN", "内部代理密钥校验失败")
    trusted = _csv_env("WORKBENCH_TRUSTED_PROXY_IPS")
    if not peer_trusted(_peer(request), trusted):
        return _fail(403, "PROXY_FORBIDDEN", "来源不在受信代理列表")
    return None


def _require_internal_auth(request: Request):
    secret = (os.getenv("CHAT_SERVICE_SECRET") or "").strip()
    if not secret:
        return _fail(503, "SERVICE_AUTH_NOT_CONFIGURED", "服务内部密钥未配置")
    supplied = request.headers.get("x-chat-service-secret") or ""
    if not supplied or not hmac.compare_digest(supplied, secret):
        return _fail(403, "PROXY_FORBIDDEN", "服务密钥校验失败")
    trusted = _csv_env("WORKBENCH_TRUSTED_INTERNAL_IPS")
    if not peer_trusted(_peer(request), trusted):
        return _fail(403, "PROXY_FORBIDDEN", "来源不在受信内部网络列表")
    return None


@router.api_route(
    "/internal/auth/workbench-forward",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def workbench_forward(request: Request):
    failure = _require_proxy_secret(request)
    if failure is not None:
        return failure
    raw_token = request.cookies.get(COOKIE_NAME, "")
    if not raw_token:
        return _fail(401, "SESSION_REQUIRED", "需要工作台登录会话")
    meta = users_store().session_with_meta(raw_token)
    if meta is None:
        return _fail(401, "SESSION_INVALID", "工作台会话无效")
    actor = meta["actor"]
    if actor.get("role") not in ("staff", "admin"):
        return _fail(403, "ACCOUNT_FORBIDDEN", "当前账号不允许访问")
    original_method = (request.headers.get("x-original-method") or request.method or "GET").upper()
    supplied_actor = request.headers.get("x-workbench-actor")
    if original_method not in ("GET", "HEAD"):
        if not supplied_actor:
            return _fail(403, "ACTOR_REQUIRED", "写操作缺少 X-Workbench-Actor")
        if supplied_actor != actor["id"]:
            return _fail(403, "ACTOR_MISMATCH", "登录账号已变化")
    elif supplied_actor is not None and supplied_actor != actor["id"]:
        return _fail(403, "ACTOR_MISMATCH", "登录账号已变化")
    headers = {
        "Cache-Control": "no-store",
        "X-Workbench-User-Id": actor["id"],
        "X-Workbench-Username": quote(str(actor.get("username") or ""), safe=""),
        "X-Workbench-Role": str(actor.get("role") or ""),
        "X-Workbench-Session-Id": meta["session_id"],
        "X-Workbench-Session-Issued-At": f"{float(meta['issued_at']):.6f}",
        "X-Workbench-Session-Expires": f"{float(meta['expires_at']):.6f}",
        "X-Workbench-Display-Name": quote(str(actor.get("name") or ""), safe=""),
    }
    status = 200
    body = {"ok": True, "user_id": actor["id"], "role": actor["role"]}
    return JSONResponse(body, status_code=status, headers=headers)


class RecheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    session_id: str


@router.post("/internal/auth/workbench-recheck", include_in_schema=False)
async def workbench_recheck(payload: RecheckIn, request: Request):
    failure = _require_internal_auth(request)
    if failure is not None:
        return failure
    meta = users_store().session_by_hash_with_meta(payload.session_id)
    if meta is None:
        return _fail(401, "SESSION_INVALID", "工作台会话无效或已过期")
    actor = meta["actor"]
    if actor["id"] != payload.user_id:
        return _fail(403, "ACTOR_MISMATCH", "会话主体不匹配")
    if actor.get("role") not in ("staff", "admin") or not actor.get("active"):
        return _fail(403, "ACCOUNT_FORBIDDEN", "账号不可用")
    return JSONResponse(
        {
            "valid": True,
            "user_id": actor["id"],
            "role": actor["role"],
            "expires_at": meta["expires_at"],
            "issued_at": meta["issued_at"],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/internal/auth/workbench-user/{user_id}", include_in_schema=False)
async def workbench_user(user_id: str, request: Request):
    failure = _require_internal_auth(request)
    if failure is not None:
        return failure
    user = users_store().get_active_user(user_id)
    if user is None:
        return _fail(404, "USER_NOT_FOUND", "用户不存在或已停用")
    if user.get("role") not in ("staff", "admin"):
        return _fail(403, "ACCOUNT_FORBIDDEN", "账号角色不允许")
    return JSONResponse(
        {
            "id": user["id"],
            "username": user["username"],
            "name": user["name"],
            "role": user["role"],
            "active": bool(user["active"]),
            "revision": user.get("revision", 0),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/internal/auth/chat-gate", include_in_schema=False)
async def chat_gate(request: Request):
    failure = _require_internal_auth(request)
    if failure is not None:
        return failure
    return JSONResponse(
        {"enabled": parse_bool(os.getenv("AGENT_ONLINE_CHAT_ENABLED", "false"))},
        headers={"Cache-Control": "no-store"},
    )
