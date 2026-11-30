"""Durable jobs, expiring ownership leases and mailbox cursors.

SQLite is for a persistent local disk; Firestore is for Cloud Run. All changes to
an individual record are atomic, including claiming jobs and renewing leases.
No email bodies or credentials are stored in this queue.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable
from pathlib import Path


class OperationsStore:
    def __init__(self, backend: str, path: str) -> None:
        self.backend = backend
        self._lock = threading.Lock()
        if backend == "firestore":
            from google.cloud import firestore
            self._client = firestore.Client()
            self._collection = self._client.collection("ikarao_operations_v2")
        else:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("CREATE TABLE IF NOT EXISTS operations (key TEXT PRIMARY KEY, kind TEXT, data TEXT NOT NULL)")
            self._conn.commit()

    def close(self) -> None:
        if self.backend == "firestore":
            self._client.close()
        else:
            self._conn.close()

    def _atomic(self, key: str, update: Callable) -> Any:
        """update(old) -> (new, result). None leaves the old record unchanged."""
        if self.backend == "firestore":
            from google.cloud import firestore
            ref = self._collection.document(key)

            @firestore.transactional
            def apply(transaction):
                snapshot = ref.get(transaction=transaction)
                new, result = update(snapshot.to_dict() if snapshot.exists else None)
                if new is not None:
                    transaction.set(ref, new)
                return result

            return apply(self._client.transaction())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT data FROM operations WHERE key=?", (key,)).fetchone()
                new, result = update(json.loads(row[0]) if row else None)
                if new is not None:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO operations VALUES (?, ?, ?)",
                        (key, new.get("kind", "state"), json.dumps(new, ensure_ascii=False)),
                    )
                self._conn.commit()
                return result
            except BaseException:
                self._conn.rollback()
                raise

    def get(self, key: str) -> dict | None:
        return self._atomic(key, lambda old: (None, old))

    def acquire(self, key: str, owner: str, ttl: int = 120) -> bool:
        def update(old):
            now = time.time()
            if old and old.get("until", 0) > now and old.get("owner") != owner:
                return None, False
            return {"kind": "lease", "owner": owner, "until": now + ttl}, True
        return self._atomic("lease:" + key, update)

    def release(self, key: str, owner: str) -> None:
        def update(old):
            if old and old.get("owner") == owner:
                return {"kind": "lease", "owner": "", "until": 0}, None
            return None, None
        self._atomic("lease:" + key, update)

    def cursor(self, mailbox: str) -> str:
        return (self.get("cursor:" + mailbox) or {}).get("value", "")

    def set_scan_page(self, mailbox: str, token: str) -> None:
        self._atomic("scan-page:" + mailbox, lambda old: ({"kind": "scan_page", "token": token}, None))

    def set_cursor(self, mailbox: str, value: str) -> None:
        def update(old):
            current = str((old or {}).get("value", "0"))
            return {"kind": "cursor", "value": str(max(int(current), int(value)))}, None
        self._atomic("cursor:" + mailbox, update)

    def enqueue(self, job_type: str, payload: dict, dedupe_key: str = "") -> tuple[dict, bool]:
        job_id = hashlib.sha256(dedupe_key.encode()).hexdigest()[:32] if dedupe_key else uuid.uuid4().hex
        now = time.time()
        record = {"kind": "job", "id": job_id, "type": job_type, "payload": payload,
                  "status": "queued", "attempts": 0, "created_at": now, "updated_at": now,
                  "available_at": now, "owner": "", "lease_until": 0, "result": None, "error": None}
        return self._atomic("job:" + job_id, lambda old: (record if old is None else None, (old or record, old is None)))

    def jobs(self, limit: int = 100) -> list[dict]:
        if self.backend == "firestore":
            # Single equality query; avoids composite-index deployment requirements.
            records = [doc.to_dict() for doc in self._collection.where("kind", "==", "job").stream()]
        else:
            with self._lock:
                records = [json.loads(row[0]) for row in self._conn.execute("SELECT data FROM operations WHERE kind='job'")]
        return sorted(records, key=lambda x: x["created_at"], reverse=True)[:limit]

    def claim(self, owner: str, max_attempts: int, ttl: int = 120) -> dict | None:
        # Only pending records are read; completed history cannot hide work.
        if self.backend == "firestore":
            records = [doc.to_dict() for doc in self._collection.where("status", "in", ["queued", "running"]).stream()]
        else:
            with self._lock:
                records = [json.loads(row[0]) for row in self._conn.execute(
                    "SELECT data FROM operations WHERE kind='job' AND json_extract(data, '$.status') IN ('queued', 'running')")]
        for job in sorted(records, key=lambda row: row["created_at"]):
            def update(old):
                now = time.time()
                if not old or old["status"] not in ("queued", "running"):
                    return None, None
                if old["status"] == "running" and old["lease_until"] > now:
                    return None, None
                if old["available_at"] > now:
                    return None, None
                if old["attempts"] >= max_attempts:
                    old.update(status="failed", owner="", updated_at=now,
                               error={"code": "attempts_exhausted", "message": "重试次数已用完，请查看任务并手动重试。"})
                    return old, None
                old.update(status="running", owner=owner, lease_until=now + ttl,
                           attempts=old["attempts"] + 1, updated_at=now)
                return old, old
            claimed = self._atomic("job:" + job["id"], update)
            if claimed:
                return claimed
        return None

    def renew(self, job_id: str, owner: str, ttl: int = 120) -> bool:
        def update(old):
            if not old or old["status"] != "running" or old["owner"] != owner:
                return None, False
            old.update(lease_until=time.time() + ttl)
            return old, True
        return self._atomic("job:" + job_id, update)

    def finish(self, job_id: str, owner: str, result: dict) -> bool:
        def update(old):
            if not old or old["owner"] != owner or old["status"] != "running":
                return None, False
            status = "completed_with_errors" if result.get("failed", 0) else "completed"
            old.update(status=status, result=result, error=None, owner="", lease_until=0, updated_at=time.time())
            return old, True
        return self._atomic("job:" + job_id, update)

    def fail(self, job_id: str, owner: str, error: dict, max_attempts: int) -> None:
        def update(old):
            if not old or old["owner"] != owner or old["status"] != "running":
                return None, None
            status = "queued" if old["attempts"] < max_attempts else "failed"
            old.update(status=status, error=error, owner="", lease_until=0,
                       available_at=time.time() + min(300, 5 * 2**old["attempts"]), updated_at=time.time())
            return old, None
        self._atomic("job:" + job_id, update)

    def retry(self, job_id: str) -> dict | None:
        def update(old):
            if not old or old["status"] not in ("failed", "completed_with_errors"):
                return None, None
            if old["status"] == "completed_with_errors":
                failed_ids = old.get("result", {}).get("retry_thread_ids", [])
                if not failed_ids:
                    return None, None
                old["payload"]["thread_ids"] = failed_ids
                old["type"] = "scan"
            old.update(status="queued", attempts=0, available_at=time.time(), updated_at=time.time(), error=None)
            return old, old
        return self._atomic("job:" + job_id, update)
