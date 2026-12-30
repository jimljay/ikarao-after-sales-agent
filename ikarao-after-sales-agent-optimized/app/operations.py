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


class _TransactionRows(dict):
    """Read linked keys discovered by the updater before staging any writes."""

    def __init__(self, keys, read):
        super().__init__((key, read(key)) for key in keys)
        self._read = read

    def __missing__(self, key):
        self[key] = self._read(key)
        return self[key]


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
            self._conn.execute("CREATE INDEX IF NOT EXISTS job_status_available ON operations(kind, json_extract(data, '$.status'), json_extract(data, '$.available_at'))")
            self._conn.execute("CREATE INDEX IF NOT EXISTS job_created ON operations(kind, json_extract(data, '$.created_at') DESC)")
            self._conn.commit()

    def close(self) -> None:
        if self.backend == "firestore":
            self._client.close()
        else:
            self._conn.close()

    def _atomic(self, key: str, update: Callable) -> Any:
        """update(old) -> (new, result). None leaves the old record unchanged."""
        def apply(rows):
            new, result = update(rows[key])
            return {key: new}, result

        return self._atomic_multi([key], apply)

    def _atomic_multi(self, keys: list[str], update: Callable) -> Any:
        """update(old_map) -> (new_map, result). None skips a map or individual write.

        Indexing old_map by a linked key reads it in the same transaction.
        Updaters must be retry-safe and perform no external side effects.
        """
        keys = list(dict.fromkeys(keys))

        def prepare(read):
            new_map, result = update(_TransactionRows(keys, read))
            # Finish all reads, including any lazy mapping access, before the first write.
            writes = [] if new_map is None else [
                (key, value) for key, value in new_map.items() if value is not None
            ]
            return writes, result

        if self.backend == "firestore":
            from google.cloud import firestore

            @firestore.transactional
            def apply(transaction):
                refs = {}

                def read(key):
                    refs[key] = self._collection.document(key)
                    snapshot = refs[key].get(transaction=transaction)
                    return snapshot.to_dict() if snapshot.exists else None

                writes, result = prepare(read)
                for key, new in writes:
                    transaction.set(refs.get(key) or self._collection.document(key), new)
                return result

            return apply(self._client.transaction())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                def read(key):
                    row = self._conn.execute("SELECT data FROM operations WHERE key=?", (key,)).fetchone()
                    return json.loads(row[0]) if row else None

                writes, result = prepare(read)
                for key, new in writes:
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
        if self.backend == "firestore":
            snapshot = self._collection.document(key).get()
            return snapshot.to_dict() if snapshot.exists else None
        with self._lock:
            row = self._conn.execute("SELECT data FROM operations WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def auto_scan(self, mailbox: str) -> dict:
        return self.get("auto-scan:" + mailbox) or {
            "enabled": False, "interval_seconds": 300, "max_threads": 5,
            "received_after_ms": None, "generation": "", "next_run_at": None,
            "last_job_id": None, "page_token": "",
        }

    @staticmethod
    def scan_settings(old, enabled, interval, limit, workbench, reply_language):
        now = time.time()
        old = old or {}
        starting = enabled and not old.get("enabled")
        value = {**old, "kind": "auto_scan", "enabled": enabled,
                 "interval_seconds": interval, "max_threads": limit,
                 "updated_at": now}
        if workbench:
            value['workbench_initialized'] = True
            value.setdefault('reply_language','auto')
            if reply_language is not None:
                value['reply_language']=reply_language
                value['reply_language_explicit']=True
        if starting:
            # Resume starts a new window; paused backlog is never imported.
            value.update(received_after_ms=int(now * 1000), generation=uuid.uuid4().hex,
                         next_run_at=now + interval, page_token="", last_job_id=None)
        elif enabled:
            value["next_run_at"] = now + interval
        else:
            value["next_run_at"] = None
        return value

    def configure_auto_scan(self, mailbox: str, enabled: bool, interval: int, limit: int, workbench: bool = False, reply_language: str | None = None) -> dict:
        def update(old):
            value = self.scan_settings(old, enabled, interval, limit, workbench, reply_language)
            return value, value
        return self._atomic("auto-scan:" + mailbox, update)

    def update_auto_scan(self, mailbox: str, generation: str, values: dict) -> bool:
        def update(old):
            if not old or not old.get("enabled") or old.get("generation") != generation:
                return None, False
            old.update(values)
            return old, True
        return self._atomic("auto-scan:" + mailbox, update)

    def initialize_workbench_auto(self, mailbox: str, reply_language: str | None = None) -> dict:
        """Explicit workbench launch enables new-mail drafts once, never on GET.

        Preserve subsequent administrator pauses and the original cutoff on
        repeated launches. Atomic across two launchers and process restarts.
        """
        def update(old):
            old = old or {}
            if old.get('workbench_initialized'):
                return None, old
            now = time.time()
            value = {**old, 'kind': 'auto_scan', 'enabled': True,
                     'interval_seconds': 60, 'max_threads': 3,
                     'workbench_initialized': True, 'reply_language': old.get('reply_language',reply_language or 'auto'), 'updated_at': now}
            if reply_language is not None and 'reply_language' not in old:
                value['reply_language_explicit'] = True
            if not old.get('enabled'):
                value.update(received_after_ms=int(now*1000), generation=uuid.uuid4().hex,
                             page_token='', last_job_id=None, next_run_at=now+60)
            return value, value
        return self._atomic('auto-scan:' + mailbox, update)

    def acquire(self, key: str, owner: str, ttl: int = 120) -> bool:
        def update(old):
            now = time.time()
            if old and old.get("until", 0) > now and old.get("owner") != owner:
                return None, False
            return {"kind": "lease", "owner": owner, "until": now + ttl}, True
        return self._atomic("lease:" + key, update)

    def renew_lease(self,key,owner,ttl):
        def update(old):
            now=time.time()
            if not old or old.get('owner')!=owner or old.get('until',0)<=now:
                return None,False
            return {**old,'until':now+ttl},True
        return self._atomic('lease:'+key,update)

    def release(self, key: str, owner: str) -> None:
        def update(old):
            if old and old.get("owner") == owner:
                return {"kind": "lease", "owner": "", "until": 0}, None
            return None, None
        self._atomic("lease:" + key, update)

    def cursor(self, mailbox: str) -> str:
        return (self.get("cursor:" + mailbox) or {}).get("value", "")

    def set_notification_state(self, mailbox: str, details: dict) -> None:
        self._atomic("notification-state:" + mailbox, lambda old: ({"kind": "notification_state", **details}, None))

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

    def skip_selected_jobs(self, mailbox, thread_id, message_id):
        """Complete queued selections for this exact message. Running workers recheck at commit."""
        terms={'status':'queued','type':'workbench_prepare','payload.mailbox':mailbox,
               'payload.thread_id':thread_id,'payload.message_id':message_id}
        if self.backend=='firestore':
            query=self._collection
            for field,value in terms.items():
                query=query.where(field,'==',value)
            keys=[row.id for row in query.stream()]
        else:
            where=' AND '.join("json_extract(data,'$."+field+"')=?" for field in terms)
            with self._lock:
                keys=[row[0] for row in self._conn.execute(
                    "SELECT key FROM operations WHERE kind='job' AND "+where,tuple(terms.values()))]
        def skip(old):
            if not old or old['status']!='queued':
                return None,False
            old.update(status='completed',updated_at=time.time(),result={
                'failed':0,'succeeded':0,'results':[{'action':'skipped','reason':'no_reply',
                                                     'thread_id':thread_id,'message_id':message_id}]})
            return old,True
        return sum(self._atomic(key,skip) for key in keys)

    def zoom_recordings(self, account, owner_type, owner_id, limit=100):
        if self.backend == 'firestore':
            query = self._collection.where('kind','==','zoom_recording').where('account_id','==',account)
            query = query.where('owner_type','==',owner_type).where('owner_id','==',owner_id)
            return [doc.to_dict() for doc in query.order_by('date_time',direction='DESCENDING').limit(limit).stream()]
        with self._lock:
            rows = self._conn.execute("""
                SELECT data FROM operations WHERE kind='zoom_recording'
                AND json_extract(data,'$.account_id')=? AND json_extract(data,'$.owner_type')=?
                AND json_extract(data,'$.owner_id')=? ORDER BY json_extract(data,'$.date_time') DESC LIMIT ?
            """, (account,owner_type,owner_id,limit)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def jobs(self, limit: int = 100) -> list[dict]:
        limit = max(1, min(100, limit))
        if self.backend == "firestore":
            records = [doc.to_dict() for doc in self._collection.where("kind", "==", "job")
                       .order_by("created_at", direction="DESCENDING").limit(limit).stream()]
        else:
            with self._lock:
                records = [json.loads(row[0]) for row in self._conn.execute(
                    "SELECT data FROM operations WHERE kind='job' ORDER BY json_extract(data, '$.created_at') DESC LIMIT ?", (limit,))]
        return sorted(records, key=lambda x: x["created_at"], reverse=True)[:limit]

    def _due_jobs(self, limit: int = 100) -> list[dict]:
        now = time.time()
        if self.backend == "firestore":
            records = []
            for status, deadline in (("queued", "available_at"), ("running", "lease_until")):
                query = self._collection.where("status", "==", status).where(deadline, "<=", now)
                records.extend(doc.to_dict() for doc in query.order_by(deadline).limit(limit).stream())
            return sorted(records, key=lambda row: (row.get("type")!="workbench_prepare",row["created_at"]))[:limit]
        with self._lock:
            return [json.loads(row[0]) for row in self._conn.execute(
                """SELECT data FROM operations WHERE kind='job' AND (
                (json_extract(data,'$.status')='queued' AND json_extract(data,'$.available_at')<=?) OR
                (json_extract(data,'$.status')='running' AND json_extract(data,'$.lease_until')<=?))
                ORDER BY CASE WHEN json_extract(data,'$.type')='workbench_prepare' THEN 0 ELSE 1 END,
                         json_extract(data,'$.created_at') LIMIT ?""", (now, now, limit))]

    def has_due_jobs(self) -> bool:
        """Read-only preflight: idle workers never acquire/write a mailbox lease."""
        return bool(self._due_jobs(limit=1))

    def claim(self, owner: str, max_attempts: int, ttl: int = 120, selected_id: str = '') -> dict | None:
        records = [{'id':selected_id}] if selected_id else self._due_jobs()
        for job in records:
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
            if not old or old["status"] != "running" or old["owner"] != owner or old.get("lease_until",0)<=time.time():
                return None, False
            old.update(lease_until=time.time() + ttl)
            return old, True
        return self._atomic("job:" + job_id, update)

    def abandon(self, job_id: str, owner: str) -> bool:
        """Graceful shutdown only, after in-flight Gmail calls have settled."""
        def update(old):
            if not old or old['status']!='running' or old['owner']!=owner:
                return None,False
            old.update(status='queued',owner='',lease_until=0,available_at=time.time(),updated_at=time.time(),
                       attempts=max(0,old['attempts']-1))
            return old,True
        return self._atomic('job:'+job_id,update)

    def finish(self, job_id: str, owner: str, result: dict) -> bool:
        def update(old):
            if not old or old["owner"] != owner or old["status"] != "running":
                return None, False
            status = "completed_with_errors" if result.get("failed", 0) else "completed"
            old.update(status=status, result=result, error=None, owner="", lease_until=0, updated_at=time.time())
            return old, True
        return self._atomic("job:" + job_id, update)

    def defer_quota(self, job_id, owner, delay):
        def update(old):
            if not old or old['owner'] != owner or old['status'] != 'running':
                return None, None
            old.update(status='queued', owner='', lease_until=0, attempts=max(0, old['attempts']-1),
                       error={'code':'gmail_rate_limited'}, available_at=time.time()+max(1, delay),
                       updated_at=time.time())
            return old, None
        self._atomic('job:'+job_id, update)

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
                # Preserve automatic-scan cutoff/pause checks on retries.
                if old["type"] != "auto_scan":
                    old["type"] = "scan"
            old.update(status="queued", attempts=0, available_at=time.time(), updated_at=time.time(), error=None)
            return old, old
        return self._atomic("job:" + job_id, update)

    @staticmethod
    def _send_key(mailbox, draft_id):
        return 'human-send:' + hashlib.sha256((mailbox + ':' + draft_id).encode()).hexdigest()

    @staticmethod
    def _send_state(row):
        state=(row or {}).get('state','idle')
        if state=='sending' and row.get('updated_at',0)+900 < time.time():
            # Only a fenced preflight can be reclaimed after process death.
            return 'blocked' if row.get('phase')=='checking' else 'unknown'
        return state

    def human_send_status(self, mailbox, draft_id, actor='', token=''):
        row=self.get(self._send_key(mailbox,draft_id)) or {}
        state=self._send_state(row)
        if state=='ready':
            current=row.get('approvals',{}).get(actor)
            if not current and row.get('actor','')==actor:current=row
            if not current:state='idle'
            elif current['expires_at']<=time.time():state='expired'
            elif token and current['token']!=token:state='changed'
        return dict(state=state, **({'receipt':row.get('receipt')} if state=='sent' else {}))

    def prepare_human_send(self, mailbox, draft_id, revision, thread_revision, content_preview=False, actor=''):
        def update(old):
            if self._send_state(old) in ('sending','unknown','sent'):
                return None,None
            now=time.time()
            approvals={k:v for k,v in (old or {}).get('approvals',{}).items()
                       if v['expires_at']>now and v.get('source_revision',v['revision'])==revision
                       and v['thread_revision']==thread_revision}
            value=dict(kind='human_send',state='ready',token=uuid.uuid4().hex,actor=actor,
                       draft_id=draft_id,revision=revision,thread_revision=thread_revision,
                       content_preview=content_preview,expires_at=now+300,updated_at=now)
            if content_preview:
                value['source_revision']=revision
                value['revision']=hashlib.sha256(('content-preview:'+value['token']).encode()).hexdigest()
            approvals[actor]=value
            return {**value,'approvals':approvals},value
        return self._atomic(self._send_key(mailbox,draft_id),update)

    def claim_human_send(self,mailbox,draft_id,token,actor=None):
        def update(old):
            if not old:return None,None
            if old['state']=='sent' and old['token']==token and actor in (None,old.get('actor','')):
                return None,old
            if old['state']!='ready':return None,None
            item=next((a for a in old.get('approvals',{}).values() if a['token']==token),None)
            if not item and old['token']==token:item=old
            if not item or item['expires_at']<=time.time() or actor not in (None,item.get('actor',actor)):
                return None,None
            # One shared CAS fences all accounts. Keep other accounts' valid
            # previews only if the winner subsequently fails before dispatch.
            claimed={**item,'state':'sending','phase':'checking','updated_at':time.time()}
            return {**claimed,'approvals':old.get('approvals',{})},claimed
        return self._atomic(self._send_key(mailbox,draft_id),update)

    def dispatch_human_send(self,mailbox,draft_id,token,thread_id,delivery_id):
        def update(old):
            if not old or old.get('token')!=token or old.get('state')!='sending' or old.get('phase')!='checking' or old['expires_at']<=time.time():
                return None,False
            old.update(phase='dispatch',thread_id=thread_id,delivery_id=delivery_id,updated_at=time.time())
            return old,True
        return self._atomic(self._send_key(mailbox,draft_id),update)

    def finish_human_send(self,mailbox,draft_id,token,state,receipt=None):
        def update(old):
            if not old or old.get('token')!=token or old.get('state')!='sending':return None,None
            old.update(state=state,receipt=receipt,updated_at=time.time())
            if state!='blocked':old.pop('approvals',None)
            else:old.get('approvals',{}).pop(old.get('actor',''),None)
            return old,None
        self._atomic(self._send_key(mailbox,draft_id),update)

    def reconcile_human_send(self,mailbox,draft_id,marker,receipt):
        def update(row):
            if (not row or self._send_state(row)!='unknown' or not marker
                or row.get('delivery_id')!=marker or not receipt.get('message_id')
                or not row.get('thread_id') or receipt.get('thread_id')!=row['thread_id']):
                return None,False
            row.update(state='sent',receipt=receipt,updated_at=time.time(),verified_readonly=True)
            row.pop('approvals',None)
            return row,True
        return self._atomic(self._send_key(mailbox,draft_id),update)

    def create_review_login(self) -> str:
        token = uuid.uuid4().hex + uuid.uuid4().hex
        key = 'review-login:' + hashlib.sha256(token.encode()).hexdigest()
        self._atomic(key, lambda old: ({'kind': 'review_login', 'expires_at': time.time()+120, 'used': False}, None))
        return token

    def consume_review_login(self, token: str) -> bool:
        key = 'review-login:' + hashlib.sha256(token.encode()).hexdigest()
        def update(old):
            if not old or old.get('used') or old['expires_at'] < time.time():
                return None, False
            old['used'] = True
            return old, True
        return self._atomic(key, update)
