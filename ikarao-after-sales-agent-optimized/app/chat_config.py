"""Isolated configuration and deployment gate state for the Online Chat API.

This module intentionally reads only an explicit whitelist of environment
variables and never imports ``dotenv`` or any Agent/CRM/Gmail configuration.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import os
import re
import threading
import time
from pathlib import Path
from typing import Mapping
import urllib.parse

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Prefixes/keys that must never be inherited by the standalone chat-api
# container.  Keep this list in sync with the frozen Milestone 0 baseline.
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "GMAIL_",
    "LLM_",
    "GEMINI_",
    "DEEPSEEK_",
    "OPENAI_",
    "LINGXING_",
    "META_",
    "INSTAGRAM_",
    "FACEBOOK_",
    "ZOOM_",
    "CLOUDFLARE_",
    "R2_",
    "MAILBOX_",
    "CRON_",
    "PADDLE_",
    "SHOPIFY_ADMIN_",
    "MAIL_ARCHIVE_",
    "MAIL_SYNC_",
    "MAIL_ATTACHMENT_",
    "METABASE_",
    "COMPANY_SN_",
    "GOOGLE_",
    "GCP_",
    "AWS_",
    "AZURE_",
    "ANTHROPIC_",
    "STRIPE_",
    "TWILIO_",
    "SENDGRID_",
    "SMTP_",
    "REDIS_",
    "SENTRY_",
)

FORBIDDEN_ENV_KEYS: frozenset[str] = frozenset(
    {
        "MAILBOX_TOKEN_KEY",
        "MAILBOX_OAUTH_CLIENT_SECRET",
        "METABASE_API_KEY",
        "COMPANY_SN_LOOKUP_TOKEN",
        "WORKBENCH_FORWARD_AUTH_SECRET",
        "WORKBENCH_TRUSTED_PROXY_IPS",
        "WORKBENCH_TRUSTED_INTERNAL_IPS",
        "AGENT_ONLINE_CHAT_ENABLED",
        "DATABASE_URL",
        "SECRET_KEY",
        "PRIVATE_KEY",
    }
)

# Explicit allowlist for CHAT_STRICT_ENV_ALLOWLIST=true.  Only OS/runtime
# essentials and the isolated Chat configuration keys may enter the process.
CHAT_ENV_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "CHAT_API_ONLINE_CHAT_ENABLED",
        "ONLINE_CHAT_MODE",
        "ONLINE_CHAT_DB_PATH",
        "CHAT_SUPPORT_EMAIL",
        "CHAT_PUBLIC_BASE_URL",
        "CHAT_ALLOWED_ORIGINS",
        "CHAT_COOKIE_NAME",
        "CHAT_COOKIE_SECURE",
        "ONLINE_CHAT_ALLOW_INSECURE_LOCAL",
        "CHAT_REQUIRE_HTTPS",
        "CHAT_TRUSTED_PROXY_IPS",
        "CHAT_TRUSTED_INTERNAL_IPS",
        "CHAT_INTERNAL_PROXY_SECRET",
        "CHAT_SERVICE_SECRET",
        "CHAT_AGENT_INTERNAL_URL",
        "WORKBENCH_PUBLIC_ORIGIN",
        "CHAT_AUTH_RECHECK_INTERVAL_SEC",
        "CHAT_AUTH_MAX_STALE_SEC",
        "CHAT_VISITOR_RECHECK_INTERVAL_SEC",
        "CHAT_VISITOR_AUTH_MAX_STALE_SEC",
        "CHAT_SSE_HEARTBEAT_SECONDS",
        "CHAT_SSE_SEND_TIMEOUT_SEC",
        "CHAT_SSE_QUEUE_SIZE",
        "CHAT_SSE_MAX_FRAME_BYTES",
        "CHAT_MAX_VISITOR_STREAMS",
        "CHAT_MAX_AGENT_STREAMS",
        "CHAT_MAX_STREAMS_PER_SESSION",
        "CHAT_MAX_STREAMS_PER_AGENT",
        "CHAT_MAX_STREAMS_PER_IP",
        "CHAT_MAX_BODY_BYTES",
        "CHAT_WRITE_QUEUE_MAXSIZE",
        "CHAT_WRITE_QUEUE_TIMEOUT_SEC",
        "CHAT_SESSION_TTL_SECONDS",
        "CHAT_DB_QUOTA_BYTES",
        "CHAT_EVENT_RETENTION_DAYS",
        "CHAT_DISK_WARNING_PERCENT",
        "CHAT_DISK_HIGH_PERCENT",
        "CHAT_DISK_CRITICAL_PERCENT",
        "CHAT_DISK_MIN_FREE_BYTES",
        "CHAT_DISK_CRITICAL_FREE_BYTES",
        "CHAT_WAL_MAX_BYTES",
        "CHAT_MAINTENANCE_INTERVAL_SEC",
        "CHAT_STRICT_ENV_ALLOWLIST",
        "CHAT_ATTACHMENTS_ENABLED",
        "CHAT_R2_ACCOUNT_ID",
        "CHAT_R2_ENDPOINT",
        "CHAT_R2_BUCKET",
        "CHAT_R2_ACCESS_KEY_ID",
        "CHAT_R2_SECRET_ACCESS_KEY",
        "CHAT_R2_KEY_PREFIX",
        "CHAT_R2_UPLOAD_URL_TTL_SEC",
        "CHAT_R2_DOWNLOAD_URL_TTL_SEC",
        "CHAT_R2_MAX_IMAGE_BYTES",
        "CHAT_R2_MAX_VIDEO_BYTES",
        "CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE",
        "CHAT_R2_PENDING_TTL_SEC",
        "CHAT_IDENTITY_VERIFICATION_ENABLED",
        "CHAT_IDENTITY_HMAC_SECRET",
        "CHAT_SHOPIFY_ASSERTION_SECRET",
        "CHAT_SHOPIFY_ALLOWED_SHOPS",
        "CHAT_EMAIL_CHALLENGE_TTL_SEC",
        "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL",
        "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET",
    }
)

OS_RUNTIME_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "PYTHONUNBUFFERED",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)

# Exact image build metadata injected by the standard python:3.12-slim base
# image.  The container entrypoint strips these before exec'ing uvicorn; the
# application allowlist only permits the non-sensitive runtime subset (and
# never GPG_KEY) so a direct invocation still fails closed.
CONTAINER_BUILD_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "GPG_KEY",
        "PYTHON_VERSION",
        "PYTHON_SHA256",
        "PYTHON_PIP_VERSION",
        "PYTHON_GET_PIP_URL",
        "PYTHON_GET_PIP_SHA256",
    }
)

RUNTIME_ENV_ALLOWLIST: frozenset[str] = OS_RUNTIME_ENV_ALLOWLIST | frozenset(
    {
        "HOSTNAME",
        "PORT",
        "PYTHON_VERSION",
        "PYTHON_SHA256",
        "PYTHON_PIP_VERSION",
        "PYTHON_GET_PIP_URL",
        "PYTHON_GET_PIP_SHA256",
    }
)

# Backwards-compatible alias used by existing callers/tests.
RUNTIME_ENV_ALLOWED_KEYS: frozenset[str] = RUNTIME_ENV_ALLOWLIST


class EnvironmentIsolationError(ValueError):
    """Raised when a forbidden secret/business credential is present."""


class ChatConfigError(ValueError):
    """Raised for invalid Online Chat configuration."""


def parse_bool(value, default: bool = False) -> bool:
    """Parse a deployment boolean strictly (bools pass through)."""
    if type(value) is bool:
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Environment values are strings, but accepting 0/1 is convenient in
        # tests and remains strict with respect to truthiness.
        if value in (0, 1):
            return bool(value)
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _int_env(env: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ChatConfigError(f"{name} 必须为整数") from exc
    if value < minimum:
        raise ChatConfigError(f"{name} 必须 >= {minimum}")
    return value


def _float_env(env: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ChatConfigError(f"{name} 必须为数字") from exc
    if value < minimum:
        raise ChatConfigError(f"{name} 必须 >= {minimum}")
    return value


def _csv_set(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in str(raw).split(",") if part.strip())


_SHOP_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


def _parse_shop_domains(raw: str | None) -> frozenset[str]:
    parts = _csv_set(raw)
    normalized: set[str] = set()
    for part in parts:
        value = part.strip().lower().rstrip(".")
        if not value or not _SHOP_DOMAIN_RE.fullmatch(value):
            raise ChatConfigError("CHAT_SHOPIFY_ALLOWED_SHOPS 包含非法域名")
        normalized.add(value)
    return frozenset(normalized)


def _validate_port_value(value) -> None:
    if value is None:
        return
    text = str(value).strip()
    if not text:
        return
    if not text.isdigit() or not (1 <= int(text) <= 65535):
        raise ChatConfigError("PORT 必须为 1-65535 的合法端口")


def validate_isolated_env(env: Mapping[str, str] | None = None) -> None:
    """Reject any sensitive business credential inherited by chat-api."""
    values = os.environ if env is None else env
    for key in values:
        if key in FORBIDDEN_ENV_KEYS or any(key.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES):
            raise EnvironmentIsolationError(f"chat-api 环境隔离校验失败：禁止继承敏感环境变量 {key}")
    if "PORT" in values:
        _validate_port_value(values.get("PORT"))
    if parse_bool(values.get("CHAT_STRICT_ENV_ALLOWLIST", "false")):
        allowed = CHAT_ENV_ALLOWED_KEYS | RUNTIME_ENV_ALLOWLIST
        for key in values:
            if key not in allowed:
                raise EnvironmentIsolationError(
                    f"chat-api 严格环境白名单校验失败：禁止未知环境变量 {key}"
                )
    return None


@dataclass(frozen=True)
class ChatConfig:
    # Deployment / state
    chat_api_online_chat_enabled: bool = False
    online_chat_mode: str = "online"
    online_chat_db_path: str = "/app/.data/online_chat.db"
    support_email: str = "support@ikarao.com"
    public_base_url: str = "https://chat.ikarao.com"
    allowed_origins: frozenset[str] = field(
        default_factory=lambda: frozenset({"https://ikarao.com", "https://www.ikarao.com"})
    )
    cookie_name: str = "__Host-ikarao_chat_session"
    cookie_secure: bool = True
    allow_insecure_local: bool = False
    require_https: bool = True

    # Network trust
    trusted_proxy_ips: frozenset[str] = field(default_factory=lambda: frozenset({"172.30.10.2"}))
    trusted_internal_ips: frozenset[str] = field(
        default_factory=lambda: frozenset({"172.30.10.10", "172.30.10.11"})
    )
    internal_proxy_secret: str = ""
    service_secret: str = ""
    agent_internal_url: str = "http://ikarao-agent:8080"
    workbench_public_origin: str = "https://workbench.ikarao.com"

    # Auth / recheck timeouts
    auth_recheck_interval_sec: float = 30.0
    auth_max_stale_sec: float = 60.0
    visitor_recheck_interval_sec: float = 30.0
    visitor_auth_max_stale_sec: float = 60.0

    # SSE
    sse_heartbeat_seconds: float = 15.0
    sse_send_timeout_sec: float = 5.0
    sse_queue_size: int = 128
    sse_max_frame_bytes: int = 65536
    max_visitor_streams: int = 64
    max_agent_streams: int = 64
    max_streams_per_session: int = 2
    max_streams_per_agent: int = 3
    max_streams_per_ip: int = 20

    # Request / write queue
    max_body_bytes: int = 65536
    write_queue_maxsize: int = 256
    write_queue_timeout_sec: float = 5.0

    # Storage
    session_ttl_seconds: int = 2592000
    db_quota_bytes: int = 2147483648
    event_retention_days: int = 30
    disk_warning_percent: float = 70.0
    disk_high_percent: float = 80.0
    disk_critical_percent: float = 90.0
    disk_min_free_bytes: int = 3221225472
    disk_critical_free_bytes: int = 2684354560
    wal_max_bytes: int = 67108864
    maintenance_interval_sec: float = 300.0

    # Phase 2 private-bucket attachments (all disabled by default)
    attachments_enabled: bool = False
    r2_account_id: str = ""
    r2_endpoint: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_key_prefix: str = "online-chat"
    r2_upload_url_ttl_sec: int = 300
    r2_download_url_ttl_sec: int = 120
    r2_max_image_bytes: int = 10485760
    r2_max_video_bytes: int = 104857600
    r2_max_attachments_per_message: int = 5
    r2_pending_ttl_sec: int = 900

    # Phase 2B visitor identity verification (all disabled by default)
    identity_verification_enabled: bool = False
    identity_hmac_secret: str = ""
    shopify_assertion_secret: str = ""
    shopify_allowed_shops: frozenset[str] = field(default_factory=frozenset)
    email_challenge_ttl_sec: int = 600
    email_challenge_webhook_url: str = ""
    email_challenge_webhook_secret: str = ""

    @property
    def effective_cookie_name(self) -> str:
        if self.insecure_local_active:
            return "ikarao_chat_session_dev"
        return self.cookie_name

    @property
    def insecure_local_active(self) -> bool:
        return bool(self.allow_insecure_local and not self.cookie_secure and not self.require_https)

    def validate(self) -> "ChatConfig":
        if self.online_chat_mode not in ("online", "offline_message", "degraded", "disabled"):
            raise ChatConfigError("ONLINE_CHAT_MODE 非法")
        if self.insecure_local_active:
            if self.cookie_name not in ("__Host-ikarao_chat_session", "ikarao_chat_session_dev"):
                raise ChatConfigError("本地不安全模式 Cookie 名称非法")
        else:
            if not self.cookie_name.startswith("__Host-"):
                raise ChatConfigError("生产 Cookie 名称必须为 __Host- 前缀")
            if not self.cookie_secure:
                raise ChatConfigError("生产 CHAT_COOKIE_SECURE 必须为 true")
            if not self.require_https:
                raise ChatConfigError("生产 CHAT_REQUIRE_HTTPS 必须为 true")
        self._validate_attachments_config()
        self._validate_identity_config()
        return self

    @property
    def shopify_identity_enabled(self) -> bool:
        return bool(
            self.identity_verification_enabled
            and len(str(self.identity_hmac_secret or "").strip()) >= 32
            and len(str(self.shopify_assertion_secret or "").strip()) >= 32
            and self.shopify_allowed_shops
        )

    def _validate_attachments_config(self) -> None:
        account_id = str(self.r2_account_id or "").strip()
        endpoint = str(self.r2_endpoint or "").strip().rstrip("/")
        bucket = str(self.r2_bucket or "").strip()
        key_prefix = str(self.r2_key_prefix or "").strip().strip("/")
        if not self.attachments_enabled:
            return
        if account_id and not re.fullmatch(r"[A-Za-z0-9_-]+", account_id):
            raise ChatConfigError("CHAT_R2_ACCOUNT_ID 格式非法")
        if not account_id and not endpoint:
            raise ChatConfigError("开启附件时必须配置 CHAT_R2_ACCOUNT_ID 或 CHAT_R2_ENDPOINT")
        if account_id and not endpoint:
            endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ChatConfigError("CHAT_R2_ENDPOINT 非法")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ChatConfigError("CHAT_R2_ENDPOINT 不能包含凭据、查询参数或片段")
        if parsed.scheme == "http" and not self.insecure_local_active:
            raise ChatConfigError("生产 CHAT_R2_ENDPOINT 必须使用 HTTPS")
        if not bucket or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ChatConfigError("CHAT_R2_BUCKET 不是合法的 S3 桶名")
        if ".." in bucket or ".-" in bucket or "-." in bucket:
            raise ChatConfigError("CHAT_R2_BUCKET 不是合法的 S3 桶名")
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", bucket):
            raise ChatConfigError("CHAT_R2_BUCKET 不能是 IP 地址形式")
        if not str(self.r2_access_key_id or "").strip():
            raise ChatConfigError("CHAT_R2_ACCESS_KEY_ID 必填")
        if not str(self.r2_secret_access_key or "").strip():
            raise ChatConfigError("CHAT_R2_SECRET_ACCESS_KEY 必填")
        if (
            not key_prefix
            or len(key_prefix) > 128
            or ".." in key_prefix
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", key_prefix)
        ):
            raise ChatConfigError("CHAT_R2_KEY_PREFIX 非法")
        if not (60 <= int(self.r2_upload_url_ttl_sec) <= 900):
            raise ChatConfigError("CHAT_R2_UPLOAD_URL_TTL_SEC 须在 60-900 秒之间")
        if not (30 <= int(self.r2_download_url_ttl_sec) <= 300):
            raise ChatConfigError("CHAT_R2_DOWNLOAD_URL_TTL_SEC 须在 30-300 秒之间")
        if not (1 <= int(self.r2_max_attachments_per_message) <= 10):
            raise ChatConfigError("CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE 须在 1-10 之间")
        if int(self.r2_max_image_bytes) <= 0:
            raise ChatConfigError("CHAT_R2_MAX_IMAGE_BYTES 必须大于 0")
        if int(self.r2_max_video_bytes) <= 0:
            raise ChatConfigError("CHAT_R2_MAX_VIDEO_BYTES 必须大于 0")
        if int(self.r2_pending_ttl_sec) <= 0:
            raise ChatConfigError("CHAT_R2_PENDING_TTL_SEC 必须大于 0")

    def _validate_identity_config(self) -> None:
        hmac_secret = str(self.identity_hmac_secret or "").strip()
        shopify_secret = str(self.shopify_assertion_secret or "").strip()
        if self.identity_verification_enabled:
            if len(hmac_secret) < 32:
                raise ChatConfigError(
                    "开启身份验证时 CHAT_IDENTITY_HMAC_SECRET 必填且长度至少 32 字符"
                )
        elif hmac_secret and len(hmac_secret) < 32:
            raise ChatConfigError("CHAT_IDENTITY_HMAC_SECRET 长度至少 32 字符")
        if shopify_secret and len(shopify_secret) < 32:
            raise ChatConfigError("CHAT_SHOPIFY_ASSERTION_SECRET 长度至少 32 字符")
        if not (60 <= int(self.email_challenge_ttl_sec) <= 1800):
            raise ChatConfigError("CHAT_EMAIL_CHALLENGE_TTL_SEC 须在 60-1800 秒之间")
        for shop in self.shopify_allowed_shops:
            if not isinstance(shop, str) or not _SHOP_DOMAIN_RE.fullmatch(shop):
                raise ChatConfigError("CHAT_SHOPIFY_ALLOWED_SHOPS 包含非法域名")
            if shop != shop.strip().lower().rstrip("."):
                raise ChatConfigError("CHAT_SHOPIFY_ALLOWED_SHOPS 域名必须规范化小写")
        webhook_url = str(self.email_challenge_webhook_url or "").strip()
        if webhook_url:
            if len(webhook_url) > 2048 or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in webhook_url
            ):
                raise ChatConfigError("CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 非法")
            parsed = urllib.parse.urlsplit(webhook_url)
            if parsed.scheme not in ("https", "http") or not parsed.netloc:
                raise ChatConfigError("CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 非法")
            if parsed.username or parsed.password:
                raise ChatConfigError(
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 不能包含凭据"
                )
            if parsed.fragment:
                raise ChatConfigError(
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 不能包含片段"
                )
            if parsed.scheme == "http" and not self.insecure_local_active:
                raise ChatConfigError(
                    "生产 CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 必须使用 HTTPS"
                )
            host = (parsed.hostname or "").strip().lower()
            if (
                not host
                or host in ("gmail.com", "googlemail.com")
                or host.endswith(".gmail.com")
                or host.endswith(".googlemail.com")
                or host.startswith("smtp.")
            ):
                raise ChatConfigError(
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL 不允许指向 Gmail/SMTP 邮件服务"
                )
        webhook_secret = str(self.email_challenge_webhook_secret or "").strip()
        if len(webhook_secret) > 512:
            raise ChatConfigError("CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET 过长")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, validate: bool = True) -> "ChatConfig":
        values = os.environ if env is None else env
        if validate:
            validate_isolated_env(values)
        allowed = _csv_set(values.get("CHAT_ALLOWED_ORIGINS"))
        if not allowed:
            allowed = frozenset({"https://ikarao.com", "https://www.ikarao.com"})
        allowed = frozenset(origin.rstrip("/") for origin in allowed)
        r2_account_id = (values.get("CHAT_R2_ACCOUNT_ID") or "").strip()
        r2_endpoint = (values.get("CHAT_R2_ENDPOINT") or "").strip().rstrip("/")
        if not r2_endpoint and r2_account_id:
            r2_endpoint = f"https://{r2_account_id}.r2.cloudflarestorage.com"
        r2_key_prefix = (values.get("CHAT_R2_KEY_PREFIX") or "online-chat").strip().strip("/")
        if not r2_key_prefix:
            r2_key_prefix = "online-chat"
        config = cls(
            chat_api_online_chat_enabled=parse_bool(
                values.get("CHAT_API_ONLINE_CHAT_ENABLED", "false")
            ),
            online_chat_mode=(values.get("ONLINE_CHAT_MODE") or "online").strip(),
            online_chat_db_path=(values.get("ONLINE_CHAT_DB_PATH") or "/app/.data/online_chat.db").strip(),
            support_email=(values.get("CHAT_SUPPORT_EMAIL") or "support@ikarao.com").strip(),
            public_base_url=(values.get("CHAT_PUBLIC_BASE_URL") or "https://chat.ikarao.com").rstrip("/"),
            allowed_origins=allowed,
            cookie_name=(values.get("CHAT_COOKIE_NAME") or "__Host-ikarao_chat_session").strip(),
            cookie_secure=parse_bool(values.get("CHAT_COOKIE_SECURE", "true"), True),
            allow_insecure_local=parse_bool(
                values.get("ONLINE_CHAT_ALLOW_INSECURE_LOCAL", "false")
            ),
            require_https=parse_bool(values.get("CHAT_REQUIRE_HTTPS", "true"), True),
            trusted_proxy_ips=_csv_set(values.get("CHAT_TRUSTED_PROXY_IPS")),
            trusted_internal_ips=_csv_set(values.get("CHAT_TRUSTED_INTERNAL_IPS")),
            internal_proxy_secret=(values.get("CHAT_INTERNAL_PROXY_SECRET") or "").strip(),
            service_secret=(values.get("CHAT_SERVICE_SECRET") or "").strip(),
            agent_internal_url=(values.get("CHAT_AGENT_INTERNAL_URL") or "http://ikarao-agent:8080").rstrip("/"),
            workbench_public_origin=(values.get("WORKBENCH_PUBLIC_ORIGIN") or "https://workbench.ikarao.com").rstrip("/"),
            auth_recheck_interval_sec=_float_env(values, "CHAT_AUTH_RECHECK_INTERVAL_SEC", 30.0, minimum=0.001),
            auth_max_stale_sec=_float_env(values, "CHAT_AUTH_MAX_STALE_SEC", 60.0, minimum=0.001),
            visitor_recheck_interval_sec=_float_env(values, "CHAT_VISITOR_RECHECK_INTERVAL_SEC", 30.0, minimum=0.001),
            visitor_auth_max_stale_sec=_float_env(values, "CHAT_VISITOR_AUTH_MAX_STALE_SEC", 60.0, minimum=0.001),
            sse_heartbeat_seconds=_float_env(values, "CHAT_SSE_HEARTBEAT_SECONDS", 15.0, minimum=0.001),
            sse_send_timeout_sec=_float_env(values, "CHAT_SSE_SEND_TIMEOUT_SEC", 5.0, minimum=0.001),
            sse_queue_size=_int_env(values, "CHAT_SSE_QUEUE_SIZE", 128, minimum=1),
            sse_max_frame_bytes=_int_env(values, "CHAT_SSE_MAX_FRAME_BYTES", 65536, minimum=128),
            max_visitor_streams=_int_env(values, "CHAT_MAX_VISITOR_STREAMS", 64, minimum=1),
            max_agent_streams=_int_env(values, "CHAT_MAX_AGENT_STREAMS", 64, minimum=1),
            max_streams_per_session=_int_env(values, "CHAT_MAX_STREAMS_PER_SESSION", 2, minimum=1),
            max_streams_per_agent=_int_env(values, "CHAT_MAX_STREAMS_PER_AGENT", 3, minimum=1),
            max_streams_per_ip=_int_env(values, "CHAT_MAX_STREAMS_PER_IP", 20, minimum=1),
            max_body_bytes=_int_env(values, "CHAT_MAX_BODY_BYTES", 65536, minimum=1),
            write_queue_maxsize=_int_env(values, "CHAT_WRITE_QUEUE_MAXSIZE", 256, minimum=1),
            write_queue_timeout_sec=_float_env(values, "CHAT_WRITE_QUEUE_TIMEOUT_SEC", 5.0, minimum=0.001),
            session_ttl_seconds=_int_env(values, "CHAT_SESSION_TTL_SECONDS", 2592000, minimum=60),
            db_quota_bytes=_int_env(values, "CHAT_DB_QUOTA_BYTES", 2147483648, minimum=1024),
            event_retention_days=_int_env(values, "CHAT_EVENT_RETENTION_DAYS", 30, minimum=1),
            disk_warning_percent=_float_env(values, "CHAT_DISK_WARNING_PERCENT", 70.0, minimum=0.0),
            disk_high_percent=_float_env(values, "CHAT_DISK_HIGH_PERCENT", 80.0, minimum=0.0),
            disk_critical_percent=_float_env(values, "CHAT_DISK_CRITICAL_PERCENT", 90.0, minimum=0.0),
            disk_min_free_bytes=_int_env(values, "CHAT_DISK_MIN_FREE_BYTES", 3221225472, minimum=0),
            disk_critical_free_bytes=_int_env(values, "CHAT_DISK_CRITICAL_FREE_BYTES", 2684354560, minimum=0),
            wal_max_bytes=_int_env(values, "CHAT_WAL_MAX_BYTES", 67108864, minimum=1),
            maintenance_interval_sec=_float_env(
                values, "CHAT_MAINTENANCE_INTERVAL_SEC", 300.0, minimum=0.001
            ),
            attachments_enabled=parse_bool(
                values.get("CHAT_ATTACHMENTS_ENABLED", "false")
            ),
            r2_account_id=r2_account_id,
            r2_endpoint=r2_endpoint,
            r2_bucket=(values.get("CHAT_R2_BUCKET") or "").strip(),
            r2_access_key_id=(values.get("CHAT_R2_ACCESS_KEY_ID") or "").strip(),
            r2_secret_access_key=(values.get("CHAT_R2_SECRET_ACCESS_KEY") or "").strip(),
            r2_key_prefix=r2_key_prefix,
            r2_upload_url_ttl_sec=_int_env(
                values, "CHAT_R2_UPLOAD_URL_TTL_SEC", 300, minimum=1
            ),
            r2_download_url_ttl_sec=_int_env(
                values, "CHAT_R2_DOWNLOAD_URL_TTL_SEC", 120, minimum=1
            ),
            r2_max_image_bytes=_int_env(
                values, "CHAT_R2_MAX_IMAGE_BYTES", 10485760, minimum=1
            ),
            r2_max_video_bytes=_int_env(
                values, "CHAT_R2_MAX_VIDEO_BYTES", 104857600, minimum=1
            ),
            r2_max_attachments_per_message=_int_env(
                values, "CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE", 5, minimum=1
            ),
            r2_pending_ttl_sec=_int_env(
                values, "CHAT_R2_PENDING_TTL_SEC", 900, minimum=1
            ),
            identity_verification_enabled=parse_bool(
                values.get("CHAT_IDENTITY_VERIFICATION_ENABLED", "false")
            ),
            identity_hmac_secret=(values.get("CHAT_IDENTITY_HMAC_SECRET") or "").strip(),
            shopify_assertion_secret=(
                values.get("CHAT_SHOPIFY_ASSERTION_SECRET") or ""
            ).strip(),
            shopify_allowed_shops=_parse_shop_domains(
                values.get("CHAT_SHOPIFY_ALLOWED_SHOPS")
            ),
            email_challenge_ttl_sec=_int_env(
                values, "CHAT_EMAIL_CHALLENGE_TTL_SEC", 600, minimum=1
            ),
            email_challenge_webhook_url=(
                values.get("CHAT_EMAIL_CHALLENGE_WEBHOOK_URL") or ""
            ).strip(),
            email_challenge_webhook_secret=(
                values.get("CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET") or ""
            ).strip(),
        )
        if validate:
            config.validate()
        return config


load_chat_config = ChatConfig.from_env


class GateState(str, Enum):
    DISABLED = "disabled"
    ENABLED = "enabled"
    DEGRADED = "degraded"


GATE_TTL_SEC = 60.0
GATE_POLL_INTERVAL_SEC = 30.0


class GateStateCache:
    """Shared in-process gate cache (strict bool validation, TTL based)."""

    def __init__(self, ttl_sec: float = GATE_TTL_SEC) -> None:
        self._lock = threading.Lock()
        self._confirmed_once: bool = False
        self._last_observed_enabled: bool | None = None
        self._last_ok_mono: float | None = None
        self._ttl_sec = float(ttl_sec)

    @property
    def confirmed_once(self) -> bool:
        with self._lock:
            return self._confirmed_once

    @property
    def last_observed_enabled(self) -> bool | None:
        with self._lock:
            return self._last_observed_enabled

    @property
    def last_ok_mono(self) -> float | None:
        with self._lock:
            return self._last_ok_mono

    def reset(self) -> None:
        with self._lock:
            self._confirmed_once = False
            self._last_observed_enabled = None
            self._last_ok_mono = None

    def on_gate_response(self, enabled: bool, now_mono: float) -> None:
        if type(enabled) is not bool:
            raise ValueError("enabled must be strict bool")
        ts = float(now_mono)
        with self._lock:
            self._confirmed_once = True
            self._last_observed_enabled = enabled
            self._last_ok_mono = ts

    def on_gate_failure(self, now_mono: float) -> None:
        # Never alter confirmed-once/last observed/last ok.  resolve_gate()
        # derives DISABLED (never confirmed) or DEGRADED (expired true).
        float(now_mono)
        return None

    def resolve_gate(self, local_enabled: bool, now_mono: float) -> GateState:
        if type(local_enabled) is not bool:
            raise ValueError("local_enabled must be strict bool")
        now = float(now_mono)
        with self._lock:
            if not local_enabled:
                return GateState.DISABLED
            if not self._confirmed_once:
                return GateState.DISABLED
            if self._last_observed_enabled is False:
                return GateState.DISABLED
            if self._last_observed_enabled is True:
                if self._last_ok_mono is not None and (now - self._last_ok_mono) <= self._ttl_sec:
                    return GateState.ENABLED
                return GateState.DEGRADED
            return GateState.DISABLED
