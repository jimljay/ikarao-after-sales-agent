"""Real Node.js VM behavior checks for Online Chat frontend + M03 backend pagination."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from app.chat_db import connect_db
from app.workbench_page import render_workbench_html
from tests.online_chat_test_support import (
    agent_headers,
    asgi_collect,
    base_env,
    chat_client,
    control_state_session_kwargs,
    create_conversation,
    create_visitor,
    parse_sse_text,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKBENCH_CHECKS = PROJECT_ROOT / "tests" / "online_chat_workbench_vm_checks.js"
WIDGET_CHECKS = PROJECT_ROOT / "tests" / "online_chat_widget_vm_checks.js"


class TestNodeFrontendBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def _run(self, script: Path, scenario: str):
        if not self.node:
            self.skipTest("node not installed")
        result = subprocess.run(
            [self.node, str(script), scenario],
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

    def test_b01_workbench_switch_unbind_draft_isolation_and_stale_response(self):
        self._run(WORKBENCH_CHECKS, "B01")

    def test_h03_widget_contiguous_cursor_and_gap_catchup(self):
        self._run(WIDGET_CHECKS, "H03")

    def test_h04_workbench_state_changed_cursor_in_place_and_recovery_bootstrap(self):
        self._run(WORKBENCH_CHECKS, "H04_WORKBENCH")

    def test_h04_widget_state_changed_in_place_and_terminal_states(self):
        self._run(WIDGET_CHECKS, "H04_WIDGET")

    def test_h05_widget_captures_current_script_across_domcontentloaded(self):
        self._run(WIDGET_CHECKS, "H05")

    def test_h06_widget_session_field_order_and_operation_epoch(self):
        self._run(WIDGET_CHECKS, "H06")

    def test_m03_workbench_realtime_version_waiting_pagination_and_visibility_read(self):
        self._run(WORKBENCH_CHECKS, "M03_WORKBENCH")

    def test_r2_h01_widget_timeline_epoch_isolates_stale_send_and_catchup(self):
        self._run(WIDGET_CHECKS, "R2_H01")

    def test_r2_h02_workbench_loading_detail_merges_sse_and_reads_contiguously(self):
        self._run(WORKBENCH_CHECKS, "R2_H02")

    def test_r2_m01_workbench_input_version_and_transfer_form_isolation(self):
        self._run(WORKBENCH_CHECKS, "R2_M01")

    def test_workbench_html_exposes_pagination_controls(self):
        html = render_workbench_html(online_chat_enabled=True, nonce="n")
        self.assertIn('id="chat-load-more"', html)
        self.assertIn('id="chat-load-earlier"', html)
        self.assertIn("加载更多会话", html)
        self.assertIn("加载更早消息", html)


class TestM03BackendRealtimePayloadsAndPagination(unittest.TestCase):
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
            self.client, self.visitor["csrf_token"], request_id="m03-req"
        )["conversation"]
        self.cid = self.conversation["id"]
        self.agent_id = "a" * 32
        self.headers = agent_headers(
            user_id=self.agent_id, username="alice", role="admin"
        )

    def _events(self, event_type: str):
        conn = connect_db(self.db_path, wal=False)
        try:
            rows = conn.execute(
                "SELECT payload_json FROM chat_events WHERE event_type=? ORDER BY event_id ASC",
                (event_type,),
            ).fetchall()
        finally:
            conn.close()
        return [json.loads(row["payload_json"]) for row in rows]

    def _visitor_send(self, text: str, request_id: str):
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers={
                "Origin": "http://testserver",
                "X-CSRF-Token": self.visitor["csrf_token"],
            },
            json={"client_msg_id": request_id, "body": text},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_event_payloads_carry_version_waiting_and_seq_for_immediate_reply(self):
        sent = self._visitor_send("visitor first", "v1")
        created = self._events("message.created")[-1]
        self.assertEqual(created["conversation_version"], 1)
        self.assertEqual(created["last_public_seq"], 1)
        self.assertEqual(created["last_message_seq"], 1)
        self.assertIsNotNone(created["waiting_since"])
        self.assertEqual(created["status"], "open")
        self.assertEqual(sent["message"]["public_seq"], 1)
        # Immediate reply with the version from the SSE payload must not conflict.
        reply = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers={**self.headers, "Origin": "http://testserver"},
            json={
                "client_msg_id": "reply-from-event",
                "body": "agent reply",
                "visibility": "public",
                "expected_version": created["conversation_version"],
            },
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["conversation_version"], 2)
        assigned = self._events("conversation.assigned")[-1]
        self.assertEqual(assigned["conversation_version"], 2)
        self.assertEqual(assigned["assigned_agent_id"], self.agent_id)
        self.assertEqual(assigned["last_public_seq"], 2)
        self.assertEqual(assigned["last_message_seq"], 2)

        release = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/release",
            headers={**self.headers, "Origin": "http://testserver"},
            json={"expected_version": assigned["conversation_version"]},
        )
        self.assertEqual(release.status_code, 200, release.text)
        released = self._events("conversation.released")[-1]
        self.assertEqual(released["conversation_version"], 3)
        self.assertIsNone(released["assigned_agent_id"])
        self.assertEqual(released["status"], "open")

        close = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/status",
            headers={**self.headers, "Origin": "http://testserver"},
            json={
                "status": "closed",
                "expected_version": released["conversation_version"],
            },
        )
        self.assertEqual(close.status_code, 200, close.text)
        changed = self._events("conversation.status_changed")[-1]
        self.assertEqual(changed["conversation_version"], 4)
        self.assertEqual(changed["last_public_seq"], 2)
        self.assertEqual(changed["last_message_seq"], 2)
        self.assertEqual(changed["status"], "closed")

    def test_conversation_list_next_cursor_and_history_before_seq_pagination(self):
        closed = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/status",
            headers={**self.headers, "Origin": "http://testserver"},
            json={"status": "closed", "expected_version": 0},
        )
        self.assertEqual(closed.status_code, 200, closed.text)
        for index in range(2):
            conv = create_conversation(
                self.client,
                self.visitor["csrf_token"],
                request_id=f"extra-{index}",
            )["conversation"]
            closed = self.client.post(
                f"/api/chat/agent/conversations/{conv['id']}/status",
                headers={**self.headers, "Origin": "http://testserver"},
                json={"status": "closed", "expected_version": 0},
            )
            self.assertEqual(closed.status_code, 200, closed.text)
        page1 = self.client.get(
            "/api/chat/agent/conversations?view=closed&limit=2&expected_actor="
            + self.agent_id,
            headers=self.headers,
        )
        self.assertEqual(page1.status_code, 200, page1.text)
        first = page1.json()
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["next_cursor"])
        page2 = self.client.get(
            "/api/chat/agent/conversations?view=closed&limit=2&cursor="
            + first["next_cursor"]
            + "&expected_actor="
            + self.agent_id,
            headers=self.headers,
        )
        self.assertEqual(page2.status_code, 200, page2.text)
        second = page2.json()
        self.assertEqual(len(second["items"]), 1)
        first_ids = {item["id"] for item in first["items"]}
        self.assertNotIn(second["items"][0]["id"], first_ids)
        self.assertIsNone(second["next_cursor"])

        # History pagination uses before_seq and has_more.
        history_conversation = create_conversation(
            self.client,
            self.visitor["csrf_token"],
            request_id="history-conv",
        )["conversation"]
        self.cid = history_conversation["id"]
        for index in range(3):
            self._visitor_send(f"history {index}", f"hist-{index}")
        latest = self.client.get(
            f"/api/chat/agent/conversations/{self.cid}?limit=1&expected_actor={self.agent_id}",
            headers=self.headers,
        )
        self.assertEqual(latest.status_code, 200, latest.text)
        latest_body = latest.json()
        self.assertEqual(len(latest_body["messages"]), 1)
        self.assertTrue(latest_body["has_more"])
        oldest_seq = latest_body["messages"][0]["seq"]
        earlier = self.client.get(
            f"/api/chat/agent/conversations/{self.cid}?limit=2&before_seq={oldest_seq}"
            f"&expected_actor={self.agent_id}",
            headers=self.headers,
        )
        self.assertEqual(earlier.status_code, 200, earlier.text)
        earlier_body = earlier.json()
        self.assertEqual(len(earlier_body["messages"]), 2)
        self.assertLess(earlier_body["messages"][0]["seq"], oldest_seq)
        self.assertFalse(earlier_body["has_more"])


class TestH04BackendStateChangedEvents(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        from tests.test_online_chat_sse import start_service

        self.svc, self.info, self.conv = await start_service(self.db_path)
        self.db_epoch = await self.svc.current_db_epoch()
        self.addAsyncCleanup(self.svc.stop)
        self.addCleanup(self.tmp.cleanup)

    async def test_agent_consumes_persisted_state_changed_event_and_stays_active(self):
        from tests.test_online_chat_sse import collect_frames
        from app.chat_hub import Sub
        from app.chat_service import drain_from_db

        await self.svc.update_runtime_state(
            mode="offline_message",
            reason="outside_hours",
            actor_id="admin-1",
            **control_state_session_kwargs(),
        )
        frames, send = collect_frames()
        sub = Sub(
            send,
            kind="agent",
            cursor=0,
            db_epoch=self.db_epoch,
            auth_deadline=time.monotonic() + 100,
            state_allowed=lambda: self.svc._sub_state_allowed(sub),
        )
        await drain_from_db(sub, self.svc)
        events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
        state_events = [e for e in events if e["event"] == "state.changed"]
        self.assertEqual(len(state_events), 1)
        data = state_events[0]["data"]
        self.assertEqual(data["state"], "offline_message")
        self.assertEqual(data["mode"], "offline_message")
        self.assertEqual(data["reason"], "outside_hours")
        self.assertEqual(sub.cursor, data["event_id"])
        self.assertTrue(await self.svc._reconcile_stream_state(sub))
        self.assertTrue(await self.svc._reconcile_stream_state(sub))
        self.assertFalse(sub.closed)
        await self.svc.update_runtime_state(
            mode="online", reason="", actor_id="admin-1",
            **control_state_session_kwargs(),
        )
        self.assertTrue(await self.svc._reconcile_stream_state(sub))
        self.assertFalse(sub.closed)

    async def test_visitor_sse_receives_online_offline_message_in_place(self):
        from app.chat_api import create_app

        db_epoch = self.db_epoch
        env = base_env(self.db_path, CHAT_SSE_HEARTBEAT_SECONDS="0.05")
        app = create_app(env=env, service=self.svc)
        disconnect = asyncio.Event()
        cid = self.conv["conversation"]["id"]
        path = f"/api/chat/visitor/conversations/{cid}/events"
        query = f"after_seq=0&db_epoch={db_epoch}&after_state_ver=1".encode()

        async def trigger_states():
            await asyncio.sleep(0.08)
            await self.svc.update_runtime_state(
                mode="offline_message",
                reason="outside_hours",
                actor_id="admin-1",
                **control_state_session_kwargs(),
            )
            await asyncio.sleep(0.08)
            await self.svc.update_runtime_state(
                mode="online", reason="", actor_id="admin-1",
                **control_state_session_kwargs(),
            )
            await asyncio.sleep(0.08)
            disconnect.set()

        task = asyncio.create_task(trigger_states())
        messages = await asgi_collect(
            app,
            "GET",
            path,
            headers={
                "Origin": "http://testserver",
                "Cookie": f"ikarao_chat_session_dev={self.info['token']}",
            },
            query_string=query,
            disconnect_event=disconnect,
            timeout=5.0,
        )
        await task
        events = parse_sse_text(
            b"".join(m["body"] for m in messages if m["type"] == "http.response.body").decode()
        )
        states = [
            e["data"].get("state")
            for e in events
            if e["event"] == "state.changed"
        ]
        self.assertEqual(states, ["offline_message", "online"])
        self.assertEqual(self.svc.hub.visitor_total, 0)


if __name__ == "__main__":
    unittest.main()
