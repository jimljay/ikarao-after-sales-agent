"""Product evidence is not a purchase counter. Pure legacy-compatible views."""
from __future__ import annotations
import copy
import hashlib
import json

SERIAL_PLACEHOLDERS = frozenset('attached attachments attachment below above photo photos image images picture pictures label number supplied provided enclosed included missing unavailable unknown sticker serial shown please pending'.split())


def serial_placeholder(text):
    return str(text).strip().casefold() in SERIAL_PLACEHOLDERS


SCHEMA=4
PRODUCT_FIELDS=('product','serial_number','channel','order_number','address')


def manual(row,key=None):
    keys=[key] if key else PRODUCT_FIELDS
    return any(k in row.get('locked_fields',[]) or row.get('sources',{}).get(k,{}).get('method')=='manual' for k in keys)


def evidence(row):
    result=copy.deepcopy(row.get('evidence',[]))
    for key,source in row.get('sources',{}).items():
        item={**source,'field':key,'value':source.get('value',row.get(key,''))}
        if item not in result:result.append(item)
    return result


def compatible(a,b):
    """Only an explicit same order/device can justify collapsing two rows."""
    if manual(a) or manual(b):return False  # Human rows never disappear through deduplication.
    if a.get('erp_link_id') and b.get('erp_link_id') and a['erp_link_id']!=b['erp_link_id']:return False
    for key in PRODUCT_FIELDS:
        if a.get(key) and b.get(key) and str(a[key]).strip().casefold()!=str(b[key]).strip().casefold():return False
    same_order=bool(a.get('order_number') and a.get('order_number')==b.get('order_number'))
    same_sn=bool(a.get('serial_number') and a.get('serial_number')==b.get('serial_number'))
    return same_order or same_sn


def normalize(profile):
    value=copy.deepcopy(profile);value.setdefault('fields',{});value.setdefault('purchases',[])
    legacy_manual=bool(value.get('confirmed') and not value.get('automatic'))
    if legacy_manual:value['locked_fields']=list(dict.fromkeys(value.get('locked_fields',[])+list(value['fields'])))
    rows=[]
    for index,original in enumerate(value['purchases']+value.get('product_clues',[])):
        row=copy.deepcopy(original)
        row.setdefault('id','legacy_'+hashlib.sha256(json.dumps([index,original],sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24])
        row.setdefault('sources',{});row.setdefault('locked_fields',[]);row['evidence']=evidence(row)
        if legacy_manual:row['locked_fields']=list(dict.fromkeys(row['locked_fields']+[k for k in PRODUCT_FIELDS if k in row]))
        # Older automatic extraction accepted prose such as “S/N attached”.
        # Retain the source email, plus all staff locks and verified ERP values.
        sn_source=row['sources'].get('serial_number',{}).get('method')
        if (serial_placeholder(row.get('serial_number','')) and not manual(row,'serial_number') and
                sn_source in {'customer_mail','forwarded_receipt','attachment_ocr'}):
            row.pop('serial_number')
            row['sources'].pop('serial_number',None)
            row['evidence']=[e for e in row['evidence'] if e.get('field')!='serial_number' or not serial_placeholder(e.get('value',''))]
        unresolved=[c for c in value.get('conflicts',[]) if c.get('field','').startswith('purchase.'+row['id']+'.')]
        row['ambiguous_fields']=list(dict.fromkeys(c['field'].rsplit('.',1)[-1] for c in unresolved if not manual(row,c['field'].rsplit('.',1)[-1])))
        row['ambiguous_fields']+= [k for k,s in row['sources'].items() if s.get('method')=='attachment_ocr' and s.get('reading_reliability','needs_review')=='needs_review' and k not in row['ambiguous_fields']]
        is_manual=manual(row)
        uncertain=any(s.get('method')=='attachment_ocr' and s.get('reading_reliability','needs_review')=='needs_review' for s in row['sources'].values()) and all(s.get('method')=='attachment_ocr' and s.get('reading_reliability','needs_review')=='needs_review' for s in row['sources'].values())
        if (row.get('relationship_status')=='correction_unresolved' or uncertain) and not is_manual:
            row.update(record_kind='clue',ownership_status='unknown')
        elif row.get('erp_link_id'):
            row.update(record_kind='erp_confirmed',ownership_status='erp_confirmed')
        elif is_manual:row.update(record_kind='manual',ownership_status='manual')
        elif row.get('serial_number'):row.update(record_kind='device_identified',ownership_status='customer_stated')
        elif row.get('order_number'):
            receipt=any(s.get('method') in {'forwarded_receipt','attachment_ocr'} for s in row['evidence'])
            row.update(record_kind='order_identified',ownership_status='receipt_provided' if receipt else 'unknown')
        else:
            own=any(s.get('product_role')=='customer_device' for s in row['evidence'])
            row.update(record_kind='clue',ownership_status='customer_stated' if own else 'unknown')
        row['purchase_count']=None;row['device_count']=None
        # Unidentified clues cannot be merged by identity. Avoid comparing
        # every clue with every earlier clue during historical rebuilding.
        target=next((r for r in rows if bool(r.get('serial_number'))==bool(row.get('serial_number')) and compatible(r,row)),None) if row.get('order_number') or row.get('serial_number') else None
        if target is not None:
            for key,val in row.items():
                if key in PRODUCT_FIELDS and not target.get(key):target[key]=val
            for key,source in row['sources'].items():target['sources'].setdefault(key,source)
            target['evidence']+= [s for s in row['evidence'] if s not in target['evidence']]
            target['merged_ids']=list(dict.fromkeys(target.get('merged_ids',[])+[row['id']]+row.get('merged_ids',[])))
            if not target.get('erp_link_id') and row.get('erp_link_id'):
                for key in ('erp_link_id','store_id','store_name','platform','record_kind','ownership_status'):target[key]=row.get(key,'')
        else:rows.append(row)
    # A generic same-order row can merge into exactly one identified device,
    # but must remain unassigned when two devices share that order.
    for row in list(rows):
        if row.get('serial_number') or not row.get('order_number') or manual(row):continue
        matches=[r for r in rows if r is not row and r.get('serial_number') and compatible(row,r)]
        if len(matches)==1:
            target=matches[0]
            for key in PRODUCT_FIELDS:
                if not target.get(key) and row.get(key):target[key]=row[key]
            target['evidence']+=[s for s in row['evidence'] if s not in target['evidence']]
            target['merged_ids']=list(dict.fromkeys(target.get('merged_ids',[])+[row['id']]+row.get('merged_ids',[])))
            rows.remove(row)
    value['purchases']=[r for r in rows if r['record_kind']!='clue']
    value['product_clues']=[r for r in rows if r['record_kind']=='clue'];value['profile_schema_version']=SCHEMA
    value['purchase_count']=None;value['device_count']=None
    summary={};ambiguous=[]
    for key in ('product','serial_number','channel','order_number','phone'):
        if value['fields'].get(key) or key in value.get('locked_fields',[]) or value.get('sources',{}).get(key,{}).get('method')=='manual':summary[key]=value['fields'].get(key,'');continue
        eligible=[r for r in rows if r.get('record_kind')!='clue' or r.get('ownership_status')=='customer_stated']
        vals=list(dict.fromkeys(str(r[key]).strip() for r in eligible if r.get(key) and key not in r.get('ambiguous_fields',[])))
        summary[key]=vals[0] if len(vals)==1 else ''
        if len(vals)>1 or any(key in r.get('ambiguous_fields',[]) for r in eligible):summary[key]='';ambiguous.append(key)
    value['product_summary']=summary;value['ambiguous_fields']=ambiguous
    return value


def model_view(profile):
    value=normalize(profile)
    return {'fields':value['fields'],'product_records':value['purchases'],'product_clues':value['product_clues'],
            'unassigned_clues':value.get('unassigned_candidates',[]),'purchase_count':None,'device_count':None,
            'evidence_rule':'Product records are sourced clues/order identifiers/device identifiers, never a count of purchases. An order number, model mention or SN does not prove purchase or warranty. Only explicit confirmed facts may establish ownership; preserve separate orders/devices and conflicts.'}
