"""Queue visible pending device lookups without querying providers in requests."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from app import company_device_lookup as devices, mailboxes


def enabled():
    path=os.getenv('MAIL_ACTIVATION_PENDING_QUEUE','')
    return bool(path and Path(path).is_absolute())


def connection():
    path=Path(os.environ['MAIL_ACTIVATION_PENDING_QUEUE'])
    return sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=1)


def visible(archive,thread_id):
    clause,params=archive.list_filter('pending','','recent')
    with archive.connection() as db:
        return bool(db.execute('SELECT 1 FROM mail_threads t WHERE '+clause+' AND t.id=?',(*params,thread_id)).fetchone())


def _digest(value,compact=False):
    options={'separators':(',',':')} if compact else {}
    return hashlib.sha256(json.dumps(value,sort_keys=True,**options).encode()).hexdigest()


def candidate(archive,profiles,view,email):
    bound=mailboxes.current.get()
    access=devices.activation_access()
    if not bound or profiles.mailbox!=archive.mailbox or not isinstance(access,tuple):
        return None
    config,_,authority=access
    thread=view.get('thread_id')
    if (bound.box['id'] not in config['mailbox_ids'] or config['environment']!='production'
            or not thread or not visible(archive,thread)):
        return None
    mailboxes.recheck()
    message,sn,reason=devices.confirmed(profiles,view,email,require_archived=True,stored_only=True,expected_state='pending')
    if reason or not devices.queryable_serial(sn):
        return None
    scope=hashlib.sha256(authority.encode()).hexdigest()
    return (thread,message,sn,bound.box['id'],_digest(['activation-only-scoped-v4',scope,config,bound.box['id'],
                                                      archive.mailbox,thread,email,message,sn]),
            _digest([bound.box['id'],scope,email,sn],compact=True))


def schedule(archive,profiles,view,email,*,focus=False):
    if enabled():
        try:
            match=candidate(archive,profiles,view,email)
            if not match:
                return False
            thread,message,sn,box,key,group=match
            with profiles.db() as db:
                saved=devices.activation_snapshot(db,key)
            if saved and saved.get('status')=='found' and devices.valid_time(saved.get('first_activated_at')):
                return False
            with connection() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT OR IGNORE INTO provider(query_group) VALUES (?)',(group,))
                db.execute("""INSERT INTO member(key,mailbox,thread,message,category,query_group)
                    VALUES (?,?,?,?, 'visible_pending',?)
                    ON CONFLICT(key) DO UPDATE SET category='visible_pending',status='pending'
                    WHERE member.status='outside_pending_scope' AND member.query_group=excluded.query_group""",
                           (key,box,thread,message,group))
                current=db.execute('SELECT status FROM member WHERE key=?',(key,)).fetchone()
                if not current or current[0]!='pending':
                    return False
                db.execute("UPDATE provider SET state='pending' WHERE query_group=? AND state='skipped_preflight' AND attempt<4",(group,))
                if focus:
                    db.execute('''INSERT INTO activation_open_priority VALUES (?,?,?)
                        ON CONFLICT(query_group) DO UPDATE SET focused_at=excluded.focused_at,expires=excluded.expires''',
                               (group,time.time(),time.time()+180))
                return True
        except sqlite3.Error:
            return False
    return False


def waiting(archive,profiles,view,email):
    if enabled():
        try:
            match=candidate(archive,profiles,view,email)
            if match:
                with connection() as db:
                    row=db.execute('SELECT status FROM member WHERE key=?',(match[4],)).fetchone()
                return bool(row and row[0]=='pending')
        except sqlite3.Error:
            return False
    return False


def foreground_due(mailbox_id,now):
    if enabled():
        try:
            with connection() as db:
                gate=db.execute("SELECT value FROM meta WHERE key='next_provider_at'").fetchone()
                if gate and float(gate[0])>now:
                    return False
                return bool(db.execute('''SELECT 1 FROM activation_open_priority f JOIN provider p USING(query_group)
                    JOIN member m USING(query_group) WHERE m.mailbox=? AND m.status='pending' AND f.expires>?
                    AND p.state IN ('pending','retry') AND p.due<=? LIMIT 1''',(mailbox_id,now,now)).fetchone())
        except sqlite3.Error:
            return False
    return False
