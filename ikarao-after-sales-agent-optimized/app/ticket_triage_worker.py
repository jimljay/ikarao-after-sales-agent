"""One leased mirror item per authorized inbox per cycle; no Gmail reads or writes."""
import asyncio
import json
import logging
import os
import time
import uuid
import zlib

from app import ticket_triage as triage
from app.mail_priority import scoped_input
from app.turn_priority import VERSION

logger = logging.getLogger(__name__)

def claim(store,now,*,after_gate=False):
    # Summary JSON survives service restarts. Only the current mailbox and pending
    # inbound may enter analysis. The lease token also fences a late provider.
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("""SELECT id,summary,snapshot FROM mail_threads
            WHERE mailbox=? AND recent=1 AND state='pending' AND json_valid(summary)
              AND json_extract(summary,'$.priority_version')=?
              AND json_type(summary,'$.latest_customer_message_id')='text'
              AND length(json_extract(summary,'$.latest_customer_message_id'))>0
              AND json_type(summary,'$.triage_input_hash')='text'
              AND length(json_extract(summary,'$.triage_input_hash'))>0
              AND (?=0 OR json_extract(summary,'$.ad_input')='' OR
                (coalesce(json_extract(summary,'$.ad_decision.status'),'') IN ('retry','ready','exhausted')
                 AND coalesce(json_extract(summary,'$.ad_decision.kind'),'') != 'pure_promotion'))
              AND coalesce(json_extract(summary,'$.priority_code'),'') NOT IN ('promotion','test_notice','danger','away_receipt')
              AND json_extract(summary,'$.priority_override.priority') IS NULL
              AND coalesce(json_extract(summary,'$.ticket_triage.status'),'') NOT IN ('ready','exhausted')
              AND coalesce(json_extract(summary,'$.ticket_triage.next'),0)<=?
            ORDER BY latest_ms DESC, id LIMIT 1""",(store.mailbox,VERSION,after_gate,now)).fetchone()
        if not row:return None
        tid,raw,snapshot=row
        s=json.loads(raw)
        mid=s.get('latest_customer_message_id')
        input_hash=s.get('triage_input_hash')
        if not isinstance(mid,str) or not mid or not isinstance(input_hash,str) or not input_hash:
            # Never lease a row if the decoded identity differs from the SQL projection.
            s['ticket_triage']={'schema':triage.SCHEMA,'status':'exhausted','attempts':3}
            db.execute('UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=?',
                       (json.dumps(s,ensure_ascii=False),store.mailbox,tid))
            return None
        attempts=(s.get('ticket_triage') or {}).get('attempts',0)+1
        mark={'schema':triage.SCHEMA,'mid':mid,'input_hash':input_hash,
              'lease':uuid.uuid4().hex,'attempts':attempts,'status':'running','next':now+120}
        s['ticket_triage']=mark
        db.execute('UPDATE mail_threads SET summary=? WHERE mailbox=? AND id=?',
                   (json.dumps(s,ensure_ascii=False),store.mailbox,tid))
    return tid,snapshot,mark


def finish(store,tid,mark,result):
    with store.connection() as db:
        changed=db.execute("""UPDATE mail_threads SET summary=json_set(summary,'$.ticket_triage',json(?))
            WHERE mailbox=? AND id=? AND state='pending'
            AND json_extract(summary,'$.latest_customer_message_id')=?
            AND json_extract(summary,'$.triage_input_hash')=?
            AND json_extract(summary,'$.ticket_triage.lease')=?""",
            (json.dumps(result,ensure_ascii=False),store.mailbox,tid,mark['mid'],mark['input_hash'],mark['lease']))
        return bool(changed.rowcount)


async def process(store,settings,provider=None,guard=None,*,after_gate=False):
    if provider is None and not settings.llm_api_key:return False
    if guard:await asyncio.to_thread(guard)
    item=await asyncio.to_thread(claim,store,time.time(),after_gate=after_gate)
    if not item:return False
    tid,packed,mark=item
    result={k:v for k,v in mark.items() if k not in ('lease','next')}
    try:
        view=json.loads(zlib.decompress(packed))
        context=scoped_input(view,mark['mid'],store.mailbox)
        rows=triage.source_rows(context) if context else []
        if not rows or triage.fingerprint(rows)!=mark['input_hash']:
            raise ValueError('source changed')
        from app.llm_providers import build_llm_provider
        async def no_tools(*args,**kwargs):
            raise ValueError('text-only ticket triage')
        if guard:await asyncio.to_thread(guard)
        prompt_rows=[{key:value for key,value in row.items() if key!='order_refs'} for row in rows]
        response=await asyncio.wait_for((provider or build_llm_provider(settings)).generate_with_tools(
            system_instruction=triage.PROMPT,user_prompt=json.dumps(prompt_rows,ensure_ascii=False),
            tools=[],attachments=[],tool_executor=no_tools),35)
        evidence=triage.verified(response.raw_text,rows)
        for item in evidence.values():
            if 'turn' in item:
                item['message_id']=triage.source_turns(context)[item['turn']].get('id')
            if item.get('possession'):
                item['possession']['message_id']=triage.source_turns(context)[item['possession']['turn']].get('id')
        result.update(status='ready',kind=triage.classification(evidence),evidence=evidence,
                      model=settings.llm_model)
    except Exception:
        n=mark['attempts']
        result.update(status='exhausted' if n>=3 else 'retry',next=time.time()+min(3600,120*2**min(n,4)))
    if guard:await asyncio.to_thread(guard)
    from app import main
    async with main.draft_create_lock(tid):
        return await main.run_to_completion(finish, store, tid, mark, result)


async def one():
    from app import mail_sync,mailboxes,main,stability
    from app.mail_ad_gate import enabled, next_pending
    settings = main.get_settings()
    if not settings.llm_api_key:
        return False
    store = await asyncio.to_thread(mail_sync.store)
    background = stability.background.set(True)
    try:
        try:
            await next_pending(store, settings, guard=mailboxes.recheck)
        except Exception as exc:
            logger.warning("Ad gate unavailable (%s), continuing ticket triage", type(exc).__name__)
        return await process(store, settings, guard=mailboxes.recheck, after_gate=enabled())
    finally:
        stability.background.reset(background)


async def loop():
    from app import mailboxes, stability
    while True:
        try:
            if os.getenv('TICKET_TRIAGE_ENABLED','true').lower()=='true':
                await mailboxes.each(one)
        except Exception:
            stability.alert('ticket_triage_unavailable')
        await asyncio.sleep(12)
