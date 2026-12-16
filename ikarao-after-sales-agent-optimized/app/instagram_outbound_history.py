"""Render settled IG outbound receipts from positive platform evidence; retain raw echoes."""
import asyncio
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import logging
import time
from urllib.parse import quote

PREFIX = 200
MINUTE = 60000
log = logging.getLogger(__name__)


def candidates(rows, now):
    """Time, equal text and counts identify what to verify, never what to hide."""
    buckets = defaultdict(list)
    for row in rows[:PREFIX]:
        if row.get('direction')=='outbound':
            buckets[row['timestamp_ms']//MINUTE].append(row)
    if len(rows)>PREFIX:
        # Do not reason about a partly read minute at the pagination boundary.
        buckets.pop(rows[PREFIX]['timestamp_ms']//MINUTE,None)
    result = {}
    for minute, items in buckets.items():
        if now < max(r['timestamp_ms'] for r in items) + 2000:
            continue
        if any(row.get('withdrawn') or row.get('attachment_types') or not row.get('text') for row in items):
            continue
        echo = [r for r in items if r.get('delivery') in ('primary','standby')]
        receipt = [r for r in items if not r.get('delivery')]
        if (not echo or len(echo)!=len(receipt) or len(items)!=len(echo)+len(receipt)
                or Counter(r['text'] for r in echo)!=Counter(r['text'] for r in receipt)):
            continue
        raw = sorted((r['id'],r['timestamp_ms'],r['text'],r.get('delivery','')) for r in items)
        fingerprint = hashlib.sha256(json.dumps(raw,separators=(',',':')).encode()).hexdigest()
        result[str(minute)] = dict(fingerprint=fingerprint,echo=sorted(r['id'] for r in echo),
                                   receipt=sorted(r['id'] for r in receipt))
    return result


def authoritatives(thread):
    from app import instagram_connection as ig
    app,_,asset,version,_ = ig.configuration()
    grant = ig.active_grant()
    peer = thread['peer_id']
    if not grant or grant['app']!=app or grant['asset']!=asset or asset!=thread['asset_id'] or asset==peer:
        raise ValueError('unverified_account')
    token = ig.token_for(grant)
    def get(path,params):
        return ig.graph(version,'GET',path,params,token)
    def pages(first,fetch):
        page = first
        seen = set()
        while True:
            if not isinstance(page.get('data'),list):
                raise ValueError('incomplete_page')
            yield from page['data']
            paging = page.get('paging') or {}
            if not paging.get('next'):
                return
            cursor = (paging.get('cursors') or {}).get('after')
            if not cursor or cursor in seen or len(seen)>=20:
                raise ValueError('incomplete_paging')
            seen.add(cursor)
            page = fetch(cursor)

    pair = {asset,peer}
    def same_pair(conv):
        participants = conv.get('participants') or {}
        return (not (participants.get('paging') or {}).get('next') and
                {p.get('id') for p in participants.get('data',[])}==pair)
    params = {'platform':'instagram','user_id':peer,'fields':'id,participants{id}','limit':100}
    def conversations(after=None):
        return get(asset+'/conversations',{**params,**({'after':after} if after else {})})
    ids = {c['id'] for c in pages(conversations(),conversations) if same_pair(c)}
    if len(ids)!=1:
        raise ValueError('ambiguous_conversation')
    cid = ids.pop()
    path = quote(cid,safe='')
    fields = 'id,created_time,from{id},to{id}'
    conv = get(path,{'fields':'id,participants{id},messages.limit(100){'+fields+'}'})
    if conv.get('id')!=cid or not same_pair(conv):
        raise ValueError('changed_conversation')
    result = defaultdict(set)
    for m in pages(conv.get('messages',{}),lambda cur:get(path+'/messages',{'fields':fields,'limit':100,'after':cur})):
        stamp = datetime.fromisoformat(m['created_time'].replace('Z','+00:00'))
        sender = m['from']['id']
        recipients = m['to']['data']
        if (not stamp.tzinfo or not isinstance(m.get('id'),str) or not m['id'] or len(recipients)!=1
                or {sender,recipients[0].get('id')}!=pair):
            raise ValueError('incomplete_message_identity')
        if sender==asset:
            result[str(int(stamp.timestamp()*1000)//MINUTE)].add(m['id'])
    return result


def verified_groups(plans, sent, official):
    output = {}
    canonical_ids = set().union(*official.values())
    for minute, plan in plans.items():
        receipts = set(plan['receipt'])
        if receipts.issubset(sent) and receipts==official.get(minute) and canonical_ids.isdisjoint(plan['echo']):
            output[minute] = plan['fingerprint']
    return output


def verify_accounted_history(store,thread,plans,sent):
    """Every authoritative outgoing message must retain an exact local timeline row."""
    from app.social_inbox import digest
    official = authoritatives(thread)
    for mid in set().union(*official.values()):
        row = store.get('social-message:'+digest(thread['id'],mid))
        if (not row or row.get('id')!=mid or row.get('direction')!='outbound'
                or row.get('kind')!='social-messages:'+thread['id']):
            return {}
    return verified_groups(plans,sent,official)


def confirmed_receipts(store,thread_id):
    if store.backend=='firestore':
        query=store._collection.where('kind','==','social-preview').where('thread_id','==',thread_id)
        records=(doc.to_dict() for doc in query.stream())
        return {r['mid'] for r in records if r.get('state')=='sent' and r.get('mid')}
    with store._lock:
        return {r[0] for r in store._conn.execute("""SELECT json_extract(data,'$.mid') FROM operations
            WHERE kind='social-preview' AND json_extract(data,'$.state')='sent'
            AND json_extract(data,'$.thread_id')=?""",(thread_id,))}


def reconcile(store,thread,plans, *, force=False):
    """Explicit maintenance or response background task. Never send, delete or rewrite messages."""
    if not plans or thread.get('channel')!='instagram':
        return {}
    key = 'ig-outbound-display:'+thread['id']
    now = time.time()
    def claim(old):
        old = old or {'kind':'ig-outbound-display'}
        if not force and old.get('retry_at',0)>now:
            return None,False
        return {**old,'retry_at':now+120,'attempt':now},True
    if not store._atomic(key,claim):
        return {}
    try:
        sent = confirmed_receipts(store,thread['id'])
        eligible = {m:p for m,p in plans.items() if set(p['receipt'])<=sent}
        verified = verify_accounted_history(store,thread,eligible,sent) if eligible else {}
        def complete(old):
            if old.get('attempt')!=now:
                return None,None
            previous = dict(old.get('verified',{}))
            for minute in plans:
                previous.pop(minute,None)
            previous.update({minute:{'fingerprint':value,'checked_at':now} for minute,value in verified.items()})
            return {**old,'verified':previous,'checked_at':now},None
        store._atomic(key,complete)
        return verified
    except Exception:
        log.warning('Instagram outbound history could not be verified')
        return {}


def older_verified_window(store,kind,minute):
    lo = int(minute)*MINUTE
    if store.backend=='firestore':
        q = store._collection.where('kind','==',kind).where('created_at','>=',lo).where('created_at','<',lo+MINUTE)
        return [d.to_dict() for d in q.order_by('created_at',direction='DESCENDING').limit(PREFIX+1).stream()]
    with store._lock:
        return [json.loads(data) for data, in store._conn.execute("""SELECT data FROM operations WHERE kind=?
                   AND json_extract(data,'$.created_at')>=? AND json_extract(data,'$.created_at')<?
                   ORDER BY json_extract(data,'$.created_at') DESC,key DESC LIMIT ?""",(kind,lo,lo+MINUTE,PREFIX+1))]


def display_page(store,thread,limit,offset,background):
    from app.social_inbox import digest,query_rows
    kinds = ['social-messages:'+thread['id']]
    prefix = query_rows(store,kinds,'history',PREFIX+1,0)
    now = time.time()
    plans = candidates(prefix,now*1000)
    proofs = store.get('ig-outbound-display:'+thread['id']) or {}
    stored = proofs.get('verified',{})
    verified = {m:v['fingerprint'] for m,v in stored.items() if v.get('checked_at',0)>now-86400}
    all_rows = list(prefix)
    if len(prefix)>PREFIX and (offset+limit)*2>len(prefix):
        # Previously verified older windows still affect pagination. Recheck their current
        # message IDs, text and withdrawals before excluding any row.
        boundary = prefix[-1]['timestamp_ms']//MINUTE
        for minute in stored:
            if int(minute)<=boundary:
                group = older_verified_window(store,kinds[0],minute)
                plans.update(candidates(group,now*1000))
                all_rows.extend(group)
    if (background is not None and any(verified.get(m)!=p['fingerprint'] for m,p in plans.items())
            and proofs.get('retry_at',0)<=now):
        background.add_task(reconcile,store,thread,plans)
    hidden = {mid for minute,p in plans.items() if verified.get(minute)==p['fingerprint'] for mid in p['echo']}
    visible = [r for r in prefix if r['id'] not in hidden]
    if offset+limit<=len(visible) or len(prefix)<=PREFIX:
        return visible[offset:offset+limit]
    # Offsets count visible messages. Fetch at the requested raw offset, then account
    # for already hidden rows ahead of that position (document/key breaks date ties).
    window = query_rows(store,kinds,'history',limit+len(hidden),offset)
    if not window:
        return []
    def order(row):
        return row['created_at'],digest(thread['id'],row['id'])
    first = order(window[0])
    skipped = len({r['id'] for r in all_rows if r['id'] in hidden and order(r)>first})
    return [r for r in window if r['id'] not in hidden][skipped:skipped+limit]



async def after_receipt(thread_id):
    # Only a successful human IG reply schedules this read. The sender already received
    # the receipt; no webhook is delayed and no failed/unknown send is retried.
    from app.social_inbox import db,get_thread,query_rows
    await asyncio.sleep(2.5)
    def verify():
        store = db()
        thread = get_thread(thread_id)
        rows = query_rows(store,['social-messages:'+thread_id],'history',PREFIX+1,0)
        plans = candidates(rows,time.time()*1000)
        if plans:
            reconcile(store,thread,plans)
    try:
        await asyncio.to_thread(verify)
    except Exception:
        log.warning('Instagram receipt history check deferred')
