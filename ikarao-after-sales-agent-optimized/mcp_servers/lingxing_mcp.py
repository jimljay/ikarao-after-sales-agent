from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict

# Allow running directly as `python3 mcp_servers/lingxing_mcp.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.fastmcp import FastMCP  # type: ignore

from app.lingxing_client import LingxingClient

mcp = FastMCP("Ikarao-Lingxing-ERP")

_client = LingxingClient(
    app_id=os.getenv("LINGXING_APP_ID", ""),
    app_secret=os.getenv("LINGXING_APP_SECRET", ""),
    base_url=os.getenv("LINGXING_BASE_URL", "https://openapi.lingxing.com"),
    rules_dir=PROJECT_ROOT / "rules",
    skills_dir=PROJECT_ROOT / "skills",
)


@mcp.tool()
async def query_order_by_id_or_email(order_id: str = "", buyer_email: str = "") -> Dict[str, Any]:
    """Query Ikarao Amazon or independent store order details in Lingxing ERP by order ID or buyer email."""
    return await _client.query_order_by_id_or_email(order_id=order_id, buyer_email=buyer_email)


@mcp.tool()
async def query_logistics_tracking(tracking_number: str) -> Dict[str, Any]:
    """Query real-time parcel tracking milestones by tracking number via Lingxing ERP."""
    return await _client.query_logistics_tracking(tracking_number=tracking_number)


@mcp.tool()
def search_after_sales_kb(topic: str) -> Dict[str, Any]:
    """Search Ikarao local after-sales SOPs and brand guardrail policies."""
    return _client.search_after_sales_kb(topic=topic)


if __name__ == "__main__":
    mcp.run(transport="stdio")
