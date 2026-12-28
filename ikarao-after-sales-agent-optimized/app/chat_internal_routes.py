"""Internal service-to-service routes for Online Chat."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.chat_auth import require_chat_service_secret
from app.chat_guardrails import ChatError

router = APIRouter(prefix="/internal/chat")


class RuntimeStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["online", "offline_message", "degraded", "disabled"]
    reason: str = Field(max_length=500)
    actor_id: str = Field(min_length=1, max_length=128)
    actor_session_id: str = Field(min_length=1, max_length=128)
    actor_session_issued_at: float
    actor_session_expires_at: float


class RevocationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str | None = Field(default=None, max_length=128)
    session_ids: list[str] | None = Field(default=None, max_length=200)
    revoked_at: float | None = None
    revoke_user: bool = False
    reason: str = Field(max_length=500)


class GateRefreshIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    probe_url: str | None = Field(default=None, max_length=512)


class InternalEmailChallengeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    visitor_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    email: str = Field(min_length=1, max_length=320)
    actor_id: str | None = Field(default=None, max_length=128)


def _service(request: Request):
    return request.app.state.chat_service


def _internal_auth(request: Request, service):
    require_chat_service_secret(request, service.config)
    service.limiter.consume("internal_service", 600, 60)


@router.get("/status")
async def status(request: Request):
    service = _service(request)
    _internal_auth(request, service)
    return service.status_payload()


@router.post("/gate-refresh")
async def gate_refresh(request: Request, payload: GateRefreshIn | None = None):
    service = _service(request)
    _internal_auth(request, service)
    probe_url = payload.probe_url if payload is not None else None
    return await service.refresh_gate_once(probe_url=probe_url)


@router.put("/state")
async def update_state(payload: RuntimeStateIn, request: Request):
    service = _service(request)
    _internal_auth(request, service)
    result = await service.update_runtime_state(
        mode=payload.mode,
        reason=payload.reason,
        actor_id=payload.actor_id,
        actor_session_id=payload.actor_session_id,
        actor_session_issued_at=payload.actor_session_issued_at,
        actor_session_expires_at=payload.actor_session_expires_at,
        request_id=getattr(request.state, "request_id", "") or "",
    )
    return {
        "enabled": bool(result.get("enabled")),
        "state": result.get("state"),
        "mode": result.get("state"),
        "reason": result.get("reason") or "",
        "deployment_enabled": bool(result.get("deployment_enabled")),
    }


@router.post("/revocations")
async def revocations(payload: RevocationIn, request: Request):
    service = _service(request)
    _internal_auth(request, service)
    if not payload.session_ids and not payload.user_id:
        raise ChatError(422, "VALIDATION_ERROR", "必须提供 session_ids 或 user_id")
    result = await service.apply_revocations(
        session_ids=payload.session_ids,
        user_id=payload.user_id,
        revoked_at=payload.revoked_at,
        reason=payload.reason,
        revoke_user=payload.revoke_user,
    )
    return {"closed": int(result.get("closed") or 0)}


@router.post("/identity/challenges")
async def create_identity_challenge(
    payload: InternalEmailChallengeIn, request: Request
):
    service = _service(request)
    _internal_auth(request, service)
    if not getattr(service.config, "identity_verification_enabled", False):
        raise ChatError(501, "IDENTITY_VERIFICATION_NOT_ENABLED", "身份验证尚未启用")
    result = await service.create_internal_email_challenge(
        visitor_id=payload.visitor_id,
        session_id=payload.session_id,
        email=payload.email,
        actor_id=payload.actor_id or "internal_service",
        request_id=getattr(request.state, "request_id", "") or "",
    )
    return {
        "challenge_id": result["challenge_id"],
        "visitor_id": result["visitor_id"],
        "session_id": result["session_id"],
        "email": result["email"],
        "purpose": result["purpose"],
        "expires_at": int(result["expires_at"]),
        "verification_token": result["verification_token"],
    }
