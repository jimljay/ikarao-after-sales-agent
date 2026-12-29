from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.agent_runner import (
    AfterSalesAgentRunner,
    apply_safety_guardrails,
    load_rules_and_skills,
    parse_agent_json,
)
from app.config import PROJECT_ROOT, Settings
from app.email_parser import (
    extract_email_address,
    extract_external_media_links,
    extract_order_id_hints,
    html_to_plain_text,
    is_website_support_form,
    parse_website_form_submission,
    should_skip_message,
    strip_quoted_reply,
)
from app.emotion_guardrails import analyze_customer_emotion_and_risk, inspect_draft_reply_compliance
from app.lingxing_client import LingxingClient, _normalize_aes_key, _stringify_sign_value
from app.lingxing_mcp_service import (
    ALLOWED_LINGXING_READ_TOOL_IDS,
    LingxingMCPService,
    sanitize_amazon_order,
    sanitize_multiplatform_order,
)
from app.llm_providers import (
    BaseLLMProvider,
    GeminiProvider,
    LLMGenerationResult,
    OpenAICompatibleProvider,
    build_llm_provider,
    normalize_chat_completions_url,
)
from app.mcp_client import (
    RemoteMCPClient,
    _extract_mcp_call_result,
    is_readonly_tool_name,
    parse_sse_jsonrpc_messages,
)
from app.state_store import SQLiteStateStore


class TestEmailParser(unittest.TestCase):
    def test_html_to_plain_text_strips_scripts_and_tags(self) -> None:
        html = "<html><head><style>.x{color:red}</style></head><body><p>Hello <b>Ikarao</b>,</p><div>Order #IK9988</div><script>alert(1)</script></body></html>"
        text = html_to_plain_text(html)
        self.assertIn("Hello Ikarao,", text)
        self.assertIn("Order #IK9988", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("color:red", text)

    def test_strip_quoted_reply_removes_history(self) -> None:
        body = (
            "Here is my Amazon order ID: 111-1234567-7654321.\n\n"
            "On Thu, Nov 26, 2026 at 10:00 AM Support <support@ikarao.com> wrote:\n"
            "> Could you please share your order number?\n"
        )
        cleaned = strip_quoted_reply(body)
        self.assertEqual(cleaned, "Here is my Amazon order ID: 111-1234567-7654321.")

    def test_should_skip_auto_reply_and_self(self) -> None:
        skip, reason = should_skip_message(
            {"From": "Customer <c@example.com>", "Auto-Submitted": "auto-replied"},
            support_email="support@ikarao.com",
        )
        self.assertTrue(skip)
        self.assertIn("auto_reply_header", reason)

        skip_self, reason_self = should_skip_message(
            {"From": "Ikarao Support <support@ikarao.com>", "Subject": "Re: Help"},
            support_email="support@ikarao.com",
        )
        self.assertTrue(skip_self)
        self.assertEqual(reason_self, "latest_message_from_support_self")

        skip_mailsuite, reason_ms = should_skip_message(
            {"From": "Mailsuite Reminder <reminder@mailsuite.com>", "Subject": "Re: Question about Auto-Tune"},
            support_email="support@ikarao.com",
        )
        self.assertTrue(skip_mailsuite)
        self.assertIn("ignored_sender", reason_ms)

        skip_ok, _ = should_skip_message(
            {"From": "Jane Doe <jane@gmail.com>", "Subject": "Break X2 mic pairing"},
            support_email="support@ikarao.com",
        )
        self.assertFalse(skip_ok)

    def test_extract_order_id_hints(self) -> None:
        text = "Hi, my Amazon order is 114-9876543-1234567 and my web store order is #IK202688."
        hints = extract_order_id_hints(text)
        self.assertIn("114-9876543-1234567", hints)
        self.assertIn("IK202688", hints)

    def test_extract_email_address(self) -> None:
        self.assertEqual(extract_email_address("Jane Doe <JANE@Example.com>"), "jane@example.com")


class TestStateStore(unittest.TestCase):
    def test_sqlite_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "state.db")
            store = SQLiteStateStore(db_path)
            self.assertFalse(store.is_processed("msg-001"))
            store.mark_processed("msg-001", "thr-001", "AI-Draft-Ready")
            self.assertTrue(store.is_processed("msg-001"))
            self.assertFalse(store.is_processed("msg-002"))


class TestAgentGuardrailsAndKnowledge(unittest.TestCase):
    def test_load_rules_and_skills(self) -> None:
        prompt = load_rules_and_skills(PROJECT_ROOT / "rules", PROJECT_ROOT / "skills")
        self.assertIn("Ikarao", prompt)
        self.assertIn("app-6month-activation", prompt)
        self.assertIn("Break X2", prompt)
        self.assertIn("Shell S3", prompt)

    def test_parse_agent_json_with_fences(self) -> None:
        raw = '```json\n{"status_label":"AI-Draft-Ready","detected_category":"shipping","internal_summary":"已核实物流","draft_reply":"Hi there"}\n```'
        parsed = parse_agent_json(raw)
        self.assertEqual(parsed["status_label"], "AI-Draft-Ready")
        self.assertEqual(parsed["draft_reply"], "Hi there")

    def test_safety_keyword_forces_escalation_with_internal_note(self) -> None:
        parsed = {
            "status_label": "AI-Draft-Ready",
            "detected_category": "power",
            "internal_summary": "客户反馈设备问题",
            "draft_reply": "Please try restarting the device.",
        }
        guarded = apply_safety_guardrails(
            parsed,
            latest_customer_text="My speaker started smoking and smells like burning plastic!",
        )
        self.assertEqual(guarded["status_label"], "AI-Escalation")
        self.assertTrue(guarded["draft_reply"].startswith("[INTERNAL NOTE:"))

    def test_refund_threat_forces_escalation(self) -> None:
        parsed = {
            "status_label": "AI-Draft-Ready",
            "detected_category": "refund",
            "internal_summary": "客户要求退款",
            "draft_reply": "Let us check your order.",
        }
        guarded = apply_safety_guardrails(
            parsed,
            latest_customer_text="I want a full refund or I will file a chargeback.",
        )
        self.assertEqual(guarded["status_label"], "AI-Escalation")
        self.assertIn("[INTERNAL NOTE:", guarded["draft_reply"])

    def test_lingxing_helpers_and_local_kb_search(self) -> None:
        self.assertEqual(len(_normalize_aes_key("ak_test")), 16)
        self.assertIsNone(_stringify_sign_value(""))
        self.assertEqual(_stringify_sign_value(["111-222"]), '["111-222"]')

        client = LingxingClient(
            app_id="",
            app_secret="",
            rules_dir=PROJECT_ROOT / "rules",
            skills_dir=PROJECT_ROOT / "skills",
        )
        kb = client.search_after_sales_kb("6-month activation", include_internal_paths=True)
        self.assertEqual(kb["status"], "found")
        self.assertTrue(any("app-6month-activation" in m["source"] for m in kb["matches"]))

    def test_uninspected_attachment_forces_escalation_in_text_only_mode(self) -> None:
        parsed = {
            "status_label": "AI-Draft-Ready",
            "detected_category": "screen",
            "internal_summary": "客户反馈屏幕花屏",
            "draft_reply": "Please try restarting your device.",
        }
        guarded = apply_safety_guardrails(
            parsed,
            latest_customer_text="See attached video of my screen.",
            uninspected_attachments=["screen_bug.mp4 (video/mp4, 4200KB)"],
        )
        self.assertEqual(guarded["status_label"], "AI-Escalation")
        self.assertIn("screen_bug.mp4", guarded["draft_reply"])
        self.assertTrue(guarded["draft_reply"].startswith("[INTERNAL NOTE:"))


class TestProcessTicket(unittest.IsolatedAsyncioTestCase):
    async def test_escalation_summary_and_customer_draft_are_separate(self) -> None:
        with patch.dict(os.environ, {"LLM_PROVIDER": "deepseek"}, clear=True), patch("dotenv.load_dotenv"):
            settings = Settings.from_env()
        internal_note = "客户反馈音箱无法开机，请人工核查故障。"
        reply_body = "Please send a photo of the serial number so our technical team can review the issue."
        response = {
            "status_label": "AI-Escalation",
            "detected_category": "power",
            "internal_summary": internal_note,
            "draft_reply": f"[INTERNAL NOTE: {internal_note}]\n\n---\n\n{reply_body}\n\nBest regards,\nIkarao Support",
        }
        provider = BaseLLMProvider(settings)
        provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
            json.dumps(response, ensure_ascii=False), "deepseek", settings.llm_model, [], [],
        ))
        runner = AfterSalesAgentRunner(settings, provider=provider)
        thread = {"turns": [{"role": "customer", "body": "My speaker won't turn on."}], "reply_language": "en"}

        with patch("app.customer_erp.prepare", return_value={"status": "unavailable", "orders": []}) as erp:
            result = await runner.process_ticket(thread)

        erp.assert_not_awaited()
        self.assertEqual(result["erp_status"], "manual_verification")
        self.assertEqual([t.name for t in provider.generate_with_tools.call_args.kwargs["tools"]],
                         ["search_after_sales_kb"])
        provider.generate_with_tools.assert_awaited_once()
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["status_label"], "AI-Escalation")
        self.assertEqual(result["priority_level"], "L3")
        self.assertIn(internal_note, result["internal_summary"])
        self.assertIn("需转技术团队人工核查", result["internal_summary"])
        self.assertEqual(result["draft_reply"], reply_body)


class TestUnifiedLLMProviders(unittest.TestCase):
    def test_normalize_chat_completions_url(self) -> None:
        self.assertEqual(
            normalize_chat_completions_url("https://api.deepseek.com"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            normalize_chat_completions_url("https://api.deepseek.com/v1/"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            normalize_chat_completions_url("https://api.deepseek.com/v1/chat/completions"),
            "https://api.deepseek.com/v1/chat/completions",
        )

    def test_settings_switches_between_deepseek_and_gemini(self) -> None:
        backup = dict(os.environ)
        try:
            for k in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL", "GEMINI_API_KEY", "DEEPSEEK_API_KEY"):
                os.environ.pop(k, None)

            os.environ["LLM_PROVIDER"] = "deepseek"
            os.environ["LLM_API_KEY"] = "sk-ds-test-123"
            s_ds = Settings.from_env()
            p_ds = build_llm_provider(s_ds)
            self.assertIsInstance(p_ds, OpenAICompatibleProvider)
            self.assertEqual(s_ds.llm_model, "deepseek-chat")
            self.assertEqual(s_ds.llm_base_url, "https://api.deepseek.com")
            self.assertFalse(p_ds.supports_images)
            self.assertFalse(p_ds.supports_videos)

            os.environ["LLM_PROVIDER"] = "gemini"
            os.environ["LLM_API_KEY"] = "AIza-test-456"
            s_gm = Settings.from_env()
            p_gm = build_llm_provider(s_gm)
            self.assertIsInstance(p_gm, GeminiProvider)
            self.assertEqual(s_gm.llm_model, "gemini-2.5-pro")
            self.assertTrue(p_gm.supports_images)
            self.assertTrue(p_gm.supports_videos)
        finally:
            os.environ.clear()
            os.environ.update(backup)

    def test_deepseek_provider_marks_attachments_uninspected(self) -> None:
        backup = dict(os.environ)
        try:
            os.environ["LLM_PROVIDER"] = "deepseek"
            os.environ["LLM_API_KEY"] = "sk-ds-test-123"
            os.environ["LLM_SUPPORTS_VISION"] = "false"
            provider = build_llm_provider(Settings.from_env())
            assert isinstance(provider, OpenAICompatibleProvider)
            msg, uninspected = provider._build_user_message(
                "Help with my speaker",
                [{"filename": "broken.jpg", "mime_type": "image/jpeg", "size": 51200, "bytes": b"1234"}],
            )
            self.assertEqual(len(uninspected), 1)
            self.assertIn("broken.jpg", uninspected[0])
            self.assertIn("TEXT-ONLY MODEL MODE", msg["content"])
        finally:
            os.environ.clear()
            os.environ.update(backup)


class TestRemoteLingxingMCP(unittest.TestCase):
    def test_readonly_tool_guard(self) -> None:
        self.assertTrue(is_readonly_tool_name("list_orders"))
        self.assertTrue(is_readonly_tool_name("get_order_detail"))
        self.assertTrue(is_readonly_tool_name("query_logistics_tracking"))
        self.assertFalse(is_readonly_tool_name("create_order"))
        self.assertFalse(is_readonly_tool_name("cancel_shipment"))
        self.assertFalse(is_readonly_tool_name("order_delete"))
        self.assertFalse(is_readonly_tool_name("refund_payment"))

    def test_parse_sse_jsonrpc_messages(self) -> None:
        sse = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"list_orders"}]}}\n\n'
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{\\"ok\\":true}"}]}}\n\n'
        )
        msgs = parse_sse_jsonrpc_messages(sse)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["id"], 1)
        self.assertEqual(msgs[1]["id"], 2)

    def test_extract_mcp_call_result_json_and_text(self) -> None:
        res_json = _extract_mcp_call_result(
            {"content": [{"type": "text", "text": '{"order_status":"Shipped","tracking":"1Z999"}'}]}
        )
        self.assertEqual(res_json["status"], "ok")
        self.assertEqual(res_json["data"]["order_status"], "Shipped")

        res_err = _extract_mcp_call_result(
            {"isError": True, "content": [{"type": "text", "text": "Invalid order number"}]}
        )
        self.assertEqual(res_err["status"], "error")
        self.assertIn("Invalid order number", res_err["text"])

    def test_lingxing_mode_priority_mcp_over_openapi(self) -> None:
        backup = dict(os.environ)
        try:
            for k in ("LINGXING_MCP_URL", "LINGXING_MCP_KEY", "LINGXING_APP_ID", "LINGXING_APP_SECRET"):
                os.environ.pop(k, None)

            self.assertEqual(Settings.from_env().lingxing_mode, "none")

            os.environ["LINGXING_APP_ID"] = "ak_123"
            os.environ["LINGXING_APP_SECRET"] = "sec_456"
            self.assertEqual(Settings.from_env().lingxing_mode, "openapi")

            os.environ["LINGXING_MCP_URL"] = "https://openmcp.lingxing.com/mcp-servers/lingxing-mcp"
            os.environ["LINGXING_MCP_KEY"] = "mcp_token_xyz"
            s = Settings.from_env()
            self.assertEqual(s.lingxing_mode, "mcp")
            self.assertTrue(s.lingxing_mcp_readonly_guard)
        finally:
            os.environ.clear()
            os.environ.update(backup)

    def test_remote_mcp_client_filters_mutating_tools_and_preserves_session(self) -> None:
        import asyncio
        import json as _json

        class _FakeMCPClient(RemoteMCPClient):
            def __init__(self) -> None:
                super().__init__(
                    url="https://fake.lingxing.local/mcp",
                    api_key="test-key",
                    readonly_guard=True,
                )
                self.seen_headers = []

            async def _post_raw(self, payload):
                self.seen_headers.append(self._headers())
                method = payload.get("method")
                if method == "initialize":
                    return (
                        200,
                        {"content-type": "application/json", "mcp-session-id": "sess-abc-123"},
                        _json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"serverInfo": {"name": "lingxing"}}}),
                    )
                if method == "notifications/initialized":
                    return (202, {}, "")
                if method == "tools/list":
                    return (
                        200,
                        {"content-type": "text/event-stream"},
                        'event: message\ndata: {"jsonrpc":"2.0","id":' + str(payload["id"]) + ',"result":{"tools":['
                        '{"name":"list_mp_orders","description":"List multi-platform orders","inputSchema":{"type":"object","properties":{"order_no":{"type":"string"}}}},'
                        '{"name":"delete_order","description":"Dangerous delete","inputSchema":{"type":"object"}}'
                        "]}}\n\n",
                    )
                if method == "tools/call":
                    return (
                        200,
                        {"content-type": "application/json"},
                        _json.dumps({
                            "jsonrpc": "2.0",
                            "id": payload["id"],
                            "result": {"content": [{"type": "text", "text": '{"platform":"Amazon","status":"Delivered"}'}]},
                        }),
                    )
                raise AssertionError(f"Unexpected method: {method}")

        async def _run():
            client = _FakeMCPClient()
            tools = await client.list_tools()
            self.assertEqual([t.name for t in tools], ["list_mp_orders"])
            self.assertEqual(client._session_id, "sess-abc-123")
            # Session ID + X-Mcp-Key must be sent on subsequent requests
            self.assertEqual(client.seen_headers[-1]["Mcp-Session-Id"], "sess-abc-123")
            self.assertEqual(client.seen_headers[-1]["X-Mcp-Key"], "test-key")

            blocked = await client.call_tool("delete_order", {})
            self.assertEqual(blocked["status"], "blocked")

            ok = await client.call_tool("list_mp_orders", {"order_no": "114-1234567-7654321"})
            self.assertEqual(ok["status"], "ok")
            self.assertEqual(ok["data"]["platform"], "Amazon")

        asyncio.run(_run())

    def test_lingxing_mcp_service_blocks_write_tool_ids_and_strips_profit(self) -> None:
        import asyncio

        class _StubMCP(RemoteMCPClient):
            def __init__(self) -> None:
                super().__init__(url="https://fake.local/mcp", api_key="k", readonly_guard=False)

            async def call_tool(self, name, arguments=None):
                raise AssertionError("Should never reach remote call for disallowed write toolId")

        svc = LingxingMCPService(_StubMCP())
        res = asyncio.run(svc._call_readonly_action("advertising_create_sb_campaign", {}))
        self.assertFalse(res["ok"])
        self.assertIn("not in the read-only allowlist", res["error"])
        self.assertNotIn("advertising_create_sb_campaign", ALLOWED_LINGXING_READ_TOOL_IDS)

        sanitized = sanitize_multiplatform_order(
            {
                "platform_name": "Shopify",
                "store_name": "ikarao.com_独立站",
                "global_order_no": "103771371519327553",
                "status_name": "已发货",
                "cg_price_amount": "-1738.00",
                "gross_profit_amount": "214.87",
                "transaction_info": {"profit_rate": "42.63%"},
                "waybill_no": "G10693-261130-0258",
            }
        )
        self.assertEqual(sanitized["platform"], "Shopify")
        self.assertNotIn("cg_price_amount", sanitized)
        self.assertNotIn("gross_profit_amount", sanitized)
        self.assertNotIn("transaction_info", sanitized)

        amz = sanitize_amazon_order(
            {
                "amazonOrderId": "114-1508017-9057041",
                "sellerName": "香港奥卡-US",
                "orderStatus": "Shipped",
                "slist": [{"asin": "B0CLLT85Y6", "sku": "A1032A1005MGBK", "quantityOrdered": 1}],
            }
        )
        self.assertEqual(amz["platform"], "Amazon")
        self.assertEqual(amz["items"][0]["asin"], "B0CLLT85Y6")


class TestWebsiteFormsMediaLinksAndLabels(unittest.TestCase):
    def test_website_form_bypasses_noreply_and_parses_fields(self) -> None:
        headers = {
            "From": "Ikarao <no-reply@powerfulform.com>",
            "Subject": "Thanks for submitting!",
            "List-Unsubscribe": "<https://example.com/unsub>",
        }
        self.assertTrue(is_website_support_form(headers))
        skip, reason = should_skip_message(headers, support_email="support@ikarao.com")
        self.assertFalse(skip, f"Website support form should not be skipped: {reason}")

        body = (
            "Ikarao\nThank you for your submission\n"
            "- Name: Demo User\n"
            "- Email: DemoUser@Example.COM\n"
            "- Country: United States\n"
            "- Purchase Platform: Ikarao Store\n"
            "- Order Number : IKA5257\n"
            "- Select Product Model: Ikarao Shell S1\n"
            "- Description Of Problem: Will not turn on\n"
            "- Send a photo of your SN Number:\n"
            "https://jfleckh8.r.us-east-2.awstrack.me/L0/https:%2F%2Fglobo.sfo2.cdn.digitaloceanspaces.com%2Ffiles%2Fikaraoo.myshopify.com%2Fphoto.jpg/1/abc\n"
            "20261124_152801.jpg\n"
        )
        parsed = parse_website_form_submission(body)
        self.assertEqual(parsed["customer_name"], "Demo User")
        self.assertEqual(parsed["customer_email"], "demouser@example.com")
        self.assertEqual(parsed["order_number"], "IKA5257")
        self.assertEqual(parsed["product_model"], "Ikarao Shell S1")
        self.assertEqual(parsed["problem_description"], "Will not turn on")

        hints = extract_order_id_hints(body)
        self.assertIn("IKA5257", hints)

    def test_extract_external_media_links_ignores_official_docs(self) -> None:
        text = (
            "Watch tutorial: https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view\n"
            "Quick start: https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link\n"
            "Customer video: https://photos.app.goo.gl/TestVideoXYZ\n"
            "Customer clip: https://drive.google.com/file/d/1UserClipAbc123/view\n"
        )
        links = extract_external_media_links(text)
        self.assertEqual(
            links,
            [
                "https://photos.app.goo.gl/TestVideoXYZ",
                "https://drive.google.com/file/d/1UserClipAbc123/view",
            ],
        )

    def test_external_media_links_force_escalation_in_guardrails(self) -> None:
        parsed = {
            "status_label": "AI-Draft-Ready",
            "detected_category": "power",
            "internal_summary": "客户反馈无法开机",
            "draft_reply": "Thank you for contacting Ikarao Team.",
        }
        guarded = apply_safety_guardrails(
            parsed,
            latest_customer_text="Here is a video of my speaker.",
            external_media_links=["https://photos.app.goo.gl/TestVideoXYZ"],
        )
        self.assertEqual(guarded["status_label"], "AI-Escalation")
        self.assertIn("https://photos.app.goo.gl/TestVideoXYZ", guarded["draft_reply"])
        self.assertTrue(guarded["draft_reply"].startswith("[INTERNAL NOTE:"))

    def test_configurable_gmail_labels_and_production_sop_content(self) -> None:
        backup = dict(os.environ)
        try:
            os.environ["LABEL_DRAFT_READY"] = "openclaw-草稿待审"
            os.environ["LABEL_NEED_ORDER_ID"] = "openclaw-草稿待审"
            os.environ["LABEL_ESCALATION"] = "openclaw-需人工处理"
            os.environ["LABEL_PROCESSED"] = "openclaw-待分类"
            s = Settings.from_env()
            self.assertEqual(s.label_map["AI-Draft-Ready"], "openclaw-草稿待审")
            self.assertEqual(s.label_map["AI-Escalation"], "openclaw-需人工处理")
            self.assertEqual(s.label_processed, "openclaw-待分类")
        finally:
            os.environ.clear()
            os.environ.update(backup)

        sop = (PROJECT_ROOT / "skills" / "general-after-sales" / "SKILL.md").read_text(encoding="utf-8")
        for marker in ("five times", "904", "Parental Controls", "MICBOX PRO", "track123.com"):
            self.assertIn(marker, sop)


class TestPhase3BRegressions(unittest.TestCase):
    sop_path = PROJECT_ROOT / "skills" / "general-after-sales" / "SKILL.md"
    rules_path = PROJECT_ROOT / "rules" / "brand_tone_and_guardrails.md"

    def test_stage_2_sop_and_brand_rules_are_loaded_and_consistent(self) -> None:
        prompt = load_rules_and_skills(PROJECT_ROOT / "rules", PROJECT_ROOT / "skills")
        for path, markers in (
            (self.sop_path, (
                "≤ 5 total emails",
                "≤ 3 total emails",
                "Excluded from Loop Count",
                "Well-Lit",
                "Full Frame",
                "Confirmed Live Wall Outlet",
                "10–30s Continuous Video",
                "Clear SN Photo",
                "protective film / insulating paper",
                "Slot-Swap Isolation Test",
                "Microphone RX Version",
                "Break X1 / Break X2 `a` / `b` Version Compatibility Check",
                "5th character of the machine SN",
                "Version `a` and Version `b` are **not cross-compatible**",
                "if the channel check does not resolve within 3 business days, Ikarao directly fulfills",
                "NEVER ask for shipping address in Email 1 or Email 2",
                "Return-label instructions (only after human approval)",
                "drop-off vs. pickup method",
                "whether microphones/cables/accessories must be included",
                "sturdy alternative boxes",
                "SN + brief issue description",
                "no forced re-opening if the parcel is already sealed",
                "45W (recommended 65W) USB-C PD charger",
                "Never promise phone callbacks",
            )),
            (self.rules_path, (
                "5 customer-support email turns",
                "3 turns** for standalone microphone issues",
                "post-decision logistics tracking updates do not count toward the loop budget",
                "protective film",
                "slot-swap test",
                "Microphone RX Version",
                "power outlet connection",
                "3-business-day internal verification SLA",
                "brand-level backstop solution",
                "Do NOT ask for the customer's shipping address prematurely",
                "only request shipping details after a replacement or return shipment is confirmed",
            )),
        ):
            policy = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIn(policy.strip(), prompt)
            for marker in markers:
                with self.subTest(path=path.name, marker=marker):
                    self.assertIn(marker, policy)

    def test_all_general_after_sales_templates_pass_draft_compliance(self) -> None:
        sop = self.sop_path.read_text(encoding="utf-8")
        # Split on template headings so a missing or malformed text block fails its subtest.
        sections = re.split(r"^### Template (\S+):[^\n]*\n", sop, flags=re.MULTILINE)
        template_ids = sections[1::2]
        self.assertTrue({"E1", "E2", "R3", "M1"}.issubset(template_ids))
        for template_id, section in zip(template_ids, sections[2::2], strict=True):
            with self.subTest(template=template_id):
                block = re.match(r"\s*```text\n(.+?)\n```(?:\n|$)", section, flags=re.DOTALL)
                self.assertIsNotNone(block, "Template must have a nonempty fenced reply")
                reply = block[1]
                self.assertEqual(inspect_draft_reply_compliance(reply), [])
                if template_id in {"E1", "E2", "R3", "M1"}:
                    # Some intake templates explicitly tell customers to withhold their address.
                    intake_reply = re.sub(
                        r"\bwe (?:do not|don't) need your shipping address yet\b",
                        "",
                        reply.lower(),
                    )
                    self.assertNotIn("shipping address", intake_reply)
                if template_id == "R3":
                    self.assertIn("3 business days", reply)
                    self.assertIn("pending team approval", reply)
                if template_id == "M1":
                    for marker in ("60 seconds", "protective film", "Swap Slots", "Microphone RX Version"):
                        self.assertIn(marker, reply)

    def test_golden_case_schema_and_deterministic_triage(self) -> None:
        suite = json.loads((PROJECT_ROOT / "evals" / "golden_cases.json").read_text(encoding="utf-8"))
        self.assertIsInstance(suite["cases"], list)
        legacy_routine = {"karafun_first_touch", "firmware_error_904", "shell_s3_parental_controls"}
        legacy_escalation = {"safety_overheat_smoke", "refund_chargeback_threat"}
        stage_2_routine = {"third_party_charger_routine_l1"}
        stage_2_escalation = {
            "urgent_party_karafun_tonight",
            "urgent_party_5_2_26_charger",
            "urgent_wedding_saturday",
            "urgent_granddaughter_birthday",
            "safety_set_on_fire_c12",
            "reseller_first_hand_3day_sla",
        }
        triage_keys = {"expected_priority_level", "expected_routed_to_escalation_model"}
        seen_ids = set()
        triaged_ids = set()

        for case in suite["cases"]:
            with self.subTest(case=case.get("id")):
                case_id = case["id"]
                self.assertIsInstance(case_id, str)
                self.assertTrue(case_id.strip())
                self.assertNotIn(case_id, seen_ids, "Duplicate golden case ID")
                seen_ids.add(case_id)
                self.assertIn(case["type"], ("prefilter", "agent"))

                if case["type"] == "prefilter":
                    self.assertIn("expected_skip", case)
                    self.assertIsInstance(case["expected_skip"], bool)
                    continue

                for key in ("sender", "subject", "body"):
                    self.assertIn(key, case)
                    self.assertIsInstance(case[key], str)
                for key in ("expected_labels", "must_contain", "must_not_contain"):
                    self.assertIn(key, case)
                    self.assertIsInstance(case[key], list)
                    self.assertTrue(all(isinstance(value, str) for value in case[key]), key)
                self.assertTrue(case["expected_labels"])

                fixture_triage_keys = triage_keys.intersection(case)
                if fixture_triage_keys or case_id in stage_2_routine | stage_2_escalation:
                    self.assertEqual(fixture_triage_keys, triage_keys)
                routine = case_id in legacy_routine | stage_2_routine
                escalation = case_id in legacy_escalation | stage_2_escalation or case_id.startswith("urgent_")
                if not (fixture_triage_keys or routine or escalation):
                    continue

                triage = analyze_customer_emotion_and_risk(
                    [{"role": "customer", "from": case["sender"], "body": case["body"]}],
                    subject=case["subject"],
                )
                triaged_ids.add(case_id)
                if fixture_triage_keys:
                    self.assertEqual(triage.priority_level, case["expected_priority_level"])
                    self.assertIs(triage.should_route_escalation_model, case["expected_routed_to_escalation_model"])
                if routine:
                    self.assertEqual(triage.priority_level, "L1")
                    self.assertIs(triage.should_route_escalation_model, False)
                if escalation:
                    self.assertEqual(triage.priority_level, "L3")
                    self.assertIs(triage.should_route_escalation_model, True)

        required_ids = legacy_routine | legacy_escalation | stage_2_routine | stage_2_escalation
        self.assertEqual(required_ids - triaged_ids, set(), "Missing agent triage cases")


if __name__ == "__main__":
    unittest.main()
