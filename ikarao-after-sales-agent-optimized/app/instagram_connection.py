"""Brand-scoped Instagram API with Unified Login."""
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app import mailboxes, review_routes
from app.meta_messaging import ENDPOINT, secret

router = APIRouter()
ROOT = '/review/social/instagram'
CALLBACK = ROOT + '/callback'
BRAND = 'ikaraoofficial'
KEY = 'social-instagram-unified'
SCOPES = {'instagram_basic', 'instagram_manage_messages'}
MESSAGE_FIELDS = ('messages', 'messaging_postbacks')


def store():
    from app.main import base_operations
    return base_operations()


def configuration():
    app_id = os.getenv('META_APP_ID', '')
    config_id = os.getenv('META_IG_LOGIN_CONFIG_ID', '')
    asset = os.getenv('META_INSTAGRAM_ID', '')
    version = os.getenv('META_GRAPH_VERSION', '')
    hook = urlsplit(os.getenv('META_CALLBACK_URL', ''))
    if (not all(re.fullmatch('[0-9]+', v) for v in (app_id, config_id, asset))
            or not re.fullmatch(r'v[0-9]+\.[0-9]+', version) or hook.scheme != 'https'
            or not hook.hostname or hook.username or hook.password or hook.query or hook.fragment
            or hook.path != ENDPOINT):
        raise HTTPException(503, '请先配置 Meta 统一登录配置编号和工作台公网回调地址。')
    return app_id, config_id, asset, version, 'https://' + hook.netloc + CALLBACK


def crypto():
    try:
        return AESGCM(mailboxes.key_bytes())
    except ValueError:
        raise HTTPException(503, '工作台授权凭据加密尚未配置。') from None


def binding(cfg):
    app, config, asset, _, redirect = cfg
    return f'instagram-unified:{app}:{config}:{asset}:{redirect}'.encode()


def state_digest(state, actor, session, cfg):
    return hashlib.sha256(binding(cfg) + json.dumps([state, actor, session]).encode()).hexdigest()


def graph(version, method, path, params=None, token=None):
    # Never log token exchange URLs or follow externally supplied pagination links.
    conn = http.client.HTTPSConnection('graph.facebook.com', timeout=12)
    headers = {'Accept': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    route = f'/{version}/{path}'
    form = urlencode(params or {})
    if method == 'GET' and form:
        route += '?' + form
    if method == 'POST':
        headers['Content-Type'] = 'application/x-www-form-urlencoded'
    try:
        conn.request(method, route, body=form if method == 'POST' else None, headers=headers)
        response = conn.getresponse()
        raw = response.read(2_000_001)
        if response.status != 200 or len(raw) > 2_000_000:
            raise HTTPException(502, 'Meta 未确认此项授权或订阅，请核对应用设置。')
        body = json.loads(raw)
        if not isinstance(body, dict) or 'error' in body:
            raise ValueError()
        return body
    except (OSError, ValueError, http.client.HTTPException):
        raise HTTPException(502, '未能读取 Meta 授权结果。') from None
    finally:
        conn.close()


def rows(version, path, fields, token):
    params = {'fields': fields, 'limit': 100}
    seen = set()
    for _ in range(100):
        page = graph(version, 'GET', path, params, token)
        data = page.get('data')
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            break
        yield from data
        paging = page.get('paging') or {}
        if not paging.get('next'):
            return
        cursor = (paging.get('cursors') or {}).get('after')
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            break
        seen.add(cursor)
        params['after'] = cursor
    raise HTTPException(502, 'Meta 未返回完整的资产或订阅列表。')


def authorize(cfg, code):
    app, _, asset, version, redirect = cfg
    app_secret = secret('META_APP_SECRET_FILE').decode('ascii')
    response = graph(version, 'GET', 'oauth/access_token', dict(client_id=app, client_secret=app_secret,
                                                               redirect_uri=redirect, code=code))
    token = response.get('access_token')
    if not isinstance(token, str) or not token:
        raise HTTPException(502, 'Meta 未返回 Instagram 访问口令。')
    info = graph(version, 'GET', 'debug_token', {'input_token': token}, app + '|' + app_secret).get('data') or {}
    scopes = set(info.get('scopes') or [])
    if (info.get('is_valid') is not True or info.get('app_id') != app or not SCOPES <= scopes
            or scopes - SCOPES - {'public_profile'}):
        raise HTTPException(409, '请为此应用使用仅包含 Instagram 基本资料与消息权限的配置。')
    expires = min((n for n in (info.get('expires_at'), info.get('data_access_expires_at')) if n), default=0)
    if expires and expires <= time.time():
        raise HTTPException(409, 'Instagram 授权已过期。')
    accounts = rows(version, 'me/assigned_instagram_accounts', 'id,username', token)
    if not any(a.get('id') == asset and str(a.get('username', '')).lower() == BRAND for a in accounts):
        raise HTTPException(409, '授权资产中未找到已配置的 @ikaraoofficial。')
    nonce = os.urandom(12)
    cipher = crypto().encrypt(nonce, token.encode(), binding(cfg))
    return dict(cipher=base64.urlsafe_b64encode(nonce + cipher).decode(), expires=expires,
                asset=asset, app=app)


def read_subscription(version, path, app, token):
    for row in rows(version, path, 'app_id,subscribed_fields', token):
        if str(row.get('app_id')) != app:
            continue
        fields = row.get('subscribed_fields')
        if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            raise HTTPException(502, 'Meta 返回的 Instagram 订阅字段格式异常。')
        return set(fields)
    return set()


def ensure_subscription(cfg, grant, *, after_login=False):
    app, _, asset, version, _ = cfg
    if (grant.get('app'), grant.get('asset')) != (app, asset):
        raise HTTPException(409, '此授权与目标应用或 Instagram 资产不匹配。')
    token = token_for(grant)
    path = asset + '/subscribed_apps'
    before = read_subscription(version, path, app, token)
    required = set(MESSAGE_FIELDS)
    actual = before
    posted = after_login or not required.issubset(before)
    if posted:
        # Preserve any other fields already registered for this app on this asset.
        requested = list(MESSAGE_FIELDS) + sorted(before - required)
        result = graph(version, 'POST', path, {'subscribed_fields': ','.join(requested)}, token)
        if result.get('success') is not True:
            raise HTTPException(502, 'Meta 未确认 Instagram 账号订阅。')
        actual = read_subscription(version, path, app, token)
        if not set(requested).issubset(actual):
            raise HTTPException(502, '未能核实目标 Instagram 账号的消息订阅。')
    verified_at = int(time.time())

    def activate(row):
        row = dict(row or {})
        latest = row.get('pending_grant') or row.get('grant') or {}
        if latest.get('cipher') != grant['cipher']:
            raise HTTPException(409, '验证期间授权已变化，请重新检查。')
        row.pop('pending_grant', None)
        row['grant'] = dict(grant, verified_at=verified_at)
        return row, None

    store()._atomic(KEY, activate)
    return dict(ok=True, app_id=app, instagram_id=asset, graph_version=version,
                fields_before=sorted(before), fields_verified=sorted(actual),
                subscription_posted=posted, verified_at=verified_at)


def token_for(grant):
    if grant.get('expires') and grant['expires'] <= time.time():
        raise HTTPException(503, 'Instagram 授权已到期，请重新连接。')
    try:
        raw = base64.urlsafe_b64decode(grant['cipher'])
        return crypto().decrypt(raw[:12], raw[12:], binding(configuration())).decode()
    except (ValueError, InvalidTag, KeyError):
        raise HTTPException(503, 'Instagram 授权与当前配置不符，请重新连接。') from None


def active_grant():
    return (store().get(KEY) or {}).get('grant')


def admin_context(request):
    actor, session = mailboxes.administrator(request)
    cfg = configuration()
    if str(request.base_url).rstrip('/') + CALLBACK != cfg[-1]:
        raise HTTPException(409, '请从工作台正式域名打开 Instagram 授权。')
    return actor['id'], session, cfg


@router.post(ROOT + '/connect', dependencies=[Depends(review_routes.access)])
def start(request: Request):
    actor, session, cfg = admin_context(request)
    crypto()
    secret('META_APP_SECRET_FILE')
    state = secrets.token_urlsafe(32)
    proof = state_digest(state, actor, session, cfg)
    store()._atomic(KEY, lambda old: (dict(old or {}, attempt=proof, used=False, until=time.time()+600), None))
    query = dict(client_id=cfg[0], config_id=cfg[1], redirect_uri=cfg[-1], response_type='code', display='popup', prompt='login',
                 override_default_response_type='true', state=state)
    return {'url': 'https://www.facebook.com/dialog/oauth?' + urlencode(query)}


@router.get(CALLBACK, include_in_schema=False)
def landing(request: Request):
    request.scope['query_string'] = b''
    nonce = secrets.token_urlsafe(24)
    return HTMLResponse("""<!doctype html><meta charset=utf-8><title>Instagram 授权</title>
<p id="result">正在核对 Instagram 授权…</p><a href="/workbench">返回工作台</a>
<script nonce="%s">(async()=>{
const q=new URLSearchParams(location.search);
history.replaceState(null,'',location.pathname);
let message='授权未完成，请返回工作台重试。';
try {
  const r=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({state:q.get('state')||'',code:q.get('code')||''})});
  const data=await r.json();
  if(r.ok && data.ok) message='已连接 @ikaraoofficial，并已核实消息订阅。';
  else if(typeof data.detail==='string') message=data.detail;
} catch {}
document.getElementById('result').textContent=message;
})()</script>""" % nonce, headers={'Cache-Control':'no-store', 'Referrer-Policy':'no-referrer',
        'Content-Security-Policy':f"default-src 'none'; connect-src 'self'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'"})


class Callback(BaseModel):
    state: str = Field(min_length=1, max_length=128)
    code: str = Field(max_length=8192)


@router.post(CALLBACK, dependencies=[Depends(review_routes.access)], include_in_schema=False)
def finish(request: Request, payload: Callback):
    actor, session, cfg = admin_context(request)
    proof = state_digest(payload.state, actor, session, cfg)

    def check(row):
        if not row or not hmac.compare_digest(row.get('attempt', ''), proof) or row['until'] <= time.time():
            raise HTTPException(409, '授权已过期或已替换，请重新连接。')

    def claim(row):
        check(row)
        if row['used']:
            raise HTTPException(409, '本次授权已处理。')
        return dict(row, used=True), None

    store()._atomic(KEY, claim)
    if not payload.code:
        raise HTTPException(409, 'Instagram 授权已取消。')
    grant = authorize(cfg, payload.code)

    def stage(row):
        check(row)
        # A failed Graph read-back can be retried without losing the exchanged token.
        return dict(row, pending_grant=grant), None

    store()._atomic(KEY, stage)
    ensure_subscription(cfg, grant, after_login=True)
    return {'ok':True}


@router.post(ROOT + '/resubscribe', dependencies=[Depends(review_routes.access)])
def resubscribe(request: Request):
    _, _, cfg = admin_context(request)
    row = store().get(KEY) or {}
    grant = row.get('pending_grant') or row.get('grant')
    if not grant:
        raise HTTPException(409, '工作台尚无可用的 Instagram 品牌授权。')
    return ensure_subscription(cfg, grant)
