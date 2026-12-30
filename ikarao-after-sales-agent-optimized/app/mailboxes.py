"""Mailbox identity, isolated runtime and administrator-controlled OAuth grants."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from app import review_routes as review
from app.config import _clean_secret
from app.gmail_client import DRAFT_ONLY_SCOPES
from app.mail_display import DEFAULT_SIGNOFF
from app.operations import OperationsStore
from app.reply_quality import LANGUAGES
from app.workbench_users import digest

router = APIRouter(prefix='/review/mailboxes')
CALLBACK = '/review/mailboxes/oauth/callback'
TTL = 300


@dataclass(frozen=True)
class Binding:
    box: dict
    settings: object
    actor_id: str
    session_hash: str
    job_actor: str = ""
    require_session: bool = False


current: ContextVar[Binding | None] = ContextVar('selected_mailbox', default=None)


def base():
    return review.services().base_settings()


def init():
    users = review.users()
    _initialize(users)
    return users


from app.stability_schema import once


@once
def _initialize(users):
    with users.connection() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS mailboxes(
          id TEXT PRIMARY KEY,email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          config TEXT NOT NULL,revision INTEGER NOT NULL,grant_enc BLOB,invalid INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS mailbox_states(
          hash TEXT PRIMARY KEY,actor TEXT,session TEXT,expires REAL,box TEXT,revision INTEGER,verifier TEXT);
        """)
    return users


def legacy():
    return dict(id='default',email=base().support_email.lower(),channel='官网邮箱',enabled=True,
                sender_name='',default_signature=DEFAULT_SIGNOFF,member_ids=None,
                revision=0,grant_enc=None,invalid=False)


def unpack(row):
    return dict(**json.loads(row['config']),**{k:row[k] for k in ('id','email','revision','grant_enc','invalid')})


def load(db, key):
    row = db.execute('SELECT * FROM mailboxes WHERE id=?',(key,)).fetchone()
    if row:
        return unpack(row)
    if key == 'default':
        return legacy()
    raise HTTPException(403,'当前邮箱不存在或无权访问。')


def all_boxes():
    with init().connection() as db:
        return [load(db,'default')]+[unpack(r) for r in db.execute("SELECT * FROM mailboxes WHERE id!='default' ORDER BY rowid")]


def save(db, b, actor, action):
    fields = ('channel','sender_name','default_signature','enabled','member_ids','timer_commit','timer_snapshot','auth_state')
    b['revision'] += 1
    db.execute("""INSERT INTO mailboxes VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
        config=excluded.config,revision=excluded.revision,grant_enc=excluded.grant_enc,invalid=excluded.invalid""",
        (b['id'],b['email'],json.dumps({k:b[k] for k in fields if k in b}),b['revision'],b['grant_enc'],b['invalid']))
    review.UserStore.audit(db,actor['username'],action,b['email'],actor['id'],b['id'],{'revision':b['revision']})


def check_actor(db, uid, sid, admin=False, *, require_session=False):
    if not admin and (not uid or (uid=='operator' and not sid)):
        # Machine operations use their own authorization. Human actions only
        # support the legacy operator on an instance without workbench accounts.
        if not require_session or not db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            return 'admin'
    row = db.execute("""SELECT role FROM users JOIN sessions ON sessions.user_id=users.id
        WHERE users.id=? AND active=1 AND sessions.token=? AND expires>?""",(uid,sid,time.time())).fetchone()
    if not row or (admin and row[0]!='admin'):
        raise HTTPException(403,'请以有效管理员或已分配的账号重新登录。')
    return row[0]


def allowed(b, uid, role):
    return role=='admin' or b['member_ids'] is None or uid in b['member_ids']


def check(b, rev, uid, role):
    if not allowed(b,uid,role):
        raise HTTPException(403,'此账号未分配该邮箱。')
    if not b['enabled'] or (rev is not None and str(b['revision'])!=str(rev)):
        raise HTTPException(409,'邮箱已停用或配置已变化，请刷新后重试。')
    if b['invalid'] or (b['id']=='default' and b['email']!=base().support_email.lower()):
        raise HTTPException(503,'邮箱身份或授权失效，请管理员核对。')


def key_bytes():
    key=base64.urlsafe_b64decode(os.environ.get('MAILBOX_TOKEN_KEY',''))
    if len(key)!=32:
        raise ValueError('key')
    return key


# 1.7.11 stored nonce+ciphertext under the original GMAIL_CLIENT_* pair.
# A distinct, authenticated format prevents a Web grant from falling through
# to that pair when Web configuration is removed or changed.
WEB_GRANT = b'IK-GMAIL-WEB-2\0'


def web_client():
    cid = _clean_secret(os.getenv('MAILBOX_OAUTH_CLIENT_ID', ''))
    secret = _clean_secret(os.getenv('MAILBOX_OAUTH_CLIENT_SECRET', ''))
    if not cid or not secret or cid == base().gmail_client_id:
        raise ValueError('independent_web_client_required')
    return cid, secret


def grant_client(b):
    if b['grant_enc'].startswith(WEB_GRANT):
        return web_client()
    # Never try the new Web client on a grant issued by the original pair.
    s = base()
    if not s.gmail_client_id or not s.gmail_client_secret:
        raise ValueError('legacy_client_unavailable')
    return s.gmail_client_id, s.gmail_client_secret


def crypt(b, value=None, *, issuing_id=None):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    aes = AESGCM(key_bytes())
    aad = (b['id']+'\0'+b['email']).encode()
    data = b['grant_enc']
    if value is not None or data.startswith(WEB_GRANT):
        cid = web_client()[0]
        if issuing_id is not None and issuing_id != cid:
            raise ValueError('web_client_changed')
        aad += WEB_GRANT + cid.encode()
        if value is not None:
            nonce = os.urandom(12)
            return WEB_GRANT + nonce + aes.encrypt(nonce, value.encode(), aad)
        data = data[len(WEB_GRANT):]
    return aes.decrypt(data[:12], data[12:], aad).decode()


def state_digest(state, client_id, uri):
    # In-flight callbacks from a different OAuth application cannot complete.
    return digest('web-v2\0'+client_id+'\0'+uri+'\0'+state)


def paths(b):
    s=base()
    if b['id']=='default':
        return s.operations_db_path,s.sqlite_db_path
    def separate(path):
        p=Path(path)
        return str(p.with_name(p.stem+'-'+b['id']+p.suffix))
    return separate(s.operations_db_path),separate(s.sqlite_db_path)


@lru_cache(maxsize=64)
def queue(path):
    return OperationsStore('sqlite',path)


def operations(b):
    if b['id']=='default':
        return review.services().base_operations()
    return queue(paths(b)[0])


def bind(b, uid='', sid='', *, require_session=False):
    s=base()
    if b['grant_enc'] is not None:
        try:
            cid,secret=grant_client(b)
            token=crypt(b)
        except Exception:
            raise HTTPException(503,'邮箱授权不可用，请管理员核对授权客户端及密钥。') from None
        op,state=paths(b)
        s=replace(s,support_email=b['email'],gmail_refresh_token=token,
                  gmail_client_id=cid,gmail_client_secret=secret,
                  operations_db_path=op,sqlite_db_path=state)
    elif b['id']!='default':
        raise HTTPException(503,'邮箱未授权。')
    return Binding(b,s,uid,sid,require_session=require_session)


def select(request, actor, *, require_session=False):
    q=request.query_params
    h=request.headers
    values=[]
    for field in ('id','revision'):
        vs=h.getlist('x-mailbox-'+field)+q.getlist('mailbox_'+field)
        if len(set(vs))>1 or any(not v for v in vs):
            raise HTTPException(400,'邮箱选择冲突。')
        values.append(vs[0] if vs else None)
    key,rev=values
    cookie=request.cookies.get(review.COOKIE)
    sid=digest(cookie) if cookie and actor['id']!='operator' else ''
    with init().connection() as db:
        role=actor['role']
        if sid or (require_session and actor['id']=='operator'):
            role=check_actor(db,actor['id'],sid,require_session=require_session)
        b=load(db,key or 'default')
        check(b,rev,actor['id'],role)
        if request.method not in ('GET','HEAD') and rev is None and (key or b['revision']):
            raise HTTPException(409,'请刷新并确认邮箱版本。')
        if not key and db.execute("SELECT 1 FROM mailboxes WHERE id!='default' LIMIT 1").fetchone():
            raise HTTPException(409,'请明确选择邮箱。')
    binding=bind(b,actor['id'],sid,require_session=require_session)
    s=binding.settings
    if (key or b['revision']) and not (s.gmail_client_id and s.gmail_client_secret and s.gmail_refresh_token):
        raise HTTPException(503,'邮箱尚未授权。')
    return binding


def recheck():
    c=current.get()
    if c is None:
        return
    with review.users().connection() as db:
        role=check_actor(db,c.actor_id,c.session_hash,require_session=c.require_session)
        check(load(db,c.box['id']),c.box['revision'],c.actor_id,role)
        if c.job_actor:
            row=db.execute('SELECT role FROM users WHERE id=? AND active=1',(c.job_actor,)).fetchone()
            if not row or not allowed(c.box,c.job_actor,row[0]):
                raise HTTPException(403,'起草人已失去该邮箱权限。')


def invalidate(reason="revoked"):
    c=current.get()
    if c:
        with init().connection() as db:
            db.execute('BEGIN IMMEDIATE')
            b=load(db,c.box['id'])
            if b['revision']==c.box['revision']:
                from app.stability import alert
                alert('auth_'+reason)
                b.update(invalid=True,auth_state=reason)
                save(db,b,{'id':'system','username':'system'},'mailbox_auth_failed')


def public(b,admin):
    data={k:b[k] for k in ('id','email','channel','sender_name','default_signature','enabled','revision')}
    if admin:
        data['member_ids']=b['member_ids']
    status='connected'
    try:
        check(b,None,'','admin')
        s=bind(b).settings
        if not (s.gmail_client_id and s.gmail_client_secret and s.gmail_refresh_token):
            status='unconfigured'
    except HTTPException:
        status='reauth_required' if b['enabled'] else 'disabled'
    timer=recover_timer(b)
    from app.reply_quality import batch_reply_options
    return dict(**data,auth_state=b.get('auth_state','unverified') if b['invalid'] else status,is_default=b['id']=='default',status=status,available=status=='connected',
                auto_draft=bool(timer['enabled']),reply_language=timer.get('reply_language','auto'),
                auto_reply_language=batch_reply_options(timer)['reply_language'])


def redirect():
    uri=os.getenv('MAILBOX_OAUTH_REDIRECT_URI','')
    u=urlsplit(uri)
    if (not u.hostname or u.username or u.password or u.query or u.fragment or u.path!=CALLBACK
        or not (u.scheme=='https' or (u.scheme=='http' and u.hostname in ('localhost','127.0.0.1','::1')))):
        raise ValueError('redirect')
    return uri


def configured(request):
    try:
        key_bytes()
        web_client()
        return redirect()==str(request.base_url).rstrip('/')+CALLBACK
    except ValueError:
        return False


def administrator(request):
    review.administrator(request)
    if not request.cookies.get(review.COOKIE) or request.state.actor['id']=='operator':
        raise HTTPException(403,'请使用管理员账号登录。')
    return request.state.actor,digest(request.cookies[review.COOKIE])


@router.get('',dependencies=[Depends(review.access)])
async def listing(request:Request):
    a=request.state.actor
    admin=a['role']=='admin'
    def items():
        rows=[public(b,admin) for b in all_boxes() if allowed(b,a['id'],a['role'])]
        return [r for r in rows if admin or r['available']]
    rows=await asyncio.to_thread(items)
    return dict(mailboxes=rows,unified_inbox=True,admin=admin,oauth_configured=admin and configured(request),
                selected_id=next((r['id'] for r in rows if r['available']),None))


class Edit(BaseModel):
    model_config=ConfigDict(extra='forbid')
    revision:int=Field(ge=0)
    enabled:bool|None=None
    channel:str|None=Field(None,min_length=1,max_length=50)
    sender_name:str|None=Field(None,max_length=100)
    default_signature:str|None=Field(None,max_length=1200)
    auto_draft:bool|None=None
    reply_language:str|None=None
    member_ids:list[str]|None=Field(None,max_length=2000)


def attached_state(db,b):
    row=db.execute("SELECT data FROM ticks.operations WHERE key=?",('auto-scan:'+b['email'],)).fetchone()
    return json.loads(row[0]) if row else {}


def write_timer(db,b,state):
    db.execute("INSERT OR REPLACE INTO ticks.operations(key,kind,data) VALUES(?,?,?)",
               ('auto-scan:'+b['email'],'auto_scan',json.dumps(state)))


def recover_timer(b):
    # An attached SQLite transaction rolls back both writes on exceptions.
    # WAL does not guarantee multi-file atomicity on power loss. The registry
    # is authoritative on mismatched commit ids. Never run a stray enable.
    state=operations(b).auto_scan(b['email'])
    if state.get('timer_commit')==b.get('timer_commit'):
        return state
    with init().connection() as db:
        db.execute('ATTACH DATABASE ? AS ticks',(paths(b)[0],))
        db.execute('BEGIN IMMEDIATE')
        latest=load(db,b['id'])
        if latest['revision']!=b['revision']:
            raise HTTPException(409,'邮箱版本已变更，请刷新。')
        state=attached_state(db,latest)
        if state.get('timer_commit')!=latest.get('timer_commit'):
            state=latest.get('timer_snapshot')
            if state:
                write_timer(db,latest,state)
            else:
                db.execute('DELETE FROM ticks.operations WHERE key=?',('auto-scan:'+b['email'],))
    return operations(b).auto_scan(b['email'])


def modify(key,edit,a,sid):
    changes=edit.model_dump(exclude_unset=True,exclude={'revision'})
    if not changes or None in changes.values():
        raise HTTPException(422,'请提供有效邮箱设置。')
    for k in ('sender_name','channel'):
        if k in changes:
            changes[k]=changes[k].strip()
            if re.search(r'[\x00-\x1f\x7f]',changes[k]) or (k=='channel' and not changes[k]):
                raise HTTPException(422,'渠道或发件人显示名无效。')
    if '\0' in changes.get('default_signature','') or changes.get('reply_language','auto') not in LANGUAGES:
        raise HTTPException(422,'签名或语言无效。')
    with init().connection() as db:
        timer_edit='auto_draft' in changes or 'reply_language' in changes
        if timer_edit:
            # Resolve only a server-owned id before ATTACH. Take both writer
            # locks before re-reading the revision and existing scan cutoff.
            old=load(db,key)
            operations(old)
            db.execute('ATTACH DATABASE ? AS ticks',(paths(old)[0],))
        db.execute('BEGIN IMMEDIATE')
        check_actor(db,a['id'],sid,True)
        b=load(db,key)
        if b['revision']!=edit.revision:
            raise HTTPException(409,'邮箱设置已变化。')
        if 'member_ids' in changes:
            members=set(changes['member_ids'])
            if members-{r[0] for r in db.execute("SELECT id FROM users WHERE active=1 AND role='staff'")}:
                raise HTTPException(422,'请选择有效客服。')
            changes['member_ids']=sorted(members)
        b.update(changes)
        if timer_edit:
            state=attached_state(db,b)
            enabled=changes.get('auto_draft',state.get('enabled',False))
            if enabled and not state.get('enabled'):
                check(b,None,'','admin')
                config=bind(b).settings
                if not all((config.gmail_client_id,config.gmail_client_secret,config.gmail_refresh_token,config.worker_enabled,config.llm_api_key)):
                    raise HTTPException(503,'请先核对邮箱授权、后台任务与模型配置。')
            updated=OperationsStore.scan_settings(state,enabled,
                    state['interval_seconds'] if state.get('workbench_initialized') else 60,
                    state['max_threads'] if state.get('workbench_initialized') else 3,True,edit.reply_language)
            updated['timer_commit']=b['timer_commit']=uuid.uuid4().hex
            b['timer_snapshot']=updated
            write_timer(db,b,updated)
        save(db,b,a,'mailbox_settings')
    return public(b,True)


@router.put('/{key}',dependencies=[Depends(review.access)])
async def update(key:str,payload:Edit,request:Request):
    return {'mailbox':await asyncio.to_thread(modify,key,payload,*administrator(request))}


class Start(BaseModel):
    model_config=ConfigDict(extra='forbid')
    mailbox_id:str|None=None
    revision:int|None=None


@router.post('/oauth/start',dependencies=[Depends(review.access)])
async def start(payload:Start,request:Request):
    a,sid=administrator(request)
    if not configured(request):
        raise HTTPException(503,'Google 授权尚未配置，请管理员核对服务端设置。')
    client_id,uri=web_client()[0],redirect()
    state=secrets.token_urlsafe(32)
    verifier=secrets.token_urlsafe(48)
    with init().connection() as db:
        db.execute('BEGIN IMMEDIATE')
        check_actor(db,a['id'],sid,True)
        if payload.mailbox_id is not None and load(db,payload.mailbox_id)['revision']!=payload.revision:
            raise HTTPException(409,'请刷新邮箱设置。')
        db.execute('DELETE FROM mailbox_states WHERE expires<=?',(time.time(),))
        db.execute('INSERT INTO mailbox_states VALUES(?,?,?,?,?,?,?)',
                   (state_digest(state,client_id,uri),a['id'],sid,time.time()+TTL,payload.mailbox_id,payload.revision,verifier))
    params=dict(client_id=client_id,redirect_uri=uri,response_type='code',
                access_type='offline',prompt='consent select_account',scope=' '.join(DRAFT_ONLY_SCOPES),
                state=state,code_challenge_method='S256',
                code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('='))
    return dict(authorization_url='https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(params),expires_in=TTL)


@router.get('/oauth/callback',include_in_schema=False)
async def landing(request:Request):
    # Strict cookies are unavailable on an external redirect. Complete only by
    # same-origin POST from this document, never using a bearer state alone.
    request.scope['query_string']=b''
    nonce=secrets.token_urlsafe(20)
    return HTMLResponse("""<!doctype html><meta charset=utf-8><title>Google 授权</title>
    <p id="msg">正在核对授权…</p><script nonce="%s">
    (async()=>{const q=new URLSearchParams(location.search);
    history.replaceState(null,'',location.pathname);
    let ok=false;
    try{const r=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({state:q.get('state')||'',code:q.get('code')||''})});ok=r.ok&&(await r.json()).ok===true}catch{}
    document.getElementById('msg').textContent=ok?'邮箱授权成功，可关闭此窗口。':'授权未完成，请核对账号并重新授权。';
    if(window.opener)window.opener.postMessage({type:'ikarao-mailbox-oauth',ok},location.origin);
    })()</script>"""%nonce,headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer',
          'Content-Security-Policy':f"default-src 'none'; connect-src 'self'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"})


async def exchange(code, verifier, *, credentials, uri):
    cid,secret=credentials
    client_fields={'client_id':cid,'client_secret':secret}
    async with httpx.AsyncClient(timeout=15,trust_env=False) as client:
        async def obtain(**fields):
            response=await client.post('https://oauth2.googleapis.com/token',data={**client_fields,**fields})
            response.raise_for_status()
            return response.json()

        token=await obtain(code=code,code_verifier=verifier,redirect_uri=uri,grant_type='authorization_code')
        if not set(DRAFT_ONLY_SCOPES)<=set(token.get('scope','').split()) or not token.get('refresh_token'):
            raise ValueError('incomplete')
        # Validate the durable credential, not just the short-lived access
        # token. No existing grant is touched before the refresh and identity
        # check both succeed.
        fresh=await obtain(grant_type='refresh_token',refresh_token=token['refresh_token'])
        if 'scope' in fresh and not set(DRAFT_ONLY_SCOPES)<=set(fresh['scope'].split()):
            raise ValueError('incomplete')
        profile=await client.get('https://gmail.googleapis.com/gmail/v1/users/me/profile',
                                 headers={'Authorization':'Bearer '+fresh['access_token']})
        profile.raise_for_status()
        return profile.json()['emailAddress'].lower(),fresh.get('refresh_token') or token['refresh_token']


class Callback(BaseModel):
    state:str
    code:str


@router.post('/oauth/callback',dependencies=[Depends(review.access)],include_in_schema=False)
async def finish(payload:Callback,request:Request):
    a,sid=administrator(request)
    if not configured(request):
        raise HTTPException(503,'授权未配置。')
    credentials,uri=web_client(),redirect()
    users=init()
    with users.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM mailbox_states WHERE hash=? AND actor=? AND session=? AND expires>?',
                       (state_digest(payload.state,credentials[0],uri),a['id'],sid,time.time())).fetchone()
        if not row:
            raise HTTPException(409,'授权请求已过期或无效。')
        db.execute('DELETE FROM mailbox_states WHERE hash=?',(row['hash'],))
    if not payload.code:
        raise HTTPException(400,'授权已取消。')
    try:
        email,token=await exchange(payload.code,row['verifier'],credentials=credentials,uri=uri)
        if not re.fullmatch(r'[^\s<>@,]+@[^\s<>@,]+',email) or not token:
            raise ValueError('profile')
    except Exception:
        raise HTTPException(502,'未获得完整 Gmail 授权，请重新授权。') from None
    with users.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        check_actor(db,a['id'],sid,True)
        if not configured(request) or web_client()!=credentials or redirect()!=uri:
            raise HTTPException(409,'授权配置已变化，请重新发起授权。')
        if row['box']:
            b=load(db,row['box'])
            if b['email']!=email or b['revision']!=row['revision']:
                raise HTTPException(409,'授权账号不匹配或邮箱配置已变化。')
        else:
            if email==legacy()['email'] or db.execute('SELECT 1 FROM mailboxes WHERE email=?',(email,)).fetchone():
                raise HTTPException(409,'邮箱已存在，请在原邮箱重新授权。')
            # Freeze the original staff roster once; users added later need assignment.
            original=load(db,'default')
            if original['member_ids'] is None:
                original['member_ids']=[r[0] for r in db.execute("SELECT id FROM users WHERE active=1 AND role='staff'")]
                save(db,original,a,'mailbox_legacy_members')
            b=dict(legacy(),id=uuid.uuid4().hex,email=email,channel='Gmail',member_ids=[])
        b.update(grant_enc=crypt(b,token,issuing_id=credentials[0]),invalid=False,auth_state='connected')
        save(db,b,a,'mailbox_reauthorize' if row['box'] else 'mailbox_add')
    return {'ok':True}


async def each(operation):
    """Background queues, scans and sync always run under a fresh mailbox binding."""
    if base().state_backend!='sqlite':
        return await operation()
    rows=await asyncio.to_thread(all_boxes)
    def prepare(b):
        if not b['enabled'] or b['invalid']:return None
        check(b,None,'','admin')
        recover_timer(b)
        return bind(b)

    async def one(binding):
        from app.stability import alert
        if binding is None:return False
        if isinstance(binding,Exception):
            alert('mailbox_setup_failed')
            return False
        token=current.set(binding)
        try:
            return bool(await operation())
        except Exception as error:
            alert('mailbox_worker_failed')
            review.logger.warning('Mailbox background operation failed (%s)',type(error).__name__)
            return False
        finally:
            current.reset(token)

    worked=False
    for i in range(0,len(rows),4):
        # Launch in directory order after parallel local setup, without waiting
        # for one inbox's network calls or generation before starting the next.
        bindings=await asyncio.gather(*(asyncio.to_thread(prepare,b) for b in rows[i:i+4]),return_exceptions=True)
        worked=any(await asyncio.gather(*(one(b) for b in bindings))) or worked
    return worked


def version():
    c=current.get()
    return c.box['revision'] if c else 0


def language(payload):
    """Default language for a new outbound composition without an incoming message."""
    if 'reply_language' in payload.model_fields_set or current.get() is None:
        return payload
    b=current.get().box
    default=operations(b).auto_scan(b['email']).get('reply_language','auto')
    return payload.model_copy(update={'reply_language':default}) if default in LANGUAGES else payload


def sender(client):
    from email.headerregistry import Address
    c=current.get()
    if c is None:
        return getattr(client,'support_email','')
    if client.support_email.casefold()!=c.box['email']:
        raise HTTPException(409,'发件邮箱不一致。')
    return str(Address(display_name=c.box['sender_name'],addr_spec=c.box['email']))


def verify_job(payload):
    c=current.get()
    uid=payload.get('requester')
    if (payload.get('mailbox_revision',0)!=version() or
            payload.get('mailbox',review.services().get_settings().support_email)!=review.services().get_settings().support_email):
        raise HTTPException(409,'任务所属邮箱已变化。')
    with init().connection() as db:
        if 'requester_session' in payload:
            sid=payload['requester_session']
            if not c or not uid or uid=='operator' or not sid:
                raise HTTPException(403,'起草请求缺少有效工作台会话。')
            role=check_actor(db,uid,sid,require_session=True)
            check(load(db,c.box['id']),c.box['revision'],uid,role)
            return
        if not uid or uid=='operator':
            check_actor(db,uid,'',require_session=True)
        else:
            row=db.execute('SELECT role FROM users WHERE id=? AND active=1',(uid,)).fetchone()
            if not row or not c:
                raise HTTPException(403,'起草请求已失去邮箱权限。')
            check(load(db,c.box['id']),c.box['revision'],uid,row[0])


@contextmanager
def job_owner(payload):
    bound=current.get()
    uid=payload.get('requester')
    if not bound or not uid or uid=='operator':
        yield
        return
    if 'requester_session' in payload:
        owner=replace(bound,actor_id=uid,session_hash=payload['requester_session'],require_session=True)
    else:
        owner=replace(bound,job_actor=uid)
    token=current.set(owner)
    try:
        yield
    finally:
        current.reset(token)


class HealthCheck(BaseModel):
    model_config=ConfigDict(extra='forbid')
    revision:int=Field(ge=0)


@router.post('/{key}/recheck',dependencies=[Depends(review.access)])
async def recheck_identity(key:str,payload:HealthCheck,request:Request):
    actor,sid=administrator(request)
    from app import main,stability
    def read(db):
        check_actor(db,actor['id'],sid,admin=True)
        b=load(db,key)
        if b['revision']!=payload.revision or not b['enabled'] or not b['invalid']:
            raise HTTPException(409,'邮箱状态已改变，请重新加载。')
        if key=='default' and b['email']!=base().support_email.lower():
            raise HTTPException(409,'原邮箱与服务器配置不匹配。')
        return b
    def verify():
        with init().connection() as db:
            b=read(db)
        from app.review_routes import expire_reader_identities
        expire_reader_identities()
        client=main.build_gmail(bind(b).settings)
        return str(client.get_profile().get('emailAddress','')).lower()==b['email'].lower()
    try:
        valid=await asyncio.wait_for(asyncio.to_thread(verify),15)
    except HTTPException:raise
    except Exception:
        stability.alert('auth_recheck_failed')
        raise HTTPException(503,'暂时不能核实原邮箱，原状态不变。') from None
    if not valid:
        raise HTTPException(409,'实际授权邮箱不匹配，未恢复。')
    def finish():
        with init().connection() as db:
            db.execute('BEGIN IMMEDIATE')
            b=read(db)
            b.update(invalid=False,auth_state='connected')
            save(db,b,actor,'mailbox_identity_recovered')
        if key=='default':main._gmail_client=None
        return dict(ok=True,revision=b['revision'])
    return await asyncio.to_thread(finish)


@router.get('/stability/status',dependencies=[Depends(review.access)])
async def diagnostics(request:Request,offset:int=0):
    administrator(request)
    from app import stability,mail_sync
    from app.mail_archive import MailArchive
    def collect():
        rows=[]
        path=mail_sync.store().path
        for box in all_boxes():
            mirror=MailArchive(path,box['email'])
            state=mirror.state()
            rows.append(dict(id=box['id'],failures=mirror.failures(offset=max(0,offset)),
                sync={k:state.get(k) for k in ('last_success','error','older_error','recovery_required','failure_count')}))
        return dict(alerts=stability.alerts(),mailboxes=rows)
    return await asyncio.to_thread(collect)
