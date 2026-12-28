"""Prepare durable text from the Gmail mirror without fetching from Gmail."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import zlib
from contextlib import suppress

from app.mail_display import with_display_fields

PROFILE_INTERVAL = 60
PROFILE_MAX_ATTEMPTS = 4
PROFILE_BUDGET = -3
PROFILE_ORDER_MIGRATION = -4

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_history_text (
    mailbox TEXT NOT NULL, thread_id TEXT NOT NULL, revision TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', payload TEXT, retry_after REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(mailbox,thread_id)
);
CREATE INDEX IF NOT EXISTS mail_history_text_due ON mail_history_text(mailbox,status,retry_after);
CREATE TABLE IF NOT EXISTS mail_history_text_progress (
    mailbox TEXT PRIMARY KEY, phase TEXT NOT NULL, latest_ms INTEGER NOT NULL, thread_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_history_summary_budget (
    mailbox TEXT NOT NULL, priority INTEGER NOT NULL, next_due REAL NOT NULL,
    PRIMARY KEY(mailbox,priority)
);
CREATE TABLE IF NOT EXISTS mail_profile_enrichment (
    mailbox TEXT NOT NULL, thread_id TEXT NOT NULL, revision TEXT NOT NULL,
    due REAL NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(mailbox,thread_id)
);
CREATE INDEX IF NOT EXISTS mail_profile_enrichment_due ON mail_profile_enrichment(mailbox,due,attempt);
"""


def enabled():
    return os.getenv('MAIL_STORED_TEXT_ENABLED', '').lower() == 'true'


def revision(view):
    turns = [(turn.get('id'), turn.get('body'), turn.get('date'), turn.get('role'), turn.get('is_support'),
              [file.get('filename', '') for file in turn.get('attachments') or ()])
             for turn in view.get('turns', ())]
    return hashlib.sha256(json.dumps(['history-v1',turns],ensure_ascii=False).encode()).hexdigest()


def enqueue(db, mailbox, thread, version):
    db.execute("""INSERT INTO mail_history_text(mailbox,thread_id,revision) VALUES (?,?,?)
                  ON CONFLICT DO UPDATE SET revision=excluded.revision,status='pending',payload=NULL,retry_after=0
                  WHERE mail_history_text.revision<>excluded.revision""",
               (mailbox,thread,version))


def lookup(archive, view):
    with archive.connection() as db:
        record = db.execute('''SELECT revision,status,payload FROM mail_history_text
                            WHERE mailbox=? AND thread_id=?''', (archive.mailbox,view['thread_id'])).fetchone()
    if not record or record[0] != revision(view):
        return {'status':'missing','items':[]}
    return {'status':record[1],'items':json.loads(record[2]) if record[2] else []}


def _next_existing(db, box):
    """Page through old snapshots once on stable keys, pending inbox first."""
    checkpoint = db.execute('SELECT phase,latest_ms,thread_id FROM mail_history_text_progress WHERE mailbox=?',
                            (box,)).fetchone()
    phase, received, pointer = tuple(checkpoint) if checkpoint else ('pending',2**63-1,'')
    if phase == 'done':
        return None
    if phase == 'pending':
        row = db.execute("""SELECT id,latest_ms FROM mail_threads WHERE mailbox=? AND state='pending'
                          AND (latest_ms<? OR (latest_ms=? AND id>?)) ORDER BY latest_ms DESC,id LIMIT 1""",
                         (box,received,received,pointer)).fetchone()
        if not row:
            phase, received, pointer = 'history',0,''
    if phase == 'history':
        row = db.execute('SELECT id,latest_ms FROM mail_threads WHERE mailbox=? AND id>? ORDER BY id LIMIT 1',
                         (box,pointer)).fetchone()
    if row:
        pointer, received = row
        # Record the work in the same transaction as the cursor. A worker
        # restart between selection and preparation must not skip this thread.
        db.execute("""INSERT OR IGNORE INTO mail_history_text(mailbox,thread_id,revision)
                      VALUES (?,?,'')""", (box,pointer))
    else:
        phase = 'done'
    db.execute('INSERT OR REPLACE INTO mail_history_text_progress VALUES (?,?,?,?)',(box,phase,received,pointer))
    return pointer if row else None


def claim(archive):
    """Advance one source snapshot at a time under the mailbox worker lease."""
    box = archive.mailbox
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT h.thread_id FROM mail_history_text h JOIN mail_threads t
                            ON t.mailbox=h.mailbox AND t.id=h.thread_id WHERE h.mailbox=?
                            AND h.status='pending' AND h.retry_after<=?
                            ORDER BY (t.state='pending') DESC,t.latest_ms DESC,t.id LIMIT 1""",
                         (box,time.time())).fetchone()
        return row[0] if row else _next_existing(db,box)


def prepare(archive, thread_id, *, queue_chinese=True):
    from app import chinese_reading, history_tiers
    view = archive.get(thread_id, include_state=True)
    if not view:
        return
    version = revision(view)
    if lookup(archive, view)['status'] == 'ready':
        return False
    # Persist extracted excerpts for the same displayed text used by the history UI.
    turns = with_display_fields(view).get('turns',[])
    items = history_tiers.excerpts(archive.mailbox,thread_id,turns)
    sources = []
    if queue_chinese and view.get('reply_state') != 'notice':
        sources = [entry for turn in view.get('turns',())
                   if (entry := chinese_reading.turn_source(turn,archive.mailbox,thread_id))
                   and entry.text and len(entry.text) <= chinese_reading.MAX_BODY]
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT snapshot,state,latest_ms FROM mail_threads WHERE mailbox=? AND id=?',
                         (archive.mailbox,thread_id)).fetchone()
        if row is None:
            return
        if revision(json.loads(zlib.decompress(row[0]))) != version:
            return
        enqueue(db,archive.mailbox,thread_id,version)
        db.execute("""UPDATE mail_history_text SET status='ready',payload=? WHERE mailbox=? AND thread_id=?""",
                   (json.dumps(items,ensure_ascii=False),archive.mailbox,thread_id))
        if row[1] == 'pending' and row[2] >= int(time.time()*1000) - 30*history_tiers.DAY:
            db.execute("""INSERT INTO mail_profile_enrichment(mailbox,thread_id,revision) VALUES (?,?,?)
                          ON CONFLICT DO UPDATE SET revision=excluded.revision,due=0,attempt=0
                          WHERE mail_profile_enrichment.revision<>excluded.revision""",
                       (archive.mailbox,thread_id,version))
        for entry in sources:
            db.execute("""INSERT INTO mail_chinese_reading(mailbox,thread_id,message_id,mode,revision,priority)
                          VALUES (?,?,?,'summary',?,?)
                          ON CONFLICT DO UPDATE SET revision=excluded.revision,status='pending',attempts=0,
                              due=0,lease='',result='',priority=excluded.priority
                          WHERE mail_chinese_reading.revision<>''
                            AND mail_chinese_reading.revision<>excluded.revision""",
                       (archive.mailbox,thread_id,entry.message,entry.revision,
                        -1 if view.get('reply_state') == 'pending' else -2))
    return True


def process(archive, *, queue_chinese=True):
    thread_id = claim(archive)
    if not thread_id:
        return False
    try:
        prepare_profile(archive,thread_id)
        prepare(archive,thread_id,queue_chinese=queue_chinese)
    except Exception:
        # Keep originals readable, back off the affected projection, report without customer text.
        view = archive.get(thread_id)
        if view:
            with archive.connection() as db:
                known = db.execute('SELECT 1 FROM mail_history_text WHERE mailbox=? AND thread_id=?',
                                   (archive.mailbox,thread_id)).fetchone()
                if not known:
                    enqueue(db,archive.mailbox,thread_id,revision(view))
                db.execute("""UPDATE mail_history_text SET retry_after=? WHERE mailbox=? AND thread_id=? AND status='pending'""",
                           (time.time()+300,archive.mailbox,thread_id))
        logging.getLogger(__name__).warning('mail history text preparation failed')
    return True



def prepare_profile(archive, thread_id):
    """Update deterministic fields from existing evidence, leaving remote lookups to intake or explicit requests."""
    from app.customer_history import identity
    from app.customer_inquiry import ensure
    from app.customer_profiles import ingest, ingest_enriched
    from app.document_reading import ENGINE
    from app.feature_routes import store
    view=archive.get(thread_id,include_state=True)
    if not view or view.get('reply_state')!='pending':
        return
    email=identity(view,archive.mailbox)
    if not email:
        return
    profiles=store()
    if profiles.mailbox!=archive.mailbox:
        return
    readings=archive.message_readings(thread_id,ENGINE)
    view={**view,'attachment_readings':readings}
    if readings:
        ingest_enriched(view,profiles)
    else:
        ingest(view,None,profiles)
    ensure(profiles,view,email)


def requeue_profile(archive, thread_id):
    view=archive.get(thread_id,include_state=True)
    if not view or view.get('reply_state')!='pending':
        return
    with archive.connection() as db:
        db.execute('''INSERT INTO mail_profile_enrichment(mailbox,thread_id,revision) VALUES (?,?,?)
                      ON CONFLICT DO UPDATE SET revision=excluded.revision,due=0,attempt=0''',
                   (archive.mailbox,thread_id,revision(view)))


def claim_profile(archive, *, prepare_orders=False):
    """Persist the next attempt and the mailbox budget before calling a provider."""
    now = time.time()
    box = archive.mailbox
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if prepare_orders and db.execute('INSERT OR IGNORE INTO mail_history_summary_budget VALUES (?,?,0)',
                                         (box,PROFILE_ORDER_MIGRATION)).rowcount:
            db.execute('''UPDATE mail_profile_enrichment SET due=0,attempt=0
                          WHERE mailbox=? AND attempt=? AND thread_id IN (
                            SELECT id FROM mail_threads WHERE mailbox=? AND state='pending' AND latest_ms>=?
                            AND json_array_length(summary,'$.order_hints')>0)''',
                       (box,PROFILE_MAX_ATTEMPTS,box,int(now*1000)-30*86400000))
        budget = db.execute('SELECT next_due FROM mail_history_summary_budget WHERE mailbox=? AND priority=?',
                            (box,PROFILE_BUDGET)).fetchone()
        if budget and budget[0]>now:
            return None
        row = db.execute("""SELECT p.thread_id,p.revision,p.attempt FROM mail_profile_enrichment p
            JOIN mail_threads t ON t.mailbox=p.mailbox AND t.id=p.thread_id
            WHERE p.mailbox=? AND p.attempt<? AND p.due<=? AND t.state='pending'
            ORDER BY t.latest_ms DESC,t.id LIMIT 1""",(box,PROFILE_MAX_ATTEMPTS,now)).fetchone()
        if not row:
            return None
        thread, version, prior = row
        next_due = now+PROFILE_INTERVAL*2**prior
        db.execute('UPDATE mail_profile_enrichment SET due=?,attempt=? WHERE mailbox=? AND thread_id=? AND revision=?',
                   (next_due,prior+1,box,thread,version))
        db.execute('INSERT OR REPLACE INTO mail_history_summary_budget VALUES (?,?,?)',
                   (box,PROFILE_BUDGET,now+PROFILE_INTERVAL))
        return thread, version, next_due


async def enrich_profile(archive):
    from app import activation_pending, activation_recovery, company_device_lookup, customer_erp, document_reading, mailboxes, shipment_channel
    from app.customer_history import identity
    from app.customer_profiles import scoped_view
    from app.erp_compact_profile import authorization_scope
    from app.erp_order_archive import OrderArchive
    from app.feature_routes import store

    binding = mailboxes.current.get()
    if not binding or binding.actor_id or binding.box['email'].casefold()!=archive.mailbox:
        return
    if await asyncio.to_thread(activation_pending.foreground_due,binding.box['id'],time.time()):
        return
    from app import erp_order_queue
    order_authority = "" if erp_order_queue.enabled(binding.settings) else authorization_scope(binding.settings)
    granted = await asyncio.to_thread(claim_profile,archive,prepare_orders=bool(order_authority))
    if not granted:
        await asyncio.to_thread(activation_recovery.run,archive)
        return
    thread, version, next_due = granted

    def current():
        mailboxes.recheck()
        view = archive.get(thread,include_state=True)
        if view and view.get('reply_state')=='pending' and revision(view)==version:
            return view

    finished = False
    def defer_order(retry_at, *, attempted):
        with archive.connection() as db:
            db.execute('''UPDATE mail_profile_enrichment SET due=max(due,?),attempt=attempt-?
                WHERE mailbox=? AND thread_id=? AND revision=? AND due=?''',
                (retry_at,int(not attempted),archive.mailbox,thread,version,next_due))

    try:
        view = await asyncio.to_thread(current)
        email = identity(view,archive.mailbox) if view else ''
        turns = scoped_view(view,email,archive.mailbox).get('turns',[]) if email else []
        if not turns:
            finished = True
            return
        readings, pending = await document_reading.profile_readings(archive,view,turns[-1])
        view = await asyncio.to_thread(current)
        if not view:
            finished = True
            return
        profiles = store()
        if profiles.mailbox!=archive.mailbox:
            return
        view = {**view,'attachment_readings':readings}
        options = dict(require_archived=True,archived_worker=True)
        activation = await asyncio.to_thread(company_device_lookup.lookup,profiles,view,email,**options)
        shipment = await asyncio.to_thread(shipment_channel.lookup,profiles,view,email,**options)
        erp_status = 'idle'
        if order_authority:
            erp_store = customer_erp.store(binding.settings)
            _, scope, hints, _, _ = await asyncio.to_thread(customer_erp.inputs,view,erp_store)
            if hints and await asyncio.to_thread(current):
                durable=OrderArchive(erp_store,email)
                retry_at=await asyncio.to_thread(durable.retry_at)
                if retry_at>time.time():
                    await asyncio.to_thread(defer_order,retry_at,attempted=False)
                    return

                def still_current():
                    saved = current()
                    return bool(saved and customer_erp.inputs(saved,erp_store)[1]==scope)

                saved = await asyncio.to_thread(erp_store.read,email,scope)
                needs_projection = saved['status'] in {'ready','partial'} and saved.get('_compact_authority')!=order_authority
                result = await customer_erp.prepare(view,binding.settings,s=erp_store,force=needs_projection,
                                                    check_access=still_current)
                erp_status = result.get('status','idle')
                if result.get('error_code') in {'rate_limited','permission_denied'}:
                    await asyncio.to_thread(defer_order,await asyncio.to_thread(durable.retry_at),attempted=True)
                    return
                if erp_status in {'ready','partial'}:
                    saved = await asyncio.to_thread(erp_store.read,email,scope)
                    if saved.get('_compact_authority')!=order_authority:
                        erp_status = 'loading'
                    elif activation.get('reason') == 'no_confirmed_serial':
                        def has_serial():
                            return any((durable.read(order) or {}).get('ship_serial') for order in hints)
                        if await asyncio.to_thread(has_serial):
                            activation = await asyncio.to_thread(company_device_lookup.lookup,profiles,view,email,**options)
        finished = (not pending and all(result.get('status') not in {'pending','error'}
                    for result in (activation,shipment)) and erp_status not in {'loading','failed','discarded'})
    finally:
        if finished:
            with archive.connection() as db:
                db.execute('''UPDATE mail_profile_enrichment SET attempt=?
                              WHERE mailbox=? AND thread_id=? AND revision=? AND due=?''',
                           (PROFILE_MAX_ATTEMPTS,archive.mailbox,thread,version,next_due))


async def loop():
    from fastapi import HTTPException
    from app import chinese_reading, mailboxes, mail_sync, main, stability

    async def one():
        settings = main.get_settings()
        with suppress(HTTPException):
            async with main.resource_lease(['local-mail-text:'+settings.support_email],wait_seconds=0,ttl=60):
                archive = mail_sync.store()
                return await asyncio.to_thread(process,archive,queue_chinese=chinese_reading.enabled())
        return False

    while True:
        try:
            await mailboxes.each(one)
        except Exception:
            stability.alert('mail_text_worker_failed')
        await asyncio.sleep(3)



async def profile_loop():
    from app import mailboxes, mail_sync, stability

    async def one():
        await enrich_profile(mail_sync.store())

    while True:
        try:
            await mailboxes.each(one)
        except Exception:
            stability.alert('mail_profile_enrichment_failed')
        await asyncio.sleep(5)


def draft_snapshot(mirror, history, draft_id):
    """Display a saved draft without manufacturing a live Gmail revision."""
    with history.connection() as db:
        binding = db.execute("""SELECT thread_id,parent FROM draft_parents WHERE mailbox=? AND draft_id=?
                               ORDER BY rowid DESC LIMIT 1""",(mirror.mailbox,draft_id)).fetchone()
    if not binding:
        return None
    thread, parent = binding
    view = mirror.get(thread,include_state=True)
    hint = history.draft_hint(thread,parent)
    if not view or view.get('latest_customer_message_id')!=parent or not hint or hint['draft_id']!=draft_id:
        return None
    result = with_display_fields({**view,'id':draft_id,'body':hint['body'],'reply_body':hint['body'],
                                  'revision':None,'localReply':True,'savedSnapshot':True,'verifying':True,
                                  'stored_only':True,'latest_customer_message_id':parent})
    from app.reply_quality import review_quality
    return {**result,**review_quality(result)}



def draft_page(mirror, history, offset=0, limit=40):
    with history.connection() as db:
        candidates=db.execute("""SELECT draft_id,thread_id,parent FROM draft_parents WHERE mailbox=?
                                 ORDER BY rowid DESC LIMIT ? OFFSET ?""",(mirror.mailbox,limit+1,offset)).fetchall()
    rows=[]
    for draft_id, thread, parent in candidates[:limit]:
        view=mirror.get(thread,include_state=True)
        hint=history.draft_hint(thread,parent)
        if (view and view.get('reply_state')=='pending' and view.get('latest_customer_message_id')==parent
                and hint and hint['draft_id']==draft_id):
            turn=next((t for t in view.get('turns',()) if t.get('id')==parent),{})
            rows.append({'id':draft_id,'thread_id':thread,'latest_customer_message_id':parent,
                         'subject':view.get('subject'),'sender':turn.get('sender') or turn.get('from',''),
                         'draft_source':'agent'})
    return {'drafts':rows,'next_page_token':str(offset+limit) if len(candidates)>limit else '',
            'cached':True,'hidden_legacy_count':0,'source':'workbench_storage'}
