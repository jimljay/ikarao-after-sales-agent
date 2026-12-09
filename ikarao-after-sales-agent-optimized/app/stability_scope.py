"""Derive the drafting audience separately from the unmodified mailbox mirror."""
from contextvars import ContextVar
import hashlib
import re
from email.utils import getaddresses
from app.email_parser import (extract_order_id_hints,extract_external_media_links,
                              QUOTE_CUTOFF_PATTERNS)


followup=ContextVar('followup_audience',default=False)


def fingerprints(text):
    # Only compare structured personal identifiers, never carry excluded prose.
    tokens=re.findall(r'[\w.+-]+@[\w.-]+|(?<!\w)(?:\+?\d[ .()-]?){8,18}(?!\w)|[\w-]{6,}',text.casefold())
    return {hashlib.sha256(re.sub(r'[^\w@]','',t).encode()).hexdigest() for t in tokens
            if '@' in t or sum(c.isdigit() for c in t)>=3}


def clean(text):
    for pattern in QUOTE_CUTOFF_PATTERNS:
        match=pattern.search(text)
        if match:text=text[:match.start()]
    text=re.split(r'(?im)^\s*(?:-{2,}\s*(?:forwarded message|转发邮件)|begin forwarded message:|from:\s+.*@)',text)[0]
    return '\n'.join(x for x in text.splitlines() if not x.lstrip().startswith('>')).strip()


def scope_context(ctx,mailbox):
    from app.customer_history import identity
    turns=ctx.get('turns') or []
    target=(ctx.get('sender_email') or identity(ctx,mailbox)).strip().lower()
    if not target or not turns:return ctx
    boundary=-1
    for i,t in enumerate(turns):
        if t.get('role')=='support' or t.get('is_support'):
            recipients={addr.lower() for _,addr in getaddresses([t.get('to','')]) if addr}
            if recipients and target not in recipients:boundary=i
        elif (t.get('sender') or t.get('from')) and identity({'turns':[t]},mailbox)!=target:
            boundary=i
    if boundary<0 and not ctx.get('_audience_changed'):return ctx
    prior=turns[:boundary+1]
    keep=[]
    for t in turns[boundary+1:]:
        if t.get('role')=='support' or t.get('is_support'):
            if target not in {a.lower() for _,a in getaddresses([t.get('to','')])}:continue
        elif identity({'turns':[t]},mailbox)!=target:continue
        keep.append({**{k:v for k,v in t.items() if k not in
                      ('display_body','quoted_body','cc','bcc','delivered_to')},
                     'body':clean(t.get('body','')),'to':target if t.get('is_support') or t.get('role')=='support' else mailbox})
    allowed={t['id'] for t in keep if t.get('id') and not t.get('is_support') and t.get('role')!='support'}
    def accepted(item):
        return item.get('message_id') in allowed and item.get('thread_id',ctx.get('thread_id'))==ctx.get('thread_id')
    readings=[r for r in ctx.get('attachment_readings',[]) if accepted(r)]
    blocked=set(ctx.get('_excluded_ids',[]))
    for row in prior+[r for r in ctx.get('attachment_readings',[]) if not accepted(r)]:
        for k in ('from','sender','body','text','reply_to','to','subject'):
            blocked.update(fingerprints(row.get(k) or ''))
    body='\n'.join(t['body'] for t in keep if not t.get('is_support') and t.get('role')!='support')
    subject=ctx.get('subject','')
    if fingerprints(subject)&blocked:subject=''
    for t in keep:
        if fingerprints(t.get('subject',''))&blocked:t['subject']=''
    text='\n'.join(r.get('text','') for r in readings if r.get('status')=='read')
    blocked-=fingerprints(body+'\n'+text+'\n'+target)
    result={**ctx,'turns':keep,'subject':subject,'_audience_changed':True,'_excluded_ids':sorted(blocked),
            'order_id_hints':sorted(set(extract_order_id_hints(body+'\n'+subject))),
            'website_form':{},'external_media_links':extract_external_media_links(body),
            'attachments':[r for r in ctx.get('attachments',[]) if accepted(r)],
            'attachment_readings':readings,'attachment_text':text}
    for k in ('image_evidence','attachment_summary','product_hint','prior_customer_message_ids','quoted_history'):
        result.pop(k,None)
    if not allowed or not body and not result['attachments']:
        result['manual_review_reason']='ambiguous_reply_audience'
    return result
