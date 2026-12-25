"""Pure standard-library identity helpers for Online Chat.

This module deliberately has no third-party or application imports so it can
be unit-tested and audited in isolation.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
from typing import Any, Iterable, Mapping

_LOCAL_PART_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BASE64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def normalize_email(raw: str) -> str:
    """Trim, lowercase and strictly validate an email address."""
    if not isinstance(raw, str):
        raise ValueError("invalid_email")
    value = raw.strip().lower()
    if not value or len(value) > 254:
        raise ValueError("invalid_email")
    if any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\x00"
        for ch in value
    ):
        raise ValueError("invalid_email")
    if value.count("@") != 1:
        raise ValueError("invalid_email")
    local, domain = value.split("@", 1)
    if not local or not domain or len(local) > 64 or len(domain) > 253:
        raise ValueError("invalid_email")
    if (
        local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or not _LOCAL_PART_RE.fullmatch(local)
    ):
        raise ValueError("invalid_email")
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise ValueError("invalid_email")
    labels = domain.split(".")
    if len(labels) < 2:
        raise ValueError("invalid_email")
    for label in labels:
        if not label or len(label) > 63 or not _DOMAIN_LABEL_RE.fullmatch(label):
            raise ValueError("invalid_email")
    tld = labels[-1]
    if len(tld) < 2 or tld.isdigit():
        raise ValueError("invalid_email")
    return value


def compute_subject_hash(hmac_secret: str, kind: str, subject: str) -> str:
    """Return a lowercase 64-hex HMAC-SHA256 subject hash."""
    if not isinstance(hmac_secret, str) or not isinstance(kind, str):
        raise ValueError("invalid_subject_hash_input")
    if not isinstance(subject, str):
        raise ValueError("invalid_subject_hash_input")
    secret_bytes = hmac_secret.encode("utf-8")
    message = f"{kind}:{subject}".encode("utf-8")
    return hmac.new(secret_bytes, message, hashlib.sha256).hexdigest()


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _assertion_signature(secret: str, signing_input: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256
    ).hexdigest()


def sign_shopify_assertion(secret: str, payload: dict) -> str:
    """Create ``v1.<base64url_nopad(canonical_json)>.<hmac_hex>``."""
    if not isinstance(secret, str) or not secret:
        raise ValueError("invalid_assertion_secret")
    if not isinstance(payload, dict):
        raise ValueError("invalid_assertion_payload")
    encoded = _b64url_nopad(_canonical_json(payload))
    versioned = f"v1.{encoded}"
    signature = _assertion_signature(secret, versioned)
    return f"{versioned}.{signature}"


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _valid_identifier(value: Any, *, minimum: int, maximum: int) -> bool:
    if not isinstance(value, str):
        return False
    if not (minimum <= len(value) <= maximum):
        return False
    if value != value.strip() or not value:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 or ch == "\x00" for ch in value)


def verify_shopify_assertion(
    secret: str,
    token: str,
    allowed_shops: Iterable[str],
    now_unix: float | None = None,
) -> dict:
    """Strictly verify a Shopify customer assertion token.

    Raises ``ValueError`` for any malformed, expired, replayed-looking or
    untrusted assertion.  The returned dict contains only validated fields.
    """
    if not isinstance(secret, str) or not secret:
        raise ValueError("invalid_assertion")
    if not isinstance(token, str) or not token or len(token) > 4096:
        raise ValueError("invalid_assertion")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise ValueError("invalid_assertion")
    version, encoded, signature = parts
    if not encoded or len(encoded) > 3072 or not _BASE64URL_RE.fullmatch(encoded):
        raise ValueError("invalid_assertion")
    if not _HEX64_RE.fullmatch(signature):
        raise ValueError("invalid_assertion")
    # Verify format and the unique versioned signing input before touching the
    # base64/JSON payload.  Never fall back to attacker-selected domains.
    expected_signature = _assertion_signature(secret, f"{version}.{encoded}")
    if not hmac.compare_digest(signature, expected_signature):
        raise ValueError("invalid_assertion")
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(encoded + padding)
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid_assertion") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid_assertion")
    # Reject non-canonical encodings so a token has exactly one valid form.
    try:
        if _b64url_nopad(_canonical_json(payload)) != encoded:
            raise ValueError("invalid_assertion")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_assertion") from exc

    allowed = set()
    for shop in allowed_shops or ():
        if isinstance(shop, str) and shop:
            allowed.add(shop)
    shop = payload.get("shop")
    if not isinstance(shop, str) or shop not in allowed:
        raise ValueError("invalid_assertion")
    customer_id = payload.get("customer_id")
    if not _valid_identifier(customer_id, minimum=1, maximum=128):
        raise ValueError("invalid_assertion")
    jti = payload.get("jti")
    if not _valid_identifier(jti, minimum=16, maximum=128):
        raise ValueError("invalid_assertion")
    issued_at = payload.get("iat")
    expires_at = payload.get("exp")
    if not _is_number(issued_at) or not _is_number(expires_at):
        raise ValueError("invalid_assertion")
    now = float(time.time() if now_unix is None else now_unix)
    issued_at = float(issued_at)
    expires_at = float(expires_at)
    if issued_at > now + 30.0:
        raise ValueError("invalid_assertion")
    if expires_at <= now:
        raise ValueError("invalid_assertion")
    lifetime = expires_at - issued_at
    if not (0.0 < lifetime <= 300.0):
        raise ValueError("invalid_assertion")

    result: dict[str, Any] = {
        "shop": shop,
        "customer_id": customer_id,
        "jti": jti,
        "iat": issued_at,
        "exp": expires_at,
    }
    if payload.get("email_verified") is True:
        raw_email = payload.get("email")
        if isinstance(raw_email, str) and raw_email.strip():
            result["email"] = normalize_email(raw_email)
            result["email_verified"] = True
    return result
