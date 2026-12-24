"""Receive authenticated message events for the configured Page and Instagram account."""
import asyncio
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from starlette.background import BackgroundTask
from app.instagram_contacts import refresh_contacts
from app.meta_webhook_diagnostics import lifespan, log, safe_maintain

router = APIRouter(lifespan=lifespan)
ENDPOINT = '/webhooks/meta-messaging'
ALIAS = '/webhooks/meta'
ASSETS = {'page': 'META_PAGE_ID', 'instagram': 'META_INSTAGRAM_ID'}


def secret(name):
    try:
        value = Path(os.environ[name]).read_bytes().rstrip(b'\r\n')
    except (KeyError, OSError):
        value = b''
    if not value:
        raise HTTPException(503)
    return value


@router.get(ALIAS, include_in_schema=False)
@router.get(ENDPOINT, include_in_schema=False)
async def verify_subscription(request: Request):
    params = request.query_params
    # Uvicorn builds its access log from the scope when the response starts.
    request.scope['query_string'] = b''
    expected = secret('META_VERIFY_TOKEN_FILE')
    supplied = params.get('hub.verify_token', '').encode()
    challenge = params.get('hub.challenge', '')
    if params.get('hub.mode') != 'subscribe' or not hmac.compare_digest(expected, supplied):
        raise HTTPException(403)
    if not challenge or len(challenge) > 1024:
        raise HTTPException(400)
    return PlainTextResponse(challenge, headers={'Cache-Control': 'no-store'})


def events(entry, channel):
    for field in ('messaging', 'standby'):
        items = entry.get(field, [])
        if not isinstance(items, list):
            raise HTTPException(400)
        for item in items:
            yield field, item
    changes = entry.get('changes', [])
    if not isinstance(changes, list):
        if channel == 'instagram':
            raise HTTPException(400)
        return
    selected = ('message_edit', 'messages', 'messaging_postbacks', 'standby') if channel == 'instagram' else ('message_edits',)
    for change in changes:
        if not isinstance(change, dict):
            continue
        field = change.get('field')
        if field in selected:
            yield ('standby' if field == 'standby' else 'messaging'), change.get('value')


def message_refs(payload):
    if not isinstance(payload, dict):
        raise HTTPException(400)
    channel = payload.get('object')
    if not isinstance(channel, str) or channel not in ASSETS:
        return
    asset = os.environ.get(ASSETS[channel], '').strip()
    if not asset:
        raise HTTPException(503)
    entries = payload.get('entry')
    if not isinstance(entries, list):
        raise HTTPException(400)
    for entry in entries:
        if not isinstance(entry, dict) or (channel == 'page' and entry.get('id') != asset):
            continue
        for field, event in events(entry,channel):
            if not isinstance(event, dict):
                continue
            msg = event.get('message')
            edit = event.get('message_edit')
            edit_version = 0
            if isinstance(edit, dict):
                edit_version, edit_text = edit.get('num_edit'), edit.get('text')
                if type(edit_version) is not int or edit_version <= 0 or not isinstance(edit_text, str):
                    continue
                msg = edit
            postback = event.get('postback')
            is_postback = channel=='instagram' and not isinstance(msg,dict) and isinstance(postback,dict)
            if is_postback:
                msg = postback
            if not isinstance(msg,dict):
                continue
            inbound = not msg.get('is_echo', False)
            withdrawn = not is_postback and not edit_version and msg.get('is_deleted') is True
            if withdrawn or is_postback or edit_version:
                source = event.get('sender')
                if not isinstance(source, dict):
                    continue
                inbound = source.get('id') != asset
            business = event.get('recipient' if inbound else 'sender')
            peer = event.get('sender' if inbound else 'recipient')
            if not isinstance(business, dict) or business.get('id') != asset or not isinstance(peer, dict):
                continue
            mid, peer_id = msg.get('mid'), peer.get('id')
            if not isinstance(peer_id,str) or not 0 < len(peer_id) <= 512:
                continue
            if is_postback:
                # Button callbacks need not have a mid. Replays of this event share its digest;
                # never turn a button payload into customer prose or reopen a delivery window.
                record = dict(kind='meta_postback',channel=channel,asset_id=asset,peer_id=peer_id,
                              direction='inbound' if inbound else 'outbound')
                if type(event.get('timestamp')) is int:
                    record['timestamp_ms'] = event['timestamp']
                for name in ('mid','title','payload'):
                    if isinstance(msg.get(name),str):
                        record[name] = msg[name]
                identity = json.dumps(record,sort_keys=True,separators=(',',':')).encode()
                yield {**record,'event_id':hashlib.sha256(identity).hexdigest()}
                continue
            if not isinstance(mid, str) or not 0 < len(mid) <= 512:
                continue
            record = dict(kind='meta_message_ref', channel=channel, asset_id=asset,
                          peer_id=peer_id, message_id=mid, direction='inbound' if inbound else 'outbound')
            record['delivery'] = 'standby' if field == 'standby' else 'primary'
            if type(event.get('timestamp')) is int:
                record['timestamp_ms'] = event['timestamp']
            if withdrawn:
                record['withdrawn'] = True
                yield record
                continue
            text = msg.get('text')
            record['text'] = text if isinstance(text, str) else ''
            if edit_version:
                record['edit_version'] = edit_version
                yield record
                continue
            attachments = msg.get('attachments')
            if isinstance(attachments, list):
                record['attachment_types'] = [a['type'] for a in attachments if isinstance(a, dict)
                                              and isinstance(a.get('type'), str)]
            if channel == 'instagram':
                from app.instagram_content import kinds
                record['content_types'] = kinds(msg)
            yield record


def persist(payload, body):
    from app.main import base_operations
    from app.social_inbox import save_message
    started = time.monotonic()
    records = list(message_refs(payload))
    channel = payload.get('object')
    seen = set()
    store = base_operations() if records else None
    for rec in records:
        key = (rec['kind'],rec.get('event_id'),rec.get('peer_id'),rec.get('message_id'),
               rec.get('delivery'),rec.get('withdrawn'),rec.get('direction'),rec.get('edit_version'))
        if key in seen:
            continue
        seen.add(key)
        if rec['kind']=='meta_postback':
            store._atomic('ig-postback:'+rec['event_id'],lambda old: (None if old else rec,None))
        else:
            save_message(store, rec)
    entries = payload.get('entry')
    if not isinstance(entries,list):
        entries = []
    safe_channel = channel if channel in ('instagram','page') else 'other'
    # Count only allowlisted envelope keys. Unknown keys and values may contain private content.
    shape = {key:sum(len(e[key]) for e in entries if isinstance(e,dict) and isinstance(e.get(key),list))
             for key in ('messaging','standby','changes')}
    log.info('meta_webhook committed object=%s bytes=%d sha256=%s entries=%d accepted=%d batch_duplicates=%d shape=%s elapsed_ms=%d',
             safe_channel,len(body),hashlib.sha256(body).hexdigest(),len(entries),len(seen),len(records)-len(seen),shape,
             (time.monotonic()-started)*1000)
    if records and channel=='instagram' and os.getenv('META_WEBHOOK_DIAGNOSTIC_DIR'):
        # Only capture batches entirely attributable to this account and supported events.
        asset = os.environ['META_INSTAGRAM_ID']
        if all(isinstance(e,dict) and e.get('id')==asset and set(e)<= {'id','time','messaging','standby','changes'}
               and all(isinstance(c,dict) and c.get('field') in ('messages','messaging_postbacks','standby')
                       for c in e.get('changes',[])) for e in entries):
            if len(records)==sum(1 for e in entries for _ in events(e,channel)):
                safe_maintain(body)

    if channel == 'page':
        return {r['peer_id'] for r in records if r['direction'] == 'inbound' and not r.get('edit_version') and not r.get('withdrawn')}
    if channel == 'instagram':
        return {r['peer_id'] for r in records if r['kind'] != 'meta_postback' and not r.get('withdrawn') and not r.get('edit_version')}
    return set()


@router.post(ALIAS, include_in_schema=False)
@router.post(ENDPOINT, include_in_schema=False)
async def receive(request: Request):
    app_secret = secret('META_APP_SECRET_FILE')
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 4 * 1024 * 1024:
            raise HTTPException(413)
        buf.extend(chunk)
    body = bytes(buf)
    expected = b'sha256=' + hmac.digest(app_secret, body, 'sha256').hex().encode()
    signature = request.headers.get('x-hub-signature-256', '').encode()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(403)
    try:
        payload = json.loads(body)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(400) from None
    try:
        peers = await asyncio.to_thread(persist, payload, body)
    except HTTPException:
        raise
    except Exception:
        log.error('meta_webhook persistence_failed bytes=%d sha256=%s',len(body),hashlib.sha256(body).hexdigest())
        raise HTTPException(503) from None
    task = None
    if peers:
        from app.facebook_contacts import refresh_contacts as refresh_facebook
        channel = payload['object']
        refresh = refresh_facebook if channel=='page' else refresh_contacts
        task = BackgroundTask(refresh, os.environ[ASSETS[channel]], peers)
    return Response(status_code=200, background=task)
