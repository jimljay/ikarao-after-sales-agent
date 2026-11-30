from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len] * pad_len)


def _stringify_sign_value(value: Any) -> Optional[str]:
    """
    Convert parameter values for Lingxing OpenAPI signing.
    Empty strings and None are omitted per Lingxing OpenAPI specification.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value if value != "" else None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return str(value)


def _normalize_aes_key(app_id: str) -> bytes:
    """
    Lingxing OpenAPI uses AppId as the AES-ECB key (16, 24, or 32 bytes).
    Pad with zero bytes if shorter than 16 bytes, or fit to standard AES key lengths.
    """
    raw = app_id.encode("utf-8")
    if len(raw) in (16, 24, 32):
        return raw
    if len(raw) < 16:
        return raw.ljust(16, b"\x00")
    if len(raw) < 24:
        return raw.ljust(24, b"\x00")
    if len(raw) < 32:
        return raw.ljust(32, b"\x00")
    return raw[:32]


def generate_lingxing_sign(
    app_id: str,
    access_token: str,
    timestamp: int,
    business_params: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate Lingxing OpenAPI v2 request signature:
      1. Merge fixed params (access_token, app_key, timestamp) with non-empty business params.
      2. Sort keys by ASCII order and join as key=value&.
      3. Compute 32-char uppercase MD5 digest.
      4. Encrypt MD5 string with AES/ECB/PKCS5(7)Padding using AppId as key.
      5. Base64-encode ciphertext (HTTP client URL-encodes query params automatically).
    """
    from Crypto.Cipher import AES  # type: ignore

    sign_map: Dict[str, str] = {
        "access_token": access_token,
        "app_key": app_id,
        "timestamp": str(timestamp),
    }

    if business_params:
        for k, v in business_params.items():
            sv = _stringify_sign_value(v)
            if sv is not None:
                sign_map[k] = sv

    canonical = "&".join(f"{k}={sign_map[k]}" for k in sorted(sign_map.keys()))
    md5_upper = hashlib.md5(canonical.encode("utf-8")).hexdigest().upper()

    cipher = AES.new(_normalize_aes_key(app_id), AES.MODE_ECB)
    encrypted = cipher.encrypt(_pkcs7_pad(md5_upper.encode("utf-8"), AES.block_size))
    return base64.b64encode(encrypted).decode("utf-8")


class LingxingClient:
    """Async read-only client for Lingxing ERP OpenAPI (Amazon + Independent Store orders)."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        base_url: str = "https://openapi.lingxing.com",
        rules_dir: Optional[Path] = None,
        skills_dir: Optional[Path] = None,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self.rules_dir = rules_dir
        self.skills_dir = skills_dir
        self._access_token: Optional[str] = None
        self._expires_at: float = 0.0

    def is_configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    async def _get_access_token(self) -> str:
        import httpx

        now = time.time()
        if self._access_token and now < self._expires_at - 60:
            return self._access_token

        if not self.is_configured():
            raise RuntimeError("Lingxing ERP credentials (LINGXING_APP_ID / LINGXING_APP_SECRET) are not configured.")

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.base_url}/api/auth-server/oauth/access-token",
                data={"appId": self.app_id, "appSecret": self.app_secret},
            )
            resp.raise_for_status()
            payload = resp.json()

        code = payload.get("code")
        if code not in (0, 200, "200", "0"):
            raise RuntimeError(f"Lingxing auth failed: {payload}")

        token_data = payload.get("data") or {}
        self._access_token = token_data["access_token"]
        self._expires_at = now + int(token_data.get("expires_in", 7200))
        return self._access_token

    def _build_signed_query(self, access_token: str, body: Dict[str, Any]) -> Dict[str, str]:
        ts = int(time.time())
        sign = generate_lingxing_sign(
            app_id=self.app_id,
            access_token=access_token,
            timestamp=ts,
            business_params=body,
        )
        return {
            "access_token": access_token,
            "app_key": self.app_id,
            "timestamp": str(ts),
            "sign": sign,
        }

    async def query_order_by_id_or_email(
        self, order_id: str = "", buyer_email: str = ""
    ) -> Dict[str, Any]:
        """Query multi-platform orders (Amazon + Shopify/independent store) in Lingxing ERP."""
        order_id = (order_id or "").strip()
        buyer_email = (buyer_email or "").strip()
        if not order_id and not buyer_email:
            return {"status": "missing_params", "message": "Provide at least order_id or buyer_email."}

        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "Lingxing ERP credentials are not configured yet; cannot verify order automatically.",
            }

        import httpx

        token = await self._get_access_token()
        body: Dict[str, Any] = {"offset": 0, "length": 10}
        if order_id:
            body["platform_order_nos"] = [order_id]
        if buyer_email:
            body["buyer_email"] = buyer_email

        query = self._build_signed_query(token, body)
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{self.base_url}/pb/mp/order/v2/list",
                params=query,
                json=body,
            )
            resp.raise_for_status()
            res_json = resp.json()

        orders = (res_json.get("data") or {}).get("list") or []
        if not orders:
            return {"status": "not_found", "message": "No matching order found in Lingxing ERP."}

        simplified: List[Dict[str, Any]] = []
        for o in orders:
            simplified.append(
                {
                    "platform": o.get("platform_name"),
                    "store_name": o.get("store_name"),
                    "platform_order_no": o.get("platform_order_no"),
                    "order_status": o.get("order_status_name"),
                    "purchase_time": o.get("global_purchase_time"),
                    "destination_country": o.get("receiver_country_code") or o.get("country_code"),
                    "tracking_numbers": o.get("tracking_nos") or [],
                    "items": [
                        {
                            "sku": item.get("local_sku"),
                            "asin": item.get("asin"),
                            "title": item.get("product_name"),
                            "qty": item.get("quantity"),
                        }
                        for item in (o.get("item_list") or [])
                    ],
                }
            )
        return {"status": "found", "orders": simplified}

    async def query_logistics_tracking(self, tracking_number: str) -> Dict[str, Any]:
        """Query parcel tracking milestones via Lingxing logistics tracking API."""
        tracking_number = (tracking_number or "").strip()
        if not tracking_number:
            return {"status": "missing_params", "message": "Missing tracking_number."}

        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "Lingxing ERP credentials are not configured yet; cannot query logistics.",
            }

        import httpx

        token = await self._get_access_token()
        body = {"tracking_no": tracking_number}
        query = self._build_signed_query(token, body)
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{self.base_url}/pb/logistics/tracking/detail",
                params=query,
                json=body,
            )
            resp.raise_for_status()
            return resp.json()

    def search_after_sales_kb(self, topic: str) -> Dict[str, Any]:
        """Search local Markdown rules and skills SOPs by keyword."""
        topic_l = (topic or "").strip().lower()
        search_roots = [p for p in (self.skills_dir, self.rules_dir) if p and p.exists()]
        if not search_roots:
            return {"status": "empty", "matches": []}

        keywords = [w for w in topic_l.split() if len(w) >= 2]
        matches: List[Dict[str, str]] = []
        for root in search_roots:
            for md_file in sorted(root.rglob("*.md")):
                text = md_file.read_text(encoding="utf-8")
                text_l = text.lower()
                if not keywords or any(kw in text_l for kw in keywords):
                    matches.append(
                        {
                            "source": str(md_file.relative_to(root.parent)),
                            "content": text,
                        }
                    )
        return {"status": "found" if matches else "not_found", "matches": matches}
