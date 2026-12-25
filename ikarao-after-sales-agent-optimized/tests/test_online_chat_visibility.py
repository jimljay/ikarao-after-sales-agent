"""Public/internal visibility isolation and summary update tests."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
import unittest

from app.chat_db import connect_db
from app.chat_hub import Sub
from app.chat_service import drain_from_db
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    visitor_headers,
)


class TestOnlineChatVisibility(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.cm = chat_client(base_env(self.db_path))
        self.app, self.client, self.service = self.cm.__enter__()
        self.session = create_visitor(self.client)
        self.vh = visitor_headers(self.session["csrf_token"])
        self.conv = create_conversation(self.client, self.session["csrf_token"], request_id="r1")
        self.cid = self.conv["conversation"]["id"]
        self.db_epoch = self.conv["db_epoch"]
        self.ah = agent_headers()

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def _row(self, sql, params=()):
        conn = connect_db(self.db_path, wal=False)
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def _visitor_views(self):
        snap = self.client.get(
            f"/api/chat/visitor/conversations/{self.cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(snap.status_code, 200, snap.text)
        msgs = self.client.get(
            f"/api/chat/visitor/conversations/{self.cid}/messages?after_seq=0&db_epoch={self.db_epoch}",
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(msgs.status_code, 200, msgs.text)
        return snap.json(), msgs.json()

    def test_internal_note_does_not_change_any_visitor_public_view_or_seq(self):
        # Visitor public message #1.
        first = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": "v1", "body": "customer question"},
        )
        self.assertEqual(first.status_code, 200)
        before_snap, before_msgs = self._visitor_views()
        before_row = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertEqual(before_row["last_public_seq"], 1)
        self.assertEqual(before_row["public_state_version"], 1)
        # Agent sends an internal note without claiming.
        note = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ah,
            json={
                "client_msg_id": "i1",
                "body": "private internal note",
                "visibility": "internal",
                "expected_version": 1,
            },
        )
        self.assertEqual(note.status_code, 200, note.text)
        self.assertFalse(note.json()["delivered_to_visitor"])
        after_snap, after_msgs = self._visitor_views()
        self.assertEqual(before_snap["conversation"], after_snap["conversation"])
        self.assertEqual(before_snap["snapshot_public_seq"], after_snap["snapshot_public_seq"])
        self.assertEqual(before_snap["public_state_version"], after_snap["public_state_version"])
        self.assertEqual(before_snap["messages"], after_snap["messages"])
        self.assertEqual(before_msgs, after_msgs)
        self.assertNotIn("private internal note", str(after_snap))
        self.assertNotIn("private internal note", str(after_msgs))
        after_row = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        for field in (
            "last_public_seq",
            "last_public_preview",
            "public_updated_at",
            "public_state_version",
            "waiting_since",
            "assigned_agent_id",
            "next_public_seq",
        ):
            self.assertEqual(before_row[field], after_row[field], field)
        # Internal note did update internal-only summary fields and version/seq.
        self.assertEqual(after_row["last_message_visibility"], "internal")
        self.assertEqual(after_row["last_message_preview"], "private internal note")
        self.assertEqual(after_row["last_message_seq"], 2)
        self.assertEqual(after_row["next_seq"], 3)
        self.assertEqual(after_row["version"], 2)
        self.assertIsNone(after_row["assigned_agent_id"])
        # Visitor read state stays at public seq 1.
        read = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/read",
            headers=self.vh,
            json={"last_public_seq": 1},
        )
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.json()["last_read_public_seq"], 1)
        # SSE drain emits no frame for the internal note (no message/state change).
        frames = []
        async def fake_send(msg):
            if msg["type"] == "http.response.body":
                frames.append(msg["body"])
        sub = Sub(
            fake_send,
            kind="visitor",
            cursor=1,
            auth_deadline=time.monotonic() + 100,
            conversation_id=self.cid,
            db_epoch=self.db_epoch,
            last_sent_state_ver=1,
        )
        sub.extra["token_hash"] = self.session["db_epoch"] and self._token_hash()
        asyncio.run(drain_from_db(sub, self.service))
        self.assertEqual(frames, [])
        self.assertEqual(sub.cursor, 1)

    def _token_hash(self):
        from app.chat_guardrails import token_hash

        raw = self.client.cookies.get("ikarao_chat_session_dev")
        return token_hash(raw)

    def test_internal_note_after_public_reply_preserves_public_summary(self):
        self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": "v1", "body": "question"},
        )
        row1 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        waiting_before = row1["waiting_since"]
        self.assertIsNotNone(waiting_before)
        reply = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ah,
            json={
                "client_msg_id": "a1",
                "body": "public answer",
                "visibility": "public",
                "expected_version": 1,
            },
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertTrue(reply.json()["delivered_to_visitor"])
        row2 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertEqual(row2["last_public_seq"], 2)
        self.assertEqual(row2["last_public_preview"], "public answer")
        self.assertEqual(row2["last_public_preview"], row2["last_message_preview"])
        self.assertIsNone(row2["waiting_since"])
        self.assertEqual(row2["public_state_version"], 1)
        self.assertIsNotNone(row2["last_agent_message_at"])
        self.assertIsNotNone(row2["assigned_agent_id"])
        public_updated = row2["public_updated_at"]
        # Internal note afterwards does not overwrite public summary.
        note = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ah,
            json={
                "client_msg_id": "i1",
                "body": "internal followup",
                "visibility": "internal",
                "expected_version": 2,
            },
        )
        self.assertEqual(note.status_code, 200, note.text)
        row3 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertEqual(row3["last_public_seq"], 2)
        self.assertEqual(row3["last_public_preview"], "public answer")
        self.assertEqual(row3["public_updated_at"], public_updated)
        self.assertEqual(row3["public_state_version"], 1)
        self.assertEqual(row3["last_message_preview"], "internal followup")
        self.assertEqual(row3["last_message_visibility"], "internal")
        snap, msgs = self._visitor_views()
        self.assertEqual([m["body"] for m in snap["messages"]], ["question", "public answer"])
        self.assertEqual([m["public_seq"] for m in snap["messages"]], [1, 2])
        self.assertEqual([m["body"] for m in msgs["messages"]], ["question", "public answer"])
        self.assertNotIn("internal followup", str(snap))

    def test_visitor_payloads_never_leak_internal_fields(self):
        self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": "v1", "body": "public text"},
        )
        self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ah,
            json={
                "client_msg_id": "i1",
                "body": "secret note",
                "visibility": "internal",
                "expected_version": 1,
            },
        )
        snap, msgs = self._visitor_views()
        allowed_conv = {
            "id",
            "channel",
            "status",
            "identity_level",
            "created_at",
            "public_updated_at",
            "last_public_seq",
            "public_state_version",
        }
        self.assertTrue(set(snap["conversation"]).issubset(allowed_conv))
        allowed_msg = {
            "id",
            "public_seq",
            "sender_type",
            "visibility",
            "body",
            "created_at",
            "delivery_state",
            "attachments",
        }
        for message in snap["messages"] + msgs["messages"]:
            self.assertTrue(set(message).issubset(allowed_msg))
            self.assertEqual(message["visibility"], "public")
        for forbidden in (
            "internal note",
            "secret note",
            "last_message_preview",
            "last_message_visibility",
            "assigned_agent_id",
            "waiting_since",
            "closed_by",
            "version",
            "next_seq",
            "session_id",
            "visitor_id",
        ):
            if forbidden.startswith(("internal", "secret")):
                self.assertNotIn(forbidden, str(snap))
                self.assertNotIn(forbidden, str(msgs))
            else:
                self.assertNotIn(forbidden, snap["conversation"])
                self.assertNotIn(forbidden, snap)
                for message in snap["messages"] + msgs["messages"]:
                    self.assertNotIn(forbidden, message)

    def test_waiting_since_coalesce_and_public_state_version_semantics(self):
        self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": "v1", "body": "first"},
        )
        row1 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        waiting = row1["waiting_since"]
        self.assertIsNotNone(waiting)
        # Second visitor message must not reset waiting_since.
        self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": "v2", "body": "second"},
        )
        row2 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertEqual(row2["waiting_since"], waiting)
        # Claim/release/read do not change public_state_version.
        claim = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/claim",
            headers=self.ah,
            json={"expected_version": row2["version"]},
        )
        self.assertEqual(claim.status_code, 200, claim.text)
        v = claim.json()["conversation_version"]
        read = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/read",
            headers=self.ah,
            json={"last_read_seq": 2},
        )
        self.assertEqual(read.status_code, 200, read.text)
        release = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/release",
            headers=self.ah,
            json={"expected_version": v},
        )
        self.assertEqual(release.status_code, 200, release.text)
        row3 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertEqual(row3["public_state_version"], 1)
        self.assertEqual(row3["waiting_since"], waiting)
        # Close increments public_state_version and clears waiting.
        close = self.client.post(f"/api/chat/visitor/conversations/{self.cid}/close", headers=self.vh)
        self.assertEqual(close.status_code, 200)
        self.assertEqual(close.json()["public_state_version"], 2)
        row4 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertIsNone(row4["waiting_since"])
        # Reopen increments public_state_version again.
        reopen = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/reopen",
            headers=self.ah,
            json={"expected_version": row4["version"]},
        )
        self.assertEqual(reopen.status_code, 200, reopen.text)
        self.assertEqual(reopen.json()["public_state_version"], 3)
        row5 = self._row("SELECT * FROM chat_conversations WHERE id=?", (self.cid,))
        self.assertIsNone(row5["assigned_agent_id"])
        self.assertIsNone(row5["waiting_since"])


if __name__ == "__main__":
    unittest.main()
