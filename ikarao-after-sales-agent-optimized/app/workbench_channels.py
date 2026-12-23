"""Only the verified workspace Gmail mailbox is enabled. Never infer routing from an order."""
import os
from email.utils import getaddresses
from fastapi import HTTPException
from app import review_routes as review


def official(view):
    mailbox=review.services().get_settings().support_email.casefold()
    sender=view.get('from_address','')
    addresses=[addr.casefold() for _,addr in getaddresses([sender])] if sender else []
    return (view.get('outgoing_channel','') in ('','official') and
            (not sender or addresses==[mailbox]) and
            (not view.get('new_mail') or (not view.get('thread_has_messages', bool(view.get('turns'))) and
             view.get('outgoing_channel')=='official' and bool(sender))))


def require_channel(channel,actor,compose=False):
    if channel!='official' or actor.get('role') not in ('staff','admin') or not actor.get('active',True):
        raise HTTPException(403,detail='当前邮箱渠道未启用或无权操作。')
    if compose:
        review.services().require_gmail()


def require_source(view,actor):
    require_channel('official',actor)
    if not official(view):
        raise HTTPException(409,detail='草稿发件邮箱或归属不一致，无法从当前账号发出。')


def label():
    from app.mailboxes import current
    return current.get().box['channel'] if current.get() else '官网邮箱'


def attributes(view):
    allowed=official(view)
    return dict(channel='official' if allowed else 'unknown',channel_label=label() if allowed else '未确认',
                channel_reason='' if allowed else '发件邮箱未核实',channel_url=None,
                can_send=allowed and os.getenv('HUMAN_SEND_ENABLED','').lower()=='true')


def capabilities(connected):
    s=review.services().get_settings()
    return {'channels':[dict(id=key,label=label,mailbox=s.support_email if key=='official' else None,
                             available=key=='official' and connected,can_compose=key=='official' and connected,
                             can_send=key=='official' and connected and os.getenv('HUMAN_SEND_ENABLED','').lower()=='true',
                             reason=('' if connected else '邮箱尚未连接') if key=='official' else '独立邮箱未启用')
                         for key,label in [('official',label()),('amazon','Amazon'),('shopify','Shopify')]],
            'ai_available':bool(s.llm_api_key),'sorts':['newest','oldest','waiting']}


def activation():
    from app.company_device_lookup import result
    return result('unconfigured')
