"""Schema/DDL/atomic initialization tests for online_chat.db."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app.chat_db as chat_db
from app.chat_db import (
    ALL_TABLES,
    CORE_TABLES,
    CONTROL_TABLES,
    EXPECTED_INDEX_COUNT,
    ChatDatabaseError,
    connect_db,
    initialize_database,
    schema_checksum,
    validate_database,
)
from app.chat_guardrails import client_msg_hash, token_hash
import app.chat_store as store


def valid_message_values(**overrides):
    values = {
        "id": "m_" + "1" * 32,
        "conversation_id": None,
        "seq": 1,
        "public_seq": 1,
        "sender_type": "visitor",
        "sender_id": "v_" + "1" * 32,
        "client_msg_id": "c1",
        "client_msg_hash": client_msg_hash("c1conv", "public", "hello"),
        "visibility": "public",
        "body": "hello",
        "created_at": 100,
        "updated_at": 100,
    }
    values.update(overrides)
    return values


class TestOnlineChatSchema(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "online_chat.db"
        initialize_database(self.path, mode="online", now=1000)
        self.conn = connect_db(self.path, wal=False)

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _seed_conversation(self, visitor="v_" + "1" * 32, session="s_" + "1" * 32, conversation="c1conv"):
        raw_token = "raw-token-value"
        self.conn.execute(
            "INSERT INTO chat_visitors(id,identity_level,created_at,last_seen_at) VALUES (?,?,?,?)",
            (visitor, "anonymous", 100, 100),
        )
        self.conn.execute(
            "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,expires_at,created_at,last_seen_at) VALUES (?,?,?,?,?,?,?)",
            (session, visitor, token_hash(raw_token + visitor), "csrf", 5000, 100, 100),
        )
        self.conn.execute(
            "INSERT INTO chat_conversations(id,visitor_id,session_id,created_at,updated_at,public_updated_at) VALUES (?,?,?,?,?,?)",
            (conversation, visitor, session, 100, 100, 100),
        )
        self.conn.commit()
        return visitor, session, conversation

    def _insert_message(self, **overrides):
        values = valid_message_values(**overrides)
        if values.get("conversation_id") is None:
            values["conversation_id"] = self.conv_id
        if values.get("sender_type") == "visitor":
            values["sender_id"] = self.visitor_id
        elif values.get("sender_type") == "agent":
            values["sender_id"] = "a" * 32
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        self.conn.execute(
            f"INSERT INTO chat_messages({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )

    def test_core_and_control_tables_and_25_indexes(self):
        tables = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        self.assertEqual(len(CORE_TABLES), 9)
        self.assertEqual(len(CONTROL_TABLES), 3)
        self.assertEqual(tables, set(ALL_TABLES))
        indexes = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
            )
        }
        self.assertEqual(len(indexes), 25)
        self.assertEqual(len(indexes), EXPECTED_INDEX_COUNT)
        info = validate_database(self.conn)
        self.assertEqual(info["index_count"], 25)

    def test_pragmas_wal_foreign_keys_busy_timeout(self):
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL

    def test_schema_migrations_and_runtime_state_defaults(self):
        rows = self.conn.execute(
            "SELECT version,name,checksum FROM schema_migrations ORDER BY version ASC"
        ).fetchall()
        self.assertEqual([row["version"] for row in rows], [1, 2])
        self.assertEqual(rows[-1]["checksum"], schema_checksum())
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 2)
        runtime = self.conn.execute("SELECT * FROM chat_runtime_state WHERE id=1").fetchone()
        self.assertEqual(runtime["mode"], "online")
        self.assertGreaterEqual(len(runtime["db_epoch"]), 16)
        self.assertLessEqual(len(runtime["db_epoch"]), 64)

    def test_atomic_init_mode_and_reopen_preserves_state(self):
        other = self.dir / "other.db"
        initialize_database(other, mode="offline_message", now=1234)
        conn = connect_db(other, wal=False)
        try:
            runtime = conn.execute("SELECT mode, db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
            epoch = runtime["db_epoch"]
            self.assertEqual(runtime["mode"], "offline_message")
        finally:
            conn.close()
        initialize_database(other, mode="online", now=5678)
        conn = connect_db(other, wal=False)
        try:
            runtime = conn.execute("SELECT mode, db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
            self.assertEqual(runtime["mode"], "offline_message")
            self.assertEqual(runtime["db_epoch"], epoch)
        finally:
            conn.close()

    def test_atomic_init_failure_cleans_temp_and_never_creates_target(self):
        target = self.dir / "failed.db"
        with patch.object(chat_db, "validate_database", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                initialize_database(target, mode="online")
        self.assertFalse(target.exists())
        leftovers = [
            p.name
            for p in self.dir.iterdir()
            if p.name.startswith("failed.db")
        ]
        self.assertEqual(leftovers, [])

    def test_reject_unknown_non_chat_databases(self):
        unknown = self.dir / "unknown.db"
        conn = sqlite3.connect(unknown)
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        with self.assertRaises(ChatDatabaseError):
            initialize_database(unknown)
        foreign = self.dir / "foreign.db"
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE schema_migrations (version INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(ChatDatabaseError):
            initialize_database(foreign)
        missing = self.dir / "missing.db"
        conn = sqlite3.connect(target_path := str(missing))
        conn.execute("CREATE TABLE chat_visitors (id TEXT)")
        conn.commit()
        conn.close()
        with self.assertRaises(ChatDatabaseError):
            initialize_database(missing)

    def test_existing_chat_db_checksum_mismatch_rejected(self):
        self.conn.execute("UPDATE schema_migrations SET checksum=?", ("0" * 64,))
        self.conn.commit()
        self.conn.close()
        with self.assertRaises(ChatDatabaseError):
            initialize_database(self.path)
        self.conn = connect_db(self.path, wal=False)

    def test_illegal_message_constraints(self):
        self.visitor_id, self.session_id, self.conv_id = self._seed_conversation()
        valid_hash = "f" * 64
        bad_cases = [
            dict(client_msg_id="a\tb", client_msg_hash=valid_hash),
            dict(client_msg_id="a\nb", client_msg_hash=valid_hash),
            dict(client_msg_id="a\rb", client_msg_hash=valid_hash),
            dict(client_msg_id="a\x00b", client_msg_hash=valid_hash),
            dict(client_msg_id="   ", client_msg_hash=valid_hash),
            dict(client_msg_id="x" * 129, client_msg_hash=valid_hash),
            dict(client_msg_id="ok", client_msg_hash="F" * 64),
            dict(client_msg_id="ok", client_msg_hash="g" * 64),
            dict(client_msg_id="ok", client_msg_hash="a" * 63),
            dict(client_msg_id="ok", client_msg_hash="a" * 63 + "\x00"),
            dict(client_msg_id="ok", client_msg_hash="a" * 63 + "z"),
            dict(body="bad\x00body"),
            dict(body=" \n\t\r "),
            dict(body="x" * 4001),
            dict(seq="not-int"),
            dict(seq=0),
            dict(public_seq="not-int"),
            dict(public_seq=0),
            dict(sender_type="visitor", visibility="internal", public_seq=None),
            dict(sender_type="agent", visibility="public", public_seq=None),
            dict(sender_type="agent", visibility="internal", public_seq=1),
            dict(sender_type="agent", visibility="public", client_msg_id=None, client_msg_hash=None),
            dict(sender_type="agent", visibility="internal", body="x" * 8001),
            dict(sender_type="system", visibility="internal", public_seq=1, client_msg_id=None, client_msg_hash=None),
        ]
        for index, case in enumerate(bad_cases):
            values = valid_message_values(
                id="m_bad" + str(index),
                conversation_id=self.conv_id,
                sender_id=self.visitor_id if case.get("sender_type", "visitor") == "visitor" else "a" * 32,
                client_msg_hash=case.get("client_msg_hash", "a" * 64),
            )
            values.update(case)
            columns = ",".join(values)
            placeholders = ",".join("?" for _ in values)
            with self.subTest(case=case):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.conn.execute(
                        f"INSERT INTO chat_messages({columns}) VALUES ({placeholders})",
                        tuple(values.values()),
                    )
                self.conn.rollback()

    def test_illegal_structural_constraints(self):
        self.visitor_id, self.session_id, self.conv_id = self._seed_conversation()
        # Duplicate public seq.
        self._insert_message(id="m_ok1", seq=1, public_seq=1, client_msg_id="ok1", client_msg_hash=client_msg_hash(self.conv_id, "public", "hello"))
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_message(id="m_dup", seq=2, public_seq=1, client_msg_id="ok2", client_msg_hash=client_msg_hash(self.conv_id, "public", "hello"))
        self.conn.rollback()
        # Duplicate idempotency key.
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_message(id="m_dup2", seq=2, public_seq=2, client_msg_id="ok1", client_msg_hash=client_msg_hash(self.conv_id, "public", "other"))
        self.conn.rollback()
        # Cross-visitor composite FK: session belongs to visitor1, conversation visitor2.
        self.conn.execute(
            "INSERT INTO chat_visitors(id,identity_level,created_at,last_seen_at) VALUES (?,?,?,?)",
            ("v_other", "anonymous", 100, 100),
        )
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO chat_conversations(id,visitor_id,session_id,created_at,updated_at) VALUES (?,?,?,?,?)",
                ("c_cross", "v_other", self.session_id, 100, 100),
            )
        self.conn.rollback()
        # Runtime invariants.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO chat_runtime_state(id,mode,db_epoch,updated_at) VALUES (2,'online','1234567890123456',1)")
        self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE chat_runtime_state SET mode='bogus' WHERE id=1")
        self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE chat_runtime_state SET db_epoch='short' WHERE id=1")
        self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE chat_runtime_state SET purged_before_event_id=100, last_assigned_event_id=50 WHERE id=1")
        self.conn.rollback()
        # Conversation public_state_version must be integer >= 1.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE chat_conversations SET public_state_version=0 WHERE id=?", (self.conv_id,))
        self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE chat_conversations SET last_public_seq=next_public_seq WHERE id=?", (self.conv_id,))
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
