"""Human-reviewed Messenger and Instagram inbox, for Page-linked accounts."""
import asyncio
import hashlib
import json
import logging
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
from app.instagram_content import label as content_label
from app.instagram_contacts import valid_username
from app.meta_messaging import ASSETS, secret
from app.review_routes import access, require_send

log = logging.getLogger(__name__)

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


def redacted_message(row):
    return dict(row, withdrawn=True, text=WITHDRAWN_TEXT, attachment_types=[], content_types=[])


def is_withdrawn(row):
    return bool(row and (row.get('withdrawn') or row.get('kind') == 'social-withdrawal'))


def redact_receipts(rows, writes, thread_id, thread, receipts):
    """Apply linked withdrawals without advancing the thread's timeline."""
    changed = False
    for mid in receipts:
        key = 'social-message:' + digest(thread_id, mid)
        linked = rows[key]
        if not linked:
            writes[key] = {'kind': 'social-withdrawal'}
        elif linked['kind'] != 'social-withdrawal':
            redacted = redacted_message(linked)
            if redacted != linked:
                writes[key] = redacted
                changed = True
    if thread and thread.get('last_mid') in receipts:
        changed |= not thread.get('last_withdrawn') or thread.get('last_message') != WITHDRAWN_TEXT
        thread.update(last_message=WITHDRAWN_TEXT, last_withdrawn=True)
    return changed


def _merge_message(old, row, withdrawn, channel):
    """Keep the first copy, including a withdrawal that preceded the original."""
    if not old or old['kind'] == 'social-withdrawal':
        if withdrawn:
            return {'kind': 'social-withdrawal'}, False, False
        return redacted_message(row) if old else row, True, True
    if withdrawn or old.get('withdrawn'):
        return redacted_message(old), False, not old.get('withdrawn')

    enriched = (not old.get('text') and not old.get('attachment_types')
                and old.get('content_types') in (None, [], ['unknown'])
                and row.get('content_types') not in (None, [], ['unknown']))
    if enriched:
        old = dict(old, content_types=row['content_types'])
    received = row.get('delivery')
    if received in ('primary', 'standby') and (
        old.get('delivery') == 'graph_sync' or (channel == 'facebook' and not old.get('delivery'))
        or (received == 'primary' and old.get('delivery') == 'standby')
    ):
        old = dict(old, delivery=received)
    return old, False, enriched


def _inbound_position(thread):
    return int(thread.get('last_inbound_ms') or 0), str(thread.get('last_inbound_mid') or '')


def _dispatch_nonce(dispatch):
    return dispatch.get('nonce') if isinstance(dispatch, dict) else dispatch


def _clear_dispatch(thread):
    thread.pop('dispatch', None)
    thread.pop('dispatch_started_at', None)


def _resolves_unknown(dispatch, msg):
    if not isinstance(dispatch, dict) or dispatch.get('state') != 'unknown':
        return False
    if msg['direction'] == 'outbound':
        return msg['timestamp_ms'] >= int(dispatch.get('at', 0) * 1000) - 60000
    claimed = int(dispatch.get('inbound_ms') or 0), str(dispatch.get('inbound_mid') or '')
    return (msg['timestamp_ms'], msg['id']) > claimed


def _update_thread(thread, msg, reply_to_inbound):
    stamp, mid = msg['timestamp_ms'], msg['id']
    inbound = msg['direction'] == 'inbound'
    if inbound:
        last = _inbound_position(thread)
        if (stamp, mid) > last:
            thread.update(last_inbound_ms=stamp, last_inbound_mid=mid)
            if msg.get('delivery') != 'graph_sync':
                thread['standby_only'] = msg.get('delivery') == 'standby'
        elif (stamp, mid) == last and msg.get('delivery') in ('primary', 'standby'):
            thread['standby_only'] = msg['delivery'] == 'standby'
    else:
        thread['last_outbound_ms'] = max(thread.get('last_outbound_ms', 0), stamp)
        if reply_to_inbound is not None and _inbound_position(thread) > reply_to_inbound:
            thread['status'] = 'pending'
            return
    if (stamp, mid) >= (thread.get('created_at', -1), thread.get('last_mid', '')):
        preview = msg['text'] or content_label(msg.get('content_types', [])) or ('[附件]' if msg['attachment_types'] else '')
        thread.update(last_withdrawn=bool(msg.get('withdrawn')), last_timestamp_ms=stamp,
                      created_at=stamp, last_mid=mid, last_message=preview,
                      status='pending' if inbound else 'replied')


def save_message(store, record, *, reply_to_inbound=None, release_dispatch=None):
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
    withdrawn = channel == 'instagram' and record.get('withdrawn') is True
    thread_key = 'social-thread:' + thread_id
    display_key = 'ig-outbound-display:' + thread_id
    keys = [key, thread_key]
    if release_dispatch:
        keys.append('social-preview:' + release_dispatch)
    check_pairs = channel == 'instagram' and (withdrawn or row['direction'] == 'outbound')

    def linked_mids(display):
        pairs = (display or {}).get('pairs', {})
        return pairs.get('echo' if withdrawn else 'receipt', {}).get(mid, [])

    if check_pairs:
        keys.append(display_key)
        keys.extend('social-message:' + digest(thread_id, other)
                    for other in linked_mids(store.get(display_key)))

    def merge(rows):
        linked = linked_mids(rows[display_key]) if check_pairs else []
        linked_keys = ['social-message:' + digest(thread_id, other) for other in linked]
        if any(k not in rows for k in linked_keys):
            # Reconciliation added a pair since the pre-read. Retry before writing anything.
            return None, None
        msg, inserted, changed = _merge_message(rows[key], row, withdrawn, channel)
        if not withdrawn and any(is_withdrawn(rows[k]) for k in linked_keys):
            redacted = redacted_message(msg)
            changed |= redacted != msg
            msg = redacted
        writes = {}
        if msg != rows[key]:
            writes[key] = msg
        thread = rows[thread_key]
        if withdrawn:
            changed |= redact_receipts(rows, writes, thread_id, thread, linked)
            if thread and thread.get('last_mid') == mid:
                changed |= not thread.get('last_withdrawn', False)
                thread.update(last_message=WITHDRAWN_TEXT, last_withdrawn=True)

        if msg['kind'] == 'social-withdrawal':
            # An unsend alone must not create a conversation or advance its clock.
            if thread and changed:
                thread['message_version'] = thread.get('message_version', 0) + 1
                writes[thread_key] = thread
            return writes, (None, None)

        thread = thread or dict(id=thread_id, kind=thread_kind(channel, asset), channel=channel,
                                asset_id=asset, peer_id=peer, last_inbound_ms=0)
        dispatch = thread.get('dispatch')
        if release_dispatch:
            # Commit the idempotent receipt before any follow-up evidence writes.
            intent_key = 'social-preview:' + release_dispatch
            intent = rows[intent_key]
            if intent and intent.get('thread_id') == thread_id:
                writes[intent_key] = dict(intent, state='sent', mid=mid, text='')
        if release_dispatch and _dispatch_nonce(dispatch) == release_dispatch:
            _clear_dispatch(thread)
            changed = True
        elif not withdrawn and _resolves_unknown(dispatch, msg):
            _clear_dispatch(thread)
            changed = True
        if changed:
            thread['message_version'] = thread.get('message_version', 0) + 1
        # A replay of a delayed receipt must not promote it above the next complaint.
        if inserted or msg['direction'] == 'inbound' or mid == thread.get('last_mid') or reply_to_inbound is not None:
            _update_thread(thread, msg, reply_to_inbound)
        writes[thread_key] = thread
        return writes, (msg, inserted)

    result = store._atomic_multi(list(dict.fromkeys(keys)), merge)
    if result is None:
        keys.extend('social-message:' + digest(thread_id, other)
                    for other in linked_mids(store.get(display_key)))
        result = store._atomic_multi(list(dict.fromkeys(keys)), merge)
        if result is None:
            raise RuntimeError('Instagram receipt links changed during retry')
    msg, inserted = result
    if msg and msg['direction'] == 'inbound' and not withdrawn and record.get('delivery') != 'graph_sync':
        mark_evidence(store, channel, asset, 'last_inbound_ms', msg['timestamp_ms'])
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
    return dict(view_version=view_version(thread), thread=public(thread, THREAD_FIELDS), has_more=len(rows) > limit,
                messages=[public(row, MESSAGE_FIELDS) for row in reversed(rows[:limit])])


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
        claimed_inbound = _inbound_position(row)
        return dict(row, dispatch=nonce, dispatch_started_at=time.time()), claimed_inbound

    def consume(rows):
        old = rows[intent_key]
        if not old or old['state'] != 'ready' or old['expires_at'] <= time.time():
            raise HTTPException(409, '此预览已过期或已提交。')
        claimed, position = claim(rows[thread_key])
        return {intent_key: dict(old, state='dispatching'), thread_key: claimed}, position

    keys = [intent_key, thread_key]
    claimed_inbound = store._atomic_multi(keys, consume)

    def finish_failure(state):
        def finish(rows):
            old, row = rows[intent_key], rows[thread_key]
            writes = {}
            if old and old.get('state') == 'dispatching':
                writes[intent_key] = dict(old, state=state, text='')
            if row and _dispatch_nonce(row.get('dispatch')) == nonce:
                _clear_dispatch(row)
                if state == 'unknown':
                    row['dispatch'] = dict(nonce=nonce, state='unknown', at=time.time(),
                                           inbound_ms=claimed_inbound[0], inbound_mid=claimed_inbound[1])
                writes[thread_key] = row
            return writes, None
        store._atomic_multi(keys, finish)

    try:
        mid = graph_send(thread, intent['text'])
    except HTTPException:
        finish_failure('rejected')
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        finish_failure('unknown')
        raise HTTPException(502, '发送结果待核实，请勿重复发送。') from None
    except Exception:
        finish_failure('unknown')
        raise

    stamp = int(time.time() * 1000)
    obj = 'page' if thread['channel'] == 'facebook' else 'instagram'
    try:
        save_message(store, dict(channel=obj, asset_id=thread['asset_id'], peer_id=thread['peer_id'],
                                 direction='outbound', message_id=mid, text=intent['text'], timestamp_ms=stamp),
                     reply_to_inbound=claimed_inbound, release_dispatch=nonce)
    except Exception:
        finish_failure('unknown')
        raise HTTPException(502, '发送结果待核实，请勿重复发送。') from None
    try:
        mark_evidence(store, thread['channel'], thread['asset_id'], 'last_reply_ms', stamp)
    except Exception:
        # The receipt and lock release are durable. Do not invite another send.
        log.warning('Social reply evidence update failed thread_id=%s', thread_id)
    if obj=='instagram' and background_tasks is not None:
        from app.instagram_outbound_history import after_receipt
        background_tasks.add_task(after_receipt,thread_id)
    return dict(status='sent', message_id=mid)


@router.post('/threads/{thread_id}/resolve-dispatch')
def resolve_dispatch(thread_id: str, actor: str = Depends(reviewer)):
    thread = get_thread(thread_id)
    expected = thread.get('dispatch')
    expected_nonce = _dispatch_nonce(expected)
    thread_key = 'social-thread:' + thread_id
    audit_key = 'social-audit:' + secrets.token_hex(16)
    keys = [thread_key, audit_key]
    if expected_nonce:
        keys.append('social-preview:' + expected_nonce)

    def resolve(rows):
        row = rows[thread_key]
        if not row or row.get('asset_id') != thread['asset_id']:
            raise HTTPException(404)
        dispatch = row.get('dispatch')
        now = time.time()
        # Allow legacy orphaned nonces, but protect a live Graph request.
        unknown = isinstance(dispatch, dict) and dispatch.get('state') == 'unknown'
        active = not unknown and now - row.get('dispatch_started_at', 0) < 60
        if not dispatch or dispatch != expected or active:
            return None, dict(resolved=False, view_version=view_version(row))
        _clear_dispatch(row)
        row['message_version'] = row.get('message_version', 0) + 1
        audit = dict(kind='social-audit', action='resolve-dispatch', actor=actor,
                     thread_id=thread_id, created_at=now)
        writes = {thread_key: row, audit_key: audit}
        nonce = _dispatch_nonce(dispatch)
        if nonce and nonce == expected_nonce:
            intent_key = 'social-preview:' + nonce
            intent = rows.get(intent_key)
            if intent and intent.get('thread_id') == thread_id and intent.get('state') == 'dispatching':
                writes[intent_key] = dict(intent, state='unknown', text='')
        return writes, dict(resolved=True, view_version=view_version(row))

    result = db()._atomic_multi(keys, resolve)
    if result['resolved']:
        log.info('Social dispatch resolved thread_id=%s actor=%s', thread_id, actor)
        if thread['channel'] == 'facebook':
            facebook_changed()
    return result
