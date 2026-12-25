"""Link only verified email identities, never same-name guesses across customers."""
from __future__ import annotations
import re
import json
import base64
from email.utils import getaddresses
from email import policy
from app.email_parser import form_recipient,extract_email_address,is_website_support_form,parse_website_form_submission,should_skip_message
from app.mailbox_workflow import HEADERS,classify_thread
from app.mail_sync import store,fetch_thread


def identity(view,mailbox):
    for t in reversed(view.get('turns',[])):
        if not t.get('is_support') and t.get('role')!='support':
            raw=t.get('sender') or t.get('from','')
            if t.get('profile_eligible') is False or should_skip_message({'from':raw,'subject':t.get('subject','')},mailbox)[0]:continue
            try:
                header=policy.default.header_factory('From',raw)
                if header.defects or len(header.addresses)!=1:return ''
            except (ValueError,IndexError):return ''
            email=header.addresses[0].addr_spec.lower()
            if is_website_support_form({'from':raw,'subject':t.get('subject','')}):
                email=form_recipient({'from':raw,'subject':t.get('subject',''),'reply-to':t.get('reply_to','')},
                                     parse_website_form_submission(t.get('body','')),mailbox)

            # Address validation also prevents Gmail query injection.
            if re.fullmatch(r'[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}',email) and email!=mailbox:
                return email
    return ''


def search(client,thread_id,page_token=''):
    archive=store();view=archive.get(thread_id) or fetch_thread(client,thread_id)
    email=identity(view,client.support_email)
    if not email:return {'threads':[],'next_page_token':'','identity_verified':False}
    position={'gmail':'','offset':0,'gmail_done':False,'archive_done':False}
    if page_token:
        try:
            position.update(json.loads(base64.urlsafe_b64decode(page_token+'='*(-len(page_token)%4))))
            if not isinstance(position['offset'],int) or position['offset']<0 or not isinstance(position['gmail'],str):raise ValueError()
        except Exception:raise ValueError('Invalid customer history page') from None
    if archive.state().get('older_complete'):position['gmail_done']=True
    cached,next_offset=([],None) if position['archive_done'] else archive.customer_page(email,position['offset'])
    gmail_unavailable=False
    try:
        result={'threads':[]} if position['gmail_done'] else client.service.users().threads().list(userId='me',q=f'(from:"{email}" OR to:"{email}") -in:trash -in:spam',
                                                maxResults=20,pageToken=position['gmail'] or None).execute()
    except Exception:
        if not cached:raise
        result={'threads':[]};gmail_unavailable=True

    data={};errors=[]
    def received(rid,response,error):
        if error:
            if getattr(getattr(error,'resp',None),'status',None)!=404:errors.append(error)
        else:data[rid]=response
    from app.gmail_batch import read_many
    try:
        read_many(client,result.get('threads',[]),lambda item:
            client.service.users().threads().get(userId='me',id=item['id'],format='metadata',metadataHeaders=HEADERS,
                        fields='id,messages(id,labelIds,internalDate,payload(headers))'),received)
    except Exception:
        if not cached:raise
        gmail_unavailable=True;result['nextPageToken']='';errors=[]
    if errors:raise errors[0]
    rows=[]
    for item in result.get('threads',[]):
        raw=data.get(item['id'])
        if not raw:continue
        addresses=[]
        for m in raw.get('messages',[]):
            h={x['name'].lower():x['value'] for x in m.get('payload',{}).get('headers',[])}
            addresses.extend(a.lower() for _,a in getaddresses([h.get('from',''),h.get('to','')]))
        if email not in addresses:continue
        summary=classify_thread(raw,client.support_email)
        if summary:rows.append({**summary,'current_thread':item['id']==thread_id,
                               'received_ms':max((int(m.get('internalDate',0)) for m in raw.get('messages',[])),default=0)})
    position.update(gmail=result.get('nextPageToken',''),gmail_done=not bool(result.get('nextPageToken')),
                    offset=next_offset or 0,archive_done=next_offset is None)
    token='' if position['gmail_done'] and position['archive_done'] else base64.urlsafe_b64encode(json.dumps(position).encode()).decode().rstrip('=')
    merged={r['thread_id']:r for r in cached}
    merged.update({r['thread_id']:r for r in rows})
    return {'threads':list(merged.values()),'next_page_token':token,'identity_verified':True,
            'customer_email':email,'gmail_unavailable':gmail_unavailable}



def saved(archive, thread_id, offset=0):
    view = archive.get(thread_id)
    email = identity(view,archive.mailbox) if view else ''
    rows, next_offset = archive.customer_page(email,offset) if email else ([],None)
    complete = bool(archive.state().get('older_complete'))
    return {'threads':[{**row,'current_thread':row['thread_id']==thread_id} for row in rows],
            'next_page_token':str(next_offset) if next_offset is not None else '',
            'identity_verified':bool(email),'customer_email':email,
            'source':'mail_archive','archive_complete':complete}
