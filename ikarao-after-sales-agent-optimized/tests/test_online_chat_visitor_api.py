"""Visitor API: cookie/origin/CORS/CSRF, recovery, idempotency, limits, states."""
from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from app.chat_api import create_app
from app.chat_config import ChatConfig, ChatConfigError
from app.chat_db import connect_db
from app.chat_guardrails import token_hash
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    base_env,
    chat_client,
    control_state_payload,
    create_conversation,
    create_visitor,
    dev_cookie_name,
    visitor_headers,
)


class TestOnlineChatVisitorApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = base_env(Path(self.tmp.name) / "online_chat.db")
        self.cm = chat_client(self.env)
        self.app, self.client, self.service = self.cm.__enter__()

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_production_cookie_secure_and_host_prefix_and_dev_cookie(self):
        # Invalid production settings rejected at startup/config load.
        with self.assertRaises(ChatConfigError):
            ChatConfig.from_env(
                {
                    **self.env,
                    "CHAT_COOKIE_NAME": "ikarao_chat_session",
                    "CHAT_COOKIE_SECURE": "true",
                    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "false",
                    "CHAT_REQUIRE_HTTPS": "true",
                }
            )
        with self.assertRaises(ChatConfigError):
            ChatConfig.from_env(
                {
                    **self.env,
                    "CHAT_COOKIE_NAME": "__Host-ikarao_chat_session",
                    "CHAT_COOKIE_SECURE": "false",
                    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "false",
                    "CHAT_REQUIRE_HTTPS": "true",
                }
            )
        with tempfile.TemporaryDirectory() as d:
            prod_env = base_env(
                Path(d) / "online_chat.db",
                CHAT_COOKIE_NAME="__Host-ikarao_chat_session",
                CHAT_COOKIE_SECURE="true",
                ONLINE_CHAT_ALLOW_INSECURE_LOCAL="false",
                CHAT_REQUIRE_HTTPS="true",
                CHAT_ALLOWED_ORIGINS="https://testserver,https://ikarao.com",
            )
            app = create_app(env=prod_env)
            with TestClient(app, base_url="https://testserver") as client:
                svc = app.state.chat_service
                svc.gate_cache.on_gate_response(True, time.monotonic())
                response = client.post(
                    "/api/chat/visitor/session",
                    headers={"Origin": "https://testserver"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                set_cookie = response.headers.get("set-cookie", "")
                self.assertIn("__Host-ikarao_chat_session=", set_cookie)
                self.assertIn("Secure", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("samesite=lax", set_cookie.lower())
                self.assertIn("Path=/", set_cookie)
                self.assertNotIn("Domain=", set_cookie)
                # Production requires HTTPS proxy scheme.
                missing_https = client.post(
                    "/api/chat/visitor/session",
                    headers={"Origin": "https://testserver"},
                )
                # cookie exists from previous call with CSRF needed; clear to hit create path
                client.cookies.clear()
                missing_https = client.post(
                    "/api/chat/visitor/session",
                    headers={"Origin": "https://testserver", "X-Forwarded-Proto": "http"},
                )
                self.assertEqual(missing_https.status_code, 403)
        # Local insecure mode uses the explicit dev cookie name and no Secure.
        data = create_visitor(self.client)
        self.assertTrue(data["csrf_token"])
        cookie_header = None
        for h in self.client.cookies.jar:
            if h.name == dev_cookie_name():
                cookie_header = h
        self.assertIsNotNone(cookie_header)
        self.assertFalse(bool(cookie_header.secure))

    def test_cors_origin_options_and_csrf_matrix(self):
        status_no_origin = self.client.get("/api/chat/visitor/status")
        self.assertEqual(status_no_origin.status_code, 200)
        self.assertNotIn("access-control-allow-origin", status_no_origin.headers)
        status_allowed = self.client.get(
            "/api/chat/visitor/status", headers={"Origin": "https://ikarao.com"}
        )
        self.assertEqual(status_allowed.status_code, 200)
        self.assertEqual(status_allowed.headers["access-control-allow-origin"], "https://ikarao.com")
        self.assertEqual(status_allowed.headers["access-control-allow-credentials"], "true")
        self.assertIn("Origin", status_allowed.headers.get("vary", ""))
        bad_origin = self.client.get(
            "/api/chat/visitor/status", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(bad_origin.status_code, 403)
        self.assertNotIn("access-control-allow-origin", bad_origin.headers)
        options = self.client.options(
            "/api/chat/visitor/session",
            headers={
                "Origin": "https://ikarao.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, X-CSRF-Token",
            },
        )
        self.assertEqual(options.status_code, 204)
        for key, value in {
            "access-control-allow-origin": "https://ikarao.com",
            "access-control-allow-credentials": "true",
            "access-control-allow-methods": "GET, POST, OPTIONS",
            "access-control-allow-headers": "Content-Type, X-CSRF-Token",
            "access-control-max-age": "600",
        }.items():
            self.assertEqual(options.headers.get(key), value)
        options_bad = self.client.options(
            "/api/chat/visitor/session",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(options_bad.status_code, 403)
        self.assertNotIn("access-control-allow-origin", options_bad.headers)
        missing_origin = self.client.post("/api/chat/visitor/session")
        self.assertEqual(missing_origin.status_code, 403)
        self.assertEqual(missing_origin.json()["code"], "ORIGIN_REQUIRED")
        evil_post = self.client.post(
            "/api/chat/visitor/session", headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(evil_post.status_code, 403)
        # Error responses carry CORS for allowed origins.
        self.assertEqual(evil_post.headers.get("access-control-allow-origin"), None)
        unauth = self.client.get(
            "/api/chat/visitor/session", headers={"Origin": ORIGIN}
        )
        self.assertEqual(unauth.status_code, 401)
        self.assertEqual(unauth.headers["access-control-allow-origin"], ORIGIN)
        self.assertEqual(unauth.headers["access-control-allow-credentials"], "true")
        # CSRF required for established session POST /session and conversation writes.
        session = create_visitor(self.client)
        no_csrf = self.client.post(
            "/api/chat/visitor/session", headers={"Origin": ORIGIN}
        )
        self.assertEqual(no_csrf.status_code, 403)
        self.assertEqual(no_csrf.json()["code"], "CSRF_INVALID")
        with connect_db(Path(self.tmp.name) / "online_chat.db", wal=False) as conn:
            count = conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0]
        self.assertEqual(count, 1)
        wrong_csrf = self.client.post(
            "/api/chat/visitor/conversations",
            headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"},
            json={"client_request_id": "r1"},
        )
        self.assertEqual(wrong_csrf.status_code, 403)
        self.assertEqual(wrong_csrf.json()["code"], "CSRF_INVALID")
        ok = create_conversation(self.client, session["csrf_token"], request_id="r1")
        self.assertTrue(ok["created"])
        replay = create_conversation(self.client, session["csrf_token"], request_id="r1")
        self.assertFalse(replay["created"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["conversation"]["id"], ok["conversation"]["id"])

    def test_get_first_recovery_and_old_closed_conversation(self):
        fresh = TestClient(self.app)
        r = fresh.get("/api/chat/visitor/session")
        self.assertEqual(r.status_code, 401)
        session = create_visitor(self.client)
        got = self.client.get("/api/chat/visitor/session")
        self.assertEqual(got.status_code, 200)
        body = got.json()
        self.assertEqual(body["csrf_token"], session["csrf_token"])
        self.assertEqual(body["state"], "online")
        self.assertIsNone(body["active_conversation_id"])
        self.assertEqual(body["db_epoch"], session["db_epoch"])
        conv = create_conversation(self.client, session["csrf_token"], request_id="r1")
        self.client.post(
            f"/api/chat/visitor/conversations/{conv['conversation']['id']}/messages",
            headers=visitor_headers(session["csrf_token"]),
            json={"client_msg_id": "m1", "body": "hello"},
        )
        self.client.post(
            f"/api/chat/visitor/conversations/{conv['conversation']['id']}/close",
            headers=visitor_headers(session["csrf_token"]),
        )
        # Replay create returns original closed conversation.
        replay = create_conversation(self.client, session["csrf_token"], request_id="r1")
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["conversation"]["id"], conv["conversation"]["id"])
        self.assertEqual(replay["conversation"]["status"], "closed")
        # New request creates a new active conversation.
        new_conv = create_conversation(self.client, session["csrf_token"], request_id="r2")
        self.assertTrue(new_conv["created"])
        self.assertNotEqual(new_conv["conversation"]["id"], conv["conversation"]["id"])
        active = self.client.get("/api/chat/visitor/session").json()["active_conversation_id"]
        self.assertEqual(active, new_conv["conversation"]["id"])

    def test_session_isolation_returns_404(self):
        session_a = create_visitor(self.client)
        conv_a = create_conversation(self.client, session_a["csrf_token"], request_id="ra")
        cid = conv_a["conversation"]["id"]
        cookie_a = self.client.cookies.get(dev_cookie_name())
        self.client.cookies.clear()
        session_b = create_visitor(self.client)
        self.assertEqual(
            self.client.get(f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                f"/api/chat/visitor/conversations/{cid}/messages?after_seq=0&db_epoch={conv_a['db_epoch']}",
                headers={"Origin": ORIGIN},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/chat/visitor/conversations/{cid}/messages",
                headers=visitor_headers(session_b["csrf_token"]),
                json={"client_msg_id": "mB", "body": "hello"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/chat/visitor/conversations/{cid}/close",
                headers=visitor_headers(session_b["csrf_token"]),
            ).status_code,
            404,
        )
        # Original visitor still has access to their own conversation.
        self.client.cookies.set(dev_cookie_name(), cookie_a)
        self.assertEqual(
            self.client.get(f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}).status_code,
            200,
        )

    def test_client_msg_id_idempotency_and_conflict(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        headers = visitor_headers(session["csrf_token"])
        first = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "msg-1", "body": "hello"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        m1 = first.json()["message"]
        self.assertFalse(first.json()["duplicate"])
        self.assertNotIn("seq", m1)
        dup = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "msg-1", "body": "hello"},
        )
        self.assertEqual(dup.status_code, 200)
        self.assertTrue(dup.json()["duplicate"])
        self.assertEqual(dup.json()["message"]["id"], m1["id"])
        self.assertEqual(dup.json()["message"]["public_seq"], 1)
        conflict = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "msg-1", "body": "different body"},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["code"], "CLIENT_MSG_ID_CONFLICT")
        snap = self.client.get(
            f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(snap.json()["conversation"]["last_public_seq"], 1)
        self.assertEqual(len(snap.json()["messages"]), 1)
        # Duplicate still succeeds after close.
        self.client.post(
            f"/api/chat/visitor/conversations/{cid}/close", headers=headers
        )
        dup_closed = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "msg-1", "body": "hello"},
        )
        self.assertEqual(dup_closed.status_code, 200)
        self.assertTrue(dup_closed.json()["duplicate"])
        blocked = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "msg-2", "body": "new"},
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["code"], "CONVERSATION_CLOSED")

    def test_rate_limit_429_with_retry_after(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        headers = visitor_headers(session["csrf_token"])
        for i in range(10):
            r = self.client.post(
                f"/api/chat/visitor/conversations/{cid}/messages",
                headers=headers,
                json={"client_msg_id": f"m{i}", "body": "hello"},
            )
            self.assertEqual(r.status_code, 200, r.text)
        limited = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=headers,
            json={"client_msg_id": "m10", "body": "hello"},
        )
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["code"], "RATE_LIMITED")
        self.assertIn("Retry-After", limited.headers)
        # Rate limiter also enforces 60/h and per-IP buckets directly.
        self.service.limiter.reset()
        for _ in range(30):
            self.assertTrue(self.service.limiter.allow("ip-key", 30, 60)[0])
        self.assertFalse(self.service.limiter.allow("ip-key", 30, 60)[0])
        for _ in range(60):
            self.assertTrue(self.service.limiter.allow("hour-key", 60, 3600)[0])
        self.assertFalse(self.service.limiter.allow("hour-key", 60, 3600)[0])

    def test_identity_verification_501_and_attachments_410(self):
        session = create_visitor(self.client)
        headers = visitor_headers(session["csrf_token"])
        for path in (
            "/api/chat/visitor/identity/email/verify",
            "/api/chat/visitor/identity/shopify/verify",
        ):
            r = self.client.post(
                path, headers=headers, json={"verification_token": "synthetic"}
            )
            self.assertEqual(r.status_code, 501)
            self.assertEqual(r.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED")
        attach = self.client.post(
            "/api/chat/visitor/attachments", headers={"Origin": ORIGIN}, json={}
        )
        self.assertEqual(attach.status_code, 410)
        self.assertEqual(attach.json()["code"], "ATTACHMENTS_DISABLED")
        status = self.client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["deploy_enabled"])
        self.assertTrue(status.json()["deployment_enabled"])

    def test_four_state_behavior_and_control_plane(self):
        internal = {"X-Chat-Service-Secret": "service-secret"}
        # offline_message allows session/send and reports state.
        r = self.client.put(
            "/internal/chat/state",
            headers=internal,
            json=control_state_payload("offline_message", "offline"),
        )
        self.assertEqual(r.status_code, 200)
        status = self.client.get("/api/chat/visitor/status")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["state"], "offline_message")
        self.assertTrue(status.json()["enabled"])
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        sent = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=visitor_headers(session["csrf_token"]),
            json={"client_msg_id": "m1", "body": "offline message"},
        )
        self.assertEqual(sent.status_code, 200)
        # degraded rejects business APIs with 503 CHAT_DEGRADED.
        self.client.put(
            "/internal/chat/state",
            headers=internal,
            json=control_state_payload("degraded", "dep"),
        )
        status = self.client.get("/api/chat/visitor/status")
        self.assertEqual(status.json()["state"], "degraded")
        self.assertFalse(status.json()["enabled"])
        self.assertEqual(self.client.get("/api/chat/visitor/session").status_code, 503)
        # disabled rejects with 410 FEATURE_DISABLED.
        self.client.put(
            "/internal/chat/state",
            headers=internal,
            json=control_state_payload("disabled", "maint"),
        )
        self.assertEqual(self.client.get("/api/chat/visitor/session").status_code, 410)
        self.assertEqual(self.client.get("/api/chat/visitor/session").json()["code"], "FEATURE_DISABLED")
        # Recover via control plane.
        self.client.put(
            "/internal/chat/state",
            headers=internal,
            json=control_state_payload("online", "ok"),
        )
        self.assertEqual(self.client.get("/api/chat/visitor/session").status_code, 200)

    def test_unified_close_releases_assignment_and_keeps_closed_readonly(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        vh = visitor_headers(session["csrf_token"])
        self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=vh,
            json={"client_msg_id": "m1", "body": "need help"},
        )
        ah = agent_headers()
        claim = self.client.post(
            f"/api/chat/agent/conversations/{cid}/claim",
            headers=ah,
            json={"expected_version": 1},
        )
        self.assertEqual(claim.status_code, 200, claim.text)
        closed = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/close", headers=vh
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        close_body = closed.json()
        self.assertEqual(close_body["status"], "closed")
        self.assertEqual(close_body["public_state_version"], 2)
        with connect_db(Path(self.tmp.name) / "online_chat.db", wal=False) as conn:
            row = conn.execute(
                "SELECT status,assigned_agent_id,assigned_agent_username,waiting_since,closed_by FROM chat_conversations WHERE id=?",
                (cid,),
            ).fetchone()
            self.assertEqual(row["status"], "closed")
            self.assertIsNone(row["assigned_agent_id"])
            self.assertIsNone(row["assigned_agent_username"])
            self.assertIsNone(row["waiting_since"])
            self.assertTrue(str(row["closed_by"]).startswith("v_"))
            active = conn.execute(
                "SELECT COUNT(*) FROM chat_assignments WHERE conversation_id=? AND status='active'",
                (cid,),
            ).fetchone()[0]
            self.assertEqual(active, 0)
        # Close is idempotent without bumping public_state_version.
        again = self.client.post(
            f"/api/chat/visitor/conversations/{cid}/close", headers=vh
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["public_state_version"], 2)
        # Closed is strictly read-only for visitor and agent.
        self.assertEqual(
            self.client.post(
                f"/api/chat/visitor/conversations/{cid}/messages",
                headers=vh,
                json={"client_msg_id": "m2", "body": "later"},
            ).status_code,
            409,
        )
        cur = self.client.get(
            f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}
        ).json()["conversation"]
        self.assertEqual(
            self.client.post(
                f"/api/chat/agent/conversations/{cid}/messages",
                headers=ah,
                json={
                    "client_msg_id": "a1",
                    "body": "agent reply",
                    "visibility": "public",
                    "expected_version": cur["version"] if "version" in cur else 2,
                },
            ).status_code,
            409,
        )
        # Snapshot remains available read-only.
        snap = self.client.get(
            f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(snap.status_code, 200)
        self.assertEqual(len(snap.json()["messages"]), 1)

    def test_expired_or_missing_session_401_invalid(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        with connect_db(Path(self.tmp.name) / "online_chat.db", wal=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE chat_sessions SET revoked_at=?", (int(time.time()),))
            conn.commit()
        r = self.client.get("/api/chat/visitor/session")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["code"], "SESSION_INVALID")
        r2 = self.client.get(
            f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(r2.status_code, 401)
        self.assertEqual(r2.json()["code"], "SESSION_INVALID")


if __name__ == "__main__":
    unittest.main()
