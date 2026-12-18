"""Detect stand-alone outreach in its originating conversation, before scoring or drafting."""
import os
import re
from email.utils import parseaddr

from app.priority_evidence import customer_request
from app.turn_priority import authored, incident


_GROUP = re.compile(
    r"^(?:hi|hello|dear|hey)\s+(?:[\w-]+\s+){0,3}"
    r"(?:vips?|members|creators|subscribers|everyone|community|friends)\s*[,!:.]", re.I)
_PROGRAM = re.compile(
    r"\b(?:customer appreciation|loyalty|rewards?|membership|vip)\s+"
    r"(?:program(?:me)?|benefits?|events?|rewards?|status|perks?)\b", re.I)
_INVITE = re.compile(
    r"\b(?:we.{0,16}(?:invite|offer)|invite you|join (?:us|our|the)|interested in joining|"
    r"claim (?:your|the)|how to qualify|requalification requirements)\b", re.I)
_CHECK_IN = re.compile(
    r"\b(?:are you (?:satisfied|enjoying|happy)|your (?:experience|feedback)|"
    r"how (?:is|are) your|hope you.{0,20}enjoy)\b", re.I)
_PROMOTIONAL_ACTION = re.compile(r"\b(?:shop now|use our coupon|claim your|join now|redeem your)\b", re.I)
_PITCH_OPENING = re.compile(
    r"^(?:join (?:our|us|the)|claim your|unlock your|introducing (?:our|the)|"
    r"we(?:'re| are) (?:launching|introducing|excited to announce))\b", re.I)
_OPT_OUT = re.compile(r"\bunsubscribe\b|退订", re.I)
_RESPONSE = re.compile(r"^\s*(?:re(?:\[\d+\])?|fw(?:d)?|aw|sv|答复|回复|转发)\s*[:：]", re.I)
_DIRECT = re.compile(
    r"\b(?:i|we)\s+(?:need help|need support|have (?:an? )?(?:issue|problem)|can(?:not|'t)|"
    r"would like to (?:know|buy)|did not receive)|\b(?:please help|please assist|can you help|"
    r"could you help|still waiting|wrong order)\b|请(?:帮|问)|我的|求助", re.I)


def campaign_only(context, mailbox):
    """Require campaign evidence in every non-draft turn and the same sender throughout."""
    if context.get('_audience_changed'):
        return False
    turns = [t for t in context.get('turns', []) if not t.get('is_draft') and t.get('role') != 'draft']
    if not turns:
        return False
    primary = os.getenv('SUPPORT_EMAIL', 'support@ikarao.com').strip().casefold()
    sender = parseaddr(turns[-1].get('from') or turns[-1].get('sender') or '')[1].casefold()
    if not sender:
        return False
    for turn in turns:
        address = parseaddr(turn.get('from') or turn.get('sender') or '')[1].casefold()
        if (turn.get('is_support') or turn.get('role') == 'support' or turn.get('truncated')
                or address != sender):
            return False
        subject = turn.get('subject') or context.get('subject') or ''
        body = authored(turn.get('body') or '')
        if (not body or _RESPONSE.match(subject) or customer_request(body + '\n' + subject)
                or _DIRECT.search(body + '\n' + subject)):
            return False
        invitation = _PROGRAM.search(body) and _INVITE.search(body)
        bulk_offer = _OPT_OUT.search(body) and _PROMOTIONAL_ACTION.search(body)
        brand = sender == primary and sender != mailbox.casefold() and _CHECK_IN.search(body)
        branded_invite = brand and (invitation or bulk_offer)
        newsletter = invitation and (_GROUP.match(body) or (bulk_offer and _PITCH_OPENING.match(body)))
        if not (branded_invite or newsletter):
            return False
    return incident(turns, turns[-1].get('body'), subject)[0] == 'none'
