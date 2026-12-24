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


def upstream_error(value):
    value=str(value).lower()
    if any(s in value for s in ('429','rate limit','频率','限流')):return 'rate_limited'
    if any(s in value for s in ('403','401','permission','权限','forbidden')):return 'permission_denied'
    if any(s in value for s in ('timeout','timed out','超时')):return 'timeout'
    if any(s in value for s in ('not supported','不支持','not_exposed')):return 'unsupported'
    return 'query_failed'


class ERPQueryError(RuntimeError):
    def __init__(self,code):
        self.error_code=code
        super().__init__(code+'; cannot conclude order not found')


def _unwrap_lingxing_action_data(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Unwrap Lingxing MCP's nested {status, data: {code, data: {code, data: ...}}} envelope."""
    if resp.get("status") != "ok":
        return {"ok": False, "error": resp.get("message") or resp.get("text") or str(resp)}
    data=resp.get('data')
    for _ in range(4):
        if not isinstance(data,dict):break
        if data.get('success') is False or data.get('code') not in (None,0,1,200,'0','1','200'):
            return {'ok':False,'error':str(data.get('msg') or data.get('message') or 'upstream rejected request'),'code':data.get('code')}
        if 'data' in data and any(k in data for k in ('code','success','msg')):data=data['data']
        else:break
    if not isinstance(data,(dict,list)):return {'ok':False,'error':'Unexpected Lingxing response shape'}
    return {'ok':True,'payload':data}


def matching_metadata(row):
    """Private matching evidence: never send buyer addresses to UI/model."""
    emails=[]
    for key in ('buyer_email','buyerEmail','email'):
        value=row.get(key)
        if isinstance(value,str) and '@' in value:emails.append(value.strip().lower())
    for key in ('buyer_info','buyerInfo'):
        value=row.get(key)
        if isinstance(value,dict):
            for field in ('buyer_email','buyerEmail','email'):
                if isinstance(value.get(field),str):emails.append(value[field].strip().lower())
    return {'buyer_emails':list(set(emails)),'store_id':str(row.get('store_id') or row.get('sid') or row.get('sellerId') or '')}


def profile_buyers(row):
    """Only explicit buyer fields can own a compact order projection."""
    fields = ('buyer_email','buyerEmail')
    values = [row.get(field) for field in fields]
    for key in ('buyer_info','buyerInfo'):
        buyer = row.get(key)
        if isinstance(buyer,dict):
            values.extend(buyer.get(field) for field in (*fields,'email'))
    return sorted({value.strip().lower() for value in values if isinstance(value,str) and '@' in value})


def machine_serials(row):
    # Generic `sn` often means shipment/document number in Lingxing. Only
    # explicitly machine/device serial fields qualify, never SKU/ASIN/order IDs.
    keys=('machine_sn','device_sn','serial_number','serialNumber','machine_serial_number')
    present=any(k in row for k in keys);values=[]
    for key in keys:
        value=row.get(key)
        if isinstance(value,str) and value.strip():values.append(value.strip()[:100])
        elif isinstance(value,list):values.extend(str(v).strip()[:100] for v in value if isinstance(v,(str,int)) and str(v).strip())
    return {'status':'confirmed' if values else 'not_maintained' if present else 'not_exposed','values':list(dict.fromkeys(values))}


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
        '_match':matching_metadata(row),
        "_profile_buyer_emails": profile_buyers(row),
        "platform": "Amazon",
        "store_name": row.get("sellerName"),
        "marketplace": row.get("marketplace"),
        "platform_order_no": row.get("amazonOrderId"),
        "_profile_order_numbers": [row["amazonOrderId"]] if row.get("amazonOrderId") else [],
        "_profile_order_groups": [[row["amazonOrderId"]]] if row.get("amazonOrderId") else [],
        "order_status": row.get("orderStatus"),
        "fulfillment_channel": row.get("fulfillmentChannel"),
        "purchase_time": row.get("purchaseDateLocal") or row.get("purchaseDate"),
        "last_update_time": row.get("lastUpdateDate"),
        "order_total_amount": f"{row.get('icon', '')}{row.get('orderTotalAmount', '')}",
        "is_return": bool(row.get("isReturn") or row.get("isReturnOrder")),
        "is_replacement_order": bool(row.get("isReplacementOrder") or row.get("isReplacedOrder")),
        "items": items,
        'sn':machine_serials(row),
    }


def sanitize_multiplatform_order(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Return customer-support-relevant multi-platform (Shopify / independent store) order fields.
    Explicitly strips internal cost/profit fields (cg_price_amount, gross_profit_amount, transaction_info).
    """
    raw_items = row.get("order_item") or row.get("item_info") or []
    items = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "sku": item.get("local_sku") or item.get("sku") or item.get("msku"),
                "title": item.get("product_name") or item.get("local_product_name") or item.get("title") or item.get("item_name"),
                "quantity": item.get("quantity"),
                "_profile_order_numbers": [str(item[key]) for key in ("platform_order_name","platform_order_no") if item.get(key)],
                "_profile_line_id": str(item.get("order_item_id") or item.get("id") or ""),
                "_profile_local_sku": str(item.get("local_sku") or ""),
                "_profile_store_id": str(item.get("store_id") or ""),
            }
        )

    platform_orders = []
    order_groups = []
    for p in row.get("order_platform") or row.get("platform_info") or []:
        if isinstance(p, dict):
            no = p.get("platform_order_name") or p.get("platform_order_no")
            if no:
                platform_orders.append(str(no))
            if no:
                order_groups.append([str(p[key]) for key in ("platform_order_name","platform_order_no") if p.get(key)])
    if not order_groups:
        explicit = [str(row[key]) for key in ("platform_order_name","platform_order_no") if row.get(key)]
        order_groups = [explicit] if explicit else []

    tracking_numbers = [
        str(x)
        for x in (row.get("tracking_no"), row.get("waybill_no"), row.get("owms_waybill_no"))
        if x
    ]

    return {
        '_match':matching_metadata(row),
        "_profile_buyer_emails": profile_buyers(row),
        "platform": row.get("platform_name") or row.get("platform_code"),
        "store_name": row.get("store_name"),
        "platform_order_no": platform_orders[0] if platform_orders else (row.get("reference_no") or row.get("global_order_no")),
        "global_order_no": row.get("global_order_no"),
        "_profile_order_numbers": [value for group in order_groups for value in group],
        "_profile_order_groups": order_groups,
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
        'sn':machine_serials(row),
    }


def covered_order_page(payload, rows, limit, *, require_total=False):
    total = payload.get('total')
    if isinstance(total,str) and total.isascii() and total.isdecimal() and len(total) <= 12:
        total = int(total)
    if total is None and not require_total:
        total = len(rows)
    if require_total:
        return type(total) is int and total == len(rows) < limit
    return type(total) is int and 0 <= total <= len(rows) < limit


def public_order(row):
    """Exclude private order-to-item matching evidence from legacy tool callers."""
    result = {key:value for key,value in row.items()
              if not key.startswith(('_profile_', '_verified_outbound_'))}
    result['items'] = [{key:value for key,value in item.items() if not key.startswith('_profile_')}
                       for item in row.get('items', [])]
    return result


class LingxingMCPService:
    """
    Strictly read-only after-sales business service built on Lingxing's official
    meta-tool MCP (`help -> search -> action`).
    """

    def __init__(self, mcp_client: RemoteMCPClient) -> None:
        self.mcp = mcp_client
        self._coverage_complete=True

    async def _call_readonly_action(self, tool_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if tool_id not in ALLOWED_LINGXING_READ_TOOL_IDS:
            return {"ok": False, "error": f"Lingxing toolId '{tool_id}' is not in the read-only allowlist."}
        raw = await self.mcp.call_tool("action", {"toolId": tool_id, "params": params})
        result=_unwrap_lingxing_action_data(raw)
        if not result.get('ok'):result['error_code']=upstream_error(str(result.get('error',''))+' '+str(result.get('code','')))
        return result

    async def _query_amazon_order(self, order_id: str, *, require_total=False) -> List[Dict[str, Any]]:
        """Query Amazon sales order across two rolling 360-day windows (respecting Lingxing's 12-month limit)."""
        today = dt.date.today()
        windows = [
            (today - dt.timedelta(days=360), today),
            (today - dt.timedelta(days=720), today - dt.timedelta(days=361)),
        ]
        failed = False;failure_code='query_failed'
        for start_d, end_d in windows:
            res = await self._call_readonly_action(
                "amazon_sales_order_list",
                {
                    "startDate": start_d.isoformat(),
                    "endDate": end_d.isoformat(),
                    "pageNo": 1,
                    "pageSize": 50,
                    "isMcfOrder": "0",
                    "searchField": "amazonOrderId",
                    "searchValue": order_id,
                },
            )
            if not res.get("ok"):
                failed = True
                failure_code=res.get('error_code') or upstream_error(res.get('error'))
                if failure_code in {'rate_limited','permission_denied'}:
                    raise ERPQueryError(failure_code)
                continue
            payload = res.get("payload") or {}
            if not isinstance(payload,dict) or not isinstance(payload.get('data'),list):raise RuntimeError('Lingxing response shape mismatch')
            rows = payload['data']
            self._coverage_complete &= covered_order_page(payload,rows,50,require_total=require_total) and not failed
            if rows:
                return [sanitize_amazon_order(r) for r in rows if isinstance(r, dict)]
        if failed:
            raise ERPQueryError(failure_code)
        return []

    async def _query_multiplatform_order(self, order_id: str = "", buyer_email: str = "", *, require_total=False) -> List[Dict[str, Any]]:
        """Query Shopify / independent store & multi-platform orders in Lingxing Order Management."""
        attempts: List[tuple[str, List[str]]] = []
        failed = False;failure_code='query_failed'
        if order_id:
            clean_id = order_id.strip()
            candidates = [clean_id]
            if not clean_id.startswith("#") and (require_total or clean_id.isdigit()):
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
                    "length": 50,
                    "list_query_type": 1,
                    "search_field": field,
                    "search_value": values,
                },
            )
            if not res.get("ok"):
                failed = True
                failure_code=res.get('error_code') or upstream_error(res.get('error'))
                if failure_code in {'rate_limited','permission_denied'}:
                    raise ERPQueryError(failure_code)
                continue
            payload = res.get("payload") or {}
            if not isinstance(payload,dict) or not isinstance(payload.get('list'),list):raise RuntimeError('Lingxing response shape mismatch')
            rows = payload['list']
            self._coverage_complete &= covered_order_page(payload,rows,50,require_total=require_total) and not failed
            if rows:
                result=[]
                for row in rows:
                    if not isinstance(row,dict):continue
                    value=sanitize_multiplatform_order(row)
                    # A combined/split OMS row may represent multiple platform
                    # orders. Preserve the exact queried order, never assume the
                    # first nested number identifies the customer's purchase.
                    known=value['_profile_order_numbers']
                    if order_id:
                        exact=next((n for n in known if n.lstrip('#').upper()==order_id.lstrip('#').upper()),None)
                        if exact:value['platform_order_no']=exact
                        elif known:continue
                    result.append(value)
                if result:
                    return result
        if failed:
            raise ERPQueryError(failure_code)
        return []

    async def query_profile_orders(self, order_id: str) -> Dict[str, Any]:
        return await self.query_order_by_id_or_email(order_id=order_id, include_profile_evidence=True)

    async def query_order_by_id_or_email(
        self, order_id: str = "", buyer_email: str = "", *, include_profile_evidence=False
    ) -> Dict[str, Any]:
        """Unified read-only order lookup across Amazon + Shopify/independent store via Lingxing MCP."""
        order_id = (order_id or "").strip()
        buyer_email = (buyer_email or "").strip()
        if not order_id and not buyer_email:
            return {"status": "missing_params", "message": "Provide at least order_id or buyer_email."}

        orders: List[Dict[str, Any]] = []
        self._coverage_complete=True
        if order_id and AMAZON_ORDER_RE.match(order_id):
            orders.extend(await self._query_amazon_order(order_id,require_total=include_profile_evidence))

        if not orders or include_profile_evidence:
            orders.extend(await self._query_multiplatform_order(order_id=order_id,buyer_email=buyer_email,
                                                                require_total=include_profile_evidence))

        if not orders:
            return {
                "status": "not_found",
                "coverage_complete": self._coverage_complete,
                "message": "No matching result within the queried scope; this does not establish that the customer did not purchase. Amazon buyer-email lookup is not supported by this adapter.",
            }

        return {"status": "found", "source": "lingxing_mcp",
                "orders": orders if include_profile_evidence else [public_order(row) for row in orders],
                'coverage_complete':self._coverage_complete}

    async def query_after_sales_work_orders(self, order_id: str, store_id: str = '') -> Dict[str, Any]:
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
                **({'storeIds':[store_id]} if store_id else {}),
            },
        )
        if not res.get("ok"):
            return {"status": res.get('error_code') or upstream_error(res.get('error')), "message": '售后只读查询失败，未作业务决定。'}

        payload = res.get("payload") or {}
        if not isinstance(payload,dict) or not isinstance(payload.get('records'),list):return {'status':'query_failed','message':'售后返回结构未识别，不能判断没有工单。'}
        records = payload.get("records") or []
        return {
            "status": "found" if records else "not_found",
            "total": payload.get("total", len(records)),
            "work_orders": [{k:v for k,v in r.items() if k in {'work_order_no','platform_order_no','global_order_no','store_id','store_name','type','type_name','status','status_name','approve_status','refund_status','return_status','gmt_create','finish_time'}} for r in records[:10] if isinstance(r,dict)],
        }

    async def query_logistics_tracking(
        self, tracking_number: str = "", order_id: str = "", store_id: str = ''
    ) -> Dict[str, Any]:
        """Query parcel tracking records via Lingxing Logistics Tracking Dashboard."""
        tracking_number = (tracking_number or "").strip()
        order_id = (order_id or "").strip()
        if not tracking_number and not order_id:
            return {"status": "missing_params", "message": "Provide tracking_number or order_id."}

        search_obj: Dict[str, Any] = {}
        if tracking_number:
            search_obj["search_field"] = "query_no"
            search_obj["search_value"] = tracking_number
        else:
            search_obj["search_field"] = "platform_no"
            search_obj["search_value"] = order_id

        res = await self._call_readonly_action(
            "logistics_tracking_dashboard_list",
            {"search": {**search_obj,'page':1,'length':20,**({'store_ids':[store_id]} if store_id else {})}},
        )
        if not res.get("ok"):
            return {"status": res.get('error_code') or upstream_error(res.get('error')), "message": '物流只读查询失败，未判断送达。'}

        payload = res.get("payload") or {}
        if not isinstance(payload,dict) or not isinstance(payload.get('records'),list):return {'status':'query_failed','message':'物流返回结构未识别，不能判断没有记录。'}
        records = payload.get("records") or []
        return {
            "status": "found" if records else "not_found",
            "total": payload.get("total", len(records)),
            "tracking_records": [{k:v for k,v in r.items() if k in {'platform_no','order_no','query_no','store_id','store_name','status','status_name','carrier_name','shipped_at','delivered_time','last_event','last_event_time','tracking_number'}} for r in records[:10] if isinstance(r,dict)],
        }
