"""Automatic, source-backed customer records. No Gmail or model requests here."""
from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import re
import time
import uuid
from email.utils import parseaddr
from pathlib import Path

from app.workbench_features import FeatureStore,FeatureConflict,extract_candidates
from app.customer_history import identity


def store():
    from app import main
    s=main.get_settings()
    return FeatureStore(Path(s.operations_db_path).with_name('workbench-features.db'),s.support_email)


def _customer_email(turn,mailbox):
    if (turn.get('is_support') or turn.get('is_draft') or turn.get('role') in ('support','draft')
            or turn.get('profile_eligible') is False):return ''
    from app.email_parser import should_skip_message
    if should_skip_message({'from':turn.get('sender') or turn.get('from',''),'subject':turn.get('subject','')},mailbox)[0]:return ''
    email=identity({'turns':[turn]},mailbox)
    if not email or re.match(r'^(?:no[-_.]?reply|mailer-daemon|postmaster|notifications?|newsletter|bounce|receipts?)(?:[+._-]|@)',email):return ''
    return email


def scoped_view(view,email,mailbox):
    """A thread/CC relationship is not proof that every turn belongs to this buyer."""
    turns = view.get('turns', [])
    scoped = [t for t in turns if _customer_email(t,mailbox)==email]
    result = {**view, 'turns':scoped}
    # A thread-level header may belong to a removed sender. Resolve the fallback
    # while the original scope is still available, before appending OCR turns.
    if scoped and len(scoped) != len(turns) and not scoped[-1].get('subject'):
        from app.customer_inquiry import message_subject
        result['subject'] = message_subject(view, scoped[-1], mailbox, email)
    return result


def _upgrade(profile):
    value=copy.deepcopy(profile)
    value.pop('revision',None)
    value.setdefault('fields',{});value.setdefault('purchases',[])
    value.setdefault('sources',{});value.setdefault('conflicts',[]);value.setdefault('locked_fields',[])
    value.setdefault('unassigned_candidates',[]);value.setdefault('deleted_orders',[]);value.setdefault('deleted_erp_links',[])
    if value.get('confirmed') and not value.get('automatic'):
        value['locked_fields']=list(set(value['locked_fields'])|set(value['fields']))
    for purchase in value['purchases']:
        purchase.setdefault('id','p_'+uuid.uuid4().hex)
        purchase.setdefault('sources',{})
        purchase.setdefault('locked_fields',[])
        if value.get('confirmed') and not value.get('automatic'):
            purchase['locked_fields']=list(set(purchase['locked_fields'])|{k for k in purchase if k in {'channel','order_number','serial_number','product','address'}})
    from app.profile_records import normalize
    return normalize(value)


def merge_customer(s,email,candidates,thread_id):
    """Prepare outside the write lock, then commit against the same revision."""
    for attempt in range(3):
        try:return _merge_customer_once(s,email,candidates,thread_id)
        except FeatureConflict:
            if attempt==2:raise


def _merge_customer_once(s,email,candidates,thread_id):
    fingerprint=hashlib.sha256(json.dumps([4,candidates],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    with s.db() as db:
        done=db.execute('SELECT fingerprint FROM customer_ingestions WHERE mailbox=? AND thread_id=? AND email=?',
                        (s.mailbox,thread_id,email)).fetchone()
        if done and done[0]==fingerprint:return False
        row=db.execute('SELECT value,revision FROM customers WHERE mailbox=? AND email=?',(s.mailbox,email)).fetchone()
    previous=json.loads(row[0]) if row else {'fields':{},'purchases':[]}
    value=_upgrade(previous);before=json.dumps(previous,sort_keys=True,ensure_ascii=False)
    def assign(target,key,candidate,path,locks,sources):
        incoming=candidate['value'].strip()
        if not incoming:return
        if 'id' in target:
            evidence={**candidate,'field':key}
            target.setdefault('evidence',[])
            if evidence not in target['evidence']:target['evidence'].append(evidence)
        old=target.get(key,'')
        if old==incoming or (key=='phone' and old and re.sub(r'\D','',old)==re.sub(r'\D','',incoming)):return
        original=sources.get(key,{})
        if (key=='channel' and old.casefold()=='ikarao' and incoming.casefold()=='ikarao store'
                and key not in locks and original.get('method')=='customer_mail'
                and candidate.get('method') in {'customer_mail','website_form'}
                and candidate.get('message_id') and original.get('message_id')==candidate['message_id']
                and candidate.get('thread_id')==original.get('thread_id')==thread_id):
            # An older parser stopped in the middle of the same source's store name.
            target[key]=incoming
            sources[key]=candidate
            value['conflicts'] = [
                entry for entry in value['conflicts']
                if not (entry.get('field')==path and entry.get('current')==old
                        and entry.get('suggested','').casefold()==incoming.casefold()
                        and entry.get('source',{}).get('message_id')==candidate['message_id']
                        and entry.get('source',{}).get('thread_id')==thread_id)]
            return
        if old or key in locks:
            entry={'field':path,'current':old,'suggested':incoming,'source':candidate}
            if not any(c['field']==path and c['suggested']==incoming for c in value['conflicts']):value['conflicts'].append(entry)
            return
        target[key]=incoming;sources[key]=candidate
    # Source order is oldest to latest, preserving the first recorded address
    # until a human resolves later differences rather than silently replacing it.
    by_message={}
    for c in candidates:
        if (c.get('method')=='attachment_ocr' and c['field']=='serial_number' and c.get('review_only')):
            if c not in value['unassigned_candidates']:
                value['unassigned_candidates'].append(c)
            continue
        by_message.setdefault(c.get('message_id',''),[]).append(c)
    all_orders={c['value'] for c in candidates if c['field']=='order_number'}
    # Group by the explicit order association extracted from a message.
    # Multiple orders in one email always create separate purchase rows.
    groups={}
    for message,rows in by_message.items():
        orders={c['value'] for c in rows if c['field']=='order_number'}
        serials={c['value'] for c in rows if c['field']=='serial_number'}
        for c in rows:
            target_order=c.get('purchase_order') or (next(iter(orders)) if len(orders)==1 else '')
            if c['field']=='order_number':target_order=c['value'].upper()
            serial=c.get('device_serial') or (c['value'] if c['field']=='serial_number' else next(iter(serials)) if len(serials)==1 else '')
            groups.setdefault((message,target_order,serial),[]).append(c)
    for (message,target_order,serial),rows in groups.items():
        additional=any(c.get('device_relation')=='additional' for c in rows)
        correction=any(c.get('device_relation')=='correction' for c in rows)
        erp_identity=next((c['purchase_identity'] for c in rows if c.get('purchase_identity')),None)
        deleted=target_order in value['deleted_orders'] or erp_identity in value['deleted_erp_links']
        purchase=None
        if target_order and not deleted:
            matches=[p for p in value['purchases'] if p.get('order_number')==target_order and (not erp_identity or p.get('erp_link_id')==erp_identity)]
            exact=[p for p in matches if serial and p.get('serial_number')==serial]
            empty=[p for p in matches if not p.get('serial_number')]
            if correction and len(matches)>1:
                originals=[p for p in matches if p.get('serial_number') and p.get('serial_number')!=serial]
                if len(originals)==1 and len(exact)==1 and not exact[0].get('locked_fields') and not any(e.get('device_relation')=='additional' for e in exact[0].get('evidence',[])):
                    old=exact[0];old['relationship_status']='correction_unresolved'
                    value['purchases'].remove(old);value['product_clues'].append(old)
                    matches=[originals[0]];exact=[]
            if len(exact)==1:purchase=exact[0]
            elif len(matches)==1 and (not serial or not matches[0].get('serial_number') or not additional):purchase=matches[0]
            elif serial and len(empty)==1:purchase=empty[0]
            if erp_identity and not matches:
                unscoped=[p for p in value['purchases'] if p.get('order_number')==target_order and not p.get('erp_link_id') and (not serial or not p.get('serial_number') or p.get('serial_number')==serial or 'serial_number' in p.get('locked_fields',[]))]
                if len(unscoped)==1:purchase=unscoped[0]
            if not serial and len(matches)>1:
                value['unassigned_candidates'].extend(c for c in rows if c not in value['unassigned_candidates'])
                continue
            if purchase is None:
                purchase={'id':'p_'+uuid.uuid4().hex,'source_thread':thread_id,'sources':{},'locked_fields':[]};value['purchases'].append(purchase)
            if erp_identity:purchase.update(erp_link_id=erp_identity,store_id=rows[0].get('store_id',''),store_name=rows[0].get('store_name',''),platform=rows[0].get('platform',''))
        elif not target_order and not deleted:
            if serial:
                if len({c['value'] for c in by_message[message] if c['field']=='order_number'})>1:
                    value['unassigned_candidates'].extend(c for c in rows if c not in value['unassigned_candidates']);continue
                matching=[p for p in value['purchases'] if p.get('serial_number')==serial]
                if not matching and not additional:
                    related=[p for p in value['purchases'] if p.get('source_thread')==thread_id and p.get('serial_number')]
                    if len(related)==1:matching=related
                if len(matching)==1:purchase=matching[0]
                elif len(matching)>1:
                    value['unassigned_candidates'].extend(c for c in rows if c not in value['unassigned_candidates']);continue
                if purchase is None:
                    purchase={'id':'p_'+uuid.uuid4().hex,'source_thread':thread_id,'sources':{},'locked_fields':[]};value['purchases'].append(purchase)
            else:
                # No order/device identity: this is a clue, never one purchase
                # per message. Comparison models stay separate candidates.
                products={c['value'] for c in rows if c['field']=='product' and c.get('product_role')!='comparison'}
                if len(products)==1 or any(c['field']=='channel' for c in rows):
                    clue_key=thread_id+':clue:'+next(iter(products),'').lower()
                    purchase=next((p for p in value['product_clues'] if p.get('auto_key')==clue_key),None)
                    if purchase is None:
                        purchase={'id':'p_'+uuid.uuid4().hex,'source_thread':thread_id,'auto_key':clue_key,'sources':{},'locked_fields':[],'record_kind':'clue'};value['product_clues'].append(purchase)
        product_values={c['value'].casefold() for c in rows if c['field']=='product'}
        if purchase is not None and target_order and not purchase.get('order_number'):
            origin=next((c for c in candidates if c['field']=='order_number' and c['value'].upper()==target_order),None)
            if origin:assign(purchase,'order_number',origin,'purchase.'+purchase['id']+'.order_number',purchase.get('locked_fields',[]),purchase['sources'])
        for c in rows:
            field=c['field']
            if field in {'name','phone','address','language'}:
                assign(value['fields'],field,c,'fields.'+field,value['locked_fields'],value['sources'])
            safe_product=field!='product' or (c.get('product_role')!='comparison' and len(product_values)==1)
            if purchase is not None and field in {'channel','order_number','serial_number','product','address'} and safe_product:
                assign(purchase,field,c,'purchase.'+purchase['id']+'.'+field,purchase.get('locked_fields',[]),purchase['sources'])
            elif not deleted and field in {'channel','serial_number','product','order_number'} and c not in value['unassigned_candidates']:
                value['unassigned_candidates'].append(c)
    from app.profile_records import normalize
    value=normalize(value)
    value['conflicts']=value['conflicts'][-100:]
    value['unassigned_candidates']=value['unassigned_candidates'][-100:]
    changed=before!=json.dumps(value,sort_keys=True,ensure_ascii=False) or row is None
    if changed:
        value.update(automatic=True,updated_at=time.time())
        value.setdefault('created_at',time.time())
    serialized=json.dumps(value,ensure_ascii=False) if changed else None
    with s.db() as db:
        db.execute('BEGIN IMMEDIATE')
        latest=db.execute('SELECT revision FROM customers WHERE mailbox=? AND email=?',(s.mailbox,email)).fetchone()
        if (latest[0] if latest else 0)!=(row[1] if row else 0):
            raise FeatureConflict('资料在自动整理期间已有更新，请重试。')
        if changed:
            db.execute('INSERT OR REPLACE INTO customers VALUES (?,?,?,?)',
                       (s.mailbox,email,serialized,(row[1] if row else 0)+1))
        db.execute('INSERT OR REPLACE INTO customer_ingestions VALUES (?,?,?,?)',(s.mailbox,thread_id,email,fingerprint))
    return changed


def ingest(view,summary=None,s=None):
    if summary and summary.get('reply_state')=='notice':return 0
    s=s or store();groups={}
    for turn in view.get('turns',[]):
        if turn.get('is_support') or turn.get('role')=='support':continue
        email=_customer_email(turn,s.mailbox)
        if email:groups.setdefault(email,[]).append(turn)
    count=0
    for email,turns in groups.items():
        from app.customer_inquiry import order_subject
        scoped={**view,'turns':[{**t,'profile_order_subject':order_subject(view,t,s.mailbox,email,mixed_senders=len(groups)>1)}
                                if not t.get('profile_file') else t for t in turns]}
        candidates=extract_candidates(scoped)
        from app.profile_evidence import augment
        augment(candidates, turns, view.get('thread_id'), s.mailbox,
                {t.get('id'):t.get('profile_order_subject') for t in scoped['turns']})
        from app import sn_device
        from app.customer_inquiry import models_in,clean
        for c in candidates:
            if c.get('method')!='attachment_ocr' or c['field']!='serial_number':
                continue
            origin=next((t for t in turns if not t.get('profile_file') and t.get('id')==c.get('message_id')), {})
            names=models_in(origin.get('body',''))
            hints=sn_device.hints(c['value'],c.get('message_id'),'attachment_ocr',serial_field=True)
            different=any(x['field']=='serial_number' and x['message_id']==c['message_id']
                          and x['value']!=c['value'] for x in candidates)
            if (different or sn_device.multiple_devices(clean(origin.get('body',''))) or hints and names and (len(names)!=1 or not sn_device.compatible(names[0],hints[0]['model']))
                    or c.get('reading_reliability')=='needs_review' and (hints or c.get('attachment','').lower().endswith(('.png','.jpg','.jpeg','.webp','.heic')))):
                c['review_only']=True
        for t in turns:
            from app.email_parser import is_website_support_form,parse_website_form_submission
            if is_website_support_form({'from':t.get('sender') or t.get('from',''),'subject':t.get('subject','')}):
                form=parse_website_form_submission(t.get('body',''))
                from app.form_profile import model
                if selected:=model(t):
                    form['product_model']=selected
                for key,field in [('customer_name','name'),('purchase_platform','channel'),('product_model','product'),('order_number','order_number')]:
                    if form.get(key):
                        candidates.append({'field':field,'value':form[key],'message_id':t.get('id',''),'thread_id':view['thread_id'],
                            'date':t.get('date',''),'status':'自动识别','method':'website_form',
                            **({'purchase_order':form['order_number'].upper()} if form.get('order_number') else {})})
            name=parseaddr(t.get('sender') or t.get('from',''))[0].strip()
            if name and name.lower()!=email and '@' not in name and len(name)<=100 and not is_website_support_form({'from':t.get('sender') or t.get('from',''),'subject':t.get('subject','')}):
                candidates.append({'field':'name','value':name,'message_id':t.get('id',''),'thread_id':view.get('thread_id',''),
                                   'date':t.get('date',''),'status':'自动识别','method':'sender_header'})
        from app.reply_quality import detect_language
        language=detect_language('\n'.join(t.get('body','') for t in turns if not t.get('profile_file')))
        if language:
            t=turns[-1]
            candidates.append({'field':'language','value':language,'message_id':t.get('id',''),'thread_id':view['thread_id'],
                               'date':t.get('date',''),'status':'自动识别','method':'language_detection'})
        count+=merge_customer(s,email,candidates,view['thread_id'])
        from app.customer_inquiry import ensure
        ensure(s,view,email)
    return count


def ingest_enriched(context,s=None):
    if not context.get('thread_id') or context.get('attachment_error'):return
    turns=list(context.get('turns',[]))
    from app.sn_device import reliability,reading_parts
    for reading in context.get('attachment_readings',[]):
        if reading.get('thread_id',context['thread_id']) != context['thread_id']:
            continue
        origin=next((t for t in turns if t.get('id')==reading.get('message_id') and not t.get('is_support') and t.get('role')!='support'),None)
        if origin and reading.get('status')=='read' and reading.get('text'):
            for part in reading_parts(reading):
                turns.append({**origin,'subject':'','body':part['text'],'profile_file':reading.get('filename') or 'attachment',
                              'profile_file_index':reading.get('index'),
                              'profile_reading_status':'read','profile_reading_reliability':reliability(part)})
    ingest({**context,'turns':turns},s=s)


def manual_save(s,email,fields,purchases,revision,actor,thread_id='',inquiry_edit=None,inquiry_revision=None):
    current=s.customer(email)
    if current['revision']!=revision:raise FeatureConflict('资料已有更新，请重新打开后修改。')
    value=_upgrade(current);old_by_id={p['id']:p for p in value['purchases']}
    inquiry_models=[]
    if thread_id:
        from app.customer_inquiry import read as read_inquiry
        saved_inquiry=read_inquiry(s,thread_id,email)
        inquiry_models=inquiry_edit['models'] if inquiry_edit else saved_inquiry.get('models',[])
    for key,val in fields.items():
        source=value['sources'].get(key,{})
        same_scope=not thread_id or source.get('thread_id')==thread_id and (key=='phone' or source.get('inquiry_models')==inquiry_models)
        if val==value['fields'].get(key,'') and key in value['sources'] and same_scope:continue
        # An explicit edit also establishes its current conversation/topic scope,
        # even if another conversation already stored the same value or clear.
        if key not in value['locked_fields']:value['locked_fields'].append(key)
        value['fields'][key]=val
        value['sources'][key]={'method':'manual','actor':actor,'date':time.time(),**({'thread_id':thread_id,'inquiry_models':inquiry_models} if thread_id else {})}
        if thread_id and key in {'channel','order_number'}:
            value['sources'][key]['message_id']=saved_inquiry.get('latest_message_id','')
    result=[];ids=set()
    for incoming in purchases:
        identifier=incoming.get('id') or 'p_'+uuid.uuid4().hex
        if identifier in ids:raise FeatureConflict('订单记录重复，请重新打开资料。')
        ids.add(identifier)
        row=copy.deepcopy(old_by_id.get(identifier,{'id':identifier,'sources':{},'locked_fields':[]}))
        if thread_id and not row.get('source_thread'):row['source_thread']=thread_id
        for key,val in incoming.items():
            if key=='id':continue
            if val==row.get(key,'') and key in row['sources']:continue
            if val or row.get(key,'')!=val:
                if key not in row['locked_fields']:row['locked_fields'].append(key)
            row[key]=val;row['sources'][key]={'method':'manual','actor':actor,'date':time.time()}
        result.append(row)
    value['deleted_orders']=list(set(value['deleted_orders'])|{p['order_number'] for p in value['purchases'] if p['id'] not in ids and p.get('order_number') and not p.get('erp_link_id')})
    value['deleted_erp_links']=list(set(value['deleted_erp_links'])|{p['erp_link_id'] for p in value['purchases'] if p['id'] not in ids and p.get('erp_link_id')})
    value.update(purchases=result,confirmed=True,confirmed_by=actor,confirmed_at=time.time(),updated_at=time.time())
    if inquiry_edit is None and inquiry_revision is None:
        if thread_id and 'serial_number' in fields:
            value['sources']['serial_number']['message_id']=read_inquiry(s,thread_id,email).get('latest_message_id','')
        return s.put_customer(email,value,revision)
    from app.customer_inquiry import read,manual_value
    from app.profile_records import normalize
    inquiry=read(s,thread_id,email)
    expected=inquiry_edit['revision'] if inquiry_edit else inquiry_revision
    if inquiry['revision']!=expected:raise FeatureConflict('咨询话题已变化，请重新载入后修改。')
    revised=manual_value(inquiry,inquiry_edit['models'],actor) if inquiry_edit else None
    if 'serial_number' in fields:
        from app import sn_device
        mid=inquiry.get('latest_message_id','')
        value['sources']['serial_number']['message_id']=mid
        if revised is None:
            revised={k:v for k,v in inquiry.items() if k not in {'revision','email','thread_id'}}
            if revised.get('source',{}).get('method')=='sn_prefix' and not revised.get('manual'):
                revised.update(models=[],status='unknown',source={'method':'current_customer_message','message_id':mid})
        revised['sn_manual']=True
        revised['sn_hints']=sn_device.hints(fields['serial_number'],mid,'manual')
        sn_device.apply(revised,revised['sn_hints'])
        value['sources']['serial_number']['inquiry_models']=revised['models']
    with s.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT revision FROM customers WHERE mailbox=? AND email=?',(s.mailbox,email)).fetchone()
        other=db.execute('SELECT revision FROM customer_inquiries WHERE mailbox=? AND thread_id=? AND email=?',(s.mailbox,thread_id,email)).fetchone()
        if (row[0] if row else 0)!=revision or (other[0] if other else 0)!=expected:raise FeatureConflict('资料或咨询话题已有更新，请重新载入。')
        db.execute('INSERT OR REPLACE INTO customers VALUES (?,?,?,?)',(s.mailbox,email,json.dumps(normalize(value),ensure_ascii=False),revision+1))
        if revised is not None:db.execute('INSERT OR REPLACE INTO customer_inquiries VALUES (?,?,?,?,?)',(s.mailbox,thread_id,email,json.dumps(revised,ensure_ascii=False),expected+1))
    return {**s.customer(email),'inquiry':read(s,thread_id,email)}


def backfill_tick(limit=50):
    """Scan the existing mirror only: no historical Gmail re-downloads."""
    import zlib
    from app.mail_sync import store as mail_store
    s=store();key='customer-profile-backfill-v5';state=s.settings(key)
    if state.get('complete'):return state
    archive=mail_store();cursor=state.get('cursor','')
    with archive.connection() as db:
        rows=list(db.execute('SELECT id,snapshot,summary FROM mail_threads WHERE mailbox=? AND id>? ORDER BY id LIMIT ?',
                             (s.mailbox,cursor,limit)))
    count=0
    for row in rows:count+=ingest(json.loads(zlib.decompress(row['snapshot'])),json.loads(row['summary']),s)
    value={'cursor':rows[-1]['id'] if rows else cursor,'complete':len(rows)<limit,'scanned':state.get('scanned',0)+len(rows),'profiles_updated':state.get('profiles_updated',0)+count}
    return s.put_settings(key,value,state['revision'])


async def profile_tick():
    await asyncio.to_thread(migrate_tick)
    await asyncio.to_thread(backfill_tick)


async def loop():
    from app.stability import beat,alert
    while True:
        beat('profiles')
        try:
            from app.mailboxes import each
            await each(profile_tick)
        except Exception:alert("profile_failed")  # Mirror sync continues; profiles also update on each new thread.
        await asyncio.sleep(2)


def migrate_tick(limit=50):
    """Repair saved false purchase rows without scanning/downloading any mail."""
    from app.profile_records import normalize
    s=store();key='customer-product-records-v5';state=s.settings(key)
    if state.get('complete'):return state
    with s.db() as db:
        db.execute('BEGIN IMMEDIATE')
        rows=list(db.execute('SELECT email,value,revision FROM customers WHERE mailbox=? AND email>? ORDER BY email LIMIT ?',
                             (s.mailbox,state.get('cursor',''),limit)))
        changed=0
        for row in rows:
            original=json.loads(row['value']);value=normalize(original)
            if value!=original:
                db.execute('UPDATE customers SET value=?,revision=revision+1 WHERE mailbox=? AND email=? AND revision=?',
                    (json.dumps(value,ensure_ascii=False),s.mailbox,row['email'],row['revision']));changed+=1
    return s.put_settings(key,{'cursor':rows[-1]['email'] if rows else state.get('cursor',''),
        'complete':len(rows)<limit,'scanned':state.get('scanned',0)+len(rows),'updated':state.get('updated',0)+changed},state['revision'])
