"""Conservative routing hints for the draft writer, never proof or authorization."""
from __future__ import annotations

import re
import unicodedata
from app.emotion_guardrails import (
    SAFETY_RISK, DISPUTE_RISK, FOLLOW_UP_RISK, REFUND_RISK,
    analyze_customer_emotion_and_risk, clean_customer_text, customer_turn_bodies,
)

# First match is the primary hint. The writer still handles other open questions.
_GOALS = {
    "pickup_exception": r"(?:picked (?:it |my .*? )?up|pick ?up|driver).{0,150}(?:receipt|different driver|another driver)|取件.{0,30}(?:凭证|收据|又来)",
    "return_status": r"sent (?:my |the |it |your )?.{0,35}back|returned (?:my|the) (?:machine|speaker|unit)|(?:want|like|send).{0,35}(?:speaker|machine|unit) back|(?:where|waiting|not received).{0,35}replacement|寄回后|退回原机|换新进度",
    "refund": r"refund|money back|cancel (?:my |the |this )?order|退款|取消订单",
    "return_packing": r"return label|(?:include|pack|send back).{0,65}(?:accessories|microphones|mics|cables)|寄回.{0,20}(?:配件|麦克风|包装)",
    "accessory_purchase": r"(?:buy|sell|purchase|order|where.{0,15}get|link for).{0,65}(?:cable|cord|charger|adapter|microphone|mic\b)|(?:cable|cord).{0,35}(?:sold separately|for sale)|单买|单卖|购买配件",
    "device_registration": r"register(?:ing)? (?:my |the |a )?(?:device|speaker|machine|shell|break)|warranty registration|设备注册|注册设备|保修注册",
    "membership": (
        r"activat\w*.{0,45}(?:karafun|subscription|membership|vip)"
        r"|(?:karafun|membership).{0,40}(?:redeem|activat|sign up|verification)"
        r"|\bset(?:ting)?[\s-]*up\s+(?:(?:my|a|the|free)\s+)*(?:karafun|vip)\b"
        r"|\b(?:karafun|vip)\s+(?:account\s+)?setup\b"
        r"|\bfree[\s-]+(?:trial|trail|6[\s-]+months?)\b"
        r"|\b6[\s-]+months?[\s-]+(?:(?:subscription|membership)\s+)?free\b"
        r"|会员激活|兑换会员|收不到验证码|免费试用|免费会员"
    ),
    "software_update": r"(?:karafun|firmware|software|app|system).{0,45}(?:updat|upgrad|roll.?back)|(?:updat|upgrad|roll.?back).{0,45}(?:karafun|firmware|app|system)|回退版本|软件升级|系统更新",
    "microphone": r"(?:microphones?|\bmics?\b|麦克风|双麦)(?:(?!\b(?:and|but|speaker|unit|machine|device)\b|主机|音箱)[^.!?;。！？；\n]){0,45}(?:charg|connect|sound|pair|blink|充电|配对|闪灯|没声音)",
    "charging": r"(?:won't|wouldn't|will not|doesn't|not|cannot|can't|stopped) (?:hold a charge\b|take a charge\b|power on|turn on|charg(?:e|ing)\b)|no longer (?:holds?|takes?) a charge\b|无法开机|充不了电|无法充电|开不了机",
    "delivery": r"\b(?:arrive|arriving|arrival|delivery|deliver)\b(?! (?:has )?arrived)|tracking (?:number|link)|when.{0,25}ship|物流|到货|发货",
    "damage": r"crack(?:ed)?|broken screen|screen.{0,25}(?:shatter|damage|broken|crack)|碎屏|屏幕破损",
    "missing_parts": r"(?:missing|did not include).{0,40}(?:adapter|cable|mics?|microphones?)|缺件|少了配件",
    "playback": r"playlist|cuts? off|cannot play|won't play|播放中断|歌单",
}
_GOALS = {k: re.compile(v, re.I | re.S) for k, v in _GOALS.items()}
_STEPS = {
    "safety": "Stop ordinary troubleshooting. No charging, retesting or unverified parts advice. Human safety review first.",
    "pickup_exception": "Check the first collection scan, receipt and duplicate booking internally. A label is not pickup proof.",
    "return_status": "Trace custody, warehouse receipt and replacement separately. Keep the customer's alternative of returning their original item if requested. Do not restart troubleshooting.",
    "refund": "Address cancellation/refund first. Distinguish requested, approved, processed and credited. A parcel never received cannot be returned by the customer.",
    "return_packing": "Confirm label, box, included and excluded accessories, required paperwork and the next checkpoint together. Verify missing policy internally.",
    "accessory_purchase": "Answer whether the exact part is sold separately. Check model, region, verified compatibility and availability. Don't repeat resolved charging tests.",
    "device_registration": "Check device registration and readiness for a test run. Do not substitute a membership tutorial. Clarify registration type only if still necessary.",
    "membership": "Distinguish eligibility, redemption, login and verification. Start at the failed screen. Never ask for passwords or codes.",
    "software_update": (
        "Answer the requested app or firmware update or rollback directly. Reuse supplied versions, "
        "serial number and completed steps without asking for them again. Give the verified update path. "
        "If the update option is missing, use the existing details to check availability and compatibility "
        "internally. Ask only for missing screen or error details that change the next step. Never invent "
        "menu paths, release dates or a completed push. Do not treat membership activation as an update "
        "prerequisite or send an activation tutorial without independent evidence of an activation issue. "
        "Handle any separate activation request on its own merits. After the update, verify the installed "
        "version and retest the original symptom if applicable."
    ),
    "microphone": "Distinguish one or both mics, charging versus pairing versus audio. Check version compatibility before suggesting a replacement.",
    "charging": "Distinguish the main unit and mics, no power and poor runtime. Stop using damaged accessories. Give only a verified, safe model-specific check.",
    "delivery": "Check the actual deadline and shipping stage, carrier and tracking together. No ETA guarantee. Offer only verified alternatives.",
    "damage": "Avoid unsafe testing. Reuse existing evidence, check repair eligibility and communicate verified packing instructions together.",
    "missing_parts": "Verify the regional packing list and missing component. Check available options against the use date without promising shipment.",
    "playback": "Identify the affected content and app. Prioritize a verified temporary option for urgent use, then test the original playback problem.",
    "resolved": "Acknowledge the confirmed outcome briefly. Do not restart the solved task or infer unrelated tasks are closed.",
    "general": "Identify the latest practical goal, answer every outstanding point, and ask only for missing information that changes the next action.",
}
_NOW = re.compile(r"\b(?:tonight|today|tomorrow|within (?:24|48) hours)\b|今天|今晚|明天", re.I)
_EVENT = re.compile(r"\b(?:party|wedding|birthday|christmas|event|concert|gifts?)\b|礼物|婚礼|生日|圣诞|聚会|派对|演出", re.I)
_FUTURE = re.compile(r"\b(?:next|upcoming|before|by (?:(?:the )?(?:end|start) of|christmas|\d)|this (?:week|weekend)|(?:mon|tues|wednes|thurs|fri|satur|sun)day|on \d{1,2}[/.-]\d{1,2})\b|下周|本周|周[一二三四五六日]|之前", re.I)
_PAST = re.compile(r"\b(?:last (?:year|week\w*|month|christmas)|yesterday|ago|after the party)\b|去年|上周|昨天", re.I)
_HOLIDAY = r"(?:christmas|new year(?:'s)?(?: day| eve)?|thanksgiving|easter|halloween|hanukkah|lunar new year|the holidays)"
_HOLIDAY_DUE = re.compile(
    rf"\b(?:(?:before|by|in time for|ahead of|this coming|next) {_HOLIDAY}\b"
    rf"|(?:need|want|arrive|deliver|must have|require)\w*.{{0,55}}\bfor {_HOLIDAY}\b)"
    r"|(?:圣诞节?|春节|新年|元旦|中秋节?|国庆节?|感恩节)(?:之|以)?前|(?:要赶上|赶在|需要在)(?:圣诞节?|春节|新年|元旦|中秋节?|国庆节?|感恩节)", re.I)
_PAST_EVENT = re.compile(
    r"\b(?:was|were|got|received|bought|purchased|used|gave|arrived|delivered|needed|ordered)\b"
    r"|买的|收到了|已收到|送过|当时|曾经", re.I)
_NOT_RECEIVED = re.compile(
    r"\b(?:not|never|haven't|hasn't|didn't) (?:yet )?receiv(?:e|ed) (?:my |the |our |this )?(?:order|parcel|package|shipment|item)\b"
    r"|(?:order|parcel|package|shipment|item) (?:has |is )?(?:not |never |hasn't )(?:yet )?(?:arrived|delivered)|未收到货|没收到货|还没到货", re.I)
_REFUND_REQUEST = re.compile(
    r"\b(?:want|need|request|would like|'d like|give me|asking for|get) (?:my |a |the |full |partial )*(?:refund|money back)\b(?! policy)"
    r"|\b(?:please |can you |could you )refund (?:me|my)\b|(?:要求|希望|请|想要)退款", re.I)
_RESOLVED = re.compile(
    r"\b(?:issue|problem)\b[^.!?;。！？\n]{0,55}?\b(?:resolved|fixed|solved)\b"
    r"|\b(?:works? (?:fine|great|now|perfectly|beautifully|well)|(?:update|upgrade|fix) worked|all fixed)\b|已解决|恢复正常", re.I)
_UNRESOLVED = re.compile(r"\b(?:never|not|isn't|wasn't|hasn't|can't|cannot|won't|doesn't|didn't|no longer)\b|yet to be|remains? to be|far from|needs? to be|waiting (?:for|to)|\b(?:unresolved|unfixed|persists?|continues?|pending|partially|partly|incomplete|dead|silent|broken|missing|failed|fault|error|hardly|barely|unsure|whether)\b|没有|尚未|未能|还没|仍未|无法|并非|并未|未解决|依然存在|仍有|还是不行|没好|又坏|坏了|坏掉|部分解决|部分恢复|解决了?一半|只解决|只修好|未完全|只恢复", re.I)
_LEAK = re.compile(
    r"(?im)(?:^|[^\w])(?:internal[ \t_-]*(?:notes?|memos?|summary|only|scores?|rating|assessment|comments?|analysis|review|reasoning|remarks?|instructions?)"
    r"|agent[ \t_-]*(?:notes?|summary|scores?|memos?|comments?|instructions?)|(?:system|developer)[ \t_-]*prompt"
    r"|support[ _-]plan|(?:current|peak)[ _-]emotion)(?:\b|_)"
    r"|[\[({<]\s*(?:internal|private|agent only|for staff)\s*[\])}>]|\binternal\s*[:=]|\b(?:priority|(?:current )?emotion|triage)(?: (?:level|rating|score))?\s*[:=]\s*(?:E[1-3]|[1-5](?:\s*/\s*5)?)\b"
    r"|(?:优先级|情绪等级|本轮情绪|历史峰值|内部优先级)\s*[:=]?\s*(?:E[1-3]|[1-5])"
    r"|内部(?:备注|说明|摘要|评分|打分|评估|记录|提示)|仅供内部|客服备注|坐席备注"
    r"|(?:note:\s*)?I (?:did not|didn't) schedule a reminder\b")
_PARTIAL = re.compile(
    r"\b(?:only|just) (?:on |for |in )?(?:(?:the |my )?(?:left|right|first|second)|one|1|a single)\b"
    r"|\b(?:resolved|fixed|working|works?) (?:on|for|with) (?:one|a single|the first|the left|the right)\b"
    r"|\bone of (?:the |my )?(?:two |both )?(?:mics|microphones|speakers)\b[^.!?;\n]{0,35}\b(?:works|fixed|resolved|working)\b"
    r"|\b(?:the other|my other|the second|one of (?:the|my) (?:two|mics?|microphones?))\b"
    r"[^.!?;\n]{0,65}\b(?:doesn['’]?t|isn['’]?t|won['’]?t|dead|silent|no|not|fails?|cuts? out|cutting out|keeps|broken|remains|still|stopped)\b"
    r"|\bonly (?:one|1) (?:of (?:the |my )?(?:two )?)?(?:mics?|microphones?)? ?(?:is |has |was )?(?:works?|working|fixed|recovered|connects?|charges?)\b"
    r"|(?:另一[支只个]|第二[支只个]|还有一[支只个]).{0,20}(?:没|不|坏|无|仍|还是|失灵)"
    r"|只(?:有|修好|恢复)了?一[支只个]", re.I)


def internal_leak(body: str) -> bool:
    # Normalize Markdown headings, quoted labels and invisible separators.
    plain = unicodedata.normalize("NFKC", body or "")
    plain = re.sub(r"[*\x60~\u200b-\u200f\ufeff]", "", plain)
    return bool(_LEAK.search(plain.replace("_", " ")))


def _deadline(text):
    # Relative event cues only. Never derive a promised date from a holiday.
    scores = [1]
    for clause in re.split(r"[.!?;。！？；\n]|\b(?:but|however)\b|但是|但", text, flags=re.I):
        if _PAST.search(clause) or re.search(r"\b(?:arrived|delivered) (?:today|this morning)\b|今天已送达", clause, re.I):
            continue
        if _PAST_EVENT.search(clause) and not re.search(r"\b(?:need|must|can you|will it|in time for)\b|需要|急用", clause, re.I):
            continue
        if _HOLIDAY_DUE.search(clause):
            scores.append(4)
        if _EVENT.search(clause) or re.search(r"need (?:it|this)|deliver|arrive|急用|要用|到货", clause, re.I):
            if _NOW.search(clause):
                scores.append(5)
            elif _FUTURE.search(clause):
                scores.append(4)
    return max(scores)


def _matches(text):
    text = re.sub(r"\b(?:do not|don't|no longer) (?:need|want|require) (?:a |my |the )?(?:refund|money back)\b|(?:不需要|不要|不用)退款", "", text, flags=re.I)
    matches = [key for key, pattern in _GOALS.items() if pattern.search(text)]
    if _NOT_RECEIVED.search(text) and "delivery" not in matches:
        matches.append("delivery")
    if "refund" in matches and _REFUND_REQUEST.search(text):
        matches.remove("refund")
        matches.insert(0, "refund")
    if "software_update" in matches and "membership" in matches:
        # Mentioning a previous tutorial or completed activation is not a
        # second request. Keep separately requested help and actual blockers.
        matches.remove("membership")
        background = re.search(
            r"\b(?:already|successfully|i|we|i have|i've|we have|we've) activated\b"
            r"|\b(?:not|no need for|don't need|do not need) (?:an? |the )?(?:membership )?activation\b"
            r"|\b(?:previous|your|that|the) (?:membership )?activation (?:video|tutorial|guide)\b"
            r"|(?:已经|已|成功)激活|激活成功|不(?:是|用|需要)(?:会员)?激活", text, re.I)
        blocker = re.search(
            r"\b(?:reactivate|redeem|can't activate|cannot activate|not successfully activated)\b"
            r"|\b(?:activation|redemption|verification)\s+(?:is |has )?(?:required|failed|blocked|error|failing)\b"
            r"|\b(?:cannot|can't|unable to|could not) (?:sign in|log in)\b"
            r"|无法激活|激活失败|收不到验证码|无法登录|登录失败", text, re.I)
        if not background or blocker:
            matches.insert(matches.index("software_update")+1, "membership")
    if "microphone" in matches and "charging" in matches:
        # Don't duplicate a mic charging fault. Keep independent main-unit failures in either order.
        mic = _GOALS["microphone"].search(text)
        # A charging failure belongs to the mic only in its own clause.
        # Check every occurrence (both the mics and the unit may fail).
        for charge in _GOALS["charging"].finditer(text):
            prefix = re.split(r"[.!?;,。！？，；\n]|\b(?:and|but|while)\b|但是|并且|而", text[:charge.start()])[-1]
            if not re.search(r"\bmics?\b|microphones?|麦克风|双麦", prefix):
                if charge.start() < mic.start():
                    matches.remove("charging")
                    matches.insert(matches.index("microphone"), "charging")
                break
        else:
            matches.remove("charging")
    return matches


def _resolution_parts(latest):
    # Drop only affirmative resolution clauses. A different component can
    # work normally before or after a still-open problem in the same update.
    if _PARTIAL.search(latest):
        return False, latest
    remaining = []
    closed = False
    for clause in re.split(r"(?<=[.!?;。！？；\n])|,\s*|\b(?:but|however|and)\b|，|但是", latest):
        solved = _RESOLVED.search(clause)
        if (solved and not _UNRESOLVED.search(clause)
                and not re.search(r"[?？]|\b(?:if|hope|when|please|want|need|can you|will|would|could|should|may|might|must|supposed to|waiting|wish)\b|希望|能否", clause)):
            closed = True
            remaining.append(clause[solved.end():])
        else:
            remaining.append(clause)
    open_text = " ".join(remaining) if closed else latest
    return closed, open_text


def _still_open(text):
    # A success clause alone cannot settle another sentence or a qualifier.
    # Only discard brief acknowledgements and time modifiers after it.
    residual = re.sub(
        r"\b(?:thank you|thanks|many thanks|thanks so much|so much|for (?:your |the )?(?:help|support|assistance)"
        r"|now|today|finally|completely|fully|successfully|at last|as expected|again)\b"
        r"|谢谢(?:您|你)?|多谢|感谢(?:您|你)?(?:的帮助|的支持)?|已全部|现在|终于|了", "", text)
    return bool(re.search(r"[\w?？]", residual))


def confirms_resolution(text):
    """Never dismiss a prior escalation on a question, partial fix or condition."""
    closed, remaining = _resolution_parts(text.lower().replace("’", "'"))
    return closed and not _still_open(remaining) and not _matches(remaining)


def assess_turn(turns, latest, subject, mailbox, *, campaign=False):
    """The pre-draft assessment shared by the writer and the mirrored inbox."""
    from dataclasses import replace
    triage = analyze_customer_emotion_and_risk(turns, latest, subject)
    plan = plan_reply(turns, subject, triage, campaign=campaign)
    active = plan.get('priority_safety') == 'active'
    procedure = case_procedure(turns, subject, mailbox, current_safety=active)
    if campaign and plan.get('priority_code') == 'promotion':
        procedure = {**procedure, 'disposition': 'no_reply', 'ids': [], 'guidance': ''}
    risks = [r for r in triage.business_risks if r != SAFETY_RISK]
    if active:
        risks.append(SAFETY_RISK)
    return replace(triage,business_risks=risks), procedure, plan


def plan_reply(turns, subject="", triage=None, *, campaign=False):
    """Compute before any business lookup. Only return controlled values."""
    triage = triage or analyze_customer_emotion_and_risk(turns, subject=subject)
    bodies = [clean_customer_text(b).lower().replace("’", "'") for b in customer_turn_bodies(turns)]
    latest = bodies[-1] if bodies else ""
    title = clean_customer_text(subject or "", strip_signature=False).lower().replace("’", "'")
    current = analyze_customer_emotion_and_risk([{"body": latest}], subject=title if len(bodies) < 2 else "")
    from app.turn_priority import incident, evaluate
    state,_,_,current_title = incident(turns,latest,subject)
    safety = state == "active"
    closed, open_text = _resolution_parts(latest)
    goals = _matches(open_text)
    if (_PARTIAL.search(latest) and "microphone" not in goals
            and re.search(r"\bmics?\b|microphones?|麦克风|双麦|话筒", "\n".join([title, *bodies]))):
        goals.append("microphone")
    if safety:
        intent = "safety"
    elif closed and not goals and not _still_open(open_text):
        intent = "resolved"
    else:
        if not goals and not closed:
            for source in [title, *reversed(bodies[:-1])]:
                goals = _matches(source)
                if goals:
                    break
        intent = goals[0] if goals else "general"
    deadline = _deadline(latest + "\n" + current_title) if intent != "resolved" else 1
    impact = 5 if "硬件DOA/严重故障" in current.business_risks else 3 if intent in {"charging","microphone","damage","playback","missing_parts"} else 1
    repeated = FOLLOW_UP_RISK in triage.business_risks or re.search(r"already (?:sent|tried|did)|still waiting|no response|多次|已提交|一直没", latest)
    risk = 5 if safety or DISPUTE_RISK in current.business_risks or intent == "pickup_exception" else 3 if REFUND_RISK in current.business_risks or intent in {"refund", "return_status"} else 1
    dimensions = {"deadline": deadline, "impact": impact, "emotion": {"E1":1,"E2":3,"E3":5}[current.emotion_level],
                  "repeat": 4 if repeated else 1, "risk": risk}
    secondary = [] if intent in {"resolved","safety"} else goals[1:4]
    next_step = _STEPS[intent]
    if "software_update" in secondary:
        next_step += " " + _STEPS["software_update"]
    from app.shipping_priority import timing_evidence
    original_text = latest + "\n" + current_title
    priority_text = timing_evidence(original_text)
    score_deadline = deadline if priority_text == original_text or intent == "resolved" else _deadline(priority_text)
    rating = evaluate(turns, customer_turn_bodies(turns)[-1] if bodies else "", subject, intent, score_deadline, campaign=campaign)
    if rating.get("priority_transport"):
        next_step = "Address the return-label and drop-off question. Carrier, label issuance, and safe transport must be checked by a human before packing or moving the device."
        intent = "return_status"
    return {"also_address": secondary, "intent":intent, "next_step":next_step, "current_emotion":current.emotion_level,
            "peak_emotion":triage.emotion_level, "dimensions":dimensions, **rating}


def _customer_window(turns, mailbox):
    """Recent customer messages, stopping at the first change of sender."""
    from app.customer_history import identity

    def support(turn):
        return turn.get("is_support") or turn.get("role") == "support"

    last = next((i for i in range(len(turns)-1, -1, -1) if not support(turns[i])), None)
    latest = turns[last] if last is not None else {}
    current = identity({"turns":[latest]}, mailbox)
    window = [latest] if latest else []
    if last:
        for turn in reversed(turns[max(0,last-6):last]):
            # A new sender in an existing Gmail thread starts a new case.
            # Support instructions cannot prove a customer issue or an action.
            if support(turn):
                continue
            sender = identity({"turns":[turn]}, mailbox)
            if sender != current or (not sender and any(t.get("sender") or t.get("from") for t in (turn,latest))):
                break
            window.append(turn)
    return window


def case_procedure(turns, subject, mailbox, *, current_safety=None):
    from app.case_sop import select_sop
    window = _customer_window(turns, mailbox)
    latest = window[0] if window else {}
    prior = [clean_customer_text(t.get("body") or "")[:1400] for t in window[1:]]
    selection = select_sop(clean_customer_text(latest.get("body") or ""), subject=subject,
                           history="\n".join(reversed(prior))[-4000:],current_safety=current_safety)
    return {key:selection[key] for key in ("version","ids","guidance","disposition")}


_FAULT = re.compile(
    r"(?:won['’]t|cannot|can['’]t|doesn['’]t|will not|does not|not) (?:work|charg|turn|connect|pair|start|boot|play|respond|power)|"
    r"\b(?:no (?:sound|audio|light|charging|power)|stopped|fail|defect|broke|damag|crack|fault)|"
    r"unresponsive|distort|static noise|buzzing|flicker|black screen|drain|dies|shuts? off|"
    r"flashing|blinking|cuts? out|crash|freez|frozen|卡死|闪退|(?:无法|不能)(?:充电|启动|播放|连接|配对)|充不了|开不了机|不充电|"
    r"不开机|故障|损坏|失灵|没声音|无声|杂音|黑屏|掉电|闪烁|没反应", re.I)


def evidence_intake(view, sop, mailbox):
    """Return evidence types only. A file or identifier is never a diagnosis."""
    from app.email_parser import extract_external_media_links
    from app.workbench_features import extract_candidates
    window = _customer_window(view.get('turns') or [], mailbox)
    if not window or '09.1' in sop['ids'] or sop['disposition']=='no_reply':
        return None
    def body(t):
        return clean_customer_text(t.get('body') or '', strip_signature=False)
    latest = body(window[0])
    subject = view.get('subject') or ''
    text = latest + ' ' + subject
    fault = bool(_FAULT.search(text) or set(sop['ids']) & {'03.1','03.4'})
    if not fault and (not latest.strip() or re.search(r'^(?:here|attached|please see|as requested|附件|请查收)', latest, re.I)):
        fault = any(_FAULT.search(body(t)) for t in window[1:])
    ids = {t['id'] for t in window if t.get('id')}
    files = [a for t in window for a in t.get('attachments') or []]
    for key in ('attachments','attachment_readings'):
        files.extend(a for a in view.get(key) or [] if a.get('message_id') in ids
                     or (not a.get('message_id') and len(view['turns']) == 1))
    kinds = set()
    for a in files:
        mime = (a.get('mime_type') or a.get('mimeType') or '').lower()
        name = a.get('filename') or ''
        if mime.startswith('image/') or re.search(r'\.(png|jpe?g|webp|heic|heif|gif|bmp|tiff?)$', name, re.I):
            kinds.add('image')
        if mime.startswith('video/') or re.search(r'\.(mp4|mov|webm|avi|m4v|mkv|3gp)$', name, re.I):
            kinds.add('video')
    if any(extract_external_media_links(body(t)) for t in window) or (
            len(view['turns']) == 1 and view.get('external_media_links')):
        kinds.add('media_link')
    from app.sn_device import TOKEN, trusted_readings
    if (any(x['field']=='serial_number' for x in extract_candidates({'turns':window}))
            or any(not TOKEN.fullmatch(m[1]) for t in window
                   for m in re.finditer(r'序列号[为是：:\s]*([A-Za-z0-9-]{5,})', body(t)))
            or any(x['field']=='serial_number' for mid in ids for row in trusted_readings(view,mid)
                   for x in extract_candidates({'turns':[{'body':row['text']}]}))):
        kinds.add('serial')
    # A standalone submission can have a generic subject and no description.
    technical = any(k.startswith(('02.','03.','04.')) for k in sop['ids'])
    unavailable = re.search(
        r"(?:cannot|can['’]t|unable to) (?:send|record|provide|take|upload).{0,32}(?:photo|video|picture|serial|s/?n\b)"
        r"|无法(?:提供|拍摄).{0,12}(?:照片|视频|图片|序列号|SN)|没法拍", latest, re.I)
    if not kinds and unavailable and (technical or '10.4' in sop['ids']):
        return dict(stage='human_review', received=[], instruction='Accept the written description for human review. Do not request unavailable evidence or further tests.')
    if not kinds and not (fault and (technical or '10.4' in sop['ids'])):
        return None
    if kinds:
        if not (technical or 'serial' in kinds or set(sop['ids']) & {'10.1','10.4'} or fault):
            return None
        return dict(stage='human_review', received=sorted(kinds), instruction=(
            'Acknowledge only material actually supplied without repeating identifiers. Staff need to review it. Do not ask for '
            'any further files, serial number, or tests. Do not claim inspection, diagnosis or completed handoff.'))
    return dict(stage='request_evidence', received=[], instruction=(
        'For a reported device fault ask once in one short reply for the device serial number '
        '(typed or label photo) and ONE existing photo OR short video illustrating the symptom, if available. '
        'A description is fine if unavailable. Do not ask to recreate a fault, handle a damaged unit, '
        'run tests, send order details, or provide anything already supplied. No diagnosis.'))
