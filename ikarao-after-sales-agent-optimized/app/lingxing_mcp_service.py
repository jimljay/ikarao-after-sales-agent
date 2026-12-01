from __future__ import annotations

import datetime as dt
import re
from typing import Any, Dict, List, Optional

from app.mcp_client import RemoteMCPClient

AMAZON_ORDER_RE = re.compile(r"^\d{3}-\d{7}-\d{7}$")

# Strictly hardcoded read-only Lingxing business toolIds allowed inside `action(...)`.
# None of Lingxing's `toolType == "write"` tools can ever be executed by this service.
ALLOWED_LINGXING_READ_TOOL_IDS = frozenset(
    {
        "amazon_sales_order_list",
        "amazon_after_sales_order_list",
        "multiplatform_order_v2_list",
        "platform_shopify_return_order_list",
        "logistics_tracking_dashboard_list",
        "after_sales_work_order_list",
    }
)


def _unwrap_lingxing_action_data(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap Lingxing MCP's nested {status, data: {code, data: {code, data: ...}}} envelope."""
    if resp.get("status") != "ok":
        return {"ok": False, "error": resp.get("message") or resp.get("text") or str(resp)}
    outer = resp.get("data")
    if not isinstance(outer, dict):
        return {"ok": False, "error": str(outer)}
    mid = outer.get("data")
    if isinstance(mid, dict) and ("code" in mid or "data" in mid or "msg" in mid):
        if mid.get("success") is False or mid.get("code") in (0, 400, 500):
            return {"ok": False, "error": mid.get("msg") or str(mid)}
        return {"ok": True, "payload": mid.get("data")}
    return {"ok": True, "payload": mid}


def sanitize_amazon_order(row: Dict[str, Any]) -> Dict[str, Any]:
    """Return customer-support-relevant Amazon order fields (strips internal financial metrics)."""
    items = []
    for item in row.get("slist") or []:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "asin": item.get("asin"),
                "sku": item.get("sku"),
                "seller_sku": item.get("sellerSku"),
                "title": item.get("title"),
                "product_name": item.get("productName"),
                "quantity": item.get("quantityOrdered"),
            }
        )
    return {
        "platform": "Amazon",
        "store_name": row.get("sellerName"),
        "marketplace": row.get("marketplace"),
        "platform_order_no": row.get("amazonOrderId"),
        "order_status": row.get("orderStatus"),
        "fulfillment_channel": row.get("fulfillmentChannel"),
        "purchase_time": row.get("purchaseDateLocal") or row.get("purchaseDate"),
        "last_update_time": row.get("lastUpdateDate"),
        "order_total_amount": f"{row.get('icon', '')}{row.get('orderTotalAmount', '')}",
        "is_return": bool(row.get("isReturn") or row.get("isReturnOrder")),
        "is_replacement_order": bool(row.get("isReplacementOrder") or row.get("isReplacedOrder")),
        "items": items,
    }


def sanitize_multiplatform_order(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Return customer-support-relevant multi-platform (Shopify / independent store) order fields.
    Explicitly strips internal cost/profit fields (cg_price_amount, gross_profit_amount, transaction_info).
    """
    raw_items = row.get("order_item") or []
    items = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "sku": item.get("local_sku") or item.get("sku") or item.get("msku"),
                "title": item.get("product_name") or item.get("title") or item.get("item_name"),
                "quantity": item.get("quantity"),
            }
        )

    platform_orders = []
    for p in row.get("order_platform") or []:
        if isinstance(p, dict):
            no = p.get("platform_order_name") or p.get("platform_order_no")
            if no:
                platform_orders.append(str(no))

    tracking_numbers = [
        str(x)
        for x in (row.get("tracking_no"), row.get("waybill_no"), row.get("owms_waybill_no"))
        if x
    ]

    return {
        "platform": row.get("platform_name") or row.get("platform_code"),
        "store_name": row.get("store_name"),
        "platform_order_no": platform_orders[0] if platform_orders else (row.get("reference_no") or row.get("global_order_no")),
        "global_order_no": row.get("global_order_no"),
        "order_status": row.get("status_name") or row.get("status"),
        "order_sub_status": row.get("status_sub_name"),
        "cancel_status": row.get("cancel_status"),
        "logistics_status": row.get("logistics_status"),
        "carrier_name": row.get("carrier_name"),
        "tracking_numbers": list(dict.fromkeys(tracking_numbers)),
        "warehouse": row.get("warehouse_list"),
        "destination_country": row.get("receiver_country") or row.get("receiver_country_code"),
        "purchase_time": row.get("global_purchase_time"),
        "delivery_time": row.get("global_delivery_time") or row.get("platform_delivery_time"),
        "order_total_amount": f"{row.get('amount_currency', '')} {row.get('order_total_amount', '')}".strip(),
        "items": items,
    }


class LingxingMCPService:
    """
    Strictly read-only after-sales business service built on Lingxing's official
    meta-tool MCP (`help -> search -> action`).
    """

    def __init__(self, mcp_client: RemoteMCPClient) -> None:
        self.mcp = mcp_client

    async def _call_readonly_action(self, tool_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if tool_id not in ALLOWED_LINGXING_READ_TOOL_IDS:
            return {"ok": False, "error": f"Lingxing toolId '{tool_id}' is not in the read-only allowlist."}
        raw = await self.mcp.call_tool("action", {"toolId": tool_id, "params": params})
        return _unwrap_lingxing_action_data(raw)

    async def _query_amazon_order(self, order_id: str) -> List[Dict[str, Any]]:
        """Query Amazon sales order across two rolling 360-day windows (respecting Lingxing's 12-month limit)."""
        today = dt.date.today()
        windows = [
            (today - dt.timedelta(days=360), today),
            (today - dt.timedelta(days=720), today - dt.timedelta(days=361)),
        ]
        failed = False
        for start_d, end_d in windows:
            res = await self._call_readonly_action(
                "amazon_sales_order_list",
                {
                    "startDate": start_d.isoformat(),
                    "endDate": end_d.isoformat(),
                    "pageNo": 1,
                    "pageSize": 10,
                    "isMcfOrder": "0",
                    "searchField": "amazonOrderId",
                    "searchValue": order_id,
                },
            )
            if not res.get("ok"):
                failed = True
                continue
            payload = res.get("payload") or {}
            rows = payload.get("data") or []
            if rows:
                return [sanitize_amazon_order(r) for r in rows if isinstance(r, dict)]
        if failed:
            raise RuntimeError("Lingxing Amazon lookup failed; cannot conclude order not found")
        return []

    async def _query_multiplatform_order(self, order_id: str = "", buyer_email: str = "") -> List[Dict[str, Any]]:
        """Query Shopify / independent store & multi-platform orders in Lingxing Order Management."""
        attempts: List[tuple[str, List[str]]] = []
        failed = False
        if order_id:
            clean_id = order_id.strip()
            candidates = [clean_id]
            if not clean_id.startswith("#") and clean_id.isdigit():
                candidates.append(f"#{clean_id}")
            attempts.append(("platform_order_name", candidates))
            attempts.append(("reference_no", [clean_id]))
        if buyer_email:
            attempts.append(("buyer_email", [buyer_email.strip()]))

        for field, values in attempts:
            res = await self._call_readonly_action(
                "multiplatform_order_v2_list",
                {
                    "offset": 0,
                    "length": 10,
                    "list_query_type": 1,
                    "search_field": field,
                    "search_value": values,
                },
            )
            if not res.get("ok"):
                failed = True
                continue
            payload = res.get("payload") or {}
            rows = payload.get("list") or []
            if rows:
                return [sanitize_multiplatform_order(r) for r in rows if isinstance(r, dict)]
        if failed:
            raise RuntimeError("Lingxing multi-platform lookup failed; cannot conclude order not found")
        return []

    async def query_order_by_id_or_email(
        self, order_id: str = "", buyer_email: str = ""
    ) -> Dict[str, Any]:
        """Unified read-only order lookup across Amazon + Shopify/independent store via Lingxing MCP."""
        order_id = (order_id or "").strip()
        buyer_email = (buyer_email or "").strip()
        if not order_id and not buyer_email:
            return {"status": "missing_params", "message": "Provide at least order_id or buyer_email."}

        orders: List[Dict[str, Any]] = []
        if order_id and AMAZON_ORDER_RE.match(order_id):
            orders.extend(await self._query_amazon_order(order_id))

        if not orders:
            orders.extend(await self._query_multiplatform_order(order_id=order_id, buyer_email=buyer_email))

        if not orders and order_id and not AMAZON_ORDER_RE.match(order_id):
            # Fallback check in Amazon sales orders just in case of non-standard Amazon order ID
            orders.extend(await self._query_amazon_order(order_id))

        if not orders:
            return {
                "status": "not_found",
                "message": "No matching order found in Lingxing ERP (checked Amazon and multi-platform orders).",
            }

        return {"status": "found", "source": "lingxing_mcp", "orders": orders}

    async def query_after_sales_work_orders(self, order_id: str) -> Dict[str, Any]:
        """Check whether an existing after-sales work order (return/replacement/refund) exists in Lingxing."""
        order_id = (order_id or "").strip()
        if not order_id:
            return {"status": "missing_params", "message": "Provide order_id."}

        res = await self._call_readonly_action(
            "after_sales_work_order_list",
            {
                "offset": 0,
                "length": 10,
                "searchField": "platform_order_no",
                "searchValue": order_id,
            },
        )
        if not res.get("ok"):
            return {"status": "error", "message": res.get("error", "Unknown Lingxing error")}

        payload = res.get("payload") or {}
        records = payload.get("records") or []
        return {
            "status": "found" if records else "not_found",
            "total": payload.get("total", len(records)),
            "work_orders": records[:5],
        }

    async def query_logistics_tracking(
        self, tracking_number: str = "", order_id: str = ""
    ) -> Dict[str, Any]:
        """Query parcel tracking records via Lingxing Logistics Tracking Dashboard."""
        tracking_number = (tracking_number or "").strip()
        order_id = (order_id or "").strip()
        if not tracking_number and not order_id:
            return {"status": "missing_params", "message": "Provide tracking_number or order_id."}

        search_obj: Dict[str, Any] = {}
        if tracking_number:
            search_obj["search_field"] = "tracking_no"
            search_obj["search_value"] = tracking_number
        else:
            search_obj["search_field"] = "platform_order_no"
            search_obj["search_value"] = order_id

        res = await self._call_readonly_action(
            "logistics_tracking_dashboard_list",
            {"search": search_obj},
        )
        if not res.get("ok"):
            return {"status": "error", "message": res.get("error", "Unknown Lingxing tracking error")}

        payload = res.get("payload") or {}
        records = payload.get("records") or []
        return {
            "status": "found" if records else "not_found",
            "total": payload.get("total", len(records)),
            "tracking_records": records[:5],
        }
