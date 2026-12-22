"""Recognize a passive absence acknowledgement without treating the subject as proof."""
import re

_TITLE = re.compile(r"^(?:auto[ -]?reply|automatic reply|out of (?:the )?office|abwesenheitsnotiz|réponse automatique|自动回复)(?:\s*[:：]|$)", re.I)
# Only whole, independent absence/return statements qualify. An additional sentence,
# attachment or instruction changes the result to ordinary handling.
_ABSENT = re.compile(
    r"(?:i(?: am|'m) (?:currently )?(?:away|out of (?:the )?office|on (?:leave|vacation|holiday))"
    r"(?: and (?:am |will be )?not (?:checking|reading|monitoring) (?:my )?(?:e-?mails?|inbox))?"
    r"|i (?:am not|will not be) (?:checking|reading|monitoring) (?:my )?(?:e-?mails?|inbox)"
    r"|我(?:目前|现在)?(?:不在办公室|正在休假)(?:，?暂不(?:查收|查看)邮件)?"
    r"|je suis (?:actuellement )?absent(?:e)? du bureau"
    r"|ich bin (?:derzeit )?nicht im büro)", re.I)
_RETURN = re.compile(
    r"(?:i(?: will|'ll) (?:reply|respond|get back to you)(?: to (?:your|this) (?:e-?mail|message))?"
    r" (?:as soon as i return|when i return|upon my return|on my return|when i(?: am|'m) back)"
    r"|(?:回来|返岗)后(?:我会|会|将)?(?:尽快)?回复(?:邮件)?"
    r"|je vous répondrai à mon retour|ich antworte nach meiner rückkehr)", re.I)
_THANKS = re.compile(r"(?:thank you for your (?:email|message)|thanks for your (?:email|message)|感谢来信)", re.I)

_ACTION_TITLE = re.compile(r"\b(?:refund|dispute|chargeback|unusable|urgent|deadline|electric shock|shocked|smok(?:e|ing)|fire|"
                           r"overheat(?:ing)?|battery swollen|damaged|broken|not charging|won't turn on|"
                           r"please (?:cancel|stop|help|replace)|i need|won't charge)\b|退款|触电|冒烟|请取消", re.I)
_ACK = re.compile(r"(?:we (?:have )?received your (?:email|message|inquiry|enquiry)"
                  r"|this is an (?:automatic|automated) (?:acknowledg(?:e)?ment|reply)"
                  r"|已收到(?:您的)?(?:邮件|来信))",re.I)
_ACK_NEXT = re.compile(r"(?:we (?:will|'ll) (?:reply|respond|get back to you) (?:as soon as possible|shortly)"
                       r"|我们会尽快回复)",re.I)
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE = rf"(?:{_MONTH} \d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}} {_MONTH}|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_DATED_ABSENCE = re.compile(rf"i(?: am|'m) (?:currently )?(?:away|out of (?:the )?office|on leave) until {_DATE}(?:,? \d{{4}})?",re.I)

def receipt(turn):
    if (turn.get('is_support') or turn.get('is_draft') or turn.get('role') in ('support','draft')
            or turn.get('truncated') or turn.get('attachments') or not _TITLE.match((turn.get('subject') or '').strip())):
        return False
    if _ACTION_TITLE.search(turn.get('subject') or ''):
        return False
    text=' '.join((turn.get('body') or '').replace('’',"'").split())
    if not text or len(text)>1000:
        return False
    sentences=[s.strip() for s in re.split(r'[.!。！]+',text) if s.strip()]
    facts=(_ABSENT,_DATED_ABSENCE,_ACK)
    passive=(*facts,_RETURN,_THANKS,_ACK_NEXT)
    return (any(pattern.fullmatch(s) for s in sentences for pattern in facts)
            and all(any(pattern.fullmatch(s) for pattern in passive) for s in sentences))

def prior_case_history(turns):
    # An outbound promise can still be open even without a preceding customer in the mirror.
    return any(not (t.get('is_draft') or t.get('role')=='draft' or receipt(t)) and
               (t.get('is_support') or t.get('role')=='support' or t.get('profile_eligible') is not False)
               for t in turns)

def standalone(view, mid):
    turns=view.get('turns') or []
    return bool(turns and turns[-1].get('id')==mid and receipt(turns[-1]) and not prior_case_history(turns[:-1]))

def stale_projection_sql(version):
    # Restrict the V7 correction to unchecked, candidate-titled pending rows.
    prefixes=('auto reply','auto-reply','autoreply','automatic reply','out of office','out of the office',
              'abwesenheitsnotiz','réponse automatique','自动回复')
    return f"(json_extract(summary,'$.priority_version')={int(version)} AND json_extract(summary,'$.away_receipt_checked') IS NULL AND (" + ' OR '.join(
        f"lower(trim(subject)) LIKE '{prefix}%'" for prefix in prefixes) + '))'
