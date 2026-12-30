"""Durable mailbox mirror, separate from human-review audit and model jobs.

SQLite belongs on the server's persistent volume. It is not an in-memory cache,
nor does a local file imply that a cloud deployment/backup has happened.
"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
import threading
from app import mail_disposition
from app.email_parser import seel_statement
import time
import zlib
from app import history_tiers
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

CUTOFF_MS = int(datetime.fromisoformat('2026-12-02T00:00:00+08:00').timestamp()*1000)

_schema_lock=threading.Lock()


def _customer_ms(turns, mid):
    for turn in reversed(turns):
        if mid and turn.get('id') != mid:
            continue
        if (turn.get('is_support') or turn.get('role') in ('support', 'draft')
                or turn.get('is_draft') or turn.get('profile_eligible') is False):
            continue
        return int(turn.get('received_ms') or 0)
    return 0


def _listed_summary(raw, *, rating_at=None):
    # Project legacy pending notices on read. Never rewrite history or discard draft metadata.
    row = json.loads(raw)
    if row.get('reply_state') == 'pending' and seel_statement(
            row.get('sender') or row.get('customer'), row.get('subject')):
        row.update(reply_state='notice', notice_reason='seel_weekly_statement')
    if rating_at is not None or row.get('reply_state')=='pending':
        from app.mail_priority import fields
        row.update(fields(row,*(rating_at or (row.get('latest_customer_message_id'),None))))
    # Evidence pointers, extraction status and cache keys are server-internal.
    row.pop('ad_decision',None)
    row.pop('ad_input',None)
    row.pop('ad_pending_until',None)
    row.pop('ad_can_suppress',None)
    row.pop('ad_prior_key',None)
    row.pop('ticket_triage',None)
    row.pop('triage_input_hash',None)
    row['customer_received_ms']=row.get('latest_customer_ms') or None
    row.update(channel='official',channel_label='官网邮箱',channel_reason='',channel_url=None,
               can_send=os.getenv('HUMAN_SEND_ENABLED','').lower()=='true',phone_hit=None,deadline_ms=None)
    return row


_SEEL = """(instr(lower(t.summary),'merchant@seel.com')>0 AND seel_statement(
    coalesce(nullif(json_extract(t.summary,'$.sender'),''),t.customer),
    coalesce(nullif(json_extract(t.summary,'$.subject'),''),t.subject)))"""
_CUSTOMER_MS = """coalesce(json_extract(t.summary,'$.latest_customer_ms'),
    legacy_customer_ms(t.id,t.snapshot,json_extract(t.summary,'$.latest_customer_message_id')))"""


class MailArchive:
    def __init__(self, path, mailbox, *, read_only=False):
        self.path=str(path);self.mailbox=mailbox.lower()
        self.read_only=read_only
        if read_only:return
        self._schema(path)
        self._migrate_notices()

    from app.stability_schema import once

    @once
    def _schema(self, path):
        Path(path).parent.mkdir(parents=True,exist_ok=True)
        with _schema_lock,self.connection() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS mail_threads(
              mailbox TEXT, id TEXT, subject TEXT, customer TEXT, state TEXT, latest_ms INTEGER,
              recent INTEGER, summary TEXT, snapshot BLOB, updated REAL, PRIMARY KEY(mailbox,id));
            CREATE INDEX IF NOT EXISTS mail_list ON mail_threads(mailbox,recent,state,latest_ms DESC);
            CREATE INDEX IF NOT EXISTS mail_pending_page ON mail_threads(mailbox,state,latest_ms DESC,id);
            CREATE TABLE IF NOT EXISTS mail_people(mailbox TEXT,email TEXT,thread_id TEXT,
              PRIMARY KEY(mailbox,email,thread_id));
            CREATE TABLE IF NOT EXISTS mail_repair(
              mailbox TEXT, thread_id TEXT, stage TEXT, attempts INTEGER, status TEXT,
              error TEXT, next_retry REAL, PRIMARY KEY(mailbox,thread_id));
            CREATE INDEX IF NOT EXISTS mail_due ON mail_repair(mailbox,status,next_retry);
            CREATE TABLE IF NOT EXISTS mail_inbound_draft(
              mailbox TEXT NOT NULL, thread_id TEXT NOT NULL, message_id TEXT NOT NULL,
              PRIMARY KEY(mailbox,thread_id,message_id));
            CREATE TABLE IF NOT EXISTS mail_sync(mailbox TEXT PRIMARY KEY,state TEXT);
            CREATE TABLE IF NOT EXISTS message_file_readings(mailbox TEXT,thread_id TEXT,message_id TEXT,part_index INTEGER,
              filename TEXT,engine TEXT,status TEXT,value BLOB,PRIMARY KEY(mailbox,thread_id,message_id,part_index,filename,engine));
            CREATE TABLE IF NOT EXISTS file_readings(mailbox TEXT,hash TEXT,engine TEXT,value BLOB,
              PRIMARY KEY(mailbox,hash,engine));
            CREATE TABLE IF NOT EXISTS mail_sync_page_done(
              mailbox TEXT NOT NULL, stage TEXT NOT NULL, page TEXT NOT NULL,
              thread_id TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(mailbox,stage,thread_id));
            CREATE TABLE IF NOT EXISTS mail_raw(mailbox TEXT,id TEXT,value BLOB,PRIMARY KEY(mailbox,id));''')
            db.executescript(mail_disposition.SCHEMA)
            from app import activation_recovery, chinese_reading, stored_mail
            db.executescript(chinese_reading.SCHEMA)
            db.executescript(stored_mail.SCHEMA)
            db.executescript(activation_recovery.SCHEMA)
            db.execute('CREATE TABLE IF NOT EXISTS mail_migrations(mailbox TEXT,name TEXT,PRIMARY KEY(mailbox,name))')
        os.chmod(self.path,0o600)

    def _migrate_notices(self):
        # A restored legacy archive can have the same inode but no migration marker.
        with self.connection() as db:
            migration='classify_shopify_payout_v1'
            if db.execute('SELECT 1 FROM mail_migrations WHERE mailbox=? AND name=?',(self.mailbox,migration)).fetchone() is None:
                from app.email_parser import shopify_notice
                db.execute('BEGIN IMMEDIATE')
                for tid,raw in db.execute("SELECT id,summary FROM mail_threads WHERE mailbox=? AND state='pending' AND customer LIKE '%@shopify.com%'",(self.mailbox,)).fetchall():
                    summary=json.loads(raw)
                    if shopify_notice({'from':summary.get('sender',''),'subject':summary.get('subject','')}):
                        summary.update(reply_state='notice',notice_reason='shopify_payout',has_agent_draft=False)
                        db.execute('UPDATE mail_threads SET state=?,summary=? WHERE mailbox=? AND id=?',('notice',json.dumps(summary,ensure_ascii=False),self.mailbox,tid))
                db.execute('INSERT OR IGNORE INTO mail_migrations VALUES (?,?)',(self.mailbox,migration))

    @contextmanager
    def connection(self):
        db=(sqlite3.connect(Path(self.path).resolve().as_uri()+'?mode=ro',uri=True,timeout=3)
            if self.read_only else sqlite3.connect(self.path,timeout=30))
        db.row_factory=sqlite3.Row
        self.install_read_functions(db)
        try:
            with db:yield db
        finally:db.close()

    @staticmethod
    def install_read_functions(db):
        # Old mirrors have a message ID but no inbound timestamp. Decode only indexed
        # recent candidates, once per read transaction. Keep no bodies in the cache.
        times = {}
        def legacy_customer_ms(tid, snapshot, mid):
            if tid not in times:
                turns=json.loads(zlib.decompress(snapshot)).get('turns',[])
                times[tid] = _customer_ms(turns,mid) or _customer_ms(turns,None)
            return times[tid]
        def exact_customer_ms(tid,snapshot,mid):
            key=(tid,mid)
            if key not in times:
                times[key]=_customer_ms(json.loads(zlib.decompress(snapshot)).get('turns',[]),mid) if mid else 0
            return times[key]
        db.create_function('exact_customer_ms',3,exact_customer_ms)
        db.create_function('legacy_customer_ms',3,legacy_customer_ms)
        db.create_function('seel_statement',2,seel_statement)
    def state(self):
        with self.connection() as db:row=db.execute('SELECT state FROM mail_sync WHERE mailbox=?',(self.mailbox,)).fetchone()
        return json.loads(row[0]) if row else {'phase':'recent','token':'','history_id':'','pages':0,'synced_threads':0}

    def pending_recent_ids(self):
        with self.connection() as db:
            return [row[0] for row in db.execute(
                "SELECT id FROM mail_threads WHERE mailbox=? AND state='pending' AND recent=1 ORDER BY id",
                (self.mailbox,))]

    def _guard(self, db):
        from app.mail_sync import fence
        guard=fence.get()
        if guard:
            guard()

    def _checkpoint(self, db, tid):
        from app.mail_sync import delta_receipt
        receipt=delta_receipt.get()
        if receipt and receipt[0]==self.mailbox and receipt[3]==tid:
            db.execute('INSERT OR REPLACE INTO mail_sync_page_done VALUES (?,?,?,?,?)',receipt)

    def failures(self, due=False, limit=100,offset=0):
        with self.connection() as db:
            query='SELECT thread_id,stage,attempts,status,error,next_retry FROM mail_repair WHERE mailbox=?'
            args=[self.mailbox]
            if due:
                query+=" AND status='retry' AND next_retry<=?"
                args.append(time.time())
            return [dict(r) for r in db.execute(query+' ORDER BY next_retry,thread_id LIMIT ? OFFSET ?',(*args,limit,offset))]

    def repair(self, tid, stage='', error='', retry=False):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._guard(db)
            if error:self._checkpoint(db,tid)
            if not error:
                db.execute('DELETE FROM mail_repair WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
                return
            old=db.execute('SELECT attempts FROM mail_repair WHERE mailbox=? AND thread_id=?',(self.mailbox,tid)).fetchone()
            if old and not retry:
                return
            attempts=(old[0] if old else 0)+int(retry)
            db.execute('INSERT OR REPLACE INTO mail_repair VALUES (?,?,?,?,?,?,?)',
                       (self.mailbox,tid,stage,attempts,'failed' if attempts>=3 else 'retry',error,
                        0 if attempts>=3 else time.time()+60*2**attempts))

    def update_state(self, **values):
        arrivals = tuple(values.pop('inbound_arrivals', ()))
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._guard(db)
            row=db.execute('SELECT state FROM mail_sync WHERE mailbox=?',(self.mailbox,)).fetchone()
            state=json.loads(row[0]) if row else self.state()
            if 'history_id' in values or 'token' in values:
                from app.mail_sync import delta_page
                old_page=delta_page(state.get('history_id'),state.get('token'))
                new_page=delta_page(values.get('history_id',state.get('history_id')),values.get('token',state.get('token')))
                if old_page!=new_page:
                    db.execute("DELETE FROM mail_sync_page_done WHERE mailbox=? AND stage='delta' AND page=?",(self.mailbox,old_page))
            # Publish only new Gmail message-added events, atomically with the cursor.
            # Neither opening the mirror nor an initial/history sweep enters this outbox.
            db.executemany('INSERT OR IGNORE INTO mail_inbound_draft VALUES (?,?,?)',
                           ((self.mailbox,tid,mid) for tid,mid in arrivals))
            for tid in dict.fromkeys(tid for tid, _ in arrivals):
                self._refresh_thread_reading(db, tid, create=True, arrival=True)
            state.update(values,updated_at=time.time())
            db.execute('INSERT OR REPLACE INTO mail_sync VALUES (?,?)',(self.mailbox,json.dumps(state)))
        return state

    def _refresh_thread_reading(self, db, tid, *, view=None, create=False, priority=0,
                                attachment_engine=None, prior=None, prior_readings=None, arrival=False):
        """Queue only the changed version, in the same transaction as its mirror."""
        from app import chinese_reading
        if not chinese_reading.enabled():
            return
        known = db.execute("""SELECT 1 FROM mail_chinese_reading
            WHERE mailbox=? AND thread_id=? AND message_id=? AND mode=?""",
            (self.mailbox, tid, chinese_reading.THREAD_MESSAGE_ID, chinese_reading.THREAD_MODE)).fetchone()
        if not known and not create:
            return
        db.execute('SAVEPOINT refresh_thread_summary')
        try:
            previous = None
            if attachment_engine is None:
                entry = chinese_reading.archive_thread_source(self, tid, view)
                if prior is not None:
                    old_view = json.loads(zlib.decompress(prior['snapshot']))
                    old_view['reply_state'] = prior['state']
                    previous = chinese_reading.archive_thread_source(self, tid, old_view)
            else:
                source = view if view is not None else self.get(tid, include_state=True)
                readings = self._message_readings(db, tid, attachment_engine)
                entry = chinese_reading.thread_source(
                    {**source, 'attachment_readings': readings} if source else None,
                    self.mailbox, tid)
                if prior_readings is not None and source:
                    previous = chinese_reading.thread_source(
                        {**source, 'attachment_readings': prior_readings}, self.mailbox, tid)
            if entry is not None:
                changed = (prior is not None or prior_readings is not None) and (
                    previous is None or previous.revision != entry.revision)
                chinese_reading.enqueue_thread(db, self.mailbox, entry, create=create,
                                               priority=priority, force=changed)
            elif known:
                chinese_reading.cancel_thread(db, self.mailbox, tid)
            elif arrival:
                db.execute("""INSERT OR IGNORE INTO mail_chinese_reading
                    (mailbox,thread_id,message_id,mode) VALUES (?,?,?,?)""",
                    (self.mailbox,tid,chinese_reading.THREAD_MESSAGE_ID,chinese_reading.THREAD_MODE))
        except Exception:
            # Optional reading must not roll back the authoritative mail mirror.
            db.execute('ROLLBACK TO refresh_thread_summary')
            from app.stability import alert
            alert('chinese_reading_cache_failed')
            if arrival and not known:
                db.execute("""INSERT OR IGNORE INTO mail_chinese_reading
                    (mailbox,thread_id,message_id,mode) VALUES (?,?,?,?)""",
                    (self.mailbox,tid,chinese_reading.THREAD_MESSAGE_ID,chinese_reading.THREAD_MODE))
        finally:
            db.execute('RELEASE refresh_thread_summary')

    def save(self, view, summary, people, raw=None):
        turns=view.get('turns') or []
        latest=max((int(t.get('received_ms',0)) for t in turns),default=0)
        recent=int(any(int(t.get('received_ms',0))>=CUTOFF_MS for t in turns))
        value={**view,'source':'mail_archive','archived_at':time.time()}
        summary={**summary,'id':view['thread_id'],'thread_id':view['thread_id'],'received_ms':latest}
        from app import stored_mail
        text_version = stored_mail.revision(view) if stored_mail.enabled() else None
        from app.mail_priority import projection
        mid=summary.get('latest_customer_message_id') or (turns[-1].get('id') if turns else '')
        if mid:
            summary.setdefault('latest_customer_message_id',mid)
        summary.update(projection(view,summary,self.mailbox))
        from app.mail_ad_gate import queue_deadline
        deadline = queue_deadline() if summary.get('ad_can_suppress') and summary.get('reply_state')=='pending' else 0
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._guard(db)
            self._checkpoint(db,view['thread_id'])
            summary['latest_customer_ms'] = _customer_ms(turns, summary.get('latest_customer_message_id')) or _customer_ms(turns,None)
            if summary.get('reply_state') == 'pending':
                summary['latest_customer_ms'] = _customer_ms(turns, mid)
                summary.setdefault('subject', view.get('subject',''))
            old=db.execute('SELECT latest_ms,summary,snapshot,state FROM mail_threads WHERE mailbox=? AND id=?',
                           (self.mailbox,view['thread_id'])).fetchone()
            # Both copies must represent the same Gmail snapshot. When available,
            # historyId also orders equal-timestamp changes (labels, deletions).
            version=int((raw or {}).get('historyId') or 0)
            old_summary=json.loads(old['summary']) if old else {}
            same_gate = summary.get('ad_input') and summary['ad_input']==old_summary.get('ad_input')
            summary['ad_pending_until'] = old_summary.get('ad_pending_until',0) if same_gate else deadline
            summary.pop('ad_decision',None)
            gate = old_summary.get('ad_decision') or {}
            if isinstance(gate,dict) and mid and gate.get('mid') == mid and gate.get('key') and gate['key'] == summary.get('ad_input'):
                summary['ad_decision'] = gate
            summary.pop('ticket_triage',None)
            previous_triage=old_summary.get('ticket_triage') or {}
            if (mid and previous_triage.get('mid')==mid and previous_triage.get('input_hash')
                    and previous_triage['input_hash']==summary.get('triage_input_hash')):
                summary['ticket_triage']=previous_triage
            previous=int(old_summary.get('gmail_history_id') or 0)
            # Only transport an explicit override for the identical inbound turn.
            summary.pop('priority_override',None)
            if mid and (old_summary.get('priority_override') or {}).get('message_id')==mid:
                summary['priority_override']=old_summary['priority_override']
            if old and ((version and previous and version<previous)
                        or (latest<old['latest_ms'] and not (version and previous and version>previous))):
                return False
            if version:
                summary['gmail_history_id']=version
            decision=mail_disposition.current(db,self.mailbox,view['thread_id'],mid)
            summary=mail_disposition.apply(summary,decision)
            if raw is not None:
                db.execute('INSERT OR REPLACE INTO mail_raw VALUES (?,?,?)',
                           (self.mailbox,view['thread_id'],zlib.compress(json.dumps(raw,ensure_ascii=False).encode())))
            reply_state = summary.get('reply_state', 'notice')
            db.execute('INSERT OR REPLACE INTO mail_threads VALUES (?,?,?,?,?,?,?,?,?,?)',
                (self.mailbox,view['thread_id'],view.get('subject',''),summary.get('customer',''),
                 reply_state,latest,recent,json.dumps(summary,ensure_ascii=False),
                 zlib.compress(json.dumps(value,ensure_ascii=False).encode()),time.time()))
            if text_version is not None:
                stored_mail.enqueue(db,self.mailbox,view['thread_id'],text_version)
            self._refresh_thread_reading(db, view['thread_id'],
                                         view={**value, 'reply_state': reply_state}, prior=old)
            db.execute('DELETE FROM mail_people WHERE mailbox=? AND thread_id=?',(self.mailbox,view['thread_id']))
            db.executemany('INSERT OR IGNORE INTO mail_people VALUES (?,?,?)',
                          [(self.mailbox,p.lower(),view['thread_id']) for p in set(people)])
        return True
    def backfill_priorities(self, limit=16, thread_id=None):
        """Rate bounded legacy mirror rows outside the write lock, never read Gmail."""
        from app.mail_priority import projection, VERSION
        from app.away_receipt import stale_projection_sql
        where="mailbox=? AND state='pending' AND recent=1 AND (coalesce(json_extract(summary,'$.priority_version'),0)<? OR "+stale_projection_sql(VERSION)+")"
        params=[self.mailbox,VERSION]
        if thread_id is not None:
            where+=" AND id=?"
            params.append(thread_id)
        with self.connection() as db:
            rows=db.execute("SELECT id,summary,updated FROM mail_threads WHERE "+where+
                            " ORDER BY latest_ms DESC LIMIT ?",[*params,limit]).fetchall()
        count=0
        for tid,raw,updated in rows:
            # Load only one body at a time. A concurrent sync or disposition must win.
            with self.connection() as db:
                row=db.execute("SELECT snapshot FROM mail_threads WHERE mailbox=? AND id=? AND updated=?",
                               (self.mailbox,tid,updated)).fetchone()
            if not row:continue
            summary=json.loads(raw)
            try:
                view=json.loads(zlib.decompress(row[0]))
                from app.away_receipt import standalone
                if (summary.get('priority_version') == VERSION
                        and not standalone(view, summary.get('latest_customer_message_id'))):
                    values={'away_receipt_checked':True}
                else:
                    values=projection(view,summary,self.mailbox)
            except (ValueError,TypeError,zlib.error):
                if summary.get('priority_version') == VERSION:
                    continue  # An unreadable existing V7 snapshot cannot justify a change.
                values={'priority_version':VERSION,'priority_code':None,'business_priority':None}
            with self.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                self._guard(db)
                if 'priority_version' in values and summary.get('triage_input_hash') != values.get('triage_input_hash'):
                    summary.pop('ticket_triage',None)
                count+=db.execute("UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=? AND updated=? AND summary=?",
                                  (json.dumps({**summary,**values},ensure_ascii=False),self.mailbox,tid,updated,raw)).rowcount
        return count

    def turn_rating(self,tid,mid,*,edit=None):
        from app.mail_priority import fields
        from fastapi import HTTPException
        import uuid
        self.backfill_priorities(limit=1,thread_id=tid)
        with self.connection() as db:
            if edit is not None:
                db.execute('BEGIN IMMEDIATE')
                from app.mailboxes import recheck
                recheck()
            row=db.execute('SELECT summary FROM mail_threads WHERE mailbox=? AND id=?',(self.mailbox,tid)).fetchone()
            if not row:raise HTTPException(404,'当前邮箱没有此会话。')
            summary=json.loads(row[0])
            if not mid or mid!=summary.get('latest_customer_message_id'):
                raise HTTPException(409,'客户来信已更新，请刷新后核对。')
            if edit is not None:
                revision,priority,reason,actor=edit
                if summary.get('reply_state')!='pending' or fields(summary,mid)['priority_revision']!=revision:
                    raise HTTPException(409,'待办状态或人工评分已变化，请刷新。')
                override=dict(message_id=mid,priority=priority,reason=reason,revision=uuid.uuid4().hex)
                summary['priority_override']=override
                db.execute('UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=?',
                           (json.dumps(summary,ensure_ascii=False),self.mailbox,tid))
                db.execute("""CREATE TABLE IF NOT EXISTS mail_priority_audit
                    (mailbox TEXT,thread_id TEXT,message_id TEXT,revision TEXT PRIMARY KEY,
                    priority INTEGER,reason TEXT,actor TEXT,created REAL)""")
                db.execute('INSERT INTO mail_priority_audit VALUES (?,?,?,?,?,?,?,?)',
                           (self.mailbox,tid,mid,override['revision'],priority,reason,actor,time.time()))
            return {'message_id':mid,**fields(summary,mid)}

    def remove(self, tid):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._guard(db)
            self._checkpoint(db,tid)
            db.execute('DELETE FROM mail_threads WHERE mailbox=? AND id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_people WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_raw WHERE mailbox=? AND id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_chinese_reading WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_thread_summary_checkpoint WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_history_text WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_profile_enrichment WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
            db.execute('DELETE FROM mail_activation_recovery WHERE mailbox=? AND thread_id=?',(self.mailbox,tid))
    def get(self, tid, *, include_state=False, history=False):
        with self.connection() as db:
            row=db.execute('''SELECT snapshot,summary,state,
                CASE WHEN ? AND latest_ms>0 AND latest_ms<? THEN
                (SELECT value FROM mail_raw r WHERE r.mailbox=t.mailbox AND r.id=t.id) END AS original
                FROM mail_threads t WHERE mailbox=? AND id=?''',
                (history,int(time.time()*1000)-90*history_tiers.DAY,self.mailbox,tid)).fetchone()
        if not row:return None
        value=json.loads(zlib.decompress(row['snapshot']))
        if include_state:
            summary=json.loads(row['summary'])
            value.update(reply_state=row['state'], latest_customer_message_id=summary.get('latest_customer_message_id'),
                         last_reply_message_id=summary.get('last_reply_message_id'),
                         gmail_history_id=summary.get('gmail_history_id'))
        if history:
            info=history_tiers.present(self.mailbox,value,json.loads(row['summary']),raw_loader=lambda:row['original'],archive=self)
            if info:value['history_view']=info
        if row['state']=='no_reply':
            value.update(reply_state='no_reply',disposition=json.loads(row['summary'])['disposition'])
        return value
    def note_supplement(self,tid,parent_id,did):
        if not parent_id or not did:return
        with self.connection() as db:
            db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.has_supplement_draft',json('true'),'$.draft_id',?)
                           WHERE mailbox=? AND id=? AND state='replied'
                           AND json_extract(summary,'$.last_reply_message_id')=?""",(did,self.mailbox,tid,parent_id))

    def visible(self,ids):
        if not ids:return {'items':[],'missing':[]}
        with self.connection() as db:
            rows=db.execute("SELECT id,summary FROM mail_threads WHERE mailbox=? AND id IN ("+
                            ",".join("?" for _ in ids)+")",(self.mailbox,*ids)).fetchall()
        found={row['id']:_listed_summary(row['summary']) for row in rows}
        keys=('id','thread_id','reply_state','latest_customer_message_id','last_reply_message_id',
              'has_agent_draft','has_supplement_draft','received_ms','latest_customer_ms','disposition',
              'draft_id','subject','customer','sender','date','gmail_history_id','customer_received_ms','channel','channel_label')
        return {'items':[{k:found[i][k] for k in keys if k in found[i]} for i in ids if i in found],
                'missing':[i for i in ids if i not in found]}

    def list_filter(self,state,query,scope):
        where='t.mailbox=?';args=[self.mailbox]
        if scope=='recent':where+=' AND t.recent=1'
        if state == 'notice':
            where += f" AND (t.state='notice' OR (t.state='pending' AND {_SEEL}))"
        elif state!='all':
            where+=' AND t.state=?';args.append(state)
        if state == 'pending':
            where += f' AND NOT {_SEEL}'
            if scope == 'recent':
                where += f' AND {_CUSTOMER_MS} >= ?'
                args.append(CUTOFF_MS)
        if query.strip():
            where+=' AND (instr(lower(t.subject),lower(?))>0 OR instr(lower(t.customer),lower(?))>0 OR instr(lower(t.summary),lower(?))>0)'
            args.extend([query]*3)
        return where,args

    def pending_page(self, query, draft_filter, cursor=None, limit=100,sort='newest'):
        """Pending work is always recent, including requests from older archive-scope clients."""
        if not cursor and not self.read_only:
            self.backfill_priorities(limit=16)
        where,args = self.list_filter('pending', query, 'recent')
        if draft_filter != 'all':
            where += " AND COALESCE(json_extract(t.summary,'$.has_agent_draft'),0)=?"
            args.append(int(draft_filter == 'ready'))
        with self.connection() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT COUNT(*) FROM mail_threads t WHERE '+where,args).fetchone()[0]
            ascending = sort in ('waiting','oldest')
            direction,op = ('ASC','>') if ascending else ('DESC','<')
            if cursor:
                ms, tid = cursor
                where += f' AND ({_CUSTOMER_MS} {op} ? OR ({_CUSTOMER_MS} = ? AND id > ?))'
                args.extend([ms, ms, tid])
            rows = db.execute(f'SELECT {_CUSTOMER_MS} AS customer_ms,id,summary FROM mail_threads t WHERE '+where+
                              f' ORDER BY customer_ms {direction},id LIMIT ?', [*args,limit+1]).fetchall()
        token = ''
        if len(rows)>limit:
            last = rows[limit-1]
            token = str(last['customer_ms'])+':'+last['id']
        return {'threads':[{**_listed_summary(r['summary']),'customer_received_ms':r['customer_ms']} for r in rows[:limit]], 'total':total,
                'next_page_token':token}

    def search(self,state='all',query='',offset=0,limit=100,scope=None,sort=None):
        scope=scope or ('archive' if state=='no_reply' else 'recent')
        if state=='no_reply':return mail_disposition.search(self,query,offset,limit,scope,sort)
        where,args=self.list_filter(state,query,scope)
        with self.connection() as db:
            total=db.execute('SELECT COUNT(*) FROM mail_threads t WHERE '+where,args).fetchone()[0]
            order='latest_ms DESC,id'
            if sort:
                direction='ASC' if sort in ('oldest','waiting') else 'DESC'
                order=f'nullif(customer_ms,0) {direction} NULLS LAST,id'
            rows=db.execute(f'SELECT summary,{_CUSTOMER_MS} AS customer_ms FROM mail_threads t WHERE '+where+' ORDER BY '+order+' LIMIT ? OFFSET ?',
                            [*args,limit,offset]).fetchall()
        return {'threads':[{**_listed_summary(row[0]),'customer_received_ms':row[1] or None} for row in rows],'total':total,
                'next_offset':offset+len(rows) if offset+len(rows)<total else None}
    def customer(self,email,offset=0):
        with self.connection() as db:
            rows=db.execute('''SELECT t.summary FROM mail_threads t JOIN mail_people p
              ON t.mailbox=p.mailbox AND t.id=p.thread_id WHERE p.mailbox=? AND p.email=?
              ORDER BY t.latest_ms DESC,t.id LIMIT 100 OFFSET ?''',(self.mailbox,email.lower(),offset)).fetchall()
        return [_listed_summary(r[0]) for r in rows]
    def customer_page(self,email,offset=0):
        rows=self.customer(email,offset)
        with self.connection() as db:
            total=db.execute('SELECT COUNT(*) FROM mail_people WHERE mailbox=? AND email=?',
                             (self.mailbox,email.lower())).fetchone()[0]
        return rows,offset+len(rows) if offset+len(rows)<total else None

    def status(self):
        with self.connection() as db:
            total,recent=db.execute('SELECT COUNT(*),COALESCE(SUM(recent),0) FROM mail_threads WHERE mailbox=?',(self.mailbox,)).fetchone()
        return {**self.state(),'cutoff':'2026-12-02T00:00:00+08:00','cutoff_ms':CUTOFF_MS,
                'total_threads':total,'recent_threads':recent,'storage':'persistent_disk',
                'cloud_verified':os.getenv('ARCHIVE_STORAGE_CONFIRMED','')=='server-volume','storage_bytes':Path(self.path).stat().st_size+sum(p.stat().st_size for p in [Path(self.path+'-wal')] if p.exists()),'older_archive':'complete' if self.state().get('older_complete') else 'in_progress' if os.getenv('MAIL_ARCHIVE_OLDER','').lower()=='true' else 'awaiting_server_configuration'}
    def save_message_reading(self,tid,engine,row,*,local_image=False,upgrade_retry_after=None):
        if not tid or not row.get('message_id') or not isinstance(row.get('index'),int):
            return row
        key=(self.mailbox,tid,row['message_id'],row['index'],row['filename'],engine)
        with self.connection() as db:
            from app import chinese_reading
            from app.document_reading import ENGINE
            db.execute('BEGIN IMMEDIATE')
            prior_readings = None
            if (engine == ENGINE and chinese_reading.enabled() and db.execute(
                "SELECT 1 FROM mail_chinese_reading WHERE mailbox=? AND thread_id=? AND mode=?",
                (self.mailbox,tid,chinese_reading.THREAD_MODE)).fetchone()):
                prior_readings = self._message_readings(db,tid,engine)
            if local_image:
                # Merge against the latest per-message reading, including any
                # Vision result saved while local OCR was running.
                stored=db.execute('''SELECT value FROM message_file_readings WHERE mailbox=? AND thread_id=?
                    AND message_id=? AND part_index=? AND filename=? AND engine=?''',key).fetchone()
                previous=json.loads(zlib.decompress(stored[0])) if stored else None
                if upgrade_retry_after is not None:
                    from app.document_reading import IMAGE_ENGINE
                    if previous and previous.get('image_engine')==IMAGE_ENGINE:
                        return previous
                    row={**(previous or row),'image_upgrade_retry_after':upgrade_retry_after}
                elif previous and row.get('image_evidence') and row['status']=='read':
                    from app.image_evidence import preserve_vision
                    row=preserve_vision(previous,row)
            payload=zlib.compress(json.dumps(row,ensure_ascii=False).encode())
            changed=db.execute("""INSERT INTO message_file_readings VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(mailbox,thread_id,message_id,part_index,filename,engine) DO UPDATE
                SET value=excluded.value,status=excluded.status
                WHERE message_file_readings.status!='read' OR excluded.status='read'""",
                (*key,row['status'],payload)).rowcount
            if changed and prior_readings is not None:
                self._refresh_thread_reading(db, tid, attachment_engine=engine, prior_readings=prior_readings)
        return row

    def message_readings(self,tid,engine):
        with self.connection() as db:
            return self._message_readings(db,tid,engine)

    def _message_readings(self,db,tid,engine):
        rows=db.execute("SELECT value FROM message_file_readings WHERE mailbox=? AND thread_id=? AND engine=? ORDER BY message_id,part_index",
                        (self.mailbox,tid,engine))
        return [json.loads(zlib.decompress(row[0])) for row in rows]

    def reading(self,content,engine):
        key=hashlib.sha256(content).hexdigest()
        with self.connection() as db:
            row=db.execute('SELECT value FROM file_readings WHERE mailbox=? AND hash=? AND engine=?',(self.mailbox,key,engine)).fetchone()
        return json.loads(zlib.decompress(row[0])) if row else None
    def save_reading(self,content,engine,value):
        key=hashlib.sha256(content).hexdigest()
        with self.connection() as db:
            db.execute('INSERT OR REPLACE INTO file_readings VALUES (?,?,?,?)',
                       (self.mailbox,key,engine,zlib.compress(json.dumps(value,ensure_ascii=False).encode())))

    def trim_vision_cache(self,prefix,limit):
        # Only prune recomputable model cache entries, never message evidence.
        with self.connection() as db:
            db.execute('''DELETE FROM file_readings WHERE rowid IN (
                SELECT rowid FROM file_readings WHERE mailbox=? AND engine GLOB ?
                ORDER BY rowid DESC LIMIT -1 OFFSET ?)''',(self.mailbox,prefix+'*',limit))
