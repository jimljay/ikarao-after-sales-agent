"""SSE streaming, DB drain pagination, lifecycle, backup-recovery and watchdog tests."""
from __future__ import annotations

import ast
import asyncio
from contextlib import suppress
import inspect
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from app.chat_config import ChatConfig
from app.chat_db import connect_db, initialize_database
from app.chat_guardrails import client_msg_hash, token_hash
from app.chat_hub import (
    ChatHub,
    StreamAbort,
    StreamLimitError,
    StreamWake,
    Sub,
    compute_agent_auth_deadline,
    deadline_watchdog,
    emit_or_abort,
)
from app.chat_service import ChatService, drain_from_db
import app.chat_store as store
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    asgi_collect,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    dev_cookie_name,
    parse_sse_text,
    split_sse_frames,
    visitor_headers,
)


def collect_frames():
    frames = []

    async def fake_send(message):
        if message["type"] == "http.response.body":
            frames.append(message)

    return frames, fake_send


def seed_agent_events(db_path, count, *, conversation_id=None):
    conn = connect_db(db_path, wal=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for i in range(count):
            cur = conn.execute(
                "INSERT INTO chat_events(event_type,conversation_id,visibility,actor_type,actor_id,payload_json,created_at) "
                "VALUES ('message.created',?, 'public', 'system', 'seed', ?, ?)",
                (
                    conversation_id,
                    json.dumps({"i": i, "conversation_id": conversation_id}),
                    int(time.time()),
                ),
            )
            event_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE chat_runtime_state SET last_assigned_event_id=MAX(last_assigned_event_id,?), updated_at=? WHERE id=1",
            (event_id, int(time.time())) if count else (0, int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def seed_visitor_messages(db_path, cid, count):
    conn = connect_db(db_path, wal=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM chat_conversations WHERE id=?", (cid,)).fetchone()
        seq = int(row["next_seq"])
        public_seq = int(row["next_public_seq"])
        for i in range(count):
            conn.execute(
                "INSERT INTO chat_messages(id,conversation_id,seq,public_seq,sender_type,sender_id,client_msg_id,client_msg_hash,visibility,body,delivery_state,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "m_" + f"{seq:032d}",
                    cid,
                    seq,
                    public_seq,
                    "visitor",
                    "seedvisitor",
                    f"seed-{seq}",
                    client_msg_hash(cid, "public", f"body {seq}"),
                    "public",
                    f"body {seq}",
                    "committed",
                    int(time.time()),
                    int(time.time()),
                ),
            )
            seq += 1
            public_seq += 1
        conn.execute(
            "UPDATE chat_conversations SET next_seq=?, next_public_seq=?, last_message_seq=?, last_public_seq=?, updated_at=? WHERE id=?",
            (seq, public_seq, seq - 1, public_seq - 1, int(time.time()), cid),
        )
        conn.commit()
    finally:
        conn.close()


async def start_service(db_path, **overrides):
    env = base_env(db_path, **overrides)
    svc = ChatService(ChatConfig.from_env(env))
    await svc.start()
    svc.gate_cache.on_gate_response(True, time.monotonic())
    info = await svc.create_visitor_session()
    conv = await svc.create_conversation(
        token_hash_value=info["token_hash"], client_request_id="r1"
    )
    return svc, info, conv


class TestSubAndFrames(unittest.IsolatedAsyncioTestCase):
    async def test_send_frame_always_more_body_true_and_unique_finish_response(self):
        sent = []

        async def send(message):
            sent.append(message)

        sub = Sub(send, kind="visitor", cursor=0)
        await sub.send_frame(b"event: message.created\ndata: {}\n\n")
        await sub.send_frame(b"event: ping\ndata: {}\n\n")
        await sub.send_frame(b"event: message.created\ndata: {}\n\n")
        self.assertEqual(len(sent), 3)
        self.assertTrue(all(m["more_body"] is True for m in sent))
        await sub.finish_response(b"terminal")
        self.assertEqual(len(sent), 4)
        self.assertFalse(sent[-1]["more_body"])
        self.assertEqual(sent[-1]["body"], b"terminal")
        # Idempotent finish_response never emits a second ending message.
        await sub.finish_response(b"again")
        self.assertEqual(len(sent), 4)
        with self.assertRaises(StreamAbort) as ctx:
            await sub.send_frame(b"late")
        self.assertEqual(ctx.exception.reason, "response_completed")

    async def test_finish_response_swallows_client_disconnect_error(self):
        async def broken_send(message):
            raise OSError("client disconnected")

        sub = Sub(broken_send, kind="agent", cursor=0)
        await sub.finish_response(b"terminal")
        self.assertTrue(sub._response_completed)

    async def test_emit_or_abort_pre_post_checks_and_effective_timeout(self):
        sent = []
        allowed = {"value": True}

        async def send(message):
            sent.append(message)

        sub = Sub(
            send,
            kind="agent",
            cursor=0,
            auth_deadline=time.monotonic() + 10,
            send_timeout=1.0,
            state_allowed=lambda: allowed["value"],
        )
        await emit_or_abort(sub, b"ok")
        self.assertEqual(len(sent), 1)
        # State switch aborts before send.
        allowed["value"] = False
        with self.assertRaises(StreamAbort) as ctx:
            await emit_or_abort(sub, b"blocked")
        self.assertEqual(ctx.exception.reason, "state_changed")
        allowed["value"] = True
        # Expired deadline aborts before send.
        sub.auth_deadline = time.monotonic() - 0.01
        with self.assertRaises(StreamAbort) as ctx:
            await emit_or_abort(sub, b"expired")
        self.assertEqual(ctx.exception.reason, "auth_expired")
        # Send timeout aborts without returning success.
        async def hanging_send(message):
            await asyncio.sleep(1)

        sub2 = Sub(
            hanging_send,
            kind="visitor",
            cursor=0,
            auth_deadline=time.monotonic() + 10,
            send_timeout=0.05,
        )
        with self.assertRaises(StreamAbort) as ctx:
            await emit_or_abort(sub2, b"slow")
        self.assertEqual(ctx.exception.reason, "send_timeout")
        self.assertTrue(sub2.closed)
        # Post-send revocation check aborts even if send returned normally.
        async def revoke_during_send(message):
            sub3.abort("auth_expired")
            sent.append(message)

        sub3 = Sub(
            revoke_during_send,
            kind="visitor",
            cursor=0,
            auth_deadline=time.monotonic() + 10,
        )
        with self.assertRaises(StreamAbort) as ctx:
            await emit_or_abort(sub3, b"after")
        self.assertEqual(ctx.exception.reason, "auth_expired")

    async def test_agent_auth_deadline_formula_and_watchdog_renewal(self):
        with patch_time(monotonic=1000.0, wall=5000.0):
            deadline = compute_agent_auth_deadline(1000.0, 5030.0)
            self.assertEqual(deadline, 1030.0)
            later_session = compute_agent_auth_deadline(1000.0, 6000.0)
            self.assertEqual(later_session, 1060.0)
            expired_session = compute_agent_auth_deadline(1000.0, 4990.0)
            self.assertEqual(expired_session, 1000.0)
        # Renewal prevents watchdog cancel; no renewal cancels at deadline.
        sub = Sub(
            lambda m: asyncio.sleep(0, m),
            kind="agent",
            auth_deadline=time.monotonic() + 0.06,
        )
        stream_task = asyncio.create_task(asyncio.sleep(10))
        watchdog = asyncio.create_task(deadline_watchdog(sub, stream_task))
        await asyncio.sleep(0.02)
        sub.last_ok_mono = time.monotonic()
        sub.auth_deadline = time.monotonic() + 0.25
        sub.deadline_updated_event.set()
        await asyncio.sleep(0.1)
        self.assertFalse(stream_task.cancelled())
        self.assertFalse(sub.closed)
        watchdog.cancel()
        with suppress(asyncio.CancelledError):
            await watchdog
        stream_task.cancel()
        with suppress(asyncio.CancelledError):
            await stream_task
        sub2 = Sub(
            lambda m: asyncio.sleep(0, m),
            kind="agent",
            auth_deadline=time.monotonic() + 0.03,
        )
        task2 = asyncio.create_task(asyncio.sleep(10))
        watchdog2 = asyncio.create_task(deadline_watchdog(sub2, task2))
        await asyncio.sleep(0.09)
        self.assertTrue(task2.cancelled())
        self.assertTrue(sub2.closed)
        self.assertEqual(sub2.revoke_reason, "auth_expired")
        watchdog2.cancel()
        with suppress(asyncio.CancelledError):
            await watchdog2


class patch_time:
    """Small context manager patching chat_hub time.time/time.monotonic."""

    def __init__(self, *, monotonic, wall):
        self.monotonic = monotonic
        self.wall = wall
        self.patches = []

    def __enter__(self):
        from unittest.mock import patch

        self.patches = [
            patch("app.chat_hub.time.monotonic", side_effect=lambda: self.monotonic),
            patch("app.chat_hub.time.time", side_effect=lambda: self.wall),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        for p in reversed(self.patches):
            p.stop()


class TestSseDbDrain(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "online_chat.db"

    def tearDown(self):
        self.tmp.cleanup()

    async def _service(self, **overrides):
        svc, info, conv = await start_service(self.db_path, **overrides)
        return svc, info, conv

    async def test_drain_is_plain_coroutine_without_yield(self):
        self.assertTrue(inspect.iscoroutinefunction(drain_from_db))
        source = inspect.getsource(drain_from_db)
        tree = ast.parse(source)
        yields = [node for node in ast.walk(tree) if isinstance(node, (ast.Yield, ast.YieldFrom))]
        self.assertEqual(yields, [])
        self.assertIn("await emit_or_abort", source)

    async def test_agent_pagination_499_500_501_502_1001(self):
        for gap, expected_rounds in (
            (499, [(499, False)]),
            (500, [(500, False)]),
            (501, [(500, True), (1, False)]),
            (502, [(500, True), (2, False)]),
            (1001, [(500, True), (500, True), (1, False)]),
        ):
            with self.subTest(gap=gap):
                db = self.db_path.with_name(f"events-{gap}.db")
                initialize_database(db, mode="online")
                svc = ChatService(ChatConfig.from_env(base_env(db)))
                await svc.start()
                svc.gate_cache.on_gate_response(True, time.monotonic())
                try:
                    seed_agent_events(db, gap)
                    cursor = 0
                    rounds = []
                    all_event_ids = []
                    while True:
                        frames, send = collect_frames()
                        sub = Sub(
                            send,
                            kind="agent",
                            cursor=cursor,
                            auth_deadline=time.monotonic() + 100,
                        )
                        await drain_from_db(sub, svc)
                        events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
                        message_events = [e for e in events if e["event"] == "message.created"]
                        resync_events = [e for e in events if e["event"] == "resync_required"]
                        rounds.append((len(message_events), bool(resync_events)))
                        all_event_ids.extend(int(e["id"]) for e in message_events)
                        if resync_events:
                            self.assertEqual(resync_events[0]["data"]["mode"], "cursor_catchup")
                            cursor = resync_events[0]["data"]["cursor"]
                            self.assertEqual(sub.cursor, cursor)
                        else:
                            break
                    self.assertEqual(rounds, expected_rounds)
                    self.assertEqual(all_event_ids, list(range(1, gap + 1)))
                finally:
                    await svc.stop()

    async def test_agent_non_contiguous_event_ids_and_duplicate_wakes(self):
        svc, info, conv = await self._service()
        try:
            conn = connect_db(self.db_path, wal=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for event_id in (1000, 1005):
                    conn.execute(
                        "INSERT INTO chat_events(event_id,event_type,conversation_id,visibility,actor_type,actor_id,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (event_id, "message.created", None, "public", "system", "seed", "{}", int(time.time())),
                    )
                conn.execute(
                    "UPDATE chat_runtime_state SET last_assigned_event_id=1005 WHERE id=1"
                )
                conn.commit()
            finally:
                conn.close()
            frames, send = collect_frames()
            sub = Sub(send, kind="agent", cursor=999, auth_deadline=time.monotonic() + 100)
            await drain_from_db(sub, svc)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            ids = [int(e["id"]) for e in events if e["event"] == "message.created"]
            self.assertEqual(ids, [1000, 1005])
            self.assertEqual(sub.cursor, 1005)
            # Duplicate wakes with hints never re-send consumed records.
            svc.hub.notify_agent(cursor_hint=1000, reason="dup")
            svc.hub.notify_agent(cursor_hint=1005, reason="dup")
            frames2, send2 = collect_frames()
            sub2 = Sub(send2, kind="agent", cursor=1005, auth_deadline=time.monotonic() + 100)
            await drain_from_db(sub2, svc)
            self.assertEqual(frames2, [])
        finally:
            await svc.stop()

    async def test_visitor_pagination_199_200_201_401(self):
        for total, rounds_expected in (
            (199, [199]),
            (200, [200]),
            (201, [200, 1]),
            (401, [200, 200, 1]),
        ):
            with self.subTest(total=total):
                db = self.db_path.with_name(f"visitor-{total}.db")
                svc, info, conv = await start_service(db)
                try:
                    cid = conv["conversation"]["id"]
                    seed_visitor_messages(db, cid, total)
                    cursor = 0
                    rounds = []
                    seen = []
                    while True:
                        frames, send = collect_frames()
                        sub = Sub(
                            send,
                            kind="visitor",
                            cursor=cursor,
                            auth_deadline=time.monotonic() + 100,
                            conversation_id=cid,
                            db_epoch=conv["db_epoch"],
                            last_sent_state_ver=1,
                        )
                        sub.extra["token_hash"] = info["token_hash"]
                        await drain_from_db(sub, svc)
                        events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
                        msg_events = [e for e in events if e["event"] == "message.created"]
                        resync = [e for e in events if e["event"] == "resync_required"]
                        rounds.append(len(msg_events))
                        seen.extend(int(e["id"]) for e in msg_events)
                        if resync:
                            self.assertEqual(resync[0]["data"]["mode"], "cursor_catchup")
                            cursor = resync[0]["data"]["cursor"]
                        else:
                            break
                    self.assertEqual(rounds, rounds_expected)
                    self.assertEqual(seen, list(range(1, total + 1)))
                finally:
                    await svc.stop()

    async def test_slow_connection_bounded_queue_and_cursor_catchup(self):
        svc, info, conv = await self._service()
        try:
            cid = conv["conversation"]["id"]
            sub = Sub(
                lambda m: asyncio.sleep(0, m),
                kind="visitor",
                cursor=0,
                queue_size=2,
                auth_deadline=time.monotonic() + 100,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
            )
            svc.hub.register(sub)
            for i in range(10):
                svc.hub.notify_visitor(conversation_id=cid, cursor_hint=i, reason="flood")
            self.assertLessEqual(sub.queue.qsize(), 2)
            self.assertTrue(sub.overflowed)
            self.assertGreater(sub.wakes_dropped, 0)
            svc.hub.unregister(sub)
            # Visitor backlog > max_catchup emits cursor_catchup after budget.
            seed_visitor_messages(self.db_path, cid, 5)
            sub.extra["token_hash"] = info["token_hash"]
            frames, send = collect_frames()
            sub2 = Sub(
                send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
            )
            sub2.extra["token_hash"] = info["token_hash"]
            await drain_from_db(sub2, svc, batch_limit=2, max_catchup=2)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            self.assertEqual(len([e for e in events if e["event"] == "message.created"]), 2)
            resync = [e for e in events if e["event"] == "resync_required"]
            self.assertEqual(len(resync), 1)
            self.assertEqual(resync[0]["data"]["mode"], "cursor_catchup")
            self.assertEqual(resync[0]["data"]["cursor"], 2)
            self.assertTrue(sub2.closed)
        finally:
            await svc.stop()

    async def test_no_message_close_and_reopen_emit_conversation_updated(self):
        svc, info, conv = await self._service()
        try:
            cid = conv["conversation"]["id"]
            await svc.visitor_close(
                token_hash_value=info["token_hash"],
                visitor_id=info["visitor_id"],
                conversation_id=cid,
            )
            frames, send = collect_frames()
            sub = Sub(
                send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
            )
            sub.extra["token_hash"] = info["token_hash"]
            await drain_from_db(sub, svc)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            updated = [e for e in events if e["event"] == "conversation.updated"]
            self.assertEqual(len(updated), 1)
            self.assertEqual(updated[0]["data"]["status"], "closed")
            self.assertEqual(updated[0]["data"]["public_state_version"], 2)
            self.assertEqual(sub.last_sent_state_ver, 2)
            self.assertEqual(sub.cursor, 0)
            # Reopen with still no messages -> another conversation.updated only.
            conn = connect_db(self.db_path, wal=False)
            try:
                version = conn.execute(
                    "SELECT version FROM chat_conversations WHERE id=?", (cid,)
                ).fetchone()[0]
            finally:
                conn.close()
            now = int(time.time())
            meta = {
                "actor": {
                    "id": "a" * 32,
                    "username": "alice",
                    "name": "Alice",
                    "role": "staff",
                    "active": True,
                    "revision": 0,
                },
                "session_id": "b" * 64,
                "issued_at": now - 100,
                "expires_at": now + 3600,
            }
            await svc.agent_reopen(
                meta, conversation_id=cid, expected_version=version
            )
            frames2, send2 = collect_frames()
            sub2 = Sub(
                send2,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=2,
            )
            sub2.extra["token_hash"] = info["token_hash"]
            await drain_from_db(sub2, svc)
            events2 = parse_sse_text(b"".join(f["body"] for f in frames2).decode())
            updated2 = [e for e in events2 if e["event"] == "conversation.updated"]
            self.assertEqual(len(updated2), 1)
            self.assertEqual(updated2[0]["data"]["status"], "open")
            self.assertEqual(updated2[0]["data"]["public_state_version"], 3)
        finally:
            await svc.stop()

    async def test_event_purge_same_transaction_triggers_full_bootstrap(self):
        svc, info, conv = await self._service()
        try:
            seed_agent_events(self.db_path, 5)
            conn = connect_db(self.db_path, wal=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE chat_events SET created_at=?",
                    (int(time.time()) - 40 * 86400,),
                )
                conn.commit()
                last = conn.execute(
                    "SELECT MAX(event_id) FROM chat_events"
                ).fetchone()[0]
            finally:
                conn.close()
            purged = await svc.purge_expired_events()
            self.assertEqual(purged["purged_before_event_id"], last)
            conn = connect_db(self.db_path, wal=False)
            try:
                runtime = conn.execute(
                    "SELECT purged_before_event_id,last_assigned_event_id FROM chat_runtime_state WHERE id=1"
                ).fetchone()
                self.assertEqual(runtime["purged_before_event_id"], last)
                self.assertLessEqual(
                    runtime["purged_before_event_id"], runtime["last_assigned_event_id"]
                )
            finally:
                conn.close()
            # Cursor older than purge boundary gets full_bootstrap.
            frames, send = collect_frames()
            sub = Sub(send, kind="agent", cursor=1, auth_deadline=time.monotonic() + 100)
            await drain_from_db(sub, svc)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            resync = [e for e in events if e["event"] == "resync_required"]
            self.assertEqual(len(resync), 1)
            self.assertEqual(resync[0]["data"]["mode"], "full_bootstrap")
            self.assertEqual(resync[0]["data"]["reason"], "cursor_purged")
            self.assertTrue(sub.closed)
            # Cursor equal to boundary is still valid.
            frames2, send2 = collect_frames()
            sub2 = Sub(send2, kind="agent", cursor=last, auth_deadline=time.monotonic() + 100)
            await drain_from_db(sub2, svc)
            self.assertEqual(frames2, [])
        finally:
            await svc.stop()

    async def test_send_in_progress_revocation_and_timeout_do_not_advance_cursor(self):
        svc, info, conv = await self._service()
        try:
            cid = conv["conversation"]["id"]
            seed_visitor_messages(self.db_path, cid, 1)
            release = asyncio.Event()
            send_started = asyncio.Event()

            async def blocking_send(message):
                send_started.set()
                await release.wait()

            sub = Sub(
                blocking_send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                send_timeout=1.0,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
            )
            sub.extra["token_hash"] = info["token_hash"]
            task = asyncio.create_task(drain_from_db(sub, svc))
            await asyncio.wait_for(send_started.wait(), timeout=1)
            sub.abort("auth_expired")
            release.set()
            with self.assertRaises(StreamAbort) as ctx:
                await task
            self.assertEqual(ctx.exception.reason, "auth_expired")
            self.assertEqual(sub.cursor, 0)
            # Timeout path also never advances cursor.
            async def slow_send(message):
                await asyncio.sleep(1)

            sub2 = Sub(
                slow_send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                send_timeout=0.05,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
            )
            sub2.extra["token_hash"] = info["token_hash"]
            with self.assertRaises(StreamAbort) as ctx2:
                await drain_from_db(sub2, svc)
            self.assertEqual(ctx2.exception.reason, "send_timeout")
            self.assertEqual(sub2.cursor, 0)
        finally:
            await svc.stop()

    async def test_heartbeat_db_reconciliation_and_registered_before_query(self):
        svc, info, conv = await self._service(
            CHAT_SSE_HEARTBEAT_SECONDS="0.05",
            CHAT_AUTH_RECHECK_INTERVAL_SEC="60",
            CHAT_AUTH_MAX_STALE_SEC="60",
        )
        try:
            cid = conv["conversation"]["id"]
            frames, send = collect_frames()
            sub = Sub(
                send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                queue_size=4,
                conversation_id=cid,
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
                send_timeout=1.0,
                state_allowed=lambda: svc._sub_state_allowed(sub),
            )
            sub.extra["token_hash"] = info["token_hash"]
            # Registered before any DB drain (gap-free subscription ordering).
            svc.hub.register(sub)
            self.assertEqual(svc.hub.visitor_total, 1)
            loop_task = asyncio.create_task(svc._stream_loop(sub))
            await asyncio.sleep(0.02)
            # Insert message directly into DB; deliberately drop Hub notify.
            seed_visitor_messages(self.db_path, cid, 1)
            await asyncio.sleep(0.2)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            self.assertTrue(any(e["event"] == "message.created" for e in events))
            self.assertTrue(any(e["event"] == "ping" for e in events))
            sub.abort("auth_expired")
            with suppress(Exception):
                await loop_task
            svc.hub.unregister(sub)
            self.assertEqual(svc.hub.visitor_total, 0)
        finally:
            await svc.stop()

    async def test_conversation_updated_reconciles_snapshot_to_sse_no_gap(self):
        svc, info, conv = await self._service()
        try:
            cid = conv["conversation"]["id"]
            snapshot = await svc.visitor_snapshot(
                token_hash_value=info["token_hash"], conversation_id=cid
            )
            # New message inserted after snapshot but before SSE connects.
            await svc.visitor_send_message(
                token_hash_value=info["token_hash"],
                visitor_id=info["visitor_id"],
                session_id=info["session_id"],
                session_expires_at=info["expires_at"],
                conversation_id=cid,
                client_msg_id="gap-1",
                body="after snapshot",
            )
            frames, send = collect_frames()
            sub = Sub(
                send,
                kind="visitor",
                cursor=snapshot["snapshot_public_seq"],
                auth_deadline=time.monotonic() + 100,
                conversation_id=cid,
                db_epoch=snapshot["db_epoch"],
                last_sent_state_ver=snapshot["public_state_version"],
            )
            sub.extra["token_hash"] = info["token_hash"]
            await drain_from_db(sub, svc)
            events = parse_sse_text(b"".join(f["body"] for f in frames).decode())
            messages = [e for e in events if e["event"] == "message.created"]
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["data"]["public_seq"], 1)
            self.assertEqual(messages[0]["data"]["message"]["body"], "after snapshot")
        finally:
            await svc.stop()

    async def test_hub_connection_limits_and_release_idempotency(self):
        hub = ChatHub()
        class Cfg:
            max_visitor_streams = 2
            max_agent_streams = 1
            max_streams_per_session = 1
            max_streams_per_agent = 1
            max_streams_per_ip = 2
        hub.configure(Cfg())
        async def send(message):
            return None
        s1 = Sub(send, kind="visitor", session_id="s1", client_ip="1.1.1.1")
        hub.register(s1)
        s2 = Sub(send, kind="visitor", session_id="s1", client_ip="1.1.1.2")
        with self.assertRaises(StreamLimitError) as ctx:
            hub.register(s2)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.code, "STREAM_LIMIT")
        s3 = Sub(send, kind="visitor", session_id="s2", client_ip="1.1.1.1")
        hub.register(s3)
        s4 = Sub(send, kind="visitor", session_id="s3", client_ip="1.1.1.3")
        with self.assertRaises(StreamLimitError):
            hub.register(s4)  # global visitor limit 2
        hub.unregister(s1)
        hub.unregister(s1)  # idempotent
        self.assertEqual(hub.visitor_total, 1)
        hub.unregister(s3)
        self.assertEqual(hub.visitor_total, 0)
        a1 = Sub(send, kind="agent", user_id="u1", client_ip="2.2.2.2")
        hub.register(a1)
        a2 = Sub(send, kind="agent", user_id="u1", client_ip="2.2.2.3")
        with self.assertRaises(StreamLimitError):
            hub.register(a2)
        hub.unregister(a1)
        self.assertEqual(hub.agent_total, 0)


class TestSseRoutesAndRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.env = base_env(self.db_path, CHAT_SSE_HEARTBEAT_SECONDS="0.05")
        self.cm = chat_client(self.env)
        self.app, self.client, self.service = self.cm.__enter__()

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_real_asgi_frames_more_body_true_and_unique_finish(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        headers = agent_headers()
        path = "/api/chat/agent/events"
        query = (
            f"after_event_id=0&db_epoch=wrong-epoch&expected_actor={'a' * 32}"
        ).encode()
        messages = asyncio.run(
            asgi_collect(
                self.app,
                "GET",
                path,
                headers=headers,
                query_string=query,
            )
        )
        starts, bodies = split_sse_frames(messages)
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["status"], 200)
        self.assertGreaterEqual(len(bodies), 2)
        for body in bodies[:-1]:
            self.assertTrue(body["more_body"] is True)
        self.assertFalse(bodies[-1]["more_body"])
        text = b"".join(b["body"] for b in bodies).decode()
        events = parse_sse_text(text)
        self.assertTrue(any(e["event"] == "ready" for e in events))
        resync = [e for e in events if e["event"] == "resync_required"]
        self.assertEqual(len(resync), 1)
        self.assertEqual(resync[0]["data"]["mode"], "full_bootstrap")
        self.assertEqual(resync[0]["data"]["reason"], "epoch_mismatch")
        # Slot released after stream ended.
        self.assertEqual(self.service.hub.agent_total, 0)

    def test_missing_sse_cursor_returns_400_and_old_cookie_auth_expired(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        r = self.client.get(f"/api/chat/visitor/conversations/{conv['conversation']['id']}/events")
        # Cookie exists but required cursor params are missing.
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "CURSOR_REQUIRED")
        # Old/revoked cookie yields auth_expired SSE and closes; slot released.
        old_cookie = self.client.cookies.get(dev_cookie_name())
        conn = connect_db(self.db_path, wal=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE chat_sessions SET revoked_at=?", (int(time.time()),))
            conn.commit()
        finally:
            conn.close()
        messages = asyncio.run(
            asgi_collect(
                self.app,
                "GET",
                f"/api/chat/visitor/conversations/{conv['conversation']['id']}/events",
                headers={
                    "Cookie": f"{dev_cookie_name()}={old_cookie}",
                    "Origin": ORIGIN,
                },
                query_string=(
                    f"after_seq=0&db_epoch={conv['db_epoch']}&after_state_ver=1"
                ).encode(),
            )
        )
        starts, bodies = split_sse_frames(messages)
        self.assertEqual(starts[0]["status"], 200)
        self.assertEqual(len([b for b in bodies if b["more_body"] is False]), 1)
        text = b"".join(b["body"] for b in bodies).decode()
        events = parse_sse_text(text)
        self.assertTrue(any(e["event"] == "auth_expired" for e in events))
        self.assertEqual(self.service.hub.visitor_total, 0)

    def test_backup_restore_epoch_rotation_old_session_401_and_new_identity(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        cid = conv["conversation"]["id"]
        old_epoch = conv["db_epoch"]
        vh = visitor_headers(session["csrf_token"])
        self.client.post(
            f"/api/chat/visitor/conversations/{cid}/messages",
            headers=vh,
            json={"client_msg_id": "old-1", "body": "old secret body"},
        )
        old_cookie = self.client.cookies.get(dev_cookie_name())

        async def rotate():
            def fn(conn):
                return store.rotate_epoch_and_revoke_tx(
                    conn, new_db_epoch="new-epoch-1234567890abcdef"
                )

            return await self.service.submit_write(fn)

        # In-process asyncio.run on service's loop is unsafe; use direct DB transaction.
        conn = connect_db(self.db_path, wal=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            store.rotate_epoch_and_revoke_tx(
                conn, new_db_epoch="new-epoch-1234567890abcdef"
            )
            conn.commit()
        finally:
            conn.close()
        # Old session gets 401 SESSION_INVALID before timeline/epoch checks.
        for path in (
            "/api/chat/visitor/session",
            f"/api/chat/visitor/conversations/{cid}",
            f"/api/chat/visitor/conversations/{cid}/messages?after_seq=0&db_epoch={old_epoch}",
        ):
            r = self.client.get(path, headers={"Origin": ORIGIN})
            self.assertEqual(r.status_code, 401, path)
            self.assertEqual(r.json()["code"], "SESSION_INVALID")
        # Old SSE cookie -> auth_expired and closed.
        messages = asyncio.run(
            asgi_collect(
                self.app,
                "GET",
                f"/api/chat/visitor/conversations/{cid}/events",
                headers={
                    "Cookie": f"{dev_cookie_name()}={old_cookie}",
                    "Origin": ORIGIN,
                },
                query_string=(
                    f"after_seq=0&db_epoch={old_epoch}&after_state_ver=1"
                ).encode(),
            )
        )
        text = b"".join(
            b["body"] for b in messages if b["type"] == "http.response.body"
        ).decode()
        self.assertIn("auth_expired", text)
        self.assertEqual(self.service.hub.visitor_total, 0)
        # Client clears cookie and creates a brand-new anonymous identity.
        self.client.cookies.clear()
        fresh = create_visitor(self.client)
        self.assertNotEqual(fresh["db_epoch"], old_epoch)
        # New visitor cannot access old conversation or read its old body.
        blocked = self.client.get(
            f"/api/chat/visitor/conversations/{cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(blocked.status_code, 404)
        self.assertNotIn("old secret body", blocked.text)
        new_conv = create_conversation(self.client, fresh["csrf_token"], request_id="new-req")
        self.assertTrue(new_conv["created"])
        new_cid = new_conv["conversation"]["id"]
        self.assertNotEqual(new_cid, cid)
        self.client.post(
            f"/api/chat/visitor/conversations/{new_cid}/messages",
            headers=visitor_headers(fresh["csrf_token"]),
            json={"client_msg_id": "new-1", "body": "new body"},
        )
        snap = self.client.get(
            f"/api/chat/visitor/conversations/{new_cid}", headers={"Origin": ORIGIN}
        )
        self.assertEqual(snap.json()["snapshot_public_seq"], 1)
        self.assertEqual(snap.json()["messages"][0]["body"], "new body")
        self.assertNotIn("old secret body", snap.text)

    def test_old_live_sse_drain_auth_failure_and_slot_release(self):
        session = create_visitor(self.client)
        conv = create_conversation(self.client, session["csrf_token"])
        self.client.post(
            f"/api/chat/visitor/conversations/{conv['conversation']['id']}/messages",
            headers=visitor_headers(session["csrf_token"]),
            json={"client_msg_id": "m1", "body": "hello"},
        )
        conn = connect_db(self.db_path, wal=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE chat_sessions SET revoked_at=?", (int(time.time()),))
            conn.commit()
        finally:
            conn.close()

        async def drain_once():
            frames, send = collect_frames()
            sub = Sub(
                send,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                conversation_id=conv["conversation"]["id"],
                db_epoch=conv["db_epoch"],
                last_sent_state_ver=1,
            )
            sub.extra["token_hash"] = token_hash(
                self.client.cookies.get(dev_cookie_name())
            )
            await drain_from_db(sub, self.service)
            return sub, frames

        sub, frames = asyncio.run(drain_once())
        self.assertTrue(sub.closed)
        self.assertEqual(sub.revoke_reason, "auth_expired")
        self.assertEqual(sub.cursor, 0)
        self.assertEqual(frames, [])


if __name__ == "__main__":
    unittest.main()
