"""Workbench rendering, page/API integration, static widget/Caddy checks."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import main, mailboxes
from app import review_routes
import app.workbench_online_chat_routes as wb_chat
from app.workbench_page import render_workbench_html
from app.workbench_users import UserStore
from tests.online_chat_test_support import base_env, chat_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestRenderWorkbenchHtml(unittest.TestCase):
    def test_disabled_has_no_chat_module_and_always_defines_chat_tab(self):
        html = render_workbench_html(online_chat_enabled=False, nonce="nonce-abc")
        self.assertNotIn("/*__FEATURES__*/", html)
        self.assertNotIn("/*__ONLINE_CHAT__*/", html)
        self.assertNotIn("__NONCE__", html)
        self.assertNotIn("const viewState = {", html)
        self.assertNotIn("function init(summary, user)", html)
        self.assertIn("function chatTab(value){ return value === 'online-chat'; }", html)
        self.assertIn("nonce=\"nonce-abc\"", html)

    def test_enabled_injects_online_chat_module_and_replaces_placeholder(self):
        html = render_workbench_html(online_chat_enabled=True, nonce="nonce-xyz")
        self.assertNotIn("/*__ONLINE_CHAT__*/", html)
        self.assertIn("const viewState = {", html)
        self.assertIn("window.workbenchOnlineChat = {", html)
        self.assertIn("/api/chat/agent/bootstrap", html)
        self.assertIn("function chatTab(value){ return value === 'online-chat'; }", html)
        self.assertIn("nonce=\"nonce-xyz\"", html)

    def test_no_nonce_argument_leaves_nonce_placeholder_for_exact_compare(self):
        html = render_workbench_html(online_chat_enabled=False)
        self.assertIn("__NONCE__", html)


class TestWorkbenchRouteDualSwitch(unittest.TestCase):
    def setUp(self):
        wb_chat.reset_gate_cache()
        self.app = FastAPI()
        self.app.include_router(review_routes.router)
        self.client = TestClient(self.app)

    def tearDown(self):
        wb_chat.reset_gate_cache()

    def _render_for(self, agent_enabled, chat_enabled):
        probe = AsyncMock(
            return_value={
                "deploy_enabled": bool(chat_enabled),
                "state": "online" if chat_enabled else "disabled",
                "reason": "",
            }
            if agent_enabled
            else None
        )
        with patch.dict(
            os.environ,
            {
                "AGENT_ONLINE_CHAT_ENABLED": "true" if agent_enabled else "false",
                "CHAT_API_INTERNAL_URL": "http://chat.test",
                "CHAT_SERVICE_SECRET": "svc-secret",
            },
            clear=False,
        ), patch.object(wb_chat, "probe_chat_status", probe):
            response = self.client.get("/workbench")
        self.assertEqual(response.status_code, 200)
        return response.text, probe.await_count

    def test_four_combinations_only_both_enabled_inject_chat_module(self):
        for agent_enabled, chat_enabled in (
            (True, True),
            (True, False),
            (False, True),
            (False, False),
        ):
            with self.subTest(agent=agent_enabled, chat=chat_enabled):
                wb_chat.reset_gate_cache()
                html, calls = self._render_for(agent_enabled, chat_enabled)
                injected = "const viewState = {" in html
                self.assertEqual(injected, agent_enabled and chat_enabled)
                self.assertEqual(calls, 1 if agent_enabled else 0)
                self.assertIn("function chatTab(value){ return value === 'online-chat'; }", html)
                self.assertNotIn("/*__ONLINE_CHAT__*/", html)
                self.assertNotIn("/*__FEATURES__*/", html)

    def test_first_probe_failure_fails_closed_without_module_injection(self):
        with patch.dict(
            os.environ,
            {
                "AGENT_ONLINE_CHAT_ENABLED": "true",
                "CHAT_API_INTERNAL_URL": "http://chat.test",
                "CHAT_SERVICE_SECRET": "svc-secret",
            },
            clear=False,
        ), patch.object(wb_chat, "probe_chat_status", AsyncMock(return_value=None)):
            html = self.client.get("/workbench").text
        self.assertNotIn("const viewState = {", html)
        self.assertIn("function chatTab(value){ return value === 'online-chat'; }", html)


class TestNoGmailWorkbenchPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.review_db = root / "review-history.db"
        self.users_db = root / "workbench-users.db"
        store = UserStore(str(self.users_db))
        store.setup(store.grant_setup(), "admin.qa", "Admin QA", "synthetic-pass-123")
        admin = store.users()[0]
        store.add(admin, "staff.qa", "Staff QA", "synthetic-pass-123", "staff")
        settings = SimpleNamespace(
            operations_db_path=str(root / "operations.db"),
            sqlite_db_path=str(root / "processed.db"),
            state_backend="sqlite",
            support_email="support@ikarao.com",
            llm_provider="deepseek",
            llm_base_url="https://api.deepseek.com",
            gmail_client_id="",
            gmail_client_secret="",
            gmail_refresh_token="",
            cron_shared_secret="synthetic-secret-long-enough-123456",
            worker_enabled=False,
        )
        self.settings_patch = patch.object(main, "_settings", settings)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.env_patch = patch.dict(
            os.environ,
            {
                "REVIEW_DB_PATH": str(self.review_db),
                "AGENT_ONLINE_CHAT_ENABLED": "false",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.select_patch = patch.object(
            mailboxes, "select", side_effect=HTTPException(409, detail="no mailbox")
        )
        self.select_patch.start()
        self.addCleanup(self.select_patch.stop)
        self.client = TestClient(main.app)
        response = self.client.post(
            "/review/connect",
            json={"username": "admin.qa", "password": "synthetic-pass-123"},
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_profile_status_and_colleagues_work_without_gmail_or_mailbox(self):
        profile = self.client.get("/review/profile")
        self.assertEqual(profile.status_code, 200, profile.text)
        data = profile.json()
        self.assertIsNone(data["mailbox"])
        self.assertEqual(data["user"]["username"], "admin.qa")
        self.assertIn("online_chat", data)
        self.assertFalse(data["online_chat"]["enabled"])
        status = self.client.get("/review/status")
        self.assertEqual(status.status_code, 200, status.text)
        status_data = status.json()
        self.assertIsNone(status_data["mailbox"])
        self.assertIn("online_chat", status_data)
        self.assertEqual(status_data["online_chat"]["state"], "disabled")
        colleagues = self.client.get("/review/online-chat/colleagues")
        self.assertEqual(colleagues.status_code, 200, colleagues.text)
        names = {row["name"] for row in colleagues.json()["colleagues"]}
        self.assertEqual(names, {"Admin QA", "Staff QA"})


class TestWidgetStaticAndCaddy(unittest.TestCase):
    WIDGET = PROJECT_ROOT / "app" / "static" / "chat-widget.js"
    ONLINE_CHAT = PROJECT_ROOT / "app" / "static" / "workbench_online_chat.js"
    CADDY = PROJECT_ROOT / "deploy" / "Caddyfile"
    COMPOSE = PROJECT_ROOT / "deploy" / "docker-compose.chat.yml"

    def test_widget_endpoint_content_type_and_security_constraints(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                response = client.get("/widget/ikarao-chat.js")
        self.assertEqual(response.status_code, 200)
        content_type = response.headers.get("content-type", "")
        self.assertTrue(content_type.startswith("application/javascript"), content_type)
        self.assertIn("charset=utf-8", content_type.lower())
        text = response.text
        self.assertEqual(text, self.WIDGET.read_text(encoding="utf-8"))
        self.assertIn("attachShadow({mode:'open'})", text)
        self.assertNotIn("innerHTML", text)
        self.assertIn("credentials:'omit'", text)
        self.assertIn("credentials:'include'", text)
        self.assertIn("withCredentials: true", text)
        self.assertIn("new EventSource(url,{withCredentials: true})", text)
        self.assertIn("closePanel", text)
        self.assertIn("sessionStorage.removeItem('ikarao.chat.open')", text)
        self.assertIn("/api/chat/visitor/status", text)
        self.assertIn("/api/chat/visitor/session", text)
        self.assertIn("after_seq=", text)
        self.assertIn("db_epoch=", text)
        self.assertIn("after_state_ver=", text)
        self.assertIn("message.created", text)
        self.assertIn("conversation.updated", text)
        self.assertIn("resync_required", text)
        self.assertIn("cursor_catchup", text)
        self.assertIn("full_bootstrap", text)
        self.assertIn("state_changed", text)
        self.assertIn("auth_expired", text)
        self.assertIn("45000", text)
        self.assertIn("客服离线，可留言，留言会保存且不会自动发送邮件", text)
        self.assertIn("mailto:support@ikarao.com", text)
        self.assertIn("crypto.randomUUID", text)
        self.assertIn("X-CSRF-Token", text)
        self.assertNotIn("localStorage", text)

    def test_caddyfile_enforces_edge_header_and_path_rules(self):
        text = self.CADDY.read_text(encoding="utf-8")
        chat_start = text.index("chat.ikarao.com {")
        workbench_start = text.index("workbench.ikarao.com {")
        chat_block = text[chat_start:workbench_start]
        wb_block = text[workbench_start:]
        # Chat host: visitor/widget only, agent/internal/review blocked.
        for blocked in (
            "/api/chat/agent",
            "/internal/*",
            "/review/*",
            "/healthz",
            "/ready",
        ):
            self.assertIn(blocked, chat_block)
        self.assertIn("respond @blocked 404", chat_block)
        self.assertIn("reverse_proxy /api/chat/visitor/* chat-api:8090", chat_block)
        self.assertIn("reverse_proxy /widget/* chat-api:8090", chat_block)
        self.assertNotIn("reverse_proxy /api/chat/agent", chat_block)
        # Chat host strips all internal/gateway headers.
        for header in (
            "X-Internal-Proxy-Secret",
            "X-Chat-Service-Secret",
            "X-Cron-Secret",
            "X-Workbench-User-Id",
            "X-Workbench-Actor",
            "X-Mailbox-Id",
            "X-Mailbox-Revision",
        ):
            self.assertIn("request_header -" + header, chat_block)
        self.assertIn("header_up -Authorization", chat_block)
        self.assertIn("header_up -X-Chat-Service-Secret", chat_block)
        self.assertNotIn("flush_interval -1", text)
        # Workbench entry strips cron + gateway identity headers and keeps actor.
        self.assertIn("request_header -X-Cron-Secret", wb_block)
        for header in (
            "X-Internal-Proxy-Secret",
            "X-Chat-Service-Secret",
            "X-Workbench-User-Id",
            "X-Workbench-Session-Id",
        ):
            self.assertIn("request_header -" + header, wb_block)
        self.assertNotIn("request_header -X-Workbench-Actor", wb_block)
        # forward_auth strips XFF and injects the proxy secret.
        self.assertIn("uri /internal/auth/workbench-forward", wb_block)
        self.assertIn("header_up -X-Forwarded-For", wb_block)
        self.assertIn("header_up X-Original-Method {method}", wb_block)
        self.assertIn(
            "header_up X-Internal-Proxy-Secret {$WORKBENCH_FORWARD_AUTH_SECRET}",
            wb_block,
        )
        self.assertIn("copy_headers X-Workbench-User-Id", wb_block)
        # Agent chat reverse proxy strips credentials and actor, injects internal secret.
        agent_proxy = wb_block[wb_block.index("reverse_proxy /api/chat/agent/* chat-api:8090") :]
        for strip in (
            "header_up -Cookie",
            "header_up -Authorization",
            "header_up -X-Cron-Secret",
            "header_up -X-Chat-Service-Secret",
            "header_up -X-Workbench-Actor",
            "header_up -X-Mailbox-Id",
            "header_up -X-Mailbox-Revision",
        ):
            self.assertIn(strip, agent_proxy)
        self.assertIn("header_up X-Internal-Proxy-Secret {$CHAT_INTERNAL_PROXY_SECRET}", agent_proxy)
        for down in (
            "X-Workbench-User-Id",
            "X-Workbench-Username",
            "X-Workbench-Role",
            "X-Workbench-Session-Id",
            "X-Workbench-Session-Issued-At",
            "X-Workbench-Session-Expires",
            "X-Workbench-Display-Name",
        ):
            self.assertIn("header_down -" + down, agent_proxy)

    def test_compose_chat_service_is_isolated_with_static_ip_and_volume(self):
        text = self.COMPOSE.read_text(encoding="utf-8")
        self.assertIn("ikarao-chat-api", text)
        self.assertNotIn("ikarao-agent:", text)
        self.assertIn("scripts/start_chat_container.py", text)
        entrypoint = (
            self.COMPOSE.parent.parent
            / "scripts"
            / "start_chat_container.py"
        ).read_text(encoding="utf-8")
        self.assertIn("--workers", entrypoint)
        self.assertIn("--no-proxy-headers", entrypoint)
        self.assertIn("--no-server-header", entrypoint)
        self.assertIn("ikarao-chat-data:/app/.data", text)
        self.assertIn("ikarao-chat-internal", text)
        self.assertIn("internal: true", text)
        self.assertIn("172.30.10.0/24", text)
        self.assertIn("172.30.10.20", text)
        self.assertIn("chat-api", text)
        self.assertIn("env_file:", text)
        self.assertIn("chat.env", text)
        self.assertNotIn("CHAT_SERVICE_SECRET=", text)

    def test_package_release_includes_deploy_files_and_excludes_secrets(self):
        import scripts.package_release as package_release

        self.assertTrue(
            package_release.included(self.CADDY)
        )
        self.assertTrue(
            package_release.included(self.COMPOSE)
        )
        self.assertFalse(
            package_release.included(PROJECT_ROOT / "deploy" / "chat.env")
        )
        self.assertFalse(
            package_release.included(PROJECT_ROOT / ".env")
        )

    def test_node_syntax_and_close_panel_behavior_when_node_available(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for path in (self.WIDGET, self.ONLINE_CHAT):
            result = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        script = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const context = { console, setTimeout, clearTimeout, AbortController, EventSource: function(){}, fetch: function(){} };
context.window = context;
context.globalThis = context;
vm.createContext(context);
vm.runInContext(code, context);
const proto = context.IkaraoChatWidget.prototype;
let closed = 0;
let aborted = 0;
let removed = 0;
const widget = Object.create(proto);
widget.inFlight = new Set([{ abort(){ aborted += 1; } }]);
widget.es = { close(){ closed += 1; } };
widget.reconnectTimer = setTimeout(function(){}, 10000);
widget.pingTimer = null;
widget.stateRecheckTimer = null;
widget.expanded = true;
widget.reconnectAttempt = 4;
widget.openingPromise = null;
widget.sending = true;
widget.state = 'online';
widget.ui = { panel: { hidden: false }, launcher: { hidden: true }, root: { hidden: false }, degraded: { hidden: true } };
widget.renderState = function(){};
context.sessionStorage = { removeItem(){ removed += 1; } };
proto.closePanel.call(widget);
proto.closePanel.call(widget);
if (closed !== 1) throw new Error('es.close count ' + closed);
if (aborted !== 1) throw new Error('abort count ' + aborted);
if (removed !== 2) throw new Error('sessionStorage remove count ' + removed);
if (widget.es !== null || widget.reconnectTimer !== null || widget.expanded !== false) {
  throw new Error('closePanel did not reset state');
}
if (widget.reconnectAttempt !== 0) throw new Error('reconnectAttempt not reset');
if (!widget.ui.panel.hidden) throw new Error('panel not hidden');
process.stdout.write('CLOSE_PANEL_OK');
"""
        result = subprocess.run(
            [node, "-e", script, str(self.WIDGET)],
            capture_output=True,
            text=True,
            timeout=30,
            input="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLOSE_PANEL_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
