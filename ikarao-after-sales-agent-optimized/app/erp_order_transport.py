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

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError, ValidationError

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
    'schema_unavailable': '领星未返回对应的只读工具定义',
    'schema_mismatch': '领星当前工具定义与订单查询参数不符',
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


def _safe_code(code):
    if not code:
        return None
    if code in RATE_CODES | AUTH_CODES | {'0','1','102','200','400','404','410','500','-32700','-32600','-32601','-32602','-32603','-32000','-32001','-32002'}:
        return code
    return 'sha256:'+hashlib.sha256(code.encode()).hexdigest()


def _message_evidence(message):
    if not message:
        return {}
    phrases=('工具参数已变更','参数不合法','限流','频控','请求过于频繁','权限不足','未授权','超时',
             'rate limited','too many requests','permission denied','invalid parameter','timeout')
    return {'length':len(message),'sha256':hashlib.sha256(message.encode()).hexdigest(),
            'matched_phrases':[phrase for phrase in phrases if phrase.casefold() in message.casefold()]}


def _wait_sources(headers, envelope):
    """Only inspect protocol/error envelopes, never customer/order rows."""
    sources=[]
    def add(path,value):
        seconds=_retry_after(value)
        if not seconds:
            return
        try:
            raw=value if isinstance(value,(int,float)) else str(value).strip()
            float(raw)
            unit='seconds' if path=='header.retry-after' or path.endswith('.retry_after_seconds') else 'seconds_assumed'
        except (TypeError,ValueError,OverflowError):
            raw=parsedate_to_datetime(value).isoformat()
            unit='http_date'
        sources.append({'field':path,'value':raw,'unit':unit,'seconds':seconds})
    def visit(value,path,depth=0):
        if not isinstance(value,dict) or depth>6:
            return
        for key in ('retryAfter','retry_after','retry_after_seconds'):
            if key in value:
                add(path+'.'+key,value[key])
        if isinstance(value.get('error'),dict):
            visit(value['error'],path+'.error',depth+1)
        if isinstance(value.get('result'),dict):
            visit(value['result'],path+'.result',depth+1)
        if 'data' in value and (any(k in value for k in ('code','success','msg')) or path.endswith('.error')):
            visit(value['data'],path+'.data',depth+1)
        if isinstance(value.get('structuredContent'),dict):
            visit(value['structuredContent'],path+'.structuredContent',depth+1)
        if isinstance(value.get('content'),list):
            for index,item in enumerate(value['content'][:8]):
                if isinstance(item,dict) and item.get('type')=='text' and isinstance(item.get('text'),str):
                    try:
                        parsed=json.loads(item['text'])
                    except ValueError:
                        continue
                    visit(parsed,f'{path}.content[{index}].text',depth+1)
    add('header.retry-after',headers.get('retry-after'))
    visit(envelope,'body')
    return sources


def _schema_error(category,phase='search'):
    return {**_error(phase=phase),'category':category,'message':SAFE_TEXT[category]}


def _current_schema(data,tool):
    if not isinstance(data,dict) or data.get('toolId')!=tool or data.get('toolType')!='read':
        return None
    schema=data.get('inputSchema')
    if not isinstance(schema,dict) or schema.get('type')!='object' or not isinstance(schema.get('properties'),dict):
        return None
    # The provider contract is self-contained. Do not resolve a remote schema
    # reference, URI, custom dialect or instructions from the metadata.
    def references(value):
        if isinstance(value,dict):
            return any(key in {'$ref','$dynamicRef','$recursiveRef','$schema'} or references(child) for key,child in value.items())
        if isinstance(value,list):
            return any(references(child) for child in value)
        return False
    if references(schema):
        return None
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError,ValueError,TypeError,RecursionError):
        return None
    return schema


def _schema_fingerprint(schema):
    return hashlib.sha256(json.dumps(schema,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def _validate_params(schema,params):
    try:
        Draft202012Validator(schema,format_checker=FormatChecker()).validate(params)
        return None
    except ValidationError as exc:
        fields=[]
        current=params
        for part in exc.path:
            if isinstance(current,dict) and part in current:
                fields.append(str(part))
                current=current[part]
            elif isinstance(current,list) and isinstance(part,int) and 0<=part<len(current):
                fields.append(part)
                current=current[part]
            else:
                break
        known={'type','enum','required','additionalProperties','minimum','maximum','minLength','maxLength','pattern','format','minItems','maxItems','items','oneOf','anyOf','allOf','const','not','uniqueItems','multipleOf','exclusiveMinimum','exclusiveMaximum','minProperties','maxProperties','dependentRequired'}
        return {'status':'mismatch','schema_sha256':_schema_fingerprint(schema),'parameter_path':fields,
                'constraint':exc.validator if exc.validator in known else 'other'}
    except (SchemaError,ValueError,TypeError,RecursionError):
        return {'status':'mismatch','schema_sha256':_schema_fingerprint(schema),'constraint':'invalid_schema'}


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
    raw_evidence=_message_evidence(str(message or ''))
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
    return {'category':category,'http_status':http or None,'rpc_code':_safe_code(rpc),'business_code':_safe_code(business),
            'retry_after':retry_after, 'request_id':_request_ref(request_id),'phase':phase,
            'message':SAFE_TEXT[category],'block':block,'error_evidence':raw_evidence}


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
                                    settings.lingxing_mcp_auth_header,readonly_guard=False,timeout=10,allow_sync_fallback=False)
        self.initialized=False
        self.pacer=None
        self.schema=None
        self.schema_tool=''
        self.schema_session=None
        self.schema_reused=False

    def reset_session(self):
        self.initialized=False
        self.client._session_id=None
        self.schema=None
        self.schema_tool=''
        self.schema_session=None
        self.schema_reused=False

    async def rpc(self,method,params,*,notification=False,stage=None,tool=''):
        stage=stage or method
        ticket=await self.pacer.wait(stage,tool) if self.pacer else None
        evidence={'category':'interrupted'}
        finished=None
        try:
            client=self.client
            request_id=None if notification else client._next_id()
            payload={'jsonrpc':'2.0','method':method,'params':params}
            if request_id is not None:
                payload['id']=request_id
            try:
                async with asyncio.timeout(15):
                    http,headers,body=await client._post_raw(payload)
                finished=time.time()
            except (asyncio.TimeoutError,TimeoutError):
                error=_error(message='timeout',phase=stage)
                evidence=error
                return None,error
            except Exception as exc:
                category='timeout' if 'timeout' in type(exc).__name__.casefold() else 'transport_error'
                error={**_error(phase=stage),'category':category,'message':SAFE_TEXT[category]}
                evidence=error
                return None,error
            if headers.get('mcp-session-id'):
                client._session_id=headers['mcp-session-id']
            ref=headers.get('x-request-id') or headers.get('request-id') or ''
            obj=None
            try:
                if 'text/event-stream' in headers.get('content-type','').lower() or body.lstrip().startswith(('data:','event:')):
                    records=parse_sse_jsonrpc_messages(body)
                    obj=next((item for item in records if item.get('id')==request_id),None)
                elif body.strip():
                    obj=json.loads(body)
            except (ValueError,TypeError):
                pass
            waits=_wait_sources(headers,obj)
            retry=max((entry['seconds'] for entry in waits),default=0)
            error=None
            data=None
            if http>=400:
                fields=_error_fields(obj)
                error=_error(http=http,business=fields.get('business',''),message=fields.get('message',''),
                             retry_after=max(retry,fields.get('retry_after',0)),request_id=fields.get('request_id') or ref,phase=stage)
            elif notification and (http==202 or not body.strip()):
                data={}
            elif not isinstance(obj,dict) or (not notification and obj.get('id')!=request_id):
                error=_error(http=http,retry_after=retry,request_id=ref,phase=stage)
            elif obj.get('error'):
                fields=_error_fields(obj['error'])
                nested=_error_fields(obj['error'].get('data')) if isinstance(obj['error'],dict) else {}
                error=_error(http=http,rpc=fields.get('business'),business=nested.get('business'),
                             message=' '.join(filter(None,(fields.get('message'),nested.get('message')))),
                             retry_after=max(retry,fields.get('retry_after',0),nested.get('retry_after',0)),
                             request_id=nested.get('request_id') or fields.get('request_id') or ref,phase=stage)
            elif method=='tools/call':
                data,error=unpack_tool_result(obj.get('result'))
            elif notification:
                data={}
            else:
                data=obj.get('result')
                if method=='initialize' and not isinstance(data,dict):
                    error=_error(http=http,phase=stage)
            if error:
                error={**error,'phase':stage,'http_status':http,'retry_after':max(retry,error.get('retry_after',0)),
                       'request_id':error.get('request_id') or _request_ref(ref),'wait_sources':waits}
            elif retry:
                error={**_error(http=http,message='rate limited',retry_after=retry,request_id=ref,phase=stage),
                       'wait_sources':waits,'response_success':True}
            evidence=error or {'category':'ok','http_status':http,'request_id':_request_ref(ref),'wait_sources':waits}
            if method=='tools/call' and not (error and not error.get('response_success')) and isinstance(obj,dict):
                envelope=_extract_mcp_call_result(obj.get('result')).get('data')
                code=_code(envelope.get('code')) if isinstance(envelope,dict) else ''
                if code:
                    evidence['business_code']=_safe_code(code)
                if isinstance(envelope,dict) and not evidence.get('request_id'):
                    evidence['request_id']=_request_ref(_error_fields(envelope).get('request_id'))
            if stage=='action' and self.schema is not None:
                evidence['schema_validation']={'status':'verified','tool_type':'read','schema_sha256':_schema_fingerprint(self.schema),
                                               'source':'same_session_reuse' if self.schema_reused else 'current_search'}
            return data,error
        finally:
            if self.pacer and ticket is not None:
                await self.pacer.complete(ticket,finished or time.time(),evidence)

    async def initialize(self):
        if self.initialized:
            return None
        _,error=await self.rpc('initialize',{'protocolVersion':MCP_PROTOCOL_VERSION,'capabilities':{},
                                            'clientInfo':{'name':'ikarao-after-sales-agent','version':'1.0.0'}},stage='initialize')
        if not error:
            _,error=await self.rpc('notifications/initialized',{},notification=True,stage='notification')
        self.initialized=not error
        if error:
            self.reset_session()
        return error

    async def prepare_tool(self,tool,params):
        if tool not in ALLOWED_LINGXING_READ_TOOL_IDS:
            raise ValueError('Read-only order tool required')
        session=self.client._session_id
        # A provider with no session ID does not establish a reusable remote
        # search context. Refresh for every action in that case.
        self.schema_reused=bool(session and self.schema_session==session and self.schema_tool==tool and self.schema is not None)
        if not self.schema_reused:
            self.schema=None
            data,error=await self.rpc('tools/call',{'name':'search','arguments':{'toolId':tool}},stage='search',tool=tool)
            if error:
                self.reset_session()
                return error
            schema=_current_schema(data,tool)
            # The fixed ID was discovered before this release. Help is only
            # necessary if a successful search did not identify that ID.
            if schema is None and (not isinstance(data,dict) or data.get('toolId')!=tool):
                listing,error=await self.rpc('tools/call',{'name':'help','arguments':{'query':tool,'limit':20,'offset':0}},stage='help',tool=tool)
                if error:
                    self.reset_session()
                    return error
                matches=[item for item in (listing.get('tools',[]) if isinstance(listing,dict) and isinstance(listing.get('tools'),list) else [])
                         if isinstance(item,dict) and item.get('toolId')==tool and item.get('toolType')=='read']
                if len(matches)==1:
                    data,error=await self.rpc('tools/call',{'name':'search','arguments':{'toolId':tool}},stage='search',tool=tool)
                    if error:
                        self.reset_session()
                        return error
                    schema=_current_schema(data,tool)
            if schema is None:
                details={'status':'unavailable_or_unverified'}
                if self.pacer:
                    await self.pacer.schema_evidence(details)
                return {**_schema_error('schema_unavailable'),'schema_validation':details}
            self.schema,self.schema_tool,self.schema_session=schema,tool,self.client._session_id
        details=_validate_params(self.schema,params)
        if self.pacer:
            await self.pacer.schema_evidence(details or {'status':'verified','tool_type':'read','schema_sha256':_schema_fingerprint(self.schema)})
        if details:
            self.schema=None
            return {**_schema_error('schema_mismatch'),'schema_validation':details}
        return None

    async def action(self,tool,params):
        if tool not in ALLOWED_LINGXING_READ_TOOL_IDS:
            raise ValueError('Read-only order tool required')
        # The queue validates before consuming an attempt. This guard also
        # prevents any other caller from bypassing the current definition.
        if self.schema is None or self.schema_tool!=tool or self.schema_session!=self.client._session_id:
            return None,_schema_error('schema_unavailable')
        details=_validate_params(self.schema,params)
        if details:
            return None,{**_schema_error('schema_mismatch'),'schema_validation':details}
        data,error=await self.rpc('tools/call',{'name':'action','arguments':{'toolId':tool,'params':params}},stage='action',tool=tool)
        if not self.client._session_id:
            self.schema=None
        if error:
            self.reset_session()
        return data,error
