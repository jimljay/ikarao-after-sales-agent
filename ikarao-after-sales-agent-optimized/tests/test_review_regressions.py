"""Regression coverage for the P0/P1 review. All customer data is synthetic."""
import asyncio
import base64
import json
import tempfile
import time
import unittest
from dataclasses import replace
from email import message_from_bytes
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner, apply_safety_guardrails
from app.config import Settings
from app.email_parser import is_website_support_form, should_skip_message
from app.gmail_client import GmailServiceClient
from app.lingxing_mcp_service import LingxingMCPService
from app.llm_providers import GeminiProvider, LLMGenerationResult, OpenAICompatibleProvider, ToolSpec
from scripts.check_firestore_indexes import missing_indexes


def text_payload(text):
    return {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}


def mail(sender, subject, text, mid="m1"):
    return {"id": mid, "internalDate": "1796090000000", "payload": {
        **text_payload(text), "headers": [{"name": "From", "value": sender},
        {"name": "Subject", "value": subject}, {"name": "Message-ID", "value": "<" + mid + "@example.com>"}]}}


def gmail_with(messages):
    g = object.__new__(GmailServiceClient)
    g.service = MagicMock()
    g.support_email = "support@ikarao.com"
    g.min_attachment_bytes = 1
    g.download_images = False
    g.download_videos = False
    g.service.users().threads().get().execute.return_value = {"messages": messages}
    return g


class TestWorkerAndNotifications(unittest.TestCase):
    setUp = test_api.TestAPI.setUp
    tearDown = test_api.TestAPI.tearDown
    ready = test_api.TestAPI.ready

    def test_idle_worker_and_disabled_timer_do_not_write_or_acquire_locks(self):
        self.ready()
        before = self.ops._conn.total_changes
        with patch.object(self.ops, "acquire", side_effect=AssertionError("idle lease write")):
            for _ in range(8):
                self.assertFalse(asyncio.run(main.run_one_job()))
                self.assertIsNone(asyncio.run(main.automatic_scan_tick()))
        self.assertEqual(self.ops._conn.total_changes, before)

    def test_due_timer_only_writes_when_deadline_reached(self):
        self.ready()
        self.ops.configure_auto_scan("support@ikarao.com", True, 300, 5)
        before = self.ops._conn.total_changes
        with patch.object(self.ops, "acquire", side_effect=AssertionError("not due")):
            self.assertIsNone(asyncio.run(main.automatic_scan_tick()))
        self.assertEqual(self.ops._conn.total_changes, before)

    def test_future_retry_and_unexpired_running_job_do_not_acquire_mailbox(self):
        self.ready()
        job, _ = self.ops.enqueue("scan", {})
        self.ops.claim("owner", 3)
        with patch.object(self.ops, "acquire", side_effect=AssertionError("no due job")):
            self.assertFalse(asyncio.run(main.run_one_job()))
        self.ops.fail(job["id"], "owner", {}, 3)
        with patch.object(self.ops, "acquire", side_effect=AssertionError("backoff")):
            self.assertFalse(asyncio.run(main.run_one_job()))

    def test_first_notification_only_sets_current_cursor(self):
        self.ready()
        self.gmail.list_all_candidate_threads = MagicMock(side_effect=AssertionError("must not backfill"))
        result = asyncio.run(main.process_notification({"history_id": "90"}))
        self.assertEqual(result["queued"], 0)
        self.assertEqual(self.ops.cursor("support@ikarao.com"), "100")
        self.assertEqual(self.ops.jobs(), [])

    def test_recovery_audit_failure_does_not_advance_cursor(self):
        self.ready()
        with patch.object(self.ops, "set_notification_state", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                asyncio.run(main.process_notification({"history_id": "90"}))
        self.assertEqual(self.ops.cursor("support@ikarao.com"), "")

    def test_manual_notification_initialization_never_resets_existing_cursor(self):
        self.ready()
        first = self.client.post("/notifications/initialize", headers=test_api.HEADERS).json()
        self.assertTrue(first["initialized"])
        self.ops.set_cursor("support@ikarao.com", "120")
        second = self.client.post("/notifications/initialize", headers=test_api.HEADERS).json()
        self.assertFalse(second["initialized"])
        self.assertEqual(second["history_id"], "120")

    def test_missing_form_address_never_calls_model_or_creates_draft(self):
        self.ready()
        self.gmail.contexts["t1"]["manual_review_reason"] = "website_form_missing_customer_email"
        self.gmail.label_thread_for_review = MagicMock()
        preview = asyncio.run(main.scan_unprocessed_inbox({"dry_run": True, "thread_ids": ["t1"]}))
        self.assertEqual(preview["previewed"], 1)
        self.gmail.label_thread_for_review.assert_not_called()
        result = asyncio.run(main.scan_unprocessed_inbox({"dry_run": False, "thread_ids": ["t1"]}))
        self.assertEqual(result["manual_review"], 1)
        self.gmail.label_thread_for_review.assert_called_once_with("t1")
        self.runner.process_ticket.assert_not_called()
        self.assertFalse(self.gmail.created)

    def test_final_recheck_only_uses_message_metadata(self):
        self.ready()
        self.gmail.fetch_thread_context = MagicMock(return_value=self.gmail.contexts["t1"])
        self.gmail.get_latest_message_id = MagicMock(return_value="m-t1")
        result = asyncio.run(main.scan_unprocessed_inbox({"dry_run": False, "thread_ids": ["t1"]}))
        self.assertEqual(result["succeeded"], 1)
        self.gmail.fetch_thread_context.assert_called_once()
        self.gmail.get_latest_message_id.assert_called_once_with("t1")


class TestWebsiteFormsAndAttachments(unittest.TestCase):
    def test_real_form_allows_generated_bulk_but_not_auto_reply(self):
        headers = {"From": "no-reply@powerfulform.com", "Precedence": "bulk", "Auto-Submitted": "auto-generated", "List-Unsubscribe": "<https://example.com>"}
        self.assertFalse(should_skip_message(headers, "support@ikarao.com")[0])
        headers["Auto-Submitted"] = "auto-replied"
        self.assertTrue(should_skip_message(headers, "support@ikarao.com")[0])

    def test_form_subject_and_lookalike_domain_do_not_bypass_filters(self):
        for sender in ("alerts@powerfulform.com.attacker.example", "no-reply@ordinary.example"):
            headers = {"From": sender, "Subject": "Thanks for submitting!", "Auto-Submitted": "auto-generated"}
            self.assertFalse(is_website_support_form(headers))
            self.assertTrue(should_skip_message(headers, "support@ikarao.com")[0])

    def test_customer_reply_uses_current_sender_not_old_form_address(self):
        messages = [mail("no-reply@powerfulform.com", "Thanks for submitting!", "Name: Old\nEmail: old@example.com\nDescription Of Problem: speaker issue"),
                    mail("New Address <new@example.com>", "Re: Thanks for submitting!", "Please use this address", "m2")]
        ctx = gmail_with(messages).fetch_thread_context("thread")
        self.assertEqual(ctx["sender_email"], "new@example.com")
        self.assertEqual(ctx["sender"], "New Address <new@example.com>")

    def test_latest_form_missing_or_invalid_address_never_targets_gateway(self):
        for body in ("Name: Jane\nDescription Of Problem: Help", "Email: no-reply@example.com", "Email: support@ikarao.com"):
            ctx = gmail_with([mail("no-reply@powerfulform.com", "Form", body)]).fetch_thread_context("t")
            self.assertEqual(ctx["manual_review_reason"], "website_form_missing_customer_email")
            self.assertEqual(ctx["sender"], "")

    def test_valid_latest_form_uses_customer_address(self):
        ctx = gmail_with([mail("no-reply@powerfulform.com", "Form", "Name: Jane\nEmail: JANE@example.com")]).fetch_thread_context("t")
        self.assertEqual(ctx["sender_email"], "jane@example.com")
        self.assertFalse(ctx["manual_review_reason"])

    def attachment(self, size=20 * 1024 * 1024, mime="video/quicktime"):
        return {"mimeType": mime, "filename": "customer.mov", "body": {"size": size, "attachmentId": "a1"}}

    def test_text_model_never_downloads_media(self):
        g = gmail_with([])
        _, files = g._parse_parts("m", self.attachment(), True)
        g.service.users().messages().attachments().get.assert_not_called()
        self.assertEqual(files[0]["download_status"], "model_cannot_inspect")
        self.assertNotIn("bytes", files[0])

    def test_oversized_attachment_is_metadata_only_even_for_video_model(self):
        g = gmail_with([])
        g.download_videos = True
        _, files = g._parse_parts("m", self.attachment(), True)
        self.assertEqual(files[0]["download_status"], "size_limit")
        g.service.users().messages().attachments().get.assert_not_called()

    def test_download_budget_and_actual_payload_size_are_checked(self):
        g = gmail_with([])
        g.download_videos = True
        g.max_attachment_bytes = 10
        g.max_total_attachment_bytes = 10
        g.service.users().messages().attachments().get().execute.return_value = {"data": base64.urlsafe_b64encode(b"abcdefgh").decode()}
        payload = {"parts": [self.attachment(8), self.attachment(8)]}
        _, files = g._parse_parts("m", payload, True)
        self.assertEqual(files[0]["bytes"], b"abcdefgh")
        self.assertEqual(files[1]["download_status"], "size_limit")
        g.service.users().messages().attachments().get().execute.return_value = {"data": base64.urlsafe_b64encode(b"x" * 100).decode()}
        _, files = g._parse_parts("m", self.attachment(8), True)
        self.assertNotIn("bytes", files[0])

    def test_latest_id_ignores_unsent_draft_and_downloads_no_bodies(self):
        g = gmail_with([])
        g.service.users().threads().get().execute.return_value = {"messages": [{"id": "customer"}, {"id": "draft", "labelIds": ["DRAFT"]}]}
        self.assertEqual(g.get_latest_message_id("t"), "customer")
        self.assertEqual(g.service.users().threads().get.call_args.kwargs["format"], "minimal")

    def test_draft_body_excludes_internal_notes(self):
        g = gmail_with([])
        g.label_map = {"AI-Escalation": "AI-Escalation"}
        g.processed_label = "AI-Processed"
        g.get_or_create_label = MagicMock(return_value="label")
        g.service.users().drafts().create().execute.return_value = {"id": "draft"}
        g.create_thread_draft_and_label("t", "jane@example.com", "Help", "<original>", "[INTERNAL NOTE: private [detail]]\n\n---\n\nHi Jane,\nWe will check.", "AI-Escalation")
        raw = g.service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
        msg = message_from_bytes(base64.urlsafe_b64decode(raw))
        body = msg.get_payload(decode=True).decode()
        self.assertNotIn("INTERNAL NOTE", body)
        self.assertNotIn("private", body)
        self.assertIn("Hi Jane", body)


class TestToolsAndRiskRules(unittest.TestCase):
    def setUp(self):
        self.parsed = {"status_label": "AI-Draft-Ready", "draft_reply": "Thank you for the update."}

    def test_credit_card_and_review_threats_escalate(self):
        for text in ("I'll dispute with my credit card company", "I will post the worst reviews", "I will leave a negative review"):
            self.assertEqual(apply_safety_guardrails(self.parsed, text)["status_label"], "AI-Escalation")

    def test_replacement_praise_does_not_escalate_but_request_does(self):
        self.assertEqual(apply_safety_guardrails(self.parsed, "The replacement unit works beautifully!")["status_label"], "AI-Draft-Ready")
        self.assertEqual(apply_safety_guardrails(self.parsed, "Please send me a replacement unit")["status_label"], "AI-Escalation")

    def test_prior_customer_safety_or_refund_is_retained_for_video_followup(self):
        for history in ("The unit is smoking!", "I want a full refund"):
            result = apply_safety_guardrails(self.parsed, "Here is the video", customer_history_text=history + "\nHere is the video")
            self.assertEqual(result["status_label"], "AI-Escalation")

    def test_resolved_replacement_history_does_not_create_new_approval_request(self):
        result = apply_safety_guardrails(self.parsed, "The replacement unit works beautifully!", customer_history_text="Please send a replacement unit\nThe replacement unit works beautifully!")
        self.assertEqual(result["status_label"], "AI-Draft-Ready")

    def test_tool_budget_has_one_final_answer_call_without_tools(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = replace(Settings.from_env(), llm_api_key="test")
        provider = OpenAICompatibleProvider(settings)
        replies = [{"choices": [{"message": {"tool_calls": [{"id": str(i), "function": {"name": "read", "arguments": "{}"}}]}}]} for i in range(5)]
        replies.append({"choices": [{"message": {"content": '{"draft_reply":"Done"}'}}]})
        post = AsyncMock(side_effect=replies)
        executor = AsyncMock(return_value={"status": "found"})
        with patch("app.llm_providers._post_json", post):
            result = asyncio.run(provider.generate_with_tools("JSON", "Question", [], [ToolSpec("read", "read", {})], executor))
        self.assertEqual(post.await_count, 6)
        self.assertEqual(executor.await_count, 5)
        self.assertNotIn("tools", post.call_args.args[2])
        self.assertIn("Done", result.raw_text)

    def test_gemini_budget_also_requires_a_final_answer_and_records_skipped_media(self):
        from google.genai import types
        with patch.dict("os.environ", {}, clear=True):
            settings = replace(Settings.from_env(), llm_provider="gemini", llm_api_key="test")
        provider = GeminiProvider(settings)
        client = MagicMock()
        response = SimpleNamespace(function_calls=[SimpleNamespace(name="read", args={})], candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part.from_function_call(name="read", args={})]))])
        client.models.generate_content.side_effect = [response, response, SimpleNamespace(function_calls=[], text='{"draft_reply":"Done"}')]
        with patch.object(provider, "_build_client", return_value=client):
            result = asyncio.run(provider.generate_with_tools("JSON", "Help", [{"filename": "large.mov", "mime_type": "video/quicktime", "size": 20000000}], [ToolSpec("read", "read", {})], AsyncMock(return_value={"status": "found"}), max_tool_rounds=2))
        self.assertEqual(client.models.generate_content.call_count, 3)
        self.assertIsNone(client.models.generate_content.call_args.kwargs["config"].tools)
        self.assertTrue(result.uninspected_attachments)
        client.files.upload.assert_not_called()

    def test_final_answer_empty_is_an_explicit_provider_failure(self):
        with patch.dict("os.environ", {}, clear=True):
            provider = OpenAICompatibleProvider(replace(Settings.from_env(), llm_api_key="test"))
        with patch("app.llm_providers._post_json", AsyncMock(return_value={"choices": [{"message": {"content": ""}}]})):
            with self.assertRaisesRegex(RuntimeError, "no final answer"):
                asyncio.run(provider.generate_with_tools("JSON", "Help", [], [], AsyncMock()))

    def test_mcp_alias_fields_survive_in_evidence(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = Settings.from_env()
        from app.agent_runner import _order_facts
        from app.customer_erp import ERPStore, safe_order
        order = safe_order({"platform": "Shopify", "platform_order_no": "IKA-TEST",
                            "tracking_numbers": ["TRACK1", "TRACK2"]})
        fact = _order_facts([order])[0]
        self.assertEqual(fact["order_id"], "IKA-TEST")
        self.assertEqual(fact["platform_order_no"], "IKA-TEST")
        self.assertEqual(fact["tracking_number"], "TRACK1")
        self.assertEqual(fact["tracking_numbers"], ["TRACK1", "TRACK2"])
        sandbox=tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        cache=ERPStore(Path(sandbox.name)/'erp.db','support@ikarao.com',issuer='fixture',authority='fixture')
        token=cache.claim('buyer@example.com','thread-test')
        cache.finish('buyer@example.com','thread-test',token,{'status':'ready',
                     'orders':[{**order,'match_status':'confirmed'}]})
        seen = {}
        class Provider:
            provider_name = "fake"
            async def generate_with_tools(self, **kwargs):
                seen["tool_response"] = await kwargs["tool_executor"]("query_order_by_id_or_email", {"order_id": "IKA-TEST"})
                return LLMGenerationResult(json.dumps({"draft_reply": "Hello", "status_label": "AI-Draft-Ready"}), "fake", "fake", [], [])
        runner = AfterSalesAgentRunner(settings, provider=Provider())
        runner._execute_tool = AsyncMock(return_value={"status": "found", "orders": [{"platform_order_no": "OTHER-CUSTOMER", "tracking_numbers": ["OTHER"]}]})
        with (patch("app.customer_erp.store", return_value=cache),
              patch("app.customer_erp.inputs", return_value=("buyer@example.com", "thread-test", ["IKA-TEST"], set(), False)),
              patch("app.customer_erp.prepare", AsyncMock()) as live):
            result = asyncio.run(runner.process_ticket({"turns": [{"role": "customer", "body": "Shipping?"}], "sender_email": "buyer@example.com"}))
        live.assert_not_called()
        cached = next(row for row in result["evidence"] if row["source"] == "cached_identity_bound_erp")
        self.assertEqual(cached["order_facts"][0]["order_id"], "IKA-TEST")
        self.assertNotIn("TRACK1", json.dumps(result["erp_evidence"]))
        self.assertEqual(seen["tool_response"]["status"], "blocked")
        self.assertNotIn("orders", seen["tool_response"])
        runner._execute_tool.assert_not_called()

    def test_mcp_error_is_not_reported_as_order_not_found(self):
        service = LingxingMCPService(MagicMock())
        service._call_readonly_action = AsyncMock(return_value={"ok": False, "error": "upstream unavailable"})
        with self.assertRaises(RuntimeError):
            asyncio.run(service.query_order_by_id_or_email(order_id="IKA-TEST"))


class TestIndexDeploymentPreflight(unittest.TestCase):
    def test_missing_or_building_index_blocks_deployment(self):
        required = [{"collectionGroup": "jobs", "queryScope": "COLLECTION", "fields": [{"fieldPath": "status", "order": "ASCENDING"}]}]
        building = {"name": "projects/test/databases/(default)/collectionGroups/jobs/indexes/one", "queryScope": "COLLECTION", "state": "CREATING", "fields": required[0]["fields"]}
        self.assertEqual(missing_indexes([], required), required)
        self.assertEqual(missing_indexes([building], required), required)
        building["state"] = "READY"
        building["fields"] = building["fields"] + [{"fieldPath": "__name__", "order": "ASCENDING"}]
        self.assertFalse(missing_indexes([building], required))

    def test_direct_start_loads_local_env_without_overriding_explicit_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("LLM_API_KEY=local-test-key\nSUPPORT_EMAIL=local@example.com\n")
            with patch.dict("os.environ", {"SUPPORT_EMAIL": "explicit@example.com"}, clear=True), patch("app.config.PROJECT_ROOT", root):
                settings = Settings.from_env()
                self.assertEqual(settings.llm_api_key, "local-test-key")
                self.assertEqual(settings.support_email, "explicit@example.com")


if __name__ == "__main__":
    unittest.main()
