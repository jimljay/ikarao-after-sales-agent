"""Scoped Zoom Phone media for a call in the current 802 member history."""
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app import zoom_phone_media as media
from app.zoom_user_history import key as history_key

AUDIO = 'phone:read:call_recording'
TEXT = 'phone:read:recording_transcript'
HISTORY = 'phone:read:list_call_logs'
GRANT = Path('/dev/shm/ikarao-zoom802-personal-media')
API = 'https://api.zoom.us/v2/phone/call_element/'
SAFE_ID = re.compile(r'[a-zA-Z0-9_~.-]{1,512}')


def set_session(target, access, scopes, expires, now, *, path=None):
    """Short-lived access only, private tmpfs; the refresh grant stays on the host."""
    path = GRANT if path is None else path
    scope = set(scopes.split())
    if not (target and access and HISTORY in scope and scope & {AUDIO, TEXT}
            and scope <= {AUDIO, TEXT, HISTORY} and expires > now):
        path.unlink(missing_ok=True)
        return
    # The trusted host binds the token to the authenticated Zoom owner at issue/renewal.
    value = dict(target=list(target), access=access, scope=sorted(scope), expires=min(expires, now+240))
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        json.dump(value,f)
    os.replace(f.name,path)


def session(target, now):
    try:
        fd=os.open(GRANT,os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd) as file:
            info=os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode & 0o077 or info.st_size>65536:
                return None
            data=json.load(file)
        if (data['target']==list(target) and now < data['expires'] <= now+241 and
                set(data['scope']) in ({HISTORY,AUDIO},{HISTORY,TEXT},{HISTORY,AUDIO,TEXT})):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def record_id(value):
    return isinstance(value,str) and value not in ('.','..') and bool(SAFE_ID.fullmatch(value))


def check_detail(client, access, row, target, rid):
    """The TLS response must identify this exact member, inbound call and recording."""
    eid=row.get('call_element_id')
    if not record_id(eid) or not record_id(rid):
        return {'state':'unknown'}
    resp=client.get(API+quote(eid,safe='')+'/recording',headers={'Authorization':'Bearer '+access})
    if resp.status_code in (401,403):return {'state':'restricted'}
    if resp.status_code==404:return {'state':'not_found'}
    if resp.status_code!=200:return {'state':'unavailable'}
    data=resp.json()
    owner=data.get('owner') or {}
    if (data.get('id')!=rid or data.get('direction')!='inbound' or data.get('recording_type')!='Automatic'
            or (owner.get('type'),owner.get('id'),str(owner.get('extension_number')))!=(*target[1:], '802')
            or not row.get('call_id') or data.get('call_id')!=row['call_id']
            or data.get('call_element_id')!=eid):
        return {'state':'unknown'}
    if data.get('soft_deleted') is True or owner.get('has_access_permission') is False:
        return {'state':'restricted','owner_denied':True}
    # Metadata visibility is sufficient to offer a live member request, never to
    # serve cached admin content or to clear the recording's restricted flag.
    return {'state':'check_on_open','audio':media.media_id(data.get('download_url'),'audio'),
            'transcript':rid}


def bindings(history, recordings):
    from collections import Counter
    calls=Counter(r.get('call_id') for r in history)
    by_call={}
    for rec in recordings:
        by_call.setdefault(rec.get('call_id'),[]).append(rec)
    for row in history:
        rid=row.get('recording_id')
        cid=row.get('call_id')
        matches=by_call.get(cid,[])
        if not rid and cid and calls[cid]==1 and len(matches)==1:
            rid=matches[0].get('recording_id')
        if record_id(rid) and record_id(row.get('call_element_id')):
            yield row,rid


def bound_resource(store, target, row, rid):
    from app.zoom_phone import recording_key
    record = store.get(recording_key(target, rid)) or {}
    if record.get('owner_denied'):
        return {'state': 'restricted', 'owner_denied': True}
    binding = record.get('member_binding')
    if binding:
        if (not record_id(rid) or not record_id(row.get('call_element_id')) or not row.get('call_id')
                or (binding.get('rid'), binding.get('call'), binding.get('element'))
                != (rid, row['call_id'], row['call_element_id'])):
            return {'state': 'unknown'}
        audio = binding.get('audio')
        return {'state': 'check_on_open', 'audio': audio if record_id(audio) else None, 'transcript': rid}
    return None


def resource_proof(client, store, target, grant, row, rid, *, kind=None):
    proof = bound_resource(store, target, row, rid)
    if proof is not None:
        return proof
    # Fresh, owner-checked member history can independently bind the transcript.
    text_bound = (row.get('member_automatic') and row.get('recording_id') == rid
                  and record_id(rid) and record_id(row.get('call_element_id')) and row.get('call_id'))
    if kind == 'transcript' or AUDIO not in grant['scope']:
        return {'state':'check_on_open','transcript':rid} if text_bound else {'state':'unknown'}
    # Older snapshots can lack a verified audio file ID. Only audio needs this lookup.
    proof = check_detail(client, grant['access'], row, target, rid)
    if proof.get('owner_denied'):
        from app.zoom_phone import recording_key
        def deny(current):
            record = dict(current or {'kind':'zoom_access_pending','date_time':row['date_time']})
            record.update(restricted=True, owner_denied=True,
                          revocation_seq=(record.get('revocation_seq') or 0)+1)
            record.pop('confirmed_audio_file', None)
            return (record if record != current else None), None
        store._atomic(recording_key(target, rid), deny)
    if not kind and text_bound and not proof.get('owner_denied'):
        return {'state':'check_on_open', 'audio':proof.get('audio'), 'transcript':rid}
    if not kind and proof.get('state') == 'check_on_open':
        # Do not advertise text based solely on the optional audio lookup.
        proof.pop('transcript', None)
    return proof


def review_details(client, store, target, grant, now):
    history=store.get(history_key(target)) or {}
    if not 0 <= now-history.get('synced_at',0)<600:return
    previous=(store.get(history_key(target)+':media') or {}).get('rows',{})
    rows=dict(bindings_by_key(history,store,target))
    rows=sorted(rows.items(),key=lambda item:previous.get(item[0],{}).get('checked',0))
    updates={}
    for k,(row,rid) in rows:
        old=previous.get(k,{})
        if old.get('rid')==rid and old.get('element')==row['call_element_id'] and now-old.get('checked',0)<900:continue
        try:value=resource_proof(client,store,target,grant,row,rid)
        except (httpx.HTTPError,ValueError,TypeError):value={'state':'unavailable'}
        updates[k]=dict(value,checked=now,rid=rid,element=row['call_element_id'])
        if len(updates)>=6 or value['state']=='unavailable':break
    live={k for k,_ in rows}
    def merge(old):
        merged={k:v for k,v in (old or {}).get('rows',{}).items() if k in live}
        for k,v in updates.items():
            prior = merged.get(k,{})
            if prior.get('checked',0)<=now:
                if prior.get('rid')==v['rid'] and prior.get('element')==v['element']:
                    for outcome in ('audio_result','transcript_result'):
                        if outcome in prior:
                            v[outcome]=prior[outcome]
                merged[k]=v
        return dict(kind='zoom802_member_media',rows=merged),None
    store._atomic(history_key(target)+':media',merge)


def bindings_by_key(history,store,target):
    return ((row['key'],(row,rid)) for row,rid in bindings(history['rows'],store.zoom_recordings(*target)))


LABELS={'pending':'录音尚未就绪','not_found':'Zoom 暂未提供这条录音','restricted':'本人录音访问受限','unknown':'录音归属待核对','unavailable':'录音状态暂未取得'}


def annotate(items, history, store, target, now):
    grant=session(target,now)
    if not grant:
        return
    if not history or not 0<=now-history.get('synced_at',0)<600:
        for item in items:
            if item.get('audio_ready'):
                item.update(audio_ready=False, media_state='本人通话历史正在更新')
        return
    checked=(store.get(history_key(target)+':media') or {}).get('rows',{})
    current = dict(bindings_by_key(history, store, target))
    for item in items:
        key = item.get('member_key', item['key'])
        if key not in current:
            if not item.get('metadata_only') and item.get('audio_ready'):
                item.update(audio_ready=False, media_state='本人通话绑定待核实')
            continue
        row, rid = current[key]
        item.update(personal_media=True, audio_ready=False, transcript_ready=False,
                    media_state='本人录音权限待核实', transcript_state='本人文字稿权限待核实')
        proof=checked.get(key,{})
        if proof.get('rid') != rid or proof.get('element') != row['call_element_id']:
            proof={}
        local = bound_resource(store, target, row, rid)
        if local:
            proof = {**proof, **local, 'checked':now}
        if not 0<=now-proof.get('checked',0)<1800:continue
        state=proof.get('state')
        if state=='check_on_open':
            item.update(personal_media=True, audio_ready=AUDIO in grant['scope'] and bool(proof.get('audio')),
                        transcript_ready=TEXT in grant['scope'] and bool(proof.get('transcript')),
                        media_state='播放时核验本人访问权' if AUDIO in grant['scope'] else '本人录音权限未授权',
                        transcript_state=('本人文字稿权限未授权' if TEXT not in grant['scope'] else
                                          '正在核对本人文字稿访问权…' if proof.get('transcript') else '文字稿归属待核对'))
            for kind,ready,label in [('audio','audio_ready','media_state'),('transcript','transcript_ready','transcript_state')]:
                outcome=proof.get(kind+'_result') or {}
                if 0<=now-outcome.get('at',0)<120 and outcome.get('status') in (401,403,404,429,502,503):
                    noun='录音' if kind=='audio' else '文字稿'
                    reason={401:'需重新验证本人授权',403:'本人访问受限',404:'Zoom 尚未提供',429:'读取遇到限流'}.get(outcome['status'],'暂时无法读取')
                    item.update({ready:False,label:noun+' · '+reason})
        elif state in LABELS:
            item['media_state']=LABELS[state]
            item['transcript_state']=('文字稿访问受限' if proof.get('owner_denied')
                                      else '尚不能核实本通文字稿')


def current_binding(store, target, key, now, *, recording_id=None):
    history = store.get(history_key(target)) or {}
    if not 0 <= now-history.get('synced_at', 0) < 600:
        raise HTTPException(409, '本人通话历史正在更新。')
    bindings = dict(bindings_by_key(history, store, target))
    if recording_id is not None:
        keys = [k for k, (_, rid) in bindings.items() if rid == recording_id]
        if len(keys) != 1:
            raise HTTPException(404, '没有唯一对应的本人通话。')
        key = keys[0]
    binding = bindings.get(key)
    if not binding:
        raise HTTPException(404, '没有对应的本人录音。')
    return key, *binding


def member_grant(target, kind, now):
    grant = session(target, now) if target else None
    if not grant or (TEXT if kind == 'transcript' else AUDIO) not in grant['scope']:
        raise HTTPException(403, '802 本人尚未授权读取此项内容。')
    return grant


def recheck_transcript(store, target, key, row, rid):
    from app.zoom_phone import channel_target
    now = time.time()
    if channel_target() != target:
        raise HTTPException(403, '本人文字稿权限已失效。')
    grant = member_grant(target, 'transcript', now)
    _, latest, latest_rid = current_binding(store, target, key, now)
    if (latest_rid, latest.get('call_id'), latest.get('call_element_id')) != (
            rid, row.get('call_id'), row.get('call_element_id')):
        raise HTTPException(409, '本人通话绑定已更新。')
    proof = resource_proof(None, store, target, grant, latest, rid, kind='transcript')
    if proof.get('transcript') != rid:
        raise HTTPException(403, '本人文字稿的访问依据已失效。')
    return grant


def read(key,actor,kind,byte_range, *, recording_id=None):
    from app.zoom_phone import require_reviewer, channel_target
    from app.main import base_operations
    require_reviewer(actor)
    result, _ = _read_bound(base_operations(), channel_target(), key, kind, byte_range, recording_id)
    if kind == 'transcript':
        require_reviewer(actor)
    return result


def read_transcript_for_worker(store, target, key):
    """Background reads use the same verified 802 grant and exact call binding."""
    result, source = _read_bound(store, target, key, 'transcript', None)
    return {**result, 'member_source': source}


def _read_bound(store, target, key, kind, byte_range, recording_id=None):
    now = time.time()
    grant = member_grant(target, kind, now)
    key, row, rid = current_binding(store, target, key, now, recording_id=recording_id)
    try:
        with httpx.Client(timeout=8,trust_env=False,follow_redirects=False) as client:
            proof=resource_proof(client,store,target,grant,row,rid,kind=kind)
    except (httpx.HTTPError,ValueError,TypeError):
        raise HTTPException(503,'本人录音资料暂时无法核对。') from None
    if proof['state']!='check_on_open':
        raise HTTPException(403 if proof['state']=='restricted' else 409,LABELS[proof['state']])
    fid=proof.get(kind)
    if not fid:raise HTTPException(404,'Zoom 尚未提供此项内容。')
    # A successful response from the member-authenticated content endpoint,
    # independently for each medium, is the authority for this request.
    state_key = history_key(target)+':media'
    outcome = kind+'_result'
    def remember(current, status):
        rows = dict((current or {}).get('rows', {}))
        existing = rows.get(key, {})
        if existing and (existing.get('rid'), existing.get('element')) != (rid, row['call_element_id']):
            return None, None
        if existing.get(outcome, {}).get('at', 0) > now:
            return None, None
        value = {**proof, **existing, 'rid':rid, 'element':row['call_element_id'], 'checked':now}
        if status is None:
            if outcome not in value:
                return None, None
            del value[outcome]
        else:
            value[outcome] = dict(at=now, status=status)
        rows[key] = value
        return {**(current or {}), 'kind':'zoom802_member_media', 'rows':rows}, None

    try:
        if kind == 'transcript':
            result = media.member_transcript(fid, byte_range, grant['access'])
            recheck_transcript(store, target, key, row, rid)
        else:
            result = media.get_media({'audio_file':fid},kind,byte_range,member_token=grant['access'])
    except HTTPException as exc:
        store._atomic(state_key, lambda current: remember(current, exc.status_code))
        raise
    if outcome in (store.get(state_key) or {}).get('rows',{}).get(key,{}):
        store._atomic(state_key, lambda current: remember(current, None))
    return result, (target, key, row, rid)
