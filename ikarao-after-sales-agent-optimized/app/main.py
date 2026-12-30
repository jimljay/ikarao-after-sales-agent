from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import inspect
import json
import logging
import os
import ssl
import time
import uuid
from contextvars import ContextVar
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.agent_runner import AfterSalesAgentRunner, SAFETY_HOLDING_REPLIES, apply_safety_guardrails
from app.config import Settings
from app.diagnostics import check_connection, configuration_status, error_code_for_response, safe_error, valid_secret
from app.gmail_client import GmailServiceClient
from app import gmail_quota
from app.operations import OperationsStore
from app.simulation import EXAMPLES, SimulateTicketRequest, build_context
from app.state_store import build_state_store
from app.version import VERSION
from app import mailboxes, stability
from functools import lru_cache

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ikarao.after_sales")
request_id: ContextVar[str] = ContextVar('request_id', default='')
_settings = None
_gmail_client = None
_state_store = None
_agent_runner = None
_operations = None
_mailbox_operations = None
def transport_lock(lane):
    loop=asyncio.get_running_loop()
    if not hasattr(loop,'_gmail_locks'):
        loop._gmail_locks={}
    s=get_settings()
    return loop._gmail_locks.setdefault((s.operations_db_path,s.support_email,lane),asyncio.Lock())
_wake_worker = asyncio.Event()
_last_checks: dict = {}


def get_settings() -> Settings:
    bound=mailboxes.current.get()
    return bound.settings if bound else base_settings()


def base_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def get_operations() -> OperationsStore:
    bound=mailboxes.current.get()
    return mailboxes.operations(bound.box) if bound else base_operations()


def base_operations() -> OperationsStore:
    global _operations
    if _operations is None:
        s = base_settings()
        _operations = OperationsStore(s.state_backend, s.operations_db_path)
    return _operations


def get_mailbox_operations() -> OperationsStore:
    """Optional shared writer lease when local versions use separate queues."""
    global _mailbox_operations
    s = get_settings()
    path = os.getenv("MAILBOX_LEASE_DB_PATH", "").strip()
    if (mailboxes.current.get() and mailboxes.current.get().box["id"]!="default") or not path or s.state_backend != "sqlite" or path == s.operations_db_path:
        return get_operations()
    if _mailbox_operations is None:
        _mailbox_operations = OperationsStore("sqlite", path)
    return _mailbox_operations


@lru_cache(maxsize=64)
def mailbox_state(path):
    return build_state_store('sqlite',path)


def get_state_store():
    if mailboxes.current.get() and mailboxes.current.get().box['id']!='default':
        return mailbox_state(get_settings().sqlite_db_path)
    global _state_store
    if _state_store is None:
        s = get_settings()
        _state_store = build_state_store(s.state_backend, s.sqlite_db_path)
    return _state_store


def get_agent_runner():
    from app.mail_ad_gate import before_draft
    if get_settings() is not base_settings():
        return AfterSalesAgentRunner(get_settings(), mail_intake=before_draft)
    global _agent_runner
    if _agent_runner is None:
        _agent_runner = AfterSalesAgentRunner(get_settings(), mail_intake=before_draft)
    return _agent_runner


def build_gmail(s):
    if configuration_status(s)["gmail"]["missing"]:
        raise RuntimeError("Gmail is not configured")
    return GmailServiceClient(
        client_id=s.gmail_client_id, client_secret=s.gmail_client_secret,
        refresh_token=s.gmail_refresh_token, support_email=s.support_email,
        min_attachment_bytes=s.min_attachment_bytes, label_map=s.label_map,
        processed_label=s.label_processed,
        download_images=s.llm_supports_vision or s.llm_provider == "gemini",
        download_videos=s.llm_provider == "gemini",
    )


@lru_cache(maxsize=32)
def mailbox_client(path, identity, revision, credential_key):
    return build_gmail(get_settings())


def get_gmail_client():
    global _gmail_client
    s=get_settings()
    if s is not base_settings():
        from app.workbench_users import digest
        # A cached Google client owns its refresh credentials. Do not reuse it
        # after client-secret rotation or restoring a different grant.
        credential_key=digest('\0'.join((s.gmail_client_id,s.gmail_client_secret,s.gmail_refresh_token)))
        return mailbox_client(s.operations_db_path,s.support_email,mailboxes.version(),credential_key)
    if _gmail_client is None:
        _gmail_client=build_gmail(s)
    return _gmail_client


_held_leases = ContextVar('held_leases', default=())
_worker_job = ContextVar('worker_job',default=None)


def verify_leases():
    job=_worker_job.get()
    if job:
        operations,job_id,job_owner=job
        if not operations.renew(job_id,job_owner,900):
            raise HTTPException(409,detail='任务已变更，停止写入。')
    for ops,key,owner,ttl in _held_leases.get():
        if not ops.renew_lease(key,owner,ttl):
            raise HTTPException(409,detail='操作租约已失效，请刷新后重试。')


async def run_to_completion(fn, *args, **kwargs):
    """Keep the caller's lock until the thread exits, even on repeated cancellation."""
    call = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    return await _finish_locked_call(call)


async def _finish_locked_call(call):
    cancelled = None
    while not call.done():
        try:
            await asyncio.shield(call)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        with contextlib.suppress(Exception):
            call.result()
        raise cancelled
    return call.result()


@contextlib.asynccontextmanager
async def resource_lease(keys,*,wait_seconds=10,ttl=180):
    ops,owner=get_mailbox_operations(),uuid.uuid4().hex
    deadline=time.monotonic()+wait_seconds
    key=None
    while not key:
        for candidate in keys:
            # A late successful acquire needs compensation before we can exit.
            acquire_call = asyncio.create_task(asyncio.to_thread(ops.acquire, candidate, owner, ttl))
            cancelled = None
            while not acquire_call.done():
                try:
                    await asyncio.shield(acquire_call)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            if cancelled is not None:
                with contextlib.suppress(Exception):
                    if acquire_call.result():
                        await run_to_completion(ops.release, candidate, owner)
                raise cancelled
            if acquire_call.result():
                key=candidate
                break
        if key:break
        if time.monotonic()>=deadline:
            raise HTTPException(409,detail='该资源正在处理中，请稍后重试。')
        await asyncio.sleep(.15)
    async def renew():
        while True:
            await asyncio.sleep(min(ttl/3,30))
            if not await asyncio.to_thread(ops.renew_lease,key,owner,ttl):
                return
    heartbeat=asyncio.create_task(renew())
    handle=_held_leases.set((*_held_leases.get(),(ops,key,owner,ttl)))
    try:
        yield
    finally:
        _held_leases.reset(handle)
        heartbeat.cancel()
        # Consume the heartbeat's own cancellation separately from the caller's.
        stopped = asyncio.gather(heartbeat, return_exceptions=True)
        cancelled = None
        while not stopped.done():
            try:
                await asyncio.shield(stopped)
            except asyncio.CancelledError as exc:
                cancelled = exc
        await run_to_completion(ops.release, key, owner)
        if cancelled is not None:
            raise cancelled


def draft_create_lock(thread_id, *, phase='create', wait_seconds=10, ttl=180):
    return resource_lease(['draft-'+phase+':'+get_settings().support_email+':'+thread_id],
                          wait_seconds=wait_seconds,ttl=ttl)


@contextlib.asynccontextmanager
async def generation_slot(kind,target):
    # The resource fence comes before a slot so competing edits on one
    # resource cannot starve unrelated mail. Both are shared across workers.
    async with draft_create_lock(target,phase=kind,wait_seconds=650,ttl=90):
        async with resource_lease(['generation-slot:'+get_settings().support_email+':'+str(i)
                                  for i in range(3)],wait_seconds=650,ttl=90):
            from app.stability_scope import followup
            token=followup.set(kind=='followup')
            try:
                yield
            finally:
                followup.reset(token)


from app import gmail_scheduler
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
_gmail_workers = ThreadPoolExecutor(max_workers=12,thread_name_prefix='gmail-http')

_IDEMPOTENT_READ_METHODS = frozenset({
    'get_profile', 'archive_profile', 'read_review_draft', 'read_review_draft_bundle',
    'read_review_draft_light', 'read_review_thread', 'list_review_drafts', 'list_workbench_threads',
    'search_review_threads', 'find_workbench_draft', 'read_workbench_attachment', 'fetch_thread_context',
    'list_candidate_page', 'archive_sync_page', 'archive_history_changes', 'archive_retry_one',
    'get_latest_message_id', 'thread_has_draft_for_rfc_id', 'check_sent_marker', 'prepare_review_snapshot',
})
_AUTO_SCAN_READ_METHODS = frozenset({
    'get_profile', 'list_candidate_page', 'fetch_thread_context', 'thread_has_draft_for_rfc_id',
    'get_latest_message_id', 'find_workbench_draft',
})


@contextlib.asynccontextmanager
async def _transport_slot(lane):
    lock = transport_lock(lane)
    limit = gmail_scheduler.deadline.get()
    if limit is None:
        await lock.acquire()
    else:
        try:
            await asyncio.wait_for(lock.acquire(),timeout=max(0,limit-time.monotonic()))
        except asyncio.TimeoutError:
            raise gmail_scheduler.WindowEnded('sync_time_budget') from None
    try:
        yield
    finally:
        lock.release()


async def gmail_call(method: str, *args, **kwargs):
    # The discovery client/httplib2 connection is not thread-safe. Serialize it and
    # finish an in-flight write before releasing the worker lease on shutdown.
    mirror=method in {'archive_sync_page','archive_history_changes','archive_retry_one','archive_profile'}
    lane='mirror' if mirror else 'document' if method=='prepare_document_files' else 'interactive'
    priority='auto_scan' if lane=='interactive' and (stability.background.get() or gmail_scheduler.lane.get()=='auto_scan') else lane
    # Background scans have their own read transport. Keep existing write serialization.
    read_lane='auto_scan' if priority=='auto_scan' and method in _AUTO_SCAN_READ_METHODS else lane
    async with _transport_slot(read_lane):
        if method in {'create_thread_draft_and_label','label_thread_for_review','update_review_draft','send_review_snapshot',
                      'prepare_manual_supplement','prepare_manual_reply','create_workbench_mail'}:
            await asyncio.to_thread(verify_leases)
        def invoke_once(client):
            if isinstance(client,GmailServiceClient) and '_worker_clients' in vars(client):
                client=client.worker_client(read_lane)
            if method == 'read_review_draft_light' and not hasattr(client, method):
                return client.read_review_draft(*args, **kwargs)
            if method == 'read_review_draft_bundle' and not hasattr(client, method):
                return {'view': client.read_review_draft(*args, **kwargs), 'raw_draft': None}
            fn=getattr(client,'get_profile' if method=='archive_profile' else method)
            if method == 'prepare_review_snapshot' and 'preloaded' in kwargs:
                # Older adapters can still prepare the snapshot without a bundle.
                forwarded = kwargs.copy()
                preloaded = forwarded.pop('preloaded')
                if preloaded is not None:
                    try:
                        inspect.signature(fn).bind_partial(preloaded=preloaded)
                    except (TypeError, ValueError):
                        pass
                    else:
                        forwarded['preloaded'] = preloaded
                return fn(*args, **forwarded)
            if method=='send_review_snapshot':
                from app.review_mail import send_boundary
                boundary=send_boundary.get()
                if boundary is not None:boundary['phase']='adapter'
            return fn(*args,**kwargs)

        def invoke():
            gmail_scheduler.operation.set(method)
            gmail_scheduler.lane.set(priority)
            try:
                for attempt in range(2):
                    gmail_quota.call_attempt.set(object())
                    mailboxes.recheck()
                    gmail_quota.check(method)
                    client = get_gmail_client()
                    try:
                        value = invoke_once(client)
                        break
                    except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError) as exc:
                        # Evict on the owning pool thread, including after writes and failed retries.
                        reset = getattr(client, 'reset_worker_client', None)
                        if reset is not None:
                            reset(read_lane)
                        if attempt or method not in _IDEMPOTENT_READ_METHODS:
                            raise
                        logger.warning('Retrying Gmail read method=%s exc=%s req=%s',
                                       method, type(exc).__name__, request_id.get('') or uuid.uuid4().hex)
                if method=='read_review_thread':
                    from app.stability_scope import followup,scope_context
                    if followup.get():
                        value=scope_context(value,get_settings().support_email)
                        if value.get('manual_review_reason'):
                            raise HTTPException(409,'会话参与人已变更，请先核对收件人。')
                return value
            except Exception as exc:
                if gmail_quota.record(exc, method):
                    raise
                if getattr(getattr(exc,'resp',None),'status',None)==401 or (type(exc).__name__=='RefreshError' and 'invalid_grant' in str(exc)):
                    from app.review_routes import expire_reader_identities
                    expire_reader_identities()
                    revoked = type(exc).__name__=='RefreshError'
                    mailboxes.invalidate('revoked' if revoked else 'temporary')
                    detail = '邮箱授权已失效，请管理员重新授权。' if revoked else '暂时无法核实邮箱授权，请管理员重新检测原邮箱。'
                    raise HTTPException(503,detail=detail,headers={'X-Mailbox-State':'unavailable'}) from None
                raise
        loop = asyncio.get_running_loop()
        pending = _gmail_workers.submit(copy_context().run, invoke)
        call = asyncio.wrap_future(pending)
        deadline = gmail_scheduler.deadline.get()
        timer = None
        if deadline is not None:
            # cancel() only removes queued work. A started request retains its transport
            # lock and the heartbeat until it returns or its HTTP timeout expires.
            timer = loop.call_later(max(0, deadline - time.monotonic()), pending.cancel)
        try:
            return await _finish_locked_call(call)
        except asyncio.CancelledError:
            if pending.cancelled() and not asyncio.current_task().cancelling():
                raise gmail_scheduler.WindowEnded('sync_time_budget') from None
            raise
        finally:
            if timer is not None:
                timer.cancel()


async def require_secret(x_cron_secret: str | None = Header(default=None)) -> None:
    secret = get_settings().cron_shared_secret
    if not valid_secret(secret):
        raise HTTPException(503, detail={"code": "access_not_configured", "message": "请先生成至少24字符的 CRON_SHARED_SECRET，默认占位符不可用。"})
    if not x_cron_secret or not hmac.compare_digest(secret.encode(), x_cron_secret.encode()):
        raise HTTPException(401, detail={"code": "invalid_secret", "message": "请填写正确的 x-cron-secret。"})


def require_gmail() -> None:
    missing = configuration_status(get_settings())["gmail"]["missing"]
    if missing:
        raise HTTPException(503, detail={"code": "gmail_not_configured", "missing": missing})


def require_llm() -> None:
    if not get_settings().llm_api_key:
        raise HTTPException(503, detail={"code": "llm_not_configured", "message": "填写 LLM_API_KEY，或使用 mock 模式。"})


def require_manual_generate() -> None:
    if not get_settings().manual_generate_enabled:
        raise HTTPException(403, detail={"code": "manual_generate_disabled", "message": "当前实例未启用手动起草。"})


async def verify_mailbox(background=False, *, identity_only=False) -> dict:
    if identity_only:
        import sys
        from app.review_routes import reader_identity
        return await reader_identity(sys.modules[__name__])
    profile = await gmail_call("archive_profile" if background else "get_profile")
    if str(profile.get("emailAddress", "")).lower() != get_settings().support_email:
        await asyncio.to_thread(mailboxes.invalidate,"mismatch")
        if mailboxes.current.get():
            raise HTTPException(502,detail='实际授权邮箱不匹配，请重新授权。',headers={'X-Mailbox-State':'unavailable'})
        raise RuntimeError("mailbox_mismatch")
    return profile


def automatic_scan_active(payload: dict) -> bool:
    state = get_operations().auto_scan(get_settings().support_email)
    return bool(state.get("enabled") and state.get("generation") == payload.get("auto_generation")
                and state.get("received_after_ms") == payload.get("received_after_ms"))


async def handle_thread(thread_id: str, dry_run: bool = False, auto_payload: dict | None = None,
                        workbench_prepare: bool = False, expected_message_id: str = '', requested_language: str='auto') -> dict:
    version = (auto_payload or {}).get('thread_versions', {}).get(thread_id)
    if version:
        ctx = await gmail_call("fetch_thread_context", thread_id, version)
    else:
        ctx = await gmail_call("fetch_thread_context", thread_id)
    if ctx.get("skip"):
        return {"thread_id": thread_id, "action": "skipped", "reason": ctx.get("reason")}
    inbox_eligible=ctx.get("automatic_inbox_eligible",True)
    if auto_payload:
        if expected_message_id and not inbox_eligible:
            return {"thread_id":thread_id,"action":"skipped","reason":"outside_automatic_inbox"}
        if not automatic_scan_active(auto_payload):
            return {"thread_id": thread_id, "action": "skipped", "reason": "automatic_scan_paused"}
        if int(ctx.get("latest_received_ms", 0)) <= auto_payload["received_after_ms"]:
            return {"thread_id": thread_id, "action": "skipped", "reason": "before_automatic_scan_start"}
    message_id = ctx["latest_message_id"]
    if auto_payload and expected_message_id and message_id != expected_message_id:
        return {"thread_id":thread_id,"action":"skipped","reason":"conversation_changed"}
    if workbench_prepare and message_id != expected_message_id:
        raise RuntimeError('conversation_changed')
    if dry_run:
        return {"thread_id": thread_id, "message_id": message_id, "action": "preview",
                "subject": ctx["subject"], "sender": ctx["sender"],
                "manual_review_reason": ctx.get("manual_review_reason", ""),
                "attachment_count": len(ctx.get("attachments", [])), "order_id_hints": ctx.get("order_id_hints", [])}
    # Clicks, scheduled scans and manual retries for the same inbound message share
    # one generation lock. Different selected messages can proceed independently.
    async with draft_create_lock(thread_id+':'+message_id,phase='generate',wait_seconds=360,ttl=390):
        async with asyncio.timeout(360):
            return await _prepare_current_message(ctx,thread_id,message_id,workbench_prepare,auto_payload,requested_language)


async def _refresh_draft_safety(result, thread_id, message_id, reply_language):
    """Pick up triage completed while the generated draft waited for the create lock."""
    settings = get_settings()
    plan = result.get("support_plan") or {}
    if settings.state_backend != "sqlite" or plan.get("priority_safety") == "active":
        return

    from app.mail_display import initial_reply_body
    from app.mail_priority import local_rating
    from app.mail_sync import archive_path
    from app.turn_priority import POLICY

    rating = await asyncio.to_thread(local_rating, archive_path(), settings.support_email, thread_id, message_id)
    if not rating or rating.get("priority_safety") != "active":
        return
    manual = rating.get("priority_source") == "manual"
    if manual and (rating.get("business_priority") or 0) < 5:
        return

    rank, reason, action = POLICY["danger"]
    plan = dict(plan, priority_safety="active", priority_transport=False, priority_code="danger",
                priority=rank, priority_reason=reason, priority_action=action)
    if manual:
        plan.update(priority_source="manual", priority=rating["business_priority"],
                    priority_reason=rating.get("priority_reason", reason))
        if "priority_revision" in rating:
            plan["priority_revision"] = rating["priority_revision"]
    body = SAFETY_HOLDING_REPLIES.get(reply_language, SAFETY_HOLDING_REPLIES["en"])
    result.update(draft_reply=initial_reply_body(body), status_label="AI-Escalation",
                  processing_error=False, support_plan=plan)


async def _prepare_current_message(ctx,thread_id,message_id,workbench_prepare,auto_payload,requested_language):
    from app.mail_disposition import active as marked_no_reply
    ignored={'thread_id':thread_id,'message_id':message_id,'action':'skipped','reason':'no_reply'}
    if await asyncio.to_thread(marked_no_reply,thread_id,message_id):
        return ignored
    incremental=bool(auto_payload and auto_payload.get('message_id'))
    if ctx.get("manual_review_reason"):
        if incremental:
            return {"thread_id":thread_id,"action":"needs_manual","reason":ctx["manual_review_reason"]}
        await gmail_call("label_thread_for_review", thread_id)
        return {"thread_id": thread_id, "message_id": message_id, "action": "needs_manual",
                "reason": ctx["manual_review_reason"], "status_label": "AI-Escalation"}
    store = get_state_store()
    if not workbench_prepare and await asyncio.to_thread(store.is_processed, message_id):
        return {"thread_id": thread_id, "action": "skipped", "reason": "already_processed"}
    rfc_id = ctx.get("rfc_message_id", "")
    if not rfc_id:
        raise RuntimeError("missing_rfc_message_id")
    from app.reply_quality import background_reply_request, target_language
    turns = ctx.get('turns', [])
    requested = background_reply_request(auto_payload, turns) if auto_payload else requested_language
    reply_language=target_language(turns,requested)
    previous=None
    if workbench_prepare:
        from app.review_routes import draft_lookup, archive
        hint=await asyncio.to_thread(archive().draft_hint,thread_id,message_id) if get_settings().state_backend=='sqlite' else None
        existing = await asyncio.shield(draft_lookup(thread_id,rfc_id,message_id,hint))
        if existing and not incremental and get_settings().state_backend=='sqlite':
            from app.review_routes import archive
            if await asyncio.to_thread(archive().legacy_preview,existing,reply_language)=={}:
                previous=existing
        if existing and previous is None:
            if await asyncio.to_thread(marked_no_reply,thread_id,message_id):
                return ignored
            return {'thread_id': thread_id, 'message_id': message_id, 'action': 'draft_available', 'draft_id': existing['id']}
        if incremental and await asyncio.to_thread(store.is_processed,message_id):
            return {"thread_id":thread_id,"action":"skipped","reason":"already_processed"}
    elif await gmail_call("thread_has_draft_for_rfc_id", thread_id, rfc_id):
        await asyncio.to_thread(store.mark_processed, message_id, thread_id, "existing-draft")
        return {"thread_id": thread_id, "action": "skipped", "reason": "draft_already_exists"}
    from app.document_reading import enrich_for_draft as enrich, DocumentError
    if sum(len(t.get('body','')) for t in ctx.get('turns',[])) > 160000:
        return {'thread_id':thread_id,'action':'needs_manual','reason':'完整线程超过模型处理上限，未截断后起草。'}
    try:
        ctx = await enrich({**ctx, 'thread_id':thread_id})
    except (DocumentError, ValueError):
        return {'thread_id':thread_id,'action':'needs_manual','reason':'附件未完整读取，请在处理详情核查文件格式、大小和 OCR 配置。'}
    if await asyncio.to_thread(marked_no_reply,thread_id,message_id):
        return ignored
    # Share the rewrite/follow-up capacity across workers. Leave one slot for staff.
    capacity=2 if stability.background.get() and (not workbench_prepare or incremental) else 3
    async with resource_lease(['generation-slot:'+get_settings().support_email+':'+str(i)
                               for i in range(capacity)],wait_seconds=120,ttl=90):
        if workbench_prepare:
            await asyncio.to_thread(mailboxes.recheck)
        result = await get_agent_runner().process_ticket({**ctx, 'reply_language': reply_language, 'requested_language':requested})
    if await asyncio.to_thread(marked_no_reply,thread_id,message_id):
        return ignored
    if result.get('suggested_no_reply'):
        # Triage may have finished after the runner assessed this message.
        await _refresh_draft_safety(result, thread_id, message_id, reply_language)
        if (result.get('support_plan') or {}).get('priority_safety') == 'active':
            result['suggested_no_reply'] = False
    if result.get('suggested_no_reply'):
        # Advisory only. Do not mark processed, mutate Gmail or set a disposition.
        return {'thread_id':thread_id,'message_id':message_id,'action':'needs_manual',
                'status_label':'AI-Escalation','suggested_no_reply':True,
                'reason':result['reason'],'case_sop':result['case_sop']}
    from app.image_evidence import snapshot
    result['attachment_readings']=snapshot(ctx.get('attachment_readings',[]),result.get('image_evidence',{}).get('used_facts',[]))
    if result.get("processing_error"):
        if result.get("language_repair") == "fallback":
            return {"thread_id":thread_id, "message_id":message_id, "action":"needs_manual",
                    "status_label":"AI-Escalation", "reason":"回复语言核对未通过，请人工处理。"}
        raise RuntimeError("model_generation_failed")
    from app.reply_quality import draft_readiness_error
    from app.mail_display import initial_reply_body
    from app.reply_format import generated_content, format_reply
    content = generated_content(result.get('draft_reply', ''))
    problem = draft_readiness_error(content, reply_language)
    if problem == 'reply_language_unverified' or (problem == 'internal_chinese_in_customer_reply' and (auto_payload or workbench_prepare)):
        return {"thread_id":thread_id, "message_id":message_id, "action":"needs_manual",
                "status_label":"AI-Escalation", "reason":"回复语言核对未通过，请人工处理。"}
    if problem:
        raise RuntimeError(problem)
    # Persist the server decision even if a provider omitted its language metadata.
    result.update(requested_language=requested,target_reply_language=reply_language,
                  reply_language_explicit=requested!='auto' and
                  (not auto_payload or auto_payload.get('reply_language_explicit') is True))
    result['draft_reply'] = initial_reply_body(format_reply(content, ctx, reply_language))
    # Do not attach an outdated reply after a customer/support reply arrives.
    if auto_payload and not automatic_scan_active(auto_payload):
        return {"thread_id": thread_id, "action": "skipped", "reason": "automatic_scan_paused"}
    async with draft_create_lock(thread_id):
        if await asyncio.to_thread(marked_no_reply,thread_id,message_id):
            return ignored
        if workbench_prepare:
            existing=await gmail_call('find_workbench_draft',thread_id,rfc_id)
            if existing:
                if (previous and existing.get('revision') and existing['revision']==previous.get('revision') and
                        existing['id']==previous['id'] and existing.get('thread_revision')==previous.get('thread_revision') and
                        await asyncio.to_thread(archive().legacy_preview,existing,reply_language)=={}):
                    await _refresh_draft_safety(result, thread_id, message_id, reply_language)
                    await asyncio.to_thread(archive().event,thread_id,existing['id'],'replacement_preview',
                        {**{k:v for k,v in result.items() if k.startswith('knowledge_') or k in {'language_repair','erp_status','erp_evidence','attachment_readings','support_plan','reply_focus_review','status_label','processing_error'}},
                         'base_revision':existing['revision'],'thread_revision':existing.get('thread_revision'),
                         'requested_language':requested,'parent_message_id':message_id,
                         'target_reply_language':reply_language,'generated_replacement':True,'preview_body':result['draft_reply']})
                return {'thread_id':thread_id,'message_id':message_id,'action':'draft_available','draft_id':existing['id']}
        elif await gmail_call('thread_has_draft_for_rfc_id',thread_id,rfc_id):
            return {'thread_id':thread_id,'action':'skipped','reason':'draft_already_exists'}
        if await gmail_call("get_latest_message_id",thread_id)!=message_id:
            raise RuntimeError("conversation_changed")
        if auto_payload and not automatic_scan_active(auto_payload):
            return {"thread_id":thread_id,"action":"skipped","reason":"automatic_scan_paused"}
        await _refresh_draft_safety(result, thread_id, message_id, reply_language)
        draft_id = await gmail_call(
            "create_thread_draft_and_label", thread_id=thread_id, to_email=ctx["sender"],
            subject=ctx["subject"], rfc_message_id=rfc_id,
            reply_body=result["draft_reply"], status_label=result["status_label"],
            **({"partial_attachments":True} if any(r.get("status")!="read" for r in ctx.get("attachment_readings",[])) else {}),
        )
    if get_settings().state_backend == "sqlite":
        from app.review_routes import archive, invalidate_review_cache
        await asyncio.to_thread(archive().save_generated, {**ctx, "thread_id": thread_id}, result, draft_id)
        invalidate_review_cache()
    await asyncio.to_thread(store.mark_processed, message_id, thread_id, result["status_label"])
    return {"thread_id": thread_id, "message_id": message_id, "action": "draft_created",
            "draft_id": draft_id, "status_label": result["status_label"],
            "detected_category": result.get("detected_category")}


async def scan_unprocessed_inbox(payload: dict | None = None) -> dict:
    payload = payload or {"dry_run": True, "max_threads": 5}
    automatic = bool(payload.get("auto_generation"))
    if automatic and not automatic_scan_active(payload):
        return {"scanned": 0, "failed": 0, "succeeded": 0, "skipped": 0,
                "reason": "automatic_scan_paused", "results": []}
    if automatic and await asyncio.to_thread(scan_should_yield):
        return dict(scanned=0,failed=0,succeeded=0,skipped=0,results=[],reason='sync_catching_up',
                    next_page_token=payload.get('page_token',''))
    await verify_mailbox(identity_only=True)
    thread_ids = payload.get("thread_ids")
    next_page = ""
    if thread_ids is None:
        token = payload.get("page_token")
        if token is None and not payload.get("dry_run", True) and not automatic:
            saved = await asyncio.to_thread(get_operations().get, "scan-page:" + get_settings().support_email)
            token = (saved or {}).get("token", "")
        page_args = {"max_results": payload.get("max_threads", 5), "page_token": token or ""}
        if automatic:
            page_args["received_after_ms"] = payload["received_after_ms"]
        try:
            page = await gmail_call("list_candidate_page", **page_args)
        except Exception as exc:
            if token and getattr(getattr(exc, "resp", None), "status", None) in (400, 404):
                page_args["page_token"] = ""
                page = await gmail_call("list_candidate_page", **page_args)
            else:
                raise
        thread_ids, next_page = page["thread_ids"], page["next_page_token"]
        if automatic and page.get("thread_versions"):
            payload = {**payload,"thread_versions":page["thread_versions"]}
    results = []
    for thread_id in dict.fromkeys(thread_ids):
        try:
            if _worker_job.get():stability.beat("worker")
            results.append(await handle_thread(thread_id, dry_run=payload.get("dry_run", True),
                                               auto_payload=payload if automatic else None))
        except Exception as exc:
            if gmail_quota.scope(exc):
                # Retry the same page after the shared deadline. Completed messages
                # remain protected by their normal per-message deduplication.
                raise
            # Log exception class only; provider bodies can contain credentials/PII.
            stability.alert("generation_failed")
            logger.warning("Thread processing failed (%s)", type(exc).__name__)
            results.append({"thread_id": thread_id, "action": "error", **safe_error(exc)})
    failed_ids = [row["thread_id"] for row in results if row["action"] == "error"]
    return {"dry_run": payload.get("dry_run", True), "scanned": len(results),
            "succeeded": sum(row["action"] == "draft_created" for row in results),
            "previewed": sum(row["action"] == "preview" for row in results),
            "skipped": sum(row["action"] == "skipped" for row in results),
            "manual_review": sum(row["action"] == "needs_manual" for row in results),
            "failed": len(failed_ids), "retry_thread_ids": failed_ids, "results": results,
            "next_page_token": next_page, "has_more": bool(next_page)}


async def process_notification(payload: dict) -> dict:
    """Caller holds mailbox lease. Save child jobs before moving the cursor."""
    profile = await verify_mailbox()
    ops = get_operations()
    mailbox = get_settings().support_email
    previous = await asyncio.to_thread(ops.cursor, mailbox)
    history_id = payload["history_id"]
    if previous and int(history_id) <= int(previous):
        return {"queued": 0, "reason": "stale_notification"}
    messages = []
    recovery = "incremental_history"
    reset_cursor = not previous
    if previous:
        try:
            messages = await gmail_call("list_added_messages", previous)
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) != 404:
                raise
            reset_cursor = True
            recovery = "history_expired_no_backfill"
    if reset_cursor:
        current = str(profile.get("historyId", ""))
        if not current.isascii() or not current.isdecimal():
            raise RuntimeError("missing_profile_history_id")
        reason = recovery if previous else "initialized_from_current_history"
        # Never turn an old unread backlog into live LLM jobs automatically.
        details = {"recovery": reason, "previous_history_id": previous,
                   "current_history_id": current, "updated_at": time.time(),
                   "manual_review_required": bool(previous)}
        await asyncio.to_thread(ops.set_notification_state, mailbox, details)
        await asyncio.to_thread(ops.set_cursor, mailbox, current)
        return {"queued": 0, "recovery": reason, "history_id": current,
                "manual_review_required": bool(previous),
                "note": "未回扫历史未读邮件。历史游标过期时，间隔内邮件需人工检查或明确指定范围补处理。"}
    child_ids = []
    for message in messages:
        job, _ = await asyncio.to_thread(
            ops.enqueue, "scan", {"dry_run": False, "thread_ids": [message["thread_id"]], "max_threads": 1},
            f"mail:{mailbox}:{message['message_id']}",
        )
        child_ids.append(job["id"])
    await asyncio.to_thread(ops.set_cursor, mailbox, history_id)
    return {"queued": len(child_ids), "child_job_ids": child_ids[:100], "child_ids_truncated": len(child_ids) > 100,
            "recovery": recovery}


async def execute_job(job: dict) -> dict:
    if job['type']=='inbound_draft':
        from app.mail_sync import store
        from app.mail_ad_gate import already_confirmed
        from app.review_archive import score_message
        payload=job['payload']
        tid,mid=payload['thread_id'],payload['message_id']
        if (payload['mailbox']!=get_settings().support_email.lower() or payload['mailbox_revision']!=mailboxes.version()
                or not await asyncio.to_thread(automatic_scan_active,payload)):
            return {'results':[],'skipped':1}
        local=await asyncio.to_thread(store().get,tid,include_state=True)
        if (not local or local.get('reply_state')!='pending' or score_message(local)!=mid
                or await asyncio.to_thread(already_confirmed,local,payload['mailbox'],tid)):
            return {'results':[],'skipped':1}
        await verify_mailbox(identity_only=True)
        row=await handle_thread(tid,auto_payload=payload,workbench_prepare=True,expected_message_id=mid)
        return {'results':[row],'failed':0,'succeeded':int(row['action'] in ('draft_created','draft_available'))}
    if job['type'] == 'workbench_prepare':
        payload = job['payload']
        if 'requester_session' in payload:
            require_manual_generate()
        mailboxes.verify_job(payload)
        with mailboxes.job_owner(payload):
            stability.background.set(False)
            await verify_mailbox()
            row = await handle_thread(payload['thread_id'], workbench_prepare=True,
                                      expected_message_id=payload['message_id'],requested_language=payload.get('reply_language','auto'))
        return {'results': [row], 'failed': 0, 'succeeded': int(row['action'] in ('draft_created', 'draft_available'))}
    if job["type"] == "auto_scan" and job['payload'].get('mailbox_revision',0)!=mailboxes.version():
        return {'failed':0,'succeeded':0,'skipped':1,'results':[]}
    if job["type"] == "notification":
        return await process_notification(job["payload"])
    if job["type"]=="auto_scan":
        token=gmail_scheduler.lane.set('auto_scan')
        try:
            return await scan_unprocessed_inbox(job["payload"])
        finally:
            gmail_scheduler.lane.reset(token)
    return await scan_unprocessed_inbox(job["payload"])


async def run_one_job(selected_id: str='') -> bool:
    low=not bool(selected_id)
    token=stability.background.set(low)
    try:
        async with stability.pool('jobs',6).slot(low):
            return await _run_one_job(selected_id)
    finally:
        stability.background.reset(token)


async def _run_one_job(selected_id: str='') -> bool:
    ops = get_operations()
    if not selected_id and not await asyncio.to_thread(ops.has_due_jobs):
        return False
    if await asyncio.to_thread(gmail_quota.remaining):
        return False
    mailbox_ops = get_mailbox_operations()
    owner = uuid.uuid4().hex
    # Gate acquisition against old workers. Keep only a scan-specific lease during OCR and inference.
    if not selected_id and not await asyncio.to_thread(mailbox_ops.acquire, "mailbox-work", owner, 900):
        return False
    mailbox_gate = not selected_id
    scan_lease = False
    job = None
    heartbeat = None
    execution = None
    cancelled = False
    try:
        if not selected_id:
            scan_lease=await asyncio.to_thread(mailbox_ops.acquire,"scan-worker",owner,900)
            if not scan_lease:return False
        claiming=asyncio.create_task(asyncio.to_thread(ops.claim,owner,get_settings().job_max_attempts,900,selected_id))
        try:
            job=await asyncio.shield(claiming)
        except asyncio.CancelledError:
            job=await claiming
            raise
        if not job:
            return False

        if mailbox_gate and job['type']!='notification':
            await asyncio.to_thread(mailbox_ops.release,"mailbox-work",owner)
            mailbox_gate=False

        async def renew():
            while True:
                await asyncio.sleep(30)
                ok = not scan_lease or await asyncio.to_thread(mailbox_ops.renew_lease,"scan-worker",owner,900)
                if mailbox_gate:ok = ok and await asyncio.to_thread(mailbox_ops.renew_lease,"mailbox-work",owner,900)
                renewed = await asyncio.to_thread(ops.renew, job["id"], owner, 900)
                if not ok or not renewed:
                    raise RuntimeError("worker_lease_lost")

        heartbeat = asyncio.create_task(renew())
        # Give the worker task its own fencing context; never leak it to
        # the caller after this scan or to unrelated human review requests.
        worker_token=_worker_job.set((ops,job['id'],owner))
        held_token=_held_leases.set((*_held_leases.get(),(mailbox_ops,'scan-worker',owner,900))) if scan_lease else None
        try:
            execution = asyncio.create_task(execute_job(job))
        finally:
            _worker_job.reset(worker_token)
            if held_token is not None:_held_leases.reset(held_token)
        done, _ = await asyncio.wait([heartbeat, execution], return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            await heartbeat  # A lease failure cancels work before it can continue.
        result = await execution
        saved = await asyncio.to_thread(ops.finish, job["id"], owner, result)
        payload = job["payload"]
        if saved and job["type"] == "auto_scan" and payload.get("thread_ids") is None:
            await asyncio.to_thread(ops.update_auto_scan, get_settings().support_email,
                                    payload["auto_generation"], {"page_token": result.get("next_page_token", "")})
        if saved and job["type"] == "scan" and payload.get("thread_ids") is None and not payload.get("dry_run", True):
            # Save error/retry details before advancing. A crash here repeats a
            # page safely instead of losing the failed-thread list.
            await asyncio.to_thread(ops.set_scan_page, get_settings().support_email, result.get("next_page_token", ""))
    except asyncio.CancelledError:
        # Requeue only in finally, after all in-flight operations have settled.
        cancelled = True
        raise
    except Exception as exc:
        stability.alert("job_failed")
        logger.warning("Job processing failed (%s)", type(exc).__name__)
        if job:
            delay=await asyncio.to_thread(gmail_quota.remaining) if gmail_quota.scope(exc) else 0
            if delay:
                await asyncio.to_thread(ops.defer_quota, job["id"], owner, delay)
            else:
                await asyncio.to_thread(ops.fail, job["id"], owner, safe_error(exc), get_settings().job_max_attempts)
    finally:
        for task in (heartbeat, execution):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if cancelled and job:
            await asyncio.to_thread(ops.abandon, job["id"], owner)
        if scan_lease:await asyncio.to_thread(mailbox_ops.release,"scan-worker",owner)
        if mailbox_gate:await asyncio.to_thread(mailbox_ops.release,"mailbox-work",owner)
    return job is not None


async def worker_loop():
    idle_delay = 3
    while True:
        stability.beat('worker')
        _wake_worker.clear()
        try:
            if await mailboxes.each(run_one_job):
                idle_delay = 3
                continue
        except Exception as exc:
            stability.alert("queue_unavailable")
            logger.warning("Queue unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(_wake_worker.wait(), timeout=idle_delay)
            idle_delay = 3
        except asyncio.TimeoutError:
            idle_delay = min(30, idle_delay * 2)


def scan_should_yield():
    gate=gmail_quota.gate_status()
    if gate['delay']:
        return True
    if os.getenv('MAIL_SYNC_ENABLED','').lower()!='true' or get_settings().state_backend!='sqlite':
        return False
    from app import mail_sync
    state=mail_sync.store().state()
    return bool(gate['factor']<1 or state.get('token') or state.get('recovery_required') or state.get('error')
                or (state.get('initial_history') and state.get('phase')=='recent'))


async def automatic_scan_tick() -> dict | None:
    s = get_settings()
    if not s.worker_enabled:
        return None
    ops = get_operations()
    # Check before the scheduler lease as well: disabled/not-yet-due timers
    # must not cause two writes on every wakeup.
    preview = await asyncio.to_thread(ops.auto_scan, s.support_email)
    if s.state_backend=='sqlite' and os.getenv('MAIL_SYNC_ENABLED','').lower()=='true':
        from app.inbound_drafts import dispatch
        if not preview.get('enabled') or not await asyncio.to_thread(scan_should_yield):
            if await asyncio.to_thread(dispatch,ops,preview):
                _wake_worker.set()
    if not preview.get("enabled") or time.time() < (preview.get("next_run_at") or 0):
        return None
    if await asyncio.to_thread(scan_should_yield):
        return None
    owner = uuid.uuid4().hex
    if not await asyncio.to_thread(ops.acquire, "auto-scan-scheduler:" + s.support_email, owner, 30):
        return None
    try:
        state = await asyncio.to_thread(ops.auto_scan, s.support_email)
        if not state.get("enabled") or time.time() < (state.get("next_run_at") or 0):
            return None
        last_id = state.get("last_job_id")
        last = await asyncio.to_thread(ops.get, "job:" + last_id) if last_id else None
        if last and last.get("status") in ("queued", "running"):
            return None  # No unbounded accumulation if processing is slow.
        require_gmail()
        require_llm()
        from app.reply_quality import batch_reply_options
        payload = {"dry_run": False, "max_threads": min(state["max_threads"], s.max_scan_threads),
                   "mailbox_revision":mailboxes.version(), "auto_generation": state["generation"], "received_after_ms": state["received_after_ms"],
                   "page_token": state.get("page_token", ""), **batch_reply_options(state)}
        dedupe = f"auto:{s.support_email}:{state['generation']}:{state['next_run_at']}:{payload['reply_language']}"
        job, _ = await asyncio.to_thread(ops.enqueue, "auto_scan", payload, dedupe)
        await asyncio.to_thread(ops.update_auto_scan, s.support_email, state["generation"],
                                {"last_job_id": job["id"], "next_run_at": time.time() + state["interval_seconds"]})
        _wake_worker.set()
        return job
    finally:
        await asyncio.to_thread(ops.release, "auto-scan-scheduler:" + s.support_email, owner)


async def automatic_scan_loop():
    while True:
        stability.beat('scheduler')
        try:
            await mailboxes.each(automatic_scan_tick)
        except Exception as exc:
            logger.warning("Automatic scan scheduling failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app):
    s = get_settings()
    if s.state_backend not in ("sqlite", "firestore"):
        raise RuntimeError("STATE_BACKEND must be sqlite or firestore")
    if os.getenv("K_SERVICE") and s.state_backend != "firestore":
        raise RuntimeError("Cloud Run requires Firestore for durable jobs; use requirements-cloud.txt")
    try:
        await asyncio.wait_for(asyncio.to_thread(stability.warm),15)
    except Exception:
        stability.alert('startup_schema_failed')
    worker = asyncio.create_task(worker_loop()) if s.worker_enabled else None
    scheduler = asyncio.create_task(automatic_scan_loop()) if s.worker_enabled else None
    from app.mail_sync import loop as archive_loop
    mirror = asyncio.create_task(archive_loop()) if s.worker_enabled else None
    from app.customer_profiles import loop as profile_loop
    profiles=asyncio.create_task(profile_loop()) if s.worker_enabled else None
    maintenance=asyncio.create_task(stability.maintenance()) if s.worker_enabled and s.state_backend=='sqlite' else None
    from app.ticket_triage_worker import loop as triage_loop
    triage_task=asyncio.create_task(triage_loop()) if s.worker_enabled and s.state_backend=='sqlite' else None
    from app import chinese_reading
    reading_task = None
    if s.worker_enabled and chinese_reading.enabled() and s.state_backend == 'sqlite':
        reading_task = asyncio.create_task(chinese_reading.loop())
    from app import stored_mail
    mail_text_task = (asyncio.create_task(stored_mail.loop())
                      if s.worker_enabled and s.state_backend == 'sqlite' and stored_mail.enabled() else None)
    mail_profile_task = asyncio.create_task(stored_mail.profile_loop()) if mail_text_task else None
    from app import erp_order_queue
    erp_queue_task = asyncio.create_task(erp_order_queue.loop()) if mail_text_task and erp_order_queue.enabled(s) else None
    from app import zoom_call_summary
    zoom_summary_task = None
    if s.worker_enabled and s.state_backend == 'sqlite' and zoom_call_summary.enabled():
        zoom_summary_task = asyncio.create_task(zoom_call_summary.loop())
    from app.facebook_inbound_sync import configured as facebook_sync_configured, loop as facebook_sync_loop
    facebook_sync = asyncio.create_task(facebook_sync_loop()) if s.worker_enabled and facebook_sync_configured() else None
    from app import social_history_sync
    social_text_task = (asyncio.create_task(social_history_sync.loop(s))
                        if s.worker_enabled and s.state_backend == 'sqlite' and social_history_sync.enabled() else None)
    stability.watch(worker=worker,scheduler=scheduler,sync=mirror,profiles=profiles,maintenance=maintenance)
    yield
    if social_text_task:
        social_text_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await social_text_task
    if erp_queue_task:
        erp_queue_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await erp_queue_task
    if mail_profile_task:
        mail_profile_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await mail_profile_task
    if mail_text_task:
        mail_text_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await mail_text_task
    if reading_task:
        reading_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):await reading_task
    if zoom_summary_task:
        zoom_summary_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await zoom_summary_task
    if facebook_sync:
        facebook_sync.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await facebook_sync
    if triage_task:
        triage_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):await triage_task
    if maintenance:
        maintenance.cancel()
        with contextlib.suppress(asyncio.CancelledError):await maintenance
    from app.feature_routes import tasks as feature_tasks
    for task in list(feature_tasks):task.cancel()
    if feature_tasks:await asyncio.gather(*list(feature_tasks),return_exceptions=True)
    if profiles:
        profiles.cancel()
        with contextlib.suppress(asyncio.CancelledError):await profiles
    if mirror:
        mirror.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await mirror
    if scheduler:
        scheduler.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await scheduler
    if worker:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


app = FastAPI(
    title="Ikarao 售后草稿 Agent", version=VERSION, lifespan=lifespan,
    description="先检查状态，再模拟邮件，最后预览/处理真实邮箱。仅创建草稿，发送由人工完成。私有接口需填写 x-cron-secret。",
    openapi_tags=[{"name": "1 · 服务状态"}, {"name": "2 · 模拟邮件"},
                  {"name": "3 · 邮箱扫描与任务"}, {"name": "4 · 自动邮件通知"},
                  {"name": "5 · 定时自动扫描"}],
)


async def service_mailbox():
    if base_settings().state_backend!='sqlite':
        yield
        return
    def original():
        with mailboxes.init().connection() as db:
            b=mailboxes.load(db,'default')
        mailboxes.check(b,None,'','admin')
        return mailboxes.bind(b)
    token=mailboxes.current.set(await asyncio.to_thread(original))
    try:
        yield
    finally:
        mailboxes.current.reset(token)


class LimitBody:
    """Bound JSON bodies before Pydantic/base64 decoding (including chunked input)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        # Authenticated composer uploads stream directly to a bounded private
        # staging file. The upload handler enforces 50 MB, even for chunked input.
        import re
        if scope.get('method')=='POST' and re.fullmatch(r'/review/drafts/[^/]+/uploads',scope.get('path','')):
            return await self.app(scope,receive,send)
        parts = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > 22 * 1024 * 1024:
                return await JSONResponse({"detail": "请求体不能超过22MB。"}, status_code=413)(scope, receive, send)
            parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        delivered = False
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"".join(parts), "more_body": False}
            return await receive()
        return await self.app(scope, replay, send)


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(request: Request, exc: StarletteHTTPException):
    # Validate explicit codes before Starlette encodes the response headers.
    headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
    headers["x-error-code"] = error_code_for_response(exc.status_code, exc.detail, headers)
    exc = StarletteHTTPException(exc.status_code, detail=exc.detail, headers=headers)
    response = await http_exception_handler(request, exc)
    response.headers.setdefault("X-Request-Id", request_id.get(''))
    return response


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    response = await request_validation_exception_handler(request, exc)
    response.headers.setdefault("X-Request-Id", request_id.get(''))
    response.headers.setdefault("X-Error-Code", "VALIDATION_ERROR")
    return response


class RequestDiagnostics:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        rid = f"req-{uuid.uuid4().hex[:8]}"
        token = request_id.set(rid)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Request-Id", rid)
                status = message["status"]
                if status >= 400:
                    headers["X-Error-Code"] = error_code_for_response(status, headers=headers)
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            request_id.reset(token)


app.add_middleware(LimitBody)
app.add_middleware(RequestDiagnostics)


class ComponentStatus(BaseModel):
    status: str
    missing: list[str] = Field(default_factory=list)
    hint: str = ""
    last_check: dict | None = None


class HealthResponse(BaseModel):
    status: str
    version: str
    support_email: str
    llm_provider: str
    llm_model: str
    llm_configured: bool
    supports_images: bool
    supports_videos: bool
    state_backend: str
    lingxing_mode: str
    lingxing_configured: bool
    gmail_configured: bool
    worker_enabled: bool
    workbench_enabled: bool = True
    components: dict[str, ComponentStatus]


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/workbench")


@app.get('/ready',include_in_schema=False)
async def ready():
    result=await stability.readiness()
    return JSONResponse(result,status_code=200 if result['status']=='ready' else 503,
                        headers={'Cache-Control':'no-store'})


@app.get("/healthz", tags=["1 · 服务状态"], response_model=HealthResponse, summary="检查服务和配置（不调用外部服务）")
async def healthz():
    s = get_settings()
    components = configuration_status(s)
    for name, check in _last_checks.items():
        components[name]["last_check"] = check
        if not components[name]["missing"]:
            components[name]["status"] = check["status"]
    return {"status": "ok", "version": VERSION, "support_email": s.support_email,
            "llm_provider": s.llm_provider, "llm_model": s.llm_model,
            "llm_configured": not components["llm"]["missing"],
            "supports_images": s.llm_supports_vision or s.llm_provider == "gemini",
            "supports_videos": s.llm_provider == "gemini", "state_backend": s.state_backend,
            "lingxing_mode": s.lingxing_mode, "lingxing_configured": not components["lingxing"]["missing"],
            "gmail_configured": not components["gmail"]["missing"], "worker_enabled": s.worker_enabled,
            "components": components}


class CheckRequest(BaseModel):
    targets: list[Literal["llm", "lingxing", "gmail"]] = Field(default_factory=lambda: ["llm", "lingxing", "gmail"], min_length=1, max_length=3)


class AutoScanRequest(BaseModel):
    enabled: bool = Field(description="true 开启、false 暂停。开启后将新客户邮件及相关上下文交给已配置的模型处理，仅保存 Gmail 草稿。")
    interval_seconds: int = Field(default=300, ge=60, le=3600, description="扫描间隔，默认5分钟。")
    max_threads: int = Field(default=5, ge=1, le=100, description="每轮处理上限，还受 MAX_SCAN_THREADS 限制。")


@app.post("/notifications/initialize", tags=["4 · 自动邮件通知"], dependencies=[Depends(require_secret), Depends(service_mailbox)],
          summary="启用 Pub/Sub 前初始化当前游标，不回扫旧未读邮件")
async def initialize_notifications():
    require_gmail()
    profile = await verify_mailbox()
    mailbox = get_settings().support_email
    existing = await asyncio.to_thread(get_operations().cursor, mailbox)
    if existing:
        return {"initialized": False, "history_id": existing, "note": "已有游标，保持不变。"}
    current = str(profile.get("historyId", ""))
    if not current.isascii() or not current.isdecimal():
        raise HTTPException(502, detail="Gmail未返回有效的historyId。")
    await asyncio.to_thread(get_operations().set_cursor, mailbox, current)
    return {"initialized": True, "history_id": current, "note": "仅从当前时间点监听，不处理历史未读积压。"}


@app.get("/notifications/status", tags=["4 · 自动邮件通知"], dependencies=[Depends(require_secret)],
         summary="查看 Pub/Sub 游标及历史过期提示")
async def notification_status():
    mailbox = get_settings().support_email
    return {"history_id": await asyncio.to_thread(get_operations().cursor, mailbox),
            "last_recovery": await asyncio.to_thread(get_operations().get, "notification-state:" + mailbox)}


@app.get("/automation/inbox", tags=["5 · 定时自动扫描"], dependencies=[Depends(require_secret), Depends(service_mailbox)],
         summary="查看自动扫描状态、下次执行时间和最近任务")
async def automatic_scan_status():
    s = get_settings()
    state = await asyncio.to_thread(get_operations().auto_scan, s.support_email)
    job_id = state.get("last_job_id")
    job = await asyncio.to_thread(get_operations().get, "job:" + job_id) if job_id else None
    from urllib.parse import urlsplit
    from datetime import datetime, timezone
    def iso(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else None
    return {**{k: v for k, v in state.items() if k not in ("kind", "generation", "page_token")},
            "enabled_since": iso(state.get("received_after_ms", 0) / 1000 if state.get("received_after_ms") else None),
            "next_scan_at": iso(state.get("next_run_at")),
            "worker_enabled": s.worker_enabled, "model_provider": s.llm_provider,
            "model_api_host": urlsplit(s.llm_base_url).hostname,
            "last_job": public_job(job) if job else None,
            "note": "只处理本次启用后收到的未读收件箱邮件。每次暂停后重新开启会重设起点；电脑休眠或服务停止时暂停执行。仅创建草稿，不发送。"}


@app.put("/automation/inbox", tags=["5 · 定时自动扫描"], dependencies=[Depends(require_secret), Depends(service_mailbox)],
         summary="开启或暂停定时扫描（默认每5分钟、每轮5个线程）")
async def configure_automatic_scan(payload: AutoScanRequest = Body(openapi_examples={
    "start": {"summary": "每5分钟扫描新邮件", "value": {"enabled": True, "interval_seconds": 300, "max_threads": 5}},
    "pause": {"summary": "暂停自动扫描", "value": {"enabled": False}},
})):
    s = get_settings()
    if payload.enabled:
        if not s.worker_enabled:
            raise HTTPException(503, detail="请先启用 WORKER_ENABLED。")
        require_gmail()
        require_llm()
    await asyncio.to_thread(get_operations().configure_auto_scan, s.support_email, payload.enabled,
                            payload.interval_seconds, min(payload.max_threads, max(1, s.max_scan_threads)))
    return await automatic_scan_status()


@app.post("/connections/check", tags=["1 · 服务状态"], dependencies=[Depends(require_secret), Depends(service_mailbox)], summary="手动检测真实连接（模型检测可能产生少量费用）")
async def connections_check(payload: CheckRequest = Body(default=CheckRequest())):
    import time
    result = {}
    for target in dict.fromkeys(payload.targets):
        if target=='gmail':
            from app.review_routes import expire_reader_identities
            expire_reader_identities()
        check = await check_connection(get_settings(), target, gmail_call)
        check["checked_at"] = int(time.time())
        _last_checks[target] = check
        result[target] = check
    return {"checks": result}


@app.get("/debug/examples", tags=["2 · 模拟邮件"], summary="获取四种预设测试案例")
async def simulation_examples():
    return {"examples": EXAMPLES, "note": "mock 只演示格式，不查询订单，也不调用模型或操作 Gmail。"}


class SimulationResponse(BaseModel):
    mode: Literal["mock", "live"]
    is_demo: bool
    status_label: str
    detected_category: str
    internal_summary: str = ""
    draft_reply: str
    tool_calls: list[dict] = Field(default_factory=list)
    evidence: list[dict] = Field(default_factory=list)
    processing_error: bool = False
    warning: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    lingxing_mode: str | None = None


@app.post("/debug/simulate", tags=["2 · 模拟邮件"], response_model=SimulationResponse,
          summary="模拟邮件：离线演示 / 真实模型，多轮对话及附件")
async def debug_simulate(payload: SimulateTicketRequest = Body(openapi_examples=EXAMPLES), x_cron_secret: str | None = Header(default=None)):
    ctx = build_context(payload)
    if payload.mode == "mock":
        parsed = {"status_label": "AI-Draft-Ready", "detected_category": "demo",
                  "internal_summary": "离线演示：未调用AI、未查询订单，本回复仅用于体验接口格式。",
                  "draft_reply": "[DEMO — NOT FOR SENDING]\n\nHi Alex,\n\nThank you for contacting Ikarao Support. This is an offline demonstration, not an AI-generated solution.\n\nBest regards,\nIkarao Customer Support"}
        result = apply_safety_guardrails(parsed, payload.body,
            uninspected_attachments=[item["filename"] for item in ctx["attachments"]], external_media_links=ctx["external_media_links"])
        return {**result, "mode": "mock", "is_demo": True, "tool_calls": [], "evidence": [], "processing_error": False,
                "warning": "演示数据，没有真实订单依据，请勿将此示例回复发送给客户。"}
    await require_secret(x_cron_secret)
    require_llm()
    result = await get_agent_runner().process_ticket(ctx)
    result.update(mode="live", is_demo=False)
    return JSONResponse(result, status_code=502 if result.get("processing_error") else 200)


class ScanRequest(BaseModel):
    dry_run: bool = Field(default=True, description="默认只预览邮件；false 才调用模型并创建草稿。")
    max_threads: int = Field(default=5, ge=1, le=100, description="单次最多100个线程，还受 MAX_SCAN_THREADS 配置限制。")
    thread_ids: list[str] | None = Field(default=None, max_length=100, description="可选：指定线程，用于小范围处理。")
    page_token: str | None = Field(default=None, max_length=1024, description="预览下一页时填 next_page_token；正式扫描默认自动轮转，避免重复停留在已处理邮件。")


def public_job(job: dict) -> dict:
    return {key: value for key, value in job.items() if key not in ("kind", "owner", "lease_until", "payload")}


class JobView(BaseModel):
    id: str
    type: str
    status: Literal["queued", "running", "completed", "completed_with_errors", "failed"]
    attempts: int
    created_at: float
    updated_at: float
    available_at: float
    result: dict | None = None
    error: dict | None = None


class AcceptedJob(JobView):
    status_url: str
    note: str


class JobList(BaseModel):
    jobs: list[JobView]


async def enqueue_job(kind: str, payload: dict, dedupe_key: str = "") -> tuple[dict, bool]:
    if not get_settings().worker_enabled:
        raise HTTPException(503, detail={"code": "worker_disabled", "message": "请启用 WORKER_ENABLED 后再提交任务。"})
    try:
        value = await asyncio.to_thread(get_operations().enqueue, kind, payload, dedupe_key)
    except Exception:
        raise HTTPException(503, detail={"code": "queue_unavailable", "message": "任务未保存，请稍后重试。"})
    _wake_worker.set()
    return value


@app.post("/cron/scan-inbox", tags=["3 · 邮箱扫描与任务"], dependencies=[Depends(require_secret), Depends(service_mailbox)], status_code=202,
          response_model=AcceptedJob, summary="提交邮箱扫描任务（默认只预览）")
async def cron_scan_inbox(payload: ScanRequest = Body(default=ScanRequest())):
    require_gmail()
    if not payload.dry_run:
        require_llm()
    limit = min(payload.max_threads, max(1, min(100, get_settings().max_scan_threads)))
    if payload.thread_ids is not None and (not payload.thread_ids or len(payload.thread_ids) > limit or any(not tid.strip() or len(tid) > 128 for tid in payload.thread_ids)):
        raise HTTPException(422, detail="thread_ids 不能为空或超过单次处理上限。")
    job, _ = await enqueue_job("scan", {"dry_run": payload.dry_run, "max_threads": limit, "thread_ids": payload.thread_ids, "page_token": payload.page_token})
    return {**public_job(job), "status_url": f"/jobs/{job['id']}", "note": "任务已保存，请通过 status_url 查看结果。"}


@app.get("/jobs", tags=["3 · 邮箱扫描与任务"], dependencies=[Depends(require_secret)], response_model=JobList, summary="查看最近100个任务")
async def list_jobs():
    return {"jobs": [public_job(job) for job in await asyncio.to_thread(get_operations().jobs)]}


@app.get("/jobs/{job_id}", tags=["3 · 邮箱扫描与任务"], dependencies=[Depends(require_secret)], response_model=JobView, summary="查看任务进度、结果与失败项")
async def get_job(job_id: str):
    job = await asyncio.to_thread(get_operations().get, "job:" + job_id)
    if not job:
        raise HTTPException(404, detail="任务不存在")
    return public_job(job)


@app.post("/jobs/{job_id}/retry", tags=["3 · 邮箱扫描与任务"], dependencies=[Depends(require_secret)], status_code=202,
          response_model=JobView, summary="重试失败任务（部分失败时仅处理失败线程）")
async def retry_job(job_id: str):
    if not get_settings().worker_enabled:
        raise HTTPException(503, detail="任务处理器未启用")
    job = await asyncio.to_thread(get_operations().retry, job_id)
    if not job:
        raise HTTPException(409, detail="任务不存在或没有可重试的失败项")
    _wake_worker.set()
    return public_job(job)


async def verify_pubsub_token(authorization: str | None = Header(default=None)):
    s = get_settings()
    if not (s.pubsub_audience and s.pubsub_service_account and s.pubsub_subscription):
        raise HTTPException(503, detail="自动通知未配置，入口已关闭。")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, detail="需要 Pub/Sub OIDC 身份令牌")
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2 import id_token
    try:
        def verify():
            # Bound certificate fetches as well as JWT verification.
            class BoundedRequest(GoogleRequest):
                def __call__(self, *args, **kwargs):
                    kwargs["timeout"] = 12
                    return super().__call__(*args, **kwargs)
            return id_token.verify_oauth2_token(authorization[7:], BoundedRequest(), audience=s.pubsub_audience)
        claims = await asyncio.wait_for(asyncio.to_thread(verify), timeout=20)
        if claims.get("email", "").lower() != s.pubsub_service_account or claims.get("email_verified") is not True:
            raise ValueError("Unexpected service account")
    except Exception:
        raise HTTPException(401, detail="Pub/Sub 身份验证失败")


class PubSubMessage(BaseModel):
    messageId: str = Field(min_length=1, max_length=256)
    data: str = Field(min_length=4, max_length=4096)


class PubSubEnvelope(BaseModel):
    message: PubSubMessage
    subscription: str = Field(min_length=1, max_length=512)


@app.post("/webhook/gmail-pubsub", tags=["4 · 自动邮件通知"], status_code=202,
          dependencies=[Depends(verify_pubsub_token)], summary="接收已验证通知，持久化保存后确认接收")
async def gmail_pubsub_webhook(payload: PubSubEnvelope):
    s = get_settings()
    if payload.subscription != s.pubsub_subscription:
        raise HTTPException(403, detail="通知订阅不匹配")
    try:
        data = json.loads(base64.b64decode(payload.message.data, validate=True))
        history_id = str(data["historyId"])
        if not history_id.isascii() or not history_id.isdecimal() or len(history_id) > 30:
            raise ValueError("Invalid history ID")
        if str(data["emailAddress"]).lower() != s.support_email:
            raise HTTPException(403, detail="通知邮箱不匹配")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, detail="通知数据格式无效")
    require_gmail()
    require_llm()
    job, created = await enqueue_job("notification", {"history_id": history_id}, f"pubsub:{payload.subscription}:{payload.message.messageId}")
    return {"status": "accepted", "job_id": job["id"], "duplicate": not created, "status_url": f"/jobs/{job['id']}"}


# Human review endpoints are separate from all automatic model tools/jobs.
from app.review_routes import router as review_router
app.include_router(review_router)
from app.reading_routes import router as reading_router
app.include_router(reading_router)
from app import unified_inbox  # register aggregate read route before including the router
app.include_router(mailboxes.router)
from app.feature_routes import router as feature_router, public as public_mail_router
app.include_router(feature_router)
from app.workbench_compose import router as compose_router
app.include_router(compose_router)
app.include_router(public_mail_router)
from app.knowledge_routes import router as knowledge_router
app.include_router(knowledge_router)
from app.learning_routes import router as learning_router
app.include_router(learning_router)
from app.zoom_phone import router as zoom_phone_router
app.include_router(zoom_phone_router)

from app.meta_messaging import router as meta_messaging_router
app.include_router(meta_messaging_router)
from app.instagram_connection import router as instagram_connection_router
app.include_router(instagram_connection_router)
from app.social_inbox import router as social_inbox_router
app.include_router(social_inbox_router)
from app.workbench_forward_auth import router as workbench_forward_auth_router
app.include_router(workbench_forward_auth_router, include_in_schema=False)
from app.workbench_online_chat_routes import router as workbench_online_chat_router
app.include_router(workbench_online_chat_router, include_in_schema=False)
