"""Authenticated human workbench. Sending is never exposed to model tools or jobs."""
from __future__ import annotations
import asyncio
import contextlib
import logging
import base64
import hashlib
import hmac
import json
import time
import os
import re
import uuid
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.review_archive import ReviewArchive
from app.review_mail import ReviewConflict
from app.reply_quality import review_quality
from app.mail_display import with_display_fields, split_quoted_content

logger = logging.getLogger('ikarao.review')
router = APIRouter()
_bootstrap_used = False
COOKIE = 'ikarao_workbench'
_profile_owner = None
_profile_checked = 0.0
_read_cache = {}
_rewrite_lock = asyncio.Lock()


def session_valid(value: str) -> bool:
    try:
        payload, signature = value.split('.')
        secret = services().get_settings().cron_shared_secret
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        data = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        return bool(hmac.compare_digest(signature, expected) and data['expires'] > time.time()
                    and data['mailbox'] == services().get_settings().support_email)
    except Exception:
        return False


def session_value() -> str:
    s = services().get_settings()
    payload = base64.urlsafe_b64encode(json.dumps({'mailbox': s.support_email, 'expires': time.time() + 12*3600}).encode()).decode().rstrip('=')
    return payload + '.' + hmac.new(s.cron_shared_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def services():
    from app import main
    return main


def archive() -> ReviewArchive:
    s = services().get_settings()
    if s.state_backend != 'sqlite':
        raise HTTPException(503, detail='当前历史工作台使用本机持久化数据库；云端部署前需配置独立持久化档案存储。')
    path = os.getenv('REVIEW_DB_PATH') or str(Path(s.operations_db_path).parent / 'review-history.db')
    return ReviewArchive(path)


async def access(request: Request, response: Response):
    if session_valid(request.cookies.get(COOKIE, '')):
        await services().require_secret(services().get_settings().cron_shared_secret)
    else:
        await services().require_secret(request.headers.get('x-cron-secret'))
    origin = request.headers.get('origin')
    if origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
        raise HTTPException(403, detail='请从当前工作台提交操作。')
    response.headers['Cache-Control'] = 'no-store'
    archive()  # Do not pretend ephemeral Cloud Run storage is durable history.


@contextlib.asynccontextmanager
async def writer():
    main = services()
    ops, owner = main.get_mailbox_operations(), uuid.uuid4().hex
    if not await asyncio.to_thread(ops.acquire, 'mailbox-work', owner, 900):
        raise HTTPException(409, detail='Agent 正在处理邮箱，请稍后再试。')
    try:
        yield
    finally:
        await asyncio.to_thread(ops.release, 'mailbox-work', owner)


async def gmail(method, *args):
    global _profile_owner, _profile_checked
    main = services()
    try:
        owner = (main.get_gmail_client(), main.get_settings().support_email)
        # Cache identity only for reads. All mutation/prepare/send paths and
        # generation recheck the real profile; draft/conversation revisions
        # used for sending are never served from this cache.
        read_only = method in ('list_review_drafts', 'read_review_draft', 'search_review_threads', 'read_review_thread', 'get_profile')
        if not read_only or _profile_owner != owner or time.monotonic() - _profile_checked > 60:
            profile = await main.verify_mailbox()
            _profile_owner, _profile_checked = owner, time.monotonic()
            if method == 'get_profile':
                return profile
        elif method == 'get_profile':
            return {'emailAddress': owner[1]}
        return await main.gmail_call(method, *args)
    except ReviewConflict as exc:
        raise HTTPException(409, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        code = getattr(getattr(exc, 'resp', None), 'status', None)
        if code == 404:
            raise HTTPException(404, detail='邮件或草稿已不存在，请刷新列表。')
        logger.warning('Workbench Gmail operation failed (%s)', type(exc).__name__)
        raise HTTPException(502, detail=main.safe_error(exc))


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


async def draft_details(value: dict):
    generated = await asyncio.to_thread(archive().generated_drafts, [value['id']])
    return with_display_fields({**value, **review_quality(value), 'draft_source': 'agent' if value['id'] in generated else 'gmail'})


@router.get('/workbench', include_in_schema=False)
async def page():
    nonce = uuid.uuid4().hex
    text = (Path(__file__).parent / 'static' / 'workbench.html').read_text()
    return HTMLResponse(text.replace('__NONCE__', nonce), headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"})


class Login(BaseModel):
    secret: str = Field(default='', max_length=512)
    bootstrap: str = Field(default='', max_length=128)


@router.post('/review/connect', include_in_schema=False)
async def connect(payload: Login, request: Request, response: Response):
    global _bootstrap_used
    origin = request.headers.get('origin')
    if not origin or origin.rstrip('/') != str(request.base_url).rstrip('/'):
        raise HTTPException(403, detail='请从本机工作台登录。')
    accepted = await asyncio.to_thread(services().get_operations().consume_review_login, payload.bootstrap) if payload.bootstrap else False
    if accepted:
        await services().require_secret(services().get_settings().cron_shared_secret)
        _bootstrap_used = True
    else:
        await services().require_secret(payload.secret)
    response.set_cookie(COOKIE, session_value(), httponly=True, samesite='strict',
                        secure=request.url.scheme == 'https', max_age=12*3600)
    response.headers['Cache-Control'] = 'no-store'
    return {'connected': True}


@router.post('/review/disconnect', include_in_schema=False)
async def disconnect(response: Response):
    response.delete_cookie(COOKIE)
    return {'connected': False}


api = APIRouter(prefix='/review', dependencies=[Depends(access)], tags=['6 · 人工审核工作台'])


class Edit(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    body: str = Field(min_length=1, max_length=200000)
    body_mode: Literal['full', 'reply'] = 'full'


class Prepare(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    thread_revision: str = Field(pattern=r'^[a-f0-9]{64}$')


class Confirm(BaseModel):
    token: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: Literal[True]


@api.post('/start-link')
async def start_link():
    token = await asyncio.to_thread(services().get_operations().create_review_login)
    return {'path': '/workbench#connect=' + token}


@api.get('/status')
async def status():
    s = services().get_settings()
    await gmail('get_profile')
    return {'mailbox': s.support_email, 'send_enabled': os.getenv('HUMAN_SEND_ENABLED', '').lower() == 'true',
            'model_provider': s.llm_provider, 'model_host': urlsplit(s.llm_base_url).hostname,
            'archive_total': (await asyncio.to_thread(archive().search))['total']}


@api.get('/drafts')
async def drafts(page_token: str = Query('', max_length=1024), refresh: bool = False):
    value = await listing('list_review_drafts', (page_token,), refresh)
    generated = await asyncio.to_thread(archive().generated_drafts, [d['id'] for d in value['drafts']])
    return {**value, 'drafts': [{**d, 'draft_source': 'agent' if d['id'] in generated else 'gmail'} for d in value['drafts']]}


@api.get('/drafts/{draft_id}')
async def draft(draft_id: str):
    value = await gmail('read_review_draft', draft_id)
    await asyncio.to_thread(archive().save_thread, value)
    return await draft_details(value)


@api.put('/drafts/{draft_id}')
async def edit(draft_id: str, payload: Edit):
    async with writer():
        previous = await gmail('read_review_draft', draft_id)
        if previous['revision'] != payload.revision:
            raise HTTPException(409, detail='草稿已修改，请刷新后再编辑。')
        # New UI edits the authored reply. Preserve the exact quoted suffix
        # server-side; never trust a browser-provided hidden history block.
        body = payload.body
        if payload.body_mode == 'reply':
            _, quoted = split_quoted_content(previous['body'])
            body += quoted
        if len(body) > 200000:
            raise HTTPException(422, detail='完整草稿过长，请在 Gmail 中编辑。')
        value = await gmail('update_review_draft', draft_id, payload.revision, body)
        await asyncio.to_thread(archive().save_thread, value)
        await asyncio.to_thread(archive().event, value['thread_id'], draft_id, 'edited',
                                {'before': previous['body'], 'after': value['body'],
                                 'to': value['to'], 'cc': value['cc'], 'bcc': value['bcc'], 'subject': value['subject']})
        _read_cache.clear()
        return await draft_details(value)


class Rewrite(BaseModel):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    reply_language: Literal['auto', 'de', 'en', 'fr', 'es', 'it', 'pt', 'nl', 'zh', 'ja', 'ko'] = 'auto'
    confirmed: Literal[True]


@api.post('/drafts/{draft_id}/rewrite')
async def rewrite(draft_id: str, payload: Rewrite):
    main = services()
    main.require_gmail()
    main.require_llm()
    if _rewrite_lock.locked():
        raise HTTPException(409, detail='已有一封邮件正在重新起草，请等待完成。')
    async with _rewrite_lock:
        before = await gmail('read_review_draft', draft_id)
        if before['revision'] != payload.revision:
            raise HTTPException(409, detail='草稿已修改，请刷新后再起草。')
        ctx = await gmail('fetch_thread_context', before['thread_id'])
        if ctx.get('skip') or ctx.get('manual_review_reason'):
            raise HTTPException(409, detail='该对话目前不适合自动起草，请人工核查最新来信和收件人。')
        result = await main.get_agent_runner().process_ticket({**ctx, 'reply_language': payload.reply_language})
        if result.get('processing_error') or not result.get('draft_reply', '').strip():
            raise HTTPException(502, detail='模型未能生成完整回复。原草稿保持不变，请稍后重试。')
        # Same separation used by automatic Gmail draft creation: internal
        # escalation notes stay in the audit panel, never in customer prose.
        customer_body = re.sub(r'^\s*\[INTERNAL NOTE:.*?\]\s*\n\s*---\s*\n', '',
                               result['draft_reply'], count=1, flags=re.S)
        if customer_body.lstrip().startswith('[INTERNAL NOTE') or not customer_body.strip():
            raise HTTPException(502, detail='回复含有未能分离的内部备注，请人工处理。原草稿未修改。')
        fresh = await gmail('read_review_draft', draft_id)
        if fresh['revision'] != before['revision'] or fresh['thread_revision'] != before['thread_revision']:
            raise HTTPException(409, detail='起草期间邮件或草稿已更新，请刷新后再处理。')
        await asyncio.to_thread(archive().save_thread, fresh)
        await asyncio.to_thread(archive().event, before['thread_id'], draft_id, 'generated_preview',
                               {**result, 'requested_language': payload.reply_language})
        return {'body': customer_body, 'internal_summary': result.get('internal_summary', ''),
                'revision': before['revision'], **review_quality({**fresh, 'body': customer_body}),
                'saved': False}


def require_send():
    if os.getenv('HUMAN_SEND_ENABLED', '').lower() != 'true':
        raise HTTPException(403, detail='当前实例未开启人工发送，请使用本机工作台启动脚本。')


@api.post('/drafts/{draft_id}/prepare-send')
async def prepare(draft_id: str, payload: Prepare):
    require_send()
    async with writer():
        view = await gmail('prepare_review_send', draft_id, payload.revision, payload.thread_revision)
        main = services()
        approval = await asyncio.to_thread(main.get_operations().prepare_human_send,
            main.get_settings().support_email, draft_id, payload.revision, payload.thread_revision)
        if not approval:
            raise HTTPException(409, detail='这份草稿已发送或发送结果尚待确认，请先核查发送记录。')
    return {'token': approval['token'], 'expires_at': approval['expires_at'],
            'mailbox': main.get_settings().support_email, 'draft': view}


@api.post('/drafts/{draft_id}/send')
async def send(draft_id: str, payload: Confirm):
    require_send()
    main = services()
    mailbox, ops = main.get_settings().support_email, main.get_operations()
    async with writer():
        approval = await asyncio.to_thread(ops.claim_human_send, mailbox, draft_id, payload.token)
        if not approval:
            raise HTTPException(409, detail='发送确认已过期、已使用或结果待核查。请先刷新记录，勿重复发送。')
        if approval['state'] == 'sent':
            return {'status': 'sent', 'receipt': approval['receipt'], 'duplicate_click': True}
        # Validation errors are known to occur before a Gmail write.
        try:
            view = await gmail('prepare_review_send', draft_id, approval['revision'], approval['thread_revision'])
        except BaseException:
            await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token, 'blocked')
            raise
        try:
            receipt = await gmail('send_review_draft', draft_id, approval['revision'], approval['thread_revision'])
        except BaseException:
            await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token, 'unknown')
            # A timeout can happen after Gmail accepted the send. Never auto-retry.
            raise HTTPException(502, detail='发送结果未确认。请先到 Gmail 已发送中核查；系统已阻止重复发送此草稿。')
        # If persistence fails after a successful send, the pre-existing sending
        # record still blocks retries. Never convert a known success into a retry.
        try:
            await asyncio.to_thread(ops.finish_human_send, mailbox, draft_id, payload.token, 'sent', receipt)
            _read_cache.clear()
            await asyncio.to_thread(archive().save_thread, view)
            await asyncio.to_thread(archive().event, view['thread_id'], draft_id, 'sent',
                                    {**receipt, 'to': view['to'], 'cc': view['cc'], 'bcc': view['bcc'],
                                     'subject': view['subject'], 'body': view['body']})
        except Exception as exc:
            logger.warning('Sent email audit persistence failed (%s)', type(exc).__name__)
            return {'status': 'sent', 'receipt': receipt, 'warning': '邮件已发送，历史记录写入失败，请保留邮件 ID。'}
        return {'status': 'sent', 'receipt': receipt}


@api.get('/history')
async def history(q: str = Query('', max_length=500), offset: int = Query(0, ge=0)):
    return await asyncio.to_thread(archive().search, q, offset)


@api.get('/history/{thread_id}')
async def historic_thread(thread_id: str):
    value = await asyncio.to_thread(archive().get_thread, thread_id)
    if not value:
        raise HTTPException(404, detail='尚无本地历史记录，请先从邮箱载入该对话。')
    return with_display_fields(value)


@api.get('/mail')
async def mail(q: str = Query('', max_length=500), page_token: str = Query('', max_length=1024), refresh: bool = False):
    return await listing('search_review_threads', (q, page_token), refresh)


@api.get('/threads/{thread_id}')
async def thread(thread_id: str):
    value = await gmail('read_review_thread', thread_id)
    await asyncio.to_thread(archive().save_thread, value)
    return value


@api.post('/threads/{thread_id}/generate')
async def generate(thread_id: str, confirmed: bool = False):
    if not confirmed:
        raise HTTPException(422, detail='需明确确认将该邮件及上下文交给已配置的模型起草。')
    main = services()
    main.require_gmail()
    main.require_llm()
    if not thread_id.strip() or len(thread_id) > 128:
        raise HTTPException(422, detail='无效邮件线程。')
    job, _ = await main.enqueue_job('scan', {'thread_ids': [thread_id], 'max_threads': 1, 'dry_run': False})
    return {'job_id': job['id'], 'status_url': '/jobs/' + job['id']}


@api.get('/jobs/{job_id}')
async def job_status(job_id: str):
    return await services().get_job(job_id)


router.include_router(api)
