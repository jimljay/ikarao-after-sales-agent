"""Boundary tests with fake Gmail responses; no real account or network access."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.gmail_client import GmailServiceClient
from app.operations import OperationsStore
from scripts.init_local import initialize


class TestGmailPagination(unittest.TestCase):
    def setUp(self):
        self.gmail = object.__new__(GmailServiceClient)
        self.gmail.service = MagicMock()

    def test_history_paginates_filters_non_inbox_and_deduplicates_messages(self):
        call = self.gmail.service.users.return_value.history.return_value.list
        call.return_value.execute.side_effect = [
            {"nextPageToken": "page-2", "history": [{"messagesAdded": [
                {"message": {"id": "one", "threadId": "thread-1", "labelIds": ["INBOX", "UNREAD"]}},
                {"message": {"id": "sent", "threadId": "thread-2", "labelIds": ["SENT"]}},
                {"message": {"id": "promo", "threadId": "thread-3", "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"]}}]}]},
            {"history": [{"messagesAdded": [
                {"message": {"id": "one", "threadId": "thread-1", "labelIds": ["INBOX"]}},
                {"message": {"id": "two", "threadId": "thread-4", "labelIds": ["INBOX"]}}]}]},
        ]
        result = self.gmail.list_added_messages("10")
        self.assertEqual([row["message_id"] for row in result], ["one", "two"])
        self.assertEqual(call.call_args.kwargs["pageToken"], "page-2")
        self.assertEqual(call.call_args.kwargs["startHistoryId"], "10")

    def test_bootstrap_reads_all_pages(self):
        call = self.gmail.service.users.return_value.threads.return_value.list
        call.return_value.execute.side_effect = [{"threads": [{"id": "t1"}], "nextPageToken": "next"}, {"threads": [{"id": "t2"}]}]
        self.assertEqual(self.gmail.list_all_candidate_threads(), ["t1", "t2"])
        self.assertEqual(call.call_args.kwargs["pageToken"], "next")

    def test_existing_draft_is_found_in_thread_metadata_without_listing_draft_box(self):
        drafts = self.gmail.service.users.return_value.drafts.return_value
        threads = self.gmail.service.users.return_value.threads.return_value
        threads.get.return_value.execute.return_value = {"messages": [
            {"id": "draft-msg", "labelIds": ["DRAFT"], "payload": {"headers": [
                {"name": "In-Reply-To", "value": "<original@example.com>"}]}}]}
        self.assertTrue(self.gmail.thread_has_draft_for_rfc_id("target", "<original@example.com>"))
        drafts.list.assert_not_called()
        drafts.get.assert_not_called()
        self.assertEqual(threads.get.call_args.kwargs["format"], "metadata")


class TestLocalSetupAndQueue(unittest.TestCase):
    def test_initializer_preserves_existing_credentials_and_valid_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env.example").write_text("LLM_API_KEY=placeholder\nCRON_SHARED_SECRET=change_me_to_a_random_string\n")
            initialize(root)
            first = (root / ".env").read_text()
            self.assertNotIn("change_me", first)
            self.assertEqual(first, initialize(root).read_text())
            configured = "LLM_API_KEY=existing-private-value\nCRON_SHARED_SECRET=existing-valid-local-access-secret\n"
            (root / ".env").write_text(configured)
            initialize(root)
            self.assertEqual((root / ".env").read_text(), configured)

    def test_parallel_workers_cannot_claim_same_job(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "ops.db")
            first, second = OperationsStore("sqlite", path), OperationsStore("sqlite", path)
            first.enqueue("scan", {})
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda pair: pair[0].claim(pair[1], 3), [(first, "first"), (second, "second")]))
            self.assertEqual(sum(value is not None for value in results), 1)
            first.close()
            second.close()

    def test_auto_retry_backoff_then_failure_is_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            ops = OperationsStore("sqlite", str(Path(directory) / "ops.db"))
            job, _ = ops.enqueue("notification", {})
            ops.claim("first", 2)
            ops.fail(job["id"], "first", {"code": "timeout"}, 2)
            self.assertIsNone(ops.claim("too-early", 2))
            with patch("app.operations.time.time", return_value=job["created_at"] + 100):
                self.assertIsNotNone(ops.claim("second", 2))
                ops.fail(job["id"], "second", {"code": "timeout"}, 2)
            self.assertEqual(ops.get("job:" + job["id"])["status"], "failed")
            self.assertIsNotNone(ops.retry(job["id"]))
            self.assertEqual(ops.get("job:" + job["id"])["attempts"], 0)
            ops.close()

    def test_local_mcp_server_still_exposes_readonly_tools(self):
        from mcp_servers.lingxing_mcp import mcp
        tools = asyncio.run(mcp.list_tools())
        self.assertEqual({tool.name for tool in tools}, {"query_order_by_id_or_email", "query_logistics_tracking", "query_after_sales_work_orders", "search_after_sales_kb"})
        self.assertTrue(asyncio.run(mcp.call_tool("search_after_sales_kb", {"topic": "activation"})))


if __name__ == "__main__":
    unittest.main()
