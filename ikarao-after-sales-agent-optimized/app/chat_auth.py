"""Authentication, origin/CORS, revocation registry and rate limiting."""
from __future__ import annotations

from collections import deque
import hmac
import ipaddress
import threading
import time
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from app.chat_config import ChatConfig, parse_bool
from app.chat_guardrails import ChatError, IDENTITY_RANK

WORKBENCH_SESSION_TTL = 43200.0
CHAT_WRITE_QUEUE_TIMEOUT_SEC = 5.0
REVOCATION_GC_MARGIN_SEC = 3600.0
REVOCATION_GC_AGE_SEC = (
    WORKBENCH_SESSION_TTL + CHAT_WRITE_QUEUE_TIMEOUT_SEC + REVOCATION_GC_MARGIN_SEC
)

WORKBENCH_COOKIE = "ikarao_workbench"


def _loopback_alias(peer: str) -> str:
    if peer == "testclient":
        return "127.0.0.1"
    return peer


def _loopback_peer(scope: Mapping[str, Any]) -> bool:
    peer = ((scope.get("client") or ("", 0))[0]) or ""
    alias = _loopback_alias(str(peer))
    if alias in ("localhost", "testclient"):
        return True
    try:
        return ipaddress.ip_address(alias).is_loopback
    except ValueError:
        return False


def peer_trusted(peer: str | None, trusted: Iterable[str], *, allow_local_dev: bool = False) -> bool:
    if not peer:
        return False
    trusted_set = set(trusted or ())
    if peer in trusted_set:
        return True
    alias = _loopback_alias(peer)
    if alias in trusted_set:
        return True
    if peer == "testclient" and (
        (allow_local_dev and not trusted_set)
        or bool(trusted_set & {"127.0.0.1", "::1", "localhost", "testclient"})
    ):
        return True
    return False


def _valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def resolve_client_ip(
    peer_ip: str,
    forwarded_for: str | None,
    trusted_proxy_ips: Iterable[str],
    trusted_internal_ips: Iterable[str] = (),
) -> str | None:
    """Resolve the real client IP by stripping trusted proxies right-to-left.

    The direct peer is not validated here; callers enforce that separately.
    Returns ``None`` when the XFF chain is malformed or only contains trusted
    proxies without a client address.
    """
    trusted = set(trusted_proxy_ips or ()) | set(trusted_internal_ips or ())
    if not forwarded_for:
        return peer_ip
    parts = [part.strip() for part in str(forwarded_for).split(",")]
    parts = [part for part in parts if part]
    if not parts:
        return peer_ip
    for token in reversed(parts):
        if not _valid_ip(token):
            return None
        if token in trusted:
            continue
        return token
    # All hops were trusted proxies; fall back to the left-most trusted value
    # (still an IP, never an arbitrary header injection).
    return parts[0] if parts else peer_ip


def client_ip_from_request(scope: Mapping[str, Any], config: ChatConfig) -> tuple[str, str]:
    peer = ((scope.get("client") or ("", 0))[0]) or ""
    if not peer:
        raise ChatError(403, "PROXY_FORBIDDEN", "缺少直连对端地址")
    if not peer_trusted(
        peer,
        config.trusted_proxy_ips,
        allow_local_dev=config.insecure_local_active,
    ):
        raise ChatError(403, "PROXY_FORBIDDEN", "直连对端不在受信代理列表")
    headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
    xff = headers.get("x-forwarded-for")
    resolved = resolve_client_ip(
        peer, xff, config.trusted_proxy_ips, config.trusted_internal_ips
    )
    if resolved is None:
        raise ChatError(400, "INVALID_FORWARDED_FOR", "X-Forwarded-For 非合法 IP")
    return peer, resolved


def enforce_https(scope: Mapping[str, Any], config: ChatConfig) -> bool:
    if config.insecure_local_active:
        if _loopback_peer(scope):
            return False
        raise ChatError(403, "HTTPS_REQUIRED", "本地不安全模式仅允许回环地址")
    headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
    proto_header = headers.get("x-forwarded-proto")
    if proto_header is not None:
        proto = proto_header.split(",")[0].strip().lower()
        if proto != "https":
            raise ChatError(403, "HTTPS_REQUIRED", "仅允许 HTTPS 访问")
        return True
    if str(scope.get("scheme", "")).lower() == "https":
        return True
    raise ChatError(403, "HTTPS_REQUIRED", "缺少 X-Forwarded-Proto: https")


def visitor_network_context(request, config: ChatConfig) -> dict:
    scope = request.scope
    peer, client_ip = client_ip_from_request(scope, config)
    secure = enforce_https(scope, config)
    return {"peer_ip": peer, "client_ip": client_ip, "https": secure}


def is_allowed_visitor_origin(origin: str | None, config: ChatConfig) -> bool:
    if not origin or origin.lower() == "null":
        return False
    return origin.rstrip("/") in {o.rstrip("/") for o in config.allowed_origins}


def visitor_cors_headers(request, config: ChatConfig) -> dict[str, str]:
    origin = request.headers.get("origin")
    if not is_allowed_visitor_origin(origin, config):
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


def ensure_visitor_origin(request, config: ChatConfig, *, required: bool = False) -> str | None:
    origin = request.headers.get("origin")
    if not origin:
        if required:
            raise ChatError(403, "ORIGIN_REQUIRED", "缺少 Origin")
        return None
    if not is_allowed_visitor_origin(origin, config):
        raise ChatError(403, "ORIGIN_FORBIDDEN", "Origin 不在白名单")
    return origin


def ensure_agent_origin(request, config: ChatConfig, *, required: bool = False) -> str | None:
    origin = request.headers.get("origin")
    if not origin:
        if required:
            raise ChatError(403, "ORIGIN_REQUIRED", "缺少 Origin")
        return None
    value = origin.rstrip("/")
    expected = {config.workbench_public_origin.rstrip("/")}
    try:
        expected.add(str(request.base_url).rstrip("/"))
    except Exception:
        pass
    if value not in expected:
        raise ChatError(403, "ORIGIN_FORBIDDEN", "工作台请求必须同源")
    return origin


def cookie_set_kwargs(config: ChatConfig) -> dict:
    return {
        "httponly": True,
        "samesite": "Lax",
        "path": "/",
        "secure": bool(config.cookie_secure and not config.insecure_local_active),
        "max_age": int(config.session_ttl_seconds),
    }


def verify_csrf(request, session_row: Mapping[str, Any] | dict) -> None:
    supplied = request.headers.get("x-csrf-token") or ""
    expected = (session_row.get("csrf_token") if isinstance(session_row, Mapping) else None) or ""
    if not expected or not supplied or not hmac.compare_digest(str(supplied), str(expected)):
        raise ChatError(403, "CSRF_INVALID", "CSRF 校验失败")


# ---------------------------------------------------------------------------
# Internal service authentication (chat-api <-> agent)
# ---------------------------------------------------------------------------


def _header(request, name: str) -> str | None:
    value = request.headers.get(name)
    return value.strip() if isinstance(value, str) else None


def require_trusted_internal(request, config: ChatConfig) -> None:
    peer = ((request.scope.get("client") or ("", 0))[0]) or ""
    if not peer_trusted(
        peer,
        config.trusted_internal_ips,
        allow_local_dev=config.insecure_local_active,
    ):
        raise ChatError(403, "PROXY_FORBIDDEN", "来源不在受信内部网络列表")


def require_chat_service_secret(request, config: ChatConfig) -> None:
    if not config.service_secret:
        raise ChatError(503, "SERVICE_AUTH_NOT_CONFIGURED", "服务内部密钥未配置")
    supplied = _header(request, "x-chat-service-secret") or ""
    if not supplied or not hmac.compare_digest(supplied, config.service_secret):
        raise ChatError(403, "PROXY_FORBIDDEN", "服务密钥校验失败")
    require_trusted_internal(request, config)


def require_internal_proxy_secret(request, config: ChatConfig) -> None:
    if not config.internal_proxy_secret:
        raise ChatError(503, "PROXY_AUTH_NOT_CONFIGURED", "工作台内部代理密钥未配置")
    supplied = _header(request, "x-internal-proxy-secret") or ""
    if not supplied or not hmac.compare_digest(supplied, config.internal_proxy_secret):
        raise ChatError(403, "PROXY_FORBIDDEN", "内部代理密钥校验失败")
    peer = ((request.scope.get("client") or ("", 0))[0]) or ""
    if not peer_trusted(
        peer,
        config.trusted_proxy_ips,
        allow_local_dev=config.insecure_local_active,
    ):
        raise ChatError(403, "PROXY_FORBIDDEN", "直连对端不在受信代理列表")


def _decode_header_name(value: str, label: str, *, max_len: int = 128) -> str:
    try:
        decoded = unquote(value)
    except Exception as exc:  # pragma: no cover - unquote accepts most input
        raise ChatError(400, "HEADER_INVALID", f"{label} 编码非法") from exc
    if not decoded or len(decoded) > max_len or any(ord(ch) < 32 for ch in decoded):
        raise ChatError(400, "HEADER_INVALID", f"{label} 非法")
    return decoded


def authenticate_agent_request(request, config: ChatConfig) -> dict:
    """Validate Caddy forward_auth headers for /api/chat/agent/*.

    Never reads any workbench cookie; Caddy strips it before proxying.
    """
    require_internal_proxy_secret(request, config)
    raw_uid = _header(request, "x-workbench-user-id")
    raw_role = (_header(request, "x-workbench-role") or "").lower()
    raw_sid = _header(request, "x-workbench-session-id")
    raw_username = _header(request, "x-workbench-username")
    raw_display = _header(request, "x-workbench-display-name")
    raw_issued = _header(request, "x-workbench-session-issued-at")
    raw_expires = _header(request, "x-workbench-session-expires")
    if not raw_uid or not raw_sid or raw_role not in ("staff", "admin"):
        if raw_role == "operator":
            raise ChatError(403, "ACCOUNT_FORBIDDEN", "operator 不允许访问客服接口")
        raise ChatError(401, "SESSION_INVALID", "缺少工作台身份头")
    if raw_role == "operator":
        raise ChatError(403, "ACCOUNT_FORBIDDEN", "operator 不允许访问客服接口")
    uid = raw_uid.lower()
    if len(uid) != 32 or any(ch not in "0123456789abcdef" for ch in uid):
        raise ChatError(401, "SESSION_INVALID", "工作台用户 ID 非法")
    sid = raw_sid.lower()
    if len(sid) != 64 or any(ch not in "0123456789abcdef" for ch in sid):
        raise ChatError(401, "SESSION_INVALID", "工作台会话 ID 非法")
    if not raw_username:
        raise ChatError(401, "SESSION_INVALID", "缺少工作台用户名")
    username = _decode_header_name(raw_username, "Username")
    display_name = (
        _decode_header_name(raw_display, "Display-Name", max_len=64)
        if raw_display
        else username
    )
    try:
        expires_at = float(raw_expires or "")
        issued_at = float(raw_issued or "")
    except (TypeError, ValueError) as exc:
        raise ChatError(401, "SESSION_INVALID", "会话时间头非法") from exc
    now = time.time()
    if expires_at <= now or issued_at <= 0 or issued_at > expires_at:
        raise ChatError(401, "SESSION_INVALID", "工作台会话已过期或时间非法")
    actor = {
        "id": uid,
        "username": username,
        "name": display_name,
        "role": raw_role,
        "active": True,
        "revision": 0,
    }
    return {
        "actor": actor,
        "session_id": sid,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "session_issued_at": issued_at,
        "session_expires_at": expires_at,
    }


# ---------------------------------------------------------------------------
# Revocation registry (v4.1 §1)
# ---------------------------------------------------------------------------


class RevocationRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.revoked_sessions: dict[str, float] = {}
        self.revoked_user_before: dict[str, float] = {}

    def record_revoked_session(self, session_id: str, revoked_at: float) -> None:
        ts = float(revoked_at)
        with self._lock:
            self.revoked_sessions[session_id] = max(
                self.revoked_sessions.get(session_id, 0.0), ts
            )

    def record_revoked_user_before(self, user_id: str, revoked_at: float) -> None:
        ts = float(revoked_at)
        with self._lock:
            self.revoked_user_before[user_id] = max(
                self.revoked_user_before.get(user_id, 0.0), ts
            )

    def is_session_revoked(
        self, user_id: str, session_id: str, session_issued_at: float
    ) -> bool:
        with self._lock:
            if session_id in self.revoked_sessions:
                return True
            return float(session_issued_at) <= self.revoked_user_before.get(user_id, 0.0)

    def on_agent_recheck_success(
        self, user_id: str, session_id: str, session_issued_at: float, meta: dict
    ) -> None:
        # Recheck success must never clear/lower revocation watermarks.
        return None

    def target_revoked(
        self,
        user_id: str,
        *,
        since: float | None = None,
        recent_window: float = 60.0,
    ) -> bool:
        with self._lock:
            value = self.revoked_user_before.get(user_id, 0.0)
            if since is None:
                return value > 0.0
            if value <= 0.0:
                return False
            if value >= float(since):
                return True
            # A revocation observed immediately around the transfer attempt
            # (e.g. account disabled/password changed) also blocks the target.
            return (time.time() - value) <= float(recent_window)

    def gc_revocations(
        self,
        now: float,
        *,
        active_session_ids: set[str],
        active_user_ids: set[str],
    ) -> None:
        with self._lock:
            for sid, ts in list(self.revoked_sessions.items()):
                if now - ts > REVOCATION_GC_AGE_SEC and sid not in active_session_ids:
                    del self.revoked_sessions[sid]
            for uid, ts in list(self.revoked_user_before.items()):
                if now - ts > REVOCATION_GC_AGE_SEC and uid not in active_user_ids:
                    del self.revoked_user_before[uid]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "revoked_sessions": dict(self.revoked_sessions),
                "revoked_user_before": dict(self.revoked_user_before),
            }


# Module-level default registry matching v4.1 pseudocode function names.
default_revocation_registry = RevocationRegistry()


def record_revoked_session(session_id: str, revoked_at: float) -> None:
    default_revocation_registry.record_revoked_session(session_id, revoked_at)


def record_revoked_user_before(user_id: str, revoked_at: float) -> None:
    default_revocation_registry.record_revoked_user_before(user_id, revoked_at)


def is_session_revoked(user_id: str, session_id: str, session_issued_at: float) -> bool:
    return default_revocation_registry.is_session_revoked(user_id, session_id, session_issued_at)


def on_agent_recheck_success(
    user_id: str, session_id: str, session_issued_at: float, meta: dict
) -> None:
    return default_revocation_registry.on_agent_recheck_success(
        user_id, session_id, session_issued_at, meta
    )


def gc_revocations(
    now: float, *, active_session_ids: set[str], active_user_ids: set[str]
) -> None:
    default_revocation_registry.gc_revocations(
        now,
        active_session_ids=active_session_ids,
        active_user_ids=active_user_ids,
    )


# ---------------------------------------------------------------------------
# Unified conversation authorization (v4.1 §5 + v4.2 §3/§5)
# ---------------------------------------------------------------------------


def conversation_session_allowed(session: Mapping[str, Any], conversation: Mapping[str, Any]) -> bool:
    if conversation.get("identity_level") == "anonymous":
        return True
    sess_rank = IDENTITY_RANK.get(session.get("identity_level"), -1)
    conv_rank = IDENTITY_RANK.get(conversation.get("identity_level"), 99)
    if sess_rank < conv_rank:
        return False
    a = session.get("verified_subject_hash")
    b = conversation.get("verified_subject_hash")
    if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
        return False
    return hmac.compare_digest(a, b)


def visitor_can_access(session: Mapping[str, Any], conversation: Mapping[str, Any]) -> bool:
    if not session or not conversation:
        return False
    if conversation.get("visitor_id") != session.get("visitor_id"):
        return False
    return conversation_session_allowed(session, conversation)


# ---------------------------------------------------------------------------
# In-memory sliding window rate limiter
# ---------------------------------------------------------------------------


class RateLimiter:
    def __init__(self, clock=time.monotonic, *, max_keys: int = 10000) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[tuple, deque[float]] = {}
        self.max_keys = max(1, int(max_keys))

    def _prune_locked(self, ts: float) -> int:
        removed = 0
        for bucket_key, bucket in list(self._buckets.items()):
            try:
                window = float(bucket_key[1])
            except (IndexError, TypeError, ValueError):
                window = 60.0
            cutoff = ts - window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                del self._buckets[bucket_key]
                removed += 1
        return removed

    def prune(self, now: float | None = None) -> int:
        ts = float(self._clock() if now is None else now)
        with self._lock:
            return self._prune_locked(ts)

    def allow(
        self,
        key,
        limit: int,
        window: float = 60.0,
        *,
        now: float | None = None,
        cost: int = 1,
    ) -> tuple[bool, float]:
        ts = float(self._clock() if now is None else now)
        bucket_key = (key, float(window), int(limit))
        with self._lock:
            if bucket_key not in self._buckets and len(self._buckets) >= self.max_keys:
                self._prune_locked(ts)
                if len(self._buckets) >= self.max_keys:
                    # Fail closed for an unknown key instead of evicting an
                    # active throttled bucket (which would silently reset it).
                    retry_candidates: list[float] = []
                    for existing_key, existing_bucket in self._buckets.items():
                        if not existing_bucket:
                            continue
                        try:
                            existing_window = float(existing_key[1])
                        except (IndexError, TypeError, ValueError):
                            existing_window = float(window)
                        retry_candidates.append(
                            max(0.0, existing_bucket[0] + existing_window - ts)
                        )
                    retry = min(retry_candidates) if retry_candidates else float(window)
                    return False, max(retry, 0.001)
            bucket = self._buckets.setdefault(bucket_key, deque())
            cutoff = ts - float(window)
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) + cost > int(limit):
                retry = max(0.0, bucket[0] + float(window) - ts) if bucket else float(window)
                return False, retry
            for _ in range(cost):
                bucket.append(ts)
            return True, 0.0

    def consume(
        self,
        key,
        limit: int,
        window: float = 60.0,
        *,
        now: float | None = None,
        code: str = "RATE_LIMITED",
        detail: str = "请求过于频繁",
    ) -> None:
        allowed, retry = self.allow(key, limit, window, now=now)
        if not allowed:
            raise ChatError(
                429,
                code,
                detail,
                headers={"Retry-After": str(max(1, int(retry + 0.999)))},
            )

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


SlidingWindowRateLimiter = RateLimiter
