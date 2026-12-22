"""Current-inbound business priority. Only compact, controlled evidence is persisted."""
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, time as day_time, timedelta
from email.utils import parsedate_to_datetime

from app.emotion_guardrails import ACTIVE_FIRE_PATTERNS, SAFETY_ESCALATION_PATTERNS, clean_customer_text

from app.priority_evidence import (aging, deadline_clauses, deadline_kind, low_priority,
                                   named_date, substantive, waiting_start)

from app.shipping_priority import dispatch_cutoffs, shipping_action, timing_evidence

VERSION = 8
HOUR = 3600000
RETURN = re.compile(r'\b(?:return(?:ing)?|ship(?:ping)? (?:it|the unit) back|drop[ -]?off|prepaid|return label|rma|ups|fedex|courier|pack(?:ing)? (?:it|the|my)|box it up)\b|退运|退货|面单|寄回|交寄|取件|装箱|投递',re.I)
PENDING = re.compile(r'\b(?:waiting|still need|not (?:yet )?(?:received|arrived)|any update|where is|checking in|following up|when will|status)\b|等(?:待|着)|未收到|没收到|进度|何时|催',re.I)
PROMISE = re.compile(r"\b(?:we|i)(?:['’]ll| will| promised to| agreed to)\b|\b(?:you (?:said|promised|agreed)|was promised)\b|我们会|我会|答应|承诺",re.I)
COMPANY = re.compile(r'\b(?:attached|provided|submitted|sent (?:the|my|you)|sent .*back|returned the|please (?:process|send|issue)|approved|replacement arranged|received the replacement)\b|已(?:经)?(?:附|提供|提交|寄回)|已同意换|请(?:办理|发送|补发)',re.I)
IMPACT = re.compile(r"\b(?:won['’]?t|can(?:no|')t|cannot|unable to|does(?:n['’]?t| not)|no longer|no (?:sound|power)|unusable|dead on arrival|stopped working)\b|无法|不能开机|没声音|用不了|无法充电|无法启动",re.I)
FAILED = re.compile(r'\b(?:still (?:fails?|broken|silent|not working|doesn.t work)|(?:twice|three times|several times|repeatedly|multiple times)|nothing (?:has )?worked|again.{0,25}no (?:reply|response|sound))\b|多次|反复|仍然.{0,8}(?:无效|无法)|试了.{0,4}次',re.I)
LATE = re.compile(r'\b(?:overdue|past due|missed (?:the|your) deadline|promised.{0,55}(?:ago|yesterday|last week)|was due (?:yesterday|last)|days? past)\b|逾期|已过期|承诺.{0,8}(?:昨天|上周)|超过.{0,6}承诺',re.I)
END = re.compile(r'\b(?:works? now|working (?:now|again)|(?:issue|problem) (?:is |has been )?(?:fixed|resolved)|(?:all|everything) (?:is |has been )?(?:fixed|sorted|resolved)|nothing else|all good|no further help)\b|已(?:经)?(?:解决|修好)|现在正常|不用再处理',re.I)
IRREV = re.compile(r'\b(?:last (?:chance|day)|final (?:deadline|chance)|(?:return|appeal|claim|dispute|filing|refund) (?:window|deadline)|flight (?:leaves|departs)|lose (?:my|our|the) (?:right|eligibility)|expires?|nonrefundable)\b|最后机会|申诉期限|退货窗口|错过就|失去资格|不可延期',re.I)
DUE = re.compile(r'\b(?:deadline|by|before|must|need|due|expires?|starts?|ends?|closes?|promised|will send)\b|截止|到期|之前|必须|演出|承诺|需在',re.I)
NEAR = re.compile(r'\b(?:today|tomorrow|tonight|this (?:weekend|afternoon|evening)|within (?:an?|one) hour)\b|今天|明天|今晚|本周末',re.I)
DANGER = re.compile(r'\b(?:too hot to (?:touch|handle)|(?:is|was|got|still|getting|currently|feels?) (?:very |extremely |dangerously )?hot(?:ter)?|scalding|electrocut\w*|(?:was|am|is|got) (?:burned|burnt|shocked|injured)|injured (?:me|my)|burned my|burnt my|battery (?:swelled|is swelling))\b|烫手|发热|电到|电伤|烫伤|受伤|灼伤',re.I)
NEG = re.compile(r"(?:\b(?:no(?: longer| more| signs? of)?|not(?: currently| presently| any| actively)?|without|never|stopped|isn['’]t|wasn['’]t|didn['’]t|doesn['’]t)(?:\s+(?:any|more|visible|signs? of|see|smell|of|any more))?\s*$|(?:没有|并未|未见|不再|没有再|无|停止|不是|不)\s*$)",re.I)
PAST = re.compile(r'\b(?:used to|previously|originally|earlier incident|last (?:week|month|night)|as (?:previously )?reported|yesterday)\b|此前|曾经|上周|之前|先前|昨天',re.I)
CURRENT_TIME = re.compile(r'\b(?:right now|now|today|currently)\b|现在(?:又)?|今天(?:又)?|目前|当前', re.I)
_ZH_SUBJECT = r'(?:机器|设备|音箱|电池|电源|麦克风|它|我们?|这台|这个)'
_CLAUSE_SUBJECT = rf'(?:\b(?:it|i|we|you|he|she|they|there|(?:the|my|our|this|that|your)\s+\w+)\b|{_ZH_SUBJECT})'
_CURRENT_BEFORE_HAZARD = re.compile(
    r'\b(?:am|is|are|(?:has|have) been|still|currently|just started|now|today)\s*$'
    rf'|(?:正在|仍在|现在|今天|目前|当前)\s*(?:{_ZH_SUBJECT}\s*)?又?\s*$', re.I,
)
_TIME_FRAME = rf'(?:{PAST.pattern}|{CURRENT_TIME.pattern})'
_CLAUSE_START = (
    rf'(?:{_CLAUSE_SUBJECT}|{_TIME_FRAME}|'
    r'\b(?:am|is|are|has|have|on fire|no (?:issues?|problems?)|works? fine)\b)'
)
HAZARD_CLAUSE = re.compile(
    r'[.;!?。；！？\n]|\b(?:but|however|although|whereas)\b|但是|但'
    rf'|\band\s+(?={_CLAUSE_START})'
    rf'|(?P<comma>[,，])\s*(?:and\s+)?(?={_CLAUSE_START})'
    rf'|(?P<activity>\b(?:after|before|since|while|when)\s+(?={_CLAUSE_SUBJECT}|{_TIME_FRAME}|\w+ing\b)|\bfollowing\s+)',
    re.I,
)
SAFE_HANDOVER = re.compile(r'\b(?:safely (?:returned|disposed of)|(?:old (?:unit|device)|it) (?:was |has been )?(?:collected|picked up|returned)|handed (?:it|the unit) over)\b|已安全(?:退回|处理)|旧机已(?:回收|退回)',re.I)
REPLY_PREFIX = re.compile(r'^\s*(?:(?:re|aw|sv|回复|答复)\s*[:：])',re.I)
RECUR = re.compile(r"\b(?:it(?:'s| is)? (?:happening|doing (?:it|that)) again|(?:same (?:thing|issue|problem)|it) (?:just )?(?:happened|started|returned) again)\b|又出现同样|同样.{0,4}又发生",re.I)


def authored(body):
    text=re.split(r'(?im)^\s*(?:--\s*$|sent from my\b|on .{1,300} wrote:|在.{1,150}写道[:：]|-{2,}\s*(?:original|forwarded) message)',body or '',maxsplit=1)[0]
    text='\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('>'))
    signoff=re.search(r'(?im)^\s*(?:best regards|kind regards|sincerely|met vriendelijke groet|cordialement|此致)[,，!！]?\s*$',text)
    if signoff:
        tail=text[signoff.end():].strip()
        if (len(tail)<200 and not re.search(r"(?i)\b(?:I|it|there|device|battery)\s+(?:am|is|was|started|still|just)|p\.?s\.?[:：]|[?？]|设备|机器",tail)):
            text=text[:signoff.start()]
    return clean_customer_text(text)


def _hazard_clauses(text):
    start = 0
    for boundary in HAZARD_CLAUSE.finditer(text):
        clause = text[start:boundary.start()].strip()
        # A leading time phrase dates the predicate after the comma.
        if boundary['comma'] and (PAST.fullmatch(clause) or CURRENT_TIME.fullmatch(clause)):
            continue
        # A dated activity can date an otherwise undated hazard, as in
        # "it sparked while charging yesterday".
        if boundary['activity'] and not CURRENT_TIME.search(clause):
            continue
        yield clause
        start = boundary.end()
    yield text[start:].strip()


def _hazard_concept(mention):
    """Group synonymous reports across languages and inflections."""
    word = mention.casefold()
    if re.search(r'smok|fumée|冒烟', word):
        return 'smoke'
    if re.search(r'spark|火花', word):
        return 'spark'
    if re.search(r'explod|爆炸', word):
        return 'explosion'
    if re.search(r'fire|flame|起火|着火|烧毁', word):
        return 'fire'
    if 'melt' in word:
        return 'melt'
    if re.search(r'burn|烧焦|烫伤|灼伤', word):
        return 'burn'
    if re.search(r'shock|electrocut|漏电|电到|电伤', word):
        return 'shock'
    if re.search(r'hot|heat|scald|烫手|发热|发烫|过热', word):
        return 'heat'
    if re.search(r'swell|swoll|鼓包', word):
        return 'swell'
    return 'injury'


@dataclass
class _Hazards:
    active_concepts: set[str] = field(default_factory=set)
    history_concepts: set[str] = field(default_factory=set)
    denied_concepts: set[str] = field(default_factory=set)
    fire_concepts: set[str] = field(default_factory=set)


def _hazards(text):
    """Negation and event time are scoped to the matching clause."""
    result = _Hazards()
    for clause in _hazard_clauses(text):
        for pattern in (*SAFETY_ESCALATION_PATTERNS,DANGER):
            for hit in pattern.finditer(clause):
                concept = _hazard_concept(hit[0])
                before=clause[:hit.start()]
                after=clause[hit.end():]
                # A negated list can share a single 'no', as in 'no sparks or smoke'.
                listed=re.search(r"(?i)(?:\b(?:no|without)\b|没有|并无)\s*(?:(?:smok\w*|sparks?|flames?|overheating|火花|冒烟|过热)(?:\s*(?:,|or|and|、|或|和)\s*))+?$",before)
                if listed or NEG.search(before):
                    # A denial about one device may leave the subject's hazard active on another.
                    if not re.search(r'(?i)\b(?:only|except|instead|rather|but)\b|只是|而是|除了', after):
                        result.denied_concepts.add(concept)
                    continue
                if re.search(r'\b(?:if|in case of|what if|risk of)\b[^,]{0,35}$|如果.{0,12}$',before,re.I):
                    continue
                if re.match(r'\s+(?:has |have |is )?(?:stopped|gone|ended)\b',after,re.I):
                    result.history_concepts.add(concept)
                    continue
                # Some matches include the verb, as in "is dangerously hot".
                ongoing = bool(
                    re.search(r'\b(?:am|is|are|still|currently|getting|feels?)\b', hit[0], re.I)
                    and not re.search(r'\b(?:was|were|got|used to|previously)\s*$', before, re.I)
                    and not (re.match(r'(?:still|currently)\b', hit[0], re.I)
                             and re.search(r'\b(?:yesterday|last\s+\w+)\s*$', before, re.I))
                )
                present_after = bool(re.match(
                    r'\s+(?:(?:am|is|are)(?:\s+(?:still|currently|actively|really|very|now))?\s+(?:\w+ing|hot|burning|smoking|sparking|melting|swelling|out|visible|present|coming|happening|on\s+fire)\b'
                    r'|(?:has|have)\s+(?:just\s+|still\s+)?been\b'
                    r'|(?:keeps?|continues?)\b)',
                    after, re.I,
                ))
                # Recurrence alone can also be historical ("sparked again yesterday").
                present = (ongoing or present_after or _CURRENT_BEFORE_HAZARD.search(before)
                           or re.match(rf'\s*(?:again\s+)?(?:{CURRENT_TIME.pattern}|正在|仍在)',after,re.I))
                if PAST.search(clause) and not present:
                    result.history_concepts.add(concept)
                else:
                    result.active_concepts.add(concept)
                    if pattern in ACTIVE_FIRE_PATTERNS:
                        result.fire_concepts.add(concept)
    return result


def hazards(text):
    result = _hazards(text)
    return bool(result.active_concepts), bool(result.history_concepts), bool(result.fire_concepts)


def incident(turns,latest,subject):
    text=authored(latest)
    prior=[authored(t.get('body')) for t in turns[:-1] if not (t.get('is_support') or t.get('role')=='support')]
    title=authored(subject)
    inherited=bool(REPLY_PREFIX.search(title)) or bool(prior and any(
        REPLY_PREFIX.sub('',t.get('subject') or '').strip().casefold()==REPLY_PREFIX.sub('',title).strip().casefold()
        for t in turns[:-1]))
    body = _hazards(text)
    heading = _hazards(title)
    history = (body.history_concepts or heading.history_concepts or (inherited and heading.active_concepts)
               or any(any(hazards(v)[:2]) for v in prior))
    # Only the matching incident can be dated or denied by the body.
    fresh = set() if inherited else heading.active_concepts - body.denied_concepts - body.history_concepts
    active = body.active_concepts or fresh or (history and RECUR.search(text))
    fire = bool(body.fire_concepts or (fresh & heading.fire_concepts))
    return ('active' if active else 'history' if history else 'none'),fire,text,('' if inherited else title)


def _exact_deadline(text,turn):
    """Anchor exact intervals to message receipt; calendar times need a known offset."""
    stamp=turn.get('received_ms') or 0
    match=re.search(r'\b(?:in|within)\s+(\d{1,3}|an?|one|two)\s+(minutes?|hours?|days?)\b|(\d{1,3})\s*(分钟|小时|天)(?:后|内)',text,re.I)
    if match and stamp:
        n=match[1] or match[3]
        n=int(n) if n.isdigit() else {'a':1,'an':1,'one':1,'two':2}[n.lower()]
        unit=(match[2] or match[4]).lower()
        return int(stamp+n*(60000 if unit.startswith('min') or unit=='分钟' else HOUR if unit.startswith('hour') or unit=='小时' else 24*HOUR))
    iso=re.search(r'\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})\b',text,re.I)
    try:
        if iso:return int(datetime.fromisoformat(iso[0].upper().replace('Z','+00:00')).timestamp()*1000)
        absolute=re.search(r'\b(\d{4}-\d{2}-\d{2})\s+(?:at\s+)?(\d{1,2}:\d{2})\s*(UTC|GMT|Z|[+-]\d{2}:?\d{2})\b',text,re.I)
        if absolute:
            offset=absolute[3].upper()
            if offset in ('UTC','GMT','Z'):offset='+00:00'
            value=datetime.fromisoformat(absolute[1]+'T'+absolute[2].zfill(5)+offset)
            return int(value.timestamp()*1000)
        base=parsedate_to_datetime(turn.get('date',''))
        if base.tzinfo is None:return None
        day=re.search(r'\b(today|tomorrow)\b|今天|明天',text,re.I)
        clock=re.search(r'(?:\b(?:at|by|before)\s+)?\b(\d{1,2})(?::(\d{2})\s*(am|pm)?|\s*(am|pm))\b',text,re.I)
        if day and clock:
            hour=int(clock[1]);meridian=clock[3] or clock[4]
            if meridian:
                if not 1<=hour<=12:return None
                hour=hour%12+12*(meridian.lower()=='pm')
            when=base.replace(hour=hour,minute=int(clock[2] or 0),second=0,microsecond=0)
            if day[0].lower() in ('tomorrow','明天'):when+=timedelta(days=1)
            return int(when.timestamp()*1000)
    except (TypeError,ValueError,OverflowError):
        pass
    return None


def deadline_items(text,turn):
    """Keep action, precision and consequence together. A day is never an invented exact time."""
    for clause in deadline_clauses(timing_evidence(text)):
        kind=deadline_kind(clause)
        if not DUE.search(clause) and kind=='other':
            continue
        if kind=='other' and not re.search(r'(?i)\b(?:deadline|expires?|starts?|ends?|closes?|must|promised|due|will send|need.{0,48}(?:by|before)|by (?:today|tomorrow))\b|截止|到期|必须|演出|承诺|需在',clause):
            continue
        value=_exact_deadline(clause,turn)
        if value is not None:
            yield kind,value,None,bool(IRREV.search(clause))
            continue
        try:
            base=parsedate_to_datetime(turn.get('date') or '')
            if base.tzinfo is None:
                continue
            relative=re.search(r'\b(today|tomorrow|yesterday)\b|今天|明天|昨天',clause,re.I)
            absolute=re.search(r'\b\d{4}-\d{2}-\d{2}\b',clause)
            if relative:
                offset={'today':0,'今天':0,'tomorrow':1,'明天':1,'yesterday':-1,'昨天':-1}[relative[0].lower()]
                day=base.date()+timedelta(days=offset)
            elif absolute:
                day=datetime.fromisoformat(absolute[0]).date()
            else:
                day=named_date(clause,base)
                if day is None:continue
            start=datetime.combine(day,day_time.min,base.tzinfo)
            yield kind,None,int((start+timedelta(days=1)).timestamp()*1000),bool(IRREV.search(clause))
        except (ValueError,TypeError,OverflowError):
            continue


def deadline_window(text,turn):
    items=list(deadline_items(text,turn))
    return min(items,key=lambda x:x[1] or x[2])[1:3] if items else (None,None)


def outstanding_windows(current,last,prior,reminder,waiting):
    items=list(deadline_items(current,last))
    # Do not renew a relative deadline just because the customer nudged us.
    # A real answer ends the response clock, not a separately promised action.
    same_issue = reminder or waiting or bool(re.search(
        r'(?i)\b(?:still|any update|following up|tracking|another reminder|again|no response|no reply)\b|仍未|催问|进度',current))
    kinds={item[0] for item in items}
    if same_issue or kinds:
        for earlier in reversed(prior):
            if earlier.get('is_draft') or earlier.get('role')=='draft':continue
            previous=authored(earlier.get('body'))
            if earlier.get('is_support') or earlier.get('role')=='support':
                if not substantive(earlier,previous):continue
                if same_issue and PROMISE.search(previous):
                    items.extend(deadline_items(previous,earlier))
                break
            if END.search(previous):break
            if low_priority(previous) or earlier.get('profile_eligible') is False:continue
            items.extend(item for item in deadline_items(previous,earlier)
                         if same_issue or (item[0] in kinds and item[0]!='other'))
    earliest={}
    for item in sorted(items,key=lambda x:x[1] or x[2]):
        earliest.setdefault((item[0], bool(item[3])), item)
    return list(earliest.values())


POLICY={
 'away_receipt':(1,'自动离岗回执，未提出客户诉求。','无需为此回执起草。'),
 'promotion':(1,'发件人主动推销产品或服务，未提出客户采购或售后请求。','按推广邮件核对，不随等待时间升级。'),
 'test_notice':(1,'明确为无需处理的测试通知。','无需跟进，保留人工判断。'),
 'danger':(5,'本轮来信报告了设备或人身安全危险。','立即停用并转人工安全处置。'),
 'last_chance':(5,'客户说明不可挽回的办理期限已逼近。','优先核对截止时间并安排人工处理。'),
 'overdue':(4,'客户仍在等待，来信或先前承诺显示约定时限已过。','核查此前承诺和实际进度，给出可确认的下一步。'),
 'due':(4,'本次待办有明确的近期使用或办理期限。','先核对时限，再确认能及时完成的动作。'),
 'failed':(4,'客户多次尝试后问题仍妨碍使用或办理。','停止重复已有步骤，核查上轮结果并升级处理。'),
 'return_decision':(4,'',''),
 'shipping_action':(4,'客户要求在发货前变更或拦截订单，办理窗口需优先核实。','先核实订单履约进度及可办理的操作。'),
 'transport':(3,'本轮在问退运；先前报告过设备安全异常。','人工核对安全退运方式、面单和指定承运商。'),
 'company':(3,'客户已提供所需信息，或正在等客服办理已提出的事项。','核对已收到的资料、约定事项和实际办理进度。'),
 'impact':(3,'本轮问题已影响设备的核心使用功能。','结合客户已试步骤推进排查或安排人工核对。'),
 'history':(3,'同案曾报告安全异常，当前没有新的危险状态确认。','核对此前安全问题和本轮待办，保留人工安全复核。'),
 'routine':(2,'客户有待答问题，当前没有明确的重大影响或紧迫时限。','直接回答本轮咨询。'),
 'closed':(1,'客户确认事情已解决，本轮没有提出新的待办。','简短回应客户。'),
}


def effective(code, due_ms, irreversible, now_ms=None, day_end=None):
    if code in ('promotion','test_notice','closed'):return code
    now=time.time()*1000 if now_ms is None else now_ms
    if day_end and code not in ('danger','closed'):
        if now>=day_end:return 'overdue'
        if day_end-now<=7*24*HOUR:return 'due'
    if due_ms and code not in ('danger','closed'):
        delta=due_ms-now
        if irreversible and 0<=delta<=HOUR:return 'last_chance'
        if delta<0:return 'overdue'
        if delta<=7*24*HOUR:return 'due'
    return code


def best_deadline(code, windows, now_ms=None):
    """Rate all outstanding obligations at the same instant, retaining the winning evidence."""
    if not windows:
        return effective(code, None, False, now_ms, None), ('', None, None, False)
    now = time.time()*1000 if now_ms is None else now_ms

    def preference(item):
        rated, (_, due, day_end, irreversible) = item
        end = due if due is not None else day_end
        return -POLICY[rated][0], not irreversible, end if end is not None else float('inf')

    candidates = ((effective(code, w[1], w[3], now, w[2]), w) for w in windows)
    return min(candidates, key=preference)


def evaluate(turns,latest,subject,intent,legacy_deadline,*,now_ms=None,campaign=False):
    safety,fire,text,title=incident(turns,latest,subject)
    current=(text+' '+title).strip()
    last=turns[-1] if turns else {}
    prior=turns[:-1]
    support=next((t for t in reversed(prior) if t.get('role')=='support' or t.get('is_support')), {})
    support_text=authored(support.get('body'))
    transport=bool(RETURN.search(current) or (PENDING.search(text) and RETURN.search(support_text)))
    waiting=bool(PENDING.search(current) or transport)
    promise=bool(PROMISE.search(support_text) and substantive(support,support_text))
    # A status-only reminder can refer back to the still-open deadline. An
    # unrelated concrete question cannot inherit it just by sharing the thread.
    reminder=bool(re.fullmatch(
        r"(?:(?:hello|hi|thanks?|thank you|please|just|I(?: am|.m)?|any (?:news|updates?)|checking (?:in|back)|"
        r"following up|still waiting|on this|about this|is there (?:any )?(?:news|an? update)|"
        r"请问|有进展吗|有消息吗|催一下|谢谢|[,.!?，。！？\s])+)",text,re.I))
    nature=low_priority(text,title) if safety!='active' else ''
    if nature == 'promotion':
        nature = ''    # Unverified marketing language cannot set an automatic floor.
    if campaign and safety == 'none':
        nature = 'promotion'
    action_request=shipping_action(current)
    if reminder and not action_request:
        for earlier in reversed(prior):
            if earlier.get('is_draft') or earlier.get('role')=='draft':continue
            previous=authored(earlier.get('body'))
            if earlier.get('is_support') or earlier.get('role')=='support':
                if substantive(earlier,previous):break
            elif not low_priority(previous):
                if shipping_action(previous):action_request=True
                if action_request or not PENDING.search(previous):break
    windows=[] if nature else outstanding_windows(current,last,prior,reminder,waiting)
    if action_request and not nature:
        dispatch_sources=[(current,last)]
        # An immediately preceding warehouse confirmation keeps its original clock.
        # A stale, superseded or different-order confirmation cannot set this cutoff.
        if prior and prior[-1] is support and substantive(support,support_text):
            order_id = r'(?i)(?:\border\s*(?:number|no\.?|#)|#)\s*([a-z]*\d[\w-]*)'
            ids=set(re.findall(order_id, (current+' '+subject+' '+support_text).casefold()))
            if len(ids)<=1 and not re.search(r'\b(?:another|different|other|second) order\b|另一个订单',current,re.I):
                dispatch_sources.append((support_text,support))
        for evidence,source in dispatch_sources:
            for clause in dispatch_cutoffs(evidence):
                cutoff=_exact_deadline(clause,source)
                if cutoff and (source is last or cutoff>=(last.get('received_ms') or 0)):
                    windows.append(('dispatch',cutoff,None,True))
        windows.sort(key=lambda w:(w[1] or w[2], not w[3]))
    carried_impact=False
    if reminder:
        for earlier in reversed(prior):
            previous=authored(earlier.get('body'))
            if END.search(previous):break
            if earlier.get('is_support') or earlier.get('role')=='support':
                if substantive(earlier,previous):break
                continue
            if IMPACT.search(previous):
                carried_impact=True
                break
    # Keep distinct the evidence of an outstanding action and its time sensitivity.
    open_request=bool('?' in current or '？' in current or waiting or re.search(r'\b(?:but|however|except|still need)\b|但是|还需要',text,re.I))
    core_impact=bool(IMPACT.search(current) and (intent!='general' or re.search(
        r'unit|device|machine|speaker|power|sound|audio|microphone|karaoke|charge|play|设备|机器|音箱|充电|开机|声音|麦克风',current,re.I)))
    open_request |= core_impact
    tried_before=any(re.search(r'\b(?:already tried|I (?:tried|reset|restarted|tested|replaced))\b|已经试|重置过|我试了',authored(t.get('body')),re.I)
                     for t in prior if not (t.get('is_support') or t.get('role')=='support'))
    repeated_failure=bool(FAILED.search(current) or (tried_before and re.search(
        r"\b(?:nothing (?:has )?changed|still (?:can.t|cannot|won.t|no (?:sound|power))|getting worse)\b|还是无法|情况更糟",current,re.I)))
    # A confirmed safe handover closes that incident. Keep the historical
    # marker, but rate a later setup question by its own impact.
    safety_open=safety=='history'
    if safety_open:
        for earlier in reversed([*prior,last]):
            if earlier.get('is_support') or earlier.get('role')=='support':
                continue
            body=authored(earlier.get('body'))
            handover=SAFE_HANDOVER.search(body)
            if handover and not re.search(r"\b(?:not|never|haven.t|hasn.t|if|until)\b.{0,28}$|未|尚未",body[:handover.start()],re.I):
                safety_open=False
                break
            if any(hazards(body)[:2]):
                break
    timed_text=timing_evidence(current)
    if safety=='active':code='danger'
    elif nature:code=nature
    elif LATE.search(current) and (waiting or PROMISE.search(current)):code='overdue'
    elif repeated_failure and (core_impact or waiting):code='failed'
    elif action_request:code='shipping_action'
    elif legacy_deadline>=4 or (DUE.search(timed_text) and NEAR.search(timed_text)):code='due'
    elif END.search(text) and not safety_open and SAFE_HANDOVER.search(text) and not open_request:
        code='closed'
    elif safety_open and transport:code='transport'
    elif safety_open:code='history'
    elif (END.search(text) or intent=='resolved') and not open_request:code='closed'
    elif COMPANY.search(current) or (promise and (waiting or re.search(r'\b(?:thank|thanks)\b|谢谢',text,re.I))) or (waiting and intent in ('refund','return_status','pickup_exception','return_packing')):code='company'
    elif core_impact or carried_impact:code='impact'
    elif not text and (not title or intent=="general" and not re.search(r"[?？]|how |why |what |能否|如何",title,re.I)):code=None
    elif not current:code=None
    else:code='routine'
    if code is None:return dict(priority=None,priority_version=VERSION,priority_safety=safety)
    if code=='closed':
        windows=[]
    effective_code,(kind,due,day_end,irreversible)=best_deadline(code,windows,now_ms)
    rank,reason,action=POLICY[effective_code]
    transport = transport and safety_open and code!='closed'
    if safety=='history' and transport:
        if effective_code!='transport':reason=reason.rstrip('。')+'，同案曾报告设备安全异常。'
        action=POLICY['transport'][2]
    start=None if code=='closed' or nature else waiting_start(turns,authored,END)
    rank,reason,action,hours,severe=aging(rank,reason,action,start,time.time()*1000 if now_ms is None else now_ms)
    return dict(priority=rank,priority_version=VERSION,priority_reason=reason,priority_action=action,
                priority_waiting_ms=start,priority_wait_hours=hours,priority_severe_overdue=severe,
                priority_deadline_kind=kind,priority_deadlines=windows,
                priority_code=code,priority_safety=safety,priority_transport=safety=='history' and transport,
                priority_deadline_ms=due,priority_day_end_ms=day_end,priority_irreversible=irreversible,priority_fire=fire)

RETURN_HOLD = {
 'en':"Please wait before packing, moving or dropping off the device. Because of the earlier safety issue, we need to verify the safe return method, the return label and designated carrier before confirming where you can take it.",
 'zh':"请先暂缓装箱、搬运或到店投递。考虑到设备此前出现的安全问题，我们需要先人工核实安全退运方式、预付面单及指定承运商，再确认是否可以到店投递。",
 'de':"Bitte warten Sie mit dem Verpacken, Bewegen oder Abgeben des Geräts. Wegen des früheren Sicherheitsproblems müssen wir zuerst den sicheren Rückgabeweg, das Rücksendeetikett und den zuständigen Versanddienst prüfen.",
 'fr':"Merci de patienter avant d’emballer, de déplacer ou de déposer l’appareil. À la suite du problème de sécurité signalé, nous devons vérifier les conditions de retour, l’étiquette prépayée et le transporteur avant de confirmer le lieu de dépôt.",
 'es':"Por favor, espere antes de embalar, mover o entregar el equipo. Debido al problema de seguridad anterior, debemos verificar el método de devolución, la etiqueta prepagada y el transportista antes de confirmar el punto de entrega.",
 'it':"La preghiamo di attendere prima di imballare, spostare o consegnare il dispositivo. A causa del problema di sicurezza segnalato dobbiamo verificare la modalità di reso, l’etichetta prepagata e il corriere prima di confermare il punto di consegna.",
 'pt':"Aguarde antes de embalar, mover ou entregar o aparelho. Devido ao problema de segurança relatado, precisamos verificar o método de devolução, a etiqueta pré-paga e a transportadora antes de confirmar o local de entrega.",
 'nl':"Wacht alstublieft met het inpakken, verplaatsen of afgeven van het apparaat. Vanwege het eerdere veiligheidsprobleem moeten we eerst de veilige retourmethode, het retourlabel en de vervoerder controleren voordat we het afgiftepunt kunnen bevestigen.",
 'ja':"梱包や移動、店舗への持ち込みはお待ちください。以前に安全上の問題が報告されているため、安全な返送方法と返送ラベル、指定の配送業者を確認してから持ち込み先をご案内します。",
 'ru':'Пожалуйста, пока не упаковывайте, не переносите и не отправляйте устройство. С учётом ранее описанной опасности нам нужно сначала уточнить безопасный порядок возврата и перевозчика.',
 'ko':"제품을 포장하거나 이동하거나 접수처에 가져가기 전에 기다려 주세요. 이전에 보고된 안전 문제로 인해 안전한 반송 방법과 반송 라벨 및 지정 운송업체를 먼저 확인해야 합니다.",
}
