from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Protocol


class MessageStateStore(Protocol):
    def is_processed(self, message_id: str) -> bool: ...

    def mark_processed(self, message_id: str, thread_id: str, status_label: str) -> None: ...


class SQLiteStateStore:
    """Thread-safe SQLite idempotency store for local runs and single-instance deployments."""

    def __init__(self, db_path: str) -> None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_messages (
                message_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                status_label TEXT NOT NULL,
                processed_at INTEGER NOT NULL
            )
            """
        )
        self._conn.commit()

    def is_processed(self, message_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?",
                (message_id,),
            )
            return cur.fetchone() is not None

    def mark_processed(self, message_id: str, thread_id: str, status_label: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO processed_messages (message_id, thread_id, status_label, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (message_id, thread_id, status_label, int(time.time())),
            )
            self._conn.commit()


class FirestoreStateStore:
    """
    Production idempotency store for Cloud Run (multi-instance safe across container restarts).
    Requires `google-cloud-firestore` and ADC / Cloud Run service account permissions.
    """

    def __init__(self, collection_name: str = "ikarao_processed_messages") -> None:
        from google.cloud import firestore  # type: ignore

        self._client = firestore.Client()
        self._collection = self._client.collection(collection_name)

    def is_processed(self, message_id: str) -> bool:
        doc = self._collection.document(message_id).get()
        return bool(doc.exists)

    def mark_processed(self, message_id: str, thread_id: str, status_label: str) -> None:
        self._collection.document(message_id).set(
            {
                "thread_id": thread_id,
                "status_label": status_label,
                "processed_at": int(time.time()),
            }
        )


def build_state_store(backend: str, sqlite_db_path: str) -> MessageStateStore:
    if backend == "firestore":
        return FirestoreStateStore()
    return SQLiteStateStore(sqlite_db_path)
