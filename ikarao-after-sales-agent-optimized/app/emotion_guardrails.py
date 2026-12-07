"""Deterministic customer triage and draft redline checks."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.email_parser import QUOTE_CUTOFF_PATTERNS, strip_quoted_reply


_SIGNATURE = re.compile(
    r"(?im)^[ \t]*(?:(?:best(?: regards| wishes)?|kind regards|warm regards|regards|"
    r"sincerely(?: yours)?|yours (?:sincerely|faithfully|truly)|mit freundlichen gr[üu]ßen|"
    r"cordialement|saludos(?: cordiales)?|cordiali saluti|"
    r"thanks(?: again)?|thank you|cheers)[ \t]*[,!.]?[ \t]*$|--[ \t]*$|"
    r"(?:best regards|kind regards|sincerely|cordialement),[ \t]+(?P<inline_tail>[^\n]*)$)"
)
_FOOTER_LINE = re.compile(
    r"(?im)^[ \t]*(?:quick start(?: guide)?[ \t]*:[ \t]*https?://\S+|"
    r"contact us[ \t]*:[ \t]*\+?\d[\d \t().-]{6,}\d|"
    r"sent from my (?:iphone|ipad|android))[ \t]*$(?:\n|$)"
)
_ATTORNEY_TITLE = re.compile(r"\battorney\s+at\s+law\b", re.I)
_POSTSCRIPT = re.compile(r"(?im)(?:^[ \t]*p\.?[ \t]*s\b\.?|\bp\.[ \t]*s\.)(?=[ \t:\n]|$)")
_SIGNOFF_TITLE = r"(?i:attorney(?: at law)?|lawyer|esq\.?)"
_SIGNOFF_NAME = r"(?:[A-ZÀ-ÖØ-Þ](?:[^\W\d_]|['’\-])*|[A-Z]\.)"
_SIGNOFF_LINE = re.compile(
    rf"(?:{_SIGNOFF_NAME}(?:[ \t]+{_SIGNOFF_NAME}){{0,3}}(?:,\s*{_SIGNOFF_TITLE})?|"
    rf"{_SIGNOFF_TITLE}|[^\s@]+@[^\s@]+\.[^\s@]+|https?://\S+|\+?[\d(][\d(). \-]{{5,}})"
)
_TRAILING_SIGNOFF_TITLE = re.compile(rf"(?:^|[,\n]\s*){_SIGNOFF_TITLE}$")
_SINGING_ASIDE = re.compile(
    r"\b(?:terrible|horrible)\s+(?:singing(?: voice)?|voice|singer)\b", re.I
)
_NOTE_WITH_SEPARATOR = re.compile(
    r"^\s*\[INTERNAL NOTE\s*:\s*(.*?)\](?:\s*\n)?[ \t]*---(?=\s|$)[ \t]*",
    re.I | re.S,
)
_NOTE_WITHOUT_SEPARATOR = re.compile(r"^\s*\[INTERNAL NOTE\s*:\s*(.*?)\]", re.I | re.S)


def split_internal_note(draft: str) -> tuple[str, str]:
    note = _NOTE_WITH_SEPARATOR.match(draft) or _NOTE_WITHOUT_SEPARATOR.match(draft)
    if note:
        return note.group(1).strip(), draft[note.end():].lstrip()
    return "", draft


def _unquoted_text(text: str) -> str:
    # The general parser falls back to the original when the entire message
    # looks quoted. The guardrails need an empty result in that case.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?m)^[ \t]*>.*$", "", text)
    if any((match := pattern.search(text)) and not text[:match.start()].strip()
           for pattern in QUOTE_CUTOFF_PATTERNS):
        return ""
    return strip_quoted_reply(text, max_chars=len(text))


def clean_customer_text(text: str, *, strip_signature: bool = True) -> str:
    text = _unquoted_text(text or "")
    if strip_signature:
        text = _FOOTER_LINE.sub("", text)
        for marker in _SIGNATURE.finditer(text):
            prefix = text[:marker.start()].strip()
            tail_start = marker.start("inline_tail") if marker["inline_tail"] is not None else marker.end()
            postscript = _POSTSCRIPT.search(text, tail_start)
            tail = text[tail_start:postscript.start() if postscript else len(text)].strip()
            lines = [line.strip() for line in tail.splitlines() if line.strip()]
            if len(tail) > 250 or len(lines) > 5 or "?" in tail:
                continue
            if not all(_SIGNOFF_LINE.fullmatch(line) for line in lines):
                continue
            signoff_text = "\n".join(_TRAILING_SIGNOFF_TITLE.sub("", line) for line in lines)
            if any(pattern.search(signoff_text) for pattern in RISK_ESCALATION_PATTERNS):
                continue
            # A bare greeting or name may be the entire message. A trailing
            # legal title in a sign-off must not be read as a legal threat.
            if not prefix and not _TRAILING_SIGNOFF_TITLE.search(tail):
                continue
            if postscript:
                text = "\n\n".join(part for part in (prefix, text[postscript.start():].strip()) if part)
            else:
                text = prefix
            break
    text = _ATTORNEY_TITLE.sub("", text)
    return _SINGING_ASIDE.sub("", text).strip()


def customer_turn_bodies(turns: list[dict]) -> list[str]:
    return [turn.get("body") or "" for turn in turns
            if turn.get("role") != "support" and not turn.get("is_support")]


ACTIVE_FIRE_PATTERNS = [
    re.compile(
        r"\b(?:(?:set\s+on\s+|caught\s+(?:on\s+)?|catch(?:ing)?\s+|on\s+)fire"
        r"(?![\s-]+(?:tv|stick|os|tablets?|hd|cube)\b)|flames?|exploded(?!\s+view)|exploding|"
        r"(?:is|was|started|began|still)\s+burning(?!\s+(?:smell|odor|odour)\b)|"
        r"burning (?:device|speaker|charger|battery|plug))\b", re.I,
    ),
    re.compile(r"着火|起火(?!隐患|风险)|烧毁"),
]

SAFETY_ESCALATION_PATTERNS = [
    *ACTIVE_FIRE_PATTERNS,
    re.compile(
        r"\b(?:smok(?:e|ed|es|ing)|burning|burnt smell|overheat\w*|spark(?:s|ed|ing)?|"
        r"swollen battery|electric shock|fire (?:risk|hazard)|melted|melting)\b", re.I,
    ),
    re.compile(r"冒烟|起火隐患|起火|着火|烧焦|烧毁|发烫|鼓包|漏电|冒火花|火花|过热"),
    re.compile(r"\b(?:dégag(?:e|é|er|eait)|émet(?:tait|tre)?|émis)\s+de la fumée\b", re.I),
]
_ONE_STAR = r"(?:1|one)[- ]?star"
_REVIEW_OR_RATING = r"(?:reviews?|ratings?)"
LEGAL_DISPUTE_REVIEW = re.compile(
    r"\b(?:credit card disputes?|disputes? with (?:my |the )?(?:bank|credit card(?: company| issuer)?)|"
    r"chargebacks?|(?:file (?:an? )?(?:official )?|official )complaints?|better business bureau|bbb|"
    r"lawsuits?|lawyer|attorney(?!\s+at\s+law)|legal action|small claims|ftc|"
    r"(?:(?:leave|post|write|give|submit|add|left|posted|wrote|gave|submitted|"
    r"change|update|remove|delete)\s+(?:(?:this|it|you)\s+)?(?:(?:a|the|my|our)\s+)?"
    rf"(?:{_ONE_STAR}(?:\s+{_REVIEW_OR_RATING})?|(?:negative|bad|worst)\s+{_REVIEW_OR_RATING})|"
    r"(?<!saw )(?<!read )(?<!noticed )(?<!heard )(?<!about )(?:my|our)\s+"
    rf"(?:{_ONE_STAR}|negative|bad|worst)\s+{_REVIEW_OR_RATING}))\b|"
    rf"(?m:^)[ \t]*(?:(?:re|fwd):[ \t]*)?{_ONE_STAR}\s+{_REVIEW_OR_RATING}\b", re.I,
)
FRAUD_ACCUSATION = re.compile(
    r"\b(?:scam|rip[- ]?off|(?:you|this company) (?:are|is) (?:a )?fraud)\b", re.I,
)
HOSTILITY = re.compile(
    r"\b(?:shit show|what a joke|complete joke|totally (?:a )?shame|"
    r"very unprofessional|lost (?:all )?trust|terrible|horrible|worst (?:product|experience|service))\b", re.I,
)
REFUND_OR_REPLACEMENT = (
    re.compile(
        r"\b(?:full refund|money back|return label)\b|"
        r"\b(?:need|want|request(?:ing)?|would like|asking for|can (?:i|you)|please)\b"
        r"[^.!?\n]{0,55}\b(?:refund|return (?:it|this|the (?:unit|item|device|order))|"
        r"a return|exchange)\b|\b(?:refund|return|exchange)\s*,?\s+please\b",
        re.I,
    ),
    re.compile(
        r"\b(?:need|want|request|would like|send|provide|arrange|asking for)\b"
        r"[^.!?\n]{0,70}\breplacement(?: unit)?\b", re.I,
    ),
)
_E3_PATTERNS = (LEGAL_DISPUTE_REVIEW, FRAUD_ACCUSATION, HOSTILITY)
RISK_ESCALATION_PATTERNS = [*_E3_PATTERNS, *REFUND_OR_REPLACEMENT]

FRUSTRATION = re.compile(
    r"\b(?:frustrat(?:ed|ing|ion)|disappoint(?:ed|ing|ment)|still waiting|embarrassed|discouraging|"
    r"no (?:response|reply)|unacceptable|(?:following up|checking in|writing|contacting you) again)\b",
    re.I,
)
FOLLOW_UP = re.compile(
    r"\b(?:follow(?:ing)? up|checking in|any (?:news|updates?)|still waiting|"
    r"no (?:response|reply)|haven['’]t heard back|"
    r"replacement[^.!?\n]{0,45}(?:not (?:arrived|received|shipped)|never arrived|still missing))\b",
    re.I,
)
REPEATED_TROUBLE = re.compile(
    r"\b(?:(?:emailed|contacted|messaged|wrote|asked|called|tried|restarted|reset|"
    r"chatted|submitted|followed up|waited)[^.!?\n]{0,30}\b"
    r"(?:twice|(?:multiple|several|many|two|three|four|five|\d+) times)|"
    r"(?:second|third|fourth|fifth) (?:time|email|attempt) (?:i(?:['’]ve| am)? )?"
    r"(?:reaching|contacting|writing|trying|asking|emailed|called)|"
    r"multiple (?:emails|attempts)|"
    r"tried (?:everything|all (?:the|your) steps)|(?:no|without) (?:response|reply) "
    r"(?:for|after) (?:several|\d+) (?:days?|weeks?))\b", re.I,
)

SAFETY_RISK = "安全隐患(火花/过热/冒烟)"
DISPUTE_RISK = "差评/拒付风险"
REFUND_RISK = "退换货/退款诉求"
USED_ITEM_RISK = "疑似二手/开封件"
FOLLOW_UP_RISK = "多次排查/催办失信"
EVENT_DEADLINE_RISK = "活动/送礼截止期"
HARDWARE_DOA_RISK = "硬件DOA/严重故障"
HARDWARE_DOA_PATTERN = re.compile(
    r"\b(?:dead on arrival|doa|won['’]t (?:turn on|power on|boot)|"
    r"(?:no|has no) power|does not (?:turn on|power on|boot)|"
    r"(?:the )?(?:problem|issue|fault) (?:still )?persists|completely dead)\b|到货即坏|无法开机", re.I,
)
LOGISTICS_RISK = "物流异常/丢件"
_HIGH_RISK_TAGS = {
    SAFETY_RISK, DISPUTE_RISK, REFUND_RISK, USED_ITEM_RISK, FOLLOW_UP_RISK,
    EVENT_DEADLINE_RISK, HARDWARE_DOA_RISK, LOGISTICS_RISK,
}
_L3_RISK_TAGS = _HIGH_RISK_TAGS - {REFUND_RISK}

_NON_EVENT_PARTY = re.compile(r"\b(?:(?:third|3rd)[- ]?|(?:delivery|receiving)[- ])part(?:y|ies)\b", re.I)
_WEEKDAY = (
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
)
_MONTH = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_EVENT_DATE = (
    rf"(?:{_WEEKDAY}|{_MONTH}|(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th|[/-]\d{{1,2}}(?:[/-]\d{{2,4}})?)?|"
    r"\d{4}-\d{2}-\d{2})"
)
_BUSINESS_RISK_PATTERNS = {
    SAFETY_RISK: SAFETY_ESCALATION_PATTERNS,
    DISPUTE_RISK: [LEGAL_DISPUTE_REVIEW, FRAUD_ACCUSATION],
    REFUND_RISK: REFUND_OR_REPLACEMENT,
    HARDWARE_DOA_RISK: [HARDWARE_DOA_PATTERN],
    USED_ITEM_RISK: [re.compile(
        r"\b(?:second[- ]hand|open[- ]box|previously (?:used|opened)|"
        r"(?:arrived|received|came) (?:already )?(?:opened|unsealed|used)|"
        r"(?:looks?|appears?) (?:like it (?:was|has been) |to (?:be|have been) )?(?:used|opened)|"
        r"(?:seal|packaging) (?:was |is )?(?:broken|opened|cut))\b|二手|已拆封", re.I,
    )],
    EVENT_DEADLINE_RISK: [
        re.compile(
            r"\b(?:party\s+(?:tonight|tomorrow|(?:this|next)\s+\w+|coming up|planned)|"
            rf"party\s+on\s+(?:{_EVENT_DATE}|(?:this|next)\s+\w+|the weekend|"
            r"christmas|halloween|new year['’]?s)|"
            r"(?:having|hosting|throwing|planning)\s+(?:(?:a|an|the|my|our|this|his|her|their)\s+)?"
            r"(?:\w+\s+)?party|"
            r"for\s+(?:a|my|our|the|this|her|his|their)\s+(?:\w+\s+)?party|"
            r"(?:birthday|bday|b-day|karaoke|holiday|weekend|graduation|pool|christmas|xmas|"
            r"new year['’]?s|halloween|block|house|summer|upcoming)\s+part(?:y|ies))\b"
            r"(?!\s+speakers?\b)", re.I,
        ),
        re.compile(
            r"\b(?:as a gift|gift (?:for|by)|(?:birthday|christmas|holiday) (?:gift|present|event)|"
            r"present for (?:my|her|his|their|a|our)|upcoming event|weddings?)\b|婚礼|生日聚会|派对|生日礼物|急用",
            re.I,
        ),
        re.compile(
            r"\b(?:(?:granddaughter|grandson|daughter|son|wife|husband|girlfriend|boyfriend|"
            r"friend|partner|kid|child|mom|mum|dad|mother|father|sister|brother|niece|nephew)"
            r"(?:['’]?s)?\s+birthday|"
            r"for\s+(?:a|my|his|her|their|our)\s+(?:\d+(?:st|nd|rd|th)\s+)?birthday|"
            r"birthday\s+(?:is\s+(?:tomorrow|today|this|next|coming|on)|"
            r"coming\s+up|tonight|tomorrow|this\s+\w+|next\s+\w+))\b", re.I,
        ),
        re.compile(
            r"\bneed(?:ed)?\s+(?:(?:it|this)\s+(?:by|before)|"
            r"(?:it|this|to\s+use\s+(?:it|this)|the\s+\w+)\s+(?:by|before|for)\s+"
            rf"(?:tomorrow|tonight|(?:this|next|the)\s+\w+|{_EVENT_DATE}|that\s+date))\b", re.I,
        ),
    ],
    FOLLOW_UP_RISK: [REPEATED_TROUBLE],
    LOGISTICS_RISK: [re.compile(
        r"\b(?:(?:lost|missing|undelivered) (?:parcel|package|replacement|shipment)|"
        r"(?:parcel|package|replacement|order|shipment) (?:is |was |got )?(?:lost|missing)|"
        r"(?:never|has(?:n['’]t| not)) arrived|(?:not|never) received|"
        r"(?:marked|says) delivered|tracking (?:has(?:n['’]t| not) (?:moved|updated)|"
        r"(?:is )?stuck|not updating))\b|丢件|未收到包裹", re.I,
    )],
}


def has_risk_escalation_signal(text: str, strip_signature: bool = True) -> bool:
    text = clean_customer_text(text, strip_signature=strip_signature)
    return any(pattern.search(text) for pattern in RISK_ESCALATION_PATTERNS)


@dataclass
class CustomerTriage:
    emotion_level: Literal["E1", "E2", "E3"]
    business_risks: list[str]
    emotion_triggers: list[str]
    customer_turn_count: int
    should_route_escalation_model: bool
    escalation_reasons: list[str]
    priority_level: Literal["L1", "L2", "L3"] = "L1"


def analyze_customer_emotion_and_risk(
    turns: list[dict], latest_customer_text: str = "", subject: str = "",
) -> CustomerTriage:
    bodies = customer_turn_bodies(turns)
    if latest_customer_text and latest_customer_text not in bodies:
        bodies.append(latest_customer_text)
    customer_texts = [clean_customer_text(body) for body in bodies]
    subject_text = clean_customer_text(subject, strip_signature=False)
    text = "\n\n".join([subject_text, *customer_texts])
    safety_text = "\n\n".join(clean_customer_text(body, strip_signature=False) for body in [subject, *bodies])
    risk_texts = {SAFETY_RISK: safety_text, EVENT_DEADLINE_RISK: _NON_EVENT_PARTY.sub(" / ", text)}
    repeated_follow_up = sum(bool(FOLLOW_UP.search(body)) for body in customer_texts) >= 2
    risks = [
        tag for tag, patterns in _BUSINESS_RISK_PATTERNS.items()
        if any(pattern.search(risk_texts.get(tag, text)) for pattern in patterns)
        or (tag == FOLLOW_UP_RISK and repeated_follow_up)
    ]

    severe = [match.group().lower() for pattern in _E3_PATTERNS
              for match in pattern.finditer(text)]
    pressure = [match.group().lower() for match in FRUSTRATION.finditer(text)]
    if repeated_follow_up:
        pressure.append("repeated follow-ups")
    level = "E3" if severe else "E2" if pressure else "E1"
    if level == "E3" or _L3_RISK_TAGS.intersection(risks):
        priority = "L3"
    elif level == "E2" or REFUND_RISK in risks or len(bodies) >= 3:
        priority = "L2"
    else:
        priority = "L1"
    reasons = [f"客户情绪 {level}"] if level != "E1" else []
    if len(bodies) >= 3:
        reasons.append("客户来信达到 3 轮")
    reasons.extend(tag for tag in risks if tag in _HIGH_RISK_TAGS)
    return CustomerTriage(
        level, risks, list(dict.fromkeys(severe + pressure)), len(bodies), priority != "L1", reasons,
        priority_level=priority,
    )


# Review edits and benefits in separate sentences require an exchange link.
_REVIEW = (
    r"reviews?|bewertung(?:en)?|rezension(?:en)?|reseñas?|opini(?:ón|ones)|"
    r"recension[ei]|avis|commentaires?"
)
_REVIEW_EDIT = (
    r"remov\w*|delet\w*|updat\w*|chang\w*|edit\w*|revis(?:e[ds]?|ing|er)\w*|"
    r"tak(?:e|ing)\s+down|withdraw\w*|"
    r"lösch\w*|entfern\w*|änder\w*|bearbeit\w*|aktualisier\w*|zurück(?:zu)?zieh\w*|"
    r"elimin\w*|borr\w*|quit\w*|retir\w*|actualiz\w*|cambi\w*|modific\w*|"
    r"rimuov\w*|rimuozion\w*|rimoss[oa]|cancell\w*|aggiorn\w*|"
    r"supprim\w*|effac\w*|chang\w*|mettre\s+à\s+jour"
)
_REVIEW_CHANGE = re.compile(
    rf"\b(?P<edit_first>{_REVIEW_EDIT})\b[^.!?\n]{{0,45}}\b(?:{_REVIEW})\b|"
    rf"\b(?:{_REVIEW})\b[^.!?\n]{{0,45}}\b(?P<edit_last>{_REVIEW_EDIT})\b|"
    rf"\b(?P<take_down>tak(?:e|ing))\b[^.!?\n]{{0,25}}\b(?:{_REVIEW})\s+down\b",
    re.I,
)
_PAYOUT_METHOD = (
    r"paypal|wire transfer|bank transfer|bank wire|bonific[oi](?: bancari[oa])?|"
    r"transferencia(?: bancaria)?|iban|swift(?: code)?|(?:bank)?überweisung|virement(?: bancaire)?"
)
_REVIEW_BENEFIT = re.compile(
    rf"\b(?:{_PAYOUT_METHOD}|refunds?|cash(?: back)?|gift cards?|compensat\w*|"
    r"\d+\s*%\s*(?:off|discount)|discounts?|replacements?|vouchers?|coupons?|"
    r"free\s+(?:units?|items?|devices?|speakers?|mics?|microphones?|gifts?|parts?|replacements?)|"
    r"erstattung\w*|rückerstattung\w*|gutscheine?|bargeld|entschädig\w*|"
    r"rabatt\w*|nachlass|ersatz(?:gerät\w*|teil\w*)?|gratis\w*|kostenlos\w*|"
    r"reembols\w*|efectivo|tarjetas? (?:de )?regalo|compensaci\w*|"
    r"descuent\w*|reemplaz\w*|sustituci\w*|cupones|cupón|vales?|gratis|gratuit\w*|"
    r"rimbors\w*|contanti|buon[oi] regalo|risarciment\w*|"
    r"scont[oi]|sostituzion\w*|buon[oi]|omaggi\w*|"
    r"rembours\w*|espèces|cartes?[- ]cadeaux?|dédommag\w*|"
    r"réductions?|remises?|rabais|remplacements?|bons? d['’]achat|cadeaux?)\b", re.I,
)
_PAYOUT_ACTION = (
    r"refund\w*|send|sent|pay|paid|payout|reimburse\w*|compensat\w*|transfer\w*|"
    r"offer\w*|issu\w*|provid\w*|process\w*|"
    r"erstatt\w*|zahl\w*|überweis\w*|anbiet\w*|"
    r"reembols\w*|pag\w*|envi\w*|ofrec\w*|"
    r"rimbors\w*|invi\w*|offr\w*|rembours\w*|vers\w*|envoy\w*|propos\w*"
)
_OFF_PLATFORM_PAYOUT = re.compile(
    rf"\b(?:{_PAYOUT_ACTION})\b[^.!?\n]{{0,90}}"
    rf"\b(?:via|through|using|by|to|over|with|via il|per|tramite|mediante|por|con|"
    rf"par|sur|über|mit|per mezzo di)\s+(?:(?:your|a|un|una|une|einen)\s+)?"
    rf"(?:{_PAYOUT_METHOD})\b|"
    rf"\b(?:we (?:can|could|will|would|are able to)|we['’]ll|"
    rf"nous pouvons|podemos|possiamo|wir können)\b[^.!?\n]{{0,40}}"
    rf"\b(?:{_PAYOUT_ACTION})\b[^.!?\n]{{0,60}}\b(?:{_PAYOUT_METHOD})\b|"
    rf"\b(?:{_PAYOUT_METHOD})\s+(?:refund|payout|payment|reimbursement|"
    rf"compensation)\s+(?:has been|is|was|will be|can be)\s+"
    rf"(?:offered|available|issued|approved|sent|provided|processed|completed)\b|"
    rf"\b(?:use|using|share|provide)\b[^.!?\n]{{0,35}}\b(?:{_PAYOUT_METHOD})\b"
    rf"[^.!?\n]{{0,65}}\b(?:to|so we can|for)\s+(?:\w+\s+){{0,4}}(?:{_PAYOUT_ACTION})\b",
    re.I,
)
_REFUND_DONE = r"(?:issued|processed|completed|sent|approved|authorized|initiated|credited)"
_REPLACEMENT_DONE = r"(?:approved|authorized|shipped|dispatched|sent|delivered|on (?:the|its) way)"
_ACTIVE_COMMITMENT = r"(?:we|i|our team)(?:\s+(?:(?:have|has)\s+)?|['’]ve\s+)(?:(?:already|now|just|successfully|officially)\s+)?"
_REFUND_COMMITMENT = re.compile(
    rf"\brefund\s+(?:(?:of [^,]{{1,30}}? )?(?:has (?:already )?been|is|was|will be)\s+)?"
    rf"(?:already\s+|now\s+|successfully\s+)*{_REFUND_DONE}\b(?!\s+(?:by|with)\s+you\b)|"
    rf"\b{_ACTIVE_COMMITMENT}{_REFUND_DONE}\s+[^,]{{0,40}}\brefund\b(?!\s+request\b)|"
    r"\b(?:we|i)(?:\s+will|['’]ll)\s+(?:issue|process|send|complete|approve)\s+"
    r"[^,]{0,40}\brefund\b(?!\s+request\b)|"
    r"\b(?:we|i)(?:(?:\s+have|['’]ve)\s+(?:already\s+)?refunded|"
    r"(?:\s+will|['’]ll)\s+(?:fully\s+)?refund|\s+refunded)\s+(?:you|your|the)\b|"
    r"\bremboursement (?:a (?:déjà )?été|est|sera) (?:déjà )?(?:effectué|traité|émis|approuvé)\b|"
    r"\bnous (?:avons (?:déjà )?(?:effectué|traité|émis|approuvé)|allons effectuer) "
    r"(?:votre|le|un) remboursement\b|"
    r"\b(?:rück)?erstattung (?:wurde|wird|ist) (?:bereits )?(?:veranlasst|bearbeitet|genehmigt|ausgezahlt)\b|"
    r"\breembolso (?:ya )?(?:ha sido|fue|será) (?:procesado|emitido|aprobado|realizado)\b|"
    r"\brimborso (?:è (?:già )?stato|sarà) (?:emesso|elaborato|approvato|effettuato)\b",
    re.I,
)
_REPLACEMENT_COMMITMENT = re.compile(
    rf"\b(?:free\s+)?replacement(?:\s+(?:unit|device|order|microphone|speaker))?\s+"
    rf"(?:(?:has (?:already )?been|is|was|will be)\s+)?(?:(?:already|now|just|successfully|officially)\s+)*{_REPLACEMENT_DONE}\b|"
    rf"\b{_ACTIVE_COMMITMENT}{_REPLACEMENT_DONE}\s+[^,]{{0,45}}\breplacement\b(?!\s+request\b)|"
    r"\b(?:we|i)(?:\s+will|['’]ll)\s+(?:send|ship|dispatch|provide|arrange)\b"
    r"[^,]{0,60}\breplacement\b(?!\s+request\b)|"
    r"\b(?:we|i)(?:\s+can|\s+will|['’]ll)\s+(?:send|ship|provide)\b"
    r"[^,]{0,40}\breplacement\b[^,]{0,30}\b(?:free of charge|at no (?:cost|charge))\b|"
    r"\bremplacement (?:(?:a (?:déjà )?été|est|sera) )?(?:expédié|envoyé|approuvé|en route)\b|"
    r"\bersatz(?:gerät|lieferung)? (?:wird|wurde|ist) (?:bereits )?(?:versandt|verschickt|genehmigt|unterwegs)\b|"
    r"\b(?:reemplazo|sustitución) (?:ya )?(?:(?:ha sido|fue|será) (?:enviad[oa]|aprobad[oa])|está en camino)\b|"
    r"\b(?:sostituzione|ricambio) (?:(?:è (?:già )?stat[oa]|sarà) (?:spedit[oa]|approvat[oa])|è in arrivo)\b",
    re.I,
)
_DATE = (
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|"
    r"(?:next |this )?(?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|"
    r"sat(?:urday)?|sun(?:day)?)|tomorrow|today|"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?|"
    r"\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:january|february|march|april|may|june|july|"
    r"august|september|october|november|december)"
)
_DELIVERY_GUARANTEE = re.compile(
    rf"\b(?:guarantee(?:d)?|promise)\b[^,]{{0,65}}\b"
    rf"(?:deliver\w*|arriv\w*)\b[^,]{{0,40}}\b(?:{_DATE})\b|"
    rf"\b(?:guarantee(?:d)?|promise)\b[^,]{{0,65}}\b(?:{_DATE})\s+(?:delivery|arrival)\b|"
    rf"\b(?:{_DATE})\s+(?:delivery|arrival)\s+(?:is|was)\s+guaranteed\b|"
    rf"\b(?:will|guaranteed to)\s+(?:definitely\s+)?"
    rf"(?:arrive|be delivered|deliver|(?:get|receive) (?:it|your (?:order|package|replacement)))\b"
    rf"[^,]{{0,45}}\b(?:{_DATE})\b|"
    r"\b(?:arrivera|sera livré[e]?|wird (?:zugestellt|geliefert|ankommen)|"
    r"llegará|será entregad[oa]|arriverà|sarà consegnat[oa])\b[^,]{0,35}"
    r"(?:\b(?:aujourd['’]hui|demain|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
    r"heute|morgen|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|"
    r"hoy|mañana|lunes|martes|miércoles|jueves|viernes|sábado|domingo|"
    r"oggi|domani|lunedì|martedì|mercoledì|giovedì|venerdì|sabato|domenica)\b|"
    rf"\b(?:{_DATE}|\d{{1,2}}\s+(?:janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre))\b)",
    re.I,
)
_APPROVAL_SUBJECT = (
    r"(?:your|the|this)\s+(?P<{group}>(?:refund|replacement)(?: (?:request|claim|eligibility))?"
    r"|request|claim|case|eligibility)|it"
)
_APPROVAL_AUTHORITY = r"(?:our|the) (?:team|specialist|support(?: team)?)"
_PENDING_APPROVAL = re.compile(
    r"^(?:if|once|when|after)\s+(?:approved|eligible|"
    rf"(?:{_APPROVAL_SUBJECT.format(group='subject')})\s+(?:is|has been)\s+"
    rf"(?:approved|verified|confirmed)(?:\s+by\s+{_APPROVAL_AUTHORITY})?|"
    rf"{_APPROVAL_AUTHORITY}\s+(?:approves?|confirms?|verifies|verify)\s+"
    rf"(?:{_APPROVAL_SUBJECT.format(group='team_subject')}))"
    r"\b(?=\s*(?:,|then\b|we\b|i\b|your\b|the\b|$))",
    re.I,
)
_FUTURE_COMMITMENT = re.compile(
    r"\b(?:(?:we|i)(?:\s+will|['’]ll|\s+can)\s+|will be\s+)", re.I
)
_APPROVAL_QUALIFIER = re.compile(
    r"^[\s,()]*(?:pending|subject to)\s+(?:(?:human|manual|team)\s+)?"
    r"(?:review|approval)\b[\s).!?]*$", re.I,
)
_NEGATED_ACTION = re.compile(
    r"\b(?:not|never|cannot|can['’]t|won['’]t|don['’]t|doesn['’]t|unable to|kein\w*|nicht|"
    r"no|nunca|non|jamais|pas)\b[^,;.!?\n]{0,40}$", re.I,
)
_RESELLER = (
    r"(?:(?:un)?authori[sz]ed\s+)?(?:dealers?|distributors?|resellers?|retailers?|"
    r"(?:marketplace\s+)?sellers?)|"
    r"(?:third|3rd)[- ]party sellers?"
)
_RESELLER_MENTION = re.compile(rf"\b(?:{_RESELLER})\b", re.I)
_RESELLER_TARGET = rf"(?:(?:the|your|a|an|that)\s+)?(?:(?:local|original|selling)\s+)?(?:{_RESELLER})"
_RESELLER_REFERRAL = re.compile(
    r"(?:^|,\s+|\b(?:then|please|kindly|"
    r"you\s+(?:should|must|can|could|may|need to|have to|will need to)|you['’]ll (?:need|have) to|"
    r"(?:recommend|suggest|advise|ask)(?:\s+(?:that you|you(?: to)?))?)\s+)"
    r"(?P<action>contact(?:ing)?|reach(?:ing)? out to|go(?:ing)? back to|return(?:ing)? to)\s+"
    rf"(?:(?P<direct>{_RESELLER_TARGET})|their (?:customer )?(?:support|service)(?: team)?)\b",
    re.I,
)
_LOCALIZED_RESELLER_REFERRAL = re.compile(
    r"(?:^|,\s+)(?:"
    r"(?:(?:veuillez|merci de) )?contact(?:er|ez) (?:votre|le) (?:revendeur|vendeur|distributeur)|"
    r"(?:bitte )?(?:kontaktieren Sie|wenden Sie sich an) (?:Ihren|den) (?:Händler|Verkäufer)|"
    r"(?:por favor,? )?(?:contact(?:e|a)(?: con| a)?|póngase en contacto con) (?:su|el) "
    r"(?:vendedor|distribuidor|revendedor)|"
    r"(?:(?:la preghiamo di|si prega di) )?(?:contatt(?:i|a|are)|si rivolga a) (?:il suo|il) "
    r"(?:rivenditore|venditore|distributore))\b",
    re.I,
)
_RESELLER_PURCHASE = (
    rf"\b(?:purchas(?:e[ds]?|ing)|bought|buy|ordered)\b[^,;.!?]{{0,35}}"
    rf"\b(?:from|through|via)\s+{_RESELLER_TARGET}\b"
)
_SUPPORT_REFUSAL = (
    r"\bwe\s+(?:cannot|can['’]t|won['’]t|(?:can|will) not|are (?:unable|not able) to)\s+"
    r"(?:help|assist|support|(?:offer|provide|honou?r)\s+(?:(?:any|a|our|the|your)\s+)?"
    r"(?:support|assistance|warrant(?:y|ies)))\b"
)
_RESELLER_SUPPORT_REFUSAL = re.compile(
    rf"(?P<refusal_first>{_SUPPORT_REFUSAL})[^,;.!?]*\b(?:because|since|as|if)\b[^,;.!?]*{_RESELLER_PURCHASE}|"
    rf"\b(?:because|since|as|if)\b[^,;.!?]*{_RESELLER_PURCHASE}[^,;.!?]*,\s*"
    rf"(?P<refusal_last>{_SUPPORT_REFUSAL})",
    re.I,
)
_UNCONFIRMED_ACTION = re.compile(
    r"\b(?:(?:check\w*|verif\w*|confirm\w*|determin\w*)\s+(?:whether|if)|"
    r"(?:vérifi\w*|confirm\w*)\s+si|(?:prüf\w*|überprüf\w*)\s*,?\s*ob|"
    r"(?:verific\w*|controll\w*|comprob\w*)\s+se)\b[^,;.!?]{0,45}$", re.I,
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|;|\n[ \t]*\n")
_COORDINATOR = re.compile(r"(?:,\s*|\s+)(?:and|but|while|however|und|aber|et|mais|y|pero|e|ma)\s+", re.I)
_EXCHANGE_LINK = re.compile(
    r"^(?:if you|in exchange for|once you|after you|(?:in )?return for|so that you|to reward|"
    r"for (?:deleting|removing|updating|changing)|in exchange\b|in return\b)", re.I,
)


def _has_review_incentive(sentences: list[str]) -> bool:
    previous_edit = previous_benefit = False
    for sentence in sentences:
        edits = [
            match for match in _REVIEW_CHANGE.finditer(sentence)
            if not _NEGATED_ACTION.search(sentence[:match.start(match.lastgroup)])
        ]
        benefit = any(
            not _NEGATED_ACTION.search(sentence[:match.start()])
            for match in _REVIEW_BENEFIT.finditer(sentence)
        )
        if edits and benefit:
            return True
        if _EXCHANGE_LINK.match(sentence) and ((edits and previous_benefit) or (benefit and previous_edit)):
            return True
        if previous_benefit and sentence.lower().startswith("please ") and any(
            re.match(r"\s+first\b", sentence[edit.end():], re.I) for edit in edits
        ):
            return True
        previous_edit, previous_benefit = bool(edits), benefit
    return False


def _has_reseller_deflection(clauses: list[str]) -> bool:
    for clause in clauses:
        if any(
            not _NEGATED_ACTION.search(clause[:match.start(match.lastgroup)])
            for match in _RESELLER_SUPPORT_REFUSAL.finditer(clause)
        ):
            return True
        if _LOCALIZED_RESELLER_REFERRAL.search(clause) or any(
            not _NEGATED_ACTION.search(clause[:match.start("action")])
            and (match["direct"] or _RESELLER_MENTION.search(clause))
            for match in _RESELLER_REFERRAL.finditer(clause)
        ):
            return True
    return False


def inspect_draft_reply_compliance(draft_reply: str) -> list[str]:
    _, text = split_internal_note(draft_reply or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    sentences = [" ".join(part.split()) for part in _SENTENCE_BREAK.split(text) if part.strip()]
    clauses = [clause for sentence in sentences for clause in _COORDINATOR.split(sentence)]
    violations = []
    if _has_review_incentive(sentences):
        violations.append("草稿合规红线：以退款、折扣、礼品、换机或其他利益换取删除或修改评价")
    if _has_reseller_deflection(clauses):
        violations.append("草稿合规红线：将客户推回经销商，或以经销渠道为由拒绝提供支持")
    if any(
        not _NEGATED_ACTION.search(clause[max(0, match.start() - 55):match.start()])
        for clause in clauses for match in _OFF_PLATFORM_PAYOUT.finditer(clause)
    ):
        violations.append("草稿合规红线：向客户提出平台外付款或退款")
    for pattern, approval_scope, warning in (
        (_REFUND_COMMITMENT, "refund", "草稿合规红线：宣称退款已批准、已执行或承诺退款"),
        (_REPLACEMENT_COMMITMENT, "replacement", "草稿合规红线：宣称换机已批准、已发货或承诺换机"),
        (_DELIVERY_GUARANTEE, None, "草稿合规红线：保证具体送达日期"),
    ):
        for clause in clauses:
            pending = _PENDING_APPROVAL.match(clause) if approval_scope else None
            subject = (pending["subject"] or pending["team_subject"] or "").lower() if pending else ""
            subject_kind = subject.split(" ", 1)[0]
            pending_matches_scope = subject_kind == approval_scope
            if any(
                not _NEGATED_ACTION.search(clause[max(0, match.start() - 55):match.start()])
                and not _UNCONFIRMED_ACTION.search(clause[:match.start()])
                and not (
                    approval_scope and _FUTURE_COMMITMENT.search(match.group())
                    and (
                        pending_matches_scope if pending
                        else _APPROVAL_QUALIFIER.match(clause[match.end():])
                    )
                )
                for match in pattern.finditer(clause, pending.end() if pending else 0)
            ):
                violations.append(warning)
                break
    return violations
