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
from app import instagram_outbound_history as ig_history
from app import instagram_media, social_reading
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


def message_text_sha(row):
    text = (row.get('text') or '').strip()
    return row.get('text_sha') or (digest(text) if text and not row.get('withdrawn') else '')


def redacted_message(row):
    redacted = dict(row, withdrawn=True, text=WITHDRAWN_TEXT, attachment_types=[], content_types=[])
    redacted.pop('graph_text_candidate', None)
    text_sha = message_text_sha(row) if row.get('direction') == 'outbound' else ''
    if text_sha:
        redacted['text_sha'] = text_sha
    return redacted


def is_withdrawn(row):
    return bool(row and (row.get('withdrawn') or row.get('kind') == 'social-withdrawal'))


def redact_receipts(rows, writes, thread_id, thread, receipts):
    """Apply linked withdrawals without advancing the thread's timeline."""
    changed = False
    for mid in receipts:
        key = 'social-message:' + digest(thread_id, mid)
        linked = rows[key]
        if not linked or linked['kind'] == 'social-edit-pending':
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


def _edited(row, version, text, channel):
    updated = dict(row, edit_version=version, text=text)
    updated.pop('graph_text_candidate', None)
    if channel == 'instagram' and updated['direction'] == 'outbound':
        updated.pop('text_sha', None)
        if text.strip():
            updated['text_sha'] = digest(text.strip())
    return updated


def _merge_message(old, row, withdrawn, channel, *, edit_version=0, text_only=False):
    """Keep the first copy, including a withdrawal that preceded the original."""
    if old and old['kind'] == 'social-withdrawal':
        if withdrawn or edit_version:
            return old, False, False
        return redacted_message(row), True, True
    if not old or old['kind'] == 'social-edit-pending':
        if withdrawn:
            return {'kind': 'social-withdrawal'}, False, False
        if edit_version:
            if old and old['edit_version'] >= edit_version:
                return old, False, False
            return {'kind': 'social-edit-pending', 'edit_version': edit_version,
                    'text': row['text'], 'direction': row['direction']}, False, False
        if (old and old['direction'] == row['direction'] and 'ephemeral' not in row.get('attachment_types', ())
                and 'unsupported' not in row.get('content_types', ())):
            row = _edited(row, old['edit_version'], old['text'], channel)
        return row, True, True
    if withdrawn or old.get('withdrawn'):
        return redacted_message(old), False, not old.get('withdrawn')
    if edit_version:
        if (edit_version <= old.get('edit_version', 0) or old['direction'] != row['direction']
                or 'ephemeral' in old.get('attachment_types', ()) or 'unsupported' in old.get('content_types', ())):
            return old, False, False
        return _edited(old, edit_version, row['text'], channel), False, True
    if (text_only and row.get('text') and not old.get('edit_version')
            and old['direction'] == row['direction'] and old['timestamp_ms'] == row['timestamp_ms']
            and 'ephemeral' not in old.get('attachment_types', ())
            and 'unsupported' not in old.get('content_types', ())):
        revised = (old.get('graph_text_candidate') or {})
        current = row['text']
        # A textual change to an exact Graph message needs independent observations.
        # Keep no shadow copy. Signed, sequence-numbered edits take precedence.
        if not old.get('text') or (revised.get('digest') == digest(current)
                                   and time.time() >= revised['first_seen'] + 60):
            updated = _edited(old, 0, current, channel)
            updated.pop('graph_text_candidate', None)
            return updated, False, True
        if current != old['text'] and revised.get('digest') != digest(current):
            return dict(old, graph_text_candidate={'digest': digest(current), 'first_seen': int(time.time())}), False, False
        if current == old['text'] and revised:
            clean = dict(old)
            clean.pop('graph_text_candidate', None)
            return clean, False, False

    augmented = not text_only and old.get('text_sync_only', False)
    if augmented:
        # A text-only catch-up can precede the original notification. Let that
        # notification supply ordinary media metadata without losing a text edit.
        old = dict(old, attachment_types=row['attachment_types'])
        old.pop('text_sync_only', None)
        if channel == 'instagram':
            old['content_types'] = row.get('content_types', [])
            if 'ephemeral' in old['attachment_types'] or 'unsupported' in old['content_types']:
                old['text'] = ''
                old.pop('text_sha', None)
                old.pop('graph_text_candidate', None)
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
        return old, False, True
    return old, False, enriched or augmented


def _inbound_position(thread):
    return int(thread.get('last_inbound_ms') or 0), str(thread.get('last_inbound_mid') or '')


def _dispatch_nonce(dispatch):
    return dispatch.get('nonce') if isinstance(dispatch, dict) else dispatch


def _clear_dispatch(thread):
    thread.pop('dispatch', None)
    thread.pop('dispatch_started_at', None)


def _resolves_unknown(dispatch, msg, inserted):
    if inserted is not True or not isinstance(dispatch, dict) or dispatch.get('state') != 'unknown':
        return False
    if msg['direction'] == 'outbound':
        dispatch_ms = dispatch.get('at', 0) * 1000
        return (msg['id'] != dispatch.get('pre_last_mid')
                and dispatch_ms - 5000 <= msg['timestamp_ms'] <= dispatch_ms + 120_000
                and (msg.get('text_sha') or digest((msg.get('text') or '').strip())) == dispatch.get('text_sha'))
    claimed = int(dispatch.get('inbound_ms') or 0), str(dispatch.get('inbound_mid') or '')
    return msg['direction'] == 'inbound' and (msg['timestamp_ms'], msg['id']) > claimed


def _recent_reply_target(thread, msg):
    text_sha = msg.get('text_sha') or digest((msg.get('text') or '').strip())
    recent = thread.get('recent_replies', [])
    for entry in reversed(recent):
        if entry.get('mid') == msg['id']:
            return entry['inbound_ms'], entry['inbound_mid']
    for entry in reversed(recent):
        distinct_echo = (msg.get('delivery') in ('primary', 'standby', 'graph_sync')
                         and thread.get('channel') == 'instagram'
                         and msg['id'] != entry.get('mid'))
        if ((not entry.get('mid') or distinct_echo) and entry.get('text_sha') == text_sha
                and abs(msg['timestamp_ms'] - entry.get('at_ms', 0)) <= 120_000):
            return entry['inbound_ms'], entry['inbound_mid']
    return None


def _update_thread(thread, msg, reply_to_inbound):
    stamp, mid = msg['timestamp_ms'], msg['id']
    inbound = msg['direction'] == 'inbound'
    if inbound:
        last = _inbound_position(thread)
        delivery = msg.get('delivery')
        if thread['channel'] == 'instagram' or delivery in ('primary', 'standby', 'graph_sync'):
            if (stamp, mid) > last:
                thread['last_inbound_mid'] = mid
            if (stamp, mid) >= last and delivery in ('primary', 'standby'):
                thread['standby_only'] = delivery == 'standby'
        thread['last_inbound_ms'] = max(last[0], stamp)
    else:
        thread['last_outbound_ms'] = max(thread.get('last_outbound_ms', 0), stamp)
        if reply_to_inbound is not None and _inbound_position(thread) > reply_to_inbound:
            if (thread.get('status') != 'replied'
                    or (thread.get('created_at', -1), thread.get('last_mid', '')) <= _inbound_position(thread)):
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
        if row['direction'] == 'outbound' and (row['text'] or '').strip():
            row['text_sha'] = digest(row['text'].strip())
        types = record.get('content_types') or []
        if types or (not row['text'] and not row['attachment_types']):
            row['content_types'] = types or ['unknown']
    withdrawn = record.get('withdrawn') is True
    edit_version = record.get('edit_version', 0)
    text_only = record.get('text_only', False)
    if text_only:
        row['text_sync_only'] = True
    thread_key = 'social-thread:' + thread_id
    display_key = 'ig-outbound-display:' + thread_id
    keys = [key, thread_key]
    if release_dispatch:
        keys.append('social-preview:' + release_dispatch)
    check_pairs = channel == 'instagram' and (withdrawn or row['direction'] == 'outbound')

    if check_pairs:
        keys.append(display_key)

    def merge(rows):
        thread = rows[thread_key]
        msg, inserted, changed = _merge_message(rows[key], row, withdrawn, channel,
                                                edit_version=edit_version, text_only=text_only)
        linked = []
        if check_pairs and msg['kind'] != 'social-edit-pending':
            proofs = rows[display_key] or {}
            pairs = ig_history.strict_pairs(proofs.get('pairs', {}))
            linked = pairs['echo'].get(mid, []) + pairs['receipt'].get(mid, [])
            if not linked:
                # Validate the minute scan against the transaction before trusting its count.
                if ((thread or {}).get('message_version', 0) != scanned_version
                        or proofs.get('rejected', {}) != scanned_proofs.get('rejected', {})):
                    return None, None
                if other and other not in pairs['echo'] and other not in pairs['receipt']:
                    linked = [other]
            if not is_withdrawn(msg) and any(
                    is_withdrawn(rows['social-message:' + digest(thread_id, linked_mid)])
                    for linked_mid in linked):
                msg = redacted_message(msg)
                changed = True
        writes = {}
        if msg != rows[key]:
            writes[key] = msg
        if is_withdrawn(msg):
            changed |= redact_receipts(rows, writes, thread_id, thread, linked)
            if thread and thread.get('last_mid') == mid:
                changed |= not thread.get('last_withdrawn', False)
                thread.update(last_message=WITHDRAWN_TEXT, last_withdrawn=True)

        if msg['kind'] in ('social-withdrawal', 'social-edit-pending'):
            # Edits or withdrawals that precede the original do not create a timeline entry.
            if thread and changed:
                thread.pop('reading', None)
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
            if thread.get('recent_replies'):
                thread['recent_replies'][-1]['mid'] = mid
            _clear_dispatch(thread)
            changed = True
        elif not withdrawn and _resolves_unknown(dispatch, msg, inserted):
            _clear_dispatch(thread)
            changed = True
        if changed:
            thread.pop('reading', None)
            thread['message_version'] = thread.get('message_version', 0) + 1
        if edit_version or (text_only and not inserted and not withdrawn):
            if changed and thread.get('last_mid') == mid:
                thread['last_message'] = msg['text'] or content_label(msg.get('content_types', []))
            return ({**writes, thread_key: thread} if changed else writes), (None, False)
        # A replay of a delayed receipt must not promote it above the next complaint.
        target = reply_to_inbound
        if msg['direction'] == 'outbound' and target is None:
            target = _recent_reply_target(thread, msg)
        position = msg['timestamp_ms'], msg['id']
        if (changed or rows[thread_key] is None or not thread.get('status')
                or 'last_message' not in thread or not thread.get('last_mid')
                or position > (thread.get('created_at', -1), thread.get('last_mid', ''))
                or (msg['direction'] == 'inbound' and position > _inbound_position(thread))):
            _update_thread(thread, msg, target)
        writes[thread_key] = thread
        return writes, (msg, inserted)

    for _ in range(3):
        if check_pairs:
            # Range queries run outside the store lock. Every message insertion or
            # withdrawal advances this version atomically with the message rows.
            scanned_version = (store.get(thread_key) or {}).get('message_version', 0)
            original = store.get(key)
            source = original if original and original.get('id') else row
            scanned_proofs = store.get(display_key) or {}
            other = ig_history.unpaired_counterpart(store, source, scanned_proofs)
        result = store._atomic_multi(keys, merge)
        if result is not None:
            break
    else:
        raise RuntimeError('Instagram message history changed during withdrawal check')
    msg, inserted = result
    if msg and msg['direction'] == 'inbound' and not withdrawn and record.get('delivery') != 'graph_sync':
        mark_evidence(store, channel, asset, 'last_inbound_ms', msg['timestamp_ms'])
    if (inserted or edit_version or withdrawn) and channel == 'facebook':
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
    store = db()
    rows = query_rows(store, kinds, view, limit + 1, offset)
    permissions = {}
    for row in rows[:limit]:
        pair = row['channel'], row['asset_id']
        if pair not in permissions:
            permissions[pair] = store.get(social_reading.reading_key(*pair))
    items = [dict(public(row, THREAD_FIELDS), intent_label=social_reading.opened_reading(
        row, permissions[row['channel'], row['asset_id']]).get('intent_label', '')) for row in rows[:limit]]
    return dict(items=items, has_more=len(rows) > limit)


@router.get('/threads/{thread_id}')
def detail(thread_id: str, limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0)):
    thread = get_thread(thread_id)
    store = db()
    if thread['channel']=='instagram':
        rows = ig_history.display_page(store, thread, limit + 1, offset)
    else:
        rows = query_rows(store, ['social-messages:' + thread_id], 'history', limit + 1, offset)
    messages = []
    for row in reversed(rows[:limit]):
        item = public(row, MESSAGE_FIELDS)
        if thread['channel']=='instagram' and not row.get('withdrawn'):
            if 'ephemeral' in (row.get('attachment_types') or []):
                item['limited_media'] = True
            elif instagram_media.ordinary(row):
                item['media_ref'] = digest(thread_id,row['id'])
        messages.append(item)
    permission = store.get(social_reading.reading_key(thread['channel'], thread['asset_id']))
    current = get_thread(thread_id)
    reading = (social_reading.opened_reading(current, permission)
               if current.get('message_version', 0) == thread.get('message_version', 0) else {'status': 'pending'})
    return dict(view_version=view_version(thread), thread=public(thread, THREAD_FIELDS), has_more=len(rows) > limit,
                messages=messages, reading=reading)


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
        minute = str(row['timestamp_ms'] // ig_history.MINUTE)
        nearby = ig_history.minute_rows(db(), row['kind'], minute, ig_history.PREFIX + 1)
        return len(nearby)<=ig_history.PREFIX and sum(r['timestamp_ms']//1000==row['timestamp_ms']//1000 and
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
        claimed_inbound = _inbound_position(row)
        now = time.time()
        entry = dict(at_ms=int(now * 1000), inbound_ms=claimed_inbound[0], inbound_mid=claimed_inbound[1],
                     text_sha=digest(intent['text'].strip()), mid='')
        recent = row.get('recent_replies', [])[-7:] + [entry]
        claimed = dict(row, dispatch=nonce, dispatch_started_at=now, recent_replies=recent)
        return claimed, (claimed_inbound, entry['text_sha'], row.get('last_mid', ''))

    def consume(rows):
        old = rows[intent_key]
        if not old or old['state'] != 'ready' or old['expires_at'] <= time.time():
            raise HTTPException(409, '此预览已过期或已提交。')
        claimed, context = claim(rows[thread_key])
        return {intent_key: dict(old, state='dispatching'), thread_key: claimed}, context

    keys = [intent_key, thread_key]
    claimed_inbound, text_sha, pre_last_mid = store._atomic_multi(keys, consume)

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
                                           text_sha=text_sha, pre_last_mid=pre_last_mid,
                                           inbound_ms=claimed_inbound[0], inbound_mid=claimed_inbound[1])
                elif row.get('recent_replies'):
                    row['recent_replies'].pop()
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
