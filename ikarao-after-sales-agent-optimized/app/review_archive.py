"""Local, durable conversation snapshots and human review history (no credentials)."""
from __future__ import annotations
import json
from contextlib import contextmanager
import os
import sqlite3
import time
import uuid
from pathlib import Path


class ReviewArchive:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS conversations (
              id TEXT PRIMARY KEY, subject TEXT NOT NULL, customer TEXT NOT NULL,
              updated_at REAL NOT NULL, search_text TEXT NOT NULL, snapshot TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS review_events (
              id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, draft_id TEXT NOT NULL,
              action TEXT NOT NULL, created_at REAL NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS review_event_thread ON review_events(thread_id,created_at DESC);
            CREATE INDEX IF NOT EXISTS conversation_updated ON conversations(updated_at DESC);
            ''')
        os.chmod(path, 0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def save_thread(self, view: dict):
        turns = view.get('turns') or []
        if view.get('source') == 'agent_context':
            existing = self.get_thread(view['thread_id'])
            if existing and existing.get('source') == 'gmail':
                full_turns = {t.get('id'): t for t in existing.get('turns', []) if t.get('id')}
                turns = [full_turns.get(t.get('id'), t) for t in turns]
        subject = view.get('subject') or (turns[-1].get('subject', '') if turns else '')
        customers = [t.get('sender') or t.get('from', '') for t in turns if not t.get('is_support') and t.get('role') != 'support']
        customer = view.get('customer') or (customers[-1] if customers else '')
        snapshot = {'thread_id': view['thread_id'], 'subject': subject, 'customer': customer, 'turns': turns,
                    'attachments': view.get('attachments', []), 'source': view.get('source', 'gmail'),
                    'updated_at': time.time()}
        search = '\n'.join([subject, customer, *(t.get('body', '') for t in turns)])
        with self.connection() as db:
            db.execute('INSERT OR REPLACE INTO conversations VALUES (?,?,?,?,?,?)',
                (view['thread_id'], subject, customer, snapshot['updated_at'], search,
                 json.dumps(snapshot, ensure_ascii=False)))

    def event(self, thread_id: str, draft_id: str, action: str, data: dict):
        with self.connection() as db:
            db.execute('INSERT INTO review_events VALUES (?,?,?,?,?,?)',
                (uuid.uuid4().hex, thread_id, draft_id, action, time.time(), json.dumps(data, ensure_ascii=False)))

    def generated_drafts(self, draft_ids: list[str]) -> set[str]:
        if not draft_ids:
            return set()
        with self.connection() as db:
            rows = db.execute('SELECT DISTINCT draft_id FROM review_events WHERE action=? AND draft_id IN (' +
                              ','.join('?' for _ in draft_ids) + ')', ('generated', *draft_ids)).fetchall()
        return {row['draft_id'] for row in rows}

    def get_thread(self, thread_id: str) -> dict | None:
        with self.connection() as db:
            row = db.execute('SELECT snapshot FROM conversations WHERE id=?', (thread_id,)).fetchone()
            events = db.execute('SELECT id,draft_id,action,created_at,data FROM review_events WHERE thread_id=? ORDER BY created_at DESC LIMIT 100', (thread_id,)).fetchall()
        if not row:
            return None
        return {**json.loads(row['snapshot']), 'events': [dict(e, data=json.loads(e['data'])) for e in events]}

    def search(self, query: str = '', offset: int = 0, limit: int = 25) -> dict:
        query = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        with self.connection() as db:
            rows = db.execute("SELECT id,subject,customer,updated_at FROM conversations WHERE search_text LIKE ? ESCAPE '\\' ORDER BY updated_at DESC LIMIT ? OFFSET ?", ('%' + query + '%', limit + 1, offset)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM conversations WHERE search_text LIKE ? ESCAPE '\\'", ('%' + query + '%',)).fetchone()[0]
        return {'records': [dict(r) for r in rows[:limit]], 'total': total,
                'next_offset': offset + limit if len(rows) > limit else None}

    def save_generated(self, context: dict, result: dict, draft_id: str):
        # Attachments are metadata only; do not persist binary media or secrets.
        files = [{k: a[k] for k in ('filename', 'mime_type', 'size', 'download_status') if k in a}
                 for a in context.get('attachments', [])]
        self.save_thread({**context, 'attachments': files, 'source': 'agent_context',
                          'customer': context.get('sender', '')})
        self.event(context['thread_id'], draft_id, 'generated', {
            k: result[k] for k in ('draft_reply', 'internal_summary', 'evidence', 'tool_calls',
                                   'status_label', 'detected_category', 'llm_provider', 'llm_model') if k in result})
