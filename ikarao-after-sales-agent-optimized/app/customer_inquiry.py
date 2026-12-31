"""Current conversation equipment is independent of purchases and ownership."""
from __future__ import annotations
import copy
import hashlib
import json
import re
import time
from app.customer_profiles import scoped_view
from app import sn_device
from app.workbench_features import FeatureConflict

MODEL=re.compile(r'(?<![A-Za-z0-9_])(?:Break\s*X0?[12](?:[-\s]*(?:power\s+cable|carrying\s+case|dust\s+bag))?|Shell\s*S0?[123]|Sparkle\s*K1|Sense\s*(?:500|Sub)|TurnUp|Prism\s*L1|MICBOX\s*PRO|M(?:27|29B?|36)|K(?:10|30|50|70|90)|(?:SS|MS|DB|LUG|STRAP)\s*\d+|X0?[12]|S0?[123]|WBT\d+[A-Z]?)(?![A-Za-z0-9_])',re.I)
QUESTION=re.compile(r'\?|？|\b(?:about|compar\w*|vs\.?|versus|which|difference|interested|consider\w*|buy|purchase|looking\s+(?:at|for)|new question)\b|咨询|想问|对比|比较|哪个|区别|想买',re.I)
_DEVICE_SWAP = re.compile(r'(?i)different (?:device|product|model)|another (?:device|product)|new (?:topic|question)|换个|另一(?:台|个(?:设备|型号|问题))')
_SERIAL_CORRECTION = re.compile(r'(?i)\b(?:correction|correct (?:serial|s/?n)|wrong serial)\b|更正|纠正')
_REPLY_PREFIX = re.compile(r'(?i)^\s*(?:re|fw|fwd|aw|回复|答复)\s*[:：]')


def initialize(s):
    with s.db() as db:db.execute('''CREATE TABLE IF NOT EXISTS customer_inquiries(
      mailbox TEXT,thread_id TEXT,email TEXT,value TEXT,revision INTEGER,
      PRIMARY KEY(mailbox,thread_id,email))''')


def clean(body):
    from app.mail_display import split_quoted_content, _PATTERNS
    text=split_quoted_content(body or '')[0].replace('\r\n','\n')
    # Display keeps quote-only messages intact. Evidence extraction excludes them.
    cut=min((match.start() for pattern in _PATTERNS if (match:=pattern.search(text))), default=len(text))
    text='\n'.join(line.rstrip() for line in text[:cut].splitlines() if not line.lstrip().startswith('>'))
    text=re.sub(r'\n{3,}','\n\n',text).strip()
    # Samsung Mail can append its signature to the last sentence using a NBSP.
    text=re.sub(r'(?i)(?:^|\s+)sent from my galaxy(?:\s+smartphone)?[.!]?\s*$', '', text).rstrip()
    # Client signatures and forwarded receipts are not consultation statements.
    if re.match(r'(?i)^(thanks|thank you|谢谢)[,!，！]?\s*\n',text):
        text=text.split('\n',1)[1].lstrip()
    return re.split(r'(?im)^\s*(?:--\s*|sent from my .+|best regards[,!]?|kind regards[,!]?|regards[,!]?|thank you[,!]?|thanks[,!]?|谢谢[,，!！]?|\[Customer-provided forwarded receipt;.*)\s*$',text)[0].strip()


def canonical(raw):
    value=re.sub(r'\s+',' ',raw).strip()
    value=re.sub(r'(?i)^((?:Break\s*|Shell\s*)?[XS])0([123])(?=$|[\s-])',r'\1\2',value)
    family=re.fullmatch(r'(?:(Break|Shell|Sparkle|Prism)\s*)?([XSKL])(\d)(.*)',value,re.I)
    if family:
        prefix=family[1] or {'X':'Break','S':'Shell'}.get(family[2].upper())
        if prefix:
            return f'{prefix.title()} {family[2].upper()}{family[3]}{family[4]}'
    if re.fullmatch(r'(?i)(?:WBT\d+[A-Z]?|MICBOX PRO)',value):
        return value.upper()
    return re.sub(r'(?i)\bsense\b', 'Sense', value)


def catalog_model(raw):
    """Recognize a whole model label. Descriptive prose is never a model alias."""
    label = re.sub(r'(?i)\s+karaoke (?:machine|system)$', '', raw.strip())
    name = re.sub(r'(?i)^ikarao\s+', '', sn_device.model_without_finish(label))
    if MODEL.fullmatch(name):
        return canonical(name)
    hardware = re.fullmatch(r'(Break\s*X0?[12])\s+(WBT\d+[A-Z]?)', name, re.I)
    if hardware:
        return canonical(hardware[1]) + ' ' + hardware[2].upper()
    return ''


def validated_inquiry(row):
    """Correct old automatic results on read, leaving staff decisions untouched."""
    if row.get('manual'):
        return row
    protected = {s['model'] for s in row.get('model_sources', []) if s.get('method') == 'staff_correction'}
    old = row.get('models', [])
    names = {m: m if m in protected else catalog_model(m) for m in old}
    models = list(dict.fromkeys(n for n in names.values() if n))
    if models == old:
        return row
    sources = [{**s, 'model': names[s['model']]} for s in row.get('model_sources', []) if names.get(s['model'])]
    return {**row, 'models': models, 'model_sources': sources, 'source_message_ids': list(dict.fromkeys(
        s['message_id'] for s in sources)), 'resolution_key': '',
        'status': 'comparison' if len(models)>1 else 'identified' if models else 'unknown'}


def message_subject(view, turn, mailbox, email):
    """Some older snapshots only carry the final turn's header at thread level."""
    if turn.get('subject'):
        return turn['subject'].strip()
    turns = [t for t in view.get('turns', []) if not t.get('profile_file')]
    if not turns or turns[-1] is not turn:
        return ''
    from app.customer_profiles import _customer_email
    if _customer_email(turn,mailbox) != email:
        return ''
    if any(identity and identity!=email for t in turns if (identity:=_customer_email(t,mailbox))):
        return ''
    return (view.get('subject') or '').strip()


def order_subject(view,turn,mailbox,email,*,mixed_senders=None):
    from app.customer_profiles import _customer_email
    from app.workbench_features import consult_order_header
    subject=message_subject(view,turn,mailbox,email)
    subject=consult_order_header(subject,clean(turn.get('body','')))
    if re.match(r'(?i)^\s*(?:re|fw|fwd|aw|回复)\s*:',subject):
        if mixed_senders is None:
            mixed_senders=any(addr!=email for other in view.get('turns',[])
                              if (addr:=_customer_email(other,mailbox)))
        if mixed_senders:return ''
    return subject


def _normalized_subject(subject):
    while prefix := _REPLY_PREFIX.match(subject):
        subject = subject[prefix.end():]
    return subject.strip().casefold()


def _serial_keys(text, *, comparison_only=False):
    from app.company_device_lookup import registry_key
    return {registry_key(match.group()) for match in sn_device.matches(text, complete=True, conflict_check=comparison_only)}


def serial_subject(view,turn,mailbox,email,turns=None):
    subject=message_subject(view,turn,mailbox,email)
    body=clean(turn.get('body',''))
    # A corrected number or explicitly new topic supersedes a carried-over title.
    if _DEVICE_SWAP.search(body) or _SERIAL_CORRECTION.search(body):
        return ''
    if turns is None or not _REPLY_PREFIX.match(subject):
        return subject

    idx = next((i for i, t in enumerate(turns)
                if t is turn or (turn.get('id') and t.get('id') == turn.get('id'))), -1)
    for swap_idx in range(idx - 1, -1, -1):
        text = clean(turns[swap_idx].get('body', ''))
        if _has_device_swap(text) or _SERIAL_CORRECTION.search(text):
            break
    else:
        return subject

    # A reply may introduce a new serial even when the mail client keeps "Re:".
    pre_swap_subjects = set()
    pre_swap_sns = set()
    for prior in turns[:swap_idx]:
        title = message_subject(view, prior, mailbox, email)
        pre_swap_subjects.add(_normalized_subject(title))
        pre_swap_sns.update(_serial_keys(title))
        pre_swap_sns.update(_serial_keys(clean(prior.get('body', ''))))
    if swap_idx == 0:
        # With no earlier history, only the first title may have carried over.
        title = message_subject(view, turns[0], mailbox, email)
        pre_swap_subjects.add(_normalized_subject(title))
        pre_swap_sns.update(_serial_keys(title))
    # Compare carried-over spellings with previously grounded serials. This set never supplies a profile value.
    subject_sns = _serial_keys(subject, comparison_only=True)
    if _normalized_subject(subject) in pre_swap_subjects or (subject_sns and subject_sns <= pre_swap_sns):
        return ''
    return subject


def models_in(body):
    text=clean(body)
    sentences=re.split(r'(?<=[.!?。！？])\s+|\n',text)
    question_parts=[p for p in sentences if QUESTION.search(p) and MODEL.search(p)]
    selected=' '.join(question_parts) if question_parts else text
    contrast=re.split(r'(?i)\b(?:but|however|instead)\b|不过|但是|但我',selected)
    if len(contrast)>1 and MODEL.search(contrast[-1]) and QUESTION.search(contrast[-1]):selected=contrast[-1]
    matches=list(MODEL.finditer(selected));values=[]
    for match in matches:
        value=canonical(match.group())
        if value.casefold() not in {v.casefold() for v in values}:values.append(value)
    # A stated hardware code qualifies its marketing model, never a SKU guess.
    codes=[m for m in values if m.startswith('WBT')]
    if len(codes)==1:
        families=[m for m in values if m.startswith('Break ')]
        if len(families)==1:values=[m for m in values if m not in codes and m not in families]+[families[0]+' '+codes[0]]
    return values[:8]


def receipt_fields(view, turns):
    """Only structured hints from an explicitly forwarded receipt, never its prose/identity."""
    from app.email_parser import customer_evidence_body
    from app.mail_display import split_quoted_content
    from app.workbench_features import extract_candidates
    fields=[]
    for turn in turns:
        raw=turn.get('body','')
        marker=re.search(r'(?im)^\s*(?:-{2,}\s*(?:forwarded message|转发邮件)\s*-{2,}|begin forwarded message:)\s*$',raw)
        if not marker:
            continue
        before=raw[:marker.start()].split('[Customer-provided forwarded receipt;',1)[0]
        if split_quoted_content(before)[1] or not clean(before):
            continue
        block=customer_evidence_body(raw)
        if '[Customer-provided forwarded receipt;' not in block:
            continue
        # Pass only discrete labeled values, not forwarded headers, signatures or offers.
        lines=[]
        for line in raw[marker.end():].splitlines():
            match=re.fullmatch(r'\s*(?:item|product|model|产品|商品|型号)\s*[:：]\s*(.+?)\s*',line,re.I)
            model=MODEL.fullmatch(match[1] if match else line.strip())
            if model:
                fields.append({'field':'product','value':canonical(model[0]),'message_id':turn.get('id',''),
                               'thread_id':view['thread_id'],'method':'forwarded_receipt','verification':'customer_provided'})
            elif re.match(r'^\s*(?:order(?:[ #:]|$)|订单|SN\b|S/N\b|serial number\b|purchase (?:channel|platform)\b|purchased (?:on|from)\b)',line,re.I):
                lines.append(line)
        for c in extract_candidates({**view,'turns':[{**turn,'subject':'','body':'\n'.join(lines)}]}):
            if c['field'] in {'order_number','serial_number','channel'}:
                fields.append({**c,'method':'forwarded_receipt','verification':'customer_provided'})
    return fields


def read(s,thread_id,email,*,stored_only=False):
    if not stored_only:
        initialize(s)
    with s.db() as db:
        present=not stored_only or db.execute("SELECT 1 FROM sqlite_schema WHERE name='customer_inquiries' AND type='table'").fetchone()
        row=db.execute('SELECT value,revision FROM customer_inquiries WHERE mailbox=? AND thread_id=? AND email=?',
                       (s.mailbox,thread_id,email)).fetchone() if present else None
    return {'sn_color':'','sn_conflict':False,**(validated_inquiry(json.loads(row[0])) if row else {'models':[],'status':'unknown','manual':False,'history':[],'source':{}}),
            'revision':row[1] if row else 0,'thread_id':thread_id,'email':email}


def _has_device_swap(text):
    return sn_device.multiple_devices(text) or bool(_DEVICE_SWAP.search(text))


def current_photo_model(view, turn):
    from app.image_evidence import bound_images
    if _has_device_swap(clean(turn.get('body',''))) or presales_inquiry(turn):
        return None
    seen = {}
    for row, evidence in bound_images(view,turn):
        for fact in evidence.get('facts', ()):
            if (fact.get('field')!='product' or fact.get('method')!='ocr'
                    or fact.get('message_id',turn['id'])!=turn['id'] or fact.get('index',row['index'])!=row['index']):
                continue
            model = catalog_model(fact.get('value',''))
            if model:
                seen.setdefault(model, {'method':'customer_attachment_context','value':model,
                                        'message_id':turn['id'],'index':row['index'],'attachment':row['filename'],
                                        'thread_id':view['thread_id']})
    return next(iter(seen.values())) if len(seen)==1 else None


def visible_photo_model(view, turn, inquiry):
    if inquiry.get('manual') or inquiry.get('models') or inquiry.get('latest_message_id')!=turn.get('id'):
        return inquiry
    from app.form_profile import fallback
    projected = fallback(inquiry,turn)
    if projected is not inquiry:
        return projected
    if photo := current_photo_model(view,turn):
        return {**inquiry,'models':[photo['value']],'status':'identified','source':photo}
    return inquiry


def ensure(s,view,email):
    initialize(s);tid=view['thread_id']
    turns=[t for t in scoped_view(view,email,s.mailbox).get('turns',[]) if not t.get('profile_file')]
    latest=turns[-1] if turns else {};last_models=models_in(latest.get('body',''))
    latest_key=latest.get('id') or 'body:'+hashlib.sha256(clean(latest.get('body','')).encode()).hexdigest()
    profile=s.customer(email)
    subject=serial_subject(view,latest,s.mailbox,email,turns=turns)
    latest_body=clean(latest.get('body',''))
    serial_hints=sn_device.serial_context(view,latest,profile,latest_body,subject)
    selected=last_models;origin=latest
    reset=_has_device_swap(latest_body)
    photo=current_photo_model(view,latest) if not selected and not reset else None
    if photo:
        selected=[photo['value']];origin={**latest,'attachment':photo['attachment']}
    if not selected and not reset and not serial_hints:
        for turn in reversed(turns[:-1]):
            selected=models_in(turn.get('body',''))
            if selected:origin=turn;break
    topic_start=origin.get('id','')
    if selected and not reset:
        origin_index=next((i for i,t in enumerate(turns) if t.get('id')==origin.get('id')),len(turns)-1)
        for prior in reversed(turns[:max(origin_index,0)]):
            prior_models=models_in(prior.get('body',''))
            if prior_models and {m.casefold() for m in prior_models}!={m.casefold() for m in selected}:break
            if prior_models:topic_start=prior.get('id','')
    attachment_context=[photo] if photo else []
    if not selected and not reset:
        ids={t.get('id') for t in turns}
        for record in profile.get('purchases',[])+profile.get('product_clues',[]):
            for item in record.get('evidence',[]):
                if item.get('field')=='product' and item.get('method')=='attachment_ocr' and item.get('reading_status')=='read' and item.get('reading_reliability') in {'text','high_confidence_ocr'} and item.get('thread_id')==tid and item.get('message_id') in ids:
                    attachment_context.append(item)
        options=list(dict.fromkeys(catalog_model(i['value']) for i in attachment_context if i.get('value')))
        if len(options)==1 and options[0]:
            selected=options;origin={'id':attachment_context[-1].get('message_id',''),'attachment':attachment_context[-1].get('attachment','')}
            topic_start=attachment_context[0].get('message_id','')
    source=profile.get('sources',{}).get('serial_number',{})
    manual_sn=False
    subsequent_ids=set()
    if source.get('method')=='manual' and source.get('thread_id')==tid:
        manual_sn=source.get('message_id')==latest_key
        if not manual_sn and selected and source.get('inquiry_models')==selected and not reset:
            manual_idx=next((i for i,t in enumerate(turns) if t.get('id')==source.get('message_id')),-1)
            later=turns[manual_idx+1:] if manual_idx>=0 else []
            subsequent_ids={t['id'] for t in later if t.get('id')}
            selected_models={m.casefold() for m in selected}
            manual_sn=not any(
                _has_device_swap(clean(t.get('body','')))
                or ((t_models:=models_in(t.get('body','')))
                    and {m.casefold() for m in t_models}!=selected_models)
                for t in later)
    attachment_keys=sorted((f['value'],f.get('attachment',''),f.get('reading_reliability',''))
                           for f in sn_device.attachment_facts(view,latest.get('id',''),include_uncertain=True))
    turn_keys=[(t.get('id',''),message_subject(view,t,s.mailbox,email),clean(t.get('body',''))) for t in turns]
    with s.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT value,revision FROM customer_inquiries WHERE mailbox=? AND thread_id=? AND email=?',(s.mailbox,tid,email)).fetchone()
        current=validated_inquiry(json.loads(row[0])) if row else {'models':[],'history':[],'manual':False}
        # The GET and drafting worker can hold different mirror snapshots.
        if latest_key in current.get('prior_customer_message_ids',[]):
            return {**current,'revision':row[1],'thread_id':tid,'email':email}
        # A newer topic boundary only invalidates a serial explicitly dropped there.
        if current.get('sn_manual') is False and current.get('topic_start_message_id') in subsequent_ids:
            manual_sn=False
        if manual_sn:
            serial_hints=sn_device.hints(profile.get('fields',{}).get('serial_number',''),latest_key,'manual')
        fingerprint=hashlib.sha256(json.dumps([8,manual_sn,serial_hints,attachment_keys,turn_keys,attachment_context],
                                              ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        if current.get('fingerprint')==fingerprint:
            from app.form_profile import fallback
            projected=fallback(current,latest)
            if projected is not current:
                db.execute('UPDATE customer_inquiries SET value=?,revision=revision+1 WHERE mailbox=? AND thread_id=? AND email=?',
                           (json.dumps(projected),s.mailbox,tid,email))
            return {**projected,'revision':row[1]+int(projected is not current),'thread_id':tid,'email':email}
        keep_manual=current.get('manual') and (not last_models and not reset or current.get('latest_message_id')==latest_key)
        history=copy.deepcopy(current.get('history',[]))
        if not keep_manual and current.get('models')!=selected and current.get('models'):
            history.append({k:current.get(k) for k in ('models','manual','source','updated_at')})
        value={**current,'models':current['models'] if keep_manual else selected,
            'manual':bool(keep_manual),'history':history[-30:],'fingerprint':fingerprint,
            'latest_message_id':latest_key,'prior_customer_message_ids':[t['id'] for t in turns[:-1] if t.get('id') and t['id']!=latest_key],'updated_at':time.time()}
        if current.get('latest_message_id')!=latest_key or not keep_manual:
            for key in ('resolution_key','resolution_status','relevant_facts','issue','reason','retry_after','source_message_ids','model_sources'):
                value.pop(key,None)
        if current.get('latest_message_id')!=latest_key:
            value.pop('form_sn_evidence',None)
        value['topic_start_message_id']=(current.get('topic_start_message_id') or topic_start) if keep_manual or not reset and current.get('models')==selected else topic_start
        value['source']=current.get('source',{}) if keep_manual else {'method':'customer_attachment_context' if origin.get('attachment') else 'current_customer_message' if origin is latest else 'same_conversation_customer_context','message_id':origin.get('id',''),**({'attachment':origin['attachment']} if origin.get('attachment') else {})}
        value['status']='comparison' if len(value['models'])>1 else 'identified' if value['models'] else 'unknown'
        value['sn_manual']=manual_sn
        value['sn_hints']=serial_hints
        sn_device.apply(value,serial_hints)
        if not manual_sn and sn_device.multiple_devices(latest_body):
            value.update(sn_conflict=True,sn_color='')
        revision=(row[1] if row else 0)+1
        db.execute('INSERT OR REPLACE INTO customer_inquiries VALUES (?,?,?,?,?)',(s.mailbox,tid,email,json.dumps(value,ensure_ascii=False),revision))
    return {**value,'revision':revision,'thread_id':tid,'email':email}


def manual_value(current,models,actor):
    if len(models)>8 or any(not isinstance(m,str) or not m.strip() or len(m)>160 for m in models):raise FeatureConflict('咨询型号无效，可填写多个型号或清空为未知。')
    unique=list(dict.fromkeys(m.strip() for m in models));history=copy.deepcopy(current.get('history',[]))
    history.append({k:current.get(k) for k in ('models','manual','source','updated_at')})
    metadata = {}
    if current.get('resolution_status'):
        metadata = {'reason':'客服在本轮明确更正了咨询对象。','source_message_ids':[current.get('latest_message_id','')]}
        if unique != current.get('models'):
            metadata['relevant_facts']=[]
            metadata['model_sources']=[]
    value={**{k:v for k,v in current.items() if k not in {'revision','email','thread_id'}},**metadata,'models':unique,
        'status':'comparison' if len(unique)>1 else 'identified' if unique else 'unknown','manual':True,
        'source':{'method':'manual_inquiry','actor':actor,'message_id':current.get('latest_message_id','')},'history':history[-30:],'updated_at':time.time()}

    return sn_device.apply(value,value.get('sn_hints',[]))


def presales_inquiry(turn):
    return bool(re.search(r'(?i)\b(?:compar\w*|vs\.?|versus|consider\w*|looking to buy|interested in|which (?:one|model) (?:should|would) (?:I|we) buy|before (?:I )?buy)\b|售前|想买|对比|比较|考虑买',clean(turn.get('body',''))))


def owned_support_turn(turn):
    """A purchase in the past plus a concrete problem with the customer's unit."""
    body=clean(turn.get('body',''))
    ownership=re.search(r"(?i)\b(?:I|we) (?:already )?(?:bought|purchased|own)\b|"
                        r"\bmy (?:own )?(?:speaker|unit|device|machine|karaoke system)\b|"
                        r"我(?:已)?购买|我买的|我这台|我的(?:设备|机器)",body)
    failure=re.search(r"(?i)\bstopped (?:working|playing|charging)|\b(?:failed to|won.t|will not|cannot|can't)"
                      r"\s+(?:charge|power|turn|start|connect|play|boot|work)\b|"
                      r"\b(?:defective|broken|under warranty)\b|不开机|无法(?:启动|开机|充电|连接)|坏了",body)
    return bool(ownership and failure and not sn_device.multiple_devices(body))


def external_serial_example(turn, value):
    lines=clean(turn.get('body','')).splitlines()
    token=value.casefold()
    external=r"\b(?:example|sample|product listing|another (?:unit|device)|" \
             r"(?:friend|seller|neighbor)[’']s|their (?:unit|device|serial)|" \
             r"your (?:unit|device|serial))\b|\be\.g\.|示例|样例|别人的|另一台"
    label=r"^[\s>*_\-]*(?:(?:serial(?:\s+(?:number|no\.?))?|s\s*/?\s*n|序列[号號])[\s:*_#：]*)?$"
    occurrences=[(index,line) for index,line in enumerate(lines) if token in line.casefold()]
    for index,line in occurrences:
        before=line[:line.casefold().index(token)]
        if re.search(external,before,re.I):
            continue
        heading=next((item.strip() for item in reversed(lines[max(0,index-2):index]) if item.strip()),'')
        if re.fullmatch(label,before,re.I) and heading.endswith((':','：')) and re.search(external,heading,re.I):
            continue
        return False
    return bool(occurrences)


def product_summary(view,email,inquiry,profile,mailbox,with_sources=False):
    """Compact facts belong to the consultation, not any past order's device."""
    from app.company_device_lookup import registry_key
    from app.workbench_features import extract_candidates
    turns=[t for t in scoped_view(view,email,mailbox).get('turns',[]) if not t.get('profile_file')]
    origin=inquiry.get('topic_start_message_id') or inquiry.get('source',{}).get('message_id')
    start=next((i for i,t in enumerate(turns) if t.get('id')==origin),len(turns)-1)
    span=turns if 'relevant_facts' in inquiry else turns[max(start,0):]
    candidates=extract_candidates({**view,'turns':[{**t,'body':clean(t.get('body','')),'subject':''} for t in span]})
    phone_candidates=extract_candidates({**view,'turns':[{**t,'body':clean(t.get('body','')),'subject':''} for t in turns]})
    candidates.extend(c for c in phone_candidates if c['field']=='phone' and c not in candidates)
    if turns:
        last=turns[-1]
        header=order_subject(view,last,mailbox,email)
        if header:
            candidates.extend(c for c in extract_candidates({**view,'turns':[{**last,'body':'','subject':header}]})
                              if c['field']=='order_number')
    if turns:
        from app.profile_evidence import augment
        # Phones can belong to an earlier same-customer turn. Orders must be
        # within the current inquiry, and only the selected header is eligible.
        added=[]
        augment(added, turns, view['thread_id'], mailbox, {last.get('id'):header})
        span_ids={t.get('id') for t in span}
        existing={(c.get('message_id'),c['field'],c['value'].casefold()) for c in candidates}
        candidates.extend(c for c in added if (c['field']=='phone' or c['message_id'] in span_ids)
                          and (c['message_id'],c['field'],c['value'].casefold()) not in existing)
    for turn in span:
        candidates.extend(sn_device.subject_facts(serial_subject(view,turn,mailbox,email,turns=turns),turn,view))
    span_ids={t.get('id') for t in span}
    for mid in span_ids:
        candidates.extend(sn_device.attachment_facts(view,mid))
        # Some OCR results complete after the profile merge or have no purchase row.
        # Read only the current sender's trusted receipt details, never receipt phones.
        for row in sn_device.trusted_readings(view,mid):
            if not row.get('text'):continue
            turn={'id':mid,'body':row['text'],'profile_file':row.get('filename') or 'attachment',
                  'profile_file_index':row.get('index'),
                  'profile_reading_status':'read','profile_reading_reliability':sn_device.reliability(row)}
            candidates.extend(c for c in extract_candidates({'thread_id':view['thread_id'],'turns':[turn]})
                              if c['field'] in {'product','channel','order_number'})
    for record in profile.get('purchases',[])+profile.get('product_clues',[]):
        candidates.extend(e for e in record.get('evidence',[]) if e.get('field')!='phone' and e.get('method')=='attachment_ocr' and e.get('reading_status')=='read' and e.get('reading_reliability') in {'text','high_confidence_ocr'} and e.get('thread_id')==view['thread_id'] and e.get('message_id') in span_ids)
    if 'relevant_facts' in inquiry:
        candidates.extend(receipt_fields(view,span))
    unfiltered_sn_candidates=[c for c in candidates if c['field']=='serial_number' and not sn_device.prefix_only(c['value'])]
    if 'relevant_facts' in inquiry:
        relevant={tuple(f) for f in inquiry['relevant_facts']}
        # A matching label in this customer turn is direct evidence even if a cached
        # semantic verdict omitted the SN fact or staff corrected just the model.
        def current_label(c):
            if c['field']=='serial_number' and c.get('method') in ('customer_subject','customer_mail') and turns and c.get('message_id')==turns[-1].get('id'):
                return True
            if c['field']!='serial_number' or c.get('method')!='attachment_ocr' or len(inquiry.get('models',[]))!=1:
                return False
            if not turns or c.get('message_id')!=turns[-1].get('id'):
                return False
            clues=sn_device.hints(c['value'],c['message_id'],'attachment_ocr',serial_field=True)
            return bool(clues and sn_device.compatible(inquiry['models'][0],clues[0]['model']))
        # Explicit details of this device remain visible when the semantic model
        # selected only the model/SN, including snapshots saved by older parsers.
        latest=turns[-1].get('id') if turns else None
        cited=set(inquiry.get('source_message_ids',[]))
        models=inquiry.get('models',[])
        def family(name):
            return re.sub(r'(?i)^ikarao\s+','',name.strip()).casefold()
        device={family(name) for name in models}
        direct=set()
        order_sources={mid for mid,field,_ in relevant if field=='order_number'}
        compatible_orders=set()
        receipt_models={}
        for c in candidates:
            if c['field']=='product' and c['method']=='attachment_ocr':
                receipt_models.setdefault(c.get('message_id'),set()).add(family(c['value']))
        for turn in turns:
            mid=turn.get('id')
            if not mid or mid!=latest and mid not in cited and mid not in order_sources:continue
            names={family(canonical(m[0])) for m in MODEL.finditer(clean(turn.get('body','')))}
            if len(device)>1 or len(names)>1 or (device and names and names!=device):continue
            if mid in order_sources:compatible_orders.add(mid)
            if mid==latest or (mid in cited and device and names==device):
                direct.add(mid)
        def same_inquiry(c):
            mid=c.get('message_id')
            if c['field']=='phone':
                return c['method']=='customer_mail' and (mid in span_ids or c.get('contact_role')=='callback')
            if c['field']=='order_number' and c.get('method')=='customer_subject' and mid==latest:
                return True
            # Older selections may cite only the order ID. A channel printed
            # on that exact order label belongs to the same customer evidence.
            if (c.get('explicit_order_channel') and mid in compatible_orders and c['method']=='customer_mail'
                    and (mid,'order_number',c.get('purchase_order')) in relevant):
                return not inquiry.get('sn_conflict')
            return (c['field'] in {'order_number','channel'} and mid in direct
                    and not inquiry.get('sn_conflict') and c.get('method') in {'customer_mail','attachment_ocr'})
        def matches_receipt(c):
            if c.get('method')!='attachment_ocr' or c['field'] not in {'order_number','channel'}:return True
            names=receipt_models.get(c.get('message_id'),set())
            return not names or (len(names)==1 and (not device or names==device))
        candidates=[c for c in candidates if matches_receipt(c) and (
                    (c.get('message_id'),c['field'],c['value']) in relevant or current_label(c) or same_inquiry(c))]
    models=inquiry.get('models',[])
    summary={'product':models[0] if len(models)==1 else ''};sources={'product':inquiry.get('source',{})}
    ambiguous=['product'] if len(models)>1 else []
    presales=bool(span and presales_inquiry(span[-1]))
    prior_manual_sn=None
    owned_support=bool(turns and owned_support_turn(turns[-1]))
    serial_blocked=presales and not owned_support
    turn_by_id={turn.get('id'):turn for turn in turns}
    for key in ('serial_number','channel','order_number','phone'):
        evidence=[c for c in candidates if c['field']==key]
        if key=='serial_number':
            evidence=[c for c in evidence if (not presales or c.get('message_id')==turns[-1].get('id'))
                      and not external_serial_example(turn_by_id.get(c.get('message_id'),{}),c['value'])]
        blocked=serial_blocked if key=='serial_number' else presales
        vals=list(dict.fromkeys(c['value'] for c in evidence)) if key=='phone' or not blocked and len(models)<2 else []
        if key=='phone':
            # Comparisons ignore punctuation; keep the original number for display.
            vals=list({re.sub(r'\D','',v):v for v in vals}.values())
        if key=='serial_number':
            # Current confirmed correction wins. Otherwise different complete
            # identifiers must be reviewed even when they share a model prefix.
            direct_sn=[c for c in evidence if turns and c.get('message_id')==turns[-1].get('id')]
            if vals and any(c.get('device_relation')=='correction' for c in direct_sn):
                vals=[c['value'] for c in direct_sn]
            vals=list(dict.fromkeys(v for v in vals if not sn_device.prefix_only(v)))
            if inquiry.get('sn_conflict') or (len(models)==1 and any(
                    not sn_device.compatible(models[0],h['model']) for v in vals
                    for h in sn_device.hints(v,'','attachment_ocr',serial_field=True))):
                vals=[]
                ambiguous.append(key)
        summary[key]=vals[0] if len(vals)==1 else ''
        if len(vals)==1:sources[key]=next(c for c in reversed(evidence) if c['value']==vals[0])
        if len(vals)>1:ambiguous.append(key)
        source=profile.get('sources',{}).get(key,{})
        if source.get('method')!='manual' or source.get('thread_id')!=view['thread_id']:
            continue
        current=source.get('message_id') and source['message_id']==inquiry.get('latest_message_id')
        manual_value=profile.get('fields',{}).get(key,'')
        if key!='phone' and not current:
            if source.get('inquiry_models')!=models:
                continue
            if key=='serial_number':
                if inquiry.get('sn_manual') is False or inquiry.get('sn_conflict'):
                    continue
                # A correction or clear already accounts for evidence through its own turn.
                manual_idx=next((i for i,t in enumerate(turns) if t.get('id')==source.get('message_id')),-1)
                if manual_idx>=0 and any(_has_device_swap(clean(t.get('body',''))) for t in turns[manual_idx+1:]):
                    continue
                subsequent_ids=({t.get('id') for t in turns[manual_idx+1:]} if manual_idx>=0
                                else ({turns[-1].get('id')} if turns else set()))
                prior_manual_sn=registry_key(manual_value) or None
                if any(c.get('message_id') in subsequent_ids
                       and (manual_value=='' or registry_key(c['value'])!=prior_manual_sn)
                       for c in unfiltered_sn_candidates):
                    continue
        summary[key]=manual_value
        sources[key]=source
        if key in ambiguous:ambiguous.remove(key)
    summary={k:v for k,v in summary.items() if v}
    if not presales:
        from app.image_evidence import supplement
        supplement(view,inquiry,profile,summary,ambiguous,sources)
    if not serial_blocked:
        if 'serial_number' not in ambiguous:
            from app.attachment_sn_verification import observation
            photo, conflict = observation(view,inquiry,profile,turns)
            prior = summary.get('serial_number')
            # A later photo can also be an OCR candidate. Compare it to the staff
            # decision even if that candidate displaced the manual value or clear.
            if photo:
                photo_key=registry_key(photo['value'])
                if (prior and registry_key(prior)!=photo_key) or (prior_manual_sn is not None and prior_manual_sn!=photo_key):
                    conflict=True
            if conflict:
                summary.pop('serial_number',None)
                sources.pop('serial_number',None)
                ambiguous.append('serial_number')
            elif photo and not prior:
                summary['serial_number'] = photo['value']
                sources['serial_number'] = photo
    if 'serial_number' not in summary and 'serial_number' not in ambiguous and not serial_blocked:
        from app.serial_continuity import corroborated
        if carried:=corroborated(view,turns,inquiry,profile,mailbox):
            summary['serial_number']=carried['value']
            sources['serial_number']=carried
    from app import purchase_channels
    if not serial_blocked:
        from app.form_profile import supplement as supplement_form
        supplement_form(view,email,mailbox,inquiry,profile,summary,ambiguous,sources)
    purchase_channels.project(summary,sources,ambiguous,[] if presales else candidates,inquiry,view)
    return (summary,ambiguous,{k:v for k,v in sources.items() if k in summary}) if with_sources else (summary,ambiguous)
