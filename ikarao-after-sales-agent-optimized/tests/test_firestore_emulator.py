"""Real Firestore transactions against an explicitly configured local emulator."""
import os
import time
import unittest
import uuid
from unittest.mock import patch

from app.operations import OperationsStore


# Other offline fixtures reset process environment while the suite is running.
_EMULATOR_HOST = os.environ.get("FIRESTORE_EMULATOR_HOST")


@unittest.skipUnless(_EMULATOR_HOST, "Local Firestore emulator not running")
class TestFirestoreEmulator(unittest.TestCase):
    def setUp(self):
        host = _EMULATOR_HOST
        if not host.startswith(("127.0.0.1:", "localhost:")):
            self.fail("These tests must never connect to a production Firestore service")
        self.env = patch.dict(os.environ, {
            "FIRESTORE_EMULATOR_HOST": host,
            "GOOGLE_CLOUD_PROJECT": "ikarao-test-" + uuid.uuid4().hex[:12],
        })
        self.env.start()
        self.first = OperationsStore("firestore", "")
        self.second = OperationsStore("firestore", "")

    def tearDown(self):
        self.first.close()
        self.second.close()
        self.env.stop()

    def test_idle_check_creates_no_lease_document(self):
        self.assertFalse(self.first.has_due_jobs())
        self.assertIsNone(self.first.get("lease:mailbox-work"))

    def test_atomic_claim_and_expired_lease_recovery(self):
        job, _ = self.first.enqueue("scan", {"dry_run": True})
        self.assertEqual(self.first.claim("one", 3, ttl=-1)["id"], job["id"])
        self.assertEqual(self.second.claim("two", 3)["id"], job["id"])
        self.assertFalse(self.first.finish(job["id"], "one", {}))
        self.assertTrue(self.second.finish(job["id"], "two", {}))
        self.assertFalse(self.first.has_due_jobs())

    def test_newest_jobs_query_is_bounded_and_future_retry_is_not_due(self):
        for _ in range(5):
            self.first.enqueue("scan", {})
        jobs = self.first.jobs(limit=2)
        self.assertEqual(len(jobs), 2)
        self.assertGreaterEqual(jobs[0]["created_at"], jobs[1]["created_at"])
        other_project = "isolated-" + uuid.uuid4().hex[:12]
        with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": other_project}):
            store = OperationsStore("firestore", "")
        try:
            job, _ = store.enqueue("scan", {})
            store.claim("owner", 3)
            store.fail(job["id"], "owner", {}, 3)
            self.assertFalse(store.has_due_jobs())
        finally:
            store.close()

    def test_mailbox_lease_serializes_two_connections(self):
        self.assertTrue(self.first.acquire("mailbox", "one"))
        self.assertFalse(self.second.acquire("mailbox", "two"))
        self.first.release("mailbox", "one")
        self.assertTrue(self.second.acquire("mailbox", "two"))
