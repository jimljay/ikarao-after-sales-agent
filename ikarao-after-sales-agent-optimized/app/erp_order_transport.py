"""One Lingxing MCP business action per scheduled order attempt.

MCP initialization is separate from order attempts. No implicit session retry,
alternate selector or pagination is performed in this transport.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from email.utils import parsedate_to_datetime

from app.lingxing_mcp_service import ALLOWED_LINGXING_READ_TOOL_IDS
from app.mcp_client import MCP_PROTOCOL_VERSION, RemoteMCPClient, parse_sse_jsonrpc_messages, _extract_mcp_call_result


RATE_CODES = {'429', '103', '3001008','RATE_LIMITED','TOO_MANY_REQUESTS'}
AUTH_CODES = {'401', '403', '2001001', '2001002', '2001003', '2001004', '2001005', '2001008', '2001009','UNAUTHORIZED','FORBIDDEN','PERMISSION_DENIED','INVALID_TOKEN','INVALID_KEY'}
RATE_MESSAGE = re.compile(r'(?i)\b(?:too many requests|rate[ _-]?limit(?:ed| exceeded)?|request frequency)\b|限流|频控|请求(?:过于|太|过)频繁|频率.{0,12}(?:限制|过高|超出)|超过.{0,8}频率')
AUTH_MESSAGE = re.compile(r'(?i)\b(?:permission denied|forbidden|unauthori[sz]ed|not authorized|access denied)\b|无权限|未授权|权限不足|鉴权失败|授权(?:失效|被禁用)')
TIMEOUT_MESSAGE = re.compile(r'(?i)\b(?:timeout|timed out)\b|超时')
INVALID_KEY_MESSAGE = re.compile(r'(?i)(?:invalid|expired|missing).{0,12}(?:key|token)|(?:key|token).{0,12}(?:invalid|expired)|密钥.{0,12}(?:无效|过期|失效)|授权(?:失效|被禁用)')
SAFE_TEXT = {
    'rate_limited': '上游返回请求频率限制',
    'permission_denied': '上游拒绝授权或工具权限',
    'timeout': '领星请求超时',
    'query_failed': '领星业务返回错误',
    'transport_error': '领星连接或响应不可用',
    'session_error': '领星 MCP 会话不可用',
    'incomplete_response': '领星结果覆盖不完整',
}


def _code(value):
    # Codes are scalar fields, never substrings of an arbitrary request id.
    return str(value).upper() if isinstance(value, (str, int)) and not isinstance(value, bool) and re.fullmatch(r'(?:-?\d{1,9}|[A-Za-z][A-Za-z0-9_]{0,47})', str(value)) else ''


def _retry_after(value, now=None):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            seconds=float(value)
            return max(0,seconds) if math.isfinite(seconds) else 0
        except (ValueError, OverflowError):
            try:
                return max(0, parsedate_to_datetime(value).timestamp() - (time.time() if now is None else now))
            except (ValueError, TypeError, OverflowError, AttributeError):
                pass
    return 0


def _request_ref(value):
    if isinstance(value,str) and value:
        # Keep a vendor UUID useful to support. Other formats may embed ids,
        # addresses or secrets and are only retained as a diagnostic fingerprint.
        if re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}',value):
            return value
        return 'sha256:' + hashlib.sha256(value.encode()).hexdigest()[:16]
    return ''


def _error(*, http=0, rpc='', business='', message='', retry_after=0, request_id='', phase='action'):
    rpc,business=_code(rpc),_code(business)
    # Match only the actual provider error message. Remove explicit request-id
    # fragments even if the provider embeds them in prose.
    message=re.sub(r'(?i)(?:request[_ -]?id|trace[_ -]?id|请求标识)\s*[=:：]?\s*[\w-]+','',str(message or '')[:1500])
    codes={str(http),rpc,business}
    if http in (401,403):
        category,block='permission_denied','issuer'
    elif http==429 or codes & RATE_CODES:
        category,block='rate_limited',''
    elif codes & AUTH_CODES or AUTH_MESSAGE.search(message) or INVALID_KEY_MESSAGE.search(message):
        category='permission_denied'
        block='issuer' if codes & {'UNAUTHORIZED','INVALID_TOKEN','INVALID_KEY'} or INVALID_KEY_MESSAGE.search(message) else 'tool'
    elif RATE_MESSAGE.search(message):
        category,block='rate_limited',''
    elif TIMEOUT_MESSAGE.search(message):
        category,block='timeout',''
    elif http in (404,410) or rpc in {'-32001','-32002'}:
        category,block='session_error',''
    else:
        category,block=('transport_error' if http>=500 else 'query_failed'),''
    return {'category':category,'http_status':http or None,'rpc_code':rpc or None,'business_code':business or None,
            'retry_after':retry_after, 'request_id':_request_ref(request_id),'phase':phase,
            'message':SAFE_TEXT[category],'block':block}


def _error_fields(data):
    if not isinstance(data,dict):
        return {'message':data if isinstance(data,str) else ''}
    message=next((data[k] for k in ('msg','message','error') if isinstance(data.get(k),str)),'')
    request_id=next((data[k] for k in ('request_id','requestId','trace_id','traceId') if isinstance(data.get(k),str)),'')
    code=next((_code(data.get(k)) for k in ('code','error_code','errorCode') if _code(data.get(k))),'')
    retry=max((_retry_after(data.get(k)) for k in ('retryAfter','retry_after','retry_after_seconds')),default=0)
    return {'message':message,'request_id':request_id,'business':code,'retry_after':retry}


def unpack_tool_result(result):
    """Preserve typed business error information from each Lingxing envelope."""
    value=_extract_mcp_call_result(result)
    data=value.get('data')
    if not isinstance(data,(dict,list)):
        return None,_error(message=value.get('text','') if value.get('status')!='ok' else '')
    failed=value.get('status')!='ok'
    first_ref=''
    original=data
    for _ in range(5):
        if not isinstance(data,dict):
            break
        fields=_error_fields(data)
        first_ref=fields.get('request_id') or first_ref
        code=fields.get('business')
        if data.get('success') is False or code not in (None,'','0','1','200'):
            fields['request_id']=first_ref
            return None,_error(**fields)
        if 'data' in data and any(k in data for k in ('code','success','msg')):
            data=data['data']
        else:
            break
    if failed:
        return None,_error(**_error_fields(original))
    if not isinstance(data,(list,dict)):
        return None,_error()
    return data,None


class QueueTransport:
    def __init__(self,settings):
        self.client=RemoteMCPClient(settings.lingxing_mcp_url,settings.lingxing_mcp_key,
                                    settings.lingxing_mcp_auth_header,readonly_guard=False,timeout=10)
        self.initialized=False

    async def rpc(self,method,params,*,notification=False):
        client=self.client
        request_id=None if notification else client._next_id()
        payload={'jsonrpc':'2.0','method':method,'params':params}
        if request_id is not None:
            payload['id']=request_id
        try:
            http,headers,body=await client._post_raw(payload)
        except (asyncio.TimeoutError,TimeoutError):
            return None,{**_error(message='timeout',phase=method)}
        except Exception as exc:
            category='timeout' if 'timeout' in type(exc).__name__.casefold() else 'transport_error'
            return None,{**_error(phase=method),'category':category,'message':SAFE_TEXT[category]}
        retry=_retry_after(headers.get('retry-after'))
        ref=headers.get('x-request-id') or headers.get('request-id') or ''
        if headers.get('mcp-session-id'):
            client._session_id=headers['mcp-session-id']
        if http>=400:
            try: fields=_error_fields(json.loads(body))
            except (ValueError,TypeError): fields={}
            return None,_error(http=http,business=fields.get('business',''),message=fields.get('message',''),
                               retry_after=max(retry,fields.get('retry_after',0)),request_id=fields.get('request_id') or ref,phase=method)
        if notification and (http==202 or not body.strip()):
            return {},None
        try:
            if 'text/event-stream' in headers.get('content-type','').lower() or body.lstrip().startswith(('data:','event:')):
                records=parse_sse_jsonrpc_messages(body)
                obj=next((item for item in records if item.get('id')==request_id),None)
            else:
                obj=json.loads(body)
            if not isinstance(obj,dict) or (not notification and obj.get('id')!=request_id):
                raise ValueError('RPC response')
        except (ValueError,TypeError):
            return None,_error(http=http,retry_after=retry,request_id=ref,phase=method)
        if obj.get('error'):
            fields=_error_fields(obj['error'])
            nested=_error_fields(obj['error'].get('data')) if isinstance(obj['error'],dict) else {}
            return None,_error(http=http,rpc=fields.get('business'),business=nested.get('business'),
                               message=' '.join(filter(None,(fields.get('message'),nested.get('message')))),
                               retry_after=max(retry,fields.get('retry_after',0),nested.get('retry_after',0)),
                               request_id=nested.get('request_id') or fields.get('request_id') or ref,phase=method)
        if notification:
            return {},None
        return {'value':obj.get('result'),'http':http,'retry_after':retry,'ref':ref},None

    async def initialize(self):
        if self.initialized:
            return None
        _,error=await self.rpc('initialize',{'protocolVersion':MCP_PROTOCOL_VERSION,'capabilities':{},
                                            'clientInfo':{'name':'ikarao-after-sales-agent','version':'1.0.0'}})
        if not error:
            _,error=await self.rpc('notifications/initialized',{},notification=True)
        self.initialized=not error
        return error

    async def action(self,tool,params):
        if tool not in ALLOWED_LINGXING_READ_TOOL_IDS:
            raise ValueError('Read-only order tool required')
        rpc,error=await self.rpc('tools/call',{'name':'action','arguments':{'toolId':tool,'params':params}})
        if error:
            self.initialized=False
            self.client._session_id=None
            return None,error
        data,error=unpack_tool_result(rpc['value'])
        if error:
            error['http_status']=rpc['http']
            error['retry_after']=max(error['retry_after'],rpc['retry_after'])
            error['request_id']=error['request_id'] or _request_ref(rpc['ref'])
        return data,error
