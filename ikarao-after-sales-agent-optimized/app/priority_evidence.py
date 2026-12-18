"""Local evidence for inbox ranking. Does not send, change dispositions or use an LLM."""
from __future__ import annotations

import os
import re

HOUR = 3600000
# Positive buyer/support evidence wins over a sales pitch. A price list,
# a logo or a request for a quote alone gives no direction of trade.
_CUSTOMER = re.compile(
    r"\b(?:i|we)\s+(?:(?:want|need|would like|plan|wish) to (?:buy|order|purchase)|"
    r"(?:have |recently )?(?:bought|ordered|purchased)|(?:am|are) (?:interested in|looking to buy))\b|"
    r"\b(?:my|our) (?:package|order|refund|delivery|tracking|return|warranty|purchase)\b|"
    r"\b(?:your (?:price|quote|quotation|catalog|speakers?|products?)|quote (?:me|us)|"
    r"(?:can|could|would) you (?:quote|supply|sell|repair|replace|refund)|"
    r"defective|malfunction|not working|refund|repair|broken|won.t (?:turn|power)|no sound|stopped working|"
    r"cannot (?:use|connect)|can.t (?:use|connect)|not received|how (?:can|do) (?:i|we))\b|"
    r"(?:我|我们|我司)(?:想|需要|计划|希望)?(?:购买|采购|订购)|我的订单|无法开机|不能用|故障|退款|售后|维修|请给我报价",re.I)
_SELLER = re.compile(
    r"\b(?:we (?:are|manufacture|supply|produce|offer)|i (?:am|represent)|i.m|our (?:company|factory))"
    r".{0,90}\b(?:factory|manufacturer|supplier|exporter|speakers?|audio products?|products?|oem|manufacturer of)\b|"
    r"\b(?:our factory|we manufacture|we can (?:supply|offer|produce)|direct from (?:our )?factory)\b|"
    r"(?:我们|我司|本公司|我厂).{0,35}(?:厂家|工厂|生产|供应商|制造商)",re.I)
_OFFER = re.compile(r"\b(?:quotation|quote|price list|catalog(?:ue)?|your (?:logo|quantity|moq)|"
                    r"how many (?:pieces|units|pcs|do you)|wholesale|moq|oem|odm|free samples?|buy from us)\b|报价单|报价表|贵司采购|起订量|印标",re.I)
_PROMO = re.compile(r"\b(?:shop now|buy now|order now|save \d+%|limited.time offer|promo code|exclusive deal)\b|立即抢购|限时优惠",re.I)
_TEST = re.compile(r"^(?:(?:hi|hello)[,! ]*)?(?:this is (?:only |just )?a )?(?:test(?: (?:email|message|notification))?|"
                   r"(?:email|system|smtp|delivery) test|测试邮件|测试通知|邮件测试)"
                   r"(?:[\s.,!。！：:，-]*(?:please ignore|do not reply|no (?:action|reply|response) (?:is )?(?:required|needed|necessary)|无需回复|无需处理|请忽略))*[\s.!。！]*$",re.I)
_ACK = re.compile(r"\b(?:auto(?:matic|mated)?[ -]?(?:reply|response|acknowledgment)|out of (?:the )?office|"
                  r"this (?:is|was) an automated|automatically generated|do not reply to this (?:email|message))\b|自动回复|系统回执",re.I)
_RECEIPT = re.compile(r"(?:(?:hi|hello|dear) [^,\n]{1,50}[,\s]+)?(?:(?:thank you|thanks) for (?:contacting us|your (?:email|message))\W*)?"
                      r"(?:(?:we(?:.ve| have)? )?(?:received|got) (?:your|the) (?:email|message|request|ticket)|"
                      r"(?:your|the) (?:email|message|request|ticket) (?:has been |was )?received|"
                      r"received|noted|we (?:will|.ll) get back to you (?:soon|shortly)|收到|已收到您的邮件)[\s.!。！]*", re.I)


def customer_request(text):
    """Explicit buyer or support language takes precedence over a vendor classification."""
    return bool(_CUSTOMER.search(text) or re.search(
        r"\b(?:please |could you |can you |would you )(?:send|give|provide) (?:me|us) (?:a |an |your )?"
        r"(?:quote|quotation|catalog(?:ue)?|price list|wholesale pric(?:e|ing))\b|"
        r"\b(?:what (?:is|are)|please confirm) your (?:minimum order|wholesale pric(?:e|ing)|MOQ)\b|"
        r"\b(?:je (?:souhaite|voudrais|veux) acheter|nous (?:voudrions|souhaitons) acheter|"
        r"(?:ich|wir) (?:möchte[n]?|will|wollen).{0,55}kaufen|(?:quiero|queremos|quisiera) comprar|"
        r"(?:voglio|vorrei|vorremmo) (?:comprare|acquistare)|(?:ik wil|wij willen).{0,40}kopen)\b", text, re.I))


def low_priority(text, title=''):
    value = text.strip() or title.strip()
    if customer_request(value):
        return ''
    if _TEST.fullmatch(value) and (len(value)>4 or _TEST.fullmatch(title.strip())):
        return 'test_notice'
    if (_SELLER.search(value) and _OFFER.search(value)) or (
        _PROMO.search(value) and re.search(r"\bunsubscribe\b|取消订阅|退订", value, re.I)):
        return 'promotion'
    return ''


def substantive(turn, text):
    if turn.get('human_reply') is False or str(turn.get('auto_submitted') or '').lower() not in ('','no') or turn.get('auto_reply') or turn.get('is_auto_reply'):
        return False
    if not text:
        return bool(turn.get('attachments'))
    return not (_ACK.search(text) or _RECEIPT.fullmatch(text.strip()))


def waiting_start(turns, clean, closed):
    """Only established requests contribute age. Ignore sent auto-receipts and drafts."""
    from app.reply_quality import thanks_only
    first = None
    for turn in reversed(turns):
        if turn.get('is_draft') or turn.get('role') == 'draft':
            continue
        text = clean(turn.get('body'))
        if turn.get('is_support') or turn.get('role') == 'support':
            if substantive(turn, text):
                break
            continue
        if turn.get('profile_eligible') is False or turn.get('human_reply') is False:
            continue
        if closed.search(text) and not re.search(r"\?|？|\b(?:but|still|however|except)\b|但是|仍然", text, re.I):
            break
        nature = low_priority(text, turn.get('subject') or '')
        if nature == 'test_notice' or (nature == 'promotion' and turn is not turns[-1]) or thanks_only(text) or _ACK.search(text):
            continue
        if not text and not turn.get('attachments') and not turn.get('subject'):
            continue
        ms = turn.get('received_ms')
        if ms and (not first or ms < first):
            first = ms
    return first


def aging(rank, reason, action, start, now):
    if not start or not rank or rank == 1:
        return rank, reason, action, None, False
    elapsed = max(0, now - start)
    hours = int(elapsed // HOUR)
    floor = 5 if elapsed > 72*HOUR else 4 if elapsed > 48*HOUR else 3 if elapsed > 24*HOUR else 2
    if os.getenv('MAIL_PRIORITY_WAIT_CAP_4', '').lower() == 'true':
        floor = min(floor, 4)
    severe = elapsed >= 240*HOUR
    if floor > rank or severe:
        delay = '严重超时，' if severe else ''
        reason = f'{delay}已等待{hours}小时未获实质答复。' + (reason if rank>2 else '请优先回复该请求。')
    return max(rank, floor), reason, action, hours, severe

_REPLY = re.compile(r"\b(?:reply|respond|response|answer|let (?:me|us) know|(?:send|give|provide|share|receive|expect|need|want|request|with) (?:me |us )?(?:an? |your )?update|get back to (?:me|us)|hear (?:back )?from you)\b|回复|答复|反馈进展", re.I)
_DELIVERY = re.compile(r"\b(?:deliver(?:y|ed)?|arriv(?:e|es|al|ed)|reach (?:me|us)|get (?:it|here)|receiv(?:e|ed) (?:it|the (?:parcel|package)))\b|送达|到货|收到包裹", re.I)
_RESOLVE = re.compile(r"\b(?:resolve[ds]?|resolution|fix(?:ed)?|repair(?:ed)?|refund(?:ed)?|replace(?:ment)?|cancel(?:led)?)\b|解决|修好|退款|补发|换货", re.I)
_WINDOW = re.compile(r"\b(?:within|in|by|before|no later than|until)\b|(?:分钟|小时|天)内|之前|截至", re.I)
_TEMPLATE = re.compile(r"^(?:automatic (?:reminder|notice|message)|auto[ -]?reply|自动提醒|系统通知)\s*[:：]|\b(?:our (?:usual |normal )?response time|typically respond|please allow|delivery takes|was delivered|we usually reply)\b",re.I)


def deadline_kind(clause):
    # A conditional delivery date and a request for an update are different
    # obligations. Bind to the action closest to the time expression.
    before = _WINDOW.split(clause, 1)[0]
    for part in (before, clause):
        found = [(m.start(), kind) for regex,kind in ((_REPLY,'reply'),(_DELIVERY,'delivery'),(_RESOLVE,'resolve'))
                 for m in regex.finditer(part)]
        if found:
            return max(found)[1]
    return 'other'


def deadline_clauses(text):
    text=re.sub(r'(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)\.(?=\s+\d)',r'\1',text)
    # Mail transport folds long lines. Rejoin a wrapped time expression only.
    text=re.sub(r'(?i)\b(within|by|before|reply|respond|delivery|delivered|arrive|update) *\n[ \t]*(?=\w)',r'\1 ',text)
    for part in re.split(r'[!?;。！？；\n]|\.(?:\s+|$)', text):
        part=part.strip()
        if not part or _TEMPLATE.search(part):
            continue
        for clause in re.split(r'\s+(?:and|but)\s+(?=(?:please |if |we |you )?(?:reply|respond|deliver|resolve|refund|arrive|send)\b)',part,flags=re.I):
            yield clause


def named_date(text, base):
    from datetime import date
    months = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
    month = r'(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?'
    day = r'(\d{1,2})(?:st|nd|rd|th)?'
    year = r'(?:,?\s+(\d{4}))?\b'
    # "Marked out for delivery on Monday" describes tracking history.
    # Bind a named date to the actual cutoff, not the first date in the clause.
    cue=re.search(r'(?i)\b(?:by|before|until|no later than|deadline(?: is)?|due(?: on)?|expires?(?: on)?|need(?:ed)? (?:it )?on)\s+(?:(?:the (?:end|morning|evening) of |next )?(?:mon|tue|wed|thu|fri|sat|sun)\w*,?\s+)?(?=(?:'+month+r'\s+\d|\d{1,2}(?:st|nd|rd|th)?\s+'+month+r'))',text)
    if not cue:return None
    text=text[cue.end():]
    match = re.search(r'\b'+month+r'\s+'+day+year, text, re.I)
    if match:
        m,d,y=match.groups()
    else:
        match = re.search(r'\b'+day+r'\s+'+month+year, text, re.I)
        if not match:return None
        d,m,y=match.groups()
    num=months.index(m[:3].lower())+1
    target=date(int(y) if y else base.year,num,int(d))
    if not y and base.month==12 and num==1:
        target=target.replace(year=base.year+1)
    elif not y and (base.date()-target).days>31:
        return None
    return target
