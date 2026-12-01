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
    text = strip_quoted_reply(text)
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


def customer_text(turns: list[dict]) -> str:
    customers = [t for t in turns if not t.get('is_support') and t.get('role') != 'support']
    # "Here is the video" should not replace the language of the substantive
    # customer question. Ignore support templates when choosing a language.
    for turn in reversed(customers):
        value = reply_text(turn.get('body', ''))
        if detect_language(value):
            return value
    return reply_text(customers[-1].get('body', '')) if customers else ''


def review_quality(view: dict) -> dict:
    language = detect_language(customer_text(view.get('turns') or []))
    body = reply_text(view.get('body', ''))
    actual = detect_language(body)
    warnings = []
    if len(re.sub(r'\s+', '', body)) < 35:
        warnings.append('正文过短或主要是签名，可能没有回答客户问题。请补全或重新起草。')
    if language and actual and language != actual:
        warnings.append(f'客户主要使用{LANGUAGES[language]}，草稿似乎使用{LANGUAGES[actual]}，请核对回复语言。')
    if language in ('de', 'en', 'fr', 'es', 'it', 'pt', 'nl') and re.search(r'[\u4e00-\u9fff]{2}', body):
        warnings.append('客户外语邮件的回复中含有中文，请核对是否混入内部分类或备注。')
    return {'customer_language': language, 'reply_language': actual, 'quality_warnings': warnings}
