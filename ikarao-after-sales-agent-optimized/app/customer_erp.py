"""Bounded read-only ERP preparation, identity binding and private durable cache.

Only confirmed minimal order data crosses into UI/model. An order number is a
lookup hint, never buyer identity. No ERP writes, Gmail reads or model calls.
"""
from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from app.erp_order_archive import OrderArchive, SCHEMA as ORDER_ARCHIVE_SCHEMA, archive_authority

TTL=600
LEASE=90
CAPABILITIES={'amazon_email_lookup':False,'machine_sn':'not_exposed',
              'message':'当前已核实MCP提供订单/售后/物流只读查询，未发现订单与机器SN的查询关系。SN相关发现命中发货单编号，不是机器SN。'}


def store(settings=None):
    if settings is None:
        from app import main
        settings=main.get_settings()
    from app.erp_compact_profile import authorization_scope

    issuer=authorization_scope(settings)
    return ERPStore(Path(settings.operations_db_path).with_name('customer-erp.db'),settings.support_email,
                    issuer=issuer,authority=archive_authority(settings,issuer))


class ERPConflict(ValueError):pass


class ERPStore:
    def __init__(self,path,mailbox,*,issuer='',authority=''):
        self.issuer,self.authority=issuer,authority
        self.path=str(path);self.mailbox=mailbox.lower();Path(path).parent.mkdir(parents=True,exist_ok=True)
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS erp_cache(mailbox TEXT,email TEXT,scope TEXT,value TEXT,revision INTEGER,
              expires REAL,retry_at REAL,lease TEXT,lease_until REAL,failures INTEGER,PRIMARY KEY(mailbox,email,scope));
            CREATE TABLE IF NOT EXISTS erp_links(mailbox TEXT,email TEXT,id TEXT,decision TEXT,reason TEXT,actor TEXT,
              updated REAL,PRIMARY KEY(mailbox,email,id));
            CREATE TABLE IF NOT EXISTS erp_link_events(id TEXT PRIMARY KEY,mailbox TEXT,email TEXT,order_id TEXT,
              decision TEXT,reason TEXT,actor TEXT,created REAL);
            '''+ORDER_ARCHIVE_SCHEMA)
        os.chmod(path,0o600)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=15);db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()
    def read(self,email,scope):
        with self.db() as db:
            row=db.execute('SELECT * FROM erp_cache WHERE mailbox=? AND email=? AND scope=?',(self.mailbox,email,scope)).fetchone()
            denied=db.execute('SELECT denied_at FROM erp_order_denials WHERE issuer=?',(self.issuer,)).fetchone() if self.issuer else None
        if not row:return {'status':'idle','revision':0,'identity_email':email,'orders':[],'pending':[],'updated_at':0,'expires_at':0,'retry_at':0,'capabilities':CAPABILITIES,'sn':{'status':'not_exposed','message':CAPABILITIES['message']}}
        value=json.loads(row['value']);value.update(revision=row['revision'],expires_at=row['expires'],retry_at=row['retry_at'],identity_email=email)
        if denied and value.get('updated_at',0) <= denied[0]:
            value.update(status='failed',orders=[],pending=[],error_code='permission_denied')
        if row['lease'] and row['lease_until']>time.time():value['status']='loading'
        return value
    def claim(self,email,scope,force=False):
        now=time.time();token=uuid.uuid4().hex
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM erp_cache WHERE mailbox=? AND email=? AND scope=?',(self.mailbox,email,scope)).fetchone()
            if row and (row['retry_at']>now or row['lease_until']>now or (not force and row['expires']>now)):return None
            if row:
                db.execute('UPDATE erp_cache SET lease=?,lease_until=? WHERE mailbox=? AND email=? AND scope=?',(token,now+LEASE,self.mailbox,email,scope))
            else:
                value=self.read(email,scope)
                db.execute('INSERT INTO erp_cache VALUES (?,?,?,?,?,?,?,?,?,?)',(self.mailbox,email,scope,json.dumps(value),0,0,0,token,now+LEASE,0))
        return token
    def finish(self,email,scope,token,value,failed=False,captures=None,provider_attempted=False):
        now=time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM erp_cache WHERE mailbox=? AND email=? AND scope=?',(self.mailbox,email,scope)).fetchone()
            if not row or row['lease']!=token:
                return
            if self.authority:
                OrderArchive(self,email).finish(db,captures or {},value.get('error_code') if provider_attempted else None,now)
            failures=row['failures']+1 if failed else 0
            retry=now+min(1800,30*2**min(failures,6)) if failed else now+30
            value={**value,'updated_at':now,'capabilities':CAPABILITIES}
            db.execute('UPDATE erp_cache SET value=?,revision=revision+1,expires=?,retry_at=?,lease=?,lease_until=0,failures=? WHERE mailbox=? AND email=? AND scope=?',
                (json.dumps(value,ensure_ascii=False),now+(60 if failed else TTL),retry,'',failures,self.mailbox,email,scope))
    def release(self,email,scope,token,captures=None):
        with self.db() as db:
            if captures and self.authority:
                archive=OrderArchive(self,email)
                for order,(claim,_,_) in captures.items():
                    archive.release(db,order,claim)
            db.execute("UPDATE erp_cache SET lease='',lease_until=0 WHERE mailbox=? AND email=? AND scope=? AND lease=?",
                       (self.mailbox,email,scope,token))
    def decisions(self,email):
        with self.db() as db:return {r['id']:dict(r) for r in db.execute('SELECT * FROM erp_links WHERE mailbox=? AND email=?',(self.mailbox,email))}
    def decide(self,email,scope,identifier,revision,action,reason,actor):
        if action not in {'confirm','reject'} or len(reason.strip())<8 or len(reason)>1000:raise ERPConflict('请填写至少8字的人工核对依据。订单号本身不能证明客户身份。')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            denied=db.execute('SELECT denied_at FROM erp_order_denials WHERE issuer=?',(self.issuer,)).fetchone()
            blocked=db.execute('SELECT blocked FROM erp_order_backoff WHERE issuer=?',(self.issuer,)).fetchone()
            if not self.authority or (blocked and blocked['blocked']):
                raise ERPConflict('领星授权不可用，请重新载入。')
            row=db.execute('SELECT * FROM erp_cache WHERE mailbox=? AND email=? AND scope=?',(self.mailbox,email,scope)).fetchone()
            if not row or row['revision']!=revision or row['lease_until']>time.time():raise ERPConflict('订单资料正在更新或版本已变化，请重新载入。')
            value=json.loads(row['value'])
            if denied and value.get('updated_at',0)<=denied[0]:
                raise ERPConflict('领星授权已变化，请重新核对订单。')
            candidate=next((o for o in value.get('pending',[])+value.get('orders',[]) if o['id']==identifier),None)
            if candidate is None:raise ERPConflict('此关联候选已变化，请重新载入。')
            from app.erp_compact_profile import order_key
            number=order_key(candidate.get('order_number'))
            archive=OrderArchive(self,email)
            db.execute('INSERT OR REPLACE INTO erp_links VALUES (?,?,?,?,?,?,?)',(self.mailbox,email,identifier,action,reason.strip(),actor,time.time()))
            db.execute('INSERT INTO erp_link_events VALUES (?,?,?,?,?,?,?,?)',(uuid.uuid4().hex,self.mailbox,email,identifier,action,reason.strip(),actor,time.time()))
            if action=='confirm':
                if archive.checked_at(number)>value.get('updated_at',0) and not archive.read(number):
                    raise ERPConflict('订单来源已有新结果，请重新核对。')
                value['pending']=[o for o in value['pending'] if o['id']!=identifier]
                value['orders']=[o for o in value['orders'] if o['id']!=identifier]
                candidate.update(match_status='manual_confirmed',match_basis=['human_verified'],confirmed_by=actor,confirmation_reason=reason.strip())
                for item in candidate.get('items',[]):item['product_mapping']=product_mapping(item)
                value['orders'].append(candidate)
            else:
                value['orders']=[o for o in value['orders'] if o['id']!=identifier]
                value['_compact_orders']={k:v for k,v in value.get('_compact_orders',{}).items() if v.get('link_id')!=identifier}
                candidate['match_status']='rejected'
                if not any(o['id']==identifier for o in value['pending']):value['pending'].append(candidate)
            value['status']='partial' if value.get('pending') else 'ready'
            # Force one bounded post-confirmation preparation to obtain scoped
            # after-sales/tracking. The caller can immediately show safe items.
            db.execute('UPDATE erp_cache SET value=?,revision=revision+1,expires=0 WHERE mailbox=? AND email=? AND scope=?',(json.dumps(value,ensure_ascii=False),self.mailbox,email,scope))
        return self.read(email,scope)


def inputs(context,s, *, all_orders=False):
    from app.customer_history import identity
    from app.customer_profiles import scoped_view
    from app.erp_compact_profile import order_key
    from app.workbench_features import extract_candidates

    email=identity(context,s.mailbox)
    scoped=scoped_view(context,email,s.mailbox) if email else {**context,'turns':[]}
    candidates=extract_candidates(scoped,limit=None) if all_orders else extract_candidates(scoped)
    discovered=[order_key(row['value']) for row in candidates if row['field']=='order_number']
    orders=set(discovered)
    platforms={row['value'].lower() for row in candidates if row['field']=='channel'}
    turns=scoped.get('turns', [])
    mid=turns[-1].get('id') if turns else None
    priority=[order_key(row['value']) for row in candidates if row['field']=='order_number'
              and row.get('message_id')==mid]
    # Only a server-owned saved customer record may add manual order hints.
    try:
        from app.customer_profiles import store as profiles
        profile=profiles().customer(email) if email else {}
        existing=[order_key(row['order_number']) for row in profile.get('purchases', [])
                  if row.get('order_number') and row.get('source_thread')==context.get('thread_id')]
        orders.update(existing)
        discovered.extend(existing)
        if profile.get('fields',{}).get('order_number'):
            manual=order_key(profile['fields']['order_number'])
            origin=profile.get('sources',{}).get('order_number',{})
            if not all_orders or origin.get('thread_id')==context.get('thread_id'):
                orders.add(manual)
                discovered.append(manual)
            if origin.get('method')=='manual' and origin.get('thread_id')==context.get('thread_id'):
                priority.insert(0,manual)
    except Exception:
        pass
    material=[email,sorted(orders),sorted(platforms)]
    if s.authority:
        material.append(s.authority)
    key=hashlib.sha256(json.dumps(material,ensure_ascii=False).encode()).hexdigest()
    hints=list(dict.fromkeys(discovered if all_orders else priority+sorted(orders)))
    return email,key,hints if all_orders else hints[:5],platforms,False if all_orders else len(hints)>5


def sn_summary(orders,baseline=None):
    """Global SN status must describe what was actually returned per order.

    A not_exposed capability is not shown as "no SN" when an explicitly
    confirmed order already carries machine SN values.
    """
    values=[];statuses=[]
    for order in orders or []:
        values.extend(order.get('serial_numbers') or [])
        statuses.append(str(order.get('sn_status') or ''))
    if values:
        return {'status':'confirmed','count':len(values),'message':'已取得 %d 台机器的明确 SN（来自已确认关联订单）。' % len(values)}
    for code in ('permission_denied','not_maintained','query_failed'):
        if code in statuses:
            return {'status':code,'message':{'permission_denied':'当前只读接口拒绝读取机器 SN，未推断。','not_maintained':'接口明确授权但该订单未维护机器 SN。','query_failed':'机器 SN 查询失败，未推断，也不代表未购买。'}[code]}
    base=baseline or {'status':'not_exposed','message':CAPABILITIES['message']}
    return {'status':base.get('status','not_exposed'),'message':base.get('message') or CAPABILITIES['message']}


def public(value):
    result={k:copy.deepcopy(v) for k,v in value.items() if k not in {'pending','_compact_orders','_compact_authority'}}
    # Confirmation actors/reasons stay in the private audit table; the order
    # row is a display object, not a place for internal review notes.
    for order in result.get('orders',[]):
        for field in ('confirmation_reason','confirmed_by','reason'):
            order.pop(field,None)
    result['cached']=bool(value.get('updated_at') and value.get('status')!='loading')
    result['candidates']=[{k:o.get(k) for k in ('id','order_number','platform','store_name','match_status','reason','sn_status')} for o in value.get('pending',[])]
    result['sn']=sn_summary(result.get('orders'),value.get('sn'))
    return result


def safe_order(raw):
    # Values are deliberately copied field-by-field, not a denylist of costs.
    order={k:raw[k] for k in ('platform','store_name','order_status','purchase_time','carrier_name') if isinstance(raw.get(k),(str,int,float))}
    order['tracking_numbers']=[v[:150] for v in raw.get('tracking_numbers',[])[:20] if isinstance(v,str)]
    order['order_number']=str(raw.get('platform_order_no') or raw.get('order_id') or '')[:128]
    order['items']=[{k:v for k,v in item.items() if k in {'sku','asin','seller_sku','title','product_name','quantity','qty'} and isinstance(v,(str,int,float))} for item in raw.get('items',[])[:30] if isinstance(item,dict)]
    sn=raw.get('sn',{});order['serial_numbers']=[v[:100] for v in sn.get('values',[])[:30] if isinstance(v,str)] if sn.get('status')=='confirmed' else []
    order['sn_status']=sn.get('status','not_exposed')
    order['store_id']=str(raw.get('_match',{}).get('store_id') or '')
    order['id']=hashlib.sha256(json.dumps([order.get('platform'),order.get('store_id') or order.get('store_name'),order['order_number']],ensure_ascii=False).encode()).hexdigest()[:32]
    return order


def product_mapping(item,kb=None):
    try:
        from app.product_knowledge import retrieve,accessory_name
        # Exact identifiers/title can identify an explicit known alias, never
        # turn an arbitrary substring of a SKU/ASIN into a serial or revision.
        probe=' '.join(str(item.get(k) or '') for k in ('sku','asin','seller_sku','product_name','title'))
        match=retrieve({'turns':[{'role':'customer','body':probe}]},kb)
        if len(match['models'])==1 and not match['requires_version']:
            if accessory_name(probe) and not accessory_name(match['models'][0]):return {'status':'accessory_ambiguous','hardware_required':True,'source':'active_product_knowledge'}
            return {'status':'matched','model':match['models'][0],'hardware_required':False,'source':'active_product_knowledge_exact_alias'}
        return {'status':'ambiguous' if match['models'] else 'unknown','hardware_required':bool(match['requires_version']),'source':'active_product_knowledge'}
    except Exception:return {'status':'unavailable','hardware_required':True}


def error_code(exc):
    if getattr(exc,'error_code','') in {'permission_denied','rate_limited','timeout','unsupported','query_failed'}:return exc.error_code
    value=str(exc).lower()
    if isinstance(exc,(TimeoutError,asyncio.TimeoutError)) or 'timeout' in value:return 'timeout'
    if any(s in value for s in ('429','rate limit','频率','限流')):return 'rate_limited'
    if any(s in value for s in ('403','401','permission','权限','forbidden')):return 'permission_denied'
    return 'query_failed'


async def bounded(call,**kwargs):
    async with asyncio.timeout(12):return await call(**kwargs)


def backend(settings):
    from app.lingxing_mcp_service import LingxingMCPService
    from app.mcp_client import RemoteMCPClient
    if settings.lingxing_mode=='mcp':
        return LingxingMCPService(RemoteMCPClient(settings.lingxing_mcp_url,settings.lingxing_mcp_key,settings.lingxing_mcp_auth_header,readonly_guard=False,timeout=10))
    if settings.lingxing_mode=='openapi':
        from app.lingxing_client import LingxingClient
        return LingxingClient(settings.lingxing_app_id,settings.lingxing_app_secret,settings.lingxing_base_url)
    return None


async def prepare(context,settings=None,s=None,service=None,force=False,kb=None,*,check_access=None):
    if settings is None:
        from app import main
        settings=main.get_settings()
    from app import erp_order_queue, stored_mail
    s=s or store(settings)
    queued=service is None and erp_order_queue.enabled(settings)
    email,scope,hints,platforms,limited=await asyncio.to_thread(inputs,context,s,all_orders=queued)
    if not email:return {'status':'no_identity','identity_email':'','orders':[],'candidates':[],'capabilities':CAPABILITIES,'sn':{'status':'unknown','message':'无法确认客户身份，未查询ERP。'}}
    if check_access and not await asyncio.to_thread(check_access):
        return {'status':'discarded'}
    if service is None and not s.authority:
        return {'status':'not_configured','orders':[],'candidates':[],
                'message':'领星只读接口未配置，未核实订单。'}
    if queued:
        if hints and context.get('thread_id'):
            queue=erp_order_queue.Queue(s)
            await asyncio.to_thread(queue.manually_requested,s,context['thread_id'],stored_mail.revision(context))
        result=await current(context,settings)
        if hints and result.get('status')=='idle':
            result.update(status='loading',message='领星订单已提交后台队列。')
        return result
    token=await asyncio.to_thread(s.claim,email,scope,force)
    if token is None:
        # A model must wait for another worker's bounded preparation rather
        # than race ahead with an unresolved loading state.
        for _ in range(240):
            cached=await asyncio.to_thread(s.read,email,scope)
            if cached['status']!='loading':
                return await asyncio.to_thread(display_result,s,email,hints,platforms,cached)
            await asyncio.sleep(.1)
        return {**public(cached),'status':'failed','error_code':'preparation_timeout','orders':[]}
    value={'status':'ready','orders':[],'pending':[],'_compact_orders':{},'sn':{'status':'not_exposed','message':CAPABILITIES['message']},'coverage':{'amazon_email_lookup':False,'order_hint_limit':5,'limited':limited}}
    value['_compact_authority']=s.issuer
    archive=OrderArchive(s,email) if s.authority else None
    captures={}
    provider_attempted=False
    failed=False
    try:
        service=service or backend(settings)
        if service is None:
            value.update(status='not_configured',message='领星只读接口未配置，未核实订单。')
        else:
            raw_orders=[];errors=[];coverage_complete=True
            reused=False
            async with asyncio.timeout(45):
                from app.erp_compact_profile import verified_orders
                profile_lookup=getattr(type(service),'query_profile_orders',None)
                decisions=s.decisions(email)
                if archive and not await asyncio.to_thread(archive.can_request):
                    code='permission_denied' if await asyncio.to_thread(archive.access_revoked) else 'rate_limited'
                    errors.append(code)
                for oid in hints if not errors else ():
                    if archive:
                        saved=None if force else await asyncio.to_thread(archive.read,oid,fresh=True)
                        if saved and not any(decisions.get(link,{}).get('decision')=='reject' for link in saved['link_ids']):
                            reused=True
                            continue
                        claim=await asyncio.to_thread(archive.claim,oid,force=force)
                        if not claim:
                            reused=True
                            continue
                        captures[oid]=(claim,None,False)
                    provider_attempted=True
                    try:
                        if profile_lookup:
                            result=await bounded(service.query_profile_orders,order_id=oid)
                        else:
                            result=await bounded(service.query_order_by_id_or_email,order_id=oid,buyer_email='')
                        status=result.get('status')
                        if status=='found':
                            rows=result.get('orders',[])
                            raw_orders.extend(rows)
                            coverage_complete &= result.get('coverage_complete',True)
                            if result.get('coverage_complete') and len(rows)<50:
                                matched=verified_orders(rows,[oid],email,decisions,kb).get(oid)
                                if archive:
                                    captures[oid]=(claim,matched,True)
                                elif matched:
                                    value['_compact_orders'][oid]=matched
                        elif status=='not_found':
                            if archive and result.get('coverage_complete'):
                                captures[oid]=(claim,None,True)
                        else:
                            errors.append(error_code(RuntimeError(result.get('message') or status or 'query_failed')))
                    except Exception as exc:
                        errors.append(error_code(exc))
                    if errors and errors[-1] in {'rate_limited','permission_denied'}:
                        break
                if not errors and not hints:
                    provider_attempted=True
                    try:
                        result=await bounded(service.query_order_by_id_or_email,order_id='',buyer_email=email)
                        if result.get('status')=='found':
                            raw_orders.extend(result.get('orders',[]));coverage_complete &= result.get('coverage_complete',True)
                        elif result.get('status')!='not_found':
                            errors.append(error_code(RuntimeError(result.get('message') or result.get('status','query_failed'))))
                    except Exception as exc:
                        errors.append(error_code(exc))
                pairs={}
                unverified_profile_buyers=set()
                for raw in raw_orders:
                    if not isinstance(raw,dict):continue
                    order=safe_order(raw)
                    if not order['order_number']:continue
                    normalized=order['order_number'].lstrip('#').upper()
                    if hints and normalized not in hints:continue
                    if '_profile_buyer_emails' in raw:
                        if set(raw['_profile_buyer_emails']) != {email}:
                            unverified_profile_buyers.add(order['id'])
                        if order['serial_numbers']:
                            proof = (captures.get(normalized,(None,None,False))[1]
                                     or value['_compact_orders'].get(normalized, {}))
                            serial = proof.get('ship_serial') if proof.get('link_id') == order['id'] else None
                            order['serial_numbers'] = [serial] if serial else []
                            order['sn_status'] = 'confirmed' if serial else 'not_exposed'
                    pairs[order['id']]=(order,raw.get('_match',{}))
                duplicates={}
                for order,_ in pairs.values():duplicates.setdefault(order['order_number'].lstrip('#').upper(),set()).add((order.get('platform'),order.get('store_id') or order.get('store_name')))
                decisions=s.decisions(email)
                for order,match in pairs.values():
                    decision=decisions.get(order['id'],{});basis=[]
                    exact=(order['id'] not in unverified_profile_buyers
                           and email in {str(v).lower() for v in match.get('buyer_emails',[])})
                    context_ok=not platforms or any(p in str(order.get('platform','')).lower() for p in platforms)
                    duplicate=len(duplicates[order['order_number'].lstrip('#').upper()])>1
                    confirmed=exact and context_ok and not duplicate and len(raw_orders)<50 and coverage_complete
                    if exact:basis.append('exact_buyer_email')
                    if hints:basis.append('exact_order_number')
                    if platforms and context_ok:basis.append('platform_context')
                    order.update(updated_at=time.time(),sources=[{'method':'lingxing_readonly','updated_at':time.time(),'fields':['order','items','status']}])
                    if decision.get('decision')=='reject':
                        order.update(match_status='rejected',reason='客服已拒绝此关联');value['pending'].append(order);continue
                    if confirmed or decision.get('decision')=='confirm':
                        order.update(match_status='manual_confirmed' if decision.get('decision')=='confirm' else 'confirmed',match_basis=['human_verified'] if decision.get('decision')=='confirm' else basis)
                        for item in order['items']:item['product_mapping']=product_mapping(item,kb)
                        # Cross-shop ancillary records must have a store filter
                        # or explicit per-record store+order corroboration.
                        sid=order.get('store_id','')
                        for name,outkey in [('query_after_sales_work_orders','after_sales'),('query_logistics_tracking','tracking')]:
                            if archive and any(code in {'rate_limited','permission_denied'} for code in errors):
                                break
                            call=getattr(service,name,None)
                            if call is None or not sid:
                                order[outkey]={'status':'needs_store_context','message':'缺少可核对店铺ID，未读取可能跨店的数据。'};continue
                            try:
                                data=await bounded(call,order_id=order['order_number'],store_id=sid)
                                order[outkey]=scoped_auxiliary(data,order,outkey)
                            except Exception as exc:
                                order[outkey]={'status':error_code(exc)}
                            if archive and order[outkey]['status'] in {'rate_limited','permission_denied'}:
                                errors.append(order[outkey]['status'])
                        value['orders'].append(order)
                    else:
                        order.update(match_status='needs_confirmation',reason='查询结果未完整覆盖，需人工核对' if not coverage_complete else '跨店同号需人工核对' if duplicate else '平台上下文不一致' if not context_ok else '买家邮箱未匹配，订单号仅为线索，可能为Amazon加密邮箱')
                        value['pending'].append(order)
                if errors:
                    primary=next((code for code in ('permission_denied','rate_limited') if code in errors),errors[0])
                    value.update(error_code=primary,message='部分领星查询失败；不能据此断定无订单或未购买。')
                    failed=True
                value['coverage']['complete']=coverage_complete
                value['status']='failed' if errors and not pairs else 'partial' if errors or value['pending'] or limited or not coverage_complete else 'ready'
                if not pairs and not errors:
                    value['message']=('订单已走后台缓存或正在核对。' if reused else
                                      '查询范围内无匹配结果；不代表客户未购买。Amazon买家邮箱查询未开放。')
    except Exception as exc:
        failed=True;value.update(status='failed',error_code=error_code(exc),message='领星资料准备失败，未据此判断客户是否购买。')
    if check_access:
        try:
            still_allowed=await asyncio.to_thread(check_access)
        except Exception:
            await asyncio.to_thread(s.release,email,scope,token,captures)
            raise
        if not still_allowed:
            await asyncio.to_thread(s.release,email,scope,token,captures)
            return {'status':'discarded'}
    if archive and value.get('error_code')!='permission_denied':
        # Keep the last panel details only while their exact link is still
        # backed by this buyer's authorized archive. Complete new answers
        # replace the old results, including an explicit no-match.
        reuse_hints=[hint for hint in hints if not captures.get(hint,(None,None,False))[2]]
        previous=await asyncio.to_thread(s.read,email,scope)
        retained=await asyncio.to_thread(retained_orders,archive,reuse_hints,platforms,previous['orders'],{o['id'] for o in value['orders']})
    else:
        retained=[]
    new_orders=value['orders']
    value['orders']=new_orders+retained
    await asyncio.to_thread(s.finish,email,scope,token,value,failed,captures,provider_attempted)
    cached=await asyncio.to_thread(s.read,email,scope)
    result=await asyncio.to_thread(display_result,s,email,hints,platforms,cached)
    visible={order['id'] for order in result['orders']}
    if visible and new_orders:
        try:await asyncio.to_thread(merge_profile,email,[order for order in new_orders if order['id'] in visible])
        except Exception:result['profile_update_status']='deferred'
    return result


def scoped_auxiliary(data,order,kind):
    key='work_orders' if kind=='after_sales' else 'tracking_records'
    if data.get('status')!='found':return {'status':data.get('status','query_failed')}
    rows=[]
    for row in data.get(key,[]):
        sid=str(row.get('store_id') or '')
        oid=str(row.get('platform_order_no') or row.get('platform_no') or '')
        if sid==order['store_id'] and oid.lstrip('#').upper()==order['order_number'].lstrip('#').upper():
            allowed={'platform_order_no','platform_no','store_id','store_name','work_order_no','type','type_name','status','status_name','refund_status','return_status','gmt_create','finish_time','query_no','carrier_name','shipped_at','delivered_time','last_event','last_event_time','tracking_number'}
            rows.append({k:v for k,v in row.items() if k in allowed and isinstance(v,(str,int,float))})
    return {'status':'found' if rows else 'needs_confirmation',key:rows,'message':'仅使用逐条核对店铺ID和订单号的记录。'}


def merge_profile(email,orders):
    from app.customer_profiles import store as profile_store,merge_customer
    for order in orders:
        candidates=[]
        def add(field,value):
            if value:candidates.append({'field':field,'value':str(value),'message_id':'erp:'+order['id'],'thread_id':'erp:'+order['id'],'date':order['updated_at'],'status':'ERP明确关联','method':'lingxing_readonly','purchase_order':order['order_number'],'match_basis':order['match_basis'],
                'purchase_identity':order['id'],'store_id':order.get('store_id',''),'store_name':order.get('store_name',''),'platform':order.get('platform',''),
                'device_relation':'additional' if len(order.get('serial_numbers',[]))>1 else 'unspecified'})
        add('order_number',order['order_number']);add('channel',order.get('platform',''))
        if len(order['items'])==1 and order['items'][0].get('product_mapping',{}).get('status')=='matched':add('product',order['items'][0]['product_mapping']['model'])
        for serial in order.get('serial_numbers',[]):add('serial_number',serial)
        merge_customer(profile_store(),email,candidates,'erp:'+order['id'])


def project_customer(profile,erp):
    """Return legacy customer rows only to the extent their sources are visible."""
    allowed={order['id'] for order in erp.get('orders',[])}
    hidden=set()

    def authorized(source):
        is_lingxing=(source.get('method')=='lingxing_readonly'
                     or str(source.get('thread_id','')).startswith('erp:')
                     or str(source.get('message_id','')).startswith('erp:'))
        if not is_lingxing:
            return True
        link=source.get('purchase_identity') or str(source.get('thread_id','')).removeprefix('erp:')
        return link in allowed

    def purchases(rows):
        result=[]
        for row in rows:
            link=row.get('erp_link_id')
            if not link or link in allowed:
                result.append(row)
                continue
            hidden.add(row['id'])
            sources={field:source for field,source in row.get('sources',{}).items()
                     if authorized(source)}
            evidence=[item for item in row.get('evidence',[]) if authorized(item)]
            fields={field:row[field] for field in sources if field in row}
            if fields:
                result.append({'id':row['id'],**fields,'sources':sources,'evidence':evidence,
                               'locked_fields':[field for field in row.get('locked_fields',[]) if field in fields]})
        return result

    return {**profile,'purchases':purchases(profile.get('purchases',[])),
            'product_clues':purchases(profile.get('product_clues',[])),
            'conflicts':[row for row in profile.get('conflicts',[])
                         if authorized(row.get('source',{}))
                         and not any(row.get('field','').startswith(f'purchase.{key}.') for key in hidden)],
            'unassigned_candidates':[row for row in profile.get('unassigned_candidates',[]) if authorized(row)],
            'deleted_erp_links':[link for link in profile.get('deleted_erp_links',[]) if link in allowed]},hidden


def suppressed_links(archive):
    from app.customer_profiles import store as profiles

    suppressed={key for key,value in archive.store.decisions(archive.email).items() if value['decision']=='reject'}
    profile_store=profiles()
    if profile_store.mailbox==archive.store.mailbox:
        suppressed.update(profile_store.customer(archive.email).get('deleted_erp_links',[]))
    return suppressed


def retained_orders(archive,hints,platforms,orders,seen,suppressed=None):
    if suppressed is None:
        suppressed=suppressed_links(archive)
    result=[]
    seen=set(seen)
    for hint in hints:
        saved=archive.read(hint)
        if not saved or (platforms and not any(p in saved['platform'].casefold() for p in platforms)):
            continue
        aliases=set(saved['link_ids'])
        if aliases & suppressed or aliases & seen:
            continue
        seen.update(aliases)
        previous=next((row for row in orders if row['id'] in aliases),None)
        if previous:
            result.append(previous)
            continue
        serial=saved.get('ship_serial')
        result.append({'id':saved['link_ids'][0],'order_number':saved['canonical'],'platform':saved['platform'],
                       'match_status':'confirmed','match_basis':['exact_buyer_email','exact_order_number'],
                       'items':[{**item,'product_mapping':product_mapping(item)} for item in saved.get('items',[])],
                       'serial_numbers':[serial] if serial else [],
                       'sn_status':'confirmed' if serial else 'not_exposed','updated_at':saved['saved_at'],
                       'sources':[{'method':'lingxing_readonly','updated_at':saved['saved_at']}]})
    return result


def display_result(s,email,hints,platforms,value):
    if not s.authority:
        return public(value)
    archive=OrderArchive(s,email)
    if archive.access_revoked():
        return public({**value,'status':'failed','orders':[],'pending':[],'error_code':'permission_denied'})
    from app.erp_compact_profile import order_key
    suppressed=suppressed_links(archive)
    orders=[]
    for row in value['orders']:
        hint=order_key(row.get('order_number'))
        saved=archive.read(hint)
        aliases=set(saved['link_ids']) if saved else {row['id']}
        if row['id'] not in aliases or aliases & suppressed:
            continue
        if not saved and archive.checked_at(hint)>value.get('updated_at',0):
            continue
        if not saved and value.get('updated_at',0)+TTL<=time.time():
            continue
        orders.append(row)
    present={row['id'] for row in orders}
    orders.extend(retained_orders(archive,hints,platforms,orders,present,suppressed))
    return public({**value,'orders':orders})


async def current(context,settings=None,*,stored_only=False):
    s=store(settings)
    if not s.authority:
        return {'status':'not_configured','orders':[],'candidates':[]}
    from app import main, erp_order_queue
    email,scope,hints,platforms,_=await asyncio.to_thread(inputs,context,s,all_orders=erp_order_queue.enabled(settings or main.get_settings()))
    value=await asyncio.to_thread(s.read,email,scope)
    return await asyncio.to_thread(display_result,s,email,hints,platforms,value)


def model_context(value):
    """Candidates and human proof notes never enter a customer-facing prompt."""
    result={k:copy.deepcopy(value[k]) for k in ('status','updated_at','expires_at','error_code','message','orders','capabilities','sn','coverage','product_conflict') if k in value}
    for order in result.get('orders',[]):
        order.pop('confirmation_reason',None);order.pop('confirmed_by',None)
    return result


def tool_result(name,args,value,email):
    orders=value.get('orders',[]);oid=str(args.get('order_id') or '').lstrip('#').upper();buyer=str(args.get('buyer_email') or '').lower()
    if buyer and buyer!=email:return {'status':'blocked','message':'只能读取当前已明确关联客户的订单。'}
    matches=[o for o in orders if not oid or o['order_number'].lstrip('#').upper()==oid]
    if name=='query_order_by_id_or_email':return {'status':'found','source':'prepared_identity_bound_erp','orders':matches} if matches else {'status':'needs_confirmation','message':'没有可用于此客户的已确认ERP订单；不代表未购买。'}
    tracking=str(args.get('tracking_number') or '')
    if tracking:matches=[o for o in matches if tracking in o.get('tracking_numbers',[])]
    key='after_sales' if name=='query_after_sales_work_orders' else 'tracking'
    return {'status':'prepared','records':[o.get(key,{'status':'unavailable'}) for o in matches]} if matches else {'status':'needs_confirmation','message':'无明确关联的订单/物流，未查询其他客户数据。'}
