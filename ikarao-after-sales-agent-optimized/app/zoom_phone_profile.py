"""On-demand, source-scoped projections. No writes to messages, drafts or customer directories."""
import hashlib
import json
import os
import time
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import zoom_phone_fields as recognition
from app import company_device_lookup as devices
from app import zoom_call_summary, zoom_phone, zoom_personal_media

ENGINE = 'channel-fields-v2'


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)
    fields: dict[str,str]


def apply_edit(store, key, edit):
    if edit is None:
        return
    values = {k:v.strip() for k,v in edit.fields.items()}
    if not values or values.keys()-recognition.FIELDS or any(len(v)>(254 if k=='email' else 200) or any(ord(c)<32 for c in v) for k,v in values.items()):
        raise HTTPException(422,'资料字段或长度无效。')
    if values.get('email') and not recognition.EMAIL.fullmatch(values['email']):
        raise HTTPException(422,'请输入完整邮箱地址。')
    def update(old):
        old = old or {}
        if old.get('revision',0)!=edit.revision:
            raise HTTPException(409,'资料已被修改，请重新读取。')
        manual = {**old.get('manual',{}),**values}
        return dict(kind='channel-profile',revision=edit.revision+1,manual=manual),None
    store._atomic(key,update)


def cached(store,key,marker,eligible,compute,*,ttl=86400*365):
    """Claim bounded work per immutable evidence version, and recheck source on completion."""
    existing=store.get(key)
    cache=(existing or {}).get('recognition_cache',{})
    if existing and eligible(existing) and cache.get('marker')==marker and cache['until']>time.time():
        return cache.get('facts',[]),cache.get('complete',False)
    owner=uuid.uuid4().hex
    def claim(old):
        if not old or not eligible(old):
            return None,([],False)
        cache=old.get('recognition_cache',{})
        if cache.get('marker')==marker and cache['until']>time.time():
            return None,(cache.get('facts',[]),cache.get('complete',False))
        return {**old,'recognition_cache':dict(marker=marker,owner=owner,until=time.time()+180)},None
    hit=store._atomic(key,claim)
    if hit is not None:
        return hit
    try:
        facts,complete=compute()
    except HTTPException:
        facts,complete=[],False
    def finish(old):
        if not old or not eligible(old) or old.get('recognition_cache',{}).get('owner')!=owner:
            return None,([],False)
        cache=dict(marker=marker,until=time.time()+(ttl if complete else 120),facts=facts,complete=complete)
        return {**old,'recognition_cache':cache},(facts,complete)
    return store._atomic(key,finish)


def box_scope(request,cfg):
    from app import mailboxes,review_routes
    uid=request.state.actor['id']
    with mailboxes.init().connection() as db:
        role=mailboxes.check_actor(db,uid,mailboxes.digest(request.cookies.get(review_routes.COOKIE,'')),require_session=True)
        for bid in cfg['mailbox_ids']:
            try:
                box=mailboxes.load(db,bid)
                mailboxes.check(box,None,uid,role)
                return [bid,box['revision']]
            except HTTPException:
                continue
    return None


def activation(store, key, serial, request, *, cached_only=False):
    if not recognition.usable_serial(serial):
        return devices.result('unavailable','no_confirmed_serial')
    try:
        cfg=devices.configuration()
    except (TypeError,ValueError):
        cfg=None
    if not cfg or cfg['environment']!='production':
        return devices.result('unconfigured')
    scope=box_scope(request,cfg)
    if not scope:
        return devices.result('unavailable','mailbox_not_enabled')
    identity=devices.lookup_service_auth.cache_identity(os.getenv(devices.credential_name('production')),'COMPANY_SN_PRODUCTION')
    marker=hashlib.sha256(json.dumps([cfg,scope,identity,serial],sort_keys=True).encode()).hexdigest()
    cache_key='channel-activation:'+key
    if cached_only:
        cache = (store.get(cache_key) or {}).get('recognition_cache', {})
        rows = cache.get('facts') if cache.get('marker') == marker and cache.get('until', 0) > time.time() else None
        return rows[0] if rows else devices.result('unavailable', 'no_saved_activation')
    store._atomic(cache_key,lambda old:(None if old else {'kind':'channel-activation'},None))
    def fetch():
        row=devices.fetch(cfg,serial)
        return [devices.result(row['status'],row.get('reason',''),first_activated_at=row.get('first_activated_at'))],row['status'] in ('found','not_found','conflict')
    rows,_=cached(store,cache_key,marker,lambda old:True,fetch,ttl=300)
    if box_scope(request,cfg)!=scope:
        return devices.result('unavailable','mailbox_not_enabled')
    return rows[0] if rows else devices.result('pending')


def profile(store,key,facts,status,edit,request,check,refresh,*,cached_only=False):
    check()
    apply_edit(store,key,edit)
    def snapshot(facts):
        saved=store.get(key) or {}
        fields,sources,ambiguous=recognition.summarize(facts,saved.get('manual',{}))
        return dict(revision=saved.get('revision',0),fields=fields,sources=sources,ambiguous_fields=ambiguous,email_candidates=recognition.email_candidates(facts))
    data=snapshot(facts)
    serial=data['fields'].get('serial_number')
    value=activation(store,key,serial,request,cached_only=cached_only)
    check()
    if serial:
        facts,status=refresh()
    data=snapshot(facts)
    if data['fields'].get('serial_number')!=serial:
        value=devices.result('pending')
    return dict(**data,status=status,activation=value)


def call_profile(request,key,edit=None):
    from app.main import base_operations
    store=base_operations()
    cached_only = zoom_call_summary.enabled() and zoom_call_summary.target_802() is not None
    def check():
        return zoom_phone.authorized_record(key,request.state.actor)
    def collect():
        rec=check()
        facts=[]
        excluded={recognition.number_key(rec.get('callee_number','')), os.getenv('ZOOM_PHONE_EXTENSION','')}
        caller=recognition.phone(rec.get('caller_number'))
        if caller and recognition.number_key(caller) not in excluded:
            facts.append(dict(field='phone',value=caller,method='zoom_caller',source_id=key))
        fid=rec.get('transcript_file')
        if not fid:
            return facts,'pending'
        # The recording key also serves manual follow-up and caller ID. Only
        # independently authorized member text may contribute transcript facts.
        try:
            if cached_only:
                media = zoom_call_summary.cached_transcript(key, request.state.actor, recording_id=rec['recording_id'])
                if media['state'] != 'ready':
                    return facts, 'partial'
            else:
                media=zoom_personal_media.read(key,request.state.actor,'transcript',None,
                                              recording_id=rec['recording_id'])
        except HTTPException:
            return facts,'partial'
        text=media.get('recognition_text') or media['text']
        rows=recognition.extract(text,'zoom_transcript',key,excluded)
        facts.extend(r for r in rows if r['field']!='phone' or not caller)
        return facts,'ready'
    facts,status=collect()
    return profile(store,'call-profile:'+key,facts,status,edit,request,check,collect,cached_only=cached_only and edit is None)
