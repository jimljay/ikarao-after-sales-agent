"""Source-bound fields for a single authorized Zoom call. Never creates contacts or actions."""
import re
from collections import defaultdict

from app import sn_device
from app.customer_inquiry import catalog_model, models_in
from app.profile_evidence import augment
from app.workbench_features import extract_candidates

FIELDS = {'product','serial_number','order_number','channel','phone','callback_phone','email'}
EMAIL = re.compile(
    r"(?<![a-zA-Z0-9_@.+-])[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?![a-z0-9_@-])",re.I | re.ASCII)
PHONE = re.compile(r'\+?\d[\d ().-]{5,22}\d')
STAFF = re.compile(r'(?i)^\s*(?:support|agent|representative|operator|客服|坐席)(?:\s+\d+)?\s*[:：]')
HOTLINE = re.compile(r'(?i)\b(?:hotline|support (?:line|number|email)|our (?:number|email)|call us|service desk|extension)\b|分机|客服热线')
UNCERTAIN = re.compile(r"(?i)\b(?:partial|incomplete|first (?:few|digits)|not sure|might be|for example|sample (?:serial|number))\b|不完整|前几位|不确定|举例")
SPOKEN = re.compile(r'(?i)^\s+(?:[0-9]|dash\b|hyphen\b|zero\b|one\b|two\b|three\b|four\b|five\b|six\b|seven\b|eight\b|nine\b)')


def phone(value):
    if not isinstance(value,str) or not PHONE.fullmatch(value.strip()):
        return ''
    digits = re.sub(r'\D','',value)
    return value.strip() if 7 <= len(digits) <= 15 else ''


def number_key(value):
    digits = re.sub(r'\D','',value)
    return digits[1:] if len(digits)==11 and digits.startswith('1') else digits


def usable_serial(value):
    return isinstance(value,str) and bool(sn_device.BARE_SERIAL.fullmatch(value))


def email_facts(text, method, source_id, *, role='customer', own=()):
    """Preserve the literal spelling, even when ownership cannot be assigned."""
    from app.mail_display import split_quoted_content
    own={value.casefold() for value in own if value}
    text=text or ''
    _,quoted = split_quoted_content(text)
    boundary=len(text)-len(quoted)
    position=0
    result=[]
    for line in (text or '').splitlines(keepends=True):
        origin=role
        if position>=boundary or line.lstrip().startswith('>'):
            origin='quoted'
        position+=len(line)
        staff_line=bool(STAFF.match(line))
        previous=0
        for hit in EMAIL.finditer(line):
            value=hit.group()
            context=re.split(r'[;；。!?]',line[previous:hit.start()])[-1]
            previous=hit.end()
            kind=origin
            if re.search(r'(?i)\b(?:merchant|seller|carrier|vendor|supplier)\b|商家邮箱',context):
                kind='third_party'
            if (staff_line or HOTLINE.search(context) or value.casefold() in own
                    or value.casefold().endswith('@ikarao.com')):
                kind='staff'
            result.append(dict(field='email',value=value,method=method,source_id=source_id,role=kind))
    return result


def email_candidates(facts):
    found={}
    for row in facts:
        if row['field']!='email':
            continue
        item=found.setdefault(row['value'].casefold(),{'value':row['value'],'sources':[]})
        source={k:v for k,v in row.items() if k not in ('value','field')}
        if source not in item['sources']:
            item['sources'].append(source)
    return list(found.values())


def extract(text, method, source_id, excluded=()):
    """Return field evidence only, never the transcript, message body, or an inferred identity."""
    from app.email_parser import customer_evidence_body
    facts = []
    if not isinstance(text,str):
        return facts
    facts.extend(email_facts(text,method,source_id))
    for line in customer_evidence_body(text).partition('[Customer-provided forwarded receipt;')[0].splitlines():
        if re.match(r'(?i)^\s*(?:--\s*$|best regards|kind regards|sincerely|sent from my)',line):
            break
        if not line.strip() or line.lstrip().startswith('>') or STAFF.match(line):
            continue
        turn = {'id':source_id,'body':line}
        rows = extract_candidates({'thread_id':source_id,'turns':[turn]})
        augment(rows,[turn],source_id,method,{})
        def add(field,value):
            entry = {'field':field,'value':value,'method':method,'source_id':source_id}
            if value and entry not in facts:
                facts.append(entry)
        for model in models_in(line):
            add('product',catalog_model(model))
        for row in rows:
            key,value = row['field'],row['value']
            if key=='serial_number':
                if not usable_serial(value) or UNCERTAIN.search(line) or SPOKEN.search(line.partition(value)[2]):
                    continue
            elif key=='phone':
                if HOTLINE.search(line) or not phone(value) or number_key(value) in excluded:
                    continue
                if row.get('contact_role')=='callback' or re.search(r'(?i)call me|call back|callback|回电|回拨',line):
                    key='callback_phone'
                elif method=='zoom_transcript' and not re.search(r'(?i)\bmy (?:cell|mobile|phone)|我的电话',line):
                    continue
            elif key not in ('channel','order_number'):
                continue
            add(key,value)
    return facts


def summarize(facts, manual):
    groups=defaultdict(dict)
    disputed=set()
    from app.company_device_lookup import registry_key
    staff_addresses={fact['value'].casefold() for fact in facts if fact['field']=='email' and fact.get('role')=='staff'}
    for fact in facts:
        key,value=fact['field'],fact['value']
        if fact.get('conflict'):
            disputed.add(key)
            continue
        if key=='email' and (fact.get('role')!='customer' or value.casefold() in staff_addresses):
            continue
        norm = number_key(value) if key in ('phone','callback_phone') else registry_key(value) if key=='serial_number' else value.casefold()
        groups[key].setdefault(norm,fact)
    fields,sources,ambiguous={},{},[]
    for key in sorted(FIELDS):
        if key in manual:
            if manual[key]:
                fields[key]=manual[key]
            sources[key]={'method':'manual'}
        elif key in disputed:
            ambiguous.append(key)
        elif len(groups[key])==1:
            row=next(iter(groups[key].values()))
            fields[key]=row['value']
            sources[key]={k:v for k,v in row.items() if k not in ('field','value')}
        elif groups[key]:
            ambiguous.append(key)
    if 'serial_number' in fields and 'serial_number' not in manual:
        hints=sn_device.hints(fields['serial_number'],'','',serial_field=True)
        if ('product' in ambiguous or hints and fields.get('product') and
                not sn_device.compatible(fields['product'],hints[0]['model'])):
            fields.pop('serial_number');sources.pop('serial_number');ambiguous.append('serial_number')
    if 'product' not in manual and 'product' not in fields and 'product' not in ambiguous and fields.get('serial_number'):
        hints=sn_device.hints(fields['serial_number'],'','',serial_field=True)
        if len(hints)==1:
            fields['product']=hints[0]['model']
            sources['product']={**sources['serial_number'],'derived_from':'serial_number'}
    return fields,sources,ambiguous
