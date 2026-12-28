"""Single-process in-memory wake Hub and SSE subscriber primitives."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time
from typing import Callable, Literal

from app.chat_guardrails import ChatError

CHAT_SSE_SEND_TIMEOUT_SEC = 5.0
CHAT_AUTH_MAX_STALE_SEC = 60.0
CHAT_VISITOR_AUTH_MAX_STALE_SEC = 60.0


class StreamAbort(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class StreamWake:
    kind: Literal["visitor", "agent", "control"]
    cursor_hint: int | None = None
    reason: str = ""


class StreamLimitError(ChatError):
    def __init__(self, detail: str = "SSE 连接数量超过上限"):
        super().__init__(429, "STREAM_LIMIT", detail)


class Sub:
    """One SSE subscriber with a single serialized ASGI send channel."""

    def __init__(
        self,
        response_send,
        *,
        kind: str,
        cursor: int = 0,
        auth_deadline: float | None = None,
        queue_size: int = 128,
        conversation_id: str | None = None,
        visitor_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        client_ip: str | None = None,
        db_epoch: str | None = None,
        last_sent_state_ver: int = 0,
        send_timeout: float | None = None,
        state_allowed: Callable[[], bool] | None = None,
        session_expires_at: float | None = None,
        session_issued_at: float | None = None,
        last_ok_mono: float | None = None,
        max_stale_sec: float | None = None,
        auth_check: Callable[[], bool] | None = None,
        **extra,
    ) -> None:
        self._response_send = response_send
        self.kind = kind
        self.cursor = int(cursor or 0)
        self.auth_deadline = float(auth_deadline if auth_deadline is not None else time.monotonic() + CHAT_AUTH_MAX_STALE_SEC)
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(queue_size)))
        self.send_lock = asyncio.Lock()
        self.deadline_updated_event = asyncio.Event()
        self._response_completed = False
        self.closed = False
        self.revoke_reason: str | None = None
        self.conversation_id = conversation_id
        self.visitor_id = visitor_id
        self.session_id = session_id
        self.user_id = user_id
        self.client_ip = client_ip
        self.db_epoch = db_epoch
        self.last_sent_state_ver = int(last_sent_state_ver or 0)
        self.send_timeout = send_timeout
        self.state_allowed = state_allowed
        self.session_expires_at = session_expires_at
        self.session_issued_at = session_issued_at
        self.last_ok_mono = float(last_ok_mono if last_ok_mono is not None else time.monotonic())
        self.max_stale_sec = max_stale_sec
        self.auth_check = auth_check
        self.hub: "ChatHub | None" = None
        self.stream_task: asyncio.Task | None = None
        self.slot_released = False
        self.overflowed = False
        self.wakes_dropped = 0
        self.extra = extra

    def bind_stream_task(self, task: asyncio.Task | None) -> None:
        """Bind the task driving this subscription; abort() cancels it synchronously."""
        self.stream_task = task
        if task is not None and (self.closed or self.revoke_reason) and not task.done():
            task.cancel()

    def clear_stream_task(self) -> None:
        self.stream_task = None

    async def send_frame(self, frame: bytes) -> None:
        """Ordinary business/control/heartbeat frame: always more_body=True."""
        async with self.send_lock:
            if self._response_completed:
                raise StreamAbort("response_completed")
            await self._response_send(
                {
                    "type": "http.response.body",
                    "body": frame,
                    "more_body": True,
                }
            )

    async def finish_response(self, terminal_frame: bytes = b"") -> None:
        """The one and only path emitting more_body=False; idempotent."""
        async with self.send_lock:
            if self._response_completed:
                return
            self._response_completed = True
            try:
                await asyncio.wait_for(
                    self._response_send(
                        {
                            "type": "http.response.body",
                            "body": terminal_frame,
                            "more_body": False,
                        }
                    ),
                    timeout=1.0,
                )
            except (Exception, asyncio.CancelledError):
                # Client disconnected or timed out: silently finish so the
                # caller still unregisters and releases its slot.
                pass

    def abort(self, reason: str) -> None:
        if self.closed and self.revoke_reason == reason:
            if self.stream_task is not None and not self.stream_task.done():
                task = self.stream_task
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if task is not current:
                    task.cancel()
            return
        self.closed = True
        if self.revoke_reason is None:
            self.revoke_reason = reason
        # Clear queued wakes and deliver a terminal sentinel.
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        self.deadline_updated_event.set()
        if self.hub is not None:
            self.hub.wake_sub(self)
        task = self.stream_task
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    def get_wake_nowait(self):
        try:
            return self.queue.get_nowait()
        except asyncio.QueueEmpty:
            return None


def _state_ok(sub: Sub) -> bool:
    checker = getattr(sub, "state_allowed", None)
    if checker is None:
        return True
    try:
        return bool(checker())
    except Exception:
        return False


def sse_allowed_state(sub: Sub) -> bool:
    return _state_ok(sub)


def _auth_ok(sub: Sub) -> bool:
    checker = getattr(sub, "auth_check", None)
    if checker is None:
        return True
    try:
        return bool(checker())
    except Exception:
        return False


async def emit_or_abort(sub: Sub, frame: bytes) -> None:
    # Pre-send checks
    if sub.closed or sub.revoke_reason:
        raise StreamAbort(sub.revoke_reason or "closed")
    if not _auth_ok(sub):
        sub.abort("auth_expired")
        raise StreamAbort("auth_expired")
    if time.monotonic() >= sub.auth_deadline:
        raise StreamAbort("auth_expired")
    if not sse_allowed_state(sub):
        raise StreamAbort("state_changed")

    now_mono = time.monotonic()
    remaining = max(0.0, sub.auth_deadline - now_mono)
    configured = (
        float(sub.send_timeout)
        if getattr(sub, "send_timeout", None) is not None
        else float(CHAT_SSE_SEND_TIMEOUT_SEC)
    )
    effective_timeout = min(configured, remaining)
    if effective_timeout <= 0.0:
        raise StreamAbort("auth_expired")

    try:
        await asyncio.wait_for(sub.send_frame(frame), timeout=effective_timeout)
    except (asyncio.TimeoutError, OSError, StreamAbort) as exc:
        if isinstance(exc, StreamAbort) and exc.reason == "response_completed":
            raise
        sub.abort("send_timeout")
        raise StreamAbort("send_timeout") from exc

    # Post-send checks: never return success after revocation/expiry/state
    # switch or completed response.
    if sub.closed or sub.revoke_reason:
        raise StreamAbort(sub.revoke_reason or "closed")
    if not _auth_ok(sub):
        sub.abort("auth_expired")
        raise StreamAbort("auth_expired")
    if time.monotonic() >= sub.auth_deadline:
        raise StreamAbort("auth_expired")
    if not sse_allowed_state(sub):
        raise StreamAbort("state_changed")


async def try_terminal_frame(sub: Sub, frame: bytes, timeout: float = 1.0) -> None:
    # Kept for callers of the v4.1 helper name; v4.2 mandates the single
    # finish_response path so this delegates to it rather than racing it.
    _ = timeout
    await sub.finish_response(frame)


def compute_agent_auth_deadline(
    last_ok_mono: float,
    session_expires_at: float,
    *,
    max_stale_sec: float | None = None,
) -> float:
    now_mono = time.monotonic()
    remaining_session = max(0.0, float(session_expires_at) - time.time())
    stale = CHAT_AUTH_MAX_STALE_SEC if max_stale_sec is None else float(max_stale_sec)
    return min(float(last_ok_mono) + stale, now_mono + remaining_session)


def compute_visitor_auth_deadline(
    last_ok_mono: float,
    session_expires_at: float,
    *,
    max_stale_sec: float | None = None,
) -> float:
    now_mono = time.monotonic()
    remaining_session = max(0.0, float(session_expires_at) - time.time())
    stale = (
        CHAT_VISITOR_AUTH_MAX_STALE_SEC
        if max_stale_sec is None
        else float(max_stale_sec)
    )
    return min(float(last_ok_mono) + stale, now_mono + remaining_session)


def renew_agent_subscription(sub: Sub, *, expires_at: float, max_stale_sec: float | None = None) -> None:
    sub.last_ok_mono = time.monotonic()
    sub.session_expires_at = float(expires_at)
    sub.auth_deadline = compute_agent_auth_deadline(
        sub.last_ok_mono, sub.session_expires_at, max_stale_sec=max_stale_sec
    )
    sub.deadline_updated_event.set()


async def deadline_watchdog(sub: Sub, stream_task: asyncio.Task) -> None:
    try:
        while not sub.closed:
            deadline = sub.auth_deadline
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                sub.abort("auth_expired")
                stream_task.cancel()
                return
            sub.deadline_updated_event.clear()
            if sub.auth_deadline != deadline:
                continue
            try:
                await asyncio.wait_for(
                    sub.deadline_updated_event.wait(),
                    timeout=remaining,
                )
                continue
            except asyncio.TimeoutError:
                if time.monotonic() >= sub.auth_deadline:
                    sub.abort("auth_expired")
                    stream_task.cancel()
                    return
    except asyncio.CancelledError:
        return


class ChatHub:
    def __init__(self) -> None:
        self.subscribers: set[Sub] = set()
        self.visitor_total = 0
        self.agent_total = 0
        self.per_session: dict[str, int] = {}
        self.per_agent: dict[str, int] = {}
        self.per_ip: dict[str, int] = {}
        self.max_visitor_streams = 64
        self.max_agent_streams = 64
        self.max_streams_per_session = 2
        self.max_streams_per_agent = 3
        self.max_streams_per_ip = 20

    def configure(self, config) -> None:
        self.max_visitor_streams = int(config.max_visitor_streams)
        self.max_agent_streams = int(config.max_agent_streams)
        self.max_streams_per_session = int(config.max_streams_per_session)
        self.max_streams_per_agent = int(config.max_streams_per_agent)
        self.max_streams_per_ip = int(config.max_streams_per_ip)

    def register(self, sub: Sub) -> Sub:
        if sub.kind == "visitor":
            if self.visitor_total >= self.max_visitor_streams:
                raise StreamLimitError("全局访客 SSE 连接名额已满")
            if sub.session_id and self.per_session.get(sub.session_id, 0) >= self.max_streams_per_session:
                raise StreamLimitError("当前会话 SSE 连接名额已满")
        elif sub.kind == "agent":
            if self.agent_total >= self.max_agent_streams:
                raise StreamLimitError("全局客服 SSE 连接名额已满")
            if sub.user_id and self.per_agent.get(sub.user_id, 0) >= self.max_streams_per_agent:
                raise StreamLimitError("当前客服 SSE 连接名额已满")
        if (
            sub.kind == "visitor"
            and sub.client_ip
            and self.per_ip.get(sub.client_ip, 0) >= self.max_streams_per_ip
        ):
            raise StreamLimitError("当前来源 IP SSE 连接名额已满")
        sub.hub = self
        sub.slot_released = False
        self.subscribers.add(sub)
        if sub.kind == "visitor":
            self.visitor_total += 1
        elif sub.kind == "agent":
            self.agent_total += 1
        if sub.session_id and sub.kind == "visitor":
            self.per_session[sub.session_id] = self.per_session.get(sub.session_id, 0) + 1
        if sub.user_id and sub.kind == "agent":
            self.per_agent[sub.user_id] = self.per_agent.get(sub.user_id, 0) + 1
        if sub.kind == "visitor" and sub.client_ip:
            self.per_ip[sub.client_ip] = self.per_ip.get(sub.client_ip, 0) + 1
        return sub

    def unregister(self, sub: Sub) -> None:
        if sub.slot_released:
            self.subscribers.discard(sub)
            return
        sub.slot_released = True
        self.subscribers.discard(sub)
        if sub.kind == "visitor":
            self.visitor_total = max(0, self.visitor_total - 1)
        elif sub.kind == "agent":
            self.agent_total = max(0, self.agent_total - 1)
        if sub.session_id and sub.kind == "visitor":
            value = self.per_session.get(sub.session_id, 0) - 1
            if value > 0:
                self.per_session[sub.session_id] = value
            else:
                self.per_session.pop(sub.session_id, None)
        if sub.user_id and sub.kind == "agent":
            value = self.per_agent.get(sub.user_id, 0) - 1
            if value > 0:
                self.per_agent[sub.user_id] = value
            else:
                self.per_agent.pop(sub.user_id, None)
        if sub.kind == "visitor" and sub.client_ip:
            value = self.per_ip.get(sub.client_ip, 0) - 1
            if value > 0:
                self.per_ip[sub.client_ip] = value
            else:
                self.per_ip.pop(sub.client_ip, None)
        sub.hub = None

    def enqueue_wake(self, sub: Sub, wake: StreamWake) -> None:
        if sub.closed:
            return
        try:
            sub.queue.put_nowait(wake)
        except asyncio.QueueFull:
            # Bounded queue: drops only wake hints (never business payload);
            # DB-driven drain reconciles the true cursor.
            sub.overflowed = True
            sub.wakes_dropped += 1
            try:
                sub.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                sub.queue.put_nowait(
                    StreamWake(
                        kind=wake.kind,
                        cursor_hint=wake.cursor_hint,
                        reason=wake.reason or "queue_overflow",
                    )
                )
            except asyncio.QueueFull:
                pass

    def wake_sub(self, sub: Sub) -> None:
        self.enqueue_wake(sub, StreamWake(kind=sub.kind, reason="abort"))

    def notify_visitor(
        self,
        *,
        conversation_id: str | None = None,
        visitor_id: str | None = None,
        session_id: str | None = None,
        cursor_hint: int | None = None,
        reason: str = "change",
    ) -> int:
        sent = 0
        wake = StreamWake(kind="visitor", cursor_hint=cursor_hint, reason=reason)
        for sub in list(self.subscribers):
            if sub.kind != "visitor":
                continue
            if conversation_id and sub.conversation_id != conversation_id:
                continue
            if visitor_id and sub.visitor_id and sub.visitor_id != visitor_id:
                continue
            if session_id and sub.session_id and sub.session_id != session_id:
                continue
            self.enqueue_wake(sub, wake)
            sent += 1
        return sent

    def notify_agent(
        self,
        *,
        cursor_hint: int | None = None,
        reason: str = "change",
        conversation_id: str | None = None,
    ) -> int:
        sent = 0
        wake = StreamWake(kind="agent", cursor_hint=cursor_hint, reason=reason)
        for sub in list(self.subscribers):
            if sub.kind != "agent":
                continue
            if conversation_id and sub.extra.get("conversation_id") not in (None, conversation_id):
                continue
            self.enqueue_wake(sub, wake)
            sent += 1
        return sent

    def notify_all(self, *, reason: str = "state_changed", control: StreamWake | None = None) -> int:
        wake = control or StreamWake(kind="control", reason=reason)
        sent = 0
        for sub in list(self.subscribers):
            self.enqueue_wake(sub, wake)
            sent += 1
        return sent

    wake_all = notify_all

    def close_agent_streams(
        self,
        reason: str = "auth_expired",
        *,
        predicate: Callable[[Sub], bool] | None = None,
    ) -> int:
        closed = 0
        for sub in list(self.subscribers):
            if sub.kind != "agent":
                continue
            if predicate is not None:
                try:
                    matched = bool(predicate(sub))
                except Exception:
                    matched = False
                if not matched:
                    continue
            sub.abort(reason)
            closed += 1
        return closed

    def close_visitor_streams(
        self,
        reason: str = "auth_expired",
        *,
        predicate: Callable[[Sub], bool] | None = None,
    ) -> int:
        closed = 0
        for sub in list(self.subscribers):
            if sub.kind != "visitor":
                continue
            if predicate is not None:
                try:
                    matched = bool(predicate(sub))
                except Exception:
                    matched = False
                if not matched:
                    continue
            sub.abort(reason)
            closed += 1
        return closed

    def close_all_streams(self, reason: str = "server_shutdown") -> int:
        closed = 0
        for sub in list(self.subscribers):
            sub.abort(reason)
            closed += 1
        return closed

    def active_counts(self) -> dict:
        return {
            "visitor": self.visitor_total,
            "agent": self.agent_total,
            "per_session": dict(self.per_session),
            "per_agent": dict(self.per_agent),
            "per_ip": dict(self.per_ip),
            "subscribers": len(self.subscribers),
        }
