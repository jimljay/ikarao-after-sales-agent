"""Conservative language hints, never a claim that a reply is factually correct."""
from __future__ import annotations

import re
from app.email_parser import strip_quoted_reply

LANGUAGES = {'auto': '跟随客户语言', 'de': '德语', 'en': '英语', 'fr': '法语',
             'es': '西班牙语', 'it': '意大利语', 'pt': '葡萄牙语', 'nl': '荷兰语',
             'zh': '中文', 'ja': '日语', 'ko': '韩语', 'ru': '俄语'}


def reply_text(body: str) -> str:
    text = re.sub(r'^\[INTERNAL NOTE\s*:.*?\]\s*(?:---\s*)?', '', body or '', flags=re.S | re.I)
    from app.mail_display import DEFAULT_SIGNOFF, REPLY_SIGNATURE, without_footer
    text = without_footer(without_footer(strip_quoted_reply(text), DEFAULT_SIGNOFF), REPLY_SIGNATURE)
    # A signature or a quoted old reply must not determine the answer language.
    return re.split(r'(?im)^\s*(?:best regards|kind regards|quick start|contact us|mit freundlichen gr[üu]ßen|cordialement)\b', text)[0].strip()


def detect_language(text: str) -> str:
    from app.reply_language import identify
    return identify(reply_text(text))


def batch_reply_choice(state):
    """Read the saved mailbox language without changing its legacy meaning."""
    choice = state.get('reply_language')
    return choice if choice in LANGUAGES else 'auto'


def batch_reply_options(state):
    """Treat unmarked legacy English as an automatic reply default only."""
    explicit = state.get('reply_language_explicit') is True
    choice = batch_reply_choice(state)
    options = {'reply_language': 'auto' if choice == 'en' and not explicit else choice}
    if explicit:
        options['reply_language_explicit'] = True
    return options


def background_reply_request(state, turns):
    from app.reply_language import customer_reply_preference
    choice = batch_reply_options(state)['reply_language']
    return 'auto' if choice != 'auto' and customer_reply_preference(turns) else choice


def target_language(turns, explicit='auto'):
    """Select one language for every generated customer-facing variant."""
    if explicit in LANGUAGES and explicit!='auto':
        return explicit
    from app.reply_language import customer_language
    return customer_language(turns) or 'en'


def mismatched_generated_language(body, target):
    from app.reply_language import check_output
    if any(x in body for x in ('[INTERNAL NOTE','内部备注：','内部摘要：')):
        return True
    return check_output(body, target) != 'match'


def customer_text(turns: list[dict]) -> str:
    customers = [t for t in turns if not t.get('is_support') and t.get('role') != 'support']
    # "Here is the video" should not replace the language of the substantive
    # customer question. Ignore support templates when choosing a language.
    for turn in reversed(customers):
        value = reply_text(turn.get('body', ''))
        if detect_language(value):
            return value
    return reply_text(customers[-1].get('body', '')) if customers else ''


THANKS_REPLIES={
    'ru':'Пожалуйста! Рады, что смогли вам помочь.',
    'en':"You're very welcome! We're glad we could help.",
    'de':'Sehr gerne! Wir freuen uns, dass wir helfen konnten.',
    'fr':'Avec plaisir ! Nous sommes heureux d’avoir pu vous aider.',
    'es':'¡De nada! Nos alegra haber podido ayudarte.',
    'it':'Prego! Siamo felici di essere stati utili.',
    'pt':'De nada! Ficamos felizes em poder ajudar.',
    'nl':'Graag gedaan! Fijn dat we konden helpen.',
    'zh':'不客气！很高兴能帮到您。',
    'ja':'どういたしまして！お役に立ててうれしいです。',
    'ko':'천만에요! 도움이 되어 기쁩니다.'}


def thanks_only(text):
    """Recognize a small affirmative acknowledgment, never a new request."""
    value=reply_text(text).strip().lstrip('¡').strip()
    if len(value)>200 or '?' in value or '？' in value:return False
    if re.search(r'(?i)\b(?:but|however|still|broken|refund|replacement|cancel|problem|question|help|cannot|can.t)\b|但是|不过|仍然|退款|换机|坏了',value):return False
    return bool(re.fullmatch(r"(?is)\s*(?:(?:hi|hello|great|perfect|awesome|okay|ok|yes)[!, .]*)?(?:thanks(?:\s+(?:so|very)\s+much|\s+a\s+lot)?|thank\s+you(?:\s+(?:so|very)\s+much)?|danke(?:\s+schön)?|vielen\s+dank|merci(?:\s+beaucoup)?|gracias|grazie|obrigad[oa]|bedankt|dank(?:jewel| je(?: wel)?| u(?: wel)?)|谢谢(?:您|你)?|多谢|спасибо(?: большое)?|большое спасибо|благодарю|ありがとうございます|감사합니다)[!.！。 ,]*(?:(?:it\s+works(?:\s+(?:now|perfectly|great))?|all\s+(?:good|fixed)|that\s+worked|much\s+appreciated)[!. ]*)?",value))


def draft_readiness_error(body: str, language: str = 'en') -> str:
    """Catch structural junk, not judge factual accuracy or remove valid links."""
    from app.quick_reply import is_generic_reply
    if is_generic_reply(body):
        return 'generic_machine_placeholder'
    text = reply_text(body)
    words = re.findall(r"[^\W\d_]+", re.sub(r'https?://\S+', '', text), re.UNICODE)
    short_ack=bool(re.fullmatch(r"(?is)(?:you're (?:very )?welcome[!. ]*|you are (?:very )?welcome[!. ]*|gern geschehen[!. ]*|sehr gerne[!. ]*|avec plaisir[!. ]*|de rien[!. ]*|de nada[!. ]*|prego[!. ]*|不用谢[！!。. ]*|不客气[！!。. ]*|很高兴能帮到您[！!。. ]*|どういたしまして[！!。. ]*|천만에요[！!。. ]*)",text))
    cjk_sentence=language in ('zh','ja','ko','auto') and len(re.findall(r'[一-鿿ぁ-ヿ가-힣]',text))>=12 and bool(re.search(r'[。！？.!?]',text))
    if not cjk_sentence and len(words) < 5 and len(re.sub(r'\s+', '', text)) < 40 and not short_ack and text not in THANKS_REPLIES.values():
        return 'draft_incomplete_or_signature_only'
    if language in ('en', 'de', 'fr', 'es', 'it', 'pt', 'nl') and re.search(r'[\u4e00-\u9fff]', text):
        return 'internal_chinese_in_customer_reply'
    if re.search(r'\[INTERNAL NOTE\s*:', text, re.I):
        return 'internal_note_in_customer_reply'
    # The private leading block is stripped by the compose pipeline. Check
    # everything else, including any unexpected closing or trailing sentence.
    outgoing = re.sub(r'^\[INTERNAL NOTE\s*:.*?\]\s*(?:---\s*)?', '', body, flags=re.S | re.I)
    if language in LANGUAGES and language != 'auto' and mismatched_generated_language(outgoing,language):
        return 'reply_language_unverified'
    return ''


def review_quality(view: dict, explicit='auto') -> dict:
    language = target_language(view.get('turns') or [])
    target=target_language(view.get('turns') or [],explicit)
    body = reply_text(view.get('body', ''))
    from app.mail_display import with_display_fields
    authored = with_display_fields({'body':view.get('body',''),'managed_footer':view.get('managed_footer','')})['reply_body']
    actual = detect_language(body)
    warnings = []
    if draft_readiness_error(body,target)=='draft_incomplete_or_signature_only':
        warnings.append('正文过短或主要是签名，可能没有回答客户问题。请补全或重新起草。')
    mismatch=bool(authored and mismatched_generated_language(authored,target))
    if mismatch and actual and target != actual:
        warnings.append(f'目标回复语言为{LANGUAGES[target]}，草稿似乎使用{LANGUAGES[actual]}，请核对回复语言。')
    elif mismatch:
        warnings.append(f'未能确认草稿全文使用{LANGUAGES[target]}，请核对回复语言。')
    if target in ('de', 'en', 'fr', 'es', 'it', 'pt', 'nl') and re.search(r'[\u4e00-\u9fff]{2}', body):
        warnings.append('客户外语邮件的回复中含有中文，请核对是否混入内部分类或备注。')
    return {'customer_language': language, 'reply_language': actual, 'target_reply_language':target, 'language_mismatch':mismatch, 'quality_warnings': warnings}
