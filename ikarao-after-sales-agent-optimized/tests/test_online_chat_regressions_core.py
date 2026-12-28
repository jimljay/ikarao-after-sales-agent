"""Core Online Chat backend regression tests (Milestone 2 Batch 2B).

Covers B02 (SSE disconnect/slot/abort), H01 (visitor disable and agent
revocation ordering), H02 (account revocation notifications and watermarks),
H07 (write queue revalidation/timeouts/cancellation/control-plane gates) and
H08 (shielded in-flight transaction during service.stop()).
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import h11
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from uvicorn.protocols.http.flow_control import FlowControl
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

from app import review_routes
from app.chat_api import create_app, ensure_runtime
from app.chat_config import ChatConfig
from app.chat_db import connect_db
from app.chat_guardrails import ChatError
from app.chat_hub import Sub, compute_agent_auth_deadline
from app.chat_service import ChatService, SSEResponse, drain_from_db
import app.chat_store as store
import app.workbench_forward_auth as forward_auth
from app.workbench_users import UserStore, digest
from tests.online_chat_test_support import (
    ORIGIN,
    asgi_collect,
    base_env,
    chat_client,
    control_state_session_kwargs,
    create_conversation,
    create_visitor,
    parse_sse_text,
    split_sse_frames,
    visitor_headers,
)

PASSWORD = "synthetic-pass-123"
NEW_PASSWORD = "synthetic-pass-456"


async def _start_service(db_path, **overrides):
    svc = ChatService(ChatConfig.from_env(base_env(db_path, **overrides)))

    async def gate_enabled():
        return True

    with patch.object(svc.workbench, "chat_gate", gate_enabled):
        await svc.start()
    svc.gate_cache.on_gate_response(True, time.monotonic())
    return svc


class _FakeTransport(asyncio.Transport):
    """Minimal asyncio transport capturing bytes written by Uvicorn's cycle."""

    def __init__(self):
        self.writes = []
        self.closed = False
        self.read_paused = False

    def write(self, data):
        self.writes.append(bytes(data))

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed

    def pause_reading(self):
        self.read_paused = True

    def resume_reading(self):
        self.read_paused = False

    def get_extra_info(self, name, default=None):
        return default


def _make_uvicorn_cycle(method, path, *, query_string=b"", headers=None):
    """Construct a real current-venv Uvicorn h11 RequestResponseCycle."""
    target = path.encode("ascii")
    if query_string:
        target += b"?" + query_string
    lines = [method.encode("ascii") + b" " + target + b" HTTP/1.1"]
    header_map = dict(headers or {})
    if not any(key.lower() == "host" for key in header_map):
        header_map["Host"] = "testserver"
    for key, value in header_map.items():
        lines.append(
            str(key).encode("latin1") + b": " + str(value).encode("latin1")
        )
    raw = b"\r\n".join(lines) + b"\r\n\r\n"
    conn = h11.Connection(h11.SERVER)
    conn.receive_data(raw)
    request_event = None
    while True:
        event = conn.next_event()
        if isinstance(event, h11.Request):
            request_event = event
        elif isinstance(event, h11.EndOfMessage):
            break
        elif event in (h11.NEED_DATA, h11.PAUSED):
            break
    if request_event is None:
        raise AssertionError("failed to parse synthetic h11 request")
    raw_path, _, parsed_query = request_event.target.partition(b"?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": request_event.http_version.decode("ascii"),
        "method": request_event.method.decode("ascii"),
        "scheme": "http",
        "path": raw_path.decode("ascii"),
        "raw_path": raw_path,
        "query_string": parsed_query,
        "root_path": "",
        "headers": list(request_event.headers),
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "state": {},
    }
    transport = _FakeTransport()
    message_event = asyncio.Event()
    cycle = RequestResponseCycle(
        scope=scope,
        conn=conn,
        transport=transport,
        flow=FlowControl(transport),
        logger=logging.getLogger("tests.online_chat.uvicorn.error"),
        access_logger=logging.getLogger("tests.online_chat.uvicorn.access"),
        access_log=False,
        default_headers=[],
        message_event=message_event,
        on_response=lambda *args, **kwargs: None,
    )
    cycle.more_body = False
    message_event.set()
    return cycle, transport


def _simulate_uvicorn_client_disconnect(cycle, transport):
    """Mirror H11Protocol.connection_lost on the real Uvicorn cycle."""
    cycle.disconnected = True
    cycle.message_event.set()
    if cycle.conn.our_state != h11.ERROR:
        with suppress(Exception):
            cycle.conn.send(h11.ConnectionClosed())
    transport.close()


class TestB02SseDisconnectAndSlots(unittest.IsolatedAsyncioTestCase):
    async def test_b02_real_uvicorn_cycle_disconnect_stops_sse_and_releases_slot(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            env = base_env(
                db_path,
                CHAT_SSE_HEARTBEAT_SECONDS="5",
                CHAT_MAX_VISITOR_STREAMS="2",
                CHAT_MAX_STREAMS_PER_SESSION="1",
            )
            app = create_app(env=env)
            svc = await ensure_runtime(app)
            try:
                svc.gate_cache.on_gate_response(True, time.monotonic())
                visitor = await svc.create_visitor_session()
                conv = await svc.create_conversation(
                    token_hash_value=visitor["token_hash"],
                    client_request_id="r1",
                )
                cid = conv["conversation"]["id"]
                await svc.visitor_send_message(
                    token_hash_value=visitor["token_hash"],
                    visitor_id=visitor["visitor_id"],
                    session_id=visitor["session_id"],
                    session_expires_at=visitor["expires_at"],
                    conversation_id=cid,
                    client_msg_id="seed-before-sse",
                    body="first message before disconnect",
                )
                cookie_name = svc.config.effective_cookie_name
                cycle, transport = _make_uvicorn_cycle(
                    "GET",
                    f"/api/chat/visitor/conversations/{cid}/events",
                    query_string=(
                        f"after_seq=0&db_epoch={conv['db_epoch']}&after_state_ver=1"
                    ).encode(),
                    headers={
                        "Cookie": f"{cookie_name}={visitor['token']}",
                        "Origin": ORIGIN,
                    },
                )
                run_task = asyncio.create_task(cycle.run_asgi(app))
                deadline = time.monotonic() + 2.0
                while (
                    not any(b"message.created" in chunk for chunk in transport.writes)
                    and time.monotonic() < deadline
                ):
                    await asyncio.sleep(0.005)
                self.assertEqual(
                    svc.hub.visitor_total,
                    1,
                    "registered visitor SSE should occupy one hub slot",
                )
                self.assertFalse(run_task.done())
                self.assertIn(
                    b"HTTP/1.1 200 OK",
                    transport.writes[0],
                )
                self.assertTrue(
                    any(b"message.created" in chunk for chunk in transport.writes)
                )
                writes_at_disconnect = len(transport.writes)
                _simulate_uvicorn_client_disconnect(cycle, transport)
                await asyncio.wait_for(run_task, timeout=2.0)
                self.assertEqual(svc.hub.visitor_total, 0)
                self.assertEqual(len(svc.hub.subscribers), 0)
                # No further transport bytes are written after http.disconnect.
                self.assertEqual(len(transport.writes), writes_at_disconnect)
                # Another message/notification cannot wake a dead SSE writer.
                await svc.visitor_send_message(
                    token_hash_value=visitor["token_hash"],
                    visitor_id=visitor["visitor_id"],
                    session_id=visitor["session_id"],
                    session_expires_at=visitor["expires_at"],
                    conversation_id=cid,
                    client_msg_id="after-disconnect",
                    body="must not be written post-disconnect",
                )
                svc.hub.notify_visitor(
                    conversation_id=cid,
                    visitor_id=visitor["visitor_id"],
                    session_id=visitor["session_id"],
                )
                await asyncio.sleep(0.05)
                self.assertEqual(len(transport.writes), writes_at_disconnect)
                self.assertEqual(svc.hub.visitor_total, 0)
            finally:
                await svc.stop()

    async def test_b02_no_exception_disconnect_double_and_repeated_open_close_cycles(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            env = base_env(
                db_path,
                CHAT_SSE_HEARTBEAT_SECONDS="5",
                CHAT_MAX_VISITOR_STREAMS="1",
                CHAT_MAX_STREAMS_PER_SESSION="1",
                CHAT_MAX_STREAMS_PER_IP="1",
            )
            app = create_app(env=env)
            svc = await ensure_runtime(app)
            try:
                svc.gate_cache.on_gate_response(True, time.monotonic())
                visitor = await svc.create_visitor_session()
                conv = await svc.create_conversation(
                    token_hash_value=visitor["token_hash"],
                    client_request_id="r1",
                )
                cid = conv["conversation"]["id"]
                await svc.visitor_send_message(
                    token_hash_value=visitor["token_hash"],
                    visitor_id=visitor["visitor_id"],
                    session_id=visitor["session_id"],
                    session_expires_at=visitor["expires_at"],
                    conversation_id=cid,
                    client_msg_id="seed-cycles",
                    body="cycle message",
                )
                headers = {
                    "Cookie": f"{svc.config.effective_cookie_name}={visitor['token']}",
                    "Origin": ORIGIN,
                }
                query = (
                    f"after_seq=0&db_epoch={conv['db_epoch']}&after_state_ver=1"
                ).encode()
                path = f"/api/chat/visitor/conversations/{cid}/events"
                sub = Sub(
                    None,
                    kind="visitor",
                    cursor=0,
                    conversation_id=cid,
                    db_epoch=conv["db_epoch"],
                    last_sent_state_ver=1,
                    send_timeout=1.0,
                    session_id=visitor["session_id"],
                    visitor_id=visitor["visitor_id"],
                )
                sub.extra["token_hash"] = visitor["token_hash"]
                self.assertEqual(svc.hub.visitor_total, 0)
                # First prove SSEResponse handles a transport whose post-disconnect
                # sends return silently (no exception) like Uvicorn's send().
                state = {
                    "disconnect_delivered": False,
                    "sent": [],
                    "dropped": [],
                    "slot_during": None,
                }
                disconnect_event = asyncio.Event()

                async def silent_after_disconnect_send(message):
                    if state["disconnect_delivered"]:
                        state["dropped"].append(message)
                        return
                    state["sent"].append(message)
                    if (
                        message["type"] == "http.response.body"
                        and b"message.created" in message["body"]
                        and not disconnect_event.is_set()
                    ):
                        if state["slot_during"] is None:
                            state["slot_during"] = svc.hub.visitor_total
                        disconnect_event.set()

                request_sent = {"done": False}

                async def receive():
                    if not request_sent["done"]:
                        request_sent["done"] = True
                        return {"type": "http.request", "body": b"", "more_body": False}
                    await disconnect_event.wait()
                    state["disconnect_delivered"] = True
                    return {"type": "http.disconnect"}

                svc.hub.register(sub)
                response = SSEResponse(svc, sub)
                await asyncio.wait_for(
                    response(
                        {
                            "type": "http",
                            "asgi": {"version": "3.0"},
                            "http_version": "1.1",
                            "method": "GET",
                            "scheme": "http",
                            "path": path,
                            "raw_path": path.encode(),
                            "query_string": query,
                            "root_path": "",
                            "headers": [],
                            "client": ("testclient", 50000),
                            "server": ("testserver", 80),
                            "state": {},
                        },
                        receive,
                        silent_after_disconnect_send,
                    ),
                    timeout=2.0,
                )
                self.assertEqual(state["slot_during"], 1)
                self.assertEqual(svc.hub.visitor_total, 0)
                self.assertEqual(len(svc.hub.subscribers), 0)
                self.assertTrue(
                    any(
                        m["type"] == "http.response.body"
                        and b"message.created" in m["body"]
                        for m in state["sent"]
                    )
                )
                # After the client http.disconnect, no business frame (more_body=True)
                # may be emitted through the no-exception transport double.
                self.assertEqual(
                    [
                        m
                        for m in state["dropped"]
                        if m["type"] == "http.response.body" and m.get("more_body")
                    ],
                    [],
                )
                # Repeated panel open/close cycles must never exhaust limits.
                for cycle_number in range(4):
                    disconnect_event = asyncio.Event()
                    snapshot = {}

                    def on_message(message, ev=disconnect_event, snap=snapshot):
                        if (
                            message["type"] == "http.response.body"
                            and "slot" not in snap
                        ):
                            snap["slot"] = svc.hub.visitor_total
                            ev.set()

                    messages = await asgi_collect(
                        app,
                        "GET",
                        path,
                        headers=headers,
                        query_string=query,
                        disconnect_event=disconnect_event,
                        on_message=on_message,
                    )
                    starts, bodies = split_sse_frames(messages)
                    self.assertEqual(
                        starts[0]["status"], 200, f"cycle {cycle_number} failed"
                    )
                    self.assertEqual(snapshot.get("slot"), 1)
                    self.assertGreaterEqual(len(bodies), 1)
                    self.assertTrue(bodies[-1]["more_body"] is False)
                    events = parse_sse_text(
                        b"".join(b["body"] for b in bodies).decode()
                    )
                    self.assertTrue(
                        any(e["event"] == "ready" for e in events),
                        f"cycle {cycle_number} missing ready frame",
                    )
                    self.assertEqual(svc.hub.visitor_total, 0)
                    self.assertEqual(len(svc.hub.subscribers), 0)
            finally:
                await svc.stop()

    async def test_b02_active_abort_synchronously_cancels_stream_task_blocked_in_send(self):
        send_started = asyncio.Event()
        never = asyncio.Event()

        async def blocking_send(message):
            send_started.set()
            await never.wait()

        sub = Sub(
            blocking_send,
            kind="visitor",
            cursor=0,
            auth_deadline=time.monotonic() + 100,
        )
        task = asyncio.create_task(
            sub.send_frame(b"event: ready\ndata: {}\n\n"),
            name="blocked-sse-send",
        )
        sub.bind_stream_task(task)
        await asyncio.wait_for(send_started.wait(), timeout=1.0)
        self.assertFalse(task.done())
        sub.abort("client_disconnect")
        # cancel() is invoked synchronously by abort(); no event-loop turn needed.
        self.assertGreater(task.cancelling(), 0)
        self.assertTrue(sub.closed)
        self.assertEqual(sub.revoke_reason, "client_disconnect")
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(task.done())
        # bind_stream_task after abort also immediately cancels late tasks.
        sub_late = Sub(
            blocking_send,
            kind="visitor",
            cursor=0,
            auth_deadline=time.monotonic() + 100,
        )
        sub_late.abort("closed")
        late_task = asyncio.create_task(never.wait())
        sub_late.bind_stream_task(late_task)
        self.assertGreater(late_task.cancelling(), 0)
        with suppress(asyncio.CancelledError):
            await late_task


class TestH01VisitorDisableAndAgentRevocation(unittest.IsolatedAsyncioTestCase):
    async def test_h01_disabled_visitor_stream_page_and_recheck_reject_without_data(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = await _start_service(db_path)
            try:
                visitor = await svc.create_visitor_session()
                conv = await svc.create_conversation(
                    token_hash_value=visitor["token_hash"],
                    client_request_id="r1",
                )
                cid = conv["conversation"]["id"]
                await svc.visitor_send_message(
                    token_hash_value=visitor["token_hash"],
                    visitor_id=visitor["visitor_id"],
                    session_id=visitor["session_id"],
                    session_expires_at=visitor["expires_at"],
                    conversation_id=cid,
                    client_msg_id="before-disable",
                    body="message before visitor disable",
                )
                conn = svc.db.connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE chat_visitors SET disabled_at=? WHERE id=?",
                        (int(time.time()), visitor["visitor_id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()

                def direct_checks(conn):
                    page = store.fetch_visitor_stream_page(
                        conn,
                        token_hash_value=visitor["token_hash"],
                        conversation_id=cid,
                        client_db_epoch=conv["db_epoch"],
                        cursor=0,
                        limit=50,
                    )
                    recheck = store.fetch_visitor_recheck(
                        conn,
                        token_hash_value=visitor["token_hash"],
                        conversation_id=cid,
                    )
                    return page, recheck

                page, recheck = await svc._read(direct_checks)
                self.assertTrue(page["auth_invalid"])
                self.assertEqual(page["auth_reason"], "session_invalid")
                self.assertEqual(page["records"], [])
                self.assertEqual(
                    recheck, {"valid": False, "reason": "session_invalid"}
                )

                sent = []

                async def send(message):
                    sent.append(message)

                sub = Sub(
                    send,
                    kind="visitor",
                    cursor=0,
                    auth_deadline=time.monotonic() + 100,
                    conversation_id=cid,
                    db_epoch=conv["db_epoch"],
                    last_sent_state_ver=1,
                    session_id=visitor["session_id"],
                    visitor_id=visitor["visitor_id"],
                )
                sub.extra["token_hash"] = visitor["token_hash"]
                await drain_from_db(sub, svc)
                self.assertTrue(sub.closed)
                self.assertEqual(sub.revoke_reason, "auth_expired")
                self.assertEqual(sub.extra.get("abort_detail"), "session_invalid")
                self.assertEqual(sent, [])
                self.assertEqual(sub.cursor, 0)

                sub2 = Sub(
                    send,
                    kind="visitor",
                    cursor=0,
                    auth_deadline=time.monotonic() + 100,
                    conversation_id=cid,
                    db_epoch=conv["db_epoch"],
                    last_sent_state_ver=1,
                    session_id=visitor["session_id"],
                    visitor_id=visitor["visitor_id"],
                )
                sub2.extra["token_hash"] = visitor["token_hash"]
                original_deadline = sub2.auth_deadline
                self.assertFalse(await svc._recheck_subscription(sub2))
                self.assertEqual(sub2.extra.get("abort_detail"), "session_invalid")
                self.assertEqual(sub2.auth_deadline, original_deadline)
            finally:
                await svc.stop()

    def test_h01_forward_auth_then_revocation_before_sse_registration_or_first_drain(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            review_db = root / "review-history.db"
            users_store = UserStore(str(root / "workbench-users.db"))
            users_store.setup(
                users_store.grant_setup(),
                "test.admin",
                "Admin",
                PASSWORD,
            )
            admin = users_store.users()[0]
            users_store.add(admin, "test.staff", "Staff Display", PASSWORD, "staff")
            staff = next(u for u in users_store.users() if u["role"] == "staff")
            (staff_token_1, _), _ = users_store.login(
                "test.staff", PASSWORD, "t1"
            )
            (staff_token_2, _), _ = users_store.login(
                "test.staff", PASSWORD, "t2"
            )
            sid1 = digest(staff_token_1)
            sid2 = digest(staff_token_2)
            env = {
                "REVIEW_DB_PATH": str(review_db),
                "WORKBENCH_FORWARD_AUTH_SECRET": "fwd-secret",
                "WORKBENCH_TRUSTED_PROXY_IPS": "testclient,127.0.0.1",
                "WORKBENCH_TRUSTED_INTERNAL_IPS": "testclient,127.0.0.1",
                "CHAT_SERVICE_SECRET": "service-secret",
                "AGENT_ONLINE_CHAT_ENABLED": "true",
            }
            fwd_app = FastAPI()
            fwd_app.include_router(forward_auth.router)
            fwd_client = TestClient(fwd_app)
            with patch.dict(os.environ, env, clear=False):
                def forward_headers(token):
                    response = fwd_client.get(
                        "/internal/auth/workbench-forward",
                        headers={
                            "X-Internal-Proxy-Secret": "fwd-secret",
                            "Cookie": f"ikarao_workbench={token}",
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    return {
                        "X-Internal-Proxy-Secret": "internal-proxy-secret",
                        "X-Workbench-User-Id": response.headers["X-Workbench-User-Id"],
                        "X-Workbench-Username": response.headers["X-Workbench-Username"],
                        "X-Workbench-Role": response.headers["X-Workbench-Role"],
                        "X-Workbench-Session-Id": response.headers["X-Workbench-Session-Id"],
                        "X-Workbench-Session-Issued-At": response.headers[
                            "X-Workbench-Session-Issued-At"
                        ],
                        "X-Workbench-Session-Expires": response.headers[
                            "X-Workbench-Session-Expires"
                        ],
                        "X-Workbench-Display-Name": response.headers[
                            "X-Workbench-Display-Name"
                        ],
                        "Origin": ORIGIN,
                    }

                headers1 = forward_headers(staff_token_1)
                headers2 = forward_headers(staff_token_2)
                self.assertEqual(headers1["X-Workbench-Session-Id"], sid1)
                self.assertEqual(headers2["X-Workbench-Session-Id"], sid2)

                db_path = root / "online_chat.db"
                with chat_client(base_env(db_path)) as (app, client, service):
                    session = create_visitor(client)
                    conv = create_conversation(
                        client, session["csrf_token"], request_id="r1"
                    )
                    cid = conv["conversation"]["id"]
                    sent_msg = client.post(
                        f"/api/chat/visitor/conversations/{cid}/messages",
                        headers=visitor_headers(session["csrf_token"]),
                        json={"client_msg_id": "seed-1", "body": "event to leak"},
                    )
                    self.assertEqual(sent_msg.status_code, 200, sent_msg.text)
                    # Confirm agent events exist so a leak would be observable.
                    conn = connect_db(db_path, wal=False)
                    try:
                        event_count = conn.execute(
                            "SELECT COUNT(*) FROM chat_events"
                        ).fetchone()[0]
                    finally:
                        conn.close()
                    self.assertGreater(event_count, 0)

                    # Scenario 1: revocation notification arrives after forward_auth
                    # success but before the SSE HTTP request/registration.
                    revoke = client.post(
                        "/internal/chat/revocations",
                        headers={"X-Chat-Service-Secret": "service-secret"},
                        json={
                            "user_id": staff["id"],
                            "session_ids": [sid1],
                            "revoked_at": time.time(),
                            "revoke_user": True,
                            "reason": "account_updated",
                        },
                    )
                    self.assertEqual(revoke.status_code, 200, revoke.text)
                    self.assertEqual(revoke.json(), {"closed": 0})
                    rejected = client.get(
                        "/api/chat/agent/events",
                        headers=headers1,
                        params={
                            "after_event_id": 0,
                            "db_epoch": conv["db_epoch"],
                            "expected_actor": staff["id"],
                        },
                    )
                    self.assertEqual(rejected.status_code, 401, rejected.text)
                    self.assertEqual(rejected.json()["code"], "SESSION_INVALID")
                    self.assertEqual(service.hub.agent_total, 0)

                    # Scenario 2: SSE registered then notification closes it before
                    # the first drain; no DB event frame may leak.
                    issued2 = float(headers2["X-Workbench-Session-Issued-At"])
                    expires2 = float(headers2["X-Workbench-Session-Expires"])
                    sub = Sub(
                        None,
                        kind="agent",
                        cursor=0,
                        auth_deadline=compute_agent_auth_deadline(
                            time.monotonic(), expires2
                        ),
                        queue_size=service.config.sse_queue_size,
                        user_id=staff["id"],
                        session_id=sid2,
                        db_epoch=conv["db_epoch"],
                        send_timeout=service.config.sse_send_timeout_sec,
                        state_allowed=lambda: service._sub_state_allowed(sub),
                        session_expires_at=expires2,
                        session_issued_at=issued2,
                        auth_check=lambda: not service.revocations.is_session_revoked(
                            staff["id"], sid2, issued2
                        ),
                    )
                    service.hub.register(sub)
                    self.assertEqual(service.hub.agent_total, 1)
                    revoke2 = client.post(
                        "/internal/chat/revocations",
                        headers={"X-Chat-Service-Secret": "service-secret"},
                        json={
                            "user_id": staff["id"],
                            "session_ids": [sid2],
                            "revoked_at": time.time(),
                            "revoke_user": True,
                            "reason": "account_updated",
                        },
                    )
                    self.assertEqual(revoke2.status_code, 200, revoke2.text)
                    self.assertEqual(revoke2.json(), {"closed": 1})
                    self.assertTrue(sub.closed)
                    self.assertEqual(sub.revoke_reason, "auth_expired")

                    async def run_closed_stream():
                        messages = []

                        async def send(message):
                            messages.append(message)

                        request_sent = {"done": False}

                        async def receive():
                            if not request_sent["done"]:
                                request_sent["done"] = True
                                return {
                                    "type": "http.request",
                                    "body": b"",
                                    "more_body": False,
                                }
                            await asyncio.Event().wait()

                        scope = {
                            "type": "http",
                            "asgi": {"version": "3.0"},
                            "http_version": "1.1",
                            "method": "GET",
                            "scheme": "http",
                            "path": "/api/chat/agent/events",
                            "raw_path": b"/api/chat/agent/events",
                            "query_string": b"",
                            "root_path": "",
                            "headers": [],
                            "client": ("testclient", 50000),
                            "server": ("testserver", 80),
                            "state": {},
                        }
                        await asyncio.wait_for(
                            SSEResponse(service, sub)(scope, receive, send),
                            timeout=2.0,
                        )
                        return messages

                    messages = asyncio.run(run_closed_stream())
                    starts, bodies = split_sse_frames(messages)
                    self.assertEqual(starts[0]["status"], 200)
                    self.assertEqual(len([b for b in bodies if b["more_body"] is False]), 1)
                    text = b"".join(b["body"] for b in bodies).decode()
                    events = parse_sse_text(text)
                    self.assertTrue(any(e["event"] == "auth_expired" for e in events))
                    self.assertFalse(
                        any(
                            e["event"] in ("message.created", "ready")
                            for e in events
                        )
                    )
                    self.assertNotIn("event to leak", text)
                    self.assertEqual(service.hub.agent_total, 0)
                    # First drain without registration also rejects immediately.
                    sub3 = Sub(
                        lambda message: None,
                        kind="agent",
                        cursor=0,
                        auth_deadline=time.monotonic() + 100,
                        user_id=staff["id"],
                        session_id=sid2,
                        db_epoch=conv["db_epoch"],
                        session_expires_at=expires2,
                        session_issued_at=issued2,
                    )
                    frames3 = []

                    async def send3(message):
                        frames3.append(message)

                    sub3._response_send = send3
                    asyncio.run(drain_from_db(sub3, service))
                    self.assertTrue(sub3.closed)
                    self.assertEqual(sub3.revoke_reason, "auth_expired")
                    self.assertEqual(sub3.extra.get("abort_detail"), "session_invalid")
                    self.assertEqual(frames3, [])
                    self.assertEqual(sub3.cursor, 0)


class TestH02AccountRevocationsAndNotifications(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.review_db = self.root / "review-history.db"
        self.store = UserStore(str(self.root / "workbench-users.db"))
        self.store.setup(
            self.store.grant_setup(),
            "test.admin",
            "Admin",
            PASSWORD,
        )
        self.admin = self.store.users()[0]
        self.store.add(
            self.admin,
            "test.staff",
            "Staff Display",
            PASSWORD,
            "staff",
        )
        self.staff = next(u for u in self.store.users() if u["role"] == "staff")

    def test_h02_store_disable_password_and_profile_return_real_revocation_fields(self):
        # Disable account: real session hashes and revoke_user=True.
        (token1, _), _ = self.store.login("test.staff", PASSWORD, "t1")
        (token2, _), _ = self.store.login("test.staff", PASSWORD, "t2")
        expected = {digest(token1), digest(token2)}
        disabled = self.store.update_with_revocation(
            self.admin, self.staff["id"], self.staff["name"], "staff", False
        )
        self.assertEqual(disabled["user_id"], self.staff["id"])
        self.assertEqual(set(disabled["session_ids"]), expected)
        self.assertEqual(len(disabled["session_ids"]), 2)
        self.assertIs(disabled["revoke_user"], True)
        self.assertIsInstance(disabled["revoked_at"], float)
        self.assertGreater(disabled["revoked_at"], time.time() - 10)
        self.assertIsNone(self.store.session(token1))
        self.assertIsNone(self.store.session(token2))

        # Re-enable, then password change: real session hashes and revoke_user=True.
        self.store.update_with_revocation(
            self.admin, self.staff["id"], self.staff["name"], "staff", True
        )
        (token3, _), _ = self.store.login("test.staff", PASSWORD, "t3")
        (token4, _), _ = self.store.login("test.staff", PASSWORD, "t4")
        staff_actor = self.store.session(token3)
        self.assertIsNotNone(staff_actor)
        changed = self.store.change_password_with_revocation(
            staff_actor, PASSWORD, NEW_PASSWORD
        )
        self.assertEqual(changed["user_id"], self.staff["id"])
        self.assertEqual(
            set(changed["session_ids"]), {digest(token3), digest(token4)}
        )
        self.assertIs(changed["revoke_user"], True)
        self.assertIsInstance(changed["revoked_at"], float)
        self.assertGreater(changed["revoked_at"], time.time() - 10)
        self.assertIsNone(self.store.session(token3))
        self.assertIsNone(self.store.session(token4))
        self.assertIsNone(self.store.login("test.staff", PASSWORD, "t")[0])
        (token5, _), _ = self.store.login("test.staff", NEW_PASSWORD, "t5")
        self.assertIsNotNone(self.store.session(token5))

        # Profile edit: rotates current session; old hashes revoked, new excluded.
        (token6, _), _ = self.store.login("test.staff", NEW_PASSWORD, "t6")
        actor = self.store.session(token5)
        edited = self.store.edit_profile_with_revocation(
            actor, actor["revision"], "staff.renamed", "Renamed Staff", token5
        )
        new_token = edited["token"]
        self.assertEqual(edited["user_id"], self.staff["id"])
        self.assertEqual(
            set(edited["session_ids"]), {digest(token5), digest(token6)}
        )
        self.assertNotIn(digest(new_token), edited["session_ids"])
        self.assertIs(edited["revoke_user"], False)
        self.assertIsInstance(edited["revoked_at"], float)
        self.assertGreater(edited["revoked_at"], time.time() - 10)
        self.assertIsNone(self.store.session(token5))
        self.assertIsNone(self.store.session(token6))
        new_actor = self.store.session(new_token)
        self.assertIsNotNone(new_actor)
        self.assertEqual(new_actor["username"], "staff.renamed")
        self.assertEqual(new_actor["name"], "Renamed Staff")

    def test_h02_apply_revocations_user_watermark_and_rotated_session_survival(self):
        (old_token, _), _ = self.store.login("test.staff", PASSWORD, "t1")
        (other_token, _), _ = self.store.login("test.staff", PASSWORD, "t2")
        actor = self.store.session(old_token)
        edited = self.store.edit_profile_with_revocation(
            actor, actor["revision"], "staff.rotated", "Rotated Staff", old_token
        )
        new_token = edited["token"]
        new_meta = self.store.session_with_meta(new_token)
        self.assertIsNotNone(new_meta)
        self.assertNotIn(digest(new_token), edited["session_ids"])
        svc = ChatService(
            ChatConfig.from_env(base_env(self.root / "online_chat.db"))
        )
        # Profile revocation notification (revoke_user=False) must not set the
        # user watermark, otherwise the rotated session sharing issued_at dies.
        asyncio.run(
            svc.apply_revocations(
                session_ids=edited["session_ids"],
                user_id=edited["user_id"],
                revoked_at=edited["revoked_at"],
                reason="profile_updated",
                revoke_user=False,
            )
        )
        self.assertIn(digest(old_token), svc.revocations.revoked_sessions)
        self.assertIn(digest(other_token), svc.revocations.revoked_sessions)
        self.assertNotIn(digest(new_token), svc.revocations.revoked_sessions)
        self.assertFalse(svc.revocations.target_revoked(edited["user_id"]))
        self.assertFalse(
            svc.revocations.is_session_revoked(
                edited["user_id"], new_meta["session_id"], new_meta["issued_at"]
            )
        )
        # Non-empty session_ids plus user_id/revoke_user=True must still update
        # revoked_user_before so target_revoked() is True.
        revoke_ts = time.time()
        asyncio.run(
            svc.apply_revocations(
                session_ids=[digest(new_token)],
                user_id=edited["user_id"],
                revoked_at=revoke_ts,
                reason="account_updated",
                revoke_user=True,
            )
        )
        self.assertTrue(svc.revocations.target_revoked(edited["user_id"]))
        self.assertEqual(
            svc.revocations.revoked_user_before[edited["user_id"]], revoke_ts
        )
        self.assertTrue(
            svc.revocations.is_session_revoked(
                edited["user_id"], "f" * 64, revoke_ts
            )
        )

    def test_h02_notification_batches_over_200_session_ids_and_checks_http_status(self):
        calls = []
        statuses = [500, 200]

        class FakeResponse:
            def __init__(self, status_code):
                self.status_code = status_code

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url, *, headers=None, json=None):
                calls.append({"url": url, "headers": headers, "json": json})
                return FakeResponse(statuses[len(calls) - 1])

        sessions = [f"{i:064x}" for i in range(205)]
        payload = {
            "user_id": self.staff["id"],
            "session_ids": sessions,
            "revoked_at": 1234.5,
            "revoke_user": True,
            "reason": "account_updated",
        }
        env = {
            "AGENT_ONLINE_CHAT_ENABLED": "true",
            "CHAT_API_INTERNAL_URL": "http://chat.test",
            "CHAT_SERVICE_SECRET": "svc-secret",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
            httpx, "AsyncClient", FakeAsyncClient
        ), self.assertLogs("ikarao.review", level="WARNING") as logs:
            asyncio.run(review_routes._notify_chat_revocation(payload))
        self.assertEqual(len(calls), 2)
        self.assertEqual([len(c["json"]["session_ids"]) for c in calls], [200, 5])
        flattened = []
        for call in calls:
            self.assertEqual(call["url"], "http://chat.test/internal/chat/revocations")
            self.assertEqual(
                call["headers"], {"X-Chat-Service-Secret": "svc-secret"}
            )
            body = call["json"]
            self.assertEqual(body["user_id"], self.staff["id"])
            self.assertEqual(body["revoked_at"], 1234.5)
            self.assertIs(body["revoke_user"], True)
            self.assertEqual(body["reason"], "account_updated")
            self.assertLessEqual(len(body["session_ids"]), 200)
            flattened.extend(body["session_ids"])
        self.assertEqual(flattened, sessions)
        self.assertTrue(
            any("HTTP 500" in line for line in logs.output),
            logs.output,
        )

    def test_h02_review_routes_emit_real_revocation_notifications_and_rotate_profile(self):
        app = FastAPI()
        app.include_router(review_routes.router)
        notifications = []

        async def capture(payload):
            notifications.append(dict(payload))

        client = TestClient(app)
        admin_token = self.store.login("test.admin", PASSWORD, "admin")[0][0]
        with patch.object(review_routes, "users", return_value=self.store), patch.object(
            review_routes, "_notify_chat_revocation", new=capture
        ):
            # Disable staff via admin route.
            staff_token = self.store.login("test.staff", PASSWORD, "s1")[0][0]
            notifications.clear()
            response = client.put(
                f"/review/users/{self.staff['id']}",
                headers={
                    "Cookie": f"ikarao_workbench={admin_token}",
                    "Origin": ORIGIN,
                },
                json={
                    "name": self.staff["name"],
                    "role": "staff",
                    "active": False,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(notifications), 1)
            disable_note = notifications[0]
            self.assertEqual(disable_note["user_id"], self.staff["id"])
            self.assertEqual(disable_note["session_ids"], [digest(staff_token)])
            self.assertIs(disable_note["revoke_user"], True)
            self.assertEqual(disable_note["reason"], "account_updated")
            self.assertIsInstance(disable_note["revoked_at"], float)
            self.assertGreater(disable_note["revoked_at"], time.time() - 10)
            self.assertIsNone(self.store.session(staff_token))

            # Re-enable and change password via own account route.
            self.store.update_with_revocation(
                self.admin,
                self.staff["id"],
                self.staff["name"],
                "staff",
                True,
            )
            staff_token = self.store.login("test.staff", PASSWORD, "s2")[0][0]
            notifications.clear()
            response = client.post(
                "/review/password",
                headers={
                    "Cookie": f"ikarao_workbench={staff_token}",
                    "Origin": ORIGIN,
                },
                json={"current": PASSWORD, "password": NEW_PASSWORD},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(notifications), 1)
            password_note = notifications[0]
            self.assertEqual(password_note["user_id"], self.staff["id"])
            self.assertEqual(password_note["session_ids"], [digest(staff_token)])
            self.assertIs(password_note["revoke_user"], True)
            self.assertEqual(password_note["reason"], "password_changed")
            self.assertIsInstance(password_note["revoked_at"], float)
            self.assertGreater(password_note["revoked_at"], time.time() - 10)
            self.assertIsNone(self.store.session(staff_token))

            # Profile edit via own account route rotates current session only.
            token1 = self.store.login("test.staff", NEW_PASSWORD, "s3")[0][0]
            token2 = self.store.login("test.staff", NEW_PASSWORD, "s4")[0][0]
            actor = self.store.session(token1)
            notifications.clear()
            response = client.put(
                "/review/account",
                headers={
                    "Cookie": f"ikarao_workbench={token1}",
                    "Origin": ORIGIN,
                },
                json={
                    "revision": actor["revision"],
                    "username": "staff.edited",
                    "name": "Edited Staff",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            new_token = response.cookies.get(review_routes.COOKIE)
            self.assertTrue(new_token)
            self.assertNotEqual(new_token, token1)
            self.assertEqual(len(notifications), 1)
            profile_note = notifications[0]
            self.assertEqual(profile_note["user_id"], self.staff["id"])
            self.assertEqual(
                set(profile_note["session_ids"]),
                {digest(token1), digest(token2)},
            )
            self.assertNotIn(digest(new_token), profile_note["session_ids"])
            self.assertIs(profile_note["revoke_user"], False)
            self.assertEqual(profile_note["reason"], "profile_updated")
            self.assertIsInstance(profile_note["revoked_at"], float)
            self.assertGreater(profile_note["revoked_at"], time.time() - 10)
            self.assertIsNone(self.store.session(token1))
            self.assertIsNone(self.store.session(token2))
            new_meta = self.store.session_with_meta(new_token)
            self.assertIsNotNone(new_meta)

            # Feed the real notification payload into apply_revocations; the
            # rotated session must remain valid.
            svc = ChatService(
                ChatConfig.from_env(base_env(self.root / "online_chat.db"))
            )
            asyncio.run(
                svc.apply_revocations(
                    session_ids=profile_note["session_ids"],
                    user_id=profile_note["user_id"],
                    revoked_at=profile_note["revoked_at"],
                    reason=profile_note["reason"],
                    revoke_user=profile_note["revoke_user"],
                )
            )
            self.assertFalse(svc.revocations.target_revoked(self.staff["id"]))
            self.assertFalse(
                svc.revocations.is_session_revoked(
                    self.staff["id"],
                    new_meta["session_id"],
                    new_meta["issued_at"],
                )
            )
            self.assertTrue(
                svc.revocations.is_session_revoked(
                    self.staff["id"], digest(token1), 0
                )
            )


class TestH07WriteQueueAndControlPlane(unittest.IsolatedAsyncioTestCase):
    async def test_h07_queued_disable_then_create_visitor_session_rejected_no_row(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = await _start_service(db_path)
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
                disable_task = asyncio.create_task(
                    svc.update_runtime_state(
                        mode="disabled",
                        reason="queued maintenance",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                )
                deadline = time.monotonic() + 1.0
                while svc.write_queue.qsize() < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.001)
                self.assertEqual(svc.write_queue.qsize(), 1)
                create_task = asyncio.create_task(svc.create_visitor_session())
                while svc.write_queue.qsize() < 2 and time.monotonic() < deadline:
                    await asyncio.sleep(0.001)
                self.assertEqual(svc.write_queue.qsize(), 2)
                self.assertFalse(disable_task.done())
                self.assertFalse(create_task.done())
                release.set()
                await asyncio.wait_for(first, timeout=2.0)
                disabled = await asyncio.wait_for(disable_task, timeout=2.0)
                self.assertEqual(disabled["state"], "disabled")
                with self.assertRaises(ChatError) as ctx:
                    await asyncio.wait_for(create_task, timeout=2.0)
                self.assertEqual(ctx.exception.status_code, 410)
                self.assertEqual(ctx.exception.code, "FEATURE_DISABLED")
                conn = svc.db.connect()
                try:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM chat_visitors").fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0],
                        0,
                    )
                finally:
                    conn.close()
            finally:
                release.set()
                await svc.stop()

    async def test_h07_queued_write_times_out_using_queued_mono_before_execution(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = await _start_service(
                db_path, CHAT_WRITE_QUEUE_TIMEOUT_SEC="0.05"
            )
            started = threading.Event()
            release = threading.Event()
            executed = {"value": False}
            try:
                def blocker(conn):
                    started.set()
                    release.wait(2)
                    return "blocker-done"

                first = asyncio.create_task(svc.submit_write(blocker))
                await asyncio.to_thread(started.wait, 1)

                def queued_fn(conn):
                    executed["value"] = True
                    return "should-not-run"

                queued = asyncio.create_task(svc.submit_write(queued_fn))
                deadline = time.monotonic() + 1.0
                while svc.write_queue.qsize() < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.001)
                self.assertEqual(svc.write_queue.qsize(), 1)
                await asyncio.sleep(0.08)
                self.assertFalse(executed["value"])
                release.set()
                self.assertEqual(
                    await asyncio.wait_for(first, timeout=2.0), "blocker-done"
                )
                with self.assertRaises(ChatError) as ctx:
                    await asyncio.wait_for(queued, timeout=2.0)
                self.assertEqual(ctx.exception.status_code, 503)
                self.assertEqual(ctx.exception.code, "WRITE_QUEUE_BUSY")
                self.assertIn("超时", ctx.exception.detail)
                self.assertFalse(executed["value"])
            finally:
                release.set()
                await svc.stop()

    async def test_h07_request_cancel_after_start_still_commits_and_calls_after_commit(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = await _start_service(db_path)
            started = threading.Event()
            release = threading.Event()
            after_done = threading.Event()
            after_results = []
            try:
                def fn(conn):
                    conn.execute(
                        "INSERT INTO chat_audit_logs(id,actor_type,action,target_type,created_at) "
                        "VALUES (?,?,?,?,?)",
                        (
                            "a_" + "1" * 31,
                            "system",
                            "test.cancel_after_start",
                            "test",
                            int(time.time()),
                        ),
                    )
                    started.set()
                    release.wait(2)
                    return {"committed": True}

                def after_commit(result):
                    after_results.append(result)
                    after_done.set()

                task = asyncio.create_task(svc.submit_write(fn, after_commit=after_commit))
                await asyncio.to_thread(started.wait, 1)
                self.assertFalse(task.done())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(after_done.is_set())
                release.set()
                await asyncio.wait_for(asyncio.to_thread(after_done.wait, 1), timeout=2.0)
                self.assertEqual(after_results, [{"committed": True}])
                conn = svc.db.connect()
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM chat_audit_logs WHERE action=?",
                        ("test.cancel_after_start",),
                    ).fetchone()
                    self.assertEqual(row[0], 1)
                finally:
                    conn.close()
                # Writer thread remains healthy after the cancelled caller.
                self.assertEqual(await svc.submit_write(lambda conn: "ok"), "ok")
            finally:
                release.set()
                await svc.stop()

    async def test_h07_control_plane_rejects_unconfirmed_gate_and_deployment_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # Local deployment hard switch disabled.
            db_disabled = root / "disabled.db"
            svc_disabled = ChatService(
                ChatConfig.from_env(
                    base_env(
                        db_disabled, CHAT_API_ONLINE_CHAT_ENABLED="false"
                    )
                )
            )

            async def gate_failure():
                raise RuntimeError("network unavailable")

            with patch.object(svc_disabled.workbench, "chat_gate", gate_failure):
                await svc_disabled.start()
            try:
                before = svc_disabled._runtime_state_row()
                with self.assertRaises(ChatError) as ctx:
                    await svc_disabled.update_runtime_state(
                        mode="disabled",
                        reason="must reject",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                self.assertEqual(ctx.exception.status_code, 403)
                self.assertEqual(ctx.exception.code, "DEPLOYMENT_DISABLED")
                after = svc_disabled._runtime_state_row()
                self.assertEqual(
                    (after["mode"], after["reason"]),
                    (before["mode"], before["reason"]),
                )
            finally:
                await svc_disabled.stop()

            # Local enabled but peer gate never confirmed / observed false.
            db_gate = root / "gate.db"
            svc_gate = ChatService(ChatConfig.from_env(base_env(db_gate)))
            with patch.object(svc_gate.workbench, "chat_gate", gate_failure):
                await svc_gate.start()
            try:
                self.assertFalse(svc_gate.gate_cache.confirmed_once)
                before = svc_gate._runtime_state_row()
                with self.assertRaises(ChatError) as ctx:
                    await svc_gate.update_runtime_state(
                        mode="disabled",
                        reason="unconfirmed",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                self.assertEqual(ctx.exception.code, "DEPLOYMENT_DISABLED")
                svc_gate.gate_cache.on_gate_response(False, time.monotonic())
                self.assertTrue(svc_gate.gate_cache.confirmed_once)
                self.assertIs(svc_gate.gate_cache.last_observed_enabled, False)
                with self.assertRaises(ChatError) as ctx2:
                    await svc_gate.update_runtime_state(
                        mode="disabled",
                        reason="observed false",
                        actor_id="a" * 32,
                        **control_state_session_kwargs(),
                    )
                self.assertEqual(ctx2.exception.code, "DEPLOYMENT_DISABLED")
                after_reject = svc_gate._runtime_state_row()
                self.assertEqual(
                    (after_reject["mode"], after_reject["reason"]),
                    (before["mode"], before["reason"]),
                )
                conn = svc_gate.db.connect()
                try:
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM chat_events WHERE event_type='state.changed'"
                        ).fetchone()[0],
                        0,
                    )
                finally:
                    conn.close()
                # Once confirmed true, the control plane accepts the update.
                svc_gate.gate_cache.on_gate_response(True, time.monotonic())
                updated = await svc_gate.update_runtime_state(
                    mode="disabled",
                    reason="allowed after confirmation",
                    actor_id="a" * 32,
                    **control_state_session_kwargs(),
                )
                self.assertEqual(updated["state"], "disabled")
                row = svc_gate._runtime_state_row()
                self.assertEqual(row["mode"], "disabled")
                self.assertEqual(row["reason"], "allowed after confirmation")
            finally:
                await svc_gate.stop()


class TestH08ShieldedTransactionDuringStop(unittest.IsolatedAsyncioTestCase):
    async def test_h08_inflight_shielded_transaction_completes_during_stop(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = Path(d) / "online_chat.db"
            svc = await _start_service(db_path)
            started = threading.Event()
            release = threading.Event()

            def fn(conn):
                conn.execute(
                    "INSERT INTO chat_audit_logs(id,actor_type,action,target_type,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (
                        "a_" + "2" * 31,
                        "system",
                        "test.h08.shielded",
                        "test",
                        int(time.time()),
                    ),
                )
                started.set()
                release.wait(3)
                return {"value": 4242, "committed": True}

            write_task = asyncio.create_task(svc.submit_write(fn))
            await asyncio.to_thread(started.wait, 1)
            self.assertFalse(write_task.done())
            stop_task = asyncio.create_task(svc.stop())
            deadline = time.monotonic() + 1.0
            while not svc._stopping and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            self.assertTrue(svc._stopping)
            await asyncio.sleep(0.02)
            # stop() waits for the in-flight transaction instead of deadlocking
            # or cancelling it into a 503.
            self.assertFalse(stop_task.done())
            self.assertFalse(write_task.done())
            release.set()
            result = await asyncio.wait_for(write_task, timeout=2.0)
            self.assertEqual(result, {"value": 4242, "committed": True})
            await asyncio.wait_for(stop_task, timeout=2.0)
            self.assertTrue(svc._stopped)
            self.assertFalse(svc._started)
            self.assertIsNone(svc.executor)
            self.assertIsNone(svc._process_lock)
            self.assertIsNone(svc._worker_task)
            conn = connect_db(db_path, wal=False)
            try:
                count = conn.execute(
                    "SELECT COUNT(*) FROM chat_audit_logs WHERE action=?",
                    ("test.h08.shielded",),
                ).fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                conn.close()
            # The DB process lock was released; a new service can acquire it.
            svc2 = ChatService(ChatConfig.from_env(base_env(db_path)))

            async def gate_enabled():
                return True

            with patch.object(svc2.workbench, "chat_gate", gate_enabled):
                await svc2.start()
            try:
                self.assertIsNotNone(svc2._process_lock)
            finally:
                await svc2.stop()


if __name__ == "__main__":
    unittest.main()
