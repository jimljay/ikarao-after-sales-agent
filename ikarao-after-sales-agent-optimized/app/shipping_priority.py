"""Bounded shipping evidence used only for the inbox priority, never order actions."""
import re

from app.priority_evidence import deadline_clauses

def _pattern(value):
    return re.compile(value, re.I | re.X)


ESTIMATE = _pattern(r"""
    \b(?:estimate[ds]?|expect(?:ed)?|likely|typically|usually|whether|wondering|how\ long|how\ soon)\b
    | \b(?:will|would|could|can|does|should|might|is)\b.{0,70}
       \b(?:arriv\w*|deliver\w*|get\ here|reach\ me|receiv\w*)\b
    | 预计|大概|能否到|能到吗|能不能到
""")
TRANSPORT = _pattern(r"\b(?:deliver\w*|arriv\w*|ship\w*|carrier|warehouse|transit|receiv\w*|get\ here|reach\ me)\b|送达|到货|收到|物流")
OBLIGATION = _pattern(r"""
    \b(?:must|need(?:ed)?\ (?!to\ know|to\ check|to\ ask)|in\ time\ for\ (?:my|our)|promised|overdue|late|
         delay(?:ed)?|no\ later\ than|deadline|refund|dispute|guaranteed|following\ up)\b
    | \bfor\ (?:my|our|a|an|the)\ (?:event|wedding|party|performance|concert)\b
    | \b(?:please\ )?(?:reply|respond|call|update\ me)\ (?:by|within|before)\b
    | 必须|务必|需要在|来不及|误了|演出|婚礼|承诺|逾期|延误|退款|限期
""")

HYPOTHETICAL_ORDER = _pattern(r"""
    \b(?:if|suppos(?:e|ing))\s+(?:I|we)\s+(?:decide\ to\ )?(?:place\ (?:an?|my|the)\ order|order|buy|purchase)\b
    | 如果.{0,10}(?:下单|购买)|假如.{0,10}下单
""")


def timing_evidence(text):
    """Exclude mere transport estimates from cutoff evidence. Keep other requests."""
    clauses = list(deadline_clauses(text))
    retained = [c for c in clauses if not (
        (TRANSPORT.search(c) and ESTIMATE.search(c) or HYPOTHETICAL_ORDER.search(c))
        and not OBLIGATION.search(c))]
    return text if len(retained) == len(clauses) else '\n'.join(retained)


ADDRESS = _pattern(r"\b(?:address|destination)\b|收货地址|送货地址|地址")
EDIT_ADDRESS = _pattern(r"""
    \b(?:change|correct|update|amend|fix|edit|redirect|reroute)\s+
      (?:(?:my|our|the|this|its|his|her|their|incorrect|shipping|delivery|order|mailing|street|postal|registered)\s+)*
      (?:address|destination)\b
    | \b(?:get|have|need|want)\b.{0,35}\baddress\s+(?:to\ be\ )?(?:changed|corrected|updated|amended|fixed)\b
    | (?:修改|更改|更正|改一下|改成|改正).{0,8}地址|改址
""")
STOP = _pattern(r"\b(?:cancel|hold|intercept|stop|recall|reroute|redirect)\b.{0,50}\b(?:order|parcel|package|shipment|shipping|dispatch|it)\b|取消订单|拦截|暂缓发货|停止发货")
WINDOW = _pattern(r"""
    \b(?:before|prior\ to)\b.{0,44}\b(?:ship\w*|dispatch\w*|fulfill\w*|fulfil\w*|leaves?|pickup|handoff)\b
    | \b(?:not\ (?:yet\ )?|hasn['’]t\ (?:yet\ )?|un)(?:shipped|dispatched|fulfilled)\b
    | \b(?:just\ (?:placed|ordered)|placed\ (?:my|this|the)\ order\ just\ now)\b
    | 发货前|出库前|尚未发货|还没发货|未发货|刚下单
""")
KNOWN_DISPATCH = _pattern(r"""
    \b(?:(?:will|is\ scheduled\ to|is\ due\ to)\ (?:ship|dispatch|leave)|
        (?:dispatch|pickup|carrier\ collection|shipping\ cutoff|dispatch\ cutoff)\ (?:is|at|in))\b
    | (?:确认|定于|确定).{0,18}(?:出库|发货|取件)|(?:出库|发货|取件)(?:时间)?(?:定于|确定在)
""")
SPECULATIVE = _pattern(r"\b(?:might|maybe|if|whether|assuming|think|probably|possibly|could|hope|expected|will\ it)\b|可能|猜|如果|预计")
REQUEST = _pattern(r"""
    \b(?:please|need|want|must|request(?:ing)?|would\ like|(?:could|can|would|will)\ you|
        how\ (?:do|can)\ I|help\ me)\b|^\s*(?:change|correct|update|cancel|hold|intercept|stop)\b
    | 请|希望|需要|帮我|要求|我要
""")
NEGATED = _pattern(r"""
    \b(?:do\ not|don['’]t|no\ (?:need|longer)|never)\b.{0,40}
        \b(?:change|cancel|correct|update|hold|intercept|stop|redirect)\b
    | \b(?:was|were|already|has\ been|have\ been)\s+(?:already\s+)?(?:changed|updated|corrected|cancell?ed)\b
    | 不要(?:改|取消|拦截)|无需(?:改|取消|拦截)|已(?:经)?(?:改好|更正)
""")

IN_TRANSIT = _pattern(r"""
    \b(?:already\ (?:shipped|dispatched|delivered)|has\ (?:already\ )?(?:shipped|left))\b
    | 已(?:经)?(?:发货|出库|签收)
""")


def shipping_action(text):
    text = ' '.join(text.split())
    if not (WINDOW.search(text) or KNOWN_DISPATCH.search(text)) or IN_TRANSIT.search(text):
        return False
    address_context = bool(ADDRESS.search(text))
    for sentence in deadline_clauses(text):
        if HYPOTHETICAL_ORDER.search(sentence):
            continue
        for part in re.split(r'[,，]?\s*\b(?:but|instead)\b|但是|不过', sentence, flags=re.I):
            if NEGATED.search(part) or not REQUEST.search(part):
                continue
            if STOP.search(part) or EDIT_ADDRESS.search(part):
                return True
            if address_context and re.search(r'\b(?:change|update|correct) it\b', part, re.I):
                return True
    return False


def dispatch_cutoffs(text):
    for clause in deadline_clauses(text):
        match = KNOWN_DISPATCH.search(clause)
        if match and not SPECULATIVE.search(clause):
            # Bind the time to dispatch, not to a separate request for a response.
            tail = clause[match.start():]
            yield re.split(r'[,;]|\b(?:and|but|please|so)\b', tail, maxsplit=1, flags=re.I)[0]
