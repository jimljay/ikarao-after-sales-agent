"""Classify real customer threads by their latest customer/support exchange.

Unread and draft labels do not establish whether a customer has been answered.
List operations read metadata only; selecting a pending thread explicitly asks
the worker to prepare its reply. No historical mailbox bulk generation.
"""
from __future__ import annotations

from app.email_parser import extract_email_address, is_aika_feedback_envelope, should_skip_message


HEADERS = ['From', 'To', 'Reply-To', 'Subject', 'Date', 'Message-ID', 'In-Reply-To',
           'References', 'Auto-Submitted', 'Precedence', 'List-Unsubscribe', 'List-ID',
           'X-Autoreply', 'X-Autorespond', 'X-Ikarao-Draft-Source', 'X-Ikarao-Attachment-Processing']


def classify_thread(thread: dict, mailbox: str, *, aika_senders: dict[str, str] | None = None) -> dict | None:
    customers, replies = [], []
    drafts = []
    for index, message in enumerate(thread.get('messages') or []):
        labels = set(message.get('labelIds') or [])
        headers = {h['name'].lower(): h['value'] for h in message.get('payload', {}).get('headers', [])}
        if 'DRAFT' in labels:
            drafts.append(headers)
            continue
        if aika_sender := (aika_senders or {}).get(message['id']):
            customers.append((index, message, {**headers, 'from': aika_sender}))
            continue
        sender = extract_email_address(headers.get('from', ''))
        if 'SENT' in labels or sender == mailbox.lower():
            if headers.get('auto-submitted', 'no').lower() in ('', 'no'):
                replies.append((index, message, headers))
            continue
        skip, _ = should_skip_message(headers, support_email=mailbox)
        if not skip:
            customers.append((index, message, headers))
    if not customers:
        return None
    # A new platform notice at the tail of an older human thread is still a notice.
    from app.email_parser import platform_notice
    tail=next((m for m in reversed(thread.get('messages',[])) if 'DRAFT' not in m.get('labelIds',[])),{})
    if platform_notice({h['name'].lower():h['value'] for h in tail.get('payload',{}).get('headers',[])}):
        return None
    index, message, headers = customers[-1]
    answered = bool(replies and replies[-1][0] > index)
    parent = headers.get('message-id', '')
    available = any(d.get('x-ikarao-draft-source') == 'agent-v1'
                    and parent and parent in (d.get('in-reply-to', '')+' '+d.get('references', '')).split()
                    for d in drafts)
    sent_parent=replies[-1][2].get('message-id','').strip() if answered else ''
    supplement=bool(sent_parent and any(d.get('in-reply-to','').strip()==sent_parent for d in drafts))
    return {'has_supplement_draft':supplement,'id': thread['id'], 'thread_id': thread['id'], 'reply_state': 'replied' if answered else 'pending',
            'subject': headers.get('subject') or '（无主题）', 'sender': headers.get('from', ''),
            'customer': headers.get('from', ''), 'date': headers.get('date', ''),
            'latest_customer_message_id': message['id'], 'has_agent_draft': available,
            'last_reply_message_id': replies[-1][1]['id'] if answered else ''}


def list_threads(client, state: str, query: str = '', page_token: str = '') -> dict:
    search = '-in:spam -in:trash -category:promotions -category:social'
    if query.strip():
        search += ' ('+query.strip()+')'
    rows, token = [], page_token
    # Fill a sparse page without an unbounded historical-mail scan.
    for _ in range(3):
        response = client.service.users().threads().list(userId='me', q=search, maxResults=20,
                                                        pageToken=token or None).execute()
        results, errors = {}, []
        def received(request_id, result, exception):
            if exception:
                if getattr(getattr(exception, 'resp', None), 'status', None) != 404:
                    errors.append(exception)
            else:
                results[request_id] = result
        items = response.get('threads', [])
        from app.gmail_batch import read_many
        def request(item):
            return client.service.users().threads().get(userId='me', id=item['id'], format='metadata',
                metadataHeaders=HEADERS, fields='id,messages(id,labelIds,payload(headers))')
        read_many(client,items,request,received)
        if errors:
            raise errors[0]
        for item in items:
            thread = results.get(item['id'])
            if not thread:
                continue
            aika_senders = {}
            if any(is_aika_feedback_envelope(
                {h['name']: h['value'] for h in m.get('payload', {}).get('headers', [])}, client.support_email
            ) and 'DRAFT' not in m.get('labelIds', []) for m in thread.get('messages', [])):
                # Metadata alone cannot distinguish a device submission from a support echo.
                from app.review_mail import read_thread
                view = read_thread(client, thread['id'])
                aika_senders = {t['id']: t['sender'] for t in view['turns']
                                if t.get('aika_feedback') and t.get('profile_eligible')}
            value = classify_thread(thread, client.support_email, aika_senders=aika_senders)
            if value and value['reply_state'] == state:
                rows.append(value)
        token = response.get('nextPageToken', '')
        if rows or not token:
            break
    return {'threads': rows, 'next_page_token': token}


def find_agent_draft(client, thread_id: str, rfc_id: str) -> dict | None:
    from app.review_mail import read_draft
    thread = client.service.users().threads().get(userId='me', id=thread_id, format='metadata',
        metadataHeaders=HEADERS, fields='messages(id,labelIds,payload(headers))').execute()
    ids = set(); processed_ids=set(); manual_ids=set()
    for message in thread.get('messages', []):
        headers = {h['name'].lower(): h['value'] for h in message.get('payload', {}).get('headers', [])}
        if ('DRAFT' in message.get('labelIds', []) and rfc_id and headers.get('in-reply-to','').strip()==rfc_id):
            ids.add(message['id'])
            if headers.get('x-ikarao-draft-source')!='agent-v1':manual_ids.add(message['id'])
            if headers.get('x-ikarao-attachment-processing')=='complete-v1' or headers.get('x-ikarao-draft-source')=='human-reply-v1':processed_ids.add(message['id'])
    if not ids:
        return None
    ids=manual_ids or processed_ids or ids
    # The message id changes on draft edit. Use it to invalidate a cached
    # draft-id mapping before taking the expensive list fallback.
    from app.review_mail import ReviewConflict
    idx=vars(client).setdefault('_draft_id_by_message',{})
    key=(client.support_email.lower(),thread_id,rfc_id)
    previous=idx.get(key)
    def verified(did):
        current=read_draft(client,did)
        if (current.get('id')!=did or current.get('thread_id')!=thread_id or current.get('stale')
                or current.get('parent_rfc_id')!=rfc_id):
            raise ReviewConflict('Gmail 草稿与当前父邮件不一致，请刷新。')
        return current
    if previous and previous[0] in ids:
        try:return verified(previous[1])
        except Exception as exc:
            if getattr(getattr(exc,'resp',None),'status',None)!=404:raise
            idx.pop(key,None)
    token = ''
    for _ in range(20):
        result = client.service.users().drafts().list(userId='me', maxResults=500, pageToken=token or None).execute()
        for draft in result.get('drafts', []):
            mid=draft.get('message',{}).get('id')
            if mid not in ids:continue
            view=verified(draft['id'])
            if len(idx)>=1024:idx.pop(next(iter(idx)))
            idx[key]=(mid,draft['id'])
            return view
        token = result.get('nextPageToken', '')
        if not token:break
    # Positive thread metadata + missing mapping is not a verified absence.
    raise ReviewConflict('已发现草稿，暂时无法核对 Gmail 草稿编号，请稍后刷新。')
