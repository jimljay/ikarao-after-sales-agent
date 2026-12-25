"""SQLite store/query/transaction helpers for Online Chat."""
from __future__ import annotations

import json
import hmac
import secrets
import sqlite3
import time
from typing import Any, Callable, Mapping

from app.chat_auth import conversation_session_allowed, visitor_can_access
from app.chat_guardrails import (
    ChatError,
    IDENTITY_RANK,
    client_msg_hash,
    ms,
    new_id,
    preview_text,
    token_hash as hash_token,
    validate_body,
    validate_client_msg_id,
)
from app.chat_r2 import sanitize_filename


def now_ts(now: float | None = None) -> int:
    return int(time.time() if now is None else now)


def _row_dict(row: sqlite3.Row | Mapping[str, Any] | None) -> dict | None:
    if row is None:
        return None
    return dict(row) if not isinstance(row, dict) else dict(row)


def _loads(value: str | None, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------


def public_conversation(row: sqlite3.Row | Mapping[str, Any]) -> dict:
    data = _row_dict(row)
    return {
        "id": data["id"],
        "channel": data.get("channel") or "online_chat",
        "status": data["status"],
        "identity_level": data.get("identity_level") or "anonymous",
        "created_at": ms(data.get("created_at")),
        "public_updated_at": ms(data.get("public_updated_at") or data.get("created_at")),
        "last_public_seq": int(data.get("last_public_seq") or 0),
        "public_state_version": int(data.get("public_state_version") or 1),
    }


def attachment_metadata(row: sqlite3.Row | Mapping[str, Any]) -> dict:
    data = _row_dict(row)
    return {
        "id": data.get("id"),
        "filename": data.get("filename") or "attachment",
        "mime_type": data.get("mime_type") or "",
        "size_bytes": int(data.get("size_bytes") or 0),
        "status": data.get("status") or "",
        "visibility": data.get("visibility") or "public",
        "created_at": ms(data.get("created_at")),
    }


def _attachment_full(row: sqlite3.Row | Mapping[str, Any]) -> dict:
    # Internal representation keeps raw DB timestamps; public serializers
    # convert created_at exactly once through attachment_metadata().
    return _row_dict(row)


def public_message(
    row: sqlite3.Row | Mapping[str, Any],
    attachments: list[dict] | None = None,
) -> dict:
    data = _row_dict(row)
    return {
        "id": data["id"],
        "public_seq": int(data["public_seq"]),
        "sender_type": data["sender_type"],
        "visibility": "public",
        "body": data["body"],
        "created_at": ms(data.get("created_at")),
        "delivery_state": data.get("delivery_state") or "committed",
        "attachments": [attachment_metadata(a) for a in (attachments or [])],
    }


def assignment_dict(row: sqlite3.Row | Mapping[str, Any] | None) -> dict | None:
    if row is None:
        return None
    data = _row_dict(row)
    return {
        "id": data["id"],
        "conversation_id": data["conversation_id"],
        "agent_id": data["agent_id"],
        "agent_username": data.get("agent_username"),
        "assignment_type": data["assignment_type"],
        "assigned_by": data["assigned_by"],
        "status": data["status"],
        "reason": data.get("reason") or "",
        "created_at": ms(data.get("created_at")),
        "released_at": ms(data.get("released_at")),
        "released_by": data.get("released_by"),
    }


def agent_conversation(row: sqlite3.Row | Mapping[str, Any], *, unread_count: int = 0) -> dict:
    data = _row_dict(row)
    return {
        "id": data["id"],
        "visitor_id": data.get("visitor_id"),
        "session_id": data.get("session_id"),
        "channel": data.get("channel") or "online_chat",
        "status": data["status"],
        "identity_level": data.get("identity_level") or "anonymous",
        "verified_subject_hash": data.get("verified_subject_hash"),
        "case_id": data.get("case_id"),
        "customer_id": data.get("customer_id"),
        "external_reference": data.get("external_reference"),
        "created_request_id": data.get("created_request_id"),
        "assigned_agent_id": data.get("assigned_agent_id"),
        "assigned_agent_username": data.get("assigned_agent_username"),
        "version": int(data.get("version") or 0),
        "next_seq": int(data.get("next_seq") or 1),
        "last_message_seq": int(data.get("last_message_seq") or 0),
        "next_public_seq": int(data.get("next_public_seq") or 1),
        "last_public_seq": int(data.get("last_public_seq") or 0),
        "public_state_version": int(data.get("public_state_version") or 1),
        "last_message_preview": data.get("last_message_preview") or "",
        "last_public_preview": data.get("last_public_preview") or "",
        "last_message_visibility": data.get("last_message_visibility"),
        "last_visitor_message_at": ms(data.get("last_visitor_message_at")),
        "last_agent_message_at": ms(data.get("last_agent_message_at")),
        "waiting_since": ms(data.get("waiting_since")),
        "public_updated_at": ms(data.get("public_updated_at") or data.get("created_at")),
        "created_at": ms(data.get("created_at")),
        "updated_at": ms(data.get("updated_at")),
        "closed_at": ms(data.get("closed_at")),
        "closed_by": data.get("closed_by"),
        "unread_count": int(unread_count or 0),
    }


def agent_message(
    row: sqlite3.Row | Mapping[str, Any],
    attachments: list[dict] | None = None,
) -> dict:
    data = _row_dict(row)
    return {
        "id": data["id"],
        "conversation_id": data["conversation_id"],
        "seq": int(data["seq"]),
        "public_seq": int(data["public_seq"]) if data.get("public_seq") is not None else None,
        "sender_type": data["sender_type"],
        "sender_id": data["sender_id"],
        "client_msg_id": data.get("client_msg_id"),
        "visibility": data["visibility"],
        "body": data["body"],
        "channel": data.get("channel") or "online_chat",
        "identity_level": data.get("identity_level"),
        "case_id": data.get("case_id"),
        "customer_id": data.get("customer_id"),
        "external_reference": data.get("external_reference"),
        "delivery_state": data.get("delivery_state") or "committed",
        "created_at": ms(data.get("created_at")),
        "updated_at": ms(data.get("updated_at")),
        "deleted_at": ms(data.get("deleted_at")),
        "attachments": [attachment_metadata(a) for a in (attachments or [])],
    }


# ---------------------------------------------------------------------------
# Events / audit
# ---------------------------------------------------------------------------


def insert_event(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    conversation_id: str | None = None,
    message_id: str | None = None,
    visibility: str | None = None,
    actor_type: str = "system",
    actor_id: str | None = None,
    payload: dict | None = None,
    now: float | None = None,
) -> int:
    stamp = now_ts(now)
    cursor = conn.execute(
        "INSERT INTO chat_events(event_type,conversation_id,message_id,visibility,actor_type,actor_id,payload_json,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            event_type,
            conversation_id,
            message_id,
            visibility,
            actor_type,
            actor_id,
            json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
            stamp,
        ),
    )
    event_id = int(cursor.lastrowid)
    conn.execute(
        "UPDATE chat_runtime_state SET last_assigned_event_id=MAX(last_assigned_event_id,?), updated_at=? WHERE id=1",
        (event_id, stamp),
    )
    return event_id


def insert_audit(
    conn: sqlite3.Connection,
    *,
    actor_type: str,
    actor_id: str | None,
    action: str,
    target_type: str,
    target_id: str | None,
    conversation_id: str | None = None,
    details: dict | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> str:
    audit_id = new_id("au_")
    conn.execute(
        "INSERT INTO chat_audit_logs(id,actor_type,actor_id,action,target_type,target_id,conversation_id,details_json,request_id,ip_hash,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            audit_id,
            actor_type,
            actor_id,
            action,
            target_type,
            target_id,
            conversation_id,
            json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")),
            request_id,
            ip_hash,
            now_ts(now),
        ),
    )
    return audit_id


def active_assignment(conn: sqlite3.Connection, conversation_id: str):
    return conn.execute(
        "SELECT * FROM chat_assignments WHERE conversation_id=? AND status='active' ORDER BY created_at DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()


def _conversation_event_state(conversation: sqlite3.Row | Mapping[str, Any] | None) -> dict:
    if conversation is None:
        return {
            "conversation_version": 0,
            "waiting_since": None,
            "assigned_agent_id": None,
            "status": None,
            "last_public_seq": 0,
            "last_message_seq": 0,
        }
    data = _row_dict(conversation)
    return {
        "conversation_version": int(data.get("version") or 0),
        "waiting_since": ms(data.get("waiting_since")),
        "assigned_agent_id": data.get("assigned_agent_id"),
        "status": data.get("status"),
        "last_public_seq": int(data.get("last_public_seq") or 0),
        "last_message_seq": int(data.get("last_message_seq") or 0),
    }


def _event_message_payload(
    message: dict,
    conversation_id: str,
    visibility: str,
    conversation: sqlite3.Row | Mapping[str, Any] | None = None,
) -> dict:
    payload = {
        "conversation_id": conversation_id,
        "visibility": visibility,
        "seq": message.get("seq"),
        "public_seq": message.get("public_seq"),
        "message": message,
    }
    payload.update(_conversation_event_state(conversation))
    return payload


def _state_guards(
    *,
    runtime_state: str | None,
    storage_state: str | None,
    state_guard: Callable[[], None] | None,
    storage_guard: Callable[[], None] | None,
) -> None:
    if state_guard is not None:
        state_guard()
    if storage_guard is not None:
        storage_guard()
    if runtime_state == "disabled":
        raise ChatError(410, "FEATURE_DISABLED", "在线聊天当前已关闭")
    if runtime_state == "degraded":
        raise ChatError(503, "CHAT_DEGRADED", "在线聊天当前处于降级状态")
    if storage_state == "critical":
        raise ChatError(503, "CHAT_STORAGE_CRITICAL", "聊天存储空间不足")
    if storage_state == "full":
        raise ChatError(507, "CHAT_STORAGE_FULL", "聊天数据库配额已满")


def _own_tx(conn: sqlite3.Connection):
    return not conn.in_transaction


def _run_tx(conn: sqlite3.Connection, func: Callable[[], Any]):
    own = _own_tx(conn)
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        result = func()
    except Exception:
        if own:
            conn.rollback()
        raise
    if own:
        conn.commit()
    return result


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def _attachments_for_messages(
    conn: sqlite3.Connection,
    message_ids: list[str],
    *,
    public_only: bool = False,
) -> dict[str, list[dict]]:
    ids = [str(item) for item in message_ids if item]
    result: dict[str, list[dict]] = {}
    if not ids:
        return result
    placeholders = ",".join("?" for _ in ids)
    sql = (
        "SELECT * FROM chat_attachments "
        f"WHERE message_id IN ({placeholders}) AND status='ready'"
    )
    if public_only:
        sql += " AND visibility='public'"
    sql += " ORDER BY created_at ASC, id ASC"
    for row in conn.execute(sql, ids).fetchall():
        result.setdefault(str(row["message_id"]), []).append(dict(row))
    return result


def _attachments_for_message(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    public_only: bool = False,
) -> list[dict]:
    return _attachments_for_messages(
        conn, [message_id], public_only=public_only
    ).get(str(message_id), [])


def _normalize_attachment_ids(
    attachment_ids: Any,
    *,
    max_attachments: int = 5,
) -> list[str]:
    if attachment_ids is None:
        return []
    if isinstance(attachment_ids, (str, bytes)) or not isinstance(
        attachment_ids, (list, tuple)
    ):
        raise ChatError(422, "ATTACHMENT_IDS_INVALID", "attachment_ids 必须为字符串数组")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in attachment_ids:
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or len(raw) > 128
            or any(ch in raw for ch in ("\x00", "\t", "\n", "\r"))
        ):
            raise ChatError(422, "ATTACHMENT_IDS_INVALID", "attachment_ids 含非法标识")
        value = raw
        if value in seen:
            raise ChatError(422, "ATTACHMENT_IDS_DUPLICATE", "attachment_ids 不能重复")
        seen.add(value)
        cleaned.append(value)
    if len(cleaned) > int(max_attachments):
        raise ChatError(
            422,
            "TOO_MANY_ATTACHMENTS",
            f"单条消息最多允许 {int(max_attachments)} 个附件",
        )
    return cleaned


def _body_is_blank(body: Any) -> bool:
    if not isinstance(body, str):
        return False
    return (
        body.replace("\n", "").replace("\r", "").replace("\t", "").strip() == ""
    )


def _load_attachment_rows(
    conn: sqlite3.Connection,
    attachment_ids: list[str],
    *,
    conversation_id: str,
    uploader_type: str,
    uploader_id: str,
) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    for attachment_id in attachment_ids:
        row = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=? AND conversation_id=?",
            (attachment_id, conversation_id),
        ).fetchone()
        if (
            row is None
            or row["uploader_type"] != uploader_type
            or row["uploader_id"] != uploader_id
        ):
            raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
        rows.append(row)
    return rows


def _validate_attachments_bindable(
    rows: list[sqlite3.Row],
    *,
    visibility: str,
) -> None:
    for row in rows:
        if row["visibility"] != visibility:
            raise ChatError(
                409,
                "ATTACHMENT_VISIBILITY_MISMATCH",
                "附件可见性与消息可见性不匹配",
            )
        if row["status"] != "ready":
            raise ChatError(409, "ATTACHMENT_NOT_READY", "附件尚未就绪")
        if row["message_id"] is not None:
            raise ChatError(
                409,
                "ATTACHMENT_ALREADY_BOUND",
                "附件已绑定到其他消息",
            )


def _bind_attachments_to_message(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    *,
    message_id: str,
    visibility: str,
) -> None:
    for row in rows:
        cursor = conn.execute(
            "UPDATE chat_attachments SET message_id=? "
            "WHERE id=? AND status='ready' AND message_id IS NULL AND visibility=?",
            (message_id, row["id"], visibility),
        )
        if cursor.rowcount != 1:
            raise ChatError(
                409,
                "ATTACHMENT_ALREADY_BOUND",
                "附件已被其他消息绑定",
            )


def create_pending_attachment_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    uploader_type: str,
    uploader_id: str,
    filename: str,
    mime_type: str,
    size_bytes: int,
    visibility: str,
    storage_key: str,
    upload_expires_at: int,
    attachment_id: str | None = None,
    sha256: str | None = None,
    actor_type: str | None = None,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    if uploader_type not in ("visitor", "agent"):
        raise ChatError(422, "VALIDATION_ERROR", "uploader_type 非法")
    if visibility not in ("public", "internal"):
        raise ChatError(422, "VALIDATION_ERROR", "visibility 必须为 public 或 internal")
    if int(size_bytes) < 0:
        raise ChatError(422, "VALIDATION_ERROR", "size_bytes 非法")
    if not storage_key:
        raise ChatError(422, "VALIDATION_ERROR", "storage_key 缺失")
    cleaned_name = sanitize_filename(filename)
    att_id = attachment_id or new_id("att_")
    audit_actor_type = actor_type if actor_type in ("visitor", "agent", "admin", "system") else uploader_type

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        conn.execute(
            "INSERT INTO chat_attachments("
            "id,conversation_id,message_id,uploader_type,uploader_id,filename,"
            "mime_type,size_bytes,sha256,storage_backend,storage_key,status,"
            "visibility,external_reference,created_at,deleted_at,upload_expires_at"
            ") VALUES (?,?,NULL,?,?,?,?,?,?, 'r2', ?, 'pending', ?, NULL, ?, NULL, ?)",
            (
                att_id,
                conversation_id,
                uploader_type,
                uploader_id,
                cleaned_name,
                mime_type,
                int(size_bytes),
                sha256,
                storage_key,
                visibility,
                stamp,
                int(upload_expires_at),
            ),
        )
        insert_audit(
            conn,
            actor_type=audit_actor_type,
            actor_id=uploader_id,
            action="attachment_presigned",
            target_type="attachment",
            target_id=att_id,
            conversation_id=conversation_id,
            details={
                "filename": cleaned_name,
                "mime_type": mime_type,
                "size_bytes": int(size_bytes),
                "visibility": visibility,
                "upload_expires_at": int(upload_expires_at),
            },
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        row = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=?", (att_id,)
        ).fetchone()
        return _attachment_full(row)

    return _run_tx(conn, inner)


def mark_attachment_ready_tx(
    conn: sqlite3.Connection,
    *,
    attachment_id: str,
    conversation_id: str | None = None,
    uploader_type: str | None = None,
    uploader_id: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        existing = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
        ).fetchone()
        if existing is None:
            raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
        selector_matches = existing["status"] == "pending"
        if conversation_id is not None and existing["conversation_id"] != conversation_id:
            selector_matches = False
        if uploader_type is not None and existing["uploader_type"] != uploader_type:
            selector_matches = False
        if uploader_id is not None and existing["uploader_id"] != uploader_id:
            selector_matches = False
        if not selector_matches:
            raise ChatError(409, "ATTACHMENT_STATE_CONFLICT", "附件状态已变化")
        target_conversation_id = conversation_id or existing["conversation_id"]
        conv = conn.execute(
            "SELECT id, status FROM chat_conversations WHERE id=?",
            (target_conversation_id,),
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        effective_now_ms = int(
            round((time.time() if now is None else float(now)) * 1000)
        )
        if (
            existing["upload_expires_at"] is None
            or int(existing["upload_expires_at"]) <= effective_now_ms
        ):
            raise ChatError(409, "ATTACHMENT_EXPIRED", "附件上传已过期")
        clauses = ["id=?", "status='pending'"]
        params: list[Any] = [attachment_id]
        if conversation_id is not None:
            clauses.append("conversation_id=?")
            params.append(conversation_id)
        if uploader_type is not None:
            clauses.append("uploader_type=?")
            params.append(uploader_type)
        if uploader_id is not None:
            clauses.append("uploader_id=?")
            params.append(uploader_id)
        cursor = conn.execute(
            "UPDATE chat_attachments SET status='ready' WHERE " + " AND ".join(clauses),
            params,
        )
        if cursor.rowcount != 1:
            existing = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if existing is None:
                raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
            raise ChatError(409, "ATTACHMENT_STATE_CONFLICT", "附件状态已变化")
        row = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
        ).fetchone()
        audit_actor_type = actor_type if actor_type in ("visitor", "agent", "admin", "system") else (uploader_type or "system")
        insert_audit(
            conn,
            actor_type=audit_actor_type,
            actor_id=actor_id or uploader_id,
            action="attachment_ready",
            target_type="attachment",
            target_id=attachment_id,
            conversation_id=conversation_id or row["conversation_id"],
            details={
                "filename": row["filename"],
                "mime_type": row["mime_type"],
                "size_bytes": int(row["size_bytes"]),
                "visibility": row["visibility"],
            },
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        return _attachment_full(row)

    return _run_tx(conn, inner)


def purge_expired_identity_challenges_tx(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    grace_sec: int = 60,
    limit: int = 200,
) -> dict:
    """Delete identity challenges expired beyond the replay grace window."""
    stamp = int(time.time() if now is None else now)
    cutoff = stamp - int(grace_sec)

    def inner():
        rows = conn.execute(
            "SELECT id FROM chat_identity_challenges "
            "WHERE expires_at < ? ORDER BY expires_at ASC, id ASC LIMIT ?",
            (cutoff, max(1, int(limit))),
        ).fetchall()
        ids = [str(row["id"]) for row in rows]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"DELETE FROM chat_identity_challenges WHERE id IN ({placeholders})",
                tuple(ids),
            )
        return {"deleted": len(ids), "deleted_ids": ids}

    return _run_tx(conn, inner)


def mark_attachment_rejected_tx(
    conn: sqlite3.Connection,
    *,
    attachment_id: str,
    conversation_id: str | None = None,
    reason: str = "content_mismatch",
    actor_type: str = "system",
    actor_id: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        cursor = conn.execute(
            "UPDATE chat_attachments SET status='rejected' "
            "WHERE id=? AND status='pending'",
            (attachment_id,),
        )
        row = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
        ).fetchone()
        if row is None:
            raise ChatError(404, "ATTACHMENT_NOT_FOUND", "附件不存在")
        if cursor.rowcount != 1 and row["status"] != "rejected":
            raise ChatError(409, "ATTACHMENT_STATE_CONFLICT", "附件状态已变化")
        if cursor.rowcount == 1:
            insert_audit(
                conn,
                actor_type=actor_type if actor_type in ("visitor", "agent", "admin", "system") else "system",
                actor_id=actor_id or row["uploader_id"],
                action="attachment_rejected",
                target_type="attachment",
                target_id=attachment_id,
                conversation_id=conversation_id or row["conversation_id"],
                details={"reason": str(reason or "content_mismatch")[:80]},
                request_id=request_id,
                ip_hash=ip_hash,
                now=stamp,
            )
        return _attachment_full(row)

    return _run_tx(conn, inner)


def fetch_expired_pending_attachments(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    limit: int = 100,
) -> list[dict]:
    stamp = time.time() if now is None else float(now)
    cutoff_ms = int(round(stamp * 1000))
    rows = conn.execute(
        "SELECT * FROM chat_attachments "
        "WHERE status='pending' AND upload_expires_at IS NOT NULL "
        "AND upload_expires_at < ? ORDER BY created_at ASC, id ASC LIMIT ?",
        (cutoff_ms, max(1, int(limit))),
    ).fetchall()
    return [_attachment_full(row) for row in rows]


def mark_attachments_deleted_tx(
    conn: sqlite3.Connection,
    attachment_ids: list[str],
    *,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        deleted_ids: list[str] = []
        for attachment_id in attachment_ids:
            row = conn.execute(
                "SELECT * FROM chat_attachments WHERE id=?", (attachment_id,)
            ).fetchone()
            if row is None:
                continue
            cursor = conn.execute(
                "UPDATE chat_attachments SET status='deleted', deleted_at=? "
                "WHERE id=? AND status='pending'",
                (stamp, attachment_id),
            )
            if cursor.rowcount == 1:
                deleted_ids.append(attachment_id)
                insert_audit(
                    conn,
                    actor_type="system",
                    actor_id="system",
                    action="attachment_deleted",
                    target_type="attachment",
                    target_id=attachment_id,
                    conversation_id=row["conversation_id"],
                    details={"reason": "pending_expired"},
                    request_id=request_id,
                    ip_hash=ip_hash,
                    now=stamp,
                )
        return {"deleted": len(deleted_ids), "deleted_ids": deleted_ids}

    return _run_tx(conn, inner)


def purge_expired_pending_attachments(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    delete_object: Callable[[str], Any] | None = None,
    limit: int = 100,
) -> dict:
    """Synchronous helper: delete R2 objects outside the DB transaction."""
    expired = fetch_expired_pending_attachments(conn, now=now, limit=limit)
    for row in expired:
        if callable(delete_object) and row.get("storage_key"):
            try:
                delete_object(str(row["storage_key"]))
            except Exception:
                pass
    ids = [str(row["id"]) for row in expired]
    result = {"deleted": 0, "deleted_ids": []}
    if ids:
        result = mark_attachments_deleted_tx(conn, ids, now=now)
    return {"scanned": len(expired), **result}


# ---------------------------------------------------------------------------
# Visitor sessions & conversations
# ---------------------------------------------------------------------------


def create_visitor_session_tx(
    conn: sqlite3.Connection,
    *,
    session_ttl_seconds: int,
    user_agent_hash: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    visitor_id = new_id("v_")
    session_id = new_id("s_")
    raw_token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)

    def body():
        conn.execute(
            "INSERT INTO chat_visitors(id,identity_level,metadata_json,created_at,last_seen_at) VALUES (?,?,?,?,?)",
            (visitor_id, "anonymous", "{}", stamp, stamp),
        )
        conn.execute(
            "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,identity_level,expires_at,created_at,last_seen_at,user_agent_hash,ip_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                visitor_id,
                hash_token(raw_token),
                csrf,
                "anonymous",
                stamp + int(session_ttl_seconds),
                stamp,
                stamp,
                user_agent_hash,
                ip_hash,
            ),
        )
        insert_audit(
            conn,
            actor_type="visitor",
            actor_id=visitor_id,
            action="session.created",
            target_type="session",
            target_id=session_id,
            details={"identity_level": "anonymous"},
            now=stamp,
        )
        runtime = conn.execute("SELECT db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
        return {
            "visitor_id": visitor_id,
            "session_id": session_id,
            "token_hash": hash_token(raw_token),
            "token": raw_token,
            "csrf_token": csrf,
            "identity_level": "anonymous",
            "verified_subject_hash": None,
            "expires_at": stamp + int(session_ttl_seconds),
            "created_at": stamp,
            "db_epoch": runtime["db_epoch"] if runtime else "",
            "event_id": None,
        }

    return _run_tx(conn, body)


def fetch_session_by_token(conn: sqlite3.Connection, token_hash_value: str, *, now: float | None = None):
    stamp = now_ts(now)
    row = conn.execute(
        "SELECT s.*, v.disabled_at AS visitor_disabled_at FROM chat_sessions s JOIN chat_visitors v ON v.id=s.visitor_id WHERE s.token_hash=?",
        (token_hash_value,),
    ).fetchone()
    if row is None:
        return None, "SESSION_INVALID"
    if row["revoked_at"] is not None or int(row["expires_at"]) <= stamp:
        return None, "SESSION_INVALID"
    if row["visitor_disabled_at"] is not None:
        return None, "SESSION_INVALID"
    return row, None


def check_session_and_conversation(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    conversation_id: str,
    now: float | None = None,
    require_identity: bool = True,
) -> tuple[dict, dict]:
    stamp = now_ts(now)
    session, err = fetch_session_by_token(conn, token_hash_value, now=stamp)
    if session is None:
        raise ChatError(401, "SESSION_INVALID", "访客会话无效")
    conv = conn.execute(
        "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
    ).fetchone()
    if conv is None or conv["visitor_id"] != session["visitor_id"]:
        raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
    if require_identity:
        session_view = {
            "visitor_id": session["visitor_id"],
            "identity_level": session["identity_level"],
            "verified_subject_hash": session["verified_subject_hash"],
        }
        conv_view = _row_dict(conv)
        if not visitor_can_access(session_view, conv_view):
            raise ChatError(403, "IDENTITY_MISMATCH", "访客身份等级不匹配")
    return _row_dict(session), _row_dict(conv)


def fetch_visitor_session_info(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    now: float | None = None,
) -> dict | None:
    stamp = now_ts(now)
    session, _ = fetch_session_by_token(conn, token_hash_value, now=stamp)
    if session is None:
        return None
    active = conn.execute(
        "SELECT id FROM chat_conversations WHERE visitor_id=? AND status='open' ORDER BY updated_at DESC LIMIT 1",
        (session["visitor_id"],),
    ).fetchone()
    runtime = conn.execute("SELECT db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
    return {
        "session": _row_dict(session),
        "active_conversation_id": active["id"] if active else None,
        "db_epoch": runtime["db_epoch"] if runtime else "",
    }


def _rotate_identity_session_tx(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    old_session: Mapping[str, Any],
    previous_identity_level: str,
    new_identity_level: str,
    new_subject_hash: str,
    session_ttl_seconds: int,
    method: str,
    request_id: str | None = None,
    ip_hash: str | None = None,
    user_agent_hash: str | None = None,
    session_external_reference: str | None = None,
    conversation_customer_id: str | None = None,
    conversation_external_reference: str | None = None,
    challenge_id: str | None = None,
    audit_extra: dict | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    old_session = _row_dict(old_session)
    new_session_id = new_id("s_")
    raw_token = secrets.token_urlsafe(32)
    new_token_hash = hash_token(raw_token)
    csrf = secrets.token_urlsafe(32)
    expires_at = stamp + int(session_ttl_seconds)
    effective_ip_hash = ip_hash if ip_hash is not None else old_session.get("ip_hash")
    effective_ua_hash = (
        user_agent_hash
        if user_agent_hash is not None
        else old_session.get("user_agent_hash")
    )
    if session_external_reference is None:
        session_external_reference = old_session.get("external_reference")
    conn.execute(
        "INSERT INTO chat_sessions(id,visitor_id,token_hash,csrf_token,identity_level,"
        "verified_subject_hash,expires_at,created_at,last_seen_at,user_agent_hash,"
        "ip_hash,external_reference) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new_session_id,
            visitor_id,
            new_token_hash,
            csrf,
            new_identity_level,
            new_subject_hash,
            expires_at,
            stamp,
            stamp,
            effective_ua_hash,
            effective_ip_hash,
            session_external_reference,
        ),
    )
    revoked = conn.execute(
        "UPDATE chat_sessions SET revoked_at=? "
        "WHERE id=? AND visitor_id=? AND revoked_at IS NULL",
        (stamp, old_session["id"], visitor_id),
    )
    if revoked.rowcount != 1:
        raise ChatError(401, "SESSION_INVALID", "访客会话无效")

    open_convs = conn.execute(
        "SELECT * FROM chat_conversations WHERE visitor_id=? AND status='open'",
        (visitor_id,),
    ).fetchall()
    updated_convs: list[dict] = []
    old_subject_hash = old_session.get("verified_subject_hash")
    for conv in open_convs:
        conv_dict = _row_dict(conv)
        if not visitor_can_access(old_session, conv_dict):
            continue
        if old_subject_hash:
            conv_subject_hash = conv_dict.get("verified_subject_hash")
            if conv_subject_hash and not hmac.compare_digest(
                str(old_subject_hash), str(conv_subject_hash)
            ):
                continue
        assignments = [
            "session_id=?",
            "identity_level=?",
            "verified_subject_hash=?",
            "public_state_version=public_state_version+1",
            "version=version+1",
            "public_updated_at=?",
            "updated_at=?",
        ]
        params: list[Any] = [
            new_session_id,
            new_identity_level,
            new_subject_hash,
            stamp,
            stamp,
        ]
        if conversation_customer_id is not None:
            assignments.append("customer_id=?")
            params.append(conversation_customer_id)
        if conversation_external_reference is not None:
            assignments.append("external_reference=?")
            params.append(conversation_external_reference)
        params.append(conv["id"])
        conn.execute(
            f"UPDATE chat_conversations SET {', '.join(assignments)} WHERE id=?",
            tuple(params),
        )
        updated = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conv["id"],)
        ).fetchone()
        updated_convs.append(_row_dict(updated))

    for conv in updated_convs:
        payload = {
            "conversation_id": conv["id"],
            "identity_level": new_identity_level,
            "previous_identity_level": previous_identity_level,
            "method": method,
            "public_state_version": int(conv["public_state_version"]),
            **_conversation_event_state(conv),
        }
        if conv.get("customer_id") is not None:
            payload["customer_id"] = conv["customer_id"]
        if conv.get("external_reference") is not None:
            payload["external_reference"] = conv["external_reference"]
        insert_event(
            conn,
            "identity.updated",
            conversation_id=conv["id"],
            visibility="internal",
            actor_type="visitor",
            actor_id=visitor_id,
            payload=payload,
            now=stamp,
        )
    if not updated_convs:
        insert_event(
            conn,
            "identity.updated",
            conversation_id=None,
            visibility="internal",
            actor_type="visitor",
            actor_id=visitor_id,
            payload={
                "conversation_id": None,
                "identity_level": new_identity_level,
                "previous_identity_level": previous_identity_level,
                "method": method,
            },
            now=stamp,
        )

    active_conversation_id = updated_convs[0]["id"] if updated_convs else None
    audit_details = {
        "method": method,
        "identity_level": new_identity_level,
        "previous_identity_level": previous_identity_level,
    }
    if challenge_id:
        audit_details["challenge_id"] = challenge_id
    if audit_extra:
        audit_details.update(audit_extra)
    insert_audit(
        conn,
        actor_type="visitor",
        actor_id=visitor_id,
        action="visitor_identity_upgraded",
        target_type="visitor",
        target_id=visitor_id,
        conversation_id=active_conversation_id,
        details=audit_details,
        request_id=request_id,
        ip_hash=ip_hash,
        now=stamp,
    )
    return {
        "identity_level": new_identity_level,
        "csrf_token": csrf,
        "expires_at": expires_at,
        "rotated": True,
        "public_state_version": (
            int(updated_convs[0]["public_state_version"]) if updated_convs else 0
        ),
        "raw_token": raw_token,
        "token_hash": new_token_hash,
        "visitor_id": visitor_id,
        "session_id": new_session_id,
        "verified_subject_hash": new_subject_hash,
        "_identity_update": {
            "visitor_id": visitor_id,
            "old_session_id": old_session["id"],
            "old_token_hash": old_session["token_hash"],
            "conversation_id": active_conversation_id,
        },
    }


def create_email_challenge_tx(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    session_id: str,
    subject_hash: str,
    verification_token: str,
    expires_at: int,
    actor_type: str = "visitor",
    actor_id: str | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    """Invalidate prior unconsumed email challenges and insert a new one."""
    stamp = now_ts(now)
    if not isinstance(verification_token, str) or not verification_token:
        raise ValueError("verification_token_required")
    token_hash_value = hash_token(verification_token)
    challenge_id = new_id("ch_")

    def body():
        session = conn.execute(
            "SELECT s.id, s.visitor_id, s.revoked_at, s.expires_at, "
            "v.disabled_at AS visitor_disabled_at "
            "FROM chat_sessions s JOIN chat_visitors v ON v.id=s.visitor_id "
            "WHERE s.id=? AND s.visitor_id=?",
            (session_id, visitor_id),
        ).fetchone()
        if (
            session is None
            or session["revoked_at"] is not None
            or int(session["expires_at"]) <= stamp
            or session["visitor_disabled_at"] is not None
        ):
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        conn.execute(
            "UPDATE chat_identity_challenges SET consumed_at=? "
            "WHERE visitor_id=? AND session_id=? AND purpose='verify_email' "
            "AND consumed_at IS NULL",
            (stamp, visitor_id, session_id),
        )
        conn.execute(
            "INSERT INTO chat_identity_challenges(id,token_hash,purpose,visitor_id,"
            "session_id,subject_hash,expires_at,consumed_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,NULL,?)",
            (
                challenge_id,
                token_hash_value,
                "verify_email",
                visitor_id,
                session_id,
                subject_hash,
                int(expires_at),
                stamp,
            ),
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=actor_id or visitor_id,
            action="identity_email_challenge_created",
            target_type="identity_challenge",
            target_id=challenge_id,
            details={
                "purpose": "verify_email",
                "expires_at": int(expires_at),
                "subject_hash": subject_hash,
            },
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        return {
            "challenge_id": challenge_id,
            "purpose": "verify_email",
            "visitor_id": visitor_id,
            "session_id": session_id,
            "subject_hash": subject_hash,
            "expires_at": int(expires_at),
            "token_hash": token_hash_value,
        }

    return _run_tx(conn, body)


def verify_email_identity_tx(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    session_id: str,
    subject_hash: str,
    email: str,
    session_ttl_seconds: int,
    verification_token: str | None = None,
    token_hash_value: str | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    user_agent_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    if token_hash_value is None:
        if not isinstance(verification_token, str) or not verification_token:
            raise ChatError(403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败")
        token_hash_value = hash_token(verification_token)

    def body():
        challenge = conn.execute(
            "SELECT * FROM chat_identity_challenges "
            "WHERE token_hash=? AND purpose='verify_email' AND visitor_id=? "
            "AND session_id=? AND subject_hash=? AND consumed_at IS NULL "
            "AND expires_at > ? LIMIT 1",
            (token_hash_value, visitor_id, session_id, subject_hash, stamp),
        ).fetchone()
        if challenge is None:
            raise ChatError(403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败")
        consumed = conn.execute(
            "UPDATE chat_identity_challenges SET consumed_at=? "
            "WHERE id=? AND consumed_at IS NULL",
            (stamp, challenge["id"]),
        )
        if consumed.rowcount != 1:
            raise ChatError(403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败")
        old_session = conn.execute(
            "SELECT * FROM chat_sessions WHERE id=? AND visitor_id=? "
            "AND revoked_at IS NULL AND expires_at > ?",
            (session_id, visitor_id, stamp),
        ).fetchone()
        if old_session is None:
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        visitor = conn.execute(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        ).fetchone()
        if visitor is None or visitor["disabled_at"] is not None:
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        old_level = old_session["identity_level"]
        if old_level == "verified_shopify_customer":
            new_level = "verified_shopify_customer"
            new_subject = old_session["verified_subject_hash"]
            if not isinstance(new_subject, str) or not new_subject:
                raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        else:
            new_level = "verified_email"
            new_subject = subject_hash
        visitor_level = visitor["identity_level"]
        if IDENTITY_RANK.get(new_level, -1) > IDENTITY_RANK.get(visitor_level, -1):
            conn.execute(
                "UPDATE chat_visitors SET identity_level=?, email=?, "
                "email_verified_at=?, last_seen_at=? WHERE id=?",
                (new_level, email, stamp, stamp, visitor_id),
            )
        else:
            conn.execute(
                "UPDATE chat_visitors SET email=?, email_verified_at=?, "
                "last_seen_at=? WHERE id=?",
                (email, stamp, stamp, visitor_id),
            )
        session_external_reference = (
            old_session["external_reference"] or visitor["external_reference"]
        )
        return _rotate_identity_session_tx(
            conn,
            visitor_id=visitor_id,
            old_session=old_session,
            previous_identity_level=old_level,
            new_identity_level=new_level,
            new_subject_hash=new_subject,
            session_ttl_seconds=session_ttl_seconds,
            method="email",
            request_id=request_id,
            ip_hash=ip_hash,
            user_agent_hash=user_agent_hash,
            session_external_reference=session_external_reference,
            challenge_id=challenge["id"],
            audit_extra={"email": email},
            now=stamp,
        )

    return _run_tx(conn, body)


def verify_shopify_identity_tx(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    session_id: str,
    subject_hash: str,
    jti: str,
    shop: str,
    customer_id: str,
    session_ttl_seconds: int,
    email: str | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    user_agent_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    jti_token_hash = hash_token(f"shopify_jti:{jti}")
    challenge_id = new_id("ch_")
    external_reference = f"shopify:{shop}:{customer_id}"

    def body():
        old_session = conn.execute(
            "SELECT * FROM chat_sessions WHERE id=? AND visitor_id=? "
            "AND revoked_at IS NULL AND expires_at > ?",
            (session_id, visitor_id, stamp),
        ).fetchone()
        if old_session is None:
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        visitor = conn.execute(
            "SELECT * FROM chat_visitors WHERE id=?", (visitor_id,)
        ).fetchone()
        if visitor is None or visitor["disabled_at"] is not None:
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        try:
            conn.execute(
                "INSERT INTO chat_identity_challenges(id,token_hash,purpose,visitor_id,"
                "session_id,subject_hash,expires_at,consumed_at,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    challenge_id,
                    jti_token_hash,
                    "verify_shopify_customer",
                    visitor_id,
                    session_id,
                    subject_hash,
                    stamp + 300,
                    stamp,
                    stamp,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ChatError(
                403, "IDENTITY_VERIFICATION_FAILED", "身份验证失败"
            ) from exc
        previous_level = visitor["identity_level"]
        if email:
            conn.execute(
                "UPDATE chat_visitors SET identity_level='verified_shopify_customer', "
                "shopify_customer_id=?, customer_id=?, external_reference=?, "
                "email=?, email_verified_at=?, last_seen_at=? WHERE id=?",
                (
                    customer_id,
                    customer_id,
                    external_reference,
                    email,
                    stamp,
                    stamp,
                    visitor_id,
                ),
            )
        else:
            conn.execute(
                "UPDATE chat_visitors SET identity_level='verified_shopify_customer', "
                "shopify_customer_id=?, customer_id=?, external_reference=?, "
                "last_seen_at=? WHERE id=?",
                (
                    customer_id,
                    customer_id,
                    external_reference,
                    stamp,
                    visitor_id,
                ),
            )
        return _rotate_identity_session_tx(
            conn,
            visitor_id=visitor_id,
            old_session=old_session,
            previous_identity_level=previous_level,
            new_identity_level="verified_shopify_customer",
            new_subject_hash=subject_hash,
            session_ttl_seconds=session_ttl_seconds,
            method="shopify_customer",
            request_id=request_id,
            ip_hash=ip_hash,
            user_agent_hash=user_agent_hash,
            session_external_reference=external_reference,
            conversation_customer_id=customer_id,
            conversation_external_reference=external_reference,
            challenge_id=challenge_id,
            audit_extra={
                "shop": shop,
                "customer_id": customer_id,
                "external_reference": external_reference,
            },
            now=stamp,
        )

    return _run_tx(conn, body)


def create_conversation_tx(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    session_id: str,
    client_request_id: str | None,
    identity_level: str = "anonymous",
    verified_subject_hash: str | None = None,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
    request_id: str | None = None,
) -> dict:
    stamp = now_ts(now)

    def body():
        if pre_sql_check:
            pre_sql_check()
        runtime = conn.execute("SELECT db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
        db_epoch = runtime["db_epoch"] if runtime else ""
        if client_request_id:
            existing = conn.execute(
                "SELECT * FROM chat_conversations WHERE visitor_id=? AND created_request_id=? LIMIT 1",
                (visitor_id, client_request_id),
            ).fetchone()
            if existing:
                return {
                    "conversation": _row_dict(existing),
                    "created": False,
                    "replayed": True,
                    "db_epoch": db_epoch,
                    "wake_visitor": False,
                    "wake_agent": False,
                }
        existing_open = conn.execute(
            "SELECT * FROM chat_conversations WHERE visitor_id=? AND status='open' LIMIT 1",
            (visitor_id,),
        ).fetchone()
        if existing_open:
            return {
                "conversation": _row_dict(existing_open),
                "created": False,
                "replayed": False,
                "db_epoch": db_epoch,
                "wake_visitor": False,
                "wake_agent": False,
            }
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv_id = new_id("c_")
        conn.execute(
            "INSERT INTO chat_conversations(id,visitor_id,session_id,channel,status,identity_level,verified_subject_hash,created_request_id,version,next_seq,last_message_seq,next_public_seq,last_public_seq,public_state_version,last_message_preview,last_public_preview,last_message_visibility,public_updated_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,0,1,0,1,0,1,'','',NULL,?,?,?)",
            (
                conv_id,
                visitor_id,
                session_id,
                "online_chat",
                "open",
                identity_level,
                verified_subject_hash,
                client_request_id,
                stamp,
                stamp,
                stamp,
            ),
        )
        conv = conn.execute("SELECT * FROM chat_conversations WHERE id=?", (conv_id,)).fetchone()
        event_id = insert_event(
            conn,
            "conversation.created",
            conversation_id=conv_id,
            visibility="public",
            actor_type="visitor",
            actor_id=visitor_id,
            payload={
                "conversation_id": conv_id,
                "status": "open",
                "identity_level": identity_level,
                "conversation": agent_conversation(conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type="visitor",
            actor_id=visitor_id,
            action="conversation.created",
            target_type="conversation",
            target_id=conv_id,
            conversation_id=conv_id,
            details={"created_request_id": client_request_id},
            request_id=request_id,
            now=stamp,
        )
        return {
            "conversation": _row_dict(conv),
            "created": True,
            "replayed": False,
            "db_epoch": db_epoch,
            "event_id": event_id,
            "wake_visitor": True,
            "wake_agent": True,
        }

    return _run_tx(conn, body)


def visitor_send_message_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    visitor_id: str,
    session_id: str,
    client_msg_id: str,
    body: str,
    attachment_ids: list[str] | tuple[str, ...] = (),
    max_attachments: int = 5,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        client_msg_id_clean = validate_client_msg_id(client_msg_id)
        normalized_ids = _normalize_attachment_ids(
            attachment_ids, max_attachments=max_attachments
        )
        body_clean: str | None = None
        if not normalized_ids:
            body_clean = validate_body(body, "visitor")
        elif not isinstance(body, str):
            raise ChatError(422, "MESSAGE_BODY_INVALID", "消息正文必须为字符串")
        session = conn.execute(
            "SELECT * FROM chat_sessions WHERE id=? AND visitor_id=?",
            (session_id, visitor_id),
        ).fetchone()
        if (
            session is None
            or session["revoked_at"] is not None
            or int(session["expires_at"]) <= stamp
        ):
            raise ChatError(401, "SESSION_INVALID", "访客会话无效")
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=? AND visitor_id=?",
            (conversation_id, visitor_id),
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if not visitor_can_access(_row_dict(session), _row_dict(conv)):
            raise ChatError(403, "IDENTITY_MISMATCH", "访客身份等级不匹配")
        attachment_rows: list[sqlite3.Row] = []
        if normalized_ids:
            if "\x00" in body:
                raise ChatError(422, "MESSAGE_BODY_INVALID", "消息正文不能包含 NUL")
            try:
                attachment_rows = _load_attachment_rows(
                    conn,
                    normalized_ids,
                    conversation_id=conversation_id,
                    uploader_type="visitor",
                    uploader_id=visitor_id,
                )
            except ChatError as exc:
                if exc.code == "ATTACHMENT_NOT_FOUND":
                    existing_conflict = conn.execute(
                        "SELECT id FROM chat_messages WHERE sender_type='visitor' "
                        "AND sender_id=? AND client_msg_id=? LIMIT 1",
                        (visitor_id, client_msg_id_clean),
                    ).fetchone()
                    if existing_conflict is not None:
                        raise ChatError(
                            409,
                            "CLIENT_MSG_ID_CONFLICT",
                            "client_msg_id 已被不同内容使用",
                        ) from exc
                raise
            if _body_is_blank(body):
                body_clean = validate_body(
                    f"[Attachment] {attachment_rows[0]['filename']}", "visitor"
                )
            else:
                body_clean = validate_body(body, "visitor")
        assert body_clean is not None
        msg_hash = client_msg_hash(
            conversation_id, "public", body_clean, normalized_ids
        )
        existing = conn.execute(
            "SELECT * FROM chat_messages WHERE sender_type='visitor' AND sender_id=? AND client_msg_id=? LIMIT 1",
            (visitor_id, client_msg_id_clean),
        ).fetchone()
        if existing is not None:
            if (
                existing["client_msg_hash"] == msg_hash
                and existing["conversation_id"] == conversation_id
                and existing["visibility"] == "public"
            ):
                existing_attachments = _attachments_for_message(
                    conn, existing["id"], public_only=True
                )
                msg = agent_message(existing, existing_attachments)
                return {
                    "message": msg,
                    "public_message": public_message(existing, existing_attachments),
                    "duplicate": True,
                    "conversation_version": int(conv["version"]),
                    "wake_visitor": False,
                    "wake_agent": False,
                }
            raise ChatError(409, "CLIENT_MSG_ID_CONFLICT", "client_msg_id 已被不同内容使用")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        if normalized_ids:
            _validate_attachments_bindable(attachment_rows, visibility="public")
        seq = int(conv["next_seq"])
        public_seq = int(conv["next_public_seq"])
        msg_id = new_id("m_")
        preview = preview_text(body_clean)
        conn.execute(
            "INSERT INTO chat_messages(id,conversation_id,seq,public_seq,sender_type,sender_id,client_msg_id,client_msg_hash,visibility,body,channel,identity_level,delivery_state,metadata_json,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                msg_id,
                conversation_id,
                seq,
                public_seq,
                "visitor",
                visitor_id,
                client_msg_id_clean,
                msg_hash,
                "public",
                body_clean,
                conv["channel"] or "online_chat",
                conv["identity_level"],
                "committed",
                "{}",
                stamp,
                stamp,
            ),
        )
        conn.execute(
            "UPDATE chat_conversations SET next_seq=?, next_public_seq=?, last_message_seq=?, last_public_seq=?, "
            "last_public_preview=?, last_message_preview=?, last_message_visibility='public', "
            "last_visitor_message_at=?, waiting_since=COALESCE(waiting_since, ?), public_updated_at=?, "
            "version=version+1, updated_at=? WHERE id=?",
            (
                seq + 1,
                public_seq + 1,
                seq,
                public_seq,
                preview,
                preview,
                stamp,
                stamp,
                stamp,
                stamp,
                conversation_id,
            ),
        )
        if normalized_ids:
            _bind_attachments_to_message(
                conn,
                attachment_rows,
                message_id=msg_id,
                visibility="public",
            )
        msg_row = conn.execute("SELECT * FROM chat_messages WHERE id=?", (msg_id,)).fetchone()
        message_attachments = _attachments_for_message(
            conn, msg_id, public_only=True
        )
        msg = agent_message(msg_row, message_attachments)
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "message.created",
            conversation_id=conversation_id,
            message_id=msg_id,
            visibility="public",
            actor_type="visitor",
            actor_id=visitor_id,
            payload=_event_message_payload(msg, conversation_id, "public", updated_conv),
            now=stamp,
        )
        conn.execute(
            "INSERT INTO chat_read_states(conversation_id,reader_type,reader_id,last_read_seq,last_read_event_id,updated_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(conversation_id,reader_type,reader_id) DO UPDATE SET "
            "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), "
            "last_read_event_id=MAX(last_read_event_id,excluded.last_read_event_id), "
            "updated_at=excluded.updated_at",
            (conversation_id, "visitor", visitor_id, public_seq, event_id, stamp),
        )
        insert_audit(
            conn,
            actor_type="visitor",
            actor_id=visitor_id,
            action="message.created",
            target_type="message",
            target_id=msg_id,
            conversation_id=conversation_id,
            details={
                "seq": seq,
                "public_seq": public_seq,
                "client_msg_id": client_msg_id_clean,
                "attachment_ids": normalized_ids,
            },
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        return {
            "message": msg,
            "public_message": public_message(msg_row, message_attachments),
            "duplicate": False,
            "conversation_version": int(conv["version"]) + 1,
            "event_id": event_id,
            "public_seq": public_seq,
            "wake_visitor": True,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def agent_send_message_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    agent_id: str,
    agent_username: str | None,
    client_msg_id: str,
    body: str,
    visibility: str,
    expected_version: int,
    attachment_ids: list[str] | tuple[str, ...] = (),
    max_attachments: int = 5,
    actor_type: str = "agent",
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        client_msg_id_clean = validate_client_msg_id(client_msg_id)
        normalized_ids = _normalize_attachment_ids(
            attachment_ids, max_attachments=max_attachments
        )
        body_clean: str | None = None
        if not normalized_ids:
            body_clean = validate_body(body, "agent")
        elif not isinstance(body, str):
            raise ChatError(422, "MESSAGE_BODY_INVALID", "消息正文必须为字符串")
        if visibility not in ("public", "internal"):
            raise ChatError(422, "VALIDATION_ERROR", "visibility 必须为 public 或 internal")
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        attachment_rows: list[sqlite3.Row] = []
        if normalized_ids:
            if "\x00" in body:
                raise ChatError(422, "MESSAGE_BODY_INVALID", "消息正文不能包含 NUL")
            try:
                attachment_rows = _load_attachment_rows(
                    conn,
                    normalized_ids,
                    conversation_id=conversation_id,
                    uploader_type="agent",
                    uploader_id=agent_id,
                )
            except ChatError as exc:
                if exc.code == "ATTACHMENT_NOT_FOUND":
                    existing_conflict = conn.execute(
                        "SELECT id FROM chat_messages WHERE sender_type='agent' "
                        "AND sender_id=? AND client_msg_id=? LIMIT 1",
                        (agent_id, client_msg_id_clean),
                    ).fetchone()
                    if existing_conflict is not None:
                        raise ChatError(
                            409,
                            "CLIENT_MSG_ID_CONFLICT",
                            "client_msg_id 已被不同内容使用",
                        ) from exc
                raise
            if _body_is_blank(body):
                body_clean = validate_body(
                    f"[Attachment] {attachment_rows[0]['filename']}", "agent"
                )
            else:
                body_clean = validate_body(body, "agent")
        assert body_clean is not None
        # Priority #2: idempotency before state/storage/closed/assignment/version.
        msg_hash = client_msg_hash(
            conversation_id, visibility, body_clean, normalized_ids
        )
        existing = conn.execute(
            "SELECT * FROM chat_messages WHERE sender_type='agent' AND sender_id=? AND client_msg_id=? LIMIT 1",
            (agent_id, client_msg_id_clean),
        ).fetchone()
        if existing is not None:
            if (
                existing["client_msg_hash"] == msg_hash
                and existing["conversation_id"] == conversation_id
                and existing["visibility"] == visibility
            ):
                existing_attachments = _attachments_for_message(
                    conn, existing["id"]
                )
                msg = agent_message(existing, existing_attachments)
                return {
                    "message": msg,
                    "duplicate": True,
                    "conversation_version": int(conv["version"]),
                    "delivered_to_visitor": visibility == "public",
                    "assignment": assignment_dict(active_assignment(conn, conversation_id)),
                    "wake_visitor": False,
                    "wake_agent": False,
                }
            raise ChatError(409, "CLIENT_MSG_ID_CONFLICT", "client_msg_id 已被不同内容使用")
        # Priority #3: effective state and storage guard.
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        # Priority #4: closed conversation (public and internal alike).
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        # Priority #5: public assignment conflict before version conflict.
        if (
            visibility == "public"
            and conv["assigned_agent_id"] is not None
            and conv["assigned_agent_id"] != agent_id
        ):
            raise ChatError(
                409,
                "ASSIGNMENT_CONFLICT",
                "会话已由其他客服认领，请先转交",
                extra={"assigned_agent_id": conv["assigned_agent_id"]},
            )
        # Priority #6: optimistic version check.
        if int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化，请刷新后重试",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        if normalized_ids:
            _validate_attachments_bindable(
                attachment_rows, visibility=visibility
            )
        seq = int(conv["next_seq"])
        if visibility == "public":
            public_seq = int(conv["next_public_seq"])
            auto_claimed = False
            if conv["assigned_agent_id"] is None:
                auto_claimed = True
                assign_id = new_id("a_")
                conn.execute(
                    "INSERT INTO chat_assignments(id,conversation_id,agent_id,agent_username,assignment_type,assigned_by,status,reason,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        assign_id,
                        conversation_id,
                        agent_id,
                        agent_username,
                        "claim",
                        agent_id,
                        "active",
                        "",
                        stamp,
                    ),
                )
                conn.execute(
                    "UPDATE chat_conversations SET assigned_agent_id=?, assigned_agent_username=? WHERE id=?",
                    (agent_id, agent_username, conversation_id),
                )
            msg_id = new_id("m_")
            preview = preview_text(body_clean)
            conn.execute(
                "INSERT INTO chat_messages(id,conversation_id,seq,public_seq,sender_type,sender_id,client_msg_id,client_msg_hash,visibility,body,channel,identity_level,delivery_state,metadata_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    msg_id,
                    conversation_id,
                    seq,
                    public_seq,
                    "agent",
                    agent_id,
                    client_msg_id_clean,
                    msg_hash,
                    "public",
                    body_clean,
                    conv["channel"] or "online_chat",
                    conv["identity_level"],
                    "committed",
                    "{}",
                    stamp,
                    stamp,
                ),
            )
            conn.execute(
                "UPDATE chat_conversations SET next_seq=?, next_public_seq=?, last_message_seq=?, last_public_seq=?, "
                "last_public_preview=?, last_message_preview=?, last_message_visibility='public', "
                "last_agent_message_at=?, waiting_since=NULL, public_updated_at=?, version=version+1, updated_at=? "
                "WHERE id=?",
                (
                    seq + 1,
                    public_seq + 1,
                    seq,
                    public_seq,
                    preview,
                    preview,
                    stamp,
                    stamp,
                    stamp,
                    conversation_id,
                ),
            )
            if normalized_ids:
                _bind_attachments_to_message(
                    conn,
                    attachment_rows,
                    message_id=msg_id,
                    visibility="public",
                )
            msg_row = conn.execute("SELECT * FROM chat_messages WHERE id=?", (msg_id,)).fetchone()
            message_attachments = _attachments_for_message(conn, msg_id)
            msg = agent_message(msg_row, message_attachments)
            updated_conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if auto_claimed:
                insert_event(
                    conn,
                    "conversation.assigned",
                    conversation_id=conversation_id,
                    visibility="public",
                    actor_type=actor_type,
                    actor_id=agent_id,
                    payload={
                        "conversation_id": conversation_id,
                        "agent_id": agent_id,
                        "agent_username": agent_username,
                        "assignment_type": "claim",
                        "previous_agent_id": None,
                        **_conversation_event_state(updated_conv),
                    },
                    now=stamp,
                )
            event_id = insert_event(
                conn,
                "message.created",
                conversation_id=conversation_id,
                message_id=msg_id,
                visibility="public",
                actor_type=actor_type,
                actor_id=agent_id,
                payload=_event_message_payload(
                    msg, conversation_id, "public", updated_conv
                ),
                now=stamp,
            )
            assign = active_assignment(conn, conversation_id)
            delivered = True
            # public message clears waiting_since; no change to read states
        else:
            public_seq = None
            auto_claimed = False
            msg_id = new_id("m_")
            preview = preview_text(body_clean)
            conn.execute(
                "INSERT INTO chat_messages(id,conversation_id,seq,public_seq,sender_type,sender_id,client_msg_id,client_msg_hash,visibility,body,channel,identity_level,delivery_state,metadata_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    msg_id,
                    conversation_id,
                    seq,
                    None,
                    "agent",
                    agent_id,
                    client_msg_id_clean,
                    msg_hash,
                    "internal",
                    body_clean,
                    conv["channel"] or "online_chat",
                    conv["identity_level"],
                    "committed",
                    "{}",
                    stamp,
                    stamp,
                ),
            )
            # Internal note must not alter assignment/waiting/public fields.
            conn.execute(
                "UPDATE chat_conversations SET next_seq=?, last_message_seq=?, last_message_preview=?, "
                "last_message_visibility='internal', version=version+1, updated_at=? WHERE id=?",
                (seq + 1, seq, preview, stamp, conversation_id),
            )
            if normalized_ids:
                _bind_attachments_to_message(
                    conn,
                    attachment_rows,
                    message_id=msg_id,
                    visibility="internal",
                )
            msg_row = conn.execute("SELECT * FROM chat_messages WHERE id=?", (msg_id,)).fetchone()
            message_attachments = _attachments_for_message(conn, msg_id)
            msg = agent_message(msg_row, message_attachments)
            updated_conv = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            event_id = insert_event(
                conn,
                "message.created",
                conversation_id=conversation_id,
                message_id=msg_id,
                visibility="internal",
                actor_type=actor_type,
                actor_id=agent_id,
                payload=_event_message_payload(
                    msg, conversation_id, "internal", updated_conv
                ),
                now=stamp,
            )
            assign = assignment_dict(active_assignment(conn, conversation_id))
            delivered = False
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=agent_id,
            action="message.created",
            target_type="message",
            target_id=msg_id,
            conversation_id=conversation_id,
            details={
                "seq": seq,
                "public_seq": public_seq,
                "visibility": visibility,
                "client_msg_id": client_msg_id_clean,
                "auto_claimed": auto_claimed,
                "attachment_ids": normalized_ids,
            },
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        return {
            "message": msg,
            "duplicate": False,
            "conversation_version": int(conv["version"]) + 1,
            "delivered_to_visitor": delivered,
            "assignment": assignment_dict(assign) if not isinstance(assign, dict) else assign,
            "event_id": event_id,
            "seq": seq,
            "public_seq": public_seq,
            "auto_claimed": auto_claimed,
            "wake_visitor": visibility == "public",
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def close_conversation_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    actor_type: str,
    actor_id: str,
    expected_version: int | None = None,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    request_id: str | None = None,
    ip_hash: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] == "closed":
            return {
                "id": conversation_id,
                "status": "closed",
                "closed_at": conv["closed_at"],
                "public_updated_at": conv["public_updated_at"],
                "public_state_version": int(conv["public_state_version"]),
                "conversation_version": int(conv["version"]),
                "idempotent": True,
                "wake_visitor": False,
                "wake_agent": False,
            }
        if expected_version is not None and int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        conn.execute(
            "UPDATE chat_assignments SET status='released', released_at=?, released_by=? "
            "WHERE conversation_id=? AND status='active'",
            (stamp, actor_id, conversation_id),
        )
        new_state_ver = int(conv["public_state_version"]) + 1
        new_version = int(conv["version"]) + 1
        conn.execute(
            "UPDATE chat_conversations SET status='closed', closed_at=?, closed_by=?, "
            "assigned_agent_id=NULL, assigned_agent_username=NULL, waiting_since=NULL, "
            "version=?, updated_at=?, public_updated_at=?, public_state_version=? WHERE id=?",
            (
                stamp,
                actor_id,
                new_version,
                stamp,
                stamp,
                new_state_ver,
                conversation_id,
            ),
        )
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "conversation.status_changed",
            conversation_id=conversation_id,
            visibility="public",
            actor_type=actor_type,
            actor_id=actor_id,
            payload={
                "conversation_id": conversation_id,
                "status": "closed",
                "closed_at": stamp,
                "public_updated_at": stamp,
                "public_state_version": new_state_ver,
                "conversation_version": new_version,
                **_conversation_event_state(updated_conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=actor_id,
            action="conversation.closed",
            target_type="conversation",
            target_id=conversation_id,
            conversation_id=conversation_id,
            details={"public_state_version": new_state_ver, "conversation_version": new_version},
            request_id=request_id,
            ip_hash=ip_hash,
            now=stamp,
        )
        return {
            "id": conversation_id,
            "status": "closed",
            "closed_at": stamp,
            "public_updated_at": stamp,
            "public_state_version": new_state_ver,
            "conversation_version": new_version,
            "idempotent": False,
            "event_id": event_id,
            "wake_visitor": True,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def reopen_conversation_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    actor_type: str,
    actor_id: str,
    expected_version: int | None = None,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    request_id: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "closed":
            raise ChatError(409, "CONVERSATION_NOT_CLOSED", "会话尚未关闭")
        other = conn.execute(
            "SELECT id FROM chat_conversations WHERE visitor_id=? AND status='open' AND id<>? LIMIT 1",
            (conv["visitor_id"], conversation_id),
        ).fetchone()
        if other is not None:
            raise ChatError(409, "ACTIVE_CONVERSATION_EXISTS", "该访客已有新的进行中会话")
        if expected_version is not None and int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        new_state_ver = int(conv["public_state_version"]) + 1
        new_version = int(conv["version"]) + 1
        conn.execute(
            "UPDATE chat_conversations SET status='open', closed_at=NULL, closed_by=NULL, "
            "assigned_agent_id=NULL, assigned_agent_username=NULL, waiting_since=NULL, "
            "public_updated_at=?, public_state_version=?, version=?, updated_at=? WHERE id=?",
            (stamp, new_state_ver, new_version, stamp, conversation_id),
        )
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "conversation.status_changed",
            conversation_id=conversation_id,
            visibility="public",
            actor_type=actor_type,
            actor_id=actor_id,
            payload={
                "conversation_id": conversation_id,
                "status": "open",
                "public_updated_at": stamp,
                "public_state_version": new_state_ver,
                "conversation_version": new_version,
                **_conversation_event_state(updated_conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=actor_id,
            action="conversation.reopened",
            target_type="conversation",
            target_id=conversation_id,
            conversation_id=conversation_id,
            details={"public_state_version": new_state_ver, "conversation_version": new_version},
            request_id=request_id,
            now=stamp,
        )
        return {
            "id": conversation_id,
            "status": "open",
            "closed_at": None,
            "public_updated_at": stamp,
            "public_state_version": new_state_ver,
            "conversation_version": new_version,
            "idempotent": False,
            "event_id": event_id,
            "wake_visitor": True,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def claim_conversation_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    agent_id: str,
    agent_username: str | None,
    expected_version: int | None = None,
    actor_type: str = "agent",
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    request_id: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        assigned = conv["assigned_agent_id"]
        if assigned is not None and assigned != agent_id:
            raise ChatError(
                409,
                "ASSIGNMENT_CONFLICT",
                "会话已由其他客服认领",
                extra={"assigned_agent_id": assigned},
            )
        if assigned == agent_id:
            return {
                "assignment": assignment_dict(active_assignment(conn, conversation_id)),
                "conversation_version": int(conv["version"]),
                "idempotent": True,
                "wake_visitor": False,
                "wake_agent": False,
            }
        if expected_version is not None and int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        assign_id = new_id("a_")
        conn.execute(
            "INSERT INTO chat_assignments(id,conversation_id,agent_id,agent_username,assignment_type,assigned_by,status,reason,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                assign_id,
                conversation_id,
                agent_id,
                agent_username,
                "claim",
                agent_id,
                "active",
                "",
                stamp,
            ),
        )
        new_version = int(conv["version"]) + 1
        conn.execute(
            "UPDATE chat_conversations SET assigned_agent_id=?, assigned_agent_username=?, version=?, updated_at=? WHERE id=?",
            (agent_id, agent_username, new_version, stamp, conversation_id),
        )
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "conversation.assigned",
            conversation_id=conversation_id,
            visibility="public",
            actor_type=actor_type,
            actor_id=agent_id,
            payload={
                "conversation_id": conversation_id,
                "agent_id": agent_id,
                "agent_username": agent_username,
                "assignment_type": "claim",
                "previous_agent_id": None,
                **_conversation_event_state(updated_conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=agent_id,
            action="conversation.claimed",
            target_type="conversation",
            target_id=conversation_id,
            conversation_id=conversation_id,
            details={"agent_id": agent_id},
            request_id=request_id,
            now=stamp,
        )
        return {
            "assignment": assignment_dict(conn.execute("SELECT * FROM chat_assignments WHERE id=?", (assign_id,)).fetchone()),
            "conversation_version": new_version,
            "idempotent": False,
            "event_id": event_id,
            "wake_visitor": False,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def transfer_conversation_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    actor_id: str,
    actor_role: str,
    to_agent_id: str,
    to_agent_username: str | None,
    expected_version: int,
    reason: str = "",
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    request_id: str | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    actor_type = "admin" if actor_role == "admin" else "agent"

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        previous_agent_id = conv["assigned_agent_id"]
        if previous_agent_id != actor_id and actor_role != "admin":
            raise ChatError(403, "FORBIDDEN", "仅当前认领人或管理员可转交")
        if int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        if pre_sql_check:
            pre_sql_check()
        conn.execute(
            "UPDATE chat_assignments SET status='superseded', released_at=?, released_by=? "
            "WHERE conversation_id=? AND status='active'",
            (stamp, actor_id, conversation_id),
        )
        assign_id = new_id("a_")
        conn.execute(
            "INSERT INTO chat_assignments(id,conversation_id,agent_id,agent_username,assignment_type,assigned_by,status,reason,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                assign_id,
                conversation_id,
                to_agent_id,
                to_agent_username,
                "transfer",
                actor_id,
                "active",
                reason or "",
                stamp,
            ),
        )
        new_version = int(conv["version"]) + 1
        conn.execute(
            "UPDATE chat_conversations SET assigned_agent_id=?, assigned_agent_username=?, version=?, updated_at=? WHERE id=?",
            (to_agent_id, to_agent_username, new_version, stamp, conversation_id),
        )
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "conversation.assigned",
            conversation_id=conversation_id,
            visibility="public",
            actor_type=actor_type,
            actor_id=actor_id,
            payload={
                "conversation_id": conversation_id,
                "agent_id": to_agent_id,
                "agent_username": to_agent_username,
                "assignment_type": "transfer",
                "previous_agent_id": previous_agent_id,
                "reason": reason or "",
                **_conversation_event_state(updated_conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=actor_id,
            action="conversation.transferred",
            target_type="conversation",
            target_id=conversation_id,
            conversation_id=conversation_id,
            details={
                "from_agent_id": previous_agent_id,
                "to_agent_id": to_agent_id,
                "reason": reason or "",
            },
            request_id=request_id,
            now=stamp,
        )
        return {
            "assignment": assignment_dict(conn.execute("SELECT * FROM chat_assignments WHERE id=?", (assign_id,)).fetchone()),
            "conversation_version": new_version,
            "previous_agent_id": previous_agent_id,
            "event_id": event_id,
            "wake_visitor": False,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def release_conversation_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    actor_id: str,
    actor_role: str,
    expected_version: int | None = None,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    request_id: str | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    actor_type = "admin" if actor_role == "admin" else "agent"

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        if conv["status"] != "open":
            raise ChatError(409, "CONVERSATION_CLOSED", "会话已关闭")
        assigned = conv["assigned_agent_id"]
        if assigned is not None and assigned != actor_id and actor_role != "admin":
            raise ChatError(403, "FORBIDDEN", "仅当前认领人或管理员可释放")
        if expected_version is not None and int(conv["version"]) != int(expected_version):
            raise ChatError(
                409,
                "CONVERSATION_VERSION_CONFLICT",
                "会话版本已变化",
                extra={
                    "conversation_version": int(conv["version"]),
                    "last_message_seq": int(conv["last_message_seq"]),
                    "last_public_seq": int(conv["last_public_seq"]),
                },
            )
        if assigned is None:
            return {
                "status": "open",
                "conversation_version": int(conv["version"]),
                "idempotent": True,
                "wake_visitor": False,
                "wake_agent": False,
            }
        conn.execute(
            "UPDATE chat_assignments SET status='released', released_at=?, released_by=? "
            "WHERE conversation_id=? AND status='active'",
            (stamp, actor_id, conversation_id),
        )
        new_version = int(conv["version"]) + 1
        conn.execute(
            "UPDATE chat_conversations SET assigned_agent_id=NULL, assigned_agent_username=NULL, version=?, updated_at=? WHERE id=?",
            (new_version, stamp, conversation_id),
        )
        updated_conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        event_id = insert_event(
            conn,
            "conversation.released",
            conversation_id=conversation_id,
            visibility="public",
            actor_type=actor_type,
            actor_id=actor_id,
            payload={
                "conversation_id": conversation_id,
                "previous_agent_id": assigned,
                "agent_id": None,
                **_conversation_event_state(updated_conv),
            },
            now=stamp,
        )
        insert_audit(
            conn,
            actor_type=actor_type,
            actor_id=actor_id,
            action="conversation.released",
            target_type="conversation",
            target_id=conversation_id,
            conversation_id=conversation_id,
            details={"previous_agent_id": assigned},
            request_id=request_id,
            now=stamp,
        )
        return {
            "status": "open",
            "conversation_version": new_version,
            "idempotent": False,
            "event_id": event_id,
            "wake_visitor": False,
            "wake_agent": True,
        }

    return _run_tx(conn, inner)


def update_visitor_read_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    visitor_id: str,
    last_public_seq: int,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        try:
            requested = int(last_public_seq)
        except (TypeError, ValueError):
            raise ChatError(400, "INVALID_READ_POSITION", "已读位置非法")
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=? AND visitor_id=?",
            (conversation_id, visitor_id),
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        last_public = int(conv["last_public_seq"])
        if requested < 0 or requested > last_public:
            raise ChatError(400, "INVALID_READ_POSITION", "已读位置超出范围")
        existing = conn.execute(
            "SELECT last_read_seq FROM chat_read_states WHERE conversation_id=? AND reader_type='visitor' AND reader_id=?",
            (conversation_id, visitor_id),
        ).fetchone()
        new_value = max(int(existing["last_read_seq"]) if existing else 0, requested)
        conn.execute(
            "INSERT INTO chat_read_states(conversation_id,reader_type,reader_id,last_read_seq,last_read_event_id,updated_at) "
            "VALUES (?,?,?,?,0,?) ON CONFLICT(conversation_id,reader_type,reader_id) DO UPDATE SET "
            "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), updated_at=excluded.updated_at",
            (conversation_id, "visitor", visitor_id, new_value, stamp),
        )
        return {
            "last_read_public_seq": new_value,
            "last_public_seq": last_public,
            "wake_visitor": False,
            "wake_agent": False,
        }

    return _run_tx(conn, inner)


def dynamic_unread_count(conn: sqlite3.Connection, conversation_id: str, agent_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM chat_messages "
        "WHERE conversation_id=? AND sender_type='visitor' AND visibility='public' "
        "AND seq > COALESCE((SELECT last_read_seq FROM chat_read_states "
        "WHERE conversation_id=? AND reader_type='agent' AND reader_id=?),0)",
        (conversation_id, conversation_id, agent_id),
    ).fetchone()
    return int(row["c"]) if row else 0


def update_agent_read_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    agent_id: str,
    last_read_seq: int,
    runtime_state: str | None = None,
    storage_state: str | None = None,
    state_guard: Callable[[], None] | None = None,
    storage_guard: Callable[[], None] | None = None,
    pre_sql_check: Callable[[], None] | None = None,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)

    def inner():
        if pre_sql_check:
            pre_sql_check()
        _state_guards(
            runtime_state=runtime_state,
            storage_state=storage_state,
            state_guard=state_guard,
            storage_guard=storage_guard,
        )
        try:
            requested = int(last_read_seq)
        except (TypeError, ValueError):
            raise ChatError(400, "INVALID_READ_POSITION", "已读位置非法")
        conv = conn.execute(
            "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
        last_seq = int(conv["last_message_seq"])
        if requested < 0 or requested > last_seq:
            raise ChatError(400, "INVALID_READ_POSITION", "已读位置超出范围")
        existing = conn.execute(
            "SELECT last_read_seq FROM chat_read_states WHERE conversation_id=? AND reader_type='agent' AND reader_id=?",
            (conversation_id, agent_id),
        ).fetchone()
        new_value = max(int(existing["last_read_seq"]) if existing else 0, requested)
        conn.execute(
            "INSERT INTO chat_read_states(conversation_id,reader_type,reader_id,last_read_seq,last_read_event_id,updated_at) "
            "VALUES (?,?,?,?,0,?) ON CONFLICT(conversation_id,reader_type,reader_id) DO UPDATE SET "
            "last_read_seq=MAX(last_read_seq,excluded.last_read_seq), updated_at=excluded.updated_at",
            (conversation_id, "agent", agent_id, new_value, stamp),
        )
        unread = 0 if conv["status"] != "open" else dynamic_unread_count(conn, conversation_id, agent_id)
        return {
            "last_read_seq": new_value,
            "unread_count": unread,
            "wake_visitor": False,
            "wake_agent": False,
        }

    return _run_tx(conn, inner)


# ---------------------------------------------------------------------------
# Read queries (each called inside one short read transaction)
# ---------------------------------------------------------------------------


def fetch_visitor_snapshot(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    conversation_id: str,
    snapshot_public_seq: int | None = None,
    before_public_seq: int | None = None,
    limit: int = 50,
    now: float | None = None,
) -> dict:
    session, conv = check_session_and_conversation(
        conn,
        token_hash_value=token_hash_value,
        conversation_id=conversation_id,
        now=now,
    )
    runtime = conn.execute("SELECT db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
    db_epoch = runtime["db_epoch"] if runtime else ""
    current_last_public = int(conv["last_public_seq"])
    if snapshot_public_seq is None:
        snapshot = current_last_public
    else:
        snapshot = int(snapshot_public_seq)
        if snapshot < 0 or snapshot > current_last_public:
            raise ChatError(409, "RESYNC_REQUIRED", "快照水位非法", extra={"reason": "cursor_ahead", "db_epoch": db_epoch})
    params: list[Any] = [conversation_id, snapshot]
    where = "conversation_id=? AND visibility='public' AND public_seq <= ?"
    if before_public_seq is not None:
        where += " AND public_seq < ?"
        params.append(int(before_public_seq))
    clamp_limit = max(1, min(int(limit or 50), 200))
    params.append(clamp_limit + 1)
    rows = conn.execute(
        f"SELECT * FROM chat_messages WHERE {where} ORDER BY public_seq DESC LIMIT ?",
        params,
    ).fetchall()
    has_more = len(rows) > clamp_limit
    rows = list(reversed(rows[:clamp_limit]))
    attachment_map = _attachments_for_messages(
        conn, [str(row["id"]) for row in rows], public_only=True
    )
    messages = [
        public_message(r, attachment_map.get(str(r["id"]), [])) for r in rows
    ]
    return {
        "db_epoch": db_epoch,
        "snapshot_public_seq": snapshot,
        "public_state_version": int(conv["public_state_version"]),
        "conversation": public_conversation(conv),
        "messages": messages,
        "has_more": has_more,
        "last_public_seq": current_last_public,
    }


def fetch_visitor_messages(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    conversation_id: str,
    after_seq: int,
    db_epoch: str | None,
    limit: int = 50,
    now: float | None = None,
) -> dict:
    session, conv = check_session_and_conversation(
        conn,
        token_hash_value=token_hash_value,
        conversation_id=conversation_id,
        now=now,
    )
    runtime = conn.execute("SELECT db_epoch FROM chat_runtime_state WHERE id=1").fetchone()
    current_epoch = runtime["db_epoch"] if runtime else ""
    if db_epoch is None or str(db_epoch) != str(current_epoch):
        raise ChatError(
            409,
            "RESYNC_REQUIRED",
            "时间线已失效，请重新加载",
            extra={
                "mode": "full_bootstrap",
                "db_epoch": current_epoch,
                "reason": "epoch_mismatch",
                "resync_required": {
                    "mode": "full_bootstrap",
                    "db_epoch": current_epoch,
                    "reason": "epoch_mismatch",
                },
            },
        )
    last_public = int(conv["last_public_seq"])
    if int(after_seq) < 0 or int(after_seq) > last_public:
        raise ChatError(
            409,
            "RESYNC_REQUIRED",
            "游标超出服务端水位",
            extra={
                "mode": "full_bootstrap",
                "db_epoch": current_epoch,
                "reason": "cursor_ahead",
                "resync_required": {
                    "mode": "full_bootstrap",
                    "db_epoch": current_epoch,
                    "reason": "cursor_ahead",
                },
            },
        )
    clamp_limit = max(1, min(int(limit or 50), 200))
    rows = conn.execute(
        "SELECT * FROM chat_messages WHERE conversation_id=? AND visibility='public' AND public_seq > ? "
        "ORDER BY public_seq ASC LIMIT ?",
        (conversation_id, int(after_seq), clamp_limit + 1),
    ).fetchall()
    has_more = len(rows) > clamp_limit
    rows = rows[:clamp_limit]
    attachment_map = _attachments_for_messages(
        conn, [str(row["id"]) for row in rows], public_only=True
    )
    return {
        "db_epoch": current_epoch,
        "public_state_version": int(conv["public_state_version"]),
        "messages": [
            public_message(r, attachment_map.get(str(r["id"]), [])) for r in rows
        ],
        "has_more": has_more,
        "last_public_seq": last_public,
    }


def fetch_visitor_stream_page(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    conversation_id: str,
    client_db_epoch: str | None,
    cursor: int,
    limit: int = 200,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    row = conn.execute(
        "SELECT rs.db_epoch, c.id AS conversation_id, c.status, c.last_public_seq, "
        "c.public_state_version, c.public_updated_at, c.identity_level AS conv_identity_level, "
        "c.verified_subject_hash AS conv_verified_subject_hash, c.visitor_id AS conv_visitor_id, "
        "s.id AS session_id, s.visitor_id AS sess_visitor_id, s.identity_level AS sess_identity_level, "
        "s.verified_subject_hash AS sess_verified_subject_hash, s.expires_at, s.revoked_at, "
        "v.disabled_at AS visitor_disabled_at "
        "FROM chat_conversations c "
        "JOIN chat_sessions s ON s.token_hash=? "
        "JOIN chat_visitors v ON v.id=c.visitor_id "
        "CROSS JOIN chat_runtime_state rs WHERE c.id=? AND rs.id=1",
        (token_hash_value, conversation_id),
    ).fetchone()
    if row is None:
        return {
            "auth_invalid": True,
            "auth_reason": "session_invalid",
            "timeline_invalid_reason": None,
            "db_epoch": None,
            "records": [],
        }
    if (
        row["revoked_at"] is not None
        or int(row["expires_at"]) <= stamp
        or row["visitor_disabled_at"] is not None
    ):
        return {
            "auth_invalid": True,
            "auth_reason": "session_invalid",
            "timeline_invalid_reason": None,
            "db_epoch": row["db_epoch"],
            "records": [],
        }
    if row["conv_visitor_id"] != row["sess_visitor_id"]:
        return {
            "auth_invalid": True,
            "auth_reason": "visitor_mismatch",
            "timeline_invalid_reason": None,
            "db_epoch": row["db_epoch"],
            "records": [],
        }
    session_view = {
        "visitor_id": row["sess_visitor_id"],
        "identity_level": row["sess_identity_level"],
        "verified_subject_hash": row["sess_verified_subject_hash"],
    }
    conversation_view = {
        "visitor_id": row["conv_visitor_id"],
        "identity_level": row["conv_identity_level"],
        "verified_subject_hash": row["conv_verified_subject_hash"],
    }
    if not conversation_session_allowed(session_view, conversation_view):
        return {
            "auth_invalid": True,
            "auth_reason": "identity_mismatch",
            "timeline_invalid_reason": None,
            "db_epoch": row["db_epoch"],
            "records": [],
        }
    timeline_reason = None
    if client_db_epoch is not None and str(client_db_epoch) != str(row["db_epoch"]):
        timeline_reason = "epoch_mismatch"
    elif int(cursor) < 0 or int(cursor) > int(row["last_public_seq"]):
        timeline_reason = "cursor_ahead"
    rows = []
    if timeline_reason is None:
        rows = conn.execute(
            "SELECT id, conversation_id, public_seq, sender_type, body, created_at, delivery_state, visibility "
            "FROM chat_messages WHERE conversation_id=? AND visibility='public' AND public_seq > ? "
            "ORDER BY public_seq ASC LIMIT ?",
            (conversation_id, int(cursor), max(1, int(limit))),
        ).fetchall()
    attachment_map = _attachments_for_messages(
        conn, [str(row["id"]) for row in rows], public_only=True
    )
    return {
        "auth_invalid": False,
        "auth_reason": None,
        "timeline_invalid_reason": timeline_reason,
        "db_epoch": row["db_epoch"],
        "records": [
            public_message(r, attachment_map.get(str(r["id"]), []))
            for r in rows
        ],
        "public_state_version": int(row["public_state_version"]),
        "last_public_seq": int(row["last_public_seq"]),
        "conversation_status": row["status"],
        "public_updated_at": row["public_updated_at"],
        "session_expires_at": int(row["expires_at"]),
        "session_issued_at": int(row["expires_at"]) - 43200,
        "identity_level": row["conv_identity_level"],
        "verified_subject_hash": row["conv_verified_subject_hash"],
    }


def fetch_visitor_recheck(
    conn: sqlite3.Connection,
    *,
    token_hash_value: str,
    conversation_id: str,
    now: float | None = None,
) -> dict:
    stamp = now_ts(now)
    row = conn.execute(
        "SELECT s.id, s.visitor_id, s.identity_level, s.verified_subject_hash, s.expires_at, s.revoked_at, "
        "c.visitor_id AS conv_visitor_id, c.identity_level AS conv_identity_level, "
        "c.verified_subject_hash AS conv_verified_subject_hash, c.status, "
        "v.disabled_at AS visitor_disabled_at "
        "FROM chat_conversations c JOIN chat_sessions s ON s.token_hash=? "
        "JOIN chat_visitors v ON v.id=s.visitor_id WHERE c.id=?",
        (token_hash_value, conversation_id),
    ).fetchone()
    if (
        row is None
        or row["revoked_at"] is not None
        or int(row["expires_at"]) <= stamp
        or row["visitor_disabled_at"] is not None
    ):
        return {"valid": False, "reason": "session_invalid"}
    if row["conv_visitor_id"] != row["visitor_id"]:
        return {"valid": False, "reason": "visitor_mismatch"}
    session_view = {
        "visitor_id": row["visitor_id"],
        "identity_level": row["identity_level"],
        "verified_subject_hash": row["verified_subject_hash"],
    }
    conversation_view = {
        "visitor_id": row["conv_visitor_id"],
        "identity_level": row["conv_identity_level"],
        "verified_subject_hash": row["conv_verified_subject_hash"],
    }
    if not conversation_session_allowed(session_view, conversation_view):
        return {"valid": False, "reason": "identity_mismatch"}
    return {"valid": True, "expires_at": int(row["expires_at"]), "status": row["status"]}


def unread_total_for_agent(conn: sqlite3.Connection, agent_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM chat_messages m JOIN chat_conversations c ON c.id=m.conversation_id "
        "WHERE c.status='open' AND m.sender_type='visitor' AND m.visibility='public' "
        "AND m.seq > COALESCE((SELECT last_read_seq FROM chat_read_states r "
        "WHERE r.conversation_id=m.conversation_id AND r.reader_type='agent' AND r.reader_id=?),0)",
        (agent_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


def team_counts(conn: sqlite3.Connection, agent_id: str) -> dict:
    def scalar(sql: str, params=()):
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    return {
        "unassigned": scalar("SELECT COUNT(*) FROM chat_conversations WHERE status='open' AND assigned_agent_id IS NULL"),
        "waiting": scalar("SELECT COUNT(*) FROM chat_conversations WHERE status='open' AND waiting_since IS NOT NULL"),
        "mine": scalar("SELECT COUNT(*) FROM chat_conversations WHERE status='open' AND assigned_agent_id=?", (agent_id,)),
        "open": scalar("SELECT COUNT(*) FROM chat_conversations WHERE status='open'"),
        "closed": scalar("SELECT COUNT(*) FROM chat_conversations WHERE status='closed'"),
        "unread": unread_total_for_agent(conn, agent_id),
    }


def _conversation_list(
    conn: sqlite3.Connection,
    *,
    view: str,
    agent_id: str,
    limit: int,
    offset: int,
) -> list[dict]:
    if view == "unassigned":
        where = "status='open' AND assigned_agent_id IS NULL"
        params: list[Any] = []
    elif view == "mine":
        where = "status='open' AND assigned_agent_id=?"
        params = [agent_id]
    elif view == "closed":
        where = "status='closed'"
        params = []
    elif view == "all":
        where = "status='open'"
        params = []
    else:
        raise ChatError(422, "VALIDATION_ERROR", "view 非法")
    clamp = max(1, min(int(limit or 50), 200))
    rows = conn.execute(
        f"SELECT * FROM chat_conversations WHERE {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
        (*params, clamp, max(0, int(offset))),
    ).fetchall()
    items = []
    for row in rows:
        unread = 0 if row["status"] != "open" else dynamic_unread_count(conn, row["id"], agent_id)
        items.append(agent_conversation(row, unread_count=unread))
    return items


def fetch_agent_bootstrap(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    view: str = "unassigned",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    runtime = conn.execute(
        "SELECT db_epoch, purged_before_event_id, last_assigned_event_id FROM chat_runtime_state WHERE id=1"
    ).fetchone()
    clamp = max(1, min(int(limit or 50), 200))
    fetched = _conversation_list(
        conn, view=view, agent_id=agent_id, limit=clamp + 1, offset=offset
    )
    has_more = len(fetched) > clamp
    items = fetched[:clamp]
    next_cursor = str(offset + len(items)) if has_more else None
    return {
        "items": items,
        "next_cursor": next_cursor,
        "snapshot_event_id": int(runtime["last_assigned_event_id"]),
        "db_epoch": runtime["db_epoch"],
        "purged_before_event_id": int(runtime["purged_before_event_id"]),
        "last_assigned_event_id": int(runtime["last_assigned_event_id"]),
        "counts": team_counts(conn, agent_id),
    }


def fetch_agent_conversations(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    view: str = "unassigned",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    runtime = conn.execute(
        "SELECT db_epoch, last_assigned_event_id FROM chat_runtime_state WHERE id=1"
    ).fetchone()
    clamp = max(1, min(int(limit or 50), 200))
    fetched = _conversation_list(
        conn, view=view, agent_id=agent_id, limit=clamp + 1, offset=offset
    )
    has_more = len(fetched) > clamp
    items = fetched[:clamp]
    next_cursor = str(offset + len(items)) if has_more else None
    return {
        "items": items,
        "next_cursor": next_cursor,
        "snapshot_event_id": int(runtime["last_assigned_event_id"]),
        "db_epoch": runtime["db_epoch"],
    }


def fetch_agent_conversation_detail(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    agent_id: str,
    before_seq: int | None = None,
    after_seq: int | None = None,
    limit: int = 50,
) -> dict:
    conv = conn.execute(
        "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
    ).fetchone()
    if conv is None:
        raise ChatError(404, "CONVERSATION_NOT_FOUND", "会话不存在")
    clamp = max(1, min(int(limit or 50), 500))
    where = "conversation_id=?"
    params: list[Any] = [conversation_id]
    if before_seq is not None:
        where += " AND seq < ?"
        params.append(int(before_seq))
    if after_seq is not None:
        where += " AND seq > ?"
        params.append(int(after_seq))
    rows = conn.execute(
        f"SELECT * FROM chat_messages WHERE {where} ORDER BY seq DESC LIMIT ?",
        (*params, clamp + 1),
    ).fetchall()
    has_more = len(rows) > clamp
    rows = list(reversed(rows[:clamp]))
    unread = 0 if conv["status"] != "open" else dynamic_unread_count(conn, conversation_id, agent_id)
    assignment = active_assignment(conn, conversation_id)
    if assignment is None:
        assignment = conn.execute(
            "SELECT * FROM chat_assignments WHERE conversation_id=? ORDER BY created_at DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
    read_row = conn.execute(
        "SELECT last_read_seq FROM chat_read_states "
        "WHERE conversation_id=? AND reader_type='agent' AND reader_id=?",
        (conversation_id, agent_id),
    ).fetchone()
    agent_last_read_seq = int(read_row["last_read_seq"]) if read_row else 0
    if rows:
        min_loaded_seq = min(int(row["seq"]) for row in rows)
        unloaded = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM chat_messages "
            "WHERE conversation_id=? AND sender_type='visitor' AND visibility='public' "
            "AND seq > ? AND seq < ?)",
            (conversation_id, agent_last_read_seq, min_loaded_seq),
        ).fetchone()
    else:
        unloaded = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM chat_messages "
            "WHERE conversation_id=? AND sender_type='visitor' AND visibility='public' "
            "AND seq > ?)",
            (conversation_id, agent_last_read_seq),
        ).fetchone()
    has_unloaded_unread = bool(unloaded[0]) if unloaded is not None else False
    attachment_map = _attachments_for_messages(
        conn, [str(row["id"]) for row in rows]
    )
    return {
        "conversation": agent_conversation(conv, unread_count=unread),
        "messages": [
            agent_message(r, attachment_map.get(str(r["id"]), []))
            for r in rows
        ],
        "assignment": assignment_dict(assignment),
        "has_more": has_more,
        "agent_last_read_seq": agent_last_read_seq,
        "has_unloaded_unread": has_unloaded_unread,
    }


def fetch_agent_stream_page(
    conn: sqlite3.Connection,
    *,
    cursor: int,
    client_db_epoch: str | None,
    limit: int = 500,
) -> dict:
    runtime = conn.execute(
        "SELECT db_epoch, purged_before_event_id, last_assigned_event_id FROM chat_runtime_state WHERE id=1"
    ).fetchone()
    db_epoch = runtime["db_epoch"]
    last_assigned = int(runtime["last_assigned_event_id"])
    purged_before = int(runtime["purged_before_event_id"])
    reason = None
    if client_db_epoch is not None and str(client_db_epoch) != str(db_epoch):
        reason = "epoch_mismatch"
    elif int(cursor) < purged_before:
        reason = "cursor_purged"
    elif int(cursor) > last_assigned:
        reason = "cursor_ahead"
    records = []
    if reason is None:
        rows = conn.execute(
            "SELECT event_id, event_type, conversation_id, message_id, visibility, payload_json, created_at, actor_type, actor_id "
            "FROM chat_events WHERE event_id > ? ORDER BY event_id ASC LIMIT ?",
            (int(cursor), max(1, int(limit))),
        ).fetchall()
        for row in rows:
            payload = _loads(row["payload_json"], {})
            if not isinstance(payload, dict):
                payload = {}
            records.append(
                {
                    "event_id": int(row["event_id"]),
                    "event_type": row["event_type"],
                    "conversation_id": row["conversation_id"],
                    "message_id": row["message_id"],
                    "visibility": row["visibility"],
                    "actor_type": row["actor_type"],
                    "actor_id": row["actor_id"],
                    "created_at": ms(row["created_at"]),
                    "payload": payload,
                    "data": {**payload, "event_id": int(row["event_id"]), "event_type": row["event_type"]},
                }
            )
    return {
        "timeline_invalid_reason": reason,
        "db_epoch": db_epoch,
        "purged_before_event_id": purged_before,
        "last_assigned_event_id": last_assigned,
        "records": records,
    }


def purge_old_events(
    conn: sqlite3.Connection,
    *,
    older_than_seconds: int | None = None,
    before_event_id: int | None = None,
    now: float | None = None,
) -> dict:
    """Delete old chat_events and advance purged_before_event_id atomically."""
    stamp = now_ts(now)

    def inner():
        runtime = conn.execute(
            "SELECT purged_before_event_id, last_assigned_event_id FROM chat_runtime_state WHERE id=1"
        ).fetchone()
        max_deleted = int(runtime["purged_before_event_id"]) if runtime else 0
        if before_event_id is not None:
            rows = conn.execute(
                "SELECT event_id FROM chat_events WHERE event_id <= ? ORDER BY event_id DESC LIMIT 1",
                (int(before_event_id),),
            ).fetchone()
            if rows:
                max_deleted = max(max_deleted, int(rows["event_id"]))
            conn.execute(
                "DELETE FROM chat_events WHERE event_id <= ?", (int(before_event_id),)
            )
        elif older_than_seconds is not None:
            cutoff = stamp - int(older_than_seconds)
            row = conn.execute(
                "SELECT MAX(event_id) AS m FROM chat_events WHERE created_at < ?",
                (cutoff,),
            ).fetchone()
            candidate = int(row["m"]) if row and row["m"] is not None else 0
            rows = conn.execute(
                "SELECT event_id FROM chat_events WHERE created_at < ? ORDER BY event_id ASC",
                (cutoff,),
            ).fetchall()
            max_deleted = max(
                [max_deleted] + [int(r["event_id"]) for r in rows]
            )
            conn.execute(
                "DELETE FROM chat_events WHERE created_at < ?", (cutoff,)
            )
        conn.execute(
            "UPDATE chat_runtime_state SET purged_before_event_id=MAX(purged_before_event_id,?), updated_at=? WHERE id=1",
            (max_deleted, stamp),
        )
        return {
            "purged_before_event_id": max_deleted,
            "deleted_up_to_event_id": max_deleted,
        }

    return _run_tx(conn, inner)


def rotate_epoch_and_revoke_tx(
    conn: sqlite3.Connection,
    *,
    new_db_epoch: str,
    now: float | None = None,
) -> dict:
    """Backup/restore helper: atomically rotate epoch, revoke sessions/challenges."""
    stamp = now_ts(now)

    def inner():
        conn.execute(
            "UPDATE chat_sessions SET revoked_at=? WHERE revoked_at IS NULL", (stamp,)
        )
        conn.execute(
            "UPDATE chat_identity_challenges SET consumed_at=COALESCE(consumed_at,?)",
            (stamp,),
        )
        conn.execute(
            "UPDATE chat_runtime_state SET db_epoch=?, updated_at=? WHERE id=1",
            (new_db_epoch, stamp),
        )
        insert_event(
            conn,
            "identity.updated",
            actor_type="system",
            payload={"db_epoch": new_db_epoch, "restored": True},
            now=stamp,
        )
        return {"db_epoch": new_db_epoch, "revoked_at": stamp}

    return _run_tx(conn, inner)


# Backwards/design-compatible alias for the visitor SSE short-read helper.
fetch_visitor_stream_context = fetch_visitor_stream_page
