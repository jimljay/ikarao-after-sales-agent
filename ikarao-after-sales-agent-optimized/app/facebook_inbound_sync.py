"""Recover Page conversation messages readable through Graph when webhook delivery is delayed."""
import asyncio
from datetime import datetime
import logging
import os
import re
import time
from urllib.parse import quote
import uuid

import httpx

from app import social_inbox as inbox
from app.facebook_contacts import save_name, valid_name
from app.meta_messaging import secret

log = logging.getLogger(__name__)
INTERVAL = 120
HEAD_INTERVAL = 15
OVERLAP = 900
FOLDERS = ('inbox', 'pending', 'requests', 'other', 'page_done')
FIELDS = 'id,created_time,from{id,name},to{id,name},message,attachments{mime_type,image_data,video_data}'


def configured():
    return bool(re.fullmatch(r'[0-9]+', os.getenv('META_PAGE_ID', '')) and
                re.fullmatch(r'v[0-9]+\.[0-9]+', os.getenv('META_GRAPH_VERSION', '')) and os.getenv('META_APP_ID') and
                os.getenv('META_PAGE_TOKEN_FILE'))


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing_timezone')
    return int(stamp.timestamp() * 1000)


def pages(get, path, params):
    # Build every request against the same trusted Graph node. Never follow a supplied URL.
    seen = set()
    while True:
        data = get(path, params)
        if not isinstance(data.get('data'), list):
            raise ValueError('incomplete_page')
        yield data['data']
        paging = data.get('paging') or {}
        if not paging.get('next'):
            return
        cursor = (paging.get('cursors') or {}).get('after') or httpx.URL(paging['next']).params.get('after')
        if not cursor or cursor in seen:
            raise ValueError('incomplete_pagination')
        seen.add(cursor)
        params = {**params, 'after': cursor}


def store_batch(store, page, since, until, batch, stamps, stats):
    for m, stamp in zip(batch, stamps):
        if not since <= stamp <= until:
            continue
        sender = m.get('from') or {}
        to = m.get('to') or {}
        recipients = to.get('data') or []
        if len(recipients)!=1 or (to.get('paging') or {}).get('next'):
            stats['outside_pair'] += 1
            continue
        recipient = recipients[0]
        inbound = recipient.get('id') == page
        peer = sender if inbound else recipient
        if (not peer.get('id') or peer['id']==page or
                (not inbound and sender.get('id')!=page)):
            stats['outside_pair'] += 1
            continue
        mid = m['id']
        if not isinstance(mid,str) or not mid:
            raise ValueError('missing_message_id')
        tid = inbox.digest('facebook', page, peer['id'])
        types = []
        for item in (m.get('attachments') or {}).get('data', []):
            mime = item.get('mime_type') or ''
            types.append(mime.split('/')[0] if mime else
                         'image' if item.get('image_data') else 'video' if item.get('video_data') else 'attachment')
        direction = 'inbound' if inbound else 'outbound'
        inserted = inbox.save_message(store, dict(channel='page', asset_id=page, peer_id=peer['id'],
            message_id=mid, timestamp_ms=stamp, direction=direction, delivery='graph_sync',
            text=m.get('message') or '', attachment_types=types))
        stats[direction+'_new' if inserted else 'matched'] += 1
        thread = store.get('social-thread:'+tid)
        brand = recipient if inbound else sender
        name = valid_name(peer.get('name'), (brand.get('name'),))
        if name and thread and not thread.get('peer_name_verified'):
            save_name(store,page,peer['id'],name,'bound_message',int(time.time()))


def collect_head(store, page, since, until, get):
    # A bounded snapshot accelerates the common case. Only the complete scan
    # advances the durable checkpoint and covers overflow and other folders.
    fields = 'id,messages.limit(5){' + FIELDS + '}'
    response = get(page+'/conversations', dict(platform='messenger', folder='inbox', fields=fields, limit=5))
    stats = dict(inbound_new=0, outbound_new=0, matched=0, outside_pair=0)
    for conversation in response['data']:
        batch = conversation['messages']['data']
        stamps = [timestamp(m['created_time']) for m in batch]
        store_batch(store, page, since, until, batch, stamps, stats)
    return stats


def collect(store, page, since, until, get):
    # /conversations has no time-based pagination. Scan lightweight folder indexes
    # completely and read message bodies only for conversations active in this window.
    ids = set()
    stats = dict(inbound_new=0, outbound_new=0, matched=0, outside_pair=0)
    for folder in FOLDERS:
        params = dict(platform='messenger', folder=folder, fields='id,updated_time', limit=100)
        for batch in pages(get, page+'/conversations', params):
            ids.update(c['id'] for c in batch if timestamp(c['updated_time']) >= since)
    for cid in sorted(ids):
        params = dict(fields=FIELDS, limit=50)
        for batch in pages(get, quote(cid,safe='')+'/messages', params):
            stamps = [timestamp(m['created_time']) for m in batch]
            store_batch(store, page, since, until, batch, stamps, stats)
            # Graph's messages edge is reverse chronological. Inspect the whole page, including ties.
            if stamps and max(stamps) < since:
                break
    return stats


def run_once():
    store, page = inbox.db(), os.environ['META_PAGE_ID']
    key = 'facebook-conversations-sync:'+page
    now, owner = int(time.time()), uuid.uuid4().hex
    if not store.acquire(key, owner, 120):
        return
    fast = False
    try:
        state = store._atomic(key, lambda old: (None,old) if old else (
            {'kind':'facebook-sync','checkpoint':now-86400}, {'checkpoint':now-86400}))
        if state.get('retry_at',0)>now:
            return
        fast = state.get('completed_at',0) + INTERVAL > now
        if fast and max(state.get('head_retry_at',0), state.get('head_completed_at',0)+HEAD_INTERVAL) > now:
            return
        version = os.environ['META_GRAPH_VERSION']
        with httpx.Client(base_url='https://graph.facebook.com/'+version+'/', timeout=20, trust_env=False,
                follow_redirects=False, headers={'Authorization':'Bearer '+secret('META_PAGE_TOKEN_FILE').decode()}) as client:
            def get(path, params):
                if not store.renew_lease(key, owner, 120):
                    raise RuntimeError('lease_lost')
                response = client.get(path, params=params)
                response.raise_for_status()
                return response.json()
            installs = pages(get, page+'/subscribed_apps', {'fields':'id','limit':100})
            if not any(row.get('id') == os.environ['META_APP_ID'] for batch in installs for row in batch):
                raise ValueError('page_app_not_installed')
            scan = collect_head if fast else collect
            counts = scan(store,page,(state['checkpoint']-OVERLAP)*1000,now*1000,get)
        if not store.renew_lease(key,owner,120):
            return
        if fast:
            store._atomic(key, lambda old: ({**old, 'head_completed_at':int(time.time()),
                'head_retry_at':0, 'head_failures':0, 'head_counts':counts}, None))
            return counts
        store._atomic(key, lambda old: ({**old,'checkpoint':max(now,old['checkpoint']),
            'completed_at':int(time.time()),'retry_at':0,'failures':0,'counts':counts},None))
        return counts
    except Exception as exc:
        if store.renew_lease(key,owner,120):
            response = getattr(exc, 'response', None)
            limited = response is not None and response.status_code == 429
            if response is not None and response.status_code in (400,403):
                try:
                    limited = response.json().get('error',{}).get('code') in (4,17,32,613)
                except (ValueError, AttributeError):
                    pass
            def failed(old):
                failure_key, retry_key = ('head_failures','head_retry_at') if fast else ('failures','retry_at')
                failures = min((old or {}).get(failure_key,0)+1,6)
                delay = min(1800,30*2**failures)
                if limited:
                    header = response.headers.get('Retry-After','')
                    if header.isascii() and header.isdigit() and len(header)<10:
                        delay = max(delay, int(header))
                retry_at = int(time.time()) + delay
                updated = {**(old or {}), failure_key:failures, retry_key:retry_at}
                if limited:
                    updated['retry_at'] = max(updated.get('retry_at',0), retry_at)
                return updated,None
            store._atomic(key,failed)
        log.warning('Facebook conversation sync deferred (%s)',type(exc).__name__)
        raise
    finally:
        store.release(key,owner)


async def loop():
    while True:
        try:
            await asyncio.to_thread(run_once)
        except Exception:
            pass  # run_once retains its checkpoint and records the next retry.
        await asyncio.sleep(HEAD_INTERVAL)
