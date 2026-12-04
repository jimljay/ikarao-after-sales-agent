"""Automatic inbox scanning: no network calls, model requests or Gmail writes."""
import asyncio
import time
import unittest
from unittest.mock import MagicMock, patch

import test_api
from app import main
from app.gmail_client import GmailServiceClient
from app.operations import OperationsStore


class TestAutoScan(unittest.TestCase):
    setUp = test_api.TestAPI.setUp
    tearDown = test_api.TestAPI.tearDown
    ready = test_api.TestAPI.ready

    def enable(self):
        self.ready()
        response = self.client.put("/automation/inbox", headers=test_api.HEADERS,
                                   json={"enabled": True})
        self.assertEqual(response.status_code, 200)
        return self.ops.auto_scan("support@ikarao.com")

    def due(self):
        state = self.ops.auto_scan("support@ikarao.com")
        self.ops.update_auto_scan("support@ikarao.com", state["generation"], {"next_run_at": 0})

    def test_access_and_disabled_default(self):
        self.assertEqual(self.client.get("/automation/inbox").status_code, 401)
        self.assertEqual(self.client.put("/automation/inbox", json={"enabled": True}).status_code, 401)
        status = self.client.get("/automation/inbox", headers=test_api.HEADERS).json()
        self.assertFalse(status["enabled"])
        self.assertIsNone(asyncio.run(main.automatic_scan_tick()))
        self.assertEqual(self.ops.jobs(), [])

    def test_enable_requires_configuration_and_valid_bounds(self):
        self.assertEqual(self.client.put("/automation/inbox", headers=test_api.HEADERS,
                                        json={"enabled": True}).status_code, 503)
        self.ready()
        self.assertEqual(self.client.put("/automation/inbox", headers=test_api.HEADERS,
                                        json={"enabled": True, "interval_seconds": 1}).status_code, 422)

    def test_enable_is_durable_and_waits_five_minutes(self):
        before = int(time.time() * 1000)
        state = self.enable()
        self.assertGreaterEqual(state["received_after_ms"], before)
        self.assertGreater(state["next_run_at"], time.time() + 295)
        self.assertIsNone(asyncio.run(main.automatic_scan_tick()))
        second = OperationsStore("sqlite", self.settings.operations_db_path)
        try:
            self.assertEqual(second.auto_scan("support@ikarao.com"), state)
        finally:
            second.close()

    def test_pending_job_prevents_another_scheduled_job(self):
        state = self.enable()
        self.due()
        job = asyncio.run(main.automatic_scan_tick())
        self.assertEqual(job["type"], "auto_scan")
        self.assertEqual(job["payload"]["received_after_ms"], state["received_after_ms"])
        self.assertEqual(job["payload"]["page_token"], "")
        self.due()
        self.assertIsNone(asyncio.run(main.automatic_scan_tick()))
        self.assertEqual(len(self.ops.jobs()), 1)

    def test_old_or_missing_timestamp_never_calls_model(self):
        state = self.enable()
        payload = {"dry_run": False, "max_threads": 5, "thread_ids": ["t1"],
                   "auto_generation": state["generation"], "received_after_ms": state["received_after_ms"]}
        for received in (0, state["received_after_ms"] - 1, state["received_after_ms"]):
            self.gmail.contexts["t1"]["latest_received_ms"] = received
            result = asyncio.run(main.scan_unprocessed_inbox(payload))
            self.assertEqual(result["results"][0]["reason"], "before_automatic_scan_start")
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.gmail.created, [])

    def test_new_message_is_filtered_and_saved_as_one_draft(self):
        state = self.enable()
        self.gmail.contexts["t1"]["latest_received_ms"] = state["received_after_ms"] + 1
        self.gmail.list_candidate_page = MagicMock(return_value={"thread_ids": ["t1"], "next_page_token": "second"})
        self.due()
        job = asyncio.run(main.automatic_scan_tick())
        asyncio.run(main.run_one_job())
        self.assertEqual(self.ops.get("job:" + job["id"])["result"]["succeeded"], 1)
        self.assertEqual(self.gmail.list_candidate_page.call_args.kwargs["received_after_ms"], state["received_after_ms"])
        self.assertEqual(self.ops.auto_scan("support@ikarao.com")["page_token"], "second")
        self.assertIsNone(self.ops.get("scan-page:support@ikarao.com"))
        self.assertEqual(len(self.gmail.created), 1)

    def test_paused_queued_job_never_reads_mail_or_calls_model(self):
        self.enable()
        self.due()
        asyncio.run(main.automatic_scan_tick())
        self.client.put("/automation/inbox", headers=test_api.HEADERS, json={"enabled": False})
        self.gmail.get_profile = MagicMock(side_effect=AssertionError("must not read Gmail"))
        asyncio.run(main.run_one_job())
        self.runner.process_ticket.assert_not_called()
        self.assertEqual(self.gmail.created, [])

    def test_pause_during_generation_prevents_draft_write(self):
        state = self.enable()
        self.gmail.contexts["t1"]["latest_received_ms"] = state["received_after_ms"] + 1
        self.gmail.list_candidate_page = MagicMock(return_value={"thread_ids": ["t1"], "next_page_token": ""})
        async def generate(ctx):
            self.ops.configure_auto_scan("support@ikarao.com", False, 300, 5)
            return test_api.good_result()
        self.runner.process_ticket.side_effect = generate
        self.due()
        asyncio.run(main.automatic_scan_tick())
        asyncio.run(main.run_one_job())
        self.assertEqual(self.gmail.created, [])

    def test_resume_excludes_old_window_and_old_jobs(self):
        old = self.enable()
        self.due()
        job = asyncio.run(main.automatic_scan_tick())
        self.ops.configure_auto_scan("support@ikarao.com", False, 300, 5)
        with patch("app.operations.time.time", return_value=time.time() + 60):
            new = self.ops.configure_auto_scan("support@ikarao.com", True, 300, 5)
        self.assertGreater(new["received_after_ms"], old["received_after_ms"])
        self.assertNotEqual(new["generation"], old["generation"])
        result = asyncio.run(main.execute_job(job))
        self.assertEqual(result["reason"], "automatic_scan_paused")
        self.runner.process_ticket.assert_not_called()

    def test_retry_keeps_pause_and_cutoff_protection(self):
        state = self.enable()
        self.due()
        job = asyncio.run(main.automatic_scan_tick())
        claimed = self.ops.claim("test-owner", 3)
        self.ops.finish(claimed["id"], "test-owner", {"failed": 1, "retry_thread_ids": ["t1"]})
        retried = self.ops.retry(job["id"])
        self.assertEqual(retried["type"], "auto_scan")
        self.assertEqual(retried["payload"]["received_after_ms"], state["received_after_ms"])

    def test_two_schedulers_or_crash_do_not_duplicate_the_same_due_job(self):
        self.enable()
        self.due()
        with patch.object(self.ops, "update_auto_scan", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                asyncio.run(main.automatic_scan_tick())
        first = self.ops.jobs()[0]
        second = asyncio.run(main.automatic_scan_tick())
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.ops.jobs()), 1)

    def test_query_uses_epoch_and_preserves_inbox_filter(self):
        client = object.__new__(GmailServiceClient)
        client.service = MagicMock()
        client.service.users().threads().list().execute.return_value = {"threads": [], "nextPageToken": "next"}
        client.list_candidate_page(5, received_after_ms=1796090000123)
        args = client.service.users().threads().list.call_args.kwargs
        self.assertIn("after:1796090000", args["q"])
        self.assertIn("in:inbox", args["q"])
        self.assertNotIn("is:unread", args["q"])
        client.list_candidate_page(5)
        self.assertIn('is:unread',client.service.users().threads().list.call_args.kwargs['q'])

    def test_shared_mailbox_lease_blocks_other_version_writer(self):
        self.ready()
        lease = OperationsStore("sqlite", self.tmp.name + "/shared-lease.db")
        try:
            lease.acquire("mailbox-work", "other-version", 900)
            job, _ = self.ops.enqueue("scan", {"dry_run": True, "max_threads": 1})
            with patch.object(main, "get_mailbox_operations", return_value=lease):
                self.assertFalse(asyncio.run(main.run_one_job()))
                self.assertEqual(self.ops.get("job:" + job["id"])["status"], "queued")
                lease.release("mailbox-work", "other-version")
                self.assertTrue(asyncio.run(main.run_one_job()))
            self.assertEqual(self.ops.get("job:" + job["id"])["status"], "completed")
        finally:
            lease.close()


if __name__ == "__main__":
    unittest.main()
