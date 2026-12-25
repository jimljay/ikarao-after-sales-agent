"""Schema, atomic initialization and ownership protection for online_chat.db."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid
from typing import Iterable

MIGRATION_VERSION = 2
SCHEMA_VERSION = MIGRATION_VERSION
SCHEMA_NAME = "online_chat_phase2_v2"
V1_SCHEMA_NAME = "online_chat_phase1_v1"
V1_SCHEMA_CHECKSUM = hashlib.sha256(
    b"ikarao-online-chat-schema-v1"
).hexdigest()

CORE_TABLES: frozenset[str] = frozenset(
    {
        "chat_visitors",
        "chat_sessions",
        "chat_conversations",
        "chat_messages",
        "chat_read_states",
        "chat_events",
        "chat_assignments",
        "chat_attachments",
        "chat_audit_logs",
    }
)
CONTROL_TABLES: frozenset[str] = frozenset(
    {"schema_migrations", "chat_runtime_state", "chat_identity_challenges"}
)
ALL_TABLES: frozenset[str] = CORE_TABLES | CONTROL_TABLES

DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version     INTEGER PRIMARY KEY NOT NULL,
  name        TEXT NOT NULL,
  applied_at  INTEGER NOT NULL,
  checksum    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_runtime_state (
  id                       INTEGER PRIMARY KEY NOT NULL CHECK (id = 1),
  mode                     TEXT NOT NULL CHECK (mode IN ('online','offline_message','degraded','disabled')),
  reason                   TEXT NOT NULL DEFAULT '',
  db_epoch                 TEXT NOT NULL CHECK (length(db_epoch) BETWEEN 16 AND 64),
  purged_before_event_id   INTEGER NOT NULL DEFAULT 0 CHECK (purged_before_event_id >= 0),
  last_assigned_event_id   INTEGER NOT NULL DEFAULT 0 CHECK (last_assigned_event_id >= 0),
  updated_by               TEXT,
  updated_at               INTEGER NOT NULL,
  CHECK (purged_before_event_id <= last_assigned_event_id)
);

CREATE TABLE IF NOT EXISTS chat_visitors (
  id                    TEXT PRIMARY KEY NOT NULL,
  identity_level        TEXT NOT NULL DEFAULT 'anonymous'
                        CHECK (identity_level IN ('anonymous','verified_email','verified_shopify_customer')),
  email                 TEXT,
  email_verified_at     INTEGER,
  shopify_customer_id   TEXT,
  customer_id           TEXT,
  case_id               TEXT,
  external_reference    TEXT,
  metadata_json         TEXT NOT NULL DEFAULT '{}',
  created_at            INTEGER NOT NULL,
  last_seen_at          INTEGER NOT NULL,
  disabled_at           INTEGER
);
CREATE INDEX IF NOT EXISTS idx_chat_visitors_identity ON chat_visitors (identity_level);
CREATE INDEX IF NOT EXISTS idx_chat_visitors_email_verified ON chat_visitors (email) WHERE email_verified_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS chat_sessions (
  id                  TEXT PRIMARY KEY NOT NULL,
  visitor_id          TEXT NOT NULL REFERENCES chat_visitors(id) ON DELETE CASCADE,
  token_hash          TEXT NOT NULL UNIQUE,
  csrf_token          TEXT NOT NULL,
  identity_level      TEXT NOT NULL DEFAULT 'anonymous'
                      CHECK (identity_level IN ('anonymous','verified_email','verified_shopify_customer')),
  verified_subject_hash TEXT,
  expires_at          INTEGER NOT NULL,
  revoked_at          INTEGER,
  created_at          INTEGER NOT NULL,
  last_seen_at        INTEGER NOT NULL,
  user_agent_hash     TEXT,
  ip_hash             TEXT,
  external_reference  TEXT,
  UNIQUE (id, visitor_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_visitor ON chat_sessions (visitor_id);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_expires ON chat_sessions (expires_at);

CREATE TABLE IF NOT EXISTS chat_identity_challenges (
  id               TEXT PRIMARY KEY NOT NULL,
  token_hash       TEXT NOT NULL UNIQUE,
  purpose          TEXT NOT NULL CHECK (purpose IN ('verify_email','verify_shopify_customer')),
  visitor_id       TEXT NOT NULL REFERENCES chat_visitors(id) ON DELETE CASCADE,
  session_id       TEXT NOT NULL,
  subject_hash     TEXT NOT NULL,
  expires_at       INTEGER NOT NULL,
  consumed_at      INTEGER,
  created_at       INTEGER NOT NULL,
  FOREIGN KEY (session_id, visitor_id) REFERENCES chat_sessions(id, visitor_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS chat_conversations (
  id                          TEXT PRIMARY KEY NOT NULL,
  visitor_id                  TEXT NOT NULL REFERENCES chat_visitors(id) ON DELETE RESTRICT,
  session_id                  TEXT NOT NULL,
  channel                     TEXT NOT NULL DEFAULT 'online_chat',
  status                      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
  identity_level              TEXT NOT NULL DEFAULT 'anonymous'
                              CHECK (identity_level IN ('anonymous','verified_email','verified_shopify_customer')),
  verified_subject_hash       TEXT,
  case_id                     TEXT,
  customer_id                 TEXT,
  external_reference          TEXT,
  created_request_id          TEXT,
  assigned_agent_id           TEXT,
  assigned_agent_username     TEXT,
  version                     INTEGER NOT NULL DEFAULT 0 CHECK (typeof(version) = 'integer' AND version >= 0),
  next_seq                    INTEGER NOT NULL DEFAULT 1 CHECK (typeof(next_seq) = 'integer' AND next_seq >= 1),
  last_message_seq            INTEGER NOT NULL DEFAULT 0 CHECK (typeof(last_message_seq) = 'integer' AND last_message_seq >= 0 AND last_message_seq < next_seq),
  next_public_seq             INTEGER NOT NULL DEFAULT 1 CHECK (typeof(next_public_seq) = 'integer' AND next_public_seq >= 1),
  last_public_seq             INTEGER NOT NULL DEFAULT 0 CHECK (typeof(last_public_seq) = 'integer' AND last_public_seq >= 0 AND last_public_seq < next_public_seq),
  public_state_version        INTEGER NOT NULL DEFAULT 1
                              CHECK (typeof(public_state_version) = 'integer' AND public_state_version >= 1),
  last_message_preview        TEXT NOT NULL DEFAULT '',
  last_public_preview         TEXT NOT NULL DEFAULT '',
  last_message_visibility     TEXT CHECK (last_message_visibility IN ('public','internal')),
  last_visitor_message_at     INTEGER,
  last_agent_message_at       INTEGER,
  waiting_since               INTEGER,
  public_updated_at           INTEGER,
  created_at                  INTEGER NOT NULL,
  updated_at                  INTEGER NOT NULL,
  closed_at                   INTEGER,
  closed_by                   TEXT,
  FOREIGN KEY (session_id, visitor_id) REFERENCES chat_sessions(id, visitor_id) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_conversations_active_visitor
  ON chat_conversations (visitor_id) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_conversations_visitor_request
  ON chat_conversations (visitor_id, created_request_id) WHERE created_request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chat_conversations_status_updated
  ON chat_conversations (status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_conversations_assigned
  ON chat_conversations (assigned_agent_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_conversations_waiting
  ON chat_conversations (waiting_since) WHERE waiting_since IS NOT NULL;

CREATE TABLE IF NOT EXISTS chat_messages (
  id                  TEXT PRIMARY KEY NOT NULL,
  conversation_id     TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
  seq                 INTEGER NOT NULL,
  public_seq          INTEGER,
  sender_type         TEXT NOT NULL CHECK (sender_type IN ('visitor','agent','system')),
  sender_id           TEXT NOT NULL,
  client_msg_id       TEXT,
  client_msg_hash     TEXT,
  visibility          TEXT NOT NULL CHECK (visibility IN ('public','internal')),
  body                TEXT NOT NULL,
  content_type        TEXT NOT NULL DEFAULT 'text/plain' CHECK (content_type = 'text/plain'),
  channel             TEXT NOT NULL DEFAULT 'online_chat',
  identity_level      TEXT CHECK (identity_level IN ('anonymous','verified_email','verified_shopify_customer')),
  case_id             TEXT,
  customer_id         TEXT,
  external_reference  TEXT,
  delivery_state      TEXT NOT NULL DEFAULT 'committed'
                      CHECK (delivery_state IN ('committed','pending','failed','unknown')),
  metadata_json       TEXT NOT NULL DEFAULT '{}',
  created_at          INTEGER NOT NULL,
  updated_at          INTEGER NOT NULL,
  deleted_at          INTEGER,
  UNIQUE (conversation_id, seq),
  CHECK (typeof(seq) = 'integer' AND seq > 0),
  CHECK (public_seq IS NULL OR (typeof(public_seq) = 'integer' AND public_seq > 0)),
  CHECK (
    (sender_type = 'visitor' AND visibility = 'public')
    OR sender_type IN ('agent','system')
  ),
  CHECK (
    (sender_type IN ('visitor','agent')
      AND client_msg_id IS NOT NULL
      AND typeof(client_msg_id) = 'text'
      AND length(trim(client_msg_id)) BETWEEN 1 AND 128
      AND instr(client_msg_id, char(9)) = 0
      AND instr(client_msg_id, char(10)) = 0
      AND instr(client_msg_id, char(13)) = 0
      AND instr(client_msg_id, char(0)) = 0
      AND client_msg_hash IS NOT NULL
      AND typeof(client_msg_hash) = 'text'
      AND length(client_msg_hash) = 64
      AND client_msg_hash NOT GLOB '*[^0-9a-f]*'
      AND instr(client_msg_hash, char(0)) = 0)
    OR sender_type = 'system'
  ),
  CHECK (
    typeof(body) = 'text'
    AND instr(body, char(0)) = 0
    AND length(trim(replace(replace(replace(body, char(10), ''), char(13), ''), char(9), ''))) > 0
    AND (
      (sender_type = 'visitor' AND length(body) <= 4000)
      OR (sender_type IN ('agent','system') AND length(body) <= 8000)
    )
  ),
  CHECK (
    (visibility = 'public' AND public_seq IS NOT NULL AND public_seq > 0)
    OR (visibility = 'internal' AND public_seq IS NULL)
  )
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_messages_client_msg
  ON chat_messages (sender_type, sender_id, client_msg_id) WHERE client_msg_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_messages_public_seq
  ON chat_messages (conversation_id, public_seq) WHERE public_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chat_messages_conv_seq
  ON chat_messages (conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_chat_messages_conv_public_seq
  ON chat_messages (conversation_id, public_seq);
CREATE INDEX IF NOT EXISTS idx_chat_messages_conv_created
  ON chat_messages (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS chat_events (
  event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type      TEXT NOT NULL CHECK (event_type IN (
                    'conversation.created','message.created','message.updated',
                    'conversation.assigned','conversation.released',
                    'conversation.status_changed','read.updated',
                    'identity.updated','state.changed'
                  )),
  conversation_id TEXT REFERENCES chat_conversations(id) ON DELETE CASCADE,
  message_id      TEXT REFERENCES chat_messages(id) ON DELETE SET NULL,
  visibility      TEXT CHECK (visibility IN ('public','internal')),
  actor_type      TEXT NOT NULL CHECK (actor_type IN ('visitor','agent','admin','system')),
  actor_id        TEXT,
  payload_json    TEXT NOT NULL DEFAULT '{}',
  created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_events_conv_event ON chat_events (conversation_id, event_id);
CREATE INDEX IF NOT EXISTS idx_chat_events_created ON chat_events (created_at);

CREATE TABLE IF NOT EXISTS chat_read_states (
  conversation_id     TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
  reader_type         TEXT NOT NULL CHECK (reader_type IN ('visitor','agent')),
  reader_id           TEXT NOT NULL,
  last_read_seq       INTEGER NOT NULL DEFAULT 0 CHECK (last_read_seq >= 0),
  last_read_event_id  INTEGER NOT NULL DEFAULT 0 CHECK (last_read_event_id >= 0),
  updated_at          INTEGER NOT NULL,
  PRIMARY KEY (conversation_id, reader_type, reader_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_read_states_reader
  ON chat_read_states (reader_type, reader_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_assignments (
  id                TEXT PRIMARY KEY NOT NULL,
  conversation_id   TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
  agent_id          TEXT NOT NULL,
  agent_username    TEXT,
  assignment_type   TEXT NOT NULL CHECK (assignment_type IN ('claim','assign','transfer','release')),
  assigned_by       TEXT NOT NULL,
  status            TEXT NOT NULL CHECK (status IN ('active','released','superseded')),
  reason            TEXT NOT NULL DEFAULT '',
  created_at        INTEGER NOT NULL,
  released_at       INTEGER,
  released_by       TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_active_assignment
  ON chat_assignments (conversation_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_chat_assignments_agent
  ON chat_assignments (agent_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS chat_attachments (
  id                  TEXT PRIMARY KEY NOT NULL,
  conversation_id     TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
  message_id          TEXT REFERENCES chat_messages(id) ON DELETE SET NULL,
  uploader_type       TEXT NOT NULL CHECK (uploader_type IN ('visitor','agent')),
  uploader_id         TEXT NOT NULL,
  filename            TEXT NOT NULL,
  mime_type           TEXT NOT NULL,
  size_bytes          INTEGER NOT NULL CHECK (size_bytes >= 0),
  sha256              TEXT,
  storage_backend     TEXT NOT NULL DEFAULT 'none' CHECK (storage_backend IN ('none','local','r2')),
  storage_key         TEXT,
  status              TEXT NOT NULL DEFAULT 'disabled'
                      CHECK (status IN ('disabled','pending','ready','rejected','deleted')),
  visibility          TEXT NOT NULL DEFAULT 'public' CHECK (visibility IN ('public','internal')),
  external_reference  TEXT,
  created_at          INTEGER NOT NULL,
  deleted_at          INTEGER,
  upload_expires_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_chat_attachments_conv ON chat_attachments (conversation_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_storage_key
  ON chat_attachments (storage_key) WHERE storage_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chat_attachments_message
  ON chat_attachments (message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chat_attachments_status_created
  ON chat_attachments (status, created_at);

CREATE TABLE IF NOT EXISTS chat_audit_logs (
  id                TEXT PRIMARY KEY NOT NULL,
  actor_type        TEXT NOT NULL CHECK (actor_type IN ('visitor','agent','admin','system')),
  actor_id          TEXT,
  action            TEXT NOT NULL,
  target_type       TEXT NOT NULL,
  target_id         TEXT,
  conversation_id   TEXT,
  details_json      TEXT NOT NULL DEFAULT '{}',
  request_id        TEXT,
  ip_hash           TEXT,
  created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_audit_target ON chat_audit_logs (target_type, target_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_audit_created ON chat_audit_logs (created_at DESC);
"""

EXPECTED_INDEX_COUNT = 25

EXPECTED_TABLE_COLUMNS: dict[str, frozenset[str]] = {
    "schema_migrations": frozenset({"version", "name", "applied_at", "checksum"}),
    "chat_runtime_state": frozenset(
        {
            "id",
            "mode",
            "reason",
            "db_epoch",
            "purged_before_event_id",
            "last_assigned_event_id",
            "updated_by",
            "updated_at",
        }
    ),
    "chat_visitors": frozenset(
        {
            "id",
            "identity_level",
            "email",
            "email_verified_at",
            "shopify_customer_id",
            "customer_id",
            "case_id",
            "external_reference",
            "metadata_json",
            "created_at",
            "last_seen_at",
            "disabled_at",
        }
    ),
    "chat_sessions": frozenset(
        {
            "id",
            "visitor_id",
            "token_hash",
            "csrf_token",
            "identity_level",
            "verified_subject_hash",
            "expires_at",
            "revoked_at",
            "created_at",
            "last_seen_at",
            "user_agent_hash",
            "ip_hash",
            "external_reference",
        }
    ),
    "chat_identity_challenges": frozenset(
        {
            "id",
            "token_hash",
            "purpose",
            "visitor_id",
            "session_id",
            "subject_hash",
            "expires_at",
            "consumed_at",
            "created_at",
        }
    ),
    "chat_conversations": frozenset(
        {
            "id",
            "visitor_id",
            "session_id",
            "channel",
            "status",
            "identity_level",
            "verified_subject_hash",
            "case_id",
            "customer_id",
            "external_reference",
            "created_request_id",
            "assigned_agent_id",
            "assigned_agent_username",
            "version",
            "next_seq",
            "last_message_seq",
            "next_public_seq",
            "last_public_seq",
            "public_state_version",
            "last_message_preview",
            "last_public_preview",
            "last_message_visibility",
            "last_visitor_message_at",
            "last_agent_message_at",
            "waiting_since",
            "public_updated_at",
            "created_at",
            "updated_at",
            "closed_at",
            "closed_by",
        }
    ),
    "chat_messages": frozenset(
        {
            "id",
            "conversation_id",
            "seq",
            "public_seq",
            "sender_type",
            "sender_id",
            "client_msg_id",
            "client_msg_hash",
            "visibility",
            "body",
            "content_type",
            "channel",
            "identity_level",
            "case_id",
            "customer_id",
            "external_reference",
            "delivery_state",
            "metadata_json",
            "created_at",
            "updated_at",
            "deleted_at",
        }
    ),
    "chat_events": frozenset(
        {
            "event_id",
            "event_type",
            "conversation_id",
            "message_id",
            "visibility",
            "actor_type",
            "actor_id",
            "payload_json",
            "created_at",
        }
    ),
    "chat_read_states": frozenset(
        {
            "conversation_id",
            "reader_type",
            "reader_id",
            "last_read_seq",
            "last_read_event_id",
            "updated_at",
        }
    ),
    "chat_assignments": frozenset(
        {
            "id",
            "conversation_id",
            "agent_id",
            "agent_username",
            "assignment_type",
            "assigned_by",
            "status",
            "reason",
            "created_at",
            "released_at",
            "released_by",
        }
    ),
    "chat_attachments": frozenset(
        {
            "id",
            "conversation_id",
            "message_id",
            "uploader_type",
            "uploader_id",
            "filename",
            "mime_type",
            "size_bytes",
            "sha256",
            "storage_backend",
            "storage_key",
            "status",
            "visibility",
            "external_reference",
            "created_at",
            "deleted_at",
            "upload_expires_at",
        }
    ),
    "chat_audit_logs": frozenset(
        {
            "id",
            "actor_type",
            "actor_id",
            "action",
            "target_type",
            "target_id",
            "conversation_id",
            "details_json",
            "request_id",
            "ip_hash",
            "created_at",
        }
    ),
}


def _normalize_schema_sql(sql: str) -> str:
    normalized = " ".join(str(sql or "").split()).strip().lower()
    # SQLite's ALTER TABLE ADD COLUMN appends the column with slightly
    # different punctuation whitespace than the fresh CREATE TABLE DDL.
    # Normalizing punctuation spacing makes fresh v2 databases and migrated
    # v1->v2 databases compare identically.
    normalized = re.sub(r"\s*([(),])\s*", r"\1", normalized)
    normalized = re.sub(
        r"^create table if not exists\s+", "create table ", normalized
    )
    normalized = re.sub(
        r"^create (unique )?index if not exists\s+",
        lambda m: "create " + (m.group(1) or "") + "index ",
        normalized,
    )
    return normalized


def _expected_schema_definitions() -> tuple[dict[str, str], dict[str, dict]]:
    tables: dict[str, str] = {}
    indexes: dict[str, dict] = {}
    for raw in DDL.split(";"):
        statement = raw.strip()
        if not statement:
            continue
        normalized = _normalize_schema_sql(statement)
        table_match = re.match(r"^create table ([a-z0-9_]+)\s*\(", normalized)
        if table_match:
            tables[table_match.group(1)] = normalized
            continue
        index_match = re.match(
            r"^create (unique )?index ([a-z0-9_]+)\s+on\s+([a-z0-9_]+)\s*\(([^)]*)\)(.*)$",
            normalized,
        )
        if index_match:
            unique = bool(index_match.group(1))
            name = index_match.group(2)
            table = index_match.group(3)
            columns = [
                re.sub(r"\s+(asc|desc)$", "", part.strip())
                for part in index_match.group(4).split(",")
            ]
            tail = index_match.group(5).strip()
            indexes[name] = {
                "sql": normalized,
                "unique": unique,
                "partial": tail.startswith("where "),
                "table": table,
                "columns": columns,
            }
    return tables, indexes


EXPECTED_TABLE_SQL, EXPECTED_INDEXES = _expected_schema_definitions()


def schema_checksum() -> str:
    normalized = "\n".join(line.rstrip() for line in DDL.strip().splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class ChatDatabaseError(RuntimeError):
    pass


class ChatDatabaseLocked(ChatDatabaseError):
    pass


def _is_uri(path: Path) -> str:
    return "file:" + str(path) + "?mode=ro"


def configure_connection(conn: sqlite3.Connection, *, wal: bool = False) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    if wal:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            # Read-only or lock contention; the opening path validates WAL.
            pass
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    conn.execute("PRAGMA journal_size_limit=67108864")
    return conn


def connect_db(path: str | os.PathLike, *, readonly: bool = False, wal: bool = True) -> sqlite3.Connection:
    target = Path(path)
    if readonly:
        conn = sqlite3.connect(
            f"file:{target}?mode=ro", uri=True, timeout=5.0, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
    conn = sqlite3.connect(str(target), timeout=5.0, check_same_thread=False)
    configure_connection(conn, wal=wal)
    _migrate_v1_to_v2(conn)
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row[0] for row in rows}


def _index_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
    ).fetchall()
    return {row[0] for row in rows}


def validate_database(conn: sqlite3.Connection) -> dict:
    tables = _table_names(conn)
    if not tables:
        raise ChatDatabaseError("数据库为空或缺少 Chat schema")
    if "schema_migrations" not in tables:
        raise ChatDatabaseError("非 Chat 数据库（缺少 schema_migrations）")
    foreign = tables - ALL_TABLES
    if foreign:
        raise ChatDatabaseError(f"发现非 Chat 数据表，拒绝启动：{sorted(foreign)}")
    missing = ALL_TABLES - tables
    if missing:
        raise ChatDatabaseError(f"缺少 Chat 核心表：{sorted(missing)}")
    for table, expected_columns in EXPECTED_TABLE_COLUMNS.items():
        actual_columns = {
            str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        missing_columns = expected_columns - actual_columns
        if missing_columns:
            raise ChatDatabaseError(
                f"Chat 表 {table} 缺少关键列：{sorted(missing_columns)}"
            )
    actual_table_sql = {
        str(row[0]): _normalize_schema_sql(row[1])
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
        ).fetchall()
    }
    for table, expected_sql in EXPECTED_TABLE_SQL.items():
        if actual_table_sql.get(table) != expected_sql:
            raise ChatDatabaseError(f"Chat 表定义不匹配：{table}")
    row = conn.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise ChatDatabaseError("schema_migrations 为空")
    if int(row[0]) != MIGRATION_VERSION:
        raise ChatDatabaseError(f"schema 版本不匹配：{row[0]}")
    if row[2] != schema_checksum():
        raise ChatDatabaseError("schema_migrations checksum 不匹配")
    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if user_version > MIGRATION_VERSION:
        raise ChatDatabaseError(f"数据库 user_version 过高：{user_version}")
    runtime = conn.execute("SELECT * FROM chat_runtime_state WHERE id=1").fetchone()
    if runtime is None:
        raise ChatDatabaseError("chat_runtime_state 缺失 id=1")
    runtime_epoch = runtime[3]
    if not (16 <= len(runtime_epoch) <= 64):
        raise ChatDatabaseError("db_epoch 长度非法")
    indexes = _index_names(conn)
    if len(indexes) != EXPECTED_INDEX_COUNT:
        raise ChatDatabaseError(
            f"Chat 索引数量不匹配：期望 {EXPECTED_INDEX_COUNT}，实际 {len(indexes)}"
        )
    expected_index_names = set(EXPECTED_INDEXES)
    if indexes != expected_index_names:
        raise ChatDatabaseError(
            "Chat 索引集合不匹配：缺少 "
            f"{sorted(expected_index_names - indexes)}，多出 {sorted(indexes - expected_index_names)}"
        )
    actual_index_sql = {
        str(row[0]): _normalize_schema_sql(row[1])
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"
        ).fetchall()
    }
    for name, expected in EXPECTED_INDEXES.items():
        if actual_index_sql.get(name) != expected["sql"]:
            raise ChatDatabaseError(f"Chat 索引定义不匹配：{name}")
        list_rows = conn.execute(
            f"PRAGMA index_list({expected['table']})"
        ).fetchall()
        matched = next((r for r in list_rows if str(r[1]) == name), None)
        if matched is None:
            raise ChatDatabaseError(f"Chat 索引未绑定到预期表：{name}")
        if bool(int(matched[2])) != bool(expected["unique"]):
            raise ChatDatabaseError(f"Chat 索引唯一性不匹配：{name}")
        if len(matched) > 4 and bool(int(matched[4])) != bool(expected["partial"]):
            raise ChatDatabaseError(f"Chat 部分索引定义不匹配：{name}")
        column_rows = conn.execute(f"PRAGMA index_info({name})").fetchall()
        columns = [str(r[2]) for r in column_rows]
        if columns != list(expected["columns"]):
            raise ChatDatabaseError(f"Chat 索引列不匹配：{name}")
    foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
    if foreign_keys:
        raise ChatDatabaseError(
            "foreign_key_check 失败：" + str(foreign_keys[0][0])
        )
    check = conn.execute("PRAGMA integrity_check").fetchone()
    if not check or str(check[0]).lower() != "ok":
        raise ChatDatabaseError("integrity_check 失败")
    return {"tables": sorted(tables), "index_count": len(indexes), "db_epoch": runtime_epoch}


def _fsync_path(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_with_sidecars(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _new_database_file(target: Path, *, mode: str, db_epoch: str, now: float | None = None) -> None:
    if mode not in ("online", "offline_message", "degraded", "disabled"):
        raise ChatDatabaseError("ONLINE_CHAT_MODE 非法")
    stamp = int(time.time() if now is None else now)
    tmp = target.with_name(f"{target.name}.init.{os.getpid()}.tmp")
    _remove_with_sidecars(tmp)
    conn = None
    replaced = False
    try:
        conn = sqlite3.connect(str(tmp), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        conn.executescript(DDL)
        # executescript commits any open transaction; begin a fresh one for
        # control rows and user_version.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO schema_migrations(version,name,applied_at,checksum) VALUES (?,?,?,?)",
            (1, V1_SCHEMA_NAME, stamp, V1_SCHEMA_CHECKSUM),
        )
        conn.execute(
            "INSERT INTO schema_migrations(version,name,applied_at,checksum) VALUES (?,?,?,?)",
            (MIGRATION_VERSION, SCHEMA_NAME, stamp, schema_checksum()),
        )
        conn.execute(
            "INSERT INTO chat_runtime_state(id,mode,reason,db_epoch,purged_before_event_id,last_assigned_event_id,updated_by,updated_at) "
            "VALUES (1,?,?,?,0,0,NULL,?)",
            (mode, "", db_epoch, stamp),
        )
        conn.execute(f"PRAGMA user_version={MIGRATION_VERSION}")
        conn.execute("COMMIT")
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise ChatDatabaseError("临时库 integrity_check 失败")
        validate_database(conn)
        conn.close()
        conn = None
        # DELETE journal mode must leave only the main database file.
        for suffix in ("-journal", "-wal", "-shm"):
            if Path(str(tmp) + suffix).exists():
                raise ChatDatabaseError(f"临时库残留 {suffix}")
        _fsync_path(tmp)
        os.replace(tmp, target)
        replaced = True
        _fsync_dir(target.parent)
        # Open target in WAL mode and re-validate.
        verify_conn = connect_db(target, wal=True)
        try:
            jm = verify_conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(jm).lower() != "wal":
                raise ChatDatabaseError("目标库未进入 WAL 模式")
            validate_database(verify_conn)
        finally:
            verify_conn.close()
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _remove_with_sidecars(tmp)
        if replaced:
            _remove_with_sidecars(target)
        raise


def _existing_database_usable(target: Path) -> bool:
    if not target.exists():
        return False
    try:
        if target.is_symlink():
            raise ChatDatabaseError("拒绝 symlink 数据库路径")
        if target.stat().st_size == 0:
            return False
        conn = sqlite3.connect(str(target), timeout=5.0)
        try:
            tables = _table_names(conn)
        finally:
            conn.close()
        if not tables:
            # A non-empty SQLite header without tables is still unknown data.
            return target.stat().st_size == 0
        return True
    except sqlite3.DatabaseError as exc:
        raise ChatDatabaseError("目标文件不是有效 SQLite 数据库") from exc


_V2_ATTACHMENT_COLUMN = "upload_expires_at"
_V2_INDEX_NAMES: frozenset[str] = frozenset(
    {
        "uq_chat_attachments_storage_key",
        "idx_chat_attachments_message",
        "idx_chat_attachments_status_created",
    }
)
_V2_INDEX_DDL: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_storage_key "
    "ON chat_attachments (storage_key) WHERE storage_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_chat_attachments_message "
    "ON chat_attachments (message_id) WHERE message_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_chat_attachments_status_created "
    "ON chat_attachments (status, created_at)",
)


def _columns_for(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _is_legacy_chat_database(conn: sqlite3.Connection) -> bool:
    tables = _table_names(conn)
    if tables != ALL_TABLES:
        return False
    for table, expected_columns in EXPECTED_TABLE_COLUMNS.items():
        actual = _columns_for(conn, table)
        required = set(expected_columns)
        if table == "chat_attachments":
            required.discard(_V2_ATTACHMENT_COLUMN)
        if not required.issubset(actual):
            return False
    return True


def _migrate_v1_to_v2(
    conn: sqlite3.Connection, *, now: float | None = None
) -> bool:
    """Idempotently upgrade a v1 chat database to schema v2.

    Runs in a single ``BEGIN IMMEDIATE`` transaction.  Unknown or foreign
    databases are left untouched so normal validation can reject them.
    """
    stamp = int(time.time() if now is None else now)
    try:
        current_user_version = int(
            conn.execute("PRAGMA user_version").fetchone()[0] or 0
        )
    except sqlite3.DatabaseError as exc:
        raise ChatDatabaseError("无法读取数据库 user_version") from exc
    if current_user_version > MIGRATION_VERSION:
        raise ChatDatabaseError(
            f"数据库 user_version {current_user_version} 高于支持版本 {MIGRATION_VERSION}"
        )
    if current_user_version == MIGRATION_VERSION:
        return False
    if conn.in_transaction:
        return False
    if not _is_legacy_chat_database(conn):
        return False
    columns = _columns_for(conn, "chat_attachments")
    has_column = _V2_ATTACHMENT_COLUMN in columns
    indexes = _index_names(conn)
    has_indexes = _V2_INDEX_NAMES.issubset(indexes)
    latest_row = conn.execute(
        "SELECT version, name, applied_at, checksum FROM schema_migrations "
        "ORDER BY version DESC LIMIT 1"
    ).fetchone()
    latest_version = int(latest_row[0]) if latest_row is not None else 0
    if (
        has_column
        and has_indexes
        and latest_version == MIGRATION_VERSION
        and current_user_version == MIGRATION_VERSION
    ):
        return False
    if has_column and has_indexes and latest_version == MIGRATION_VERSION:
        # Only the PRAGMA header lags; still run the idempotent transaction.
        needs_migration = True
    else:
        needs_migration = True
    if not needs_migration:
        return False

    # Preserve historical v1 migration metadata if present; normalize any
    # legacy (pre-Phase-2) row into the single v1 record while keeping its
    # original checksum so upgrades remain auditable.
    legacy_rows = conn.execute(
        "SELECT version, name, applied_at, checksum FROM schema_migrations "
        "ORDER BY version ASC"
    ).fetchall()
    historical_row1 = next(
        (row for row in legacy_rows if int(row[0]) == 1), None
    )
    fallback_row = legacy_rows[-1] if legacy_rows else None
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not has_column:
            conn.execute(
                "ALTER TABLE chat_attachments ADD COLUMN upload_expires_at INTEGER"
            )
        for statement in _V2_INDEX_DDL:
            conn.execute(statement)
        conn.execute("DELETE FROM schema_migrations WHERE version != 1")
        if historical_row1 is not None:
            pass
        elif fallback_row is not None:
            conn.execute(
                "INSERT INTO schema_migrations(version,name,applied_at,checksum) "
                "VALUES (1,?,?,?)",
                (
                    str(fallback_row[1] or V1_SCHEMA_NAME),
                    int(fallback_row[2] or stamp),
                    str(fallback_row[3] or V1_SCHEMA_CHECKSUM),
                ),
            )
        else:
            conn.execute(
                "INSERT INTO schema_migrations(version,name,applied_at,checksum) "
                "VALUES (1,?,?,?)",
                (V1_SCHEMA_NAME, stamp, V1_SCHEMA_CHECKSUM),
            )
        conn.execute(
            "DELETE FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        )
        conn.execute(
            "INSERT INTO schema_migrations(version,name,applied_at,checksum) "
            "VALUES (?,?,?,?)",
            (MIGRATION_VERSION, SCHEMA_NAME, stamp, schema_checksum()),
        )
        conn.execute(f"PRAGMA user_version={MIGRATION_VERSION}")
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.rollback()
        except sqlite3.DatabaseError:
            pass
        raise


def initialize_database(
    path: str | os.PathLike,
    *,
    mode: str = "online",
    db_epoch: str | None = None,
    now: float | None = None,
) -> Path:
    target = Path(path)
    parent = target.parent
    restore_marker = Path(str(target) + ".restore_in_progress")
    if parent.is_symlink():
        raise ChatDatabaseError("拒绝 symlink 数据目录")
    try:
        os.lstat(parent)
        parent_exists = True
    except FileNotFoundError:
        parent_exists = False
    except OSError as exc:
        raise ChatDatabaseError(
            f"无法检查数据库目录 {parent}，拒绝自动初始化：{exc}"
        ) from exc
    names: set[str] = set()
    residual_names: set[str] = set()
    if parent_exists:
        try:
            entries = list(parent.iterdir())
        except OSError as exc:
            raise ChatDatabaseError(
                f"无法枚举数据库目录 {parent}，拒绝自动初始化：{exc}"
            ) from exc
        names = {entry.name for entry in entries}
        try:
            globbed = list(parent.glob(target.name + ".bak.*"))
        except OSError as exc:
            raise ChatDatabaseError(
                f"无法检查残留备份文件，拒绝自动初始化：{exc}"
            ) from exc
        residual_names = {
            name for name in names if name.startswith(target.name + ".bak.")
        } | {path.name for path in globbed}
    marker_present = restore_marker.name in names
    if not marker_present and not parent_exists:
        try:
            marker_present = restore_marker.exists() or restore_marker.is_symlink()
        except OSError as exc:
            raise ChatDatabaseError(
                f"无法检查恢复标记 {restore_marker}，拒绝自动初始化：{exc}"
            ) from exc
    if marker_present:
        raise ChatDatabaseError(
            f"检测到未完成的数据库恢复标记 {restore_marker}，拒绝启动或新建空库，请人工介入恢复"
        )
    try:
        target_stat = os.lstat(target)
        target_missing = False
    except FileNotFoundError:
        target_stat = None
        target_missing = True
    except OSError as exc:
        raise ChatDatabaseError(
            f"无法检查目标数据库状态 {target}，拒绝自动初始化：{exc}"
        ) from exc
    if target_stat is not None and stat.S_ISLNK(target_stat.st_mode):
        raise ChatDatabaseError("拒绝 symlink 数据库路径")
    target_empty = target_stat is None or target_stat.st_size == 0
    if residual_names and target_empty:
        state_label = "缺失主库" if target_missing else "零字节主库"
        raise ChatDatabaseError(
            f"检测到{state_label}但存在残留旧库备份文件："
            + ", ".join(str(parent / name) for name in sorted(residual_names))
            + "，拒绝按全新空库初始化，请人工介入恢复"
        )
    missing_dirs = []
    cursor = parent
    while not cursor.exists():
        missing_dirs.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Only chmod directories actually created by this initialization; never
    # alter existing parent directories such as /tmp or a user's data folder.
    for created in missing_dirs:
        try:
            os.chmod(created, 0o700)
        except OSError:
            pass
    if target.is_symlink():
        raise ChatDatabaseError("拒绝 symlink 数据库路径")
    if target.exists() and target.stat().st_size > 0:
        # Validate ownership BEFORE touching journal_mode so an unknown
        # non-Chat database is never modified (no WAL sidecars created).
        conn = connect_db(target, wal=False)
        try:
            validate_database(conn)
            jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(jm).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
                jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(jm).lower() != "wal":
                raise ChatDatabaseError("已存在 Chat 数据库无法进入 WAL 模式")
        except sqlite3.DatabaseError as exc:
            raise ChatDatabaseError("目标数据库损坏或不是 Chat 数据库") from exc
        finally:
            conn.close()
        return target
    epoch = db_epoch or uuid.uuid4().hex
    _new_database_file(target, mode=mode, db_epoch=epoch, now=now)
    return target


# Convenient aliases used by launchers/tests.
init_database = initialize_database
verify_database = validate_database
verify_schema = validate_database


class ProcessLock:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._handle = None

    def acquire(self) -> "ProcessLock":
        parent = self.path.parent
        missing_dirs = []
        cursor = parent
        while not cursor.exists():
            missing_dirs.append(cursor)
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for created in missing_dirs:
            try:
                os.chmod(created, 0o700)
            except OSError:
                pass
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(self.path), flags, 0o600)
        handle = os.fdopen(fd, "r+b")
        try:
            if os.name == "posix":
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise ChatDatabaseLocked("已有 online_chat 实例持有锁") from exc
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n".encode())
            handle.flush()
        except Exception:
            handle.close()
            raise
        self._handle = handle
        return self

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def __enter__(self) -> "ProcessLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def acquire_instance_lock(db_path: str | os.PathLike) -> ProcessLock:
    target = Path(db_path)
    lock_path = target.with_name("online_chat.lock")
    return ProcessLock(lock_path).acquire()


class ChatDatabase:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)

    def connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        # WAL is persisted by initialize_database(); avoid issuing
        # PRAGMA journal_mode on every short read/write connection.
        return connect_db(self.path, readonly=readonly, wal=False)

    @contextmanager
    def read(self):
        conn = self.connect(readonly=True)
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            conn.close()

    @contextmanager
    def write(self):
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def schema_info(self) -> dict:
        conn = self.connect(readonly=True)
        try:
            return validate_database(conn)
        finally:
            conn.close()
