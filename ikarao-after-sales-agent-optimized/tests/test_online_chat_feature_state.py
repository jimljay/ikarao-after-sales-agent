"""GateStateCache, dual-process truth table, control-plane recovery tests."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.chat_config import GateState, GateStateCache
from app.chat_db import connect_db
import app.workbench_online_chat_routes as wb_chat
from app.workbench_users import UserStore
from tests.online_chat_test_support import (
    ORIGIN,
    base_env,
    chat_client,
    control_state_payload,
    create_conversation,
    create_visitor,
)


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data or {}

    def json(self):
        return self._data


class FakeAsyncClient:
    calls = []
    response = FakeResponse(200, {"enabled": True, "state": "online", "deployment_enabled": True})
    raise_exc = None

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, **kwargs):
        if self.raise_exc:
            raise self.raise_exc
        self.__class__.calls.append(("GET", url, kwargs))
        return self.__class__.response

    async def put(self, url, **kwargs):
        if self.raise_exc:
            raise self.raise_exc
        self.__class__.calls.append(("PUT", url, kwargs))
        return self.__class__.response


class TestOnlineChatFeatureState(unittest.TestCase):
    def tearDown(self):
        wb_chat.reset_gate_cache()
        FakeAsyncClient.calls = []
        FakeAsyncClient.raise_exc = None

    def test_gate_state_cache_transitions_and_strict_bool(self):
        cache = GateStateCache()
        self.assertEqual(cache.resolve_gate(True, 0.0), GateState.DISABLED)
        self.assertEqual(cache.resolve_gate(False, 0.0), GateState.DISABLED)
        with self.assertRaises(ValueError):
            cache.on_gate_response("true", 0.0)
        with self.assertRaises(ValueError):
            cache.on_gate_response(1, 0.0)
        with self.assertRaises(ValueError):
            cache.resolve_gate("true", 0.0)
        with self.assertRaises(ValueError):
            cache.resolve_gate(1, 0.0)
        cache.on_gate_response(True, 100.0)
        self.assertEqual(cache.resolve_gate(True, 100.0), GateState.ENABLED)
        self.assertEqual(cache.resolve_gate(True, 160.0), GateState.ENABLED)
        self.assertEqual(cache.resolve_gate(True, 160.001), GateState.DEGRADED)
        self.assertEqual(cache.resolve_gate(False, 160.001), GateState.DISABLED)
        cache.on_gate_failure(200.0)
        self.assertEqual(cache.resolve_gate(True, 200.0), GateState.DEGRADED)
        cache.on_gate_response(False, 210.0)
        self.assertEqual(cache.resolve_gate(True, 210.0), GateState.DISABLED)
        cache.on_gate_failure(300.0)
        self.assertEqual(cache.resolve_gate(True, 300.0), GateState.DISABLED)
        cache.on_gate_response(True, 400.0)
        self.assertEqual(cache.resolve_gate(True, 400.0), GateState.ENABLED)

    def test_dual_process_four_combinations_truth_table(self):
        async def run():
            results = {}
            for agent_enabled in (True, False):
                for chat_enabled in (True, False):
                    wb_chat.reset_gate_cache()
                    FakeAsyncClient.calls = []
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
                            "CHAT_SERVICE_SECRET": "svc",
                        },
                    ), patch.object(wb_chat, "probe_chat_status", probe):
                        summary = await wb_chat.online_chat_summary(force=True)
                    results[(agent_enabled, chat_enabled)] = (summary, probe.await_count)
            return results

        results = asyncio.run(run())
        s, calls = results[(True, True)]
        self.assertTrue(s["enabled"])
        self.assertEqual(s["state"], "online")
        self.assertTrue(s["deployment_enabled"])
        self.assertEqual(calls, 1)
        s, calls = results[(True, False)]
        self.assertFalse(s["enabled"])
        self.assertEqual(s["state"], "disabled")
        self.assertFalse(s["deployment_enabled"])
        self.assertEqual(calls, 1)
        for combo in ((False, True), (False, False)):
            s, calls = results[combo]
            self.assertFalse(s["enabled"])
            self.assertEqual(s["state"], "disabled")
            self.assertFalse(s["deployment_enabled"])
            self.assertEqual(calls, 0)

    def test_first_probe_failure_fails_closed_then_degrades_after_ttl(self):
        async def run():
            with patch.dict(
                os.environ,
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "true",
                    "CHAT_API_INTERNAL_URL": "http://chat.test",
                    "CHAT_SERVICE_SECRET": "svc",
                },
            ), patch.object(wb_chat, "probe_chat_status", AsyncMock(return_value=None)):
                first = await wb_chat.online_chat_summary(force=True)
                self.assertFalse(first["enabled"])
                self.assertEqual(first["state"], "disabled")
                self.assertFalse(first["deployment_enabled"])
            # Confirmed true then stale -> degraded.
            wb_chat.reset_gate_cache()
            wb_chat.gate_cache.on_gate_response(True, time.monotonic() - 61)
            wb_chat._last_probe_mono = time.monotonic()
            wb_chat._chat_status_cache.update({"state": "online"})
            with patch.dict(
                os.environ,
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "true",
                    "CHAT_API_INTERNAL_URL": "http://chat.test",
                    "CHAT_SERVICE_SECRET": "svc",
                },
            ), patch.object(wb_chat, "probe_chat_status", AsyncMock(return_value=None)):
                stale = await wb_chat.online_chat_summary()
            self.assertFalse(stale["enabled"])
            self.assertEqual(stale["state"], "degraded")
            self.assertTrue(stale["deployment_enabled"])

        asyncio.run(run())

    def test_hard_disabled_zero_requests_for_status_and_summary(self):
        async def run():
            with patch.dict(
                os.environ,
                {
                    "AGENT_ONLINE_CHAT_ENABLED": "false",
                    "CHAT_API_INTERNAL_URL": "http://chat.test",
                    "CHAT_SERVICE_SECRET": "svc",
                },
            ), patch.object(wb_chat, "probe_chat_status", AsyncMock(side_effect=AssertionError("must not probe"))):
                summary = await wb_chat.online_chat_summary(force=True)
            self.assertFalse(summary["enabled"])
            self.assertEqual(summary["state"], "disabled")
            self.assertFalse(summary["deployment_enabled"])

        asyncio.run(run())

    def test_internal_control_plane_recovers_runtime_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            env = base_env(Path(d) / "online_chat.db", ONLINE_CHAT_MODE="disabled")
            with chat_client(env) as (app, client, service):
                # Business endpoint strictly refused while runtime disabled.
                blocked = client.get("/api/chat/visitor/session")
                self.assertEqual(blocked.status_code, 410)
                self.assertEqual(blocked.json()["code"], "FEATURE_DISABLED")
                headers = {"X-Chat-Service-Secret": "service-secret"}
                status = client.get("/internal/chat/status", headers=headers)
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json()["state"], "disabled")
                recovered = client.put(
                    "/internal/chat/state",
                    headers=headers,
                    json=control_state_payload("online", "admin recovery"),
                )
                self.assertEqual(recovered.status_code, 200, recovered.text)
                self.assertEqual(recovered.json()["state"], "online")
                # Business API works again after control plane recovery.
                fresh = client.post("/api/chat/visitor/session", headers={"Origin": ORIGIN})
                self.assertEqual(fresh.status_code, 200)
                # Internal control endpoints require secret.
                self.assertEqual(
                    client.put(
                        "/internal/chat/state",
                        json=control_state_payload("disabled", ""),
                    ).status_code,
                    403,
                )

    def test_workbench_control_route_admin_actor_origin_and_no_request_when_hard_off(self):
        with tempfile.TemporaryDirectory() as d:
            review_db = Path(d) / "review-history.db"
            store = UserStore(str(Path(d) / "workbench-users.db"))
            store.setup(store.grant_setup(), "test.admin", "Admin", "synthetic-pass-123")
            admin = store.users()[0]
            store.add(admin, "test.staff", "Staff", "synthetic-pass-123", "staff")
            staff = next(u for u in store.users() if u["role"] == "staff")
            admin_token = store.login("test.admin", "synthetic-pass-123", "t")[0][0]
            staff_token = store.login("test.staff", "synthetic-pass-123", "t")[0][0]
            app = FastAPI()
            app.include_router(wb_chat.router)
            base = {
                "REVIEW_DB_PATH": str(review_db),
                "CHAT_API_INTERNAL_URL": "http://chat.test",
                "CHAT_SERVICE_SECRET": "svc-secret",
                "WORKBENCH_PUBLIC_ORIGIN": ORIGIN,
            }
            with patch.dict(os.environ, {**base, "AGENT_ONLINE_CHAT_ENABLED": "true"}, clear=False):
                client = TestClient(app)
                # status is available for staff, but admin control rejects staff.
                status = client.get(
                    "/review/online-chat/status",
                    headers={"Cookie": f"ikarao_workbench={staff_token}"},
                )
                self.assertEqual(status.status_code, 200)
                denied = client.put(
                    "/review/online-chat/state",
                    headers={
                        "Cookie": f"ikarao_workbench={staff_token}",
                        "Origin": ORIGIN,
                        "X-Workbench-Actor": staff["id"],
                    },
                    json={"mode": "online", "reason": "x"},
                )
                self.assertEqual(denied.status_code, 403)
                # Actor mismatch/origin required for admin.
                no_origin = client.put(
                    "/review/online-chat/state",
                    headers={
                        "Cookie": f"ikarao_workbench={admin_token}",
                        "X-Workbench-Actor": admin["id"],
                    },
                    json={"mode": "online", "reason": "x"},
                )
                self.assertEqual(no_origin.status_code, 403)
                wrong_actor = client.put(
                    "/review/online-chat/state",
                    headers={
                        "Cookie": f"ikarao_workbench={admin_token}",
                        "Origin": ORIGIN,
                        "X-Workbench-Actor": "b" * 32,
                    },
                    json={"mode": "online", "reason": "x"},
                )
                self.assertEqual(wrong_actor.status_code, 403)
                # Admin success proxies to Chat API with actor_id in body.
                FakeAsyncClient.calls = []
                FakeResponse.response = FakeResponse(
                    200,
                    {
                        "enabled": True,
                        "state": "online",
                        "reason": "recovery",
                        "deployment_enabled": True,
                    },
                )
                with patch("httpx.AsyncClient", FakeAsyncClient), patch.object(
                    wb_chat, "probe_chat_status", AsyncMock(return_value={
                        "deploy_enabled": True,
                        "state": "online",
                        "reason": "recovery",
                    })
                ):
                    ok = client.put(
                        "/review/online-chat/state",
                        headers={
                            "Cookie": f"ikarao_workbench={admin_token}",
                            "Origin": ORIGIN,
                            "X-Workbench-Actor": admin["id"],
                        },
                        json={"mode": "online", "reason": "recovery"},
                    )
                self.assertEqual(ok.status_code, 200, ok.text)
                puts = [c for c in FakeAsyncClient.calls if c[0] == "PUT"]
                self.assertEqual(len(puts), 1)
                self.assertEqual(puts[0][2]["json"]["actor_id"], admin["id"])
                self.assertEqual(puts[0][2]["json"]["mode"], "online")
                colleagues = client.get(
                    "/review/online-chat/colleagues",
                    headers={"Cookie": f"ikarao_workbench={staff_token}"},
                )
                self.assertEqual(colleagues.status_code, 200)
                self.assertEqual(len(colleagues.json()["colleagues"]), 2)
            # Hard-off: status returns disabled with zero HTTP request.
            with patch.dict(os.environ, {**base, "AGENT_ONLINE_CHAT_ENABLED": "false"}, clear=False), patch(
                "httpx.AsyncClient", side_effect=AssertionError("zero requests expected")
            ):
                client = TestClient(app)
                off = client.get(
                    "/review/online-chat/status",
                    headers={"Cookie": f"ikarao_workbench={staff_token}"},
                )
                self.assertEqual(off.status_code, 200)
                self.assertEqual(off.json()["state"], "disabled")
                self.assertFalse(off.json()["enabled"])
                # Admin control also refuses when deployment hard-off.
                denied_off = client.put(
                    "/review/online-chat/state",
                    headers={
                        "Cookie": f"ikarao_workbench={admin_token}",
                        "Origin": ORIGIN,
                        "X-Workbench-Actor": admin["id"],
                    },
                    json={"mode": "online", "reason": "x"},
                )
                self.assertEqual(denied_off.status_code, 403)


if __name__ == "__main__":
    unittest.main()
