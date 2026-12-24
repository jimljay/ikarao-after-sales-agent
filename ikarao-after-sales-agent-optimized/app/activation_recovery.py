"""Preregister and recover activation results without querying from the mail UI."""
from collections import Counter
import hashlib
import os
import time

from app import company_device_lookup, history_tiers, mailboxes, stored_mail
from app.customer_history import identity


SCAN_BATCH = 24
MAX_ATTEMPTS = 3
COOLDOWN_PRIORITY = -5
RATE_LIMIT_WAIT = 300
REVOKED_WAIT = 900
RESCAN_INTERVAL = 24*60*60
HISTORY_RESCAN_INTERVAL = 7*RESCAN_INTERVAL
MAX_HISTORY_DAYS = 90
HISTORY_STATES = ('replied','no_reply')
START = (2**63-1,'')

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_activation_scan_v2 (
    mailbox TEXT NOT NULL, state TEXT NOT NULL, latest_ms INTEGER NOT NULL,
    thread_id TEXT NOT NULL, resume_at REAL NOT NULL, PRIMARY KEY(mailbox,state)
);
CREATE TABLE IF NOT EXISTS mail_activation_recovery (
    mailbox TEXT NOT NULL, thread_id TEXT NOT NULL, revision TEXT NOT NULL,
    due REAL NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(mailbox,thread_id)
);
"""
STORE_JOB = '''INSERT INTO mail_activation_recovery(mailbox,thread_id,revision) VALUES (?,?,?)
               ON CONFLICT(mailbox,thread_id) DO UPDATE SET revision=excluded.revision,due=0,attempt=0
               WHERE (mail_activation_recovery.revision<>excluded.revision
                  AND (excluded.revision LIKE 'event:%' OR substr(mail_activation_recovery.revision,7)
                                                      <>substr(excluded.revision,7)))
               OR mail_activation_recovery.attempt>=?'''


def authorization(archive):
    binding=mailboxes.current.get()
    return (binding and not binding.actor_id and binding.box['email'].casefold()==archive.mailbox
            and company_device_lookup.recovery_available(binding.box['id']))


def current(archive,thread,state):
    mailboxes.recheck()
    view=archive.get(thread,include_state=True)
    if view and view.get('reply_state')==state:
        return view


def job_revision(view,source='sweep'):
    # A reply/closure invalidates a pending job even with unchanged message text.
    digest=hashlib.sha256((view['reply_state']+':'+stored_mail.revision(view)).encode()).hexdigest()
    return source+':'+digest


def choices(db,box,state,after,since,limit):
    received,thread=after
    return db.execute('''SELECT t.latest_ms,t.id FROM mail_threads t
          LEFT JOIN mail_profile_enrichment p ON p.mailbox=t.mailbox AND p.thread_id=t.id
          WHERE t.mailbox=? AND t.state=? AND t.latest_ms>=?
          AND (t.latest_ms<? OR (t.latest_ms=? AND t.id>?))
          AND (?<>'pending' OR p.attempt IS NULL OR p.attempt>=?)
          ORDER BY t.latest_ms DESC,t.id LIMIT ?''',
          (box,state,since,received,received,thread,state,stored_mail.PROFILE_MAX_ATTEMPTS,limit)).fetchall()


def inspect(archive,profiles,thread,state,*,rebuild=False):
    view=current(archive,thread,state)
    email=identity(view,archive.mailbox) if view else ''
    if not email:
        return None,company_device_lookup.result('unavailable','not_customer_mail')
    options=dict(require_archived=True,stored_only=True,archived_worker=True,recovery=True)
    saved=company_device_lookup.lookup(profiles,view,email,**options)
    if rebuild and saved.get('reason')=='changed':
        # Rebuild only the inquiry from its archived customer turns and
        # already-read images. Do not edit customer fields or fetch a part.
        from app.customer_inquiry import ensure
        from app.document_reading import ENGINE
        ensure(profiles,{**view,'attachment_readings':archive.message_readings(thread,ENGINE)},email)
        saved=company_device_lookup.lookup(profiles,view,email,**options)
    return view,saved


def preview(archive,profiles,*,state='pending',since=0,limit=5000):
    """Read-only plan for an already bound mailbox; returns counts, never identities."""
    if not authorization(archive) or profiles.mailbox!=archive.mailbox or state not in ('pending',*HISTORY_STATES):
        return {'evaluated':0,'authorized':False,'complete':False,'counts':{}}
    limit=max(1,min(limit,5000))
    with archive.connection() as db:
        rows=choices(db,archive.mailbox,state,START,since,limit+1)
    counts=Counter()
    for _,thread in rows[:limit]:
        _,saved=inspect(archive,profiles,thread,state)
        if saved.get('recheck_due'):
            counts['queue_'+saved['status']]+=1
        else:
            counts[saved.get('reason') or saved['status']]+=1
    return {'evaluated':sum(counts.values()),'authorized':True,'complete':len(rows)<=limit,'counts':dict(counts)}


def enqueue_confirmed(archive,profiles,thread):
    """A just-read attachment can become eligible after the original worker finished."""
    from app import activation_pending

    if not authorization(archive) or profiles.mailbox!=archive.mailbox:
        return
    view,saved=inspect(archive,profiles,thread,'pending',rebuild=True)
    if activation_pending.enabled():
        email=identity(view,archive.mailbox) if view else ''
        if email:
            activation_pending.schedule(archive,profiles,view,email)
        return
    if view and saved.get('recheck_due'):
        with archive.connection() as db:
            db.execute(STORE_JOB,(archive.mailbox,thread,job_revision(view,'event'),MAX_ATTEMPTS))


def scan(archive,profiles,state='pending',since=0,*,scope=''):
    """Scan existing pending rows in bounded batches. The cursor and jobs commit together."""
    box=archive.mailbox
    checkpoint=state+':'+scope if scope else state
    with archive.connection() as db:
        row=db.execute('SELECT latest_ms,thread_id,resume_at FROM mail_activation_scan_v2 WHERE mailbox=? AND state=?',
                       (box,checkpoint)).fetchone()
        cursor=tuple(row) if row else (*START,0)
        if cursor[2]>time.time():
            return
        queued=db.execute('SELECT COUNT(*) FROM mail_activation_recovery WHERE mailbox=? AND attempt<?',
                          (box,MAX_ATTEMPTS)).fetchone()[0]
        if queued>=SCAN_BATCH:
            return
        rows=choices(db,box,state,cursor[:2],since,SCAN_BATCH)
    eligible=[]
    for _,thread in rows:
        view,saved=inspect(archive,profiles,thread,state,rebuild=True)
        if view and saved.get('recheck_due'):
            eligible.append((box,thread,job_revision(view),MAX_ATTEMPTS))
    interval=RESCAN_INTERVAL if state=='pending' else HISTORY_RESCAN_INTERVAL
    next_cursor=(*rows[-1],0) if rows else (*START,time.time()+interval)
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT latest_ms,thread_id,resume_at FROM mail_activation_scan_v2 WHERE mailbox=? AND state=?',
                       (box,checkpoint)).fetchone()
        if (tuple(row) if row else (*START,0))!=cursor:
            return
        db.executemany(STORE_JOB,eligible)
        db.execute('INSERT OR REPLACE INTO mail_activation_scan_v2 VALUES (?,?,?,?,?)',(box,checkpoint,*next_cursor))


def claim(archive,bulk):
    """Share ordinary profile lookup capacity and persist the attempt before any request."""
    box=archive.mailbox
    now=time.time()
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('''SELECT 1 FROM mail_history_summary_budget WHERE mailbox=? AND priority IN (?,?) AND next_due>?''',
                      (box,stored_mail.PROFILE_BUDGET,COOLDOWN_PRIORITY,now)).fetchone():
            return
        row=db.execute('''SELECT r.thread_id,r.revision,r.attempt,t.state,t.latest_ms FROM mail_activation_recovery r
                          LEFT JOIN mail_threads t ON t.mailbox=r.mailbox AND t.id=r.thread_id
                          WHERE r.mailbox=? AND r.due<=? AND r.attempt<? AND (? OR r.revision LIKE 'event:%')
                          ORDER BY (t.state='pending') DESC,t.latest_ms DESC,r.thread_id LIMIT 1''',
                       (box,now,MAX_ATTEMPTS,int(bulk))).fetchone()
        if not row:
            return
        thread,version,prior,state,received=row
        due=now+stored_mail.PROFILE_INTERVAL*2**prior
        db.execute('UPDATE mail_activation_recovery SET due=?,attempt=? WHERE mailbox=? AND thread_id=?',
                   (due,prior+1,box,thread))
        db.execute('INSERT OR REPLACE INTO mail_history_summary_budget VALUES (?,?,?)',
                   (box,stored_mail.PROFILE_BUDGET,now+stored_mail.PROFILE_INTERVAL))
        return thread,version,due,state,received


def finish(archive,thread,due,outcome):
    reason=outcome.get('reason')
    cooldown={'rate_limited':RATE_LIMIT_WAIT,'permission_denied':REVOKED_WAIT}.get(reason,0)
    with archive.connection() as db:
        if cooldown:
            retry_at=time.time()+cooldown
            db.execute('''INSERT INTO mail_history_summary_budget VALUES (?,?,?)
                          ON CONFLICT(mailbox,priority) DO UPDATE SET next_due=max(next_due,excluded.next_due)''',
                       (archive.mailbox,COOLDOWN_PRIORITY,retry_at))
        if reason=='permission_denied' or outcome.get('status') not in {'error','pending'}:
            db.execute('DELETE FROM mail_activation_recovery WHERE mailbox=? AND thread_id=? AND due=?',
                       (archive.mailbox,thread,due))
        elif cooldown:
            db.execute('UPDATE mail_activation_recovery SET due=max(due,?) WHERE mailbox=? AND thread_id=? AND due=?',
                       (retry_at,archive.mailbox,thread,due))


def run(archive):
    """Run ordinary recovery when no dedicated pending queue owns lookups."""
    from app import activation_pending
    from app.feature_routes import store

    if activation_pending.enabled() or not authorization(archive):
        return
    with archive.connection() as db:
        cooling=db.execute('SELECT 1 FROM mail_history_summary_budget '
                           'WHERE mailbox=? AND priority=? AND next_due>?',
                           (archive.mailbox,COOLDOWN_PRIORITY,time.time())).fetchone()
    if cooling:
        return
    bulk=os.getenv('MAIL_ACTIVATION_RECOVERY_ENABLED','').lower()=='true'
    history=os.getenv('MAIL_ACTIVATION_RECOVERY_HISTORY_DAYS','')
    days=min(MAX_HISTORY_DAYS,int(history)) if history.isascii() and history.isdecimal() and len(history)<=3 else 0
    includes_history=history=='all' or days>0
    since=int(time.time()*1000)-days*history_tiers.DAY if history!='all' else 0
    job=claim(archive,bulk)
    if not job and bulk:
        profiles=store()
        if profiles.mailbox!=archive.mailbox:
            return
        scan(archive,profiles)
        if includes_history:
            for state in HISTORY_STATES:
                scan(archive,profiles,state,since,scope='all' if history=='all' else str(days))
        job=claim(archive,bulk)
    if not job:
        return
    thread,version,due,state,received=job
    outcome=company_device_lookup.result('unavailable','changed')
    allowed=state=='pending' or (bulk and includes_history and state in HISTORY_STATES and received>=since)
    view=current(archive,thread,state) if allowed else None
    email=identity(view,archive.mailbox) if view and job_revision(view,version.partition(':')[0])==version else ''
    if email:
        outcome=company_device_lookup.lookup(store(),view,email,require_archived=True,archived_worker=True,
                                             recovery=True)
    finish(archive,thread,due,outcome)
