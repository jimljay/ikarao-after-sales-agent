"""One independent, bounded activation lookup when an eligible message is opened."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import time

from app import activation_pending, activation_recovery, company_device_lookup as devices, mailboxes, stored_mail
from app.customer_history import identity
from app.mail_disposition import active as no_reply

LOG=logging.getLogger('ikarao.activation_foreground')
OPEN_WAIT=68
OPEN_RECORD_SECONDS=600
RUNNING_SECONDS=OPEN_WAIT+25
TASKS=set()
SCHEMA="""CREATE TABLE IF NOT EXISTS mail_activation_open(
   mailbox TEXT NOT NULL, scope TEXT NOT NULL, opened TEXT NOT NULL,
   status TEXT NOT NULL, due REAL NOT NULL,
   PRIMARY KEY(mailbox,scope,opened))"""


def selected(archive,profiles,thread,message):
    mailboxes.recheck()
    view=archive.get(thread,include_state=True)
    if (not view or view.get('reply_state')!='pending' or view.get('latest_customer_message_id')!=message
            or not activation_pending.visible(archive,thread) or no_reply(thread,message)):
        return None
    email=identity(view,archive.mailbox)
    if not email:
        return None
    return view,email,activation_pending.candidate(archive,profiles,view,email)


def has_time(value):
    return value.get('status')=='found' and devices.valid_time(value.get('first_activated_at'))


def _record(archive,scope,opened, *, create=False, terminal=None):
    with archive.connection() as db:
        if not create and not db.execute("SELECT 1 FROM sqlite_schema WHERE name='mail_activation_open'").fetchone():
            return ''
        if create:
            db.execute(SCHEMA)
        if create or terminal is not None:
            db.execute('BEGIN IMMEDIATE')
        now=time.time()
        if terminal is not None:
            db.execute('UPDATE mail_activation_open SET status=?,due=? WHERE mailbox=? AND scope=? AND opened=?',
                       (terminal,now+OPEN_RECORD_SECONDS,archive.mailbox,scope,opened))
            return terminal
        entry=db.execute('SELECT status,due FROM mail_activation_open WHERE mailbox=? AND scope=? AND opened=?',
                         (archive.mailbox,scope,opened)).fetchone()
        if entry:
            return entry[0] if entry[1]>now else 'expired'
        if db.execute('SELECT 1 FROM mail_activation_open WHERE mailbox=? AND scope=? AND status=? AND due>?',
                      (archive.mailbox,scope,'running',now)).fetchone():
            return 'running'
        if not create:
            return ''
        db.execute('DELETE FROM mail_activation_open WHERE rowid IN (SELECT rowid FROM mail_activation_open WHERE due<=? LIMIT 64)',(now,))
        if db.execute("SELECT COUNT(*) FROM mail_activation_open WHERE status='running' AND mailbox=? AND due>?",
                      (archive.mailbox,now)).fetchone()[0]>=4:
            return 'busy'
        db.execute('INSERT INTO mail_activation_open VALUES (?,?,?,?,?)',
                   (archive.mailbox,scope,opened,'running',now+RUNNING_SECONDS))
        return 'launch'


def _shared_budget(archive,group,fetch):
    now=time.time()
    interval=stored_mail.PROFILE_INTERVAL
    if activation_pending.enabled():
        # The dedicated worker uses the same provider ledger and profile budget.
        with activation_pending.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            saved=db.execute('SELECT state,payload,due FROM provider WHERE query_group=?',(group,)).fetchone()
            if saved and saved[0]=='found' and saved[1]:
                value=json.loads(saved[1])
                if has_time(value):
                    return value
            if saved and saved[0] in ('in_progress','legacy_probe') and saved[2]>now:
                return devices.result('pending','in_flight')
            gate=db.execute("SELECT value FROM meta WHERE key='next_provider_at'").fetchone()
            if gate and float(gate[0])>now:
                return devices.result('pending','provider_backoff')
            if not _reserve_budget(archive,now,interval):
                return devices.result('pending','provider_backoff')
            db.execute("INSERT OR REPLACE INTO meta VALUES ('next_provider_at',?)",(str(now+interval),))
    elif not _reserve_budget(archive,now,interval):
        return devices.result('pending','provider_backoff')
    outcome=fetch()
    reason=outcome.get('reason')
    cooldown={'rate_limited':activation_recovery.RATE_LIMIT_WAIT,
              'permission_denied':activation_recovery.REVOKED_WAIT}.get(reason,0)
    cooldown=max(cooldown,outcome.get('retry_after_seconds') or 0)
    if cooldown:
        due=time.time()+cooldown
        with archive.connection() as db:
            db.execute('''INSERT INTO mail_history_summary_budget VALUES (?,?,?)
                          ON CONFLICT(mailbox,priority) DO UPDATE SET next_due=max(next_due,excluded.next_due)''',
                       (archive.mailbox,activation_recovery.COOLDOWN_PRIORITY,due))
        if activation_pending.enabled():
            with activation_pending.connection() as db:
                db.execute("""INSERT INTO meta VALUES ('next_provider_at',?)
                ON CONFLICT(key) DO UPDATE SET value=max(CAST(meta.value AS REAL),CAST(excluded.value AS REAL))""",
                           (str(due),))
    return outcome


def _reserve_budget(archive,now,interval):
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('''SELECT 1 FROM mail_history_summary_budget
            WHERE mailbox=? AND priority IN (?,?) AND next_due>?''',
            (archive.mailbox,stored_mail.PROFILE_BUDGET,activation_recovery.COOLDOWN_PRIORITY,now)).fetchone():
            return False
        db.execute('INSERT OR REPLACE INTO mail_history_summary_budget VALUES (?,?,?)',
                   (archive.mailbox,stored_mail.PROFILE_BUDGET,now+interval))
        return True


def _step(archive,profiles,thread,message,scope,group,opened_at):
    current=selected(archive,profiles,thread,message)
    if not current or not current[2] or current[2][4]!=scope:
        return devices.result('unavailable','changed')
    view,email,_=current
    with profiles.db() as db:
        saved=devices.activation_snapshot(db,scope)
        fresh,failed=devices.activation_attempt(db,scope)
    if fresh>=opened_at and (saved or failed):
        # An ordinary worker or another open already tried this exact scope.
        # An older definitive miss must not mask a newer failed attempt.
        return failed or saved

    def request(fetch):
        def verify_and_fetch():
            rebound=selected(archive,profiles,thread,message)
            if not rebound or not rebound[2] or rebound[2][4]!=scope:
                return devices.result('unavailable','changed')
            return fetch()
        return _shared_budget(archive,group,verify_and_fetch)

    return devices.opening_lookup(profiles,view,email,claim_provider=request)


async def run(archive,profiles,thread,message,scope,group,opened):
    start=time.time()
    code='provider_backoff'
    try:
        while time.time()-start<OPEN_WAIT:
            value=await asyncio.to_thread(_step,archive,profiles,thread,message,scope,group,start)
            if value.get('status')!='pending':
                code='done' if (has_time(value) or value.get('status') in ('found','not_found','conflict')) else value.get('reason','error')
                if code not in ('done','changed','no_confirmed_serial'):
                    LOG.info('foreground_activation_finished outcome=%s',code)
                return
            await asyncio.sleep(2)
    except Exception as exc:
        code='unavailable'
        LOG.info('foreground_activation_stopped category=%s',type(exc).__name__)
    finally:
        await asyncio.to_thread(_record,archive,scope,opened,terminal=code)


def _owner(opened):
    binding=mailboxes.current.get()
    if not binding or not binding.actor_id:
        return ''
    return hashlib.sha256((binding.actor_id+'\0'+opened).encode()).hexdigest()


async def status(archive,profiles,thread,message,opened, *, start=False):
    owner=_owner(opened)
    if not owner:
        return {'activation':devices.result('unavailable','mailbox_not_enabled'),'waiting':False}
    try:
        current=await asyncio.to_thread(selected,archive,profiles,thread,message)
        if not current:
            return {'activation':devices.result('unavailable','changed'),'waiting':False}
        view,email,match=current
        value=await asyncio.to_thread(devices.lookup,profiles,view,email,stored_only=True)
        if has_time(value):
            return {'activation':value,'waiting':False}
        if not match:
            return {'activation':value,'waiting':False,
                    'waiting_for_sn':value.get('reason') in ('no_confirmed_serial','changed')}
        _,_,serial,_,scope,group=match
        value={**value,'serial_number':serial,'message_id':message}
        state=await asyncio.to_thread(_record,archive,scope,owner,create=start)
        if state=='launch':
            task=asyncio.create_task(run(archive,profiles,thread,message,scope,group,owner))
            TASKS.add(task)
            task.add_done_callback(TASKS.discard)
        if state not in ('','launch','running','done'):
            # Keep this open's actual transient outcome separate from a saved older miss.
            value={**value,'status':'error','reason':state}
        return {'activation':value,'waiting':state in ('launch','running'),'requestable':not state}
    except sqlite3.Error:
        return {'activation':devices.result('error','storage_unavailable'),'waiting':False}
