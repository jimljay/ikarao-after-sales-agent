"""Phase 2B visitor identity verification and frontend behavior tests."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.chat_config import (
    CHAT_ENV_ALLOWED_KEYS,
    ChatConfig,
    ChatConfigError,
    EnvironmentIsolationError,
    validate_isolated_env,
)
from app.chat_db import connect_db
from app.chat_guardrails import ChatError, token_hash
from app.chat_identity import (
    compute_subject_hash,
    normalize_email,
    sign_shopify_assertion,
    verify_shopify_assertion,
)
import app.chat_identity as chat_identity
from app.chat_store import (
    purge_expired_identity_challenges_tx,
    verify_email_identity_tx,
    verify_shopify_identity_tx,
)
from tests.online_chat_test_support import (
    ORIGIN,
    asgi_collect,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    dev_cookie_name,
    parse_sse_text,
    visitor_headers,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IDENTITY_SECRET = "identity-hmac-secret-0123456789abcdef"
SHOPIFY_SECRET = "shopify-assertion-secret-0123456789abcdef"
SHOPIFY_SHOPS = "ikarao.myshopify.com,ikarao.com"
IDENTITY_CHECKS = PROJECT_ROOT / "tests" / "online_chat_identity_vm_checks.js"


def identity_env(db_path, **overrides):
    env = base_env(db_path)
    env.update(
        {
            "CHAT_IDENTITY_VERIFICATION_ENABLED": "true",
            "CHAT_IDENTITY_HMAC_SECRET": IDENTITY_SECRET,
            "CHAT_SHOPIFY_ASSERTION_SECRET": SHOPIFY_SECRET,
            "CHAT_SHOPIFY_ALLOWED_SHOPS": SHOPIFY_SHOPS,
            "CHAT_EMAIL_CHALLENGE_TTL_SEC": "600",
        }
    )
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def response_cookie(response, name: str):
    header = response.headers.get("set-cookie") or ""
    for chunk in header.split(","):
        for part in chunk.split(";"):
            part = part.strip()
            prefix = name + "="
            if part.startswith(prefix):
                return part[len(prefix):]
    return None


class IdentityBaseCase(unittest.TestCase):
    env_overrides: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.cm = chat_client(identity_env(self.db_path, **self.env_overrides))
        self.app, self.client, self.service = self.cm.__enter__()
        self.addCleanup(lambda: self.cm.__exit__(None, None, None))

    def _query(self, sql, params=()):
        conn = connect_db(self.db_path, wal=False)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _execute(self, sql, params=()):
        conn = connect_db(self.db_path, wal=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _cookie(self):
        return self.client.cookies.get(dev_cookie_name())

    def _explicit_request(self, method, path, *, cookie, csrf=None, json_body=None, headers=None):
        self.client.cookies.clear()
        request_headers = {"Origin": ORIGIN}
        if cookie is not None:
            request_headers["Cookie"] = f"{dev_cookie_name()}={cookie}"
        if csrf:
            request_headers["X-CSRF-Token"] = csrf
        if headers:
            request_headers.update(headers)
        return self.client.request(
            method, path, headers=request_headers, json=json_body
        )

    def _create_visitor_conversation(self, request_id="req-1"):
        self.client.cookies.clear()
        session = create_visitor(self.client)
        cookie = self._cookie()
        conv = create_conversation(self.client, session["csrf_token"], request_id=request_id)
        rows = self._query(
            "SELECT s.id AS session_id, s.visitor_id, s.token_hash "
            "FROM chat_sessions s WHERE s.token_hash=?",
            (token_hash(cookie),),
        )
        self.assertEqual(len(rows), 1)
        return session, cookie, conv, rows[0]["session_id"], rows[0]["visitor_id"]

    def _issue_internal_challenge(self, visitor_id, session_id, email):
        response = self.client.post(
            "/internal/chat/identity/challenges",
            headers={"X-Chat-Service-Secret": "service-secret"},
            json={
                "visitor_id": visitor_id,
                "session_id": session_id,
                "email": email,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _verify_email(self, cookie, csrf, email, verification_token):
        return self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/email/verify",
            cookie=cookie,
            csrf=csrf,
            json_body={"email": email, "verification_token": verification_token},
        )

    def _assert_no_leaky_keys(self, payload):
        forbidden = {
            "verification_token",
            "raw_token",
            "token",
            "token_hash",
            "orders",
            "order",
            "erp",
            "lingxing",
            "other_sessions",
        }
        if isinstance(payload, dict):
            self_keys = {str(key).lower() for key in payload}
            self.assertTrue(
                not (self_keys & forbidden),
                f"unexpected sensitive keys: {self_keys & forbidden}",
            )
            for value in payload.values():
                self._assert_no_leaky_keys(value)
        elif isinstance(payload, list):
            for item in payload:
                self._assert_no_leaky_keys(item)


class IdentityConfigAndIsolationTests(unittest.TestCase):
    def test_disabled_switch_returns_501_everywhere_and_status_flags_false(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            self.assertTrue(
                {
                    "CHAT_IDENTITY_VERIFICATION_ENABLED",
                    "CHAT_IDENTITY_HMAC_SECRET",
                    "CHAT_SHOPIFY_ASSERTION_SECRET",
                    "CHAT_SHOPIFY_ALLOWED_SHOPS",
                    "CHAT_EMAIL_CHALLENGE_TTL_SEC",
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL",
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET",
                }.issubset(CHAT_ENV_ALLOWED_KEYS)
            )
            with chat_client(env) as (app, client, service):
                session = create_visitor(client)
                headers = visitor_headers(session["csrf_token"])
                status = client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
                self.assertEqual(status.status_code, 200)
                self.assertIs(status.json()["identity_verification_enabled"], False)
                self.assertIs(status.json()["shopify_identity_enabled"], False)
                challenge = client.post(
                    "/api/chat/visitor/identity/email/challenge",
                    headers=headers,
                    json={"email": "user@example.com"},
                )
                self.assertEqual(challenge.status_code, 501)
                self.assertEqual(challenge.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED")
                email_verify = client.post(
                    "/api/chat/visitor/identity/email/verify",
                    headers=headers,
                    json={"email": "user@example.com", "verification_token": "synthetic"},
                )
                self.assertEqual(email_verify.status_code, 501)
                self.assertEqual(
                    email_verify.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED"
                )
                shopify_verify = client.post(
                    "/api/chat/visitor/identity/shopify/verify",
                    headers=headers,
                    json={"assertion_token": "synthetic"},
                )
                self.assertEqual(shopify_verify.status_code, 501)
                self.assertEqual(
                    shopify_verify.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED"
                )
                internal = client.post(
                    "/internal/chat/identity/challenges",
                    headers={"X-Chat-Service-Secret": "service-secret"},
                    json={"visitor_id": "v", "session_id": "s", "email": "user@example.com"},
                )
                self.assertEqual(internal.status_code, 501)
                self.assertEqual(
                    internal.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED"
                )

    def test_enabled_hmac_secret_required_and_config_range_validation(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "online_chat.db")
            missing = identity_env(db_path, CHAT_IDENTITY_HMAC_SECRET="")
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(missing)
            short = identity_env(db_path, CHAT_IDENTITY_HMAC_SECRET="short-secret")
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(short)
            good = ChatConfig.from_env(identity_env(db_path))
            self.assertTrue(good.identity_verification_enabled)
            self.assertTrue(good.shopify_identity_enabled)
            self.assertEqual(good.email_challenge_ttl_sec, 600)
            self.assertEqual(
                good.shopify_allowed_shops,
                frozenset({"ikarao.myshopify.com", "ikarao.com"}),
            )
            normalized = ChatConfig.from_env(
                identity_env(
                    db_path,
                    CHAT_SHOPIFY_ALLOWED_SHOPS=" IKARAO.MyShopify.com , ikarao.com ",
                    CHAT_EMAIL_CHALLENGE_TTL_SEC="1800",
                )
            )
            self.assertIn("ikarao.myshopify.com", normalized.shopify_allowed_shops)
            for ttl in ("59", "1801"):
                with self.subTest(ttl=ttl):
                    with self.assertRaises(ChatConfigError):
                        ChatConfig.from_env(
                            identity_env(db_path, CHAT_EMAIL_CHALLENGE_TTL_SEC=ttl)
                        )
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(
                    identity_env(
                        db_path, CHAT_SHOPIFY_ASSERTION_SECRET="too-short"
                    )
                )
            # Optional Shopify secret/shops: identity enabled but Shopify fails closed.
            no_shopify = ChatConfig.from_env(
                identity_env(
                    db_path,
                    CHAT_SHOPIFY_ASSERTION_SECRET="",
                    CHAT_SHOPIFY_ALLOWED_SHOPS="",
                )
            )
            self.assertTrue(no_shopify.identity_verification_enabled)
            self.assertFalse(no_shopify.shopify_identity_enabled)

    def test_webhook_url_requires_https_except_insecure_local_and_rejects_gmail(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "online_chat.db")
            local_http = ChatConfig.from_env(
                identity_env(
                    db_path,
                    CHAT_EMAIL_CHALLENGE_WEBHOOK_URL="http://127.0.0.1:9000/hook",
                )
            )
            self.assertEqual(
                local_http.email_challenge_webhook_url,
                "http://127.0.0.1:9000/hook",
            )
            production = identity_env(
                db_path,
                CHAT_COOKIE_SECURE="true",
                CHAT_REQUIRE_HTTPS="true",
                ONLINE_CHAT_ALLOW_INSECURE_LOCAL="false",
                CHAT_EMAIL_CHALLENGE_WEBHOOK_URL="http://hooks.example.com/x",
            )
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(production)
            production["CHAT_EMAIL_CHALLENGE_WEBHOOK_URL"] = "https://hooks.example.com/x"
            self.assertEqual(
                ChatConfig.from_env(production).email_challenge_webhook_url,
                "https://hooks.example.com/x",
            )
            gmail = identity_env(
                db_path,
                CHAT_EMAIL_CHALLENGE_WEBHOOK_URL="https://mail.gmail.com/send",
            )
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(gmail)
            smtp = identity_env(
                db_path,
                CHAT_EMAIL_CHALLENGE_WEBHOOK_URL="https://smtp.example.com/relay",
            )
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(smtp)

    def test_environment_isolation_still_rejects_sensitive_prefixes(self):
        for key in (
            "SHOPIFY_ADMIN_TOKEN",
            "GMAIL_REFRESH_TOKEN",
            "SMTP_PASSWORD",
            "SENDGRID_API_KEY",
            "R2_SECRET_ACCESS_KEY",
            "CLOUDFLARE_API_TOKEN",
        ):
            with self.subTest(key=key):
                with self.assertRaises(EnvironmentIsolationError):
                    validate_isolated_env({key: "sensitive"})
        allowed = {
            "PATH": "/usr/bin",
            "CHAT_STRICT_ENV_ALLOWLIST": "true",
            "CHAT_IDENTITY_VERIFICATION_ENABLED": "true",
            "CHAT_IDENTITY_HMAC_SECRET": IDENTITY_SECRET,
            "CHAT_SHOPIFY_ASSERTION_SECRET": SHOPIFY_SECRET,
            "CHAT_SHOPIFY_ALLOWED_SHOPS": SHOPIFY_SHOPS,
            "CHAT_EMAIL_CHALLENGE_TTL_SEC": "600",
            "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL": "https://hooks.example.com/x",
            "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET": "webhook-secret",
        }
        validate_isolated_env(allowed)
        from scripts import start_chat_container

        clean = start_chat_container.build_container_env(allowed)
        self.assertEqual(clean["CHAT_IDENTITY_VERIFICATION_ENABLED"], "true")
        self.assertNotIn("GMAIL_REFRESH_TOKEN", clean)

    def test_shopify_endpoint_returns_501_when_partially_configured(self):
        with tempfile.TemporaryDirectory() as d:
            env = identity_env(
                Path(d) / "online_chat.db",
                CHAT_SHOPIFY_ASSERTION_SECRET="",
                CHAT_SHOPIFY_ALLOWED_SHOPS="",
            )
            with chat_client(env) as (app, client, service):
                session = create_visitor(client)
                status = client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
                self.assertIs(status.json()["identity_verification_enabled"], True)
                self.assertIs(status.json()["shopify_identity_enabled"], False)
                response = client.post(
                    "/api/chat/visitor/identity/shopify/verify",
                    headers=visitor_headers(session["csrf_token"]),
                    json={"assertion_token": "synthetic"},
                )
                self.assertEqual(response.status_code, 501)
                self.assertEqual(
                    response.json()["code"], "IDENTITY_VERIFICATION_NOT_ENABLED"
                )


class IdentityRouteSchemaTests(IdentityBaseCase):
    def test_identity_endpoints_reject_extra_fields_with_422(self):
        session, cookie, _conv, _session_id, _visitor_id = (
            self._create_visitor_conversation()
        )
        csrf = session["csrf_token"]
        cases = (
            (
                "/api/chat/visitor/identity/email/challenge",
                {"email": "user@example.com"},
            ),
            (
                "/api/chat/visitor/identity/email/verify",
                {
                    "email": "user@example.com",
                    "verification_token": "synthetic-token",
                },
            ),
            (
                "/api/chat/visitor/identity/shopify/verify",
                {"assertion_token": "v1.abc.def"},
            ),
        )
        injected_fields = (
            {"identity_level": "verified_shopify_customer"},
            {"customer_id": "cust-injected"},
            {"verified_subject_hash": "a" * 64},
        )
        for path, payload in cases:
            for extra in injected_fields:
                with self.subTest(path=path, extra=extra):
                    response = self._explicit_request(
                        "POST",
                        path,
                        cookie=cookie,
                        csrf=csrf,
                        json_body={**payload, **extra},
                    )
                    self.assertEqual(response.status_code, 422, response.text)
        still_anonymous = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=cookie
        )
        self.assertEqual(still_anonymous.status_code, 200, still_anonymous.text)
        self.assertEqual(still_anonymous.json()["identity_level"], "anonymous")


class ChatIdentityHelperTests(unittest.TestCase):
    def test_normalize_email_trim_lower_and_strict_validation(self):
        self.assertEqual(normalize_email("  User.Name+tag@Example.COM "), "user.name+tag@example.com")
        for invalid in (
            "",
            "not-an-email",
            "a@b",
            "a@example",
            "a b@example.com",
            "a@exam\nple.com",
            "a..b@example.com",
            ".a@example.com",
            "a@-example.com",
            ("a" * 65) + "@example.com",
            ("a" * 245) + "@example.com",
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    normalize_email(invalid)
        with self.assertRaises(ValueError):
            normalize_email("a\x00@example.com")
        with self.assertRaises(ValueError):
            normalize_email(None)

    def test_compute_subject_hash_exact_formula_and_kind_separation(self):
        expected = hmac.new(
            IDENTITY_SECRET.encode("utf-8"),
            b"email:user@example.com",
            hashlib.sha256,
        ).hexdigest()
        value = compute_subject_hash(IDENTITY_SECRET, "email", "user@example.com")
        self.assertEqual(value, expected)
        self.assertEqual(len(value), 64)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in value))
        self.assertNotEqual(
            value,
            compute_subject_hash(IDENTITY_SECRET, "shopify", "user@example.com"),
        )

    def test_shopify_assertion_sign_and_verify_strict_fields(self):
        now = 2_000_000_000.0
        base_payload = {
            "shop": "ikarao.myshopify.com",
            "customer_id": "cust-123",
            "iat": int(now) - 10,
            "exp": int(now) + 120,
            "jti": "jti-0123456789abcdef",
            "email": "  Customer@Example.COM ",
            "email_verified": True,
        }
        token = sign_shopify_assertion(SHOPIFY_SECRET, base_payload)
        parts = token.split(".")
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], "v1")
        self.assertNotIn("=", parts[1])
        self.assertEqual(len(parts[2]), 64)
        verified = verify_shopify_assertion(
            SHOPIFY_SECRET,
            token,
            frozenset({"ikarao.myshopify.com", "ikarao.com"}),
            now_unix=now,
        )
        self.assertEqual(verified["shop"], "ikarao.myshopify.com")
        self.assertEqual(verified["customer_id"], "cust-123")
        self.assertEqual(verified["jti"], "jti-0123456789abcdef")
        self.assertEqual(verified["email"], "customer@example.com")

        unverified = {**base_payload, "email_verified": False}
        result = verify_shopify_assertion(
            SHOPIFY_SECRET,
            sign_shopify_assertion(SHOPIFY_SECRET, unverified),
            frozenset({"ikarao.myshopify.com"}),
            now_unix=now,
        )
        self.assertNotIn("email", result)

        bad_tokens = [
            token[:-1] + ("0" if token[-1] != "0" else "1"),
            token.replace("v1.", "v2.", 1),
            token.replace(token.split(".")[1], token.split(".")[1] + "A", 1),
            "v1.not-base64!.{}".format("0" * 64),
            sign_shopify_assertion("x" * 40, base_payload),
        ]
        for bad in bad_tokens:
            with self.subTest(bad=bad[:24]):
                with self.assertRaises(ValueError):
                    verify_shopify_assertion(
                        SHOPIFY_SECRET,
                        bad,
                        frozenset({"ikarao.myshopify.com"}),
                        now_unix=now,
                    )
        cases = [
            ({**base_payload, "shop": "evil.myshopify.com"}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "exp": int(now) - 1, "iat": int(now) - 200}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "iat": int(now) + 31, "exp": int(now) + 100}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "exp": int(now) + 291, "iat": int(now) - 10}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "iat": int(now), "exp": int(now)}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "jti": "short"}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "customer_id": "bad\nid"}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "customer_id": ""}, now, {"ikarao.myshopify.com"}),
            ({**base_payload, "email_verified": True, "email": "bad-email"}, now, {"ikarao.myshopify.com"}),
        ]
        for payload, now_value, allowed in cases:
            with self.subTest(payload=payload):
                signed = sign_shopify_assertion(SHOPIFY_SECRET, payload)
                with self.assertRaises(ValueError):
                    verify_shopify_assertion(
                        SHOPIFY_SECRET,
                        signed,
                        frozenset(allowed),
                        now_unix=now_value,
                    )
        # Non-canonical JSON encoding is rejected even with a valid HMAC.
        encoded = __import__("base64").urlsafe_b64encode(
            json.dumps(base_payload, sort_keys=False, separators=(", ", ": ")).encode()
        ).rstrip(b"=").decode()
        sig = hmac.new(
            SHOPIFY_SECRET.encode(), f"v1.{encoded}".encode("ascii"), hashlib.sha256
        ).hexdigest()
        with self.assertRaises(ValueError):
            verify_shopify_assertion(
                SHOPIFY_SECRET,
                f"v1.{encoded}.{sig}",
                frozenset({"ikarao.myshopify.com"}),
                now_unix=now,
            )

    def test_shopify_assertion_only_versioned_hmac_and_verify_before_payload_parse(self):
        now = 2_000_000_000.0
        payload = {
            "shop": "ikarao.myshopify.com",
            "customer_id": "cust-unicode",
            "iat": int(now) - 10,
            "exp": int(now) + 120,
            "jti": "jti-unicode-0123456789",
            "note": "中文备注与 emoji 🚀",
        }
        token = sign_shopify_assertion(SHOPIFY_SECRET, payload)
        verified = verify_shopify_assertion(
            SHOPIFY_SECRET,
            token,
            frozenset({"ikarao.myshopify.com"}),
            now_unix=now,
        )
        self.assertEqual(verified["customer_id"], "cust-unicode")
        self.assertEqual(verified["jti"], payload["jti"])

        version, encoded, signature = token.split(".")
        legacy_signature = hmac.new(
            SHOPIFY_SECRET.encode("utf-8"),
            encoded.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        with self.assertRaises(ValueError):
            verify_shopify_assertion(
                SHOPIFY_SECRET,
                f"{version}.{encoded}.{legacy_signature}",
                frozenset({"ikarao.myshopify.com"}),
                now_unix=now,
            )

        tampered_signature = token[:-1] + ("0" if token[-1] != "0" else "1")
        with patch.object(
            chat_identity.json,
            "loads",
            side_effect=AssertionError("JSON parsed before HMAC verification"),
        ):
            with self.assertRaises(ValueError):
                verify_shopify_assertion(
                    SHOPIFY_SECRET,
                    tampered_signature,
                    frozenset({"ikarao.myshopify.com"}),
                    now_unix=now,
                )
        with self.assertRaises(ValueError):
            verify_shopify_assertion(
                SHOPIFY_SECRET,
                f"v1.中文.{signature}",
                frozenset({"ikarao.myshopify.com"}),
                now_unix=now,
            )


class RecordingWebhookClient:
    def __init__(self, status_code=202):
        self.calls = []
        self.status_code = status_code

    async def post(self, url, *, content, headers, timeout=None):
        self.calls.append(
            {
                "url": url,
                "content": content,
                "headers": dict(headers),
                "timeout": timeout,
            }
        )
        status_code = self.status_code

        class Response:
            pass

        response = Response()
        response.status_code = status_code
        return response


class EmailIdentityFlowTests(IdentityBaseCase):
    env_overrides = {
        "CHAT_EMAIL_CHALLENGE_WEBHOOK_URL": "https://hooks.example.test/chat",
        "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET": "webhook-signing-secret",
    }

    def setUp(self):
        super().setUp()
        self.fake_webhook = RecordingWebhookClient()
        self.service.email_webhook_client = self.fake_webhook

    def test_challenge_hides_plaintext_and_signed_webhook_dispatch(self):
        webhook_secret = "webhook-signing-secret"
        fake = self.fake_webhook
        session, cookie, conv, session_id, visitor_id = self._create_visitor_conversation()
        response = self.client.post(
            "/api/chat/visitor/identity/email/challenge",
            headers=visitor_headers(session["csrf_token"]),
            json={"email": " User@Example.COM "},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["email"], "user@example.com")
        self.assertNotIn("verification_token", body)
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["url"], "https://hooks.example.test/chat")
        self.assertEqual(call["timeout"], 5.0)
        expected_sig = hmac.new(
            webhook_secret.encode("utf-8"),
            call["content"],
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(
            call["headers"]["X-Chat-Webhook-Signature"], expected_sig
        )
        payload = json.loads(call["content"].decode("utf-8"))
        raw_token = payload["verification_token"]
        self.assertGreaterEqual(len(raw_token), 32)
        self.assertEqual(payload["email"], "user@example.com")
        self.assertNotIn(raw_token, response.text)
        rows = self._query(
            "SELECT * FROM chat_identity_challenges WHERE visitor_id=? AND session_id=?",
            (visitor_id, session_id),
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        first_challenge_id = row["id"]
        self.assertEqual(row["purpose"], "verify_email")
        self.assertEqual(row["token_hash"], hashlib.sha256(raw_token.encode()).hexdigest())
        self.assertIsNone(row["consumed_at"])
        self.assertEqual(
            row["subject_hash"],
            compute_subject_hash(IDENTITY_SECRET, "email", "user@example.com"),
        )
        self.assertAlmostEqual(
            int(row["expires_at"]), int(time.time()) + 600, delta=5
        )
        audits = self._query(
            "SELECT action FROM chat_audit_logs WHERE action='identity_email_challenge_created'"
        )
        self.assertEqual(len(audits), 1)
        # A second challenge invalidates the first unconsumed challenge.
        second = self.client.post(
            "/api/chat/visitor/identity/email/challenge",
            headers=visitor_headers(session["csrf_token"]),
            json={"email": "user@example.com"},
        )
        self.assertEqual(second.status_code, 200, second.text)
        first_after = self._query(
            "SELECT consumed_at FROM chat_identity_challenges WHERE id=?",
            (first_challenge_id,),
        )[0]
        self.assertIsNotNone(first_after["consumed_at"])
        unconsumed = self._query(
            "SELECT COUNT(*) AS c FROM chat_identity_challenges "
            "WHERE visitor_id=? AND session_id=? AND consumed_at IS NULL",
            (visitor_id, session_id),
        )[0]
        self.assertEqual(unconsumed["c"], 1)
        self.assertNotIn(payload["verification_token"], second.text)

    def test_challenge_validation_rate_limit_and_internal_auth(self):
        session, cookie, conv, session_id, visitor_id = self._create_visitor_conversation()
        invalid = self.client.post(
            "/api/chat/visitor/identity/email/challenge",
            headers=visitor_headers(session["csrf_token"]),
            json={"email": "not-an-email"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.service.limiter.reset()
        for index in range(3):
            response = self.client.post(
                "/api/chat/visitor/identity/email/challenge",
                headers=visitor_headers(session["csrf_token"]),
                json={"email": f"user{index}@example.com"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("verification_token", response.json())
        limited = self.client.post(
            "/api/chat/visitor/identity/email/challenge",
            headers=visitor_headers(session["csrf_token"]),
            json={"email": "user4@example.com"},
        )
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["code"], "RATE_LIMITED")
        self.assertIn("Retry-After", limited.headers)
        self.service.limiter.reset()
        no_secret = self.client.post(
            "/internal/chat/identity/challenges",
            json={"visitor_id": visitor_id, "session_id": session_id, "email": "x@example.com"},
        )
        self.assertEqual(no_secret.status_code, 403)
        wrong_secret = self.client.post(
            "/internal/chat/identity/challenges",
            headers={"X-Chat-Service-Secret": "wrong"},
            json={"visitor_id": visitor_id, "session_id": session_id, "email": "x@example.com"},
        )
        self.assertEqual(wrong_secret.status_code, 403)
        issued = self._issue_internal_challenge(visitor_id, session_id, "internal@example.com")
        self.assertIn("verification_token", issued)
        challenge_rows = self._query(
            "SELECT token_hash, consumed_at FROM chat_identity_challenges "
            "WHERE visitor_id=? AND session_id=?",
            (visitor_id, session_id),
        )
        self.assertEqual(
            challenge_rows[-1]["token_hash"],
            hashlib.sha256(issued["verification_token"].encode()).hexdigest(),
        )
        audit = self._query(
            "SELECT actor_type, action FROM chat_audit_logs "
            "WHERE action='identity_email_challenge_created' AND target_id=?",
            (issued["challenge_id"],),
        )[0]
        self.assertEqual(audit["actor_type"], "admin")
        # Verify endpoint rate limit: 5/min per session.
        self.service.limiter.reset()
        for _ in range(5):
            failed = self._verify_email(
                cookie,
                session["csrf_token"],
                "internal@example.com",
                "wrong-token",
            )
            self.assertEqual(failed.status_code, 403, failed.text)
            self.assertEqual(failed.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        too_many = self._verify_email(
            cookie,
            session["csrf_token"],
            "internal@example.com",
            "wrong-token",
        )
        self.assertEqual(too_many.status_code, 429)
        self.assertEqual(too_many.json()["code"], "RATE_LIMITED")

    def test_email_verify_failures_expiry_cross_session_and_rotation_success(self):
        session, old_cookie, conv, old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        old_csrf = session["csrf_token"]
        email = "user@example.com"
        issued = self._issue_internal_challenge(visitor_id, old_session_id, email)
        token = issued["verification_token"]
        # Wrong email and wrong token are uniformly 403.
        wrong_email = self._verify_email(
            old_cookie, old_csrf, "other@example.com", token
        )
        self.assertEqual(wrong_email.status_code, 403)
        self.assertEqual(wrong_email.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        wrong_token = self._verify_email(old_cookie, old_csrf, email, "bad-token")
        self.assertEqual(wrong_token.status_code, 403)
        self.assertEqual(wrong_token.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        # Cross-session token use is rejected.
        self.client.cookies.clear()
        other = create_visitor(self.client)
        other_cookie = self._cookie()
        other_rows = self._query(
            "SELECT s.id FROM chat_sessions s WHERE s.token_hash=?",
            (token_hash(other_cookie),),
        )
        cross = self._verify_email(
            other_cookie, other["csrf_token"], email, token
        )
        self.assertEqual(cross.status_code, 403)
        self.assertEqual(cross.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        self.assertNotEqual(other_rows[0]["id"], old_session_id)
        # Expired challenge is rejected.
        self._execute(
            "UPDATE chat_identity_challenges SET expires_at=? WHERE id=?",
            (int(time.time()) - 1, issued["challenge_id"]),
        )
        expired = self._verify_email(old_cookie, old_csrf, email, token)
        self.assertEqual(expired.status_code, 403)
        self.assertEqual(expired.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        # Fresh challenge succeeds and atomically consumes/rotates.
        fresh = self._issue_internal_challenge(visitor_id, old_session_id, email)
        token = fresh["verification_token"]
        before_conv = self._query(
            "SELECT version, public_state_version FROM chat_conversations WHERE id=?",
            (cid,),
        )[0]
        response = self._verify_email(old_cookie, old_csrf, email, token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "identity_level",
                "csrf_token",
                "expires_at",
                "rotated",
                "public_state_version",
            },
        )
        self._assert_no_leaky_keys(body)
        self.assertEqual(body["identity_level"], "verified_email")
        self.assertIs(body["rotated"], True)
        self.assertEqual(body["public_state_version"], before_conv["public_state_version"] + 1)
        self.assertNotEqual(body["csrf_token"], old_csrf)
        self.assertNotIn(token, response.text)
        new_cookie = response_cookie(response, dev_cookie_name())
        self.assertTrue(new_cookie)
        self.assertNotEqual(new_cookie, old_cookie)
        # Old cookie is immediately invalid (401); new cookie works.
        old_session = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=old_cookie
        )
        self.assertEqual(old_session.status_code, 401)
        self.assertEqual(old_session.json()["code"], "SESSION_INVALID")
        new_session = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=new_cookie
        )
        self.assertEqual(new_session.status_code, 200, new_session.text)
        self.assertEqual(new_session.json()["identity_level"], "verified_email")
        self.assertEqual(new_session.json()["csrf_token"], body["csrf_token"])
        # Replay of the same token with the new session/cookie is 403.
        replay = self._verify_email(
            new_cookie, body["csrf_token"], email, token
        )
        self.assertEqual(replay.status_code, 403)
        self.assertEqual(replay.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        # Database state reflects atomic consume, visitor upgrade and rotation.
        challenge = self._query(
            "SELECT consumed_at FROM chat_identity_challenges WHERE id=?",
            (fresh["challenge_id"],),
        )[0]
        self.assertIsNotNone(challenge["consumed_at"])
        visitor = self._query(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        )[0]
        self.assertEqual(visitor["identity_level"], "verified_email")
        self.assertEqual(visitor["email"], email)
        self.assertIsNotNone(visitor["email_verified_at"])
        old_sess = self._query(
            "SELECT revoked_at FROM chat_sessions WHERE id=?", (old_session_id,)
        )[0]
        self.assertIsNotNone(old_sess["revoked_at"])
        new_sess = self._query(
            "SELECT * FROM chat_sessions WHERE token_hash=?",
            (token_hash(new_cookie),),
        )[0]
        self.assertEqual(new_sess["visitor_id"], visitor_id)
        self.assertEqual(new_sess["identity_level"], "verified_email")
        self.assertEqual(
            new_sess["verified_subject_hash"],
            compute_subject_hash(IDENTITY_SECRET, "email", email),
        )
        self.assertEqual(new_sess["csrf_token"], body["csrf_token"])
        conv_row = self._query(
            "SELECT * FROM chat_conversations WHERE id=?", (cid,)
        )[0]
        self.assertEqual(conv_row["session_id"], new_sess["id"])
        self.assertEqual(conv_row["identity_level"], "verified_email")
        self.assertEqual(
            conv_row["verified_subject_hash"],
            compute_subject_hash(IDENTITY_SECRET, "email", email),
        )
        self.assertEqual(conv_row["version"], before_conv["version"] + 1)
        self.assertEqual(
            conv_row["public_state_version"],
            before_conv["public_state_version"] + 1,
        )
        self.assertIsNotNone(conv_row["public_updated_at"])
        sync_snap = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=new_cookie
        )
        self.assertEqual(sync_snap.status_code, 200, sync_snap.text)
        snapshot = sync_snap.json()
        self.assertEqual(snapshot["conversation"]["identity_level"], "verified_email")
        self.assertEqual(
            snapshot["public_state_version"], conv_row["public_state_version"]
        )
        self._assert_no_leaky_keys(snapshot)
        events = self._query(
            "SELECT payload_json FROM chat_events "
            "WHERE event_type='identity.updated' AND conversation_id=? ORDER BY event_id DESC LIMIT 1",
            (cid,),
        )
        self.assertTrue(events)
        event_payload = json.loads(events[0]["payload_json"])
        self.assertEqual(event_payload["identity_level"], "verified_email")
        self.assertEqual(
            event_payload["conversation_version"], conv_row["version"]
        )
        audits = self._query(
            "SELECT action FROM chat_audit_logs WHERE action='visitor_identity_upgraded'"
        )
        self.assertTrue(audits)

    def test_email_challenge_single_use_atomic_concurrent_replay(self):
        session, cookie, conv, session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        email = "race@example.com"
        issued = self._issue_internal_challenge(visitor_id, session_id, email)
        subject_hash = compute_subject_hash(IDENTITY_SECRET, "email", email)
        barrier = threading.Barrier(2)

        def attempt():
            conn = connect_db(self.db_path, wal=False)
            try:
                barrier.wait(timeout=5)
                return verify_email_identity_tx(
                    conn,
                    visitor_id=visitor_id,
                    session_id=session_id,
                    subject_hash=subject_hash,
                    email=email,
                    session_ttl_seconds=2592000,
                    verification_token=issued["verification_token"],
                )
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt) for _ in range(2)]
            results = []
            errors = []
            for future in futures:
                try:
                    results.append(future.result(timeout=10))
                except Exception as exc:
                    errors.append(exc)
        self.assertEqual(len(results), 1, errors)
        self.assertEqual(len(errors), 1, errors)
        self.assertIsInstance(errors[0], ChatError)
        self.assertEqual(errors[0].status_code, 403)
        self.assertEqual(errors[0].code, "IDENTITY_VERIFICATION_FAILED")
        rows = self._query(
            "SELECT consumed_at FROM chat_identity_challenges "
            "WHERE token_hash=?",
            (hashlib.sha256(issued["verification_token"].encode()).hexdigest(),),
        )
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["consumed_at"])

    def test_email_verify_never_downgrades_shopify_customer(self):
        session, old_cookie, conv, old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        now = time.time()
        assertion = sign_shopify_assertion(
            SHOPIFY_SECRET,
            {
                "shop": "ikarao.myshopify.com",
                "customer_id": "cust-no-downgrade",
                "iat": int(now) - 5,
                "exp": int(now) + 120,
                "jti": "jti-no-downgrade-0001",
            },
        )
        shopify = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=old_cookie,
            csrf=session["csrf_token"],
            json_body={"assertion_token": assertion},
        )
        self.assertEqual(shopify.status_code, 200, shopify.text)
        shopify_body = shopify.json()
        shopify_cookie = response_cookie(shopify, dev_cookie_name())
        shopify_csrf = shopify_body["csrf_token"]
        self.assertEqual(shopify_body["identity_level"], "verified_shopify_customer")
        new_session = self._query(
            "SELECT id FROM chat_sessions WHERE token_hash=?",
            (token_hash(shopify_cookie),),
        )[0]
        issued = self._issue_internal_challenge(
            visitor_id, new_session["id"], "verified@example.com"
        )
        email_verify = self._verify_email(
            shopify_cookie,
            shopify_csrf,
            "verified@example.com",
            issued["verification_token"],
        )
        self.assertEqual(email_verify.status_code, 200, email_verify.text)
        body = email_verify.json()
        self.assertEqual(body["identity_level"], "verified_shopify_customer")
        self.assertNotEqual(body["csrf_token"], shopify_csrf)
        rotated_cookie = response_cookie(email_verify, dev_cookie_name())
        self.assertNotEqual(rotated_cookie, shopify_cookie)
        visitor = self._query(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        )[0]
        self.assertEqual(visitor["identity_level"], "verified_shopify_customer")
        self.assertEqual(visitor["email"], "verified@example.com")
        self.assertIsNotNone(visitor["email_verified_at"])
        self.assertEqual(visitor["shopify_customer_id"], "cust-no-downgrade")
        self.assertEqual(visitor["customer_id"], "cust-no-downgrade")
        self.assertEqual(
            visitor["external_reference"],
            "shopify:ikarao.myshopify.com:cust-no-downgrade",
        )
        conv_row = self._query(
            "SELECT * FROM chat_conversations WHERE id=?", (cid,)
        )[0]
        self.assertEqual(conv_row["identity_level"], "verified_shopify_customer")
        self.assertEqual(
            conv_row["verified_subject_hash"],
            compute_subject_hash(
                IDENTITY_SECRET,
                "shopify",
                "ikarao.myshopify.com:cust-no-downgrade",
            ),
        )
        snap = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=rotated_cookie
        )
        self.assertEqual(snap.status_code, 200, snap.text)
        self.assertEqual(
            snap.json()["conversation"]["identity_level"],
            "verified_shopify_customer",
        )


class ShopifyIdentityFlowTests(IdentityBaseCase):
    def _assertion(self, **overrides):
        now = time.time()
        payload = {
            "shop": "ikarao.myshopify.com",
            "customer_id": "cust-123",
            "iat": int(now) - 5,
            "exp": int(now) + 120,
            "jti": "jti-shopify-0123456789",
            "email": "  Customer@Example.COM ",
            "email_verified": True,
        }
        payload.update(overrides)
        return sign_shopify_assertion(SHOPIFY_SECRET, payload), payload

    def test_shopify_verify_success_records_identity_rotates_and_audits(self):
        session, old_cookie, conv, old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        old_csrf = session["csrf_token"]
        before = self._query(
            "SELECT version, public_state_version FROM chat_conversations WHERE id=?",
            (cid,),
        )[0]
        assertion, payload = self._assertion()
        response = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=old_cookie,
            csrf=old_csrf,
            json_body={"assertion_token": assertion},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "identity_level",
                "csrf_token",
                "expires_at",
                "rotated",
                "public_state_version",
            },
        )
        self._assert_no_leaky_keys(body)
        self.assertEqual(body["identity_level"], "verified_shopify_customer")
        self.assertIs(body["rotated"], True)
        self.assertNotEqual(body["csrf_token"], old_csrf)
        self.assertEqual(body["public_state_version"], before["public_state_version"] + 1)
        self.assertNotIn(assertion, response.text)
        new_cookie = response_cookie(response, dev_cookie_name())
        self.assertNotEqual(new_cookie, old_cookie)
        old_get = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=old_cookie
        )
        self.assertEqual(old_get.status_code, 401)
        visitor = self._query(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        )[0]
        self.assertEqual(visitor["identity_level"], "verified_shopify_customer")
        self.assertEqual(visitor["shopify_customer_id"], payload["customer_id"])
        self.assertEqual(visitor["customer_id"], payload["customer_id"])
        self.assertEqual(
            visitor["external_reference"],
            f"shopify:{payload['shop']}:{payload['customer_id']}",
        )
        self.assertEqual(visitor["email"], "customer@example.com")
        self.assertIsNotNone(visitor["email_verified_at"])
        old_sess = self._query(
            "SELECT revoked_at FROM chat_sessions WHERE id=?", (old_session_id,)
        )[0]
        self.assertIsNotNone(old_sess["revoked_at"])
        new_sess = self._query(
            "SELECT * FROM chat_sessions WHERE token_hash=?",
            (token_hash(new_cookie),),
        )[0]
        expected_subject = compute_subject_hash(
            IDENTITY_SECRET,
            "shopify",
            f"{payload['shop']}:{payload['customer_id']}",
        )
        self.assertEqual(new_sess["identity_level"], "verified_shopify_customer")
        self.assertEqual(new_sess["verified_subject_hash"], expected_subject)
        self.assertEqual(new_sess["csrf_token"], body["csrf_token"])
        conv_row = self._query(
            "SELECT * FROM chat_conversations WHERE id=?", (cid,)
        )[0]
        self.assertEqual(conv_row["session_id"], new_sess["id"])
        self.assertEqual(conv_row["identity_level"], "verified_shopify_customer")
        self.assertEqual(conv_row["verified_subject_hash"], expected_subject)
        self.assertEqual(conv_row["customer_id"], payload["customer_id"])
        self.assertEqual(
            conv_row["external_reference"],
            f"shopify:{payload['shop']}:{payload['customer_id']}",
        )
        self.assertEqual(conv_row["version"], before["version"] + 1)
        self.assertEqual(
            conv_row["public_state_version"],
            before["public_state_version"] + 1,
        )
        self.assertIsNotNone(conv_row["public_updated_at"])
        jti_hash = hashlib.sha256(
            f"shopify_jti:{payload['jti']}".encode()
        ).hexdigest()
        challenge = self._query(
            "SELECT * FROM chat_identity_challenges WHERE token_hash=?",
            (jti_hash,),
        )[0]
        self.assertEqual(challenge["purpose"], "verify_shopify_customer")
        self.assertIsNotNone(challenge["consumed_at"])
        snap = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=new_cookie
        )
        self.assertEqual(snap.status_code, 200, snap.text)
        self.assertEqual(
            snap.json()["conversation"]["identity_level"],
            "verified_shopify_customer",
        )
        self._assert_no_leaky_keys(snap.json())
        events = self._query(
            "SELECT payload_json FROM chat_events "
            "WHERE event_type='identity.updated' AND conversation_id=?",
            (cid,),
        )
        self.assertTrue(events)
        event_payload = json.loads(events[-1]["payload_json"])
        self.assertEqual(event_payload["identity_level"], "verified_shopify_customer")
        self.assertEqual(event_payload["conversation_version"], conv_row["version"])
        audits = self._query(
            "SELECT details_json FROM chat_audit_logs "
            "WHERE action='visitor_identity_upgraded'"
        )
        self.assertTrue(audits)

    def test_shopify_rejects_bad_tokens_and_deduplicates_jti(self):
        session, cookie, conv, session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        csrf = session["csrf_token"]
        now = time.time()
        good, good_payload = self._assertion()
        invalid_tokens = [
            good[:-1] + ("a" if good[-1] != "a" else "b"),
            self._assertion(shop="evil.myshopify.com")[0],
            sign_shopify_assertion(
                SHOPIFY_SECRET,
                {
                    **good_payload,
                    "iat": int(now) - 200,
                    "exp": int(now) - 1,
                },
            ),
            sign_shopify_assertion(
                SHOPIFY_SECRET,
                {
                    **good_payload,
                    "iat": int(now) - 10,
                    "exp": int(now) + 291,
                },
            ),
            sign_shopify_assertion(
                SHOPIFY_SECRET,
                {**good_payload, "iat": int(now) + 31, "exp": int(now) + 100},
            ),
            sign_shopify_assertion(
                SHOPIFY_SECRET, {**good_payload, "jti": "short"}
            ),
            sign_shopify_assertion(
                SHOPIFY_SECRET, {**good_payload, "customer_id": "bad\nid"}
            ),
            "not-a-token",
        ]
        for token in invalid_tokens:
            self.service.limiter.reset()
            response = self._explicit_request(
                "POST",
                "/api/chat/visitor/identity/shopify/verify",
                cookie=cookie,
                csrf=csrf,
                json_body={"assertion_token": token},
            )
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(response.json()["code"], "IDENTITY_VERIFICATION_FAILED")
            still_valid = self._explicit_request(
                "GET", "/api/chat/visitor/session", cookie=cookie
            )
            self.assertEqual(still_valid.status_code, 200)
        self.service.limiter.reset()
        success = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=cookie,
            csrf=csrf,
            json_body={"assertion_token": good},
        )
        self.assertEqual(success.status_code, 200, success.text)
        rotated_cookie = response_cookie(success, dev_cookie_name())
        rotated_csrf = success.json()["csrf_token"]
        # Replay with the rotated session is still rejected.
        self.service.limiter.reset()
        replay = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=rotated_cookie,
            csrf=rotated_csrf,
            json_body={"assertion_token": good},
        )
        self.assertEqual(replay.status_code, 403)
        # A brand-new visitor replaying the same jti is blocked by DB UNIQUE too.
        self.client.cookies.clear()
        second = create_visitor(self.client)
        second_cookie = self._cookie()
        self.service.limiter.reset()
        cross_replay = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=second_cookie,
            csrf=second["csrf_token"],
            json_body={"assertion_token": good},
        )
        self.assertEqual(cross_replay.status_code, 403)
        self.assertEqual(cross_replay.json()["code"], "IDENTITY_VERIFICATION_FAILED")
        jti_hash = hashlib.sha256(
            f"shopify_jti:{good_payload['jti']}".encode()
        ).hexdigest()
        rows = self._query(
            "SELECT * FROM chat_identity_challenges WHERE token_hash=?",
            (jti_hash,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["visitor_id"], visitor_id)
        second_sess = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=second_cookie
        )
        self.assertEqual(second_sess.status_code, 200)
        self.assertEqual(second_sess.json()["identity_level"], "anonymous")
        self.assertEqual(cid, conv["conversation"]["id"])

    def test_shopify_email_recorded_only_when_email_verified_true(self):
        session, cookie, conv, session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        now = time.time()
        assertion = sign_shopify_assertion(
            SHOPIFY_SECRET,
            {
                "shop": "ikarao.com",
                "customer_id": "cust-no-email",
                "iat": int(now) - 5,
                "exp": int(now) + 120,
                "jti": "jti-shopify-no-email-01",
                "email": "ignored@example.com",
                "email_verified": False,
            },
        )
        response = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=cookie,
            csrf=session["csrf_token"],
            json_body={"assertion_token": assertion},
        )
        self.assertEqual(response.status_code, 200, response.text)
        visitor = self._query(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        )[0]
        self.assertEqual(visitor["identity_level"], "verified_shopify_customer")
        self.assertIsNone(visitor["email"])
        self.assertIsNone(visitor["email_verified_at"])
        self.assertEqual(
            visitor["external_reference"], "shopify:ikarao.com:cust-no-email"
        )

    def test_email_verify_on_anonymous_device_cannot_escalate_or_hijack_shopify_session(self):
        session, old_cookie, conv, _old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        assertion, payload = self._assertion(jti="jti-cross-device-b01")
        upgraded = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=old_cookie,
            csrf=session["csrf_token"],
            json_body={"assertion_token": assertion},
        )
        self.assertEqual(upgraded.status_code, 200, upgraded.text)
        shopify_cookie = response_cookie(upgraded, dev_cookie_name())
        self.assertTrue(shopify_cookie)
        shopify_session = self._query(
            "SELECT id FROM chat_sessions WHERE token_hash=?",
            (token_hash(shopify_cookie),),
        )[0]
        shopify_session_id = shopify_session["id"]
        shopify_subject = compute_subject_hash(
            IDENTITY_SECRET,
            "shopify",
            f"{payload['shop']}:{payload['customer_id']}",
        )

        # Device B shares the same visitor_id but is an independent anonymous
        # session and must never inherit device A's Shopify authorization.
        now = int(time.time())
        device_b_raw = "device-b-anonymous-session-token-b01"
        device_b_session_id = "s_device_b_b01_test_000001"
        device_b_csrf = "csrf-device-b-b01"
        self._execute(
            "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,"
            "identity_level,expires_at,created_at,last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                device_b_session_id,
                visitor_id,
                token_hash(device_b_raw),
                device_b_csrf,
                "anonymous",
                now + 3600,
                now,
                now,
            ),
        )
        email = "device-b@example.com"
        issued = self._issue_internal_challenge(visitor_id, device_b_session_id, email)
        verified = self._verify_email(
            device_b_raw, device_b_csrf, email, issued["verification_token"]
        )
        self.assertEqual(verified.status_code, 200, verified.text)
        body = verified.json()
        self.assertEqual(body["identity_level"], "verified_email")
        self.assertNotEqual(body["identity_level"], "verified_shopify_customer")
        device_b_cookie = response_cookie(verified, dev_cookie_name())
        self.assertTrue(device_b_cookie)
        self.assertNotEqual(device_b_cookie, device_b_raw)

        device_b_session = self._query(
            "SELECT * FROM chat_sessions WHERE token_hash=?",
            (token_hash(device_b_cookie),),
        )[0]
        self.assertEqual(device_b_session["visitor_id"], visitor_id)
        self.assertEqual(device_b_session["identity_level"], "verified_email")
        self.assertEqual(
            device_b_session["verified_subject_hash"],
            compute_subject_hash(IDENTITY_SECRET, "email", email),
        )
        self.assertNotEqual(
            device_b_session["verified_subject_hash"], shopify_subject
        )

        # Device A's Shopify conversation is neither rebound nor downgraded.
        conv_row = self._query(
            "SELECT * FROM chat_conversations WHERE id=?", (cid,)
        )[0]
        self.assertEqual(conv_row["session_id"], shopify_session_id)
        self.assertEqual(conv_row["identity_level"], "verified_shopify_customer")
        self.assertEqual(conv_row["verified_subject_hash"], shopify_subject)
        self.assertEqual(conv_row["customer_id"], payload["customer_id"])
        self.assertEqual(
            conv_row["external_reference"],
            f"shopify:{payload['shop']}:{payload['customer_id']}",
        )
        visitor = self._query(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        )[0]
        self.assertEqual(visitor["identity_level"], "verified_shopify_customer")
        self.assertEqual(visitor["shopify_customer_id"], payload["customer_id"])

        device_b_snapshot = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=device_b_cookie
        )
        self.assertEqual(device_b_snapshot.status_code, 403)
        self.assertEqual(device_b_snapshot.json()["code"], "IDENTITY_MISMATCH")
        device_b_info = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=device_b_cookie
        )
        self.assertEqual(device_b_info.status_code, 200, device_b_info.text)
        self.assertEqual(device_b_info.json()["identity_level"], "verified_email")

        device_a_snapshot = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=shopify_cookie
        )
        self.assertEqual(device_a_snapshot.status_code, 200, device_a_snapshot.text)
        self.assertEqual(
            device_a_snapshot.json()["conversation"]["identity_level"],
            "verified_shopify_customer",
        )

    def test_shopify_store_checks_session_validity_before_jti_replay(self):
        session, old_cookie, _conv, old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        assertion, payload = self._assertion(jti="jti-session-order-0001")
        upgraded = self._explicit_request(
            "POST",
            "/api/chat/visitor/identity/shopify/verify",
            cookie=old_cookie,
            csrf=session["csrf_token"],
            json_body={"assertion_token": assertion},
        )
        self.assertEqual(upgraded.status_code, 200, upgraded.text)
        rotated_cookie = response_cookie(upgraded, dev_cookie_name())
        rotated_session_id = self._query(
            "SELECT id FROM chat_sessions WHERE token_hash=?",
            (token_hash(rotated_cookie),),
        )[0]["id"]
        subject_hash = compute_subject_hash(
            IDENTITY_SECRET,
            "shopify",
            f"{payload['shop']}:{payload['customer_id']}",
        )
        conn = connect_db(self.db_path, wal=False)
        try:
            with self.assertRaises(ChatError) as revoked_ctx:
                verify_shopify_identity_tx(
                    conn,
                    visitor_id=visitor_id,
                    session_id=old_session_id,
                    subject_hash=subject_hash,
                    jti=payload["jti"],
                    shop=payload["shop"],
                    customer_id=payload["customer_id"],
                    session_ttl_seconds=2592000,
                )
            self.assertEqual(revoked_ctx.exception.status_code, 401)
            self.assertEqual(revoked_ctx.exception.code, "SESSION_INVALID")

            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE chat_sessions SET expires_at=? WHERE id=?",
                (int(time.time()) - 1, rotated_session_id),
            )
            conn.commit()
            with self.assertRaises(ChatError) as expired_ctx:
                verify_shopify_identity_tx(
                    conn,
                    visitor_id=visitor_id,
                    session_id=rotated_session_id,
                    subject_hash=subject_hash,
                    jti=payload["jti"],
                    shop=payload["shop"],
                    customer_id=payload["customer_id"],
                    session_ttl_seconds=2592000,
                )
            self.assertEqual(expired_ctx.exception.status_code, 401)
            self.assertEqual(expired_ctx.exception.code, "SESSION_INVALID")
        finally:
            conn.close()


class IdentitySseAndPrivacyTests(IdentityBaseCase):
    def _open_sse_stream(self, cookie, cid, db_epoch):
        async def opener():
            return await asgi_collect(
                self.app,
                "GET",
                f"/api/chat/visitor/conversations/{cid}/events",
                headers={
                    "Cookie": f"{dev_cookie_name()}={cookie}",
                    "Origin": ORIGIN,
                },
                query_string=(
                    f"after_seq=0&db_epoch={db_epoch}&after_state_ver=1"
                ).encode(),
                timeout=10.0,
            )

        return self.client.portal.start_task_soon(opener)

    def test_r3_m02_identity_upgrade_closes_old_and_mismatched_visitor_sse(self):
        session, old_cookie, conv, old_session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        cid = conv["conversation"]["id"]
        db_epoch = conv["db_epoch"]
        now = int(time.time())
        device2_raw = "device2-raw-session-token-for-sse"
        device2_hash = token_hash(device2_raw)
        device2_session_id = "s_device2_identity_test_0001"
        self._execute(
            "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,"
            "identity_level,expires_at,created_at,last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                device2_session_id,
                visitor_id,
                device2_hash,
                "device2-csrf-token",
                "anonymous",
                now + 3600,
                now,
                now,
            ),
        )
        future_old = self._open_sse_stream(old_cookie, cid, db_epoch)
        future_device2 = self._open_sse_stream(device2_raw, cid, db_epoch)
        deadline = time.time() + 3.0
        while self.service.hub.visitor_total < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.service.hub.visitor_total, 2)
        issued = self._issue_internal_challenge(
            visitor_id, old_session_id, "sse@example.com"
        )
        response = self._verify_email(
            old_cookie,
            session["csrf_token"],
            "sse@example.com",
            issued["verification_token"],
        )
        self.assertEqual(response.status_code, 200, response.text)
        new_cookie = response_cookie(response, dev_cookie_name())
        for label, future in (
            ("old", future_old),
            ("device2", future_device2),
        ):
            messages = future.result(timeout=5)
            starts = [m for m in messages if m["type"] == "http.response.start"]
            bodies = [m for m in messages if m["type"] == "http.response.body"]
            self.assertEqual(starts[0]["status"], 200, label)
            self.assertTrue(any(m["more_body"] is False for m in bodies), label)
            text = b"".join(m["body"] for m in bodies).decode("utf-8")
            events = parse_sse_text(text)
            self.assertTrue(
                any(event["event"] == "auth_expired" for event in events),
                f"{label} stream did not receive auth_expired: {text}",
            )
        deadline = time.time() + 3.0
        while self.service.hub.visitor_total > 0 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.service.hub.visitor_total, 0)
        # Old cookie is revoked; device2 cookie still valid but mismatched.
        old_check = self._explicit_request(
            "GET", "/api/chat/visitor/session", cookie=old_cookie
        )
        self.assertEqual(old_check.status_code, 401)
        mismatched = self._explicit_request(
            "GET",
            f"/api/chat/visitor/conversations/{cid}",
            cookie=device2_raw,
        )
        self.assertEqual(mismatched.status_code, 403)
        self.assertEqual(mismatched.json()["code"], "IDENTITY_MISMATCH")
        upgraded = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid}", cookie=new_cookie
        )
        self.assertEqual(upgraded.status_code, 200, upgraded.text)
        self.assertEqual(
            upgraded.json()["conversation"]["identity_level"],
            "verified_email",
        )

    def test_privacy_two_visitors_same_email_never_see_each_other(self):
        session_a, cookie_a, conv_a, sid_a, vid_a = self._create_visitor_conversation(
            "privacy-a"
        )
        cid_a = conv_a["conversation"]["id"]
        sent_a = self._explicit_request(
            "POST",
            f"/api/chat/visitor/conversations/{cid_a}/messages",
            cookie=cookie_a,
            csrf=session_a["csrf_token"],
            json_body={"client_msg_id": "msg-a", "body": "secret-message-A"},
        )
        self.assertEqual(sent_a.status_code, 200, sent_a.text)
        issued_a = self._issue_internal_challenge(
            vid_a, sid_a, "shared@example.com"
        )
        verified_a = self._verify_email(
            cookie_a,
            session_a["csrf_token"],
            "shared@example.com",
            issued_a["verification_token"],
        )
        self.assertEqual(verified_a.status_code, 200, verified_a.text)
        self._assert_no_leaky_keys(verified_a.json())
        cookie_a2 = response_cookie(verified_a, dev_cookie_name())
        csrf_a2 = verified_a.json()["csrf_token"]

        self.client.cookies.clear()
        session_b = create_visitor(self.client)
        cookie_b = self._cookie()
        conv_b = create_conversation(
            self.client, session_b["csrf_token"], request_id="privacy-b"
        )
        cid_b = conv_b["conversation"]["id"]
        rows_b = self._query(
            "SELECT id, visitor_id FROM chat_sessions WHERE token_hash=?",
            (token_hash(cookie_b),),
        )[0]
        sent_b = self._explicit_request(
            "POST",
            f"/api/chat/visitor/conversations/{cid_b}/messages",
            cookie=cookie_b,
            csrf=session_b["csrf_token"],
            json_body={"client_msg_id": "msg-b", "body": "secret-message-B"},
        )
        self.assertEqual(sent_b.status_code, 200, sent_b.text)
        issued_b = self._issue_internal_challenge(
            rows_b["visitor_id"], rows_b["id"], "shared@example.com"
        )
        verified_b = self._verify_email(
            cookie_b,
            session_b["csrf_token"],
            "shared@example.com",
            issued_b["verification_token"],
        )
        self.assertEqual(verified_b.status_code, 200, verified_b.text)
        self._assert_no_leaky_keys(verified_b.json())
        cookie_b2 = response_cookie(verified_b, dev_cookie_name())

        snap_a = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid_a}", cookie=cookie_a2
        )
        self.assertEqual(snap_a.status_code, 200, snap_a.text)
        self.assertIn("secret-message-A", snap_a.text)
        self.assertNotIn("secret-message-B", snap_a.text)
        self.assertNotIn(cid_b, snap_a.text)
        self._assert_no_leaky_keys(snap_a.json())
        snap_b = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid_b}", cookie=cookie_b2
        )
        self.assertEqual(snap_b.status_code, 200, snap_b.text)
        self.assertIn("secret-message-B", snap_b.text)
        self.assertNotIn("secret-message-A", snap_b.text)
        self.assertNotIn(cid_a, snap_b.text)
        self._assert_no_leaky_keys(snap_b.json())
        cross_b_to_a = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid_a}", cookie=cookie_b2
        )
        self.assertEqual(cross_b_to_a.status_code, 404)
        self.assertNotIn("secret-message-A", cross_b_to_a.text)
        cross_a_to_b = self._explicit_request(
            "GET", f"/api/chat/visitor/conversations/{cid_b}", cookie=cookie_a2
        )
        self.assertEqual(cross_a_to_b.status_code, 404)
        self.assertNotIn("secret-message-B", cross_a_to_b.text)
        # The two visitors share the same email subject hash but remain isolated.
        expected_subject = compute_subject_hash(
            IDENTITY_SECRET, "email", "shared@example.com"
        )
        rows = self._query(
            "SELECT DISTINCT visitor_id, verified_subject_hash FROM chat_sessions "
            "WHERE identity_level='verified_email'"
        )
        self.assertEqual(len({row["visitor_id"] for row in rows}), 2)
        self.assertEqual(
            {row["verified_subject_hash"] for row in rows}, {expected_subject}
        )
        conv_rows = self._query(
            "SELECT id, visitor_id, session_id FROM chat_conversations WHERE id IN (?,?)",
            (cid_a, cid_b),
        )
        self.assertEqual(len({row["visitor_id"] for row in conv_rows}), 2)
        self.assertNotEqual(
            conv_rows[0]["session_id"], conv_rows[1]["session_id"]
        )
        # Old cookies from before rotation remain invalid.
        self.assertEqual(
            self._explicit_request(
                "GET", "/api/chat/visitor/session", cookie=cookie_a
            ).status_code,
            401,
        )
        self.assertEqual(
            self._explicit_request(
                "GET", "/api/chat/visitor/session", cookie=cookie_b
            ).status_code,
            401,
        )
        self.assertNotEqual(csrf_a2, "")


class IdentityChallengePurgeTests(IdentityBaseCase):
    env_overrides = {"CHAT_MAINTENANCE_INTERVAL_SEC": "0.05"}

    def _insert_challenge(
        self,
        challenge_id,
        visitor_id,
        session_id,
        subject_hash,
        expires_at,
        created_at,
    ):
        self._execute(
            "INSERT INTO chat_identity_challenges(id,token_hash,purpose,visitor_id,"
            "session_id,subject_hash,expires_at,consumed_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                challenge_id,
                hashlib.sha256(challenge_id.encode("utf-8")).hexdigest(),
                "verify_shopify_customer",
                visitor_id,
                session_id,
                subject_hash,
                int(expires_at),
                int(created_at),
                int(created_at),
            ),
        )

    def test_purge_expired_identity_challenges_respects_grace_window(self):
        _session, _cookie, _conv, session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        now = 2_000_000_000
        subject_hash = compute_subject_hash(
            IDENTITY_SECRET, "shopify", "ikarao.myshopify.com:cust-purge"
        )
        self._insert_challenge(
            "ch_purge_old", visitor_id, session_id, subject_hash, now - 61, now - 361
        )
        self._insert_challenge(
            "ch_keep_recent", visitor_id, session_id, subject_hash, now - 30, now - 330
        )
        self._insert_challenge(
            "ch_keep_boundary", visitor_id, session_id, subject_hash, now - 60, now - 360
        )
        self._insert_challenge(
            "ch_keep_future", visitor_id, session_id, subject_hash, now + 300, now
        )
        conn = connect_db(self.db_path, wal=False)
        try:
            result = purge_expired_identity_challenges_tx(
                conn, now=now, grace_sec=60, limit=200
            )
            self.assertEqual(result["deleted"], 1)
            self.assertEqual(result["deleted_ids"], ["ch_purge_old"])
            remaining = {
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM chat_identity_challenges WHERE visitor_id=?",
                    (visitor_id,),
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(
            remaining, {"ch_keep_recent", "ch_keep_boundary", "ch_keep_future"}
        )

    def test_maintenance_loop_purges_expired_challenges_and_keeps_replay_window(self):
        _session, _cookie, _conv, session_id, visitor_id = (
            self._create_visitor_conversation()
        )
        now = int(time.time())
        subject_hash = compute_subject_hash(
            IDENTITY_SECRET, "shopify", "ikarao.myshopify.com:cust-loop"
        )
        for challenge_id, expires_at, created_at in (
            ("ch_loop_old", now - 120, now - 420),
            ("ch_loop_recent", now - 30, now - 330),
            ("ch_loop_future", now + 300, now),
        ):
            self._insert_challenge(
                challenge_id,
                visitor_id,
                session_id,
                subject_hash,
                expires_at,
                created_at,
            )
        deadline = time.time() + 3.0
        remaining = None
        while time.time() < deadline:
            rows = self._query(
                "SELECT id FROM chat_identity_challenges WHERE visitor_id=?",
                (visitor_id,),
            )
            remaining = {row["id"] for row in rows}
            if "ch_loop_old" not in remaining:
                break
            time.sleep(0.05)
        self.assertIsNotNone(remaining)
        self.assertNotIn("ch_loop_old", remaining)
        self.assertIn("ch_loop_recent", remaining)
        self.assertIn("ch_loop_future", remaining)


class IdentityFrontendNodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def _run(self, scenario):
        if not self.node:
            self.skipTest("node not installed")
        result = subprocess.run(
            [self.node, str(IDENTITY_CHECKS), scenario],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(PROJECT_ROOT),
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{scenario} failed\nstdout={result.stdout}\nstderr={result.stderr}",
        )
        self.assertIn("OK " + scenario, result.stdout)

    def test_p2b_widget_same_origin_token_upgrade_reject_external_and_silent_failure(self):
        self._run("P2B_WIDGET")

    def test_p2b_workbench_identity_updated_badges_and_version(self):
        self._run("P2B_WORKBENCH")

    def test_workbench_html_contains_identity_badge_slot(self):
        from app.workbench_page import render_workbench_html

        html = render_workbench_html(online_chat_enabled=True, nonce="n")
        self.assertIn('id="chat-thread-identity"', html)


if __name__ == "__main__":
    unittest.main()
