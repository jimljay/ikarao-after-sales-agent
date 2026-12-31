"""Evidence from the store's own support form. Only the background worker may fetch a photo."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
import zlib
from email import policy

from app.email_parser import parse_website_form_submission

_HOST = 'globo.sfo2.cdn.digitaloceanspaces.com'
_PATH = re.compile(r'/files/ikaraoo\.myshopify\.com/[a-zA-Z0-9]{40}\.(png|jpe?g)')
_PHONE = re.compile(r'(?im)^[ \t]*[*-][ \t]*phone[ \t]*:[ \t]*(\+?\d[\d .()-]{5,25}\d)'
                    r'(?:[ \t]*\[tel:(\+?\d[\d .()-]{5,25}\d)\])?[ \t]*$')
_ORDER = re.compile(r'\b(?:\d{3}-\d{7}-\d{7}|IKA\d{3,12})\b', re.I)
_SN_FIELD = re.compile(r'(?im)^[ \t]*[*-][ \t]*(?:send|upload|attach) (?:a )?(?:photo|picture|screenshot)'
                       r' of (?:your |the )?(?:s/?n\b|serial number\b)')
_MAX_BYTES = 8 * 1024 * 1024


def _address(raw):
    try:
        header = policy.default.header_factory('From',raw or '')
        if not header.defects and len(header.addresses)==1:
            return header.addresses[0].addr_spec.casefold()
    except (ValueError,IndexError):
        pass
    return ''


def gateway(turn):
    return (not any(turn.get(k) for k in ('is_support','is_draft','profile_file','truncated','aika_feedback'))
            and turn.get('role') not in ('support','draft') and turn.get('profile_eligible') is not False
            and _address(turn.get('sender') or turn.get('from')) == 'no-reply@powerfulform.com')


def authenticated(archive,thread_id,message_id,email):
    """Require the matching raw Gmail message's own top-level authentication results."""
    with archive.connection() as db:
        row = db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=? AND length(value)<=?',
                         (archive.mailbox,thread_id,8*1024*1024)).fetchone()
    if not row:
        return False
    try:
        decoder = zlib.decompressobj()
        data = decoder.decompress(row[0],16*1024*1024)
        if not decoder.eof:
            return False
        raw = json.loads(data)
        if raw['id']!=thread_id:
            return False
        message, = [m for m in raw['messages'] if m['id']==message_id]
        if set(message.get('labelIds',[])).intersection({'DRAFT','SENT','SPAM','TRASH'}):
            return False
        headers = message['payload']['headers']
        def unique(name):
            value, = [h['value'] for h in headers if h['name'].lower()==name]
            return value
        if _address(unique('from'))!='no-reply@powerfulform.com' or _address(unique('reply-to'))!=email:
            return False
        auth = unique('authentication-results').lower().strip()
        return (auth.startswith('mx.google.com;')
                and bool(re.search(r';\s*dkim=pass\s+header\.i=@powerfulform\.com(?=\s|;|$)',auth))
                and bool(re.search(r';\s*dmarc=pass\b[^;]*\bheader\.from=powerfulform\.com(?=\s|;|$)',auth)))
    except (ValueError,KeyError,TypeError,AttributeError,zlib.error,RecursionError):
        return False


def phone(turn):
    if not gateway(turn):
        return ''
    body = (turn.get('body') or '').replace('\r','')
    # The form renderer emits a bullet followed by a repeated tel: target.
    # Free text in the problem description is not another structured phone field.
    header = re.split(r'(?im)^[ \t]*[*-]?[ \t]*description of problem[ \t]*:',body,1)[0]
    matches = _PHONE.findall(header)
    customer = parse_website_form_submission(header).get('customer_email')
    if (len(matches)!=1 or not customer or _address(turn.get('reply_to'))!=customer
            or len(re.findall(r'(?im)^[ \t*-]*email\s*:',body))!=1):
        return ''
    value, target = matches[0]
    digits = re.sub(r'\D','',value)
    if _ORDER.fullmatch(value) or not 7<=len(digits)<=15 or target and re.sub(r'\D','',target)!=digits:
        return ''
    return value


def model(turn):
    if not gateway(turn):
        return ''
    from app.customer_inquiry import MODEL, catalog_model, clean, _has_device_swap
    from app.sn_device import multiple_devices
    body = turn.get('body') or ''
    form = parse_website_form_submission(body)
    selected = catalog_model(form.get('product_model',''))
    if (not selected or not form.get('customer_email') or _has_device_swap(clean(body)) or multiple_devices(clean(body))
            or _address(turn.get('reply_to'))!=form['customer_email']
            or len(re.findall(r'(?im)^[ \t*-]*select +product +model\s*:',body))!=1):
        return ''
    names = {catalog_model(m[0]).casefold() for m in MODEL.finditer(clean(body))}
    return selected if names == {selected.casefold()} else ''


def fallback(inquiry,turn):
    """Use a single explicit model field only when semantic resolution left a gap."""
    if (inquiry.get('manual') or inquiry.get('models') or inquiry.get('sn_conflict')
            or not turn.get('id') or turn['id']!=inquiry.get('latest_message_id')
            or inquiry.get('resolution_status') not in ('failed','unconfigured',None)):
        return inquiry
    name = model(turn)
    if not name:
        return inquiry
    return {**inquiry,'models':[name],'status':'identified',
            'source':{'method':'current_customer_message','message_id':turn['id']}}


def target(view,email,mailbox):
    """Return an opaque evidence key and a fixed-origin path, never a general URL."""
    turns = view.get('turns',[])
    if not turns or not view.get('thread_id') or not email or not mailbox:
        return None
    turn = turns[-1]
    if not turn.get('id') or not gateway(turn) or turn.get('attachments'):
        return None
    from app.customer_history import identity
    body = (turn.get('body') or '').replace('\r','')
    form = parse_website_form_submission(body)
    order = form.get('order_number','').upper()
    if (not _ORDER.fullmatch(order) or {v.upper() for v in _ORDER.findall(body)}!={order}
            or not model(turn) or form.get('customer_email')!=email
            or identity({'turns':[turn]},mailbox)!=email
            or len(re.findall(r'(?im)^[ \t*-]*email\s*:',body))!=1):
        return None
    if len(re.findall(r'(?im)^[ \t*-]*order +number\s*:',body))!=1:
        return None
    markers = list(_SN_FIELD.finditer(body))
    if len(markers)!=1:
        return None
    block = re.split(r'(?m)^[ \t]*[*-]',body[markers[0].end():],1)[0]
    if len(block)>1024:
        return None
    lines = [s.strip() for s in block.splitlines() if '://' in s]
    if len(lines)!=1 or len(block.splitlines())>8:
        return None
    url = lines[0]
    if url.startswith('[') and url.endswith(']'):
        url = url[1:-1]
    prefix = 'https://' + _HOST
    path = url[len(prefix):]
    if not url.startswith(prefix) or not _PATH.fullmatch(path):
        return None
    scope = [mailbox,email,view['thread_id'],turn['id'],order,body]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest(),path,order


def download(path):
    match = _PATH.fullmatch(path)
    if not match:
        raise ValueError('invalid form image path')
    mime = 'image/png' if match[1]=='png' else 'image/jpeg'
    signature = b'\x89PNG\r\n\x1a\n' if mime=='image/png' else b'\xff\xd8\xff'
    # A fresh direct TLS connection has no credentials, cookies, proxy or redirect handler.
    client = http.client.HTTPSConnection(_HOST,timeout=5)
    try:
        client.request('GET',path,headers={'Accept':mime,'Accept-Encoding':'identity'})
        response = client.getresponse()
        if response.status in (408,429) or 500<=response.status<600:
            raise OSError('form image temporarily unavailable')
        length = response.getheader('Content-Length')
        if (response.status!=200 or response.headers.get_content_type()!=mime
                or response.getheader('Content-Encoding','identity')!='identity'
                or length is not None and not 0<int(length)<=_MAX_BYTES):
            raise ValueError('unusable form image')
        deadline = time.monotonic()+10
        data = bytearray()
        while len(data)<=_MAX_BYTES and time.monotonic()<deadline:
            chunk = response.read1(65536)
            if not chunk:
                if (not data.startswith(signature) or response.length not in (None,0)
                        or length is not None and len(data)!=int(length)):
                    raise ValueError('invalid form image')
                return bytes(data),mime
            data.extend(chunk)
        raise ValueError('form image budget exceeded')
    finally:
        client.close()


def verified_serial(row,expected,order=None,email=None):
    from app import image_evidence, sn_device
    if (row.get('kind')!='image' or row.get('status')!='read' or row.get('pages',1)!=1
            or row.get('serial_conflict') or row.get('barcode_conflict')
            or row.get('unverified_code128') or image_evidence.INSTRUCTION.search(row.get('text',''))):
        return ''
    if order and any(number.upper()!=order for number in _ORDER.findall(row.get('text',''))):
        return ''
    if email and any(address.casefold()!=email for address in re.findall(r'[\w.+-]+@[\w.-]+\.\w+',row.get('text',''))):
        return ''
    from app.customer_inquiry import MODEL, catalog_model
    if any(catalog_model(m[0])!=expected for m in MODEL.finditer(row.get('text',''))):
        return ''
    evidence = image_evidence.local(row)['image_evidence']
    found = {f['value'] for f in evidence['facts'] if f['field']=='serial_number'}
    if len(found)!=1 or any(f['field'] in ('serial_number','serial_transcription') for f in evidence['candidates']):
        return ''
    serial = found.pop()
    hints = sn_device.hints(serial,'','attachment_ocr',serial_field=True)
    if not sn_device._SHIPPED_SERIAL.fullmatch(serial) or len(hints)!=1 or not sn_device.compatible(expected,hints[0]['model']):
        return ''
    return serial


def _safe(inquiry, profile, order, name):
    from app.customer_inquiry import catalog_model
    if (not name or inquiry.get('status')=='comparison' or inquiry.get('sn_conflict') or inquiry.get('sn_manual') or inquiry.get('manual')
            or inquiry.get('sn_hints') or inquiry.get('models')!=[name]
            or profile.get('fields',{}).get('serial_number')
            or profile.get('fields',{}).get('order_number') not in (None,'',order)
            or 'order_number' in profile.get('locked_fields',[]) and profile.get('fields',{}).get('order_number')!=order
            or 'serial_number' in profile.get('locked_fields',[])
            or profile.get('sources',{}).get('serial_number',{}).get('method')=='manual'
            or order in profile.get('deleted_orders',[])):
        return False
    matches = [p for p in profile.get('purchases',[]) if p.get('order_number')==order]
    return len(matches)==1 and not matches[0].get('serial_number') and (
        'serial_number' not in matches[0].get('locked_fields',[])
        and not {'serial_number','order_number','product'}.intersection(matches[0].get('ambiguous_fields',[]))
        and matches[0].get('sources',{}).get('serial_number',{}).get('method')!='manual'
        and catalog_model(matches[0].get('product',''))==name)


def supplement(view,email,mailbox,inquiry,profile,summary,ambiguous,sources):
    evidence = inquiry.get('form_sn_evidence',{})
    if (evidence.get('status')!='verified' or summary.get('serial_number')
            or inquiry.get('email',email)!=email or inquiry.get('thread_id',view['thread_id'])!=view['thread_id']
            or 'serial_number' in ambiguous or 'order_number' in ambiguous):
        return
    item = target(view,email,mailbox)
    if not item or item[0]!=evidence.get('scope') or item[2]!=summary.get('order_number'):
        return
    last = view['turns'][-1]
    if inquiry.get('latest_message_id')!=last['id'] or not _safe(inquiry,profile,item[2],model(last)):
        return
    summary['serial_number'] = evidence['serial']
    sources['serial_number'] = dict(method='attachment_ocr',reading_status='read',reading_reliability='high_confidence_ocr',
        attachment='官网表单 SN 图片',message_id=last['id'],thread_id=view['thread_id'],value=evidence['serial'])


def refresh(archive,profiles,thread_id,message_id,*,apply=False,expected_order=None,guard=None):
    """Explicit single-message operation. Preview is read-only and never downloads."""
    from app import customer_inquiry, customer_profiles, document_reading
    from app.customer_history import identity
    if not thread_id or not message_id or archive.mailbox!=profiles.mailbox:
        return 'out_of_scope'
    box=archive.mailbox

    def current():
        if guard:
            guard()
        view=archive.get(thread_id,include_state=True)
        if (not view or view.get('thread_id')!=thread_id or view.get('reply_state')!='pending'
                or view.get('latest_customer_message_id')!=message_id or not view.get('turns')
                or view['turns'][-1].get('id')!=message_id or not gateway(view['turns'][-1])):
            return None
        return view

    view=current()
    if not view:
        return 'out_of_scope'
    email=identity(view,box)
    item=target(view,email,box)
    if not item or expected_order is not None and item[2]!=expected_order.upper():
        return 'out_of_scope'
    scope,path,order=item
    if not authenticated(archive,thread_id,message_id,email):
        return 'unauthenticated'
    if not apply:
        return 'eligible'
    if guard:
        guard()
    turn=view['turns'][-1]
    selected=model(turn)
    profile=profiles.customer(email)
    # Mail ingestion handles new records. For older records, submit only gaps from this
    # specific message, without re-ingesting name/language or changing a staff decision.
    purchases=[p for p in profile['purchases'] if p.get('order_number')==order]
    if len(purchases)>1 or order in profile.get('deleted_orders',[]):
        return 'protected'
    from app.profile_records import manual
    purchase=purchases[0] if purchases else {}
    gaps={}
    if not purchase:
        gaps['order_number']=order
    if not purchase.get('product') and not manual(purchase,'product'):
        gaps['product']=selected
    if not profile['fields'].get('phone') and not manual(profile,'phone') and (number:=phone(turn)):
        gaps['phone']=number
    if gaps:
        candidates=[dict(thread_id=thread_id,message_id=message_id,date=turn.get('date',''),
                         purchase_order=order,field=key,value=value,status='自动识别',
                         method='customer_mail' if key=='phone' else 'website_form') for key,value in gaps.items()]
        customer_profiles.merge_customer(profiles,email,candidates,thread_id)
        profile=profiles.customer(email)
    inquiry=customer_inquiry.ensure(profiles,view,email)
    if inquiry.get('latest_message_id')!=message_id or not _safe(inquiry,profile,order,selected):
        return 'protected'
    saved=inquiry.get('form_sn_evidence',{})
    if saved.get('scope')==scope:
        if saved['status'] in ('verified','uncertain'):
            return saved['status']
        if saved.get('retry_after',0)>time.time():
            return 'pending'

    # A printed number already present in another source, an explicit clear, or a
    # disputed order must never be displaced by a later image.
    summary,ambiguous=customer_inquiry.product_summary(view,email,inquiry,profile,box)
    if (summary.get('order_number')!=order or summary.get('serial_number')
            or {'serial_number','order_number','product'}.intersection(ambiguous)):
        return 'protected'

    def save(revision,record):
        with profiles.db() as db:
            updated=db.execute("""UPDATE customer_inquiries SET value=json_set(value,'$.form_sn_evidence',json(?)),
                revision=revision+1 WHERE mailbox=? AND thread_id=? AND email=? AND revision=?
                AND json_extract(value,'$.latest_message_id')=?""",
                (json.dumps(record),box,thread_id,email,revision,message_id))
            return updated.rowcount==1

    rev=inquiry['revision']
    latest=current()
    if not latest or target(latest,email,box)!=item:
        return 'changed'
    if not save(rev,dict(scope=scope,status='pending',retry_after=time.time()+120)):
        return 'changed'
    try:
        data,mime=download(path)
        row=document_reading.read_document(data,'sn.'+path.rsplit('.',1)[1],mime,single_image=True)
        serial=verified_serial(row,selected,order,email)
        result={'scope':scope,'status':'verified' if serial else 'uncertain'}
        if serial:
            result.update(serial=serial,image_hash=hashlib.sha256(data).hexdigest())
    except (OSError,http.client.HTTPException):
        result=dict(scope=scope,status='retry',retry_after=time.time()+45)
    except ValueError:
        # A rejected CDN response or unreadable image will not improve on every poll.
        result=dict(scope=scope,status='uncertain')
    # Do not bind a late download to a replaced message, mailbox, customer or staff edit.
    now=current()
    if (not now or target(now,email,box)!=item or not authenticated(archive,thread_id,message_id,email)
            or not _safe(inquiry,profiles.customer(email),order,selected)
            or not save(rev+1,result)):
        return 'changed'
    return result['status']
