"""On-demand, mailbox-scoped history views. Original mail stays in the local mirror."""
from __future__ import annotations

import base64
import binascii
import hashlib
from collections import Counter, OrderedDict
from threading import Lock
import json
import logging
import re
import time
import zlib

DAY = 86_400_000
# These cases merit the source correspondence even when a low priority was assigned.
SENSITIVE = re.compile(r'refund|chargeback|disput|reimburse|lawsuit|legal action|退款|退费|争议|拒付|投诉|起诉', re.I)
COMMITMENT = re.compile(r"\b(?:will|shall|promis(?:e|ed)|guarantee|deadline|by|before|within)\b|承诺|保证|之前|截止|工作日|届时", re.I)
PENDING = re.compile(r"\b(?:next step|please|still waiting|pending|need to|awaiting|not yet)\b|待办|请|尚未|还没|等待", re.I)
PROGRESS = re.compile(r"\b(?:agreed|confirmed|shipped|replaced|tested|resolved|tried|received)\b|已确认|已发|已换|已测试|已解决|已收到", re.I)
IDENTIFIER = re.compile(r'\b(?:order|serial|S/N|SN|tracking|case)\b|订单|序列号|工单', re.I)
SENTENCE = re.compile(r'(?<=[。！？])|(?<=[.!?])\s+|[\r\n]+')
CLOSED = re.compile(r"(?i)^(?:(?:thank(?:s| you)[,!. ]*|hi[,!. ]*|谢谢[，。！ ]*){0,2})(?:(?:my |the |our )?(?:issue|problem) (?:is|has been) (?:resolved|fixed)|(?:it|everything) (?:is working|works)(?: (?:fine|now|again|perfectly)){0,2}|问题(?:已|已经)解决|现在(?:可以)?正常使用了)[.!。！ ]*(?:thanks|thank you|谢谢)?[.!。！ ]*$")


def tier(turns, summary, *, now_ms=None, for_prompt=False):
    """A reply, a low priority, or a model-resolution field alone is not case closure."""
    if not turns or any(not isinstance(t.get('received_ms'), int) or t['received_ms']<=0 or not t.get('id') for t in turns):
        return 'full'
    now = int(time.time()*1000) if now_ms is None else now_ms
    age = now-max(t['received_ms'] for t in turns)
    if age < 30*DAY:
        return 'full'
    if age <= 90*DAY and not for_prompt:
        return 'with_summary'
    inbound = [t for t in turns if not (t.get('is_support') or t.get('role')=='support')]
    if not inbound or summary.get('reply_state') not in ('replied','no_reply'):
        return 'with_summary'
    last=inbound[-1]
    if (not summary.get('latest_customer_message_id') or last['id']!=summary['latest_customer_message_id']
            or summary.get('has_agent_draft') or summary.get('has_supplement_draft') or summary.get('priority_override') or summary.get('priority_safety') not in (None,'none')
            or any(t.get('truncated') or SENSITIVE.search(str(t.get('subject',''))+' '+str(t.get('body',''))) for t in turns)
            or (summary.get('ticket_triage') or {}).get('kind') not in (None,'resolved')
            or summary.get('priority_code') not in (None,'closed')
            or not CLOSED.fullmatch((last.get('display_body') or last.get('body') or '').strip())):
        return 'with_summary'
    # A later substantive support message can introduce a new promise or task.
    for t in turns[turns.index(last)+1:]:
        if not re.fullmatch(r"(?i)(you're welcome|you are welcome|happy to help|不客气|很高兴能帮到您)[!.。！ ]*", (t.get('display_body') or t.get('body') or '').strip()):
            return 'with_summary'
    return 'long_archive' if age>365*DAY else 'summary_first'


_cache=OrderedDict()
_cache_lock=Lock()
WORDS=re.compile(r"[a-zA-Z0-9]{3,}|[\u3400-\u9fff]{1,2}")
STOP=set("the and for are was with from have this that your you our can would could please hello thanks thank regards support".split())


def _extract(text):
    """Local frequency-based extractive summary. Keep claims as source quotations."""
    lines=[line.strip() for line in SENTENCE.split(text) if line.strip()]
    if not lines:return ()
    tokens=[set(WORDS.findall(line.casefold()))-STOP for line in lines]
    freq=Counter(token for line in tokens for token in line)
    representative=max(range(len(lines)),key=lambda i:sum(freq[t] for t in tokens[i])/max(1,len(tokens[i]))**.5)
    picks={representative:['来信要点']}
    for index,line in enumerate(lines):
        tags=[label for pattern,label in ((COMMITMENT,'承诺或期限线索'),(PENDING,'待办线索'),
                (PROGRESS,'处理经过'),(IDENTIFIER,'订单或设备线索')) if pattern.search(line)]
        if tags:picks[index]=picks.get(index,[])+tags
    return tuple(('、'.join(tags),lines[i][:480]+('…' if len(lines[i])>480 else '')) for i,tags in sorted(picks.items()))



def cached_extract(mailbox,tid,mid,text):
    key=(mailbox,tid,mid,hashlib.sha256(text.encode()).digest())
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    result=_extract(text)
    if sum(len(quote) for _,quote in result)<=8192:
        with _cache_lock:
            _cache[key]=result
            if len(_cache)>384:_cache.popitem(last=False)
    return result


def excerpts(mailbox, tid, turns):
    items=[]
    for t in turns:
        text=t.get('display_body') or t.get('body') or ''
        parts=cached_extract(mailbox,tid,t['id'],text)
        items.append(dict(message_id=t['id'],support=bool(t.get('is_support') or t.get('role')=='support'),
                          date=t.get('date') or '',quotes=[{'kind':k,'text':v} for k,v in parts],
                          attachments=[a.get('filename','') for a in t.get('attachments') or []]))
    return items


def complete_local_source(blob, turns):
    """An attachment handle alone cannot certify an offline copy."""
    if not blob:return False
    try:
        messages=json.loads(zlib.decompress(blob))['messages']
        stored={m['id']:m for m in messages if 'DRAFT' not in (m.get('labelIds') or [])}
        if not stored or set(stored)!={t['id'] for t in turns}:return False
        from app.review_attachments import file_parts
        for t in turns:
            m=stored[t['id']]
            filenames=[p['filename'] for p in file_parts(m['payload'])]
            if [a.get('filename') for a in t.get('attachments') or []]!=filenames:return False
            parts=[m['payload']]
            while parts:
                part=parts.pop()
                children=part.get('parts') or []
                parts.extend(children)
                if children:continue
                body=part['body'];size=body.get('size')
                if not isinstance(size,int) or size<0:return False
                data=body.get('data') or ''
                if not data and (size or body.get('attachmentId')):return False
                if len(base64.b64decode(data+'='*(-len(data)%4),altchars=b'-_',validate=True))!=size:return False
        return True
    except (KeyError,ValueError,TypeError,AttributeError,binascii.Error,zlib.error):
        return False


def present(mailbox, view, summary, *, requested=False, raw_loader=None, archive=None):
    turns=view.get('turns') or []
    try:
        mode=tier(turns,summary)
        if mode=='full' and not requested:return None
        if mode=='full':mode='with_summary'
        if mode in ('summary_first','long_archive') and not complete_local_source(raw_loader() if raw_loader else None,turns):
            mode='with_summary'
        from app import stored_mail
        if archive is not None and stored_mail.enabled():
            saved = stored_mail.lookup(archive,view)
            return {'mode':mode if saved['status']=='ready' else 'with_summary',**saved}
        return {'mode':mode,'items':excerpts(mailbox,view['thread_id'],turns)}
    except Exception:
        logging.getLogger(__name__).warning('Historical summary unavailable; displaying local original')
        return None


def local_archive():
    from app import main,mail_sync
    from app.mail_archive import MailArchive
    return MailArchive(mail_sync.archive_path(),main.get_settings().support_email,read_only=True)


def search_page(archive, query, after='', retained=False, version=''):
    """Explicit search only. Scan an indexed mailbox slice, yield without holding a DB reader."""
    needle=query.strip().casefold()
    if not needle:raise ValueError('请填写搜索词。')
    results=[];last=after;rev=version;visited=0
    if retained:return {'results':[],'cursor':None,'scanned':0}
    sql="SELECT id,'' AS version,snapshot FROM mail_threads WHERE mailbox=? AND id>? ORDER BY id LIMIT 65"
    args=(archive.mailbox,after)
    started=time.monotonic();more=False
    with archive.connection() as db:
        for tid,revision,blob in db.execute(sql,args):
            if visited and (visited==64 or len(results)>=12 or time.monotonic()-started>.2):
                more=True;break
            visited+=1;last=tid;rev=revision
            view=json.loads(zlib.decompress(blob))
            for t in view.get('turns',[]):
                content=[view.get('subject'),t.get('subject'),t.get('sender'),t.get('body')]
                content.extend(a.get('filename') for a in t.get('attachments') or [])
                if any(needle in str(v or '').casefold() for v in content):
                    results.append(dict(thread=tid,version=revision,message=t.get('id'),subject=t.get('subject') or view.get('subject') or '（无主题）'))
                    break
    cursor={'after':last,'version':rev,'retained':retained} if more else None
    return {'results':results,'cursor':cursor,'scanned':visited}


def local_document(archive, tid, version='', requested=False):
    with archive.connection() as db:
        if version:return None
        row=db.execute('''SELECT t.snapshot,t.summary,r.value FROM mail_threads t LEFT JOIN mail_raw r
                ON t.mailbox=r.mailbox AND t.id=r.id WHERE t.mailbox=? AND t.id=?''',(archive.mailbox,tid)).fetchone()
    if not row:return None
    view=json.loads(zlib.decompress(row[0]))
    return {'view':view,'history':present(archive.mailbox,view,json.loads(row[1]),requested=requested,raw_loader=lambda:row[2],archive=archive),'raw_available':bool(row[2])}


def source_bytes(archive, tid, version):
    with archive.connection() as db:
        if version:return None
        row=db.execute('SELECT value FROM mail_raw WHERE mailbox=? AND id=?',(archive.mailbox,tid)).fetchone()
    return zlib.decompress(row[0]) if row and row[0] else None
