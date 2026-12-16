"""Receive authenticated message events for the configured Page and Instagram account."""
import asyncio
import hmac
import json
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

router = APIRouter()
ENDPOINT = '/webhooks/meta-messaging'
ASSETS = {'page': 'META_PAGE_ID', 'instagram': 'META_INSTAGRAM_ID'}


def secret(name):
    try:
        value = Path(os.environ[name]).read_bytes().rstrip(b'\r\n')
    except (KeyError, OSError):
        value = b''
    if not value:
        raise HTTPException(503)
    return value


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
        fields = ('messaging', 'standby') if channel == 'instagram' else ('messaging',)
        for field in fields:
            events = entry.get(field, [])
            if not isinstance(events, list):
                raise HTTPException(400)
            for event in events:
                if not isinstance(event, dict) or not isinstance(event.get('message'), dict):
                    continue
                msg = event['message']
                inbound = not msg.get('is_echo', False)
                withdrawn = channel == 'instagram' and msg.get('is_deleted') is True
                if withdrawn and isinstance(event.get('sender'), dict):
                    inbound = event['sender'].get('id') != asset
                business = event.get('recipient' if inbound else 'sender')
                peer = event.get('sender' if inbound else 'recipient')
                if not isinstance(business, dict) or business.get('id') != asset or not isinstance(peer, dict):
                    continue
                mid, peer_id = msg.get('mid'), peer.get('id')
                if not all(isinstance(v, str) and 0 < len(v) <= 512 for v in (mid, peer_id)):
                    continue
                record = dict(kind='meta_message_ref', channel=channel, asset_id=asset,
                              peer_id=peer_id, message_id=mid, direction='inbound' if inbound else 'outbound')
                if channel == 'instagram':
                    record['delivery'] = 'standby' if field == 'standby' else 'primary'
                if type(event.get('timestamp')) is int:
                    record['timestamp_ms'] = event['timestamp']
                if withdrawn:
                    record['withdrawn'] = True
                    yield record
                    continue
                text = msg.get('text')
                record['text'] = text if isinstance(text, str) else ''
                attachments = msg.get('attachments')
                if isinstance(attachments, list):
                    record['attachment_types'] = [a['type'] for a in attachments if isinstance(a, dict)
                                                  and isinstance(a.get('type'), str)]
                yield record


def persist(payload):
    from app.main import base_operations
    from app.social_inbox import save_message
    for record in message_refs(payload):
        save_message(base_operations(), record)


@router.post(ENDPOINT, include_in_schema=False)
async def receive(request: Request):
    app_secret = secret('META_APP_SECRET_FILE')
    body = await request.body()
    expected = b'sha256=' + hmac.digest(app_secret, body, 'sha256').hex().encode()
    signature = request.headers.get('x-hub-signature-256', '').encode()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(403)
    try:
        payload = json.loads(body)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(400) from None
    await asyncio.to_thread(persist, payload)
    return Response(status_code=200)
