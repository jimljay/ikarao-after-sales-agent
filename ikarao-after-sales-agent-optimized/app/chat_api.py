"""Standalone IKARAO Online Chat API (uvicorn app.chat_api:app)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import contextvars
import json
import logging
import os
from pathlib import Path
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.chat_auth import is_allowed_visitor_origin, visitor_cors_headers
from app.chat_config import ChatConfig
from app.chat_guardrails import ChatError
from app.chat_service import ChatService
from app.chat_visitor_routes import router as visitor_router
from app.chat_agent_routes import router as agent_router
from app.chat_internal_routes import router as internal_router
from app.version import VERSION

logger = logging.getLogger("ikarao.online_chat")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("chat_request_id", default="")


def get_service(app: FastAPI) -> ChatService:
    return app.state.chat_service


async def ensure_runtime(app: FastAPI) -> ChatService:
    config = getattr(app.state, "chat_config", None)
    if config is None:
        env = getattr(app.state, "chat_env", None)
        values = os.environ if env is None else env
        config = ChatConfig.from_env(values)
        app.state.chat_config = config
    service = getattr(app.state, "chat_service", None)
    if service is None:
        service = ChatService(config)
        app.state.chat_service = service
        app.state.chat_owned_service = True
        app.state.runtime = service
        app.state.chat = service
        app.state.chat_runtime = service
    else:
        app.state.runtime = service
        app.state.chat = service
        app.state.chat_runtime = service
    if not getattr(service, "_started", False):
        await service.start()
    return service


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def _send_json(send, status: int, payload: dict, *, headers: dict | None = None):
    header_map = {
        "content-type": "application/json; charset=utf-8",
        "cache-control": "no-store",
    }
    header_map.update({str(k).lower(): str(v) for k, v in (headers or {}).items()})
    raw = [
        (k.encode("latin1"), v.encode("latin1"))
        for k, v in header_map.items()
    ]
    body = _json_bytes(payload)
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({
        "type": "http.response.body",
        "body": body,
        "more_body": False,
    })


class ChatHttpMiddleware:
    """Request id, CORS, preflight and independent body-size limit middleware."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        app = self.app
        # Starlette's scope["app"] points at the FastAPI instance.
        fastapi_app = scope.get("app", app)
        if scope.get("path", "") == "/widget/ikarao-chat.js":
            # Static widget asset remains available even while the chat
            # database/runtime is degraded so visitors can see the fallback.
            return await self.app(scope, receive, send)
        rid = f"req-{uuid.uuid4().hex[:12]}"
        scope.setdefault("state", {})["request_id"] = rid
        token = request_id_var.set(rid)
        path = scope.get("path", "")
        method = (scope.get("method") or "GET").upper()
        is_visitor = path.startswith("/api/chat/visitor")
        headers_in = {
            k.decode("latin1").lower(): v.decode("latin1")
            for k, v in scope.get("headers", [])
        }
        origin = headers_in.get("origin")
        response_started = False

        def _cors_for(cfg_value) -> dict:
            if (
                is_visitor
                and cfg_value is not None
                and origin
                and is_allowed_visitor_origin(origin, cfg_value)
            ):
                return {
                    "access-control-allow-origin": origin,
                    "access-control-allow-credentials": "true",
                    "vary": "Origin",
                }
            return {}

        try:
            try:
                service = await ensure_runtime(fastapi_app)
            except Exception:
                logger.exception("online chat runtime initialization failed")
                early_cfg = getattr(fastapi_app.state, "chat_config", None)
                if early_cfg is None:
                    try:
                        early_cfg = ChatConfig.from_env(
                            getattr(fastapi_app.state, "chat_env", None)
                            if getattr(fastapi_app.state, "chat_env", None) is not None
                            else os.environ
                        )
                    except Exception:
                        early_cfg = None
                early_cors = _cors_for(early_cfg)
                await _send_json(
                    send,
                    503,
                    {
                        "detail": "在线聊天服务暂不可用",
                        "code": "CHAT_UNAVAILABLE",
                        "request_id": rid,
                    },
                    headers={
                        **early_cors,
                        "X-Error-Code": "CHAT_UNAVAILABLE",
                        "X-Request-Id": rid,
                    },
                )
                return
            cfg = service.config
            storage_state_value = None
            if path.startswith("/api/chat/"):
                try:
                    storage_state_value = service.storage_snapshot().state
                except Exception:
                    storage_state_value = None
            cors_headers = _cors_for(cfg)
            if is_visitor and method == "OPTIONS":
                if not origin or not is_allowed_visitor_origin(origin, cfg):
                    await _send_json(
                        send,
                        403,
                        {
                            "detail": "Origin 不在白名单",
                            "code": "ORIGIN_FORBIDDEN",
                            "request_id": rid,
                        },
                        headers={"X-Error-Code": "ORIGIN_FORBIDDEN", "X-Request-Id": rid},
                    )
                    return
                response_headers = {
                    **cors_headers,
                    "access-control-allow-methods": "GET, POST, OPTIONS",
                    "access-control-allow-headers": "Content-Type, X-CSRF-Token",
                    "access-control-max-age": "600",
                    "cache-control": "no-store",
                    "x-request-id": rid,
                }
                await send({
                    "type": "http.response.start",
                    "status": 204,
                    "headers": [
                        (k.encode("latin1"), v.encode("latin1"))
                        for k, v in response_headers.items()
                    ],
                })
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            # Body limit: Content-Length plus streaming accumulation.
            max_body = int(cfg.max_body_bytes)
            content_length = headers_in.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > max_body:
                        await _send_json(
                            send,
                            413,
                            {
                                "detail": "请求体过大",
                                "code": "PAYLOAD_TOO_LARGE",
                                "request_id": rid,
                            },
                            headers={
                                **cors_headers,
                                "X-Error-Code": "PAYLOAD_TOO_LARGE",
                                "X-Request-Id": rid,
                            },
                        )
                        return
                except ValueError:
                    pass
            parts: list[bytes] = []
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > max_body:
                    await _send_json(
                        send,
                        413,
                        {
                            "detail": "请求体过大",
                            "code": "PAYLOAD_TOO_LARGE",
                            "request_id": rid,
                        },
                        headers={
                            **cors_headers,
                            "X-Error-Code": "PAYLOAD_TOO_LARGE",
                            "X-Request-Id": rid,
                        },
                    )
                    return
                parts.append(chunk)
                if not message.get("more_body", False):
                    break
            delivered = False

            async def replay():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {
                        "type": "http.request",
                        "body": b"".join(parts),
                        "more_body": False,
                    }
                return await receive()

            async def send_wrapper(message):
                nonlocal response_started
                if message["type"] == "http.response.start":
                    response_started = True
                    message.setdefault("headers", [])
                    header_map = {}
                    for raw_key, raw_value in message.get("headers", []):
                        key = raw_key.decode("latin1")
                        value = raw_value.decode("latin1")
                        header_map[key.lower()] = (key, value)
                    if "x-request-id" not in header_map:
                        header_map["x-request-id"] = ("X-Request-Id", rid)
                    if storage_state_value is not None and "x-chat-storage-state" not in header_map:
                        header_map["x-chat-storage-state"] = (
                            "X-Chat-Storage-State",
                            storage_state_value,
                        )
                    if is_visitor:
                        header_map["cache-control"] = ("Cache-Control", "no-store")
                        for key, value in cors_headers.items():
                            canonical = {
                                "access-control-allow-origin": "Access-Control-Allow-Origin",
                                "access-control-allow-credentials": "Access-Control-Allow-Credentials",
                                "vary": "Vary",
                            }.get(key, key)
                            header_map[key.lower()] = (canonical, value)
                    if int(message.get("status", 200)) >= 400 and "x-error-code" not in header_map:
                        header_map["x-error-code"] = (
                            "X-Error-Code",
                            _default_error_code(int(message["status"])),
                        )
                    message["headers"] = [
                        (str(display_key).encode("latin1"), str(value).encode("latin1"))
                        for display_key, value in header_map.values()
                    ]
                await send(message)

            try:
                await self.app(scope, replay, send_wrapper)
            except Exception:
                logger.exception("online chat request failed before response completion")
                if not response_started:
                    await _send_json(
                        send,
                        500,
                        {
                            "detail": "服务器内部错误",
                            "code": "INTERNAL_ERROR",
                            "request_id": rid,
                        },
                        headers={
                            **cors_headers,
                            "X-Error-Code": "INTERNAL_ERROR",
                            "X-Request-Id": rid,
                        },
                    )
                return
        finally:
            request_id_var.reset(token)


def _default_error_code(status: int) -> str:
    return {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        409: "CONFLICT",
        410: "GONE",
        413: "PAYLOAD_TOO_LARGE",
        422: "VALIDATION_ERROR",
        429: "RATE_LIMITED",
        500: "INTERNAL_ERROR",
        501: "NOT_IMPLEMENTED",
        503: "SERVICE_UNAVAILABLE",
        507: "INSUFFICIENT_STORAGE",
    }.get(status, "HTTP_ERROR")


def _error_headers(code: str, rid: str, extra: dict | None = None) -> dict:
    headers = {"X-Error-Code": code, "X-Request-Id": rid}
    if extra:
        headers.update(extra)
    return headers


def _error_response(request: Request, exc: ChatError) -> JSONResponse:
    rid = request_id_var.get("") or getattr(request.state, "request_id", "")
    payload = {
        "detail": exc.detail,
        "code": exc.code,
        "request_id": rid,
    }
    for key, value in exc.extra.items():
        if key not in payload:
            payload[key] = value
    headers = _error_headers(exc.code, rid, exc.headers)
    return JSONResponse(payload, status_code=exc.status_code, headers=headers)


def create_app(
    env=None,
    *,
    config: ChatConfig | None = None,
    service: ChatService | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if getattr(app.state, "chat_service", None) is None:
            app.state.chat_owned_service = True
        await ensure_runtime(app)
        try:
            yield
        finally:
            service_obj = getattr(app.state, "chat_service", None)
            if service_obj is not None and getattr(app.state, "chat_owned_service", False):
                with suppress(Exception):
                    await service_obj.stop()
                app.state.chat_service = None
                app.state.runtime = None
                app.state.chat = None
                app.state.chat_runtime = None
                if not getattr(app.state, "chat_config_explicit", False):
                    app.state.chat_config = None

    app = FastAPI(
        title="IKARAO Online Chat API",
        version=VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.chat_env = dict(env) if env is not None else None
    if config is not None:
        app.state.chat_config = config
    elif env is not None:
        # Explicit environment in tests/launchers: fail fast on isolation or
        # invalid cookie/security settings.
        app.state.chat_config = ChatConfig.from_env(env)
    else:
        app.state.chat_config = None
    app.state.chat_service = service
    app.state.runtime = service
    app.state.chat = service
    app.state.chat_runtime = service
    app.state.chat_owned_service = service is None
    app.state.chat_config_explicit = bool(config is not None or env is not None)

    @app.exception_handler(ChatError)
    async def handle_chat_error(request: Request, exc: ChatError):
        return _error_response(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException):
        rid = request_id_var.get("") or getattr(request.state, "request_id", "")
        code = _default_error_code(int(exc.status_code))
        detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
        payload = {"detail": detail, "code": code, "request_id": rid}
        headers = _error_headers(code, rid, exc.headers)
        return JSONResponse(payload, status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, exc: RequestValidationError):
        rid = request_id_var.get("") or getattr(request.state, "request_id", "")
        return JSONResponse(
            {
                "detail": "请求参数不合法",
                "code": "VALIDATION_ERROR",
                "request_id": rid,
            },
            status_code=422,
            headers=_error_headers("VALIDATION_ERROR", rid),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception):
        logger.exception("online chat unexpected error")
        rid = request_id_var.get("") or getattr(request.state, "request_id", "")
        return JSONResponse(
            {
                "detail": "服务器内部错误",
                "code": "INTERNAL_ERROR",
                "request_id": rid,
            },
            status_code=500,
            headers=_error_headers("INTERNAL_ERROR", rid),
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok", "service": "online-chat", "version": VERSION}

    @app.get("/widget/ikarao-chat.js", include_in_schema=False)
    async def widget_script():
        source = (Path(__file__).resolve().parent / "static" / "chat-widget.js").read_text(
            encoding="utf-8"
        )
        return Response(
            content=source,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/ready", include_in_schema=False)
    async def ready(request: Request):
        try:
            service = await ensure_runtime(request.app)
            info = await asyncio.to_thread(service.db.schema_info)
            storage = service.storage_snapshot()
            payload = service.status_payload()
            status_code = 200
            status_value = "ready"
            if storage.state == "critical":
                status_code = 503
                status_value = "degraded"
            return JSONResponse(
                {
                    "status": status_value,
                    "version": VERSION,
                    "db": {"ok": True, "db_epoch": info.get("db_epoch")},
                    "state": payload["state"],
                    "storage_state": storage.state,
                    "deployment_enabled": payload["deployment_enabled"],
                },
                status_code=status_code,
                headers={"Cache-Control": "no-store"},
            )
        except Exception:
            return JSONResponse(
                {
                    "status": "unavailable",
                    "version": VERSION,
                    "code": "CHAT_UNAVAILABLE",
                },
                status_code=503,
                headers={"Cache-Control": "no-store", "X-Error-Code": "CHAT_UNAVAILABLE"},
            )

    app.include_router(visitor_router)
    app.include_router(agent_router)
    app.include_router(internal_router)
    app.add_middleware(ChatHttpMiddleware)
    return app


app = create_app()
