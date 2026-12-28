"""Bounded Gmail synchronization. No LLM calls, labels, drafts or sends."""
from __future__ import annotations
import asyncio
import errno
import socket
import ssl
from contextvars import ContextVar
from contextlib import suppress
from app.stability import alert, beat

import os
import logging
import shutil
import time
import uuid
import random
from app import gmail_scheduler
import json
import zlib
import hashlib
from email.utils import getaddresses
from pathlib import Path
from app.mail_archive import MailArchive, CUTOFF_MS
from app.mail_display import with_display_fields
from app.mailbox_workflow import classify_thread
from app.email_parser import extract_email_address, is_website_support_form, parse_website_form_submission,extract_order_id_hints


delta_receipt=ContextVar('delta_receipt',default=None)
fence=ContextVar('sync_fence',default=None)
stage=ContextVar('sync_stage',default='recent')
RECOVERY_BATCH = 20
RENEW_INTERVAL = 30


MAX_SYNC_RETRIES = 3
log = logging.getLogger("ikarao.mail_sync")


class LostLease(RuntimeError):
    pass


def archive_path():
    from app import main
    s=main.get_settings()
    return os.getenv('MAIL_ARCHIVE_DB_PATH') or str(Path(s.operations_db_path).parent/'mail-archive.db')


def store():
    from app import main
    return MailArchive(archive_path(),main.get_settings().support_email)


def parse_raw(client,raw):
    from app.review_mail import conversation_from_raw
    view=conversation_from_raw(client,raw,truncate=False)
    aika_senders = {t['id']: t['sender'] for t in view['turns']
                    if t.get('aika_feedback') and t.get('profile_eligible')}
    view.update(thread_id=raw['id'],subject=(view['turns'][-1].get('subject') or '') if view['turns'] else '')
    summary=classify_thread(raw,client.support_email,aika_senders=aika_senders)
    from app.away_receipt import receipt
    turns=view['turns']
    if turns and receipt(turns[-1]) and len(turns)>1:
        # Preserve the unanswered customer's actual message ID, clock and draft.
        receipt_ids={t['id'] for t in turns if receipt(t)}
        previous=classify_thread({**raw,'messages':[m for m in raw['messages'] if m['id'] not in receipt_ids]},
                                 client.support_email,aika_senders=aika_senders)
        if previous and previous['reply_state']=='pending':
            summary=previous
            for turn in turns:
                if turn['id'] in receipt_ids:
                    turn['profile_eligible']=False
    if not summary:
        latest=next((m for m in reversed(raw.get('messages',[])) if 'DRAFT' not in m.get('labelIds',[])),{})
        headers={h['name'].lower():h['value'] for h in latest.get('payload',{}).get('headers',[])}
        summary={'reply_state':'notice','subject':headers.get('subject','（无主题）'),
                 'sender':headers.get('from',''),'customer':headers.get('from',''),'has_agent_draft':False}
    summary['order_hints']=sorted({o for t in view['turns'] for o in extract_order_id_hints(t.get('body','')+' '+t.get('subject',''))})
    if all('TRASH' in m.get('labelIds',[]) or 'SPAM' in m.get('labelIds',[]) for m in raw.get('messages',[])):
        summary['reply_state']='notice'
    people=list(aika_senders.values())
    for msg in raw.get('messages',[]):
        h={x['name'].lower():x['value'] for x in msg.get('payload',{}).get('headers',[])}
        people.extend(addr.lower() for _,addr in getaddresses([h.get(k,'') for k in ('from','to','cc','reply-to')]) if '@' in addr)
        if is_website_support_form(h):
            turn=next((t for t in view['turns'] if t['id']==msg['id']),{})
            form=parse_website_form_submission(turn.get('body',''))
            from app.email_parser import form_recipient
            email=form_recipient(h,form,client.support_email)
            if email:
                people.append(email)
                if msg['id']==summary.get('latest_customer_message_id'):summary['customer']=email
    return view,summary,people


def save_raw(client,raw,*,isolate=False,retry=False):
    archive=store()
    try:
        view,summary,people=parse_raw(client,raw)
    except (ValueError,KeyError,TypeError,IndexError,RecursionError,OverflowError,AttributeError) as exc:
        if not isolate or not raw.get('id'):
            raise
        archive.repair(raw['id'],stage.get(),type(exc).__name__,retry)
        alert('mail_parse_failed')
        return None
    if not archive.save(view,summary,people,raw):
        return with_display_fields(archive.get(raw['id']) or view)
    if isolate:archive.repair(raw['id'])
    if summary.get('reply_state')!='notice':
        try:
            from app.customer_profiles import ingest
            ingest(view,summary)
        except Exception:
            import logging
            logging.getLogger('ikarao.profiles').warning('Automatic customer profile update deferred; mirror retained.')
    return with_display_fields(view)


def fetch_thread(client,tid):
    raw=client.service.users().threads().get(userId='me',id=tid,format='full').execute()
    return save_raw(client,raw)


def sync_page(client,query,token='',changed=None,*,labels_only=(),receipts=None):
    response=({'threads':[{'id':tid, 'historyId':changed[tid] if isinstance(changed,dict) else ''} for tid in changed]} if changed is not None else
              client.service.users().threads().list(userId='me',q=query,maxResults=20,pageToken=token or None).execute())
    items=response.get('threads',[])
    archive=store()
    listed={item['id'] for item in items}
    versions={item['id']:int(item['historyId']) for item in items
              if str(item.get('historyId','')).isdigit() and int(item['historyId'])>0}
    unversioned=listed-versions.keys()
    resume={}
    if changed is None:
        # Only threads.list pages use receipts. history.list must always process newer events.
        # The initial profile high-water is sampled before the sweep, so updates during a
        # retry are subsequently consumed by changes(), including changes to skipped rows.
        anchor=archive.state().get('initial_history','')
        page=hashlib.sha256(json.dumps([query,token,anchor]).encode()).hexdigest()
        scope=(archive.mailbox,stage.get(),page)
        with archive.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            archive._guard(db)
            db.execute('DELETE FROM mail_sync_page_done WHERE mailbox=? AND stage=? AND page<>?',scope)
            rows=db.execute('SELECT thread_id,revision FROM mail_sync_page_done WHERE mailbox=? AND stage=? AND page=?',scope)
            for tid,revision in rows.fetchall():
                if tid in unversioned:
                    resume[tid]=revision
                elif tid not in listed:
                    db.execute('DELETE FROM mail_sync_page_done WHERE mailbox=? AND stage=? AND page=? AND thread_id=?',(*scope,tid))
        versions.update(resume)
    if versions:
        with archive.connection() as db:
            marks=','.join('?' for _ in versions)
            committed={r[0]:int(r[1] or 0) for r in db.execute(
                f"""SELECT t.id,json_extract(t.summary,'$.gmail_history_id') FROM mail_threads t
                    JOIN mail_raw r ON t.mailbox=r.mailbox AND t.id=r.id
                    WHERE t.mailbox=? AND t.id IN ({marks})""",(archive.mailbox,*versions))}
        items=[item for item in items if item['id'] not in versions
               or committed.get(item['id'],0)<versions[item['id']]]
    lightweight = set(labels_only).intersection(committed if versions else ())
    needs_full = []
    def merge_labels(tid,result):
        # A response can be ahead of this history page. Never mark newer content as mirrored
        # based on metadata alone, even when the current message IDs happen to match.
        if not versions.get(tid) or str(result.get('historyId',''))!=str(versions[tid]):
            return None
        with archive.connection() as db:
            row=db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=?',(archive.mailbox,tid)).fetchone()
        if not row:
            return None
        raw=json.loads(zlib.decompress(row[0]))
        messages=result.get('messages') or []
        if not messages or any(not m.get('id') or not isinstance(m.get('labelIds'),list) for m in messages):
            return None
        labels={m['id']:m['labelIds'] for m in messages}
        if len(labels)!=len(messages) or set(labels)!={m['id'] for m in raw['messages']}:
            return None
        for m in raw['messages']:
            if (not (m.get('payload') or {}).get('headers') or not m.get('internalDate')
                    or 'DRAFT' in (m.get('labelIds') or []) or 'DRAFT' in labels[m['id']]):
                return None
            m['labelIds']=labels[m['id']]
        raw['historyId']=result['historyId']
        return raw

    expected={item['id'] for item in items}
    saved,removed,errors=set(),set(),[]
    def received(request_id,result,exception):
        if receipts is None:
            return persist(request_id,result,exception)
        page,signatures=receipts
        marker=delta_receipt.set((archive.mailbox,'delta',page,request_id,signatures[request_id]))
        try:
            return persist(request_id,result,exception)
        finally:
            delta_receipt.reset(marker)

    def persist(request_id,result,exception):
        if request_id not in expected:
            raise RuntimeError('unexpected_gmail_batch_item')
        if exception:
            if getattr(getattr(exception,'resp',None),'status',None)==404:
                store().remove(request_id)
                store().repair(request_id)
                removed.add(request_id)
            else:errors.append(exception)
            return
        if not result or result.get('id')!=request_id:
            raise RuntimeError('invalid_gmail_batch_item')
        # Persist completed items even if a sibling or a later batch is refused.
        # The caller advances the history/page cursor only after all items finish.
        if request_id in lightweight:
            result=merge_labels(request_id,result)
            if result is None:
                needs_full.append({'id':request_id})
                return
        view=save_raw(client,result,isolate=True)
        revision=str(result.get('historyId',''))
        if changed is None and request_id in unversioned and view and revision.isdigit() and int(revision)>0:
            with archive.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                archive._guard(db)
                db.execute('INSERT OR REPLACE INTO mail_sync_page_done VALUES (?,?,?,?,?)',
                           (*scope,request_id,int(revision)))
        saved.add(request_id)
    from app.gmail_batch import read_many
    def request(item):
        options = dict(format='minimal',fields='id,historyId,messages(id,labelIds)') if item['id'] in lightweight else dict(format='full')
        return client.service.users().threads().get(userId='me',id=item['id'],**options)
    try:
        read_many(client,items,request,received)
        if needs_full and not errors:
            lightweight.clear()
            read_many(client,needs_full,request,received)
    except Exception as exc:
        if getattr(getattr(exc,'resp',None),'status',None)==404:
            raise RuntimeError('gmail_batch_not_found') from None
        raise
    if errors:raise errors[0]
    if expected!=saved|removed:
        raise RuntimeError('incomplete_gmail_batch')
    if changed is None:
        with archive.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            archive._guard(db)
            db.execute('DELETE FROM mail_sync_page_done WHERE mailbox=? AND stage=? AND page=?',scope)
    return {'count':len(saved)+len(resume.keys()-expected),'next_page_token':response.get('nextPageToken',''),
            'thread_ids':sorted(listed)}


def delta_page(history_id,token):
    return hashlib.sha256(json.dumps([history_id,token or '']).encode()).hexdigest()


def changes(client,history_id,token=''):
    response=client.service.users().history().list(userId='me',startHistoryId=history_id,
                                                  pageToken=token or None,maxResults=20).execute()
    versions={}
    content=set()
    fingerprints={}
    arrivals=[]
    for entry in response.get('history',[]):
        revision=int(entry.get('id') or 0)
        typed=set()
        for key in ('messagesAdded','messagesDeleted','labelsAdded','labelsRemoved'):
            for change in entry.get(key,[]):
                message=change.get('message') or {}
                tid=message.get('threadId')
                if not tid:continue
                if key=='messagesAdded' and message.get('id'):
                    labels=set(message.get('labelIds') or [])
                    if (not labels or 'INBOX' in labels) and not labels.intersection(
                            {'SPAM','TRASH','DRAFT','SENT','CATEGORY_PROMOTIONS','CATEGORY_SOCIAL'}):
                        arrivals.append((tid,message['id']))
                typed.add(message.get('id') or tid)
                fingerprints.setdefault(tid,[]).append((key,revision,change))
                if key in ('messagesAdded','messagesDeleted'):content.add(tid)
        for message in entry.get('messages',[]):
            tid=message.get('threadId')
            if tid and (message.get('id') or tid) not in typed:
                content.add(tid)
                fingerprints.setdefault(tid,[]).append(('unspecified',revision,message))
    signatures={}
    for tid,events in fingerprints.items():
        versions[tid]=max(e[1] for e in events) if all(e[1] for e in events) else 0
        encoded=json.dumps(events,sort_keys=True,separators=(',',':')).encode()
        signatures[tid]=int.from_bytes(hashlib.sha256(encoded).digest()[:7],'big')
    archive=store()
    page=delta_page(history_id,token)
    with archive.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        archive._guard(db)
        db.execute("DELETE FROM mail_sync_page_done WHERE mailbox=? AND stage='delta' AND page<>?",(archive.mailbox,page))
        done=dict(db.execute("SELECT thread_id,revision FROM mail_sync_page_done WHERE mailbox=? AND stage='delta' AND page=?",(archive.mailbox,page)))
    ordered=sorted(tid for tid in versions if done.get(tid)!=signatures[tid])
    for start in range(0,len(ordered),20):
        group={tid:versions[tid] for tid in ordered[start:start+20]}
        sync_page(client,'',changed=group,labels_only=group.keys()-content,receipts=(page,signatures))
    result={'history_id':response.get('historyId',history_id),'token':response.get('nextPageToken','')}
    if arrivals:result['inbound_arrivals']=arrivals
    return result


def retry_one(client,tid):
    try:
        row=client.service.users().threads().get(userId='me',id=tid,format='full').execute()
    except Exception as exc:
        if getattr(getattr(exc,'resp',None),'status',None)!=404:
            raise
        store().remove(tid)
        store().repair(tid)
        return
    if row.get('id')!=tid:
        raise RuntimeError('repair_thread_mismatch')
    save_raw(client,row,isolate=True,retry=True)


_TRANSIENT_ERRNOS = {
    errno.EPIPE, errno.ECONNRESET, errno.ETIMEDOUT, errno.EHOSTUNREACH,
    errno.ENETUNREACH, errno.ECONNREFUSED, errno.ECONNABORTED,
}
_TRANSPORT_ERRORS = {
    'TransportError', 'ReadTimeout', 'ConnectTimeout', 'WriteTimeout', 'PoolTimeout',
    'RemoteProtocolError', 'ConnectError', 'ReadError', 'WriteError', 'NetworkError',
    'TimeoutException', 'ServerNotFoundError', 'SSLEOFError', 'IncompleteRead',
}


def _rate_limited(code, reasons):
    return code == 429 or (code == 403 and any(
        reason in ('rateLimitExceeded', 'userRateLimitExceeded', 'quotaExceeded') for reason in reasons))


def _is_transient_sync_error(exc, code=None, reasons=None) -> bool:
    if code is None:
        code = getattr(getattr(exc, 'resp', None), 'status', None)
    if code == 403 and reasons is None:
        from app.gmail_quota import error_details
        reasons, _ = error_details(exc)
    names = {cls.__name__ for cls in type(exc).__mro__}
    if (code in (400, 401, 404) or isinstance(exc, (LostLease, ssl.SSLCertVerificationError))
            or any('RefreshError' in name or 'CertVerificationError' in name or 'CertificateError' in name
                   for name in names)
            or 'invalid_grant' in str(exc).lower()
            or 'invalid_grant' in str(getattr(exc, 'content', '')).lower()):
        return False
    if code in (403, 429):
        return _rate_limited(code, reasons)
    if isinstance(code, int) and 500 <= code < 600:
        return True
    return (isinstance(exc, (TimeoutError, ConnectionError, ssl.SSLError))
            or isinstance(exc, socket.gaierror) and exc.errno == socket.EAI_AGAIN
            or isinstance(exc, OSError) and exc.errno in _TRANSIENT_ERRNOS
            or bool(names & _TRANSPORT_ERRORS))


def recovery(state,phase,exc,shared_delay=0):
    from app.gmail_quota import CoolingDown, retry_after
    if isinstance(exc, CoolingDown):
        # A sibling consumed the probe or established a cooldown before our wire call.
        if phase == "older":
            return dict(older_next=time.time()+retry_after(exc), older_error="gmail_rate_limited")
        return dict(next_sync=time.time()+retry_after(exc), error="gmail_rate_limited")
    code=getattr(getattr(exc,'resp',None),'status',None)
    content=getattr(exc,'content',b'')
    try:
        err=json.loads(content).get('error',{})
        reasons=[e.get('reason') for e in err.get('errors',[])]
        detail=json.dumps(err).lower().replace(' ','')
    except (AttributeError,ValueError,TypeError):
        reasons,detail=[],''
    bad_token=code==400 and ('pagetoken' in detail or 'invalidPageToken' in reasons)
    if phase=='incremental' and code==404:
        return dict(phase='recent',token='',initial_history='',next_sync=time.time()+30,
                    error='history_expired',recovery_required=True,recovery_pending=None,
                    auto_recovering=False,sync_paused=False,sync_retry_delay=0,failure_count=0,
                    history_retry_wait=True,
                    recovery_sweep_complete=False)
    older = phase == 'older'
    count_key = 'older_failures' if older else 'failure_count'
    count = state.get(count_key, 0) + 1
    exhausted = count > MAX_SYNC_RETRIES
    now = time.time()
    minimum = max(shared_delay, retry_after(exc))
    delay_key = 'older_retry_delay' if older else 'sync_retry_delay'
    previous_delay = state.get(delay_key, 0) if count > 1 else 0
    delay = max(minimum, 60 * 2 ** min(count - 1, MAX_SYNC_RETRIES - 1), previous_delay * 2)
    limited = _rate_limited(code, reasons)
    probing = not older and exhausted and not limited and _is_transient_sync_error(exc, code, reasons)
    paused = exhausted and not probing
    if probing:
        probe = gmail_scheduler.setting('GMAIL_SYNC_TRANSIENT_PROBE_INTERVAL_SEC', 900, 60, 3600)
        delay = max(minimum, probe)
    error = 'gmail_rate_limited' if limited else type(exc).__name__
    result = {
        count_key: count,
        delay_key: 0 if paused else delay,
        ('older_error' if older else 'error'): error,
        ('older_paused' if older else 'sync_paused'): paused,
        ('older_next' if older else 'next_sync'): now + (minimum if paused else delay),
    }
    if not older:
        result['auto_recovering'] = probing
    if older and (bad_token or code == 404) and state.get('older_token') and not state.get('older_reset'):
        result.update(older_token='', older_reset=True)
    if not older and (bad_token or (code == 404 and phase == 'recent')) and state.get('token') and not state.get('token_reset'):
        result.update(token='', token_reset=True)
    return result


def next_page():
    return time.time()+gmail_scheduler.setting('GMAIL_SYNC_PAGE_INTERVAL_SEC',4,1,60)+random.uniform(0,0.5)


def next_idle():
    return time.time()+gmail_scheduler.setting('GMAIL_SYNC_IDLE_INTERVAL_SEC',30,5,600)


def sync_deferred(state, force):
    if state.get('sync_paused') and not force:
        return True
    if state.get('error') == 'history_expired' and state.get('history_retry_wait'):
        return time.time() < state.get('next_sync', 0)
    if force and state.get('auto_recovering') and state.get('error') != 'gmail_rate_limited':
        return False
    waiting = time.time() < state.get('next_sync', 0)
    return waiting and (not force or bool(state.get('failure_count')) or state.get('error') == 'gmail_rate_limited')


async def tick(force=False):
    from app import main, gmail_quota
    s=main.get_settings()
    if s.state_backend!='sqlite' or not all([s.gmail_client_id,s.gmail_client_secret,s.gmail_refresh_token]):return
    archive=await asyncio.to_thread(store)
    previous=await asyncio.to_thread(archive.state)
    if sync_deferred(previous, force):return
    if await asyncio.to_thread(gmail_quota.remaining):return
    owner=uuid.uuid4().hex
    ops=await asyncio.to_thread(main.get_operations)
    key='mail-archive-sync'
    if not await asyncio.to_thread(ops.acquire,key,owner,120):return

    def check():
        row=ops.get('lease:'+key) or {}
        if row.get('owner')!=owner or row.get('until',0)<=time.time():
            raise LostLease()
    async def renew():
        while True:
            await asyncio.sleep(RENEW_INTERVAL)
            if not await asyncio.to_thread(ops.renew_lease,key,owner,120):
                return
    async def commit(**values):
        return await asyncio.to_thread(archive.update_state,**values)
    async def recover(phase,exc,**progress):
        delay=await asyncio.to_thread(gmail_quota.remaining) if gmail_quota.scope(exc) else 0
        values = recovery(state,phase,exc,delay)
        # Preserve explicit continuation of a manually initiated history rebuild.
        if values.get('history_retry_wait') and force and not previous.get('auto_recovering'):
            values['history_retry_wait'] = False
        older = phase == 'older'
        category = values.get('older_error' if older else 'error')
        count = values.get('older_failures' if older else 'failure_count', 1)
        paused = values.get('older_paused' if older else 'sync_paused', False)
        saved = await commit(**values, **progress)
        mailbox = hashlib.sha256(archive.mailbox.encode()).hexdigest()[:12]
        log.warning('mailbox=%s phase=%s failure=%s attempt=%d paused=%s next_check=%s',
                    mailbox, phase, category, count, paused, values.get('older_next' if older else 'next_sync'))
        if paused:
            alert('mail_sync_retries_exhausted')
        return saved
    heartbeat=asyncio.create_task(renew())
    budget=gmail_scheduler.deadline.set(time.monotonic()+gmail_scheduler.setting('GMAIL_SYNC_TICK_BUDGET_SEC',75,5,100))
    token=fence.set(check)
    mark=stage.set('profile')
    state={}
    try:
        state=await asyncio.to_thread(archive.state)
        if sync_deferred(state, force):return
        if 'inbound_draft_since_ms' not in state:
            # Enable once per mailbox, before consuming history. A pre-deployment
            # backlog or an imported old message must not start a new draft run.
            state=await commit(inbound_draft_since_ms=int(time.time()*1000))
        if force and (state.get('sync_paused') or
                      (state.get('auto_recovering') and state.get('error') != 'gmail_rate_limited')):
            state = await commit(sync_paused=False, auto_recovering=False, failure_count=0)
        if force and state.get('older_paused') and time.time() >= state.get('older_next', 0):
            state = await commit(older_paused=False, older_failures=0)
        free=(await asyncio.to_thread(shutil.disk_usage,Path(archive.path).parent)).free
        if free < int(os.getenv('MAIL_ARCHIVE_MIN_FREE_BYTES',str(2*1024**3))):
            await commit(error='storage_low',next_sync=time.time()+60)
            alert('storage_low')
            return
        await asyncio.to_thread(archive.backfill_priorities)
        profile=await main.verify_mailbox(background=True)
        phase=state.get('phase','recent')
        stage.set(phase)
        success = dict(error=None, failure_count=0, auto_recovering=False, sync_paused=False, sync_retry_delay=0)
        if phase=='recent' and not state.get('recovery_sweep_complete'):
            checkpoint={}
            if not state.get('initial_history'):
                checkpoint['initial_history']=profile['historyId']
            if state.get('recovery_required') and state.get('recovery_pending') is None:
                checkpoint['recovery_pending']=await asyncio.to_thread(archive.pending_recent_ids)
            if checkpoint:
                state=await commit(**checkpoint)
            result=await main.gmail_call('archive_sync_page',f'after:{CUTOFF_MS//1000-1} -in:trash -in:spam',state.get('token',''))
            more=result['next_page_token']
            recovery_progress={}
            reconcile=False
            if state.get('recovery_required'):
                pending=sorted(set(state['recovery_pending']).difference(result.get('thread_ids',())))
                # Checkpoint the final page so reconciliation can resume without relisting the sweep.
                reconcile=bool(pending and not more)
                recovery_progress.update(recovery_required=bool(more or pending),recovery_pending=pending,
                                         recovery_sweep_complete=reconcile)
            state=await commit(token=more,**success,last_success=time.time(),
                 pages=state.get('pages',0)+1,synced_threads=state.get('synced_threads',0)+result['count'],
                 phase='recent' if more or reconcile else 'incremental',next_sync=next_page() if more or reconcile else 0,
                 token_reset=bool(more and state.get('token_reset')),history_id=state['initial_history'],
                 **recovery_progress)
        elif (phase=='incremental' and not force and not state.get('token') and state.get('history_id')
              and profile.get('historyId')==state['history_id']):
            # The authenticated profile is already a fresh mailbox high-water mark.
            state=await commit(**success,last_success=time.time(),next_sync=next_idle())
        elif phase!='recent':
            result=await main.gmail_call('archive_history_changes',state['history_id'],state.get('token',''))
            more=result['token']
            if not more and int(result['history_id'])<int(state['history_id']):
                raise RuntimeError('history_regression')
            state=await commit(token=more,**success,last_success=time.time(),
                inbound_arrivals=result.get('inbound_arrivals',()),
                history_id=state['history_id'] if more else result['history_id'],
                token_reset=bool(more and state.get('token_reset')),next_sync=next_page() if more else next_idle())
        if state.get('recovery_sweep_complete'):
            pending=state['recovery_pending']
            completed=0
            outcome=dict(**success,next_sync=0)
            for tid in pending[:RECOVERY_BATCH]:
                try:
                    await main.gmail_call('archive_retry_one',tid)
                except gmail_scheduler.WindowEnded:
                    outcome['next_sync']=next_page()
                    break
                except LostLease:
                    raise
                except Exception as exc:
                    if recovery(state,'recent',exc).get('error') == 'gmail_rate_limited':
                        await recover('recent', exc, recovery_pending=pending[completed:])
                        return
                    await asyncio.to_thread(archive.repair,tid,'recent',type(exc).__name__)
                completed+=1
            remaining=pending[completed:]
            state=await commit(recovery_pending=remaining,recovery_required=bool(remaining),
                               recovery_sweep_complete=bool(remaining),phase='recent' if remaining else 'incremental',
                               **outcome)
            if remaining:return
        if (state.get('phase')=='incremental' and os.getenv('MAIL_ARCHIVE_OLDER','').lower()=='true'
            and not state.get('older_paused') and not state.get('older_complete') and time.time()>=state.get('older_next',0)):
            stage.set('older')
            try:
                result=await main.gmail_call('archive_sync_page',f'before:{CUTOFF_MS//1000} -in:trash -in:spam',state.get('older_token',''))
                await commit(older_token=result['next_page_token'],older_pages=state.get('older_pages',0)+1,
                            older_complete=not bool(result['next_page_token']),older_error=None,older_failures=0,
                            older_next=time.time()+max(15,int(os.getenv('MAIL_SYNC_OLDER_INTERVAL','30'))))
            except (LostLease, gmail_scheduler.WindowEnded):raise
            except Exception as exc:
                alert('older_sync_failed')
                await recover('older',exc)
        stage.set('repair')
        for item in await asyncio.to_thread(archive.failures,True,3):
            try:
                await main.gmail_call('archive_retry_one',item['thread_id'])
            except (LostLease, gmail_scheduler.WindowEnded):raise
            except Exception:
                # Transport failures never count as attempts to decode the message.
                alert('repair_unavailable')
                break
    except gmail_scheduler.WindowEnded:
        await commit(next_sync=next_page())
    except LostLease:
        alert('sync_lease_lost')
    except Exception as exc:
        alert('sync_failed')
        try:
            await recover(stage.get(),exc)
        except LostLease:
            alert('sync_lease_lost')
    finally:
        stage.reset(mark)
        fence.reset(token)
        gmail_scheduler.deadline.reset(budget)
        heartbeat.cancel()
        with suppress(asyncio.CancelledError,Exception):await heartbeat
        await asyncio.to_thread(ops.release,key,owner)


async def loop():
    while True:
        beat('sync')
        if os.getenv('MAIL_SYNC_ENABLED','').lower()=='true':
            from app.mailboxes import each
            try:await each(tick)
            except Exception:alert('sync_unavailable')
        await asyncio.sleep(2)
