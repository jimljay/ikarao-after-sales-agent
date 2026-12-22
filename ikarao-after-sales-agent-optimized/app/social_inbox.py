"""Human-reviewed Messenger and Instagram inbox, for Page-linked accounts."""
import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from threading import Lock
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app import instagram_connection as ig
from app import instagram_media
from app.instagram_content import label as content_label
from app.instagram_contacts import valid_username
from app.meta_messaging import ASSETS, secret
from app.review_routes import access, require_send

CHANNELS = {'page': 'facebook', 'instagram': 'instagram'}
DAY_MS = 86_400_000
WITHDRAWN_TEXT = '[消息已撤回]'
THREAD_FIELDS = ('id', 'channel', 'peer_id', 'last_message', 'last_timestamp_ms', 'status')
MESSAGE_FIELDS = ('id', 'direction', 'text', 'timestamp_ms', 'attachment_types')


# A wake-up contains no message or contact data. Normal authenticated reads supply both.
_facebook_lock = Lock()
_facebook_revision = secrets.token_hex(12)
_facebook_waiters = set()


def facebook_changed():
    global _facebook_revision
    with _facebook_lock:
        _facebook_revision = secrets.token_hex(12)
        waiters = tuple(_facebook_waiters)
    for loop, event in waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass  # The connection's event loop already closed.


def db():
    from app.main import base_operations
    return base_operations()


def reviewer(request: Request):
    actor = request.state.actor
    if actor.get('id') == 'operator' or actor.get('role') not in ('staff', 'admin'):
        raise HTTPException(403, '请使用工作台客服账户登录。')
    return actor['id']


router = APIRouter(prefix='/review/social', dependencies=[Depends(access), Depends(reviewer)])


@router.get('/facebook/changes')
async def facebook_changes(after: str = Query('', max_length=24)):
    event = asyncio.Event()
    waiter = (asyncio.get_running_loop(), event)
    with _facebook_lock:
        if after != _facebook_revision:
            return {'revision':_facebook_revision}
        _facebook_waiters.add(waiter)
    try:
        await asyncio.wait_for(event.wait(), timeout=20)
    except asyncio.TimeoutError:
        pass
    finally:
        with _facebook_lock:
            _facebook_waiters.discard(waiter)
    return {'revision':_facebook_revision}


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def assets():
    return {CHANNELS[obj]: os.environ.get(setting, '').strip() for obj, setting in ASSETS.items()}


def thread_kind(channel, asset):
    return f'social-thread:{channel}:{asset}'


def save_message(store, record):
    channel, asset, peer = CHANNELS[record['channel']], record['asset_id'], record['peer_id']
    thread_id = digest(channel, asset, peer)
    mid = record['message_id']
    key = 'social-message:' + digest(thread_id, mid)
    stamp = record.get('timestamp_ms', 0)
    row = dict(id=mid, direction=record['direction'], text=record.get('text', ''),
               attachment_types=record.get('attachment_types', []), timestamp_ms=stamp,
               created_at=stamp, kind='social-messages:' + thread_id)
    if record.get('delivery') in ('primary', 'standby', 'graph_sync'):
        row['delivery'] = record['delivery']
    if channel == 'instagram':
        types = record.get('content_types') or []
        if types or (not row['text'] and not row['attachment_types']):
            row['content_types'] = types or ['unknown']
    # A webhook retry repairs a partially applied write, retaining the first copy.
    withdrawn = channel == 'instagram' and record.get('withdrawn') is True

    def merge_message(old):
        if withdrawn and (not old or old['kind'] == 'social-withdrawal'):
            # The original may arrive later via webhook replay or history sync.
            return {'kind': 'social-withdrawal'}, (None, False, False)
        if old and old['kind'] != 'social-withdrawal':
            if withdrawn and not old.get('withdrawn'):
                redacted = dict(old, withdrawn=True, text=WITHDRAWN_TEXT, attachment_types=[], content_types=[])
                return redacted, (redacted, False, True)
            enriched = (not old.get('withdrawn') and not old.get('text') and not old.get('attachment_types')
                        and old.get('content_types') in (None, [], ['unknown'])
                        and row.get('content_types') not in (None, [], ['unknown']))
            if enriched:
                old = dict(old, content_types=row['content_types'])
            received = row.get('delivery')
            if not withdrawn and received in ('primary', 'standby') and (
                old.get('delivery') == 'graph_sync' or (channel == 'facebook' and not old.get('delivery'))
                or (received == 'primary' and old.get('delivery') == 'standby')
            ):
                updated = dict(old, delivery=received)
                return updated, (updated, False, enriched)
            return old if enriched else None, (old, False, enriched)
        if old:
            row.update(withdrawn=True, text=WITHDRAWN_TEXT, attachment_types=[], content_types=[])
        return row, (row, True, True)

    msg, inserted, changed = store._atomic(key, merge_message)
    if msg is None:
        return
    inbound = msg['direction'] == 'inbound'
    stamp = msg['timestamp_ms']

    def merge(old):
        thread = old or dict(id=thread_id, kind=thread_kind(channel, asset), channel=channel,
                             asset_id=asset, peer_id=peer, last_inbound_ms=0)
        if changed:
            thread['message_version'] = thread.get('message_version', 0) + 1
        if inbound and (channel == 'instagram' or msg.get('delivery') in ('primary','standby','graph_sync')):
            last = (thread['last_inbound_ms'], thread.get('last_inbound_mid', ''))
            if (stamp, mid) > last:
                thread['last_inbound_mid'] = mid
                if msg.get('delivery') != 'graph_sync':
                    thread['standby_only'] = msg.get('delivery') == 'standby'
            elif (stamp, mid) == last and msg.get('delivery') in ('primary', 'standby'):
                thread['standby_only'] = msg['delivery'] == 'standby'
        if inbound:
            thread['last_inbound_ms'] = max(thread['last_inbound_ms'], stamp)
        if (stamp, mid) >= (thread.get('created_at', -1), thread.get('last_mid', '')):
            # An original write may reach this transaction after its withdrawal.
            if mid == thread.get('last_mid') and thread.get('last_withdrawn'):
                return thread, None
            thread.update(last_withdrawn=bool(msg.get('withdrawn')), last_timestamp_ms=stamp, created_at=stamp, last_mid=mid,
                          last_message=msg['text'] or content_label(msg.get('content_types', [])) or ('[附件]' if msg['attachment_types'] else ''),
                          status='pending' if inbound else 'replied')
        return thread, None

    store._atomic('social-thread:' + thread_id, merge)
    if inbound and not withdrawn and record.get('delivery') != 'graph_sync':
        mark_evidence(store, channel, asset, 'last_inbound_ms', stamp)
    if inserted and channel == 'facebook':
        facebook_changed()
    return inserted


def mark_evidence(store, channel, asset, field, stamp):
    def merge(old):
        result = old or {'kind': 'social-evidence'}
        result[field] = max(stamp, result.get(field, 0))
        return result, None
    store._atomic('social-evidence:' + digest(channel, asset), merge)


def query_rows(store, kinds, view, limit, offset):
    if not kinds:
        return []
    if store.backend == 'firestore':
        query = store._collection.where('kind', 'in', kinds)
        if view != 'history':
            query = query.where('status', '==', view)
        query = query.order_by('created_at', direction='DESCENDING')
        return [doc.to_dict() for doc in query.offset(offset).limit(limit).stream()]
    binds = list(kinds)
    sql = 'SELECT data FROM operations WHERE kind IN (' + ','.join('?' for _ in kinds) + ')'
    if view != 'history':
        sql += " AND json_extract(data, '$.status')=?"
        binds.append(view)
    sql += " ORDER BY json_extract(data, '$.created_at') DESC, key DESC LIMIT ? OFFSET ?"
    with store._lock:
        rows = store._conn.execute(sql, (*binds, limit, offset)).fetchall()
    return [json.loads(row[0]) for row in rows]


def public(row, fields):
    result = {name: row[name] for name in fields}
    if fields is MESSAGE_FIELDS and row.get('content_types') and not row.get('withdrawn'):
        result['content_label'] = content_label(row['content_types'])
    if fields is THREAD_FIELDS and row.get('channel') == 'facebook':
        from app.facebook_contacts import valid_name
        result['peer_name'] = valid_name(row.get('peer_name')) if row.get('peer_name_verified') is True else None
        result['peer_name_verified'] = result['peer_name'] is not None
    if fields is THREAD_FIELDS and row.get('channel') == 'instagram':
        result['peer_username'] = (valid_username(row.get('peer_username'))
                                   if row.get('peer_username_verified') is True else None)
        result['peer_username_verified'] = result['peer_username'] is not None
    return result


def get_thread(thread_id):
    if not re.fullmatch('[a-f0-9]{64}', thread_id):
        raise HTTPException(404)
    row = db().get('social-thread:' + thread_id)
    if not row or assets().get(row['channel']) != row['asset_id']:
        raise HTTPException(404)
    return row


def subscription_key(channel, asset):
    return 'social-subscription:' + digest(channel, asset, assets()['facebook'],
                                            os.getenv('META_APP_ID', ''), os.getenv('META_CALLBACK_URL', ''))


def reply_configured(channel='facebook'):
    if not re.fullmatch(r'v[0-9]+\.[0-9]+', os.getenv('META_GRAPH_VERSION', '')):
        return False
    try:
        require_send()
        grant = ig.active_grant() if channel == 'instagram' else None
        if grant:
            ig.token_for(grant)
        elif assets()['facebook']:
            secret('META_PAGE_TOKEN_FILE')
        else:
            return False
    except HTTPException:
        return False
    return True


@router.get('/status')
def status():
    channels = {}
    for channel, asset in assets().items():
        ev = db().get('social-evidence:' + digest(channel, asset)) if asset else {}
        ev = ev or {}
        subscription = (db().get(subscription_key(channel, asset)) or {}) if asset else {}
        checked_at = subscription.get('checked_at', 0)
        fresh = 0 <= time.time() - checked_at <= 3600
        channels[channel] = dict(asset_configured=bool(asset), asset_verified=subscription.get('asset_verified') if fresh else None,
                                 subscription_checked_at=checked_at or None,
                                 subscription_status=subscription.get('subscription_status', 'unknown') if fresh else 'unknown',
                                 inbound_verified=bool(ev.get('last_inbound_ms')),
                                 reply_verified=bool(ev.get('last_reply_ms')),
                                 reply_configured=bool(asset) and reply_configured(channel))
        if channel == 'instagram':
            grant = ig.active_grant()
            channels[channel]['unified_connected'] = False
            if grant:
                try:
                    ig.token_for(grant)
                    channels[channel]['unified_connected'] = True
                except HTTPException:
                    pass
                checked = grant['verified_at']
                current = channels[channel]['unified_connected'] and 0 <= time.time() - checked <= 3600
                channels[channel].update(asset_verified=True if current else None, subscription_checked_at=checked,
                                         subscription_status='subscribed' if current else 'unknown')
    return {'channels': channels}


@router.get('/threads')
def threads(view: Literal['pending', 'replied', 'history'] = 'pending',
            limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
            channel: Literal['facebook', 'instagram'] | None = None):
    kinds = [thread_kind(ch, asset) for ch, asset in assets().items() if asset and (channel is None or ch == channel)]
    rows = query_rows(db(), kinds, view, limit + 1, offset)
    return dict(items=[public(row, THREAD_FIELDS) for row in rows[:limit]], has_more=len(rows) > limit)


@router.get('/threads/{thread_id}')
def detail(thread_id: str, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0),
           background_tasks: BackgroundTasks = None):
    thread = get_thread(thread_id)
    if thread['channel']=='instagram':
        from app.instagram_outbound_history import display_page
        rows = display_page(db(),thread,limit+1,offset,background_tasks)
    else:
        rows = query_rows(db(), ['social-messages:' + thread_id], 'history', limit + 1, offset)
    messages = []
    for row in reversed(rows[:limit]):
        item = public(row, MESSAGE_FIELDS)
        if thread['channel']=='instagram' and not row.get('withdrawn'):
            if 'ephemeral' in (row.get('attachment_types') or []):
                item['limited_media'] = True
            elif instagram_media.ordinary(row):
                item['media_ref'] = digest(thread_id,row['id'])
        messages.append(item)
    return dict(view_version=view_version(thread), thread=public(thread, THREAD_FIELDS), has_more=len(rows) > limit,
                messages=messages)


def preview_record(thread_id, media_ref):
    thread = get_thread(thread_id)
    if thread['channel']!='instagram' or not re.fullmatch('[a-f0-9]{64}',media_ref):
        raise HTTPException(404)
    store = db()
    row = store.get('social-message:'+media_ref)
    if (not row or row.get('kind')!='social-messages:'+thread_id or digest(thread_id,row['id'])!=media_ref
            or not instagram_media.ordinary(row)):
        raise HTTPException(404)
    return thread,row


def preview_attachments(thread_id, media_ref, refresh=False):
    thread,row = preview_record(thread_id,media_ref)
    def local_unique():
        from app.instagram_outbound_history import older_verified_window, PREFIX
        minute = str(row['timestamp_ms']//60000)
        nearby = older_verified_window(db(),row['kind'],minute)
        return len(nearby)<=PREFIX and sum(r['timestamp_ms']//1000==row['timestamp_ms']//1000 and
                                          r['direction']==row['direction'] for r in nearby)==1
    media = instagram_media.attachments(thread,row,local_unique,refresh=refresh)
    preview_record(thread_id,media_ref)
    return media


@router.get('/threads/{thread_id}/media/{media_ref}')
def media_manifest(thread_id: str, media_ref: str, actor: str = Depends(reviewer)):
    media = preview_attachments(thread_id,media_ref)
    return {'viewer':digest(actor),'items':[{'ref':ref,'kind':kind,'thumbnail':bool(thumb)} for ref,(kind,_,thumb) in media.items()]}


@router.get('/threads/{thread_id}/media/{media_ref}/{ref}/{size}')
def media_content(thread_id: str, media_ref: str, ref: str, size: Literal['thumbnail','full'], request: Request, viewer: str, actor: str = Depends(reviewer)):
    if viewer!=digest(actor):
        raise HTTPException(403)
    if not re.fullmatch('[a-f0-9]{64}',ref):
        raise HTTPException(404)
    for refresh in (False,True):
        media = preview_attachments(thread_id,media_ref,refresh)
        if ref not in media:
            raise HTTPException(404)
        kind,url,thumb = media[ref]
        target = thumb if size=='thumbnail' else url
        if not target:
            raise HTTPException(404)
        try:
            return instagram_media.serve(target,'image' if size=='thumbnail' else kind,request.headers.get('range'),request.headers.get('user-agent'))
        except HTTPException as exc:
            if refresh or exc.status_code!=424:
                raise


def view_version(thread):
    return digest(thread['id'], thread.get('message_version', 0), thread.get('last_mid'),
                  thread.get('last_withdrawn', False), thread.get('standby_only', False))


STALE = '会话已更新，请先查看最新消息，再发送草稿。'


class Preview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=2000)
    view_version: str | None = Field(default=None, max_length=64)


class Confirm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str = Field(min_length=32, max_length=128)


def check_reply_state(thread):
    if thread.get('standby_only'):
        raise HTTPException(409, '此对话仅收到待命通知，尚未取得回复控制权。')
    if not 0 <= time.time() * 1000 - thread['last_inbound_ms'] < DAY_MS:
        raise HTTPException(409, '会话不在普通回复时限内。')


def check_delivery(thread):
    check_reply_state(thread)
    if not reply_configured(thread['channel']):
        raise HTTPException(503, '原渠道回复尚未配置。')
    # During controlled acceptance, only explicitly designated recipients can be used.
    setting = 'META_' + thread['channel'].upper() + '_TEST_PEERS'
    restricted = 'META_FACEBOOK_TEST_PEERS' in os.environ or 'META_INSTAGRAM_TEST_PEERS' in os.environ
    if restricted and thread['peer_id'] not in {peer.strip() for peer in os.getenv(setting, '').split(',')}:
        raise HTTPException(403, '当前只开放指定测试会话。')


@router.post('/threads/{thread_id}/preview')
def preview(thread_id: str, body: Preview, actor: str = Depends(reviewer)):
    thread = get_thread(thread_id)
    check_delivery(thread)
    if body.view_version != view_version(thread):
        raise HTTPException(409, STALE)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, '请输入回复内容。')
    if thread['channel'] == 'instagram' and len(text.encode()) > 1000:
        raise HTTPException(422, 'Instagram 文本回复超过长度限制。')
    token = secrets.token_urlsafe(32)
    expires = int(time.time()) + 300
    intent = dict(actor=actor, thread_id=thread_id, view_version=body.view_version,
                  text=text, expires_at=expires, state='ready', kind='social-preview')
    db()._atomic('social-preview:' + digest(token), lambda _: (intent, None))
    return dict(token=token, text=text, channel=thread['channel'], peer_id=thread['peer_id'], expires_at=expires)


def graph_send(thread, text):
    grant = ig.active_grant() if thread['channel'] == 'instagram' else None
    if grant:
        owner = thread['asset_id']
        bearer = ig.token_for(grant)
    else:
        owner = assets()['facebook']
        bearer = secret('META_PAGE_TOKEN_FILE').decode('ascii')
    url = f"https://graph.facebook.com/{os.environ['META_GRAPH_VERSION']}/{owner}/messages"
    payload = {'recipient': {'id': thread['peer_id']}, 'message': {'text': text}}
    if thread['channel'] == 'facebook':
        payload['messaging_type'] = 'RESPONSE'
    headers = {'Authorization': 'Bearer ' + bearer}
    with httpx.Client(timeout=12, follow_redirects=False) as client:
        response = client.post(url, headers=headers, json=payload)
    if response.status_code in (400, 401, 403, 404, 429):
        raise HTTPException(502, 'Meta 拒绝此次回复，请核对权限或会话状态。')
    response.raise_for_status()
    result = response.json()
    if result.get('recipient_id') != thread['peer_id'] or not isinstance(result.get('message_id'), str) or not result['message_id']:
        raise ValueError('unconfirmed receipt')
    return result['message_id']


@router.post('/threads/{thread_id}/reply')
def reply(thread_id: str, body: Confirm, actor: str = Depends(reviewer), background_tasks: BackgroundTasks = None):
    thread = get_thread(thread_id)
    store = db()
    nonce = digest(body.token)
    intent_key = 'social-preview:' + nonce
    thread_key = 'social-thread:' + thread_id
    intent = store.get(intent_key)
    if not intent or (intent['actor'], intent['thread_id']) != (actor, thread_id):
        raise HTTPException(403, '请重新预览。')
    if intent['state'] == 'sent':
        return dict(status='sent', message_id=intent['mid'])
    if intent['state'] != 'ready' or intent['expires_at'] <= time.time():
        raise HTTPException(409, '请核对发送状态并重新预览。')
    check_delivery(thread)

    def claim(row):
        if not row or view_version(row) != intent.get('view_version'):
            raise HTTPException(409, STALE)
        check_reply_state(row)
        if row.get('dispatch'):
            raise HTTPException(409, '会话已更新或有发送待核实，请刷新。')
        return dict(row, dispatch=nonce), None

    def consume(old):
        if old['state'] != 'ready' or old['expires_at'] <= time.time():
            raise HTTPException(409, '此预览已过期或已提交。')
        return dict(old, state='dispatching'), None

    store._atomic(intent_key, consume)
    store._atomic(thread_key, claim)
    def release(row):
        if row.get('dispatch') != nonce:
            return None, None
        row.pop('dispatch')
        return row, None

    try:
        mid = graph_send(thread, intent['text'])
    except HTTPException:
        store._atomic(intent_key, lambda old: (dict(old, state='rejected', text=''), None))
        store._atomic(thread_key, release)
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, '发送结果待核实，请勿重复发送。') from None
    stamp = int(time.time() * 1000)
    obj = 'page' if thread['channel'] == 'facebook' else 'instagram'
    save_message(store, dict(channel=obj, asset_id=thread['asset_id'], peer_id=thread['peer_id'],
                             direction='outbound', message_id=mid, text=intent['text'], timestamp_ms=stamp))
    mark_evidence(store, thread['channel'], thread['asset_id'], 'last_reply_ms', stamp)
    store._atomic(intent_key, lambda old: (dict(old, state='sent', mid=mid, text=''), None))
    store._atomic(thread_key, release)
    if obj=='instagram' and background_tasks is not None:
        from app.instagram_outbound_history import after_receipt
        background_tasks.add_task(after_receipt,thread_id)
    return dict(status='sent', message_id=mid)
