"""Storage thresholds, quota, read/write distinction and cache safety."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app.chat_config import ChatConfig
from app.chat_db import initialize_database
from app.chat_storage import GIB, MIB, storage_snapshot
from app import storage_budget
from tests.online_chat_test_support import (
    ORIGIN,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    visitor_headers,
)


def usage(total_gib=100, free_gib=50):
    total = int(total_gib * GIB)
    free = int(free_gib * GIB)
    return SimpleNamespace(total=total, used=total - free, free=free)


class TestOnlineChatStorage(unittest.TestCase):
    def test_disk_thresholds_and_wal_growth(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "online_chat.db"
            db.write_bytes(b"x" * 100)
            Path(str(db) + "-wal").write_bytes(b"w" * 128)
            Path(str(db) + "-shm").write_bytes(b"s" * 32)
            env = {
                "CHAT_DB_QUOTA_BYTES": str(1024 * 1024),
                "CHAT_DISK_MIN_FREE_BYTES": str(int(3 * GIB)),
                "CHAT_DISK_CRITICAL_FREE_BYTES": str(int(2.5 * GIB)),
                "CHAT_WAL_MAX_BYTES": str(100),
                "CHAT_DISK_WARNING_PERCENT": "99.9",
                "CHAT_DISK_HIGH_PERCENT": "99.95",
                "CHAT_DISK_CRITICAL_PERCENT": "99.99",
            }
            normal = storage_snapshot(db, env=env, disk_usage=lambda p: usage(1000, 500))
            self.assertTrue(normal.write_allowed)
            self.assertEqual(normal.level, "normal")
            self.assertEqual(normal.db_bytes, 100)
            self.assertEqual(normal.wal_bytes, 128)
            self.assertEqual(normal.shm_bytes, 32)
            self.assertTrue(normal.wal_growth)
            self.assertEqual(normal.code, "CHAT_WAL_GROWTH")
            low = storage_snapshot(db, env=env, disk_usage=lambda p: usage(1000, 2.9))
            self.assertTrue(low.write_allowed)
            self.assertIn(low.level, ("high", "warning"))
            critical = storage_snapshot(db, env=env, disk_usage=lambda p: usage(1000, 2.4))
            self.assertFalse(critical.write_allowed)
            self.assertEqual(critical.state, "critical")
            self.assertEqual(critical.http_status, 503)
            self.assertEqual(critical.code, "CHAT_STORAGE_CRITICAL")
            self.assertTrue(critical.read_allowed)
            percent = storage_snapshot(
                db,
                env={"CHAT_DB_QUOTA_BYTES": str(1024 * 1024)},
                disk_usage=lambda p: usage(100, 1),
            )
            self.assertEqual(percent.code, "CHAT_STORAGE_CRITICAL")

    def test_shared_ecs_baseline_thresholds(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "online_chat.db"
            db.write_bytes(b"x" * 10)
            env = {
                "CHAT_DISK_MIN_FREE_BYTES": str(9 * GIB),
                "CHAT_DISK_CRITICAL_FREE_BYTES": str(int(8.5 * GIB)),
                "CHAT_DB_QUOTA_BYTES": str(2 * GIB),
                "CHAT_DISK_WARNING_PERCENT": "99.9",
                "CHAT_DISK_HIGH_PERCENT": "99.95",
                "CHAT_DISK_CRITICAL_PERCENT": "99.99",
            }
            high = storage_snapshot(db, env=env, disk_usage=lambda p: usage(1000, 8.8))
            self.assertEqual(high.level, "high")
            self.assertTrue(high.write_allowed)
            critical = storage_snapshot(db, env=env, disk_usage=lambda p: usage(1000, 8.4))
            self.assertEqual(critical.state, "critical")

    def test_db_wal_shm_increment_quota_returns_507(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "online_chat.db"
            db.write_bytes(b"x" * 100)
            Path(str(db) + "-wal").write_bytes(b"w" * 60)
            Path(str(db) + "-shm").write_bytes(b"s" * 40)
            env = {
                "CHAT_DB_QUOTA_BYTES": "200",
                "CHAT_DISK_MIN_FREE_BYTES": str(3 * GIB),
                "CHAT_DISK_CRITICAL_FREE_BYTES": str(int(2.5 * GIB)),
            }
            snap = storage_snapshot(db, env=env, incoming=10, disk_usage=lambda p: usage(100, 50))
            self.assertTrue(snap.quota_exceeded)
            self.assertFalse(snap.write_allowed)
            self.assertEqual(snap.state, "full")
            self.assertEqual(snap.http_status, 507)
            self.assertEqual(snap.code, "CHAT_STORAGE_FULL")
            self.assertEqual(snap.used_bytes, 210)
            self.assertTrue(snap.read_allowed)

    def test_storage_critical_rejects_writes_but_allows_snapshot_reads(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                session = create_visitor(client)
                conv = create_conversation(client, session["csrf_token"])
                cid = conv["conversation"]["id"]
                r = client.post(
                    f"/api/chat/visitor/conversations/{cid}/messages",
                    headers=visitor_headers(session["csrf_token"]),
                    json={"client_msg_id": "m1", "body": "hello"},
                )
                self.assertEqual(r.status_code, 200)
                service.disk_usage = lambda p: usage(1000, 0.1)
                status = client.get("/api/chat/visitor/status")
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json()["storage_state"], "critical")
                snapshot = client.get(
                    f"/api/chat/visitor/conversations/{cid}",
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(snapshot.status_code, 200)
                self.assertEqual(
                    snapshot.headers.get("X-Chat-Storage-State"), "critical"
                )
                self.assertEqual(len(snapshot.json()["messages"]), 1)
                # Writes fail with explicit 503.
                write = client.post(
                    f"/api/chat/visitor/conversations/{cid}/messages",
                    headers=visitor_headers(session["csrf_token"]),
                    json={"client_msg_id": "m2", "body": "blocked"},
                )
                self.assertEqual(write.status_code, 503)
                self.assertEqual(write.json()["code"], "CHAT_STORAGE_CRITICAL")
                read_ep = client.post(
                    f"/api/chat/visitor/conversations/{cid}/read",
                    headers=visitor_headers(session["csrf_token"]),
                    json={"last_public_seq": 1},
                )
                self.assertEqual(read_ep.status_code, 503)
                self.assertEqual(read_ep.json()["code"], "CHAT_STORAGE_CRITICAL")
                close_ep = client.post(
                    f"/api/chat/visitor/conversations/{cid}/close",
                    headers=visitor_headers(session["csrf_token"]),
                )
                self.assertEqual(close_ep.status_code, 503)
                # New session rejected under critical.
                client.cookies.clear()
                new_session = client.post(
                    "/api/chat/visitor/session", headers={"Origin": ORIGIN}
                )
                self.assertEqual(new_session.status_code, 503)

    def test_quota_full_returns_507_on_session_creation(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(
                Path(d) / "online_chat.db",
                CHAT_DB_QUOTA_BYTES="1024",
            )
            with chat_client(env) as (app, client, service):
                status = client.get("/api/chat/visitor/status")
                self.assertEqual(status.json()["storage_state"], "full")
                res = client.post("/api/chat/visitor/session", headers={"Origin": ORIGIN})
                self.assertEqual(res.status_code, 507)
                self.assertEqual(res.json()["code"], "CHAT_STORAGE_FULL")

    def test_existing_mail_cache_sweep_never_deletes_chat_files(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            for name in ("online_chat.db", "online_chat.db-wal", "online_chat.db-shm", "online_chat.lock"):
                (folder / name).write_bytes(b"chat-private-data")
            # A disposable mail cache entry that the mail sweeper may remove.
            stale_bin = folder / ("a" * 64 + ".bin")
            stale_json = folder / ("a" * 64 + ".json")
            stale_bin.write_bytes(b"x" * 1024)
            stale_json.write_bytes(b"{}")
            old = time.time() - 100 * 24 * 3600
            os.utime(stale_bin, (old, old))
            os.utime(stale_json, (old, old))
            with patch.dict(
                os.environ,
                {
                    "MAIL_ATTACHMENT_CACHE_DIR": str(folder),
                    "MAIL_ATTACHMENT_CACHE_MAX_BYTES": "10",
                },
                clear=False,
            ):
                storage_budget.sweep_cache()
            for name in ("online_chat.db", "online_chat.db-wal", "online_chat.db-shm", "online_chat.lock"):
                self.assertTrue((folder / name).exists(), name)


if __name__ == "__main__":
    unittest.main()
