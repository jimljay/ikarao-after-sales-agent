"""Gmail operations used exclusively by the authenticated human review UI.

The automatic Agent never calls these functions. Only an explicitly confirmed
HTTP request may reach send_draft, which sends an existing Gmail draft once.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import uuid
import base64
import hashlib
import html
import re
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses

from app.email_parser import html_to_plain_text, extract_email_address
from app.reply_quality import review_quality
from app.mail_display import DEFAULT_SIGNOFF, with_display_fields, without_managed_block


send_boundary = ContextVar("send_boundary", default=None)


class ReviewConflict(ValueError):
    pass


def _decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))


def _revision(draft: dict) -> str:
    message = draft.get('message') or {}
    value = '\0'.join([draft['id'], message.get('id', ''), message.get('raw', '')])
    return hashlib.sha256(value.encode()).hexdigest()


def checked_message(raw):
    message=BytesParser(policy=policy.default).parsebytes(_decode(raw))
    if any(k.lower().startswith('resent-') for k in message.keys()):
        raise ReviewConflict('转寄收件人不明确，请在 Gmail 核对。')
    for key in ('To','Cc','Bcc','From','Subject','Sender','Reply-To','In-Reply-To'):
        fields=message.get_all(key,[])
        if len(fields)>1:
            raise ReviewConflict('邮件有重复地址或主题栏，请在 Gmail 核对。')
        if fields and key in ('To','Cc','Bcc','From','Sender'):
            field=fields[0]
            if field.defects or (str(field).strip() and not field.addresses) or any(
                    not a.username or not a.domain for a in field.addresses):
                raise ReviewConflict('邮件地址存在歧义，请在 Gmail 核对。')
    return message


def _parse(draft: dict):
    return checked_message(draft['message']['raw'])


def confirmed_rejection(exc):
    # Limit recovery to structured validation/policy rejections from drafts.send.
    from googleapiclient.errors import HttpError
    import json
    if not isinstance(exc,HttpError) or exc.resp.status not in (400,403):return False
    try:
        error=json.loads(exc.content)['error']
        if error.get('code')!=exc.resp.status:return False
        reasons={e.get('reason') for e in error.get('errors',[])}
        if exc.resp.status==400:
            return error.get('status')=='INVALID_ARGUMENT' or reasons=={'invalidArgument'}
        return bool(reasons) and reasons<={'insufficientPermissions','domainPolicy'}
    except (KeyError,TypeError,ValueError,AttributeError):
        return False


def set_plain_body(part, body):
    # The string content handler appends a newline, which would be a new
    # editable character each time a draft without quoted history is reopened.
    part.set_content(body.encode('utf-8'), maintype='text', subtype='plain', cte='base64',
                     params={'charset':'utf-8'})


def _text(message) -> str:
    part = message.get_body(preferencelist=('plain', 'html')) if message.is_multipart() else message
    if not part or part.get_content_maintype() != 'text':
        return ''
    try:
        value = part.get_content()
    except (LookupError, UnicodeError):
        value = (part.get_payload(decode=True) or b'').decode('utf-8', errors='replace')
    return html_to_plain_text(value) if part.get_content_subtype() == 'html' else str(value)


def _attachments(message) -> list[dict]:
    return [{'filename': part.get_filename() or '未命名附件', 'mime_type': part.get_content_type(),
             'size':len(part.get_payload(decode=True) or b''),'managed_id':str(part.get('X-Ikarao-Upload-ID',''))}
            for part in message.walk()
            if part.get_content_disposition() == 'attachment' or part.get_filename()]


def _raw(client, draft_id: str) -> dict:
    return client.service.users().drafts().get(userId='me', id=draft_id, format='raw').execute()


def _conversation(client, thread_id: str) -> dict:
    thread = client.service.users().threads().get(userId='me', id=thread_id, format='full').execute()
    return conversation_from_raw(client, thread)


def _non_draft_messages(thread: dict) -> list[dict]:
    return [m for m in thread.get('messages', []) if 'DRAFT' not in m.get('labelIds', [])]


def _thread_revision(messages: list[dict]) -> str:
    return hashlib.sha256('\0'.join(m['id'] for m in messages).encode()).hexdigest()


def _headers(payload: dict) -> dict:
    return {h['name'].lower(): h['value'] for h in payload.get('headers', [])}


@contextmanager
def _draft_thread_errors():
    # A missing parent must never authorize replacing a known Gmail draft.
    try:
        yield
    except Exception as exc:
        if getattr(getattr(exc, 'resp', None), 'status', None) == 404:
            raise ReviewConflict('草稿仍在，但暂时无法核对所属会话，未创建新草稿。') from None
        raise


def _thread_revision_light(client, thread_id: str) -> dict:
    with _draft_thread_errors():
        thread = client.service.users().threads().get(
            userId='me', id=thread_id, format='metadata', metadataHeaders=['Message-ID'],
            fields='messages(id,labelIds,payload(headers))',
        ).execute()
    messages = _non_draft_messages(thread)
    latest = _headers(messages[-1].get('payload') or {}) if messages else {}
    return {'thread_revision': _thread_revision(messages), 'latest_rfc_id': latest.get('message-id', ''),
            'thread_has_messages': bool(messages), 'turns': []}


def conversation_from_raw(client, thread: dict, truncate: bool = True) -> dict:
    messages = _non_draft_messages(thread)
    turns = []
    latest_rfc_id = ''
    for message in messages:
        payload = message.get('payload') or {}
        headers = _headers(payload)
        body, _ = client._parse_parts(message['id'], payload, collect_media=False)
        latest_rfc_id = headers.get('message-id', '')
        from app.review_attachments import file_parts
        file_metadata=[{'filename':p['filename'],'mime_type':p.get('mimeType',''),
                        'size':(p.get('body') or {}).get('size',0)} for p in file_parts(payload)]
        from app.email_parser import parse_aika_feedback, should_skip_message
        labels=set(message.get('labelIds',[]))
        mailbox=getattr(client,'support_email','')
        aika = parse_aika_feedback(headers, body, mailbox)
        excluded = {'SPAM', 'TRASH'} if aika else {'SPAM', 'TRASH', 'SENT'}
        turns.append({'id': message['id'], 'attachments': file_metadata,
                      'sender': aika.get('customer_email') or headers.get('from', ''),
                      **({'aika_feedback': True} if aika else {}),
                      'human_reply':bool(aika) or headers.get('auto-submitted','no').lower() in ('','no'),
                      'profile_eligible':not labels.intersection(excluded) and (bool(aika) or not should_skip_message(headers,mailbox)[0]),
                      'to':headers.get('to',''),'delivered_to':headers.get('delivered-to',''),
                      'reply_to':aika.get('customer_email') or headers.get('reply-to',''), 'date': headers.get('date', ''), 'subject': headers.get('subject', ''),
                      'body': body[:100000] if truncate else body, 'truncated': truncate and len(body) > 100000,
                      'received_ms': int(message.get('internalDate') or 0),
                      'is_support': not aika and ('SENT' in labels or
                          extract_email_address(headers.get('from','')) == mailbox)})
    return with_display_fields({'turns': turns, 'thread_revision': _thread_revision(messages),
                                'latest_rfc_id': latest_rfc_id})


def list_drafts(client, page_token: str = '') -> dict:
    response = client.service.users().drafts().list(userId='me', maxResults=20,
                                                  pageToken=page_token or None).execute()
    label_names = {item['id']: item['name'] for item in client.service.users().labels().list(userId='me').execute().get('labels', [])}
    canonical = {v: k for k, v in client.label_map.items()}
    items = response.get('drafts', [])
    # One HTTP batch instead of 20 sequential round trips. Use the same
    # authorized transport in this serialized Gmail call (httplib2 is not
    # thread safe); do not share it across a thread pool.
    messages, errors = {}, []
    def received(request_id, result, exception):
        if exception:
            # A draft can be deleted while its list page is loading.
            if getattr(getattr(exception, 'resp', None), 'status', None) != 404:
                errors.append(exception)
        else:
            messages[request_id] = result
    from app.gmail_batch import read_many
    def request(item):
        return client.service.users().messages().get(
            userId='me', id=item['message']['id'], format='metadata',
            metadataHeaders=['To', 'Cc', 'Subject', 'Date', 'X-Ikarao-Draft-Source'],
            fields='id,threadId,snippet,labelIds,payload(headers)',
        )
    read_many(client,items,request,received)
    if errors:
        raise errors[0]
    rows = []
    for item in items:
        msg = messages.get(item['id'])
        if not msg:
            continue
        headers = {h['name'].lower(): h['value'] for h in msg.get('payload', {}).get('headers', [])}
        rows.append({'id': item['id'], 'thread_id': msg.get('threadId', ''),
                     'created_by_agent': headers.get('x-ikarao-draft-source') == 'agent-v1',
                     'subject': headers.get('subject', '（无主题）'), 'to': headers.get('to', ''),
                     'cc': headers.get('cc', ''), 'snippet': html.unescape(msg.get('snippet', '')),
                     'labels': [canonical.get(label_names.get(lid, lid), label_names.get(lid, lid)) for lid in msg.get('labelIds', [])]})
    return {'drafts': rows, 'next_page_token': response.get('nextPageToken', '')}


def read_draft_bundle(client, draft_id: str) -> dict:
    raw = _raw(client, draft_id)
    return {'view': read_draft(client, draft_id, raw_draft=raw), 'raw_draft': raw}


def read_draft(client, draft_id: str, raw_draft=None, light_thread=False) -> dict:
    draft = _raw(client, draft_id) if raw_draft is None else raw_draft
    message = _parse(draft)
    if light_thread:
        conversation = _thread_revision_light(client, draft['message']['threadId'])
    else:
        with _draft_thread_errors():
            conversation = _conversation(client, draft['message']['threadId'])
    parent = str(message.get('In-Reply-To', '')).strip()
    stale = bool(parent and conversation['latest_rfc_id'] != parent)
    draft_source = str(message.get('X-Ikarao-Draft-Source', ''))
    new_mail = draft_source == 'new-mail-v1' and not parent
    view = {'new_mail':new_mail,'outgoing_channel':str(message.get('X-Ikarao-Channel','')),
            'from_address':str(message.get('From','')),
            'id': draft_id, 'thread_id': draft['message']['threadId'], 'revision': _revision(draft),
            'created_by_agent': draft_source == 'agent-v1',
            'body_version':str(message.get('X-Ikarao-Editable-Body','')),
            'editable_body': str(message.get('X-Ikarao-Editable-Body','')) in ('v1','v2'),
            'manual_supplement':draft_source in {'human-supplement-v1','human-reply-v1'},
            'manual_reply':draft_source == 'human-reply-v1',
            'attachments_processed':str(message.get('X-Ikarao-Attachment-Processing',''))=='complete-v1',
            'to': str(message.get('To', '')), 'cc': str(message.get('Cc', '')),
            'bcc': str(message.get('Bcc', '')), 'subject': str(message.get('Subject', '')),
            'body': _text(message), 'attachments': _attachments(message),
            'parent_rfc_id':parent,'stale': stale, 'thread_revision': conversation['thread_revision'],
            'turns': conversation['turns']}
    if light_thread:
        view['thread_has_messages'] = conversation['thread_has_messages']
    size=str(message.get('X-Ikarao-Quote-Length',''))
    if (view['editable_body'] and re.fullmatch(r'[0-9]{1,6}',size) and
            str(message.get('X-Ikarao-Body-Hash','')).strip()==hashlib.sha256(view['body'].encode()).hexdigest()):
        view['quote_chars']=int(size)
    view = with_display_fields({**view, **review_quality(view)})
    # Managed footer is visible separately, never editable as a second signature.
    try:
        footer = _decode(str(message.get('X-Ikarao-Managed-Footer', ''))).decode()
    except (ValueError, UnicodeError):
        footer = ''
    if footer:
        view['reply_body']=without_managed_block(view.get('reply_body',''),footer,editable=view['editable_body'])
    view['managed_footer'] = footer
    view['managed_upload_ids'] = str(message.get('X-Ikarao-Uploads','')).split(',') if message.get('X-Ikarao-Uploads') else []
    view['tracking_enabled'] = bool(message.get('X-Ikarao-Tracking'))
    view['composer_saved'] = bool(message.get('X-Ikarao-Composer'))
    try:view['saved_signature']=_decode(str(message.get('X-Ikarao-Signature',''))).decode()
    except (ValueError,UnicodeError):view['saved_signature']=''
    if 'quote_chars' in view and 'X-Ikarao-Signature' in message:
        view['managed_signature']=view.get('saved_signature','')
    return view


def create_mail(client,headers,body,signature,channel):
    from email.message import EmailMessage
    message=EmailMessage()
    from app.mailboxes import sender
    message['From']=sender(client)
    for key in ('to','cc','bcc','subject'):
        if headers.get(key):message[key.title()]=headers[key]
    message['X-Ikarao-Draft-Source']='new-mail-v1'
    message['X-Ikarao-Channel']=channel
    message['X-Ikarao-Composer']='v1'
    message['X-Ikarao-Editable-Body']='v2'
    message['X-Ikarao-Quote-Length']='0'
    message['X-Ikarao-Body-Hash']=hashlib.sha256(body.encode()).hexdigest()
    if signature:message['X-Ikarao-Signature']=base64.urlsafe_b64encode(signature.encode()).decode()
    set_plain_body(message,body)
    raw=base64.urlsafe_b64encode(message.as_bytes()).decode()
    from app.mailboxes import recheck
    recheck()
    return client.service.users().drafts().create(userId='me',body={'message':{'raw':raw}}).execute()['id']


def render_draft(client, draft_id: str, revision: str, body: str, options: dict | None = None,
                 raw_draft=None) -> dict:
    """Build MIME without mutating Gmail; shared by Save and final human Send."""
    draft = _raw(client, draft_id) if raw_draft is None else raw_draft
    if _revision(draft) != revision:
        raise ReviewConflict('草稿已在其他页面修改，请重新载入后再编辑。')
    message = _parse(draft)
    from app.mailboxes import current, sender
    if current.get():
        from app.workbench_channels import official
        if len(message.get_all('From',[]))>1 or not official({'from_address':str(message.get('From',''))}):
            raise ReviewConflict('原草稿发件邮箱不匹配。')
        del message['From']
        message['From']=sender(client)
    if message.get_content_type() in ('multipart/signed', 'multipart/encrypted'):
        raise ReviewConflict('签名或加密邮件请在 Gmail 中编辑。')
    if not message.is_multipart():
        if message.get_content_maintype() != 'text':
            raise ReviewConflict('此草稿正文格式不支持网页编辑。')
        set_plain_body(message,body)
    else:
        body_parts = []
        def collect(part):
            if part.get_content_disposition() == 'attachment' or part.get_filename():
                return
            if part.is_multipart():
                for child in part.iter_parts():
                    collect(child)
            elif part.get_content_type() in ('text/plain', 'text/html'):
                body_parts.append(part)
        collect(message)
        if not body_parts:
            raise ReviewConflict('未找到可编辑正文，请在 Gmail 中编辑。')
        for part in body_parts:
            if part.get_content_subtype() == 'html':
                part.set_content('<div>' + html.escape(body).replace('\n', '<br>') + '</div>', subtype='html')
            else:
                set_plain_body(part,body)
        if not any(part.get_content_subtype()=='plain' for part in body_parts):
            # A legacy multipart draft may have HTML and attachments but no
            # plain alternative. Keep the editable text exactly recoverable.
            from email.message import EmailMessage
            html_part=body_parts[0]
            html_part.make_alternative()
            plain=EmailMessage()
            set_plain_body(plain,body)
            html_part.set_payload([plain,*html_part.iter_parts()])
    if options is not None:
        # Replace only workbench-managed uploads; retain every original attachment.
        def remove_managed(part):
            if part.is_multipart():
                part.set_payload([p for p in part.iter_parts() if not p.get('X-Ikarao-Upload-ID')])
                for child in part.iter_parts(): remove_managed(child)
        remove_managed(message)
        for name in ('X-Ikarao-Body-Hash','X-Ikarao-Quote-Length','X-Ikarao-Editable-Body','X-Ikarao-Managed-Footer','X-Ikarao-Uploads','X-Ikarao-Tracking','X-Ikarao-Composer','X-Ikarao-Signature'):
            if name in message: del message[name]
        if options.get('envelope'):
            new_mail=message.get('X-Ikarao-Draft-Source')=='new-mail-v1' and not message.get('In-Reply-To')
            allowed={'to','subject','cc','bcc'} if new_mail else {'cc','bcc'}
            if options['envelope'].keys()-allowed:
                raise ReviewConflict('回复的主收件人和主题不可更改。')
            for key,value in options['envelope'].items():
                del message[key]
                if value:message[key.title()]=value
        if 'quote_chars' in options and options.get('signature'):
            message['X-Ikarao-Signature']=base64.urlsafe_b64encode(options['signature'].encode()).decode()
        footer=options.get('footer','')
        message['X-Ikarao-Composer']='v1'
        message['X-Ikarao-Editable-Body']='v2'
        if 'quote_chars' in options:
            message['X-Ikarao-Quote-Length']=str(options['quote_chars'])
            message['X-Ikarao-Body-Hash']=hashlib.sha256(body.encode()).hexdigest()
        if footer:message['X-Ikarao-Managed-Footer']=base64.urlsafe_b64encode(footer.encode()).decode()
        uploads=options.get('uploads',[])
        if uploads:message['X-Ikarao-Uploads']=','.join(r['id'] for r in uploads)
        # An HTML alternative is added for authenticated human-selected tracking.
        pixel=options.get('pixel','')
        def html_body():
            content=html.escape(body).replace('\n','<br>')
            content=re.sub(r'https?://[^\s<>]+',lambda m:'<a href="'+m.group()+'">'+m.group()+'</a>',content)
            return '<div style="white-space:pre-wrap">'+content+'</div>'
        def add_html(part):
            if part.get_content_disposition()=='attachment' or part.get_filename():return
            if part.is_multipart():
                for child in list(part.iter_parts()): add_html(child)
            elif part.get_content_type()=='text/html':
                content=html_body()
                if pixel:content+='<img src="'+html.escape(pixel,quote=True)+'" width="1" height="1" alt="">'
                part.set_content(content,subtype='html')
        if pixel:
            message['X-Ikarao-Tracking']='pixel-v1'
            if not any(p.get_content_type()=='text/html' for p in message.walk()):
                plain=message.get_body(preferencelist=('plain',)) if message.is_multipart() else message
                if plain is not None:plain.add_alternative(html_body(),subtype='html')
        add_html(message)
        from pathlib import Path
        for row in uploads:
            if row['mode']!='attachment':continue
            major,minor=row['mime'].split('/',1)
            message.add_attachment(Path(row['path']).read_bytes(),maintype=major,subtype=minor,filename=row['filename'])
            list(message.iter_attachments())[-1]['X-Ikarao-Upload-ID']=row['id']
    raw_bytes=message.as_bytes()
    if len(raw_bytes)>34*1024*1024:raise ReviewConflict('邮件编码后过大，请将附件改为下载链接。')
    raw = base64.urlsafe_b64encode(raw_bytes).decode()
    return {'raw':raw,'threadId':draft['message']['threadId']}


def update_draft(client, draft_id: str, revision: str, body: str, options: dict | None = None) -> dict:
    rendered=render_draft(client,draft_id,revision,body,options)
    from app.mailboxes import recheck
    if options and options.get('expected_thread_revision'):
        fresh=read_draft(client,draft_id)
        if fresh['revision']!=revision or fresh['thread_revision']!=options['expected_thread_revision'] or fresh['stale']:
            raise ReviewConflict('写入前邮件或草稿已经变化，请保留当前编辑。')
    recheck()
    client.service.users().drafts().update(userId='me', id=draft_id,body={'message':rendered}).execute()
    return read_draft(client, draft_id)


def validate_send(client, draft_id: str, revision: str, thread_revision: str) -> dict:
    view = read_draft(client, draft_id)
    if view['revision'] != revision or view['thread_revision'] != thread_revision:
        raise ReviewConflict('草稿或邮件对话已更新，请重新审核后再发送。')
    return validate_view(view)


def validate_view(view:dict) -> dict:
    if view['stale']:
        raise ReviewConflict('草稿生成后对话已有新回复，请先在 Gmail 核查并更新草稿。')
    recipients = getaddresses([value for value in (view['to'],view['cc'],view['bcc']) if value.strip()])
    if not view['to'].strip() or not recipients or any(
        not re.fullmatch(r'[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+', address)
        for _, address in recipients
    ):
        raise ReviewConflict('收件地址不完整，请在 Gmail 中修正后重新载入。')
    addresses=[address.casefold() for _,address in recipients]
    if len(set(addresses))!=len(addresses):
        raise ReviewConflict('收件人、抄送和密送中存在重复地址，请核对后重新审核。')
    if not view['body'].strip() or re.search(r'\[INTERNAL NOTE\s*:', view['body'], re.I):
        raise ReviewConflict('请先删除内部备注并确认正文完整。')
    return view


def prepare_snapshot(client,draft_id,revision,thread_revision,body,options=None,preloaded=None):
    bundle = read_draft_bundle(client, draft_id) if preloaded is None else preloaded
    view = bundle['view']
    raw_draft = bundle.get('raw_draft')
    if raw_draft is None:
        raw_draft = _raw(client, draft_id)
    if (view['id'] != draft_id or raw_draft['id'] != draft_id or
            view['thread_id'] != raw_draft['message']['threadId'] or
            view['revision'] != revision or view['thread_revision'] != thread_revision):
        raise ReviewConflict('草稿或邮件对话已更新，请重新审核。')
    files=view['attachments']
    if options is not None:
        files=[a for a in files if not a.get('managed_id')]+[
            {'filename':r['filename'],'mime_type':r['mime'],'size':r['size'],'managed_id':r['id']}
            for r in options.get('uploads',[]) if r['mode']=='attachment']
    preview=validate_view({**view,**(options or {}).get('envelope',{}),'body':body,'attachments':files})
    if options is not None:preview.update(editable_body=True,body_version='v2',quote_chars=options.get('quote_chars'),tracking_enabled=bool(options.get('pixel')),managed_footer=options.get('footer',''))
    rendered=render_draft(client,draft_id,revision,body,options,raw_draft=raw_draft)
    from app.mailboxes import current, sender
    if current.get():
        preview['from_address']=sender(client)
    marker=uuid.uuid4().hex
    raw=base64.urlsafe_b64encode(('X-Ikarao-Delivery: '+marker+'\r\n').encode()+_decode(rendered['raw'])).decode()
    return {'view':preview,'raw':raw}


def send_snapshot(client,draft_id,revision,thread_revision,raw):
    boundary=send_boundary.get()
    if boundary is not None:boundary['phase']='checking'
    view=read_draft(client,draft_id,light_thread=True)
    if view['revision']!=revision or view['thread_revision']!=thread_revision or view['stale']:
        raise ReviewConflict('邮件或草稿已变化，已停止发送，请重新审核。')
    message=checked_message(raw)
    if boundary and 'approved_view' in boundary:
        approved=boundary['approved_view']
        if (any(str(message.get(k,''))!=approved.get(k.lower(),'') for k in ('To','Cc','Bcc','Subject'))
            or _text(message).replace('\r\n','\n')!=approved['body'].replace('\r\n','\n')):
            raise ReviewConflict('最终邮件与人工预览不一致，请重新审核。')
    from app.mailboxes import current, sender, recheck
    expected=sender(client) if current.get() else view.get('from_address','')
    if str(message.get('From',''))!=expected or len(message.get_all('From',[]))>1:
        raise ReviewConflict('预览发件邮箱已变更。')
    # Only the private, actor-bound approval can authorize an unsaved address edit.
    # The matching live revision above still protects the original Gmail draft.
    editable={'cc','bcc'}
    if view.get('new_mail') and not view.get('thread_has_messages', bool(view.get('turns'))):
        editable.update(('to','subject'))
    for key in ('to','cc','bcc','subject'):
        source=boundary['approved_view'] if boundary and 'approved_view' in boundary and key in editable else view
        if str(message.get(key,''))!=source.get(key,''):
            raise ReviewConflict('发送预览的收件人或主题不匹配，已停止发送。')
        view[key]=str(message.get(key,''))
    validate_view({**view,'body':_text(message)})
    # Gmail supports supplying updated MIME in drafts.send. There is no prior
    # drafts.update call, so cancelling the preview cannot overwrite a draft.
    if boundary is not None:
        marker=str(message.get('X-Ikarao-Delivery','')).strip()
        if not re.fullmatch('[a-f0-9]{32}',marker):
            # Snapshots prepared by an older server do not have a marker.
            marker=uuid.uuid4().hex
            raw=base64.urlsafe_b64encode(('X-Ikarao-Delivery: '+marker+'\r\n').encode()+_decode(raw)).decode()
    recheck()
    request=client.service.users().drafts().send(userId='me',body={
        'id':draft_id,'message':{'raw':raw,'threadId':view['thread_id']}})
    if boundary is not None:
        if not boundary['dispatch'](view['thread_id'],marker):
            raise ReviewConflict('预览已到期，请重新审核。')
        boundary['phase']='dispatch'
    try:
        result=request.execute()
    except Exception as exc:
        if boundary is not None and confirmed_rejection(exc):
            boundary['phase']='rejected'
        raise
    return {'message_id':result['id'],'thread_id':result.get('threadId','')}


def prepare_supplement(client,thread_id,pending=False,expected_message_id=None):
    """Explicit human action: reopen an existing supplement or create a blank one."""
    from email.message import EmailMessage
    from app.customer_history import identity
    view=read_thread(client,thread_id)
    if not view['turns'] or bool(view['turns'][-1].get('is_support'))==pending:
        raise ReviewConflict('会话状态已有更新，请刷新后处理。')
    if pending and view['turns'][-1].get('id')!=expected_message_id:
        raise ReviewConflict('会话已有更新，请重新打开最新来信。')
    recipient=identity(view,client.support_email)
    parent=view.get('latest_rfc_id','')
    if not recipient or not parent:raise ReviewConflict('无法确认收件人或原邮件线程，请人工核查。')
    message_id='<ikarao-supplement-'+hashlib.sha256((thread_id+'\0'+parent).encode()).hexdigest()+'@ikarao.com>'
    drafts=client.service.users().drafts().list(userId='me',q='rfc822msgid:'+message_id,maxResults=10).execute()
    for row in drafts.get('drafts',[]):
        existing=read_draft(client,row['id'])
        if existing['thread_id']==thread_id and not existing['stale']:return existing
    message=EmailMessage()
    from app.mailboxes import sender
    message['From']=sender(client)
    message['To']=recipient;message['Subject']=view.get('subject','') if view.get('subject','').lower().startswith('re:') else 'Re: '+view.get('subject','')
    message['Message-ID']=message_id;message['In-Reply-To']=parent;message['References']=parent
    message['X-Ikarao-Draft-Source']='human-reply-v1' if pending else 'human-supplement-v1'
    message['X-Ikarao-Editable-Body']='v2'
    set_plain_body(message,'\n\n'+DEFAULT_SIGNOFF)
    from app.mailboxes import recheck
    recheck()
    result=client.service.users().drafts().create(userId='me',body={'message':{
        'raw':base64.urlsafe_b64encode(message.as_bytes()).decode(),'threadId':thread_id}}).execute()
    return read_draft(client,result['id'])


def send_draft(client, draft_id: str, revision: str, thread_revision: str) -> dict:
    raise ReviewConflict('请先预览带统一签名的最终邮件，再确认发送。')


def search_threads(client, query: str = '', page_token: str = '') -> dict:
    response = client.service.users().threads().list(
        userId='me', q=query or 'in:inbox -category:promotions -category:social',
        maxResults=20, pageToken=page_token or None).execute()
    results, errors = {}, []
    def received(request_id, result, exception):
        if exception:
            if getattr(getattr(exception, 'resp', None), 'status', None) != 404:
                errors.append(exception)
        else:
            results[request_id] = result
    from app.gmail_batch import read_many
    def request(item):
        return client.service.users().threads().get(
            userId='me', id=item['id'], format='metadata', metadataHeaders=['From', 'Subject', 'Date'],
            fields='id,snippet,messages(id,labelIds,payload(headers))')
    read_many(client,response.get('threads', []),request,received)
    if errors:
        raise errors[0]
    rows = []
    for item in response.get('threads', []):
        thread = results.get(item['id'])
        if not thread:
            continue
        messages = [m for m in thread.get('messages', []) if 'DRAFT' not in m.get('labelIds', []) and 'SENT' not in m.get('labelIds', [])]
        if not messages:
            continue
        headers = {h['name'].lower(): h['value'] for h in messages[-1].get('payload', {}).get('headers', [])}
        rows.append({'id': thread['id'], 'thread_id': thread['id'], 'subject': headers.get('subject', '（无主题）'),
                     'sender': headers.get('from', ''), 'snippet': html.unescape(thread.get('snippet', '')),
                     'date': headers.get('date', '')})
    return {'threads': rows, 'next_page_token': response.get('nextPageToken', '')}


def read_thread(client, thread_id: str) -> dict:
    conversation = _conversation(client, thread_id)
    turns = conversation['turns']
    return {**conversation, 'thread_id': thread_id, 'subject': turns[-1]['subject'] if turns else '',
            'source': 'gmail'}
