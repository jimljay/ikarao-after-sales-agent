from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app import main
from app.agent_runner import AfterSalesAgentRunner, SAFETY_HOLDING_REPLIES
from app.llm_providers import LLMGenerationResult
from app.config import Settings
from app.mail_display import initial_reply_body
from app.operations import OperationsStore
from app.state_store import SQLiteStateStore

SECRET = "unit-test-access-secret-long-enough"
HEADERS = {"x-cron-secret": SECRET}


class FakeGmail:
    def __init__(self):
        self.created = []
        self.lookups = []
        self.contexts = {}

    def get_profile(self):
        return {"emailAddress": "support@ikarao.com", "historyId": "100"}

    def list_candidate_threads(self, max_results=5):
        self.lookups.append(max_results)
        return list(self.contexts)[:max_results]

    def list_candidate_page(self, max_results=5, page_token=""):
        return {"thread_ids": self.list_candidate_threads(max_results), "next_page_token": ""}

    def fetch_thread_context(self, thread_id):
        return self.contexts[thread_id]

    def get_latest_message_id(self, thread_id):
        return self.contexts[thread_id]["latest_message_id"]

    def thread_has_draft_for_rfc_id(self, thread_id, rfc_id):
        return any(row["thread_id"] == thread_id for row in self.created)

    def create_thread_draft_and_label(self, **kwargs):
        self.created.append(kwargs)
        return "draft-" + str(len(self.created))

    def list_all_candidate_threads(self):
        return list(self.contexts)

    def list_added_messages(self, history_id):
        return [{"thread_id": "t1", "message_id": "m1"}]


def context(thread_id):
    return {"skip": False, "latest_message_id": "m-" + thread_id, "rfc_message_id": "<" + thread_id + "@example.com>",
            "subject": "Help", "sender": "Alex <alex@example.com>", "order_id_hints": [], "attachments": [],
            "turns": [{"role": "customer", "body": "Help"}]}


def good_result():
    return {"draft_reply": "Please follow the applicable steps.", "status_label": "AI-Draft-Ready", "detected_category": "general", "processing_error": False}


class TestAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(Settings.from_env(), cron_shared_secret=SECRET, worker_enabled=False,
                                    sqlite_db_path=str(Path(self.tmp.name) / "processed.db"),
                                    operations_db_path=str(Path(self.tmp.name) / "ops.db"))
        self.ops = OperationsStore("sqlite", self.settings.operations_db_path)
        self.processed = SQLiteStateStore(self.settings.sqlite_db_path)
        self.gmail = FakeGmail()
        self.gmail.contexts = {"t1": context("t1")}
        self.runner = MagicMock()
        self.runner.process_ticket = AsyncMock(return_value=good_result())
        self.patches = [patch.object(main, "_settings", self.settings), patch.object(main, "_operations", self.ops),
                        patch.object(main, "_state_store", self.processed), patch.object(main, "_gmail_client", self.gmail),
                        patch.object(main, "_agent_runner", self.runner), patch.object(main, "_last_checks", {})]
        for item in self.patches:
            item.start()
        self.client = TestClient(main.app)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.ops.close()
        self.processed._conn.close()
        self.tmp.cleanup()

    def ready(self):
        # API fixtures use fake credentials. Keep semantic analysis local like Gmail.
        async def analyze(**kw):
            from types import SimpleNamespace
            from app.customer_inquiry import models_in
            data=json.loads(kw['user_prompt'])
            turn=data['latest']
            return SimpleNamespace(raw_text=json.dumps({'models':[{'name':m,'message_id':turn['message_id']}
                for m in models_in(turn['text'])],'issue':'fixture current question','reason':'fixture current text',
                'fact_ids':list(data['facts'])}))
        from types import SimpleNamespace
        probe=patch('app.inquiry_resolution.build_llm_provider',return_value=SimpleNamespace(generate_with_tools=analyze))
        probe.start()
        self.addCleanup(probe.stop)
        main._settings = replace(self.settings, llm_api_key="test-model", gmail_client_id="id", gmail_client_secret="secret",
                                 gmail_refresh_token="refresh", worker_enabled=True)

    def test_health_is_offline_and_explains_missing_configuration(self):
        with patch.object(main, "get_agent_runner", side_effect=AssertionError("must not create provider")):
            response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["components"]["llm"]["status"], "not_configured")
        self.assertIn("LLM_API_KEY", response.json()["components"]["llm"]["missing"])

    def test_configured_does_not_mean_connected(self):
        self.ready()
        data = self.client.get("/healthz").json()
        self.assertTrue(data["llm_configured"])
        self.assertEqual(data["components"]["llm"]["status"], "configured_unchecked")
        self.assertIsNone(data["components"]["llm"]["last_check"])

    def test_secret_is_fail_closed_for_missing_placeholder_and_wrong_value(self):
        for secret in ("", "change_me_to_a_random_string", "short"):
            main._settings = replace(self.settings, cron_shared_secret=secret)
            self.assertEqual(self.client.post("/cron/scan-inbox").status_code, 503)
        main._settings = self.settings
        self.assertEqual(self.client.post("/connections/check").status_code, 401)
        self.assertEqual(self.client.get("/jobs", headers={"x-cron-secret": "wrong"}).status_code, 401)

    def test_connection_check_skips_unconfigured_and_remembers_result(self):
        response = self.client.post("/connections/check", headers=HEADERS, json={"targets": ["llm"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checks"]["llm"]["status"], "not_configured")
        self.assertIsNotNone(self.client.get("/healthz").json()["components"]["llm"]["last_check"])

    def test_connection_failure_never_leaks_provider_body_or_secret(self):
        self.ready()
        with patch("app.diagnostics.build_llm_provider") as factory:
            factory.return_value.ping = AsyncMock(side_effect=RuntimeError("token=SUPER-SECRET"))
            response = self.client.post("/connections/check", headers=HEADERS, json={"targets": ["llm"]})
        self.assertEqual(response.json()["checks"]["llm"]["status"], "connection_failed")
        self.assertNotIn("SUPER-SECRET", response.text)
        self.assertEqual(self.client.get("/healthz").json()["components"]["llm"]["status"], "connection_failed")

    def test_mock_needs_no_credentials_or_mailbox(self):
        response = self.client.post("/debug/simulate", json={"body": "Help me please"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["is_demo"])
        self.assertIn("DEMO", response.json()["draft_reply"])
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.gmail.created, [])

    def test_mock_still_escalates_refund_and_uninspected_media(self):
        response = self.client.post("/debug/simulate", json={"body": "I want a full refund"})
        self.assertEqual(response.json()["status_label"], "AI-Escalation")
        self.assertEqual(len(self.client.get("/debug/examples").json()["examples"]), 4)

    def test_live_requires_access_and_model(self):
        body = {"mode": "live", "body": "Help"}
        self.assertEqual(self.client.post("/debug/simulate", json=body).status_code, 401)
        self.assertEqual(self.client.post("/debug/simulate", json=body, headers=HEADERS).status_code, 503)

    def test_live_receives_history_and_image_without_gmail_writes(self):
        self.ready()
        image = b"\x89PNG\r\n\x1a\n" + b"example"
        body = {"mode": "live", "body": "It still fails", "history": [{"role": "support", "body": "Try slot swapping."}],
                "attachments": [{"filename": "demo.png", "mime_type": "image/png", "data_base64": base64.b64encode(image).decode()}]}
        response = self.client.post("/debug/simulate", json=body, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        ctx = self.runner.process_ticket.call_args.args[0]
        self.assertEqual(len(ctx["turns"]), 2)
        self.assertEqual(ctx["attachments"][0]["bytes"], image)
        self.assertEqual(self.gmail.created, [])

    def test_invalid_attachment_and_blank_body_rejected(self):
        attachment = {"filename": "a.jpg", "mime_type": "image/jpeg", "data_base64": "not valid"}
        self.assertEqual(self.client.post("/debug/simulate", json={"body": "Help", "attachments": [attachment]}).status_code, 422)
        self.assertEqual(self.client.post("/debug/simulate", json={"body": "   "}).status_code, 422)

    def test_technical_model_failure_returns_502(self):
        self.ready()
        self.runner.process_ticket.return_value = {**good_result(), "processing_error": True}
        response = self.client.post("/debug/simulate", json={"mode": "live", "body": "Help"}, headers=HEADERS)
        self.assertEqual(response.status_code, 502)

    def test_scan_persists_safe_default_and_enforces_limit(self):
        self.ready()
        main._settings = replace(main._settings, max_scan_threads=2)
        response = self.client.post("/cron/scan-inbox", json={"max_threads": 10}, headers=HEADERS)
        self.assertEqual(response.status_code, 202)
        job = self.ops.get("job:" + response.json()["id"])
        self.assertTrue(job["payload"]["dry_run"])
        self.assertEqual(job["payload"]["max_threads"], 2)
        self.assertEqual(self.gmail.created, [])
        self.assertEqual(self.client.post("/cron/scan-inbox", json={"max_threads": 101}, headers=HEADERS).status_code, 422)

    def test_preview_worker_never_calls_model_or_marks_processed(self):
        self.ready()
        self.client.post("/cron/scan-inbox", headers=HEADERS)
        asyncio.run(main.run_one_job())
        self.assertEqual(self.ops.jobs()[0]["result"]["previewed"], 1)
        self.runner.process_ticket.assert_not_called()
        self.assertFalse(self.processed.is_processed("m-t1"))
        self.assertEqual(self.gmail.created, [])

    def test_live_duplicate_jobs_only_create_one_draft(self):
        self.ready()
        for _ in range(2):
            self.client.post("/cron/scan-inbox", headers=HEADERS, json={"dry_run": False})
            asyncio.run(main.run_one_job())
        self.assertEqual(len(self.gmail.created), 1)
        self.assertTrue(self.processed.is_processed("m-t1"))

    def test_runner_checks_current_danger_before_no_reply_and_skips_intake(self):
        text = "Daily sales report"
        ctx = dict(thread_id="t1", subject=text, reply_language="en",
                   turns=[dict(role="customer", id="m-t1", body=text)])
        provider = MagicMock(provider_name="fixture", supports_images=False)
        provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
            json.dumps(good_result()), "fixture", "fixture", [], []))
        runner = AfterSalesAgentRunner(self.settings, provider=provider)
        for source, rank in (("manual", 4), ("manual", 5), ("automatic", 5)):
            rating = dict(priority_safety="active", priority_source=source,
                          business_priority=rank, priority_reason="fixture")
            with self.subTest(source=source, rank=rank), \
                    patch("app.mail_sync.archive_path", return_value="fixture.db"), \
                    patch("app.mail_priority.local_rating", return_value=rating) as lookup, \
                    patch("app.agent_runner.evidence_intake") as intake, \
                    patch("app.learning.retrieve", return_value=([], 0)), \
                    patch("app.agent_runner._cached_order_evidence", return_value={"status":"not_needed", "orders":[]}):
                result = asyncio.run(runner.process_ticket(ctx))
                lookup.assert_any_call("fixture.db", self.settings.support_email, "t1", "m-t1")
                intake.assert_not_called()
                self.assertEqual(result["case_sop"]["disposition"], "no_reply")
                if rank < 5:
                    self.assertTrue(result["suggested_no_reply"])
                    self.assertEqual(result["draft_reply"], "")
                    continue
                self.assertFalse(result.get("suggested_no_reply"))
                self.assertFalse(result["processing_error"])
                self.assertEqual(result["support_plan"]["priority_code"], "danger")
                self.assertEqual(result["support_plan"]["priority_safety"], "active")
                self.assertEqual(result["draft_reply"], SAFETY_HOLDING_REPLIES["en"])
                self.assertEqual(result["status_label"], "AI-Escalation")

    def test_runner_preserves_deferred_manual_priority_for_active_fire(self):
        ctx = dict(thread_id="t1", subject="Speaker", reply_language="en",
                   turns=[dict(role="customer", id="m-t1", body="My speaker is on fire right now.")])
        provider = MagicMock(provider_name="fixture", supports_images=False)
        provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
            json.dumps(good_result()), "fixture", "fixture", [], []))
        runner = AfterSalesAgentRunner(self.settings, provider=provider, mail_intake=None)
        rating = dict(priority_safety="active", priority_source="manual",
                      business_priority=3, priority_reason="人工核对")
        with patch("app.mail_priority.local_rating", return_value=rating), \
                patch("app.learning.retrieve", return_value=([], 0)), \
                patch("app.agent_runner._cached_order_evidence", return_value={"status": "not_needed", "orders": []}):
            result = asyncio.run(runner.process_ticket(ctx))
        plan = result["support_plan"]
        self.assertEqual(plan["priority_safety"], "active")
        self.assertTrue(plan["priority_fire"])
        self.assertEqual((plan["priority"], plan.get("priority_source"), plan["priority_reason"]),
                         (3, "manual", "人工核对"))

    def test_runner_replaces_generated_reply_when_danger_appears_during_generation(self):
        ctx = dict(thread_id="t1", subject="Speaker question", reply_language="en",
                   turns=[dict(role="customer", id="m-t1", body="Which cable should I use?")])
        provider = MagicMock(provider_name="fixture", supports_images=False)
        provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
            json.dumps(good_result()), "fixture", "fixture", [], []))
        runner = AfterSalesAgentRunner(self.settings, provider=provider, mail_intake=AsyncMock(return_value="uncertain"))
        reads = []

        def current_rating(path, mailbox, tid, mid):
            self.assertEqual((mailbox, tid, mid), (self.settings.support_email, "t1", "m-t1"))
            generated = provider.generate_with_tools.await_args is not None
            reads.append(generated)
            if generated:
                return dict(priority_safety="active", priority_source="automatic", business_priority=5)
            return None

        with patch("app.mail_priority.local_rating", side_effect=current_rating), \
                patch("app.learning.retrieve", return_value=([], 0)), \
                patch("app.agent_runner._cached_order_evidence", return_value={"status": "not_needed", "orders": []}):
            result = asyncio.run(runner.process_ticket(ctx))
        self.assertIn(False, reads)
        self.assertIn(True, reads)
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["support_plan"]["priority_code"], "danger")
        self.assertEqual(result["support_plan"]["priority_safety"], "active")
        self.assertEqual(result["draft_reply"], SAFETY_HOLDING_REPLIES["en"])
        self.assertEqual(result["status_label"], "AI-Escalation")

    def test_runner_captures_mid_generation_manual_override_when_pre_gen_active(self):
        ctx = dict(thread_id="t1", subject="Speaker question", reply_language="en",
                   turns=[dict(role="customer", id="m-t1", body="Which cable should I use?")])
        provider = MagicMock(provider_name="fixture", supports_images=False)
        provider.generate_with_tools = AsyncMock(return_value=LLMGenerationResult(
            json.dumps(good_result()), "fixture", "fixture", [], []))
        runner = AfterSalesAgentRunner(self.settings, provider=provider, mail_intake=AsyncMock(return_value="uncertain"))
        reads = []

        def current_rating(*args):
            generated = provider.generate_with_tools.await_args is not None
            reads.append(generated)
            if generated:
                return dict(priority_safety="active", priority_source="manual", business_priority=3,
                            priority_reason="Manual review", priority_revision=2)
            return dict(priority_safety="active", priority_source="automatic", business_priority=5)

        with patch("app.mail_priority.local_rating", side_effect=current_rating), \
                patch("app.learning.retrieve", return_value=([], 0)), \
                patch("app.agent_runner._cached_order_evidence", return_value={"status": "not_needed", "orders": []}):
            result = asyncio.run(runner.process_ticket(ctx))
        self.assertIn(False, reads)
        self.assertIn(True, reads)
        plan = result["support_plan"]
        self.assertEqual(plan["priority"], 3)
        self.assertEqual(plan["priority_source"], "manual")
        self.assertEqual(plan["priority_reason"], "Manual review")
        self.assertEqual(plan["priority_revision"], 2)
        self.assertEqual(plan["priority_safety"], "active")

    def test_runner_restores_safety_hold_when_manual_downgrade_reverted_during_failed_generation(self):
        ctx = dict(thread_id="t1", subject="Speaker question", reply_language="en",
                   turns=[dict(role="customer", id="m-t1", body="Which cable should I use?")])
        provider = MagicMock(provider_name="fixture", supports_images=False)
        provider.generate_with_tools = AsyncMock(side_effect=RuntimeError("model unavailable"))
        runner = AfterSalesAgentRunner(self.settings, provider=provider, mail_intake=AsyncMock(return_value="uncertain"))
        downgraded = dict(priority_safety="active", priority_source="manual", business_priority=3)
        restored = dict(priority_safety="active", priority_source="automatic", business_priority=5)

        def current_rating(*args):
            return restored if provider.generate_with_tools.await_count else downgraded

        with patch("app.mail_priority.local_rating", side_effect=current_rating) as lookup, \
                patch("app.learning.retrieve", return_value=([], 0)), \
                patch("app.agent_runner._cached_order_evidence", return_value={"status": "not_needed", "orders": []}):
            result = asyncio.run(runner.process_ticket(ctx))
        provider.generate_with_tools.assert_awaited_once()
        self.assertGreaterEqual(lookup.call_count, 2)
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["support_plan"]["priority_safety"], "active")
        self.assertEqual(result["support_plan"]["priority_code"], "danger")
        self.assertEqual(result["support_plan"]["priority"], 5)
        self.assertEqual(result["draft_reply"], SAFETY_HOLDING_REPLIES["en"])
        self.assertEqual(result["status_label"], "AI-Escalation")

    def test_rewrite_refreshes_both_preview_bodies_when_danger_arrives_before_commit(self):
        from types import SimpleNamespace
        from app import review_routes

        self.ready()
        ctx = self.gmail.contexts["t1"]
        ctx["turns"][-1]["id"] = ctx["latest_message_id"]
        draft = dict(ctx, thread_id="t1", revision="a" * 64, thread_revision="v1", body="Old draft")
        payload = review_routes.Rewrite(revision=draft["revision"], reply_language="en", confirmed=True)
        request = SimpleNamespace(state=SimpleNamespace(actor={"username": "reviewer", "id": 1}))

        def late_rating(path, mailbox, tid, mid):
            self.assertEqual((mailbox, tid, mid), (self.settings.support_email, "t1", "m-t1"))
            held = [key for _, key, _, _ in main._held_leases.get()]
            if f"draft-create:{mailbox}:{tid}" in held:
                self.runner.process_ticket.assert_awaited()
                return dict(priority_safety="active", priority_source="automatic", business_priority=5)
            return None

        with patch.object(review_routes, "gmail", side_effect=[draft, ctx, draft]), \
                patch("app.mail_disposition.active", return_value=False), \
                patch("app.mail_priority.local_rating", side_effect=late_rating), \
                patch.object(review_routes, "archive") as archive:
            result = asyncio.run(review_routes.rewrite("d1", payload, request))
        expected = initial_reply_body(SAFETY_HOLDING_REPLIES["en"])
        self.assertEqual(result["body"], expected)
        self.assertEqual(result["editor_body"], expected)
        self.assertFalse(result["saved"])
        tid, draft_id, kind, preview = archive.return_value.event.call_args.args
        self.assertEqual((tid, draft_id, kind), ("t1", "d1", "generated_preview"))
        self.assertEqual(preview["preview_body"], expected)
        self.assertEqual(preview["draft_reply"], expected)
        self.assertEqual(preview["status_label"], "AI-Escalation")
        self.assertFalse(preview["processing_error"])

    def test_prepare_rechecks_no_reply_before_returning_an_advisory(self):
        ctx = self.gmail.contexts["t1"]
        for source, rank in (("manual", 4), ("automatic", 5)):
            advisory = dict(suggested_no_reply=True, reason="fixture", draft_reply="",
                            case_sop={"disposition": "no_reply"}, support_plan={"priority_safety": "none"})
            self.runner.process_ticket.return_value = advisory
            rating = dict(priority_safety="active", priority_source=source, business_priority=rank)
            with self.subTest(source=source), patch("app.review_routes.archive") as archive, \
                    patch("app.mail_priority.local_rating", return_value=rating) as lookup:
                result = asyncio.run(main._prepare_current_message(ctx, "t1", "m-t1", False, None, "en"))
                self.assertEqual(lookup.call_args.args[1:], (self.settings.support_email, "t1", "m-t1"))
                if rank < 5:
                    self.assertEqual(result["action"], "needs_manual")
                    self.assertTrue(result["suggested_no_reply"])
                    self.assertEqual(self.gmail.created, [])
                    self.assertFalse(self.processed.is_processed("m-t1"))
                    continue
                self.assertEqual(result["action"], "draft_created")
                self.assertFalse(archive.return_value.save_generated.call_args.args[1]["suggested_no_reply"])
                self.assertEqual(len(self.gmail.created), 1)
                self.assertIn(SAFETY_HOLDING_REPLIES["en"], self.gmail.created[0]["reply_body"])
                self.assertEqual(self.gmail.created[0]["status_label"], "AI-Escalation")

    def _prepare_with_late_rating(self, workbench_prepare, rating):
        tid = "t1"
        ctx = self.gmail.contexts[tid]
        mid = ctx["latest_message_id"]
        existing = {"id": "existing", "revision": "r1", "thread_revision": "v1"}
        self.gmail.find_workbench_draft = MagicMock(return_value=existing)
        self.runner.process_ticket.return_value = {**good_result(), "support_plan": {"priority_safety": "none"}}

        def late_rating(path, mailbox, thread_id, message_id):
            # Triage finished during generation. Only expose it under this thread's create lock.
            self.assertEqual((mailbox, thread_id, message_id), (self.settings.support_email, tid, mid))
            self.runner.process_ticket.assert_awaited()
            self.assertIn(f"draft-create:{mailbox}:{tid}", [key for _, key, _, _ in main._held_leases.get()])
            return rating

        with patch("app.mail_priority.local_rating", side_effect=late_rating) as lookup, \
                patch("app.review_routes.draft_lookup", new=AsyncMock(return_value=existing)), \
                patch("app.review_routes.archive") as archive:
            archive.return_value.legacy_preview.return_value = {}
            result = asyncio.run(main._prepare_current_message(
                ctx, tid, mid, workbench_prepare=workbench_prepare, auto_payload=None, requested_language="en"))
            lookup.assert_called_once()
        if workbench_prepare:
            self.assertEqual(result["action"], "draft_available")
            self.assertEqual(self.gmail.created, [])
            event = archive.return_value.event
            event.assert_called_once()
            self.assertEqual(event.call_args.args[:3], (tid, existing["id"], "replacement_preview"))
            preview = event.call_args.args[3]
            return preview["preview_body"], preview["status_label"]
        self.assertEqual(result["action"], "draft_created")
        self.assertEqual(len(self.gmail.created), 1)
        draft = self.gmail.created[0]
        return draft["reply_body"], draft["status_label"]

    def test_late_active_safety_replaces_generated_reply_in_draft_and_preview(self):
        rating = {"priority_safety": "active", "business_priority": 5, "priority_source": "automatic"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                body, label = self._prepare_with_late_rating(preview, rating)
                self.assertEqual(body, initial_reply_body(SAFETY_HOLDING_REPLIES["en"]))
                self.assertEqual(label, "AI-Escalation")

    def test_late_manual_downgrade_keeps_generated_reply_in_draft_and_preview(self):
        rating = {"priority_safety": "active", "business_priority": 3, "priority_source": "manual"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                body, label = self._prepare_with_late_rating(preview, rating)
                self.assertIn(good_result()["draft_reply"], body)
                self.assertNotIn(SAFETY_HOLDING_REPLIES["en"], body)
                self.assertEqual(label, "AI-Draft-Ready")

    def test_safety_refresh_immediately_precedes_draft_or_preview_commit(self):
        existing = {"id": "existing", "revision": "r1", "thread_revision": "v1"}
        for preview in (True, False):
            with self.subTest(preview=preview):
                calls = MagicMock()
                calls.gmail.find_workbench_draft.return_value = existing
                calls.archive.legacy_preview.return_value = {}
                calls.gmail.thread_has_draft_for_rfc_id.return_value = False
                calls.gmail.get_latest_message_id.return_value = "m-t1"
                calls.gmail.create_thread_draft_and_label.return_value = "draft-1"
                calls.scan_active.return_value = True
                calls.refresh = AsyncMock(wraps=main._refresh_draft_safety)
                self.runner.process_ticket.return_value = good_result()
                payload = None if preview else {"reply_language": "en"}
                with patch("app.review_routes.draft_lookup", new=AsyncMock(return_value=existing)), \
                        patch("app.review_routes.archive", return_value=calls.archive), \
                        patch.object(main, "automatic_scan_active", calls.scan_active), \
                        patch.object(main, "_refresh_draft_safety", calls.refresh), \
                        patch.object(main, "_gmail_client", calls.gmail):
                    asyncio.run(main._prepare_current_message(
                        self.gmail.contexts["t1"], "t1", "m-t1", preview, payload, "en"))
                calls.refresh.assert_awaited_once()
                names = [name for name, _, _ in calls.method_calls]
                index = names.index("refresh")
                if preview:
                    self.assertEqual(names[index-2:index+2], [
                        "gmail.find_workbench_draft", "archive.legacy_preview", "refresh", "archive.event"])
                    self.assertEqual(calls.archive.event.call_args.args[2], "replacement_preview")
                else:
                    self.assertEqual(names[index-2:index+2], [
                        "gmail.get_latest_message_id", "scan_active", "refresh", "gmail.create_thread_draft_and_label"])

    def test_triage_locks_only_the_finish_step_for_the_same_thread(self):
        from app import ticket_triage_worker as worker
        from app.mail_archive import MailArchive
        from test_inbox_priority_language_v3 import msg

        store = MailArchive(str(Path(self.tmp.name) / "mirror.db"), self.settings.support_email)
        turn = msg("Which cable should I buy?")
        store.save({"thread_id": "t1", "subject": turn["subject"], "turns": [turn]},
                   {"latest_customer_message_id": turn["id"], "reply_state": "pending"}, [])
        finish = worker.finish
        steps = []

        async def generate(**kwargs):
            steps.append(("model", [key for _, key, _, _ in main._held_leases.get()]))
            return MagicMock(raw_text=json.dumps({k: {"value": "other"} for k in ("goal", "fact", "impact")}))

        def commit(store, tid, mark, result):
            steps.append(("finish", [key for _, key, _, _ in main._held_leases.get()]))
            self.assertEqual(result["status"], "ready")
            return finish(store, tid, mark, result)

        provider = MagicMock(generate_with_tools=generate)
        with patch.object(main, "draft_create_lock", wraps=main.draft_create_lock) as lock, \
                patch.object(worker, "finish", side_effect=commit):
            self.assertTrue(asyncio.run(worker.process(store, self.settings, provider)))
        lock.assert_called_once_with("t1")
        self.assertEqual(steps, [("model", []), ("finish", [f"draft-create:{store.mailbox}:t1"])])

    def test_generation_failure_is_retriable_and_does_not_create_placeholder_draft(self):
        self.ready()
        self.runner.process_ticket.return_value = {**good_result(), "processing_error": True}
        response = self.client.post("/cron/scan-inbox", headers=HEADERS, json={"dry_run": False})
        asyncio.run(main.run_one_job())
        job = self.client.get(response.json()["status_url"], headers=HEADERS).json()
        self.assertEqual(job["status"], "completed_with_errors")
        self.assertEqual(job["result"]["retry_thread_ids"], ["t1"])
        self.assertFalse(self.processed.is_processed("m-t1"))
        self.assertEqual(self.gmail.created, [])

    def test_partial_retry_only_retries_failed_threads(self):
        self.ready()
        self.gmail.contexts["t2"] = context("t2")
        self.runner.process_ticket.side_effect = [good_result(), {**good_result(), "processing_error": True}, good_result()]
        response = self.client.post("/cron/scan-inbox", headers=HEADERS, json={"dry_run": False})
        asyncio.run(main.run_one_job())
        job_id = response.json()["id"]
        self.assertEqual(self.client.post(f"/jobs/{job_id}/retry", headers=HEADERS).status_code, 202)
        self.assertEqual(self.ops.get("job:" + job_id)["payload"]["thread_ids"], ["t2"])
        asyncio.run(main.run_one_job())
        self.assertEqual(len(self.gmail.created), 2)
        self.assertEqual(self.ops.get("job:" + job_id)["status"], "completed")
        self.assertEqual(self.client.post(f"/jobs/{job_id}/retry", headers=HEADERS).status_code, 409)

    def test_new_reply_during_generation_prevents_stale_draft(self):
        self.ready()
        self.gmail.get_latest_message_id = MagicMock(return_value="a-new-support-reply")
        result = asyncio.run(main.scan_unprocessed_inbox({"dry_run": False, "max_threads": 1}))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.gmail.created, [])

    def test_wrong_authorized_mailbox_prevents_any_processing(self):
        self.ready()
        self.gmail.get_profile = lambda: {"emailAddress": "other@example.com"}
        with self.assertRaises(RuntimeError):
            asyncio.run(main.scan_unprocessed_inbox({"dry_run": False}))
        self.assertEqual(self.gmail.created, [])

    def test_formal_scans_continue_to_next_page_and_preview_does_not_move_cursor(self):
        self.ready()
        self.gmail.list_candidate_page = MagicMock(return_value={"thread_ids": ["t1"], "next_page_token": "page-two"})
        for _ in range(2):
            self.client.post("/cron/scan-inbox", headers=HEADERS, json={"dry_run": False, "max_threads": 1})
            asyncio.run(main.run_one_job())
        self.assertEqual(self.gmail.list_candidate_page.call_args.kwargs["page_token"], "page-two")
        self.gmail.list_candidate_page.return_value = {"thread_ids": [], "next_page_token": "preview-only"}
        asyncio.run(main.scan_unprocessed_inbox({"dry_run": True, "max_threads": 1}))
        self.assertEqual(self.ops.get("scan-page:support@ikarao.com")["token"], "page-two")

    def test_scan_page_does_not_advance_if_result_cannot_be_saved(self):
        self.ready()
        self.gmail.list_candidate_page = MagicMock(return_value={"thread_ids": ["t1"], "next_page_token": "page-two"})
        response = self.client.post("/cron/scan-inbox", headers=HEADERS, json={"dry_run": False})
        with patch.object(self.ops, "finish", side_effect=OSError("disk full")):
            asyncio.run(main.run_one_job())
        self.assertIsNone(self.ops.get("scan-page:support@ikarao.com"))
        self.assertEqual(self.ops.get("job:" + response.json()["id"])["status"], "queued")
        self.assertEqual(len(self.gmail.created), 1)

    def envelope(self, mailbox="support@ikarao.com", history="100", message_id="notice-1"):
        data = base64.b64encode(json.dumps({"emailAddress": mailbox, "historyId": history}).encode()).decode()
        return {"message": {"messageId": message_id, "data": data}, "subscription": "projects/p/subscriptions/s"}

    def pubsub_ready(self):
        self.ready()
        main._settings = replace(main._settings, pubsub_audience="https://service.example", pubsub_service_account="push@p.iam.gserviceaccount.com",
                                 pubsub_subscription="projects/p/subscriptions/s")

    def token_patch(self):
        return patch("google.oauth2.id_token.verify_oauth2_token", return_value={"email": "push@p.iam.gserviceaccount.com", "email_verified": True})

    def test_webhook_disabled_then_requires_verified_oidc_identity(self):
        self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope()).status_code, 503)
        self.pubsub_ready()
        self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope()).status_code, 401)
        with patch("google.oauth2.id_token.verify_oauth2_token", return_value={"email": "attacker@example.com", "email_verified": True}):
            self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope(), headers={"authorization": "Bearer test"}).status_code, 401)

    def test_webhook_persists_before_ack_and_deduplicates(self):
        self.pubsub_ready()
        with self.token_patch():
            for duplicate in (False, True):
                response = self.client.post("/webhook/gmail-pubsub", json=self.envelope(), headers={"authorization": "Bearer test"})
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["duplicate"], duplicate)
                self.assertIsNotNone(self.ops.get("job:" + response.json()["job_id"]))
        self.assertEqual(len(self.ops.jobs()), 1)
        self.assertEqual(self.gmail.created, [])

    def test_webhook_invalid_mailbox_or_payload_is_not_queued(self):
        self.pubsub_ready()
        with self.token_patch():
            self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope(mailbox="other@example.com"), headers={"authorization": "Bearer test"}).status_code, 403)
            self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope(history="invalid"), headers={"authorization": "Bearer test"}).status_code, 400)
        self.assertEqual(self.ops.jobs(), [])

    def test_queue_failure_never_acknowledges_notification(self):
        self.pubsub_ready()
        with self.token_patch(), patch.object(self.ops, "enqueue", side_effect=OSError("disk full")):
            self.assertEqual(self.client.post("/webhook/gmail-pubsub", json=self.envelope(), headers={"authorization": "Bearer test"}).status_code, 503)

    def test_cursor_moves_only_after_child_jobs_are_saved(self):
        self.pubsub_ready()
        self.ops.set_cursor("support@ikarao.com", "90")
        with patch.object(self.ops, "enqueue", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                asyncio.run(main.process_notification({"history_id": "100"}))
        self.assertEqual(self.ops.cursor("support@ikarao.com"), "90")
        result = asyncio.run(main.process_notification({"history_id": "100"}))
        self.assertEqual(result["queued"], 1)
        self.assertEqual(self.ops.cursor("support@ikarao.com"), "100")
        self.assertEqual(self.gmail.created, [])

    def test_incremental_cursor_ignores_out_of_order_notifications(self):
        self.pubsub_ready()
        self.ops.set_cursor("support@ikarao.com", "100")
        self.assertEqual(asyncio.run(main.process_notification({"history_id": "90"}))["reason"], "stale_notification")
        self.assertEqual(asyncio.run(main.process_notification({"history_id": "110"}))["recovery"], "incremental_history")
        self.assertEqual(self.ops.cursor("support@ikarao.com"), "110")

    def test_expired_history_never_backfills_unread_inbox(self):
        self.pubsub_ready()
        self.ops.set_cursor("support@ikarao.com", "10")
        class Expired(Exception):
            resp = type("Response", (), {"status": 404})()
        self.gmail.list_added_messages = MagicMock(side_effect=Expired())
        result = asyncio.run(main.process_notification({"history_id": "100"}))
        self.assertEqual(result["recovery"], "history_expired_no_backfill")
        self.assertEqual(result["queued"], 0)
        self.assertTrue(result["manual_review_required"])

    def test_schema_has_chinese_groups_and_examples(self):
        schema = self.client.get("/openapi.json").json()
        self.assertIn("HealthResponse", schema["components"]["schemas"])
        self.assertEqual(len(schema["paths"]["/debug/simulate"]["post"]["requestBody"]["content"]["application/json"]["examples"]), 4)
        self.assertIn("authorization", [p["name"] for p in schema["paths"]["/webhook/gmail-pubsub"]["post"]["parameters"]])


class TestDurability(unittest.TestCase):
    def test_restart_recovers_job_and_duplicate_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "ops.db")
            first = OperationsStore("sqlite", path)
            job, _ = first.enqueue("scan", {"dry_run": True}, "same-notification")
            first.close()
            second = OperationsStore("sqlite", path)
            repeated, created = second.enqueue("scan", {}, "same-notification")
            self.assertFalse(created)
            self.assertEqual(job["id"], repeated["id"])
            self.assertEqual(second.claim("worker", 3)["id"], job["id"])
            second.close()

    def test_two_connections_cannot_claim_same_job_or_mailbox(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "ops.db")
            first, second = OperationsStore("sqlite", path), OperationsStore("sqlite", path)
            first.enqueue("scan", {})
            self.assertTrue(first.acquire("mailbox", "first"))
            self.assertFalse(second.acquire("mailbox", "second"))
            self.assertIsNotNone(first.claim("first", 3))
            self.assertIsNone(second.claim("second", 3))
            first.release("mailbox", "first")
            self.assertTrue(second.acquire("mailbox", "second"))
            first.close()
            second.close()

    def test_expired_claim_recovery_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as directory:
            ops = OperationsStore("sqlite", str(Path(directory) / "ops.db"))
            job, _ = ops.enqueue("scan", {})
            self.assertIsNotNone(ops.claim("crashed", 2, ttl=-1))
            self.assertIsNotNone(ops.claim("recovery", 2, ttl=-1))
            self.assertIsNone(ops.claim("third", 2))
            self.assertEqual(ops.get("job:" + job["id"])["status"], "failed")
            ops.close()

    def test_stale_worker_cannot_finish_new_owners_job(self):
        with tempfile.TemporaryDirectory() as directory:
            ops = OperationsStore("sqlite", str(Path(directory) / "ops.db"))
            job, _ = ops.enqueue("scan", {})
            ops.claim("first", 3, ttl=-1)
            ops.claim("second", 3)
            ops.finish(job["id"], "first", {"fake": True})
            self.assertEqual(ops.get("job:" + job["id"])["owner"], "second")
            ops.finish(job["id"], "second", {"failed": 0})
            self.assertEqual(ops.get("job:" + job["id"])["status"], "completed")
            ops.close()


if __name__ == "__main__":
    unittest.main()
