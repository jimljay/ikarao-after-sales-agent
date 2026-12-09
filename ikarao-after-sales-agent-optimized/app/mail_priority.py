"""Message-bound inbox scores from the same local assessment used for drafting."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from app.customer_history import identity
from app.emotion_guardrails import clean_customer_text
from app.stability_scope import scope_context
from app.support_plan import assess_turn


def projection(view, summary, mailbox):
    mid = summary.get('latest_customer_message_id')
    result = {'priority_version':1, 'priority_message_id':mid, 'business_priority':None,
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
    if not clean_customer_text(body).strip() or any(t.get('truncated') for t in turns):
        return result
    _, procedure, plan = assess_turn(turns,body,context['subject'],mailbox)
    if procedure['disposition'] != 'no_reply':
        result['business_priority'] = plan['priority']
    return result


def accepted_scores(path, keys):
    """Read only exact-parent scores, including pre-index review databases."""
    if not keys or not Path(path).is_file():
        return {}
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='review_events'").fetchone():
            return {}
        # One indexed lookup per matching thread/parent. Historical review databases
        # are physically separated by mailbox. Never pull full draft bodies into Python.
        rows=db.execute("""
          WITH wanted(tid,mid) AS (
            SELECT json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(?)
          )
          SELECT w.tid,w.mid, json_extract(e.data,'$.support_plan.priority') FROM wanted w
          JOIN review_events e ON e.rowid=(
            SELECT r.rowid FROM review_events r WHERE r.thread_id=w.tid
              AND r.action IN ('generated','edited')
              AND json_extract(r.data,'$.parent_message_id')=w.mid
            ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1)
          WHERE json_type(e.data,'$.support_plan.priority')='integer'
            AND json_extract(e.data,'$.support_plan.priority') BETWEEN 1 AND 5
          """,(json.dumps(keys),))
        return {(tid,mid):score for tid,mid,score in rows}
