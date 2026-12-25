"""Phase 2A tests: private Cloudflare R2 attachment direct-upload closure."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch

import httpx

from app.chat_config import (
    CHAT_ENV_ALLOWED_KEYS,
    ChatConfig,
    ChatConfigError,
    EnvironmentIsolationError,
)
from app.chat_db import (
    DDL,
    EXPECTED_INDEX_COUNT,
    MIGRATION_VERSION,
    ChatDatabaseError,
    connect_db,
    initialize_database,
    schema_checksum,
    validate_database,
)
from app.chat_guardrails import token_hash
from app.chat_hub import Sub
from app.chat_r2 import (
    AwsSigV4Signer,
    R2AttachmentClient,
    build_storage_key,
    canonical_extension,
    sanitize_filename,
    verify_magic_bytes,
)
import app.chat_store as store
from tests.online_chat_test_support import (
    ORIGIN,
    agent_headers,
    base_env,
    chat_client,
    create_conversation,
    create_visitor,
    dev_cookie_name,
    visitor_headers,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WIDGET_CHECKS = PROJECT_ROOT / "tests" / "online_chat_widget_vm_checks.js"
WORKBENCH_CHECKS = PROJECT_ROOT / "tests" / "online_chat_workbench_vm_checks.js"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"png-payload-0123456789abcdef"
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"jpeg-payload-0123456789abcdef"
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-payload-0123456789"
GIF_BYTES = b"GIF89a" + b"gif-payload-0123456789abcdef"
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"mp4-payload-0123456789abcdef"
MOV_BYTES = b"\x00\x00\x00\x14ftypqt  " + b"mov-payload-0123456789abcdef"
WEBM_BYTES = b"\x1a\x45\xdf\xa3" + b"webm-payload-0123456789abcdef"
HTML_BYTES = b"<html><script>alert(1)</script></html>"


class FakeR2Store:
    """In-memory R2 bucket behind httpx.MockTransport (offline tests)."""

    def __init__(self):
        self.objects: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []

    @staticmethod
    def key_for_url(url) -> str:
        parsed = urllib.parse.urlsplit(str(url))
        path = parsed.path.lstrip("/")
        parts = path.split("/", 1)
        return parts[1] if len(parts) == 2 else ""

    def put(self, presign: dict, data: bytes):
        key = self.key_for_url(presign["upload_url"])
        self.objects[key] = {
            "data": bytes(data),
            "content_type": presign.get("required_headers", {}).get(
                "Content-Type", "application/octet-stream"
            ),
        }
        return key

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = self.key_for_url(str(request.url))
        method = request.method.upper()
        if method == "PUT":
            data = await request.aread()
            self.objects[key] = {
                "data": bytes(data),
                "content_type": request.headers.get("content-type", ""),
            }
            return httpx.Response(200, headers={"content-length": "0"})
        if method == "HEAD":
            obj = self.objects.get(key)
            if obj is None:
                return httpx.Response(404)
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(obj["data"])),
                    "content-type": obj["content_type"],
                },
            )
        if method == "GET":
            obj = self.objects.get(key)
            if obj is None:
                return httpx.Response(404)
            data = obj["data"]
            range_header = request.headers.get("range")
            if range_header and range_header.startswith("bytes="):
                start_s, _, end_s = range_header[6:].partition("-")
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else len(data) - 1
                chunk = data[start : end + 1]
                return httpx.Response(
                    206,
                    content=chunk,
                    headers={
                        "content-range": f"bytes {start}-{start + len(chunk) - 1}/{len(data)}",
                        "content-type": obj["content_type"],
                    },
                )
            return httpx.Response(
                200,
                content=data,
                headers={"content-type": obj["content_type"]},
            )
        if method == "DELETE":
            existed = key in self.objects
            self.objects.pop(key, None)
            return httpx.Response(204 if existed else 404)
        return httpx.Response(405)


def attachment_env(db_path, **overrides):
    env = base_env(db_path)
    env.update(
        {
            "CHAT_ATTACHMENTS_ENABLED": "true",
            "CHAT_R2_ACCOUNT_ID": "acct123",
            "CHAT_R2_ENDPOINT": "http://r2.test",
            "CHAT_R2_BUCKET": "ikarao-chat-test",
            "CHAT_R2_ACCESS_KEY_ID": "test-access-key-id",
            "CHAT_R2_SECRET_ACCESS_KEY": "test-secret-access-key-value",
            "CHAT_R2_KEY_PREFIX": "online-chat",
            "CHAT_R2_UPLOAD_URL_TTL_SEC": "300",
            "CHAT_R2_DOWNLOAD_URL_TTL_SEC": "120",
            "CHAT_R2_MAX_IMAGE_BYTES": "10485760",
            "CHAT_R2_MAX_VIDEO_BYTES": "104857600",
            "CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE": "5",
            "CHAT_R2_PENDING_TTL_SEC": "900",
        }
    )
    env.update({str(k): str(v) for k, v in overrides.items()})
    return env


def _legacy_v1_ddl() -> str:
    v1 = DDL.replace(",\n  upload_expires_at   INTEGER", "")
    for statement in (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_storage_key\n"
        "  ON chat_attachments (storage_key) WHERE storage_key IS NOT NULL;\n",
        "CREATE INDEX IF NOT EXISTS idx_chat_attachments_message\n"
        "  ON chat_attachments (message_id) WHERE message_id IS NOT NULL;\n",
        "CREATE INDEX IF NOT EXISTS idx_chat_attachments_status_created\n"
        "  ON chat_attachments (status, created_at);\n",
    ):
        assert statement in v1
        v1 = v1.replace(statement, "")
    return v1


def _create_legacy_v1_database(path: Path, *, migration_version: int = 1) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_legacy_v1_ddl())
        conn.execute(
            "INSERT INTO schema_migrations(version,name,applied_at,checksum) VALUES (?,?,?,?)",
            (migration_version, "legacy_v1", 100, "legacy-v1-checksum"),
        )
        conn.execute(
            "INSERT INTO chat_runtime_state(id,mode,reason,db_epoch,purged_before_event_id,last_assigned_event_id,updated_at) "
            "VALUES (1,'online','','0123456789abcdef',0,0,100)"
        )
        conn.execute(
            "INSERT INTO chat_visitors(id,identity_level,created_at,last_seen_at) VALUES (?,?,?,?)",
            ("v_legacy", "anonymous", 100, 100),
        )
        conn.execute(
            "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,expires_at,created_at,last_seen_at) "
            "VALUES (?,?,?,?,?,?,?)",
            ("s_legacy", "v_legacy", token_hash("legacy-token"), "csrf", 9999999999, 100, 100),
        )
        conn.execute(
            "INSERT INTO chat_conversations(id,visitor_id,session_id,created_at,updated_at,public_updated_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c_legacy", "v_legacy", "s_legacy", 100, 100, 100),
        )
        conn.execute(
            "INSERT INTO chat_messages(id,conversation_id,seq,public_seq,sender_type,sender_id,client_msg_id,client_msg_hash,visibility,body,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "m_legacy",
                "c_legacy",
                1,
                1,
                "visitor",
                "v_legacy",
                "legacy-msg",
                "a" * 64,
                "public",
                "legacy message",
                100,
                100,
            ),
        )
        conn.execute(
            "INSERT INTO chat_events(event_type,conversation_id,message_id,visibility,actor_type,actor_id,payload_json,created_at) "
            "VALUES ('message.created',?,?,?,?,?,?,?)",
            ("c_legacy", "m_legacy", "public", "visitor", "v_legacy", "{}", 100),
        )
        conn.execute("PRAGMA user_version=1")
        conn.commit()
    finally:
        conn.close()


class MigrationV1ToV2Tests(unittest.TestCase):
    def test_v1_to_v2_smooth_migration_preserves_data_and_indexes(self):
        for legacy_version in (1, 4):
            with self.subTest(legacy_version=legacy_version):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "online_chat.db"
                    _create_legacy_v1_database(path, migration_version=legacy_version)
                    before = sqlite3.connect(str(path))
                    try:
                        self.assertEqual(
                            len(
                                before.execute(
                                    "SELECT name FROM sqlite_master WHERE type='index' "
                                    "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
                                ).fetchall()
                            ),
                            22,
                        )
                    finally:
                        before.close()
                    initialize_database(path, mode="online")
                    conn = connect_db(path, wal=False)
                    try:
                        self.assertEqual(
                            conn.execute("PRAGMA user_version").fetchone()[0],
                            MIGRATION_VERSION,
                        )
                        self.assertEqual(
                            conn.execute(
                                "SELECT body FROM chat_messages WHERE id='m_legacy'"
                            ).fetchone()[0],
                            "legacy message",
                        )
                        self.assertIsNotNone(
                            conn.execute(
                                "SELECT id FROM chat_visitors WHERE id='v_legacy'"
                            ).fetchone()
                        )
                        self.assertIsNotNone(
                            conn.execute(
                                "SELECT event_id FROM chat_events WHERE event_type='message.created'"
                            ).fetchone()
                        )
                        columns = {
                            row[1]
                            for row in conn.execute(
                                "PRAGMA table_info(chat_attachments)"
                            ).fetchall()
                        }
                        self.assertIn("upload_expires_at", columns)
                        indexes = {
                            row[0]
                            for row in conn.execute(
                                "SELECT name FROM sqlite_master WHERE type='index' "
                                "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
                            ).fetchall()
                        }
                        self.assertEqual(len(indexes), 25)
                        self.assertEqual(len(indexes), EXPECTED_INDEX_COUNT)
                        self.assertTrue(
                            {
                                "uq_chat_attachments_storage_key",
                                "idx_chat_attachments_message",
                                "idx_chat_attachments_status_created",
                            }.issubset(indexes)
                        )
                        migrations = conn.execute(
                            "SELECT version, checksum FROM schema_migrations ORDER BY version"
                        ).fetchall()
                        self.assertEqual([int(r[0]) for r in migrations][-1], 2)
                        self.assertEqual(migrations[-1][1], schema_checksum())
                        info = validate_database(conn)
                        self.assertEqual(info["index_count"], 25)
                    finally:
                        conn.close()
                    # Idempotent reopen.
                    initialize_database(path, mode="online")
                    conn = connect_db(path, wal=False)
                    try:
                        validate_database(conn)
                        self.assertEqual(
                            [int(r[0]) for r in conn.execute(
                                "SELECT version FROM schema_migrations ORDER BY version"
                            ).fetchall()],
                            [1, 2],
                        )
                    finally:
                        conn.close()

    def test_validate_rejects_user_version_above_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "online_chat.db"
            initialize_database(path, mode="online")
            raw = sqlite3.connect(str(path))
            try:
                raw.execute("PRAGMA user_version=3")
                raw.commit()
            finally:
                raw.close()
            with self.assertRaises(ChatDatabaseError):
                initialize_database(path, mode="online")
            with self.assertRaises(ChatDatabaseError):
                connect_db(path, wal=False)


class ConfigAndDisabledTests(unittest.TestCase):
    def test_r2_and_cloudflare_env_prefixes_remain_forbidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = base_env(Path(tmp) / "online_chat.db")
            for key in (
                "R2_ACCOUNT_ID",
                "R2_SECRET_ACCESS_KEY",
                "CLOUDFLARE_API_TOKEN",
                "CLOUDFLARE_ACCOUNT_ID",
            ):
                with self.subTest(key=key):
                    with self.assertRaises(EnvironmentIsolationError):
                        ChatConfig.from_env({**env, key: "synthetic-value"})
            allowed = {
                "CHAT_ATTACHMENTS_ENABLED",
                "CHAT_R2_ACCOUNT_ID",
                "CHAT_R2_ENDPOINT",
                "CHAT_R2_BUCKET",
                "CHAT_R2_ACCESS_KEY_ID",
                "CHAT_R2_SECRET_ACCESS_KEY",
                "CHAT_R2_KEY_PREFIX",
                "CHAT_R2_UPLOAD_URL_TTL_SEC",
                "CHAT_R2_DOWNLOAD_URL_TTL_SEC",
                "CHAT_R2_MAX_IMAGE_BYTES",
                "CHAT_R2_MAX_VIDEO_BYTES",
                "CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE",
                "CHAT_R2_PENDING_TTL_SEC",
            }
            self.assertTrue(allowed.issubset(CHAT_ENV_ALLOWED_KEYS))
            strict_env = attachment_env(Path(tmp) / "strict.db")
            strict_env["CHAT_STRICT_ENV_ALLOWLIST"] = "true"
            cfg = ChatConfig.from_env(strict_env)
            self.assertTrue(cfg.attachments_enabled)

    def test_enabled_requires_valid_r2_configuration_and_ranges(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = attachment_env(Path(tmp) / "online_chat.db")
            base["CHAT_R2_ACCOUNT_ID"] = ""
            base["CHAT_R2_ENDPOINT"] = ""
            with self.assertRaises(ChatConfigError):
                ChatConfig.from_env(base)
            for key in (
                "CHAT_R2_BUCKET",
                "CHAT_R2_ACCESS_KEY_ID",
                "CHAT_R2_SECRET_ACCESS_KEY",
            ):
                with self.subTest(missing=key):
                    env = attachment_env(Path(tmp) / "online_chat.db")
                    env[key] = ""
                    with self.assertRaises(ChatConfigError):
                        ChatConfig.from_env(env)
            bad_values = (
                ("CHAT_R2_BUCKET", "Bad_Bucket"),
                ("CHAT_R2_BUCKET", "ab"),
                ("CHAT_R2_UPLOAD_URL_TTL_SEC", "59"),
                ("CHAT_R2_UPLOAD_URL_TTL_SEC", "901"),
                ("CHAT_R2_DOWNLOAD_URL_TTL_SEC", "29"),
                ("CHAT_R2_DOWNLOAD_URL_TTL_SEC", "301"),
                ("CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE", "0"),
                ("CHAT_R2_MAX_ATTACHMENTS_PER_MESSAGE", "11"),
                ("CHAT_R2_ACCOUNT_ID", "bad account!"),
                ("CHAT_R2_ENDPOINT", "ftp://r2.test"),
            )
            for key, value in bad_values:
                with self.subTest(key=key, value=value):
                    env = attachment_env(Path(tmp) / "online_chat.db")
                    env[key] = value
                    with self.assertRaises(ChatConfigError):
                        ChatConfig.from_env(env)

    def test_disabled_attachments_endpoints_return_410_and_old_endpoint_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = base_env(Path(tmp) / "online_chat.db")
            with chat_client(env) as (_app, client, service):
                self.assertFalse(service.config.attachments_enabled)
                status = client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
                self.assertEqual(status.status_code, 200, status.text)
                self.assertIs(status.json()["attachments_enabled"], False)
                self.assertIn("allowed_mime_types", status.json())
                session = create_visitor(client)
                vh = visitor_headers(session["csrf_token"])
                conv = create_conversation(client, session["csrf_token"], request_id="disabled-1")
                cid = conv["conversation"]["id"]
                agent = agent_headers()
                requests = [
                    (
                        "post",
                        f"/api/chat/visitor/conversations/{cid}/attachments/presign",
                        vh,
                        {"filename": "a.png", "mime_type": "image/png", "size_bytes": 10},
                    ),
                    (
                        "post",
                        f"/api/chat/visitor/conversations/{cid}/attachments/att_missing/complete",
                        vh,
                        {},
                    ),
                    (
                        "get",
                        f"/api/chat/visitor/conversations/{cid}/attachments/att_missing/url",
                        vh,
                        None,
                    ),
                    ("post", "/api/chat/visitor/attachments", vh, {}),
                    (
                        "post",
                        f"/api/chat/agent/conversations/{cid}/attachments/presign",
                        agent,
                        {"filename": "a.png", "mime_type": "image/png", "size_bytes": 10},
                    ),
                    (
                        "post",
                        f"/api/chat/agent/conversations/{cid}/attachments/att_missing/complete",
                        agent,
                        {},
                    ),
                    (
                        "get",
                        f"/api/chat/agent/conversations/{cid}/attachments/att_missing/url",
                        agent,
                        None,
                    ),
                ]
                for method, path, headers, payload in requests:
                    with self.subTest(path=path):
                        if method == "post":
                            r = client.post(path, headers=headers, json=payload)
                        else:
                            r = client.get(path, headers=headers)
                        self.assertEqual(r.status_code, 410, r.text)
                        self.assertEqual(r.json()["code"], "ATTACHMENTS_DISABLED")
            env_enabled = attachment_env(Path(tmp) / "enabled.db")
            with chat_client(env_enabled) as (_app, client, _service):
                session = create_visitor(client)
                old = client.post(
                    "/api/chat/visitor/attachments",
                    headers=visitor_headers(session["csrf_token"]),
                    json={},
                )
                self.assertEqual(old.status_code, 400, old.text)
                self.assertEqual(old.json()["code"], "ATTACHMENT_ENDPOINT_REQUIRED")
                status = client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
                self.assertIs(status.json()["attachments_enabled"], True)
                self.assertEqual(
                    status.json()["allowed_mime_types"],
                    [
                        "image/jpeg",
                        "image/png",
                        "image/webp",
                        "image/gif",
                        "video/mp4",
                        "video/quicktime",
                        "video/webm",
                    ],
                )


class SigV4AndR2ClientTests(unittest.TestCase):
    def test_magic_bytes_filename_and_storage_key(self):
        cases = {
            "image/jpeg": JPEG_BYTES,
            "image/png": PNG_BYTES,
            "image/webp": WEBP_BYTES,
            "image/gif": GIF_BYTES,
            "video/mp4": MP4_BYTES,
            "video/quicktime": MOV_BYTES,
            "video/webm": WEBM_BYTES,
        }
        for mime, data in cases.items():
            self.assertTrue(verify_magic_bytes(mime, data), mime)
            self.assertTrue(verify_magic_bytes(mime, data[:32]), mime)
        self.assertFalse(verify_magic_bytes("image/jpeg", HTML_BYTES))
        self.assertFalse(verify_magic_bytes("image/png", JPEG_BYTES))
        self.assertFalse(verify_magic_bytes("video/mp4", WEBP_BYTES))
        for mime in (
            "image/svg+xml",
            "text/html",
            "application/javascript",
            "application/pdf",
            "application/octet-stream",
        ):
            self.assertFalse(verify_magic_bytes(mime, PNG_BYTES))
            with self.assertRaises(ValueError):
                canonical_extension(mime)
        self.assertEqual(canonical_extension("image/jpeg"), "jpg")
        self.assertEqual(canonical_extension("video/quicktime"), "mov")
        self.assertEqual(
            sanitize_filename("../../evil\x00\r\nname.png")[:20],
            "evilname.png"[:20],
        )
        long_name = sanitize_filename("a" * 300 + ".png")
        self.assertLessEqual(len(long_name), 180)
        self.assertTrue(long_name.endswith(".png"))
        key = build_storage_key("online-chat/", "c_1", "att_2", "image/jpeg")
        self.assertEqual(key, "online-chat/conv/c_1/att_2.jpg")
        self.assertNotIn("evil", key)

    def test_pure_stdlib_sigv4_presign_put_and_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ChatConfig.from_env(attachment_env(Path(tmp) / "online_chat.db"))
            client = R2AttachmentClient(cfg)
            put_url = client.presign_put(
                "online-chat/conv/c1/att1.png", "image/png", 1234, 300
            )
            parsed = urllib.parse.urlsplit(put_url)
            query = urllib.parse.parse_qs(parsed.query)
            self.assertEqual(
                query["X-Amz-SignedHeaders"][0],
                "content-length;content-type;host",
            )
            self.assertEqual(query["X-Amz-Expires"][0], "300")
            self.assertEqual(query["X-Amz-Algorithm"][0], "AWS4-HMAC-SHA256")
            self.assertIn("/auto/s3/aws4_request", query["X-Amz-Credential"][0])
            self.assertEqual(len(query["X-Amz-Signature"][0]), 64)
            self.assertEqual(parsed.scheme, "http")
            self.assertEqual(parsed.netloc, "r2.test")
            self.assertEqual(
                parsed.path, "/ikarao-chat-test/online-chat/conv/c1/att1.png"
            )
            self.assertNotIn("test-secret-access-key-value", put_url)

            inline_url = client.presign_get(
                "online-chat/conv/c1/att1.png",
                "我的 照片.png",
                "image/png",
                120,
                download=False,
            )
            inline_query = urllib.parse.parse_qs(
                urllib.parse.urlsplit(inline_url).query
            )
            self.assertEqual(inline_query["response-content-type"][0], "image/png")
            disposition = inline_query["response-content-disposition"][0]
            self.assertTrue(disposition.startswith("inline; filename="))
            self.assertIn("filename*=UTF-8''", disposition)
            self.assertIn("response-content-disposition", inline_url)
            self.assertNotIn("test-secret-access-key-value", inline_url)

            attachment_url = client.presign_get(
                "online-chat/conv/c1/att1.png",
                "photo.png",
                "image/png",
                120,
                download=True,
            )
            attachment_query = urllib.parse.parse_qs(
                urllib.parse.urlsplit(attachment_url).query
            )
            self.assertTrue(
                attachment_query["response-content-disposition"][0].startswith(
                    "attachment; filename="
                )
            )
            # SVG/HTML are never accepted even if someone asks to presign.
            with self.assertRaises(ValueError):
                client.presign_get(
                    "online-chat/conv/c1/att1.png",
                    "x.svg",
                    "image/svg+xml",
                    120,
                )
            signer = AwsSigV4Signer(
                "test-access-key-id",
                "test-secret-access-key-value",
                endpoint="http://r2.test",
                bucket="ikarao-chat-test",
                clock=lambda: 1700000000,
            )
            self.assertIn("X-Amz-Date=20231114T221320Z", signer.presign_put(
                "online-chat/conv/c1/att1.png", "image/png", 10, 60
            ))

    def test_head_range_delete_use_sigv4_auth_and_10s_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ChatConfig.from_env(attachment_env(Path(tmp) / "online_chat.db"))
            fake = FakeR2Store()
            client = R2AttachmentClient(cfg, transport=httpx.MockTransport(fake.handle))
            self.assertEqual(client.timeout, 10.0)
            key = "online-chat/conv/c1/att1.png"
            fake.objects[key] = {"data": PNG_BYTES, "content_type": "image/png"}
            head = asyncio.run(client.head_object(key))
            self.assertTrue(head["exists"])
            self.assertEqual(head["content_length"], len(PNG_BYTES))
            auth = fake.requests[-1].headers.get("authorization", "")
            self.assertTrue(auth.startswith("AWS4-HMAC-SHA256 Credential=test-access-key-id/"))
            self.assertIn("SignedHeaders=", auth)
            self.assertNotIn("test-secret-access-key-value", auth)
            head_bytes = asyncio.run(client.read_head_bytes(key, 32))
            self.assertEqual(head_bytes, PNG_BYTES[:32])
            self.assertEqual(fake.requests[-1].headers.get("range"), "bytes=0-31")
            self.assertIn(
                "range",
                fake.requests[-1].headers.get("authorization", "").lower(),
            )
            deleted = asyncio.run(client.delete_object(key))
            self.assertTrue(deleted)
            self.assertNotIn(key, fake.objects)
            missing = asyncio.run(client.head_object(key))
            self.assertFalse(missing["exists"])
            self.assertEqual(missing["status_code"], 404)

    def test_endpoint_path_prefix_not_duplicated_in_object_url_or_sigv4(self):
        client = R2AttachmentClient(
            endpoint="https://r2-proxy.example.com/s3",
            bucket="ikarao-chat-test",
            access_key_id="test-access-key-id",
            secret_access_key="test-secret-access-key-value",
        )
        storage_key = "online-chat/conv/c1/att1.png"
        expected_path = "/s3/ikarao-chat-test/online-chat/conv/c1/att1.png"
        object_url = client._object_url(storage_key)
        parsed = urllib.parse.urlsplit(object_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "r2-proxy.example.com")
        self.assertEqual(parsed.path, expected_path)
        self.assertEqual(parsed.path.count("/s3/"), 1)
        self.assertEqual(parsed.path, client.signer.object_url_path(storage_key))

        presigned = client.presign_put(
            storage_key, "image/png", len(PNG_BYTES), 300
        )
        presigned_parsed = urllib.parse.urlsplit(presigned)
        self.assertEqual(presigned_parsed.path, expected_path)
        self.assertEqual(presigned_parsed.path.count("/s3/"), 1)
        self.assertEqual(
            presigned_parsed.path, client.signer.object_url_path(storage_key)
        )


class AttachmentApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "online_chat.db"
        self.fake_r2 = FakeR2Store()
        self.cm = chat_client(attachment_env(self.db_path))
        self.app, self.client, self.service = self.cm.__enter__()
        self.addCleanup(lambda: self.cm.__exit__(None, None, None))
        self.service.r2 = R2AttachmentClient(
            self.service.config,
            transport=httpx.MockTransport(self.fake_r2.handle),
        )
        self.visitor = create_visitor(self.client)
        self.csrf = self.visitor["csrf_token"]
        self.vh = visitor_headers(self.csrf)
        self.conv = create_conversation(
            self.client, self.csrf, request_id="attach-req-1"
        )
        self.cid = self.conv["conversation"]["id"]
        self.db_epoch = self.conv["db_epoch"]
        self.agent_id = "a" * 32
        self.agent_session = "1" * 64
        self.agent = agent_headers(
            user_id=self.agent_id,
            session_id=self.agent_session,
            username="alice",
        )

    # -- helpers ---------------------------------------------------------
    def presign_visitor(
        self,
        *,
        filename="photo.png",
        mime_type="image/png",
        data=PNG_BYTES,
        size_bytes=None,
        csrf=None,
        conversation_id=None,
        extra=None,
        expect=200,
    ):
        payload = {
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": len(data) if size_bytes is None else size_bytes,
        }
        if extra:
            payload.update(extra)
        response = self.client.post(
            f"/api/chat/visitor/conversations/{conversation_id or self.cid}/attachments/presign",
            headers=visitor_headers(csrf or self.csrf),
            json=payload,
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def complete_visitor(
        self,
        attachment_id,
        *,
        csrf=None,
        conversation_id=None,
        expect=200,
    ):
        response = self.client.post(
            f"/api/chat/visitor/conversations/{conversation_id or self.cid}/attachments/{attachment_id}/complete",
            headers=visitor_headers(csrf or self.csrf),
            json={},
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def upload_visitor(
        self,
        *,
        filename="photo.png",
        mime_type="image/png",
        data=PNG_BYTES,
        size_bytes=None,
        csrf=None,
        conversation_id=None,
    ):
        presign = self.presign_visitor(
            filename=filename,
            mime_type=mime_type,
            data=data,
            size_bytes=size_bytes,
            csrf=csrf,
            conversation_id=conversation_id,
        )
        key = self.fake_r2.put(presign, data)
        completed = self.complete_visitor(
            presign["attachment_id"], csrf=csrf, conversation_id=conversation_id
        )
        return presign, completed, key

    def presign_agent(
        self,
        *,
        filename="agent.png",
        mime_type="image/png",
        data=PNG_BYTES,
        size_bytes=None,
        visibility="public",
        conversation_id=None,
        headers=None,
        extra=None,
        expect=200,
    ):
        payload = {
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": len(data) if size_bytes is None else size_bytes,
            "visibility": visibility,
        }
        if extra:
            payload.update(extra)
        response = self.client.post(
            f"/api/chat/agent/conversations/{conversation_id or self.cid}/attachments/presign",
            headers=headers or self.agent,
            json=payload,
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def complete_agent(
        self,
        attachment_id,
        *,
        conversation_id=None,
        headers=None,
        expect=200,
    ):
        response = self.client.post(
            f"/api/chat/agent/conversations/{conversation_id or self.cid}/attachments/{attachment_id}/complete",
            headers=headers or self.agent,
            json={},
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def upload_agent(
        self,
        *,
        filename="agent.png",
        mime_type="image/png",
        data=PNG_BYTES,
        visibility="public",
        conversation_id=None,
        headers=None,
    ):
        presign = self.presign_agent(
            filename=filename,
            mime_type=mime_type,
            data=data,
            visibility=visibility,
            conversation_id=conversation_id,
            headers=headers,
        )
        key = self.fake_r2.put(presign, data)
        completed = self.complete_agent(
            presign["attachment_id"], conversation_id=conversation_id, headers=headers
        )
        return presign, completed, key

    def visitor_get_url(self, attachment_id, *, download=0, csrf=None, conversation_id=None, expect=200):
        response = self.client.get(
            f"/api/chat/visitor/conversations/{conversation_id or self.cid}/attachments/{attachment_id}/url",
            params={"download": download},
            headers=visitor_headers(csrf or self.csrf),
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def agent_get_url(self, attachment_id, *, download=0, conversation_id=None, headers=None, expect=200):
        response = self.client.get(
            f"/api/chat/agent/conversations/{conversation_id or self.cid}/attachments/{attachment_id}/url",
            params={"download": download},
            headers=headers or self.agent,
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def send_visitor(self, client_msg_id, body, attachment_ids=None, expect=200):
        payload = {"client_msg_id": client_msg_id, "body": body}
        if attachment_ids is not None:
            payload["attachment_ids"] = attachment_ids
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/messages",
            headers=self.vh,
            json=payload,
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def send_agent(
        self,
        client_msg_id,
        body,
        visibility="public",
        attachment_ids=None,
        expected_version=0,
        headers=None,
        conversation_id=None,
        expect=200,
    ):
        payload = {
            "client_msg_id": client_msg_id,
            "body": body,
            "visibility": visibility,
            "expected_version": expected_version,
        }
        if attachment_ids is not None:
            payload["attachment_ids"] = attachment_ids
        response = self.client.post(
            f"/api/chat/agent/conversations/{conversation_id or self.cid}/messages",
            headers=headers or self.agent,
            json=payload,
        )
        self.assertEqual(response.status_code, expect, response.text)
        return response.json()

    def visitor_snapshot(self):
        response = self.client.get(
            f"/api/chat/visitor/conversations/{self.cid}",
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def agent_detail(self):
        response = self.client.get(
            f"/api/chat/agent/conversations/{self.cid}",
            headers=self.agent,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _db(self):
        return connect_db(self.db_path, wal=False)


class VisitorAndAgentAttachmentFlowTests(AttachmentApiTestCase):
    def test_visitor_four_step_flow_and_sanitized_snapshots_sse(self):
        presign = self.presign_visitor(filename="../../My Photo.png", data=PNG_BYTES)
        self.assertEqual(presign["storage_backend"], "r2")
        self.assertEqual(presign["upload_method"], "PUT")
        self.assertEqual(
            presign["required_headers"],
            {"Content-Type": "image/png", "Content-Length": str(len(PNG_BYTES))},
        )
        self.assertNotIn("storage_key", presign)
        self.assertNotIn("storage_key", json.dumps(presign))
        self.assertNotIn("test-secret-access-key-value", json.dumps(presign))
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(presign["upload_url"]).query
        )
        self.assertEqual(
            query["X-Amz-SignedHeaders"][0], "content-length;content-type;host"
        )
        key = self.fake_r2.put(presign, PNG_BYTES)
        completed = self.complete_visitor(presign["attachment_id"])
        self.assertEqual(completed["status"], "ready")
        self.assertEqual(completed["filename"], "My Photo.png")
        self.assertEqual(completed["visibility"], "public")
        self.assertNotIn("storage_key", completed)
        self.assertNotIn("test-secret-access-key-value", json.dumps(completed))
        self.assertIn(key, self.fake_r2.objects)

        sent = self.send_visitor("msg-att-1", "", [presign["attachment_id"]])
        self.assertEqual(sent["message"]["body"], "[Attachment] My Photo.png")
        self.assertEqual(len(sent["message"]["attachments"]), 1)
        self.assertEqual(
            sent["message"]["attachments"][0],
            {
                "id": presign["attachment_id"],
                "filename": "My Photo.png",
                "mime_type": "image/png",
                "size_bytes": len(PNG_BYTES),
                "status": "ready",
                "visibility": "public",
                "created_at": sent["message"]["attachments"][0]["created_at"],
            },
        )
        self.assertNotIn("storage_key", json.dumps(sent))
        now_ms = int(time.time() * 1000)
        self.assertLess(abs(int(completed["created_at"]) - now_ms), 60000)
        self.assertLess(
            abs(int(sent["message"]["attachments"][0]["created_at"]) - now_ms),
            60000,
        )
        snap = self.visitor_snapshot()
        self.assertEqual(len(snap["messages"]), 1)
        self.assertEqual(len(snap["messages"][0]["attachments"]), 1)
        self.assertNotIn("storage_key", json.dumps(snap))

        # Visitor SSE pipeline record + frame carry sanitized attachments.
        raw_cookie = self.client.cookies.get(dev_cookie_name())
        conn = self._db()
        try:
            page = store.fetch_visitor_stream_page(
                conn,
                token_hash_value=token_hash(raw_cookie),
                conversation_id=self.cid,
                client_db_epoch=self.db_epoch,
                cursor=0,
                limit=50,
            )
            self.assertFalse(page["auth_invalid"])
            self.assertEqual(len(page["records"]), 1)
            record = page["records"][0]
            self.assertEqual(len(record["attachments"]), 1)
            self.assertNotIn("storage_key", json.dumps(record))
            sub = Sub(
                None,
                kind="visitor",
                cursor=0,
                auth_deadline=time.monotonic() + 100,
                conversation_id=self.cid,
                db_epoch=self.db_epoch,
                last_sent_state_ver=1,
            )
            frame = self.service.build_stream_frame(sub, record).decode()
            self.assertIn("message.created", frame)
            self.assertIn(presign["attachment_id"], frame)
            self.assertNotIn("storage_key", frame)
        finally:
            conn.close()

        # Visitor URL: inline + attachment disposition, no storage_key.
        inline = self.visitor_get_url(presign["attachment_id"], download=0)
        self.assertEqual(inline["attachment_id"], presign["attachment_id"])
        self.assertEqual(inline["mime_type"], "image/png")
        self.assertEqual(inline["filename"], "My Photo.png")
        self.assertNotIn("storage_key", json.dumps(inline))
        disposition = urllib.parse.parse_qs(
            urllib.parse.urlsplit(inline["url"]).query
        )["response-content-disposition"][0]
        self.assertTrue(disposition.startswith("inline; filename="))
        download_url = self.visitor_get_url(presign["attachment_id"], download=1)
        download_disposition = urllib.parse.parse_qs(
            urllib.parse.urlsplit(download_url["url"]).query
        )["response-content-disposition"][0]
        self.assertTrue(download_disposition.startswith("attachment; filename="))

        # Agent can view visitor public attachment and agent detail has it.
        detail = self.agent_detail()
        self.assertEqual(len(detail["messages"][0]["attachments"]), 1)
        self.assertNotIn("storage_key", json.dumps(detail))
        agent_public_url = self.agent_get_url(presign["attachment_id"])
        self.assertEqual(agent_public_url["attachment_id"], presign["attachment_id"])

    def test_visitor_attachment_url_allows_same_origin_get_without_origin_header(self):
        presign, _ready, _key = self.upload_visitor(filename="origin-check.png")
        path = (
            f"/api/chat/visitor/conversations/{self.cid}/attachments/"
            f"{presign['attachment_id']}/url"
        )
        same_origin_get = self.client.get(
            path,
            params={"download": 0},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(same_origin_get.status_code, 200, same_origin_get.text)
        self.assertEqual(
            same_origin_get.json()["attachment_id"], presign["attachment_id"]
        )
        missing_csrf = self.client.get(path, params={"download": 0})
        self.assertEqual(missing_csrf.status_code, 403)
        self.assertEqual(missing_csrf.json()["code"], "CSRF_INVALID")
        for origin in ("https://evil.example", "null"):
            with self.subTest(origin=origin):
                rejected = self.client.get(
                    path,
                    params={"download": 0},
                    headers={
                        "Origin": origin,
                        "X-CSRF-Token": self.csrf,
                    },
                )
                self.assertEqual(rejected.status_code, 403)
                self.assertEqual(rejected.json()["code"], "ORIGIN_FORBIDDEN")

    def test_complete_rechecks_open_conversation_after_r2_head(self):
        presign = self.presign_visitor(filename="close-race.png")
        self.fake_r2.put(presign, PNG_BYTES)
        original_head = self.service.r2.head_object

        async def close_during_head(storage_key):
            result = await original_head(storage_key)
            conn = connect_db(self.db_path, wal=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE chat_conversations SET status='closed' WHERE id=?",
                    (self.cid,),
                )
                conn.commit()
            finally:
                conn.close()
            return result

        with patch.object(self.service.r2, "head_object", new=close_during_head):
            response = self.client.post(
                f"/api/chat/visitor/conversations/{self.cid}/attachments/"
                f"{presign['attachment_id']}/complete",
                headers=visitor_headers(self.csrf),
                json={},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "CONVERSATION_CLOSED")

    def test_complete_rechecks_live_upload_expiry_after_r2_head(self):
        presign = self.presign_visitor(filename="expiry-race.png")
        self.fake_r2.put(presign, PNG_BYTES)
        original_head = self.service.r2.head_object

        async def expire_during_head(storage_key):
            result = await original_head(storage_key)
            conn = connect_db(self.db_path, wal=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE chat_attachments SET upload_expires_at=? WHERE id=?",
                    (
                        int(time.time() * 1000) - 1000,
                        presign["attachment_id"],
                    ),
                )
                conn.commit()
            finally:
                conn.close()
            return result

        with patch.object(self.service.r2, "head_object", new=expire_during_head):
            response = self.client.post(
                f"/api/chat/visitor/conversations/{self.cid}/attachments/"
                f"{presign['attachment_id']}/complete",
                headers=visitor_headers(self.csrf),
                json={},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["code"], "ATTACHMENT_EXPIRED")

    def test_agent_public_and_internal_flows_and_visitor_isolation(self):
        # Agent public attachment + agent message.
        agent_presign, agent_ready, agent_key = self.upload_agent(
            filename="reply.png", visibility="public"
        )
        public_sent = self.send_agent(
            "agent-public-1", "", attachment_ids=[agent_presign["attachment_id"]]
        )
        self.assertEqual(public_sent["message"]["body"], "[Attachment] reply.png")
        self.assertEqual(public_sent["message"]["attachments"][0]["visibility"], "public")
        snap = self.visitor_snapshot()
        self.assertEqual(len(snap["messages"]), 1)
        self.assertEqual(len(snap["messages"][0]["attachments"]), 1)
        visitor_url = self.visitor_get_url(agent_presign["attachment_id"])
        self.assertEqual(visitor_url["attachment_id"], agent_presign["attachment_id"])

        # Agent internal attachment + internal note using current version.
        detail = self.agent_detail()
        version = detail["conversation"]["version"]
        internal_presign, internal_ready, internal_key = self.upload_agent(
            filename="secret.png", visibility="internal"
        )
        internal_sent = self.send_agent(
            "agent-internal-1",
            "",
            visibility="internal",
            attachment_ids=[internal_presign["attachment_id"]],
            expected_version=version,
        )
        self.assertEqual(internal_sent["message"]["visibility"], "internal")
        self.assertEqual(
            internal_sent["message"]["attachments"][0]["visibility"], "internal"
        )
        # Visitor never sees internal message or internal attachment metadata/URL.
        visitor_snap = self.visitor_snapshot()
        self.assertEqual(len(visitor_snap["messages"]), 1)
        self.assertNotIn("secret.png", json.dumps(visitor_snap))
        internal_url = self.visitor_get_url(
            internal_presign["attachment_id"], expect=404
        )
        self.assertEqual(internal_url["code"], "ATTACHMENT_NOT_FOUND")
        # Agent can view both public and internal ready attachments.
        self.agent_get_url(internal_presign["attachment_id"], download=0)
        self.agent_get_url(internal_presign["attachment_id"], download=1)
        agent_detail = self.agent_detail()
        internal_messages = [
            m for m in agent_detail["messages"] if m["visibility"] == "internal"
        ]
        self.assertEqual(len(internal_messages), 1)
        self.assertEqual(
            internal_messages[0]["attachments"][0]["id"],
            internal_presign["attachment_id"],
        )
        self.assertNotIn("storage_key", json.dumps(agent_detail))

        # Frontend status carries attachment capability/limits.
        status = self.client.get("/api/chat/visitor/status", headers={"Origin": ORIGIN})
        body = status.json()
        self.assertIs(body["attachments_enabled"], True)
        self.assertEqual(body["max_image_bytes"], 10485760)
        self.assertEqual(body["max_video_bytes"], 104857600)
        self.assertEqual(body["max_attachments_per_message"], 5)
        agent_status = self.client.get("/api/chat/agent/status", headers=self.agent)
        self.assertEqual(agent_status.status_code, 200, agent_status.text)
        self.assertIs(agent_status.json()["attachments_enabled"], True)
        self.assertEqual(
            agent_status.json()["allowed_mime_types"],
            list(body["allowed_mime_types"]),
        )

    def test_internal_attachment_cannot_bind_public_message_and_visitor_bind_forbidden(self):
        # Internal attachment cannot bind to an agent public message.
        presign, _ready, _key = self.upload_agent(filename="internal.png", visibility="internal")
        conflict = self.send_agent(
            "internal-to-public",
            "public with internal attach",
            visibility="public",
            attachment_ids=[presign["attachment_id"]],
            expect=409,
        )
        self.assertEqual(conflict["code"], "ATTACHMENT_VISIBILITY_MISMATCH")
        # Visitor also cannot bind an agent attachment (internal or public).
        visitor_conflict = self.send_visitor(
            "visitor-steal",
            "steal",
            [presign["attachment_id"]],
            expect=404,
        )
        self.assertEqual(visitor_conflict["code"], "ATTACHMENT_NOT_FOUND")
        # Binding still not consumed; internal note can bind once.
        sent = self.send_agent(
            "internal-ok",
            "internal note",
            visibility="internal",
            attachment_ids=[presign["attachment_id"]],
            expected_version=0,
        )
        self.assertEqual(sent["message"]["attachments"][0]["id"], presign["attachment_id"])

    def test_cross_visitor_cross_conversation_and_rebind_isolation(self):
        # Visitor A uploads + sends.
        presign, _ready, key = self.upload_visitor(filename="a.png")
        self.send_visitor("a-msg", "a", [presign["attachment_id"]])

        # Another visitor cannot get A's attachment URL or bind it.
        raw_a_cookie = self.client.cookies.get(dev_cookie_name())
        self.client.cookies.clear()
        visitor_b = create_visitor(self.client)
        csrf_b = visitor_b["csrf_token"]
        response = self.client.get(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/{presign['attachment_id']}/url",
            headers=visitor_headers(csrf_b),
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "ATTACHMENT_NOT_FOUND")
        self.assertIsNotNone(raw_a_cookie)
        # Restore A cookie for agent tests not needed; agent uses headers.
        # Cross-conversation binding by agent is rejected.
        self.client.cookies.clear()
        visitor_c = create_visitor(self.client)
        conv_c = create_conversation(
            self.client, visitor_c["csrf_token"], request_id="conv-c"
        )
        cid_c = conv_c["conversation"]["id"]
        agent_presign, _agent_ready, _agent_key = self.upload_agent(
            filename="cross.png", visibility="public"
        )
        cross = self.client.post(
            f"/api/chat/agent/conversations/{cid_c}/messages",
            headers=self.agent,
            json={
                "client_msg_id": "cross-conv",
                "body": "cross",
                "visibility": "public",
                "expected_version": 0,
                "attachment_ids": [agent_presign["attachment_id"]],
            },
        )
        self.assertEqual(cross.status_code, 404, cross.text)
        self.assertEqual(cross.json()["code"], "ATTACHMENT_NOT_FOUND")

        # Same attachment cannot bind twice in the same conversation.
        version = self.agent_detail()["conversation"]["version"]
        self.send_agent(
            "bind-once",
            "one",
            attachment_ids=[agent_presign["attachment_id"]],
            expected_version=version,
        )
        version = self.agent_detail()["conversation"]["version"]
        rebind = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=self.agent,
            json={
                "client_msg_id": "bind-twice",
                "body": "two",
                "visibility": "public",
                "expected_version": version,
                "attachment_ids": [agent_presign["attachment_id"]],
            },
        )
        self.assertEqual(rebind.status_code, 409, rebind.text)
        self.assertEqual(rebind.json()["code"], "ATTACHMENT_ALREADY_BOUND")

    def test_idempotency_and_attachment_conflicts(self):
        presign1, _ready1, _key1 = self.upload_visitor(filename="one.png")
        presign2, _ready2, _key2 = self.upload_visitor(filename="two.png")
        first = self.send_visitor("idem-1", "with attach", [presign1["attachment_id"]])
        dup = self.send_visitor("idem-1", "with attach", [presign1["attachment_id"]])
        self.assertIs(dup["duplicate"], True)
        self.assertEqual(dup["message"]["id"], first["message"]["id"])
        self.assertEqual(len(dup["message"]["attachments"]), 1)
        conflict_ids = self.send_visitor(
            "idem-1", "with attach", [presign2["attachment_id"]], expect=409
        )
        self.assertEqual(conflict_ids["code"], "CLIENT_MSG_ID_CONFLICT")
        conflict_body = self.send_visitor(
            "idem-1", "different body", [presign1["attachment_id"]], expect=409
        )
        self.assertEqual(conflict_body["code"], "CLIENT_MSG_ID_CONFLICT")
        # Agent idempotency with attachments.
        agent_presign, _ready, _key = self.upload_agent(filename="agent-idem.png")
        version = self.agent_detail()["conversation"]["version"]
        agent_first = self.send_agent(
            "agent-idem-1",
            "",
            attachment_ids=[agent_presign["attachment_id"]],
            expected_version=version,
        )
        agent_dup = self.send_agent(
            "agent-idem-1",
            "",
            attachment_ids=[agent_presign["attachment_id"]],
            expected_version=version,
        )
        self.assertIs(agent_dup["duplicate"], True)
        self.assertEqual(agent_dup["message"]["id"], agent_first["message"]["id"])
        # Duplicate IDs / too many IDs are rejected before writes.
        duplicate_ids = self.send_visitor(
            "dup-ids",
            "x",
            [presign1["attachment_id"], presign1["attachment_id"]],
            expect=422,
        )
        self.assertEqual(duplicate_ids["code"], "ATTACHMENT_IDS_DUPLICATE")
        too_many = self.send_visitor(
            "too-many",
            "x",
            [f"att_fake_{i}" for i in range(6)],
            expect=422,
        )
        self.assertEqual(too_many["code"], "TOO_MANY_ATTACHMENTS")


class AttachmentSecurityBoundaryTests(AttachmentApiTestCase):
    def test_rejects_non_whitelisted_mime_and_oversize(self):
        for mime, filename in (
            ("image/svg+xml", "x.svg"),
            ("text/html", "x.html"),
            ("application/javascript", "x.js"),
            ("application/pdf", "x.pdf"),
            ("application/octet-stream", "x.bin"),
        ):
            with self.subTest(mime=mime):
                response = self.client.post(
                    f"/api/chat/visitor/conversations/{self.cid}/attachments/presign",
                    headers=self.vh,
                    json={
                        "filename": filename,
                        "mime_type": mime,
                        "size_bytes": 100,
                    },
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    response.json()["code"], "ATTACHMENT_TYPE_NOT_ALLOWED"
                )
        self.service.limiter.reset()
        over_image = self.presign_visitor(
            size_bytes=10485761, expect=422
        )
        self.assertEqual(over_image["code"], "ATTACHMENT_TOO_LARGE")
        over_video = self.presign_visitor(
            filename="v.mp4",
            mime_type="video/mp4",
            data=MP4_BYTES,
            size_bytes=104857601,
            expect=422,
        )
        self.assertEqual(over_video["code"], "ATTACHMENT_TOO_LARGE")
        invalid_size = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/presign",
            headers=self.vh,
            json={"filename": "a.png", "mime_type": "image/png", "size_bytes": 0},
        )
        self.assertEqual(invalid_size.status_code, 422)
        extra_field = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/presign",
            headers=self.vh,
            json={
                "filename": "a.png",
                "mime_type": "image/png",
                "size_bytes": 10,
                "visibility": "internal",
            },
        )
        self.assertEqual(extra_field.status_code, 422)
        bad_sha = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/presign",
            headers=self.vh,
            json={
                "filename": "a.png",
                "mime_type": "image/png",
                "size_bytes": 10,
                "sha256": "not-a-sha",
            },
        )
        self.assertEqual(bad_sha.status_code, 422)

    def test_fake_jpeg_html_content_is_rejected_deleted_and_marked_rejected(self):
        presign = self.presign_visitor(
            filename="photo.jpg", mime_type="image/jpeg", data=HTML_BYTES
        )
        key = self.fake_r2.put(presign, HTML_BYTES)
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/{presign['attachment_id']}/complete",
            headers=self.vh,
            json={},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["code"], "ATTACHMENT_CONTENT_MISMATCH")
        self.assertNotIn(key, self.fake_r2.objects)
        self.assertTrue(
            any(
                req.method == "DELETE" and FakeR2Store.key_for_url(req.url) == key
                for req in self.fake_r2.requests
            )
        )
        conn = self._db()
        try:
            row = conn.execute(
                "SELECT status, upload_expires_at FROM chat_attachments WHERE id=?",
                (presign["attachment_id"],),
            ).fetchone()
            self.assertEqual(row["status"], "rejected")
            audit = conn.execute(
                "SELECT action FROM chat_audit_logs WHERE target_id=? AND action='attachment_rejected'",
                (presign["attachment_id"],),
            ).fetchone()
            self.assertIsNotNone(audit)
        finally:
            conn.close()
        # Rejected attachment cannot be bound to a message.
        bind = self.send_visitor(
            "bind-rejected", "x", [presign["attachment_id"]], expect=409
        )
        self.assertEqual(bind["code"], "ATTACHMENT_NOT_READY")

    def test_magic_mismatch_size_mismatch_and_missing_object(self):
        # Declared PNG but JPEG bytes.
        wrong_magic = self.presign_visitor(filename="photo.png", data=HTML_BYTES)
        wrong_key = self.fake_r2.put(wrong_magic, HTML_BYTES)
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/{wrong_magic['attachment_id']}/complete",
            headers=self.vh,
            json={},
        )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(wrong_key, self.fake_r2.objects)

        # Actual size differs from declared size.
        size_mismatch = self.presign_visitor(
            filename="size.png", data=PNG_BYTES, size_bytes=len(PNG_BYTES) + 5
        )
        key = self.fake_r2.put(size_mismatch, PNG_BYTES)
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/{size_mismatch['attachment_id']}/complete",
            headers=self.vh,
            json={},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["code"], "ATTACHMENT_SIZE_MISMATCH")
        self.assertNotIn(key, self.fake_r2.objects)

        # Object missing from R2.
        missing = self.presign_visitor(filename="missing.png", data=PNG_BYTES)
        response = self.client.post(
            f"/api/chat/visitor/conversations/{self.cid}/attachments/{missing['attachment_id']}/complete",
            headers=self.vh,
            json={},
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["code"], "ATTACHMENT_UPLOAD_MISSING")
        conn = self._db()
        try:
            statuses = {
                row["id"]: row["status"]
                for row in conn.execute(
                    "SELECT id, status FROM chat_attachments WHERE id IN (?,?,?)",
                    (
                        wrong_magic["attachment_id"],
                        size_mismatch["attachment_id"],
                        missing["attachment_id"],
                    ),
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(statuses[wrong_magic["attachment_id"]], "rejected")
        self.assertEqual(statuses[size_mismatch["attachment_id"]], "rejected")
        self.assertEqual(statuses[missing["attachment_id"]], "rejected")

    def test_other_agent_cannot_complete_or_bind_agent_attachment(self):
        presign = self.presign_agent(filename="mine.png")
        self.fake_r2.put(presign, PNG_BYTES)
        other = agent_headers(
            user_id="b" * 32,
            session_id="2" * 64,
            username="bob",
        )
        denied = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/attachments/{presign['attachment_id']}/complete",
            headers=other,
            json={},
        )
        self.assertEqual(denied.status_code, 404, denied.text)
        self.assertEqual(denied.json()["code"], "ATTACHMENT_NOT_FOUND")
        # Uploader completes, but another agent still cannot bind it.
        self.complete_agent(presign["attachment_id"])
        denied_bind = self.client.post(
            f"/api/chat/agent/conversations/{self.cid}/messages",
            headers=other,
            json={
                "client_msg_id": "other-bind",
                "body": "bind",
                "visibility": "public",
                "expected_version": 0,
                "attachment_ids": [presign["attachment_id"]],
            },
        )
        self.assertEqual(denied_bind.status_code, 404, denied_bind.text)
        self.assertEqual(denied_bind.json()["code"], "ATTACHMENT_NOT_FOUND")


class PendingAttachmentPurgeTests(unittest.TestCase):
    def test_store_sync_purge_and_service_maintenance_delete_r2_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "online_chat.db"
            fake = FakeR2Store()
            env = attachment_env(
                db_path, CHAT_MAINTENANCE_INTERVAL_SEC="0.05"
            )
            with chat_client(env) as (_app, client, service):
                service.r2 = R2AttachmentClient(
                    service.config,
                    transport=httpx.MockTransport(fake.handle),
                )
                session = create_visitor(client)
                vh = visitor_headers(session["csrf_token"])
                conv = create_conversation(client, session["csrf_token"], request_id="purge-1")
                cid = conv["conversation"]["id"]
                presign = client.post(
                    f"/api/chat/visitor/conversations/{cid}/attachments/presign",
                    headers=vh,
                    json={
                        "filename": "pending.png",
                        "mime_type": "image/png",
                        "size_bytes": len(PNG_BYTES),
                    },
                )
                self.assertEqual(presign.status_code, 200, presign.text)
                presign_body = presign.json()
                key = fake.put(presign_body, PNG_BYTES)
                # Force the pending record into the past (ms timestamp).
                conn = connect_db(db_path, wal=False)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE chat_attachments SET upload_expires_at=? WHERE id=?",
                        (int(time.time() * 1000) - 5000, presign_body["attachment_id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
                deadline = time.time() + 3.0
                row = None
                while time.time() < deadline:
                    conn = connect_db(db_path, wal=False)
                    try:
                        row = conn.execute(
                            "SELECT status, deleted_at FROM chat_attachments WHERE id=?",
                            (presign_body["attachment_id"],),
                        ).fetchone()
                    finally:
                        conn.close()
                    if row is not None and row["status"] == "deleted":
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(row)
                self.assertEqual(row["status"], "deleted")
                self.assertIsNotNone(row["deleted_at"])
                self.assertNotIn(key, fake.objects)
                self.assertTrue(
                    any(
                        req.method == "DELETE"
                        and FakeR2Store.key_for_url(req.url) == key
                        for req in fake.requests
                    )
                )

    def test_store_purge_nonexpired_pending_is_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "online_chat.db"
            fake = FakeR2Store()
            env = attachment_env(db_path)
            with chat_client(env) as (_app, client, service):
                service.r2 = R2AttachmentClient(
                    service.config,
                    transport=httpx.MockTransport(fake.handle),
                )
                session = create_visitor(client)
                vh = visitor_headers(session["csrf_token"])
                conv = create_conversation(client, session["csrf_token"], request_id="purge-2")
                cid = conv["conversation"]["id"]
                presign = client.post(
                    f"/api/chat/visitor/conversations/{cid}/attachments/presign",
                    headers=vh,
                    json={
                        "filename": "keep.png",
                        "mime_type": "image/png",
                        "size_bytes": len(PNG_BYTES),
                    },
                ).json()
                conn = connect_db(db_path, wal=False)
                try:
                    result = store.purge_expired_pending_attachments(
                        conn, now=time.time(), delete_object=lambda _key: None
                    )
                    self.assertEqual(result["deleted"], 0)
                    row = conn.execute(
                        "SELECT status FROM chat_attachments WHERE id=?",
                        (presign["attachment_id"],),
                    ).fetchone()
                    self.assertEqual(row["status"], "pending")
                finally:
                    conn.close()


class FrontendAttachmentVmTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil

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

    def test_widget_attachment_progress_send_preview_and_idempotent_retry(self):
        self._run(WIDGET_CHECKS, "P2A_WIDGET")

    def test_workbench_attachment_upload_retry_and_preview(self):
        self._run(WORKBENCH_CHECKS, "P2A_WORKBENCH")

    def test_h03_widget_upload_epoch_guard_csrf_rotation_and_attachments_disabled(self):
        self._run(WIDGET_CHECKS, "P2H03_WIDGET")

    def test_h03_workbench_upload_context_guard_stale_error_and_attachments_disabled(self):
        self._run(WORKBENCH_CHECKS, "P2H03_WORKBENCH")

    def test_workbench_html_exposes_attachment_controls(self):
        from app.workbench_page import render_workbench_html

        html = render_workbench_html(online_chat_enabled=True, nonce="n")
        for token in (
            'id="chat-attach-area"',
            'id="chat-attach-input"',
            'id="chat-attach-button"',
            'id="chat-attachment-progress"',
            'id="chat-pending-attachments"',
            "image/jpeg,image/png,image/webp,image/gif,video/mp4,video/quicktime,video/webm",
        ):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
