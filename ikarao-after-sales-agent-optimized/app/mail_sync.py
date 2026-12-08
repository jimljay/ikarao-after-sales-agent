"""Bounded Gmail synchronization. No LLM calls, labels, drafts or sends."""
from __future__ import annotations
import asyncio
import os
import shutil
import time
import uuid
import json
from email.utils import getaddresses
from pathlib import Path
from app.mail_archive import MailArchive, CUTOFF_MS
from app.mail_display import with_display_fields
from app.mailbox_workflow import classify_thread
from app.email_parser import extract_email_address, is_website_support_form, parse_website_form_submission,extract_order_id_hints


def store():
    from app import main
    s=main.get_settings()
    path=os.getenv('MAIL_ARCHIVE_DB_PATH') or str(Path(s.operations_db_path).parent/'mail-archive.db')
    return MailArchive(path,s.support_email)


def save_raw(client,raw):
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
    archive=store()
    if not archive.save(view,summary,people,raw):
        return with_display_fields(archive.get(raw['id']) or view)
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
    response=({'threads':[{'id':tid} for tid in changed]} if changed is not None else
              client.service.users().threads().list(userId='me',q=query,maxResults=20,pageToken=token or None).execute())
    rows,removed,errors=[],[],[]
    def received(request_id,result,exception):
        if exception:
            if getattr(getattr(exception,'resp',None),'status',None)==404:removed.append(request_id)
            else:errors.append(exception)
        else:rows.append(result)
    from app.gmail_batch import read_many
    read_many(client,response.get('threads',[]),
              lambda item:client.service.users().threads().get(userId='me',id=item['id'],format='full'),received)
    if errors:raise errors[0]
    for raw in rows:save_raw(client,raw)
    for tid in removed:store().remove(tid)
    return {'count':len(rows),'next_page_token':response.get('nextPageToken','')}


def changes(client,history_id,token=''):
    response=client.service.users().history().list(userId='me',startHistoryId=history_id,
                                                  pageToken=token or None,maxResults=20).execute()
    ids=set()
    for entry in response.get('history',[]):
        for key in ('messagesAdded','messagesDeleted','labelsAdded','labelsRemoved'):
            ids.update(x['message']['threadId'] for x in entry.get(key,[]) if x.get('message',{}).get('threadId'))
        ids.update(x['threadId'] for x in entry.get('messages',[]) if x.get('threadId'))
    # Whole event page is committed before advancing its cursor. Gmail caps each page.
    for start in range(0,len(ids),20):sync_page(client,'',changed=sorted(ids)[start:start+20])
    return {'history_id':response.get('historyId',history_id),'token':response.get('nextPageToken','')}


_sync_lock=asyncio.Lock()
async def tick(force=False):
    from app import main
    s=main.get_settings()
    if s.state_backend!='sqlite' or not all([s.gmail_client_id,s.gmail_client_secret,s.gmail_refresh_token]):return
    archive=store();state=await asyncio.to_thread(archive.state)
    previous_failures=state.get('failure_count',0)
    if not force and time.time()<state.get('next_sync',0):return
    if _sync_lock.locked():return
    async with _sync_lock:
        owner=uuid.uuid4().hex;ops=main.get_operations()
        if not await asyncio.to_thread(ops.acquire,'mail-archive-sync',owner,120):return
        try:
            free=shutil.disk_usage(Path(archive.path).parent).free
            if free < int(os.getenv('MAIL_ARCHIVE_MIN_FREE_BYTES',str(2*1024**3))):
                await asyncio.to_thread(archive.update_state,error='storage_low',next_sync=time.time()+60)
                return
            profile=await main.verify_mailbox()
            if state.get('phase','recent')=='recent':
                if not state.get('initial_history'):
                    state=await asyncio.to_thread(archive.update_state,initial_history=profile['historyId'])
                result=await main.gmail_call('archive_sync_page',f'after:{CUTOFF_MS//1000-1} -in:trash -in:spam',state.get('token',''))
                await asyncio.to_thread(archive.update_state,token=result['next_page_token'],error=None,failure_count=0,
                    pages=state.get('pages',0)+1,synced_threads=state.get('synced_threads',0)+result['count'],
                    phase='recent' if result['next_page_token'] else 'incremental',next_sync=0,
                    history_id=state.get('initial_history',''))
            else:
                result=await main.gmail_call('archive_history_changes',state['history_id'],state.get('token',''))
                await asyncio.to_thread(archive.update_state,token=result['token'],error=None,failure_count=0,
                    history_id=state['history_id'] if result['token'] else result['history_id'],
                    next_sync=0 if result['token'] else time.time()+30)
            state=await asyncio.to_thread(archive.state)
            if state.get('phase')=='incremental' and os.getenv('MAIL_ARCHIVE_OLDER','').lower()=='true' and not state.get('older_complete'):
                result=await main.gmail_call('archive_sync_page',f'before:{CUTOFF_MS//1000} -in:trash -in:spam',state.get('older_token',''))
                await asyncio.to_thread(archive.update_state,older_token=result['next_page_token'],older_pages=state.get('older_pages',0)+1,
                                        older_complete=not bool(result['next_page_token']),next_sync=time.time()+max(15,int(os.getenv('MAIL_SYNC_OLDER_INTERVAL','30'))))
        except Exception as exc:
            code=getattr(getattr(exc,'resp',None),'status',None)
            if code==404:
                await asyncio.to_thread(archive.update_state,phase='recent',token='',initial_history='',next_sync=0,error=None)
            else:
                try:reasons=[e.get('reason') for e in json.loads(getattr(exc,'content',b'{}')).get('error',{}).get('errors',[])]
                except Exception:reasons=[]
                limited=code==429 or (code==403 and any(r in ('rateLimitExceeded','userRateLimitExceeded','quotaExceeded') for r in reasons))
                failures=previous_failures+1
                delay=min(900,30*(2**min(failures,5)))
                try:delay=max(delay,min(3600,int(exc.resp.get('retry-after',0))))
                except (AttributeError,TypeError,ValueError):pass
                await asyncio.to_thread(archive.update_state,error='gmail_rate_limited' if limited else type(exc).__name__,
                                        failure_count=failures,next_sync=time.time()+delay)
        finally:await asyncio.to_thread(ops.release,'mail-archive-sync',owner)


async def loop():
    while True:
        if os.getenv('MAIL_SYNC_ENABLED','').lower()=='true':
            from app.mailboxes import each
            try:await each(tick)
            except Exception:pass  # Status records safe exception class, never customer contents.
        await asyncio.sleep(2)
