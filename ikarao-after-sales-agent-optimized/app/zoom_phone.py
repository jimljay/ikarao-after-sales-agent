"""Zoom Phone recording notifications. Persist only readiness for the selected owner."""
import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

from app.zoom_phone_media import media_id

router = APIRouter()
EVENTS = {
    'phone.recording_completed': 'audio_ready',
    'phone.recording_transcript_completed': 'transcript_ready',
}


def webhook_secret():
    path = os.environ.get('ZOOM_PHONE_WEBHOOK_SECRET_FILE')
    if path:
        try:
            return Path(path).read_bytes().rstrip(b'\r\n')
        except OSError:
            return b''
    return b''


def verify(body, timestamp, signature, secret):
    if not (timestamp.isascii() and timestamp.isdecimal() and len(timestamp) <= 11
            and abs(time.time() - int(timestamp)) <= 300 and signature.isascii()):
        raise HTTPException(401)
    digest = hmac.digest(secret, b'v0:' + timestamp.encode('ascii') + b':' + body, 'sha256').hex()
    if not hmac.compare_digest(signature, 'v0=' + digest):
        raise HTTPException(401)


def timestamp(value):
    if not isinstance(value,str):
        return None
    try:
        stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
        return stamp.timestamp() if stamp.tzinfo else None
    except (ValueError,OverflowError):
        return None


def recording_key(target, rid):
    digest = hashlib.sha256(json.dumps([*target, rid]).encode()).hexdigest()
    return 'zoom_recording_' + digest


def member_binding(item):
    # From a signed event or the configured recording list. This identifies a
    # resource; only the member-authenticated content operation can authorize it.
    owner = item.get('owner') or {}
    accepted = item.get('accepted_by') or {}
    if (isinstance(accepted, dict) and item.get('recording_type') == 'Automatic' and item.get('direction') == 'inbound'
            and str(owner.get('extension_number')) == '802'
            and str(accepted.get('extension_number', '802')) == '802'
            and item.get('call_id') and item.get('call_element_id')):
        return dict(call=item['call_id'], element=item['call_element_id'], rid=item['id'],
                    audio=media_id(item.get('download_url'), 'audio'))


def recording_eligible(item, owner_type, owner_id, extension, cutoff, *, end=None, require_explicit=False):
    """Webhooks may omit the owner extension and recording type. Poll results must supply both."""
    if not isinstance(item, dict) or item.get('direction') != 'inbound':
        return False
    owner = item.get('owner')
    if not isinstance(owner, dict) or (owner.get('type'), owner.get('id')) != (owner_type, owner_id):
        return False
    owner_extension = owner.get('extension_number')
    if extension:
        if owner_extension is None and require_explicit:
            return False
        if owner_extension is not None and str(owner_extension) != extension:
            return False
    recording_type = item.get('recording_type')
    if (require_explicit or recording_type is not None) and recording_type != 'Automatic':
        return False
    accepted = item.get('accepted_by')
    if accepted is not None:
        if not isinstance(accepted, dict):
            return False
        if extension and 'extension_number' in accepted:
            accepted_extension = accepted['extension_number']
            if accepted_extension is None or str(accepted_extension) != extension:
                return False
    started = timestamp(item.get('date_time'))
    return started is not None and started >= cutoff and (end is None or started <= end)


def store_events(account, owner_type, owner_id, field, recordings, cutoff, *, list_snapshot=False, allow_create_restricted=False):
    from app.main import base_operations
    extension = os.environ.get('ZOOM_PHONE_EXTENSION', '')

    target = (account, owner_type, owner_id)

    def restrict(old):
        if old is None:
            return None, None
        record = dict(old)
        record.update(restricted=True, owner_denied=True, revocation_seq=(record.get('revocation_seq') or 0)+1)
        record.pop('confirmed_audio_file', None)
        return record, None

    for item in recordings:
        if not isinstance(item, dict):
            raise HTTPException(400)
        owner = item.get('owner')
        if not isinstance(owner, dict) or (owner.get('type'), owner.get('id')) != (owner_type, owner_id):
            continue
        revoked = item.get('soft_deleted') is True or owner.get('has_access_permission') is False
        eligible = recording_eligible(item, owner_type, owner_id, extension, cutoff, require_explicit=False)
        if not eligible:
            if revoked and isinstance(item.get('id'), str) and item['id']:
                base_operations()._atomic(recording_key(target, item['id']), restrict)
            continue
        recording_id = item.get('id')
        call_id = item.get('call_id')
        if not isinstance(recording_id, str) or not recording_id or (call_id is not None and not isinstance(call_id, str)):
            raise HTTPException(400)
        key = recording_key(target, recording_id)
        if item.get('soft_deleted') is True or (
                owner.get('has_access_permission') is False and not (list_snapshot or allow_create_restricted)):
            base_operations()._atomic(key, restrict)
            continue

        def merge(old):
            record = dict(old or {}, kind='zoom_recording', account_id=account,
                          owner_type=owner_type, owner_id=owner_id, recording_id=recording_id)
            if 'followup_group' not in record:
                record['followup_group'] = ['call', call_id] if call_id else ['recording', key]
            if call_id:
                if record.get('call_id') and record['call_id'] != call_id:
                    raise HTTPException(409)
                record['call_id'] = call_id
            if owner.get('has_access_permission') is False or item.get('soft_deleted') is True:
                record['restricted']=True
                record['owner_denied']=True
                record['revocation_seq']=(record.get('revocation_seq') or 0)+1
                record.pop('confirmed_audio_file', None)
            record[field] = True
            record['key']=key
            for source,dest in [('date_time','date_time'),('caller_number','caller_number'),('callee_number','callee_number')]:
                if isinstance(item.get(source),str) and 0<len(item[source])<=80:
                    record[dest]=item[source]
            if type(item.get('duration'))==int and item['duration']>=0:
                record['duration']=item['duration']
            kind='audio' if field=='audio_ready' else 'transcript'
            url_field='download_url' if kind=='audio' else 'transcript_download_url'
            fid=media_id(item.get(url_field),kind)
            if fid:
                record[kind+'_file']=fid
            if not list_snapshot and field == 'transcript_ready' and fid:
                record['transcript_signal'] = time.time()
            if list_snapshot and (owner.get('has_access_permission') is not True or not item.get('download_url')):
                record.pop('confirmed_audio_file', None)
            if field == 'audio_ready':
                if fid and owner.get('has_access_permission') is True and not record.get('restricted'):
                    record['confirmed_audio_file'] = fid
                else:
                    record.pop('confirmed_audio_file', None)
            binding = member_binding(item)
            if binding:
                if (not list_snapshot and not binding['audio'] and field == 'transcript_ready'
                        and (record.get('member_binding') or {}).get('element') == binding['element']):
                    binding['audio'] = record['member_binding'].get('audio')
                record['member_binding'] = binding
            return (record if record != old else None), None
        base_operations()._atomic(key, merge)


@router.post('/webhooks/zoom-phone', include_in_schema=False)
async def receive(request: Request):
    secret = webhook_secret()
    if not secret:
        raise HTTPException(503)
    body = await request.body()
    verify(body, request.headers.get('x-zm-request-timestamp', ''), request.headers.get('x-zm-signature', ''), secret)
    try:
        envelope = json.loads(body)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(400) from None
    if not isinstance(envelope, dict) or not isinstance(envelope.get('payload'), dict):
        raise HTTPException(400)
    event = envelope.get('event')
    payload = envelope['payload']
    if event == 'endpoint.url_validation':
        token = payload.get('plainToken')
        if not isinstance(token, str) or not token or len(token) > 1024:
            raise HTTPException(400)
        return {'plainToken': token, 'encryptedToken': hmac.digest(secret, token.encode(), 'sha256').hex()}
    if not isinstance(event, str) or event not in EVENTS:
        return Response(status_code=204)
    account = os.environ.get('ZOOM_PHONE_ACCOUNT_ID')
    owner_type = os.environ.get('ZOOM_PHONE_OWNER_TYPE')
    owner_id = os.environ.get('ZOOM_PHONE_OWNER_ID')
    cutoff=timestamp(os.environ.get('ZOOM_PHONE_START_AT'))
    if not account or owner_type!='user' or not owner_id or cutoff is None or not os.environ.get('ZOOM_PHONE_EXTENSION'):
        raise HTTPException(503)
    if payload.get('account_id') != account:
        raise HTTPException(403)
    obj = payload.get('object')
    if not isinstance(obj, dict) or not isinstance(obj.get('recordings'), list):
        raise HTTPException(400)
    await asyncio.to_thread(store_events, account, owner_type, owner_id, EVENTS[event], obj['recordings'],cutoff)
    return Response(status_code=204)


def channel_target():
    account=os.environ.get('ZOOM_PHONE_ACCOUNT_ID','').strip()
    owner_type=os.environ.get('ZOOM_PHONE_OWNER_TYPE','').strip()
    owner_id=os.environ.get('ZOOM_PHONE_OWNER_ID','').strip()
    if (account and owner_type=='user' and owner_id and os.environ.get('ZOOM_PHONE_EXTENSION')
            and timestamp(os.environ.get('ZOOM_PHONE_START_AT')) is not None and webhook_secret()):
        return account,owner_type,owner_id
    return None


def require_reviewer(actor):
    allowed={v.strip() for v in os.environ.get('ZOOM_PHONE_REVIEWER_IDS','').split(',') if v.strip()}
    if (not actor or actor.get('id')=='operator' or actor.get('role') not in ('staff','admin')
            or actor.get('id') not in allowed):
        raise HTTPException(403,detail='此工作台账号没有目标分机的录音访问权限。')


def authorized_record(key,actor):
    import re
    from app.main import base_operations
    require_reviewer(actor)
    target=channel_target()
    if not target or not re.fullmatch(r'zoom_recording_[0-9a-f]{64}',key):
        raise HTTPException(404)
    record=base_operations().get(key)
    if (not record or record.get('restricted') or record.get('kind')!='zoom_recording'
            or (record.get('account_id'),record.get('owner_type'),record.get('owner_id'))!=target):
        raise HTTPException(404)
    return record


def channel_status(actor):
    from app.main import base_operations
    target=channel_target()
    if not target:
        return dict(configured=False,status='unconfigured',last_sync=None)
    require_reviewer(actor)
    records=base_operations().zoom_recordings(*target)
    fields=('key','date_time','caller_number','duration','call_id','audio_ready','transcript_ready')
    from app.zoom_user_history import key, merge
    history=base_operations().get(key(target))
    items = merge(history, records, fields)
    from app.zoom_personal_media import annotate
    annotate(items,history,base_operations(),target,time.time())
    from app import zoom_call_summary
    if zoom_call_summary.enabled() and zoom_call_summary.target_802() == target:
        for item in items:
            item['summary_enabled'] = True
    return dict(configured=True,status='connected' if items else 'waiting',records=items,last_sync=None)
