"""Agent/auth boundary tests: forward_auth, recheck, revocation registry, queued writes."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.chat_auth import (
    REVOCATION_GC_AGE_SEC,
    RevocationRegistry,
    conversation_session_allowed,
)
from app.chat_config import ChatConfig
from app.chat_guardrails import ChatError
from app.chat_service import ChatService
from app.workbench_users import UserStore, digest
import app.workbench_forward_auth as forward_auth
from tests.online_chat_test_support import (
    ORIGIN,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    visitor_headers,
)


class TestForwardAuthAndRecheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.review_db = self.dir / "review-history.db"
        self.store = UserStore(str(self.dir / "workbench-users.db"))
        self.store.setup(
            self.store.grant_setup(), "test.admin", "Admin Display", "synthetic-pass-123"
        )
        self.admin = self.store.users()[0]
        self.store.add(
            self.admin, "test.staff", "Staff Display", "synthetic-pass-123", "staff"
        )
        self.staff = next(u for u in self.store.users() if u["role"] == "staff")
        (self.admin_token, _u), _ = self.store.login(
            "test.admin", "synthetic-pass-123", "t"
        )
        (self.staff_token, _u), _ = self.store.login(
            "test.staff", "synthetic-pass-123", "t"
        )
        self.staff_hash = digest(self.staff_token)
        self.admin_hash = digest(self.admin_token)
        # Operator role user to test account-forbidden semantics.
        self.operator = {
            "id": "f" * 32,
            "username": "legacy.operator",
            "name": "Operator",
            "role": "operator",
            "active": 1,
        }
        self.operator_token = "operator-raw-token"
        with self.store.connection() as db:
            db.execute(
                "INSERT INTO users(id,username,name,password,role,active,created_at,revision,name_login) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    self.operator["id"],
                    self.operator["username"],
                    self.operator["name"],
                    "scrypt$" + "00" * 16 + "$" + "00" * 64,
                    "operator",
                    1,
                    time.time(),
                    0,
                    0,
                ),
            )
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                (digest(self.operator_token), self.operator["id"], time.time() + 3600),
            )
        self.env = {
            "REVIEW_DB_PATH": str(self.review_db),
            "WORKBENCH_FORWARD_AUTH_SECRET": "fwd-secret",
            "WORKBENCH_TRUSTED_PROXY_IPS": "testclient,127.0.0.1",
            "WORKBENCH_TRUSTED_INTERNAL_IPS": "testclient,127.0.0.1",
            "CHAT_SERVICE_SECRET": "svc-secret",
            "AGENT_ONLINE_CHAT_ENABLED": "true",
        }
        self.patch = patch.dict(__import__("os").environ, self.env, clear=False)
        self.patch.start()
        self.app = FastAPI()
        self.app.include_router(forward_auth.router)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_forward_auth_headers_and_error_codes(self):
        headers = {
            "X-Internal-Proxy-Secret": "fwd-secret",
            "Cookie": f"ikarao_workbench={self.staff_token}",
        }
        ok = self.client.get("/internal/auth/workbench-forward", headers=headers)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.headers["Cache-Control"], "no-store")
        self.assertEqual(ok.headers["X-Workbench-User-Id"], self.staff["id"])
        self.assertEqual(ok.headers["X-Workbench-Role"], "staff")
        self.assertEqual(unquote(ok.headers["X-Workbench-Username"]), "test.staff")
        self.assertEqual(unquote(ok.headers["X-Workbench-Display-Name"]), "Staff Display")
        self.assertEqual(ok.headers["X-Workbench-Session-Id"], self.staff_hash)
        self.assertAlmostEqual(
            float(ok.headers["X-Workbench-Session-Expires"])
            - float(ok.headers["X-Workbench-Session-Issued-At"]),
            43200.0,
            places=4,
        )
        # HEAD produces same headers.
        head = self.client.head("/internal/auth/workbench-forward", headers=headers)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.headers["X-Workbench-User-Id"], self.staff["id"])
        # Secret and peer failures.
        wrong = self.client.get(
            "/internal/auth/workbench-forward",
            headers={**headers, "X-Internal-Proxy-Secret": "wrong"},
        )
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(wrong.json()["code"], "PROXY_FORBIDDEN")
        with patch.dict(
            __import__("os").environ,
            {"WORKBENCH_TRUSTED_PROXY_IPS": "172.30.10.2"},
            clear=False,
        ):
            untrusted = self.client.get(
                "/internal/auth/workbench-forward", headers=headers
            )
            self.assertEqual(untrusted.status_code, 403)
            self.assertEqual(untrusted.json()["code"], "PROXY_FORBIDDEN")
        with patch.dict(
            __import__("os").environ,
            {"WORKBENCH_FORWARD_AUTH_SECRET": ""},
            clear=False,
        ):
            unconfigured = self.client.get(
                "/internal/auth/workbench-forward", headers=headers
            )
            self.assertEqual(unconfigured.status_code, 503)
            self.assertEqual(unconfigured.json()["code"], "FORWARD_AUTH_NOT_CONFIGURED")
        # Session errors.
        no_cookie = self.client.get(
            "/internal/auth/workbench-forward",
            headers={"X-Internal-Proxy-Secret": "fwd-secret"},
        )
        self.assertEqual(no_cookie.status_code, 401)
        self.assertEqual(no_cookie.json()["code"], "SESSION_REQUIRED")
        invalid = self.client.get(
            "/internal/auth/workbench-forward",
            headers={
                "X-Internal-Proxy-Secret": "fwd-secret",
                "Cookie": "ikarao_workbench=not-a-real-token",
            },
        )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(invalid.json()["code"], "SESSION_INVALID")
        # Actor header requirements for writes and mismatch on GET.
        write_missing = self.client.get(
            "/internal/auth/workbench-forward",
            headers={**headers, "X-Original-Method": "POST"},
        )
        self.assertEqual(write_missing.status_code, 403)
        self.assertEqual(write_missing.json()["code"], "ACTOR_REQUIRED")
        write_wrong = self.client.get(
            "/internal/auth/workbench-forward",
            headers={
                **headers,
                "X-Original-Method": "POST",
                "X-Workbench-Actor": "0" * 32,
            },
        )
        self.assertEqual(write_wrong.status_code, 403)
        self.assertEqual(write_wrong.json()["code"], "ACTOR_MISMATCH")
        get_wrong = self.client.get(
            "/internal/auth/workbench-forward",
            headers={**headers, "X-Workbench-Actor": "0" * 32},
        )
        self.assertEqual(get_wrong.status_code, 403)
        self.assertEqual(get_wrong.json()["code"], "ACTOR_MISMATCH")
        write_ok = self.client.get(
            "/internal/auth/workbench-forward",
            headers={
                **headers,
                "X-Original-Method": "DELETE",
                "X-Workbench-Actor": self.staff["id"],
            },
        )
        self.assertEqual(write_ok.status_code, 200)
        # Operator rejected.
        op = self.client.get(
            "/internal/auth/workbench-forward",
            headers={
                "X-Internal-Proxy-Secret": "fwd-secret",
                "Cookie": f"ikarao_workbench={self.operator_token}",
            },
        )
        self.assertEqual(op.status_code, 403)
        self.assertEqual(op.json()["code"], "ACCOUNT_FORBIDDEN")

    def test_recheck_user_and_gate_endpoints(self):
        internal = {"X-Chat-Service-Secret": "svc-secret"}
        ok = self.client.post(
            "/internal/auth/workbench-recheck",
            headers=internal,
            json={"user_id": self.staff["id"], "session_id": self.staff_hash},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertTrue(body["valid"])
        self.assertEqual(body["user_id"], self.staff["id"])
        self.assertEqual(body["role"], "staff")
        # L02: assert the exact expiry from the real sessions row. Use a
        # distinctive controlled DB value so a hardcoded/incorrect expiry fails.
        with self.store.connection() as db:
            row = db.execute(
                "SELECT expires FROM sessions WHERE token=?",
                (self.staff_hash,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(body["expires_at"], float(row["expires"]))
            self.assertEqual(body["issued_at"], float(row["expires"]) - 43200.0)
            controlled_expires = int(row["expires"]) + 137
            db.execute(
                "UPDATE sessions SET expires=? WHERE token=?",
                (controlled_expires, self.staff_hash),
            )
        checked = self.client.post(
            "/internal/auth/workbench-recheck",
            headers=internal,
            json={"user_id": self.staff["id"], "session_id": self.staff_hash},
        )
        self.assertEqual(checked.status_code, 200, checked.text)
        checked_body = checked.json()
        self.assertEqual(checked_body["expires_at"], float(controlled_expires))
        self.assertEqual(
            checked_body["issued_at"], float(controlled_expires) - 43200.0
        )
        mismatch = self.client.post(
            "/internal/auth/workbench-recheck",
            headers=internal,
            json={"user_id": self.admin["id"], "session_id": self.staff_hash},
        )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(mismatch.json()["code"], "ACTOR_MISMATCH")
        nonexistent = self.client.post(
            "/internal/auth/workbench-recheck",
            headers=internal,
            json={"user_id": self.staff["id"], "session_id": "0" * 64},
        )
        self.assertEqual(nonexistent.status_code, 401)
        operator = self.client.post(
            "/internal/auth/workbench-recheck",
            headers=internal,
            json={"user_id": self.operator["id"], "session_id": digest(self.operator_token)},
        )
        self.assertEqual(operator.status_code, 403)
        # Missing/wrong secret and untrusted internal IP.
        self.assertEqual(
            self.client.post(
                "/internal/auth/workbench-recheck",
                json={"user_id": self.staff["id"], "session_id": self.staff_hash},
            ).status_code,
            403,
        )
        with patch.dict(
            __import__("os").environ, {"CHAT_SERVICE_SECRET": ""}, clear=False
        ):
            self.assertEqual(
                self.client.post(
                    "/internal/auth/workbench-recheck",
                    headers=internal,
                    json={"user_id": self.staff["id"], "session_id": self.staff_hash},
                ).status_code,
                503,
            )
        with patch.dict(
            __import__("os").environ,
            {"WORKBENCH_TRUSTED_INTERNAL_IPS": "172.30.10.20"},
            clear=False,
        ):
            self.assertEqual(
                self.client.post(
                    "/internal/auth/workbench-recheck",
                    headers=internal,
                    json={"user_id": self.staff["id"], "session_id": self.staff_hash},
                ).status_code,
                403,
            )
        # User lookup hides password/cookie fields.
        user = self.client.get(
            f"/internal/auth/workbench-user/{self.staff['id']}", headers=internal
        )
        self.assertEqual(user.status_code, 200)
        self.assertNotIn("password", user.json())
        self.assertEqual(user.json()["id"], self.staff["id"])
        missing = self.client.get(
            "/internal/auth/workbench-user/" + "0" * 32, headers=internal
        )
        self.assertEqual(missing.status_code, 404)
        op_user = self.client.get(
            f"/internal/auth/workbench-user/{self.operator['id']}", headers=internal
        )
        self.assertEqual(op_user.status_code, 403)
        # chat-gate strictly follows AGENT_ONLINE_CHAT_ENABLED.
        gate = self.client.get("/internal/auth/chat-gate", headers=internal)
        self.assertEqual(gate.json(), {"enabled": True})
        with patch.dict(
            __import__("os").environ,
            {"AGENT_ONLINE_CHAT_ENABLED": "false"},
            clear=False,
        ):
            gate_off = self.client.get("/internal/auth/chat-gate", headers=internal)
            self.assertEqual(gate_off.json(), {"enabled": False})
        with patch.dict(
            __import__("os").environ, {"CHAT_SERVICE_SECRET": ""}, clear=False
        ):
            self.assertEqual(
                self.client.get("/internal/auth/chat-gate", headers=internal).status_code,
                503,
            )

    def test_workbench_users_readonly_methods_do_not_create_schema(self):
        missing_path = self.dir / "missing-users.db"
        store = UserStore(str(missing_path), initialize=False)
        self.assertIsNone(store.session_with_meta("x"))
        self.assertIsNone(store.get_active_user(self.admin["id"]))
        self.assertEqual(store.list_active_colleagues(), [])
        self.assertFalse(missing_path.exists())
        meta = self.store.session_with_meta(self.staff_token)
        self.assertEqual(meta["actor"]["id"], self.staff["id"])
        self.assertEqual(meta["session_id"], self.staff_hash)
        self.assertEqual(meta["issued_at"], meta["expires_at"] - 43200)
        by_hash = self.store.session_by_hash_with_meta(self.staff_hash)
        self.assertEqual(by_hash["actor"]["id"], self.staff["id"])
        self.assertIsNone(self.store.session_by_hash_with_meta("not-hex"))
        self.assertEqual(
            len(self.store.list_active_colleagues()), 2
        )
        self.assertNotIn("password", str(self.store.get_active_user(self.staff["id"])))


class TestRevocationAndConversationAuth(unittest.TestCase):
    def test_monotonic_revocation_watermarks_and_new_sessions(self):
        reg = RevocationRegistry()
        self.assertFalse(reg.is_session_revoked("u1", "s1", 100))
        reg.record_revoked_session("s1", 200)
        reg.record_revoked_session("s1", 100)
        self.assertEqual(reg.revoked_sessions["s1"], 200)
        reg.record_revoked_session("s1", 250)
        self.assertEqual(reg.revoked_sessions["s1"], 250)
        self.assertTrue(reg.is_session_revoked("u1", "s1", 90))
        reg.record_revoked_user_before("u1", 200)
        reg.record_revoked_user_before("u1", 100)
        self.assertEqual(reg.revoked_user_before["u1"], 200)
        self.assertTrue(reg.is_session_revoked("u1", "old-session", 200))
        self.assertFalse(reg.is_session_revoked("u1", "new-session", 201))
        # Recheck success must never clear or lower watermarks.
        reg.on_agent_recheck_success("u1", "new-session", 201, {"valid": True})
        self.assertEqual(reg.revoked_user_before["u1"], 200)
        self.assertEqual(reg.revoked_sessions["s1"], 250)
        self.assertFalse(reg.is_session_revoked("u1", "newer-session", 300))

    def test_revocation_gc_age_boundary_and_active_references(self):
        reg = RevocationRegistry()
        reg.record_revoked_session("s1", 100)
        reg.record_revoked_session("s2", 100)
        reg.record_revoked_session("s3", 100)
        reg.record_revoked_user_before("u1", 100)
        reg.record_revoked_user_before("u2", 100)
        # Equal boundary must not delete.
        reg.gc_revocations(
            100 + REVOCATION_GC_AGE_SEC,
            active_session_ids=set(),
            active_user_ids=set(),
        )
        self.assertEqual(len(reg.revoked_sessions), 3)
        self.assertEqual(len(reg.revoked_user_before), 2)
        reg.gc_revocations(
            100 + REVOCATION_GC_AGE_SEC + 0.001,
            active_session_ids={"s1"},
            active_user_ids={"u1"},
        )
        self.assertIn("s1", reg.revoked_sessions)
        self.assertNotIn("s2", reg.revoked_sessions)
        self.assertNotIn("s3", reg.revoked_sessions)
        self.assertIn("u1", reg.revoked_user_before)
        self.assertNotIn("u2", reg.revoked_user_before)

    def test_conversation_session_allowed_identity_ranks_and_constant_time_hash(self):
        anon = {"visitor_id": "v1", "identity_level": "anonymous", "verified_subject_hash": None}
        conv_anon = {"visitor_id": "v1", "identity_level": "anonymous", "verified_subject_hash": None}
        verified = {
            "visitor_id": "v1",
            "identity_level": "verified_email",
            "verified_subject_hash": "a" * 64,
        }
        conv_verified = {
            "visitor_id": "v1",
            "identity_level": "verified_email",
            "verified_subject_hash": "a" * 64,
        }
        self.assertTrue(conversation_session_allowed(anon, conv_anon))
        self.assertFalse(conversation_session_allowed(anon, conv_verified))
        self.assertTrue(conversation_session_allowed(verified, conv_verified))
        self.assertFalse(
            conversation_session_allowed(
                verified,
                {**conv_verified, "verified_subject_hash": "b" * 64},
            )
        )
        self.assertFalse(
            conversation_session_allowed(
                verified,
                {**conv_verified, "verified_subject_hash": None},
            )
        )
        higher = {**verified, "identity_level": "verified_shopify_customer"}
        self.assertFalse(conversation_session_allowed(verified, higher))
        self.assertTrue(conversation_session_allowed(higher, conv_verified))


class TestQueuedWriteFinalAuth(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_queued_write_cancel_revoked_expired_and_queue_busy(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d:
                env = base_env(
                    Path(d) / "online_chat.db",
                    CHAT_WRITE_QUEUE_MAXSIZE="1",
                    CHAT_WRITE_QUEUE_TIMEOUT_SEC="0.05",
                )
                svc = ChatService(ChatConfig.from_env(env))
                await svc.start()
                svc.gate_cache.on_gate_response(True, time.monotonic())
                try:
                    visitor = await svc.create_visitor_session()
                    conv = await svc.create_conversation(
                        token_hash_value=visitor["token_hash"],
                        client_request_id="r1",
                    )
                    cid = conv["conversation"]["id"]
                    # Block the single writer thread with a dummy write.
                    started = threading.Event()
                    release = threading.Event()

                    def blocker(conn):
                        started.set()
                        release.wait(2)
                        return {"_wake": {"agent": False, "visitor": False}}

                    first = asyncio.create_task(svc.submit_write(blocker))
                    await asyncio.to_thread(started.wait, 1)
                    # Queue capacity 1: next submit times out -> 503 WRITE_QUEUE_BUSY.
                    queued = asyncio.create_task(
                        svc.visitor_send_message(
                            token_hash_value=visitor["token_hash"],
                            visitor_id=visitor["visitor_id"],
                            session_id=visitor["session_id"],
                            session_expires_at=visitor["expires_at"],
                            conversation_id=cid,
                            client_msg_id="queued-1",
                            body="queued message",
                        )
                    )
                    await asyncio.sleep(0.01)
                    busy = asyncio.create_task(
                        svc.visitor_send_message(
                            token_hash_value=visitor["token_hash"],
                            visitor_id=visitor["visitor_id"],
                            session_id=visitor["session_id"],
                            session_expires_at=visitor["expires_at"],
                            conversation_id=cid,
                            client_msg_id="busy-1",
                            body="busy message",
                        )
                    )
                    try:
                        await busy
                        self.fail("expected WRITE_QUEUE_BUSY")
                    except ChatError as exc:
                        self.assertEqual(exc.status_code, 503)
                        self.assertEqual(exc.code, "WRITE_QUEUE_BUSY")
                    # Cancel the queued write before it executes.
                    queued.cancel()
                    try:
                        await queued
                    except asyncio.CancelledError:
                        pass
                    release.set()
                    await first
                    await asyncio.sleep(0.05)
                    conn = svc.db.connect()
                    try:
                        rows = conn.execute(
                            "SELECT client_msg_id FROM chat_messages WHERE conversation_id=?",
                            (cid,),
                        ).fetchall()
                        self.assertEqual([r[0] for r in rows], [])
                    finally:
                        conn.close()
                    # Revoked agent session rejected before SQLite transaction.
                    uid = "a" * 32
                    sid = "b" * 64
                    now = int(time.time())
                    meta = {
                        "actor": {
                            "id": uid,
                            "username": "alice",
                            "name": "Alice",
                            "role": "staff",
                            "active": True,
                            "revision": 0,
                        },
                        "session_id": sid,
                        "issued_at": now - 100,
                        "expires_at": now + 3600,
                    }
                    svc.revocations.record_revoked_session(sid, time.time())
                    try:
                        await svc.agent_claim(
                            meta, conversation_id=cid, expected_version=0
                        )
                        self.fail("revoked session must be rejected")
                    except ChatError as exc:
                        self.assertEqual(exc.code, "SESSION_INVALID")
                    expired_meta = {
                        **meta,
                        "session_id": "c" * 64,
                        "expires_at": now - 1,
                    }
                    try:
                        await svc.agent_claim(
                            expired_meta, conversation_id=cid, expected_version=0
                        )
                        self.fail("expired session must be rejected")
                    except ChatError as exc:
                        self.assertEqual(exc.code, "SESSION_INVALID")
                    # Visitor expired session rejected too.
                    try:
                        await svc.visitor_send_message(
                            token_hash_value=visitor["token_hash"],
                            visitor_id=visitor["visitor_id"],
                            session_id=visitor["session_id"],
                            session_expires_at=now - 1,
                            conversation_id=cid,
                            client_msg_id="expired-visitor",
                            body="no",
                        )
                        self.fail("expired visitor session must be rejected")
                    except ChatError as exc:
                        self.assertEqual(exc.code, "SESSION_INVALID")
                finally:
                    await svc.stop()

        self._run(scenario())

    def test_transfer_rechecks_initiator_and_target_revocation_after_await(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d:
                env = base_env(Path(d) / "online_chat.db")
                svc = ChatService(ChatConfig.from_env(env))
                await svc.start()
                svc.gate_cache.on_gate_response(True, time.monotonic())
                try:
                    visitor = await svc.create_visitor_session()
                    conv = await svc.create_conversation(
                        token_hash_value=visitor["token_hash"],
                        client_request_id="r1",
                    )
                    cid = conv["conversation"]["id"]
                    now = int(time.time())
                    actor_id = "a" * 32
                    session_id = "b" * 64
                    meta = {
                        "actor": {
                            "id": actor_id,
                            "username": "admin",
                            "name": "Admin",
                            "role": "admin",
                            "active": True,
                            "revision": 0,
                        },
                        "session_id": session_id,
                        "issued_at": now - 100,
                        "expires_at": now + 3600,
                    }
                    claim = await svc.agent_claim(
                        meta, conversation_id=cid, expected_version=0
                    )
                    self.assertEqual(claim["conversation_version"], 1)
                    target_id = "d" * 32

                    async def revoke_initiator(user_id):
                        svc.revocations.record_revoked_session(session_id, time.time())
                        return {"id": target_id, "username": "bob", "name": "Bob", "role": "staff", "active": True}

                    with patch.object(svc.workbench, "get_user", revoke_initiator):
                        try:
                            await svc.agent_transfer(
                                meta,
                                conversation_id=cid,
                                to_agent_id=target_id,
                                expected_version=1,
                            )
                            self.fail("revoked initiator must be blocked")
                        except ChatError as exc:
                            self.assertEqual(exc.code, "SESSION_INVALID")
                    # Reset and test target revocation during await.
                    svc.revocations = RevocationRegistry()
                    # Use fresh session id for a new meta not revoked.
                    meta2 = {
                        **meta,
                        "session_id": "e" * 64,
                        "issued_at": now - 50,
                    }

                    async def revoke_target(user_id):
                        svc.revocations.record_revoked_user_before(
                            target_id, time.time()
                        )
                        return {"id": target_id, "username": "bob", "name": "Bob", "role": "staff", "active": True}

                    with patch.object(svc.workbench, "get_user", revoke_target):
                        try:
                            await svc.agent_transfer(
                                meta2,
                                conversation_id=cid,
                                to_agent_id=target_id,
                                expected_version=1,
                            )
                            self.fail("revoked target must be blocked")
                        except ChatError as exc:
                            self.assertEqual(exc.code, "TARGET_REVOKED")
                    conn = svc.db.connect()
                    try:
                        row = conn.execute(
                            "SELECT assigned_agent_id FROM chat_conversations WHERE id=?",
                            (cid,),
                        ).fetchone()
                        self.assertEqual(row["assigned_agent_id"], actor_id)
                    finally:
                        conn.close()
                finally:
                    await svc.stop()

        self._run(scenario())


if __name__ == "__main__":
    unittest.main()
