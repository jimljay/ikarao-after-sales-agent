from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.agent_runner import AfterSalesAgentRunner, apply_safety_guardrails
from app.config import Settings
from app.diagnostics import check_connection, configuration_status, safe_error, valid_secret
from app.gmail_client import GmailServiceClient
from app.operations import OperationsStore
from app.simulation import EXAMPLES, SimulateTicketRequest, build_context
from app.state_store import build_state_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ikarao.after_sales")
_settings = None
_gmail_client = None
_state_store = None
_agent_runner = None
_operations = None
_gmail_lock = asyncio.Lock()
_wake_worker = asyncio.Event()
_last_checks: dict = {}


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def get_operations() -> OperationsStore:
    global _operations
    if _operations is None:
        s = get_settings()
        _operations = OperationsStore(s.state_backend, s.operations_db_path)
    return _operations


def get_state_store():
    global _state_store
    if _state_store is None:
        s = get_settings()
        _state_store = build_state_store(s.state_backend, s.sqlite_db_path)
    return _state_store


def get_agent_runner():
    global _agent_runner
    if _agent_runner is None:
        _agent_runner = AfterSalesAgentRunner(get_settings())
    return _agent_runner


def get_gmail_client():
    global _gmail_client
    if _gmail_client is None:
        s = get_settings()
        if configuration_status(s)["gmail"]["missing"]:
            raise RuntimeError("Gmail is not configured")
        _gmail_client = GmailServiceClient(
            client_id=s.gmail_client_id, client_secret=s.gmail_client_secret,
            refresh_token=s.gmail_refresh_token, support_email=s.support_email,
            min_attachment_bytes=s.min_attachment_bytes, label_map=s.label_map,
            processed_label=s.label_processed,
        )
    return _gmail_client


async def gmail_call(method: str, *args, **kwargs):
    # The discovery client/httplib2 connection is not thread-safe. Serialize it and
    # finish an in-flight write before releasing the worker lease on shutdown.
    async with _gmail_lock:
        call = asyncio.create_task(asyncio.to_thread(lambda: getattr(get_gmail_client(), method)(*args, **kwargs)))
        try:
            return await asyncio.shield(call)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await call
            raise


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


async def verify_mailbox() -> None:
    profile = await gmail_call("get_profile")
    if str(profile.get("emailAddress", "")).lower() != get_settings().support_email:
        raise RuntimeError("mailbox_mismatch")


async def handle_thread(thread_id: str, dry_run: bool = False) -> dict:
    ctx = await gmail_call("fetch_thread_context", thread_id)
    if ctx.get("skip"):
        return {"thread_id": thread_id, "action": "skipped", "reason": ctx.get("reason")}
    message_id = ctx["latest_message_id"]
    if dry_run:
        return {"thread_id": thread_id, "message_id": message_id, "action": "preview",
                "subject": ctx["subject"], "sender": ctx["sender"],
                "attachment_count": len(ctx.get("attachments", [])), "order_id_hints": ctx.get("order_id_hints", [])}
    store = get_state_store()
    if await asyncio.to_thread(store.is_processed, message_id):
        return {"thread_id": thread_id, "action": "skipped", "reason": "already_processed"}
    rfc_id = ctx.get("rfc_message_id", "")
    if not rfc_id:
        raise RuntimeError("missing_rfc_message_id")
    if await gmail_call("thread_has_draft_for_rfc_id", thread_id, rfc_id):
        await asyncio.to_thread(store.mark_processed, message_id, thread_id, "existing-draft")
        return {"thread_id": thread_id, "action": "skipped", "reason": "draft_already_exists"}
    result = await get_agent_runner().process_ticket(ctx)
    if result.get("processing_error"):
        raise RuntimeError("model_generation_failed")
    # Do not attach an outdated reply after a customer/support reply arrives.
    fresh = await gmail_call("fetch_thread_context", thread_id)
    if fresh.get("skip") or fresh.get("latest_message_id") != message_id:
        raise RuntimeError("conversation_changed")
    draft_id = await gmail_call(
        "create_thread_draft_and_label", thread_id=thread_id, to_email=ctx["sender"],
        subject=ctx["subject"], rfc_message_id=rfc_id,
        reply_body=result["draft_reply"], status_label=result["status_label"],
    )
    await asyncio.to_thread(store.mark_processed, message_id, thread_id, result["status_label"])
    return {"thread_id": thread_id, "message_id": message_id, "action": "draft_created",
            "draft_id": draft_id, "status_label": result["status_label"],
            "detected_category": result.get("detected_category")}


async def scan_unprocessed_inbox(payload: dict | None = None) -> dict:
    payload = payload or {"dry_run": True, "max_threads": 5}
    await verify_mailbox()
    thread_ids = payload.get("thread_ids")
    next_page = ""
    if thread_ids is None:
        token = payload.get("page_token")
        if token is None and not payload.get("dry_run", True):
            saved = await asyncio.to_thread(get_operations().get, "scan-page:" + get_settings().support_email)
            token = (saved or {}).get("token", "")
        try:
            page = await gmail_call("list_candidate_page", max_results=payload.get("max_threads", 5), page_token=token or "")
        except Exception as exc:
            if token and getattr(getattr(exc, "resp", None), "status", None) in (400, 404):
                page = await gmail_call("list_candidate_page", max_results=payload.get("max_threads", 5), page_token="")
            else:
                raise
        thread_ids, next_page = page["thread_ids"], page["next_page_token"]
    results = []
    for thread_id in dict.fromkeys(thread_ids):
        try:
            results.append(await handle_thread(thread_id, dry_run=payload.get("dry_run", True)))
        except Exception as exc:
            # Log exception class only; provider bodies can contain credentials/PII.
            logger.warning("Thread processing failed (%s)", type(exc).__name__)
            results.append({"thread_id": thread_id, "action": "error", **safe_error(exc)})
    failed_ids = [row["thread_id"] for row in results if row["action"] == "error"]
    return {"dry_run": payload.get("dry_run", True), "scanned": len(results),
            "succeeded": sum(row["action"] == "draft_created" for row in results),
            "previewed": sum(row["action"] == "preview" for row in results),
            "skipped": sum(row["action"] == "skipped" for row in results),
            "failed": len(failed_ids), "retry_thread_ids": failed_ids, "results": results,
            "next_page_token": next_page, "has_more": bool(next_page)}


async def process_notification(payload: dict) -> dict:
    """Caller holds mailbox lease. Save child jobs before moving the cursor."""
    await verify_mailbox()
    ops = get_operations()
    mailbox = get_settings().support_email
    previous = await asyncio.to_thread(ops.cursor, mailbox)
    history_id = payload["history_id"]
    if previous and int(history_id) <= int(previous):
        return {"queued": 0, "reason": "stale_notification"}
    bootstrap = not previous
    messages = []
    if previous:
        try:
            messages = await gmail_call("list_added_messages", previous)
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) != 404:
                raise
            bootstrap = True  # History expired: full unread-inbox recovery.
    if bootstrap:
        threads = await gmail_call("list_all_candidate_threads")
        messages = [{"thread_id": thread_id, "message_id": f"bootstrap:{history_id}:{thread_id}"} for thread_id in threads]
    child_ids = []
    for message in messages:
        job, _ = await asyncio.to_thread(
            ops.enqueue, "scan", {"dry_run": False, "thread_ids": [message["thread_id"]], "max_threads": 1},
            f"mail:{mailbox}:{message['message_id']}",
        )
        child_ids.append(job["id"])
    await asyncio.to_thread(ops.set_cursor, mailbox, history_id)
    return {"queued": len(child_ids), "child_job_ids": child_ids[:100], "child_ids_truncated": len(child_ids) > 100,
            "recovery": "unread_inbox_bootstrap" if bootstrap else "incremental_history"}


async def execute_job(job: dict) -> dict:
    if job["type"] == "notification":
        return await process_notification(job["payload"])
    return await scan_unprocessed_inbox(job["payload"])


async def run_one_job() -> bool:
    ops = get_operations()
    owner = uuid.uuid4().hex
    # One mailbox writer across processes/replicas, including scan/push/retry.
    if not await asyncio.to_thread(ops.acquire, "mailbox-work", owner, 900):
        return False
    job = None
    heartbeat = None
    execution = None
    try:
        job = await asyncio.to_thread(ops.claim, owner, get_settings().job_max_attempts, 900)
        if not job:
            return False

        async def renew():
            while True:
                await asyncio.sleep(30)
                ok = await asyncio.to_thread(ops.acquire, "mailbox-work", owner, 900)
                renewed = await asyncio.to_thread(ops.renew, job["id"], owner, 900)
                if not ok or not renewed:
                    raise RuntimeError("worker_lease_lost")

        heartbeat = asyncio.create_task(renew())
        execution = asyncio.create_task(execute_job(job))
        done, _ = await asyncio.wait([heartbeat, execution], return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            await heartbeat  # A lease failure cancels work before it can continue.
        result = await execution
        saved = await asyncio.to_thread(ops.finish, job["id"], owner, result)
        payload = job["payload"]
        if saved and job["type"] == "scan" and payload.get("thread_ids") is None and not payload.get("dry_run", True):
            # Save error/retry details before advancing. A crash here repeats a
            # page safely instead of losing the failed-thread list.
            await asyncio.to_thread(ops.set_scan_page, get_settings().support_email, result.get("next_page_token", ""))
    except asyncio.CancelledError:
        # A claimed job is recovered after lease expiry if process exits here.
        raise
    except Exception as exc:
        logger.warning("Job processing failed (%s)", type(exc).__name__)
        if job:
            await asyncio.to_thread(ops.fail, job["id"], owner, safe_error(exc), get_settings().job_max_attempts)
    finally:
        for task in (heartbeat, execution):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        await asyncio.to_thread(ops.release, "mailbox-work", owner)
    return job is not None


async def worker_loop():
    while True:
        _wake_worker.clear()
        try:
            if await run_one_job():
                continue
        except Exception as exc:
            logger.warning("Queue unavailable (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(_wake_worker.wait(), timeout=3)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    s = get_settings()
    if s.state_backend not in ("sqlite", "firestore"):
        raise RuntimeError("STATE_BACKEND must be sqlite or firestore")
    if os.getenv("K_SERVICE") and s.state_backend != "firestore":
        raise RuntimeError("Cloud Run requires Firestore for durable jobs; use requirements-cloud.txt")
    worker = asyncio.create_task(worker_loop()) if s.worker_enabled else None
    yield
    if worker:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


app = FastAPI(
    title="Ikarao 售后草稿 Agent", version="1.1.0", lifespan=lifespan,
    description="先检查状态，再模拟邮件，最后预览/处理真实邮箱。仅创建草稿，发送由人工完成。私有接口需填写 x-cron-secret。",
    openapi_tags=[{"name": "1 · 服务状态"}, {"name": "2 · 模拟邮件"},
                  {"name": "3 · 邮箱扫描与任务"}, {"name": "4 · 自动邮件通知"}],
)


class LimitBody:
    """Bound JSON bodies before Pydantic/base64 decoding (including chunked input)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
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


app.add_middleware(LimitBody)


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
    components: dict[str, ComponentStatus]


@app.get("/", include_in_schema=False)
async def home():
    return RedirectResponse("/docs")


@app.get("/healthz", tags=["1 · 服务状态"], response_model=HealthResponse, summary="检查服务和配置（不调用外部服务）")
async def healthz():
    s = get_settings()
    components = configuration_status(s)
    for name, check in _last_checks.items():
        components[name]["last_check"] = check
        if not components[name]["missing"]:
            components[name]["status"] = check["status"]
    return {"status": "ok", "version": "1.1.0", "support_email": s.support_email,
            "llm_provider": s.llm_provider, "llm_model": s.llm_model,
            "llm_configured": not components["llm"]["missing"],
            "supports_images": s.llm_supports_vision or s.llm_provider == "gemini",
            "supports_videos": s.llm_provider == "gemini", "state_backend": s.state_backend,
            "lingxing_mode": s.lingxing_mode, "lingxing_configured": not components["lingxing"]["missing"],
            "gmail_configured": not components["gmail"]["missing"], "worker_enabled": s.worker_enabled,
            "components": components}


class CheckRequest(BaseModel):
    targets: list[Literal["llm", "lingxing", "gmail"]] = Field(default_factory=lambda: ["llm", "lingxing", "gmail"], min_length=1, max_length=3)


@app.post("/connections/check", tags=["1 · 服务状态"], dependencies=[Depends(require_secret)], summary="手动检测真实连接（模型检测可能产生少量费用）")
async def connections_check(payload: CheckRequest = Body(default=CheckRequest())):
    import time
    result = {}
    for target in dict.fromkeys(payload.targets):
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


@app.post("/cron/scan-inbox", tags=["3 · 邮箱扫描与任务"], dependencies=[Depends(require_secret)], status_code=202,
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
