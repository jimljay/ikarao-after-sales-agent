"""Message-bound inbox scores from the same local assessment used for drafting."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from app.customer_history import identity
from app.stability_scope import scope_context
from app.support_plan import assess_turn
from app.turn_priority import VERSION, POLICY, effective, authored, REPLY_PREFIX


def projection(view, summary, mailbox):
    mid = summary.get('latest_customer_message_id')
    result = {'priority_version':VERSION, 'priority_message_id':mid, 'business_priority':None,
              'priority_waiting_ms':None}
    if not mid or summary.get('reply_state') not in ('pending','replied','no_reply'):
        return result
    turns = []
    for turn in view.get('turns', []):
        if turn.get('is_draft') or turn.get('role') == 'draft':
            continue
        if turn.get('profile_eligible') is not False or turn.get('is_support') or turn.get('role') == 'support':
            turns.append(turn)
        if turn.get('id') == mid:
            break
    if not turns or turns[-1].get('id') != mid:
        return result
    latest = turns[-1]
    if latest.get('is_support') or latest.get('role') == 'support':
        return result
    email = identity({'turns':[latest]}, mailbox)
    if not email:
        return result
    if sum(len(t.get('body') or '') for t in turns)>160000:
        return result
    subject = latest.get('subject') or view.get('subject') or ''
    context = scope_context({'turns':turns,'sender_email':email,'subject':subject},mailbox)
    if context.get('manual_review_reason'):
        return result
    turns = context['turns']
    if not turns or turns[-1].get('id') != mid:
        return result
    stamps = []
    for turn in reversed(turns):
        if turn.get('is_support') or turn.get('role') == 'support':
            break
        if turn.get('received_ms'):
            stamps.append(int(turn['received_ms']))
    result['priority_waiting_ms'] = min(stamps,default=None)
    body = turns[-1].get('body') or ''
    if (not authored(body) and (not subject or REPLY_PREFIX.search(subject))) or any(t.get('truncated') for t in turns):
        return result
    _, procedure, plan = assess_turn(turns,body,context['subject'],mailbox)
    if procedure['disposition'] != 'no_reply':
        result.update({k:v for k,v in plan.items() if k.startswith('priority_')})
        result['business_priority'] = plan.get('priority')
    return result


def fields(summary, parent, now_ms=None):
    valid=bool(parent and summary.get('priority_version')==VERSION and summary.get('priority_message_id')==parent)
    code=summary.get('priority_code') if valid else None
    due=summary.get('priority_deadline_ms') if valid else None
    day_end=summary.get('priority_day_end_ms') if valid else None
    safety=summary.get('priority_safety','none') if valid else 'none'
    if code in POLICY:
        rated=effective(code,due,summary.get('priority_irreversible'),now_ms,day_end)
        rank,reason,action=POLICY[rated]
        if safety=='history' and summary.get('priority_transport'):
            if rated!='transport':reason=reason.rstrip('。')+'，同案曾报告设备安全异常。'
            action=POLICY['transport'][2]
    else:
        rank,reason,action=None,'当前来信资料不足，待评分。','请核对当前来信。'
    override=summary.get('priority_override') or {}
    if not parent or override.get('message_id')!=parent:
        override={}
    manual=override.get('priority') is not None
    return dict(business_priority=override['priority'] if manual else rank,
                priority_reason=override['reason'] if manual else reason,priority_action=action,
                priority_safety=safety,priority_source='manual' if manual else 'automatic',
                priority_revision=override.get('revision',''),priority_deadline_ms=due,priority_day_end_ms=day_end,
                priority_automatic=rank)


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
