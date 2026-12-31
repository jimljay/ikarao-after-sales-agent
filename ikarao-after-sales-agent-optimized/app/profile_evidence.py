"""Use the packaged Ikarao evidence template on identity-scoped customer mail."""
from importlib import import_module
import re

from app.email_parser import is_website_support_form

template = import_module("skills.ikarao-evidence-extraction.scripts.extract")
_ORDER = re.compile(r"(?:IKA\d{3,12}|\d{3}-\d{7}-\d{7})", re.I)
_NOT_CONTACT = re.compile(
    r"\b(?:can't|cannot|unable to|do not|don't|never|not my|recipient|carrier|seller|merchant|forwarded)\b"
    r"|请勿|不要|不能|无法|不是|收件人|承运商|商家", re.I)


def augment(candidates, turns, thread_id, mailbox, headers):
    """Only promote supported order identifiers and explicitly authored callback numbers.

    Callers bind customer identity and eligible subjects before entry. Form and
    attachment evidence use their dedicated identity and reliability checks.
    """
    from app.customer_inquiry import clean
    if not mailbox or not thread_id:
        return
    seen = {(c.get('message_id'), c['field'], c['value'].casefold()) for c in candidates}
    for turn in turns:
        mid = turn.get('id')
        if not mid or turn.get('profile_file') or not isinstance(mid, str):
            continue
        if is_website_support_form({'from':turn.get('sender') or turn.get('from',''), 'subject':turn.get('subject','')}):
            from app.form_profile import phone
            value = phone(turn)
            if value and (mid,'phone',value.casefold()) not in seen:
                candidates.append(dict(message_id=mid,thread_id=thread_id,field='phone',value=value,
                                       date=turn.get('date',''),method='customer_mail',status='自动识别'))
            continue
        scope = {'mailbox':mailbox, 'thread':thread_id, 'message':mid}
        body = clean(turn.get('body'))
        title = headers.get(mid) or ''
        sources = []
        for entity, kind, text in [('customer','body',body), ('order','body',body), ('order','subject',title)]:
            if text:
                sources.append({**scope, 'id':entity+'/'+kind, 'entity':entity, 'kind':kind,
                                'bound':True, 'role':'customer', 'text':text,
                                'order_subject_eligible':bool(title)})
        if not sources:
            continue
        result = template.extract({'scope':scope, 'entities':{'customer':'customer','order':'order'}, 'sources':sources})
        for entity in result['entities']:
            phone = entity['type']=='customer'
            key = 'phone' if phone else 'order_number'
            field = entity['fields']['customer_phone' if phone else 'order_number']
            for e in field['evidence']:
                text = title if e['kind']=='subject' else body
                value = e['value']
                line = text[text.rfind('\n',0,e['start'])+1:e['start']]
                if phone:
                    # "my number" could also refer to a ticket, order or serial.
                    if _NOT_CONTACT.search(line) or not re.search(r'\b(?:phone|callback|call)\b|电话|回电',line,re.I):
                        continue
                    if _ORDER.fullmatch(value) or any(ch in '\r\n' for ch in value):
                        continue
                elif not _ORDER.fullmatch(value):
                    continue
                identity = (mid,key,value.casefold())
                if identity in seen:
                    continue
                seen.add(identity)
                candidates.append({'message_id':mid,'thread_id':thread_id,'field':key,
                    'date':turn.get('date',''), 'value':value if phone else value.upper(),
                    'method':'customer_subject' if e['kind']=='subject' else 'customer_mail',
                    'status':'自动识别', 'evidence_template':result['version'],
                    **({'contact_role':'callback'} if phone else {'purchase_order':value.upper()})})
