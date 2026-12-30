"""Authenticated human workbench. Sending is never exposed to model tools or jobs."""
from __future__ import annotations
import asyncio
import contextlib
import json
import logging
import time
import os
import re
import ssl
import uuid
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit, quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, model_validator

from app.review_archive import ReviewArchive, review_scores, score_message
from app.review_mail import ReviewConflict
from app.review_attachments import AttachmentError, IMAGE_TYPES
from app.reply_quality import review_quality, draft_readiness_error
from app.mail_display import with_display_fields, split_quoted_content
from app.workbench_users import UserStore, AccountError
from app.workbench_online_chat_routes import agent_online_chat_enabled, online_chat_summary
from app.workbench_page import render_workbench_html

logger = logging.getLogger('ikarao.review')
router = APIRouter()
COOKIE = 'ikarao_workbench'
_verified_readers = {}
_reader_generation = 0
from threading import Lock
_reader_lock = Lock()
_identity_reads = {}
_read_cache = {}

_selected_jobs = set()


async def _notify_chat_revocation(payload: dict) -> None:
    """Best-effort revocation notification to the standalone chat service.

    Deployment-off (the default) performs zero network work. Any failure or
    timeout is swallowed so existing workbench account operations never block.
    """
    if os.getenv('AGENT_ONLINE_CHAT_ENABLED', '').strip().lower() not in ('1', 'true', 'yes', 'on'):
        return
    base = (os.getenv('CHAT_API_INTERNAL_URL') or '').strip().rstrip('/')
    secret = (os.getenv('CHAT_SERVICE_SECRET') or '').strip()
    if not base or not secret:
        return
    user_id = payload.get('user_id')
    raw_sessions = [str(sid) for sid in (payload.get('session_ids') or []) if sid]
    if not raw_sessions and not user_id:
        return
    batches = [
        raw_sessions[i:i + 200] for i in range(0, len(raw_sessions), 200)
    ] or [[]]
    base_fields = {
        key: value
        for key, value in payload.items()
        if key not in ('session_ids',)
    }
    try:
        import httpx

        async def send():
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(1.5, connect=0.5), trust_env=False
            ) as client:
                for batch in batches:
                    body = {**base_fields, 'session_ids': batch}
                    response = await client.post(
                        base + '/internal/chat/revocations',
                        headers={'X-Chat-Service-Secret': secret},
                        json=body,
                    )
                    status_code = getattr(response, 'status_code', None)
                    if status_code != 200:
                        logger.warning(
                            'chat revocation notification returned HTTP %s (best-effort)',
                            status_code,
                        )

        await asyncio.wait_for(send(), timeout=1.5)
    except Exception:
        logger.warning('chat revocation notification failed (best-effort)', exc_info=False)

def start_selected_job(job_id):
    key=(asyncio.get_running_loop(),services().get_settings().support_email,job_id)
    if key in _job_runners:return
    # Jobs are durable. If local admissions are saturated, the priority worker
    # claims them without allocating one unbounded waiting coroutine per click.
    if len(_selected_jobs)>=24:
        services()._wake_worker.set()
        return
    async def run():
        try:
            await services().run_one_job(job_id)
        except Exception:
            from app.stability import alert
            alert('selected_job_deferred')
            services()._wake_worker.set()
    task=asyncio.create_task(run())
    _job_runners[key]=task
    task.add_done_callback(lambda _: _job_runners.pop(key,None))
    _selected_jobs.add(task)
    task.add_done_callback(_selected_jobs.discard)



def invalidate_review_cache():
    _read_cache.clear()


def services():
    from app import main
    return main


def archive() -> ReviewArchive:
    s = services().get_settings()
    if s.state_backend != 'sqlite':
        raise HTTPException(503, detail='当前历史工作台使用本机持久化数据库；云端部署前需配置独立持久化档案存储。')
    from app.mailboxes import current
    bound=current.get()
    return ReviewArchive(history_path(s.operations_db_path,bound.box['id'] if bound else 'default'),s.support_email)


def history_path(operations_path, mailbox_id):
    path = Path(os.getenv('REVIEW_DB_PATH') or Path(operations_path).with_name('review-history.db'))
    if mailbox_id != 'default':
        path=path.with_name('review-history-'+mailbox_id+'.db')
    return str(path)


def users() -> UserStore:
    s=services().base_settings()
    path=os.getenv('REVIEW_DB_PATH') or s.operations_db_path
    return UserStore(str(Path(path).with_name('workbench-users.db')))


def same_origin(request: Request, required: bool = False):
    origin = request.headers.get('origin')
    if (required and not origin) or (origin and origin.rstrip('/') != str(request.base_url).rstrip('/')):
        raise HTTPException(403, detail='请从当前工作台提交操作。')


async def access(request: Request, response: Response):
    path = request.url.path
    # The launcher can open the login page and initialize draft-only automation.
    launcher = request.method == 'POST' and path in ('/review/start-link', '/review/automation/initialize')
    require_session = not launcher
    actor = await asyncio.to_thread(lambda: users().session(request.cookies.get(COOKIE, '')))
    if not actor:
        if request.scope.get('endpoint') is generate:
            raise HTTPException(403, detail='请以有权处理此邮箱的工作台账号登录。')
        await services().require_secret(request.headers.get('x-cron-secret'))
        if require_session and await asyncio.to_thread(lambda: users().initialized()):
            raise HTTPException(403, detail='请以有效的工作台账号重新登录。')
        actor = {'id': 'operator', 'username': 'operator', 'name': '服务运维', 'role': 'admin', 'active': True}
    expected_actor = request.headers.get('x-workbench-actor')
    if expected_actor is not None and expected_actor != actor['id']:
        raise HTTPException(403, detail='登录账号已变化，原账号的草稿仍保存在本机。')
    request.state.actor = actor
    same_origin(request, required=request.method not in ('GET', 'HEAD') and actor['id'] != 'operator')
    response.headers['Cache-Control'] = 'no-store'
    from app import mailboxes
    account=(request.method=='GET' and (path=='/review/phone-sync' or path.startswith('/review/phone-sync/'))) or path.startswith(('/review/mailboxes','/review/users','/review/social/')) or path in {
        '/review/start-link','/review/password','/review/account','/review/account-audit','/review/sync-retry-all'}
    if request.method=='PUT' and path.startswith('/review/phone-sync/') and path.endswith('/recognition/profile'):
        account=True
    if path in ('/review/status','/review/profile') and 'x-mailbox-id' not in request.headers and 'mailbox_id' not in request.query_params:
        account=True
        try:
            bound=await asyncio.to_thread(mailboxes.select,request,actor,require_session=require_session)
        except HTTPException:
            bound=None
    else:
        try:
            bound=None if account else await asyncio.to_thread(mailboxes.select,request,actor,require_session=require_session)
        except HTTPException as exc:
            exc.headers={'X-Mailbox-State':'unavailable'}
            raise
    request.state.no_mailbox=bound is None
    ctx=mailboxes.current.set(bound)
    try:
        if not account and request.method not in ('GET','HEAD'):
            from app.stability import require_history
            await require_history()
        yield
    finally:
        mailboxes.current.reset(ctx)


@contextlib.asynccontextmanager
async def writer():
    main = services()
    async with main.resource_lease(['mailbox-work'],wait_seconds=0,ttl=90):
        yield


def expire_reader_identities():
    global _reader_generation
    with _reader_lock:
        _reader_generation += 1
        _verified_readers.clear()


async def reader_identity(main):
    """Share a read-only identity check for the same credential and mailbox."""
    from app import gmail_scheduler,mailboxes
    client=main.get_gmail_client()
    with _reader_lock:
        generation = _reader_generation
        key = client, main.get_settings().support_email, mailboxes.version(), generation
        if _verified_readers.get(key, 0) > time.monotonic():
            return {'emailAddress': key[1]}
    flight = asyncio.get_running_loop(), key
    task = _identity_reads.get(flight)
    if task is None:
        async def verify():
            try:
                profile = await main.verify_mailbox()
                with _reader_lock:
                    if generation==_reader_generation:
                        if len(_verified_readers)>=32:
                            _verified_readers.pop(min(_verified_readers,key=_verified_readers.get))
                        _verified_readers[key]=time.monotonic()+gmail_scheduler.setting('GMAIL_IDENTITY_TTL_SEC',300,300,600)
                return profile
            finally:
                _identity_reads.pop(flight, None)
        task = _identity_reads[flight] = asyncio.create_task(verify())
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    return await asyncio.shield(task)


async def gmail(method, *args, verify=True, **kwargs):
    main = services()
    try:
        # Only the read identity is cached. Drafts and thread revisions stay live.
        read_only = method in (
            'list_review_drafts', 'read_review_draft', 'read_review_draft_bundle',
            'read_review_draft_light', 'search_review_threads', 'read_review_thread',
            'get_profile', 'list_workbench_threads', 'find_workbench_draft',
            'read_workbench_attachment', 'read_archived_thread', 'search_customer_threads',
        )
        if verify:
            profile = await reader_identity(main) if read_only else await main.verify_mailbox()
            if method == 'get_profile':
                from app import mailboxes
                await asyncio.to_thread(mailboxes.recheck)
                return profile
        return await main.gmail_call(method, *args, **kwargs)
    except AttachmentError as exc:
        raise HTTPException(exc.status_code, detail=str(exc)) from None
    except ReviewConflict as exc:
        raise HTTPException(409, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        code = getattr(getattr(exc, 'resp', None), 'status', None)
        quota_reason=False
        if code==403:
            try:
                content=getattr(exc,'content',b'')
                errors=json.loads(content[:1000000]).get('error',{}).get('errors',[])
                quota_reason=any(e.get('reason') in {'rateLimitExceeded','userRateLimitExceeded','quotaExceeded'} for e in errors)
            except (ValueError,TypeError,AttributeError):pass
        if code==429 or (code==403 and (quota_reason or any(word in str(exc) for word in ('rateLimitExceeded','userRateLimitExceeded','quotaExceeded')))):
            from app import gmail_quota
            delay = await asyncio.to_thread(gmail_quota.remaining)
            raise HTTPException(429, detail='Gmail 暂时限流，请等待后核对操作结果。',
                                headers={'Retry-After': str(delay or gmail_quota.retry_after(exc) or 60),
                                         'X-Error-Code': 'GMAIL_RATE_LIMITED'}) from None
        if code == 404:
            raise HTTPException(404, detail='邮件或草稿已不存在，请刷新列表。',
                                headers={'X-Error-Code': 'GMAIL_NOT_FOUND'})
        safe = main.safe_error(exc)
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError)):
            header_code = 'GMAIL_CONNECTION_RESET'
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            header_code = 'GMAIL_TIMEOUT'
        else:
            code = re.sub(r'[^A-Z0-9_]+', '_', str(safe.get('code', 'ERROR')).upper()).strip('_') or 'ERROR'
            header_code = (code if code.startswith('GMAIL_') else f'GMAIL_{code}')[:64]
        logger.warning('Workbench Gmail operation failed (%s) req=%s', type(exc).__name__, main.request_id.get('') or '-')
        raise HTTPException(502, detail=safe, headers={'X-Error-Code': header_code}) from None


async def listing(method: str, args: tuple, refresh: bool):
    key = (services().get_gmail_client(), services().get_settings().support_email, method, args)
    cached = _read_cache.get(key)
    if not refresh and cached and time.monotonic() - cached[0] < 30:
        return {**cached[1], 'cached': True}
    value = await gmail(method, *args)
    # Bound memory and never retain this private data in the browser disk cache.
    if len(_read_cache) >= 16:
        _read_cache.pop(next(iter(_read_cache)))
    _read_cache[key] = (time.monotonic(), value)
    return {**value, 'cached': False}


def editable_draft_body(view):
    from app.mail_display import closing_from_signature, migrate_authored_signoff, without_footer
    display=with_display_fields(view)
    body=display['reply_body']
    if view.get('body_version')=='v2':
        return body
    if view.get('editable_body'):
        return migrate_authored_signoff(body,existing_only=True)
    # Multi-line legacy templates were stored independently of the body, and
    # sometimes in a larger managed block that also contained download links.
    raw_view={**view,'managed_footer':''}
    matched=body!=with_display_fields(raw_view)['reply_body']
    legacy=view.get('saved_signature','')
    if legacy and not view.get('managed_footer'):
        cleaned=without_footer(body,legacy)
        matched=cleaned!=body
        body=cleaned
    hint=closing_from_signature(legacy or view.get('managed_footer','')) if matched else ''
    machine=archive().machine_signature(view)
    if machine:
        body=without_footer(body,machine)
        hint=hint or closing_from_signature(machine)
    return migrate_authored_signoff(body,hint)


async def draft_details(value: dict, requested_language='auto', explicit_preview=False):
    generated = await asyncio.to_thread(archive().generated_drafts, [value['id']])
    record = await asyncio.to_thread(archive().get_thread, value['thread_id'])
    reading = next((e['data'].get('attachment_readings') for e in (record or {}).get('events',[]) if e.get('draft_id')==value['id'] and e['action']!='generated_preview' and e['data'].get('attachment_readings') is not None), [])
    knowledge=await asyncio.to_thread(archive().draft_evidence,value['id'],value)
    from app.reply_quality import target_language
    preview_language=target_language(value.get('turns',[]),requested_language)
    replacement=None if explicit_preview else await asyncio.to_thread(archive().legacy_preview,value,preview_language)
    if replacement is not None:
        body=replacement.get('preview_body','')
        value={**value,'body':body,'reply_body':body,'legacy_machine_placeholder':True,'saved':False}
        knowledge.pop('support_plan', None)
        knowledge.pop('requested_language', None)
        knowledge={**knowledge,**(review_scores(replacement.get('support_plan')) if score_message(value) else {}),**{k:v for k,v in replacement.items() if k.startswith('knowledge_') or k in {'target_reply_language','language_repair','requested_language','erp_status','erp_evidence','attachment_readings','reviewed_preview_id'}}}
    if replacement is not None and (not score_message(value) or score_message(value)!=replacement.get('parent_message_id')):
        knowledge.pop('requested_language', None)
    # A historical operator choice describes that draft. A new reply selection
    # follows its own target; final send review uses the saved draft's provenance.
    language=requested_language
    if language=='auto' and value.get('new_mail'):
        language=knowledge.get('requested_language','auto')
    elif language=='auto' and replacement is None and knowledge.get('requested_language') not in ('auto','',None):
        # A draft id can survive an external Gmail edit. Reuse an explicit choice
        # only for the exact committed text and parent; never for a later rewrite.
        event=next((e for e in (record or {}).get('events',[])
                        if e.get('draft_id')==value['id'] and e.get('action') in ('generated','edited')), {})
        committed=event.get('data',{})
        from app.mail_display import DEFAULT_SIGNOFF, without_footer
        def comparable(text, signature):
            return without_footer((text or '').replace('\r\n','\n').strip(), signature).strip()
        saved=comparable(committed.get('after') or committed.get('draft_reply'),DEFAULT_SIGNOFF)
        actual=comparable(value.get('body'),value.get('managed_signature',DEFAULT_SIGNOFF))
        unconfirmed_english=(event.get('action')=='generated' and knowledge['requested_language']=='en'
                             and committed.get('reply_language_explicit') is not True)
        if (not unconfirmed_english and saved and committed.get('parent_message_id')==score_message(value)
                and (saved==actual or committed.get('after') and committed['after']==value.get('body'))):
            language=knowledge['requested_language']
    generation=knowledge.get('attachment_readings',reading)
    latest=generation
    if generation or any(t.get('attachments') for t in value.get('turns',[])):
        from app.document_reading import reading_details
        latest=await asyncio.to_thread(reading_details,value['thread_id'],generation)
    display=with_display_fields({**value, **knowledge, 'draft_attachment_readings':generation,
        'attachment_readings':latest, **review_quality(value,language),
        'draft_source': 'manual' if value.get('manual_supplement') else 'agent' if value['id'] in generated or value.get('created_by_agent') else 'gmail'})
    # Legacy migration can synthesize a team sign-off for old clients.
    # The split editor must keep hand-written text and never import that fallback.
    original_author=display['reply_body']
    if not explicit_preview:
        if replacement is not None:
            from app.mail_display import migrate_authored_signoff
            if display['reply_body']:
                display['reply_body']=migrate_authored_signoff(display['reply_body'])
        else:
            display['reply_body']=await asyncio.to_thread(editable_draft_body,value)
    from app.workbench_compose import editor_body
    from app.workbench_channels import attributes
    display.update(attributes(display))
    from app.image_evidence import aggregate
    display['image_evidence']=aggregate(generation,tid=value['thread_id'])
    display['editor_body']=editor_body({**display,'reply_body':original_author})
    # Evaluate the actual editable Gmail text even if an external save dropped all app headers.
    if not explicit_preview and (not display.get('new_mail') or display.get('managed_signature')):
        display.update(review_quality({**value,'body':display['editor_body'],'quote_chars':0,'managed_footer':''},language))
    display.pop('managed_signature',None)
    if display.get('stale'):
        display.pop('support_plan', None)
    for internal in ('saved_signature','managed_footer','quote_chars'):
        display.pop(internal,None)
    mid=score_message(value)
    if mid and not value.get('new_mail'):
        from app.mail_priority import local_rating, projection, fields
        from app.mail_sync import archive_path
        mailbox=services().get_settings().support_email
        current=await asyncio.to_thread(local_rating,archive_path(),mailbox,value['thread_id'],mid)
        if current is None and value.get('turns'):
            source=await asyncio.to_thread(projection,value,dict(reply_state='pending',latest_customer_message_id=mid),mailbox)
            current=fields(source,mid)
        if current:
            display.update(current)
    return display


@router.get('/workbench', include_in_schema=False)
async def page():
    nonce = uuid.uuid4().hex
    summary = await online_chat_summary()
    effective_deploy_enabled = bool(
        agent_online_chat_enabled()
        and summary.get('deployment_enabled') is True
    )
    text = render_workbench_html(
        online_chat_enabled=effective_deploy_enabled,
        nonce=nonce,
    )
    return HTMLResponse(text, headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"})


class Login(BaseModel):
    name: str | None = Field(default=None,max_length=64)
    username: str = Field(default='', max_length=64)
    password: str = Field(default='', max_length=256)
    bootstrap: str = Field(default='', max_length=128)


@router.post('/review/connect', include_in_schema=False)
async def connect(payload: Login, request: Request, response: Response):
    same_origin(request, required=True)
    store = users()
    response.headers['Cache-Control'] = 'no-store'
    if payload.bootstrap:
        if await asyncio.to_thread(store.initialized):
            return {'login_required': True}
        accepted = await asyncio.to_thread(services().get_operations().consume_review_login, payload.bootstrap)
        if not accepted:
            raise HTTPException(401, detail='初始化链接已过期，请重新运行启动脚本。')
        grant = await asyncio.to_thread(store.grant_setup)
        response.set_cookie('ikarao_setup', grant, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https', max_age=600)
        return {'setup_required': True}
    if payload.name is not None and payload.username:
        raise HTTPException(422,detail='请仅选择姓名或原用户名中的一种方式登录。')
    result, limited = await asyncio.to_thread(store.login, payload.name if payload.name is not None else payload.username,
                                              payload.password,request.client.host if request.client else 'unknown',
                                              by_name=payload.name is not None)
    if not result:
        if limited:
            raise HTTPException(429, detail='尝试次数过多，请 15 分钟后重试。')
        detail='姓名或密码错误。' if payload.name is not None else '用户名或密码错误。'
        raise HTTPException(401, detail=detail)
    token, actor = result
    response.set_cookie(COOKIE, token, httponly=True, samesite='strict',
                        secure=request.url.scheme == 'https', max_age=12*3600)
    return {'connected': True, 'user': actor}


@router.get('/review/auth-state', include_in_schema=False)
async def auth_state(response: Response):
    response.headers['Cache-Control'] = 'no-store'
    return {'initialized': await asyncio.to_thread(users().initialized)}


class AccountCreate(BaseModel):
    username: str | None = Field(default=None,max_length=64)
    name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=4, max_length=256)
    role: Literal['staff', 'admin'] = 'staff'


@router.post('/review/setup', include_in_schema=False)
async def setup(payload: AccountCreate, request: Request, response: Response):
    same_origin(request, required=True)
    try:
        await asyncio.to_thread(users().setup, request.cookies.get('ikarao_setup', ''),
                                payload.username, payload.name, payload.password)
    except AccountError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    response.delete_cookie('ikarao_setup')
    response.headers['Cache-Control'] = 'no-store'
    return {'created': True, 'login_required': True}


@router.post('/review/disconnect', include_in_schema=False)
async def disconnect(request: Request, response: Response):
    same_origin(request, required=True)
    raw_token = request.cookies.get(COOKIE, '')
    result = await asyncio.to_thread(users().logout_with_revocation, raw_token)
    if result.get('session_ids') or result.get('user_id'):
        await _notify_chat_revocation({
            'user_id': result.get('user_id'),
            'session_ids': result.get('session_ids') or [],
            'revoked_at': result.get('revoked_at'),
            'revoke_user': bool(result.get('revoke_user')),
            'reason': 'logout',
        })
    response.delete_cookie(COOKIE)
    response.headers['Cache-Control'] = 'no-store'
    return {'connected': False}


api = APIRouter(prefix='/review', dependencies=[Depends(access)], tags=['6 · 人工审核工作台'])


class ComposerFields(BaseModel):
    channel:Literal['official']|None=None
    signature_revision:int|None=Field(default=None,ge=0)
    to:str|None=Field(default=None,max_length=254)
    cc:str|None=Field(default=None,max_length=5120)
    bcc:str|None=Field(default=None,max_length=5120)
    subject:str|None=Field(default=None,max_length=500)


class Edit(ComposerFields):
    thread_revision: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    reviewed_preview_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    body: str = Field(min_length=1, max_length=200000)
    body_mode: Literal['full', 'reply'] = 'full'
    upload_ids: list[str] | None = Field(default=None,max_length=20)
    tracking: bool = False


class StoredReview(BaseModel):
    thread_id: str = Field(min_length=1,max_length=128)
    message_id: str = Field(min_length=1,max_length=128)
    snapshot_id: str = Field(pattern=r'^[a-f0-9]{32}$')


class Prepare(ComposerFields):
    reviewed_preview_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    revision: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    thread_revision: str | None = Field(default=None,pattern=r'^[a-f0-9]{64}$')
    stored_review: StoredReview | None = None
    body: str | None = Field(default=None,min_length=1,max_length=200000)
    body_mode: Literal['full','reply'] = 'reply'
    upload_ids: list[str] | None = Field(default=None,max_length=20)
    tracking: bool = False

    @model_validator(mode='after')
    def revision_source(self):
        if self.stored_review:
            if self.revision or self.thread_revision or self.body is None or self.body_mode!='reply':
                raise ValueError('工作台存档审核需提交一份回复正文及存档标识。')
        elif not (self.revision and self.thread_revision):
            raise ValueError('需提供草稿及来信版本。')
        return self


class Confirm(BaseModel):
    token: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: Literal[True]


@api.post('/start-link')
async def start_link():
    if await asyncio.to_thread(users().initialized):
        return {'path': '/workbench'}
    token = await asyncio.to_thread(services().get_operations().create_review_login)
    return {'path': '/workbench#connect=' + token}


@api.get('/status')
async def status(request: Request):
    s = services().get_settings()
    online_chat = await online_chat_summary()
    # Account administration remains available before Gmail is configured or
    # while its API is unavailable. Never equate account login with Gmail auth.
    if getattr(request.state,'no_mailbox',False):
        return {'mailbox':None,'send_enabled':False,'model_provider':s.llm_provider,
                'model_host':urlsplit(s.llm_base_url).hostname,'archive_total':0,
                'user':request.state.actor,'mailbox_connected':False,
                'online_chat':online_chat}
    from app import stored_mail
    connected = False
    if stored_mail.enabled() and s.state_backend=='sqlite':
        from app.mail_sync import store
        state=await asyncio.to_thread(store().state)
        connected=bool(state.get('last_success') and not state.get('sync_paused'))
    elif s.gmail_client_id and s.gmail_client_secret and s.gmail_refresh_token:
        try:
            await gmail('get_profile')
            connected = True
        except HTTPException:
            pass
    return {'mailbox': s.support_email, 'send_enabled': os.getenv('HUMAN_SEND_ENABLED', '').lower() == 'true',
            'model_provider': s.llm_provider, 'model_host': urlsplit(s.llm_base_url).hostname,
            'archive_total': (await asyncio.to_thread(archive().search))['total'],
            'user': request.state.actor, 'mailbox_connected': connected,
            'online_chat': online_chat}


def administrator(request: Request):
    if request.state.actor['role'] != 'admin':
        raise HTTPException(403, detail='此操作仅管理员可用。')


@api.get('/profile')
async def profile(request: Request):
    actor=request.state.actor
    online_chat = await online_chat_summary()
    staff={'view_mail':True,'view_customer_history':True,'preview_attachments':True,
           'edit_drafts':True,'send_after_confirmation':os.getenv('HUMAN_SEND_ENABLED','').lower()=='true',
           'manage_accounts':False,'manage_automation':False,'manage_archive':False,
           'upload_attachments':True,'edit_customer_profiles':True,'schedule_followups':True,
           'view_tracking':True,'edit_own_signature':False,'manage_company_signature':False}
    staff.update(use_product_knowledge=True,manage_product_knowledge=actor['role']=='admin')
    if actor['role']=='admin':
        staff.update(manage_accounts=True,manage_automation=True,manage_archive=True,manage_company_signature=False)
    return {'user':actor,'permissions':staff,'mailbox':None if getattr(request.state,'no_mailbox',False) else services().get_settings().support_email,
            'online_chat':online_chat}


@api.get('/sync-status')
async def sync_status():
    from app.mail_sync import store
    return await asyncio.to_thread(store().status)


@api.get('/users', dependencies=[Depends(administrator)])
async def account_list():
    return {'users': await asyncio.to_thread(users().users)}


@api.post('/users', dependencies=[Depends(administrator)])
async def account_add(payload: AccountCreate, request: Request):
    try:
        await asyncio.to_thread(users().add, request.state.actor, payload.username, payload.name, payload.password, payload.role)
    except AccountError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    return {'created': True}


class AccountUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    role: Literal['staff', 'admin']
    active: bool
    password: str = Field(default='', max_length=256)
    username: str | None = Field(default=None,max_length=64)
    revision: int | None = Field(default=None,ge=0)


@api.put('/users/{user_id}', dependencies=[Depends(administrator)])
async def account_update(user_id: str, payload: AccountUpdate, request: Request):
    try:
        result = await asyncio.to_thread(
            users().update_with_revocation,
            request.state.actor,
            user_id,
            payload.name,
            payload.role,
            payload.active,
            payload.password,
            payload.username,
            payload.revision,
        )
    except AccountError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    await _notify_chat_revocation({
        'user_id': user_id,
        'session_ids': result.get('session_ids') or [],
        'revoked_at': result.get('revoked_at'),
        'revoke_user': bool(result.get('revoke_user', True)),
        'reason': 'account_updated',
    })
    return {'updated': True, 'reauthenticate': user_id == request.state.actor['id']}


class OwnAccountEdit(BaseModel):
    model_config={'extra':'forbid'}
    revision:int=Field(ge=0)
    username:str|None=Field(default=None,max_length=64)
    name:str=Field(min_length=1,max_length=64)


@api.put('/account')
async def own_account_edit(payload:OwnAccountEdit,request:Request,response:Response):
    try:
        result=await asyncio.to_thread(
            users().edit_profile_with_revocation,
            request.state.actor,
            payload.revision,
            payload.username,
            payload.name,
            request.cookies.get(COOKIE,''),
        )
    except AccountError as exc:raise HTTPException(409,detail=str(exc)) from None
    token,user=result['token'],result['user']
    await _notify_chat_revocation({
        'user_id': request.state.actor['id'],
        'session_ids': result.get('session_ids') or [],
        'revoked_at': result.get('revoked_at'),
        'revoke_user': False,
        'reason': 'profile_updated',
    })
    response.set_cookie(COOKIE,token,httponly=True,samesite='strict',secure=request.url.scheme=='https',max_age=12*3600)
    response.headers['Cache-Control']='no-store'
    return {'updated':True,'user':user,'reauthenticate':False}


class PasswordChange(BaseModel):
    current: str = Field(max_length=256)
    password: str = Field(min_length=4, max_length=256)


@api.post('/password')
async def password_change(payload: PasswordChange, request: Request, response: Response):
    try:
        result = await asyncio.to_thread(
            users().change_password_with_revocation,
            request.state.actor,
            payload.current,
            payload.password,
        )
    except AccountError as exc:
        raise HTTPException(409, detail=str(exc)) from None
    await _notify_chat_revocation({
        'user_id': request.state.actor['id'],
        'session_ids': result.get('session_ids') or [],
        'revoked_at': result.get('revoked_at'),
        'revoke_user': True,
        'reason': 'password_changed',
    })
    response.delete_cookie(COOKIE)
    return {'changed': True, 'login_required': True}


@api.get('/account-audit', dependencies=[Depends(administrator)])
async def account_audit(offset: int = Query(0, ge=0)):
    return await asyncio.to_thread(users().audit_log, offset)


@api.get('/drafts')
async def drafts(page_token: str = Query('', max_length=1024), refresh: bool = False,
                 scope: Literal['agent', 'all'] = 'agent'):
    from app import mailboxes, stored_mail
    if stored_mail.enabled() and not refresh:
        from app.mail_sync import store
        if page_token and not re.fullmatch(r'[0-9]{1,9}',page_token):
            raise HTTPException(422,detail='草稿分页已更新，请重新打开。')
        result=await asyncio.to_thread(stored_mail.draft_page,store(),archive(),int(page_token or 0))
        await asyncio.to_thread(mailboxes.recheck)
        return result
    # Old manually prepared Gmail notes/signatures must never masquerade as
    # ready AI replies. Bound page filling so an old draft box stays cheap.
    rows, hidden, token, cached = [], 0, page_token, True
    for _ in range(3):
        value = await listing('list_review_drafts', (token,), refresh)
        cached = cached and value.get('cached', False)
        known = await asyncio.to_thread(archive().generated_drafts, [d['id'] for d in value['drafts']])
        for item in value['drafts']:
            is_agent = item['id'] in known or item.get('created_by_agent', False)
            if scope == 'agent' and not is_agent:
                hidden += 1
                continue
            rows.append({**item, 'draft_source': 'agent' if is_agent else 'gmail'})
        token = value.get('next_page_token', '')
        if rows or not token or scope == 'all':
            break
    return {'drafts': rows, 'next_page_token': token, 'cached': cached, 'hidden_legacy_count': hidden}


def _workbench_health(settings):
    """Read this mailbox only. Do not probe Gmail or expose cursors, IDs or provider errors."""
    from app import mail_sync, stability
    from app.llm_providers import normalize_chat_completions_url
    provider=settings.llm_provider
    endpoint='' if provider.lower()=='gemini' else normalize_chat_completions_url(settings.llm_base_url)
    key=('gemini' if provider.lower()=='gemini' else provider,settings.llm_model,endpoint)
    with stability._guard:
        circuit=stability._circuits.get(key)
        ai_paused=bool(circuit and (circuit.probing or circuit.until>time.monotonic()))
    enabled=_sync_enabled(settings)
    try:
        mirror=mail_sync.store()
        state=mirror.state()
        repair=bool(mirror.failures(limit=1))
    except Exception:
        return dict(sync_error='unavailable',sync_enabled=enabled,ai_paused=ai_paused,can_retry=False,auto_recovering=False)
    return dict(_sync_health(state, enabled), repair_pending=repair, ai_paused=ai_paused,
                ai_configured=bool(settings.llm_api_key))


def _sync_enabled(settings):
    return bool(settings.worker_enabled and os.getenv('MAIL_SYNC_ENABLED','').lower()=='true'
                 and settings.state_backend=='sqlite')


def _sync_health(state, enabled):
    """Evaluate the manual retry gate against a snapshot and the bound mailbox quota."""
    from app import gmail_quota, mail_sync, stability
    error=state.get('error')
    auto_recovering=bool(state.get('auto_recovering'))
    if (error or auto_recovering) and error not in ('storage_low','gmail_rate_limited','history_expired'):
        error='sync_failed'
    if state.get('sync_paused'):
        error='retries_exhausted'
    last=state.get('last_success')
    # Match the readiness probe's first-sync grace period on a newly started worker.
    missing=not last and stability._started and time.monotonic()-stability._started>180
    if enabled and not error and (missing or (last and time.time()-last>900)):
        error='delayed'
    now=time.time()
    main_due=not mail_sync.sync_deferred(state, force=True)
    older_due=not state.get('older_paused') or now>=state.get('older_next',0)
    retryable=error in ('sync_failed','delayed','history_expired','retries_exhausted') or state.get('older_paused')
    gate=gmail_quota.gate_status()
    cooling=gate['delay']>0 or state.get('error')=='gmail_rate_limited' and state.get('next_sync',0)>now
    catching=bool(state.get('token') or state.get('recovery_required') or state.get('phase')=='recent')
    phase=('rate_limited_cooling' if cooling else 'degraded' if error or gate['factor']<1
           else 'catching_up' if catching else 'healthy')
    retry=max(gate['delay'],int(max(0,(state.get('next_sync') or 0)-now)) if cooling else 0)
    return dict(sync_phase_status=phase,retry_after_seconds=retry,auto_recovering=auto_recovering,
                retry_at=now+retry if cooling else None,scheduler_rate_factor=gate['factor'],
                low_rate_protection=gate['protected'],sync_error=error,sync_enabled=enabled,last_success=last,next_sync=state.get('next_sync'),
                older_error=bool(state.get('older_error')),older_paused=bool(state.get('older_paused')),recovery_required=bool(state.get('recovery_required')),
                sync_paused=bool(state.get('sync_paused')),
                can_retry=bool(enabled and retryable and main_due and older_due and not cooling))


def _sync_recovered(before, after):
    return bool(after.get('last_success') and after['last_success'] != before.get('last_success')
                and not after.get('sync_error')
                and not (before.get('older_paused') and (after.get('older_paused') or after.get('older_error'))))


@api.post('/sync-retry')
async def retry_workbench_sync(request: Request):
    """One serialized incremental sync pass. No model calls, draft creation or send."""
    from app import mail_sync, mailboxes
    binding=mailboxes.current.get()
    if (not binding or request.state.actor['id']=='operator' or
            request.headers.get('x-mailbox-id')!=binding.box['id'] or
            request.headers.get('x-mailbox-revision')!=str(binding.box['revision'])):
        raise HTTPException(403,detail='请重新核对选中的邮箱。')
    main=services()
    health=await asyncio.to_thread(_workbench_health,main.get_settings())
    if not health['can_retry']:
        raise HTTPException(409,detail='当前状态不允许手动重试，请刷新同步状态。')
    # Persist a short cooldown across tabs and workers. tick owns the normal sync lease.
    ops=await asyncio.to_thread(main.get_operations)
    if not await asyncio.to_thread(ops.acquire,'manual-sync:'+binding.box['id'],uuid.uuid4().hex,30):
        raise HTTPException(429,detail='已请求同步，请稍后查看结果。')
    await asyncio.to_thread(mailboxes.recheck)
    await mail_sync.tick(force=True)
    await asyncio.to_thread(mailboxes.recheck)
    result=await asyncio.to_thread(_workbench_health,main.get_settings())
    return {'updated':_sync_recovered(health, result),'health':result}


def _retry_binding(summary, uid, sid):
    from app import mailboxes
    # Unified listings omit credentials. Reload and validate the same revision
    # because earlier mailboxes may have taken time to sync.
    with mailboxes.init().connection() as db:
        role = mailboxes.check_actor(db, uid, sid, require_session=True)
        box = mailboxes.load(db, summary['id'])
        mailboxes.check(box, summary['revision'], uid, role)
    return mailboxes.bind(box, uid, sid, require_session=True)


@api.post('/sync-retry-all')
async def retry_all_workbench_sync(request: Request):
    from app import mail_sync, mailboxes, unified_inbox
    from app.workbench_users import digest
    actor = request.state.actor
    if actor['id'] == 'operator':
        raise HTTPException(403, detail='请以有效的工作台账号重新登录。')
    session = request.cookies.get(COOKIE, '')
    sid = digest(session) if session else ''
    boxes, _ = await asyncio.to_thread(unified_inbox.eligible, actor, sid, 'all')
    main = services()
    entries = {}
    retryable_ids, retried_ids = set(), set()
    fields = ('sync_error', 'can_retry', 'sync_paused', 'auto_recovering', 'older_paused', 'older_error', 'next_sync')
    for box in boxes:
        key = (box['id'], box['revision'])
        item = dict(id=box['id'], email=box['email'], channel=box['channel'],
                    status='failed', sync_error=None, updated=False)
        try:
            binding = await asyncio.to_thread(_retry_binding, box, actor['id'], sid)
        except HTTPException:
            continue
        except Exception:
            entries[key] = item
            continue
        entries[key] = item
        token = mailboxes.current.set(binding)
        try:
            before = await asyncio.to_thread(_workbench_health, main.get_settings())
            item.update({field: before.get(field) for field in fields})
            if not before['can_retry']:
                item['status'] = 'skipped'
                continue
            retryable_ids.add(key)
            ops = await asyncio.to_thread(main.get_operations)
            if not await asyncio.to_thread(ops.acquire, 'manual-sync:'+box['id'], uuid.uuid4().hex, 30):
                item['status'] = 'cooldown'
                continue
            await asyncio.to_thread(mailboxes.recheck)
            retried_ids.add(key)
            await mail_sync.tick(force=True)
            await asyncio.to_thread(mailboxes.recheck)
            after = await asyncio.to_thread(_workbench_health, main.get_settings())
            updated = _sync_recovered(before, after)
            item.update({field: after.get(field) for field in fields})
            item.update(status='updated' if updated else 'attempted', updated=updated)
        except Exception:
            item['status'] = 'failed'
        finally:
            mailboxes.current.reset(token)
    # A later retry can outlive the session or a grant for an earlier result.
    fresh, _ = await asyncio.to_thread(unified_inbox.eligible, actor, sid, 'all')
    visible = {(box['id'], box['revision']) for box in fresh}
    results = [item for key, item in entries.items() if key in visible]
    retryable = len(retryable_ids & visible)
    retried_count = len(retried_ids & visible)
    failed_count = sum(row['status'] == 'failed' for row in results)
    if not retryable and not failed_count:
        raise HTTPException(409, detail='当前没有需要手动重试的邮箱。')
    cooldown_count = sum(row['status'] == 'cooldown' for row in results)
    if not failed_count and not retried_count and cooldown_count == retryable:
        raise HTTPException(429, detail='已请求同步，请稍后查看结果。')
    updated_count = sum(row['updated'] for row in results)
    return dict(updated=updated_count > 0, total_mailboxes=len(results), retryable=retryable,
                retried_count=retried_count, updated_count=updated_count, cooldown_count=cooldown_count,
                skipped_count=sum(row['status'] == 'skipped' for row in results),
                failed_count=failed_count, results=results)


@api.get('/automation')
async def workbench_automation():
    main = services()
    s = main.get_settings()
    state = await asyncio.to_thread(main.get_operations().auto_scan, s.support_email)
    job = await asyncio.to_thread(main.get_operations().get, 'job:'+state['last_job_id']) if state.get('last_job_id') else None
    from app.reply_quality import batch_reply_options
    return {'health':await asyncio.to_thread(_workbench_health,s),
            'enabled': bool(state.get('enabled')), 'interval_seconds': state['interval_seconds'],
            'max_threads': state['max_threads'], 'reply_language': batch_reply_options(state)['reply_language'],
            'received_after_ms': state.get('received_after_ms'),
            'ready': bool(s.worker_enabled and s.llm_api_key and s.gmail_client_id and s.gmail_client_secret and s.gmail_refresh_token),
            'last_status': job.get('status') if job else None,
            'last_failed': (job.get('result') or {}).get('failed', 0) if job else 0,
            'last_job_id': state.get('last_job_id')}


class AutoDraftConsent(BaseModel):
    confirmed: Literal[True]
    reply_language: Literal['auto','en','de','fr','es','it','pt','nl','zh','ja','ko', 'ru'] = 'auto'


@api.post('/automation/initialize', dependencies=[Depends(administrator)])
async def initialize_workbench_automation(payload: AutoDraftConsent, request: Request):
    main = services()
    main.require_gmail()
    main.require_llm()
    if not main.get_settings().worker_enabled:
        raise HTTPException(503, detail='后台 Worker 未启用，无法自动起草。')
    language = payload.reply_language if 'reply_language' in payload.model_fields_set else None
    await asyncio.to_thread(main.get_operations().initialize_workbench_auto, main.get_settings().support_email, language)
    return await workbench_automation()


class AutoDraftChange(AutoDraftConsent):
    enabled: bool


@api.put('/automation', dependencies=[Depends(administrator)])
async def change_workbench_automation(payload: AutoDraftChange, request: Request):
    main = services()
    if payload.enabled:
        await initialize_workbench_automation(AutoDraftConsent(confirmed=True), request)
    await asyncio.to_thread(main.get_operations().configure_auto_scan, main.get_settings().support_email,
                            payload.enabled, 60, 3, True,
                            payload.reply_language if 'reply_language' in payload.model_fields_set else None)
    return await workbench_automation()


@api.get('/drafts/{draft_id}')
async def draft(draft_id: str, verify: bool = False):
    from app import stored_mail
    if stored_mail.enabled() and not verify:
        from app.mail_sync import store
        record = await asyncio.to_thread(stored_mail.draft_snapshot,store(),archive(),draft_id)
        if record is None:
            raise HTTPException(404,detail='工作台尚无这份草稿的保存记录，可主动核验。')
        return record
    value = await gmail('read_review_draft', draft_id)
    return await draft_details(value)


def compose_edit(previous,payload,request):
    from app.feature_routes import compose_options
    from app.mail_display import signoff_only, with_attachment_links, without_managed_block
    if payload.body_mode=='reply':
        quote = with_display_fields(previous)['quoted_body']
        body = payload.body.removesuffix(quote) if quote else payload.body
    else:
        quote = with_display_fields(previous)['quoted_body']
        if quote and payload.body.endswith(quote):
            body = payload.body[:-len(quote)]
        else:
            body, quote = split_quoted_content(payload.body)
        if previous.get('editable_body'):
            body = without_managed_block(body,previous.get('managed_footer',''),editable=True)
    if signoff_only(body):
        raise HTTPException(422,detail='请填写回复正文，不能只有签名。')
    feature_store, options = compose_options(payload,request,previous)
    from app.workbench_compose import envelope, signature, join_signature
    changed={k:getattr(payload,k) for k in ('to','cc','bcc','subject') if getattr(payload,k,None) is not None}
    if changed:
        new_mail=previous.get('new_mail') and not previous.get('turns')
        if not new_mail and changed.keys()-{'cc','bcc'}:
            raise HTTPException(409,detail='回复只可修改抄送和密送，主收件人和主题随原会话锁定。')
        target={k:changed.get(k,previous.get(k,'')) for k in ('to','cc','bcc','subject')}
        normalized=envelope(**target,reply=not new_mail)
        options['envelope']={k:normalized[k] for k in changed}
    if getattr(payload,'signature_revision',None) is not None:
        if payload.body_mode!='reply':
            raise HTTPException(422,detail='使用个人签名时仅提交正文。')
        options['signature']=signature(request.state.actor['id'],payload.signature_revision)
        if options['signature'].strip() and body.strip()==options['signature'].strip():
            raise HTTPException(422,detail='请填写邮件正文，不能只有个人签名。')
        from app.reply_format import signed_reply
        if not previous.get('new_mail') and signed_reply(body):
            # Keep the author's complete closing in the editable text on reopen.
            options['signature']=''
        else:
            body=join_signature(body,options['signature'])
    options['quote_chars']=len(quote)
    body = with_attachment_links(body,options['footer']) + quote
    if len(body)>200000:raise HTTPException(422,detail='完整草稿过长，请在 Gmail 中编辑。')
    return body,feature_store,options


@api.put('/drafts/{draft_id}')
async def edit(draft_id: str, payload: Edit, request: Request):
    async with writer(),services().draft_create_lock(draft_id,phase='uploads',wait_seconds=0):
        if request.headers.get('x-workbench-actor'):
            main = services()
            delivery = await asyncio.to_thread(main.get_operations().human_send_status,
                main.get_settings().support_email, draft_id, request.state.actor['id'])
            if delivery['state'] in ('sending','sent','unknown'):
                raise send_error(delivery['state'])
        previous = await gmail('read_review_draft', draft_id)
        if previous['revision'] != payload.revision:
            raise HTTPException(409, detail='草稿已修改，请刷新后再编辑。')
        # New UI edits the authored reply. Preserve the exact quoted suffix
        # server-side; never trust a browser-provided hidden history block.
        from app.workbench_channels import require_source
        require_source(previous,request.state.actor)
        body,feature_store,options=compose_edit(previous,payload,request)
        async with services().draft_create_lock(previous['thread_id']):
            await require_reply_allowed(previous)
            if previous.get('stale') or (payload.thread_revision and payload.thread_revision!=previous['thread_revision']):
                raise HTTPException(409,detail='上一轮来信已变化，请保留当前编辑并刷新。')
            options['expected_thread_revision']=previous['thread_revision']
            value = await gmail('update_review_draft', draft_id, payload.revision, body, options)
        if payload.upload_ids is not None:await asyncio.to_thread(feature_store.attach,draft_id,payload.upload_ids)
        evidence=await asyncio.to_thread(archive().adopted_preview,draft_id,payload.revision,payload.body,request.state.actor['username'],request.state.actor['id'],view=previous,preview_id=payload.reviewed_preview_id)
        if score_message(previous) != score_message(value):
            evidence = {}
        elif not payload.reviewed_preview_id and 'reviewed_preview_id' not in evidence:
            prior = await asyncio.to_thread(archive().draft_evidence,draft_id,previous)
            evidence.update(review_scores(prior.get('support_plan')))
        await asyncio.to_thread(archive().save_thread, value)
        await asyncio.to_thread(archive().event, value['thread_id'], draft_id, 'edited',
                                {'before': previous['body'], 'after': value['body'],
                                 'parent_message_id':(value.get('turns') or [{}])[-1].get('id'),
                                 'reply_body':with_display_fields(value).get('reply_body',value['body']),'editable_body':True,'body_version':'v2',
                                 'to': value['to'], 'cc': value['cc'], 'bcc': value['bcc'], 'subject': value['subject'],
                                 'actor': request.state.actor['username'],'actor_id':request.state.actor['id'],
                                 'gmail_revision':value.get('revision'),**evidence})
        _read_cache.clear()
        return await draft_details(value)


class Rewrite(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    reply_language: Literal['auto', 'de', 'en', 'fr', 'es', 'it', 'pt', 'nl', 'zh', 'ja', 'ko', 'ru'] = 'auto'
    confirmed: Literal[True]


@api.post('/drafts/{draft_id}/rewrite')
async def rewrite(draft_id: str, payload: Rewrite, request: Request):
    main = services()
    main.require_gmail()
    main.require_llm()
    async with main.generation_slot('rewrite',draft_id):
        from app.feature_routes import stage
        await stage(request,'正在读取最新邮件和草稿')
        before = await gmail('read_review_draft', draft_id)
        if before['revision'] != payload.revision:
            raise HTTPException(409, detail='草稿已修改，请刷新后再起草。')
        await require_reply_allowed(before)
        ctx = await gmail('fetch_thread_context', before['thread_id'])
        from app.mail_disposition import active
        if await asyncio.to_thread(active,before['thread_id'],ctx.get('latest_message_id')):
            raise HTTPException(409,detail='本封来信已标为不回复，请先撤销处置。')
        if ctx.get('skip') or ctx.get('manual_review_reason'):
            raise HTTPException(409, detail='该对话目前不适合自动起草，请人工核查最新来信和收件人。')
        from app.document_reading import enrich_for_draft as enrich, DocumentError
        await stage(request,'正在准备已读附件资料')
        if sum(len(t.get('body','')) for t in ctx.get('turns',[]))>160000:
            raise HTTPException(409,detail='完整线程超过处理上限，请人工核查。')
        try:
            ctx = await enrich({**ctx,'thread_id':before['thread_id']})
        except DocumentError as exc:
            raise HTTPException(409,detail=str(exc)) from None
        await stage(request,'模型正在分析对话并起草回复')
        result = await main.get_agent_runner().process_ticket({**ctx, 'reply_language': payload.reply_language, 'requested_language': payload.reply_language})
        if result.get('suggested_no_reply'):
            raise HTTPException(409, detail=result['reason'])
        if result.get('processing_error') or not result.get('draft_reply', '').strip():
            raise HTTPException(502, detail='模型未能生成完整回复。原草稿保持不变，请稍后重试。')
        # Same separation used by automatic Gmail draft creation: internal
        # escalation notes stay in the audit panel, never in customer prose.
        customer_body = re.sub(r'^\s*\[INTERNAL NOTE:.*?\]\s*\n\s*---\s*\n', '',
                               result['draft_reply'], count=1, flags=re.S)
        if customer_body.lstrip().startswith('[INTERNAL NOTE') or not customer_body.strip():
            raise HTTPException(502, detail='回复含有未能分离的内部备注，请人工处理。原草稿未修改。')
        from app.mail_display import initial_reply_body
        from app.reply_format import generated_content, format_reply
        content = generated_content(customer_body)
        from app.reply_quality import target_language
        language = target_language(ctx.get('turns', []), payload.reply_language)
        problem=draft_readiness_error(content, language)
        if problem in ('reply_language_unverified','internal_chinese_in_customer_reply'):
            raise HTTPException(502,detail='回复语言核对未通过，请检查目标语言。原草稿未修改。')
        if problem:
            raise HTTPException(502, detail='模型只生成了简短备注、签名或混入内部文字，未将其作为完成的草稿保存。请重试。')
        from app.mail_display import closing_from_signature, existing_closing
        prior_body=await asyncio.to_thread(editable_draft_body,before)
        old_template=closing_from_signature(before.get('saved_signature',''))
        editor_body = format_reply(content, ctx, language)
        customer_body = initial_reply_body(editor_body, existing_closing(prior_body, old_template))
        await stage(request,'正在核对期间是否有新来信')
        fresh = await gmail('read_review_draft', draft_id)
        if fresh['revision'] != before['revision'] or fresh['thread_revision'] != before['thread_revision']:
            raise HTTPException(409, detail='起草期间邮件或草稿已更新，请刷新后再处理。')
        async with main.draft_create_lock(before['thread_id']):
            await require_reply_allowed(fresh)
            if await asyncio.to_thread(active,before['thread_id'],ctx.get('latest_message_id')):
                raise HTTPException(409,detail='本封来信已标为不回复，请先撤销处置。')
            await asyncio.to_thread(main.verify_leases)
            await asyncio.to_thread(archive().save_thread, fresh)
            mid = score_message(fresh)
            was_active = (result.get('support_plan') or {}).get('priority_safety') == 'active'
            await main._refresh_draft_safety(result, before['thread_id'], mid, language)
            if not was_active and (result.get('support_plan') or {}).get('priority_safety') == 'active':
                customer_body = result['draft_reply']
                editor_body = customer_body
            preview_id = await asyncio.to_thread(archive().event, before['thread_id'], draft_id, 'generated_preview',
                                   {**result, 'preview_body':customer_body,'base_revision':before['revision'],
                                    'parent_message_id':mid,'thread_revision':fresh['thread_revision'],
                                    'requested_language': payload.reply_language, 'actor': request.state.actor['username'],'actor_id':request.state.actor['id']})
        return {'body': customer_body, 'editor_body':editor_body,'reviewed_preview_id':preview_id, 'internal_summary': result.get('internal_summary', ''),
                'revision': before['revision'], **review_quality({**fresh, 'body': customer_body},payload.reply_language),
                'saved': False, 'attachment_readings':result.get('attachment_readings',[]),
                'image_evidence':result.get('image_evidence',{}),
                **review_scores(result.get('support_plan')),
                **{k:result[k] for k in ('knowledge_references','knowledge_status','knowledge_models','knowledge_requires_version','erp_evidence','erp_status','reply_focus_review') if k in result}}


async def require_reply_allowed(view):
    from app.mail_disposition import active
    mid=view.get('latest_customer_message_id') or (view.get('turns') or [{}])[-1].get('id')
    if await asyncio.to_thread(active,view.get('thread_id'),mid):
        raise HTTPException(409,detail='本封客户来信已标为不回复，请先撤销处置。',headers={'X-Reply-State':'no_reply'})


def require_send():
    if os.getenv('HUMAN_SEND_ENABLED', '').lower() != 'true':
        raise HTTPException(403, detail='当前实例未开启人工发送，请使用本机工作台启动脚本。')


def send_error(state, detail=None, status=409):
    messages={'unknown':'Gmail 发送结果待核查，请勿重复发送。','sending':'正在发送，请勿重复确认。',
              'sent':'该草稿已发送。','expired':'发送预览已过期，请重新预览。',
              'changed':'预览或草稿已经变化，请重新审核。','blocked':'发送前检查未通过，请重新预览。',
              'forbidden':'请使用当前账号重新预览并确认发送。'}
    return HTTPException(status, detail=detail or messages.get(state, messages['changed']),
                         headers={'X-Send-State': state, 'X-Error-Code': f'SEND_{state.upper()}'})


@api.get('/drafts/{draft_id}/send-status')
async def send_status(draft_id: str, request: Request):
    main=services()
    mailbox,ops=main.get_settings().support_email,main.get_operations()
    state=await asyncio.to_thread(ops.human_send_status,mailbox,draft_id,request.state.actor['id'])
    if state['state']=='unknown':
        row=await asyncio.to_thread(ops.get,ops._send_key(mailbox,draft_id))
        if row and row.get('delivery_id') and row.get('thread_id'):
            try:
                receipt=await gmail('check_sent_marker',row['thread_id'],row['delivery_id'])
                if isinstance(receipt,dict) and receipt.get('message_id') and receipt.get('thread_id')==row['thread_id']:
                    if await asyncio.to_thread(ops.reconcile_human_send,mailbox,draft_id,row['delivery_id'],receipt):
                        return {'state':'sent','receipt':receipt,'verified_readonly':True}
                    return await asyncio.to_thread(ops.human_send_status,mailbox,draft_id,request.state.actor['id'])
            except HTTPException:
                pass
    return state


async def stored_review_base(ref,draft_id):
    from app import stored_mail
    from app.mail_sync import store
    if not stored_mail.enabled():
        raise send_error('changed')
    mirror=store()
    view=await asyncio.to_thread(mirror.get,ref.thread_id,include_state=True)
    if not view or not view.get('latest_rfc_id') or score_message(view)!=ref.message_id:
        raise send_error('changed','已收到新来信或原会话不可用，请重新打开。当前编辑已保留。')
    await require_reply_allowed(view)
    hint=await asyncio.to_thread(archive().draft_hint,ref.thread_id,ref.message_id,stored_metadata=True)
    if not hint or hint['draft_id']!=draft_id or hint['snapshot_id']!=ref.snapshot_id:
        raise send_error('changed','已保存草稿有更新，请重新打开并比较。当前编辑已保留。')
    return view,hint


def stored_envelope(hint, original):
    from app.customer_history import identity
    # Generated replies were addressed through this customer route and never
    # added copies. Some older generated events saved only the reply text.
    return {'to':identity(original, services().get_settings().support_email), 'cc':'', 'bcc':'',
            **hint['saved_envelope']}


def stored_draft_changed(hint, live, envelope):
    from email import policy
    from app.mail_display import DEFAULT_SIGNOFF, without_footer
    if hint['gmail_revision']:
        return live['revision']!=hint['gmail_revision']
    def comparable(body):
        text=(body or '').replace('\r\n','\n').strip()
        return without_footer(text,DEFAULT_SIGNOFF).strip() if hint['source']=='generated' else text
    if comparable(hint['body'])!=comparable(live.get('reply_body',live.get('body',''))):
        return True
    def addresses(name, value):
        header=policy.default.header_factory(name, value)
        if header.defects or any(not addr.username or not addr.domain for addr in header.addresses):
            raise ValueError('Invalid saved draft envelope')
        return [addr.addr_spec.casefold() for addr in header.addresses]
    for name,value in envelope.items():
        current=live.get(name,'')
        if name=='subject':
            if value!=current:return True
        else:
            try:
                expected=addresses(name,value)
                if (name=='to' and not expected) or expected!=addresses(name,current):
                    return True
            except (ValueError, IndexError):
                return True
    return False


@api.post('/drafts/{draft_id}/prepare-send')
async def prepare(draft_id: str, payload: Prepare, request: Request):
    require_send()
    async with writer(),services().draft_create_lock(draft_id,phase='uploads',wait_seconds=0):
        stored=payload.stored_review
        if stored:
            original,hint=await stored_review_base(stored,draft_id)
        bundle = await gmail('read_review_draft_bundle', draft_id)
        previous = bundle['view']
        if stored:
            if (previous['id']!=draft_id or previous['thread_id']!=stored.thread_id or previous.get('stale')
                    or previous.get('parent_rfc_id')!=original['latest_rfc_id']
                    or score_message(previous)!=stored.message_id):
                raise send_error('changed','草稿或最新来信已变化，未进入审核。当前编辑已保留。')
            # Recheck the archive binding after the live read. Do not adopt the
            # draft from a different reply or silently replace a concurrent edit.
            await stored_review_base(stored,draft_id)
            from app.workbench_channels import require_source
            require_source(previous,request.state.actor)
            if stored_draft_changed(hint,previous,stored_envelope(hint,original)):
                from app.feature_routes import draft_composer
                confirmed=await draft_details(previous)
                composer=await asyncio.to_thread(draft_composer,draft_id,previous,request.state.actor['id'])
                return {'status':'draft_changed','draft':confirmed,'composer':composer}
            payload=payload.model_copy(update={'revision':previous['revision'],'thread_revision':previous['thread_revision']})
        if previous['revision']!=payload.revision or previous['thread_revision']!=payload.thread_revision:
            raise send_error('changed')
        if payload.body is None:
            if await asyncio.to_thread(archive().legacy_preview,previous) is not None:
                raise HTTPException(409,detail='已识别旧机器占位草稿，请先查看新回复或填写正文再预览。')
            raw_body=await asyncio.to_thread(editable_draft_body,previous)
            if payload.signature_revision is not None:
                raw_body=(await draft_details(previous))['editor_body']
            payload=payload.model_copy(update={'body':raw_body,'body_mode':'reply'})
        from app.workbench_channels import require_source
        require_source(previous,request.state.actor)
        body,feature_store,options=compose_edit(previous,payload,request)
        actor_id=request.state.actor['id']
        upload_ids=[row['id'] for row in options['uploads']]
        upload_state=await asyncio.to_thread(feature_store.upload_selection_state,draft_id,actor_id)
        preloaded = bundle if bundle.get('raw_draft') is not None else None
        snapshot = await gmail('prepare_review_snapshot', draft_id, payload.revision,
                               payload.thread_revision, body, options, preloaded=preloaded,
                               **({'verify':False} if stored and preloaded else {}))
        view=snapshot['view']=await draft_details(snapshot['view'],explicit_preview=True)
        from app.mailboxes import recheck, version
        if stored:
            await asyncio.to_thread(recheck)
        view['mailbox_revision']=version()
        if payload.signature_revision is not None:
            view['signature_revision']=payload.signature_revision
        preview_evidence=await asyncio.to_thread(archive().adopted_preview,draft_id,payload.revision,payload.body,request.state.actor['username'],request.state.actor['id'],view=previous,preview_id=payload.reviewed_preview_id)
        if payload.reviewed_preview_id or 'reviewed_preview_id' in preview_evidence:
            view.pop('support_plan',None)
        view.update(preview_evidence)
        await require_reply_allowed(view)
        main = services()
        approval = await asyncio.to_thread(main.get_operations().prepare_human_send,
            main.get_settings().support_email, draft_id, payload.revision, payload.thread_revision,True,request.state.actor['id'])
        if not approval:
            raise send_error((await asyncio.to_thread(main.get_operations().human_send_status,main.get_settings().support_email,draft_id))['state'])
        await asyncio.to_thread(users().bind_approval, approval['token'], request.state.actor['id'])
        await asyncio.to_thread(feature_store.put_preview,approval['token'],draft_id,actor_id,snapshot,
                                upload_ids,approval['expires_at'],upload_state=upload_state)
    return {'token': approval['token'], 'expires_at': approval['expires_at'],
            'mailbox': main.get_settings().support_email, 'draft': view}


@api.post('/drafts/{draft_id}/send')
async def send(draft_id: str, payload: Confirm, request: Request):
    require_send()
    if not await asyncio.to_thread(users().owns_approval, payload.token, request.state.actor['id']):
        raise send_error('forbidden')
    main = services()
    mailbox, ops = main.get_settings().support_email, main.get_operations()
    # Reject a superseded tab before it can take the fail-fast mailbox lease
    # away from the current preview. The locked CAS below remains authoritative.
    state=await asyncio.to_thread(ops.human_send_status,mailbox,draft_id,request.state.actor['id'],payload.token)
    if state['state'] in ('changed','expired'):
        raise send_error(state['state'])
    async with writer(),services().draft_create_lock(draft_id,phase='uploads',wait_seconds=0):
        approval = await asyncio.to_thread(ops.claim_human_send, mailbox, draft_id, payload.token,request.state.actor['id'])
        if not approval:
            state=await asyncio.to_thread(ops.human_send_status,mailbox,draft_id,request.state.actor['id'],payload.token)
            raise send_error(state['state'] if state['state'] not in ('idle','ready') else 'changed')
        if approval['state'] == 'sent':
            return {'status': 'sent', 'receipt': approval['receipt'], 'duplicate_click': True}
        # Validation errors are known to occur before a Gmail write.
        from app.feature_routes import store, conflict
        source_revision=approval.get('source_revision',approval['revision'])
        try:
            if not approval.get('content_preview'):
                raise HTTPException(409,detail='签名规则已更新，请重新预览后发送。')
            feature_store=store()
            actor_id=request.state.actor['id']
            intent=conflict(feature_store.preview,payload.token,draft_id,actor_id)
            from app.mailboxes import version
            if intent['view'].get('mailbox_revision',0)!=version():
                raise send_error('changed')
            fresh = await gmail('read_review_draft_light', draft_id)
            upload_ids=intent.get('upload_ids') or []
            preview_upload_state=intent.get('upload_state')
            if preview_upload_state is None and not upload_ids:
                preview_upload_state={}
            current_upload_state=await asyncio.to_thread(feature_store.upload_selection_state,draft_id,actor_id)
            if current_upload_state!=preview_upload_state or not set(upload_ids).issubset(current_upload_state):
                raise send_error('blocked','附件已变化，请重新预览后发送。')
            if fresh['revision']!=source_revision or fresh['thread_revision']!=approval['thread_revision'] or fresh['stale']:
                raise send_error('changed')
            try:
                await asyncio.to_thread(conflict,feature_store.upload_plan,draft_id,upload_ids,actor_id,str(request.base_url))
            except HTTPException as exc:
                raise send_error('blocked',f'{exc.detail}请重新预览后发送。') from None
            from app.review_mail import validate_view
            from app.workbench_channels import require_source
            require_source(fresh,request.state.actor)
            view=validate_view(intent['view'])
            require_source(view,request.state.actor)
            if view.get('signature_revision') is not None:
                from app.workbench_compose import signature
                signature(request.state.actor['id'],view['signature_revision'])
            if intent.get('body_format')!='editable-v1':
                raise HTTPException(409,detail='签名规则已更新，请重新预览后发送。')
        except BaseException as exc:
            await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token, 'blocked')
            if isinstance(exc,asyncio.CancelledError):raise
            if isinstance(exc,HTTPException) and (exc.headers or {}).get('X-Send-State'):raise
            detail=exc.detail if isinstance(exc,HTTPException) else str(exc) if isinstance(exc,ReviewConflict) else None
            raise send_error('blocked',detail) from None
        from app.review_mail import send_boundary
        def dispatch(thread_id,marker):
            main.verify_leases()
            if not ops.dispatch_human_send(mailbox,draft_id,payload.token,thread_id,marker):
                return False
            boundary['activation']=feature_store.activate_selection(draft_id,upload_ids,bool(view.get('tracking_enabled')))
            return True
        boundary={'phase':'checking','dispatch':dispatch,'approved_view':view}
        handle=send_boundary.set(boundary)
        try:
            async with main.draft_create_lock(view['thread_id']):
                await require_reply_allowed(view)
                await main.verify_mailbox()
                # An opaque transport must be treated conservatively. The Gmail
                # adapter resets this before its own final read and MIME checks.
                receipt=await main.gmail_call('send_review_snapshot',draft_id,source_revision,approval['thread_revision'],intent['raw'])
        except BaseException as exc:
            dispatched=boundary['phase']=='dispatch' or (boundary['phase']=='adapter' and not isinstance(exc,ReviewConflict))
            try:
                await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token,
                                        'unknown' if dispatched else 'blocked')
            finally:
                if boundary['phase']=='rejected' and boundary.get('activation'):
                    try:
                        await asyncio.to_thread(feature_store.deactivate_selection,draft_id,upload_ids,
                                                bool(view.get('tracking_enabled')),boundary['activation'])
                    except Exception as cleanup_exc:
                        logger.warning('Rejected send attachment rollback failed (%s)', type(cleanup_exc).__name__)
            if isinstance(exc,asyncio.CancelledError):raise
            if not dispatched:
                detail=exc.detail if isinstance(exc,HTTPException) else str(exc) if isinstance(exc,ReviewConflict) else None
                raise send_error('blocked',detail) from None
            from app.stability import alert
            alert('send_unknown')
            raise send_error('unknown',status=502) from None
        finally:
            send_boundary.reset(handle)
        # If persistence fails after a successful send, the pre-existing sending
        # record still blocks retries. Never convert a known success into a retry.
        try:
            await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token, 'sent', receipt)
            if boundary['phase']=='adapter':
                await asyncio.to_thread(feature_store.activate_selection,draft_id,upload_ids,bool(view.get('tracking_enabled')))
            await asyncio.to_thread(feature_store.discard_preview,payload.token,actor_id)
            await asyncio.to_thread(feature_store.attach,draft_id,upload_ids)
            if view.get('tracking_enabled'):await asyncio.to_thread(feature_store.activate,draft_id,receipt.get('message_id',''))
            pending=await asyncio.to_thread(feature_store.followup,view['thread_id'])
            if pending.get('state')=='scheduled':
                try:await asyncio.to_thread(feature_store.put_followup,view['thread_id'],{**pending,'state':'done'},pending['revision'])
                except ValueError:pass
            _read_cache.clear()
            await asyncio.to_thread(archive().save_thread, view)
            await asyncio.to_thread(archive().event, view['thread_id'], draft_id, 'sent',
                                    {**receipt, 'to': view['to'], 'cc': view['cc'], 'bcc': view['bcc'],
                                     'subject': view['subject'], 'body': view['body'],
                                     'actor': request.state.actor['username'],'actor_id':request.state.actor['id'],
                                     **{k:v for k,v in view.items() if k.startswith('knowledge_') or k in {'erp_evidence','erp_status','attachment_readings'}}})
        except Exception as exc:
            logger.warning('Sent email audit persistence failed (%s)', type(exc).__name__)
            return {'status': 'sent', 'receipt': receipt, 'warning': '邮件已发送，历史记录写入失败，请保留邮件 ID。'}
        # Reflect a known successful send promptly, so the customer can be found
        # in Replied and receive a supplement without waiting for the mirror tick.
        try:await gmail('read_archived_thread',view['thread_id'])
        except HTTPException:
            return {'status':'sent','receipt':receipt,'warning':'邮件已发送，列表稍后自动同步。请勿重复发送。'}
        return {'status': 'sent', 'receipt': receipt}


@api.get('/history')
async def history(q: str = Query('', max_length=500), offset: int = Query(0, ge=0)):
    return await asyncio.to_thread(archive().search, q, offset)


@api.get('/sent')
async def sent_history(q: str = Query('', max_length=500), offset: int = Query(0, ge=0)):
    return await asyncio.to_thread(archive().search, q, offset, 25, True)


@api.get('/history/{thread_id}')
async def historic_thread(thread_id: str):
    value = await asyncio.to_thread(archive().get_thread, thread_id)
    from app import mail_disposition
    from app.mail_sync import store as mail_store
    mirror=mail_store()
    decisions=await asyncio.to_thread(mail_disposition.audit,mirror,thread_id)
    if not value and decisions:
        value={**(await asyncio.to_thread(mirror.get,thread_id) or {'thread_id':thread_id}),'events':[]}
    if not value:
        raise HTTPException(404, detail='尚无处理记录；仅查看邮件不会存入历史。')
    value['disposition_events']=decisions
    from app.feature_routes import store as feature_store
    for event in value.get('events',[]):
        if event['action']=='sent':event['data']['tracking_status']=await asyncio.to_thread(feature_store().tracking_status,event.get('draft_id') or event['data'].get('draft_id',''))
    from app.document_reading import reading_details
    generation=next((e['data']['attachment_readings'] for e in value.get('events',[]) if e['data'].get('attachment_readings')),[])
    value['attachment_readings']=await asyncio.to_thread(reading_details,thread_id,generation)
    return with_display_fields(value)


@api.get('/mail')
async def mail(q: str = Query('', max_length=500), page_token: str = Query('', max_length=1024), refresh: bool = False):
    from app import stored_mail
    if stored_mail.enabled() and not refresh:
        return await mailbox(state='all',q=q,page_token=page_token,scope='archive')
    return await listing('search_review_threads', (q, page_token), refresh)


@api.get('/mailbox')
async def mailbox(state: Literal['pending', 'replied', 'all', 'notice','no_reply'] = 'pending', q: str = Query('', max_length=500),
                  page_token: str = Query('', max_length=1024), refresh: bool = False, scope: Literal['recent','archive']|None=None,
                  draft_filter: Literal['all','ready','attention']|None=None,
                  channel:Literal['all','official','amazon','shopify']='all',
                  sort:Literal['newest','oldest','waiting']|None=None):
    from app.mail_sync import store
    if channel not in ('all','official'):
        raise HTTPException(409,detail='该独立邮箱渠道未启用。')
    if draft_filter is not None or (sort and state=='pending'):
        draft_filter=draft_filter or 'all'
        if state!='pending':
            raise HTTPException(422,detail='草稿筛选仅适用于待回复会话。')
        cursor = None
        if page_token:
            ms, _, tid = page_token.partition(':')
            if not re.fullmatch(r'[0-9]{1,18}',ms) or not tid:
                raise HTTPException(422,detail='无效列表分页。')
            cursor = (int(ms),tid)
        archive = store()
        result = await asyncio.to_thread(archive.pending_page,q,draft_filter,cursor,100,sort or 'newest')
        return {**result, 'sync':await asyncio.to_thread(archive.status)}
    if page_token and not page_token.isdigit():
        raise HTTPException(422,detail='无效列表分页。')
    archive=store()
    result=await asyncio.to_thread(archive.search,state,q,int(page_token or 0),100,scope,sort)
    return {**result,'next_page_token':str(result['next_offset']) if result['next_offset'] is not None else '',
            'sync':await asyncio.to_thread(archive.status)}


ExportMessageId = Annotated[str, Field(min_length=1, max_length=128)]
ExportSnapshot = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class ExplicitMessages(BaseModel):
    model_config = {'extra': 'forbid'}
    kind: Literal['explicit']
    message_ids: list[ExportMessageId] = Field(max_length=100000)


class AllMatchingMessages(BaseModel):
    model_config = {'extra': 'forbid'}
    kind: Literal['all']
    excluded_message_ids: list[ExportMessageId] = Field(default_factory=list, max_length=100000)


class HistoryExport(BaseModel):
    model_config={'extra':'forbid'}
    format: Literal['txt','xlsx']='xlsx'  # Pre-format clients expect Excel.
    state: Literal['all','notice','no_reply']='all'
    mode: Literal['messages','conversations']='messages'
    scope: Literal['archive','recent']='archive'
    q: str=Field(default='',max_length=500)

    selection: Annotated[ExplicitMessages | AllMatchingMessages, Field(discriminator='kind')] = Field(
        default_factory=lambda: AllMatchingMessages(kind='all'))
    snapshot: ExportSnapshot | None = None

    def filters(self):
        from app.mail_export import MessageSelection
        selected = self.selection
        ids = selected.message_ids if isinstance(selected, ExplicitMessages) else selected.excluded_message_ids
        return self.state, self.q, self.scope, self.mode, MessageSelection(selected.kind, frozenset(ids)), self.snapshot


@api.get('/mailbox/export-messages')
async def export_messages(response: Response, state: Literal['all','notice','no_reply']='all', q: str=Query('',max_length=500),
                          scope: Literal['archive','recent']='archive', mode: Literal['messages','conversations']='messages',
                          offset: int=Query(0,ge=0), limit: int=Query(100,ge=1,le=200),
                          snapshot: ExportSnapshot | None=None):
    from app.mail_export_jobs import message_page
    from app.mail_sync import store
    response.headers['Cache-Control'] = 'no-store'
    return await asyncio.to_thread(message_page, store(), state, q, scope, mode, offset, limit, snapshot)


@api.post('/mailbox/export')
async def export_mailbox(payload:HistoryExport):
    from app.mail_export import export_response
    from app.mail_sync import store
    return await asyncio.to_thread(export_response,store(),*payload.filters(),file_format=payload.format)


@api.get('/mailbox/export-count')
async def export_count(request:Request,state:Literal['all','notice','no_reply']='all',q:str=Query('',max_length=500),
                       scope:Literal['archive','recent']='archive',mode:Literal['messages','conversations']='messages'):
    return await selected_export_count(HistoryExport(state=state,q=q,scope=scope,mode=mode),request)


@api.post('/mailbox/export-count')
async def selected_export_count(payload: HistoryExport, request: Request):
    from app import mail_export_jobs as jobs
    from app.mail_sync import store
    archive=store();owner=request.state.actor['id']
    key=await asyncio.to_thread(jobs.start,archive,owner,payload.filters(),count=True)
    return jobs.status(key,owner,archive.mailbox)


@api.post('/mailbox/export-jobs')
async def start_export(payload:HistoryExport,request:Request):
    from app import mail_export_jobs as jobs
    from app.mail_sync import store
    archive=store();owner=request.state.actor['id']
    key=await asyncio.to_thread(jobs.start,archive,owner,payload.filters(),file_format=payload.format)
    return jobs.status(key,owner,archive.mailbox)


@api.get('/mailbox/export-jobs/{key}')
async def export_status(key:str,request:Request):
    from app.mail_export_jobs import status
    return status(key,request.state.actor['id'],services().get_settings().support_email.lower())


@api.get('/mailbox/export-jobs/{key}/download')
async def download_export(key:str,request:Request):
    from app.mail_export_jobs import status
    return status(key,request.state.actor['id'],services().get_settings().support_email.lower(),download=True)


_thread_fills = {}


async def fill_mirror(mirror, thread_id, *, include_state=False):
    """Share a cold read across detail, profile and prepare without caching write authority."""
    from app import mailboxes
    key=(asyncio.get_running_loop(), mirror.mailbox, mirror.path, thread_id)
    async def fetch():
        existing=await asyncio.to_thread(mirror.get,thread_id)
        if existing is not None:return existing
        client=services().get_gmail_client()
        method='read_archived_thread' if callable(getattr(client,'read_archived_thread',None)) else 'read_review_thread'
        return await gmail(method,thread_id)
    task=_thread_fills.get(key)
    if task is None:
        task=asyncio.create_task(fetch())
        _thread_fills[key]=task
        def clear(done):
            if _thread_fills.get(key) is done:_thread_fills.pop(key,None)
            if not done.cancelled():done.exception()
        task.add_done_callback(clear)
    fetched=await asyncio.shield(task)
    value=await asyncio.to_thread(mirror.get,thread_id,include_state=include_state)
    await asyncio.to_thread(mailboxes.recheck)
    return value or fetched


async def _attachment_value(thread_id, message_id, index):
    from app import mailboxes
    from app.review_attachments import local_attachment
    await asyncio.to_thread(mailboxes.recheck)
    mailbox=services().get_settings().support_email
    try:
        value=await asyncio.to_thread(local_attachment,mailbox,thread_id,message_id,index)
    except AttachmentError as exc:
        raise HTTPException(exc.status_code,detail=str(exc)) from None
    if value is None:
        value=await gmail('read_workbench_attachment',thread_id,message_id,index)
    await asyncio.to_thread(mailboxes.recheck)
    return value


@api.get('/threads/{thread_id}/messages/{message_id}/attachments/{index}')
async def attachment(thread_id: str, message_id: str, index: int, inline_video: bool=False, request: Request=None):
    if len(thread_id) > 128 or len(message_id) > 128 or index < 0:
        raise HTTPException(422, detail='无效附件请求。')
    if inline_video and request is not None:
        from app import mailboxes, video_preview
        await asyncio.to_thread(mailboxes.recheck)
        binding = mailboxes.current.get()
        key = (binding.box['id'] if binding else 'default', services().get_settings().support_email,
               thread_id, message_id, index)
        data, mime, etag = await video_preview.source(key, lambda: _attachment_value(thread_id, message_id, index))
        await asyncio.to_thread(mailboxes.recheck)
        return video_preview.media_response(data, mime, etag, request)
    value = await _attachment_value(thread_id,message_id,index)
    filename = re.sub(r'[\x00-\x1f\x7f/\\]', '_', value['filename'])[:180] or 'attachment'
    safe_video=inline_video and value['mime_type'] in {'video/mp4','video/quicktime','video/webm'}
    mime = value['mime_type'] if value['mime_type'] in IMAGE_TYPES or safe_video else 'application/octet-stream'
    # HTML/SVG/PDF and all non-raster formats are downloads, never active same-origin documents.
    disposition = 'inline' if mime in IMAGE_TYPES or safe_video else 'attachment'
    return Response(value['data'], media_type=mime, headers={
        'Content-Disposition': disposition + "; filename=attachment; filename*=UTF-8''" + quote(filename, safe=''),
        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; sandbox"})


@api.get('/threads/{thread_id}/messages/{message_id}/attachments/{index}/preview')
async def attachment_preview(thread_id: str, message_id: str, index: int, page: int | None = Query(None,ge=0)):
    from app.document_reading import preview, DocumentError
    if len(thread_id)>128 or len(message_id)>128 or index<0:raise HTTPException(422,detail='无效附件请求。')
    value=await _attachment_value(thread_id,message_id,index)
    if value['mime_type'] in {'video/mp4','video/quicktime','video/webm'}:
        return {'kind':'video','filename':value['filename'],'url':f'/review/threads/{quote(thread_id,safe="")}/messages/{quote(message_id,safe="")}/attachments/{index}?inline_video=true'}
    if page is None and value['mime_type'] in IMAGE_TYPES:
        return {'kind':'image','filename':value['filename']}
    try:
        result=await asyncio.to_thread(preview,value['data'],value['filename'],value['mime_type'],page)
    except DocumentError as exc:raise HTTPException(409,detail=str(exc)) from None
    except Exception:raise HTTPException(422,detail='文件无法预览，请检查格式或文件是否损坏。') from None
    if isinstance(result,bytes):
        return Response(result,media_type='image/png',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    return result


# Only in-flight reads are shared. No successful response is a write permit.
_draft_reads = {}
_job_runners = {}


async def _read_current_draft(tid,parent,mid,hint):
    if hint:
        try:
            fresh=await gmail('read_review_draft',hint['draft_id'])
        except HTTPException as exc:
            if exc.status_code!=404:raise
        else:
            # Older adapters may provide no parent metadata. Such a result
            # cannot authorize anything; ask the exact thread+parent lookup.
            if 'parent_rfc_id' not in fresh and 'latest_rfc_id' not in fresh:
                fresh=None
            if fresh is not None and (fresh.get('thread_id')!=tid or fresh.get('id')!=hint['draft_id']
                    or fresh.get('stale') or score_message(fresh)!=mid
                    or fresh.get('parent_rfc_id',fresh.get('latest_rfc_id'))!=parent):
                raise HTTPException(409,detail='草稿归属或来信版本已变化，请刷新会话。')
            if fresh is not None:return fresh
    found=await gmail('find_workbench_draft',tid,parent)
    if found:
        if (found.get('thread_id')!=tid or found.get('stale') or
                (found.get('parent_rfc_id') is not None and found['parent_rfc_id']!=parent) or
                ((found.get('turns') or [{}])[-1].get('id') and score_message(found)!=mid)):
            raise HTTPException(409,detail='草稿对应的客户来信已经变化。')
    return found


def shared_draft_read(operation,identity,reader,*args):
    key=(asyncio.get_running_loop(),services().get_gmail_client(),services().get_settings().support_email,operation,*identity)
    task=_draft_reads.get(key)
    if not task or task.done():
        task=asyncio.create_task(reader(*args))
        _draft_reads[key]=task
        def clear(done):
            if _draft_reads.get(key) is done:_draft_reads.pop(key,None)
            if not done.cancelled():done.exception()
        task.add_done_callback(clear)
    return task


def draft_lookup(tid,parent,mid,hint):
    return shared_draft_read('lookup',(tid,parent,mid),_read_current_draft,tid,parent,mid,hint)


async def verify_current_snapshot(thread_id,message_id,opening=False):
    from app.mail_sync import store
    from app.mail_disposition import active
    mirror=store()
    view=await asyncio.to_thread(mirror.get,thread_id,include_state=True) or await fill_mirror(mirror,thread_id)
    parent=view.get('latest_rfc_id')
    if not parent or score_message(view)!=message_id:
        raise HTTPException(409,detail='来信已有变化，请刷新。')
    if await asyncio.to_thread(active,thread_id,message_id):return {'status':'no_reply'}
    hint=await asyncio.to_thread(archive().draft_hint,thread_id,message_id)
    # Cache only successful first-paint reads. Explicit verification and every
    # mutation still use a live Gmail revision check. Sync changes invalidate the key.
    key=None
    if opening and hint and view.get('gmail_history_id'):
        key=(services().get_gmail_client(),mirror.mailbox,'opening-draft',thread_id,message_id,
             view['gmail_history_id'],hint['draft_id'],hint['source'],hint['body'])
    cached=_read_cache.get(key) if key else None
    fresh=bool(cached and time.monotonic()-cached[0]<30)
    if fresh:
        found=cached[1]
    else:
        found=await asyncio.shield(draft_lookup(thread_id,parent,message_id,hint))
    latest=await asyncio.to_thread(mirror.get,thread_id,include_state=True)
    if fresh and (not latest or latest.get('gmail_history_id')!=view['gmail_history_id']):
        raise HTTPException(409,detail='邮件已更新，请刷新后核对草稿。')
    if latest and score_message(latest)!=message_id:raise HTTPException(409,detail='该线程已有新来信。')
    if await asyncio.to_thread(active,thread_id,message_id):return {'status':'no_reply'}
    if not found:
        if hint:await asyncio.to_thread(archive().forget_hint,thread_id,message_id,hint['draft_id'])
        return {'status':'missing'}
    if key and found and not fresh and latest and latest.get('gmail_history_id')==view['gmail_history_id']:
        if len(_read_cache)>=16:_read_cache.pop(next(iter(_read_cache)))
        _read_cache[key]=(time.monotonic(),found)
    return {'status':'found','raw':found,'hint':hint}


@api.get('/threads/{thread_id}/verified-draft')
async def verified_draft(thread_id:str,message_id:str=Query(min_length=1,max_length=256),opening:bool=False,*,request:Request=None):
    from app import mailboxes, stored_mail
    if opening and stored_mail.enabled():
        return {'status':'unverified'}
    result=await asyncio.shield(shared_draft_read('verify',(thread_id,message_id,opening),
                               verify_current_snapshot,thread_id,message_id,opening))
    await asyncio.to_thread(mailboxes.recheck)
    if result['status']!='found':return result
    saved=await draft_details(result['raw'])
    if saved.get('legacy_machine_placeholder') and not saved.get('reply_body'):
        hint=result['hint']
        if hint:await asyncio.to_thread(archive().forget_hint,thread_id,message_id,hint['draft_id'])
        return {'status':'missing'}
    if stored_mail.enabled() and request is not None:
        from app.feature_routes import draft_composer
        composer=await asyncio.to_thread(draft_composer,saved['id'],result['raw'],request.state.actor['id'])
        await asyncio.to_thread(mailboxes.recheck)
        return {'status':'ready','draft':saved,'composer':composer}
    return {'status':'ready','draft':saved}


class VisibleThreads(BaseModel):
    thread_ids:list[Annotated[str,Field(min_length=1,max_length=256)]]=Field(max_length=100)


@api.post('/mailbox/visible')
async def visible_threads(payload:VisibleThreads):
    from app.mail_sync import store
    return await asyncio.to_thread(store().visible,list(dict.fromkeys(payload.thread_ids)))


class PrepareSelected(AutoDraftConsent):
    message_id:str|None=Field(default=None,min_length=1,max_length=128)


@api.post('/threads/{thread_id}/prepare-reply')
async def prepare_reply(thread_id: str, payload: PrepareSelected):
    return await _prepare_reply(thread_id, payload)


async def _prepare_reply(thread_id: str, payload: PrepareSelected, *, manual_generate: bool = False):
    if not thread_id.strip() or len(thread_id) > 128:
        raise HTTPException(422, detail='无效邮件线程。')
    main = services()
    from app.mail_sync import store as mirror
    from app.quick_reply import first_reply
    from app.customer_profiles import _customer_email
    from app import stored_mail
    from_storage = stored_mail.enabled() and not manual_generate
    local=mirror()
    selected_id=getattr(payload,'message_id',None)
    def local_view():
        return local.get(thread_id,include_state=True) if selected_id else local.get(thread_id)
    view = None if manual_generate else await asyncio.to_thread(local_view)
    from_gmail=view is None
    if manual_generate:
        view=await gmail('read_review_thread',thread_id)
    elif from_gmail:
        if from_storage:
            raise HTTPException(404,detail='工作台尚未同步这封来信。')
        view=await fill_mirror(local,thread_id,include_state=bool(selected_id))
    def ignored(snapshot):
        return {'status':'no_reply','thread':snapshot,'disposition':snapshot['disposition'],'job_id':None}
    def check_selection(snapshot):
        from app.selected_inbound import pending_selection
        from app.mailboxes import recheck
        selected=pending_selection(snapshot,main.get_settings().support_email,thread_id,selected_id)
        recheck()
        decision=selected.get('disposition')
        if from_gmail and not decision:
            from app.mail_disposition import current
            with local.connection() as db:
                decision=current(db,local.mailbox,thread_id,selected_id)
        trailing=selected['turns'][-1].get('id')!=selected_id
        if trailing:
            # Only this read-only presentation is shortened. The full archived
            # timeline and Gmail thread revision retain the notification.
            index=next(i for i,t in enumerate(selected['turns']) if t.get('id')==selected_id)
            selected={**selected,'turns':selected['turns'][:index+1],
                      'subject':selected['selected_message'].get('subject') or selected.get('subject',''),
                      'latest_rfc_id':'','latest_message_id':selected_id}
        if decision and decision['active']:
            return ignored({**selected,'reply_state':'no_reply','disposition':decision})
        if trailing:
            return {'status':'paused','reason':'trailing_notification','thread':selected,'job_id':None}
    if selected_id:
        limited=await asyncio.to_thread(check_selection,view)
        if limited:
            return limited
    def current_disposition():
        if manual_generate:
            # The live view establishes the current turn. Read its disposition
            # directly because the mirror may still describe an older turn.
            return check_selection(view)
        newest=local_view()
        if selected_id and newest and (limited:=check_selection(newest)):
            return limited
        if newest and ((newest.get('turns') or [{}])[-1].get('id')!=(view.get('turns') or [{}])[-1].get('id')):
            raise HTTPException(409,detail='该线程已收到新来信，请刷新后再处理。')
        if newest and newest.get('reply_state')=='no_reply':
            return ignored(newest)
        if from_gmail and not newest:
            from app.mail_disposition import current
            with local.connection() as db:
                decision=current(db,local.mailbox,thread_id,(view.get('turns') or [{}])[-1].get('id'))
            if decision and decision['active']:
                return ignored({**view,'reply_state':'no_reply','disposition':decision})
        return None
    if view.get('reply_state')=='no_reply':
        return ignored(view)
    if from_gmail and not manual_generate and (blocked:=await asyncio.to_thread(current_disposition)):
        return blocked

    turns = view.get('turns') or []
    from app.email_parser import thread_notice
    if reason:=thread_notice(view):
        return {'status':'notice','thread':view,'reason':reason,'job_id':None}
    if not turns or not _customer_email(turns[-1],main.get_settings().support_email):
        raise HTTPException(409,detail='请刷新并选择可回复的客户来信。')
    parent = view.get('latest_rfc_id','')
    if not parent or not turns[-1].get('id'):
        raise HTTPException(409,detail='无法核对最新来信，请刷新后再试。')
    first = first_reply(view,payload.reply_language)
    preparing={'status':'preparing','thread':view,'provisional':first,'job_id':None}
    if from_storage:
        preparing['stored_only'] = True
    # Bound the lookup so a slow Gmail read cannot hold the composer.
    hint=await asyncio.to_thread(archive().draft_hint,thread_id,turns[-1]['id'],stored_metadata=from_storage)
    if hint and not manual_generate:
        if blocked:=await asyncio.to_thread(current_disposition):
            return blocked
        from app import gmail_quota
        delay=0 if from_storage else await asyncio.to_thread(gmail_quota.remaining)
        first.update(hint,**review_quality({'turns':turns, 'body':hint['body']},payload.reply_language))
        if from_storage:
            preparing['stored_review']={'thread_id':thread_id,'message_id':turns[-1]['id'],'snapshot_id':hint['snapshot_id']}
            first['saved_envelope']=stored_envelope(hint,view)
            first.pop('gmail_revision',None)
            first.pop('snapshot_id',None)
        return {**preparing,'verification_required':True,'verification_retry_after':delay}
    if not manual_generate:
        from app.inbound_drafts import active_job
        running=await asyncio.to_thread(active_job,main.get_operations(),main.get_settings().support_email.lower(),
                                        thread_id,turns[-1]['id'])
        if running:
            from app.reply_quality import background_reply_request, target_language
            automatic_language = target_language(turns, background_reply_request(running['payload'], turns))
            if payload.reply_language in ('auto', automatic_language):
                return await asyncio.to_thread(current_disposition) or {**preparing,'job_id':running['id']}
    if from_storage:
        return {**preparing,'status':'paused','reason':'waiting_for_saved_draft'}
    lookup=draft_lookup(thread_id,parent,turns[-1]['id'],hint)
    done,_=await asyncio.wait({lookup},timeout=.85)
    from app.away_receipt import receipt
    away=receipt(turns[-1])
    if away and not done:
        await asyncio.shield(lookup)  # A slow lookup must not replace an existing draft.
        done={lookup}
    if done and not lookup.exception() and (existing:=lookup.result()):
        saved=await draft_details(existing,payload.reply_language)
        if away or not saved.get('legacy_machine_placeholder') or saved.get('reply_body'):
            return await asyncio.to_thread(current_disposition) or {'status':'ready','draft':saved}
    if done and lookup.exception():
        # Read errors are not evidence of absence. No job or blind retry.
        raise lookup.exception()
    if blocked:=await asyncio.to_thread(current_disposition):
        return blocked
    from app.mail_ad_gate import already_confirmed
    if away:
        return {'status':'paused','reason':'away_receipt','thread':view,'job_id':None}
    if done and await asyncio.to_thread(already_confirmed, view, main.get_settings().support_email, thread_id):
        return {'status':'paused','reason':'promotion','thread':view,'job_id':None}
    if manual_generate:
        main.require_llm()
        if not main.get_settings().worker_enabled:
            raise HTTPException(503, detail={'code':'worker_disabled','message':'后台任务处理器未启用。'})
    elif not main.get_settings().llm_api_key:
        return {**preparing,'reason':'model_unavailable'}
    # check_selection already verified the selected message and blocked trailing turns.
    return await _enqueue_selected_reply(thread_id, selected_id or turns[-1]['id'], payload.reply_language,
                                         preparing, current_disposition, manual_generate=manual_generate)


async def _enqueue_selected_reply(thread_id, message_id, reply_language, preparing, current_disposition,
                                  *, manual_generate=False):
    # Selection explicitly authorizes this one thread, including an old pending
    # thread. Existing manual drafts are preserved; only one Agent reply is made.
    from app.mailboxes import current, recheck, version
    main=services()
    binding=current.get()
    mailbox=main.get_settings().support_email
    job_payload={'mailbox':mailbox.lower(),'thread_id':thread_id,'message_id':message_id,'reply_language':reply_language,
                 'mailbox_revision':version(),'requester':binding.actor_id if binding else ''}
    dedupe=f"workbench-prepare:{mailbox}:{thread_id}:{message_id}:{reply_language}:{preparing['provisional']['language']}"
    if manual_generate:
        await asyncio.to_thread(recheck)
        job_payload['requester_session']=binding.session_hash
        dedupe+=f':manual:{binding.actor_id}:{binding.session_hash}:{version()}'
    for _ in range(20):
        try:
            job, _ = await asyncio.to_thread(main.get_operations().enqueue,'workbench_prepare',job_payload,dedupe)
        except (RuntimeError,OSError):
            return preparing
        if job['status'] in ('queued', 'running'):
            break
        # Only an explicit new selection reaches here, never a background GET.
        dedupe += ':'+job['id']+':'+str(job['updated_at'])
    else:
        raise HTTPException(409, detail='这封邮件的起草重试次数过多，请检查任务记录。')
    if blocked:=await asyncio.to_thread(current_disposition):
        await asyncio.to_thread(main.get_operations().skip_selected_jobs,mailbox.lower(),thread_id,message_id)
        return blocked
    if job['status']=='queued':
        start_selected_job(job['id'])
    return {**preparing,'job_id':job['id']}


class PriorityEdit(BaseModel):
    message_id:str=Field(min_length=1,max_length=256)
    revision:str=Field(max_length=64)
    priority:Annotated[int,Field(strict=True,ge=1,le=5)]|None
    reason:str=Field(default='',max_length=240)


@api.get('/threads/{thread_id}/priority')
async def thread_priority(thread_id:str,message_id:str=Query(min_length=1,max_length=256)):
    from app.mail_sync import store
    return await asyncio.to_thread(store().turn_rating,thread_id,message_id)


@api.put('/threads/{thread_id}/priority')
async def change_thread_priority(thread_id:str,payload:PriorityEdit,request:Request):
    from app.mail_sync import store
    reason=payload.reason.strip()
    if payload.priority is not None and not reason:
        raise HTTPException(422,'请填写本轮人工更正理由。')
    edit=(payload.revision,payload.priority,reason,request.state.actor['id'])
    async with services().draft_create_lock(thread_id):
        return await services().run_to_completion(
            store().turn_rating, thread_id, payload.message_id, edit=edit
        )


@api.get('/history-text/search')
async def history_text_search(q:str=Query(min_length=1,max_length=200),after:str=Query('',max_length=128),
                              retained:bool=False,version:str=Query('',max_length=64)):
    from app import history_tiers, mailboxes
    if not q.strip():raise HTTPException(422,'请填写搜索词。')
    result=await asyncio.to_thread(history_tiers.search_page,history_tiers.local_archive(),q,after,retained,version)
    await asyncio.to_thread(mailboxes.recheck)
    return result


@api.get('/history-text/original')
async def history_text_original(thread:str=Query(min_length=1,max_length=128),version:str=Query('',max_length=64),summarize:bool=False):
    from app import history_tiers, mailboxes
    result=await asyncio.to_thread(history_tiers.local_document,history_tiers.local_archive(),thread,version,summarize)
    await asyncio.to_thread(mailboxes.recheck)
    if result is None:raise HTTPException(404,'本机没有该版本的原文。')
    return result


@api.get('/history-text/source')
async def history_text_source(thread:str=Query(min_length=1,max_length=128),version:str=Query('',max_length=64)):
    from app import history_tiers, mailboxes
    content=await asyncio.to_thread(history_tiers.source_bytes,history_tiers.local_archive(),thread,version)
    await asyncio.to_thread(mailboxes.recheck)
    if content is None:raise HTTPException(404,'本机没有该邮件的 Gmail 源记录。')
    return Response(content,media_type='application/json',headers={'Content-Disposition':'attachment; filename="gmail-source.json"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@api.get('/threads/{thread_id}')
async def thread(request: Request, thread_id: str, message_id:Annotated[str|None,Query(min_length=1,max_length=128)]=None):
    from app.mail_sync import store
    from app.reading_routes import decorate
    from app.chinese_reading import enabled as reading_enabled
    from app import mailboxes, stored_mail
    mirror=store()
    if message_id is not None:
        from app.selected_inbound import select
        from app.workbench_channels import attributes
        value=await asyncio.to_thread(mirror.get,thread_id,include_state=True,history=True)
        if value is None:
            if stored_mail.enabled():
                raise HTTPException(404,detail='工作台尚未同步这封来信。')
            value=await fill_mirror(mirror,thread_id,include_state=True)
        if stored_mail.enabled():
            from app.document_reading import ENGINE
            value={**value,'attachment_readings':await asyncio.to_thread(mirror.message_readings,thread_id,ENGINE)}
        selected=await decorate(mirror,select(with_display_fields(value),mirror.mailbox,thread_id,message_id),
                                actor=request.state.actor)
        binding=mailboxes.current.get()
        await asyncio.to_thread(mailboxes.recheck)
        return {**selected,**attributes(selected),'mailbox_id':binding.box['id'] if binding else 'default'}
    value=await asyncio.to_thread(mirror.get,thread_id,history=True,include_state=reading_enabled())
    if not value:
        if stored_mail.enabled():
            raise HTTPException(404,detail='工作台尚未同步这封来信。')
        value=await fill_mirror(mirror,thread_id)
    from app.workbench_channels import attributes
    if stored_mail.enabled():
        from app.document_reading import ENGINE
        value={**value,'attachment_readings':await asyncio.to_thread(mirror.message_readings,thread_id,ENGINE)}
    decorated=await decorate(mirror,with_display_fields(value),actor=request.state.actor)
    await asyncio.to_thread(mailboxes.recheck)
    return {**decorated,**attributes(value)}


@api.get('/threads/{thread_id}/customer-history')
async def customer_history(thread_id: str, page_token: str = Query('',max_length=1024)):
    if len(thread_id)>128:raise HTTPException(422,detail='无效对话。')
    from app import mailboxes, stored_mail
    if stored_mail.enabled():
        from app.customer_history import saved
        from app.mail_sync import store
        if page_token and not re.fullmatch(r'[0-9]{1,9}',page_token):
            raise HTTPException(422,detail='历史分页已更新，请重新展开。')
        result = await asyncio.to_thread(saved,store(),thread_id,int(page_token or 0))
        await asyncio.to_thread(mailboxes.recheck)
        return result
    return await listing('search_customer_threads',(thread_id,page_token),False)


@api.post('/threads/{thread_id}/generate')
async def generate(thread_id: str, request: Request,
                   selected_message_id: Annotated[str, Query(min_length=1, max_length=128)],
                   confirmed: bool = False):
    actor=request.state.actor
    if actor['id']=='operator' or actor['role'] not in ('admin','staff'):
        raise HTTPException(403, detail='请以有权处理此邮箱的工作台账号登录。')
    if not confirmed:
        raise HTTPException(422, detail='需明确确认将该邮件及上下文交给已配置的模型起草。')
    main = services()
    main.require_manual_generate()
    main.require_gmail()
    result=await _prepare_reply(thread_id, PrepareSelected(confirmed=True, message_id=selected_message_id),
                                manual_generate=True)
    if result.get('status')=='ready':
        return result
    job_id=result.get('job_id')
    if not job_id:
        if result['status']=='preparing':
            raise HTTPException(503, detail={'code':'queue_unavailable','message':'任务未保存，请稍后重试。'})
        raise HTTPException(409, detail='所选来信当前不可起草，请刷新后核对。',
                            headers={'X-Reply-State':result.get('reason') or result['status']})
    return {'job_id':job_id,'status_url':'/review/jobs/'+job_id}


@api.get('/jobs/{job_id}')
async def job_status(job_id: str, request: Request):
    main=services()
    job=await asyncio.to_thread(main.get_operations().get,'job:'+job_id)
    if not job or ('requester_session' in job['payload'] and job['payload'].get('requester')!=request.state.actor['id']):
        raise HTTPException(404, detail='任务不存在')
    return main.public_job(job)


router.include_router(api)
