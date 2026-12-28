"""Milestone 2 R3 closure regression tests (B01, H01-H04, M01)."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from app.chat_config import (
    ChatConfig,
    EnvironmentIsolationError,
    validate_isolated_env,
)
from app.chat_db import (
    ChatDatabaseError,
    connect_db,
    initialize_database,
)
from app.chat_store import (
    agent_send_message_tx,
    create_conversation_tx,
    create_visitor_session_tx,
    visitor_send_message_tx,
)
from scripts import chat_db_backup, start_chat_container
from scripts import upgrade_ecs as upgrade
from tests.online_chat_test_support import (
    agent_headers,
    base_env,
    chat_client,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WIDGET_CHECKS = PROJECT_ROOT / "tests" / "online_chat_widget_vm_checks.js"
WORKBENCH_CHECKS = PROJECT_ROOT / "tests" / "online_chat_workbench_vm_checks.js"


class _NodeMixin:
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def _run_node(self, script: Path, scenario: str, *extra):
        if not self.node:
            self.skipTest("node not installed")
        result = subprocess.run(
            [self.node, str(script), scenario, *[str(item) for item in extra]],
            capture_output=True,
            text=True,
            timeout=90,
            cwd=str(PROJECT_ROOT),
        )
        self.assertEqual(
            result.returncode,
            0,
            f"{scenario} failed\nstdout={result.stdout}\nstderr={result.stderr}",
        )
        self.assertIn("OK " + scenario, result.stdout)
        return result.stdout


def _synthetic_slim_env(db_path: Path, **overrides) -> dict[str, str]:
    env = base_env(
        db_path,
        CHAT_DISK_MIN_FREE_BYTES=0,
        CHAT_DISK_CRITICAL_FREE_BYTES=0,
    )
    env.update(
        {
            "PATH": "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "LANG": "C.UTF-8",
            "HOSTNAME": "3f8c1a2b64d1",
            "PORT": "8090",
            "PYTHON_VERSION": "3.12.7",
            "PYTHON_SHA256": "8d5d4a9f6d7b0a4c",
            "PYTHON_PIP_VERSION": "24.2",
            "PYTHON_GET_PIP_URL": "https://github.com/pypa/get-pip/raw/example/get-pip.py",
            "PYTHON_GET_PIP_SHA256": "9db3e5c2a1f0",
            "GPG_KEY": "A035C8C19219BA821ECEA86B64E628F8D684696D",
            "CHAT_STRICT_ENV_ALLOWLIST": "true",
        }
    )
    env.update({k: str(v) for k, v in overrides.items()})
    return env


class TestR3B01ContainerStrictEnv(unittest.TestCase):
    def test_slim_container_env_is_cleaned_and_ready_200(self):
        with tempfile.TemporaryDirectory() as d:
            synthetic = _synthetic_slim_env(Path(d) / "online_chat.db")
            clean = start_chat_container.build_container_env(synthetic)
            self.assertNotIn("GPG_KEY", clean)
            self.assertNotIn("PYTHON_VERSION", clean)
            self.assertNotIn("PYTHON_SHA256", clean)
            self.assertEqual(clean["HOSTNAME"], "3f8c1a2b64d1")
            self.assertEqual(clean["PORT"], "8090")
            self.assertEqual(clean["CHAT_STRICT_ENV_ALLOWLIST"], "true")
            validate_isolated_env(clean)
            config = ChatConfig.from_env(clean)
            self.assertEqual(config.support_email, "support@ikarao.com")
            command = start_chat_container.build_command(clean)
            self.assertEqual(command[:2], ["uvicorn", "app.chat_api:app"])
            self.assertIn("--no-proxy-headers", command)
            self.assertEqual(command[command.index("--port") + 1], "8090")

            with chat_client(clean, seed_gate=False) as (_app, client, _service):
                ready = client.get("/ready")
                self.assertEqual(ready.status_code, 200, ready.text)
                self.assertEqual(ready.json()["status"], "ready")

            # The application allowlist still rejects GPG_KEY when the
            # entrypoint is bypassed, and also accepts the non-sensitive
            # runtime variables directly.
            raw_without_gpg = {
                key: value for key, value in synthetic.items() if key != "GPG_KEY"
            }
            validate_isolated_env(raw_without_gpg)
            with self.assertRaises(EnvironmentIsolationError):
                validate_isolated_env(synthetic)

    def test_forbidden_credentials_and_unknown_business_vars_still_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            synthetic = _synthetic_slim_env(Path(d) / "online_chat.db")
            for key, value in (
                ("AWS_SECRET_ACCESS_KEY", "synthetic-aws"),
                ("GOOGLE_APPLICATION_CREDENTIALS", "/secrets/google.json"),
                ("ACME_TOKEN", "synthetic-acme"),
                ("UNKNOWN_BIZ_VAR", "synthetic-business"),
            ):
                with self.subTest(key=key):
                    injected = dict(synthetic)
                    injected[key] = value
                    with self.assertRaises(EnvironmentIsolationError):
                        start_chat_container.build_container_env(injected)

    def test_entrypoint_execs_uvicorn_with_clean_env_and_is_packaged(self):
        with tempfile.TemporaryDirectory() as d:
            synthetic = _synthetic_slim_env(Path(d) / "online_chat.db")
            with patch.dict(os.environ, synthetic, clear=True), patch.object(
                start_chat_container.os,
                "execvpe",
            ) as execvpe:
                start_chat_container.main()
            self.assertEqual(execvpe.call_count, 1)
            executable, argv, child_env = execvpe.call_args[0]
            self.assertEqual(executable, "uvicorn")
            self.assertEqual(argv[:2], ["uvicorn", "app.chat_api:app"])
            self.assertNotIn("GPG_KEY", child_env)
            self.assertEqual(child_env["CHAT_STRICT_ENV_ALLOWLIST"], "true")
            compose = (
                PROJECT_ROOT / "deploy" / "docker-compose.chat.yml"
            ).read_text(encoding="utf-8")
            self.assertIn("scripts/start_chat_container.py", compose)
            self.assertNotIn("- uvicorn", compose)
            from scripts import package_release

            self.assertTrue(
                package_release.included(
                    PROJECT_ROOT / "scripts" / "start_chat_container.py"
                )
            )


class TestR3H01WidgetSingleFlight(_NodeMixin, unittest.TestCase):
    def test_open_send_share_connect_promise_and_preserve_draft(self):
        self._run_node(WIDGET_CHECKS, "R3_H01")


class TestR3H02WorkbenchListDecoupling(_NodeMixin, unittest.TestCase):
    def test_detail_load_switch_failure_keeps_list_preview_unread_and_alert(self):
        self._run_node(WORKBENCH_CHECKS, "R3_H02")


def _seed_message_sequence(db_path: Path, pattern: list[str]) -> dict:
    initialize_database(db_path, mode="online", now=1000)
    conn = connect_db(db_path, wal=False)
    try:
        session = create_visitor_session_tx(
            conn, session_ttl_seconds=2592000, now=2000
        )
        conv = create_conversation_tx(
            conn,
            visitor_id=session["visitor_id"],
            session_id=session["session_id"],
            client_request_id="r3-seed",
            now=2001,
        )
        conversation_id = conv["conversation"]["id"]
        version = int(conv["conversation"]["version"])
        agent_id = "a" * 32
        for index, kind in enumerate(pattern):
            if kind == "visitor":
                result = visitor_send_message_tx(
                    conn,
                    conversation_id=conversation_id,
                    visitor_id=session["visitor_id"],
                    session_id=session["session_id"],
                    client_msg_id=f"visitor-{index}",
                    body=f"visitor message {index}",
                    now=2100 + index,
                )
            elif kind == "internal":
                result = agent_send_message_tx(
                    conn,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                    agent_username="alice",
                    client_msg_id=f"internal-{index}",
                    body=f"internal note {index}",
                    visibility="internal",
                    expected_version=version,
                    actor_type="agent",
                    now=2100 + index,
                )
            else:
                raise AssertionError(kind)
            version = int(result["conversation_version"])
        return {"conversation_id": conversation_id, "agent_id": agent_id, "session": session}
    finally:
        conn.close()


class TestR3H03PaginationReadProtection(_NodeMixin, unittest.TestCase):
    def _run_case(self, pattern, *, expect_initial_read, expect_final_read):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db_path = root / "online_chat.db"
        seeded = _seed_message_sequence(db_path, pattern)
        cid = seeded["conversation_id"]
        agent_id = seeded["agent_id"]
        headers = agent_headers(user_id=agent_id, username="alice", role="staff")
        with chat_client(base_env(db_path)) as (_app, client, _service):
            detail_url = (
                f"/api/chat/agent/conversations/{cid}?expected_actor={agent_id}"
            )
            initial = client.get(detail_url, headers=headers)
            self.assertEqual(initial.status_code, 200, initial.text)
            initial_json = initial.json()
            earlier_json = None
            first_seq = min(m["seq"] for m in initial_json["messages"])
            if first_seq > 1:
                earlier = client.get(
                    detail_url + f"&before_seq={first_seq}&limit=50",
                    headers=headers,
                )
                self.assertEqual(earlier.status_code, 200, earlier.text)
                earlier_json = earlier.json()
            config = {
                "initialDetail": initial_json,
                "earlierDetail": earlier_json,
                "expectInitialRead": expect_initial_read,
                "expectFinalRead": expect_final_read,
            }
            config_path = root / "r3_h03_config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            self._run_node(WORKBENCH_CHECKS, "R3_H03", config_path)

            # DB read state remains untouched when the initial page has an
            # unloaded unread gap (the frontend sends no POST /read).
            if expect_initial_read is None:
                self.assertGreater(
                    initial_json["conversation"]["unread_count"], 0
                )
                still = client.get(detail_url, headers=headers)
                self.assertEqual(still.status_code, 200, still.text)
                self.assertEqual(
                    still.json()["conversation"]["unread_count"],
                    initial_json["conversation"]["unread_count"],
                )
            final_seq = expect_final_read
            read_response = client.post(
                f"/api/chat/agent/conversations/{cid}/read",
                headers=headers,
                json={"last_read_seq": final_seq},
            )
            self.assertEqual(read_response.status_code, 200, read_response.text)
            self.assertEqual(read_response.json()["last_read_seq"], final_seq)
            after = client.get(detail_url, headers=headers)
            self.assertEqual(after.status_code, 200, after.text)
            body = after.json()
            self.assertEqual(body["conversation"]["unread_count"], 0)
            self.assertEqual(body["agent_last_read_seq"], final_seq)

    def test_49_unread_advances_to_49(self):
        self._run_case(
            ["visitor"] * 49, expect_initial_read=49, expect_final_read=49
        )

    def test_50_unread_advances_to_50(self):
        self._run_case(
            ["visitor"] * 50, expect_initial_read=50, expect_final_read=50
        )

    def test_51_unread_blocks_then_advances_after_earlier_page(self):
        self._run_case(
            ["visitor"] * 51, expect_initial_read=None, expect_final_read=51
        )

    def test_mixed_internal_notes_exact_when_first_hidden_note_not_unread(self):
        pattern = ["internal"] + [
            "visitor" if index % 2 == 0 else "internal"
            for index in range(2, 52)
        ]
        self._run_case(
            pattern, expect_initial_read=51, expect_final_read=51
        )

    def test_mixed_internal_notes_exact_when_first_hidden_visitor_is_unread(self):
        pattern = ["visitor"] + [
            "internal" if index % 2 == 0 else "visitor"
            for index in range(2, 52)
        ]
        self._run_case(
            pattern, expect_initial_read=None, expect_final_read=51
        )


class TestR3H04DeploymentGateAndAliases(unittest.TestCase):
    def test_gate_refresh_endpoint_immediately_enables_deploy_gate(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            env = base_env(db_path)
            with chat_client(env, seed_gate=False) as (_app, client, service):
                headers = {"X-Chat-Service-Secret": "service-secret"}
                before = client.get("/internal/chat/status", headers=headers)
                self.assertEqual(before.status_code, 200, before.text)
                before_body = before.json()
                self.assertIs(before_body["local_deploy_enabled"], True)
                self.assertIs(before_body["deploy_enabled"], False)
                self.assertEqual(before_body["gate_state"], "disabled")

                probe = AsyncMock(return_value=True)
                service.workbench.chat_gate = probe
                refreshed = client.post(
                    "/internal/chat/gate-refresh", headers=headers, json={}
                )
                self.assertEqual(refreshed.status_code, 200, refreshed.text)
                body = refreshed.json()
                self.assertIs(body["refreshed"], True)
                self.assertIs(body["local_deploy_enabled"], True)
                self.assertIs(body["deploy_enabled"], True)
                self.assertEqual(body["gate_state"], "enabled")
                probe.assert_awaited_with()

                # A non-boolean or failed probe must not claim refreshed even
                # though the ordinary gate state machine still applies.
                service.gate_cache.reset()
                probe_bad = AsyncMock(return_value="true")
                service.workbench.chat_gate = probe_bad
                failed = client.post(
                    "/internal/chat/gate-refresh", headers=headers, json={}
                )
                self.assertEqual(failed.status_code, 200, failed.text)
                failed_body = failed.json()
                self.assertIs(failed_body["refreshed"], False)
                self.assertEqual(failed_body["gate_state"], "disabled")
                self.assertIs(failed_body["deploy_enabled"], False)
                self.assertTrue(failed_body.get("refresh_error"))
                service.workbench.chat_gate = probe

                rejected = client.post(
                    "/internal/chat/gate-refresh",
                    headers=headers,
                    json={"probe_url": "http://evil.invalid:8080"},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                candidate = client.post(
                    "/internal/chat/gate-refresh",
                    headers=headers,
                    json={"probe_url": "http://ikarao-agent-candidate:8080"},
                )
                self.assertEqual(candidate.status_code, 200, candidate.text)
                probe.assert_awaited_with("http://ikarao-agent-candidate:8080")
                unauthorized = client.post(
                    "/internal/chat/gate-refresh", json={}
                )
                self.assertEqual(unauthorized.status_code, 403, unauthorized.text)

    def _run_upgrade_scenario(self, mode: str):
        from tests.test_online_chat_regressions_deploy import UpgradeDockerHarness

        with UpgradeDockerHarness(
            self,
            reset_gate_on_production_start=(mode == "restart_during_upgrade"),
        ) as harness:
            if mode == "previously_disabled":
                harness.chat_service.gate_cache.on_gate_response(
                    False, time.monotonic()
                )
            before = harness.chat_service.status_payload()
            self.assertIs(before["local_deploy_enabled"], True)
            self.assertIs(before["deploy_enabled"], False)
            upgrade.upgrade()
            after = harness.chat_service.status_payload()
            self.assertIs(after["local_deploy_enabled"], True)
            self.assertIs(after["deploy_enabled"], True)
            self.assertEqual(after["gate_state"], "enabled")
            self.assertEqual(
                harness.protected_calls,
                [("fake.invalid", "synthetic", True)],
            )
            staged, production = harness.creations
            staged_id = staged["id"]
            production_id = production["id"]
            create_prod_index = next(
                index
                for index, event in enumerate(harness.events)
                if event[0] == "create" and event[2] == production_id
            )
            before_prod = [
                request
                for request in harness.exec_requests
                if harness.events.index(
                    ("exec", request["container_id"], request["url"])
                )
                < create_prod_index
            ]
            urls = [request["url"] for request in before_prod]
            self.assertIn(
                "http://chat-api:8090/internal/chat/status", urls
            )
            self.assertIn(
                "http://ikarao-agent-candidate:8080/internal/auth/chat-gate",
                urls,
            )
            self.assertTrue(
                any(
                    request["method"] == "POST"
                    and request["url"].endswith("/internal/chat/gate-refresh")
                    for request in harness.exec_requests
                )
            )
            self.assertTrue(
                any(
                    request["container_id"] == production_id
                    and request["url"].endswith("/internal/chat/status")
                    for request in harness.exec_requests
                )
            )

    def test_upgrade_completes_for_cold_start(self):
        self._run_upgrade_scenario("cold_start")

    def test_upgrade_completes_when_previously_disabled(self):
        self._run_upgrade_scenario("previously_disabled")

    def test_upgrade_completes_when_chat_api_restarts_during_upgrade(self):
        self._run_upgrade_scenario("restart_during_upgrade")

    def test_candidate_with_production_alias_is_rejected(self):
        from tests.test_online_chat_regressions_deploy import UpgradeDockerHarness

        with UpgradeDockerHarness(
            self, inject_candidate_production_alias=True
        ) as harness:
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.upgrade()
            self.assertEqual(harness.protected_calls, [])
            self.assertEqual(len(harness.creations), 1)
            self.assertTrue(
                harness.creations[0]["name"].startswith(
                    "ikarao-agent-candidate-"
                )
            )
            old = harness.rows["old"]
            self.assertTrue(old["State"]["Running"])
            self.assertEqual(old["Name"], "/ikarao-agent")
            endpoint = harness._endpoint(old)
            self.assertIn(
                upgrade.AGENT_ALIAS, endpoint.get("Aliases") or []
            )
            self.assertEqual(
                len(
                    [
                        row
                        for row in harness.rows.values()
                        if row["Name"] == "/ikarao-agent"
                    ]
                ),
                1,
            )

    def test_stage_b_failure_rolls_back_network_and_gate(self):
        from tests.test_online_chat_regressions_deploy import UpgradeDockerHarness

        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            with self.assertRaises(RuntimeError):
                upgrade.upgrade()
            old = harness.rows["old"]
            self.assertTrue(old["State"]["Running"])
            self.assertEqual(old["Name"], "/ikarao-agent")
            endpoint = harness._endpoint(old)
            self.assertEqual(
                (endpoint.get("IPAMConfig") or {}).get("IPv4Address"),
                "172.30.10.11",
            )
            self.assertIn(
                upgrade.AGENT_ALIAS, endpoint.get("Aliases") or []
            )
            self.assertIs(
                harness.chat_service.status_payload()["deploy_enabled"], True
            )
            self.assertGreaterEqual(
                sum(
                    1
                    for request in harness.exec_requests
                    if request["url"].endswith("/internal/chat/gate-refresh")
                ),
                2,
            )

    def test_network_verification_rejects_dual_aliases_directly(self):
        container = {
            "NetworkSettings": {
                "Networks": {
                    upgrade.INTERNAL_NETWORK: {
                        "IPAddress": "172.30.10.10",
                        "IPAMConfig": {"IPv4Address": "172.30.10.10"},
                        "Aliases": [
                            upgrade.AGENT_CANDIDATE_ALIAS,
                            upgrade.AGENT_ALIAS,
                        ],
                    }
                }
            }
        }
        with patch.object(upgrade, "inspect", return_value=container):
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.verify_agent_internal_network_running(
                    "candidate",
                    "172.30.10.10",
                    alias=upgrade.AGENT_CANDIDATE_ALIAS,
                )
            with self.assertRaises(upgrade.DeploymentPreflightError):
                upgrade.verify_agent_internal_network_prestart(
                    "candidate",
                    "172.30.10.10",
                    alias=upgrade.AGENT_CANDIDATE_ALIAS,
                )


class TestR3M01BackupAndInitFailureSafety(unittest.TestCase):
    def test_restore_aborts_when_directory_open_fails(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            seed = _seed_message_sequence(target, ["visitor"])
            backup_source = root / "backup-source.db"
            backup_seed = _seed_message_sequence(backup_source, ["visitor"])
            backup_path = root / "backup.db"
            chat_db_backup.backup_database(backup_source, backup_path)

            real_open = os.open

            def failing_open(path, flags, *args, **kwargs):
                try:
                    if Path(path).resolve() == root.resolve():
                        raise PermissionError(13, "denied directory open", str(path))
                except OSError as exc:
                    if isinstance(exc, PermissionError):
                        raise
                    raise
                return real_open(path, flags, *args, **kwargs)

            with patch.object(
                chat_db_backup.os, "open", side_effect=failing_open
            ):
                with self.assertRaises(OSError):
                    chat_db_backup.restore_database(backup_path, target)

            self.assertTrue(target.is_file())
            self.assertEqual(list(root.glob(target.name + ".bak.*")), [])
            conn = connect_db(target, wal=False)
            try:
                old_exists = conn.execute(
                    "SELECT id FROM chat_visitors WHERE id=?",
                    (seed["session"]["visitor_id"],),
                ).fetchone()
                new_exists = conn.execute(
                    "SELECT id FROM chat_visitors WHERE id=?",
                    (backup_seed["session"]["visitor_id"],),
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(old_exists)
            self.assertIsNone(new_exists)

    def test_fsync_dir_ignores_einval_ebadf_but_raises_other_errors(self):
        import errno

        with tempfile.TemporaryDirectory() as d:
            with patch.object(
                chat_db_backup.os,
                "fsync",
                side_effect=OSError(errno.EINVAL, "einval"),
            ):
                chat_db_backup._fsync_dir(Path(d))
            with patch.object(
                chat_db_backup.os,
                "fsync",
                side_effect=OSError(errno.EBADF, "ebadf"),
            ):
                chat_db_backup._fsync_dir(Path(d))
            with patch.object(
                chat_db_backup.os,
                "fsync",
                side_effect=OSError(errno.EIO, "eio"),
            ):
                with self.assertRaises(OSError):
                    chat_db_backup._fsync_dir(Path(d))

    def test_init_rejects_zero_byte_main_with_residual_backup(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            target.write_bytes(b"")
            residual = Path(str(target) + ".bak.42.deadbeef")
            residual.write_bytes(b"synthetic old backup")
            with self.assertRaises(ChatDatabaseError):
                initialize_database(target, mode="online")
            self.assertEqual(target.stat().st_size, 0)
            self.assertTrue(residual.exists())

    def test_init_refuses_when_residual_enumeration_fails(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "online_chat.db"
            with patch.object(
                Path, "iterdir", side_effect=PermissionError("denied")
            ):
                with self.assertRaises(ChatDatabaseError):
                    initialize_database(target, mode="online")
            self.assertFalse(target.exists())
            with patch.object(
                Path, "glob", side_effect=PermissionError("denied")
            ):
                with self.assertRaises(ChatDatabaseError):
                    initialize_database(target, mode="online")
            self.assertFalse(target.exists())


class TestR4M01WidgetSendWaitsForConnectPromise(_NodeMixin, unittest.TestCase):
    def test_send_waits_for_initial_snapshot_preserves_ack_retry_id_and_503_draft(self):
        self._run_node(WIDGET_CHECKS, "R4_M01")


class TestR5H01RollbackGateRefreshRetry(unittest.TestCase):
    def test_rollback_gate_refresh_retries_transient_failure_then_succeeds(self):
        ok = {
            "refreshed": True,
            "gate_state": "enabled",
            "deploy_enabled": True,
        }
        calls = []

        def trigger(container_id, secret):
            calls.append((container_id, secret))
            if len(calls) == 1:
                raise RuntimeError("Internal auth probe failed: status=0")
            return ok

        with patch.object(
            upgrade, "trigger_chat_gate_refresh", side_effect=trigger
        ), patch.object(upgrade.time, "sleep", lambda *args, **kwargs: None):
            result = upgrade.trigger_rollback_chat_gate_refresh(
                "old", "secret"
            )
        self.assertEqual(result, ok)
        self.assertEqual(calls, [("old", "secret"), ("old", "secret")])

    def test_rollback_gate_refresh_exhaustion_raises_rollback_failed(self):
        calls = []

        def trigger(container_id, secret):
            calls.append((container_id, secret))
            raise RuntimeError("Internal auth probe failed: status=0")

        with patch.object(
            upgrade, "trigger_chat_gate_refresh", side_effect=trigger
        ), patch.object(upgrade.time, "sleep", lambda *args, **kwargs: None):
            with self.assertRaisesRegex(RuntimeError, "Rollback failed"):
                upgrade.trigger_rollback_chat_gate_refresh("old", "secret")
        self.assertEqual(len(calls), 3)


class TestR6H01GateRefreshUsesConfiguredChatApiUrl(unittest.TestCase):
    def test_production_and_rollback_gate_refresh_use_agent_chat_api_url(self):
        from tests.test_online_chat_regressions_deploy import UpgradeDockerHarness

        custom_url = "http://ikarao-chat-api:8090"
        expected_refresh_url = custom_url + "/internal/chat/gate-refresh"
        with UpgradeDockerHarness(self, fail_protected_https=True) as harness:
            harness.old["Config"]["Env"].append(
                f"CHAT_API_INTERNAL_URL={custom_url}"
            )
            chat_endpoint = harness.rows["chat"]["NetworkSettings"]["Networks"][
                upgrade.INTERNAL_NETWORK
            ]
            chat_endpoint["Aliases"].append("ikarao-chat-api")

            with self.assertRaises(RuntimeError):
                upgrade.upgrade()

            staged, production = harness.creations
            production_id = production["id"]
            refresh_requests = [
                request
                for request in harness.exec_requests
                if request["url"].endswith("/internal/chat/gate-refresh")
            ]
            self.assertGreaterEqual(len(refresh_requests), 2)
            self.assertEqual(
                {request["container_id"] for request in refresh_requests},
                {production_id, "old"},
            )
            for request in refresh_requests:
                self.assertEqual(request["url"], expected_refresh_url)
            self.assertFalse(
                any(
                    request["url"].startswith("http://chat-api:8090/")
                    and request["url"].endswith("/internal/chat/gate-refresh")
                    for request in harness.exec_requests
                )
            )
            self.assertTrue(
                any(
                    request["container_id"] == staged["id"]
                    and request["url"] == custom_url + "/internal/chat/status"
                    for request in harness.exec_requests
                )
            )


class TestR6M01PackagingExcludesChatDataAndEnvFiles(unittest.TestCase):
    def test_included_rejects_data_chat_and_env_credentials_in_both_packagers(self):
        from scripts import package_github_update, package_release

        blocked = [
            PROJECT_ROOT / ".data-chat" / "state.json",
            PROJECT_ROOT / ".data-chat" / "note.txt",
            PROJECT_ROOT / "deploy" / "chat.env",
        ]
        allowed = [
            PROJECT_ROOT / ".env.example",
            PROJECT_ROOT / "requirements-chat.txt",
            PROJECT_ROOT / "deploy" / "Dockerfile.chat",
        ]
        with patch.object(Path, "is_file", return_value=True), patch.object(
            Path, "is_symlink", return_value=False
        ):
            for module in (package_release, package_github_update):
                for path in blocked:
                    with self.subTest(module=module.__name__, path=str(path)):
                        self.assertFalse(module.included(path))
                for path in allowed:
                    with self.subTest(module=module.__name__, path=str(path)):
                        self.assertTrue(module.included(path))


class TestR5M01WidgetRetryablePendingSend(_NodeMixin, unittest.TestCase):
    def test_retryable_http_and_network_failures_reuse_client_msg_id_with_real_sqlite(self):
        stdout = self._run_node(WIDGET_CHECKS, "R5_M01")
        result_line = next(
            line
            for line in stdout.splitlines()
            if line.startswith("R5_M01_RESULT ")
        )
        results = json.loads(result_line[len("R5_M01_RESULT ") :])
        self.assertEqual(
            [item["failure"] for item in results],
            ["500", "502", "504", "network"],
        )
        for item in results:
            with self.subTest(failure=item["failure"]):
                posted_ids = item["clientMsgIds"]
                self.assertEqual(len(posted_ids), 2)
                first_id, retry_id = posted_ids
                self.assertEqual(first_id, retry_id)
                with tempfile.TemporaryDirectory() as d:
                    db_path = Path(d) / "online_chat.db"
                    initialize_database(db_path, mode="online", now=1000)
                    conn = connect_db(db_path, wal=False)
                    try:
                        session = create_visitor_session_tx(
                            conn,
                            session_ttl_seconds=2592000,
                            now=2000,
                        )
                        conv = create_conversation_tx(
                            conn,
                            visitor_id=session["visitor_id"],
                            session_id=session["session_id"],
                            client_request_id=f"r5-m01-{item['failure']}",
                            now=2001,
                        )
                        conversation_id = conv["conversation"]["id"]
                        first = visitor_send_message_tx(
                            conn,
                            conversation_id=conversation_id,
                            visitor_id=session["visitor_id"],
                            session_id=session["session_id"],
                            client_msg_id=first_id,
                            body=item["body"],
                            now=3000,
                        )
                        self.assertFalse(first["duplicate"])
                        retry = visitor_send_message_tx(
                            conn,
                            conversation_id=conversation_id,
                            visitor_id=session["visitor_id"],
                            session_id=session["session_id"],
                            client_msg_id=retry_id,
                            body=item["body"],
                            now=3001,
                        )
                        self.assertTrue(retry["duplicate"])
                        self.assertEqual(
                            retry["message"]["id"], first["message"]["id"]
                        )
                        count = conn.execute(
                            "SELECT COUNT(*) FROM chat_messages "
                            "WHERE conversation_id=? AND sender_type='visitor'",
                            (conversation_id,),
                        ).fetchone()[0]
                        self.assertEqual(count, 1)
                    finally:
                        conn.close()


class TestR4H01GateRefreshRefreshedContract(unittest.TestCase):
    def _run_upgrade_case(
        self,
        *,
        age_sec,
        gate_mock,
        expected_refreshed,
        expected_gate_state,
        expected_deploy_enabled,
        upgrade_succeeds,
    ):
        from tests.test_online_chat_regressions_deploy import UpgradeDockerHarness

        with UpgradeDockerHarness(self) as harness:
            if age_sec is not None:
                harness.chat_service.gate_cache.on_gate_response(
                    True, time.monotonic() - age_sec
                )
            harness.chat_service.workbench.chat_gate = gate_mock
            if upgrade_succeeds:
                upgrade.upgrade()
            else:
                with self.assertRaisesRegex(
                    RuntimeError, "Rollback failed|gate refresh"
                ):
                    upgrade.upgrade()
            production_refreshes = [
                request
                for request in harness.internal_requests
                if request["path"] == "/internal/chat/gate-refresh"
                and request["source_ip"] == "172.30.10.10"
            ]
            self.assertEqual(len(production_refreshes), 1)
            request = production_refreshes[0]
            self.assertEqual(request["status"], 200, request)
            body = request["body"]
            self.assertIs(body.get("refreshed"), expected_refreshed)
            self.assertEqual(body.get("gate_state"), expected_gate_state)
            self.assertIs(
                body.get("deploy_enabled"), expected_deploy_enabled
            )
            if expected_refreshed:
                self.assertNotIn("refresh_error", body)
            else:
                self.assertTrue(body.get("refresh_error"))
            if upgrade_succeeds:
                current = harness.chat_service.status_payload()
                self.assertEqual(current["gate_state"], "enabled")
                self.assertIs(current["deploy_enabled"], True)
                result = json.loads(
                    (harness.backup / "deployment-result.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertTrue(result["online_chat_enabled"])
            else:
                self.assertTrue(harness.rows["old"]["State"]["Running"])

    def test_fresh_valid_cache_plus_timeout_refreshed_false_and_upgrade_rejected(self):
        self._run_upgrade_case(
            age_sec=3.0,
            gate_mock=AsyncMock(side_effect=asyncio.TimeoutError()),
            expected_refreshed=False,
            expected_gate_state="enabled",
            expected_deploy_enabled=True,
            upgrade_succeeds=False,
        )

    def test_expired_cache_degraded_plus_timeout_refreshed_false_and_upgrade_rejected(self):
        self._run_upgrade_case(
            age_sec=1000.0,
            gate_mock=AsyncMock(side_effect=asyncio.TimeoutError()),
            expected_refreshed=False,
            expected_gate_state="degraded",
            expected_deploy_enabled=True,
            upgrade_succeeds=False,
        )

    def test_current_gate_probe_success_refreshed_true_and_upgrade_passes(self):
        self._run_upgrade_case(
            age_sec=None,
            gate_mock=AsyncMock(return_value=True),
            expected_refreshed=True,
            expected_gate_state="enabled",
            expected_deploy_enabled=True,
            upgrade_succeeds=True,
        )


class TestR4ContainerDeliveryCompleteness(unittest.TestCase):
    def test_chat_dockerfile_is_isolated_port_8090_and_root_Dockerfile_has_entrypoint(self):
        chat_docker = (
            PROJECT_ROOT / "deploy" / "Dockerfile.chat"
        ).read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", chat_docker)
        self.assertRegex(chat_docker, r"(?m)^ENV .*\bPORT=8090\b")
        self.assertIn(
            'CMD ["python3", "scripts/start_chat_container.py"]', chat_docker
        )
        self.assertIn("COPY app/ ./app/", chat_docker)
        self.assertIn(
            "COPY scripts/start_chat_container.py ./scripts/start_chat_container.py",
            chat_docker,
        )
        for forbidden in (
            "mcp_servers/",
            "skills/",
            "rules/",
            "tesseract",
        ):
            self.assertNotIn(forbidden, chat_docker)

        root_docker = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(root_docker, r"(?m)^ENV .*\bPORT=8080\b")
        self.assertIn(
            "COPY scripts/start_chat_container.py scripts/start_chat_container.py",
            root_docker,
        )
        self.assertIn(
            'CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]',
            root_docker,
        )

    def test_compose_and_caddy_align_on_explicit_port_8090_and_packaging_includes_chat_dockerfile(self):
        compose = (
            PROJECT_ROOT / "deploy" / "docker-compose.chat.yml"
        ).read_text(encoding="utf-8")
        caddy = (
            PROJECT_ROOT / "deploy" / "Caddyfile"
        ).read_text(encoding="utf-8")
        self.assertIn("build:", compose)
        self.assertIn("context: ..", compose)
        self.assertIn("dockerfile: deploy/Dockerfile.chat", compose)
        self.assertIn('PORT: "8090"', compose)
        self.assertIn(
            'command: ["python3", "scripts/start_chat_container.py"]', compose
        )
        caddy_ports = set(re.findall(r"chat-api:(\d+)", caddy))
        self.assertEqual(caddy_ports, {"8090"})

        from scripts import package_github_update, package_release

        chat_dockerfile = PROJECT_ROOT / "deploy" / "Dockerfile.chat"
        self.assertTrue(package_release.included(chat_dockerfile))
        self.assertTrue(package_github_update.included(chat_dockerfile))
        self.assertEqual(
            start_chat_container.build_command({"PORT": "8090"})[
                start_chat_container.build_command({"PORT": "8090"}).index(
                    "--port"
                )
                + 1
            ],
            "8090",
        )


class TestR5M02ChatMinimalRequirements(unittest.TestCase):
    def test_requirements_chat_is_minimal_locked_and_excludes_email_ai_ocr(self):
        requirements_path = PROJECT_ROOT / "requirements-chat.txt"
        text = requirements_path.read_text(encoding="utf-8")
        entries = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(
            entries,
            [
                "fastapi==0.115.6",
                "uvicorn[standard]==0.32.1",
                "httpx==0.28.1",
            ],
        )
        root_requirements = (
            PROJECT_ROOT / "requirements.txt"
        ).read_text(encoding="utf-8")
        for entry in entries:
            self.assertIn(entry, root_requirements)
        constraints = (
            PROJECT_ROOT / "constraints-tested.txt"
        ).read_text(encoding="utf-8")
        for locked in (
            "fastapi==0.115.6",
            "uvicorn==0.32.1",
            "httpx==0.28.1",
        ):
            self.assertIn(locked, constraints)
        lowered = text.lower()
        for forbidden in (
            "google-genai",
            "google-api-python-client",
            "google-auth-oauthlib",
            "google-auth",
            "google-cloud-firestore",
            "mcp",
            "cryptography",
            "pycryptodome",
            "pymupdf",
            "pillow",
            "openpyxl",
            "zxing-cpp",
        ):
            self.assertNotIn(forbidden, lowered)

    def test_dockerfile_chat_uses_minimal_requirements(self):
        dockerfile = (
            PROJECT_ROOT / "deploy" / "Dockerfile.chat"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "COPY requirements-chat.txt constraints-tested.txt ./",
            dockerfile,
        )
        self.assertIn(
            "RUN pip install --no-cache-dir --only-binary=:all: "
            "-r requirements-chat.txt -c constraints-tested.txt && pip check",
            dockerfile,
        )
        self.assertNotIn("requirements.txt", dockerfile)

    def test_packaging_scripts_include_minimal_requirements_and_imports_are_covered(self):
        from scripts import package_github_update, package_release

        requirements_path = PROJECT_ROOT / "requirements-chat.txt"
        self.assertTrue(package_release.included(requirements_path))
        self.assertTrue(
            package_github_update.included(requirements_path)
        )
        self.assertIn(
            "requirements-chat.txt",
            Path(package_release.__file__).read_text(encoding="utf-8"),
        )
        self.assertIn(
            "requirements-chat.txt",
            Path(package_github_update.__file__).read_text(
                encoding="utf-8"
            ),
        )

        direct = {"fastapi", "uvicorn", "httpx"}
        transitive = {
            "pydantic": "fastapi",
            "pydantic_core": "fastapi",
            "starlette": "fastapi",
            "anyio": "fastapi",
            "typing_extensions": "fastapi",
        }
        local_roots = {"app", "scripts"}
        stdlib = set(sys.stdlib_module_names)
        checked_files = sorted(
            list((PROJECT_ROOT / "app").glob("chat_*.py"))
            + [PROJECT_ROOT / "scripts" / "start_chat_container.py"]
        )
        imported_third_party = set()
        for path in checked_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".")[0] for alias in node.names]
                elif (
                    isinstance(node, ast.ImportFrom)
                    and not node.level
                    and node.module
                ):
                    names = [node.module.split(".")[0]]
                for name in names:
                    if name in local_roots or name in stdlib:
                        continue
                    imported_third_party.add(name)
                    self.assertTrue(
                        name in direct or name in transitive,
                        f"{path.name} imports {name} not covered by "
                        "requirements-chat.txt",
                    )
        self.assertIn("fastapi", imported_third_party)
        self.assertIn("httpx", imported_third_party)


if __name__ == "__main__":
    unittest.main()
