"""Online Chat service runtime: write queue, DB-driven SSE drain and lifecycle."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import time
from typing import Any, Callable
from urllib.parse import quote

import httpx
from starlette.responses import Response

from app.chat_auth import (
    RateLimiter,
    RevocationRegistry,
    conversation_session_allowed,
    visitor_can_access,
)
from app.chat_config import (
    GATE_POLL_INTERVAL_SEC,
    ChatConfig,
    GateState,
    GateStateCache,
)
from app.chat_db import (
    ChatDatabase,
    ChatDatabaseError,
    ChatDatabaseLocked,
    acquire_instance_lock,
    initialize_database,
)
from app.chat_guardrails import (
    ChatError,
    ms,
    new_id,
    preview_text,
    token_hash,
    validate_bounded_int,
)
from app.chat_hub import (
    CHAT_SSE_SEND_TIMEOUT_SEC,
    ChatHub,
    StreamAbort,
    StreamWake,
    Sub,
    compute_agent_auth_deadline,
    compute_visitor_auth_deadline,
    deadline_watchdog,
    emit_or_abort,
    renew_agent_subscription,
    try_terminal_frame,
)
from app.chat_identity import (
    compute_subject_hash,
    normalize_email,
    verify_shopify_assertion,
)
from app.chat_r2 import (
    ALLOWED_MIME_TYPES,
    IMAGE_MIME_TYPE_SET,
    R2AttachmentClient,
    R2StorageUnavailable,
    VIDEO_MIME_TYPE_SET,
    build_storage_key,
    is_allowed_mime_type,
    sanitize_filename,
    verify_magic_bytes,
)
from app.chat_storage import StorageSnapshot, storage_snapshot
import app.chat_store as store

logger = logging.getLogger("ikarao.online_chat")

VISITOR_STATE_REASONS: dict[str, str] = {
    "online": "service_online",
    "offline_message": "agents_offline",
    "degraded": "service_degraded",
    "disabled": "service_disabled",
}


def visitor_public_state_reason(state: str) -> str:
    """Map internal runtime state to the fixed visitor-facing reason enum."""
    return VISITOR_STATE_REASONS.get(str(state or ""), "service_disabled")


def _sse_event(event: str, data: dict, *, event_id: int | str | None = None) -> bytes:
    parts = []
    if event_id is not None:
        parts.append(f"id: {event_id}\n")
    parts.append(f"event: {event}\n")
    parts.append(
        "data: "
        + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        + "\n\n"
    )
    return "".join(parts).encode("utf-8")


def _sse_ready(**data) -> bytes:
    return _sse_event("ready", data)


def _sse_ping() -> bytes:
    return _sse_event("ping", {"ts": int(time.time() * 1000)})


def _sse_resync(mode: str, db_epoch: str, reason: str, cursor: int | None = None) -> bytes:
    payload = {"mode": mode, "db_epoch": db_epoch, "reason": reason}
    if cursor is not None:
        payload["cursor"] = int(cursor)
    return _sse_event("resync_required", payload)


def _sse_conversation_updated(page: dict, conversation_id: str) -> bytes:
    return _sse_event(
        "conversation.updated",
        {
            "conversation_id": conversation_id,
            "status": page.get("conversation_status") or "open",
            "public_state_version": int(page.get("public_state_version") or 1),
            "public_updated_at": ms(page.get("public_updated_at")),
        },
    )


def _sse_auth_expired(reason: str = "auth_expired") -> bytes:
    return _sse_event("auth_expired", {"reason": reason})


def _sse_state_changed(
    reason: str = "state_changed", state: str | None = None
) -> bytes:
    payload: dict[str, Any] = {"reason": reason}
    if state is not None:
        payload["state"] = state
    return _sse_event("state.changed", payload)


class WorkbenchClient:
    """Internal HTTP client from chat-api to the agent process."""

    def __init__(self, config: ChatConfig) -> None:
        self.config = config
        self.timeout = httpx.Timeout(3.0, connect=1.5)

    def _headers(self) -> dict:
        return {"X-Chat-Service-Secret": self.config.service_secret}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        base_url: str | None = None,
    ):
        base = (base_url or self.config.agent_internal_url).rstrip("/")
        url = base + path
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            return await client.request(
                method, url, headers=self._headers(), json=json_body
            )

    async def chat_gate(self, probe_url: str | None = None) -> bool:
        response = await self._request(
            "GET", "/internal/auth/chat-gate", base_url=probe_url
        )
        if response.status_code != 200:
            raise ChatError(503, "UPSTREAM_UNAVAILABLE", f"chat-gate 返回 {response.status_code}")
        data = response.json()
        enabled = data.get("enabled")
        if type(enabled) is not bool:
            raise ChatError(503, "UPSTREAM_UNAVAILABLE", "chat-gate 返回非法布尔值")
        return enabled

    async def recheck_raw(self, user_id: str, session_id: str) -> tuple[int, dict]:
        try:
            response = await self._request(
                "POST",
                "/internal/auth/workbench-recheck",
                json_body={"user_id": user_id, "session_id": session_id},
            )
        except (httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
            raise ChatError(503, "UPSTREAM_UNAVAILABLE", "工作台复检服务不可达") from exc
        try:
            data = response.json()
        except Exception:
            data = {}
        return response.status_code, data

    async def recheck(self, user_id: str, session_id: str) -> dict:
        status, data = await self.recheck_raw(user_id, session_id)
        if status == 200 and data.get("valid") is True:
            return data
        if status in (401, 403):
            raise ChatError(401, "SESSION_INVALID", "工作台会话已失效")
        raise ChatError(503, "UPSTREAM_UNAVAILABLE", "工作台复检失败")

    async def get_user(self, user_id: str) -> dict:
        try:
            response = await self._request(
                "GET", f"/internal/auth/workbench-user/{quote(user_id, safe='')}"
            )
        except (httpx.HTTPError, OSError, asyncio.TimeoutError) as exc:
            raise ChatError(503, "UPSTREAM_UNAVAILABLE", "工作台用户服务不可达") from exc
        if response.status_code == 404:
            raise ChatError(404, "TARGET_NOT_FOUND", "目标客服不存在")
        if response.status_code in (401, 403):
            raise ChatError(422, "INVALID_TARGET", "目标客服不可用")
        if response.status_code != 200:
            raise ChatError(503, "UPSTREAM_UNAVAILABLE", "工作台用户服务异常")
        data = response.json()
        if not data.get("active") or data.get("role") not in ("staff", "admin"):
            raise ChatError(422, "INVALID_TARGET", "目标客服不可用")
        return data


@dataclass(eq=False)
class _WriteTask:
    fn: Callable[[sqlite3.Connection], Any]
    future: asyncio.Future
    precheck: Callable[[sqlite3.Connection | None], None] | None = None
    after_commit: Callable[[Any], None] | None = None
    queued_mono: float = field(default_factory=time.monotonic)
    cancelled: bool = False
    started: bool = False
    session_ids: tuple[str, ...] = ()
    user_ids: tuple[str, ...] = ()


class SSEResponse(Response):
    """Raw ASGI streaming response enabling exact more_body/end control."""

    def __init__(self, service: "ChatService", sub: Sub, *, extra_headers: dict | None = None):
        super().__init__(status_code=200, media_type="text/event-stream")
        self.service = service
        self.sub = sub
        self.stream_headers = [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"x-accel-buffering", b"no"),
        ]
        for key, value in (extra_headers or {}).items():
            self.stream_headers.append((str(key).lower().encode("latin1"), str(value).encode("latin1")))
        self.raw_headers = list(self.stream_headers)

    async def __call__(self, scope, receive, send):
        self.sub._response_send = send
        await self.service.run_sse_stream(
            self.sub, send, receive=receive, headers=list(self.stream_headers)
        )


class ChatService:
    def __init__(self, config: ChatConfig) -> None:
        self.config = config
        self.db = ChatDatabase(config.online_chat_db_path)
        self.hub = ChatHub()
        self.hub.configure(config)
        self.gate_cache = GateStateCache()
        self.revocations = RevocationRegistry()
        self.limiter = RateLimiter()
        self.workbench = WorkbenchClient(config)
        self.r2 = None
        if getattr(config, "attachments_enabled", False):
            self.r2 = R2AttachmentClient(config)
        self.disk_usage = None
        self.write_queue: asyncio.Queue | None = None
        self.executor = None
        self._worker_task: asyncio.Task | None = None
        self._gate_task: asyncio.Task | None = None
        self._process_lock = None
        self._maintenance_task: asyncio.Task | None = None
        self._pending_write_tasks: set[_WriteTask] = set()
        self._started = False
        self._start_lock = asyncio.Lock()
        self._stopped = False
        self._stopping = False
        self.email_webhook_client = None
        self.maintenance_interval_sec = float(
            getattr(config, "maintenance_interval_sec", 300.0)
        )

    @property
    def revocation_registry(self) -> RevocationRegistry:
        """Alias matching the revocation registry contract name."""
        return self.revocations

    # ------------------------------------------------------------------
    # Startup / shutdown
    # ------------------------------------------------------------------

    async def start(self) -> "ChatService":
        async with self._start_lock:
            if self._started:
                return self
            from concurrent.futures import ThreadPoolExecutor

            self._stopping = False
            self._stopped = False
            self._process_lock = acquire_instance_lock(self.config.online_chat_db_path)
            try:
                initialize_database(
                    self.config.online_chat_db_path,
                    mode=self.config.online_chat_mode,
                )
            except Exception:
                self._process_lock.release()
                self._process_lock = None
                raise
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-writer")
            self.write_queue = asyncio.Queue(maxsize=self.config.write_queue_maxsize)
            self._worker_task = asyncio.create_task(self._write_worker())
            self._started = True
            if self.config.chat_api_online_chat_enabled:
                await self.refresh_gate_once()
                self._gate_task = asyncio.create_task(self._gate_loop())
            self._maintenance_task = asyncio.create_task(self._maintenance_loop())
            return self

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stopping = True
        # Stop periodic/background control tasks first (never the writer task).
        for task_name in ("_maintenance_task", "_gate_task"):
            task = getattr(self, task_name)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
                setattr(self, task_name, None)
        worker = self._worker_task
        if self.write_queue is not None:
            self._fail_queued_write_tasks()
            self._put_worker_sentinel()
            self._fail_queued_write_tasks()
        # Terminate active SSE streams so their ASGI tasks can finish.
        with suppress(Exception):
            self.hub.close_all_streams("server_shutdown")
        shutdown_deadline = time.monotonic() + 3.0
        while self.hub.subscribers and time.monotonic() < shutdown_deadline:
            await asyncio.sleep(0.01)
        if worker is not None:
            # Let the in-flight shielded transaction complete naturally.
            with suppress(asyncio.CancelledError, Exception):
                await worker
            self._worker_task = None
        if self.write_queue is not None:
            self._fail_queued_write_tasks()
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=False)
            self.executor = None
        if self._process_lock is not None:
            self._process_lock.release()
            self._process_lock = None
        self._started = False
        self._stopping = False

    def _fail_queued_write_tasks(self) -> None:
        queue = self.write_queue
        if queue is None:
            return
        sentinel = False
        while True:
            try:
                task = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if task is None:
                sentinel = True
                continue
            task.cancelled = True
            if not task.future.done():
                task.future.set_exception(
                    ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行")
                )
        if sentinel:
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def _put_worker_sentinel(self) -> None:
        queue = self.write_queue
        if queue is None:
            return
        while True:
            try:
                queue.put_nowait(None)
                return
            except asyncio.QueueFull:
                try:
                    dropped = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if dropped is None:
                    continue
                dropped.cancelled = True
                if not dropped.future.done():
                    dropped.future.set_exception(
                        ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行")
                    )

    async def _gate_loop(self) -> None:
        try:
            while not self._stopped:
                if not self.config.chat_api_online_chat_enabled:
                    return
                await asyncio.sleep(GATE_POLL_INTERVAL_SEC)
                await self.refresh_gate_once()
        except asyncio.CancelledError:
            return

    async def _maintenance_loop(self) -> None:
        try:
            while not self._stopping and not self._stopped:
                await asyncio.sleep(max(0.001, float(self.maintenance_interval_sec)))
                if self._stopping or self._stopped:
                    return
                try:
                    self.limiter.prune()
                except Exception:
                    logger.exception("online chat rate limiter prune failed")
                try:
                    if self._started and not self._stopping:
                        await self.purge_expired_events()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("online chat event purge failed")
                try:
                    if (
                        self._started
                        and not self._stopping
                        and getattr(self.config, "attachments_enabled", False)
                    ):
                        await self.purge_expired_pending_attachments()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("online chat pending attachment purge failed")
                try:
                    if self._started and not self._stopping:
                        await self.purge_expired_identity_challenges()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("online chat identity challenge purge failed")
                try:
                    self.gc_revocations()
                except Exception:
                    logger.exception("online chat revocation gc failed")
        except asyncio.CancelledError:
            return

    def validate_gate_probe_url(self, probe_url: str | None) -> str:
        configured = self.config.agent_internal_url.rstrip("/")
        if probe_url is None or str(probe_url).strip() == "":
            return configured
        candidate = str(probe_url).strip().rstrip("/")
        allowed = {
            configured,
            "http://ikarao-agent:8080",
            "http://ikarao-agent-candidate:8080",
        }
        if candidate not in allowed:
            raise ChatError(422, "VALIDATION_ERROR", "probe_url 不在允许的内部地址列表")
        return candidate

    async def refresh_gate_once(self, probe_url: str | None = None) -> dict:
        """Probe the Agent gate once and return the updated status payload.

        ``refreshed`` is True only when this call actually reached the Agent's
        ``/internal/auth/chat-gate`` endpoint, received HTTP 200, and decoded a
        strict JSON boolean.  Failures still update the runtime cache through
        the normal degradation state machine, but never claim a refresh.
        """
        target = self.validate_gate_probe_url(probe_url)
        now_mono = time.monotonic()
        refreshed = False
        refresh_error: str | None = None
        if not self.config.chat_api_online_chat_enabled:
            state = self.gate_cache.resolve_gate(False, now_mono)
            self.hub.close_all_streams("state_changed")
            refresh_error = "online_chat_disabled"
        else:
            try:
                if probe_url is None or str(probe_url).strip() == "":
                    enabled = await self.workbench.chat_gate()
                else:
                    enabled = await self.workbench.chat_gate(target)
                if type(enabled) is not bool:
                    raise ChatError(
                        503, "UPSTREAM_UNAVAILABLE", "chat-gate 返回非法布尔值"
                    )
            except Exception as exc:
                detail = getattr(exc, "detail", None)
                code = getattr(exc, "code", None)
                if code and detail:
                    refresh_error = f"{code}: {detail}"
                else:
                    refresh_error = str(exc) or exc.__class__.__name__
                self.gate_cache.on_gate_failure(now_mono)
            else:
                refreshed = True
                self.gate_cache.on_gate_response(enabled, now_mono)
            state = self.gate_cache.resolve_gate(True, time.monotonic())
            if state != GateState.ENABLED:
                # A degraded/disabled gate no longer permits active streams;
                # abort blocked sends immediately rather than merely waking.
                self.hub.close_all_streams("state_changed")
        payload = self.status_payload()
        payload["refreshed"] = bool(refreshed)
        if refresh_error is not None:
            payload["refresh_error"] = refresh_error
        return payload

    def _local_gate_enabled(self) -> bool:
        return bool(self.config.chat_api_online_chat_enabled)

    def gate_state(self) -> GateState:
        return self.gate_cache.resolve_gate(
            self._local_gate_enabled(), time.monotonic()
        )

    def _runtime_state_row(self, conn: sqlite3.Connection | None = None) -> dict:
        own = conn is None
        if own:
            conn = self.db.connect()
            try:
                row = conn.execute(
                    "SELECT mode, reason, db_epoch, purged_before_event_id, last_assigned_event_id, updated_by, updated_at "
                    "FROM chat_runtime_state WHERE id=1"
                ).fetchone()
                return dict(row) if row else {}
            finally:
                conn.close()
        row = conn.execute(
            "SELECT mode, reason, db_epoch, purged_before_event_id, last_assigned_event_id, updated_by, updated_at "
            "FROM chat_runtime_state WHERE id=1"
        ).fetchone()
        return dict(row) if row else {}

    def effective_state(self, conn: sqlite3.Connection | None = None) -> str:
        gate = self.gate_state()
        if gate == GateState.DISABLED:
            return "disabled"
        if gate == GateState.DEGRADED:
            return "degraded"
        try:
            row = self._runtime_state_row(conn)
        except Exception:
            return "degraded"
        mode = row.get("mode") or "disabled"
        return mode

    def check_business_gate(self, conn: sqlite3.Connection | None = None) -> str:
        gate = self.gate_state()
        if gate == GateState.DISABLED:
            raise ChatError(410, "FEATURE_DISABLED", "在线聊天当前已关闭")
        if gate == GateState.DEGRADED:
            raise ChatError(503, "CHAT_DEGRADED", "在线聊天依赖不可用")
        state = self.effective_state(conn)
        if state == "disabled":
            raise ChatError(410, "FEATURE_DISABLED", "在线聊天当前已关闭")
        if state == "degraded":
            raise ChatError(503, "CHAT_DEGRADED", "在线聊天当前处于降级状态")
        return state

    def storage_snapshot(self, incoming: int = 0) -> StorageSnapshot:
        return storage_snapshot(
            self.config.online_chat_db_path,
            incoming=incoming,
            config=self.config,
            disk_usage=self.disk_usage,
        )

    def check_write_storage(self, incoming: int = 0) -> StorageSnapshot:
        snapshot = self.storage_snapshot(incoming=incoming)
        if not snapshot.write_allowed:
            raise ChatError(
                int(snapshot.http_status or 503),
                snapshot.code or "CHAT_STORAGE_CRITICAL",
                "聊天存储空间不足",
            )
        return snapshot

    def _state_guard(self) -> None:
        self.check_business_gate()

    def _storage_guard(self) -> None:
        self.check_write_storage()

    def status_payload(self) -> dict:
        gate = self.gate_state()
        state = self.effective_state()
        try:
            runtime = self._runtime_state_row()
            reason = runtime.get("reason") or ""
            db_epoch = runtime.get("db_epoch") or ""
            storage = self.storage_snapshot()
            storage_state = storage.state
        except Exception:
            reason = ""
            db_epoch = ""
            storage_state = "unavailable"
        return {
            "enabled": state in ("online", "offline_message"),
            "state": state,
            "reason": reason,
            "local_deploy_enabled": self._local_gate_enabled(),
            "deployment_enabled": gate in (GateState.ENABLED, GateState.DEGRADED),
            "deploy_enabled": gate in (GateState.ENABLED, GateState.DEGRADED),
            "gate_state": gate.value,
            "storage_state": storage_state,
            "support_email": self.config.support_email,
            "db_epoch": db_epoch,
            "server_time": int(time.time() * 1000),
            "sse": {"heartbeat_ms": int(self.config.sse_heartbeat_seconds * 1000)},
            **self.attachment_status_fields(),
            **self.identity_status_fields(),
        }

    def attachment_limits(self) -> dict:
        return {
            "max_image_bytes": int(getattr(self.config, "r2_max_image_bytes", 10485760)),
            "max_video_bytes": int(getattr(self.config, "r2_max_video_bytes", 104857600)),
            "max_attachments_per_message": int(
                getattr(self.config, "r2_max_attachments_per_message", 5)
            ),
            "allowed_mime_types": list(ALLOWED_MIME_TYPES),
        }

    def attachment_status_fields(self) -> dict:
        limits = self.attachment_limits()
        return {
            "attachments_enabled": bool(
                getattr(self.config, "attachments_enabled", False)
            ),
            **limits,
            "attachment_limits": dict(limits),
        }

    def identity_status_fields(self) -> dict:
        return {
            "identity_verification_enabled": bool(
                getattr(self.config, "identity_verification_enabled", False)
            ),
            "shopify_identity_enabled": bool(
                getattr(self.config, "shopify_identity_enabled", False)
            ),
        }

    # ------------------------------------------------------------------
    # Write queue (single writer thread)
    # ------------------------------------------------------------------

    def _validate_write_task(
        self, task: _WriteTask, conn: sqlite3.Connection | None
    ) -> None:
        if task.cancelled:
            raise ChatError(503, "WRITE_QUEUE_BUSY", "写入任务已取消")
        if self._stopping:
            raise ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行")
        elapsed = time.monotonic() - task.queued_mono
        if elapsed > float(self.config.write_queue_timeout_sec):
            task.cancelled = True
            raise ChatError(503, "WRITE_QUEUE_BUSY", "写入任务排队超时")
        if task.precheck is not None:
            task.precheck(conn)

    def _fail_write_task(self, task: _WriteTask, exc: Exception) -> None:
        if not task.future.done():
            task.future.set_exception(exc)

    async def _write_worker(self) -> None:
        try:
            while True:
                task = await self.write_queue.get()
                if task is None:
                    return
                try:
                    if task.future.cancelled():
                        task.cancelled = True
                        continue
                    if self._stopping:
                        task.cancelled = True
                        self._fail_write_task(
                            task,
                            ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行"),
                        )
                        continue
                    elapsed = time.monotonic() - task.queued_mono
                    if elapsed > float(self.config.write_queue_timeout_sec):
                        task.cancelled = True
                        self._fail_write_task(
                            task,
                            ChatError(503, "WRITE_QUEUE_BUSY", "写入任务排队超时"),
                        )
                        continue
                    if task.cancelled:
                        self._fail_write_task(
                            task, ChatError(503, "WRITE_QUEUE_BUSY", "写入任务已取消")
                        )
                        continue
                    self._validate_write_task(task, None)
                    if task.future.cancelled():
                        task.cancelled = True
                        continue
                    loop = asyncio.get_running_loop()
                    task.started = True
                    fut = loop.run_in_executor(
                        self.executor, self._run_write_tx, task
                    )
                    try:
                        result = await asyncio.shield(fut)
                    except asyncio.CancelledError:
                        # Once SQLite transaction started, shield guarantees
                        # atomic completion; deliver the real result before exit.
                        result = await fut
                        if task.after_commit is not None:
                            with suppress(Exception):
                                task.after_commit(result)
                        if not task.future.done() and not task.future.cancelled():
                            task.future.set_result(result)
                        return
                    if task.future.cancelled():
                        # Completed transaction still wakes Hub, caller gone.
                        if task.after_commit is not None:
                            with suppress(Exception):
                                task.after_commit(result)
                        continue
                    if task.after_commit is not None:
                        with suppress(Exception):
                            task.after_commit(result)
                    if not task.future.done():
                        task.future.set_result(result)
                except Exception as exc:
                    if not task.future.done():
                        task.future.set_exception(exc)
        except asyncio.CancelledError:
            return

    def _run_write_tx(self, task: _WriteTask):
        conn = self.db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Recheck full authorization/deadline/cancellation after the write
            # lock is held, before any write SQL executes.
            self._validate_write_task(task, conn)
            result = task.fn(conn)
            conn.commit()
            return result
        except Exception:
            with suppress(Exception):
                conn.rollback()
            raise
        finally:
            conn.close()

    async def submit_write(
        self,
        fn: Callable[[sqlite3.Connection], Any],
        *,
        precheck: Callable[[sqlite3.Connection | None], None] | None = None,
        after_commit: Callable[[Any], None] | None = None,
        session_ids: tuple[str, ...] | list[str] | None = None,
        user_ids: tuple[str, ...] | list[str] | None = None,
    ):
        if self._stopping or self._stopped:
            raise ChatError(503, "WRITE_QUEUE_BUSY", "服务已停止或正在停止")
        if not self._started:
            await self.start()
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        task = _WriteTask(
            fn=fn,
            future=future,
            precheck=precheck,
            after_commit=after_commit,
            session_ids=tuple(session_ids or ()),
            user_ids=tuple(user_ids or ()),
        )
        if self._stopping:
            task.cancelled = True
            raise ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行")
        self._pending_write_tasks.add(task)
        try:
            try:
                await asyncio.wait_for(
                    self.write_queue.put(task),
                    timeout=self.config.write_queue_timeout_sec,
                )
            except asyncio.TimeoutError:
                task.cancelled = True
                task.future.cancel()
                raise ChatError(503, "WRITE_QUEUE_BUSY", "写入队列繁忙，请稍后重试")
            if self._stopping:
                task.cancelled = True
                if not task.started and not future.done():
                    future.set_exception(
                        ChatError(503, "WRITE_QUEUE_BUSY", "服务正在停止，写入任务未执行")
                    )
            return await future
        except asyncio.CancelledError:
            task.cancelled = True
            future.cancel()
            raise
        finally:
            self._pending_write_tasks.discard(task)

    # Auth prechecks used before/inside write queue & SQLite transaction
    # ------------------------------------------------------------------

    def _visitor_precheck(
        self,
        token_hash_value: str,
        conversation_id: str | None = None,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ):
        def check(conn: sqlite3.Connection | None = None) -> None:
            if cancel_check is not None and cancel_check():
                raise ChatError(503, "WRITE_QUEUE_BUSY", "写入任务已取消")
            own = conn is None
            if own:
                conn = self.db.connect()
            try:
                session, err = store.fetch_session_by_token(
                    conn, token_hash_value, now=time.time()
                )
                if session is None:
                    raise ChatError(401, "SESSION_INVALID", "访客会话无效")
                # Check revocation registry too (exact session id).
                if self.revocations.is_session_revoked(
                    session["visitor_id"],
                    session["id"],
                    int(session["expires_at"]) - 43200,
                ):
                    raise ChatError(401, "SESSION_INVALID", "访客会话已吊销")
                if conversation_id:
                    conv = conn.execute(
                        "SELECT * FROM chat_conversations WHERE id=? AND visitor_id=?",
                        (conversation_id, session["visitor_id"]),
                    ).fetchone()
                    if conv is None:
                        raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
                    if not visitor_can_access(dict(session), dict(conv)):
                        raise ChatError(403, "IDENTITY_MISMATCH", "访客身份等级不匹配")
            finally:
                if own:
                    conn.close()

        return check

    def _agent_precheck(
        self,
        meta: dict,
        *,
        target_id: str | None = None,
        target_since: float | None = None,
    ):
        def check(conn: sqlite3.Connection | None = None) -> None:
            _ = conn
            self._require_agent_session(meta)
            if target_id and self.revocations.target_revoked(target_id, since=target_since):
                raise ChatError(409, "TARGET_REVOKED", "目标客服已被吊销")

        return check

    def _require_agent_session(self, meta: dict) -> None:
        actor = meta["actor"]
        try:
            expires_at = float(meta["expires_at"])
            issued_at = float(meta.get("issued_at", meta.get("session_issued_at", 0.0)))
        except (KeyError, TypeError, ValueError) as exc:
            raise ChatError(401, "SESSION_INVALID", "工作台会话时间非法") from exc
        if expires_at <= time.time():
            raise ChatError(401, "SESSION_INVALID", "工作台会话已过期")
        if self.revocations.is_session_revoked(
            actor["id"], meta["session_id"], issued_at
        ):
            raise ChatError(401, "SESSION_INVALID", "工作台会话已吊销")

    async def _read(self, fn: Callable[[sqlite3.Connection], Any]):
        def runner():
            conn = self.db.connect()
            try:
                conn.execute("BEGIN")
                result = fn(conn)
                conn.rollback()
                return result
            finally:
                conn.close()

        return await asyncio.to_thread(runner)

    # ------------------------------------------------------------------
    # Visitor operations
    # ------------------------------------------------------------------

    async def visitor_status(self) -> dict:
        payload = self.status_payload()
        state = payload["state"]
        return {
            "enabled": payload["enabled"],
            "state": state,
            "reason": visitor_public_state_reason(state),
            "storage_state": payload["storage_state"],
            "deployment_enabled": payload["deployment_enabled"],
            "deploy_enabled": payload["deploy_enabled"],
            "support_email": self.config.support_email,
            "server_time": payload["server_time"],
            "sse": payload["sse"],
            **self.attachment_status_fields(),
            **self.identity_status_fields(),
        }

    async def create_visitor_session(
        self,
        *,
        user_agent_hash: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        self.check_business_gate()
        self.check_write_storage(incoming=512)

        def precheck(conn=None):
            self.check_business_gate(conn)
            self.check_write_storage(incoming=512)

        def fn(conn):
            result = store.create_visitor_session_tx(
                conn,
                session_ttl_seconds=self.config.session_ttl_seconds,
                user_agent_hash=user_agent_hash,
                ip_hash=ip_hash,
            )
            result["_wake"] = {
                "agent": True,
                "visitor": False,
                "conversation_id": None,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
        )

    async def visitor_session_info(self, token_hash_value: str) -> dict:
        return await self._read(
            lambda conn: store.fetch_visitor_session_info(
                conn, token_hash_value=token_hash_value
            )
        )

    async def current_db_epoch(self) -> str:
        return await self._read(
            lambda conn: conn.execute(
                "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
            ).fetchone()[0]
        )

    async def create_conversation(
        self,
        *,
        token_hash_value: str,
        client_request_id: str | None,
        request_id: str | None = None,
        session_id: str | None = None,
        visitor_id: str | None = None,
    ) -> dict:
        def precheck(conn=None):
            self._visitor_precheck(token_hash_value)(conn)

        def fn(conn):
            session, err = store.fetch_session_by_token(conn, token_hash_value, now=time.time())
            if session is None:
                raise ChatError(401, "SESSION_INVALID", "访客会话无效")
            token = session["visitor_id"]
            _ = token
            result = store.create_conversation_tx(
                conn,
                visitor_id=session["visitor_id"],
                session_id=session["id"],
                client_request_id=client_request_id,
                identity_level=session["identity_level"],
                verified_subject_hash=session["verified_subject_hash"],
                state_guard=self._state_guard,
                storage_guard=lambda: self._storage_guard(),
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": result["conversation"]["id"],
                "visitor_id": session["visitor_id"],
                "session_id": session["id"],
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(session_id,) if session_id else (),
            user_ids=(visitor_id,) if visitor_id else (),
        )

    async def visitor_snapshot(
        self,
        *,
        token_hash_value: str,
        conversation_id: str,
        snapshot_public_seq: int | None = None,
        before_public_seq: int | None = None,
        limit: int = 50,
    ) -> dict:
        self.check_business_gate()
        if snapshot_public_seq is not None:
            snapshot_public_seq = validate_bounded_int(
                snapshot_public_seq, "snapshot_public_seq"
            )
        if before_public_seq is not None:
            before_public_seq = validate_bounded_int(
                before_public_seq, "before_public_seq"
            )
        return await self._read(
            lambda conn: store.fetch_visitor_snapshot(
                conn,
                token_hash_value=token_hash_value,
                conversation_id=conversation_id,
                snapshot_public_seq=snapshot_public_seq,
                before_public_seq=before_public_seq,
                limit=limit,
            )
        )

    async def visitor_messages(
        self,
        *,
        token_hash_value: str,
        conversation_id: str,
        after_seq: int,
        db_epoch: str | None,
        limit: int = 50,
    ) -> dict:
        self.check_business_gate()
        after_seq = validate_bounded_int(after_seq, "after_seq")
        return await self._read(
            lambda conn: store.fetch_visitor_messages(
                conn,
                token_hash_value=token_hash_value,
                conversation_id=conversation_id,
                after_seq=after_seq,
                db_epoch=db_epoch,
                limit=limit,
            )
        )

    async def visitor_send_message(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        session_expires_at: int,
        conversation_id: str,
        client_msg_id: str,
        body: str,
        attachment_ids: list[str] | tuple[str, ...] = (),
        request_id: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        if attachment_ids and not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        def precheck(conn=None):
            if int(session_expires_at) <= int(time.time()):
                raise ChatError(401, "SESSION_INVALID", "访客会话已过期")
            self._visitor_precheck(token_hash_value, conversation_id)(conn)

        def fn(conn):
            result = store.visitor_send_message_tx(
                conn,
                conversation_id=conversation_id,
                visitor_id=visitor_id,
                session_id=session_id,
                client_msg_id=client_msg_id,
                body=body,
                attachment_ids=list(attachment_ids or ()),
                max_attachments=int(self.config.r2_max_attachments_per_message),
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
                ip_hash=ip_hash,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
                "visitor_id": visitor_id,
                "session_id": session_id,
                "cursor_hint": result.get("public_seq"),
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )

    async def visitor_read(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        conversation_id: str,
        last_public_seq: int,
        session_id: str | None = None,
    ) -> dict:
        last_public_seq = validate_bounded_int(last_public_seq, "last_public_seq")
        def precheck(conn=None):
            self._visitor_precheck(token_hash_value, conversation_id)(conn)

        def fn(conn):
            result = store.update_visitor_read_tx(
                conn,
                conversation_id=conversation_id,
                visitor_id=visitor_id,
                last_public_seq=last_public_seq,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
            )
            result["_wake"] = {"agent": False, "visitor": False, "conversation_id": conversation_id}
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(session_id,) if session_id else (),
            user_ids=(visitor_id,),
        )

    async def visitor_close(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        conversation_id: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        def precheck(conn=None):
            self._visitor_precheck(token_hash_value, conversation_id)(conn)

        def fn(conn):
            result = store.close_conversation_tx(
                conn,
                conversation_id=conversation_id,
                actor_type="visitor",
                actor_id=visitor_id,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
                ip_hash=ip_hash,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
                "visitor_id": visitor_id,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(session_id,) if session_id else (),
            user_ids=(visitor_id,),
        )

    # ------------------------------------------------------------------
    # Phase 2B visitor identity verification
    # ------------------------------------------------------------------

    def _require_identity_enabled(self) -> None:
        if not bool(getattr(self.config, "identity_verification_enabled", False)):
            raise ChatError(
                501, "IDENTITY_VERIFICATION_NOT_ENABLED", "身份验证尚未启用"
            )

    def _require_shopify_identity_enabled(self) -> None:
        self._require_identity_enabled()
        if not bool(getattr(self.config, "shopify_identity_enabled", False)):
            raise ChatError(
                501, "IDENTITY_VERIFICATION_NOT_ENABLED", "身份验证尚未启用"
            )

    @staticmethod
    def _normalize_email_or_422(raw) -> str:
        try:
            return normalize_email(raw)
        except (ValueError, TypeError) as exc:
            raise ChatError(422, "VALIDATION_ERROR", "邮箱格式非法") from exc

    def _session_identity_precheck(
        self,
        token_hash_value: str,
        session_id: str,
        visitor_id: str,
    ):
        def check(conn: sqlite3.Connection | None = None) -> None:
            self.check_business_gate(conn)
            self.check_write_storage(incoming=512)
            own = conn is None
            if own:
                conn = self.db.connect()
            try:
                session, _ = store.fetch_session_by_token(
                    conn, token_hash_value, now=time.time()
                )
                if (
                    session is None
                    or session["id"] != session_id
                    or session["visitor_id"] != visitor_id
                ):
                    raise ChatError(401, "SESSION_INVALID", "访客会话无效")
                if self.revocations.is_session_revoked(
                    session["visitor_id"],
                    session["id"],
                    int(session["expires_at"]) - 43200,
                ):
                    raise ChatError(401, "SESSION_INVALID", "访客会话已吊销")
            finally:
                if own:
                    conn.close()

        return check

    def _internal_session_precheck(self, visitor_id: str, session_id: str):
        def check(conn: sqlite3.Connection | None = None) -> None:
            self.check_business_gate(conn)
            self.check_write_storage(incoming=512)
            own = conn is None
            if own:
                conn = self.db.connect()
            try:
                row = conn.execute(
                    "SELECT s.id, s.visitor_id, s.revoked_at, s.expires_at, "
                    "v.disabled_at AS visitor_disabled_at "
                    "FROM chat_sessions s JOIN chat_visitors v ON v.id=s.visitor_id "
                    "WHERE s.id=? AND s.visitor_id=?",
                    (session_id, visitor_id),
                ).fetchone()
                if (
                    row is None
                    or row["revoked_at"] is not None
                    or int(row["expires_at"]) <= int(time.time())
                    or row["visitor_disabled_at"] is not None
                ):
                    raise ChatError(401, "SESSION_INVALID", "访客会话无效")
            finally:
                if own:
                    conn.close()

        return check

    def _close_visitor_streams_after_identity_change(
        self,
        visitor_id: str,
        old_session_id: str | None,
        old_token_hash: str | None,
    ) -> int:
        candidates: list[Sub] = []
        for sub in list(self.hub.subscribers):
            if sub.kind != "visitor":
                continue
            token_hash_value = sub.extra.get("token_hash") or ""
            if (
                (visitor_id and sub.visitor_id == visitor_id)
                or (old_session_id and sub.session_id == old_session_id)
                or (old_token_hash and token_hash_value == old_token_hash)
            ):
                candidates.append(sub)
        if not candidates:
            return 0
        closed = 0
        conn = None
        try:
            conn = self.db.connect()
            for sub in candidates:
                token_hash_value = sub.extra.get("token_hash") or ""
                if (
                    (old_session_id and sub.session_id == old_session_id)
                    or (old_token_hash and token_hash_value == old_token_hash)
                ):
                    must_close = True
                else:
                    try:
                        recheck = store.fetch_visitor_recheck(
                            conn,
                            token_hash_value=token_hash_value,
                            conversation_id=sub.conversation_id or "",
                        )
                        must_close = not bool(recheck.get("valid"))
                    except Exception:
                        must_close = True
                if not must_close:
                    continue
                sub.abort("auth_expired")
                closed += 1
        finally:
            if conn is not None:
                conn.close()
        return closed

    def _make_identity_after_commit(self):
        def handler(result):
            if not isinstance(result, dict):
                return
            update = result.pop("_identity_update", None)
            result.pop("_wake", None)
            if not update:
                return
            visitor_id = update.get("visitor_id") or ""
            self._close_visitor_streams_after_identity_change(
                visitor_id,
                update.get("old_session_id"),
                update.get("old_token_hash"),
            )
            self.hub.notify_agent(reason="identity_updated", conversation_id=None)
            self.hub.notify_visitor(
                conversation_id=update.get("conversation_id"),
                visitor_id=visitor_id or None,
                reason="identity_updated",
            )

        return handler

    async def _dispatch_email_challenge_webhook(self, result: dict) -> str:
        url = str(
            getattr(self.config, "email_challenge_webhook_url", "") or ""
        ).strip()
        if not url:
            return "internal_only"
        payload = {
            "challenge_id": result["challenge_id"],
            "email": result["email"],
            "verification_token": result["verification_token"],
            "expires_at": int(result["expires_at"]),
            "purpose": "verify_email",
        }
        body = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        secret = str(
            getattr(self.config, "email_challenge_webhook_secret", "") or ""
        )
        signature = hmac.new(
            secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Chat-Webhook-Signature": signature,
        }
        try:
            client = self.email_webhook_client
            if client is not None:
                try:
                    response = await client.post(
                        url, content=body, headers=headers, timeout=5.0
                    )
                except TypeError:
                    response = await client.post(
                        url, content=body, headers=headers
                    )
            else:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(5.0),
                    trust_env=False,
                    follow_redirects=False,
                ) as default_client:
                    response = await default_client.post(
                        url, content=body, headers=headers
                    )
            status_code = int(getattr(response, "status_code", 0) or 0)
            if 200 <= status_code < 300:
                return "webhook"
            logger.warning(
                "online chat email challenge webhook returned %s", status_code
            )
            return "webhook_failed"
        except Exception:
            logger.warning(
                "online chat email challenge webhook dispatch failed",
                exc_info=True,
            )
            return "webhook_failed"

    async def create_visitor_email_challenge(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        email: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        self._require_identity_enabled()
        normalized = self._normalize_email_or_422(email)
        stamp = int(time.time())
        expires_at = stamp + int(self.config.email_challenge_ttl_sec)
        raw_token = secrets.token_urlsafe(32)
        subject_hash = compute_subject_hash(
            self.config.identity_hmac_secret, "email", normalized
        )
        precheck = self._session_identity_precheck(
            token_hash_value, session_id, visitor_id
        )

        def fn(conn):
            result = store.create_email_challenge_tx(
                conn,
                visitor_id=visitor_id,
                session_id=session_id,
                subject_hash=subject_hash,
                verification_token=raw_token,
                expires_at=expires_at,
                actor_type="visitor",
                actor_id=visitor_id,
                request_id=request_id,
                ip_hash=ip_hash,
                now=stamp,
            )
            result["email"] = normalized
            result["verification_token"] = raw_token
            return result

        result = await self.submit_write(
            fn,
            precheck=precheck,
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )
        result["delivery"] = await self._dispatch_email_challenge_webhook(result)
        return result

    async def create_internal_email_challenge(
        self,
        *,
        visitor_id: str,
        session_id: str,
        email: str,
        actor_id: str = "internal_service",
        request_id: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        self._require_identity_enabled()
        normalized = self._normalize_email_or_422(email)
        stamp = int(time.time())
        expires_at = stamp + int(self.config.email_challenge_ttl_sec)
        raw_token = secrets.token_urlsafe(32)
        subject_hash = compute_subject_hash(
            self.config.identity_hmac_secret, "email", normalized
        )
        precheck = self._internal_session_precheck(visitor_id, session_id)

        def fn(conn):
            result = store.create_email_challenge_tx(
                conn,
                visitor_id=visitor_id,
                session_id=session_id,
                subject_hash=subject_hash,
                verification_token=raw_token,
                expires_at=expires_at,
                actor_type="admin",
                actor_id=actor_id,
                request_id=request_id,
                ip_hash=ip_hash,
                now=stamp,
            )
            result["email"] = normalized
            result["verification_token"] = raw_token
            result["delivery"] = "internal"
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )

    async def verify_email_identity(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        email: str,
        verification_token: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        self._require_identity_enabled()
        normalized = self._normalize_email_or_422(email)
        if (
            not isinstance(verification_token, str)
            or not verification_token
            or len(verification_token) > 4096
        ):
            raise ChatError(403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败")
        subject_hash = compute_subject_hash(
            self.config.identity_hmac_secret, "email", normalized
        )
        precheck = self._session_identity_precheck(
            token_hash_value, session_id, visitor_id
        )

        def fn(conn):
            return store.verify_email_identity_tx(
                conn,
                visitor_id=visitor_id,
                session_id=session_id,
                subject_hash=subject_hash,
                email=normalized,
                session_ttl_seconds=self.config.session_ttl_seconds,
                verification_token=verification_token,
                request_id=request_id,
                ip_hash=ip_hash,
            )

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_identity_after_commit(),
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )

    async def verify_shopify_identity(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        assertion_token: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        self._require_shopify_identity_enabled()
        if (
            not isinstance(assertion_token, str)
            or not assertion_token
            or len(assertion_token) > 4096
        ):
            raise ChatError(403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败")
        try:
            claims = verify_shopify_assertion(
                self.config.shopify_assertion_secret,
                assertion_token,
                self.config.shopify_allowed_shops,
                now_unix=time.time() if now is None else now,
            )
        except (ValueError, TypeError) as exc:
            raise ChatError(
                403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败"
            ) from exc
        shop = claims["shop"]
        customer_id = claims["customer_id"]
        jti = claims["jti"]
        subject_hash = compute_subject_hash(
            self.config.identity_hmac_secret,
            "shopify",
            f"{shop}:{customer_id}",
        )
        verified_email = (
            claims.get("email")
            if claims.get("email_verified") is True
            else None
        )
        precheck = self._session_identity_precheck(
            token_hash_value, session_id, visitor_id
        )

        def fn(conn):
            return store.verify_shopify_identity_tx(
                conn,
                visitor_id=visitor_id,
                session_id=session_id,
                subject_hash=subject_hash,
                jti=jti,
                shop=shop,
                customer_id=customer_id,
                session_ttl_seconds=self.config.session_ttl_seconds,
                email=verified_email,
                request_id=request_id,
                ip_hash=ip_hash,
            )

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_identity_after_commit(),
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )

    # ------------------------------------------------------------------
    # Attachments (Phase 2A: Cloudflare R2 private bucket)
    # ------------------------------------------------------------------

    def _get_r2_client(self) -> R2AttachmentClient:
        if self.r2 is None:
            self.r2 = R2AttachmentClient(self.config)
        return self.r2

    def _validate_attachment_presign_input(
        self,
        *,
        filename: Any,
        mime_type: Any,
        size_bytes: Any,
        sha256: Any = None,
    ) -> tuple[str, str, int, str | None, int]:
        if not isinstance(filename, str):
            raise ChatError(422, "ATTACHMENT_FILENAME_INVALID", "文件名必须为字符串")
        if not isinstance(mime_type, str) or not is_allowed_mime_type(mime_type):
            raise ChatError(422, "ATTACHMENT_TYPE_NOT_ALLOWED", "不支持的附件类型")
        if type(size_bytes) is bool or not isinstance(size_bytes, int):
            raise ChatError(422, "ATTACHMENT_SIZE_INVALID", "附件大小必须为整数")
        if size_bytes <= 0:
            raise ChatError(422, "ATTACHMENT_SIZE_INVALID", "附件大小必须大于 0")
        if mime_type in IMAGE_MIME_TYPE_SET:
            limit = int(self.config.r2_max_image_bytes)
        elif mime_type in VIDEO_MIME_TYPE_SET:
            limit = int(self.config.r2_max_video_bytes)
        else:
            raise ChatError(422, "ATTACHMENT_TYPE_NOT_ALLOWED", "不支持的附件类型")
        if size_bytes > limit:
            raise ChatError(422, "ATTACHMENT_TOO_LARGE", "附件超过大小限制")
        digest_value: str | None = None
        if sha256 is not None:
            if (
                not isinstance(sha256, str)
                or len(sha256) != 64
                or any(ch not in "0123456789abcdefABCDEF" for ch in sha256)
            ):
                raise ChatError(422, "ATTACHMENT_SHA256_INVALID", "sha256 格式非法")
            digest_value = sha256.lower()
        return sanitize_filename(filename), mime_type, int(size_bytes), digest_value, limit

    async def _delete_r2_best_effort(self, storage_key: str) -> None:
        try:
            r2 = self._get_r2_client()
            await r2.delete_object(storage_key)
        except Exception:
            logger.warning("R2 delete failed for rejected attachment")

    async def _mark_attachment_rejected_best_effort(
        self,
        *,
        attachment_id: str,
        conversation_id: str,
        reason: str,
        actor_type: str,
        actor_id: str | None,
        precheck_fn: Callable,
        session_ids: tuple[str, ...],
        user_ids: tuple[str, ...],
        request_id: str | None,
        ip_hash: str | None,
        now: float | None,
    ) -> None:
        def reject_fn(conn):
            precheck_fn(conn)
            existing = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if existing is None or existing["status"] != "pending":
                return {"rejected": False}
            store.mark_attachment_rejected_tx(
                conn,
                attachment_id=attachment_id,
                conversation_id=conversation_id,
                reason=reason,
                actor_type=actor_type,
                actor_id=actor_id,
                pre_sql_check=lambda: precheck_fn(conn),
                request_id=request_id,
                ip_hash=ip_hash,
                now=now,
            )
            return {"rejected": True}

        try:
            await self.submit_write(
                reject_fn,
                precheck=precheck_fn,
                session_ids=session_ids,
                user_ids=user_ids,
            )
        except Exception:
            logger.warning("failed to persist rejected attachment state")

    async def visitor_presign_attachment(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        session_expires_at: int,
        conversation_id: str,
        filename: Any,
        mime_type: Any,
        size_bytes: Any,
        sha256: Any = None,
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        stamp = time.time() if now is None else float(now)
        if int(session_expires_at) <= int(stamp):
            raise ChatError(401, "SESSION_INVALID", "访客会话已过期")
        (
            clean_filename,
            clean_mime,
            clean_size,
            digest_value,
            _limit,
        ) = self._validate_attachment_presign_input(
            filename=filename,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
        )
        upload_ttl = int(self.config.r2_upload_url_ttl_sec)
        url_expires_at_ms = int(round((stamp + upload_ttl) * 1000))
        pending_expires_at_ms = int(
            round((stamp + int(self.config.r2_pending_ttl_sec)) * 1000)
        )

        def precheck(conn=None):
            if int(session_expires_at) <= int(time.time()):
                raise ChatError(401, "SESSION_INVALID", "访客会话已过期")
            self._visitor_precheck(token_hash_value, conversation_id)(conn)

        def fn(conn):
            session, _err = store.fetch_session_by_token(
                conn, token_hash_value, now=stamp
            )
            if (
                session is None
                or session["revoked_at"] is not None
                or session["id"] != session_id
                or session["visitor_id"] != visitor_id
            ):
                raise ChatError(401, "SESSION_INVALID", "访客会话无效")
            conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=? AND visitor_id=?",
                (conversation_id, visitor_id),
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            if conv["status"] != "open":
                raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
            attachment_id = new_id("att_")
            storage_key = build_storage_key(
                self.config.r2_key_prefix,
                conversation_id,
                attachment_id,
                clean_mime,
            )
            row = store.create_pending_attachment_tx(
                conn,
                attachment_id=attachment_id,
                conversation_id=conversation_id,
                uploader_type="visitor",
                uploader_id=visitor_id,
                filename=clean_filename,
                mime_type=clean_mime,
                size_bytes=clean_size,
                visibility="public",
                storage_key=storage_key,
                upload_expires_at=pending_expires_at_ms,
                sha256=digest_value,
                actor_type="visitor",
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
                ip_hash=ip_hash,
                now=stamp,
            )
            return {"row": row, "storage_key": storage_key}

        created = await self.submit_write(
            fn,
            precheck=precheck,
            session_ids=(session_id,),
            user_ids=(visitor_id,),
        )
        upload_url = self._get_r2_client().presign_put(
            created["storage_key"], clean_mime, clean_size, upload_ttl
        )
        return {
            "attachment_id": created["row"]["id"],
            "storage_backend": "r2",
            "upload_url": upload_url,
            "upload_method": "PUT",
            "required_headers": {
                "Content-Type": clean_mime,
                "Content-Length": str(clean_size),
            },
            "expires_at": url_expires_at_ms,
        }

    async def agent_presign_attachment(
        self,
        meta: dict,
        *,
        conversation_id: str,
        filename: Any,
        mime_type: Any,
        size_bytes: Any,
        visibility: str = "public",
        sha256: Any = None,
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        if visibility not in ("public", "internal"):
            raise ChatError(422, "VALIDATION_ERROR", "visibility 必须为 public 或 internal")
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        (
            clean_filename,
            clean_mime,
            clean_size,
            digest_value,
            _limit,
        ) = self._validate_attachment_presign_input(
            filename=filename,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
        )
        stamp = time.time() if now is None else float(now)
        upload_ttl = int(self.config.r2_upload_url_ttl_sec)
        url_expires_at_ms = int(round((stamp + upload_ttl) * 1000))
        pending_expires_at_ms = int(
            round((stamp + int(self.config.r2_pending_ttl_sec)) * 1000)
        )
        precheck = self._agent_precheck(meta)

        def fn(conn):
            precheck(conn)
            conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            if conv["status"] != "open":
                raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
            attachment_id = new_id("att_")
            storage_key = build_storage_key(
                self.config.r2_key_prefix,
                conversation_id,
                attachment_id,
                clean_mime,
            )
            row = store.create_pending_attachment_tx(
                conn,
                attachment_id=attachment_id,
                conversation_id=conversation_id,
                uploader_type="agent",
                uploader_id=actor["id"],
                filename=clean_filename,
                mime_type=clean_mime,
                size_bytes=clean_size,
                visibility=visibility,
                storage_key=storage_key,
                upload_expires_at=pending_expires_at_ms,
                sha256=digest_value,
                actor_type=actor_type,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
                ip_hash=ip_hash,
                now=stamp,
            )
            return {"row": row, "storage_key": storage_key}

        created = await self.submit_write(
            fn,
            precheck=precheck,
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )
        self._require_agent_session(meta)
        upload_url = self._get_r2_client().presign_put(
            created["storage_key"], clean_mime, clean_size, upload_ttl
        )
        return {
            "attachment_id": created["row"]["id"],
            "storage_backend": "r2",
            "upload_url": upload_url,
            "upload_method": "PUT",
            "required_headers": {
                "Content-Type": clean_mime,
                "Content-Length": str(clean_size),
            },
            "expires_at": url_expires_at_ms,
        }

    async def _complete_attachment_common(
        self,
        *,
        conversation_id: str,
        attachment_id: str,
        uploader_type: str,
        uploader_id: str,
        actor_type: str,
        actor_id: str | None,
        precheck_fn: Callable,
        session_ids: tuple[str, ...],
        user_ids: tuple[str, ...],
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        self._state_guard()
        self._storage_guard()
        stamp = time.time() if now is None else float(now)
        stamp_ms = int(round(stamp * 1000))

        def read_fn(conn):
            precheck_fn(conn)
            row = conn.execute(
                "SELECT * FROM chat_attachments "
                "WHERE id=? AND conversation_id=? AND uploader_type=? AND uploader_id=?",
                (attachment_id, conversation_id, uploader_type, uploader_id),
            ).fetchone()
            if row is None:
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            if row["status"] != "pending":
                raise ChatError(409, "ATTACHMENT_STATE_CONFLICT", "附件状态已变化")
            if (
                row["upload_expires_at"] is None
                or int(row["upload_expires_at"]) <= stamp_ms
            ):
                raise ChatError(409, "ATTACHMENT_EXPIRED", "附件上传已过期")
            conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            if conv["status"] != "open":
                raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
            return store._attachment_full(row)

        attachment = await self._read(read_fn)
        storage_key = str(attachment["storage_key"] or "")
        r2 = self._get_r2_client()

        async def reject_and_raise(
            *,
            reason: str,
            status_code: int,
            code: str,
            detail: str,
            delete_first: bool = True,
        ):
            if delete_first:
                await self._delete_r2_best_effort(storage_key)
            await self._mark_attachment_rejected_best_effort(
                attachment_id=attachment_id,
                conversation_id=conversation_id,
                reason=reason,
                actor_type=actor_type,
                actor_id=actor_id,
                precheck_fn=precheck_fn,
                session_ids=session_ids,
                user_ids=user_ids,
                request_id=request_id,
                ip_hash=ip_hash,
                now=now,
            )
            raise ChatError(status_code, code, detail)

        head = await r2.head_object(storage_key)
        if head.get("network_error") or head.get("status_code") is None:
            raise ChatError(
                503, "ATTACHMENT_STORAGE_UNAVAILABLE", "附件存储暂时不可用"
            )
        if not head.get("exists"):
            await reject_and_raise(
                reason="upload_missing",
                status_code=404,
                code="ATTACHMENT_UPLOAD_MISSING",
                detail="附件尚未上传",
                delete_first=True,
            )
        actual_size = head.get("content_length")
        if actual_size is None or int(actual_size) != int(attachment["size_bytes"]):
            await reject_and_raise(
                reason="size_mismatch",
                status_code=422,
                code="ATTACHMENT_SIZE_MISMATCH",
                detail="附件大小与声明不一致",
            )
        try:
            head_bytes = await r2.read_head_bytes(storage_key, 32)
        except R2StorageUnavailable:
            raise ChatError(
                503, "ATTACHMENT_STORAGE_UNAVAILABLE", "附件存储暂时不可用"
            )
        if head_bytes is None or not verify_magic_bytes(
            attachment["mime_type"], head_bytes
        ):
            await reject_and_raise(
                reason="content_mismatch",
                status_code=422,
                code="ATTACHMENT_CONTENT_MISMATCH",
                detail="附件内容与声明类型不一致",
            )

        def ready_fn(conn):
            precheck_fn(conn)
            self._state_guard()
            self._storage_guard()
            current = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if current is None or current["status"] != "pending":
                raise ChatError(409, "ATTACHMENT_STATE_CONFLICT", "附件状态已变化")
            conv = conn.execute(
                "SELECT id, status FROM chat_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            if conv["status"] != "open":
                raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
            effective_now_ms = int(
                round((float(now) if now is not None else time.time()) * 1000)
            )
            if (
                current["upload_expires_at"] is None
                or int(current["upload_expires_at"]) <= effective_now_ms
            ):
                raise ChatError(409, "ATTACHMENT_EXPIRED", "附件上传已过期")
            return store.mark_attachment_ready_tx(
                conn,
                attachment_id=attachment_id,
                conversation_id=conversation_id,
                uploader_type=uploader_type,
                uploader_id=uploader_id,
                actor_type=actor_type,
                actor_id=actor_id,
                pre_sql_check=lambda: precheck_fn(conn),
                request_id=request_id,
                ip_hash=ip_hash,
                now=now,
            )

        ready = await self.submit_write(
            ready_fn,
            precheck=precheck_fn,
            session_ids=session_ids,
            user_ids=user_ids,
        )
        return store.attachment_metadata(ready)

    async def visitor_complete_attachment(
        self,
        *,
        token_hash_value: str,
        visitor_id: str,
        session_id: str,
        session_expires_at: int,
        conversation_id: str,
        attachment_id: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        stamp = time.time() if now is None else float(now)
        if int(session_expires_at) <= int(stamp):
            raise ChatError(401, "SESSION_INVALID", "访客会话已过期")

        def precheck_fn(conn=None):
            if int(session_expires_at) <= int(time.time()):
                raise ChatError(401, "SESSION_INVALID", "访客会话已过期")
            self._visitor_precheck(token_hash_value, conversation_id)(conn)

        return await self._complete_attachment_common(
            conversation_id=conversation_id,
            attachment_id=attachment_id,
            uploader_type="visitor",
            uploader_id=visitor_id,
            actor_type="visitor",
            actor_id=visitor_id,
            precheck_fn=precheck_fn,
            session_ids=(session_id,),
            user_ids=(visitor_id,),
            request_id=request_id,
            ip_hash=ip_hash,
            now=now,
        )

    async def agent_complete_attachment(
        self,
        meta: dict,
        *,
        conversation_id: str,
        attachment_id: str,
        request_id: str | None = None,
        ip_hash: str | None = None,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        precheck_fn = self._agent_precheck(meta)
        result = await self._complete_attachment_common(
            conversation_id=conversation_id,
            attachment_id=attachment_id,
            uploader_type="agent",
            uploader_id=actor["id"],
            actor_type=actor_type,
            actor_id=actor["id"],
            precheck_fn=precheck_fn,
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
            request_id=request_id,
            ip_hash=ip_hash,
            now=now,
        )
        self._require_agent_session(meta)
        return result

    async def visitor_attachment_url(
        self,
        *,
        token_hash_value: str,
        conversation_id: str,
        attachment_id: str,
        download: bool = False,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        self.check_business_gate()
        stamp = time.time() if now is None else float(now)

        def read_fn(conn):
            session, _err = store.fetch_session_by_token(
                conn, token_hash_value, now=stamp
            )
            if session is None:
                raise ChatError(401, "SESSION_INVALID", "访客会话无效")
            conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if (
                conv is None
                or conv["visitor_id"] != session["visitor_id"]
                or not visitor_can_access(dict(session), dict(conv))
            ):
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=? AND conversation_id=?",
                (attachment_id, conversation_id),
            ).fetchone()
            if row is None or row["visibility"] != "public" or row["status"] != "ready":
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            visitor_id = session["visitor_id"]
            allowed = row["message_id"] is not None or (
                row["uploader_type"] == "visitor"
                and row["uploader_id"] == visitor_id
            )
            if not allowed:
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            return store._attachment_full(row)

        attachment = await self._read(read_fn)
        ttl = int(self.config.r2_download_url_ttl_sec)
        url = self._get_r2_client().presign_get(
            attachment["storage_key"],
            attachment["filename"],
            attachment["mime_type"],
            ttl,
            download=bool(download),
        )
        return {
            "attachment_id": attachment["id"],
            "url": url,
            "expires_at": int(round((stamp + ttl) * 1000)),
            "mime_type": attachment["mime_type"],
            "filename": attachment["filename"],
            "size_bytes": int(attachment["size_bytes"]),
        }

    async def agent_attachment_url(
        self,
        meta: dict,
        *,
        conversation_id: str,
        attachment_id: str,
        download: bool = False,
        now: float | None = None,
    ) -> dict:
        if not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        self.check_business_gate()
        self._require_agent_session(meta)
        stamp = time.time() if now is None else float(now)

        def read_fn(conn):
            conv = conn.execute(
                "SELECT id FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=? AND conversation_id=?",
                (attachment_id, conversation_id),
            ).fetchone()
            if row is None or row["status"] != "ready":
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            return store._attachment_full(row)

        attachment = await self._read(read_fn)
        self._require_agent_session(meta)
        ttl = int(self.config.r2_download_url_ttl_sec)
        url = self._get_r2_client().presign_get(
            attachment["storage_key"],
            attachment["filename"],
            attachment["mime_type"],
            ttl,
            download=bool(download),
        )
        self._require_agent_session(meta)
        return {
            "attachment_id": attachment["id"],
            "url": url,
            "expires_at": int(round((stamp + ttl) * 1000)),
            "mime_type": attachment["mime_type"],
            "filename": attachment["filename"],
            "size_bytes": int(attachment["size_bytes"]),
        }

    async def purge_expired_pending_attachments(
        self,
        *,
        now: float | None = None,
        limit: int = 100,
    ) -> dict:
        stamp = time.time() if now is None else float(now)
        expired = await self._read(
            lambda conn: store.fetch_expired_pending_attachments(
                conn, now=stamp, limit=limit
            )
        )
        if not expired:
            return {"scanned": 0, "deleted": 0, "deleted_ids": []}
        r2 = self.r2
        if r2 is None:
            try:
                r2 = self._get_r2_client()
            except Exception:
                r2 = None
        for row in expired:
            storage_key = row.get("storage_key")
            if r2 is not None and storage_key:
                try:
                    await r2.delete_object(str(storage_key))
                except Exception:
                    logger.warning("R2 delete failed during pending attachment purge")
        ids = [str(row["id"]) for row in expired]
        result = await self.submit_write(
            lambda conn: store.mark_attachments_deleted_tx(
                conn, ids, now=stamp
            )
        )
        return {"scanned": len(expired), **result}

    async def purge_expired_identity_challenges(
        self,
        *,
        now: float | None = None,
        grace_sec: int = 60,
        limit: int = 200,
    ) -> dict:
        def fn(conn):
            return store.purge_expired_identity_challenges_tx(
                conn,
                now=now,
                grace_sec=grace_sec,
                limit=limit,
            )

        return await self.submit_write(fn)

    # ------------------------------------------------------------------
    # Agent operations
    # ------------------------------------------------------------------

    async def agent_status(self, meta: dict) -> dict:
        self.check_business_gate()
        self._require_agent_session(meta)
        agent = meta["actor"]
        counts = await self._read(lambda conn: store.team_counts(conn, agent["id"]))
        self._require_agent_session(meta)
        payload = self.status_payload()
        return {
            "enabled": payload["enabled"],
            "state": payload["state"],
            "reason": payload["reason"],
            "deploy_enabled": payload["deployment_enabled"],
            "me": self._public_actor(agent),
            "counts": counts,
            "sse": payload["sse"],
            **self.attachment_status_fields(),
        }

    @staticmethod
    def _public_actor(actor: dict) -> dict:
        return {
            "id": actor["id"],
            "username": actor["username"],
            "name": actor.get("name") or actor["username"],
            "role": actor["role"],
        }

    async def agent_bootstrap(
        self,
        meta: dict,
        *,
        view: str = "unassigned",
        limit: int = 50,
    ) -> dict:
        self.check_business_gate()
        self._require_agent_session(meta)
        agent = meta["actor"]
        data = await self._read(
            lambda conn: store.fetch_agent_bootstrap(
                conn, agent_id=agent["id"], view=view, limit=limit, offset=0
            )
        )
        self._require_agent_session(meta)
        payload = self.status_payload()
        data.update(
            {
                "state": payload["state"],
                "me": self._public_actor(agent),
            }
        )
        return data

    async def agent_conversations(
        self,
        meta: dict,
        *,
        view: str = "unassigned",
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict:
        self.check_business_gate()
        self._require_agent_session(meta)
        offset = 0
        if cursor not in (None, ""):
            try:
                offset = int(cursor)
                if offset < 0 or offset > 2**62:
                    raise ValueError
            except (TypeError, ValueError):
                raise ChatError(422, "VALIDATION_ERROR", "cursor 非法")
        agent = meta["actor"]
        data = await self._read(
            lambda conn: store.fetch_agent_conversations(
                conn, agent_id=agent["id"], view=view, limit=limit, offset=offset
            )
        )
        self._require_agent_session(meta)
        return data

    async def agent_conversation_detail(
        self,
        meta: dict,
        *,
        conversation_id: str,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = 50,
    ) -> dict:
        self.check_business_gate()
        self._require_agent_session(meta)
        if before_seq is not None:
            before_seq = validate_bounded_int(before_seq, "before_seq")
        if after_seq is not None:
            after_seq = validate_bounded_int(after_seq, "after_seq")
        agent = meta["actor"]
        data = await self._read(
            lambda conn: store.fetch_agent_conversation_detail(
                conn,
                conversation_id=conversation_id,
                agent_id=agent["id"],
                before_seq=before_seq,
                after_seq=after_seq,
                limit=limit,
            )
        )
        self._require_agent_session(meta)
        return data

    async def agent_send_message(
        self,
        meta: dict,
        *,
        conversation_id: str,
        client_msg_id: str,
        body: str,
        visibility: str,
        expected_version: int,
        attachment_ids: list[str] | tuple[str, ...] = (),
        request_id: str | None = None,
        ip_hash: str | None = None,
    ) -> dict:
        if attachment_ids and not getattr(self.config, "attachments_enabled", False):
            raise ChatError(410, "ATTACHMENTS_DISABLED", "附件功能暂未开放")
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        expected_version = validate_bounded_int(expected_version, "expected_version")
        precheck = self._agent_precheck(meta)

        def fn(conn):
            result = store.agent_send_message_tx(
                conn,
                conversation_id=conversation_id,
                agent_id=actor["id"],
                agent_username=actor["username"],
                client_msg_id=client_msg_id,
                body=body,
                visibility=visibility,
                expected_version=expected_version,
                attachment_ids=list(attachment_ids or ()),
                max_attachments=int(self.config.r2_max_attachments_per_message),
                actor_type=actor_type,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
                ip_hash=ip_hash,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
                "cursor_hint": result.get("public_seq"),
            }
            return result

        def precheck_only(conn=None):
            precheck(conn)

        result = await self.submit_write(
            fn,
            precheck=precheck_only,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )
        return result

    async def agent_read(
        self,
        meta: dict,
        *,
        conversation_id: str,
        last_read_seq: int,
    ) -> dict:
        last_read_seq = validate_bounded_int(last_read_seq, "last_read_seq")
        agent = meta["actor"]
        precheck = self._agent_precheck(meta)

        def fn(conn):
            result = store.update_agent_read_tx(
                conn,
                conversation_id=conversation_id,
                agent_id=agent["id"],
                last_read_seq=last_read_seq,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
            )
            result["_wake"] = {"agent": False, "visitor": False, "conversation_id": conversation_id}
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(agent["id"],),
        )

    async def agent_claim(
        self,
        meta: dict,
        *,
        conversation_id: str,
        expected_version: int | None,
        request_id: str | None = None,
    ) -> dict:
        if expected_version is not None:
            expected_version = validate_bounded_int(
                expected_version, "expected_version"
            )
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        precheck = self._agent_precheck(meta)

        def fn(conn):
            result = store.claim_conversation_tx(
                conn,
                conversation_id=conversation_id,
                agent_id=actor["id"],
                agent_username=actor["username"],
                expected_version=expected_version,
                actor_type=actor_type,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )

    async def agent_release(
        self,
        meta: dict,
        *,
        conversation_id: str,
        expected_version: int | None,
        request_id: str | None = None,
    ) -> dict:
        if expected_version is not None:
            expected_version = validate_bounded_int(
                expected_version, "expected_version"
            )
        actor = meta["actor"]
        precheck = self._agent_precheck(meta)

        def fn(conn):
            result = store.release_conversation_tx(
                conn,
                conversation_id=conversation_id,
                actor_id=actor["id"],
                actor_role=actor["role"],
                expected_version=expected_version,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )

    async def agent_transfer(
        self,
        meta: dict,
        *,
        conversation_id: str,
        to_agent_id: str,
        expected_version: int,
        reason: str = "",
        request_id: str | None = None,
    ) -> dict:
        expected_version = validate_bounded_int(expected_version, "expected_version")
        actor = meta["actor"]
        started = time.time()
        # Revalidate initiator before any network await.
        self._agent_precheck(meta)(None)
        pre = await self._read(
            lambda conn: conn.execute(
                "SELECT status, assigned_agent_id FROM chat_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
        )
        if pre is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if pre["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        if pre["assigned_agent_id"] != actor["id"] and actor["role"] != "admin":
            raise ChatError(403, "FORBIDDEN", "仅当前认领人或管理员可转交")
        target = await self.workbench.get_user(to_agent_id)
        target_username = target.get("username") or target.get("name")
        # After the last await and before entering the single writer thread,
        # recheck initiator + real-time target revocation.
        self._agent_precheck(
            meta, target_id=to_agent_id, target_since=started
        )(None)
        if not target.get("active") or target.get("role") not in ("staff", "admin"):
            raise ChatError(422, "INVALID_TARGET", "目标客服不可用")
        precheck = self._agent_precheck(
            meta, target_id=to_agent_id, target_since=started
        )

        def fn(conn):
            result = store.transfer_conversation_tx(
                conn,
                conversation_id=conversation_id,
                actor_id=actor["id"],
                actor_role=actor["role"],
                to_agent_id=to_agent_id,
                to_agent_username=target_username,
                expected_version=expected_version,
                reason=reason,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"], to_agent_id),
        )

    async def agent_status_change(
        self,
        meta: dict,
        *,
        conversation_id: str,
        status: str,
        expected_version: int,
        request_id: str | None = None,
    ) -> dict:
        if status == "closed":
            return await self.agent_close(
                meta,
                conversation_id=conversation_id,
                expected_version=expected_version,
                request_id=request_id,
            )
        if status == "open":
            return await self.agent_reopen(
                meta,
                conversation_id=conversation_id,
                expected_version=expected_version,
                request_id=request_id,
            )
        raise ChatError(422, "VALIDATION_ERROR", "status 必须为 closed 或 open")

    async def agent_close(
        self,
        meta: dict,
        *,
        conversation_id: str,
        expected_version: int,
        request_id: str | None = None,
    ) -> dict:
        expected_version = validate_bounded_int(expected_version, "expected_version")
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        precheck = self._agent_precheck(meta)

        def fn(conn):
            conv = conn.execute(
                "SELECT assigned_agent_id, status, visitor_id FROM chat_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if conv is None:
                raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
            if conv["status"] == "closed":
                result = store.close_conversation_tx(
                    conn,
                    conversation_id=conversation_id,
                    actor_type=actor_type,
                    actor_id=actor["id"],
                    expected_version=None,
                    state_guard=self._state_guard,
                    storage_guard=self._storage_guard,
                    pre_sql_check=lambda: precheck(conn),
                    request_id=request_id,
                )
            else:
                if (
                    conv["assigned_agent_id"] != actor["id"]
                    and actor["role"] != "admin"
                ):
                    raise ChatError(
                        403, "FORBIDDEN", "仅当前认领人或管理员可关闭会话"
                    )
                result = store.close_conversation_tx(
                    conn,
                    conversation_id=conversation_id,
                    actor_type=actor_type,
                    actor_id=actor["id"],
                    expected_version=expected_version,
                    state_guard=self._state_guard,
                    storage_guard=self._storage_guard,
                    pre_sql_check=lambda: precheck(conn),
                    request_id=request_id,
                )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
                "visitor_id": conv["visitor_id"],
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )

    async def agent_reopen(
        self,
        meta: dict,
        *,
        conversation_id: str,
        expected_version: int,
        request_id: str | None = None,
    ) -> dict:
        expected_version = validate_bounded_int(expected_version, "expected_version")
        actor = meta["actor"]
        actor_type = "admin" if actor["role"] == "admin" else "agent"
        precheck = self._agent_precheck(meta)

        def fn(conn):
            conv = conn.execute(
                "SELECT visitor_id FROM chat_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            result = store.reopen_conversation_tx(
                conn,
                conversation_id=conversation_id,
                actor_type=actor_type,
                actor_id=actor["id"],
                expected_version=expected_version,
                state_guard=self._state_guard,
                storage_guard=self._storage_guard,
                pre_sql_check=lambda: precheck(conn),
                request_id=request_id,
            )
            result["_wake"] = {
                "agent": bool(result.get("wake_agent")),
                "visitor": bool(result.get("wake_visitor")),
                "conversation_id": conversation_id,
                "visitor_id": conv["visitor_id"] if conv else None,
            }
            return result

        return await self.submit_write(
            fn,
            precheck=precheck,
            after_commit=self._make_wake_handler(),
            session_ids=(meta["session_id"],),
            user_ids=(actor["id"],),
        )

    def _make_wake_handler(self):
        def handler(result):
            if not isinstance(result, dict):
                return
            wake = result.pop("_wake", None)
            result.pop("wake_agent", None)
            result.pop("wake_visitor", None)
            if not wake:
                return
            conv_id = wake.get("conversation_id")
            cursor_hint = wake.get("cursor_hint")
            if wake.get("agent"):
                self.hub.notify_agent(
                    cursor_hint=cursor_hint,
                    reason="commit",
                    conversation_id=None,
                )
            if wake.get("visitor"):
                self.hub.notify_visitor(
                    conversation_id=conv_id,
                    visitor_id=wake.get("visitor_id"),
                    session_id=wake.get("session_id"),
                    cursor_hint=cursor_hint,
                    reason="commit",
                )
            return result

        return handler

    # ------------------------------------------------------------------
    # Runtime control plane
    # ------------------------------------------------------------------

    def _control_plane_precheck(
        self,
        actor_id: str,
        actor_session_id: str,
        actor_session_issued_at: float,
        actor_session_expires_at: float,
    ) -> None:
        if not bool(self.config.chat_api_online_chat_enabled):
            raise ChatError(403, "DEPLOYMENT_DISABLED", "部署硬开关未开启")
        if not self.gate_cache.confirmed_once:
            raise ChatError(403, "DEPLOYMENT_DISABLED", "对端部署硬开关尚未确认开启")
        if self.gate_cache.last_observed_enabled is not True:
            raise ChatError(403, "DEPLOYMENT_DISABLED", "对端部署硬开关未开启")
        if (
            not isinstance(actor_id, str)
            or not actor_id.strip()
            or len(actor_id) > 128
            or any(ord(ch) < 32 for ch in actor_id)
        ):
            raise ChatError(422, "VALIDATION_ERROR", "actor_id 非法")
        if (
            not isinstance(actor_session_id, str)
            or not actor_session_id.strip()
            or len(actor_session_id) > 128
            or any(ord(ch) < 32 for ch in actor_session_id)
        ):
            raise ChatError(422, "VALIDATION_ERROR", "actor_session_id 非法")
        try:
            issued_at = float(actor_session_issued_at)
            expires_at = float(actor_session_expires_at)
        except (TypeError, ValueError) as exc:
            raise ChatError(422, "VALIDATION_ERROR", "actor session 时间非法") from exc
        if expires_at <= time.time():
            raise ChatError(401, "SESSION_INVALID", "工作台会话已过期")
        if self.revocations.is_session_revoked(
            actor_id, actor_session_id, issued_at
        ):
            raise ChatError(401, "SESSION_INVALID", "工作台会话已吊销")

    async def update_runtime_state(
        self,
        *,
        mode: str,
        reason: str,
        actor_id: str,
        actor_session_id: str,
        actor_session_issued_at: float,
        actor_session_expires_at: float,
        request_id: str | None = None,
    ) -> dict:
        if mode not in ("online", "offline_message", "degraded", "disabled"):
            raise ChatError(422, "VALIDATION_ERROR", "mode 非法")
        self._control_plane_precheck(
            actor_id,
            actor_session_id,
            actor_session_issued_at,
            actor_session_expires_at,
        )

        def precheck(conn=None):
            _ = conn
            self._control_plane_precheck(
                actor_id,
                actor_session_id,
                actor_session_issued_at,
                actor_session_expires_at,
            )

        def fn(conn):
            precheck(conn)
            row = conn.execute(
                "SELECT mode, reason FROM chat_runtime_state WHERE id=1"
            ).fetchone()
            old_mode = row["mode"] if row else None
            stamp = store.now_ts()
            conn.execute(
                "UPDATE chat_runtime_state SET mode=?, reason=?, updated_by=?, updated_at=? WHERE id=1",
                (mode, reason or "", actor_id, stamp),
            )
            event_id = store.insert_event(
                conn,
                "state.changed",
                actor_type="admin",
                actor_id=actor_id,
                payload={
                    "state": mode,
                    "mode": mode,
                    "reason": reason or "",
                    "previous_mode": old_mode,
                },
                now=stamp,
            )
            store.insert_audit(
                conn,
                actor_type="admin",
                actor_id=actor_id,
                action="state.changed",
                target_type="runtime_state",
                target_id="1",
                details={"mode": mode, "reason": reason or "", "previous_mode": old_mode},
                request_id=request_id,
                now=stamp,
            )
            return {
                "enabled": mode in ("online", "offline_message"),
                "state": mode,
                "reason": reason or "",
                "deployment_enabled": True,
                "event_id": event_id,
                "_wake": {"agent": True, "visitor": True, "control": True},
            }

        result = await self.submit_write(
            fn, precheck=precheck, after_commit=self._make_state_wake_handler()
        )
        return result

    def _make_state_wake_handler(self):
        def handler(result):
            state = result.get("state") if isinstance(result, dict) else None
            if isinstance(result, dict):
                result.pop("_wake", None)
            if state in ("disabled", "degraded"):
                # Immediately abort/cancel every active stream so a send
                # blocked in flight cannot keep delivering business frames.
                self.hub.close_all_streams("state_changed")
            else:
                self.hub.notify_all(
                    reason="state.changed",
                    control=StreamWake(kind="control", reason="state.changed"),
                )

        return handler

    async def set_runtime_state(
        self,
        *,
        mode: str,
        reason: str,
        actor_id: str,
        actor_session_id: str,
        actor_session_issued_at: float,
        actor_session_expires_at: float,
        request_id: str | None = None,
    ) -> dict:
        return await self.update_runtime_state(
            mode=mode,
            reason=reason,
            actor_id=actor_id,
            actor_session_id=actor_session_id,
            actor_session_issued_at=actor_session_issued_at,
            actor_session_expires_at=actor_session_expires_at,
            request_id=request_id,
        )

    async def apply_revocations(
        self,
        *,
        session_ids: list[str] | None = None,
        user_id: str | None = None,
        revoked_at: float | None = None,
        reason: str = "",
        revoke_user: bool = False,
    ) -> dict:
        ts = float(time.time() if revoked_at is None else revoked_at)
        clean_sessions = [str(sid) for sid in (session_ids or []) if sid]
        if clean_sessions:
            for sid in clean_sessions:
                self.revocations.record_revoked_session(sid, ts)
        should_revoke_user = bool(user_id) and (
            bool(revoke_user) or reason in ("account_updated", "password_changed")
        )
        if should_revoke_user:
            self.revocations.record_revoked_user_before(str(user_id), ts)
        closed = self.hub.close_agent_streams(
            "auth_expired",
            predicate=lambda sub: self.revocations.is_session_revoked(
                sub.user_id or "",
                sub.session_id or "",
                sub.session_issued_at or 0.0,
            ),
        )
        if closed:
            self.hub.notify_agent(reason="revocation")
        return {"closed": closed}

    # ------------------------------------------------------------------
    # SSE fetch/drain/stream
    # ------------------------------------------------------------------

    async def fetch_stream_page(self, sub: Sub, cursor: int, limit: int) -> dict:
        if sub.kind == "visitor":
            token_hash_value = sub.extra.get("token_hash") or ""
            return await self._read(
                lambda conn: store.fetch_visitor_stream_page(
                    conn,
                    token_hash_value=token_hash_value,
                    conversation_id=sub.conversation_id or "",
                    client_db_epoch=sub.db_epoch,
                    cursor=cursor,
                    limit=limit,
                )
            )
        return await self._read(
            lambda conn: store.fetch_agent_stream_page(
                conn,
                cursor=cursor,
                client_db_epoch=sub.db_epoch,
                limit=limit,
            )
        )

    def build_stream_frame(self, sub: Sub, record: dict) -> bytes:
        max_bytes = int(self.config.sse_max_frame_bytes)
        if sub.kind == "visitor":
            payload = {
                "conversation_id": sub.conversation_id,
                "public_seq": record["public_seq"],
                "message": record,
            }
            frame = _sse_event("message.created", payload, event_id=record["public_seq"])
            if len(frame) > max_bytes:
                slim = {
                    "conversation_id": sub.conversation_id,
                    "public_seq": record["public_seq"],
                    "message": {
                        "id": record["id"],
                        "public_seq": record["public_seq"],
                        "sender_type": record["sender_type"],
                        "created_at": record.get("created_at"),
                        "truncated": True,
                    },
                }
                frame = _sse_event("message.created", slim, event_id=record["public_seq"])
            return frame
        event_type = record["event_type"]
        data = dict(record.get("data") or record.get("payload") or {})
        data.setdefault("event_id", record["event_id"])
        data.setdefault("event_type", event_type)
        if data.get("conversation_id") is None and record.get("conversation_id"):
            data["conversation_id"] = record["conversation_id"]
        frame = _sse_event(event_type, data, event_id=record["event_id"])
        if len(frame) > max_bytes:
            slim = {
                "event_id": record["event_id"],
                "event_type": event_type,
                "conversation_id": record.get("conversation_id"),
                "message_id": record.get("message_id"),
                "visibility": record.get("visibility"),
                "truncated": True,
            }
            frame = _sse_event(event_type, slim, event_id=record["event_id"])
        return frame

    def _sub_state_allowed(self, sub: Sub) -> bool:
        return self.effective_state() in ("online", "offline_message")

    def _runtime_state_detail(self) -> tuple[str, str]:
        state = self.effective_state()
        reason = ""
        try:
            reason = str(self._runtime_state_row().get("reason") or "")
        except Exception:
            reason = ""
        return state, reason

    async def _reconcile_stream_state(self, sub: Sub) -> bool:
        current, reason = self._runtime_state_detail()
        last = sub.extra.get("_stream_state")
        if last is None:
            sub.extra["_stream_state"] = current
            last = current
        if current in ("online", "offline_message"):
            if last != current and sub.kind == "visitor":
                await emit_or_abort(
                    sub,
                    _sse_state_changed(
                        reason=visitor_public_state_reason(current), state=current
                    ),
                )
            sub.extra["_stream_state"] = current
            return True
        sub.extra["_stream_state"] = current
        sub.extra["abort_state"] = current
        sub.extra["abort_reason"] = reason or "state_changed"
        sub.abort("state_changed")
        return False

    async def _recheck_subscription(self, sub: Sub) -> bool:
        if sub.kind == "visitor":
            data = await self._read(
                lambda conn: store.fetch_visitor_recheck(
                    conn,
                    token_hash_value=sub.extra.get("token_hash") or "",
                    conversation_id=sub.conversation_id or "",
                )
            )
            if not data.get("valid"):
                sub.extra["abort_detail"] = data.get("reason") or "auth_expired"
                return False
            sub.last_ok_mono = time.monotonic()
            sub.session_expires_at = float(data.get("expires_at") or 0)
            sub.auth_deadline = compute_visitor_auth_deadline(
                sub.last_ok_mono,
                sub.session_expires_at,
                max_stale_sec=self.config.visitor_auth_max_stale_sec,
            )
            sub.deadline_updated_event.set()
            return True
        # Agent SSE: check revocation registry then call workbench-recheck.
        if self.revocations.is_session_revoked(
            sub.user_id or "",
            sub.session_id or "",
            sub.session_issued_at or 0.0,
        ):
            return False
        try:
            status, data = await self.workbench.recheck_raw(
                sub.user_id or "", sub.session_id or ""
            )
        except Exception:
            # Network failure does not renew; watchdog expires at auth_deadline.
            return True
        if status in (401, 403) or data.get("valid") is not True:
            return False
        expires_at = data.get("expires_at")
        if expires_at is None:
            return False
        self.revocations.on_agent_recheck_success(
            sub.user_id or "",
            sub.session_id or "",
            sub.session_issued_at or 0.0,
            data,
        )
        renew_agent_subscription(
            sub,
            expires_at=float(expires_at),
            max_stale_sec=self.config.auth_max_stale_sec,
        )
        return True

    async def _stream_loop(self, sub: Sub) -> None:
        hb = float(self.config.sse_heartbeat_seconds)
        recheck_interval = (
            float(self.config.visitor_recheck_interval_sec)
            if sub.kind == "visitor"
            else float(self.config.auth_recheck_interval_sec)
        )
        initial_state, _initial_reason = self._runtime_state_detail()
        sub.extra["_stream_state"] = initial_state
        if not sub.extra.get("skip_ready"):
            ready_data = {
                "db_epoch": sub.db_epoch,
                "cursor": sub.cursor,
                "state": initial_state,
            }
            await emit_or_abort(sub, _sse_ready(**ready_data))
        if sub.extra.get("pre_auth_failed"):
            sub.abort("auth_expired")
            return
        if not await self._reconcile_stream_state(sub):
            return
        if (
            sub.kind == "agent"
            and sub.session_id
            and self.revocations.is_session_revoked(
                sub.user_id or "",
                sub.session_id or "",
                sub.session_issued_at or 0.0,
            )
        ):
            sub.extra["abort_detail"] = "session_invalid"
            sub.abort("auth_expired")
            return
        next_hb = time.monotonic() + hb
        next_recheck = time.monotonic() + recheck_interval
        await drain_from_db(sub, self)
        while not sub.closed:
            if not await self._reconcile_stream_state(sub):
                return
            now = time.monotonic()
            if now >= next_recheck:
                ok = await self._recheck_subscription(sub)
                if not ok:
                    sub.abort("auth_expired")
                    return
                next_recheck = time.monotonic() + recheck_interval
            timeout = min(next_hb, next_recheck) - time.monotonic()
            if timeout <= 0:
                await drain_from_db(sub, self)
                if sub.closed:
                    return
                now = time.monotonic()
                if now >= next_hb:
                    await emit_or_abort(sub, _sse_ping())
                    next_hb = now + hb
                continue
            try:
                wake = await asyncio.wait_for(sub.queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                # Heartbeat / recheck tick always reconciles from DB first.
                await drain_from_db(sub, self)
                if sub.closed:
                    return
                if not await self._reconcile_stream_state(sub):
                    return
                now = time.monotonic()
                if now >= next_hb:
                    await emit_or_abort(sub, _sse_ping())
                    next_hb = now + hb
                continue
            if wake is None or sub.closed:
                return
            if wake.kind == "control":
                if not await self._reconcile_stream_state(sub):
                    return
                await drain_from_db(sub, self)
                continue
            await drain_from_db(sub, self)

    async def run_sse_stream(
        self,
        sub: Sub,
        send,
        *,
        receive=None,
        headers: list[tuple[bytes, bytes]],
    ):
        stream_task: asyncio.Task | None = None
        watchdog: asyncio.Task | None = None
        disconnect_task: asyncio.Task | None = None
        try:
            await send({"type": "http.response.start", "status": 200, "headers": headers})

            async def runner():
                try:
                    await self._stream_loop(sub)
                except StreamAbort as exc:
                    if sub.revoke_reason is None:
                        sub.revoke_reason = exc.reason
                except asyncio.CancelledError:
                    pass
                except Exception:
                    if sub.revoke_reason is None:
                        sub.revoke_reason = "stream_error"

            async def disconnect_watcher():
                if receive is None:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        return
                try:
                    while True:
                        message = await receive()
                        if (
                            isinstance(message, dict)
                            and message.get("type") == "http.disconnect"
                        ):
                            sub.abort("client_disconnect")
                            if stream_task is not None and not stream_task.done():
                                stream_task.cancel()
                            return
                except asyncio.CancelledError:
                    return
                except Exception:
                    return

            stream_task = asyncio.create_task(runner(), name="chat-sse-stream")
            sub.bind_stream_task(stream_task)
            watchdog = asyncio.create_task(deadline_watchdog(sub, stream_task))
            disconnect_task = asyncio.create_task(
                disconnect_watcher(), name="chat-sse-disconnect"
            )
            try:
                await stream_task
            except asyncio.CancelledError:
                if not sub.closed and not sub.revoke_reason:
                    sub.abort("server_shutdown")
                if stream_task is not None and not stream_task.done():
                    stream_task.cancel()
        except asyncio.CancelledError:
            if not sub.closed and not sub.revoke_reason:
                sub.abort("server_shutdown")
        except StreamAbort as exc:
            if sub.revoke_reason is None:
                sub.revoke_reason = exc.reason
        except Exception:
            if sub.revoke_reason is None:
                sub.revoke_reason = "stream_error"
        finally:
            for task in (watchdog, disconnect_task, stream_task):
                if task is not None and not task.done():
                    task.cancel()
            for task in (watchdog, disconnect_task, stream_task):
                if task is not None:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
            sub.clear_stream_task()
            terminal = b""
            if sub.revoke_reason == "auth_expired":
                terminal = _sse_auth_expired(
                    sub.extra.get("abort_detail") or "auth_expired"
                )
            elif sub.revoke_reason == "state_changed":
                terminal_state = sub.extra.get("abort_state") or self.effective_state()
                if sub.kind == "visitor":
                    terminal = _sse_state_changed(
                        reason=visitor_public_state_reason(terminal_state),
                        state=terminal_state,
                    )
                else:
                    terminal = _sse_state_changed(
                        reason=sub.extra.get("abort_reason") or "state_changed",
                        state=terminal_state,
                    )
            await sub.finish_response(terminal)
            self.hub.unregister(sub)

    async def purge_expired_events(self, *, now: float | None = None) -> dict:
        def fn(conn):
            return store.purge_old_events(
                conn,
                older_than_seconds=self.config.event_retention_days * 86400,
                now=now,
            )

        result = await self.submit_write(fn)
        return result

    def gc_revocations(self, *, now: float | None = None) -> None:
        ts = float(time.time() if now is None else now)
        active_session_ids = {
            sub.session_id for sub in self.hub.subscribers if sub.session_id
        }
        active_user_ids = {
            sub.user_id for sub in self.hub.subscribers if sub.user_id
        }
        for task in list(self._pending_write_tasks):
            active_session_ids.update(sid for sid in task.session_ids if sid)
            active_user_ids.update(uid for uid in task.user_ids if uid)
        self.revocations.gc_revocations(
            ts,
            active_session_ids=active_session_ids,
            active_user_ids=active_user_ids,
        )


async def drain_from_db(
    sub: Sub,
    service: ChatService | None = None,
    *,
    batch_limit: int | None = None,
    max_catchup: int | None = None,
) -> None:
    """DB-driven catch-up loop shared by Visitor and Agent SSE.

    This is a plain coroutine (no yield). Every frame is emitted through
    ``emit_or_abort`` and cursors advance only after successful emission.
    """
    svc = service if service is not None else getattr(sub, "service", None)
    if svc is None:
        raise RuntimeError("drain_from_db requires a ChatService")
    if sub.kind == "visitor":
        batch_limit = int(batch_limit or 200)
        max_catchup = int(max_catchup or 200)
    else:
        batch_limit = int(batch_limit or 500)
        max_catchup = int(max_catchup or 500)
    sent = 0
    if (
        sub.kind == "agent"
        and sub.session_id
        and hasattr(svc, "revocations")
        and svc.revocations.is_session_revoked(
            sub.user_id or "",
            sub.session_id or "",
            sub.session_issued_at or 0.0,
        )
    ):
        sub.extra["abort_detail"] = "session_invalid"
        sub.abort("auth_expired")
        return
    while sent < max_catchup:
        page = await svc.fetch_stream_page(sub, sub.cursor, batch_limit)
        if page.get("auth_invalid"):
            sub.extra["abort_detail"] = page.get("auth_reason") or "session_invalid"
            sub.abort("auth_expired")
            return
        reason = page.get("timeline_invalid_reason")
        if reason:
            frame = _sse_resync(
                "full_bootstrap",
                page.get("db_epoch") or "",
                reason,
                sub.cursor,
            )
            await emit_or_abort(sub, frame)
            sub.closed = True
            return
        if sub.kind == "visitor":
            state_ver = int(page.get("public_state_version") or 0)
            if state_ver > sub.last_sent_state_ver:
                frame = _sse_conversation_updated(
                    page, sub.conversation_id or ""
                )
                await emit_or_abort(sub, frame)
                sub.last_sent_state_ver = state_ver
        records = page.get("records") or []
        if not records:
            return
        for record in records:
            frame = svc.build_stream_frame(sub, record)
            await emit_or_abort(sub, frame)
            if sub.kind == "visitor":
                sub.cursor = int(record["public_seq"])
            else:
                sub.cursor = int(record["event_id"])
            sent += 1
            if sent >= max_catchup:
                break
        if len(records) < batch_limit:
            return
        latest = (
            page.get("last_public_seq")
            if sub.kind == "visitor"
            else page.get("last_assigned_event_id")
        )
        if sent >= max_catchup and sub.cursor < int(latest or 0):
            frame = _sse_resync(
                "cursor_catchup",
                page.get("db_epoch") or "",
                "backlog_too_large",
                sub.cursor,
            )
            await emit_or_abort(sub, frame)
            sub.closed = True
            return
        if sub.closed:
            return
    page = await svc.fetch_stream_page(sub, sub.cursor, 1)
    if page.get("auth_invalid"):
        sub.extra["abort_detail"] = page.get("auth_reason") or "session_invalid"
        sub.abort("auth_expired")
        return
    reason = page.get("timeline_invalid_reason")
    if reason:
        frame = _sse_resync(
            "full_bootstrap", page.get("db_epoch") or "", reason, sub.cursor
        )
        await emit_or_abort(sub, frame)
        sub.closed = True
        return
    latest = (
        page.get("last_public_seq")
        if sub.kind == "visitor"
        else page.get("last_assigned_event_id")
    )
    if sub.cursor < int(latest or 0):
        frame = _sse_resync(
            "cursor_catchup",
            page.get("db_epoch") or "",
            "backlog_too_large",
            sub.cursor,
        )
        await emit_or_abort(sub, frame)
        sub.closed = True
        return
    return


# Re-export transaction functions under the service module for tests/imports.
from app.chat_store import (  # noqa: E402
    agent_send_message_tx,
    close_conversation_tx,
    visitor_send_message_tx,
)
