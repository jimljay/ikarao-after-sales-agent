"""Environment isolation, import graph and request-size tests."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.chat_api import create_app
from app.chat_config import (
    FORBIDDEN_ENV_KEYS,
    FORBIDDEN_ENV_PREFIXES,
    EnvironmentIsolationError,
    validate_isolated_env,
)
from app.workbench_users import UserStore
import app.workbench_forward_auth as forward_auth
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    base_env,
    chat_client,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestOnlineChatIsolation(unittest.TestCase):
    def test_chat_api_import_graph_has_no_sensitive_modules(self):
        code = (
            "import sys; import app.chat_api; "
            "bad=[m for m in ['app.main','app.config','app.review_routes','app.social_inbox',"
            "'app.mailboxes','app.gmail_client','app.llm_providers','app.storage_budget'] "
            "if m in sys.modules]; "
            "print(','.join(bad)); raise SystemExit(1 if bad else 0)"
        )
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_validate_isolated_env_rejects_all_sensitive_prefixes_and_keys(self):
        samples = [
            "GMAIL_CLIENT_ID",
            "LLM_API_KEY",
            "GEMINI_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
            "LINGXING_APP_ID",
            "META_APP_SECRET",
            "INSTAGRAM_TOKEN",
            "FACEBOOK_TOKEN",
            "ZOOM_CLIENT_SECRET",
            "CLOUDFLARE_TOKEN",
            "R2_SECRET",
            "MAILBOX_TOKEN_KEY",
            "MAILBOX_OAUTH_CLIENT_SECRET",
            "CRON_SHARED_SECRET",
            "PADDLE_API_KEY",
            "SHOPIFY_ADMIN_TOKEN",
            "MAIL_ARCHIVE_DB_PATH",
            "MAIL_SYNC_ENABLED",
            "MAIL_ATTACHMENT_CACHE_DIR",
            "METABASE_API_KEY",
            "COMPANY_SN_LOOKUP_TOKEN",
            "COMPANY_SN_API",
        ]
        for key in samples:
            with self.subTest(key=key):
                with self.assertRaises(EnvironmentIsolationError):
                    validate_isolated_env({key: "secret"})
        validate_isolated_env({"CHAT_API_ONLINE_CHAT_ENABLED": "true", "PATH": "/usr/bin"})
        with self.assertRaises(EnvironmentIsolationError):
            create_app(env={**base_env("/tmp/isolated.db"), "GMAIL_REFRESH_TOKEN": "x"})

    def test_forged_workbench_headers_are_not_trusted_by_chat_api(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                # Visitor endpoint ignores forged workbench identity headers.
                r = client.get(
                    "/api/chat/visitor/status",
                    headers={
                        "X-Workbench-User-Id": "a" * 32,
                        "X-Workbench-Role": "admin",
                        "X-Workbench-Actor": "a" * 32,
                        "Origin": ORIGIN,
                    },
                )
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("csrf_token", r.json())
                # Agent endpoint requires internal proxy secret and trusted peer.
                headers = agent_headers()
                bad = dict(headers)
                bad["X-Internal-Proxy-Secret"] = "wrong"
                self.assertEqual(client.get("/api/chat/agent/status", headers=bad).status_code, 403)
                no_secret = {k: v for k, v in headers.items() if k != "X-Internal-Proxy-Secret"}
                self.assertEqual(client.get("/api/chat/agent/status", headers=no_secret).status_code, 403)
                forged = dict(headers)
                forged["X-Workbench-User-Id"] = "not-hex"
                self.assertEqual(client.get("/api/chat/agent/status", headers=forged).status_code, 401)
                operator = agent_headers(role="operator")
                self.assertEqual(client.get("/api/chat/agent/status", headers=operator).status_code, 403)
                # Cookies on agent requests are ignored (Caddy strips them).
                ok = client.get(
                    "/api/chat/agent/status",
                    headers={**headers, "Cookie": "ikarao_workbench=forged-cookie"},
                )
                self.assertEqual(ok.status_code, 200)

    def test_forward_auth_works_without_gmail_configuration(self):
        with tempfile.TemporaryDirectory() as d:
            review_db = Path(d) / "review-history.db"
            users_path = Path(d) / "workbench-users.db"
            store = UserStore(str(users_path))
            store.setup(store.grant_setup(), "test.admin", "Admin Name", "synthetic-pass-123")
            admin = store.users()[0]
            (token, _user), _limited = store.login(
                "test.admin", "synthetic-pass-123", "test"
            )
            self.assertTrue(token)
            app = FastAPI()
            app.include_router(forward_auth.router)
            env = {
                "REVIEW_DB_PATH": str(review_db),
                "WORKBENCH_FORWARD_AUTH_SECRET": "fwd-secret",
                "WORKBENCH_TRUSTED_PROXY_IPS": "testclient,127.0.0.1",
                "WORKBENCH_TRUSTED_INTERNAL_IPS": "testclient,127.0.0.1",
                "CHAT_SERVICE_SECRET": "svc-secret",
                "AGENT_ONLINE_CHAT_ENABLED": "true",
            }
            with patch.dict(os.environ, env, clear=False):
                client = TestClient(app)
                response = client.get(
                    "/internal/auth/workbench-forward",
                    headers={
                        "X-Internal-Proxy-Secret": "fwd-secret",
                        "Cookie": f"ikarao_workbench={token}",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers["X-Workbench-User-Id"], admin["id"])
                self.assertEqual(unquote(response.headers["X-Workbench-Username"]), "test.admin")
                self.assertEqual(unquote(response.headers["X-Workbench-Display-Name"]), "Admin Name")
                self.assertEqual(response.headers["X-Workbench-Role"], "admin")
                self.assertEqual(len(response.headers["X-Workbench-Session-Id"]), 64)
                gate = client.get(
                    "/internal/auth/chat-gate",
                    headers={"X-Chat-Service-Secret": "svc-secret"},
                )
                self.assertEqual(gate.status_code, 200)
                self.assertEqual(gate.json(), {"enabled": True})

    def test_body_limit_returns_413_before_business_logic(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db", CHAT_MAX_BODY_BYTES="65536")
            with chat_client(env) as (app, client, service):
                huge = "x" * 65537
                response = client.post(
                    "/api/chat/visitor/session",
                    headers={"Origin": ORIGIN, "Content-Type": "application/json"},
                    content=('{"pad":"' + huge + '"}').encode(),
                )
                self.assertEqual(response.status_code, 413)
                self.assertEqual(response.json()["code"], "PAYLOAD_TOO_LARGE")
                self.assertEqual(response.headers.get("X-Error-Code"), "PAYLOAD_TOO_LARGE")
                self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), ORIGIN)
                self.assertIn("X-Request-Id", response.headers)
                # Under default limit works.
                small = client.post(
                    "/api/chat/visitor/session",
                    headers={"Origin": ORIGIN},
                    json={},
                )
                self.assertEqual(small.status_code, 200)

    def test_openapi_docs_disabled_and_error_shape(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                for path in ("/openapi.json", "/docs", "/redoc"):
                    self.assertEqual(client.get(path).status_code, 404)
                err = client.get("/api/chat/visitor/conversations/nope")
                self.assertEqual(err.status_code, 401)
                body = err.json()
                self.assertIn("detail", body)
                self.assertIn("code", body)
                self.assertIn("request_id", body)
                self.assertEqual(err.headers.get("X-Error-Code"), body["code"])
                self.assertEqual(err.headers.get("X-Request-Id"), body["request_id"])


if __name__ == "__main__":
    unittest.main()
