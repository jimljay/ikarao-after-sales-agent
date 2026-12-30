"""Regression tests for Online Chat deployment, security and maintenance.

These tests exercise the real restore/upgrade/gateway/runtime paths.  Where a
real Docker daemon or remote HTTPS endpoint is unavailable they use a small
local behavioural fake that preserves the two-phase Docker network semantics
(IPAMConfig only before start, actual IPAddress after start).
"""
from __future__ import annotations

import asyncio
import copy
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.chat_api import create_app
from app.chat_auth import REVOCATION_GC_AGE_SEC, RateLimiter, enforce_https
from app.chat_config import (
    ChatConfig,
    ChatConfigError,
    EnvironmentIsolationError,
)
from app.chat_db import (
    EXPECTED_INDEX_COUNT,
    ChatDatabaseError,
    acquire_instance_lock,
    connect_db,
    initialize_database,
    validate_database,
)
from app.chat_guardrails import ChatError
from app.chat_hub import ChatHub, StreamLimitError, Sub
from app.chat_service import ChatService
from app.chat_store import create_visitor_session_tx
from app import review_routes
import app.workbench_online_chat_routes as wb_chat
from scripts import chat_db_backup, dev_chat_gateway
from scripts import upgrade_ecs as upgrade
from tests.online_chat_test_support import (
    ORIGIN,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    visitor_headers,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _seed_chat_database(path: Path, *, now: int = 1000) -> dict:
    initialize_database(path, mode="online", now=now)
    conn = connect_db(path, wal=False)
    try:
        session = create_visitor_session_tx(conn, session_ttl_seconds=2592000)
        epoch = conn.execute(
            "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
        ).fetchone()[0]
        return {
            "visitor_id": session["visitor_id"],
            "session_id": session["session_id"],
            "db_epoch": str(epoch),
        }
    finally:
        conn.close()


class TestChatDbBackupRestoreRegressions(unittest.TestCase):
    def test_restore_refuses_when_chat_instance_lock_is_held(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            backup = root / "backup.db"
            seeded = _seed_chat_database(target)
            chat_db_backup.backup_database(target, backup)

            lock = acquire_instance_lock(target)
            try:
                with self.assertRaises(chat_db_backup.ChatBackupError) as ctx:
                    chat_db_backup.restore_database(backup, target)
                self.assertIn("Chat 服务正在运行", str(ctx.exception))
            finally:
                lock.release()

            # Refused restore must not have modified the live database.
            with connect_db(target, wal=False) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                    ).fetchone()[0],
                    seeded["db_epoch"],
                )
            # Releasing the lock allows the same restore to proceed.
            result = chat_db_backup.restore_database(backup, target)
            self.assertNotEqual(result["db_epoch"], seeded["db_epoch"])
            self.assertEqual(result["integrity"], "ok")

    def test_restore_refuses_same_file_and_unknown_or_non_chat_targets(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "source.db"
            backup = root / "backup.db"
            seeded = _seed_chat_database(source)
            chat_db_backup.backup_database(source, backup)

            before = backup.read_bytes()
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.restore_database(backup, backup)
            self.assertEqual(backup.read_bytes(), before)
            with connect_db(backup, wal=False) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                    ).fetchone()[0],
                    seeded["db_epoch"],
                )

            # Unknown SQLite database with unrelated schema.
            unknown = root / "unknown.db"
            conn = sqlite3.connect(unknown)
            try:
                conn.execute("CREATE TABLE unrelated(id INTEGER, value TEXT)")
                conn.execute("INSERT INTO unrelated VALUES (1, 'keep-me')")
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.restore_database(backup, unknown)
            conn = sqlite3.connect(unknown)
            try:
                self.assertEqual(
                    conn.execute("SELECT value FROM unrelated WHERE id=1").fetchone()[0],
                    "keep-me",
                )
            finally:
                conn.close()

            # Non-SQLite garbage target.
            garbage = root / "garbage.db"
            original_bytes = b"this is not a sqlite database" * 8
            garbage.write_bytes(original_bytes)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.restore_database(backup, garbage)
            self.assertEqual(garbage.read_bytes(), original_bytes)

    def test_restore_failure_preserves_old_db_and_uncheckpointed_wal_triple(self):
        for failure_mode in ("replace", "post_replace_validation"):
            with self.subTest(failure_mode=failure_mode):
                with tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    target = root / "online_chat.db"
                    initialize_database(target, mode="online", now=1000)
                    # Keep a writer connection open so the committed marker is
                    # only present in the WAL, not checkpointed into main.
                    writer = connect_db(target, wal=True)
                    old_marker = None
                    try:
                        writer.execute("PRAGMA wal_autocheckpoint=0")
                        old_session = create_visitor_session_tx(
                            writer, session_ttl_seconds=2592000
                        )
                        old_marker = old_session["visitor_id"]
                        old_epoch = writer.execute(
                            "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                        ).fetchone()[0]
                        wal_path = Path(str(target) + "-wal")
                        shm_path = Path(str(target) + "-shm")
                        self.assertTrue(wal_path.is_file())
                        self.assertGreater(wal_path.stat().st_size, 0)
                        self.assertTrue(shm_path.exists())

                        backup_source = root / "backup_source.db"
                        backup_marker = _seed_chat_database(
                            backup_source, now=2000
                        )["visitor_id"]
                        backup_path = root / "backup.db"
                        chat_db_backup.backup_database(
                            backup_source, backup_path
                        )

                        if failure_mode == "replace":
                            real_replace = os.replace

                            def flaky_replace(src, dst):
                                if (
                                    Path(dst) == target
                                    and Path(src).name.startswith(
                                        target.name + ".restore."
                                    )
                                ):
                                    raise OSError("simulated replace failure")
                                return real_replace(src, dst)

                            patcher = patch.object(
                                chat_db_backup.os,
                                "replace",
                                side_effect=flaky_replace,
                            )
                            expected_error = OSError
                        else:
                            calls = {"count": 0}
                            original_validate = chat_db_backup._validate_chat_schema

                            def flaky_validate(conn):
                                calls["count"] += 1
                                if calls["count"] >= 2:
                                    raise chat_db_backup.ChatBackupError(
                                        "simulated post-replace validation failure"
                                    )
                                return original_validate(conn)

                            patcher = patch.object(
                                chat_db_backup,
                                "_validate_chat_schema",
                                side_effect=flaky_validate,
                            )
                            expected_error = chat_db_backup.ChatBackupError

                        with patcher:
                            with self.assertRaises(expected_error):
                                chat_db_backup.restore_database(
                                    backup_path, target
                                )

                        # Original main + WAL + SHM must all be back in place.
                        self.assertTrue(target.is_file())
                        self.assertTrue(wal_path.is_file())
                        self.assertTrue(shm_path.exists())
                        self.assertEqual(
                            list(root.glob(target.name + ".restore.*")), []
                        )
                        self.assertEqual(
                            list(root.glob(target.name + ".bak.*")), []
                        )

                        # The original WAL-committed visitor is readable and
                        # the replacement backup's visitor was not left behind.
                        reader = connect_db(target, wal=False)
                        try:
                            self.assertIsNotNone(
                                reader.execute(
                                    "SELECT id FROM chat_visitors WHERE id=?",
                                    (old_marker,),
                                ).fetchone()
                            )
                            self.assertIsNone(
                                reader.execute(
                                    "SELECT id FROM chat_visitors WHERE id=?",
                                    (backup_marker,),
                                ).fetchone()
                            )
                            self.assertEqual(
                                reader.execute(
                                    "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                                ).fetchone()[0],
                                old_epoch,
                            )
                            self.assertEqual(
                                reader.execute("PRAGMA integrity_check").fetchone()[0],
                                "ok",
                            )
                        finally:
                            reader.close()
                        # The original writer connection still sees its data.
                        self.assertIsNotNone(
                            writer.execute(
                                "SELECT id FROM chat_visitors WHERE id=?",
                                (old_marker,),
                            ).fetchone()
                        )
                    finally:
                        writer.close()

                    # Reopen after both connections are closed to ensure the
                    # restored database file itself is intact.
                    final_conn = connect_db(target, wal=False)
                    try:
                        self.assertIsNotNone(
                            final_conn.execute(
                                "SELECT id FROM chat_visitors WHERE id=?",
                                (old_marker,),
                            ).fetchone()
                        )
                    finally:
                        final_conn.close()

    def test_schema_validator_rejects_swapped_index_with_same_count(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "online_chat.db"
            initialize_database(target, mode="online")
            conn = connect_db(target, wal=False)
            try:
                conn.execute("DROP INDEX uq_chat_active_assignment")
                conn.execute(
                    "CREATE INDEX idx_unrelated_replacement ON chat_visitors(email)"
                )
                conn.commit()
                indexes = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                self.assertEqual(len(indexes), EXPECTED_INDEX_COUNT)
                with self.assertRaises(ChatDatabaseError) as ctx:
                    validate_database(conn)
                self.assertIn("uq_chat_active_assignment", str(ctx.exception))
                self.assertIn("idx_unrelated_replacement", str(ctx.exception))
            finally:
                conn.close()

    def test_schema_validator_rejects_foreign_key_check_violation(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "online_chat.db"
            initialize_database(target, mode="online")
            conn = sqlite3.connect(target)
            try:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute(
                    "INSERT INTO chat_attachments("
                    "id,conversation_id,uploader_type,uploader_id,filename,"
                    "mime_type,size_bytes,created_at"
                    ") VALUES (?,?,?,?,?,?,?,?)",
                    (
                        "att_broken",
                        "conversation-does-not-exist",
                        "visitor",
                        "visitor-1",
                        "proof.png",
                        "image/png",
                        1,
                        1,
                    ),
                )
                conn.commit()
                with self.assertRaises(ChatDatabaseError) as ctx:
                    validate_database(conn)
                self.assertIn("foreign_key_check", str(ctx.exception))
            finally:
                conn.close()

    def test_initialize_database_does_not_chmod_existing_parent_directory(self):
        with tempfile.TemporaryDirectory() as d:
            existing = Path(d) / "existing"
            existing.mkdir()
            os.chmod(existing, 0o755)
            target = existing / "created-parent" / "nested" / "online_chat.db"
            initialize_database(target, mode="online")
            self.assertEqual(os.stat(existing).st_mode & 0o777, 0o755)
            self.assertEqual(
                os.stat(existing / "created-parent").st_mode & 0o777, 0o700
            )
            self.assertEqual(
                os.stat(existing / "created-parent" / "nested").st_mode & 0o777,
                0o700,
            )
            # Re-opening the existing database also must not chmod parents.
            initialize_database(target, mode="online")
            self.assertEqual(os.stat(existing).st_mode & 0o777, 0o755)
            self.assertEqual(
                os.stat(existing / "created-parent").st_mode & 0o777, 0o700
            )
            self.assertEqual(
                os.stat(existing / "created-parent" / "nested").st_mode & 0o777,
                0o700,
            )


def _capture_handler_class():
    from http.server import BaseHTTPRequestHandler

    class CaptureHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _capture(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            self.server.captured.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {
                        key.lower(): value
                        for key, value in self.headers.items()
                    },
                    "body": body,
                }
            )
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _capture
        do_POST = _capture

        def log_message(self, format, *args):  # noqa: A002
            return

    return CaptureHandler


class TestLocalGatewayAndHttpsRegressions(unittest.TestCase):
    def test_gateway_strips_cookies_credentials_and_overwrites_forwarded_headers(self):
        from http.server import ThreadingHTTPServer

        upstream = ThreadingHTTPServer(
            ("127.0.0.1", 0), _capture_handler_class()
        )
        upstream.captured = []
        upstream_thread = threading.Thread(
            target=upstream.serve_forever, daemon=True
        )
        upstream_thread.start()
        gateway = dev_chat_gateway.build_server(
            "127.0.0.1",
            0,
            agent_upstream="http://127.0.0.1:1",
            chat_upstream=f"http://127.0.0.1:{upstream.server_address[1]}",
        )
        gateway_thread = threading.Thread(
            target=gateway.serve_forever, daemon=True
        )
        gateway_thread.start()
        try:
            with patch.dict(
                os.environ, {"DEV_CHAT_GATEWAY_QUIET": "1"}, clear=False
            ):

                def request(path, headers):
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", gateway.server_address[1], timeout=5
                    )
                    try:
                        connection.request("GET", path, headers=headers)
                        response = connection.getresponse()
                        response.read()
                        self.assertEqual(response.status, 200)
                    finally:
                        connection.close()
                    return upstream.captured[-1]

                common = {
                    "Host": "chat.ikarao.com",
                    "Cookie": (
                        "ikarao_workbench=workbench-secret; "
                        "__Host-ikarao_chat_session=chat-secret; "
                        "ikarao_chat_session_dev=dev-secret; "
                        "unrelated_cookie=drop-me"
                    ),
                    "Authorization": "Bearer should-be-stripped",
                    "X-Internal-Proxy-Secret": "leak-proxy",
                    "X-Chat-Service-Secret": "leak-service",
                    "X-Cron-Secret": "leak-cron",
                    "X-Workbench-User-Id": "a" * 32,
                    "X-Forwarded-For": "203.0.113.50",
                    "X-Forwarded-Proto": "https",
                }
                visitor = request("/api/chat/visitor/status", common)
                self.assertEqual(
                    visitor["headers"].get("cookie"),
                    "__Host-ikarao_chat_session=chat-secret; "
                    "ikarao_chat_session_dev=dev-secret",
                )
                self.assertNotIn("ikarao_workbench", visitor["headers"].get("cookie", ""))
                self.assertNotIn("unrelated_cookie", visitor["headers"].get("cookie", ""))
                for stripped in (
                    "authorization",
                    "x-internal-proxy-secret",
                    "x-chat-service-secret",
                    "x-cron-secret",
                    "x-workbench-user-id",
                ):
                    self.assertNotIn(stripped, visitor["headers"])
                self.assertEqual(visitor["headers"].get("x-forwarded-for"), "127.0.0.1")
                self.assertEqual(visitor["headers"].get("x-forwarded-proto"), "http")
                self.assertEqual(visitor["headers"].get("host"), "chat-api:8090")

                # Visitor request carrying only non-chat cookies sends no cookie.
                only_workbench = request(
                    "/api/chat/visitor/status",
                    {
                        **common,
                        "Cookie": "ikarao_workbench=workbench-only; other=drop",
                    },
                )
                self.assertNotIn("cookie", only_workbench["headers"])

                widget = request("/widget/ikarao-chat.js", common)
                self.assertNotIn("cookie", widget["headers"])
                for stripped in (
                    "authorization",
                    "x-internal-proxy-secret",
                    "x-chat-service-secret",
                    "x-cron-secret",
                    "x-workbench-user-id",
                ):
                    self.assertNotIn(stripped, widget["headers"])
                self.assertEqual(widget["headers"].get("x-forwarded-for"), "127.0.0.1")
                self.assertEqual(widget["headers"].get("x-forwarded-proto"), "http")
                self.assertEqual(widget["headers"].get("host"), "chat-api:8090")
        finally:
            gateway.shutdown()
            gateway.server_close()
            gateway_thread.join(timeout=2)
            upstream.shutdown()
            upstream.server_close()
            upstream_thread.join(timeout=2)

    def test_enforce_https_only_skips_for_insecure_local_config_on_loopback(self):
        def scope(peer="127.0.0.1", *, scheme="http", proto=None):
            headers = []
            if proto is not None:
                headers.append((b"x-forwarded-proto", proto.encode()))
            return {
                "type": "http",
                "scheme": scheme,
                "client": (peer, 12345),
                "headers": headers,
            }

        # insecure_local_active requires all three switches.
        self.assertTrue(
            ChatConfig(
                allow_insecure_local=True,
                cookie_secure=False,
                require_https=False,
            ).insecure_local_active
        )
        for kwargs in (
            {
                "allow_insecure_local": False,
                "cookie_secure": False,
                "require_https": False,
            },
            {
                "allow_insecure_local": True,
                "cookie_secure": True,
                "require_https": False,
            },
            {
                "allow_insecure_local": True,
                "cookie_secure": False,
                "require_https": True,
            },
        ):
            with self.subTest(partial=kwargs):
                self.assertFalse(ChatConfig(**kwargs).insecure_local_active)

        local_config = ChatConfig(
            allow_insecure_local=True,
            cookie_secure=False,
            require_https=False,
        ).validate()
        for peer in ("127.0.0.1", "::1", "testclient", "localhost"):
            with self.subTest(loopback=peer):
                self.assertFalse(
                    enforce_https(
                        scope(peer, proto="http"), local_config
                    )
                )
                self.assertFalse(
                    enforce_https(
                        scope(peer, scheme="https", proto="https"), local_config
                    )
                )
        for peer in ("203.0.113.10", "172.30.10.2"):
            with self.subTest(non_loopback=peer):
                with self.assertRaises(ChatError) as ctx:
                    enforce_https(
                        scope(peer, scheme="https", proto="https"), local_config
                    )
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(ctx.exception.code, "HTTPS_REQUIRED")

        # Even a raw/unvalidated partial combination must not silently skip
        # HTTPS: only insecure_local_active + loopback may skip.
        for kwargs in (
            {
                "allow_insecure_local": False,
                "cookie_secure": False,
                "require_https": False,
            },
            {
                "allow_insecure_local": True,
                "cookie_secure": True,
                "require_https": False,
            },
            {
                "allow_insecure_local": True,
                "cookie_secure": False,
                "require_https": True,
            },
        ):
            partial_config = ChatConfig(**kwargs)
            self.assertFalse(partial_config.insecure_local_active)
            for bad_scope in (
                scope("127.0.0.1", scheme="http"),
                scope("127.0.0.1", scheme="http", proto="http"),
                scope("203.0.113.10", scheme="http", proto="http"),
            ):
                with self.assertRaises(ChatError) as ctx:
                    enforce_https(bad_scope, partial_config)
                self.assertEqual(ctx.exception.code, "HTTPS_REQUIRED")
            self.assertTrue(
                enforce_https(
                    scope("203.0.113.10", scheme="https", proto="https"),
                    partial_config,
                )
            )

        # A production-style config enforces HTTPS even on loopback.
        production = ChatConfig(
            allow_insecure_local=False,
            cookie_secure=True,
            require_https=True,
        ).validate()
        self.assertFalse(production.insecure_local_active)
        self.assertTrue(
            enforce_https(
                scope("127.0.0.1", scheme="https", proto="https"), production
            )
        )
        for bad_scope in (
            scope("127.0.0.1", scheme="http"),
            scope("127.0.0.1", scheme="http", proto="http"),
            scope("203.0.113.10", scheme="http", proto="http"),
        ):
            with self.assertRaises(ChatError) as ctx:
                enforce_https(bad_scope, production)
            self.assertEqual(ctx.exception.code, "HTTPS_REQUIRED")

        # Partial insecure combinations are rejected by ChatConfig.from_env.
        with tempfile.TemporaryDirectory() as d:
            valid = base_env(Path(d) / "online_chat.db")
            for overrides in (
                {
                    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "true",
                    "CHAT_COOKIE_SECURE": "false",
                    "CHAT_REQUIRE_HTTPS": "true",
                },
                {
                    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "true",
                    "CHAT_COOKIE_SECURE": "true",
                    "CHAT_REQUIRE_HTTPS": "false",
                },
                {
                    "ONLINE_CHAT_ALLOW_INSECURE_LOCAL": "false",
                    "CHAT_COOKIE_SECURE": "false",
                    "CHAT_REQUIRE_HTTPS": "false",
                },
            ):
                with self.subTest(from_env=overrides):
                    with self.assertRaises(ChatConfigError):
                        ChatConfig.from_env({**valid, **overrides})


async def _asgi_request(
    app,
    method: str,
    path: str,
    *,
    headers: dict | None = None,
    body: bytes = b"",
    query_string: bytes = b"",
    client: tuple[str, int] = ("testclient", 50000),
):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query_string,
        "root_path": "",
        "headers": [
            (key.lower().encode("latin1"), str(value).encode("latin1"))
            for key, value in (headers or {}).items()
        ],
        "client": client,
        "server": ("testserver", 80),
        "state": {},
    }
    messages = []
    sent_request = {"done": False}

    async def receive():
        if not sent_request["done"]:
            sent_request["done"] = True
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    await asyncio.wait_for(app(scope, receive, send), timeout=5.0)
    start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    payload = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    response_headers = {
        key.decode("latin1").lower(): value.decode("latin1")
        for key, value in start.get("headers", [])
    }
    return start["status"], response_headers, payload


class TestStreamsRateLimitsAndMaintenanceRegressions(unittest.TestCase):
    def test_agent_connections_ignore_visitor_ip_limit_while_quotas_enforced(self):
        async def scenario():
            config = ChatConfig.from_env(
                base_env(Path(tempfile.gettempdir()) / "unused-chat.db")
            )
            hub = ChatHub()
            hub.configure(config)

            async def send(message):
                return None

            proxy_ip = "172.30.10.2"
            agent_subs = []
            for index in range(21):
                sub = Sub(
                    send,
                    kind="agent",
                    user_id=f"user-{index:02d}",
                    session_id=f"session-{index:02d}",
                    client_ip=proxy_ip,
                )
                hub.register(sub)
                agent_subs.append(sub)
            self.assertEqual(hub.agent_total, 21)
            self.assertEqual(hub.per_ip, {})
            self.assertTrue(all(count == 1 for count in hub.per_agent.values()))

            # Per-agent quota (3) still applies to the same user.
            for extra in range(2):
                sub = Sub(
                    send,
                    kind="agent",
                    user_id="user-00",
                    session_id=f"extra-session-{extra}",
                    client_ip=proxy_ip,
                )
                hub.register(sub)
                agent_subs.append(sub)
            self.assertEqual(hub.per_agent["user-00"], 3)
            self.assertEqual(hub.agent_total, 23)
            with self.assertRaises(StreamLimitError) as ctx:
                hub.register(
                    Sub(
                        send,
                        kind="agent",
                        user_id="user-00",
                        session_id="over-quota",
                        client_ip=proxy_ip,
                    )
                )
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertEqual(ctx.exception.code, "STREAM_LIMIT")
            self.assertEqual(hub.agent_total, 23)
            self.assertEqual(hub.per_agent["user-00"], 3)

            # Global agent quota (64 default) still applies.
            for index in range(21, 62):
                sub = Sub(
                    send,
                    kind="agent",
                    user_id=f"user-{index:02d}",
                    session_id=f"session-{index:02d}",
                    client_ip=proxy_ip,
                )
                hub.register(sub)
                agent_subs.append(sub)
            self.assertEqual(hub.agent_total, config.max_agent_streams)
            with self.assertRaises(StreamLimitError) as ctx:
                hub.register(
                    Sub(
                        send,
                        kind="agent",
                        user_id="user-99",
                        session_id="global-over",
                        client_ip=proxy_ip,
                    )
                )
            self.assertIn("全局客服", str(ctx.exception))
            self.assertEqual(hub.agent_total, config.max_agent_streams)

            # Visitor per-IP 20 quota remains enforced and counters stay isolated.
            per_agent_before = dict(hub.per_agent)
            visitor_subs = []
            for index in range(20):
                sub = Sub(
                    send,
                    kind="visitor",
                    session_id=f"visitor-session-{index:02d}",
                    client_ip=proxy_ip,
                )
                hub.register(sub)
                visitor_subs.append(sub)
            self.assertEqual(hub.visitor_total, 20)
            self.assertEqual(hub.per_ip[proxy_ip], 20)
            self.assertEqual(hub.agent_total, config.max_agent_streams)
            self.assertEqual(hub.per_agent, per_agent_before)
            with self.assertRaises(StreamLimitError) as ctx:
                hub.register(
                    Sub(
                        send,
                        kind="visitor",
                        session_id="visitor-session-over",
                        client_ip=proxy_ip,
                    )
                )
            self.assertIn("IP", str(ctx.exception))
            self.assertEqual(hub.visitor_total, 20)
            self.assertEqual(hub.per_ip[proxy_ip], 20)
            hub.unregister(visitor_subs[0])
            self.assertEqual(hub.visitor_total, 19)
            self.assertEqual(hub.per_ip[proxy_ip], 19)
            self.assertEqual(hub.agent_total, config.max_agent_streams)
            self.assertEqual(hub.per_agent, per_agent_before)

        asyncio.run(scenario())

    def test_visitor_cursor_and_seq_above_max_return_422(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                session = create_visitor(client)
                conv = create_conversation(client, session["csrf_token"])
                cid = conv["conversation"]["id"]
                epoch = conv["db_epoch"]
                huge = 2**62 + 1
                cases = [
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}?before_public_seq={huge}",
                        {"headers": {"Origin": ORIGIN}},
                    ),
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}?snapshot_public_seq={huge}",
                        {"headers": {"Origin": ORIGIN}},
                    ),
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}/messages?after_seq={huge}&db_epoch={epoch}",
                        {"headers": {"Origin": ORIGIN}},
                    ),
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}/events?after_seq={huge}&db_epoch={epoch}&after_state_ver=0",
                        {"headers": {"Origin": ORIGIN}},
                    ),
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}/events?after_seq=0&db_epoch={epoch}&after_state_ver={huge}",
                        {"headers": {"Origin": ORIGIN}},
                    ),
                    (
                        "POST",
                        f"/api/chat/visitor/conversations/{cid}/read",
                        {
                            "headers": visitor_headers(session["csrf_token"]),
                            "json": {"last_public_seq": huge},
                        },
                    ),
                    (
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}/events?after_seq=0&db_epoch={epoch}&after_state_ver=0",
                        {
                            "headers": {
                                "Origin": ORIGIN,
                                "Last-Event-ID": str(huge),
                            }
                        },
                    ),
                ]
                for method, path, kwargs in cases:
                    with self.subTest(path=path, method=method):
                        if "json" in kwargs:
                            response = client.request(
                                method,
                                path,
                                headers=kwargs["headers"],
                                json=kwargs["json"],
                            )
                        else:
                            response = client.request(
                                method, path, headers=kwargs["headers"]
                            )
                        self.assertEqual(response.status_code, 422, response.text)
                        self.assertEqual(
                            response.json().get("code"), "VALIDATION_ERROR"
                        )

    def test_startup_failure_503_and_unhandled_exception_500_keep_cors_no_store(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            async def scenario():
                fail_env = base_env(root / "fail-startup.db")
                failing_service = ChatService(ChatConfig.from_env(fail_env))

                async def fail_start():
                    raise RuntimeError("simulated startup failure")

                failing_service.start = fail_start
                failing_app = create_app(
                    env=fail_env, service=failing_service
                )
                status, headers, payload = await _asgi_request(
                    failing_app,
                    "GET",
                    "/api/chat/visitor/status",
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(status, 503)
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual(
                    headers.get("access-control-allow-origin"), ORIGIN
                )
                self.assertEqual(
                    headers.get("access-control-allow-credentials"), "true"
                )
                self.assertIn("origin", headers.get("vary", "").lower())
                self.assertEqual(
                    json.loads(payload).get("code"), "CHAT_UNAVAILABLE"
                )

                boom_env = base_env(root / "boom.db")
                app = create_app(env=boom_env)

                @app.get("/api/chat/visitor/__boom")
                async def boom():
                    raise RuntimeError("simulated unhandled route error")

                status, headers, payload = await _asgi_request(
                    app,
                    "GET",
                    "/api/chat/visitor/__boom",
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(status, 500)
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual(
                    headers.get("access-control-allow-origin"), ORIGIN
                )
                self.assertEqual(
                    headers.get("access-control-allow-credentials"), "true"
                )
                self.assertIn("origin", headers.get("vary", "").lower())
                self.assertEqual(
                    json.loads(payload).get("code"), "INTERNAL_ERROR"
                )
                service = getattr(app.state, "chat_service", None)
                if service is not None:
                    await service.stop()

            asyncio.run(scenario())

    def test_rate_limiter_prune_removes_expired_buckets_and_keys(self):
        limiter = RateLimiter()
        self.assertTrue(limiter.allow("short", 2, 10, now=100)[0])
        self.assertTrue(limiter.allow("long", 2, 100, now=100)[0])
        self.assertTrue(limiter.allow("fresh", 2, 100, now=200)[0])
        self.assertEqual(limiter.prune(now=105), 0)
        self.assertEqual(limiter.prune(now=111), 1)
        self.assertEqual(
            {key[0] for key in limiter._buckets}, {"long", "fresh"}
        )
        self.assertEqual(limiter.prune(now=400), 2)
        self.assertEqual(limiter._buckets, {})

        # max_keys eviction first prunes expired buckets instead of active ones.
        small = RateLimiter(max_keys=2)
        self.assertTrue(small.allow("expired", 2, 5, now=1)[0])
        self.assertTrue(small.allow("active", 2, 100, now=100)[0])
        self.assertTrue(small.allow("new", 2, 100, now=101)[0])
        self.assertEqual(
            {key[0] for key in small._buckets}, {"active", "new"}
        )

    def test_service_maintenance_loop_invokes_prune_purge_and_revocation_gc(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d:
                env = base_env(
                    Path(d) / "online_chat.db",
                    CHAT_API_ONLINE_CHAT_ENABLED="false",
                    CHAT_MAINTENANCE_INTERVAL_SEC="0.01",
                )
                service = ChatService(ChatConfig.from_env(env))
                calls = []
                original_prune = service.limiter.prune

                def prune_spy(*args, **kwargs):
                    calls.append("prune")
                    return original_prune(*args, **kwargs)

                service.limiter.prune = prune_spy
                original_purge = service.purge_expired_events

                async def purge_spy(*args, **kwargs):
                    calls.append("purge")
                    return await original_purge(*args, **kwargs)

                service.purge_expired_events = purge_spy
                original_gc = service.gc_revocations

                def gc_spy(*args, **kwargs):
                    calls.append("gc")
                    return original_gc(*args, **kwargs)

                service.gc_revocations = gc_spy
                await service.start()
                try:
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if all(
                            calls.count(name) >= 2
                            for name in ("prune", "purge", "gc")
                        ):
                            break
                        await asyncio.sleep(0.01)
                    for name in ("prune", "purge", "gc"):
                        self.assertGreaterEqual(
                            calls.count(name),
                            2,
                            f"maintenance loop did not invoke {name}: {calls}",
                        )
                finally:
                    await service.stop()

        asyncio.run(scenario())

    def test_gc_revocations_protects_pending_write_task_session_and_user(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as d:
                env = base_env(
                    Path(d) / "online_chat.db",
                    CHAT_API_ONLINE_CHAT_ENABLED="false",
                    CHAT_WRITE_QUEUE_MAXSIZE="10",
                )
                service = ChatService(ChatConfig.from_env(env))
                await service.start()
                started = threading.Event()
                release = threading.Event()
                pending = None
                try:
                    def blocker(conn):
                        started.set()
                        release.wait(2.0)
                        return {"ok": True}

                    pending = asyncio.create_task(
                        service.submit_write(
                            blocker,
                            session_ids=("sess-pending",),
                            user_ids=("user-pending",),
                        )
                    )
                    self.assertTrue(
                        await asyncio.to_thread(started.wait, 1.0)
                    )
                    self.assertTrue(service._pending_write_tasks)

                    old = 100.0
                    service.revocations.record_revoked_session(
                        "sess-pending", old
                    )
                    service.revocations.record_revoked_session(
                        "sess-stale", old
                    )
                    service.revocations.record_revoked_user_before(
                        "user-pending", old
                    )
                    service.revocations.record_revoked_user_before(
                        "user-stale", old
                    )
                    service.gc_revocations(
                        now=old + REVOCATION_GC_AGE_SEC + 10.0
                    )
                    snapshot = service.revocations.snapshot()
                    self.assertEqual(
                        snapshot["revoked_sessions"],
                        {"sess-pending": old},
                    )
                    self.assertEqual(
                        snapshot["revoked_user_before"],
                        {"user-pending": old},
                    )
                finally:
                    release.set()
                    if pending is not None:
                        try:
                            await asyncio.wait_for(pending, timeout=2.0)
                        except Exception:
                            pass
                    await service.stop()

        asyncio.run(scenario())


class _FakeHttpsResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getheaders(self):
        return []


class UpgradeDockerHarness:
    """Behavioural Docker/network fake with real two-phase container network states."""

    def __init__(
        self,
        testcase: unittest.TestCase,
        *,
        enabled: bool = True,
        old_internal_ip: str = "172.30.10.11",
        chat_env_overrides: dict | None = None,
        include_chat_env_file: bool = False,
        reset_gate_on_production_start: bool = False,
        inject_candidate_production_alias: bool = False,
        fail_protected_https: bool = False,
    ):
        self.tc = testcase
        self.enabled = enabled
        self.old_internal_ip = old_internal_ip
        self.chat_env_overrides = dict(chat_env_overrides or {})
        self.include_chat_env_file = include_chat_env_file
        self.reset_gate_on_production_start = reset_gate_on_production_start
        self.inject_candidate_production_alias = inject_candidate_production_alias
        self.fail_protected_https = fail_protected_https
        self.chat_service = None
        self.exec_requests = []
        self.candidate_image = "sha256:" + "1" * 64
        self.old_version = "1.7.11"
        self.candidate_version = "1.8.0"
        self.events = []
        self.network_calls = []
        self.exec_calls = []
        self.creations = []
        self.probe_calls = []
        self.validation_calls = []
        self.protected_calls = []
        self.fail_probe_path = None
        self.fail_probe_only_for_ip = None
        self.fail_probe_remaining = None
        self.fail_probe_status = 503
        self.fail_staged_ready = False
        self.rows = {}
        self.internal_requests = []
        self.chat_app = None
        self._patches = []

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.volume = self.root / "data"
        self.volume.mkdir()
        self.chat_volume = self.root / "chat-data"
        self.chat_volume.mkdir()
        self.backup = self.root / "backup"
        self._setup_rows()
        self._setup_chat_service()
        self._start_patches()
        return self

    def __exit__(self, exc_type, exc, tb):
        for item in reversed(self._patches):
            item.stop()
        self._patches = []
        self.tmp.cleanup()
        return False

    def _setup_rows(self):
        agent_env = {
            "CRON_SHARED_SECRET": "synthetic",
            "MAIL_SYNC_ENABLED": "false",
        }
        if self.enabled:
            agent_env.update(
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "true",
                    "WORKBENCH_FORWARD_AUTH_SECRET": "forward-secret",
                    "CHAT_SERVICE_SECRET": "service-secret",
                    "WORKBENCH_TRUSTED_PROXY_IPS": "172.30.10.2",
                    "WORKBENCH_TRUSTED_INTERNAL_IPS": "172.30.10.20",
                }
            )
        self.good_chat_env = {
            "CHAT_API_ONLINE_CHAT_ENABLED": "true",
            "CHAT_SERVICE_SECRET": "service-secret",
            "CHAT_INTERNAL_PROXY_SECRET": "internal-secret",
            "CHAT_TRUSTED_PROXY_IPS": "172.30.10.2",
            "CHAT_TRUSTED_INTERNAL_IPS": "172.30.10.10,172.30.10.11",
        }
        live_chat_env = dict(self.good_chat_env)
        live_chat_env.update(self.chat_env_overrides)
        old_networks = {"bridge": {}}
        if self.enabled:
            old_networks[upgrade.INTERNAL_NETWORK] = {
                "IPAddress": self.old_internal_ip,
                "IPAMConfig": {"IPv4Address": self.old_internal_ip},
                "Aliases": [upgrade.AGENT_ALIAS],
            }
        old_ports = {
            "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8081"}]
        }
        self.old = {
            "Id": "old",
            "Name": "/ikarao-agent",
            "State": {"Running": True},
            "Image": "sha256:" + "0" * 64,
            "Config": {
                "Env": [f"{key}={value}" for key, value in agent_env.items()],
                "Cmd": ["work"],
                "Labels": {},
            },
            "HostConfig": {
                "RestartPolicy": {"Name": "always"},
                "NetworkMode": "bridge",
                "PortBindings": copy.deepcopy(old_ports),
            },
            "Mounts": [
                {
                    "Source": str(self.volume),
                    "Destination": "/app/.data",
                    "Type": "bind",
                    "RW": True,
                }
            ],
            "NetworkSettings": {"Networks": old_networks, "Ports": {}},
            "_published_ports": {"8081": "8080/tcp"},
        }
        self.rows = {"old": self.old}
        self.network = {
            "Name": upgrade.INTERNAL_NETWORK,
            "Internal": True,
            "IPAM": {"Config": [{"Subnet": upgrade.INTERNAL_SUBNET}]},
        }
        if self.enabled:
            self.rows["caddy"] = {
                "Id": "caddy",
                "Name": "/ikarao-caddy",
                "State": {"Running": True},
                "Image": "caddy:2",
                "Config": {
                    "Env": [],
                    "Cmd": ["caddy", "run"],
                    "Labels": {"com.docker.compose.service": "caddy"},
                },
                "HostConfig": {
                    "RestartPolicy": {"Name": "unless-stopped"},
                    "NetworkMode": upgrade.INTERNAL_NETWORK,
                    "PortBindings": {},
                },
                "Mounts": [],
                "NetworkSettings": {
                    "Networks": {
                        upgrade.INTERNAL_NETWORK: {
                            "IPAddress": upgrade.CADDY_IP,
                            "IPAMConfig": {"IPv4Address": upgrade.CADDY_IP},
                            "Aliases": ["caddy"],
                        }
                    },
                    "Ports": {},
                },
                "_published_ports": {},
            }
            self.network["Containers"] = {
                "caddy": {
                    "Name": "ikarao-caddy",
                    "IPv4Address": upgrade.CADDY_IP + "/24",
                }
            }
            self.rows["chat"] = {
                "Id": "chat",
                "Name": "/ikarao-chat-api",
                "State": {"Running": True},
                "Image": "sha256:" + "c" * 64,
                "Config": {
                    "Env": [
                        f"{key}={value}"
                        for key, value in live_chat_env.items()
                    ],
                    "Labels": {},
                    "ExposedPorts": {"8090/tcp": {}},
                    "Cmd": [],
                },
                "HostConfig": {
                    "RestartPolicy": {"Name": "unless-stopped"},
                    "NetworkMode": upgrade.INTERNAL_NETWORK,
                    "PortBindings": {},
                },
                "Mounts": [
                    {
                        "Source": str(self.chat_volume),
                        "Destination": "/app/.data",
                        "Type": "volume",
                        "Name": upgrade.CHAT_VOLUME,
                        "RW": True,
                    }
                ],
                "NetworkSettings": {
                    "Networks": {
                        upgrade.INTERNAL_NETWORK: {
                            "IPAddress": upgrade.CHAT_IP,
                            "IPAMConfig": {"IPv4Address": upgrade.CHAT_IP},
                            "Aliases": ["chat-api"],
                        }
                    },
                    "Ports": {},
                },
                "_published_ports": {},
            }
        if self.include_chat_env_file:
            self.chat_env_file = self.root / "good-chat.env"
            self.chat_env_file.write_text(
                "".join(
                    f"{key}={value}\n"
                    for key, value in self.good_chat_env.items()
                ),
                encoding="utf-8",
            )

    def _setup_chat_service(self):
        if not self.enabled:
            return
        live_chat_env = dict(self.good_chat_env)
        live_chat_env.update(self.chat_env_overrides)
        service_env = dict(live_chat_env)
        service_env.setdefault("CHAT_AGENT_INTERNAL_URL", "http://ikarao-agent:8080")
        env = base_env(self.chat_volume / "online_chat.db", **service_env)
        config = ChatConfig.from_env(env)
        initialize_database(config.online_chat_db_path, mode="online")
        service = ChatService(config)
        self.chat_service = service
        # Internal route tests drive the real FastAPI app directly.  Mark the
        # already-initialized service started so middleware does not trigger
        # the startup gate refresh side effect behind the harness's back.
        service._started = True
        self.chat_app = create_app(config=config, service=service)

        async def fake_chat_gate(probe_url=None):
            target = probe_url or service.config.agent_internal_url
            parsed = urlsplit(target)
            row = self._resolve_host(
                parsed.hostname, self.rows.get("chat") or self.rows.get("old")
            )
            if row is None or not row["State"]["Running"]:
                raise ChatError(503, "UPSTREAM_UNAVAILABLE", "agent unreachable")
            return self._env_dict(row).get("AGENT_ONLINE_CHAT_ENABLED") == "true"

        service.workbench.chat_gate = fake_chat_gate

    def _start_patches(self):
        argv = [
            "upgrade",
            "--domain",
            "fake.invalid",
            "--image",
            "fake",
            "--backup-dir",
            str(self.backup),
        ]
        if self.include_chat_env_file:
            argv += ["--chat-env-file", str(self.chat_env_file)]
        self._orig_prestart = upgrade.verify_agent_internal_network_prestart
        self._orig_running = upgrade.verify_agent_internal_network_running
        self._patches = [
            patch.object(upgrade, "CURRENT", self.root / "current"),
            patch.object(upgrade, "docker", self.docker),
            patch.object(upgrade, "protected_https", self.protected_https),
            patch.object(upgrade, "probe", self.probe),
            patch.object(
                upgrade,
                "verify_recognition",
                return_value=self.candidate_image,
            ),
            patch.object(
                upgrade,
                "verify_agent_internal_network_prestart",
                self._record_prestart,
            ),
            patch.object(
                upgrade,
                "verify_agent_internal_network_running",
                self._record_running,
            ),
            patch.object(upgrade.time, "sleep", lambda *a, **k: None),
            patch.object(upgrade.subprocess, "run", self.run_local),
            patch.object(
                upgrade.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=20 * 1024**3),
            ),
            patch.object(sys, "argv", argv),
        ]
        for item in self._patches:
            item.start()

    def _lookup(self, name):
        for row in self.rows.values():
            if name in (row["Id"], row["Name"].lstrip("/")):
                return row
        raise subprocess.CalledProcessError(1, ["docker", "inspect", name])

    @staticmethod
    def _env_dict(row):
        result = {}
        for entry in (row.get("Config") or {}).get("Env") or []:
            if isinstance(entry, str) and "=" in entry:
                key, value = entry.split("=", 1)
                result[key] = value
        return result

    @staticmethod
    def _endpoint(row, network=upgrade.INTERNAL_NETWORK):
        return (
            ((row.get("NetworkSettings") or {}).get("Networks") or {})
            .get(network)
        )

    def _snapshot_endpoint(self, event, row):
        endpoint = self._endpoint(row) or {}
        self.events.append(
            (
                event,
                row["Id"],
                (endpoint.get("IPAMConfig") or {}).get("IPv4Address", ""),
                endpoint.get("IPAddress", ""),
                list(endpoint.get("Aliases") or []),
                bool(row["State"]["Running"]),
            )
        )

    def _record_prestart(self, container_id, expected_ip, alias=upgrade.AGENT_ALIAS):
        row = self._lookup(container_id)
        endpoint = self._endpoint(row) or {}
        self.validation_calls.append(
            (
                "prestart",
                row["Id"],
                expected_ip,
                alias,
                (endpoint.get("IPAMConfig") or {}).get("IPv4Address", ""),
                endpoint.get("IPAddress", ""),
                bool(row["State"]["Running"]),
            )
        )
        return self._orig_prestart(container_id, expected_ip, alias=alias)

    def _record_running(self, container_id, expected_ip, alias=upgrade.AGENT_ALIAS):
        row = self._lookup(container_id)
        endpoint = self._endpoint(row) or {}
        self.validation_calls.append(
            (
                "running",
                row["Id"],
                expected_ip,
                alias,
                (endpoint.get("IPAMConfig") or {}).get("IPv4Address", ""),
                endpoint.get("IPAddress", ""),
                bool(row["State"]["Running"]),
            )
        )
        return self._orig_running(container_id, expected_ip, alias=alias)

    def protected_https(self, domain, secret, expected_online_chat_enabled=False):
        self.protected_calls.append(
            (domain, secret, bool(expected_online_chat_enabled))
        )
        self.events.append(
            ("protected_https", bool(expected_online_chat_enabled))
        )
        if self.fail_protected_https:
            raise RuntimeError("simulated protected_https failure")

    def probe(self, path):
        port = upgrade.PROBE_PORT
        row = self._find_probe_container(port)
        self.probe_calls.append(
            (path, port, row["Id"] if row else None)
        )
        self.events.append(
            ("probe", path, port, row["Id"] if row else None)
        )
        if row is None:
            raise OSError(f"no running container published port {port}")
        is_staged = (
            ((row.get("Config") or {}).get("Labels") or {}).get(
                "ikarao.upgrade.role"
            )
            == "candidate"
        )
        if self.fail_staged_ready and is_staged and path == "healthz":
            return {
                "status": "degraded",
                "version": "0.0.0",
            }
        version = (
            self.old_version if row["Id"] == "old" else self.candidate_version
        )
        if path == "healthz":
            return {"status": "ok", "version": version}
        return {
            "status": "ready",
            "checks": {
                key: True
                for key in ("worker", "queue", "databases", "disk", "sync")
            },
        }

    def _find_probe_container(self, port):
        for row in self.rows.values():
            if not row["State"]["Running"]:
                continue
            if str(port) in (row.get("_published_ports") or {}):
                return row
        return None

    def run_local(self, cmd, **kwargs):
        if cmd and cmd[0] == "tar" and "-czf" in cmd:
            (self.backup / "private-data.tar.gz").write_bytes(b"synthetic")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    @staticmethod
    def _parse_port_spec(spec):
        protocol_suffix = ""
        if "/" in spec:
            spec, protocol_suffix = spec.split("/", 1)
            protocol_suffix = "/" + protocol_suffix
        if spec.startswith("["):
            host_ip, rest = spec[1:].split("]", 1)
            rest = rest.lstrip(":")
            host_port, container_port = rest.split(":", 1)
        else:
            parts = spec.split(":")
            if len(parts) == 3:
                host_ip, host_port, container_port = parts
            elif len(parts) == 2:
                host_ip = ""
                host_port, container_port = parts
            else:
                raise AssertionError(f"unexpected port spec {spec}")
        return host_ip, host_port, container_port + protocol_suffix

    @staticmethod
    def _parse_mount_spec(spec):
        mount = {"RW": True}
        for part in spec.split(","):
            key, _, value = part.partition("=")
            if key == "type":
                mount["Type"] = value
            elif key == "source":
                mount["Source"] = value
                if mount.get("Type") == "volume":
                    mount["Name"] = value
            elif key == "target":
                mount["Destination"] = value
            elif key == "readonly":
                mount["RW"] = False
        return mount

    def _create_container(self, args):
        name = None
        env_file = None
        labels = {}
        ports = []
        mounts = []
        network_name = None
        restart_policy = "always"
        index = 0
        image = None
        cmd = []
        value_options = {
            "--name",
            "--env-file",
            "--restart",
            "--label",
            "--log-opt",
            "--network",
            "--mount",
            "-p",
        }
        while index < len(args):
            token = args[index]
            if token in value_options:
                value = args[index + 1]
                index += 2
                if token == "--name":
                    name = value
                elif token == "--env-file":
                    env_file = value
                elif token == "--restart":
                    restart_policy = value
                elif token == "--label":
                    key, _, label_value = value.partition("=")
                    labels[key] = label_value
                elif token == "--network":
                    network_name = value
                elif token == "--mount":
                    mounts.append(self._parse_mount_spec(value))
                elif token == "-p":
                    ports.append(value)
                continue
            if token.startswith("-"):
                raise AssertionError(
                    f"unexpected docker create option {token}"
                )
            image = token
            cmd = list(args[index + 1 :])
            break
        if name is None or image is None:
            raise AssertionError(f"incomplete docker create args: {args}")
        for row in self.rows.values():
            if row["Name"].lstrip("/") == name:
                raise subprocess.CalledProcessError(
                    1, ["docker", "create", name]
                )
        env_entries = []
        if env_file:
            for line in Path(env_file).read_text(encoding="utf-8").splitlines():
                if line and "=" in line:
                    env_entries.append(line)
        container_id = f"new-{len(self.creations) + 1}"
        published_ports = {}
        for spec in ports:
            _host_ip, host_port, container_port = self._parse_port_spec(spec)
            published_ports[str(host_port)] = container_port
        row = {
            "Id": container_id,
            "Name": "/" + name,
            "State": {"Running": False},
            "Image": self.candidate_image,
            "Config": {
                "Env": env_entries,
                "Cmd": cmd,
                "Labels": labels,
            },
            "HostConfig": {
                "RestartPolicy": {"Name": restart_policy},
                "NetworkMode": network_name or "bridge",
                "PortBindings": {},
            },
            "Mounts": mounts,
            "NetworkSettings": {
                "Networks": {network_name or "bridge": {}},
                "Ports": {},
            },
            "_published_ports": published_ports,
        }
        self.rows[container_id] = row
        self.creations.append(
            {
                "name": name,
                "id": container_id,
                "ports": list(ports),
                "args": list(args),
                "labels": dict(labels),
            }
        )
        self.events.append(("create", name, container_id, tuple(ports)))
        return SimpleNamespace(stdout=container_id)

    def _resolve_host(self, host, source_row):
        if not host:
            return None
        try:
            import ipaddress

            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        for row in self.rows.values():
            if not row["State"]["Running"]:
                continue
            endpoint = self._endpoint(row) or {}
            if is_ip:
                if endpoint.get("IPAddress") == host:
                    return row
                continue
            aliases = endpoint.get("Aliases") or []
            names = set(aliases) | {row["Name"].lstrip("/")}
            if host in names and endpoint.get("IPAddress"):
                return row
        return None

    def _container_internal_ip(self, row):
        endpoint = self._endpoint(row) or {}
        return (
            endpoint.get("IPAddress")
            or ((endpoint.get("IPAMConfig") or {}).get("IPv4Address") or "")
        )

    def _chat_internal_asgi(self, source_ip, method, url, secret, json_body=None):
        parsed = urlsplit(url)
        path = parsed.path
        headers = {"X-Chat-Service-Secret": secret}
        body = b""
        if method != "GET":
            body = json.dumps(json_body or {}).encode("utf-8")
            headers["Content-Type"] = "application/json"

        async def call():
            return await _asgi_request(
                self.chat_app,
                method,
                path,
                headers=headers,
                body=body,
                client=(source_ip, 50000),
            )

        status, _response_headers, raw_body = asyncio.run(call())
        try:
            response_body = json.loads(raw_body) if raw_body else {}
        except Exception:
            response_body = {}
        if not isinstance(response_body, dict):
            response_body = {}
        record = {
            "source_ip": source_ip,
            "method": method,
            "path": path,
            "url": url,
            "status": status,
            "body": response_body,
        }
        self.internal_requests.append(record)
        return {"status": status, "body": response_body}

    def call_internal_chat(
        self,
        method,
        path,
        *,
        source_ip,
        secret="service-secret",
        json_body=None,
    ):
        """Call the real FastAPI internal route from an explicit container IP."""
        return self._chat_internal_asgi(
            source_ip,
            method,
            "http://chat-api:8090" + path,
            secret,
            json_body=json_body,
        )

    def _exec_probe(self, container_id, url, secret, method="GET", json_body=None):
        source = self._lookup(container_id)
        source_ip = self._container_internal_ip(source)
        if self.fail_probe_path and url.endswith(self.fail_probe_path):
            if (
                self.fail_probe_only_for_ip is None
                or source_ip == self.fail_probe_only_for_ip
            ):
                should_fail = True
                if self.fail_probe_remaining is not None:
                    if self.fail_probe_remaining <= 0:
                        should_fail = False
                    else:
                        self.fail_probe_remaining -= 1
                if should_fail:
                    return {
                        "status": self.fail_probe_status,
                        "body": {},
                    }
        if not source["State"]["Running"]:
            return {"status": 0, "body": {}}
        parsed = urlsplit(url)
        target = self._resolve_host(parsed.hostname, source)
        if target is None:
            return {"status": 0, "body": {}}
        if self._env_dict(target).get("CHAT_SERVICE_SECRET") != secret:
            return {"status": 403, "body": {}}
        if parsed.path in ("/internal/chat/status", "/internal/chat/gate-refresh"):
            if not source_ip:
                return {"status": 0, "body": {}}
            if parsed.path == "/internal/chat/gate-refresh" and method != "POST":
                return {"status": 405, "body": {}}
            return self._chat_internal_asgi(
                source_ip, method, url, secret, json_body=json_body
            )
        if parsed.path == "/internal/auth/chat-gate":
            if self._env_dict(target).get("AGENT_ONLINE_CHAT_ENABLED") != "true":
                return {"status": 200, "body": {"enabled": False}}
            return {"status": 200, "body": {"enabled": True}}
        return {"status": 404, "body": {}}

    def docker(self, op, *args, **kwargs):
        if op == "run" and args[-2:] == ("-m", "scripts.draft_runtime_gate"):
            if self.candidate_image not in args or "--read-only" not in args or args[args.index("--network")+1] != "none":
                raise AssertionError("Draft runtime gate must run on the exact isolated candidate")
            return SimpleNamespace(stdout="DRAFT_RUNTIME_OK policies=5 kb_ready=43 synthetic_provider_calls=1")
        if op == "ps":
            all_states = "-aq" in args
            ids = [
                key
                for key, row in self.rows.items()
                if all_states or row["State"]["Running"]
            ]
            return SimpleNamespace(stdout=" ".join(ids))
        if op == "image":
            return SimpleNamespace(stdout=self.candidate_image)
        if op == "volume" and args[:1] == ("inspect",):
            return SimpleNamespace(
                stdout=json.dumps([{"Name": upgrade.CHAT_VOLUME}])
            )
        if op == "network" and args[:1] == ("inspect",):
            return SimpleNamespace(stdout=json.dumps([self.network]))
        if op == "network" and args[:1] == ("connect",):
            rest = list(args[1:])
            ip = rest[rest.index("--ip") + 1]
            alias = (
                rest[rest.index("--alias") + 1]
                if "--alias" in rest
                else None
            )
            network_name = rest[-2]
            container_id = rest[-1]
            row = self._lookup(container_id)
            endpoint = (
                row.setdefault("NetworkSettings", {})
                .setdefault("Networks", {})
                .setdefault(network_name, {})
            )
            endpoint["IPAMConfig"] = {"IPv4Address": ip}
            aliases = list(endpoint.get("Aliases") or [])
            if alias and alias not in aliases:
                aliases.append(alias)
            if (
                alias == upgrade.AGENT_CANDIDATE_ALIAS
                and self.inject_candidate_production_alias
                and upgrade.AGENT_ALIAS not in aliases
            ):
                aliases.append(upgrade.AGENT_ALIAS)
            endpoint["Aliases"] = aliases
            # Docker network connect on a stopped container only records the
            # static IPAM configuration; runtime IP appears after start.
            if row["State"]["Running"]:
                endpoint["IPAddress"] = ip
            else:
                endpoint["IPAddress"] = ""
            self.network_calls.append(
                ("connect", ip, alias, network_name, container_id)
            )
            self._snapshot_endpoint("connect", row)
            return SimpleNamespace(stdout="")
        if op == "exec":
            container_id = args[1]
            payload = json.loads(kwargs.get("input") or "{}")
            url = payload.get("url", "")
            secret = payload.get("secret", "")
            method = payload.get("method") or "GET"
            json_body = payload.get("json_body") or {}
            self.exec_calls.append((container_id, url))
            source_row = self._lookup(container_id)
            self.exec_requests.append(
                {
                    "container_id": container_id,
                    "source_ip": self._container_internal_ip(source_row),
                    "url": url,
                    "method": method,
                    "json_body": json_body,
                }
            )
            self.events.append(("exec", container_id, url))
            output = self._exec_probe(
                container_id, url, secret, method=method, json_body=json_body
            )
            return SimpleNamespace(stdout=json.dumps(output))
        if op == "inspect":
            return SimpleNamespace(
                stdout=json.dumps(
                    [self._lookup(name) for name in args]
                )
            )
        if op == "stop":
            row = self._lookup(args[-1])
            row["State"]["Running"] = False
            for endpoint in (
                (row.get("NetworkSettings") or {}).get("Networks") or {}
            ).values():
                endpoint["IPAddress"] = ""
            self.events.append(("stop", row["Id"]))
            return SimpleNamespace(stdout="")
        if op == "start":
            row = self._lookup(args[-1])
            row["State"]["Running"] = True
            for endpoint in (
                (row.get("NetworkSettings") or {}).get("Networks") or {}
            ).values():
                ipam_ip = (
                    (endpoint.get("IPAMConfig") or {}).get("IPv4Address")
                    or ""
                )
                if ipam_ip:
                    endpoint["IPAddress"] = ipam_ip
            self.events.append(("start", row["Id"]))
            self._snapshot_endpoint("start", row)
            if (
                self.reset_gate_on_production_start
                and row["Name"] == "/ikarao-agent"
                and self.chat_service is not None
            ):
                self.chat_service.gate_cache.reset()
            return SimpleNamespace(stdout="")
        if op == "rename":
            row = self._lookup(args[0])
            row["Name"] = "/" + args[1]
            self.events.append(("rename", row["Id"], args[1]))
            return SimpleNamespace(stdout="")
        if op == "update":
            row = self._lookup(args[-1])
            value = args[0].split("=", 1)[1]
            row.setdefault("HostConfig", {}).setdefault(
                "RestartPolicy", {}
            )["Name"] = value
            return SimpleNamespace(stdout="")
        if op == "create":
            return self._create_container(args)
        if op == "rm":
            row = self._lookup(args[0])
            self.rows.pop(row["Id"])
            self.events.append(("rm", row["Id"]))
            return SimpleNamespace(stdout="")
        raise AssertionError(f"unexpected docker op {op} {args}")


class TestDeploymentUpgradeAndConfigRegressions(unittest.TestCase):
    def setUp(self):
        wb_chat.reset_gate_cache()

    def tearDown(self):
        wb_chat.reset_gate_cache()

    def test_h10_workbench_injects_chat_when_runtime_disabled_and_upgrade_matches(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(
                Path(d) / "online_chat.db",
                ONLINE_CHAT_MODE="disabled",
            )
            with chat_client(env) as (chat_app, chat_http, service):
                internal_status = chat_http.get(
                    "/internal/chat/status",
                    headers={"X-Chat-Service-Secret": "service-secret"},
                )
                self.assertEqual(
                    internal_status.status_code, 200, internal_status.text
                )
                status_payload = internal_status.json()
                self.assertEqual(status_payload["state"], "disabled")
                self.assertFalse(status_payload["enabled"])
                self.assertTrue(status_payload["deploy_enabled"])
                self.assertTrue(status_payload["deployment_enabled"])

            review_app = FastAPI()
            review_app.include_router(review_routes.router)
            review_env = {
                "AGENT_ONLINE_CHAT_ENABLED": "true",
                "CHAT_API_INTERNAL_URL": "http://chat.test",
                "CHAT_SERVICE_SECRET": "svc-secret",
                "WORKBENCH_PUBLIC_ORIGIN": ORIGIN,
            }
            with patch.dict(os.environ, review_env, clear=False), patch.object(
                wb_chat,
                "probe_chat_status",
                AsyncMock(return_value=status_payload),
            ):
                wb_chat.reset_gate_cache()
                review_http = TestClient(review_app)
                page = review_http.get("/workbench")
            self.assertEqual(page.status_code, 200)
            served_html = page.text
            self.assertIn("window.workbenchOnlineChat = {", served_html)
            self.assertIn("const viewState = {", served_html)
            self.assertNotIn("/*__ONLINE_CHAT__*/", served_html)

            expected_enabled = upgrade.resolve_online_chat_flags(
                {"AGENT_ONLINE_CHAT_ENABLED": "true"},
                {"CHAT_API_ONLINE_CHAT_ENABLED": "true"},
            )
            self.assertTrue(expected_enabled)

            class FakeConnection:
                def __init__(self, *args, **kwargs):
                    self.path = None

                def _create_connection(self, *args, **kwargs):
                    return None

                def request(self, method, path, body=None, headers=None):
                    self.path = path

                def getresponse(self):
                    if self.path == "/workbench":
                        return _FakeHttpsResponse(
                            200, served_html.encode("utf-8")
                        )
                    return _FakeHttpsResponse(401, b"{}")

                def close(self):
                    return None

            with patch.object(
                upgrade.http.client, "HTTPSConnection", FakeConnection
            ):
                upgrade.protected_https(
                    "workbench.invalid",
                    "cron-secret",
                    expected_online_chat_enabled=expected_enabled,
                )
                with self.assertRaisesRegex(
                    RuntimeError, "exact new workbench source"
                ):
                    upgrade.protected_https(
                        "workbench.invalid",
                        "cron-secret",
                        expected_online_chat_enabled=False,
                    )

    def test_container_config_env_is_authoritative_over_chat_env_file(self):
        cases = [
            (
                "secret",
                {"CHAT_SERVICE_SECRET": "live-mismatched-secret"},
                "CHAT_SERVICE_SECRET",
            ),
            (
                "trust",
                {"CHAT_TRUSTED_INTERNAL_IPS": "172.30.10.10"},
                "CHAT_TRUSTED_INTERNAL_IPS",
            ),
        ]
        for label, overrides, expected_key in cases:
            with self.subTest(case=label):
                with UpgradeDockerHarness(
                    self,
                    chat_env_overrides=overrides,
                    include_chat_env_file=True,
                ) as harness:
                    self.assertTrue(harness.chat_env_file.is_file())
                    with self.assertRaises(
                        upgrade.DeploymentPreflightError
                    ) as ctx:
                        upgrade.upgrade()
                    self.assertIn(expected_key, str(ctx.exception))
                    self.assertTrue(harness.rows["old"]["State"]["Running"])
                    self.assertEqual(harness.network_calls, [])
                    self.assertEqual(harness.exec_calls, [])
                    self.assertFalse(harness.backup.exists())

    def test_upgrade_two_phase_network_and_temp_loopback_ports_success(self):
        with UpgradeDockerHarness(self) as harness:
            upgrade.upgrade()
            self.assertEqual(len(harness.creations), 2)
            staged, production = harness.creations
            self.assertTrue(
                staged["name"].startswith("ikarao-agent-candidate-")
            )
            self.assertEqual(production["name"], "ikarao-agent")
            self.assertEqual(len(staged["ports"]), 1)
            stage_host_ip, stage_host_port, stage_container_port = (
                harness._parse_port_spec(staged["ports"][0])
            )
            self.assertEqual(stage_host_ip, "127.0.0.1")
            self.assertEqual(stage_container_port, "8080/tcp")
            self.assertGreater(int(stage_host_port), 0)
            self.assertEqual(len(production["ports"]), 1)
            prod_ip, prod_host_port, prod_container_port = (
                harness._parse_port_spec(production["ports"][0])
            )
            self.assertEqual(
                (prod_ip, prod_host_port, prod_container_port),
                ("0.0.0.0", "8081", "8080/tcp"),
            )
            self.assertNotIn(
                production["ports"][0], staged["ports"]
            )

            # Staged readiness probes used the temporary loopback port.
            staged_id = staged["id"]
            production_id = production["id"]
            staged_probes = [
                call
                for call in harness.probe_calls
                if call[2] == staged_id
            ]
            self.assertTrue(staged_probes)
            self.assertTrue(
                all(call[1] == int(stage_host_port) for call in staged_probes),
                harness.probe_calls,
            )
            production_probes = [
                call
                for call in harness.probe_calls
                if call[2] == production_id
            ]
            self.assertTrue(production_probes)
            self.assertTrue(
                all(call[1] == 8081 for call in production_probes),
                harness.probe_calls,
            )

            # Real-address bidirectional probes ran against the staged
            # candidate before the production candidate was created.
            events = harness.events
            create_stage_index = next(
                index
                for index, event in enumerate(events)
                if event[0] == "create" and event[2] == staged_id
            )
            create_prod_index = next(
                index
                for index, event in enumerate(events)
                if event[0] == "create" and event[2] == production_id
            )
            rm_stage_index = next(
                index
                for index, event in enumerate(events)
                if event[0] == "rm" and event[1] == staged_id
            )
            self.assertLess(create_stage_index, create_prod_index)
            self.assertLess(rm_stage_index, create_prod_index)
            exec_events = [
                (index, event)
                for index, event in enumerate(events)
                if event[0] == "exec"
            ]
            staged_exec_events = [
                (index, event)
                for index, event in exec_events
                if index < create_prod_index
            ]
            production_exec_events = [
                (index, event)
                for index, event in exec_events
                if index > create_prod_index
            ]
            self.assertEqual(
                [event[1:] for _, event in staged_exec_events],
                [
                    (staged_id, "http://chat-api:8090/internal/chat/status"),
                    ("chat", "http://ikarao-agent-candidate:8080/internal/auth/chat-gate"),
                ],
            )
            self.assertEqual(
                [event[1:] for _, event in production_exec_events],
                [
                    (production_id, "http://chat-api:8090/internal/chat/gate-refresh"),
                    (production_id, "http://chat-api:8090/internal/chat/status"),
                    ("chat", "http://ikarao-agent:8080/internal/auth/chat-gate"),
                ],
            )
            production_exec_indices = [
                index for index, _event in production_exec_events
            ]
            protected_indices = [
                index
                for index, event in enumerate(events)
                if event[0] == "protected_https"
            ]
            self.assertEqual(len(protected_indices), 1)
            self.assertGreater(
                protected_indices[0], max(production_exec_indices)
            )
            self.assertEqual(
                harness.protected_calls,
                [("fake.invalid", "synthetic", True)],
            )

            # Two-phase network validation for both staged and production
            # candidates: pre-start IPAM only, running IP after start.
            candidate_calls = [
                call
                for call in harness.validation_calls
                if call[1] in (staged_id, production_id)
            ]
            for container_id, expected_ip in (
                (staged_id, "172.30.10.10"),
                (production_id, "172.30.10.10"),
            ):
                phases = [
                    call
                    for call in candidate_calls
                    if call[1] == container_id
                ]
                self.assertEqual([call[0] for call in phases], ["prestart", "running"])
                self.assertEqual(phases[0][4], expected_ip)
                self.assertEqual(phases[0][5], "")
                self.assertFalse(phases[0][6])
                self.assertEqual(phases[1][4], expected_ip)
                self.assertEqual(phases[1][5], expected_ip)
                self.assertTrue(phases[1][6])
            self.assertNotIn(staged_id, harness.rows)
            self.assertTrue(harness.rows[production_id]["State"]["Running"])
            self.assertEqual(
                harness.rows[production_id]["Name"], "/ikarao-agent"
            )
            result = json.loads(
                (harness.backup / "deployment-result.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertTrue(result["online_chat_enabled"])

    def test_upgrade_probe_failure_avoids_production_port_protected_and_rolls_back(self):
        for failure_mode in ("staged_not_ready", "chat_gate_probe"):
            with self.subTest(failure_mode=failure_mode):
                with UpgradeDockerHarness(self) as harness:
                    if failure_mode == "staged_not_ready":
                        harness.fail_staged_ready = True
                    else:
                        harness.fail_probe_path = "/internal/auth/chat-gate"
                    with self.assertRaises(RuntimeError):
                        upgrade.upgrade()
                    self.assertEqual(harness.protected_calls, [])
                    self.assertEqual(len(harness.creations), 1)
                    staged = harness.creations[0]
                    self.assertTrue(
                        staged["name"].startswith(
                            "ikarao-agent-candidate-"
                        )
                    )
                    self.assertTrue(
                        all(
                            spec.startswith("127.0.0.1:")
                            for spec in staged["ports"]
                        )
                    )
                    self.assertFalse(
                        any(
                            "0.0.0.0:8081:8080/tcp" in creation["ports"]
                            for creation in harness.creations
                        )
                    )
                    self.assertNotIn(staged["id"], harness.rows)
                    rollback_gate_refresh = (
                        "old",
                        "http://chat-api:8090/internal/chat/gate-refresh",
                    )
                    if failure_mode == "chat_gate_probe":
                        self.assertEqual(
                            harness.exec_calls,
                            [
                                (
                                    staged["id"],
                                    "http://chat-api:8090/internal/chat/status",
                                ),
                                (
                                    "chat",
                                    "http://ikarao-agent-candidate:8080/internal/auth/chat-gate",
                                ),
                                rollback_gate_refresh,
                            ],
                        )
                    else:
                        self.assertEqual(
                            harness.exec_calls, [rollback_gate_refresh]
                        )
                    old = harness.rows["old"]
                    self.assertTrue(old["State"]["Running"])
                    self.assertEqual(old["Name"], "/ikarao-agent")
                    endpoint = harness._endpoint(old)
                    self.assertEqual(
                        (endpoint.get("IPAMConfig") or {}).get("IPv4Address"),
                        harness.old_internal_ip,
                    )
                    self.assertEqual(
                        endpoint.get("IPAddress"), "172.30.10.11"
                    )
                    self.assertIn("ikarao-agent", endpoint.get("Aliases") or [])
                    state = json.loads(
                        (harness.backup / "upgrade.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(state["phase"], "rolled_back")

    def test_rollback_two_phase_validation_prestart_ipam_then_running_ip_health(self):
        with UpgradeDockerHarness(self) as harness:
            harness.fail_probe_path = "/internal/auth/chat-gate"
            with self.assertRaises(RuntimeError):
                upgrade.upgrade()
            old_calls = [
                call
                for call in harness.validation_calls
                if call[1] == "old"
            ]
            self.assertEqual(
                [call[0] for call in old_calls], ["prestart", "running"]
            )
            prestart, running = old_calls
            self.assertEqual(prestart[2], "172.30.10.11")
            self.assertEqual(prestart[4], "172.30.10.11")
            self.assertEqual(prestart[5], "")
            self.assertFalse(prestart[6])
            self.assertEqual(running[2], "172.30.10.11")
            self.assertEqual(running[4], "172.30.10.11")
            self.assertEqual(running[5], "172.30.10.11")
            self.assertTrue(running[6])

            # The rollback attach happened while stopped (IPAM only), start
            # populated the runtime IP, then health was verified afterwards.
            events = harness.events
            rollback_connect_indices = [
                index
                for index, event in enumerate(events)
                if event[0] == "connect"
                and event[1] == "old"
                and event[2] == "172.30.10.11"
            ]
            self.assertTrue(rollback_connect_indices)
            connect_index = rollback_connect_indices[-1]
            self.assertEqual(events[connect_index][2], "172.30.10.11")
            self.assertEqual(events[connect_index][3], "")
            self.assertFalse(events[connect_index][5])
            start_old_index = next(
                index
                for index, event in enumerate(events)
                if event[0] == "start"
                and event[1] == "old"
                and len(event) >= 6
            )
            self.assertGreater(start_old_index, connect_index)
            self.assertEqual(events[start_old_index][2], "172.30.10.11")
            self.assertEqual(events[start_old_index][3], "172.30.10.11")
            self.assertTrue(events[start_old_index][5])
            health_indices = [
                index
                for index, event in enumerate(events)
                if event[0] == "probe"
                and event[3] == "old"
                and event[1] == "healthz"
            ]
            self.assertTrue(health_indices)
            self.assertGreater(health_indices[-1], start_old_index)
            old = harness.rows["old"]
            endpoint = harness._endpoint(old)
            self.assertEqual(endpoint.get("IPAddress"), "172.30.10.11")
            self.assertTrue(old["State"]["Running"])

    def test_r4_b01_chat_container_ip_rejected_agent_ips_refresh_real_asgi_route(self):
        with UpgradeDockerHarness(self) as harness:
            self.assertEqual(
                harness.chat_service.config.trusted_internal_ips,
                frozenset({"172.30.10.10", "172.30.10.11"}),
            )
            self.assertNotIn("172.30.10.20", harness.chat_service.config.trusted_internal_ips)
            denied = harness.call_internal_chat(
                "POST",
                "/internal/chat/gate-refresh",
                source_ip="172.30.10.20",
                json_body={},
            )
            self.assertEqual(denied["status"], 403, denied)
            self.assertEqual(denied["body"].get("code"), "PROXY_FORBIDDEN")
            before = harness.chat_service.status_payload()
            self.assertEqual(before["gate_state"], "disabled")
            self.assertIs(before["deploy_enabled"], False)

            for agent_ip in ("172.30.10.10", "172.30.10.11"):
                with self.subTest(agent_ip=agent_ip):
                    harness.chat_service.gate_cache.reset()
                    allowed = harness.call_internal_chat(
                        "POST",
                        "/internal/chat/gate-refresh",
                        source_ip=agent_ip,
                        json_body={},
                    )
                    self.assertEqual(allowed["status"], 200, allowed)
                    body = allowed["body"]
                    self.assertIs(body.get("refreshed"), True)
                    self.assertEqual(body.get("gate_state"), "enabled")
                    self.assertIs(body.get("deploy_enabled"), True)
                    self.assertEqual(
                        harness.chat_service.gate_state().value, "enabled"
                    )
            self.assertEqual(
                [request["source_ip"] for request in harness.internal_requests],
                ["172.30.10.20", "172.30.10.10", "172.30.10.11"],
            )

    def test_r4_b01_rollback_gate_refresh_failure_is_explicit_not_success(self):
        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            harness.fail_probe_path = "/internal/chat/gate-refresh"
            harness.fail_probe_only_for_ip = "172.30.10.11"
            with self.assertRaisesRegex(RuntimeError, "Rollback failed"):
                upgrade.upgrade()
            production_refreshes = [
                request
                for request in harness.internal_requests
                if request["path"] == "/internal/chat/gate-refresh"
                and request["source_ip"] == "172.30.10.10"
            ]
            self.assertEqual(len(production_refreshes), 1)
            self.assertEqual(production_refreshes[0]["status"], 200)
            self.assertIs(production_refreshes[0]["body"].get("refreshed"), True)
            self.assertEqual(
                production_refreshes[0]["body"].get("gate_state"), "enabled"
            )
            self.assertIs(
                production_refreshes[0]["body"].get("deploy_enabled"), True
            )
            rollback_refreshes = [
                request
                for request in harness.exec_requests
                if request["container_id"] == "old"
                and request["url"].endswith("/internal/chat/gate-refresh")
            ]
            self.assertEqual(len(rollback_refreshes), 3)
            self.assertEqual(rollback_refreshes[0]["source_ip"], "172.30.10.11")
            self.assertTrue(harness.rows["old"]["State"]["Running"])
            state = json.loads(
                (harness.backup / "upgrade.json").read_text(encoding="utf-8")
            )
            self.assertNotEqual(state.get("phase"), "rolled_back")

    def test_r5_h01_rollback_waits_for_old_agent_ready_before_gate_refresh(self):
        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            harness.old_version = "1.7.10"
            with self.assertRaises(RuntimeError):
                upgrade.upgrade()
            events = harness.events
            start_old_index = next(
                index
                for index, event in enumerate(events)
                if event[0] == "start"
                and event[1] == "old"
                and len(event) >= 6
            )
            old_health_indices = [
                index
                for index, event in enumerate(events)
                if event[0] == "probe"
                and event[1] in ("healthz", "ready")
                and event[3] == "old"
                and index > start_old_index
            ]
            old_refresh_indices = [
                index
                for index, event in enumerate(events)
                if event[0] == "exec"
                and event[1] == "old"
                and event[2].endswith("/internal/chat/gate-refresh")
            ]
            self.assertTrue(old_health_indices)
            self.assertTrue(old_refresh_indices)
            self.assertLess(max(old_health_indices), min(old_refresh_indices))
            old_paths = {
                events[index][1] for index in old_health_indices
            }
            self.assertEqual(old_paths, {"healthz", "ready"})
            state = json.loads(
                (harness.backup / "upgrade.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["phase"], "rolled_back")

    def test_r5_h01_rollback_gate_refresh_retries_transient_connection_failure(self):
        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            harness.fail_probe_path = "/internal/chat/gate-refresh"
            harness.fail_probe_only_for_ip = "172.30.10.11"
            harness.fail_probe_remaining = 1
            harness.fail_probe_status = 0
            with self.assertRaisesRegex(
                RuntimeError, "simulated protected_https failure"
            ):
                upgrade.upgrade()
            rollback_refreshes = [
                request
                for request in harness.exec_requests
                if request["container_id"] == "old"
                and request["url"].endswith("/internal/chat/gate-refresh")
            ]
            self.assertEqual(len(rollback_refreshes), 2)
            self.assertEqual(
                rollback_refreshes[0]["source_ip"], "172.30.10.11"
            )
            self.assertEqual(
                rollback_refreshes[1]["source_ip"], "172.30.10.11"
            )
            state = json.loads(
                (harness.backup / "upgrade.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["phase"], "rolled_back")
            status = harness.chat_service.status_payload()
            self.assertEqual(status["gate_state"], "enabled")
            self.assertIs(status["deploy_enabled"], True)
            self.assertTrue(harness.rows["old"]["State"]["Running"])

    def test_r5_h01_rollback_gate_refresh_exhausted_retries_never_success(self):
        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            harness.fail_probe_path = "/internal/chat/gate-refresh"
            harness.fail_probe_only_for_ip = "172.30.10.11"
            harness.fail_probe_status = 0
            with self.assertRaisesRegex(RuntimeError, "Rollback failed"):
                upgrade.upgrade()
            rollback_refreshes = [
                request
                for request in harness.exec_requests
                if request["container_id"] == "old"
                and request["url"].endswith("/internal/chat/gate-refresh")
            ]
            self.assertEqual(len(rollback_refreshes), 3)
            state = json.loads(
                (harness.backup / "upgrade.json").read_text(encoding="utf-8")
            )
            self.assertNotEqual(state.get("phase"), "rolled_back")

    def test_git_ignore_covers_chat_secret_paths(self):
        if not shutil.which("git"):
            self.skipTest("git not installed")
        paths = ["deploy/chat.env", ".env.chat", ".data-chat/"]
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", *paths],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            result.returncode, 0, result.stdout + result.stderr
        )
        ignored = set(result.stdout.splitlines())
        self.assertTrue(set(paths).issubset(ignored), ignored)
        nested = subprocess.run(
            [
                "git",
                "check-ignore",
                "--no-index",
                ".data-chat/online_chat.db",
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(nested.returncode, 0)
        self.assertIn(".data-chat/online_chat.db", nested.stdout)

    def test_chat_config_from_env_rejects_forbidden_isolated_environment(self):
        with tempfile.TemporaryDirectory() as d:
            valid = base_env(Path(d) / "online_chat.db")
            baseline = ChatConfig.from_env(valid)
            self.assertTrue(baseline.insecure_local_active)
            forbidden_keys = (
                "WORKBENCH_FORWARD_AUTH_SECRET",
                "WORKBENCH_TRUSTED_PROXY_IPS",
                "WORKBENCH_TRUSTED_INTERNAL_IPS",
                "AGENT_ONLINE_CHAT_ENABLED",
                "GMAIL_REFRESH_TOKEN",
                "LLM_API_KEY",
                "DEEPSEEK_API_KEY",
                "LINGXING_APP_ID",
                "MAILBOX_TOKEN_KEY",
                "METABASE_API_KEY",
            )
            for key in forbidden_keys:
                with self.subTest(key=key):
                    with self.assertRaises(EnvironmentIsolationError):
                        ChatConfig.from_env(
                            {**valid, key: "synthetic-secret-value"}
                        )

    def test_l01_visitor_attachments_410_and_status_deploy_flag(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db")
            with chat_client(env) as (app, client, service):
                attachments = client.post(
                    "/api/chat/visitor/attachments",
                    headers={"Origin": ORIGIN},
                    json={},
                )
                self.assertEqual(attachments.status_code, 410)
                self.assertEqual(
                    attachments.json().get("code"), "ATTACHMENTS_DISABLED"
                )
                status = client.get(
                    "/api/chat/visitor/status",
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(status.status_code, 200, status.text)
                body = status.json()
                self.assertIn("deploy_enabled", body)
                self.assertIs(body["deploy_enabled"], True)
                if "deployment_enabled" in body:
                    self.assertIs(body["deployment_enabled"], True)


if __name__ == "__main__":
    unittest.main()
