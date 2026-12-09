"""Read-only merged inbox. Every row retains its real mailbox and thread identity."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import sqlite3
import zlib
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request

from app import mailboxes, mail_disposition, mail_sync, review_routes
from app.mail_priority import accepted_scores
from app.mail_archive import MailArchive, CUTOFF_MS, _CUSTOMER_MS, _SEEL, _listed_summary
from app.workbench_users import digest

# Null arrival timestamps sort after all known times, in both directions.
MISSING = 9223372036854775807


def eligible(actor, sid, source):
    with mailboxes.init().connection() as db:
        role = mailboxes.check_actor(db, actor['id'], sid)
        boxes = [mailboxes.load(db, 'default')]
        boxes.extend(mailboxes.unpack(r) for r in db.execute("SELECT * FROM mailboxes WHERE id!='default'"))
    selected, unavailable = [], 0
    for box in boxes:
        if source not in ('all', box['id']) or not mailboxes.allowed(box, actor['id'], role):
            continue
        try:
            mailboxes.check(box, None, actor['id'], role)
            settings = mailboxes.bind(box).settings
            if not all((settings.gmail_client_id, settings.gmail_client_secret, settings.gmail_refresh_token)):
                raise HTTPException(503, '邮箱授权尚未就绪。')
        except HTTPException:
            if source!='all':
                raise
            unavailable += 1
            continue
        selected.append({k:box[k] for k in ('id','email','revision','channel')})
    if source!='all' and not selected:
        raise HTTPException(403, '当前邮箱不存在或无权访问。')
    return sorted(selected,key=lambda b:b['id']), unavailable


def stamp(rows):
    return [(b['id'], b['email'], b['revision'], b['channel']) for b in rows]


def cursor_decode(token, signature):
    if not token:
        return None, None
    try:
        data=json.loads(base64.b64decode(token+'='*(-len(token)%4),altchars=b'-_',validate=True))
        if isinstance(data,list) and len(data)==6:
            data.insert(2,0)  # existing time-sort cursor
        if (not isinstance(data,list) or len(data)!=7 or type(data[2]) is not int
                or not 0 <= data[2] <= 6 or type(data[3]) is not int or abs(data[3])>MISSING
                or not all(isinstance(x,str) for x in (*data[:2],*data[4:]))):
            raise ValueError
        if data[0]!=signature:
            raise HTTPException(409, '筛选或邮箱权限已变化，请重新载入第一页。')
        return tuple(data[2:]), data[1]
    except (ValueError,TypeError,UnicodeError,binascii.Error):
        raise HTTPException(422, '无效的统一收件箱分页。') from None


def notice_received_ms(snapshot):
    # Notifications are deliberately excluded from customer profiles, but have
    # a real inbound arrival time; an outbound reply or draft must not move them.
    turns=json.loads(zlib.decompress(snapshot)).get('turns',[])
    return max((int(t.get('received_ms') or 0) for t in turns if not t.get('is_support')
                and not t.get('is_draft') and t.get('role') not in ('support','draft')),default=0)


def rows_for_box(db, archive, box, state, scope, q, draft_filter, sort, cursor, limit):
    bid=box['id']
    if state=='no_reply':
        where,params=mail_disposition.list_filter(box['email'],q,'archive')
        # The stored disposition refers to one inbound message, not the thread's latest activity.
        col="""coalesce(nullif(json_extract(d.summary,'$.latest_customer_ms'),0),
                     CASE WHEN t.snapshot IS NOT NULL THEN exact_customer_ms(t.id,t.snapshot,d.message_id)
                     ELSE json_extract(d.summary,'$.received_ms') END)"""
        if scope=='recent':
            where+=f" AND ({col})>=?"
            params.append(CUTOFF_MS)
        base=f"""SELECT d.thread_id tid,d.message_id mid,d.message_id parent,d.summary, {col} ms,
                 json_object('active',1,'thread_id',d.thread_id,'message_id',d.message_id,'revision',d.revision,
                            'actor',d.actor,'actor_id',d.actor_id,'updated_at',d.updated_at) disposition
                 FROM mail_dispositions d LEFT JOIN mail_threads t ON t.mailbox=d.mailbox AND t.id=d.thread_id WHERE {where}"""
    else:
        where,params=archive.list_filter(state,q,scope)
        if state=='pending' and draft_filter!='all':
            where+=" AND coalesce(json_extract(t.summary,'$.has_agent_draft'),0)=?"
            params.append(int(draft_filter=='ready'))
        col=_CUSTOMER_MS
        if state in ('all','notice'):
            col=f"CASE WHEN t.state='notice' OR (t.state='pending' AND {_SEEL}) THEN notice_received_ms(t.snapshot) ELSE {_CUSTOMER_MS} END"
        parent=f"""CASE WHEN t.state!='notice' AND NOT (t.state='pending' AND {_SEEL})
                    THEN json_extract(t.summary,'$.latest_customer_message_id') END"""
        base=f"""SELECT t.id tid,'' mid,{parent} parent,t.summary,{col} ms,NULL disposition
                 FROM mail_threads t WHERE {where}"""
    metadata=f"""WITH matches AS ({base}), scored_input AS (
        SELECT *, CASE WHEN json_extract(summary,'$.priority_message_id')=parent
                       AND json_type(summary,'$.business_priority')='integer'
                       AND json_extract(summary,'$.business_priority') BETWEEN 1 AND 5
                       THEN json_extract(summary,'$.business_priority') END calculated,
               CASE WHEN json_extract(summary,'$.priority_message_id')=parent
                       THEN json_extract(summary,'$.priority_waiting_ms') END waiting
        FROM matches) """
    history=review_routes.history_path(mailboxes.base().operations_db_path,bid)
    score_map={}
    unscored=None
    rank_revision=None
    if sort=='priority':
        targets=list(db.execute(metadata+"SELECT tid,parent,calculated,coalesce(nullif(waiting,0),nullif(ms,0)) FROM scored_input ORDER BY tid,mid",params))
        score_map=accepted_scores(history,[(row[0],row[1]) for row in targets if row[1]])
        total=len(targets)
        unscored=0
        digestor=hashlib.sha256()
        for tid,parent,calculated,waiting in targets:
            score=score_map.get((tid,parent),calculated)
            unscored+=score is None
            digestor.update(json.dumps([tid,parent,score,waiting],separators=(',',':')).encode())
        rank_revision=digestor.hexdigest()
    else:
        total=db.execute('SELECT count(*) FROM ('+base+')',params).fetchone()[0]
    db.create_function('current_priority',3,lambda tid,parent,value:score_map.get((tid,parent),value))
    order="CASE WHEN ms>0 THEN "+('-' if sort=='newest' else '')+f"ms ELSE {MISSING} END"
    group="0"
    if sort=='priority':
        group="6-coalesce(current_priority(tid,parent,calculated),0)"
        order=f"coalesce(nullif(waiting,0),nullif(ms,0),{MISSING})"
    after="WHERE (bucket,ord,boxid,tid,mid)>(?,?,?,?,?)" if cursor else ""
    page=db.execute(metadata+f""", ranked AS (
                       SELECT *,{group} bucket,{order} ord,? boxid FROM scored_input)
                     SELECT * FROM ranked {after} ORDER BY bucket,ord,boxid,tid,mid LIMIT ?""",
                    [*params,bid,*(cursor or ()),limit+1]).fetchall()
    if sort!='priority':
        score_map=accepted_scores(history,[(row['tid'],row['parent']) for row in page if row['parent']])
    result=[]
    for row in page:
        value=_listed_summary(row['summary'])
        if row['disposition']:
            value['disposition']={**json.loads(row['disposition']),'active':True}
        value['business_priority']=score_map.get((row['tid'],row['parent']),row['calculated'])
        value.update(mailbox_id=bid,mailbox_email=box['email'],mailbox_revision=box['revision'],
                     mailbox_channel=box['channel'],id=row['tid'],thread_id=row['tid'],
                     customer_received_ms=row['ms'] if row['ms'] and row['ms']>0 else None)
        result.append(((row['bucket'],row['ord'],bid,row['tid'],row['mid']),value))
    return total,result,unscored,rank_revision


def collect(actor,sid,source,state,scope,q,draft_filter,sort,limit,page_token):
    boxes,unavailable=eligible(actor,sid,source)
    signature=hashlib.sha256(json.dumps([1,actor['id'],stamp(boxes),source,state,scope,q,draft_filter,sort],
                                        separators=(',',':')).encode()).hexdigest()
    cursor, previous_health=cursor_decode(page_token,signature)
    failed=[]
    sources=[]
    candidates=[]
    total=0
    unscored_total=0
    rank_revisions=[]
    if boxes:
        mirror=MailArchive(mail_sync.archive_path(),boxes[0]['email'],read_only=True)
        try:
            with mirror.connection() as db:
                db.execute('BEGIN')
                db.create_function('notice_received_ms',1,notice_received_ms)
                for box in boxes:
                    archive=MailArchive(mirror.path,box['email'],read_only=True)
                    # Legacy snapshots can share a Gmail thread ID across mailboxes.
                    archive.install_read_functions(db)
                    try:
                        n,batch,unscored,rank_revision=rows_for_box(db,archive,box,state,scope,q,draft_filter,sort,cursor,limit)
                        count,recent=db.execute('SELECT count(*),coalesce(sum(recent),0) FROM mail_threads WHERE mailbox=?',(box['email'],)).fetchone()
                        w,args=archive.list_filter('pending','','recent')
                        pending=db.execute('SELECT count(*) FROM mail_threads t WHERE '+w,args).fetchone()[0]
                        row=db.execute('SELECT state FROM mail_sync WHERE mailbox=?',(box['email'],)).fetchone()
                        sync=json.loads(row[0]) if row else {}
                        sources.append({**box,'sync':dict(total_threads=count,recent_threads=recent,pending_recent=pending,
                                        last_success=sync.get('last_success'),phase=sync.get('phase','recent'),
                                        error=sync.get('error'),older_complete=bool(sync.get('older_complete')))})
                        total+=n
                        unscored_total+=unscored or 0
                        if rank_revision:
                            rank_revisions.append((box['id'],rank_revision))
                        candidates.extend(batch)
                    except (sqlite3.DatabaseError,ValueError,TypeError):
                        if source!='all':raise
                        unavailable+=1
                        failed.append(box['id'])
                        sources.append({**box,'sync':{'error':'mirror_unavailable'}})
        except (sqlite3.DatabaseError,ValueError,TypeError,OSError):
            raise HTTPException(503,'邮箱镜像暂时不可读取，请稍后重试。') from None
    # Recheck membership, grant and revision after the mirror transaction. Never return
    # already-read rows if the actor was disabled or the mailbox was revoked during it.
    fresh,_=eligible(actor,sid,source)
    if stamp(fresh)!=stamp(boxes):
        raise HTTPException(409,'邮箱权限或设置已变化，请重新载入。')
    health=hashlib.sha256(json.dumps([failed,rank_revisions] if sort=='priority' else failed).encode()).hexdigest()
    if previous_health is not None and health!=previous_health:
        raise HTTPException(409,'收件箱排序或可用状态已变化，请重新载入第一页。')
    candidates.sort(key=lambda row:row[0])
    next_token=''
    if len(candidates)>limit:
        key=candidates[limit-1][0]
        next_token=base64.urlsafe_b64encode(json.dumps([signature,health,*key],separators=(',',':')).encode()).decode().rstrip('=')
    return dict(threads=[v for _,v in candidates[:limit]],total=total,next_page_token=next_token,
                unscored_total=unscored_total if sort=='priority' else None,sources=sources,partial=bool(unavailable),unavailable_count=unavailable)


@mailboxes.router.get('/unified',dependencies=[Depends(review_routes.access)])
async def unified(request:Request,source:str=Query('all',min_length=1,max_length=80),
                  state:Literal['all','pending','replied','notice','no_reply']='pending',
                  scope:Literal['archive','recent']|None=None,q:str=Query('',max_length=500),
                  draft_filter:Literal['all','ready','attention']='all',
                  sort:Literal['newest','oldest','waiting','priority']='newest',
                  limit:int=Query(100,ge=1,le=100),page_token:str=Query('',max_length=2048)):
    if state!='pending' and draft_filter!='all':
        raise HTTPException(422,'草稿筛选仅适用于未回复。')
    scope='recent' if state=='pending' else scope or ('archive' if state=='no_reply' else 'recent')
    session=request.cookies.get(review_routes.COOKIE,'')
    return await asyncio.to_thread(collect,request.state.actor,digest(session) if session else '',source,
                                   state,scope,q.strip(),draft_filter,sort,limit,page_token)
