"""Bounded order lookup path. Each step maps to exactly one MCP tool action."""
from __future__ import annotations

import datetime as dt
import json

from app.customer_erp import safe_order, product_mapping, scoped_auxiliary
from app.erp_compact_profile import order_key, order_items, verified_orders
from app.lingxing_mcp_service import AMAZON_ORDER_RE, sanitize_amazon_order, sanitize_multiplatform_order

PAGE_SIZE=50
MAX_ATTEMPTS=3
AMAZON_PHASES=('amazon_recent','amazon_older')
LOOKUP_PHASES=(*AMAZON_PHASES,'platform_name','reference')
AUX_PHASES=('after_sales','tracking')


def initial(order):
    phase='amazon_recent' if AMAZON_ORDER_RE.fullmatch(order) else 'platform_name'
    return {'phase':phase,'page':0,'total':None,'rows':[]}


def request(order,progress):
    phase,page=progress['phase'],progress.get('page',0)
    if phase in AMAZON_PHASES:
        today=dt.date.today()
        first,last=(360,0) if phase=='amazon_recent' else (720,361)
        window=progress.get('window') or [(today-dt.timedelta(days=first)).isoformat(),
                                          (today-dt.timedelta(days=last)).isoformat()]
        progress['window']=window
        return 'amazon_sales_order_list',{
            'startDate':window[0], 'endDate':window[1],
            'pageNo':page+1,'pageSize':PAGE_SIZE,'isMcfOrder':'0',
            'searchField':'amazonOrderId','searchValue':order,
        }
    if phase in {'platform_name','reference'}:
        return 'multiplatform_order_v2_list',{
            'offset':page*PAGE_SIZE,'length':PAGE_SIZE,'list_query_type':1,
            'search_field':'platform_order_name' if phase=='platform_name' else 'reference_no',
            'search_value':[order,'#'+order] if phase=='platform_name' else [order],
        }
    confirmed=progress['confirmed']
    if phase=='after_sales':
        return 'after_sales_work_order_list',{
            'offset':0,'length':10,'searchField':'platform_order_no','searchValue':confirmed['order_number'],
            'storeIds':[confirmed['store_id']],
        }
    if phase=='tracking':
        return 'logistics_tracking_dashboard_list',{
            'search':{'search_field':'platform_no','search_value':confirmed['order_number'],
                      'page':1,'length':20,'store_ids':[confirmed['store_id']]},
        }
    raise ValueError('Unknown order lookup phase')


def _normalize_total(value):
    if isinstance(value,str) and value.isascii() and value.isdecimal() and len(value)<=12:
        value=int(value)
    return value if type(value) is int and value>=0 else None


def _matching_rows(rows,phase,order,email):
    sanitize=sanitize_amazon_order if phase in AMAZON_PHASES else sanitize_multiplatform_order
    result=[]
    for raw in rows:
        if not isinstance(raw,dict):
            continue
        row=sanitize(raw)
        exact={order_key(value) for value in row.get('_profile_order_numbers',())}
        if order not in exact:
            continue
        row['platform_order_no']=order
        # Store only the buyer's own identity or a negative indication. The
        # normal sanitizer includes actual buyers of nonmatching results.
        profile_emails=set(row.get('_profile_buyer_emails',[]))
        match=row.get('_match',{})
        buyer_emails=set(match.get('buyer_emails',[]))
        row['_profile_buyer_emails']=[email] if profile_emails=={email} else []
        row['_match']={'buyer_emails':[email] if buyer_emails=={email} else [],
                       'store_id':match.get('store_id','')}
        row['sn']={'status':'not_exposed','values':[]}
        # Keep only the fields needed for provenance and existing workbench
        # order projection. Financial amounts and address data are not stored.
        fields={'platform','store_name','platform_order_no','order_status','purchase_time',
                'tracking_numbers','carrier_name','items','sn','_match','_profile_buyer_emails',
                '_profile_order_numbers','_profile_order_groups'}
        result.append({k:v for k,v in row.items() if k in fields})
    return result


def _public_rows(rows,verified,now,decisions):
    result={}
    for raw in rows:
        key=order_key(raw.get('platform_order_no'))
        scoped={**raw,'items':order_items(raw,key)}
        if len(raw.get('_profile_order_groups',[]))!=1:
            scoped.update(tracking_numbers=[],carrier_name='')
        order=safe_order(scoped)
        order['serial_numbers']=[]
        order['sn_status']='not_exposed'
        order['updated_at']=now
        order['sources']=[{'method':'lingxing_readonly','updated_at':now}]
        confirmed=verified and order['id']==verified['link_id']
        if confirmed:
            order['match_status']='manual_confirmed' if decisions.get(order['id'],{}).get('decision')=='confirm' else 'confirmed'
            order['match_basis']=['human_verified'] if order['match_status']=='manual_confirmed' else ['exact_buyer_email','exact_order_number']
            for item in order['items']:
                item['product_mapping']=product_mapping(item)
        else:
            order['match_status']='needs_confirmation'
            order['reason']='订单归属或完整覆盖需要人工核对'
        previous=result.get(order['id'])
        if previous:
            order['items']=previous['items']+order['items']
            order['tracking_numbers']=list(dict.fromkeys(previous['tracking_numbers']+order['tracking_numbers']))
        result[order['id']]=order
    return list(result.values())


def _next_lookup(phase,phase_found):
    if phase=='amazon_recent':
        return 'platform_name' if phase_found else 'amazon_older'
    if phase=='amazon_older':
        return 'platform_name'
    if phase=='platform_name' and not phase_found:
        return 'reference'
    return None


def _set_phase(progress,phase):
    progress.update(phase=phase,page=0,total=None)
    progress.pop('window',None)
    progress.pop('phase_found',None)


def _incomplete(progress,attempt):
    if attempt<MAX_ATTEMPTS:
        return 'retry'
    return 'needs_confirmation' if progress.get('rows') else 'incomplete_response'


def apply_lookup(progress,order,email,attempt,payload,decisions,now):
    """Return the next persisted state, never infer a match from a truncated page."""
    phase=progress['phase']
    key='data' if phase in AMAZON_PHASES else 'list'
    rows=payload.get(key) if isinstance(payload,dict) else None
    total=_normalize_total(payload.get('total')) if isinstance(payload,dict) else None
    if not isinstance(rows,list) or len(rows)>PAGE_SIZE:
        return _incomplete(progress,attempt),None
    previous_total=progress.get('total')
    page=progress.get('page',0)
    matched=_matching_rows(rows,phase,order,email)
    if matched:
        distinct={json.dumps(row,sort_keys=True,ensure_ascii=False):row for row in progress['rows']+matched}
        progress['rows']=list(distinct.values())
        progress['phase_found']=True
    if total is None or (previous_total is not None and previous_total!=total):
        # Missing/changed totals cannot prove complete coverage. Do not restart a
        # different selector disguised as an additional request beyond the budget.
        progress['unstable_coverage']=True
        return _incomplete(progress,attempt),None
    if progress.pop('unstable_coverage',False):
        # The earlier response was incomplete. A complete retry from page zero
        # is sufficient; ambiguous extra rows retained above still require review.
        if page:
            return 'needs_confirmation' if progress['rows'] else 'incomplete_response',None
    progress['total']=total
    reached=page*PAGE_SIZE+len(rows)
    if reached<total:
        if len(rows)!=PAGE_SIZE:
            return _incomplete(progress,attempt),None
        progress['page']=page+1
        return _incomplete(progress,attempt),None
    if reached!=total:
        return _incomplete(progress,attempt),None
    next_phase=_next_lookup(phase,progress.get('phase_found',False))
    if next_phase:
        if attempt>=MAX_ATTEMPTS:
            return 'needs_confirmation' if progress['rows'] else 'incomplete_response',None
        _set_phase(progress,next_phase)
        return 'retry',None
    rows=progress['rows']
    if not rows:
        return 'not_found',None
    verified=verified_orders(rows,[order],email,decisions,None).get(order)
    if not verified:
        progress['candidates']=_public_rows(rows,None,now,decisions)
        progress['coverage_complete']=True
        return 'needs_confirmation',None
    public=_public_rows(rows,verified,now,decisions)
    confirmed=next((entry for entry in public if entry['id']==verified['link_id']),None)
    if confirmed is None:
        return 'needs_confirmation',None
    progress['confirmed']=confirmed
    progress['verified']=verified
    progress.pop('rows',None)
    if attempt<MAX_ATTEMPTS and confirmed.get('store_id'):
        _set_phase(progress,'after_sales')
        return 'retry',verified
    return 'success',verified


def apply_auxiliary(progress,payload,attempt,error=None):
    """Existing ancillary evidence is optional, including in the shared budget."""
    phase=progress['phase']
    order=progress['confirmed']
    if error:
        order[phase]={'status':error['category']}
    elif phase=='after_sales':
        records=payload.get('records') if isinstance(payload,dict) else None
        order[phase]=scoped_auxiliary({'status':'found' if records else 'not_found' if isinstance(records,list) else 'query_failed',
                                      'work_orders':[r for r in records[:10] if isinstance(r,dict)] if isinstance(records,list) else []},order,phase)
    else:
        records=payload.get('records') if isinstance(payload,dict) else None
        order[phase]=scoped_auxiliary({'status':'found' if records else 'not_found' if isinstance(records,list) else 'query_failed',
                                      'tracking_records':[r for r in records[:20] if isinstance(r,dict)] if isinstance(records,list) else []},order,phase)
    if phase=='after_sales' and attempt<MAX_ATTEMPTS:
        _set_phase(progress,'tracking')
        return 'retry'
    return 'success'


def candidates(progress,now,decisions):
    return progress.get('candidates') or _public_rows(progress.get('rows',[]),None,now,decisions)
