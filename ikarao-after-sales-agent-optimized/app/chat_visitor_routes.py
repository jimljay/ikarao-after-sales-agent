"""Visitor HTTP and SSE routes for the standalone Online Chat API."""
from __future__ import annotations

import hashlib
import time

from fastapi import APIRouter, Body, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.chat_auth import (
    cookie_set_kwargs,
    ensure_visitor_origin,
    verify_csrf,
    visitor_network_context,
)
from app.chat_guardrails import (
    MAX_PERSISTED_INT,
    ChatError,
    ms,
    token_hash,
    validate_bounded_int,
)
from app.chat_hub import Sub, compute_visitor_auth_deadline
from app.chat_service import SSEResponse
from app.chat_store import public_conversation, public_message
import app.chat_store as store

router = APIRouter(prefix="/api/chat/visitor")


class CreateConversationIn(BaseModel):
    client_request_id: str = Field(min_length=1, max_length=128)


class VisitorMessageIn(BaseModel):
    client_msg_id: str
    body: str = ""
    attachment_ids: list[str] = Field(default_factory=list)


class VisitorAttachmentPresignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str | None = None


class VisitorReadIn(BaseModel):
    last_public_seq: int = Field(ge=0, le=MAX_PERSISTED_INT)


class IdentityEmailChallengeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str


class IdentityEmailVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str
    verification_token: str


class IdentityShopifyVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assertion_token: str


def _service(request: Request):
    return request.app.state.chat_service


def _cookie_raw(request: Request, service) -> str | None:
    return request.cookies.get(service.config.effective_cookie_name)


async def _session_or_none(request: Request, service):
    raw = _cookie_raw(request, service)
    if not raw:
        return None, None, None
    hash_value = token_hash(raw)
    info = await service.visitor_session_info(hash_value)
    if info is None:
        return raw, hash_value, None
    return raw, hash_value, info


async def _require_session(request: Request, service):
    raw, hash_value, info = await _session_or_none(request, service)
    if not raw:
        raise ChatError(401, "SESSION_REQUIRED", "需要访客会话")
    if info is None:
        raise ChatError(401, "SESSION_INVALID", "访客会话无效")
    return raw, hash_value, info


def _session_payload(service, info: dict) -> dict:
    session = info["session"]
    return {
        "identity_level": session["identity_level"],
        "csrf_token": session["csrf_token"],
        "expires_at": int(session["expires_at"]),
        "active_conversation_id": info.get("active_conversation_id"),
        "state": service.effective_state(),
        "db_epoch": info.get("db_epoch") or "",
    }


def _ip_hash(ip: str) -> str:
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "") or ""


def _require_attachments_enabled(service) -> None:
    if not getattr(service.config, "attachments_enabled", False):
        raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")


def _require_identity_enabled(service) -> None:
    if not getattr(service.config, "identity_verification_enabled", False):
        raise ChatError(501, "IDENTITY_VERIFICATION_NOT_ENABLED", "身份验证尚未启用")


def _require_shopify_identity_enabled(service) -> None:
    _require_identity_enabled(service)
    if not getattr(service.config, "shopify_identity_enabled", False):
        raise ChatError(501, "IDENTITY_VERIFICATION_NOT_ENABLED", "身份验证尚未启用")


async def _json_object(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise ChatError(422, "VALIDATION_ERROR", "请求体必须为 JSON 对象") from exc
    if not isinstance(payload, dict):
        raise ChatError(422, "VALIDATION_ERROR", "请求体必须为 JSON 对象")
    return payload


async def _strict_body(request: Request, model_cls):
    payload = await _json_object(request)
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        raise ChatError(422, "VALIDATION_ERROR", "请求参数不合法") from exc


@router.get("/status")
async def status(request: Request):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=False)
    service.limiter.consume(f"visitor_status:{net['client_ip']}", 120, 60)
    return await service.visitor_status()


@router.get("/session")
async def get_session(request: Request, response: Response):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=False)
    service.check_business_gate()
    _, _, info = await _require_session(request, service)
    response.headers["Cache-Control"] = "no-store"
    return _session_payload(service, info)


@router.post("/session")
async def create_session(request: Request, response: Response):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    service.limiter.consume(f"visitor_session_create:{net['client_ip']}", 30, 60)
    raw, hash_value, info = await _session_or_none(request, service)
    if info is not None:
        ensure_visitor_origin(request, service.config, required=True)
        service.check_business_gate()
        verify_csrf(request, info["session"])
        response.headers["Cache-Control"] = "no-store"
        return _session_payload(service, info)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    created = await service.create_visitor_session(
        user_agent_hash=hashlib.sha256(
            (request.headers.get("user-agent") or "").encode("utf-8")
        ).hexdigest(),
        ip_hash=_ip_hash(net["client_ip"]),
    )
    response.set_cookie(
        service.config.effective_cookie_name,
        created["token"],
        **cookie_set_kwargs(service.config),
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "identity_level": created["identity_level"],
        "csrf_token": created["csrf_token"],
        "expires_at": created["expires_at"],
        "active_conversation_id": None,
        "state": service.effective_state(),
        "db_epoch": created["db_epoch"],
    }


@router.post("/conversations")
async def create_conversation(payload: CreateConversationIn, request: Request):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_conv_create:{session['id']}", 10, 60)
    result = await service.create_conversation(
        token_hash_value=hash_value,
        client_request_id=payload.client_request_id,
        request_id=_request_id(request),
        session_id=session["id"],
        visitor_id=session["visitor_id"],
    )
    conversation = result["conversation"]
    return {
        "conversation": public_conversation(conversation),
        "created": bool(result.get("created")),
        "replayed": bool(result.get("replayed")),
        "db_epoch": result.get("db_epoch") or "",
    }


@router.get("/conversations/{conversation_id}")
async def snapshot(
    conversation_id: str,
    request: Request,
    before_public_seq: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
    limit: int = Query(50, ge=1, le=200),
    snapshot_public_seq: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=False)
    service.check_business_gate()
    _, hash_value, _ = await _require_session(request, service)
    data = await service.visitor_snapshot(
        token_hash_value=hash_value,
        conversation_id=conversation_id,
        snapshot_public_seq=snapshot_public_seq,
        before_public_seq=before_public_seq,
        limit=limit,
    )
    return {
        "db_epoch": data["db_epoch"],
        "snapshot_public_seq": data["snapshot_public_seq"],
        "public_state_version": data["public_state_version"],
        "conversation": data["conversation"],
        "messages": data["messages"],
        "has_more": data["has_more"],
    }


@router.get("/conversations/{conversation_id}/messages")
async def messages(
    conversation_id: str,
    request: Request,
    after_seq: int = Query(0, ge=0, le=MAX_PERSISTED_INT),
    db_epoch: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=False)
    service.check_business_gate()
    _, hash_value, _ = await _require_session(request, service)
    return await service.visitor_messages(
        token_hash_value=hash_value,
        conversation_id=conversation_id,
        after_seq=after_seq,
        db_epoch=db_epoch,
        limit=limit,
    )


@router.post("/conversations/{conversation_id}/messages")
async def send_message(
    conversation_id: str, payload: VisitorMessageIn, request: Request
):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    # Rate limits: 10/min + 60/h per session and 30/min per IP.
    service.limiter.consume(f"visitor_send_min:{session['id']}", 10, 60)
    service.limiter.consume(f"visitor_send_hour:{session['id']}", 60, 3600)
    service.limiter.consume(f"visitor_send_ip:{net['client_ip']}", 30, 60)
    result = await service.visitor_send_message(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        session_expires_at=int(session["expires_at"]),
        conversation_id=conversation_id,
        client_msg_id=payload.client_msg_id,
        body=payload.body,
        attachment_ids=payload.attachment_ids,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )
    db_epoch = await service.current_db_epoch()
    return {
        "message": result.get("public_message") or public_message(result["message"]),
        "duplicate": bool(result.get("duplicate")),
        "state": service.effective_state(),
        "db_epoch": db_epoch,
    }


@router.post("/conversations/{conversation_id}/read")
async def mark_read(
    conversation_id: str, payload: VisitorReadIn, request: Request
):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_read:{session['id']}", 60, 60)
    result = await service.visitor_read(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        conversation_id=conversation_id,
        last_public_seq=payload.last_public_seq,
        session_id=session["id"],
    )
    return {
        "last_read_public_seq": result["last_read_public_seq"],
        "last_public_seq": result["last_public_seq"],
    }


@router.post("/conversations/{conversation_id}/close")
async def close_conversation(conversation_id: str, request: Request):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_close:{session['id']}", 60, 60)
    result = await service.visitor_close(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        conversation_id=conversation_id,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
        session_id=session["id"],
    )
    return {
        "status": "closed",
        "closed_at": ms(result.get("closed_at")),
        "public_updated_at": ms(result.get("public_updated_at")),
        "public_state_version": int(result.get("public_state_version") or 1),
    }


@router.post("/identity/email/challenge")
async def create_email_challenge(request: Request, response: Response):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _require_identity_enabled(service)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_identity_email_challenge_min:{session['id']}", 3, 60)
    service.limiter.consume(f"visitor_identity_email_challenge_hour:{session['id']}", 10, 3600)
    payload = await _strict_body(request, IdentityEmailChallengeIn)
    email = payload.email
    result = await service.create_visitor_email_challenge(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        email=email,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "challenge_created",
        "email": result["email"],
        "expires_at": int(result["expires_at"]),
    }


@router.post("/identity/email/verify")
async def verify_email(request: Request, response: Response):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _require_identity_enabled(service)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_identity_email_verify_min:{session['id']}", 5, 60)
    payload = await _strict_body(request, IdentityEmailVerifyIn)
    email = payload.email
    verification_token = payload.verification_token
    result = await service.verify_email_identity(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        email=email,
        verification_token=verification_token,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )
    raw_token = result["raw_token"]
    response.set_cookie(
        service.config.effective_cookie_name,
        raw_token,
        **cookie_set_kwargs(service.config),
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "identity_level": result["identity_level"],
        "csrf_token": result["csrf_token"],
        "expires_at": int(result["expires_at"]),
        "rotated": True,
        "public_state_version": int(result.get("public_state_version") or 0),
    }


@router.post("/identity/shopify/verify")
async def verify_shopify(request: Request, response: Response):
    service = _service(request)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    service.check_business_gate()
    _require_shopify_identity_enabled(service)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_identity_shopify_verify_min:{session['id']}", 5, 60)
    payload = await _strict_body(request, IdentityShopifyVerifyIn)
    assertion_token = payload.assertion_token
    result = await service.verify_shopify_identity(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        assertion_token=assertion_token,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )
    raw_token = result["raw_token"]
    response.set_cookie(
        service.config.effective_cookie_name,
        raw_token,
        **cookie_set_kwargs(service.config),
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "identity_level": result["identity_level"],
        "csrf_token": result["csrf_token"],
        "expires_at": int(result["expires_at"]),
        "rotated": True,
        "public_state_version": int(result.get("public_state_version") or 0),
    }


@router.post("/attachments")
async def attachments(request: Request):
    service = _service(request)
    _require_attachments_enabled(service)
    raise ChatError(
        400,
        "ATTACHMENT_ENDPOINT_REQUIRED",
        "请使用会话级接口 /api/chat/visitor/conversations/{id}/attachments/presign",
    )


@router.post("/conversations/{conversation_id}/attachments/presign")
async def presign_attachment(
    conversation_id: str,
    payload: VisitorAttachmentPresignIn,
    request: Request,
):
    service = _service(request)
    _require_attachments_enabled(service)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_attach_min:{session['id']}", 5, 60)
    service.limiter.consume(f"visitor_attach_hour:{session['id']}", 20, 3600)
    return await service.visitor_presign_attachment(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        session_expires_at=int(session["expires_at"]),
        conversation_id=conversation_id,
        filename=payload.filename,
        mime_type=payload.mime_type,
        size_bytes=payload.size_bytes,
        sha256=payload.sha256,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )


@router.post("/conversations/{conversation_id}/attachments/{attachment_id}/complete")
async def complete_attachment(
    conversation_id: str,
    attachment_id: str,
    request: Request,
):
    service = _service(request)
    _require_attachments_enabled(service)
    net = visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=True)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_attach_complete:{session['id']}", 60, 60)
    return await service.visitor_complete_attachment(
        token_hash_value=hash_value,
        visitor_id=session["visitor_id"],
        session_id=session["id"],
        session_expires_at=int(session["expires_at"]),
        conversation_id=conversation_id,
        attachment_id=attachment_id,
        request_id=_request_id(request),
        ip_hash=_ip_hash(net["client_ip"]),
    )


@router.get("/conversations/{conversation_id}/attachments/{attachment_id}/url")
async def attachment_url(
    conversation_id: str,
    attachment_id: str,
    request: Request,
    download: int = Query(0, ge=0, le=1),
):
    service = _service(request)
    _require_attachments_enabled(service)
    visitor_network_context(request, service.config)
    ensure_visitor_origin(request, service.config, required=False)
    _, hash_value, info = await _require_session(request, service)
    verify_csrf(request, info["session"])
    session = info["session"]
    service.limiter.consume(f"visitor_attach_url:{session['id']}", 120, 60)
    return await service.visitor_attachment_url(
        token_hash_value=hash_value,
        conversation_id=conversation_id,
        attachment_id=attachment_id,
        download=bool(download),
    )


@router.get("/conversations/{conversation_id}/events")
async def events(
    conversation_id: str,
    request: Request,
    after_seq: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
    db_epoch: str | None = Query(None),
    after_state_ver: int | None = Query(None, ge=0, le=MAX_PERSISTED_INT),
):
    service = _service(request)
    cfg = service.config
    net = visitor_network_context(request, cfg)
    ensure_visitor_origin(request, cfg, required=False)
    service.limiter.consume(f"visitor_sse_connect:{net['client_ip']}", 30, 60)
    service.check_business_gate()
    last_event_id = request.headers.get("last-event-id")
    cursor_value = after_seq
    if last_event_id is not None and last_event_id.strip() != "":
        try:
            cursor_value = int(last_event_id.strip())
        except ValueError:
            raise ChatError(400, "CURSOR_REQUIRED", "Last-Event-ID 非法")
        cursor_value = validate_bounded_int(
            cursor_value, "Last-Event-ID", minimum=0
        )
    if (
        cursor_value is None
        or cursor_value < 0
        or not db_epoch
        or after_state_ver is None
        or after_state_ver < 0
    ):
        raise ChatError(400, "CURSOR_REQUIRED", "缺少 after_seq/db_epoch/after_state_ver")
    cursor_value = validate_bounded_int(cursor_value, "after_seq", minimum=0)
    after_state_ver = validate_bounded_int(
        after_state_ver, "after_state_ver", minimum=0
    )
    raw = _cookie_raw(request, service)
    if not raw:
        raise ChatError(401, "SESSION_REQUIRED", "需要访客会话")
    hash_value = token_hash(raw)
    info = await service.visitor_session_info(hash_value)
    pre_auth_failed = info is None
    session = info["session"] if info else None
    session_expires = int(session["expires_at"]) if session else int(time.time()) - 1
    now_mono = time.monotonic()
    sub = Sub(
        None,
        kind="visitor",
        cursor=cursor_value,
        auth_deadline=compute_visitor_auth_deadline(
            now_mono,
            session_expires,
            max_stale_sec=cfg.visitor_auth_max_stale_sec,
        ),
        queue_size=cfg.sse_queue_size,
        conversation_id=conversation_id,
        visitor_id=session["visitor_id"] if session else None,
        session_id=session["id"] if session else None,
        client_ip=net["client_ip"],
        db_epoch=db_epoch,
        last_sent_state_ver=after_state_ver,
        send_timeout=cfg.sse_send_timeout_sec,
        state_allowed=lambda: service._sub_state_allowed(sub),
        session_expires_at=session_expires,
        session_issued_at=session_expires - 43200 if session else 0,
        token_hash=hash_value,
    )
    sub.extra["token_hash"] = hash_value
    if pre_auth_failed:
        sub.extra["pre_auth_failed"] = True
        sub.extra["skip_ready"] = True
    service.hub.register(sub)
    return SSEResponse(service, sub)
