"""Pure validation and hashing helpers for Online Chat."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from typing import Any


class ChatError(Exception):
    """Structured application error translated to JSON by the API layer."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        extra: dict | None = None,
        headers: dict | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})
        self.headers = dict(headers or {})


class ValidationError(ChatError):
    def __init__(self, code: str = "VALIDATION_ERROR", detail: str = "请求参数不合法"):
        super().__init__(422, code, detail)


IDENTITY_RANK = {
    "anonymous": 0,
    "verified_email": 1,
    "verified_shopify_customer": 2,
}

# Upper bound for all persisted sequence/cursor/version integers. SQLite
# signed 64-bit integers overflow above 2**63-1; keeping a safety margin at
# 2**62 guarantees no Python int reaches SQLite unvalidated.
MAX_PERSISTED_INT = 2 ** 62


def validate_bounded_int(
    value,
    name: str,
    *,
    minimum: int = 0,
    maximum: int = MAX_PERSISTED_INT,
) -> int:
    if type(value) is bool or not isinstance(value, int):
        raise ChatError(422, "VALIDATION_ERROR", f"{name} 必须为整数")
    if value < minimum or value > maximum:
        raise ChatError(422, "VALIDATION_ERROR", f"{name} 超出允许范围")
    return int(value)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def digest(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def client_msg_hash(
    conversation_id: str,
    visibility: str,
    body: str,
    attachment_ids: Any = (),
) -> str:
    normalized_ids = sorted(str(item) for item in (attachment_ids or ()))
    if not normalized_ids:
        # Preserve Phase 1 hashes for messages without attachments.
        return digest("chat-message", conversation_id, visibility, body)
    return digest(
        "chat-message",
        conversation_id,
        visibility,
        body,
        ",".join(normalized_ids),
    )


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64.fullmatch(value))


def new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(16)


def token_hash(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def validate_client_msg_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("CLIENT_MSG_ID_INVALID", "client_msg_id 必须为字符串")
    if any(ch in value for ch in ("\t", "\n", "\r", "\x00")):
        raise ValidationError("CLIENT_MSG_ID_INVALID", "client_msg_id 不能包含控制字符")
    stripped = value.strip()
    if not (1 <= len(stripped) <= 128):
        raise ValidationError("CLIENT_MSG_ID_INVALID", "client_msg_id 长度须为 1–128")
    return value


def validate_body(body: Any, sender_type: str) -> str:
    if not isinstance(body, str):
        raise ValidationError("MESSAGE_BODY_INVALID", "消息正文必须为字符串")
    if "\x00" in body:
        raise ValidationError("MESSAGE_BODY_INVALID", "消息正文不能包含 NUL")
    reduced = body.replace("\n", "").replace("\r", "").replace("\t", "")
    if len(reduced.strip()) <= 0:
        raise ValidationError("MESSAGE_BODY_INVALID", "消息正文不能为空")
    max_len = 4000 if sender_type == "visitor" else 8000
    if len(body) > max_len:
        raise ValidationError("MESSAGE_BODY_INVALID", f"消息正文不能超过 {max_len} 字符")
    return body


def preview_text(body: str, limit: int = 200) -> str:
    return body.replace("\x00", "").strip()[:limit]


def now_unix(now: float | None = None) -> int:
    return int(time.time() if now is None else now)


def ms(seconds: int | float | None) -> int | None:
    if seconds is None:
        return None
    return int(round(float(seconds) * 1000))
