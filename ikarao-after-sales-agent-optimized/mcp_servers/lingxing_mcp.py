from __future__ import annotations

import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

# Allow running directly as `python3 mcp_servers/lingxing_mcp.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.fastmcp import FastMCP  # type: ignore

from app.agent_runner import AfterSalesAgentRunner
from app.config import Settings

mcp = FastMCP("Ikarao-Lingxing-ERP")

@lru_cache(maxsize=1)
def get_runner() -> AfterSalesAgentRunner:
    return AfterSalesAgentRunner(Settings.from_env())


@mcp.tool()
async def query_order_by_id_or_email(order_id: str = "", buyer_email: str = "") -> Dict[str, Any]:
    """Query Ikarao Amazon or independent store order details in Lingxing ERP by order ID or buyer email."""
    return await get_runner()._execute_tool("query_order_by_id_or_email", {"order_id": order_id, "buyer_email": buyer_email})


@mcp.tool()
async def query_logistics_tracking(tracking_number: str = "", order_id: str = "") -> Dict[str, Any]:
    """Query real-time parcel tracking milestones by tracking number via Lingxing ERP."""
    return await get_runner()._execute_tool("query_logistics_tracking", {"tracking_number": tracking_number, "order_id": order_id})


@mcp.tool()
async def query_after_sales_work_orders(order_id: str) -> Dict[str, Any]:
    """Read existing after-sales work orders; never creates/refunds/replaces orders."""
    return await get_runner()._execute_tool("query_after_sales_work_orders", {"order_id": order_id})


@mcp.tool()
def search_after_sales_kb(topic: str) -> Dict[str, Any]:
    """Search Ikarao local after-sales SOPs and brand guardrail policies."""
    return get_runner().lingxing.search_after_sales_kb(topic=topic)


if __name__ == "__main__":
    mcp.run(transport="stdio")
