"""Resumable, text-only Meta collection. Review GETs never call this module."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from urllib.parse import quote
from uuid import uuid4

import httpx

from app import facebook_inbound_sync as fb
from app import instagram_connection as ig
from app import instagram_outbound_history as ig_history
from app import social_inbox as inbox
from app import social_reading as reading
from app.meta_messaging import secret

log = logging.getLogger(__name__)
TICK = 20
ACCESS_TTL = 300
SWEEP_INTERVAL = 21600
FIELDS = 'id,created_time,from{id},to{id},message'
IG_FIELDS = FIELDS + ',is_deleted,is_unsupported'


class AccessDenied(Exception):
    pass


def enabled():
    return os.getenv('SOCIAL_READING_ENABLED', '').lower() == 'true'


def credentials(channel, asset):
    app, version = os.getenv('META_APP_ID', ''), os.getenv('META_GRAPH_VERSION', '')
    if not (app.isdecimal() and asset.isdecimal() and re.fullmatch(r'v[0-9]+\.[0-9]+', version)):
        raise AccessDenied()
    if channel == 'facebook':
        return app, version, secret('META_PAGE_TOKEN_FILE').decode(), None
    grant = ig.active_grant()
    if not grant or (grant.get('app'), grant.get('asset')) != (app, asset):
        raise AccessDenied()
    return app, version, ig.token_for(grant), grant.get('expires') or None


def page(get, path, params, after=None):
    response = get(path, {**params, **({'after': after} if after else {})})
    data = response.get('data')
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError('Malformed Meta page')
    paging = response.get('paging') or {}
    cursor = (paging.get('cursors') or {}).get('after')
    if paging.get('next'):
        if not isinstance(cursor, str) or not cursor or cursor == after:
            raise ValueError('Incomplete Meta pagination')
        return data, cursor
    return data, None


def ingest(store, channel, asset, message):
    mid = message.get('id')
    sender = (message.get('from') or {}).get('id')
    destination = message.get('to') or {}
    recipients = destination.get('data') or []
    if (not isinstance(mid, str) or not 0 < len(mid) <= 512
            or len(recipients) != 1 or (destination.get('paging') or {}).get('next')):
        return
    recipient = recipients[0].get('id')
    if not isinstance(sender, str) or not isinstance(recipient, str) or (sender == asset) == (recipient == asset):
        return
    inbound, peer = recipient == asset, sender if recipient == asset else recipient
    if not 0 < len(peer) <= 512:
        return
    withdrawn = message.get('is_deleted') is True
    text = message.get('message')
    if not withdrawn and (message.get('is_unsupported') is True or not isinstance(text, str) or not text.strip()):
        return
    thread_id = inbox.digest(channel, asset, peer)
    previous = store.get('social-message:' + inbox.digest(thread_id, mid))
    if previous and (inbox.is_withdrawn(previous) or (not withdrawn and not previous.get('graph_text_candidate')
            and previous.get('kind', '').startswith('social-messages:') and previous.get('text') == text)):
        return
    try:
        stamp = datetime.fromisoformat(message['created_time'].replace('Z', '+00:00'))
    except (AttributeError, KeyError, ValueError):
        if not withdrawn:
            return
        stamp_ms = 0  # A confirmed withdrawal can leave a marker even without the original timestamp.
    else:
        if stamp.tzinfo is None:
            return
        stamp_ms = int(stamp.timestamp() * 1000)
    inbox.save_message(store, dict(channel='page' if channel == 'facebook' else channel,
        asset_id=asset, peer_id=peer, message_id=mid, direction='inbound' if inbound else 'outbound',
        delivery='graph_sync', text='' if withdrawn else text, withdrawn=withdrawn,
        text_only=True, timestamp_ms=stamp_ms))


def snapshot(store, channel, asset, get):
    """A bounded head covers new Instagram messages while the full sweep is still paging."""
    params = {'platform': 'instagram', 'limit': 5, 'fields': 'id,messages.limit(10){' + IG_FIELDS + '}'}
    rows, _ = page(get, asset + '/conversations', params)
    for conversation in rows:
        for message in (conversation.get('messages') or {}).get('data', ()):
            ingest(store, channel, asset, message)


def advance(store, channel, asset, get, progress, now):
    """One conversation page or one message page per tick and asset."""
    if progress.get('sweep_after', 0) > now:
        return progress
    folders = fb.FOLDERS if channel == 'facebook' else (None,)
    folder = progress.get('folder', 0)
    queue = progress.get('queue', [])
    if not queue and not progress.get('page_done'):
        params = dict(platform='messenger' if channel == 'facebook' else 'instagram', fields='id', limit=20)
        if folders[folder]:
            params['folder'] = folders[folder]
        rows, cursor = page(get, asset + '/conversations', params, progress.get('conversations_after'))
        queue = sorted({row['id'] for row in rows if isinstance(row.get('id'), str) and 0 < len(row['id']) <= 512})
        return dict(progress, queue=queue, conversations_after=cursor, page_done=not cursor)
    if queue:
        path = quote(queue[0], safe='') + '/messages'
        fields = FIELDS if channel == 'facebook' else IG_FIELDS
        rows, cursor = page(get, path, dict(fields=fields, limit=25), progress.get('messages_after'))
        for message in rows:
            ingest(store, channel, asset, message)
        return dict(progress, queue=queue if cursor else queue[1:], messages_after=cursor)
    if folder + 1 < len(folders):
        return {'folder': folder + 1}
    return {'sweep_after': now + SWEEP_INTERVAL, 'completed_at': now}


def confirm_app(channel, asset, app, get):
    params = dict(fields=('id' if channel == 'facebook' else 'app_id') + ',subscribed_fields', limit=100)
    id_field = 'id' if channel == 'facebook' else 'app_id'
    cursor = None
    for _ in range(5):
        rows, cursor = page(get, asset + '/subscribed_apps', params, cursor)
        if any(str(row.get(id_field)) == app and 'messages' in (row.get('subscribed_fields') or ()) for row in rows):
            return
        if not cursor:
            break
    raise AccessDenied()


def sync(store, channel, asset):
    state_key = reading.reading_key(channel, asset)
    owner, lock = uuid4().hex, 'lease:' + state_key
    if not store.acquire(lock, owner, 120):
        return
    state = store.get(state_key) or {}
    now = int(time.time())
    try:
        if state.get('retry_at', 0) > now:
            return
        try:
            app, version, token, expiry = credentials(channel, asset)
        except Exception as exc:
            raise AccessDenied() from exc
        binding = inbox.digest(app, asset, token)
        with httpx.Client(base_url=f'https://graph.facebook.com/{version}/', follow_redirects=False,
                          timeout=12, trust_env=False, headers={'Authorization': 'Bearer ' + token}) as client:
            def get(path, params):
                if not store.renew_lease(lock, owner, 120):
                    raise RuntimeError('Lost social history lease')
                response = client.get(path, params=params)
                data = response.json()
                error = data.get('error') or {}
                if response.status_code in (401, 403) or error.get('code') in (10, 190, 200, 294):
                    raise AccessDenied()
                response.raise_for_status()
                if error:
                    raise ValueError('Meta history is temporarily unavailable')
                return data

            if state.get('valid_until', 0) <= now or state.get('binding') != binding or state.get('status') != 'verified':
                confirm_app(channel, asset, app, get)
                # The conversations edge must be readable in addition to the installed subscription.
                platform = 'messenger' if channel == 'facebook' else 'instagram'
                page(get, asset + '/conversations', dict(platform=platform, fields='id', limit=1))
                epoch = state.get('epoch') if state.get('binding') == binding and state.get('status') == 'verified' else None
                if not epoch:
                    state.pop('progress', None)
                    state.pop('last_head', None)
                state.update(status='verified', binding=binding, epoch=epoch or uuid4().hex,
                             valid_until=min(now + ACCESS_TTL, expiry or now + ACCESS_TTL))
            if channel == 'instagram' and state.get('last_head', 0) + 120 <= now:
                snapshot(store, channel, asset, get)
                state['last_head'] = now
            state['progress'] = advance(store, channel, asset, get, state.get('progress', {}), now)
            state.update(retry_at=0, failures=0)
    except AccessDenied:
        state.update(status='denied', valid_until=0, retry_at=now+300)
    except Exception as exc:
        failures = min(state.get('failures', 0) + 1, 6)
        delay = min(1800, TICK * 2**failures)
        response = getattr(exc, 'response', None)
        if response is not None:
            retry = response.headers.get('Retry-After', '')
            if retry.isascii() and retry.isdigit() and len(retry) < 10:
                delay = max(delay, int(retry))
        state.update(failures=failures, retry_at=now + delay)
        # Cursor failures are retried first; after repeated failures start a new
        # bounded sweep so an expired cursor cannot permanently strand old history.
        if failures == 5:
            state['progress'] = {}
        log.warning('Social text sync deferred channel=%s error_type=%s', channel, type(exc).__name__)
    finally:
        if store.renew_lease(lock, owner, 120):
            store._atomic(state_key, lambda _: (dict(state, kind='social-reading-source'), None) if state else (None, None))
        store.release(lock, owner)


def reconcile_ig_receipts(store, asset):
    """Sweep stored conversations independently of the review page."""
    state = store.get(reading.reading_key('instagram', asset)) or {}
    if state.get('status') != 'verified' or state.get('valid_until', 0) <= time.time():
        return
    kind = inbox.thread_kind('instagram', asset)
    key = 'ig-outbound-worker:' + asset
    cursor = (store.get(key) or {}).get('after', '')
    with store._lock:
        batch = store._conn.execute(
            'SELECT key,data FROM operations WHERE kind=? AND key>? ORDER BY key LIMIT 8',
            (kind, cursor),
        ).fetchall()
    if not batch:
        if cursor:
            store._atomic(key, lambda _: ({'kind': 'social-reading-cursor', 'after': ''}, None))
        return

    for cursor, raw in batch:
        thread = json.loads(raw)
        proof = store.get('ig-outbound-display:' + thread['id']) or {}
        now = time.time()
        if proof.get('retry_at', 0) > now:
            continue
        rows = inbox.query_rows(store, ['social-messages:' + thread['id']], 'history', ig_history.PREFIX+1, 0)
        plans = ig_history.candidates(rows, now * 1000)
        current = proof.get('verified', {})
        if any(current.get(m, {}).get('fingerprint') != plan['fingerprint']
               or current[m].get('checked_at', 0) <= now-86400 for m, plan in plans.items()):
            ig_history.reconcile(store, thread, plans)
            break  # At most one reconciliation with Meta per pass.
    store._atomic(key, lambda _: ({'kind': 'social-reading-cursor', 'after': cursor}, None))


async def loop(settings):
    store = inbox.db()
    owner = uuid4().hex
    use_model = bool(settings.llm_api_key) and os.getenv('SOCIAL_READING_USE_APPROVED_MODEL', '').lower() == 'true'
    while True:
        try:
            if await asyncio.to_thread(store.acquire, 'social-text-worker', owner, 240):
                try:
                    for channel, asset in inbox.assets().items():
                        if asset and await asyncio.to_thread(store.renew_lease, 'social-text-worker', owner, 240):
                            await asyncio.to_thread(sync, store, channel, asset)
                            await reading.prepare(store, channel, asset, settings, use_model)
                    asset = inbox.assets().get('instagram')
                    if asset and await asyncio.to_thread(store.renew_lease, 'social-text-worker', owner, 240):
                        await asyncio.to_thread(reconcile_ig_receipts, store, asset)
                finally:
                    await asyncio.to_thread(store.release, 'social-text-worker', owner)
        except Exception as exc:
            log.warning('Social text worker deferred error_type=%s', type(exc).__name__)
        await asyncio.sleep(TICK)
