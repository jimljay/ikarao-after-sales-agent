"""Message-bound inbox scores from the same local assessment used for drafting."""
from __future__ import annotations

import json
import sqlite3
import time
from app.priority_evidence import aging
from contextlib import closing
from pathlib import Path

from app.customer_history import identity
from app.stability_scope import scope_context
from app.support_plan import assess_turn
from app.turn_priority import VERSION, POLICY, best_deadline, authored, REPLY_PREFIX


def scoped_input(view, mid, mailbox):
    turns = []
    for turn in view.get('turns', []):
        if turn.get('is_draft') or turn.get('role') == 'draft':
            continue
        if turn.get('profile_eligible') is not False or turn.get('is_support') or turn.get('role') == 'support':
            turns.append(turn)
        if turn.get('id') == mid:
            break
    if not turns or turns[-1].get('id') != mid:
        return None
    latest = turns[-1]
    if latest.get('is_support') or latest.get('role') == 'support':
        return None
    email = identity({'turns':[latest]}, mailbox)
    if not email:
        return None
    if sum(len(t.get('body') or '') for t in turns)>160000:
        return None
    subject = latest.get('subject') or view.get('subject') or ''
    context = scope_context({'turns':turns,'sender_email':email,'subject':subject},mailbox)
    if context.get('manual_review_reason'):
        return None
    turns = context['turns']
    if not turns or turns[-1].get('id') != mid:
        return None
    body = turns[-1].get('body') or ''
    if (not authored(body) and (not subject or REPLY_PREFIX.search(subject))) or any(t.get('truncated') for t in turns):
        return None
    return context


def projection(view, summary, mailbox):
    mid = summary.get('latest_customer_message_id')
    result = {'priority_version':VERSION, 'priority_message_id':mid, 'business_priority':None,
              'priority_waiting_ms':None,'priority_code':None,'priority_deadline_ms':None,
              'priority_day_end_ms':None,'priority_deadlines':[],'priority_deadline_kind':'','priority_safety':'none'}
    if not mid or summary.get('reply_state') not in ('pending','replied','no_reply'):
        return result
    context = scoped_input(view,mid,mailbox)
    if not context:return result
    turns = context['turns']
    body = turns[-1].get('body') or ''
    from app.mail_outreach import campaign_only
    campaign = campaign_only(context, mailbox)
    _, procedure, plan = assess_turn(turns, body, context['subject'], mailbox, campaign=campaign)
    if procedure['disposition'] != 'no_reply' or plan.get('priority_code') in ('promotion','test_notice'):
        result.update({k:v for k,v in plan.items() if k.startswith('priority_')})
        result['business_priority'] = plan.get('priority')
        from app import ticket_triage
        rows=ticket_triage.source_rows(context)
        machine=bool(turns[-1].get('is_auto_reply') or turns[-1].get('auto_reply') or
                     str(turns[-1].get('auto_submitted') or '').lower() not in ('','no'))
        result['triage_input_hash']=ticket_triage.fingerprint(rows) if plan.get('priority_code') and not machine else ''
        if plan.get('priority_code') in ('routine','company','impact') and ticket_triage.local_decision(rows):
            result['priority_code']='return_decision'
            result['business_priority']=fields({**summary,**result},mid)['business_priority']
        if summary.get('reply_state')!='pending':
            result.update(priority_waiting_ms=None,priority_wait_hours=None,priority_severe_overdue=False)
            result['business_priority']=fields(result,mid)['business_priority']
    return result


def fields(summary, parent, now_ms=None):
    valid=bool(parent and summary.get('priority_version')==VERSION and summary.get('priority_message_id')==parent)
    code=summary.get('priority_code') if valid else None
    kind=summary.get('priority_deadline_kind','') if valid else ''
    due=summary.get('priority_deadline_ms') if valid else None
    day_end=summary.get('priority_day_end_ms') if valid else None
    safety=summary.get('priority_safety','none') if valid else 'none'
    if code in POLICY:
        windows=summary.get('priority_deadlines')
        if not windows and (due is not None or day_end is not None):
            windows=[(kind,due,day_end,bool(summary.get('priority_irreversible')))]
        rated,(kind,due,day_end,_)=best_deadline(code,windows,now_ms)
        rank,reason,action=POLICY[rated]
        if safety=='history' and summary.get('priority_transport'):
            if rated!='transport':reason=reason.rstrip('。')+'，同案曾报告设备安全异常。'
            action=POLICY['transport'][2]
    else:
        rank,reason,action=None,'当前来信资料不足，待评分。','请核对当前来信。'
    start=summary.get('priority_waiting_ms') if valid and summary.get('reply_state','pending')=='pending' else None
    from app.ticket_triage import combine, verified_kind
    semantic_rank,semantic_closed=combine(summary,parent,code,rank)
    if semantic_rank!=rank:
        reason=''
    if code=='closed' and semantic_rank>1 and summary.get('reply_state')=='pending':
        # A partial resolution can require another action even if local wording suggests closure.
        start=summary.get('latest_customer_ms') or start
    rank=semantic_rank
    if rank and code not in ('promotion','test_notice') and verified_kind(summary,parent)=='active_danger':
        safety='active'
        rank,reason,action=POLICY['danger']
    if semantic_closed:
        start=None
        action=POLICY['closed'][2]
    rank,reason,action,hours,severe=aging(rank,reason,action,start,time.time()*1000 if now_ms is None else now_ms)
    override=summary.get('priority_override') or {}
    if not parent or override.get('message_id')!=parent:
        override={}
    manual=override.get('priority') is not None
    return dict(business_priority=override['priority'] if manual else rank,
                priority_reason=override['reason'] if manual else reason,priority_action=action,
                priority_safety=safety,priority_source='manual' if manual else 'automatic',
                priority_revision=override.get('revision',''),priority_deadline_ms=due,priority_day_end_ms=day_end,
                priority_deadline_kind=kind,
                priority_wait_hours=hours,priority_severe_overdue=severe,priority_automatic=rank)


def local_rating(path,mailbox,tid,mid):
    """View existing mirror evidence without initializing a database or another mailbox."""
    if not tid or not mid or not Path(path).is_file():return None
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_threads'").fetchone():return None
        row=db.execute("SELECT summary FROM mail_threads WHERE mailbox=? AND id=?",(mailbox.lower(),tid)).fetchone()
    if not row:return None
    summary=json.loads(row[0])
    if summary.get('latest_customer_message_id')==mid and summary.get('priority_version')==VERSION:
        return fields(summary,mid)
