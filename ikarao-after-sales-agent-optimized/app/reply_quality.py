"""Conservative language hints, never a claim that a reply is factually correct."""
from __future__ import annotations

import re
from app.email_parser import strip_quoted_reply

LANGUAGES = {'auto': '跟随客户语言', 'de': '德语', 'en': '英语', 'fr': '法语',
             'es': '西班牙语', 'it': '意大利语', 'pt': '葡萄牙语', 'nl': '荷兰语',
             'zh': '中文', 'ja': '日语', 'ko': '韩语'}
WORDS = {
    'de': 'ich habe danke hallo nicht mein meine meinen meiner eine einen ist kann können für bitte fragen werden die und sie mir sich das der den zur',
    'en': 'hello thank thanks please the this that with have can could would your my is does not and for',
    'fr': 'bonjour merci avec pour votre vous suis pas est une mon ma des dans comment',
    'es': 'hola gracias quiero tengo puede puedo para por mi pedido una está cómo con',
    'it': 'buongiorno grazie vorrei sono non mio mia posso della della per avete funziona',
    'pt': 'olá obrigado obrigada gostaria tenho não meu minha pode para com uma funciona',
    'nl': 'hallo bedankt graag mijn niet het een voor werkt kunnen heb jullie met',
}


def reply_text(body: str) -> str:
    text = re.sub(r'^\[INTERNAL NOTE\s*:.*?\]\s*(?:---\s*)?', '', body or '', flags=re.S | re.I)
    from app.mail_display import DEFAULT_SIGNOFF, REPLY_SIGNATURE, without_footer
    text = without_footer(without_footer(strip_quoted_reply(text), DEFAULT_SIGNOFF), REPLY_SIGNATURE)
    # A signature or a quoted old reply must not determine the answer language.
    return re.split(r'(?im)^\s*(?:best regards|kind regards|quick start|contact us|mit freundlichen gr[üu]ßen|cordialement)\b', text)[0].strip()


def detect_language(text: str) -> str:
    text = reply_text(text)
    if re.search(r'[\u3040-\u30ff]', text):
        return 'ja'
    if re.search(r'[\uac00-\ud7af]', text):
        return 'ko'
    if len(re.findall(r'[\u4e00-\u9fff]', text)) >= 5:
        return 'zh'
    tokens = set(re.findall(r'[^\W\d_]+', text.lower()))
    scores = sorted(((len(tokens & set(words.split())), code) for code, words in WORDS.items()), reverse=True)
    # Short or mixed-language messages stay unknown; no forced English fallback.
    return scores[0][1] if scores[0][0] >= 3 and scores[0][0] >= scores[1][0] + 2 else ''


def batch_reply_choice(state):
    """Preserve the mailbox's saved batch choice, including legacy English."""
    choice = state.get('reply_language')
    return choice if choice in LANGUAGES else 'en'


def target_language(turns, explicit='auto'):
    """Select one language for every generated customer-facing variant."""
    if explicit in LANGUAGES and explicit!='auto':
        return explicit
    from email.utils import parseaddr
    from app.customer_inquiry import clean
    from app.email_parser import parse_website_form_submission, is_website_support_form
    from app.mail_display import split_quoted_content
    identity=None
    for turn in reversed(turns or []):
        if turn.get('is_support') or turn.get('role')=='support' or turn.get('profile_eligible') is False:
            continue
        raw=turn.get('body') or ''
        headers={'from':turn.get('sender') or turn.get('from',''),'subject':turn.get('subject','')}
        form=parse_website_form_submission(clean(raw)) if is_website_support_form(headers) else {}
        sender=(form.get('customer_email') if form.get('problem_description') else None) or parseaddr(turn.get('sender') or turn.get('from',''))[1]
        if identity is None:identity=sender.casefold()
        if identity and sender.casefold()!=identity:break
        raw=form.get('problem_description') or raw
        body=clean(raw)
        if not body and thanks_only(split_quoted_content(raw)[0]):
            body=reply_text(split_quoted_content(raw)[0])
        latin=re.findall(r"[A-Za-zÀ-ž]+",body)
        words={w.casefold() for w in latin}
        han=re.findall(r'[一-鿿]',body)
        # A quoted display label or error is often in another language.
        # Prefer the language of the surrounding sentence when it is substantial.
        western=detect_language(' '.join(latin))
        if western and len(latin)>=4 and len(han)<=2*len(latin):
            return western
        phrase=body.strip().casefold().strip('.,!?！。，？ ')
        for code,markers in SHORT_LANGUAGE.items():
            if phrase in markers:return code
        if re.search(r'[぀-ヿ]',body):return 'ja'
        if re.search(r'[가-힯]',body):return 'ko'
        if han and (not latin or len(han)>2*len(latin)):
            return 'zh'
        if western:return western
        if words & {'cannot','charging','reset','please','thanks','hello','won','broken','screen','yes'}:
            return 'en'
    return 'en'


SHORT_LANGUAGE={'en':{'thanks','thank you','hello','yes','no'},'de':{'danke','vielen dank','hallo'},
    'fr':{'merci','merci beaucoup','bonjour'},'es':{'gracias','muchas gracias','hola'},
    'pt':{'obrigado','obrigada','olá'},'nl':{'bedankt','dankjewel'},'it':{'grazie','buongiorno'}}


def mismatched_generated_language(body, target):
    # Validate the entire outgoing authored text, including closing lines.
    text=re.sub(r'https?://\S+','',body)
    if any(x in text for x in ('[INTERNAL NOTE','内部备注：','内部摘要：')):return True
    if target not in ('zh','ja','ko') and re.search(r'[一-鿿぀-ヿ가-힯]',text):return True
    if target=='zh' and not re.search(r'[一-鿿]',text):return True
    if target=='ko' and not re.search(r'[가-힯]',text):return True
    if target=='ja' and not re.search(r'[぀-ヿ]',text):return True
    detected=detect_language(text)
    return bool(detected and detected!=target and target not in ('zh','ja','ko'))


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
    value=reply_text(text).strip()
    if len(value)>200 or '?' in value or '？' in value:return False
    if re.search(r'(?i)\b(?:but|however|still|broken|refund|replacement|cancel|problem|question|help|cannot|can.t)\b|但是|不过|仍然|退款|换机|坏了',value):return False
    return bool(re.fullmatch(r"(?is)\s*(?:(?:hi|hello|great|perfect|awesome|okay|ok|yes)[!, .]*)?(?:thanks(?:\s+(?:so|very)\s+much|\s+a\s+lot)?|thank\s+you(?:\s+(?:so|very)\s+much)?|danke(?:\s+schön)?|vielen\s+dank|merci(?:\s+beaucoup)?|gracias|grazie|obrigad[oa]|bedankt|谢谢(?:您|你)?|多谢|ありがとうございます|감사합니다)[!.！。 ,]*(?:(?:it\s+works(?:\s+(?:now|perfectly|great))?|all\s+(?:good|fixed)|that\s+worked|much\s+appreciated)[!. ]*)?",value))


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
    if actual and target != actual:
        warnings.append(f'目标回复语言为{LANGUAGES[target]}，草稿似乎使用{LANGUAGES[actual]}，请核对回复语言。')
    if target in ('de', 'en', 'fr', 'es', 'it', 'pt', 'nl') and re.search(r'[\u4e00-\u9fff]{2}', body):
        warnings.append('客户外语邮件的回复中含有中文，请核对是否混入内部分类或备注。')
    return {'customer_language': language, 'reply_language': actual, 'target_reply_language':target, 'language_mismatch':bool(authored and mismatched_generated_language(authored,target)), 'quality_warnings': warnings}
