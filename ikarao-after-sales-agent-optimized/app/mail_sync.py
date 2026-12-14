"""Bounded Gmail synchronization. No LLM calls, labels, drafts or sends."""
from __future__ import annotations
import asyncio
from contextvars import ContextVar
from contextlib import suppress
from app.stability import alert, beat

import os
import shutil
import time
import uuid
import json
import hashlib
from email.utils import getaddresses
from pathlib import Path
from app.mail_archive import MailArchive, CUTOFF_MS
from app.mail_display import with_display_fields
from app.mailbox_workflow import classify_thread
from app.email_parser import extract_email_address, is_website_support_form, parse_website_form_submission,extract_order_id_hints


fence=ContextVar('sync_fence',default=None)
stage=ContextVar('sync_stage',default='recent')
RECOVERY_BATCH = 20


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
    from app.email_parser import should_skip_message
    raw_by_id={m['id']:m for m in raw.get('messages',[])}
    for turn in view.get('turns',[]):
        msg=raw_by_id.get(turn.get('id'),{})
        headers={h['name'].lower():h['value'] for h in msg.get('payload',{}).get('headers',[])}
        turn['profile_eligible']=not should_skip_message(headers,client.support_email)[0] and not bool(set(msg.get('labelIds',[]))&{'DRAFT','SPAM','TRASH','SENT'})
    view.update(thread_id=raw['id'],subject=(view['turns'][-1].get('subject') or '') if view['turns'] else '')
    summary=classify_thread(raw,client.support_email)
    if not summary:
        latest=next((m for m in reversed(raw.get('messages',[])) if 'DRAFT' not in m.get('labelIds',[])),{})
        headers={h['name'].lower():h['value'] for h in latest.get('payload',{}).get('headers',[])}
        summary={'reply_state':'notice','subject':headers.get('subject','（无主题）'),
                 'sender':headers.get('from',''),'customer':headers.get('from',''),'has_agent_draft':False}
    summary['order_hints']=sorted({o for t in view['turns'] for o in extract_order_id_hints(t.get('body','')+' '+t.get('subject',''))})
    if all('TRASH' in m.get('labelIds',[]) or 'SPAM' in m.get('labelIds',[]) for m in raw.get('messages',[])):
        summary['reply_state']='notice'
    people=[]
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


def sync_page(client,query,token='',changed=None):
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
    expected={item['id'] for item in items}
    saved,removed,errors=set(),set(),[]
    def received(request_id,result,exception):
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
    read_many(client,items,
              lambda item:client.service.users().threads().get(userId='me',id=item['id'],format='full'),received)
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


def changes(client,history_id,token=''):
    response=client.service.users().history().list(userId='me',startHistoryId=history_id,
                                                  pageToken=token or None,maxResults=20).execute()
    versions={}
    for entry in response.get('history',[]):
        revision=int(entry.get('id') or 0)
        messages=list(entry.get('messages',[]))
        for key in ('messagesAdded','messagesDeleted','labelsAdded','labelsRemoved'):
            messages.extend(x.get('message',{}) for x in entry.get(key,[]))
        for message in messages:
            tid=message.get('threadId')
            if tid:
                # Older records may lack an event ID. Such a change must be fetched.
                previous=versions.get(tid,revision)
                versions[tid]=max(previous,revision) if previous and revision else 0
    # Whole event page is committed before advancing its cursor.
    ordered=sorted(versions)
    for start in range(0,len(ordered),20):
        sync_page(client,'',changed={tid:versions[tid] for tid in ordered[start:start+20]})
    return {'history_id':response.get('historyId',history_id),'token':response.get('nextPageToken','')}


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


def recovery(state,phase,exc,shared_delay=0):
    from app.gmail_quota import retry_after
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
                    recovery_sweep_complete=False)
    if phase=='older':
        count=state.get('older_failures',0)+1
        result=dict(older_error=type(exc).__name__,older_failures=count,
                    older_next=time.time()+max(shared_delay,retry_after(exc),min(3600,30*2**min(count,7))))
        if (bad_token or code==404) and state.get('older_token') and not state.get('older_reset'):
            result.update(older_token='',older_reset=True)
        return result
    count=state.get('failure_count',0)+1
    delay=min(900,30*2**min(count,5))
    delay=max(delay,retry_after(exc),shared_delay)
    limited=code==429 or (code==403 and any(r in ('rateLimitExceeded','userRateLimitExceeded','quotaExceeded') for r in reasons))
    result=dict(error='gmail_rate_limited' if limited else type(exc).__name__,
                failure_count=count,next_sync=time.time()+delay)
    if (bad_token or (code==404 and phase=='recent')) and state.get('token') and not state.get('token_reset'):
        result.update(token='',token_reset=True)
    return result


async def tick(force=False):
    from app import main, gmail_quota
    s=main.get_settings()
    if s.state_backend!='sqlite' or not all([s.gmail_client_id,s.gmail_client_secret,s.gmail_refresh_token]):return
    archive=await asyncio.to_thread(store)
    previous=await asyncio.to_thread(archive.state)
    if (not force or previous.get('error')=='gmail_rate_limited') and time.time()<previous.get('next_sync',0):return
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
            await asyncio.sleep(30)
            if not await asyncio.to_thread(ops.renew_lease,key,owner,120):
                return
    async def commit(**values):
        return await asyncio.to_thread(archive.update_state,**values)
    async def recover(phase,exc):
        delay=await asyncio.to_thread(gmail_quota.remaining) if gmail_quota.scope(exc) else 0
        return await commit(**recovery(state,phase,exc,delay))
    heartbeat=asyncio.create_task(renew())
    token=fence.set(check)
    mark=stage.set('profile')
    state={}
    try:
        state=await asyncio.to_thread(archive.state)
        if (not force or state.get('error')=='gmail_rate_limited') and time.time()<state.get('next_sync',0):return
        free=(await asyncio.to_thread(shutil.disk_usage,Path(archive.path).parent)).free
        if free < int(os.getenv('MAIL_ARCHIVE_MIN_FREE_BYTES',str(2*1024**3))):
            await commit(error='storage_low',next_sync=time.time()+60)
            alert('storage_low')
            return
        await asyncio.to_thread(archive.backfill_priorities)
        profile=await main.verify_mailbox(background=True)
        phase=state.get('phase','recent')
        stage.set(phase)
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
            state=await commit(token=more,error=None,failure_count=0,last_success=time.time(),
                 pages=state.get('pages',0)+1,synced_threads=state.get('synced_threads',0)+result['count'],
                 phase='recent' if more or reconcile else 'incremental',next_sync=0,
                 token_reset=bool(more and state.get('token_reset')),history_id=state['initial_history'],
                 **recovery_progress)
        elif (phase=='incremental' and not force and not state.get('token') and state.get('history_id')
              and profile.get('historyId')==state['history_id']):
            # The authenticated profile is already a fresh mailbox high-water mark.
            state=await commit(error=None,failure_count=0,last_success=time.time(),next_sync=time.time()+30)
        elif phase!='recent':
            result=await main.gmail_call('archive_history_changes',state['history_id'],state.get('token',''))
            more=result['token']
            if not more and int(result['history_id'])<int(state['history_id']):
                raise RuntimeError('history_regression')
            state=await commit(token=more,error=None,failure_count=0,last_success=time.time(),
                history_id=state['history_id'] if more else result['history_id'],
                token_reset=bool(more and state.get('token_reset')),next_sync=0 if more else time.time()+30)
        if state.get('recovery_sweep_complete'):
            pending=state['recovery_pending']
            completed=0
            outcome=dict(error=None,failure_count=0,next_sync=0)
            for tid in pending[:RECOVERY_BATCH]:
                try:
                    await main.gmail_call('archive_retry_one',tid)
                except LostLease:
                    raise
                except Exception as exc:
                    delay=await asyncio.to_thread(gmail_quota.remaining) if gmail_quota.scope(exc) else 0
                    failure=recovery(state,'recent',exc,delay)
                    if failure['error']=='gmail_rate_limited':
                        outcome=failure
                        alert('sync_failed')
                        break
                    await asyncio.to_thread(archive.repair,tid,'recent',type(exc).__name__)
                completed+=1
            remaining=pending[completed:]
            state=await commit(recovery_pending=remaining,recovery_required=bool(remaining),
                               recovery_sweep_complete=bool(remaining),phase='recent' if remaining else 'incremental',
                               **outcome)
            if remaining:return
        if (state.get('phase')=='incremental' and os.getenv('MAIL_ARCHIVE_OLDER','').lower()=='true'
            and not state.get('older_complete') and time.time()>=state.get('older_next',0)):
            stage.set('older')
            try:
                result=await main.gmail_call('archive_sync_page',f'before:{CUTOFF_MS//1000} -in:trash -in:spam',state.get('older_token',''))
                await commit(older_token=result['next_page_token'],older_pages=state.get('older_pages',0)+1,
                            older_complete=not bool(result['next_page_token']),older_error=None,older_failures=0,
                            older_next=time.time()+max(15,int(os.getenv('MAIL_SYNC_OLDER_INTERVAL','30'))))
            except LostLease:raise
            except Exception as exc:
                alert('older_sync_failed')
                await recover('older',exc)
        stage.set('repair')
        for item in await asyncio.to_thread(archive.failures,True,3):
            try:
                await main.gmail_call('archive_retry_one',item['thread_id'])
            except LostLease:raise
            except Exception:
                # Transport failures never count as attempts to decode the message.
                alert('repair_unavailable')
                break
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
