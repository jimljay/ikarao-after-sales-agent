"""Local review API. The browser submits labels only, never evidence or strategies as prose."""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from email.utils import parseaddr
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app import review_routes as review
from app.learning import LearningError, LearningStore, digest
from app.mail_display import split_quoted_content

router = APIRouter(prefix='/review/learning', dependencies=[Depends(review.access)], tags=['学习中心'])


class Labels(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Metrics(Labels):
    intent: StrictBool | None = None
    rounds: StrictBool | None = None
    accuracy: StrictBool | None = None
    emotion: StrictBool | None = None
    tone: StrictBool | None = None


class Feedback(Labels):
    thread_id: str = Field(min_length=1, max_length=200, pattern=r'^[a-zA-Z0-9_.:-]+$')
    draft_id: str = Field(min_length=1, max_length=200, pattern=r'^[a-zA-Z0-9_.:-]+$')
    goal: int = Field(default=1, ge=1, le=100)
    intent: str | None = Field(default=None, max_length=45)
    outcome: Literal['resolved','partial','unresolved','unknown'] = 'unknown'
    metrics: Metrics = Field(default_factory=Metrics)
    critical_error: StrictBool
    strategy_id: str | None = Field(default=None, max_length=40)
    revision: int | None = Field(default=None, ge=0)


class Decision(Labels):
    action: Literal['approve','reject','revoke']
    revision: int = Field(ge=1)
    strategy_id: str | None = Field(default=None, max_length=40)


class Ranking(Labels):
    action: Literal['publish','rollback']
    version: int = Field(ge=0)
    target: int | None = Field(default=None, ge=0)


def run(method, *args):
    try:
        store = LearningStore(review.services().get_settings())
        return method(store, *args)
    except LearningError as exc:
        raise HTTPException(exc.code, detail=exc.detail) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, detail='学习记录暂不可用，起草仍可按现有规则进行。') from None


def difference(original, final):
    """Bounded linear character-bigram distance. Keep only counts, never tokens."""
    def pairs(text):
        text = ' '.join(split_quoted_content(text)[0].split())
        return Counter(zip('^'+text, text+'$')) if text else Counter()
    a, b = pairs(original), pairs(final)
    if not a or not b:
        return dict(edit_ratio=None, removed=None, added=None)
    removed, added = sum((a-b).values()), sum((b-a).values())
    return dict(edit_ratio=round((removed+added)/(sum(a.values())+sum(b.values())), 4),
                removed=removed, added=added)


def is_support(t):
    return t.get('is_support') or t.get('role') == 'support'


def customer_id(t):
    if is_support(t) or t.get('profile_eligible') is False:
        return ''
    address = parseaddr(t.get('sender') or t.get('from') or '')[1].lower()
    return address if '@' in address else ''


def observed(view, message_id, salt):
    turns = (view or {}).get('turns', [])
    at = next((i for i,t in enumerate(turns) if t.get('id') == message_id and is_support(t)), None)
    if at is None:
        return None
    who = next((customer_id(t) for t in reversed(turns[:at]) if not is_support(t)), '')
    if not who:
        return None
    replies = [t for t in turns[at+1:] if customer_id(t) == who]
    return dict(group=digest(salt+who)[:32], customer_turns=sum(customer_id(t)==who for t in turns[:at]),
                followups=len(replies), followup_refs=[digest(salt+t['id'])[:24] for t in replies if t.get('id')][:100])


def evidence(store, tid, did, goal):
    from app.mail_sync import store as mirror
    from app.learning import split_for
    with review.archive().connection() as db:
        event = db.execute("""SELECT id,created_at,data FROM review_events WHERE thread_id=? AND draft_id=?
                              AND action='sent' ORDER BY created_at DESC LIMIT 1""", (tid,did)).fetchone()
        if not event:
            raise LearningError(404, '仅可评价有实际发送记录的回复。')
        sent = json.loads(event['data'])
        msg = sent.get('message_id')
        stats = observed(mirror().get(tid), msg, store.salt) if msg else None
        if not stats:
            raise LearningError(404, '当前邮箱未核对到这封已发送回复，请等待镜像同步。')
        original = db.execute("""SELECT id,data FROM review_events WHERE thread_id=? AND draft_id=?
                                AND action='generated' AND created_at<=? ORDER BY created_at DESC LIMIT 1""",
                              (tid,did,event['created_at'])).fetchone()
        generated = json.loads(original['data']) if original else {}
        # The confirmed send can adopt a different rewrite without saving.
        # Only follow the exact send or a committed edit, never a loose preview.
        adopted = db.execute("""
            SELECT p.id,p.data FROM review_events AS decision
            JOIN review_events AS p ON p.id=coalesce(json_extract(decision.data,'$.reviewed_preview_id'),
                CASE WHEN decision.action='sent' THEN json_extract(decision.data,'$.knowledge_generation_id') END)
                AND p.thread_id=decision.thread_id AND p.draft_id=decision.draft_id
                AND p.action IN ('generated_preview','replacement_preview')
                AND p.created_at<=decision.created_at
            WHERE decision.thread_id=? AND decision.draft_id=? AND decision.created_at<=?
                AND (decision.id=? OR decision.action='edited')
            ORDER BY (decision.id=?) DESC,decision.created_at DESC,decision.rowid DESC LIMIT 1
            """, (tid,did,event['created_at'],event['id'],event['id'])).fetchone()
        if adopted:
            original = adopted
            generated = json.loads(adopted['data'])
            generated['draft_reply'] = generated.get('preview_body','')
    meta = (generated.get('reply_focus_review') or {}).get('learning') or {}
    if meta.get('scope') and meta['scope'] != store.scope:
        raise LearningError(404, '生成记录所属邮箱不一致。')
    goals = meta.get('goals') or [meta.get('intent')]
    plan = generated.get('support_plan') or {}
    references = []
    for r in (generated.get('knowledge_references') or [])[:50]:
        if r.get('status') == 'ready' and r.get('id'):
            references.append(dict(id=digest(store.salt+str(r['id']))[:24], kind='product',
                                   version=r.get('version'), revision=r.get('revision')))
    for r in meta.get('cases', [])[:3]:
        references.append(dict(id=r['id'], version=r['version'], kind=r['kind']))
    model = meta.get('model') or generated.get('llm_model') or ''
    return {**stats, **difference(generated.get('draft_reply',''), sent.get('body','')),
            'generation_id':original['id'] if original else None, 'sent_id':event['id'],
            'split':split_for(stats['group']), 'original_intent':goals[goal-1] if goal<=len(goals) else None,
            'model':model if re.fullmatch(r'[a-zA-Z0-9._:/-]{1,120}', model) else '',
            'rules_version':meta.get('rules_version',''), 'ranking_version':meta.get('ranking_version'),
            'references':references, 'emotion':plan.get('current_emotion'), 'priority':plan.get('priority')}


def submit(store, payload, actor):
    return store.feedback(payload.model_dump(), evidence(store,payload.thread_id,payload.draft_id,payload.goal), actor)


def page(store, status, offset, limit, tid, did):
    from app.mail_sync import store as mirror
    result = store.records(status, offset, limit, tid, did)
    if not result['records']:
        return result
    # Follow-ups after grading are observable, never auto-label the goal.
    mail = mirror()
    with review.archive().connection() as db:
        for row in result['records']:
            event = db.execute("""SELECT json_extract(data,'$.message_id') FROM review_events
                                WHERE id=? AND thread_id=? AND draft_id=? AND action='sent'""",
                               (row['sent_id'],row['thread_id'],row['draft_id'])).fetchone()
            stats = observed(mail.get(row['thread_id']),event[0],store.salt) if event and event[0] else None
            if stats:
                row.update(followups=stats['followups'],followup_refs=stats['followup_refs'])
    return result


@router.get('/summary')
def summary(request: Request):
    return run(LearningStore.summary, request.state.actor['role']=='admin')


@router.get('/cases')
def cases(status: Literal['all','pending','approved','rejected','revoked']='all',
          offset: int=Query(0,ge=0), limit: int=Query(25,ge=1,le=100),
          thread_id: str=Query('',max_length=200), draft_id: str=Query('',max_length=200)):
    return run(page,status,offset,limit,thread_id,draft_id)


@router.post('/feedback')
def feedback(payload: Feedback, request: Request):
    return run(submit,payload,request.state.actor['id'])


@router.post('/cases/{identifier}/review', dependencies=[Depends(review.administrator)])
def decide(identifier: str, payload: Decision, request: Request):
    return run(LearningStore.review,identifier,payload.action,payload.revision,payload.strategy_id,request.state.actor['id'])


@router.post('/ranking', dependencies=[Depends(review.administrator)])
def rank(payload: Ranking, request: Request):
    return run(LearningStore.ranking,payload.action,payload.version,payload.target,request.state.actor['id'])
