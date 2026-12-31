"""Human workbench extensions. No schedules or model tools may send email."""
from __future__ import annotations
import asyncio
import base64
import errno
import mimetypes
import os
import re
import secrets
from app.storage_budget import disk_state, setting
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import review_routes as review
from app.workbench_features import FeatureStore, FeatureConflict, MAX_UPLOAD, LINK_SECONDS, extract_candidates

router=APIRouter(prefix='/review',dependencies=[Depends(review.access)],tags=['工作台扩展'])
public=APIRouter(prefix='/review/public')
tasks=set()



def store():
    return FeatureStore(Path(review.archive().path).with_name('workbench-features.db'),review.services().get_settings().support_email)


def personal_store():
    # Preserve each person's pre-existing preferences across inboxes.
    return FeatureStore(Path(review.archive().path).with_name('workbench-features.db'),review.services().base_settings().support_email)


def actor(request):return request.state.actor['id']


def conflict(function,*args):
    try:return function(*args)
    except FeatureConflict as exc:raise HTTPException(409,detail=str(exc)) from None


class WorkingText(BaseModel):
    """An incomplete editor buffer cannot yet be represented by a valid Gmail draft."""
    edit_id:uuid.UUID
    previous:uuid.UUID|None=None
    body:str=Field(max_length=200000)
    to:str=Field(default='',max_length=5120)
    cc:str=Field(default='',max_length=5120)
    bcc:str=Field(default='',max_length=5120)
    subject:str=Field(default='',max_length=500)
    draft_id:str=Field(default='',max_length=256)
    thread_id:str=Field(default='',max_length=256)
    message_id:str=Field(default='',max_length=256)
    tracking:bool|None=None
    upload_ids:list[str]=Field(default_factory=list,max_length=20)


def working_text_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS working_text(
        mailbox TEXT, actor TEXT, slot TEXT, edit TEXT, value TEXT,
        PRIMARY KEY(mailbox,actor,slot))""")


@router.put('/working-text/{slot}')
def save_working_text(slot:uuid.UUID,payload:WorkingText,request:Request):
    s=store()
    identity=(s.mailbox,actor(request),str(slot))
    with s.db() as db:
        working_text_db(db)
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT edit FROM working_text WHERE mailbox=? AND actor=? AND slot=?',identity).fetchone()
        current=row[0] if row else None
        if current!=str(payload.edit_id):
            if current!=(str(payload.previous) if payload.previous else None):
                raise HTTPException(409,detail='工作台草稿已有其他修改，请核对。')
            db.execute('INSERT OR REPLACE INTO working_text VALUES (?,?,?,?,?)',
                       (*identity,str(payload.edit_id),payload.model_dump_json(exclude={'previous'})))
    return {'edit_id':payload.edit_id}


@router.get('/working-text/{slot}')
def load_working_text(slot:uuid.UUID,request:Request):
    s=store()
    with s.db() as db:
        working_text_db(db)
        row=db.execute('SELECT value FROM working_text WHERE mailbox=? AND actor=? AND slot=?',
                       (s.mailbox,actor(request),str(slot))).fetchone()
    if not row:raise HTTPException(404,detail='无对应的工作台草稿。')
    return WorkingText.model_validate_json(row[0])


@router.delete('/working-text/{slot}')
def clear_working_text(slot:uuid.UUID,edit:uuid.UUID,request:Request):
    s=store()
    with s.db() as db:
        working_text_db(db)
        removed=db.execute('DELETE FROM working_text WHERE mailbox=? AND actor=? AND slot=? AND edit=?',
                           (s.mailbox,actor(request),str(slot),str(edit))).rowcount
    return {'removed':bool(removed)}


class SettingsEdit(BaseModel):
    revision:int=Field(ge=0)
    scope:str=Field(pattern='^(personal|company)$')
    signature:str|None=Field(default=None,max_length=1200)
    section:Literal['signature','tracking'] | None = None
    tracking_default:bool=True


@router.get('/settings')
async def settings(request:Request):
    s=store()
    def tracking_settings(uid):
        return {k:v for k,v in s.settings(uid).items() if k in ('revision','tracking_default')}
    from app.workbench_compose import signature_fields
    prefs=personal_store().settings(actor(request))
    personal={k:v for k,v in prefs.items() if k in ('revision','tracking_default')}
    return {'personal':{**personal,**signature_fields(prefs)},'company':tracking_settings('*')}


@router.delete('/send-previews/{token}')
async def discard_send_preview(token:str,request:Request):
    await asyncio.to_thread(store().discard_preview,token,actor(request))
    return {'discarded':True}


async def note_supplement(thread_id,view,did):
    from app.mail_sync import store as mirror
    parent=(view.get('turns') or [{}])[-1].get('id')
    try:await asyncio.to_thread(mirror().note_supplement,thread_id,parent,did)
    except Exception:
        # A mirror failure after Gmail accepted the write must not cause a retry.
        review.logger.warning('Supplement summary deferred to mailbox sync')


@router.post('/threads/{thread_id}/supplement')
async def supplement(thread_id:str,payload:review.AutoDraftConsent):
    if not thread_id.strip() or len(thread_id)>128:raise HTTPException(422,detail='无效邮件线程。')
    review.services().require_gmail()
    async with review.writer(),review.services().draft_create_lock(thread_id):
        view=await review.gmail('read_review_thread',thread_id)
        if not view.get('turns') or not view['turns'][-1].get('is_support'):
            raise HTTPException(409,detail='客户已有新来信，请到未回复页面处理。')
        known=store().supplement(thread_id,view['thread_revision']);value=None
        if known:
            try:value=await review.gmail('read_review_draft',known)
            except HTTPException as exc:
                if exc.status_code!=404:raise
            if value and (value.get('id')!=known or value.get('thread_id')!=thread_id or value.get('stale')
                    or value.get('parent_rfc_id',view.get('latest_rfc_id'))!=view.get('latest_rfc_id')
                    or value['thread_revision']!=view['thread_revision']):
                raise HTTPException(409,detail='补充草稿归属或版本发生变化，请刷新。')
        if value is None:value=await review.gmail('prepare_manual_supplement',thread_id)
        store().supplement(thread_id,value['thread_revision'],value['id'])
        await note_supplement(thread_id,view,value['id'])
    return {'draft':await review.draft_details(value)}


class OpenManual(review.AutoDraftConsent):
    message_id:str=Field(min_length=1,max_length=256)


class MessageDisposition(BaseModel):
    action:str=Field(pattern='^(no_reply|undo)$')
    revision:int|None=Field(default=None,ge=0)


@router.put('/threads/{thread_id}/messages/{message_id}/disposition')
async def change_disposition(thread_id:str,message_id:str,payload:MessageDisposition,request:Request):
    from app import mail_disposition
    from app.mail_sync import store as mail_store
    from app.customer_profiles import _customer_email
    if not thread_id.strip() or not message_id.strip() or max(len(thread_id),len(message_id))>128:
        raise HTTPException(422,detail='无效邮件标识。')
    archive=mail_store()
    active=payload.action=='no_reply'
    main=review.services()
    async with main.draft_create_lock(thread_id):
        view={'thread_id':thread_id}
        if active:
            from app.selected_inbound import pending_selection, conflict
            local = await asyncio.to_thread(archive.get, thread_id, include_state=True)
            live = await review.gmail('read_review_thread', thread_id) or {}
            live_has_message_ids = live.get('latest_customer_message_id') or any(
                turn.get('id') for turn in (live.get('turns') or [])
            )
            # Legacy offline fixtures omit message IDs from the Gmail turns.
            view = live if live_has_message_ids else (local or live)
            view=pending_selection(view,archive.mailbox,thread_id,message_id)
            if not _customer_email(view['selected_message'],archive.mailbox):
                raise conflict('not_replyable')
        try:
            result=await asyncio.to_thread(mail_disposition.set_status,archive,view,message_id,active,request.state.actor,payload.revision)
        except ValueError as ex:
            raise HTTPException(409,detail=str(ex)) from None
        if active:
            await asyncio.to_thread(main.get_operations().skip_selected_jobs,archive.mailbox,thread_id,message_id)
    review.invalidate_review_cache()
    return {'disposition':result}


@router.get('/threads/{thread_id}/dispositions')
async def dispositions(thread_id:str):
    from app.mail_sync import store as mail_store
    from app.mail_disposition import audit
    return {'events':await asyncio.to_thread(audit,mail_store(),thread_id)}


@router.post('/threads/{thread_id}/manual-draft')
async def manual_draft(thread_id:str,payload:OpenManual):
    from app.customer_profiles import _customer_email
    main=review.services()
    async with main.draft_create_lock(thread_id):
        view=await review.gmail('read_review_thread',thread_id)
        latest=(view.get('turns') or [{}])[-1]
        from app.email_parser import thread_notice
        from app.mail_disposition import active
        if await asyncio.to_thread(active,thread_id,payload.message_id):
            raise HTTPException(409,detail='本封来信已标为不回复，请先撤销处置。')
        if thread_notice(view):raise HTTPException(409,detail='该邮件是平台自动通知。')
        if latest.get('id')!=payload.message_id or not _customer_email(latest,main.get_settings().support_email):
            raise HTTPException(409,detail='来信已变化，请刷新后再处理。')
        existing=await review.gmail('find_workbench_draft',thread_id,view['latest_rfc_id'])
        value=existing or await review.gmail('prepare_manual_reply',thread_id,payload.message_id)
    return {'draft':await review.draft_details(value),'existing':bool(existing)}


class AttachmentRetry(review.AutoDraftConsent):
    message_id:str|None=Field(default=None,min_length=1)
    index:int|None=Field(default=None,ge=0)
    cache_only:bool=False


@router.post('/threads/{thread_id}/retry-attachments')
async def retry_attachments(thread_id:str,payload:AttachmentRetry):
    from app.document_reading import enrich, repair_cached_photo
    from app.customer_profiles import scoped_view
    if payload.index is not None and payload.message_id is None:
        raise HTTPException(422,detail='指定附件序号时需要提供邮件标识。')
    if payload.cache_only and (payload.index is None or payload.message_id is None):
        raise HTTPException(422,detail='仅用已存原图时需要指定邮件及附件序号。')
    view,email=await customer_view(thread_id,include_readings=False,stored_only=payload.cache_only)
    turns=scoped_view(view,email,store().mailbox)['turns']
    files=[{**a,'message_id':t['id'],'index':i}
           for t in turns if payload.message_id is None or t['id']==payload.message_id
           for i,a in enumerate(t.get('attachments',[])) if payload.index is None or i==payload.index]
    if payload.message_id is not None and not files:
        raise HTTPException(404,detail='未找到该客户来信中的附件。')
    if payload.cache_only:
        readings=await asyncio.to_thread(repair_cached_photo,view,turns,files[0])
    else:
        value=await enrich({**view,'turns':turns,'attachments':files,'refresh_image_readings':True})
        readings=value['attachment_readings']
    return {'attachment_readings':[{k:v for k,v in row.items() if k!='text'} for row in readings]}


@router.put('/settings')
async def edit_settings(payload:SettingsEdit,request:Request):
    if payload.scope=='company':review.administrator(request)
    s=store() if payload.scope=='company' else personal_store()
    uid='*' if payload.scope=='company' else actor(request)
    if payload.section=='signature':
        if payload.scope!='personal' or payload.signature is None or '\x00' in payload.signature:
            raise HTTPException(422,detail='请提供个人签名原文。')
        prefs=s.settings(uid)
        prefs.pop('revision')
        conflict(s.put_settings,uid,{**prefs,'signature_text':payload.signature},payload.revision)
        s.audit(uid,'personal_signature',uid)
        return await settings(request)
    previous=s.settings(uid)
    if previous.pop('revision')!=payload.revision:
        raise HTTPException(409,detail='内容已由其他同事修改，请重新打开后保存。')
    if 'tracking_default' not in payload.model_fields_set:
        return await settings(request)
    previous['tracking_default']=payload.tracking_default
    conflict(s.put_settings,uid,previous,payload.revision)
    s.audit(actor(request),'tracking_settings',uid)
    return await settings(request)


@router.get('/colleagues')
async def colleagues():
    return {'users':[{k:u[k] for k in ('id','name','active')} for u in review.users().users() if u['active']]}


class Presence(BaseModel):
    release:bool=False


@router.put('/threads/{thread_id}/messages/{message_id}/presence')
async def presence(thread_id:str,message_id:str,payload:Presence,request:Request):
    import hashlib
    main=review.services()
    ops=main.get_operations()
    if not thread_id or not message_id or max(len(thread_id),len(message_id))>128:
        raise HTTPException(422,detail='无效邮件标识。')
    key='presence:'+hashlib.sha256(('\0'.join((main.get_settings().support_email,thread_id,message_id))).encode()).hexdigest()
    uid=actor(request)
    def update(old):
        now=time.time()
        if old and old['expires_at']>now and old['owner']!=uid:
            return None,dict(busy=True,expires_at=old['expires_at'])
        expiry=0 if payload.release else now+90
        return dict(kind='presence',owner=uid,expires_at=expiry),dict(busy=False,expires_at=expiry)
    return await asyncio.to_thread(ops._atomic,key,update)


def staged(s,draft_id,uid):
    items=[]
    for r in s.upload_rows(draft_id):
        if r['attached'] or r['active'] or r['actor']!=uid or not (s.folder/r['id']).is_file():continue
        try:mode=s.upload_plan(draft_id,[r['id']],uid,'')[0]['mode']
        except FeatureConflict:continue
        items.append({**{k:r[k] for k in ('id','filename','mime','size')},'mode':mode})
    return items


@router.get('/drafts/{draft_id}/staged-uploads')
async def staged_uploads(draft_id:str,request:Request):
    return {'items':await asyncio.to_thread(staged,store(),draft_id,actor(request))}


def delete_private_file(s,row):
    with s.db() as db:
        deleted=db.execute('DELETE FROM uploads WHERE mailbox=? AND draft_id=? AND id=? AND actor=? AND attached=0 AND active=0',
                           (s.mailbox,row['draft_id'],row['id'],row['actor'])).rowcount
    if deleted:(s.folder/row['id']).unlink(missing_ok=True)
    return bool(deleted)


def draft_composer(draft_id,view,uid):
    s=store();prefs=personal_store().settings(uid)
    saved_ids=set(view.get('managed_upload_ids',[]))
    # Merely opening a draft never restores abandoned, unsaved uploads.
    rows=[r for r in s.uploads(draft_id,uid) if r['id'] in saved_ids]
    return {'uploads':rows,'staged_uploads':staged(s,draft_id,uid),
            'tracking':view.get('tracking_enabled',False) if view.get('composer_saved') else prefs.get('tracking_default',s.settings('*').get('tracking_default',True)),
            'tracking_status':s.tracking_status(draft_id)}


@router.get('/drafts/{draft_id}/composer')
async def composer(draft_id:str,request:Request):
    view=await review.gmail('read_review_draft',draft_id)
    return await asyncio.to_thread(draft_composer,draft_id,view,actor(request))


async def sweep_staged(s=None,limit=100):
    s=s or await asyncio.to_thread(store)
    removed=0
    for row in await asyncio.to_thread(s.stale_uploads,limit):
        try:
            async with review.services().draft_create_lock(row['draft_id'],phase='uploads',wait_seconds=0):
                removed+=int(await asyncio.to_thread(s.expire_upload,row))
        except HTTPException as exc:
            if exc.status_code!=409:raise
    return removed


def check_upload_space(folder,incoming=0):
    if not disk_state(folder,incoming)['upload_allowed']:
        raise HTTPException(507,detail='服务器存储不足，暂不能上传。')


@router.post('/drafts/{draft_id}/uploads')
async def upload(draft_id:str,request:Request,filename:str=Query(min_length=1,max_length=180)):
    if len(draft_id)>128:raise HTTPException(422,detail='无效草稿。')
    await review.gmail('read_review_draft',draft_id)
    s=store();uid=actor(request)
    upload_key=request.headers.get('x-upload-request')
    if upload_key is not None:
        try:upload_key=str(uuid.UUID(upload_key))
        except ValueError:raise HTTPException(422,detail='附件标识无效。') from None
    def replay(db):
        if not upload_key:return None
        db.execute("""CREATE TABLE IF NOT EXISTS upload_requests(
            mailbox TEXT, draft TEXT, actor TEXT, request_id TEXT, upload TEXT,
            PRIMARY KEY(mailbox,draft,actor,request_id))""")
        row=db.execute("""SELECT u.id,u.filename,u.mime,u.size,u.attached FROM upload_requests r
            JOIN uploads u ON u.id=r.upload AND u.mailbox=r.mailbox AND u.actor=r.actor AND u.draft_id=r.draft
            WHERE r.mailbox=? AND r.draft=? AND r.actor=? AND r.request_id=?""",
            (s.mailbox,draft_id,uid,upload_key)).fetchone()
        return dict(row) if row else None
    with s.db() as db:
        prior=replay(db)
        if prior:return prior
    name=re.sub(r'[\x00-\x1f\x7f/\\]','_',filename).strip() or 'attachment'
    ext=Path(name).suffix.lower()
    allowed={'.jpg','.jpeg','.png','.webp','.gif','.pdf','.xlsx','.xls','.csv','.txt','.mp4','.mov','.webm','.exe','.msi','.dmg','.apk','.zip'}
    if ext not in allowed:raise HTTPException(422,detail='暂不支持这种文件格式。')
    await sweep_staged(s,limit=10)
    with s.db() as db:
        usage=db.execute('SELECT COALESCE(SUM(size),0),COUNT(*) FROM uploads WHERE mailbox=? AND draft_id=? AND (attached=1 OR actor=?)',
                         (s.mailbox,draft_id,uid)).fetchone()
    if usage[1]>=20:raise HTTPException(413,detail='每封最多 20 个附件。')
    check_upload_space(s.folder)
    identifier=uuid.uuid4().hex;path=s.folder/identifier;size=0
    committed=False
    try:
        with path.open('xb') as file:
            os.chmod(path,0o600)
            async for chunk in request.stream():
                size+=len(chunk)
                if size+usage[0]>MAX_UPLOAD:raise HTTPException(413,detail='每封上传文件合计最多 50 MB。')
                check_upload_space(s.folder,len(chunk))
                file.write(chunk)
        if not size:raise HTTPException(422,detail='文件为空。')
        mime=mimetypes.guess_type(name)[0] or 'application/octet-stream'
        from app.mailboxes import recheck
        # Register the upload under the same fence used by preview and send.
        async with review.services().draft_create_lock(draft_id,phase='uploads',wait_seconds=0):
            await asyncio.to_thread(recheck)
            with s.db() as db:
                db.execute('BEGIN IMMEDIATE')
                prior=replay(db)
                if prior:
                    path.unlink(missing_ok=True)
                    return prior
                usage=db.execute('SELECT COALESCE(SUM(size),0),COUNT(*) FROM uploads WHERE mailbox=? AND draft_id=? AND (attached=1 OR actor=?)',
                                 (s.mailbox,draft_id,uid)).fetchone()
                if usage[0]+size>MAX_UPLOAD or usage[1]>=20:raise HTTPException(413,detail='附件合计超过 50 MB 或 20 个。')
                check_upload_space(s.folder)
                if db.execute('SELECT COALESCE(SUM(size),0) FROM uploads').fetchone()[0]+size > setting('MAIL_UPLOAD_MAX_BYTES',10*1024**3):
                    raise HTTPException(507,detail='附件存储配额已满，请联系管理员。')
                db.execute('INSERT INTO uploads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           (identifier,s.mailbox,draft_id,uid,name,mime,size,secrets.token_urlsafe(32),time.time(),0,0,time.time()+LINK_SECONDS))
                if upload_key:
                    db.execute('INSERT OR REPLACE INTO upload_requests VALUES (?,?,?,?,?)',
                               (s.mailbox,draft_id,uid,upload_key,identifier))
            committed=True
    except BaseException as exc:
        if not committed:
            path.unlink(missing_ok=True)
        if isinstance(exc,OSError) and exc.errno in (errno.ENOSPC,errno.EDQUOT):
            raise HTTPException(507,detail='服务器存储不足，暂不能上传。') from None
        raise
    return {'id':identifier,'filename':name,'mime':mime,'size':size,'attached':False}


def owned_file(identifier,request):
    s=store();row=s.file(identifier)
    if not row or not (row['attached'] or row['actor']==actor(request)):
        raise HTTPException(404,detail='附件不存在。')
    if not (s.folder/row['id']).is_file():raise HTTPException(404,detail='附件文件不存在。')
    return s,row


@router.get('/uploads/{identifier}/preview')
async def upload_preview(identifier:str,request:Request,page:int|None=Query(None,ge=0)):
    s,row=owned_file(identifier,request)
    if row['mime'].startswith('video/'):
        return {'kind':'video','filename':row['filename'],'url':'/review/uploads/'+row['id']+'/video'}
    if Path(row['filename']).suffix.lower() in {'.exe','.msi','.dmg','.apk','.zip'}:
        return {'kind':'text','filename':row['filename'],'text':'安装包或压缩文件仅供下载，不执行、不在页面内打开。发送时会提供下载链接。'}
    from app.document_reading import preview,DocumentError
    try:value=await asyncio.to_thread(preview,(s.folder/row['id']).read_bytes(),row['filename'],row['mime'],page)
    except DocumentError as exc:raise HTTPException(409,detail=str(exc)) from None
    except Exception:raise HTTPException(422,detail='无法预览，请检查文件格式。') from None
    if isinstance(value,bytes):return Response(value,media_type='image/png',headers={'Cache-Control':'no-store'})
    if value.get('kind')=='image':value['kind']='raster'
    return value


@router.get('/uploads/{identifier}/video')
async def video(identifier:str,request:Request):
    s,row=owned_file(identifier,request)
    if row['mime'] not in {'video/mp4','video/quicktime','video/webm'}:raise HTTPException(422,detail='不支持的视频格式。')
    return FileResponse(s.folder/row['id'],media_type=row['mime'],headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.get('/uploads/{identifier}')
async def private_file(identifier:str,request:Request):
    s,row=owned_file(identifier,request)
    return download(s,row)


@router.delete('/uploads/{identifier}')
async def discard_staged_file(identifier:str,request:Request):
    s,row=owned_file(identifier,request)
    # Saved attachments remain until an explicit draft save removes them.
    if row['attached'] or row['active']:return {'removed':False}
    if row['actor']!=actor(request):raise HTTPException(403)
    async with review.services().draft_create_lock(row['draft_id'],phase='uploads',wait_seconds=0):
        return {'removed':await asyncio.to_thread(delete_private_file,s,row)}


def download(s,row):
    return FileResponse(s.folder/row['id'],filename=row['filename'],media_type='application/octet-stream',
                        headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
                                 'Content-Security-Policy':"default-src 'none'; sandbox"})


@public.get('/files/{token}',include_in_schema=False)
async def public_file(token:str):
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}',token):raise HTTPException(404)
    s=store();row=s.public_file(token)
    if not row or not (s.folder/row['id']).is_file():raise HTTPException(404,detail='下载链接尚未生效或已到期，请联系发件人。')
    return download(s,row)


@public.get('/opens/{token}.gif',include_in_schema=False)
async def pixel(token:str,request:Request):
    if re.fullmatch(r'[A-Za-z0-9_-]{43}',token):
        # Logged-in staff preview must not count as a customer's open.
        session=await asyncio.to_thread(review.users().session,request.cookies.get(review.COOKIE,''))
        if not session:await asyncio.to_thread(store().open_event,token)
    return Response(base64.b64decode('R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'),media_type='image/gif',
                    headers={'Cache-Control':'no-store, no-cache, must-revalidate','Pragma':'no-cache','X-Content-Type-Options':'nosniff'})


def compose_options(payload,request,previous):
    s=store()
    original_size=sum(int(r.get('size',0)) for r in previous.get('attachments',[]) if not r.get('managed_id'))
    ids = payload.upload_ids if payload.upload_ids is not None else previous.get('managed_upload_ids',[])
    rows=conflict(s.upload_plan,previous['id'],ids,actor(request),str(request.base_url),original_size)
    links=[r for r in rows if r['mode']=='link']
    footer='Files (download links valid for 30 days):\n'+'\n'.join(r['filename']+': '+r['url'] for r in links) if links else ''
    pixel_url=''
    tracking = payload.tracking if payload.upload_ids is not None else previous.get('tracking_enabled',False)
    if tracking:
        token=s.track(previous['id'])['token']
        pixel_url=str(request.base_url).rstrip('/')+'/review/public/opens/'+token+'.gif'
    return s,{'footer':footer,'pixel':pixel_url,'uploads':[{**r,'path':str(s.folder/r['id'])} for r in rows]}


async def customer_view(thread_id,*,include_readings=True,stored_only=False):
    from app.mail_sync import store as mail_store
    from app.customer_history import identity
    mirror=mail_store()
    view=await asyncio.to_thread(mirror.get,thread_id)
    if view is None:
        if stored_only:
            raise HTTPException(404,detail='工作台尚未同步这封来信。')
        view=await review.fill_mirror(mirror,thread_id)

    from app.email_parser import thread_notice
    if thread_notice(view):
        raise HTTPException(409,detail='该邮件是平台自动通知，无客户咨询资料。')
    email=identity(view,review.services().get_settings().support_email)
    if not email:raise HTTPException(409,detail='无法确认客户邮箱，请核查真实发件人。')
    if not include_readings:
        return view,email
    # Repair the selected sender's image readings, using a bound part ID only on a local miss.
    from app.document_reading import ENGINE, profile_readings
    from app.customer_profiles import scoped_view
    archive=mirror
    if stored_only:
        readings=await asyncio.to_thread(archive.message_readings,thread_id,ENGINE)
        pending=False
    else:
        turns=scoped_view(view,email,archive.mailbox).get('turns',[])
        readings,pending=await profile_readings(archive,view,turns[-1] if turns else {})
    if pending:view={**view,'sn_reading_pending':True}
    if readings:
        view={**view,'attachment_readings':readings}
    return view,email


class InquiryEdit(BaseModel):
    revision:int=Field(ge=0)
    models:list[str]=Field(default_factory=list,max_length=8)


class CustomerEdit(BaseModel):
    revision:int=Field(ge=0)
    email:str=Field(min_length=3,max_length=254)
    fields:dict[str,str]=Field(default_factory=dict,max_length=12)
    purchases:list[dict[str,str]]=Field(default_factory=list,max_length=500)
    confirmed:bool=False
    inquiry:InquiryEdit|None=None
    inquiry_revision:int|None=Field(default=None,ge=0)


@router.get('/threads/{thread_id}/customer-profile')
async def customer(thread_id:str):
    from app import activation_pending, stored_mail
    from app.mail_sync import store as mail_store
    stored_only=stored_mail.enabled()
    view,email=await customer_view(thread_id,stored_only=stored_only)
    from app.customer_profiles import ingest,ingest_enriched,scoped_view
    from app.sn_device import attachment_facts
    if not stored_only:
        if view.get('attachment_readings'):
            await asyncio.to_thread(ingest_enriched,scoped_view(view,email,store().mailbox),store())
        else:
            await asyncio.to_thread(ingest,view,None,store())
    # All saved information is already in the profile. Historical backfill runs
    # once over the local mirror, never a full scan/download for every selection.
    scoped=scoped_view(view,email,store().mailbox)
    candidates=extract_candidates(scoped)
    for turn in scoped.get('turns',[]):
        candidates.extend(attachment_facts(scoped,turn.get('id'),include_uncertain=True))
    unique={(c['message_id'],c['field'],c['value'],c.get('purchase_order','')):c for c in candidates}
    from app.customer_erp import current,project_customer
    from app.erp_compact_profile import applied
    from app.customer_inquiry import product_summary, read, visible_photo_model
    from app.inquiry_resolution import resolve
    if stored_only:
        inquiry=await asyncio.to_thread(read,store(),thread_id,email,stored_only=True)
        turns=scoped.get('turns',[])
        mid=turns[-1].get('id') if turns else None
        if inquiry.get('latest_message_id')!=mid:
            inquiry={**inquiry,'models':[],'status':'unknown','resolution_status':'pending',
                     'latest_message_id':mid,'topic_start_message_id':mid,'relevant_facts':[],'source':{}}
        if turns:
            inquiry=visible_photo_model(view,turns[-1],inquiry)
    else:
        inquiry=await resolve(store(),view,email,review.services().get_settings())
    profile=store().customer(email)
    profile['product_summary'],profile['ambiguous_fields'],profile['product_summary_sources']=product_summary(view,email,inquiry,profile,store().mailbox,True)
    profile['summary_scope']='current_inquiry'
    if view.get('sn_reading_pending'):
        inquiry={**inquiry,'sn_reading_pending':True,'resolution_status':'pending'}
    if not inquiry.get('sn_manual') and 'serial_number' not in profile['product_summary']:
        unclear=next((c for c in candidates if c.get('field')=='serial_number' and
                      c.get('message_id')==inquiry.get('latest_message_id') and
                      c.get('reading_reliability')=='needs_review'),None)
        if unclear:
            profile['product_summary_sources']['serial_number']={k:v for k,v in unclear.items()
                if k in {'method','thread_id','message_id','reading_status','reading_reliability','attachment'}}
    from app.company_device_lookup import lookup,result as lookup_status
    from app.image_evidence import aggregate
    images=aggregate(view.get('attachment_readings',[]),{t.get('id') for t in scoped['turns']},thread_id)
    from app import shipment_channel
    options = {'stored_only':True} if stored_only else {}
    activation,shipment=await asyncio.gather(asyncio.to_thread(lookup,store(),view,email,**options),
        asyncio.to_thread(shipment_channel.lookup,store(),view,email,**options))
    lookup_changed=activation.get('reason')=='changed' or shipment.get('reason')=='changed'
    if lookup_changed and not stored_only:
        # A slow lookup must not revive a prior message or a concurrently cleared field.
        updated,current_email=await customer_view(thread_id,include_readings=False)
        latest_now=scoped_view(updated,current_email,store().mailbox).get('turns') or []
        if current_email!=email or not latest_now or latest_now[-1].get('id')!=inquiry.get('latest_message_id'):
            raise HTTPException(409, detail='来信已变化，请重新打开本工单。')
        view=updated
        from app.document_reading import ENGINE
        view={**view,'attachment_readings':mail_store().message_readings(thread_id,ENGINE)}
    erp=await current(view,stored_only=True) if stored_only else await current(view)
    fresh_profile,redacted=project_customer(store().customer(email),erp)
    if lookup_changed or redacted or fresh_profile['revision']!=profile['revision']:
        if not stored_only:
            from app.customer_inquiry import ensure
            inquiry=ensure(store(),view,email)
        profile=fresh_profile
        profile['product_summary'],profile['ambiguous_fields'],profile['product_summary_sources']=product_summary(view,email,inquiry,profile,store().mailbox,True)
        profile['summary_scope']='current_inquiry'
    else:
        profile={**fresh_profile,**{key:profile[key] for key in ('product_summary','ambiguous_fields','product_summary_sources','summary_scope')}}
    if shipment.get('serial_number') and (shipment['serial_number']!=profile['product_summary'].get('serial_number')
            or shipment.get('message_id')!=inquiry.get('latest_message_id')):
        shipment=shipment_channel.result('unavailable','changed')
    shipment_channel.supplement(profile,inquiry,thread_id,shipment)
    if stored_only:
        await asyncio.to_thread(applied,store(),view,email,inquiry,profile,profile['product_summary'],
                                profile['ambiguous_fields'],profile['product_summary_sources'])
    if (stored_only and activation.get('restored_subject_snapshot') and not lookup_changed
            and not profile['product_summary'].get('serial_number')
            and 'serial_number' not in profile['ambiguous_fields']
            and not inquiry.get('sn_manual')
            and activation.get('message_id')==inquiry.get('latest_message_id')):
        profile['product_summary']['serial_number']=activation['serial_number']
        profile['product_summary_sources']['serial_number']={
            'method':'stored_activation_binding','message_id':activation['message_id'],
            'thread_id':thread_id,'value':activation['serial_number']}
    if activation.get('serial_number') and (activation['serial_number']!=profile['product_summary'].get('serial_number')
            or activation.get('message_id')!=inquiry.get('latest_message_id')):
        activation=lookup_status('unavailable','changed')
    inquiry = {k:v for k,v in inquiry.items() if k!='form_sn_evidence'}
    response={'image_evidence':images,'shipment_channel':shipment,'activation':activation,'activation_queue':activation_pending.enabled(),'activation_open':stored_only,'phone_hit':None,'email':email,'profile':profile,'candidates':list(unique.values())[:100],'erp':erp,'inquiry':inquiry}
    # scoped_view has already verified each turn belongs to this customer.
    from app.email_parser import is_website_support_form
    latest = scoped['turns'][-1] if scoped['turns'] else {}
    sender = latest.get('sender') or latest.get('from','')
    if latest.get('id') and latest['id'] == inquiry.get('latest_message_id') and is_website_support_form({'from':sender,'subject':latest.get('subject','')}):
        response['form_sender'] = sender
    if stored_only:
        from app import mailboxes
        await asyncio.to_thread(mailboxes.recheck)
    return response


@router.api_route('/threads/{thread_id}/activation-status',methods=['GET','POST'])
async def pending_activation(thread_id:str,request:Request):
    from app import activation_pending, company_device_lookup, stored_mail
    from app.mail_sync import store as mail_store

    if not stored_mail.enabled():
        raise HTTPException(404,'激活时间后台查询暂未启用。')
    profiles,archive=store(),mail_store()
    try:
        payload=await request.json() if request.method=='POST' else request.query_params
    except ValueError:
        raise HTTPException(422,'打开来信的标识无效。') from None
    if hasattr(payload,'get') and ('open_id' in payload or 'message_id' in payload):
        from app import activation_foreground
        message,opened=payload.get('message_id'),payload.get('open_id')
        if (not isinstance(message,str) or not 1<=len(message)<=128 or
                not isinstance(opened,str) or not re.fullmatch(r'[a-f0-9-]{32,36}',opened)):
            raise HTTPException(422,'无法确认打开的客户来信。')
        return await activation_foreground.status(archive,profiles,thread_id,message,opened,start=request.method=='POST')
    if not activation_pending.enabled():
        raise HTTPException(404,'激活时间后台查询暂未启用。')
    view,email=await customer_view(thread_id,include_readings=False,stored_only=True)
    if request.method=='POST':
        queued=await asyncio.to_thread(activation_pending.schedule,archive,profiles,view,email,focus=True)
    else:
        queued=await asyncio.to_thread(activation_pending.waiting,archive,profiles,view,email)
    result=await asyncio.to_thread(company_device_lookup.lookup,profiles,view,email,stored_only=True)
    return {'activation':result,'waiting':queued}


class ERPRefresh(BaseModel):
    email:str=Field(min_length=3,max_length=254)


class ERPLink(ERPRefresh):
    revision:int=Field(ge=0)
    action:str=Field(pattern='^(confirm|reject)$')
    reason:str=Field(min_length=8,max_length=1000)


@router.post('/threads/{thread_id}/customer-profile/erp-refresh')
async def refresh_erp(thread_id:str,payload:ERPRefresh):
    view,email=await customer_view(thread_id)
    if email!=payload.email.strip().lower():raise HTTPException(409,detail='客户邮箱已变化，请重新打开资料。')
    from app.customer_erp import prepare
    return await prepare(view,force=True)


@router.put('/threads/{thread_id}/customer-profile/erp-links/{candidate_id}')
async def link_erp(thread_id:str,candidate_id:str,payload:ERPLink,request:Request):
    view,email=await customer_view(thread_id)
    if email!=payload.email.strip().lower():raise HTTPException(409,detail='客户邮箱已变化，请重新打开资料。')
    from app.customer_erp import store as erp_store,inputs,ERPConflict,public,merge_profile
    from app import main, erp_order_queue
    s=erp_store();_,scope,_,_,_=await asyncio.to_thread(inputs,view,s,all_orders=erp_order_queue.enabled(main.get_settings()))
    try:value=await asyncio.to_thread(s.decide,email,scope,candidate_id,payload.revision,payload.action,payload.reason,actor(request))
    except ERPConflict as exc:raise HTTPException(409,detail=str(exc)) from None
    if payload.action=='confirm':
        await asyncio.to_thread(merge_profile,email,value['orders'])
        from app import stored_mail
        from app.mail_sync import store as mail_store
        if stored_mail.enabled():
            await asyncio.to_thread(stored_mail.requeue_profile,mail_store(),thread_id)
        if erp_order_queue.enabled(main.get_settings()):
            await asyncio.to_thread(erp_order_queue.Queue(s).manually_requested,s,thread_id,stored_mail.revision(view))

    return public(value)


@router.put('/threads/{thread_id}/customer-profile')
async def put_customer(thread_id:str,payload:CustomerEdit,request:Request):
    view,email=await customer_view(thread_id)
    if payload.email.strip().lower()!=email:raise HTTPException(409,detail='线程客户邮箱已变化，请重新打开资料后修改。')
    if not payload.confirmed:raise HTTPException(422,detail='请确认客户资料后保存。')
    from app.customer_inquiry import ensure
    await asyncio.to_thread(ensure,store(),view,email)
    if set(payload.fields)&{'product','serial_number','channel','order_number'} and payload.inquiry is None and payload.inquiry_revision is None:
        raise HTTPException(422,detail='请先载入当前咨询资料，保存设备字段时需携带inquiry_revision。')
    if set(payload.fields)-{'name','phone','address','note','language','channel','product','serial_number','order_number'}:raise HTTPException(422,detail='客户字段无效。')
    if any(len(v)>2000 for v in payload.fields.values()) or any(set(p)-{'id','channel','order_number','serial_number','product','address'} or any(len(v)>500 for v in p.values()) for p in payload.purchases):
        raise HTTPException(422,detail='资料字段过长或无效。')
    from app import purchase_channels
    from app.customer_erp import current as current_erp,project_customer
    erp=await current_erp(view)
    s=store()
    current,protected=project_customer(s.customer(email),erp)
    visible={row['id'] for row in current['purchases']}
    submitted={row.get('id') for row in payload.purchases}
    if (submitted & protected)-visible:
        raise HTTPException(409,detail='订单资料权限已变化，请重新打开资料。')
    purchases=payload.purchases+[{'id':row_id} for row_id in sorted(protected-submitted)]
    if 'channel' in payload.fields or any('channel' in row for row in payload.purchases):
        prior_rows = {r['id']:r for r in current.get('purchases',[])}
        edits = [(payload.fields,current.get('fields',{})),
                 *((row,prior_rows.get(row.get('id'),{})) for row in payload.purchases)]
        for row,prior in edits:
            if 'channel' in row and row['channel']!=prior.get('channel',''):
                if not purchase_channels.valid_edit(row['channel']):
                    raise HTTPException(422,detail='购买渠道可选择 Amazon、Shopify、Walmart、线下，或留空。')
                row['channel'] = purchase_channels.categories(row['channel'])
    from app.customer_profiles import manual_save
    result=conflict(manual_save,s,email,payload.fields,purchases,payload.revision,request.state.actor['name'],thread_id,payload.inquiry.model_dump() if payload.inquiry else None,payload.inquiry_revision);s.audit(actor(request),'customer_confirmed',email)
    if payload.fields.get('order_number'):
        from app import stored_mail
        from app.mail_sync import store as mail_store
        if stored_mail.enabled():
            await asyncio.to_thread(stored_mail.requeue_profile,mail_store(),thread_id)

    from app.company_device_lookup import lookup
    from app import shipment_channel
    activation,shipment=await asyncio.gather(asyncio.to_thread(lookup,s,view,email),
        asyncio.to_thread(shipment_channel.lookup,s,view,email))
    result,_=project_customer(result,await current_erp(view))
    return {**result,'activation':activation,'shipment_channel':shipment}


@router.post('/threads/{thread_id}/customer-profile/extract')
async def extract_customer(thread_id:str):
    view,email=await customer_view(thread_id)
    from app.customer_profiles import scoped_view,ingest_enriched
    view=scoped_view(view,email,store().mailbox)
    attachments=[{**a,'message_id':t['id'],'index':i} for t in view.get('turns',[]) if not t.get('is_support')
                 for i,a in enumerate(t.get('attachments',[]))]
    from app.document_reading import enrich,DocumentError
    try:context=await enrich({**view,'attachments':attachments})
    except DocumentError as exc:raise HTTPException(409,detail=str(exc)) from None
    await asyncio.to_thread(ingest_enriched,context,store())
    derived={**view,'turns':[{**next(t for t in view['turns'] if t['id']==r['message_id']),
              'body':r.get('text',''),'profile_file':r['filename']} for r in context.get('attachment_readings',[]) if any(t['id']==r['message_id'] for t in view['turns'])]}
    candidates=extract_candidates(view)+extract_candidates(derived)
    from app.customer_erp import current,project_customer
    profile,_=project_customer(store().customer(email),await current(view))
    return {'candidates':candidates,'readings':context.get('attachment_readings',[]),'profile':profile}


class FollowupEdit(BaseModel):
    revision:int=Field(default=0,ge=0)
    due_at:float=Field(default=0,ge=0)
    assignee:str=Field(default='',max_length=100)
    note:str=Field(default='',max_length=2000)
    state:str=Field(default='scheduled',pattern='^(scheduled|done|cancelled)$')


@router.get('/followups')
async def followups():
    from app.mail_sync import store as mail_store
    rows=store().followups(mail_store())
    return {'threads':rows,'total':len(rows),'next_page_token':''}


@router.get('/threads/{thread_id}/followup')
async def get_followup(thread_id:str):return store().followup(thread_id)


@router.put('/threads/{thread_id}/followup')
async def put_followup(thread_id:str,payload:FollowupEdit,request:Request):
    view=await review.gmail('read_review_thread',thread_id)
    people=await colleagues()
    if payload.assignee not in {u['id'] for u in people['users']}|{actor(request)}:
        raise HTTPException(422,detail='请选择有效负责人。')
    if payload.state=='scheduled' and payload.due_at<time.time()-60:raise HTTPException(422,detail='请选择将来的跟进时间。')
    customers=[t for t in view.get('turns',[]) if not t.get('is_support') and t.get('role')!='support']
    value=payload.model_dump(exclude={'revision'});value.update(subject=view.get('subject',''),
        customer=customers[-1].get('sender','') if customers else '',
        customer_baseline=max((int(t.get('received_ms',0)) for t in customers),default=0),
        assignee_name=next((u['name'] for u in people['users'] if u['id']==payload.assignee),request.state.actor['name']))
    s=store();result=conflict(s.put_followup,thread_id,value,payload.revision);s.audit(actor(request),'followup_'+payload.state,thread_id)
    return result


async def stage(request,text):
    identifier=getattr(request.state,'rewrite_job',None)
    if identifier:await asyncio.to_thread(store().update_job,identifier,status='running',stage=text)


async def run_job(identifier,payload,actor_data,kind,target):
    request=SimpleNamespace(state=SimpleNamespace(actor=actor_data,rewrite_job=identifier))
    try:
        async with asyncio.timeout(660):
            if kind=='rewrite':result=await review.rewrite(target,payload,request)
            else:
                async with review.services().generation_slot('followup',target):
                    result=await generate_followup(target,request,payload.reply_language,store().job(identifier)['revision'])
        store().update_job(identifier,status='complete',stage='草稿已生成，等待人工确认',result=result)
    except BaseException as exc:
        detail=exc.detail if isinstance(exc,HTTPException) else review.services().safe_error(exc)
        text=detail if isinstance(detail,str) else detail.get('message','重新起草未完成，请重试。')
        store().update_job(identifier,status='failed',stage=text,error=text)


def launch_job(job,payload,actor_data,kind,target):
    task=asyncio.create_task(run_job(job['id'],payload,dict(actor_data),kind,target))
    tasks.add(task);task.add_done_callback(tasks.discard)


@router.post('/drafts/{draft_id}/rewrite-jobs')
async def rewrite_job(draft_id:str,payload:review.Rewrite,request:Request):
    review.services().require_llm();review.services().require_gmail()
    job,created=store().new_job(draft_id,payload.revision,actor(request),reply_language=payload.reply_language)
    if created:launch_job(job,payload,request.state.actor,'rewrite',draft_id)
    return {'id':job['id'],'status':job['status'],'stage':job['stage']}


@router.get('/rewrite-jobs/{identifier}')
async def job_status(identifier:str,request:Request=None):
    value=store().job(identifier)
    if not value or (request is not None and value.get('actor')!=actor(request)):raise HTTPException(404,detail='任务不存在。')
    return {k:v for k,v in value.items() if k not in {'boot','actor'}}


async def generate_followup(thread_id,request,requested_language='auto',expected_revision=None):
    await stage(request,'正在读取完整邮件线程')
    view=await review.gmail('read_review_thread',thread_id)
    if expected_revision and view['thread_revision']!=expected_revision:raise HTTPException(409,detail='会话已变化，请重新处理。')
    from app.customer_history import identity
    from app.email_parser import thread_notice
    if thread_notice(view):
        raise HTTPException(409,detail='该邮件是平台自动通知，无客户咨询资料。')
    email=identity(view,review.services().get_settings().support_email)
    if not email:raise HTTPException(409,detail='无法确认客户邮箱，未创建草稿。')
    if view.get('turns') and not view['turns'][-1].get('is_support'):
        raise HTTPException(409,detail='客户已有新回复，请到“未回复”处理。')
    if any(t.get('truncated') for t in view.get('turns',[])) or sum(len(t.get('body','')) for t in view.get('turns',[]))>160000:
        raise HTTPException(409,detail='完整线程超过处理上限，请人工核查；未截断后继续起草。')
    attachments=[{**a,'message_id':t['id'],'index':i} for t in view.get('turns',[]) if not t.get('is_support')
                 for i,a in enumerate(t.get('attachments',[]))]
    from app.reply_quality import target_language
    reply_language=target_language(view['turns'],requested_language)
    from app.document_reading import enrich_for_draft as enrich
    await stage(request,'正在读取附件与 OCR')
    context=await enrich({**view,'turns':[{**t,'role':'support' if t.get('is_support') else 'customer'} for t in view.get('turns',[])],
                         'attachments':attachments,'sender_email':email,'sender':email,'reply_language':reply_language,'requested_language':requested_language,
                         'followup_instruction':'Write a concise follow-up to our most recent support reply. Do not treat our own reply as a new customer request. Ask only about outstanding questions. Do not claim actions not backed by evidence.'})
    await stage(request,'模型正在生成跟进回复')
    result=await review.services().get_agent_runner().process_ticket(context)
    body=re.sub(r'^\s*\[INTERNAL NOTE:.*?\]\s*\n\s*---\s*\n','',result.get('draft_reply',''),count=1,flags=re.S)
    if result.get('processing_error') or review.draft_readiness_error(body,reply_language):
        raise HTTPException(502,detail='模型未生成完整跟进回复，未创建草稿。')
    async with review.writer(),review.services().draft_create_lock(thread_id):
        fresh=await review.gmail('read_review_thread',thread_id)
        if fresh['thread_revision']!=view['thread_revision']:raise HTTPException(409,detail='期间客户有新回复，请刷新后处理。')
        existing=await review.gmail('find_workbench_draft',thread_id,fresh['latest_rfc_id'])
        if existing:raise HTTPException(409,detail='该线程已有跟进草稿，请先处理现有草稿。')
        draft_id=await review.gmail('create_thread_draft_and_label',thread_id,email,fresh.get('subject',''),fresh['latest_rfc_id'],body,'AI-Draft-Ready',*([True] if any(r.get('status')!='read' for r in context.get('attachment_readings',[])) else []))
        value=await review.gmail('read_review_draft',draft_id)
        await note_supplement(thread_id,fresh,draft_id)
        await asyncio.to_thread(review.archive().save_thread,value)
        await asyncio.to_thread(review.archive().event,thread_id,draft_id,'generated',{**result,'actor':request.state.actor['username']})
    return {'draft':await review.draft_details(value)}


@router.post('/threads/{thread_id}/followup-draft')
async def followup_draft(thread_id:str,payload:review.AutoDraftConsent,request:Request):
    review.services().require_llm();review.services().require_gmail()
    if len(thread_id)>128:raise HTTPException(422)
    view=await review.gmail('read_review_thread',thread_id)
    s=store()
    identity=('followup:'+thread_id,view['thread_revision'],actor(request),'followup',payload.reply_language)
    job,created=s.new_job(*identity)
    if not created and job['status']=='complete':
        old=(job.get('result') or {}).get('draft') or {}
        did=old.get('id')
        if not did or old.get('thread_id')!=thread_id:
            raise HTTPException(409,detail='无法核对原跟进草稿，请检查当前对话。')
        try:
            fresh=await review.gmail('read_review_draft',did)
        except HTTPException as exc:
            if exc.status_code!=404:raise
            # Only this completed record is retired. The transactional dedupe
            # in new_job elects exactly one replacement creator across workers.
            s.retire_followup(job['id'],did)
            job,created=s.new_job(*identity)
        else:
            if (fresh.get('id')!=did or fresh.get('thread_id')!=thread_id or fresh.get('stale')
                    or not view.get('latest_rfc_id') or fresh.get('parent_rfc_id')!=view['latest_rfc_id']
                    or fresh.get('thread_revision')!=view['thread_revision']
                    or not (view.get('turns') or [{}])[-1].get('is_support')):
                raise HTTPException(409,detail='跟进草稿或父邮件已变化，请刷新。')
            current=await review.draft_details(fresh)
            if not s.refresh_followup(job['id'],did,current):
                raise HTTPException(409,detail='跟进草稿已发生变化。')
    if created:launch_job(job,payload,request.state.actor,'followup',thread_id)
    return {'id':job['id'],'status':job['status'],'stage':job['stage']}
