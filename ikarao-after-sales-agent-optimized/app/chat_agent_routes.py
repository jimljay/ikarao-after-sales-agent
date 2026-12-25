"""Agent HTTP and SSE routes for the standalone Online Chat API."""
from __future__ import annotations

import time
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.chat_auth import authenticate_agent_request, ensure_agent_origin
from app.chat_guardrails import (
    MAX_PERSISTED_INT,
    ChatError,
    ms,
    validate_bounded_int,
)
from app.chat_hub import Sub, compute_agent_auth_deadline
from app.chat_service import SSEResponse

router = APIRouter(prefix="/api/chat/agent")


class AgentMessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_msg_id: str
    body: str = ""
    visibility: Literal["public", "internal"]
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)
    attachment_ids: list[str] = Field(default_factory=list)


class AgentAttachmentPresignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str
    mime_type: str
    size_bytes: int
    visibility: Literal["public", "internal"] = "public"
    sha256: str | None = None


class AgentReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    last_read_seq: int = Field(ge=0, le=MAX_PERSISTED_INT)


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)


class TransferIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_agent_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)
    reason: str = Field(default="", max_length=500)


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)


class StatusChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["closed", "open"]
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)


class ReopenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=MAX_PERSISTED_INT)


def _service(request: Request):
    return request.app.state.chat_service


def _guard(
    request: Request,
    service,
    *,
    write: bool = False,
    expected_actor: str | None = None,
    rate_key: str | None = None,
    rate_limit: int = 300,
):
    meta = authenticate_agent_request(request, service.config)
    actor = meta["actor"]
    if float(meta["expires_at"]) <= time.time():
        raise ChatError(401, "SESSION_INVALID", "工作台会话已过期")
    if service.revocation_registry.is_session_revoked(
        actor["id"], meta["session_id"], float(meta["issued_at"])
    ):
        raise ChatError(401, "SESSION_INVALID", "工作台会话已吊销")
    if write:
        ensure_agent_origin(request, service.config, required=True)
    else:
        ensure_agent_origin(request, service.config, required=False)
    if expected_actor is not None and expected_actor != actor["id"]:
        raise ChatError(403, "ACTOR_MISMATCH", "登录账号已变化")
    if rate_key:
        service.limiter.consume(f"{rate_key}:{actor['id']}", rate_limit, 60)
    request.state.actor = actor
    request.state.agent_meta = meta
    return meta


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "") or ""


def _require_attachments_enabled(service) -> None:
    if not getattr(service.config, "attachments_enabled", False):
        raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")


@router.get("/status")
async def status(request: Request, expected_actor: str | None = Query(None)):
    service = _service(request)
    meta = _guard(request, service, expected_actor=expected_actor)
    return await service.agent_status(meta)


@router.get("/bootstrap")
async def bootstrap(
    request: Request,
    view: Literal["unassigned", "mine", "all", "closed"] = "unassigned",
    limit: int = Query(50, ge=1, le=200),
    expected_actor: str | None = Query(None),
):
    service = _service(request)
    meta = _guard(
        request,
        service,
        expected_actor=expected_actor,
        rate_key="agent_list",
        rate_limit=300,
    )
    return await service.agent_bootstrap(meta, view=view, limit=limit)


@router.get("/conversations")
async def conversations(
    request: Request,
    view: Literal["unassigned", "mine", "all", "closed"] = "unassigned",
    cursor: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    expected_actor: str | None = Query(None),
):
    service = _service(request)
    meta = _guard(
        request,
        service,
        expected_actor=expected_actor,
        rate_key="agent_list",
        rate_limit=300,
    )
    return await service.agent_conversations(
        meta, view=view, cursor=cursor, limit=limit
    )


@router.get("/conversations/{conversation_id}")
async def conversation_detail(
    conversation_id: str,
    request: Request,
    before_seq: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
    after_seq: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
    limit: int = Query(50, ge=1, le=500),
    expected_actor: str | None = Query(None),
):
    service = _service(request)
    meta = _guard(
        request,
        service,
        expected_actor=expected_actor,
        rate_key="agent_list",
        rate_limit=300,
    )
    return await service.agent_conversation_detail(
        meta,
        conversation_id=conversation_id,
        before_seq=before_seq,
        after_seq=after_seq,
        limit=limit,
    )


@router.post("/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: str, payload: AgentMessageIn, request: Request
):
    service = _service(request)
    meta = _guard(
        request,
        service,
        write=True,
        rate_key="agent_send",
        rate_limit=60,
    )
    result = await service.agent_send_message(
        meta,
        conversation_id=conversation_id,
        client_msg_id=payload.client_msg_id,
        body=payload.body,
        visibility=payload.visibility,
        expected_version=payload.expected_version,
        attachment_ids=payload.attachment_ids,
        request_id=_request_id(request),
    )
    body = {
        "message": result["message"],
        "duplicate": bool(result.get("duplicate")),
        "conversation_version": int(result["conversation_version"]),
        "delivered_to_visitor": bool(result.get("delivered_to_visitor")),
    }
    if result.get("assignment") is not None:
        body["assignment"] = result["assignment"]
    return body


@router.post("/conversations/{conversation_id}/attachments/presign")
async def presign_attachment(
    conversation_id: str,
    payload: AgentAttachmentPresignIn,
    request: Request,
):
    service = _service(request)
    _require_attachments_enabled(service)
    meta = _guard(
        request,
        service,
        write=True,
        rate_key="agent_attach_presign",
        rate_limit=30,
    )
    return await service.agent_presign_attachment(
        meta,
        conversation_id=conversation_id,
        filename=payload.filename,
        mime_type=payload.mime_type,
        size_bytes=payload.size_bytes,
        visibility=payload.visibility,
        sha256=payload.sha256,
        request_id=_request_id(request),
    )


@router.post("/conversations/{conversation_id}/attachments/{attachment_id}/complete")
async def complete_attachment(
    conversation_id: str,
    attachment_id: str,
    request: Request,
):
    service = _service(request)
    _require_attachments_enabled(service)
    meta = _guard(
        request,
        service,
        write=True,
        rate_key="agent_attach_complete",
        rate_limit=60,
    )
    return await service.agent_complete_attachment(
        meta,
        conversation_id=conversation_id,
        attachment_id=attachment_id,
        request_id=_request_id(request),
    )


@router.get("/conversations/{conversation_id}/attachments/{attachment_id}/url")
async def attachment_url(
    conversation_id: str,
    attachment_id: str,
    request: Request,
    download: int = Query(0, ge=0, le=1),
    expected_actor: str | None = Query(None),
):
    service = _service(request)
    _require_attachments_enabled(service)
    meta = _guard(
        request,
        service,
        expected_actor=expected_actor,
        rate_key="agent_attach_url",
        rate_limit=120,
    )
    result = await service.agent_attachment_url(
        meta,
        conversation_id=conversation_id,
        attachment_id=attachment_id,
        download=bool(download),
    )
    service._require_agent_session(meta)
    return result


@router.post("/conversations/{conversation_id}/read")
async def mark_read(conversation_id: str, payload: AgentReadIn, request: Request):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_read(
        meta,
        conversation_id=conversation_id,
        last_read_seq=payload.last_read_seq,
    )
    return {
        "last_read_seq": int(result["last_read_seq"]),
        "unread_count": int(result["unread_count"]),
    }


@router.post("/conversations/{conversation_id}/claim")
async def claim(conversation_id: str, payload: ClaimIn, request: Request):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_claim(
        meta,
        conversation_id=conversation_id,
        expected_version=payload.expected_version,
        request_id=_request_id(request),
    )
    return {
        "assignment": result.get("assignment"),
        "conversation_version": int(result["conversation_version"]),
    }


@router.post("/conversations/{conversation_id}/transfer")
async def transfer(conversation_id: str, payload: TransferIn, request: Request):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_transfer(
        meta,
        conversation_id=conversation_id,
        to_agent_id=payload.to_agent_id,
        expected_version=payload.expected_version,
        reason=payload.reason,
        request_id=_request_id(request),
    )
    return {
        "assignment": result.get("assignment"),
        "conversation_version": int(result["conversation_version"]),
        "previous_agent_id": result.get("previous_agent_id"),
    }


@router.post("/conversations/{conversation_id}/release")
async def release(conversation_id: str, payload: ReleaseIn, request: Request):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_release(
        meta,
        conversation_id=conversation_id,
        expected_version=payload.expected_version,
        request_id=_request_id(request),
    )
    return {
        "status": "open",
        "conversation_version": int(result["conversation_version"]),
    }


@router.post("/conversations/{conversation_id}/status")
async def change_status(
    conversation_id: str, payload: StatusChangeIn, request: Request
):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_status_change(
        meta,
        conversation_id=conversation_id,
        status=payload.status,
        expected_version=payload.expected_version,
        request_id=_request_id(request),
    )
    response = {
        "status": result.get("status"),
        "conversation_version": int(result["conversation_version"]),
        "public_updated_at": ms(result.get("public_updated_at")),
        "public_state_version": int(result.get("public_state_version") or 1),
    }
    if result.get("status") == "closed":
        response["closed_at"] = ms(result.get("closed_at"))
    return response


@router.post("/conversations/{conversation_id}/reopen")
async def reopen(conversation_id: str, payload: ReopenIn, request: Request):
    service = _service(request)
    meta = _guard(request, service, write=True, rate_key="agent_list", rate_limit=300)
    result = await service.agent_reopen(
        meta,
        conversation_id=conversation_id,
        expected_version=payload.expected_version,
        request_id=_request_id(request),
    )
    return {
        "status": "open",
        "conversation_version": int(result["conversation_version"]),
        "public_updated_at": ms(result.get("public_updated_at")),
        "public_state_version": int(result.get("public_state_version") or 1),
    }


@router.get("/events")
async def events(
    request: Request,
    after_event_id: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
    db_epoch: str | None = Query(None),
    expected_actor: str | None = Query(None),
):
    service = _service(request)
    cfg = service.config
    meta = _guard(request, service, expected_actor=expected_actor)
    if expected_actor is None:
        raise ChatError(403, "ACTOR_MISMATCH", "缺少 expected_actor")
    last_event_id = request.headers.get("last-event-id")
    cursor_value = after_event_id
    if last_event_id is not None and last_event_id.strip() != "":
        try:
            cursor_value = int(last_event_id.strip())
        except ValueError:
            raise ChatError(400, "CURSOR_REQUIRED", "Last-Event-ID 非法")
        cursor_value = validate_bounded_int(
            cursor_value, "Last-Event-ID", minimum=0
        )
    if cursor_value is None or cursor_value < 0 or not db_epoch:
        raise ChatError(400, "CURSOR_REQUIRED", "缺少 after_event_id/db_epoch")
    cursor_value = validate_bounded_int(cursor_value, "after_event_id", minimum=0)
    service.check_business_gate()
    actor = meta["actor"]
    expires_at = float(meta["expires_at"])
    issued_at = float(meta["issued_at"])
    if service.revocations.is_session_revoked(
        actor["id"], meta["session_id"], issued_at
    ):
        raise ChatError(401, "SESSION_INVALID", "工作台会话已吊销")
    peer = ((request.scope.get("client") or ("", 0))[0]) or ""
    sub = Sub(
        None,
        kind="agent",
        cursor=cursor_value,
        auth_deadline=compute_agent_auth_deadline(
            time.monotonic(), expires_at, max_stale_sec=cfg.auth_max_stale_sec
        ),
        queue_size=cfg.sse_queue_size,
        user_id=actor["id"],
        session_id=meta["session_id"],
        client_ip=peer,
        db_epoch=db_epoch,
        send_timeout=cfg.sse_send_timeout_sec,
        state_allowed=lambda: service._sub_state_allowed(sub),
        session_expires_at=expires_at,
        session_issued_at=issued_at,
        auth_check=lambda: not service.revocations.is_session_revoked(
            actor["id"], meta["session_id"], issued_at
        ),
    )
    service.hub.register(sub)
    return SSEResponse(service, sub)
