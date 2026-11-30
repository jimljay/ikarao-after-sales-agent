#!/usr/bin/env python3
"""
Verify local credentials for:
  1. Active LLM Provider (DeepSeek / OpenAI-compatible / Gemini)
  2. Lingxing ERP OpenAPI (token + optional sample order lookup)
  3. Gmail OAuth2 Refresh Token (profile check)

Usage:
  python3 scripts/verify_connections.py [--order-id 114-1508017-9057041]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _load_dotenv_fallback(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


try:
    from dotenv import load_dotenv  # type: ignore

    load_dotenv(PROJECT_ROOT / ".env")
except ImportError:
    _load_dotenv_fallback(PROJECT_ROOT / ".env")

from app.config import Settings
from app.lingxing_client import LingxingClient
from app.lingxing_mcp_service import ALLOWED_LINGXING_READ_TOOL_IDS, LingxingMCPService
from app.llm_providers import build_llm_provider
from app.mcp_client import RemoteMCPClient


async def check_llm(settings: Settings) -> None:
    print(f"\n[1/3] Checking LLM Provider ({settings.llm_provider} / {settings.llm_model})...")
    if not settings.llm_api_key:
        print("  - SKIP: LLM_API_KEY not set in .env")
        return
    try:
        provider = build_llm_provider(settings)
        reply = await provider.ping()
        print(
            f"  - OK: provider={provider.provider_name}, model={settings.llm_model}, "
            f"images={provider.supports_images}, videos={provider.supports_videos}, reply={reply!r}"
        )
    except Exception as exc:
        print(f"  - FAIL: {type(exc).__name__}: {exc}")


async def check_lingxing(settings: Settings, order_id: str) -> None:
    print(f"\n[2/3] Checking Lingxing ERP (mode={settings.lingxing_mode})...")
    if settings.lingxing_mode == "mcp":
        mcp = RemoteMCPClient(
            url=settings.lingxing_mcp_url,
            api_key=settings.lingxing_mcp_key,
            auth_header=settings.lingxing_mcp_auth_header,
            readonly_guard=settings.lingxing_mcp_readonly_guard,
            tool_allowlist=settings.lingxing_mcp_tool_allowlist,
        )
        try:
            init_res = await mcp.initialize()
            tools = await mcp.list_tools(force_refresh=True)
            server_info = (init_res.get("serverInfo") or {}) if isinstance(init_res, dict) else {}
            print(
                f"  - OK: connected to Lingxing MCP ({server_info.get('name', 'remote')} "
                f"{server_info.get('version', '')}), meta-tools={[t.name for t in tools]}"
            )
            print(f"  - Read-only business toolId allowlist: {sorted(ALLOWED_LINGXING_READ_TOOL_IDS)}")
            if order_id:
                svc = LingxingMCPService(mcp)
                res = await svc.query_order_by_id_or_email(order_id=order_id)
                print(f"  - Live order lookup ({order_id}): status={res.get('status')}, count={len(res.get('orders', []))}")
                if res.get("orders"):
                    first = res["orders"][0]
                    print(
                        f"    platform={first.get('platform')}, store={first.get('store_name')}, "
                        f"status={first.get('order_status')}, purchased={first.get('purchase_time')}"
                    )
        except Exception as exc:
            print(f"  - FAIL: {type(exc).__name__}: {exc}")
        return

    if settings.lingxing_mode == "openapi":
        client = LingxingClient(
            app_id=settings.lingxing_app_id,
            app_secret=settings.lingxing_app_secret,
            base_url=settings.lingxing_base_url,
        )
        try:
            token = await client._get_access_token()
            print(f"  - OK: access_token obtained (len={len(token)})")
            if order_id:
                res = await client.query_order_by_id_or_email(order_id=order_id)
                print(f"  - Order lookup ({order_id}): status={res.get('status')}, count={len(res.get('orders', []))}")
                if res.get("orders"):
                    first = res["orders"][0]
                    print(
                        f"    platform={first.get('platform')}, store={first.get('store_name')}, "
                        f"status={first.get('order_status')}"
                    )
        except Exception as exc:
            print(f"  - FAIL: {type(exc).__name__}: {exc}")
        return

    print("  - SKIP: set LINGXING_MCP_URL + LINGXING_MCP_KEY (recommended) or LINGXING_APP_ID/SECRET in .env")


def check_gmail_oauth(settings: Settings) -> None:
    print("\n[3/3] Checking Cloud Run Gmail OAuth2 Refresh Token...")
    if not (settings.gmail_client_id and settings.gmail_client_secret and settings.gmail_refresh_token):
        print("  - SKIP: GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN not set in .env")
        return
    try:
        from app.gmail_client import GmailServiceClient

        gmail = GmailServiceClient(
            client_id=settings.gmail_client_id,
            client_secret=settings.gmail_client_secret,
            refresh_token=settings.gmail_refresh_token,
            support_email=settings.support_email,
        )
        profile = gmail.service.users().getProfile(userId="me").execute()
        print(f"  - OK: connected mailbox={profile.get('emailAddress')}, messagesTotal={profile.get('messagesTotal')}")
    except Exception as exc:
        print(f"  - FAIL: {type(exc).__name__}: {exc}")


async def _run_all(settings: Settings, order_id: str) -> None:
    await check_llm(settings)
    await check_lingxing(settings, order_id)
    check_gmail_oauth(settings)


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Ikarao after-sales agent external connections.")
    parser.add_argument("--order-id", default="", help="Optional real Amazon/store order ID to test Lingxing lookup.")
    args = parser.parse_args()

    settings = Settings.from_env()
    asyncio.run(_run_all(settings, args.order_id))
    print()


if __name__ == "__main__":
    main()
