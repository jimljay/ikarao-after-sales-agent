"""R2 -> R3 regression coverage for the remaining 8 High and 5 Medium items."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from app.chat_auth import RateLimiter, RevocationRegistry
from app.chat_config import EnvironmentIsolationError, validate_isolated_env
from app.chat_db import (
    ChatDatabaseError,
    connect_db,
    initialize_database,
)
from app.chat_guardrails import ChatError
from app.chat_hub import Sub
from app.chat_service import ChatService
from app.chat_store import create_visitor_session_tx
from app.workbench_users import UserStore, digest
from scripts import chat_db_backup, start_chat_local
from scripts import upgrade_ecs as upgrade
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    asgi_collect,
    base_env,
    chat_client,
    control_state_payload,
    control_state_session_kwargs,
    create_conversation,
    create_visitor,
    dev_cookie_name,
    parse_sse_text,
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


class TestR2H03AgentHttpRevocation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.env = base_env(self.db_path)
        self.cm = chat_client(self.env)
        self.app, self.client, self.service = self.cm.__enter__()
        self.addCleanup(lambda: self.cm.__exit__(None, None, None))
        self.visitor = create_visitor(self.client)
        self.conversation = create_conversation(
            self.client, self.visitor["csrf_token"], request_id="h03"
        )
        self.cid = self.conversation["conversation"]["id"]
        self.db_epoch = self.conversation["db_epoch"]
        self.uid = "a" * 32

    def _headers(self, session_id: str):
        return agent_headers(
            user_id=self.uid,
            session_id=session_id,
            username="alice",
            role="staff",
        )

    def test_revoked_agent_all_http_routes_return_401_without_internal_note(self):
        sid = "1" * 63 + "2"
        headers = self._headers(sid)
        note = "secret-internal-note-r2h03"
        sent = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=headers,
            json={
                "client_msg_id": "h03-note",
                "body": note,
                "visibility": "internal",
                "expected_version": 0,
            },
        )
        self.assertEqual(sent.status_code, 200, sent.text)
        revoked = self.client.post(
            "/internal/chat/revocations",
            headers={"X-Chat-Service-Secret": "service-secret"},
            json={
                "session_ids": [sid],
                "revoked_at": time.time(),
                "reason": "account_updated",
            },
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        requests = [
            (f"/api/chat/agent/status?expected_actor={self.uid}", {}),
            (
                f"/api/chat/agent/bootstrap?view=all&expected_actor={self.uid}",
                {},
            ),
            (
                f"/api/chat/agent/conversations?view=all&expected_actor={self.uid}",
                {},
            ),
            (
                f"/api/chat/agent/conversations/{self.cid}?expected_actor={self.uid}",
                {},
            ),
            (
                "/api/chat/agent/events",
                {
                    "after_event_id": 0,
                    "db_epoch": self.db_epoch,
                    "expected_actor": self.uid,
                },
            ),
        ]
        for path, params in requests:
            with self.subTest(path=path):
                response = self.client.get(path, headers=headers, params=params)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(response.json()["code"], "SESSION_INVALID")
                self.assertNotIn(note, response.text)

    def test_revocation_during_async_read_recheck_blocks_sensitive_response(self):
        original_read = self.service._read
        for index, path in enumerate(
            [
                f"/api/chat/agent/conversations?view=all&expected_actor={self.uid}",
                f"/api/chat/agent/bootstrap?view=all&expected_actor={self.uid}",
                f"/api/chat/agent/conversations/{self.cid}?expected_actor={self.uid}",
            ]
        ):
            sid = f"{index + 3}" * 63 + "f"
            headers = self._headers(sid)

            async def slow_read(fn, _sid=sid):
                result = await original_read(fn)
                self.service.revocations.record_revoked_session(
                    _sid, time.time()
                )
                return result

            with self.subTest(path=path):
                with patch.object(self.service, "_read", new=slow_read):
                    response = self.client.get(path, headers=headers)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertEqual(response.json()["code"], "SESSION_INVALID")
                self.assertNotIn("secret-internal-note-r2h03", response.text)


class TestR2H04QueuedAdminControlPlaneRevocation(
    unittest.IsolatedAsyncioTestCase
):
    async def test_queued_admin_state_change_rejected_after_revocation(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = ChatService(
                ChatConfig_from_env_online_disabled(db_path)
            )
            with patch.object(
                svc.workbench, "chat_gate", AsyncMock(return_value=True)
            ):
                await svc.start()
            started = threading.Event()
            release = threading.Event()
            try:
                def blocker(conn):
                    started.set()
                    release.wait(2)
                    return {"_wake": {"agent": False, "visitor": False}}

                first = asyncio.create_task(svc.submit_write(blocker))
                await asyncio.to_thread(started.wait, 1)
                self.assertTrue(started.is_set())
                admin_id = "f" * 32
                sid = "e" * 64
                now = time.time()
                change_task = asyncio.create_task(
                    svc.update_runtime_state(
                        mode="online",
                        reason="admin recovery",
                        actor_id=admin_id,
                        actor_session_id=sid,
                        actor_session_issued_at=now - 10.0,
                        actor_session_expires_at=now + 3600.0,
                    )
                )
                deadline = time.monotonic() + 1.0
                while (
                    svc.write_queue.qsize() < 1
                    and time.monotonic() < deadline
                ):
                    await asyncio.sleep(0.001)
                self.assertEqual(svc.write_queue.qsize(), 1)
                svc.revocations.record_revoked_session(sid, time.time())
                release.set()
                await asyncio.wait_for(first, timeout=2.0)
                with self.assertRaises(ChatError) as ctx:
                    await asyncio.wait_for(change_task, timeout=2.0)
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertEqual(ctx.exception.code, "SESSION_INVALID")
                row = svc._runtime_state_row()
                self.assertEqual(row["mode"], "disabled")
                self.assertEqual(row["reason"], "")
                conn = svc.db.connect()
                try:
                    count = conn.execute(
                        "SELECT COUNT(*) FROM chat_events "
                        "WHERE event_type='state.changed'"
                    ).fetchone()[0]
                    self.assertEqual(count, 0)
                finally:
                    conn.close()
            finally:
                release.set()
                await svc.stop()


def ChatConfig_from_env_online_disabled(db_path: Path):
    from app.chat_config import ChatConfig

    return ChatConfig.from_env(
        base_env(db_path, ONLINE_CHAT_MODE="disabled")
    )


class TestR2H05RuntimeStateAbortsBlockedSse(
    unittest.IsolatedAsyncioTestCase
):
    async def _run_blocked_case(self, kind: str, mode: str):
        from tests.test_online_chat_sse import start_service

        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc, info, conv = await start_service(db_path)
            try:
                cid = conv["conversation"]["id"]
                await svc.visitor_send_message(
                    token_hash_value=info["token_hash"],
                    visitor_id=info["visitor_id"],
                    session_id=info["session_id"],
                    session_expires_at=int(info["expires_at"]),
                    conversation_id=cid,
                    client_msg_id=f"blocked-{kind}-{mode}",
                    body="blocked business frame",
                    request_id="r2h05",
                )
                blocked_started = asyncio.Event()
                release = asyncio.Event()
                delivered: list[bytes] = []
                cancelled = {"value": False}

                async def fake_send(message):
                    if message["type"] == "http.response.body":
                        body = message.get("body") or b""
                        if b"event: message.created" in body and not blocked_started.is_set():
                            blocked_started.set()
                            try:
                                await release.wait()
                            except asyncio.CancelledError:
                                cancelled["value"] = True
                                raise
                        delivered.append(body)

                if kind == "visitor":
                    sub = Sub(
                        fake_send,
                        kind="visitor",
                        cursor=0,
                        auth_deadline=time.monotonic() + 100,
                        send_timeout=5.0,
                        conversation_id=cid,
                        visitor_id=info["visitor_id"],
                        session_id=info["session_id"],
                        db_epoch=conv["db_epoch"],
                        last_sent_state_ver=1,
                        state_allowed=lambda: svc._sub_state_allowed(sub),
                        session_expires_at=float(info["expires_at"]),
                    )
                    sub.extra["token_hash"] = info["token_hash"]
                else:
                    sub = Sub(
                        fake_send,
                        kind="agent",
                        cursor=0,
                        auth_deadline=time.monotonic() + 100,
                        send_timeout=5.0,
                        user_id="a" * 32,
                        session_id="b" * 64,
                        db_epoch=conv["db_epoch"],
                        state_allowed=lambda: svc._sub_state_allowed(sub),
                        session_expires_at=time.time() + 3600,
                        session_issued_at=time.time() - 10,
                        auth_check=lambda: True,
                    )
                svc.hub.register(sub)
                never = asyncio.Event()

                async def receive():
                    await never.wait()
                    return {"type": "http.disconnect"}

                stream = asyncio.create_task(
                    svc.run_sse_stream(
                        sub, fake_send, receive=receive, headers=[]
                    )
                )
                await asyncio.wait_for(blocked_started.wait(), timeout=2.0)
                await svc.update_runtime_state(
                    mode=mode,
                    reason="private-admin-note",
                    actor_id="a" * 32,
                    **control_state_session_kwargs(),
                )
                self.assertTrue(sub.closed)
                self.assertEqual(sub.revoke_reason, "state_changed")
                await asyncio.wait_for(stream, timeout=2.0)
                joined = b"".join(delivered)
                self.assertTrue(cancelled["value"])
                self.assertNotIn(b"blocked business frame", joined)
                self.assertEqual(svc.hub.visitor_total, 0)
                self.assertEqual(svc.hub.agent_total, 0)
                self.assertEqual(len(svc.hub.subscribers), 0)
            finally:
                await svc.stop()

    async def test_visitor_and_agent_blocked_sends_abort_on_disabled_and_degraded(self):
        for kind in ("visitor", "agent"):
            for mode in ("disabled", "degraded"):
                with self.subTest(kind=kind, mode=mode):
                    await self._run_blocked_case(kind, mode)


class TestR2H06VisitorPublicReasonIsolation(
    unittest.IsolatedAsyncioTestCase
):
    async def test_private_admin_reason_never_reaches_visitor_status_or_sse(self):
        from app.chat_api import create_app
        from tests.test_online_chat_sse import start_service

        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            env = base_env(db_path, CHAT_SSE_HEARTBEAT_SECONDS="0.05")
            svc, info, conv = await start_service(db_path)
            app = create_app(env=env, service=svc)
            try:
                cid = conv["conversation"]["id"]
                db_epoch = conv["db_epoch"]
                offline_ready = asyncio.Event()
                allow_disabled = asyncio.Event()
                disconnect = asyncio.Event()

                async def trigger_states():
                    await asyncio.sleep(0.05)
                    await svc.update_runtime_state(
                        mode="offline_message",
                        reason="private-admin-note",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                    offline_ready.set()
                    await allow_disabled.wait()
                    await svc.update_runtime_state(
                        mode="disabled",
                        reason="private-admin-note-disabled",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                    await asyncio.sleep(0.05)
                    disconnect.set()

                trigger = asyncio.create_task(trigger_states())
                sse_task = asyncio.create_task(
                    asgi_collect(
                        app,
                        "GET",
                        f"/api/chat/visitor/conversations/{cid}/events",
                        headers={
                            "Origin": ORIGIN,
                            "Cookie": f"{dev_cookie_name()}={info['token']}",
                        },
                        query_string=(
                            f"after_seq=0&db_epoch={db_epoch}&after_state_ver=1"
                        ).encode(),
                        disconnect_event=disconnect,
                        timeout=5.0,
                    )
                )
                await asyncio.wait_for(offline_ready.wait(), timeout=2.0)
                await asyncio.sleep(0.05)

                visitor_status = await asgi_collect(
                    app,
                    "GET",
                    "/api/chat/visitor/status",
                    headers={"Origin": ORIGIN},
                    timeout=2.0,
                )
                visitor_body = json.loads(
                    b"".join(
                        m["body"]
                        for m in visitor_status
                        if m["type"] == "http.response.body"
                    ).decode()
                )
                self.assertEqual(visitor_body["state"], "offline_message")
                self.assertEqual(visitor_body["reason"], "agents_offline")
                self.assertNotIn("private-admin-note", json.dumps(visitor_body))

                agent_id = "a" * 32
                agent_status = await asgi_collect(
                    app,
                    "GET",
                    "/api/chat/agent/status",
                    headers=agent_headers(
                        user_id=agent_id, username="alice", role="staff"
                    ),
                    query_string=f"expected_actor={agent_id}".encode(),
                    timeout=2.0,
                )
                agent_body = json.loads(
                    b"".join(
                        m["body"]
                        for m in agent_status
                        if m["type"] == "http.response.body"
                    ).decode()
                )
                self.assertEqual(agent_body["reason"], "private-admin-note")

                allow_disabled.set()
                messages = await asyncio.wait_for(sse_task, timeout=5.0)
                await trigger
                text = b"".join(
                    m["body"]
                    for m in messages
                    if m["type"] == "http.response.body"
                ).decode()
                events = parse_sse_text(text)
                state_events = [
                    e for e in events if e["event"] == "state.changed"
                ]
                self.assertEqual(
                    [e["data"]["state"] for e in state_events],
                    ["offline_message", "disabled"],
                )
                self.assertEqual(
                    [e["data"]["reason"] for e in state_events],
                    ["agents_offline", "service_disabled"],
                )
                self.assertNotIn("private-admin-note", text)
                self.assertNotIn("private-admin-note-disabled", text)

                disabled_status = await asgi_collect(
                    app,
                    "GET",
                    "/api/chat/visitor/status",
                    headers={"Origin": ORIGIN},
                    timeout=2.0,
                )
                disabled_body = json.loads(
                    b"".join(
                        m["body"]
                        for m in disabled_status
                        if m["type"] == "http.response.body"
                    ).decode()
                )
                self.assertEqual(disabled_body["state"], "disabled")
                self.assertEqual(disabled_body["reason"], "service_disabled")
                self.assertNotIn(
                    "private-admin-note", json.dumps(disabled_body)
                )

                conn = connect_db(db_path, wal=False)
                try:
                    audit_rows = conn.execute(
                        "SELECT details_json FROM chat_audit_logs "
                        "WHERE action='state.changed' ORDER BY created_at, id"
                    ).fetchall()
                    audit_details = [
                        json.loads(row["details_json"]) for row in audit_rows
                    ]
                    self.assertIn(
                        "private-admin-note",
                        [d.get("reason") for d in audit_details],
                    )
                    event_rows = conn.execute(
                        "SELECT payload_json FROM chat_events "
                        "WHERE event_type='state.changed' "
                        "ORDER BY event_id"
                    ).fetchall()
                    payloads = [
                        json.loads(row["payload_json"]) for row in event_rows
                    ]
                    self.assertIn(
                        "private-admin-note",
                        [payload.get("reason") for payload in payloads],
                    )
                finally:
                    conn.close()
            finally:
                await svc.stop()


class TestR2H07BackupRestoreCrashSafety(unittest.TestCase):
    def test_restore_mid_move_failure_rolls_back_old_wal_shm_and_main(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            initialize_database(target, mode="online", now=1000)
            writer = connect_db(target, wal=True)
            old_marker = None
            old_epoch = None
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
                self.assertTrue(shm_path.exists())

                backup_source = root / "backup_source.db"
                backup_marker = _seed_chat_database(
                    backup_source, now=2000
                )["visitor_id"]
                backup_path = root / "backup.db"
                chat_db_backup.backup_database(backup_source, backup_path)

                real_rename = os.rename

                def flaky_rename(src, dst):
                    if (
                        Path(src) == target
                        and Path(dst).name.startswith(target.name + ".bak.")
                    ):
                        raise OSError("simulated old main rename failure")
                    return real_rename(src, dst)

                with patch.object(
                    chat_db_backup.os,
                    "rename",
                    side_effect=flaky_rename,
                ):
                    with self.assertRaises(OSError):
                        chat_db_backup.restore_database(backup_path, target)

                self.assertTrue(target.is_file())
                self.assertTrue(wal_path.is_file())
                self.assertTrue(shm_path.exists())
                self.assertFalse(
                    Path(str(target) + ".restore_in_progress").exists()
                )
                self.assertEqual(list(root.glob(target.name + ".bak.*")), [])
                self.assertEqual(
                    list(root.glob(target.name + ".restore.*")), []
                )
                self.assertIsNotNone(
                    writer.execute(
                        "SELECT id FROM chat_visitors WHERE id=?",
                        (old_marker,),
                    ).fetchone()
                )
                self.assertIsNone(
                    writer.execute(
                        "SELECT id FROM chat_visitors WHERE id=?",
                        (backup_marker,),
                    ).fetchone()
                )
                self.assertEqual(
                    writer.execute(
                        "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                    ).fetchone()[0],
                    old_epoch,
                )
            finally:
                writer.close()

    def test_initialize_database_refuses_crash_marker_or_residual_bak_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            marker = Path(str(target) + ".restore_in_progress")
            marker.write_text("crashed restore", encoding="utf-8")
            with self.assertRaises(ChatDatabaseError):
                initialize_database(target, mode="online")
            self.assertFalse(target.exists())
            marker.unlink()

            residual = Path(str(target) + ".bak.123.abcdef01")
            residual.write_bytes(b"old main backup")
            with self.assertRaises(ChatDatabaseError):
                initialize_database(target, mode="online")
            self.assertFalse(target.exists())

    def test_backup_and_restore_reject_same_symlink_and_hardlink_aliases(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "online_chat.db"
            _seed_chat_database(source)
            backup = root / "backup.db"
            chat_db_backup.backup_database(source, backup)

            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(source, source)

            hardlink = root / "hardlink.db"
            os.link(source, hardlink)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(source, hardlink)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(hardlink, source)

            symlink = root / "symlink.db"
            symlink.symlink_to(source)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(source, symlink)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(symlink, root / "out.db")

            backup_hardlink = root / "backup-hardlink.db"
            os.link(backup, backup_hardlink)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.restore_database(backup, backup_hardlink)
            backup_symlink = root / "backup-symlink.db"
            backup_symlink.symlink_to(backup)
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.restore_database(backup_symlink, source)


class TestR2H08CandidateAliasAndCaddyIdentity(unittest.TestCase):
    def test_staged_candidate_uses_candidate_alias_only_until_probe_passes(self):
        from tests.test_online_chat_regressions_deploy import (
            UpgradeDockerHarness,
        )

        with UpgradeDockerHarness(self) as harness:
            upgrade.upgrade()
            staged, production = harness.creations
            staged_id = staged["id"]
            production_id = production["id"]
            staged_connects = [
                call
                for call in harness.network_calls
                if call[4] == staged_id
            ]
            self.assertTrue(staged_connects)
            self.assertTrue(
                all(
                    call[2] == upgrade.AGENT_CANDIDATE_ALIAS
                    for call in staged_connects
                ),
                staged_connects,
            )
            self.assertFalse(
                any(
                    call[2] == upgrade.AGENT_ALIAS
                    for call in staged_connects
                ),
                staged_connects,
            )
            production_connects = [
                call
                for call in harness.network_calls
                if call[4] == production_id
            ]
            self.assertTrue(
                any(
                    call[2] == upgrade.AGENT_ALIAS
                    for call in production_connects
                ),
                production_connects,
            )
            staged_urls = [
                url
                for event in harness.events
                if event[0] == "exec" and event[1] == "chat"
                for url in (event[2],)
            ]
            self.assertIn(
                "http://ikarao-agent-candidate:8080/internal/auth/chat-gate",
                staged_urls,
            )
            self.assertIn(
                "http://ikarao-agent:8080/internal/auth/chat-gate",
                staged_urls,
            )

    def test_verify_caddy_network_identity_raises_when_caddy_or_owner_missing(self):
        def caddy_container():
            return {
                "Id": "caddy-id",
                "Name": "/ikarao-caddy",
                "Image": "caddy:2",
                "Config": {"Labels": {"com.docker.compose.service": "caddy"}},
                "NetworkSettings": {
                    "Networks": {
                        upgrade.INTERNAL_NETWORK: {
                            "IPAddress": upgrade.CADDY_IP,
                            "IPAMConfig": {
                                "IPv4Address": upgrade.CADDY_IP
                            },
                            "Aliases": ["caddy"],
                        }
                    }
                },
            }

        network_with_owner = {
            "Containers": {
                "caddy-id": {
                    "Name": "ikarao-caddy",
                    "IPv4Address": upgrade.CADDY_IP + "/24",
                }
            }
        }
        with patch.object(upgrade, "containers", return_value=[]):
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.verify_caddy_network_identity(network_with_owner)
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.verify_caddy_network_identity({})
        with patch.object(
            upgrade, "containers", return_value=[caddy_container()]
        ):
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.verify_caddy_network_identity({"Containers": {}})
            result = upgrade.verify_caddy_network_identity(
                network_with_owner
            )
            self.assertEqual(result["Name"], "/ikarao-caddy")


class TestR2M02SessionIssuedPrecision(unittest.TestCase):
    def test_revocation_watermark_1000_25_does_not_revoke_login_issued_1000_90(self):
        with tempfile.TemporaryDirectory() as d:
            store = UserStore(str(Path(d) / "workbench-users.db"))
            store.setup(
                store.grant_setup(),
                "test.admin",
                "Admin",
                "synthetic-pass-123",
            )
            admin = store.users()[0]
            store.add(
                admin,
                "test.staff",
                "Staff",
                "synthetic-pass-123",
                "staff",
            )
            staff = next(
                u for u in store.users() if u["role"] == "staff"
            )
            with patch(
                "app.workbench_users.time.time", return_value=1000.90
            ):
                logged_in, limited = store.login(
                    "test.staff", "synthetic-pass-123", "t"
                )
                self.assertFalse(limited)
                self.assertIsNotNone(logged_in)
                token, _ = logged_in
                meta = store.session_with_meta(token)
            self.assertIsNotNone(meta)
            self.assertIsInstance(meta["issued_at"], float)
            self.assertNotEqual(meta["issued_at"], int(meta["issued_at"]))
            self.assertGreater(meta["issued_at"], 1000.25)
            self.assertAlmostEqual(meta["issued_at"], 1000.90, places=6)
            self.assertEqual(
                meta["expires_at"] - meta["issued_at"], 43200.0
            )
            registry = RevocationRegistry()
            registry.record_revoked_user_before(staff["id"], 1000.25)
            self.assertFalse(
                registry.is_session_revoked(
                    staff["id"], digest(token), meta["issued_at"]
                )
            )


class TestR2M03CaddyCookieAndLoopbackLauncher(unittest.TestCase):
    def test_caddyfile_minimizes_visitor_cookie_and_local_launcher_rejects_public_host(self):
        text = (PROJECT_ROOT / "deploy" / "Caddyfile").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "@has_chat_cookie header_regexp chat_cookie Cookie "
            "(?:^|;\\s*)(__Host-ikarao_chat_session=[^;]+)",
            text,
        )
        self.assertIn(
            'request_header @has_chat_cookie Cookie "{re.chat_cookie.1}"',
            text,
        )
        self.assertIn("request_header @no_chat_cookie -Cookie", text)
        for host in ("127.0.0.1", "::1", "localhost"):
            self.assertEqual(
                start_chat_local.parse_args(["--host", host]).host,
                host,
            )
        with self.assertRaises(SystemExit):
            start_chat_local.parse_args(["--host", "0.0.0.0"])
        with self.assertRaises(ValueError):
            start_chat_local.build_command(host="0.0.0.0")


class TestR2M04RateLimiterActiveBucketProtection(unittest.TestCase):
    def test_full_bucket_table_does_not_evict_active_throttled_keys(self):
        limiter = RateLimiter(clock=lambda: 0.0, max_keys=2)
        self.assertEqual(limiter.allow("k1", 1, 60, now=0), (True, 0.0))
        self.assertEqual(limiter.allow("k2", 1, 60, now=0), (True, 0.0))
        self.assertFalse(limiter.allow("k1", 1, 60, now=1)[0])
        self.assertFalse(limiter.allow("k2", 1, 60, now=1)[0])
        allowed, retry_after = limiter.allow("k3", 1, 60, now=1)
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)
        self.assertNotIn(("k3", 60.0, 1), limiter._buckets)
        # Existing active keys remain throttled.
        self.assertFalse(limiter.allow("k1", 1, 60, now=2)[0])
        self.assertFalse(limiter.allow("k2", 1, 60, now=2)[0])
        # Once old buckets expire, prune frees capacity for the new key.
        allowed_later, _ = limiter.allow("k3", 1, 60, now=61)
        self.assertTrue(allowed_later)


class TestR2M05EnvironmentIsolationStrictAllowlist(unittest.TestCase):
    def test_forbidden_cloud_credentials_and_strict_allowlist(self):
        forbidden = [
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_PROJECT",
            "GCP_SERVICE_ACCOUNT",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_ACCESS_KEY_ID",
            "AZURE_CLIENT_SECRET",
            "ANTHROPIC_API_KEY",
            "STRIPE_SECRET_KEY",
            "TWILIO_AUTH_TOKEN",
            "SENDGRID_API_KEY",
            "SMTP_PASSWORD",
            "DATABASE_URL",
            "REDIS_URL",
            "SENTRY_DSN",
            "SECRET_KEY",
            "PRIVATE_KEY",
        ]
        for key in forbidden:
            with self.subTest(key=key):
                with self.assertRaises(EnvironmentIsolationError):
                    validate_isolated_env({key: "synthetic-value"})

        allowed_env = {
            "PATH": "/usr/bin",
            "HOME": "/tmp",
            "LANG": "C.UTF-8",
            "CHAT_API_ONLINE_CHAT_ENABLED": "true",
            "CHAT_SERVICE_SECRET": "synthetic-secret",
            "CHAT_STRICT_ENV_ALLOWLIST": "true",
        }
        validate_isolated_env(allowed_env)
        with self.assertRaises(EnvironmentIsolationError):
            validate_isolated_env(
                {**allowed_env, "UNKNOWN_BUSINESS_TOKEN": "synthetic"}
            )
        compose = (
            PROJECT_ROOT / "deploy" / "docker-compose.chat.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("CHAT_STRICT_ENV_ALLOWLIST", compose)


if __name__ == "__main__":
    unittest.main()
