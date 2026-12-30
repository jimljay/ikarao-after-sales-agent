"""Launcher isolation, backup/restore and ECS upgrade compatibility tests."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.chat_config import CHAT_ENV_ALLOWED_KEYS, validate_isolated_env
from app.chat_db import initialize_database
from app.chat_store import create_visitor_session_tx
from app.workbench_page import render_workbench_html

from scripts import chat_db_backup
from scripts import start_chat_local
from scripts import upgrade_ecs as upgrade


class TestStartChatLocal(unittest.TestCase):
    def test_chat_env_keys_matches_config_allowlist(self):
        self.assertEqual(
            set(start_chat_local.CHAT_ENV_KEYS),
            set(CHAT_ENV_ALLOWED_KEYS),
        )
        self.assertEqual(
            tuple(start_chat_local.CHAT_ENV_KEYS),
            tuple(sorted(CHAT_ENV_ALLOWED_KEYS)),
        )

    def test_clean_env_strips_sensitive_shell_and_file_values(self):
        source = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/home",
            "LANG": "zh_CN.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "GMAIL_CLIENT_ID": "secret-gmail",
            "GMAIL_REFRESH_TOKEN": "secret-refresh",
            "LLM_API_KEY": "secret-llm",
            "LINGXING_APP_ID": "secret-erp",
            "METABASE_API_KEY": "secret-bi",
            "COMPANY_SN_LOOKUP_TOKEN": "secret-sn",
            "R2_SECRET": "secret-r2",
            "CHAT_SERVICE_SECRET": "service-secret",
            "CHAT_MAX_BODY_BYTES": "65536",
            "UNRELATED_RUNTIME_SECRET": "drop-me",
        }
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env.chat"
            env_file.write_text(
                "CHAT_API_ONLINE_CHAT_ENABLED=true\n"
                "CHAT_SUPPORT_EMAIL=support@ikarao.com\n"
                "GMAIL_REFRESH_TOKEN=file-secret\n"
                "LLM_API_KEY=file-llm-secret\n",
                encoding="utf-8",
            )
            clean = start_chat_local.build_clean_env(source, env_file=env_file)
            validate_isolated_env(clean)
            for key in (
                "GMAIL_CLIENT_ID",
                "GMAIL_REFRESH_TOKEN",
                "LLM_API_KEY",
                "LINGXING_APP_ID",
                "METABASE_API_KEY",
                "COMPANY_SN_LOOKUP_TOKEN",
                "R2_SECRET",
                "UNRELATED_RUNTIME_SECRET",
            ):
                self.assertNotIn(key, clean)
            self.assertEqual(clean["PATH"], "/usr/bin")
            self.assertEqual(clean["HOME"], "/tmp/home")
            self.assertEqual(clean["CHAT_SERVICE_SECRET"], "service-secret")
            self.assertEqual(clean["CHAT_MAX_BODY_BYTES"], "65536")
            self.assertEqual(clean["CHAT_API_ONLINE_CHAT_ENABLED"], "true")
            self.assertEqual(clean["CHAT_SUPPORT_EMAIL"], "support@ikarao.com")
            self.assertEqual(clean["ONLINE_CHAT_DB_PATH"], ".data-chat/online_chat.db")
            self.assertEqual(clean["CHAT_COOKIE_SECURE"], "false")
            self.assertEqual(clean["CHAT_REQUIRE_HTTPS"], "false")
            self.assertEqual(clean["ONLINE_CHAT_ALLOW_INSECURE_LOCAL"], "true")

    def test_phase2_whitelist_keys_pass_through_and_sensitive_values_stripped(self):
        source = {
            "PATH": "/usr/bin",
            "CHAT_STRICT_ENV_ALLOWLIST": "true",
            "CHAT_ATTACHMENTS_ENABLED": "true",
            "CHAT_R2_BUCKET": "source-bucket",
            "CHAT_R2_ACCESS_KEY_ID": "source-access-key",
            "CHAT_R2_SECRET_ACCESS_KEY": "source-chat-r2-secret",
            "CHAT_IDENTITY_HMAC_SECRET": "identity-secret-value",
            "CHAT_SHOPIFY_ASSERTION_SECRET": "shopify-assertion-secret-value",
            "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET": "email-webhook-secret-value",
            "GMAIL_TOKEN": "secret-gmail",
            "R2_SECRET_ACCESS_KEY": "secret-r2",
            "SHOPIFY_ADMIN_TOKEN": "secret-shopify-admin",
            "LLM_API_KEY": "secret-llm",
        }
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env.chat"
            env_file.write_text(
                "CHAT_ATTACHMENTS_ENABLED=true\n"
                "CHAT_R2_BUCKET=file-bucket\n"
                "CHAT_R2_ACCESS_KEY_ID=file-access-key\n"
                "CHAT_R2_SECRET_ACCESS_KEY=file-chat-r2-secret\n"
                "CHAT_SHOPIFY_ASSERTION_SECRET=file-shopify-assertion-secret\n"
                "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET=file-email-webhook-secret\n"
                "GMAIL_TOKEN=file-gmail-token\n"
                "SHOPIFY_ADMIN_TOKEN=file-shopify-admin-token\n",
                encoding="utf-8",
            )
            clean = start_chat_local.build_clean_env(
                source,
                env_file=env_file,
                overrides={
                    "CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET": "override-webhook-secret",
                    "GMAIL_TOKEN": "override-gmail-token",
                },
            )
            validate_isolated_env(clean)
            self.assertEqual(clean["CHAT_STRICT_ENV_ALLOWLIST"], "true")
            self.assertEqual(clean["CHAT_ATTACHMENTS_ENABLED"], "true")
            self.assertEqual(clean["CHAT_R2_BUCKET"], "file-bucket")
            self.assertEqual(clean["CHAT_R2_ACCESS_KEY_ID"], "file-access-key")
            self.assertEqual(
                clean["CHAT_R2_SECRET_ACCESS_KEY"], "file-chat-r2-secret"
            )
            self.assertEqual(
                clean["CHAT_IDENTITY_HMAC_SECRET"], "identity-secret-value"
            )
            self.assertEqual(
                clean["CHAT_SHOPIFY_ASSERTION_SECRET"],
                "file-shopify-assertion-secret",
            )
            self.assertEqual(
                clean["CHAT_EMAIL_CHALLENGE_WEBHOOK_SECRET"],
                "override-webhook-secret",
            )
            for key in (
                "GMAIL_TOKEN",
                "R2_SECRET_ACCESS_KEY",
                "SHOPIFY_ADMIN_TOKEN",
                "LLM_API_KEY",
            ):
                self.assertNotIn(key, clean)

    def test_script_entrypoint_dry_run_returns_zero(self):
        project_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as d:
            missing_env = Path(d) / ".env.chat"
            completed = subprocess.run(
                [
                    sys.executable,
                    "scripts/start_chat_local.py",
                    "--dry-run",
                    "--env-file",
                    str(missing_env),
                ],
                cwd=str(project_root),
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("app.chat_api:app", completed.stdout)

    def test_command_is_single_worker_no_proxy_headers_on_loopback(self):
        command = start_chat_local.build_command()
        self.assertEqual(command[0], sys.executable)
        self.assertIn("app.chat_api:app", command)
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        self.assertEqual(command[command.index("--port") + 1], "8091")
        self.assertEqual(command[command.index("--workers") + 1], "1")
        self.assertIn("--no-proxy-headers", command)
        self.assertIn("--no-server-header", command)


class TestChatDbBackupRestore(unittest.TestCase):
    def _seed_database(self, path: Path):
        initialize_database(path, mode="online")
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            session = create_visitor_session_tx(conn, session_ttl_seconds=2592000)
            conn.commit()
            visitor_id = session["visitor_id"]
            session_id = session["session"]["id"] if isinstance(session.get("session"), dict) else session["session_id"]
            conn.execute(
                "INSERT INTO chat_identity_challenges(id,token_hash,purpose,visitor_id,session_id,subject_hash,expires_at,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    "chal-1",
                    "a" * 64,
                    "verify_email",
                    visitor_id,
                    session_id,
                    "b" * 64,
                    int(time.time()) + 3600,
                    int(time.time()),
                ),
            )
            conn.commit()
            original_epoch = conn.execute(
                "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
            ).fetchone()[0]
            return visitor_id, session_id, original_epoch
        finally:
            conn.close()

    def test_online_backup_and_atomic_restore_rotation_revoke_consume(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "online_chat.db"
            backup_path = root / "backups" / "online_chat.backup.db"
            restored = root / "restored" / "online_chat.db"
            visitor_id, session_id, original_epoch = self._seed_database(source)
            result = chat_db_backup.backup_database(source, backup_path)
            self.assertEqual(result["integrity"], "ok")
            self.assertEqual(result["db_epoch"], original_epoch)
            self.assertTrue(backup_path.is_file())
            self.assertEqual(backup_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(backup_path.with_name(backup_path.name + "-wal").exists())

            restore_result = chat_db_backup.restore_database(backup_path, restored)
            new_epoch = restore_result["db_epoch"]
            self.assertNotEqual(new_epoch, original_epoch)
            self.assertEqual(len(new_epoch), 32)
            self.assertEqual(restore_result["integrity"], "ok")
            self.assertGreaterEqual(restore_result["revoked_sessions"], 1)
            self.assertGreaterEqual(restore_result["consumed_challenges"], 1)
            # The source backup remains untouched and its session is still live.
            with sqlite3.connect(backup_path) as original_conn:
                self.assertEqual(
                    original_conn.execute(
                        "SELECT revoked_at FROM chat_sessions WHERE id=?", (session_id,)
                    ).fetchone()[0],
                    None,
                )
                self.assertEqual(
                    original_conn.execute(
                        "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                    ).fetchone()[0],
                    original_epoch,
                )
            with sqlite3.connect(restored) as conn:
                self.assertEqual(
                    conn.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT db_epoch FROM chat_runtime_state WHERE id=1"
                    ).fetchone()[0],
                    new_epoch,
                )
                revoked_at = conn.execute(
                    "SELECT revoked_at FROM chat_sessions WHERE id=?", (session_id,)
                ).fetchone()[0]
                self.assertIsNotNone(revoked_at)
                consumed_at = conn.execute(
                    "SELECT consumed_at FROM chat_identity_challenges WHERE id='chal-1'"
                ).fetchone()[0]
                self.assertIsNotNone(consumed_at)
                self.assertEqual(
                    conn.execute(
                        "SELECT visitor_id FROM chat_sessions WHERE id=?", (session_id,)
                    ).fetchone()[0],
                    visitor_id,
                )

    def test_backup_rejects_non_chat_database_without_partial_output(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "other.db"
            with sqlite3.connect(source) as conn:
                conn.execute("CREATE TABLE unrelated(id INTEGER)")
                conn.commit()
            out = root / "out.db"
            with self.assertRaises(chat_db_backup.ChatBackupError):
                chat_db_backup.backup_database(source, out)
            self.assertFalse(out.exists())
            self.assertEqual(list(root.glob("out.db.tmp.*")), [])


class FakeHttpsResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getheaders(self):
        return []


class TestProtectedHttpsSourceComparison(unittest.TestCase):
    def _run(self, served_enabled, expected_enabled, tamper=False):
        served_nonce = "nonce123"
        html = render_workbench_html(online_chat_enabled=served_enabled, nonce=served_nonce)
        if tamper:
            html = html.replace("IKARAO", "TAMPERED")

        class FakeConnection:
            def __init__(self, *args, **kwargs):
                self.path = None
                self.headers = {}

            def _create_connection(self, *args, **kwargs):
                return None

            def request(self, method, path, body=None, headers=None):
                self.path = path
                self.headers = headers or {}

            def getresponse(self):
                if self.path == "/workbench":
                    return FakeHttpsResponse(200, html.encode("utf-8"))
                return FakeHttpsResponse(401, b"{}")

            def close(self):
                return None

        with patch.object(upgrade.http.client, "HTTPSConnection", FakeConnection):
            upgrade.protected_https(
                "workbench.invalid",
                "cron-secret",
                expected_online_chat_enabled=expected_enabled,
            )

    def test_protected_https_accepts_matching_enabled_and_disabled_source(self):
        self._run(False, False)
        self._run(True, True)

    def test_protected_https_rejects_wrong_switch_and_tampered_page(self):
        with self.assertRaisesRegex(RuntimeError, "exact new workbench source"):
            self._run(True, False)
        with self.assertRaisesRegex(RuntimeError, "exact new workbench source"):
            self._run(True, True, tamper=True)


class UpgradeChatHarness:
    """In-memory Docker fake supporting optional internal chat network/probes."""

    def __init__(self, testcase, *, enabled=False):
        self.tc = testcase
        self.tmp = tempfile.TemporaryDirectory()
        testcase.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.volume = root / "data"
        self.volume.mkdir()
        self.backup = root / "backup"
        self.candidate = "sha256:" + "1" * 64
        self.fail_probe_path = None
        self.protected_calls = []
        self.network_calls = []
        self.exec_calls = []
        agent_env = [
            "CRON_SHARED_SECRET=synthetic",
            "MAIL_SYNC_ENABLED=false",
        ]
        if enabled:
            agent_env.extend(
                [
                    "AGENT_ONLINE_CHAT_ENABLED=true",
                    "WORKBENCH_FORWARD_AUTH_SECRET=forward-secret",
                    "CHAT_SERVICE_SECRET=service-secret",
                    "WORKBENCH_TRUSTED_PROXY_IPS=172.30.10.2",
                    "WORKBENCH_TRUSTED_INTERNAL_IPS=172.30.10.20",
                ]
            )
        self.old = {
            "Id": "old",
            "Name": "/ikarao-agent",
            "State": {"Running": True},
            "Config": {"Env": agent_env, "Cmd": ["work"]},
            "HostConfig": {
                "RestartPolicy": {"Name": "always"},
                "NetworkMode": "bridge",
                "PortBindings": {},
            },
            "Mounts": [
                {
                    "Source": str(self.volume),
                    "Destination": "/app/.data",
                    "Type": "bind",
                    "RW": True,
                }
            ],
            "NetworkSettings": {"Networks": {"bridge": {}}},
        }
        self.rows = {"old": self.old}
        if enabled:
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
                    "NetworkMode": "ikarao-chat-internal",
                    "PortBindings": {},
                },
                "Mounts": [],
                "NetworkSettings": {
                    "Networks": {
                        "ikarao-chat-internal": {
                            "IPAddress": "172.30.10.2",
                            "IPAMConfig": {"IPv4Address": "172.30.10.2"},
                            "Aliases": ["caddy"],
                        }
                    }
                },
            }
            self.rows["chat"] = {
                "Id": "chat",
                "Name": "/ikarao-chat-api",
                "State": {"Running": True},
                "Image": "sha256:" + "c" * 64,
                "Config": {
                    "Env": [
                        "CHAT_API_ONLINE_CHAT_ENABLED=true",
                        "CHAT_SERVICE_SECRET=service-secret",
                        "CHAT_INTERNAL_PROXY_SECRET=internal-secret",
                        "CHAT_TRUSTED_PROXY_IPS=172.30.10.2",
                        "CHAT_TRUSTED_INTERNAL_IPS=172.30.10.10,172.30.10.11",
                    ]
                },
                "Mounts": [
                    {
                        "Source": "/outside/ikarao-chat-data",
                        "Destination": "/app/.data",
                        "Type": "volume",
                        "Name": "ikarao-chat-data",
                        "RW": True,
                    }
                ],
                "NetworkSettings": {
                    "Networks": {
                        "ikarao-chat-internal": {
                            "IPAddress": "172.30.10.20",
                            "Aliases": ["chat-api"],
                        }
                    }
                },
            }
        self.network = {
            "Name": "ikarao-chat-internal",
            "Internal": True,
            "IPAM": {"Config": [{"Subnet": "172.30.10.0/24"}]},
        }
        if enabled:
            self.network["Containers"] = {
                "caddy": {
                    "Name": "ikarao-caddy",
                    "IPv4Address": "172.30.10.2/24",
                }
            }
        self.patches = [
            patch.object(upgrade, "CURRENT", root / "current"),
            patch.object(upgrade, "docker", self.docker),
            patch.object(upgrade, "protected_https", self.protected_https),
            patch.object(upgrade, "probe", self.probe),
            patch.object(upgrade, "verify_recognition", return_value=self.candidate),
            patch.object(upgrade.time, "sleep"),
            patch.object(upgrade.subprocess, "run", self.run_local),
            patch.object(
                upgrade.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=20 * 1024**3),
            ),
            patch.object(
                sys,
                "argv",
                [
                    "upgrade",
                    "--domain",
                    "fake.invalid",
                    "--image",
                    "fake",
                    "--backup-dir",
                    str(self.backup),
                ],
            ),
        ]
        for item in self.patches:
            item.start()
            testcase.addCleanup(item.stop)

    def protected_https(self, domain, secret, expected_online_chat_enabled=False):
        self.protected_calls.append((domain, secret, expected_online_chat_enabled))

    def probe(self, path):
        if path == "healthz":
            return {
                "status": "ok",
                "version": "1.7.11" if self.old["State"]["Running"] else "1.8.0",
            }
        return {
            "status": "ready",
            "checks": {k: True for k in ("worker", "queue", "databases", "disk", "sync")},
        }

    def run_local(self, cmd, **kwargs):
        if cmd and cmd[0] == "tar" and "-czf" in cmd:
            (self.backup / "private-data.tar.gz").write_bytes(b"synthetic")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _lookup(self, name):
        for row in self.rows.values():
            if name in (row["Id"], row["Name"].lstrip("/")):
                return row
        raise subprocess.CalledProcessError(1, ["docker", "inspect", name])

    def docker(self, op, *args, **kwargs):
        if op == "run" and args[-2:] == ("-m", "scripts.draft_runtime_gate"):
            if self.candidate not in args or "--read-only" not in args or args[args.index("--network")+1] != "none":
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
            return SimpleNamespace(stdout=self.candidate)
        if op == "volume" and args[:1] == ("inspect",):
            return SimpleNamespace(stdout=json.dumps([{"Name": "ikarao-chat-data"}]))
        if op == "network" and args[:1] == ("inspect",):
            return SimpleNamespace(stdout=json.dumps([self.network]))
        if op == "network" and args[:1] == ("connect",):
            rest = list(args[1:])
            ip = rest[rest.index("--ip") + 1]
            alias = rest[rest.index("--alias") + 1]
            network_name = rest[-2]
            container_id = rest[-1]
            row = self._lookup(container_id)
            row.setdefault("NetworkSettings", {}).setdefault("Networks", {})[network_name] = {
                "IPAddress": ip,
                "Aliases": [alias],
            }
            self.network_calls.append(
                ("connect", ip, alias, network_name, container_id)
            )
            return SimpleNamespace(stdout="")
        if op == "exec":
            container_id = args[1]
            payload = json.loads(kwargs.get("input") or "{}")
            url = payload.get("url", "")
            method = payload.get("method") or "GET"
            self.exec_calls.append((container_id, url))
            if self.fail_probe_path and url.endswith(self.fail_probe_path):
                output = {"status": 503, "body": {}}
            elif url.endswith("/internal/chat/gate-refresh"):
                if method != "POST":
                    output = {"status": 405, "body": {}}
                else:
                    self._gate_enabled = True
                    output = {
                        "status": 200,
                        "body": {
                            "refreshed": True,
                            "local_deploy_enabled": True,
                            "deploy_enabled": self._gate_enabled,
                            "gate_state": "enabled",
                        },
                    }
            elif url.endswith("/internal/chat/status"):
                output = {
                    "status": 200,
                    "body": {
                        "local_deploy_enabled": True,
                        "deploy_enabled": getattr(self, "_gate_enabled", False),
                        "gate_state": "enabled" if getattr(self, "_gate_enabled", False) else "disabled",
                    },
                }
            elif url.endswith("/internal/auth/chat-gate"):
                output = {"status": 200, "body": {"enabled": True}}
            else:
                output = {"status": 404, "body": {}}
            return SimpleNamespace(stdout=json.dumps(output))
        if op == "inspect":
            return SimpleNamespace(
                stdout=json.dumps([self._lookup(name) for name in args])
            )
        if op == "stop":
            self._lookup(args[-1])["State"]["Running"] = False
            return SimpleNamespace(stdout="")
        if op == "start":
            self._lookup(args[-1])["State"]["Running"] = True
            return SimpleNamespace(stdout="")
        if op == "rename":
            self._lookup(args[0])["Name"] = "/" + args[1]
            return SimpleNamespace(stdout="")
        if op == "update":
            self._lookup(args[-1])["HostConfig"]["RestartPolicy"]["Name"] = args[0].split("=")[1]
            return SimpleNamespace(stdout="")
        if op == "create":
            new = copy.deepcopy(self.old)
            new.update(Id="new", Name="/ikarao-agent", Image=self.candidate)
            new["Config"]["Labels"] = dict(
                [args[args.index("--label") + 1].split("=")]
            )
            new["NetworkSettings"] = {"Networks": {"bridge": {}}}
            self.rows["new"] = new
            return SimpleNamespace(stdout="new")
        if op == "rm":
            self.rows.pop(args[0])
            return SimpleNamespace(stdout="")
        raise AssertionError(f"unexpected docker op {op} {args}")


class TestUpgradeEcsOnlineChat(unittest.TestCase):
    def test_preflight_rejects_mismatch_and_chat_vars_in_agent_env(self):
        with self.assertRaises(upgrade.DeploymentPreflightError):
            upgrade.resolve_online_chat_flags(
                {"AGENT_ONLINE_CHAT_ENABLED": "true"},
                {"CHAT_API_ONLINE_CHAT_ENABLED": "false"},
            )
        with self.assertRaises(upgrade.DeploymentPreflightError):
            upgrade.resolve_online_chat_flags(
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "false",
                    "CHAT_API_ONLINE_CHAT_ENABLED": "false",
                },
                {},
            )
        with self.assertRaises(upgrade.DeploymentPreflightError):
            upgrade.resolve_online_chat_flags(
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "true",
                    "CHAT_INTERNAL_PROXY_SECRET": "should-not-be-here",
                },
                {"CHAT_API_ONLINE_CHAT_ENABLED": "true"},
            )

    def test_hard_disabled_path_has_zero_chat_network_or_probe_dependency(self):
        harness = UpgradeChatHarness(self, enabled=False)
        upgrade.upgrade()
        self.assertEqual(harness.network_calls, [])
        self.assertEqual(harness.exec_calls, [])
        self.assertEqual(
            harness.protected_calls,
            [("fake.invalid", "synthetic", False)],
        )
        runtime_env = (harness.backup / "runtime.env").read_text(encoding="utf-8")
        self.assertNotIn("CHAT_API_ONLINE_CHAT_ENABLED", runtime_env)
        self.assertNotIn("CHAT_INTERNAL_PROXY_SECRET", runtime_env)
        self.assertEqual(harness.rows["new"]["NetworkSettings"]["Networks"].keys(), {"bridge"})
        self.assertTrue(harness.rows["new"]["State"]["Running"])

    def test_enabled_path_connects_static_ip_verifies_probes_and_renders_on(self):
        harness = UpgradeChatHarness(self, enabled=True)
        upgrade.upgrade()
        self.assertTrue(
            any(
                call == (
                    "connect",
                    "172.30.10.10",
                    "ikarao-agent",
                    "ikarao-chat-internal",
                    "new",
                )
                for call in harness.network_calls
            ),
            harness.network_calls,
        )
        urls = [url for _, url in harness.exec_calls]
        self.assertTrue(any(url.endswith("/internal/chat/status") for url in urls))
        self.assertTrue(any(url.endswith("/internal/auth/chat-gate") for url in urls))
        self.assertEqual(
            harness.protected_calls,
            [("fake.invalid", "synthetic", True)],
        )
        attached = harness.rows["new"]["NetworkSettings"]["Networks"][
            "ikarao-chat-internal"
        ]
        self.assertEqual(attached["IPAddress"], "172.30.10.10")
        self.assertIn("ikarao-agent", attached["Aliases"])
        result = json.loads(
            (harness.backup / "deployment-result.json").read_text(encoding="utf-8")
        )
        self.assertTrue(result["online_chat_enabled"])

    def test_enabled_path_failed_bidirectional_probe_rolls_back_restores_ip_and_alias(self):
        harness = UpgradeChatHarness(self, enabled=True)
        harness.fail_probe_path = "/internal/auth/chat-gate"
        with self.assertRaises(RuntimeError):
            upgrade.upgrade()
        self.assertEqual(harness.protected_calls, [])
        self.assertNotIn("new", harness.rows)
        self.assertTrue(harness.rows["old"]["State"]["Running"])
        self.assertEqual(harness.rows["old"]["Name"], "/ikarao-agent")
        self.assertIn(
            (
                "connect",
                "172.30.10.11",
                "ikarao-agent",
                "ikarao-chat-internal",
                "old",
            ),
            harness.network_calls,
        )
        attached = harness.rows["old"]["NetworkSettings"]["Networks"][
            "ikarao-chat-internal"
        ]
        self.assertEqual(attached["IPAddress"], "172.30.10.11")
        self.assertIn("ikarao-agent", attached["Aliases"])
        state = json.loads((harness.backup / "upgrade.json").read_text(encoding="utf-8"))
        self.assertEqual(state["phase"], "rolled_back")

    def test_enabled_preflight_rejects_inconsistent_trust_lists_before_stop(self):
        harness = UpgradeChatHarness(self, enabled=True)
        harness.old["Config"]["Env"] = [
            entry
            if not entry.startswith("WORKBENCH_TRUSTED_PROXY_IPS=")
            else "WORKBENCH_TRUSTED_PROXY_IPS=172.30.10.0/24"
            for entry in harness.old["Config"]["Env"]
        ]
        with self.assertRaises(upgrade.DeploymentPreflightError):
            upgrade.upgrade()
        self.assertTrue(harness.rows["old"]["State"]["Running"])
        self.assertEqual(harness.network_calls, [])
        self.assertFalse(harness.backup.exists())


if __name__ == "__main__":
    unittest.main()
