"""Gmail operations used exclusively by the authenticated human review UI.

The automatic Agent never calls these functions. Only an explicitly confirmed
HTTP request may reach send_draft, which sends an existing Gmail draft once.
"""
from __future__ import annotations

import base64
import hashlib
import html
import re
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses

from app.email_parser import html_to_plain_text
from app.reply_quality import review_quality
from app.mail_display import with_display_fields


class ReviewConflict(ValueError):
    pass


def _decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))


def _revision(draft: dict) -> str:
    message = draft.get('message') or {}
    value = '\0'.join([draft['id'], message.get('id', ''), message.get('raw', '')])
    return hashlib.sha256(value.encode()).hexdigest()


def _parse(draft: dict):
    return BytesParser(policy=policy.default).parsebytes(_decode(draft['message']['raw']))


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
    return [{'filename': part.get_filename() or '未命名附件', 'mime_type': part.get_content_type()}
            for part in message.walk()
            if part.get_content_disposition() == 'attachment' or part.get_filename()]


def _raw(client, draft_id: str) -> dict:
    return client.service.users().drafts().get(userId='me', id=draft_id, format='raw').execute()


def _conversation(client, thread_id: str) -> dict:
    thread = client.service.users().threads().get(userId='me', id=thread_id, format='full').execute()
    messages = [m for m in thread.get('messages', []) if 'DRAFT' not in m.get('labelIds', [])]
    turns = []
    latest_rfc_id = ''
    for message in messages:
        payload = message.get('payload') or {}
        headers = {h['name'].lower(): h['value'] for h in payload.get('headers', [])}
        body, _ = client._parse_parts(message['id'], payload, collect_media=False)
        latest_rfc_id = headers.get('message-id', '')
        file_metadata = []
        def collect_files(part):
            if part.get('filename'):
                file_metadata.append({'filename': part['filename'], 'mime_type': part.get('mimeType', ''), 'size': (part.get('body') or {}).get('size', 0)})
            for child in part.get('parts') or []:
                collect_files(child)
        collect_files(payload)
        turns.append({'id': message['id'], 'attachments': file_metadata, 'sender': headers.get('from', ''),
                      'date': headers.get('date', ''), 'subject': headers.get('subject', ''),
                      'body': body[:100000], 'truncated': len(body) > 100000,
                      'is_support': 'SENT' in message.get('labelIds', [])})
    version = hashlib.sha256('\0'.join(m['id'] for m in messages).encode()).hexdigest()
    return with_display_fields({'turns': turns, 'thread_revision': version, 'latest_rfc_id': latest_rfc_id})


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
    batch = client.service.new_batch_http_request(callback=received)
    for item in items:
        batch.add(client.service.users().messages().get(
            userId='me', id=item['message']['id'], format='metadata',
            metadataHeaders=['To', 'Cc', 'Subject', 'Date'],
            fields='id,threadId,snippet,labelIds,payload(headers)',
        ), request_id=item['id'])
    if items:
        batch.execute()
    if errors:
        raise errors[0]
    rows = []
    for item in items:
        msg = messages.get(item['id'])
        if not msg:
            continue
        headers = {h['name'].lower(): h['value'] for h in msg.get('payload', {}).get('headers', [])}
        rows.append({'id': item['id'], 'thread_id': msg.get('threadId', ''),
                     'subject': headers.get('subject', '（无主题）'), 'to': headers.get('to', ''),
                     'cc': headers.get('cc', ''), 'snippet': html.unescape(msg.get('snippet', '')),
                     'labels': [canonical.get(label_names.get(lid, lid), label_names.get(lid, lid)) for lid in msg.get('labelIds', [])]})
    return {'drafts': rows, 'next_page_token': response.get('nextPageToken', '')}


def read_draft(client, draft_id: str) -> dict:
    draft = _raw(client, draft_id)
    message = _parse(draft)
    conversation = _conversation(client, draft['message']['threadId'])
    parent = str(message.get('In-Reply-To', '')).strip()
    stale = bool(parent and conversation['latest_rfc_id'] != parent)
    view = {'id': draft_id, 'thread_id': draft['message']['threadId'], 'revision': _revision(draft),
            'to': str(message.get('To', '')), 'cc': str(message.get('Cc', '')),
            'bcc': str(message.get('Bcc', '')), 'subject': str(message.get('Subject', '')),
            'body': _text(message), 'attachments': _attachments(message),
            'stale': stale, 'thread_revision': conversation['thread_revision'],
            'turns': conversation['turns']}
    return with_display_fields({**view, **review_quality(view)})


def update_draft(client, draft_id: str, revision: str, body: str) -> dict:
    draft = _raw(client, draft_id)
    if _revision(draft) != revision:
        raise ReviewConflict('草稿已在其他页面修改，请重新载入后再编辑。')
    message = _parse(draft)
    if message.get_content_type() in ('multipart/signed', 'multipart/encrypted'):
        raise ReviewConflict('签名或加密邮件请在 Gmail 中编辑。')
    if not message.is_multipart():
        if message.get_content_maintype() != 'text':
            raise ReviewConflict('此草稿正文格式不支持网页编辑。')
        message.set_content(body)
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
                part.set_content(body)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    client.service.users().drafts().update(userId='me', id=draft_id,
        body={'message': {'raw': raw, 'threadId': draft['message']['threadId']}}).execute()
    return read_draft(client, draft_id)


def validate_send(client, draft_id: str, revision: str, thread_revision: str) -> dict:
    view = read_draft(client, draft_id)
    if view['revision'] != revision or view['thread_revision'] != thread_revision:
        raise ReviewConflict('草稿或邮件对话已更新，请重新审核后再发送。')
    if view['stale']:
        raise ReviewConflict('草稿生成后对话已有新回复，请先在 Gmail 核查并更新草稿。')
    recipients = getaddresses([view['to'], view['cc'], view['bcc']])
    if not view['to'].strip() or not recipients or any(
        not re.fullmatch(r'[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+', address)
        for _, address in recipients
    ):
        raise ReviewConflict('收件地址不完整，请在 Gmail 中修正后重新载入。')
    if not view['body'].strip() or re.search(r'\[INTERNAL NOTE\s*:', view['body'], re.I):
        raise ReviewConflict('请先删除内部备注并确认正文完整。')
    return view


def send_draft(client, draft_id: str, revision: str, thread_revision: str) -> dict:
    # Recheck the exact content and conversation at the final human click.
    validate_send(client, draft_id, revision, thread_revision)
    result = client.service.users().drafts().send(userId='me', body={'id': draft_id}).execute()
    return {'message_id': result['id'], 'thread_id': result.get('threadId', '')}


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
    batch = client.service.new_batch_http_request(callback=received)
    for item in response.get('threads', []):
        batch.add(client.service.users().threads().get(
            userId='me', id=item['id'], format='metadata', metadataHeaders=['From', 'Subject', 'Date'],
            fields='id,snippet,messages(id,labelIds,payload(headers))'), request_id=item['id'])
    if response.get('threads'):
        batch.execute()
    if errors:
        raise errors[0]
    rows = []
    for item in response.get('threads', []):
        thread = results.get(item['id'])
        if not thread:
            continue
        messages = [m for m in thread.get('messages', []) if 'DRAFT' not in m.get('labelIds', [])]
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
