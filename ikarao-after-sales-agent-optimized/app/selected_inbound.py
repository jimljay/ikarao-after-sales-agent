"""Bind a list selection to one customer message in its authenticated mailbox."""
from fastapi import HTTPException

from app.email_parser import should_skip_message


def is_customer(turn, mailbox):
    if turn.get('is_support') or turn.get('role') in ('support','draft') or turn.get('is_draft'):
        return False
    if turn.get('profile_eligible') is False:
        return False
    headers={'from':turn.get('sender') or turn.get('from',''), 'subject':turn.get('subject','')}
    return not should_skip_message(headers, mailbox)[0]


def conflict(state):
    reasons={
        'newer_customer_message':'该会话已有新的客户来信，原来信未作处置。请刷新并核对新来信。',
        'already_replied':'客服已回复这封来信，请在已回复中核对。',
        'not_replyable':'所选消息当前不可按待回复来信处理，请刷新核对。',
    }
    return HTTPException(409,detail=reasons[state],headers={'X-Reply-State':state})


def select(view, mailbox, tid, mid):
    if view.get('thread_id')!=tid:
        raise HTTPException(404,detail='当前邮箱没有所选会话。')
    turns=view.get('turns') or []
    customer_turns=[t for t in turns if is_customer(t,mailbox)]
    selected=next((t for t in customer_turns if t.get('id')==mid),None)
    if not selected:
        raise HTTPException(404,detail='当前邮箱的此会话没有所选客户来信。')
    latest=customer_turns[-1]
    # The mirror summary was computed from raw labels and headers. Older snapshots
    # lack Auto-Submitted on outbound turns; the summary still distinguishes them.
    current=view.get('latest_customer_message_id') or latest.get('id')
    state=view.get('reply_state')
    if not state:
        last_customer_index=next(i for i,t in enumerate(turns) if t is latest)
        replied=any((t.get('is_support') or t.get('role')=='support') and t.get('human_reply',True)
                    for t in turns[last_customer_index+1:])
        state='replied' if replied else 'pending'
    return {**view,'selected_message_id':mid,'selected_message':selected,
            'latest_customer_message_id':current,'reply_state':state}


def require_pending(view,mid):
    if view.get('latest_customer_message_id')!=mid:
        raise conflict('newer_customer_message')
    if view.get('reply_state')=='replied':
        raise conflict('already_replied')
    if view.get('reply_state') not in ('pending','no_reply'):
        raise conflict('not_replyable')

def pending_selection(view, mailbox, tid, mid):
    if view.get('thread_id')==tid and view.get('latest_customer_message_id'):
        require_pending(view,mid)
    chosen=select(view,mailbox,tid,mid)
    require_pending(chosen,mid)
    return chosen
