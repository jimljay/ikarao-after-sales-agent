"""Durable FIFO discovery, per-order budgets and global MCP dispatch."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import time
import uuid

from app import customer_erp, erp_order_plan as plan
from app.erp_order_archive import OrderArchive
from app.erp_order_transport import QueueTransport

INTERVAL=5
LEASE=90
DISCOVERY_PAGE=64
SCAN_INTERVAL=30
LOG=logging.getLogger(__name__)

SCHEMA="""
CREATE TABLE IF NOT EXISTS erp_lookup_job (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 issuer TEXT NOT NULL, mailbox TEXT NOT NULL, authority TEXT NOT NULL, buyer TEXT NOT NULL,
 email TEXT NOT NULL, order_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 setup_failures INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
 lease TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0, started REAL NOT NULL DEFAULT 0,
 progress TEXT NOT NULL, error TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL,
 UNIQUE(mailbox,authority,buyer,order_id)
);
CREATE INDEX IF NOT EXISTS erp_lookup_ready ON erp_lookup_job(status,due,id);
CREATE TABLE IF NOT EXISTS erp_lookup_source (
 job_id INTEGER NOT NULL, thread TEXT NOT NULL, scope TEXT NOT NULL, revision TEXT NOT NULL,
 platforms TEXT NOT NULL, manual INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(job_id,thread)
);
CREATE INDEX IF NOT EXISTS erp_lookup_sources_scope ON erp_lookup_source(scope,job_id);
CREATE TABLE IF NOT EXISTS erp_lookup_budget (
 issuer TEXT PRIMARY KEY, owner TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
 next_start REAL NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS erp_lookup_global (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL DEFAULT '',
 lease_until REAL NOT NULL DEFAULT 0, next_start REAL NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO erp_lookup_global(singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS erp_lookup_tool_denial (
 issuer TEXT NOT NULL, tool TEXT NOT NULL, error TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(issuer,tool)
);
CREATE TABLE IF NOT EXISTS erp_lookup_event (
 job_id INTEGER NOT NULL, attempt INTEGER NOT NULL, phase TEXT NOT NULL, tool TEXT NOT NULL,
 started REAL NOT NULL, finished REAL NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT 'in_flight',
 error TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(job_id,attempt)
);
CREATE TABLE IF NOT EXISTS erp_lookup_http_event (
 id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, lease TEXT NOT NULL,
 stage TEXT NOT NULL, tool TEXT NOT NULL, started REAL NOT NULL, finished REAL NOT NULL DEFAULT 0,
 outcome TEXT NOT NULL DEFAULT 'in_flight', evidence TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS erp_lookup_http_job ON erp_lookup_http_event(job_id,id);
CREATE TABLE IF NOT EXISTS erp_lookup_discovery (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), binding_signature TEXT NOT NULL,
 cursor INTEGER NOT NULL, highwater INTEGER NOT NULL, initial_done INTEGER NOT NULL, next_cycle REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS erp_lookup_discovery_error (
 mailbox TEXT NOT NULL, thread TEXT NOT NULL, category TEXT NOT NULL, updated REAL NOT NULL,
 PRIMARY KEY(mailbox,thread)
);
CREATE TABLE IF NOT EXISTS erp_lookup_manual (
 id INTEGER PRIMARY KEY AUTOINCREMENT, mailbox TEXT NOT NULL, authority TEXT NOT NULL,
 thread TEXT NOT NULL, revision TEXT NOT NULL, UNIQUE(mailbox,authority,thread,revision)
);
"""


def enabled(settings):
    from app import stored_mail
    from app.erp_compact_profile import authorization_scope
    return (os.getenv('LINGXING_ORDER_QUEUE_ENABLED','true').lower()=='true' and settings.state_backend=='sqlite' and stored_mail.enabled() and settings.lingxing_mode=='mcp'
            and bool(authorization_scope(settings)))


def _json(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def _safe_error(category,message=None):
    return {'category':category,'message':message or category,'phase':'queue'}


def _delay(attempt):
    return 5 * 2**max(0,attempt-1)


class Queue:
    def __init__(self,store):
        self.store=store

    def ensure(self):
        with self.store.db() as db:
            db.executescript(SCHEMA)

    def manually_requested(self,store,thread,revision):
        self.ensure()
        with self.store.db() as db:
            db.execute('INSERT OR IGNORE INTO erp_lookup_manual(mailbox,authority,thread,revision) VALUES (?,?,?,?)',
                       (store.mailbox,store.authority,thread,revision))

    def enqueue(self,store,email,scope,hints,platforms,thread,revision,*,manual=False):
        archive=OrderArchive(store,email)
        existing={hint:archive.read(hint) for hint in hints}
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=list(db.execute('''SELECT s.job_id,s.scope FROM erp_lookup_source s JOIN erp_lookup_job j ON j.id=s.job_id
                WHERE j.mailbox=? AND s.thread=?''',(store.mailbox,thread)))
            linked=[]
            for hint in hints:
                saved=existing[hint]
                db.execute('''INSERT OR IGNORE INTO erp_lookup_job
                    (issuer,mailbox,authority,buyer,email,order_id,status,progress,updated)
                    VALUES (?,?,?,?,?,?,?,?,?)''',
                    (store.issuer,*archive.scope,email,hint,'success' if saved else 'queued',
                     _json({'reused':True} if saved else plan.initial(hint)),now))
                job=db.execute('''SELECT * FROM erp_lookup_job WHERE mailbox=? AND authority=? AND buyer=? AND order_id=?''',
                               (*archive.scope,hint)).fetchone()
                jid=job['id'];linked.append(jid)
                if saved and job['status'] not in {'running','success'} and not _progress(job).get('confirmed'):
                    db.execute("UPDATE erp_lookup_job SET status='success',progress=?,error='{}',updated=? WHERE id=?",
                               (_json({'reused':True}),now,jid))
                elif not saved and job['status']=='inactive' and job['attempts']<plan.MAX_ATTEMPTS:
                    db.execute("UPDATE erp_lookup_job SET status='queued',due=max(due,?),updated=? WHERE id=?",(now,now,jid))
                elif not saved and job['status']=='needs_confirmation':
                    self._accept_manual_match(db,store,archive,job,now)
                db.execute('''INSERT INTO erp_lookup_source VALUES (?,?,?,?,?,?)
                    ON CONFLICT(job_id,thread) DO UPDATE SET
                       scope=excluded.scope,revision=excluded.revision,platforms=excluded.platforms,
                       manual=CASE WHEN revision=excluded.revision THEN max(manual,excluded.manual) ELSE excluded.manual END''',
                    (jid,thread,scope,revision,_json(sorted(platforms)),int(manual)))
            for item in old:
                if item['job_id'] not in linked:
                    db.execute('DELETE FROM erp_lookup_source WHERE job_id=? AND thread=?',(item['job_id'],thread))
            self._project_scope(db,store.mailbox,email,scope,store.issuer,now)
        return len(linked)

    def _accept_manual_match(self,db,store,archive,job,now):
        progress=_progress(job)
        if not progress.get('coverage_complete') or db.execute('SELECT 1 FROM erp_order_backoff WHERE issuer=? AND blocked=1',(store.issuer,)).fetchone():
            return
        decisions={r['id']:dict(r) for r in db.execute('SELECT * FROM erp_links WHERE mailbox=? AND email=?',
                                                    (store.mailbox,job['email']))}
        order=job['order_id']
        rows=progress.get('rows',[])
        verified=plan.verified_orders(rows,[order],job['email'],decisions,None).get(order)
        decision=decisions.get(verified['link_id'],{}) if verified else {}
        if decision.get('decision')!='confirm' or decision.get('updated',0)<job['updated']:
            return
        public=plan._public_rows(rows,verified,now,decisions)
        confirmed=next((row for row in public if row['id']==verified['link_id']),None)
        if not confirmed:
            return
        owner=uuid.uuid4().hex
        db.execute("""INSERT INTO erp_order_index(mailbox,authority,buyer,lookup_id,lease,lease_until)
            VALUES (?,?,?,?,?,?) ON CONFLICT DO UPDATE SET lease=excluded.lease,lease_until=excluded.lease_until""",
            (*archive.scope,order,owner,now+LEASE))
        archive.store_result(db,order,owner,verified,now)
        progress.update(confirmed=confirmed,verified=verified)
        progress.pop('rows',None)
        db.execute("UPDATE erp_lookup_job SET status='success',progress=?,updated=?,error='{}' WHERE id=?",
                   (_json(progress),now,job['id']))

    def scan_batch(self,bindings,archive):
        """Scan finite rowid snapshots, no date/reply-score/mailbox priority."""
        from app.mail_archive import _SEEL
        names=sorted(bindings)
        if not names:
            return False,False
        signature=hashlib.sha256(_json([(name,bindings[name][1]) for name in names]).encode()).hexdigest()
        marks=','.join('?' for _ in names)
        now=time.time()
        with self.store.db() as db:
            state=db.execute('SELECT * FROM erp_lookup_discovery WHERE singleton=1').fetchone()
            if state and state['binding_signature']==signature and state['next_cycle']>now:
                return False,bool(state['initial_done'])
            if not state or state['binding_signature']!=signature or state['cursor']>=state['highwater']:
                with archive.connection() as mirror:
                    high=mirror.execute('SELECT coalesce(max(rowid),0) FROM mail_threads').fetchone()[0]
                initial_done=bool(state and state['binding_signature']==signature and state['initial_done'])
                db.execute('INSERT OR REPLACE INTO erp_lookup_discovery VALUES (1,?,?,?,?,0)',
                           (signature,0,high,int(initial_done)))
                state=db.execute('SELECT * FROM erp_lookup_discovery').fetchone()
        with archive.connection() as db:
            rows=db.execute(f'''SELECT t.rowid,t.mailbox,t.id FROM mail_threads t WHERE t.rowid>? AND t.rowid<=?
                AND t.state='pending' AND NOT {_SEEL} AND t.mailbox IN ({marks}) ORDER BY t.rowid LIMIT ?''',
                (state['cursor'],state['highwater'],*names,DISCOVERY_PAGE)).fetchall()
        cursor=state['cursor']
        for row in rows:
            error=''
            try:
                with bound(bindings[row['mailbox']][0]):
                    mirror=mail_archive()
                    view=mirror.get(row['id'],include_state=True)
                    if view and eligible(mirror,view):
                        self.discover_context(view,mirror)
            except Exception as exc:
                error=type(exc).__name__
            cursor=row['rowid']
            with self.store.db() as db:
                if error:
                    db.execute('INSERT OR REPLACE INTO erp_lookup_discovery_error VALUES (?,?,?,?)',
                               (row['mailbox'],row['id'],error,time.time()))
                else:
                    db.execute('DELETE FROM erp_lookup_discovery_error WHERE mailbox=? AND thread=?',
                               (row['mailbox'],row['id']))
                db.execute('UPDATE erp_lookup_discovery SET cursor=max(cursor,?) WHERE singleton=1 AND binding_signature=?',
                           (cursor,signature))
        done=len(rows)<DISCOVERY_PAGE or cursor>=state['highwater']
        if done:
            with self.store.db() as db:
                db.execute('UPDATE erp_lookup_discovery SET cursor=highwater,initial_done=1,next_cycle=? WHERE singleton=1 AND binding_signature=?',
                           (time.time()+SCAN_INTERVAL,signature))
        return bool(rows),bool(state['initial_done'] or done)

    def discover_context(self,view,mirror,*,manual=False):
        from app import stored_mail
        from app.document_reading import ENGINE
        store=customer_erp.store()
        if not store.authority or store.mailbox!=mirror.mailbox:
            return 0
        view={**view,'attachment_readings':mirror.message_readings(view['thread_id'],ENGINE)}
        email,scope,hints,platforms,_=customer_erp.inputs(view,store,all_orders=True)
        if not email:
            return 0
        return self.enqueue(store,email,scope,hints,platforms,view['thread_id'],stored_mail.revision(view),manual=manual)

    def manual_batch(self,bindings):
        with self.store.db() as db:
            requests=db.execute('SELECT * FROM erp_lookup_manual ORDER BY id LIMIT ?', (DISCOVERY_PAGE,)).fetchall()
        for row in requests:
            item=bindings.get(row['mailbox'])
            if item and item[1]==row['authority']:
                with bound(item[0]):
                    from app import stored_mail
                    archive=mail_archive()
                    view=archive.get(row['thread'],include_state=True)
                    if view and stored_mail.revision(view)==row['revision'] and eligible(archive,view,manual=True):
                        self.discover_context(view,archive,manual=True)
            with self.store.db() as db:
                db.execute('DELETE FROM erp_lookup_manual WHERE id=?',(row['id'],))
        return bool(requests)

    def _recover(self,db,now):
        """A started action is consumed even if its process died before saving."""
        rows=db.execute("SELECT * FROM erp_lookup_job WHERE status='running' AND lease_until<=?",(now,)).fetchall()
        for job in rows:
            begun=bool(job['started'])
            setup=job['setup_failures']
            if not begun and db.execute('SELECT 1 FROM erp_lookup_http_event WHERE job_id=? AND lease=? LIMIT 1',(job['id'],job['lease'])).fetchone():
                setup+=1
            exhausted=job['attempts']>=plan.MAX_ATTEMPTS or (not begun and setup>=plan.MAX_ATTEMPTS)
            error=_safe_error('interrupted_without_response' if begun else 'interrupted_before_dispatch')
            status='failed' if exhausted else 'queued'
            if _progress(job).get('confirmed') and exhausted:
                status='success'
            due=now+_delay(job['attempts'] if begun else setup) if not exhausted and (begun or setup) else now
            db.execute('''UPDATE erp_lookup_job SET status=?,due=?,setup_failures=?,lease='',lease_until=0,started=0,error=?,updated=? WHERE id=?''',
                       (status,due,0 if begun else setup,_json(error),now,job['id']))
            if begun:
                db.execute('''UPDATE erp_lookup_event SET finished=?,outcome=?,error=? WHERE job_id=? AND attempt=? AND outcome='in_flight' ''',
                           (now,error['category'],_json(error),job['id'],job['attempts']))
            db.execute("UPDATE erp_lookup_http_event SET finished=?,outcome='interrupted' WHERE job_id=? AND lease=? AND outcome='in_flight'",(now,job['id'],job['lease']))
            self._release_index(db,job,job['lease'])
            db.execute("UPDATE erp_lookup_budget SET owner='',lease_until=0,next_start=max(next_start,?) WHERE issuer=? AND owner=?",
                       (now+INTERVAL,job['issuer'],job['lease']))
            db.execute("UPDATE erp_lookup_global SET owner='',lease_until=0,next_start=max(next_start,?) WHERE singleton=1 AND owner=?",(now+INTERVAL,job['lease']))
            self._project_job(db,job,now)

    def claim(self,authorities):
        """Global FIFO by insertion id, skipping jobs whose due window has not opened."""
        now=time.time()
        if not authorities:
            return None
        marks=','.join('?' for _ in authorities)
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._recover(db,now)
            global_gate=db.execute('SELECT * FROM erp_lookup_global WHERE singleton=1').fetchone()
            if global_gate['lease_until']>now or global_gate['next_start']>now:
                return None
            job=db.execute(f'''SELECT j.* FROM erp_lookup_job j LEFT JOIN erp_lookup_budget b ON b.issuer=j.issuer
                LEFT JOIN erp_order_backoff legacy ON legacy.issuer=j.issuer
                WHERE j.authority IN ({marks}) AND j.status IN ('queued','retry') AND j.due<=?
                  AND j.attempts<? AND coalesce(b.lease_until,0)<=?
                  AND coalesce(b.next_start,0)<=? AND coalesce(b.retry_at,0)<=? AND coalesce(legacy.retry_at,0)<=?
                  AND EXISTS(SELECT 1 FROM erp_lookup_source s WHERE s.job_id=j.id)
                ORDER BY j.id LIMIT 1''',(*authorities,now,plan.MAX_ATTEMPTS,now,now,now,now)).fetchone()
            if not job:
                return None
            owner=uuid.uuid4().hex
            db.execute("UPDATE erp_lookup_job SET status='running',lease=?,lease_until=?,started=0 WHERE id=?",
                       (owner,now+LEASE,job['id']))
            db.execute('''INSERT INTO erp_lookup_budget(issuer,owner,lease_until) VALUES (?,?,?)
                ON CONFLICT(issuer) DO UPDATE SET owner=excluded.owner,lease_until=excluded.lease_until''',
                (job['issuer'],owner,now+LEASE))
            db.execute('UPDATE erp_lookup_global SET owner=?,lease_until=? WHERE singleton=1',(owner,now+LEASE))
            return dict(db.execute('SELECT * FROM erp_lookup_job WHERE id=?',(job['id'],)).fetchone())

    def sources(self,job):
        with self.store.db() as db:
            return list(db.execute('SELECT * FROM erp_lookup_source WHERE job_id=?',(job['id'],)))

    def gate(self,job,tool):
        with self.store.db() as db:
            legacy=db.execute('SELECT blocked FROM erp_order_backoff WHERE issuer=?',(job['issuer'],)).fetchone()
            budget=db.execute('SELECT blocked FROM erp_lookup_budget WHERE issuer=?',(job['issuer'],)).fetchone()
            if (legacy and legacy['blocked']) or (budget and budget['blocked']):
                return {**_safe_error('permission_denied','领星授权暂停'),'block':'issuer'}
            row=db.execute('SELECT error FROM erp_lookup_tool_denial WHERE issuer=? AND tool=?',(job['issuer'],tool)).fetchone()
            return json.loads(row[0]) if row else None

    def http_gate(self,job,stage='',tool='',progress=None):
        """Check the durable owner and wait from the previous HTTP completion.

        Only the owner may reserve another outbound HTTP; waiting never releases
        the global lease. The lease is renewed for each bounded HTTP request.
        """
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            active=db.execute('SELECT * FROM erp_lookup_job WHERE id=? AND lease=? AND lease_until>? AND status="running"',
                              (job['id'],job['lease'],now)).fetchone()
            budget=db.execute('SELECT * FROM erp_lookup_budget WHERE issuer=? AND owner=? AND lease_until>?',
                              (job['issuer'],job['lease'],now)).fetchone()
            gate=db.execute('SELECT * FROM erp_lookup_global WHERE singleton=1 AND owner=? AND lease_until>?',
                            (job['lease'],now)).fetchone()
            if not active or not budget or not gate:
                return None,None,None
            legacy=db.execute('SELECT blocked,retry_at FROM erp_order_backoff WHERE issuer=?',(job['issuer'],)).fetchone()
            denial=db.execute('SELECT 1 FROM erp_lookup_tool_denial WHERE issuer=? AND tool=?',(job['issuer'],tool)).fetchone() if tool else None
            if budget['blocked'] or budget['retry_at']>now or (legacy and (legacy['blocked'] or legacy['retry_at']>now)) or denial:
                return None,None,None
            delay=max(gate['next_start'],budget['next_start'])-now
            if delay>0 or not stage:
                return max(0,delay),None,None
            attempt=None
            if stage=='action':
                if active['started'] or active['attempts']>=plan.MAX_ATTEMPTS or progress is None:
                    return None,None,None
                attempt=self._start_locked(db,job,active,progress,tool,now)
            expires=now+LEASE
            db.execute('UPDATE erp_lookup_job SET lease_until=? WHERE id=?',(expires,job['id']))
            db.execute('UPDATE erp_lookup_budget SET lease_until=? WHERE issuer=? AND owner=?',(expires,job['issuer'],job['lease']))
            db.execute('UPDATE erp_lookup_global SET lease_until=? WHERE singleton=1 AND owner=?',(expires,job['lease']))
            db.execute('UPDATE erp_order_index SET lease_until=? WHERE mailbox=? AND authority=? AND buyer=? AND lookup_id=? AND lease=?',
                       (expires,job['mailbox'],job['authority'],job['buyer'],job['order_id'],job['lease']))
            event=db.execute('INSERT INTO erp_lookup_http_event(job_id,lease,stage,tool,started) VALUES (?,?,?,?,?)',
                             (job['id'],job['lease'],stage,tool,now)).lastrowid
            return 0,event,attempt

    def cancel_http_reservation(self,job,event,attempt):
        """Cancellation while awaiting the DB reservation precedes any HTTP."""
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            active=db.execute('SELECT * FROM erp_lookup_job WHERE id=? AND lease=? AND status="running"',(job['id'],job['lease'])).fetchone()
            if not active:
                return
            db.execute("UPDATE erp_lookup_http_event SET finished=?,outcome='not_dispatched' WHERE id=? AND lease=? AND outcome='in_flight'",
                       (now,event,job['lease']))
            if attempt is not None and active['attempts']==attempt:
                db.execute("DELETE FROM erp_lookup_event WHERE job_id=? AND attempt=? AND outcome='in_flight'",(job['id'],attempt))
                db.execute('UPDATE erp_lookup_job SET attempts=?,started=0,progress=? WHERE id=? AND lease=?',
                           (attempt-1,job['progress'],job['id'],job['lease']))
                self._release_index(db,job,job['lease'])

    def http_complete(self,job,event,finished,evidence):
        """Persist completion even for failed setup or a cancelled HTTP."""
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE erp_lookup_http_event SET finished=?,outcome=?,evidence=? WHERE id=? AND lease=?',
                       (finished,evidence.get('category','ok'),_json(evidence),event,job['lease']))
            due=finished+INTERVAL
            db.execute('UPDATE erp_lookup_global SET next_start=max(next_start,?) WHERE singleton=1 AND owner=?',(due,job['lease']))
            db.execute('UPDATE erp_lookup_budget SET next_start=max(next_start,?),retry_at=max(retry_at,?) WHERE issuer=? AND owner=?',
                       (due,finished+evidence.get('retry_after',0) if evidence.get('retry_after') else 0,job['issuer'],job['lease']))

    def http_schema_evidence(self,job,event,details):
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT evidence FROM erp_lookup_http_event WHERE id=? AND lease=? AND stage='search'",(event,job['lease'])).fetchone()
            if row:
                evidence=json.loads(row[0])
                evidence['schema_validation']=details
                db.execute('UPDATE erp_lookup_http_event SET evidence=? WHERE id=? AND lease=?',(_json(evidence),event,job['lease']))

    def start(self,job,progress,tool):
        """Commit at the point of actual tool dispatch, never at selection or waiting."""
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            active=db.execute('SELECT * FROM erp_lookup_job WHERE id=? AND lease=? AND lease_until>? AND status="running"',
                              (job['id'],job['lease'],now)).fetchone()
            budget=db.execute('SELECT * FROM erp_lookup_budget WHERE issuer=? AND owner=? AND lease_until>?',
                              (job['issuer'],job['lease'],now)).fetchone()
            global_gate=db.execute('SELECT * FROM erp_lookup_global WHERE singleton=1 AND owner=? AND lease_until>?',(job['lease'],now)).fetchone()
            if not active or not budget or not global_gate or global_gate['next_start']>now or active['started'] or active['attempts']>=plan.MAX_ATTEMPTS or budget['next_start']>now or budget['retry_at']>now:
                return None
            return self._start_locked(db,job,active,progress,tool,now)

    def _start_locked(self,db,job,active,progress,tool,now):
        attempt=active['attempts']+1
        db.execute('UPDATE erp_lookup_job SET attempts=?,started=?,progress=?,lease_until=? WHERE id=?',
                   (attempt,now,_json(progress),now+LEASE,job['id']))
        db.execute('UPDATE erp_lookup_budget SET lease_until=? WHERE issuer=? AND owner=?',
                   (now+LEASE,job['issuer'],job['lease']))
        db.execute('UPDATE erp_lookup_global SET lease_until=? WHERE singleton=1 AND owner=?',(now+LEASE,job['lease']))
        db.execute('INSERT INTO erp_lookup_event(job_id,attempt,phase,tool,started) VALUES (?,?,?,?,?)',
                   (job['id'],attempt,f"{progress['phase']}:{progress.get('page',0)+1}",tool,now))
        # Reuse the existing identity-bound durable archive commit
        # contract. This lease is local to this exact buyer and order.
        db.execute('''INSERT INTO erp_order_index(mailbox,authority,buyer,lookup_id,lease,lease_until)
            VALUES (?,?,?,?,?,?) ON CONFLICT DO UPDATE SET lease=excluded.lease,lease_until=excluded.lease_until''',
            (job['mailbox'],job['authority'],job['buyer'],job['order_id'],job['lease'],now+LEASE))
        return attempt

    @staticmethod
    def _release_index(db,job,owner):
        db.execute('''UPDATE erp_order_index SET lease='',lease_until=0 WHERE mailbox=? AND authority=?
            AND buyer=? AND lookup_id=? AND lease=?''',(job['mailbox'],job['authority'],job['buyer'],job['order_id'],owner))

    def finish(self,job,store,progress,status,error=None,*,verified=None,setup_failure=False,tool=''):
        now=time.time()
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            active=db.execute('SELECT * FROM erp_lookup_job WHERE id=? AND status="running" AND lease=?',
                              (job['id'],job['lease'])).fetchone()
            if not active:
                return False
            attempt=active['attempts'];begun=bool(active['started'])
            error=error or {}
            if not error and status in {'not_found','needs_confirmation','incomplete_response'}:
                error={**_safe_error(status),'phase':progress.get('phase','queue')}
            setup=active['setup_failures']+int(setup_failure) if not begun else 0
            if setup_failure and setup>=plan.MAX_ATTEMPTS:
                status='success' if progress.get('confirmed') else 'failed'
            if status=='retry' and attempt>=plan.MAX_ATTEMPTS:
                status='success' if progress.get('confirmed') else 'failed'
            delay=_delay(attempt if begun else setup) if status=='retry' else 0
            retry_after=max(0,error.get('retry_after') or 0)
            if retry_after:
                db.execute('UPDATE erp_lookup_budget SET retry_at=max(retry_at,?) WHERE issuer=?',(now+retry_after,job['issuer']))
                delay=max(delay,retry_after)
            if error.get('block')=='issuer':
                db.execute('UPDATE erp_lookup_budget SET blocked=1 WHERE issuer=?',(job['issuer'],))
                db.execute('''INSERT INTO erp_order_denials VALUES (?,?) ON CONFLICT DO UPDATE SET denied_at=max(denied_at,excluded.denied_at)''',
                           (job['issuer'],now))
                db.execute('INSERT INTO erp_order_backoff VALUES (?,1,0,0) ON CONFLICT DO UPDATE SET blocked=1,retry_at=0',(job['issuer'],))
                status='permission_denied'
            if error.get('block')=='tool' and tool:
                db.execute('INSERT OR REPLACE INTO erp_lookup_tool_denial VALUES (?,?,?,?)',(job['issuer'],tool,_json(error),now))
            if verified is not None or status=='not_found':
                if begun:
                    archive=OrderArchive(store,job['email'])
                    archive.store_result(db,job['order_id'],job['lease'],verified,now)
                    if verified:
                        saved=db.execute('''SELECT 1 FROM erp_order_index i JOIN erp_order_archive a
                            USING(mailbox,authority,buyer,platform,shop,order_id) WHERE i.mailbox=? AND i.authority=?
                            AND i.buyer=? AND i.lookup_id=? AND a.platform=? AND a.shop=? AND a.order_id=?''',
                            (*archive.scope,job['order_id'],verified['platform'],verified['store_id'],verified['canonical'])).fetchone()
                        if not saved:
                            raise RuntimeError('durable order write could not be verified')
            self._release_index(db,job,job['lease'])
            if begun:
                db.execute('UPDATE erp_lookup_event SET finished=?,outcome=?,error=? WHERE job_id=? AND attempt=?',
                           (now,error.get('category',status),_json(error),job['id'],attempt))
            db.execute('''UPDATE erp_lookup_job SET status=?,due=?,setup_failures=?,progress=?,error=?,updated=?,
                lease='',lease_until=0,started=0 WHERE id=?''',
                (status,now+delay,setup,_json(progress),_json(error),now,job['id']))
            db.execute("UPDATE erp_lookup_budget SET owner='',lease_until=0,next_start=max(next_start,?) WHERE issuer=? AND owner=?",
                       (now+INTERVAL,job['issuer'],job['lease']))
            db.execute("UPDATE erp_lookup_global SET owner='',lease_until=0,next_start=max(next_start,?) WHERE singleton=1 AND owner=?",(now+INTERVAL,job['lease']))
            self._project_job(db,job,now)
        return True

    def _project_job(self,db,job,now):
        scopes=db.execute('SELECT DISTINCT scope FROM erp_lookup_source WHERE job_id=?',(job['id'],)).fetchall()
        for scope in scopes:
            self._project_scope(db,job['mailbox'],job['email'],scope[0],job['issuer'],now)

    def _project_scope(self,db,mailbox,email,scope,issuer,now):
        rows=db.execute('''SELECT DISTINCT j.* FROM erp_lookup_job j JOIN erp_lookup_source s ON j.id=s.job_id
            WHERE j.mailbox=? AND j.email=? AND j.issuer=? AND s.scope=? ORDER BY j.id''',
            (mailbox,email,issuer,scope)).fetchall()
        if not rows:
            return
        decisions={r['id']:dict(r) for r in db.execute('SELECT * FROM erp_links WHERE mailbox=? AND email=?',(mailbox,email))}
        orders={};pending={};statuses=[];errors=[]
        for row in rows:
            progress=_progress(row)
            statuses.append(row['status'])
            if progress.get('confirmed'):
                order=progress['confirmed']
                source=db.execute('SELECT platforms FROM erp_lookup_source WHERE job_id=? AND scope=? LIMIT 1',
                                  (row['id'],scope)).fetchone()
                platforms=json.loads(source['platforms']) if source else []
                decision=decisions.get(order['id'],{}).get('decision')
                if decision!='reject' and (decision=='confirm' or not platforms or any(p in order.get('platform','').casefold() for p in platforms)):
                    orders[order['id']]=order
                elif decision!='reject':
                    pending[order['id']]={**order,'match_status':'needs_confirmation','reason':'来源渠道与该咨询不一致'}
            if row['status'] in {'needs_confirmation','incomplete_response','failed'}:
                for order in plan.candidates(progress,row['updated'],decisions):
                    decision=decisions.get(order['id'],{}).get('decision')
                    if order['id'] in orders:
                        continue
                    if decision=='confirm' and decisions[order['id']].get('updated',0)>=row['updated']:
                        order.update(match_status='manual_confirmed',match_basis=['human_verified'])
                        orders[order['id']]=order
                    else:
                        if decision=='reject':
                            order['match_status']='rejected'
                        pending[order['id']]=order
            error=json.loads(row['error'])
            if error:
                errors.append(error)
        active=any(s in {'queued','retry','running'} for s in statuses)
        success='success' in statuses or bool(orders)
        if active:
            status='partial' if success or pending else 'loading'
        elif pending or success and any(s not in {'success','not_found'} for s in statuses):
            status='partial'
        elif success or all(s=='not_found' for s in statuses):
            status='ready'
        else:
            status='failed'
        value={'status':status,'orders':list(orders.values()),'pending':list(pending.values()),
               'sn':{'status':'not_exposed','message':customer_erp.CAPABILITIES['message']},
               '_compact_authority':issuer,'capabilities':customer_erp.CAPABILITIES,
               'coverage':{'order_queue':True,'complete':not active and all(s in {'success','not_found'} for s in statuses)},
               'message':'订单后台分批查询，已核对的结果可使用。未查到或待确认的结果不代表未购买。'}
        if errors:
            value['error_code']=errors[-1]['category']
        current=db.execute('SELECT value,revision FROM erp_cache WHERE mailbox=? AND email=? AND scope=?',
                           (mailbox,email,scope)).fetchone()
        if current:
            before=json.loads(current['value']);before.pop('updated_at',None)
            if _json(before)==_json(value):
                return
        value['updated_at']=now
        db.execute('''INSERT INTO erp_cache VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT DO UPDATE SET value=excluded.value,revision=erp_cache.revision+1,
            expires=excluded.expires,retry_at=0,lease='',lease_until=0,failures=0''',
            (mailbox,email,scope,_json(value),1,now+customer_erp.TTL,0,'',0,0))


def _progress(job):
    return json.loads(job['progress'])


@contextmanager
def bound(binding):
    from app import mailboxes
    token=mailboxes.current.set(binding)
    try:
        mailboxes.recheck()
        yield
    finally:
        mailboxes.current.reset(token)


def mail_archive():
    from app.mail_sync import store
    return store()


def available_bindings():
    from app import mailboxes
    from app.erp_compact_profile import authorization_scope
    from app.erp_order_archive import archive_authority
    result={}
    for box in mailboxes.all_boxes():
        if not box['enabled'] or box['invalid']:
            continue
        try:
            binding=mailboxes.bind(box)
            with bound(binding):
                settings=binding.settings
                if enabled(settings):
                    authority=archive_authority(settings,authorization_scope(settings))
                    result[settings.support_email.lower()]=(binding,authority)
        except Exception as exc:
            LOG.warning('lingxing queue mailbox scope unavailable (%s)',type(exc).__name__)
    return result


def eligible(archive,view,*,manual=False):
    from app.mail_ad_gate import effective_result
    from app.mail_archive import _SEEL
    with archive.connection() as db:
        row=db.execute(f"SELECT t.state,t.summary,{_SEEL} AS seel FROM mail_threads t WHERE t.mailbox=? AND t.id=?",
                       (archive.mailbox,view['thread_id'])).fetchone()
    if not row or row['seel'] or row['state'] not in ({'pending','replied'} if manual else {'pending'}):
        return False
    summary=json.loads(row['summary'])
    mid=summary.get('latest_customer_message_id')
    if summary.get('priority_message_id')==mid and mid:
        if summary.get('priority_code') in {'away_receipt','test_notice'}:
            return False
        if summary.get('priority_code')=='promotion' and 'ad_input' not in summary:
            from app.mail_ad_gate import inputs, prior_result, score_context
            context=score_context(view,mid,archive.mailbox)
            if context and prior_result(inputs(context,archive.mailbox))=='pure_promotion':
                return False
    if effective_result(summary,mid)=='pure_promotion':
        return False
    verdict=summary.get('ad_decision') or {}
    return not (summary.get('ad_can_suppress') and summary.get('ad_pending_until',0)>time.time()
                and verdict.get('status') not in {'ready','exhausted'})


def _live_source(queue,job,store):
    from app import stored_mail
    from app.customer_history import identity
    archive=mail_archive()
    if store.authority!=job['authority'] or store.mailbox!=job['mailbox']:
        return False
    for source in queue.sources(job):
        view=archive.get(source['thread'],include_state=True)
        if not view or not eligible(archive,view,manual=bool(source['manual'])):
            continue
        if stored_mail.revision(view)!=source['revision'] or identity(view,store.mailbox)!=job['email']:
            continue
        from app.document_reading import ENGINE
        view={**view,'attachment_readings':archive.message_readings(view['thread_id'],ENGINE)}
        _,scope,hints,_,_=customer_erp.inputs(view,store,all_orders=True)
        if scope==source['scope'] and job['order_id'] in hints:
            return True
    return False


class DispatchStopped(Exception):
    pass


class HTTPPacer:
    def __init__(self,queue,job,store,progress):
        self.queue,self.job,self.store=queue,job,store
        self.progress=progress
        self.attempt=None
        self.search_event=None

    async def wait(self,stage='',tool=''):
        from app import mailboxes
        while True:
            mailboxes.recheck()
            if not await asyncio.to_thread(_live_source,self.queue,self.job,self.store):
                raise DispatchStopped('source_changed')
            reservation=asyncio.create_task(asyncio.to_thread(self.queue.http_gate,self.job,stage,tool,self.progress))
            try:
                delay,event,attempt=await asyncio.shield(reservation)
            except asyncio.CancelledError:
                _,event,attempt=await reservation
                if event is not None:
                    await asyncio.to_thread(self.queue.cancel_http_reservation,self.job,event,attempt)
                raise
            if delay is None:
                raise DispatchStopped('dispatch_gate_closed')
            if not delay:
                if attempt is not None:
                    self.attempt=attempt
                if stage=='search':
                    self.search_event=event
                return event
            await asyncio.sleep(delay)

    async def schema_evidence(self,details):
        if self.search_event is not None:
            await asyncio.to_thread(self.queue.http_schema_evidence,self.job,self.search_event,details)

    async def complete(self,event,finished,evidence):
        completion=asyncio.create_task(asyncio.to_thread(self.queue.http_complete,self.job,event,finished,evidence))
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError:
            await completion
            raise


async def dispatch_once(queue,bindings,transports):
    from app import mailboxes
    job=await asyncio.to_thread(queue.claim,[scope for _,scope in bindings.values()])
    if not job:
        return False
    item=bindings.get(job['mailbox'])
    if not item:
        return False
    progress=_progress(job)
    try:
        return await _dispatch_claimed(queue,job,item,transports,progress)
    except Exception as exc:
        from fastapi import HTTPException
        if not isinstance(exc,(HTTPException,DispatchStopped)):
            raise
        reason=str(exc) if isinstance(exc,DispatchStopped) else 'authorization_changed'
        status='retry' if reason=='dispatch_gate_closed' else 'inactive'
        await asyncio.to_thread(queue.finish,job,queue.store,progress,status,_safe_error(reason))
        return True


async def _dispatch_claimed(queue,job,item,transports,progress):
    from app import mailboxes
    with bound(item[0]):
        store=customer_erp.store()
        if not await asyncio.to_thread(_live_source,queue,job,store):
            await asyncio.to_thread(queue.finish,job,store,progress,'inactive',_safe_error('source_changed'))
            return True
        if not progress.get('confirmed'):
            saved=await asyncio.to_thread(OrderArchive(store,job['email']).read,job['order_id'])
            if saved:
                await asyncio.to_thread(queue.finish,job,store,{'reused':True},'success')
                return True
        tool,params=plan.request(job['order_id'],progress)
        error=await asyncio.to_thread(queue.gate,job,tool)
        if error:
            status='success' if progress.get('confirmed') and error.get('block')!='issuer' else 'permission_denied'
            await asyncio.to_thread(queue.finish,job,store,progress,status,error,tool=tool)
            return True
        transport=transports.get(job['issuer'])
        if transport is None:
            transport=QueueTransport(item[0].settings)
            transports[job['issuer']]=transport
        transport.pacer=HTTPPacer(queue,job,store,progress)
        try:
            async with asyncio.timeout(100):
                error=await transport.initialize()
                if not error:
                    mailboxes.recheck()
                    if not await asyncio.to_thread(_live_source,queue,job,store):
                        raise DispatchStopped('source_changed')
                    error=await transport.prepare_tool(tool,params)
        except TimeoutError:
            transport.reset_session()
            error=_safe_error('timeout','领星 MCP 初始化或工具定义超时')
        if error:
            status='retry' if error.get('category')!='permission_denied' else 'permission_denied'
            await asyncio.to_thread(queue.finish,job,store,progress,status,error,setup_failure=True,tool=tool)
            return True
        mailboxes.recheck()
        if not await asyncio.to_thread(_live_source,queue,job,store):
            await asyncio.to_thread(queue.finish,job,store,progress,'inactive',_safe_error('source_changed'))
            return True
        try:
            async with asyncio.timeout(25):
                data,error=await transport.action(tool,params)
        except TimeoutError:
            transport.reset_session()
            data,error=None,_safe_error('timeout','领星业务请求超时')
        attempt=transport.pacer.attempt
        if attempt is None:
            await asyncio.to_thread(queue.finish,job,store,progress,'retry',error or _safe_error('schema_unavailable'),setup_failure=True,tool=tool)
            return True
        try:
            mailboxes.recheck()
            current=await asyncio.to_thread(_live_source,queue,job,store)
        except Exception:
            current=False
        if not current:
            await asyncio.to_thread(queue.finish,job,store,progress,'inactive',error or _safe_error('source_changed'),tool=tool)
            return True
        verified=None
        if progress['phase'] in plan.AUX_PHASES:
            status=plan.apply_auxiliary(progress,data,attempt,error if data is None else None)
        elif error and data is None:
            status='permission_denied' if error['category']=='permission_denied' else 'retry'
        else:
            decisions=await asyncio.to_thread(store.decisions,job['email'])
            # A prior grant's approval cannot bind a newly received provider row.
            decisions={k:v for k,v in decisions.items() if v.get('decision')=='reject'}
            status,verified=await asyncio.to_thread(plan.apply_lookup,progress,job['order_id'],job['email'],attempt,data,decisions,time.time())
        await asyncio.to_thread(queue.finish,job,store,progress,status,error,verified=verified,tool=tool)
    return True


async def loop():
    from app import main,stability
    store=customer_erp.store(main.base_settings())
    queue=Queue(store)
    await asyncio.to_thread(queue.ensure)
    transports={}
    while True:
        try:
            bindings=await asyncio.to_thread(available_bindings)
            worked,ready=await asyncio.to_thread(queue.scan_batch,bindings,mail_archive())
            if ready:
                manual=await asyncio.to_thread(queue.manual_batch,bindings)
                dispatched=await dispatch_once(queue,bindings,transports)
                worked=worked or manual or dispatched
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stability.alert('lingxing_order_queue_failed')
            LOG.warning('lingxing queue step failed (%s)',type(exc).__name__)
            worked=False
        await asyncio.sleep(.2 if worked else 1)
