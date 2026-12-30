"""Local, durable conversation snapshots and human review history (no credentials)."""
from __future__ import annotations
import json
from contextlib import contextmanager
import os
import sqlite3
import time
import uuid
from pathlib import Path


def review_scores(plan):
    """Keep approved display fields and the versioned turn assessment."""
    if not isinstance(plan, dict):
        return {}
    scores = {}
    if plan.get('current_emotion') in ('E1', 'E2', 'E3'):
        scores['current_emotion'] = plan['current_emotion']
    priority = plan.get('priority')
    if type(priority) is int and 1 <= priority <= 5:
        scores['priority'] = priority
    from app.turn_priority import VERSION, POLICY
    if plan.get('priority_version')==VERSION and plan.get('priority_code') in POLICY:
        for key in ('priority_version','priority_code','priority_safety','priority_transport',
                    'priority_irreversible','priority_deadline_ms','priority_day_end_ms','priority_action','priority_reason'):
            if key in plan:scores[key]=plan[key]
    return {'support_plan': scores} if scores else {}


def score_message(view):
    """A draft ID and an absent In-Reply-To header cannot identify a customer turn."""
    turns = view.get('turns') or []
    if view.get('stale') or (turns and (turns[-1].get('is_support') or turns[-1].get('role') == 'support')):
        return None
    ids = {v for v in (view.get('latest_message_id'), view.get('latest_customer_message_id'),
                       turns[-1].get('id') if turns else None) if v}
    return ids.pop() if len(ids) == 1 else None


class ReviewArchive:
    def __init__(self, path: str,mailbox=''):
        self.mailbox=mailbox.lower().strip()
        self.path = path
        self._schema(path)

    from app.stability_schema import once

    @once
    def _schema(self, path):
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
            CREATE TABLE IF NOT EXISTS draft_parents(
                mailbox TEXT,thread_id TEXT,parent TEXT,draft_id TEXT,event_id TEXT,
                PRIMARY KEY(mailbox,thread_id,parent));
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
        if 'support_plan' in data:
            data = data.copy()
            data.update(review_scores(data.pop('support_plan')))
        identifier=uuid.uuid4().hex
        with self.connection() as db:
            db.execute('INSERT INTO review_events VALUES (?,?,?,?,?,?)',
                (identifier, thread_id, draft_id, action, time.time(), json.dumps(data, ensure_ascii=False)))
            if self.mailbox and action in ('generated','edited') and data.get('parent_message_id'):
                db.execute('INSERT OR REPLACE INTO draft_parents VALUES (?,?,?,?,?)',
                           (self.mailbox,thread_id,data['parent_message_id'],draft_id,identifier))
            if action=='sent':
                db.execute('DELETE FROM draft_parents WHERE mailbox=? AND thread_id=? AND draft_id=?',
                           (self.mailbox,thread_id,draft_id))
        return identifier

    def forget_hint(self,thread_id,message_id,draft_id):
        # A tombstone prevents legacy fallback from reoffering the same
        # deleted draft. New generated/edited events supersede it normally.
        with self.connection() as db:
            db.execute("INSERT INTO draft_parents VALUES (?,?,?,?,?) ON CONFLICT(mailbox,thread_id,parent) "
                       "DO UPDATE SET event_id='' WHERE draft_id=excluded.draft_id",
                       (self.mailbox,thread_id,message_id,draft_id,''))

    def draft_hint(self,thread_id,message_id,*,stored_metadata=False):
        """A local pointer is never authorization to save, send or overwrite."""
        if not self.mailbox or not message_id:return None
        with self.connection() as db:
            row=db.execute("""SELECT e.id,e.draft_id,e.action,e.data FROM draft_parents p
                LEFT JOIN review_events e ON e.id=p.event_id
                WHERE p.mailbox=? AND p.thread_id=? AND p.parent=?""",
                (self.mailbox,thread_id,message_id)).fetchone()
            if row and not row['data']:return None
            if not row:
                # Legacy events without mailbox evidence are never first paint.
                row=db.execute("""SELECT id,draft_id,action,data FROM review_events
                    WHERE thread_id=? AND action IN ('edited','sent','generated')
                    ORDER BY created_at DESC,rowid DESC LIMIT 1""",(thread_id,)).fetchone()
                if not row or row['action']!='generated':return None
                import hashlib
                data=json.loads(row['data'])
                if ((data.get('reply_focus_review') or {}).get('learning',{}).get('scope')
                        !=hashlib.sha256(self.mailbox.encode()).hexdigest()):return None
            data=json.loads(row['data'])
            if data.get('parent_message_id')!=message_id or not row['draft_id']:return None
            if db.execute("SELECT 1 FROM review_events WHERE thread_id=? AND draft_id=? AND action='sent' LIMIT 1",
                          (thread_id,row['draft_id'])).fetchone():return None
        body=data.get('reply_body') if row['action']=='edited' else data.get('draft_reply')
        from app.quick_reply import is_generic_reply
        from app.support_plan import internal_leak
        if not body or internal_leak(body) or is_generic_reply(body):return None
        hint=dict(draft_id=row['draft_id'],body=body,message_id=message_id,
                  source='last_saved' if row['action']=='edited' else 'generated')
        if stored_metadata:
            hint.update(snapshot_id=row['id'],gmail_revision=data.get('gmail_revision'),
                        saved_envelope={key:data[key] for key in ('to','cc','bcc','subject') if isinstance(data.get(key),str)})
        return hint

    def saved_reply(self,thread_id,message_id):
        """Local first paint only, Gmail revision checks still govern save and send."""
        with self.connection() as db:
            row=db.execute("SELECT action,data FROM review_events WHERE thread_id=? AND action IN ('edited','sent','generated') ORDER BY created_at DESC LIMIT 1",(thread_id,)).fetchone()
        if not row or row['action']!='edited':return None
        data=json.loads(row['data'])
        if data.get('parent_message_id')==message_id:
            from app.mail_display import migrate_authored_signoff
            body=data.get('reply_body')
            return migrate_authored_signoff(body,existing_only=bool(data.get('editable_body'))) if body and data.get('body_version')!='v2' else body
        return None

    def legacy_preview(self, view, language='auto'):
        """None = genuine saved draft; empty dict = verified obsolete machine text."""
        from app.quick_reply import is_generic_reply
        if (view.get('composer_saved') or view.get('manual_supplement') or
                not is_generic_reply(view.get('reply_body') or view.get('body',''))):
            return None
        with self.connection() as db:
            edited=db.execute("SELECT 1 FROM review_events WHERE draft_id=? AND action='edited' LIMIT 1",(view['id'],)).fetchone()
            if edited:
                return None
            generated=db.execute("SELECT data FROM review_events WHERE draft_id=? AND action='generated' ORDER BY created_at DESC LIMIT 1",(view['id'],)).fetchone()
            recorded=json.loads(generated[0]).get('draft_reply','') if generated else ''
            if recorded:
                # Gmail edits outside the workbench may retain the agent MIME
                # header. A different body has no proven machine provenance.
                text=' '.join((view.get('reply_body') or view.get('body','')).split())
                if ' '.join(recorded.split())!=text:
                    return None
            elif not view.get('created_by_agent'):
                return None
            rows=db.execute("SELECT data,id FROM review_events WHERE draft_id=? AND action='replacement_preview' ORDER BY created_at DESC",(view['id'],))
            for row in rows:
                data=json.loads(row[0])
                if (data['base_revision']==view.get('revision') and data['thread_revision']==view.get('thread_revision') and
                        (language=='auto' or data['target_reply_language']==language)):
                    return {**data, 'reviewed_preview_id': row['id']}
        return {}

    def machine_signature(self,view):
        """Only an unedited Gmail draft identical to its recorded generation is eligible."""
        from app.mail_display import split_generated_signature,split_quoted_content
        if view.get('composer_saved') or view.get('manual_supplement'):
            return ''
        body=split_quoted_content(view.get('body',''))[0].strip().replace('\r\n','\n')
        _,footer=split_generated_signature(body)
        if not footer:return ''
        with self.connection() as db:
            row=db.execute("""SELECT action,data FROM review_events WHERE thread_id=? AND draft_id=?
                AND action IN ('generated','edited') ORDER BY created_at DESC LIMIT 1""",(view['thread_id'],view['id'])).fetchone()
        if not row or row['action']!='generated':return ''
        recorded=json.loads(row['data']).get('draft_reply','').strip().replace('\r\n','\n')
        recorded_body=split_quoted_content(recorded)[0].strip()
        return footer if body==recorded_body else ''

    def draft_evidence(self, draft_id, view=None):
        """Use only the newest committed turn for scores, even when it has none."""
        with self.connection() as db:
            thread = view['thread_id'] if view else None
            rows = db.execute("""SELECT data FROM review_events WHERE draft_id=? AND (? IS NULL OR thread_id=?)
                AND action IN ('generated','edited') ORDER BY created_at DESC,rowid DESC""", (draft_id,thread,thread)).fetchall()
        scores = {}
        message = score_message(view) if view else None
        for index, row in enumerate(rows):
            data = json.loads(row['data'])
            bound = index == 0 and message and message == data.get('parent_message_id')
            if bound:
                scores = review_scores(data.get('support_plan'))
            evidence = {k:v for k,v in data.items() if k.startswith('knowledge_') or k in
                        {'attachment_readings','erp_evidence','erp_status','reply_focus_review','target_reply_language','language_repair','requested_language'}}
            # A saved language choice is tied to the exact incoming message.
            # Never revive it from an old generation beneath a later manual edit.
            if not bound:
                evidence.pop('requested_language', None)
            if evidence:
                return evidence | scores
        return scores

    def adopted_preview(self, draft_id, revision, body, actor, actor_id=None, *, view=None, preview_id=None):
        with self.connection() as db:
            rows = db.execute("""SELECT id,thread_id,data FROM review_events WHERE draft_id=?
                AND action IN ('generated_preview','replacement_preview') AND (? IS NULL OR id=?)
                ORDER BY created_at DESC,rowid DESC""", (draft_id,preview_id,preview_id)).fetchall()
        for row in rows:
            data = json.loads(row['data'])
            preview = data.get('preview_body','').strip()
            same_actor = data.get('actor_id') == actor_id if actor_id and data.get('actor_id') else data.get('actor') == actor
            replacement = data.get('generated_replacement') is True
            if not preview or data.get('base_revision') != revision or not (same_actor or replacement):
                continue
            if view and (row['thread_id'] != view['thread_id'] or
                         data.get('thread_revision',view.get('thread_revision')) != view.get('thread_revision')):
                continue
            exact = body.strip() == preview
            if not exact and not preview_id:
                continue
            evidence = {k:v for k,v in data.items() if k.startswith('knowledge_') or k in
                        {'attachment_readings','erp_evidence','erp_status','reply_focus_review','target_reply_language','language_repair','requested_language'}} if exact else {}
            message = score_message(view) if view else None
            bound = message and (message == data.get('parent_message_id') or
                                 (replacement and data.get('thread_revision') and data['thread_revision'] == view.get('thread_revision')))
            if not bound:
                evidence.pop('requested_language', None)
            if bound:
                # Edited text inherits only the turn's scores, never unverified product evidence.
                evidence.update(review_scores(data.get('support_plan')))
                evidence['reviewed_preview_id'] = row['id']
            return evidence
        return {}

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
            events = db.execute("SELECT id,draft_id,action,created_at,data FROM review_events WHERE thread_id=? AND action IN ('generated','generated_preview','edited','sent') ORDER BY created_at DESC LIMIT 100", (thread_id,)).fetchall()
        if not row or not events:
            return None
        return {**json.loads(row['snapshot']), 'events': [dict(e, data=json.loads(e['data'])) for e in events]}

    def search(self, query: str = '', offset: int = 0, limit: int = 25, sent_only: bool = False) -> dict:
        query = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        with self.connection() as db:
            where = "search_text LIKE ? ESCAPE '\\' AND EXISTS (SELECT 1 FROM review_events e WHERE e.thread_id=conversations.id AND e.action IN ('generated','generated_preview','edited','sent'))"
            if sent_only:
                where += " AND EXISTS (SELECT 1 FROM review_events s WHERE s.thread_id=conversations.id AND s.action='sent')"
            rows = db.execute('SELECT id,subject,customer,updated_at FROM conversations WHERE ' + where + ' ORDER BY ' + ("(SELECT MAX(created_at) FROM review_events s WHERE s.thread_id=conversations.id AND s.action='sent')" if sent_only else 'updated_at') + ' DESC LIMIT ? OFFSET ?', ('%' + query + '%', limit + 1, offset)).fetchall()
            total = db.execute('SELECT COUNT(*) FROM conversations WHERE ' + where, ('%' + query + '%',)).fetchone()[0]
        return {'records': [dict(r) for r in rows[:limit]], 'total': total,
                'next_offset': offset + limit if len(rows) > limit else None}

    def save_generated(self, context: dict, result: dict, draft_id: str):
        # Attachments are metadata only; do not persist binary media or secrets.
        files = [{k: a[k] for k in ('filename', 'mime_type', 'size', 'download_status') if k in a}
                 for a in context.get('attachments', [])]
        self.save_thread({**context, 'attachments': files, 'source': 'agent_context',
                          'customer': context.get('sender', '')})
        data = {k: result[k] for k in ('draft_reply', 'internal_summary', 'evidence', 'tool_calls', 'support_plan',
                                   'status_label', 'detected_category', 'llm_provider', 'llm_model', 'attachment_readings',
                                   'knowledge_references','knowledge_status','knowledge_models','knowledge_requires_version',
                                   'erp_evidence','erp_status','human_decision_guarded','reply_focus_review','inquiry_devices',
                                   'target_reply_language','language_repair','requested_language','reply_language_explicit') if k in result}
        data['parent_message_id'] = score_message(context)
        self.event(context['thread_id'], draft_id, 'generated', data)
