"""Cloudflare R2 private-bucket attachment helpers (stdlib SigV4 + httpx).

Security boundaries:
- Only an explicit image/video MIME allowlist is accepted; active content such
  as SVG/HTML/JavaScript/PDF is rejected.
- Object keys never contain the user supplied filename.
- Access keys/secrets are never logged or included in error messages.
- Presigned PUT binds ``content-type``, ``content-length`` and ``host``; the
  presigned GET binds the DB-validated MIME type and a safe RFC 5987 filename
  through ``response-content-type``/``response-content-disposition``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import re
import time
from typing import Callable, Mapping, MutableMapping
import urllib.parse

import httpx

IMAGE_MIME_TYPES: tuple[str, ...] = (
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
)
VIDEO_MIME_TYPES: tuple[str, ...] = (
    "video/mp4",
    "video/quicktime",
    "video/webm",
)
ALLOWED_MIME_TYPES: tuple[str, ...] = IMAGE_MIME_TYPES + VIDEO_MIME_TYPES
ALLOWED_MIME_TYPE_SET: frozenset[str] = frozenset(ALLOWED_MIME_TYPES)
IMAGE_MIME_TYPE_SET: frozenset[str] = frozenset(IMAGE_MIME_TYPES)
VIDEO_MIME_TYPE_SET: frozenset[str] = frozenset(VIDEO_MIME_TYPES)

MIME_EXTENSIONS: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
}

# Explicitly denied MIME types kept for documentation/tests.  Every MIME type
# not present in ALLOWED_MIME_TYPE_SET is rejected as well.
DENIED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/javascript",
        "text/javascript",
        "application/x-javascript",
        "application/pdf",
        "application/octet-stream",
        "application/zip",
        "application/x-msdownload",
        "application/x-sh",
    }
)

MAGIC_HEAD_BYTES = 32
R2_TIMEOUT_SEC = 10.0
MAX_FILENAME_LENGTH = 180


class R2StorageUnavailable(RuntimeError):
    """Transient R2/network failure (safe to surface as 503)."""


def is_allowed_mime_type(mime_type: str) -> bool:
    return isinstance(mime_type, str) and mime_type in ALLOWED_MIME_TYPE_SET


def canonical_extension(mime_type: str) -> str:
    if not is_allowed_mime_type(mime_type):
        raise ValueError("unsupported attachment MIME type")
    return MIME_EXTENSIONS[mime_type]


def verify_magic_bytes(mime_type: str, head_bytes: bytes | bytearray | memoryview | None) -> bool:
    """Return True only when the file head matches the allowlisted MIME."""
    if not is_allowed_mime_type(mime_type):
        return False
    if head_bytes is None:
        return False
    try:
        data = bytes(head_bytes)
    except (TypeError, ValueError):
        return False

    if mime_type == "image/jpeg":
        return len(data) >= 3 and data[:3] == b"\xff\xd8\xff"
    if mime_type == "image/png":
        return len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n"
    if mime_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime_type == "image/gif":
        return len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a")
    if mime_type in ("video/mp4", "video/quicktime"):
        return len(data) >= 12 and data[4:8] == b"ftyp"
    if mime_type == "video/webm":
        return len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3"
    return False


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def sanitize_filename(name: object) -> str:
    """Extract a safe display filename (never used for object keys)."""
    raw = "" if name is None else str(name)
    # Treat both POSIX and Windows separators as path separators and keep only
    # the basename component.
    raw = raw.replace("\\", "/")
    raw = raw.rsplit("/", 1)[-1]
    raw = _CONTROL_CHARS.sub("", raw)
    raw = raw.replace("\x00", "")
    raw = raw.strip().strip(".")
    # Remove surrounding whitespace introduced by stripping path/dots.
    raw = raw.strip()
    if not raw:
        raw = "attachment"
    if len(raw) > MAX_FILENAME_LENGTH:
        suffix = Path(raw).suffix
        if suffix and len(suffix) <= 20 and len(raw) > len(suffix):
            stem = raw[: MAX_FILENAME_LENGTH - len(suffix)]
            raw = stem + suffix
        else:
            raw = raw[:MAX_FILENAME_LENGTH]
    return raw


def build_storage_key(
    prefix: str,
    conversation_id: str,
    attachment_id: str,
    mime_type: str,
) -> str:
    """Build an unguessable object key without any user filename content."""
    clean_prefix = str(prefix or "online-chat").strip().strip("/") or "online-chat"
    ext = canonical_extension(mime_type)
    conv = str(conversation_id or "").strip("/")
    att = str(attachment_id or "").strip("/")
    if not conv or not att:
        raise ValueError("conversation_id and attachment_id are required")
    return f"{clean_prefix}/conv/{conv}/{att}.{ext}"


def _quote(value: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(str(value), safe=safe)


def _canonical_query(params: Mapping[str, str]) -> str:
    pairs = sorted((str(k), str(v)) for k, v in params.items())
    return "&".join(f"{_quote(k)}={_quote(v)}" for k, v in pairs)


def _format_amz_datetime(value: datetime) -> tuple[str, str]:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y%m%dT%H%M%SZ"), value.strftime("%Y%m%d")


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _safe_disposition(filename: str, content_type: str, download: bool) -> str:
    safe_name = sanitize_filename(filename)
    disposition = "attachment" if download or content_type not in ALLOWED_MIME_TYPE_SET else "inline"
    # ASCII fallback plus RFC 5987 UTF-8 encoded filename; strip characters
    # that could break the quoted-string or header semantics.
    fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", safe_name).strip() or "attachment"
    fallback = fallback.replace("\\", "_").replace('"', "_")[:MAX_FILENAME_LENGTH]
    encoded = urllib.parse.quote(safe_name, safe="")
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


@dataclass(frozen=True)
class R2ObjectUrl:
    scheme: str
    host: str
    path: str
    base_url: str


class AwsSigV4Signer:
    """Pure standard-library AWS Signature Version 4 signer for S3/R2."""

    def __init__(
        self,
        access_key_id: str,
        secret_access_key: str,
        *,
        region: str = "auto",
        service: str = "s3",
        endpoint: str = "https://r2.cloudflarestorage.com",
        bucket: str = "",
        clock: Callable[[], datetime | float | None] | None = None,
    ) -> None:
        if not access_key_id or not secret_access_key:
            raise ValueError("R2 signing credentials are required")
        self.access_key_id = str(access_key_id)
        self.secret_access_key = str(secret_access_key)
        self.region = str(region or "auto")
        self.service = str(service or "s3")
        self.endpoint = str(endpoint or "").rstrip("/")
        self.bucket = str(bucket or "")
        self._clock = clock
        parsed = urllib.parse.urlsplit(self.endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("invalid R2 endpoint")
        self.scheme = parsed.scheme
        self.host = parsed.netloc
        base_path = parsed.path.rstrip("/")
        self.base_path = base_path

    # -- helpers ---------------------------------------------------------
    def _now(self) -> datetime:
        if self._clock is not None:
            value = self._clock()
            if isinstance(value, datetime):
                return value
            if isinstance(value, (int, float)):
                return datetime.fromtimestamp(float(value), tz=timezone.utc)
        return datetime.now(timezone.utc)

    def _object_path(self, storage_key: str) -> str:
        key_path = "/".join(_quote(part) for part in str(storage_key).split("/"))
        bucket = _quote(self.bucket) if self.bucket else ""
        raw = self.base_path
        if bucket:
            raw = f"{raw}/{bucket}"
        raw = f"{raw}/{key_path}"
        if not raw.startswith("/"):
            raw = "/" + raw
        return raw

    def object_url_path(self, storage_key: str) -> str:
        return self._object_path(storage_key)

    def _signing_key(self, date_stamp: str) -> bytes:
        k_date = _hmac_sha256(("AWS4" + self.secret_access_key).encode("utf-8"), date_stamp)
        k_region = _hmac_sha256(k_date, self.region)
        k_service = _hmac_sha256(k_region, self.service)
        return _hmac_sha256(k_service, "aws4_request")

    def _derive_signature(
        self,
        method: str,
        canonical_uri: str,
        canonical_query: str,
        canonical_headers: str,
        signed_headers: str,
        payload_hash: str,
        amz_date: str,
        date_stamp: str,
    ) -> str:
        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        scope = f"{date_stamp}/{self.region}/{self.service}/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signature = hmac.new(
            self._signing_key(date_stamp),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return signature

    # -- presigned URLs --------------------------------------------------
    def presign_put(
        self,
        storage_key: str,
        content_type: str,
        content_length: int,
        ttl_sec: int,
    ) -> str:
        now = self._now()
        amz_date, date_stamp = _format_amz_datetime(now)
        expires = int(ttl_sec)
        if expires <= 0:
            raise ValueError("ttl_sec must be positive")
        canonical_uri = self._object_path(storage_key)
        headers_to_sign = {
            "content-type": str(content_type),
            "content-length": str(int(content_length)),
            "host": self.host,
        }
        signed_header_names = sorted(headers_to_sign)
        signed_headers = ";".join(signed_header_names)
        canonical_headers = "".join(
            f"{name}:{str(headers_to_sign[name]).strip()}\n"
            for name in signed_header_names
        )
        scope = f"{date_stamp}/{self.region}/{self.service}/aws4_request"
        params: dict[str, str] = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key_id}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": signed_headers,
        }
        canonical_query = _canonical_query(params)
        signature = self._derive_signature(
            "PUT",
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            "UNSIGNED-PAYLOAD",
            amz_date,
            date_stamp,
        )
        query = canonical_query + "&X-Amz-Signature=" + signature
        return f"{self.scheme}://{self.host}{canonical_uri}?{query}"

    def presign_get(
        self,
        storage_key: str,
        filename: str,
        content_type: str,
        ttl_sec: int,
        download: bool = False,
    ) -> str:
        if not is_allowed_mime_type(content_type):
            raise ValueError("unsupported attachment MIME type")
        now = self._now()
        amz_date, date_stamp = _format_amz_datetime(now)
        expires = int(ttl_sec)
        if expires <= 0:
            raise ValueError("ttl_sec must be positive")
        canonical_uri = self._object_path(storage_key)
        signed_headers = "host"
        canonical_headers = f"host:{self.host}\n"
        scope = f"{date_stamp}/{self.region}/{self.service}/aws4_request"
        params: dict[str, str] = {
            "response-content-type": str(content_type),
            "response-content-disposition": _safe_disposition(
                filename, content_type, bool(download)
            ),
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key_id}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": signed_headers,
        }
        canonical_query = _canonical_query(params)
        signature = self._derive_signature(
            "GET",
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            "UNSIGNED-PAYLOAD",
            amz_date,
            date_stamp,
        )
        query = canonical_query + "&X-Amz-Signature=" + signature
        return f"{self.scheme}://{self.host}{canonical_uri}?{query}"

    # -- header-authenticated server requests ----------------------------
    def sign_headers(
        self,
        method: str,
        storage_key: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
        body: bytes = b"",
    ) -> dict[str, str]:
        now = self._now()
        amz_date, date_stamp = _format_amz_datetime(now)
        canonical_uri = self._object_path(storage_key)
        payload_hash = hashlib.sha256(body or b"").hexdigest()
        headers: dict[str, str] = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        for key, value in (extra_headers or {}).items():
            if value is None:
                continue
            header_key = str(key).strip().lower()
            if not header_key or header_key in ("authorization", "host"):
                continue
            headers[header_key] = str(value).strip()
        signed_header_names = sorted(headers)
        signed_headers = ";".join(signed_header_names)
        canonical_headers = "".join(
            f"{name}:{headers[name]}\n" for name in signed_header_names
        )
        scope = f"{date_stamp}/{self.region}/{self.service}/aws4_request"
        signature = self._derive_signature(
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
            amz_date,
            date_stamp,
        )
        headers["authorization"] = (
            "AWS4-HMAC-SHA256 "
            f"Credential={self.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        )
        return headers


def _config_value(config, name: str, default=""):
    if config is None:
        return default
    if isinstance(config, Mapping):
        return config.get(name, default)
    return getattr(config, name, default)


class R2AttachmentClient:
    """Small R2 client using SigV4 presigning and httpx for server calls."""

    def __init__(
        self,
        config=None,
        *,
        endpoint: str | None = None,
        bucket: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        account_id: str | None = None,
        key_prefix: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = R2_TIMEOUT_SEC,
        signer: AwsSigV4Signer | None = None,
        clock: Callable[[], datetime | float | None] | None = None,
    ) -> None:
        resolved_account = (
            account_id
            if account_id is not None
            else _config_value(config, "r2_account_id", "")
        )
        resolved_endpoint = endpoint
        if resolved_endpoint is None:
            resolved_endpoint = _config_value(config, "r2_endpoint", "")
        if not resolved_endpoint and resolved_account:
            resolved_endpoint = f"https://{resolved_account}.r2.cloudflarestorage.com"
        resolved_bucket = (
            bucket if bucket is not None else _config_value(config, "r2_bucket", "")
        )
        resolved_access = (
            access_key_id
            if access_key_id is not None
            else _config_value(config, "r2_access_key_id", "")
        )
        resolved_secret = (
            secret_access_key
            if secret_access_key is not None
            else _config_value(config, "r2_secret_access_key", "")
        )
        self.endpoint = str(resolved_endpoint or "").rstrip("/")
        self.bucket = str(resolved_bucket or "")
        self.key_prefix = str(
            key_prefix
            if key_prefix is not None
            else _config_value(config, "r2_key_prefix", "online-chat")
        ).strip().strip("/") or "online-chat"
        self.transport = transport
        self.timeout = float(timeout or R2_TIMEOUT_SEC)
        if signer is not None:
            self.signer = signer
            if not self.endpoint:
                self.endpoint = signer.endpoint
            if not self.bucket:
                self.bucket = signer.bucket
        else:
            if not self.endpoint:
                raise ValueError("R2 endpoint is required")
            self.signer = AwsSigV4Signer(
                str(resolved_access or ""),
                str(resolved_secret or ""),
                region="auto",
                service="s3",
                endpoint=self.endpoint,
                bucket=self.bucket,
                clock=clock,
            )
        parsed = urllib.parse.urlsplit(self.endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("invalid R2 endpoint")

    # -- presigning ------------------------------------------------------
    def presign_put(
        self,
        storage_key: str,
        content_type: str,
        content_length: int,
        ttl_sec: int,
    ) -> str:
        return self.signer.presign_put(
            storage_key, content_type, content_length, ttl_sec
        )

    def presign_get(
        self,
        storage_key: str,
        filename: str,
        content_type: str,
        ttl_sec: int,
        download: bool = False,
    ) -> str:
        return self.signer.presign_get(
            storage_key, filename, content_type, ttl_sec, download=download
        )

    # -- server-side operations (always outside SQLite transactions) -----
    def _object_url(self, storage_key: str) -> str:
        path = self.signer.object_url_path(storage_key)
        return f"{self.signer.scheme}://{self.signer.host}{path}"

    def _signed_headers(
        self,
        method: str,
        storage_key: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        return self.signer.sign_headers(
            method, storage_key, extra_headers=extra_headers
        )

    async def _request(
        self,
        method: str,
        storage_key: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        url = self._object_url(storage_key)
        headers = self._signed_headers(method, storage_key, extra_headers=extra_headers)
        timeout = httpx.Timeout(self.timeout, connect=self.timeout)
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                return await client.request(method, url, headers=headers)
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            raise R2StorageUnavailable("R2 request failed") from exc

    async def head_object(self, storage_key: str) -> dict:
        try:
            response = await self._request("HEAD", storage_key)
        except R2StorageUnavailable:
            return {
                "exists": False,
                "status_code": None,
                "network_error": True,
                "content_length": None,
                "size": None,
                "content_type": None,
            }
        status = int(response.status_code)
        if status == 404:
            return {
                "exists": False,
                "status_code": status,
                "network_error": False,
                "content_length": None,
                "size": None,
                "content_type": None,
            }
        if 200 <= status < 300:
            raw_length = response.headers.get("content-length")
            try:
                content_length = int(raw_length) if raw_length is not None else None
            except (TypeError, ValueError):
                content_length = None
            return {
                "exists": True,
                "status_code": status,
                "network_error": False,
                "content_length": content_length,
                "size": content_length,
                "content_type": response.headers.get("content-type"),
            }
        return {
            "exists": False,
            "status_code": status,
            "network_error": status >= 500,
            "content_length": None,
            "size": None,
            "content_type": None,
        }

    async def read_head_bytes(
        self, storage_key: str, num_bytes: int = MAGIC_HEAD_BYTES
    ) -> bytes | None:
        count = max(1, int(num_bytes))
        try:
            response = await self._request(
                "GET",
                storage_key,
                extra_headers={"range": f"bytes=0-{count - 1}"},
            )
        except R2StorageUnavailable:
            raise
        status = int(response.status_code)
        if status in (404, 416):
            return None
        if status not in (200, 206):
            raise R2StorageUnavailable(f"R2 range read failed with status {status}")
        return bytes(response.content[:count])

    async def delete_object(self, storage_key: str) -> bool:
        try:
            response = await self._request("DELETE", storage_key)
        except R2StorageUnavailable:
            return False
        return response.status_code in (200, 202, 204, 404)
