"""Agent API: bootstrap snapshots, claim/transfer/release/close/reopen, conflicts, unread."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from app.chat_db import connect_db
from app.chat_guardrails import ChatError
import app.chat_store as store
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    visitor_headers,
)


class TestOnlineChatAgentApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.cm = chat_client(base_env(self.db_path))
        self.app, self.client, self.service = self.cm.__enter__()
        self.session = create_visitor(self.client)
        self.vh = visitor_headers(self.session["csrf_token"])
        self.conv = create_conversation(self.client, self.session["csrf_token"], request_id="r1")
        self.cid = self.conv["conversation"]["id"]
        self.agent_a = "a" * 32
        self.session_a = "1" * 64
        self.agent_b = "b" * 32
        self.session_b = "2" * 64
        self.ha = agent_headers(user_id=self.agent_a, session_id=self.session_a, username="alice")
        self.hb = agent_headers(user_id=self.agent_b, session_id=self.session_b, username="bob")
        self.hadmin = agent_headers(
            user_id="c" * 32, session_id="3" * 64, username="root", role="admin"
        )

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def _row(self, cid=None):
        conn = connect_db(self.db_path, wal=False)
        try:
            return conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (cid or self.cid,)
            ).fetchone()
        finally:
            conn.close()

    def _visitor_send(self, client_msg_id, body, cid=None):
        r = self.client.post(
            f"/api/chat/visitor/conversations/{cid or self.cid}/messages",
            headers=self.vh,
            json={"client_msg_id": client_msg_id, "body": body},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _agent_send(self, headers, client_msg_id, body, visibility, expected_version, cid=None, expect=200):
        r = self.client.post(
            f"/api/chat/agent/conversations/{cid or self.cid}/messages",
            headers=headers,
            json={
                "client_msg_id": client_msg_id,
                "body": body,
                "visibility": visibility,
                "expected_version": expected_version,
            },
        )
        self.assertEqual(r.status_code, expect, r.text)
        return r.json()

    def test_bootstrap_same_transaction_snapshot_and_detail(self):
        self._visitor_send("v1", "hello")
        r = self.client.get("/api/chat/agent/status", headers=self.ha)
        self.assertEqual(r.status_code, 200, r.text)
        status = r.json()
        self.assertEqual(status["me"]["id"], self.agent_a)
        self.assertEqual(status["state"], "online")
        self.assertEqual(status["counts"]["unassigned"], 1)
        self.assertEqual(status["counts"]["waiting"], 1)
        self.assertEqual(status["counts"]["mine"], 0)
        self.assertEqual(status["counts"]["unread"], 1)
        boot = self.client.get("/api/chat/agent/bootstrap?view=unassigned", headers=self.ha)
        self.assertEqual(boot.status_code, 200, boot.text)
        data = boot.json()
        for key in (
            "items",
            "next_cursor",
            "snapshot_event_id",
            "db_epoch",
            "purged_before_event_id",
            "last_assigned_event_id",
            "counts",
            "state",
            "me",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["snapshot_event_id"], data["last_assigned_event_id"])
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["id"], self.cid)
        self.assertEqual(item["unread_count"], 1)
        self.assertEqual(item["waiting_since"] is not None, True)
        self.assertEqual(data["counts"]["unassigned"], 1)
        detail = self.client.get(f"/api/chat/agent/conversations/{self.cid}", headers=self.ha)
        self.assertEqual(detail.status_code, 200)
        body = detail.json()
        self.assertEqual(body["conversation"]["id"], self.cid)
        self.assertEqual(len(body["messages"]), 1)
        self.assertIsNone(body["assignment"])
        missing = self.client.get("/api/chat/agent/conversations/nope", headers=self.ha)
        self.assertEqual(missing.status_code, 404)
        # expected_actor mismatch rejected.
        mismatch = self.client.get(
            f"/api/chat/agent/status?expected_actor={self.agent_b}", headers=self.ha
        )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(mismatch.json()["code"], "ACTOR_MISMATCH")

    def test_public_reply_auto_claims_and_rolls_back_atomically(self):
        self._visitor_send("v1", "question")
        self.assertEqual(self._row()["version"], 1)
        sent = self._agent_send(self.ha, "a1", "answer", "public", 1)
        self.assertTrue(sent["delivered_to_visitor"])
        self.assertEqual(sent["conversation_version"], 2)
        self.assertIsNotNone(sent["assignment"])
        self.assertEqual(sent["assignment"]["assignment_type"], "claim")
        row = self._row()
        self.assertEqual(row["assigned_agent_id"], self.agent_a)
        self.assertEqual(row["assigned_agent_username"], "alice")
        self.assertEqual(row["waiting_since"], None)
        self.assertEqual(row["last_public_seq"], 2)
        # Direct transaction rollback after auto-claim leaves no orphan assignment/message.
        conn = connect_db(self.db_path, wal=False)
        try:
            original = store.insert_event
            calls = {"n": 0}

            def flaky(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise RuntimeError("synthetic failure")
                return original(*args, **kwargs)

            # Create a fresh unassigned conversation for rollback isolation.
            self.client.post(
                f"/api/chat/visitor/conversations/{self.cid}/close", headers=self.vh
            )
            new_conv = create_conversation(
                self.client, self.session["csrf_token"], request_id="r2"
            )
            cid2 = new_conv["conversation"]["id"]
            self._visitor_send("v2", "second", cid=cid2)
            before = self._row(cid2)
            with patch.object(store, "insert_event", side_effect=flaky):
                with self.assertRaises(RuntimeError):
                    store.agent_send_message_tx(
                        conn,
                        conversation_id=cid2,
                        agent_id=self.agent_a,
                        agent_username="alice",
                        client_msg_id="rollback-1",
                        body="will fail",
                        visibility="public",
                        expected_version=before["version"],
                    )
            after = self._row(cid2)
            self.assertIsNone(after["assigned_agent_id"])
            self.assertEqual(after["version"], before["version"])
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM chat_assignments WHERE conversation_id=? AND status='active'",
                    (cid2,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM chat_messages WHERE conversation_id=? AND client_msg_id='rollback-1'",
                    (cid2,),
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()
        # Internal note never claims an unassigned conversation.
        note = self._agent_send(
            self.ha,
            "i1",
            "note",
            "internal",
            after["version"],
            cid=cid2,
        )
        self.assertFalse(note["delivered_to_visitor"])
        self.assertIsNone(self._row(cid2)["assigned_agent_id"])

    def test_claim_transfer_release_permissions_and_conflicts(self):
        self._visitor_send("v1", "hi")
        v0 = self._row()["version"]
        claim_a = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/claim",
            headers=self.ha,
            json={"expected_version": v0},
        )
        self.assertEqual(claim_a.status_code, 200, claim_a.text)
        v1 = claim_a.json()["conversation_version"]
        # Claim conflict by other staff and admin alike.
        for headers in (self.hb, self.hadmin):
            conflict = self.client.post(
                f"/api/chat/agent/conversations/{self.cid}/claim",
                headers=headers,
                json={"expected_version": v1},
            )
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["code"], "ASSIGNMENT_CONFLICT")
        # Idempotent self-claim.
        again = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/claim",
            headers=self.ha,
            json={"expected_version": v1},
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["conversation_version"], v1)
        # Non-assignee staff cannot transfer/release/close.
        for action, payload in (
            ("transfer", {"to_agent_id": self.agent_b, "expected_version": v1}),
            ("release", {"expected_version": v1}),
            ("status", {"status": "closed", "expected_version": v1}),
        ):
            denied = self.client.post(
                f"/api/chat/agent/conversations/{self.cid}/{action}",
                headers=self.hb,
                json=payload,
            )
            self.assertEqual(denied.status_code, 403, action)
        # Transfer real-time target lookup (mocked internal HTTP).
        target = {
            "id": self.agent_b,
            "username": "bob",
            "name": "Bob",
            "role": "staff",
            "active": True,
            "revision": 0,
        }
        self.service.workbench.get_user = AsyncMock(return_value=target)
        transferred = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/transfer",
            headers=self.ha,
            json={
                "to_agent_id": self.agent_b,
                "expected_version": v1,
                "reason": "shift handoff",
            },
        )
        self.assertEqual(transferred.status_code, 200, transferred.text)
        tbody = transferred.json()
        self.assertEqual(tbody["previous_agent_id"], self.agent_a)
        self.assertEqual(tbody["assignment"]["agent_id"], self.agent_b)
        self.assertEqual(tbody["assignment"]["assignment_type"], "transfer")
        v2 = tbody["conversation_version"]
        row = self._row()
        self.assertEqual(row["assigned_agent_id"], self.agent_b)
        conn = connect_db(self.db_path, wal=False)
        try:
            statuses = {
                r["agent_id"]: r["status"]
                for r in conn.execute(
                    "SELECT agent_id,status FROM chat_assignments WHERE conversation_id=?",
                    (self.cid,),
                )
            }
            self.assertEqual(statuses[self.agent_a], "superseded")
            self.assertEqual(statuses[self.agent_b], "active")
        finally:
            conn.close()
        # Admin can transfer to themselves.
        self.service.workbench.get_user = AsyncMock(
            return_value={
                "id": "c" * 32,
                "username": "root",
                "name": "Root",
                "role": "admin",
                "active": True,
                "revision": 0,
            }
        )
        admin_transfer = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/transfer",
            headers=self.hadmin,
            json={"to_agent_id": "c" * 32, "expected_version": v2},
        )
        self.assertEqual(admin_transfer.status_code, 200, admin_transfer.text)
        v3 = admin_transfer.json()["conversation_version"]
        # Invalid target (inactive) returns 422.
        self.service.workbench.get_user = AsyncMock(
            return_value={**target, "active": False}
        )
        invalid = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/transfer",
            headers=self.hadmin,
            json={"to_agent_id": self.agent_b, "expected_version": v3},
        )
        self.assertEqual(invalid.status_code, 422)
        # Release by admin clears assignment (public state version unchanged).
        released = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/release",
            headers=self.hadmin,
            json={"expected_version": v3},
        )
        self.assertEqual(released.status_code, 200, released.text)
        self.assertEqual(released.json()["status"], "open")
        row = self._row()
        self.assertIsNone(row["assigned_agent_id"])
        self.assertEqual(row["public_state_version"], 1)

    def test_conflict_priority_exact_codes_and_idempotency(self):
        self._visitor_send("v1", "hello")
        v0 = self._row()["version"]
        claim = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/claim",
            headers=self.ha,
            json={"expected_version": v0},
        )
        self.assertEqual(claim.status_code, 200)
        v1 = claim.json()["conversation_version"]
        # Assignment conflict takes priority over version conflict for public messages.
        r = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.hb,
            json={
                "client_msg_id": "b1",
                "body": "stale",
                "visibility": "public",
                "expected_version": 0,
            },
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "ASSIGNMENT_CONFLICT")
        # Internal note skips assignment check and reports version conflict.
        r = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.hb,
            json={
                "client_msg_id": "b2",
                "body": "stale internal",
                "visibility": "internal",
                "expected_version": 0,
            },
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "CONVERSATION_VERSION_CONFLICT")
        # Admin replying to other's claimed conversation also conflicts.
        r = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.hadmin,
            json={
                "client_msg_id": "adm1",
                "body": "admin reply",
                "visibility": "public",
                "expected_version": v1,
            },
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["code"], "ASSIGNMENT_CONFLICT")
        # Successful agent message then idempotent duplicate.
        first = self._agent_send(self.ha, "a1", "answer", "public", v1)
        v2 = first["conversation_version"]
        # Idempotency before version conflict and closed.
        dup_wrong_version = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ha,
            json={
                "client_msg_id": "a1",
                "body": "answer",
                "visibility": "public",
                "expected_version": 999,
            },
        )
        self.assertEqual(dup_wrong_version.status_code, 200)
        self.assertTrue(dup_wrong_version.json()["duplicate"])
        self.assertEqual(dup_wrong_version.json()["message"]["id"], first["message"]["id"])
        self.assertEqual(dup_wrong_version.json()["conversation_version"], v2)
        # Same client_msg_id with different body/visibility -> CLIENT_MSG_ID_CONFLICT.
        for payload in (
            {"client_msg_id": "a1", "body": "different", "visibility": "public", "expected_version": v2},
            {"client_msg_id": "a1", "body": "answer", "visibility": "internal", "expected_version": v2},
        ):
            r = self.client.post(
                f"/api/chat/agent/conversations/{self.cid}/messages",
                headers=self.ha,
                json=payload,
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["code"], "CLIENT_MSG_ID_CONFLICT")
        # Close conversation; closed check beats assignment and version.
        close = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/status",
            headers=self.ha,
            json={"status": "closed", "expected_version": v2},
        )
        self.assertEqual(close.status_code, 200, close.text)
        v3 = close.json()["conversation_version"]
        self.assertEqual(close.json()["public_state_version"], 2)
        for payload in (
            {"client_msg_id": "closed-1", "body": "x", "visibility": "public", "expected_version": 0},
            {"client_msg_id": "closed-2", "body": "x", "visibility": "internal", "expected_version": 0},
        ):
            r = self.client.post(
                f"/api/chat/agent/conversations/{self.cid}/messages",
                headers=self.hb,
                json=payload,
            )
            self.assertEqual(r.status_code, 409)
            self.assertEqual(r.json()["code"], "CONVERSATION_CLOSED")
        # Duplicate succeeds even after close.
        dup_closed = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.ha,
            json={
                "client_msg_id": "a1",
                "body": "answer",
                "visibility": "public",
                "expected_version": v2,
            },
        )
        self.assertEqual(dup_closed.status_code, 200)
        self.assertTrue(dup_closed.json()["duplicate"])
        # Reopen on already-open conversation -> CONVERSATION_NOT_CLOSED.
        new_conv = create_conversation(
            self.client, self.session["csrf_token"], request_id="r2"
        )
        new_cid = new_conv["conversation"]["id"]
        self._visitor_send("v3", "in new", cid=new_cid)
        # Attempt to reopen old closed conversation while new open exists.
        reopen = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/reopen",
            headers=self.ha,
            json={"expected_version": v3},
        )
        self.assertEqual(reopen.status_code, 409)
        self.assertEqual(reopen.json()["code"], "ACTIVE_CONVERSATION_EXISTS")
        # Close the new one then reopen old succeeds.
        new_v = self._row(new_cid)["version"]
        self.client.post(
            f"/api/chat/agent/conversations/{new_cid}/status",
            headers=self.hadmin,
            json={"status": "closed", "expected_version": new_v},
        )
        reopened = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/reopen",
            headers=self.ha,
            json={"expected_version": v3},
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["status"], "open")
        self.assertEqual(reopened.json()["public_state_version"], 3)
        # Reopen on open conversation -> CONVERSATION_NOT_CLOSED.
        rv = reopened.json()["conversation_version"]
        again = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/reopen",
            headers=self.ha,
            json={"expected_version": rv},
        )
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["code"], "CONVERSATION_NOT_CLOSED")

    def test_multi_agent_unread_dynamic_sql_and_closed_exclusion(self):
        self._visitor_send("v1", "one")
        self._visitor_send("v2", "two")
        self._visitor_send("v3", "three")
        # Both agents see 3 unread initially; counts unread is personal.
        for headers, uid in ((self.ha, self.agent_a), (self.hb, self.agent_b)):
            boot = self.client.get("/api/chat/agent/bootstrap?view=all", headers=headers).json()
            self.assertEqual(boot["items"][0]["unread_count"], 3)
            self.assertEqual(boot["counts"]["unread"], 3)
        # A reads up to seq 2, then late read seq 1 must not move backwards.
        read = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/read",
            headers=self.ha,
            json={"last_read_seq": 2},
        )
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["last_read_seq"], 2)
        self.assertEqual(read.json()["unread_count"], 1)
        late = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/read",
            headers=self.ha,
            json={"last_read_seq": 1},
        )
        self.assertEqual(late.status_code, 200)
        self.assertEqual(late.json()["last_read_seq"], 2)
        self.assertEqual(late.json()["unread_count"], 1)
        # B's unread is unaffected by A's read state.
        boot_b = self.client.get("/api/chat/agent/bootstrap?view=all", headers=self.hb).json()
        self.assertEqual(boot_b["items"][0]["unread_count"], 3)
        # Missing read state defaults to 0 (all visitor public messages unread).
        # Invalid read > last_message_seq rejected.
        bad = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/read",
            headers=self.ha,
            json={"last_read_seq": 99},
        )
        self.assertEqual(bad.status_code, 400)
        # Finish read for A.
        done = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/read",
            headers=self.ha,
            json={"last_read_seq": 3},
        )
        self.assertEqual(done.json()["unread_count"], 0)
        # Close conversation; closed excluded from unread badge and view=all.
        v = self._row()["version"]
        closed = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/status",
            headers=self.hadmin,
            json={"status": "closed", "expected_version": v},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        boot_all = self.client.get("/api/chat/agent/bootstrap?view=all", headers=self.hb).json()
        self.assertEqual(boot_all["items"], [])
        self.assertEqual(boot_all["counts"]["unread"], 0)
        closed_view = self.client.get("/api/chat/agent/bootstrap?view=closed", headers=self.hb).json()
        self.assertEqual(len(closed_view["items"]), 1)
        self.assertEqual(closed_view["items"][0]["unread_count"], 0)
        self.assertEqual(closed_view["counts"]["closed"], 1)

    def test_waiting_since_not_reset_and_agent_origin_required(self):
        self._visitor_send("v1", "first")
        waiting = self._row()["waiting_since"]
        self._visitor_send("v2", "second")
        self.assertEqual(self._row()["waiting_since"], waiting)
        # Agent writes require exact Origin.
        no_origin = {k: v for k, v in self.ha.items() if k != "Origin"}
        r = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=no_origin,
            json={
                "client_msg_id": "a1",
                "body": "hello",
                "visibility": "public",
                "expected_version": 2,
            },
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "ORIGIN_REQUIRED")
        bad_origin = {**self.ha, "Origin": "https://evil.example"}
        r = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=bad_origin,
            json={
                "client_msg_id": "a1",
                "body": "hello",
                "visibility": "public",
                "expected_version": 2,
            },
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "ORIGIN_FORBIDDEN")


if __name__ == "__main__":
    unittest.main()
