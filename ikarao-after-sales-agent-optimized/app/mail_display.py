"""Separate quoted history for display, preserving the exact original text."""
from __future__ import annotations

import re

REPLY_SIGNATURE = 'Ikarao Team'

_HEADERS = [
    r'^[ \t]*On[ \t]+[^\n]{1,300}(?:\n[^\n]{0,160}){0,2}?[ \t]+wrote:[ \t]*$',
    r'^[ \t]*Am[ \t]+[^\n]{1,400}\bschrieb\b[^\n]{0,200}:[ \t]*$',
    r'^[ \t]*Le[ \t]+[^\n]{1,400}a écrit[ \t]*:[ \t]*$',
    r'^[ \t]*El[ \t]+[^\n]{1,400}escribió[ \t]*:[ \t]*$',
    r'^[ \t]*(?:Il|Em|Op)[ \t]+[^\n]{1,400}(?:ha scritto|escreveu|schreef)[ \t]*:[ \t]*$',
    r'^[^\n]{0,200}(?:于|在)[ \t]*\d{4}年[^\n]{1,300}写道[:：][ \t]*$',
    r'^[ \t]*-{2,}[ \t]*(?:Original Message|Forwarded message|原始邮件|转发邮件)[ \t]*-{2,}[ \t]*$',
    r'^[ \t]*(?:From|Von|De|发件人)[:：][^\n]+\n[ \t]*(?:Sent|Date|Gesendet|Envoyé|发送时间|日期)[:：][^\n]+',
]
# Some mobile HTML clients flatten the original envelope onto the delimiter line.
MOBILE_ORIGINAL_HEADER = re.compile(
    r'(?im)^[ \t]*-{2,}[ \t]*(?:Original message|原始邮件)[ \t]*-{2,}[ \t]*(?=(?:From|发件人)[:：])'
)
_PATTERNS = [MOBILE_ORIGINAL_HEADER] + [re.compile(p.replace('$', r'\r?$'), re.I | re.M) for p in _HEADERS]


def split_quoted_content(text: str) -> tuple[str, str]:
    """Return authored prefix and untouched suffix, without truncation or deletion.

    Keep inline answers to > quotes visible when no explicit history header
    exists. An all-quoted message is left intact rather than appearing empty.
    """
    text = text or ''
    candidates = [m.start() for pattern in _PATTERNS if (m := pattern.search(text))]
    if not candidates:
        quote = re.search(r'(?m)^[ \t]*>', text)
        if quote and all(not line.strip() or line.lstrip().startswith('>')
                         for line in text[quote.start():].splitlines()):
            candidates.append(quote.start())
    if not candidates:
        return text, ''
    position = min(candidates)
    # Preserve original trailing line breaks in the suffix so prefix + suffix
    # reproduces the original message byte-for-byte at the text level.
    prefix = text[:position].rstrip()
    if not prefix:
        return text, ''
    return prefix, text[len(prefix):]


def with_display_fields(view: dict) -> dict:
    result = dict(view)
    if 'body' in view:
        result['reply_body'], result['quoted_body'] = split_quoted_content(view['body'])
        footer=view.get('managed_footer','')
        if footer:
            result['reply_body']=without_footer(result['reply_body'],footer)
    if 'turns' in view:
        turns, seen = [], set()
        for turn in view.get('turns') or []:
            if turn.get('id'):
                if turn['id'] in seen:
                    continue
                seen.add(turn['id'])
            prefix, quote = split_quoted_content(turn.get('body', ''))
            turns.append({**turn, 'display_body': prefix, 'quoted_body': quote})
        result['turns'] = turns
    return result


# Only applied to a freshly generated reply, or an exact archived generation.
# Require the entire final line to be a team name, never a mention in prose.
_BRAND_FOOTER = re.compile(
    r'(?:^|\n)[ \t]*(?:(?:best regards|kind regards|warm regards|regards|sincerely|'
    r'此致(?:[，,]?\s*敬礼)?|祝好|顺祝商祺|cordialement|mit freundlichen grüßen|saludos cordiales)'
    r'[ \t,，.。!！]*(?:\r?\n[ \t]*|[ \t]+))?'
    r'Ikarao[ \t]*(?:(?:customer[ \t]+)?support(?:[ \t]+team)?|team|客户支持团队|客服团队|客户服务团队)'
    r'[ \t.。!！]*\s*\Z',re.I)


# On model output a standalone closing paragraph may include a personal name.
# Match a conventional valediction, never a mid-sentence mention or quoted text.
_CLOSING = (r'best regards|kind regards|warm regards|regards|sincerely|best wishes|'
            r'cordialement|bien cordialement|mit freundlichen grüßen|saludos(?: cordiales)?|'
            r'attentamente|cordiali saluti|atenciosamente|met vriendelijke groet|'
            r'敬具|敬上|祝好|此致(?:[，,]?\s*敬礼)?|顺祝商祺|감사합니다')
_CLOSING_BLOCK = re.compile(
    r'(?:^|\r?\n[ \t]*\r?\n)[ \t]*(?:' + _CLOSING + r')'
    r'(?:(?:[ \t,，.。!！]*\r?\n[ \t]*|[ \t]*[,，][ \t]*)'
    r'[^\W\d_][\w \t.\x27’&-]{0,59})?[ \t,，.。!！]*\Z', re.I)
_TRANSLATED_TEAM = re.compile(
    r'(?:^|\r?\n)[ \t]*(?:(?:l[\x27’])?(?:équipe|equipo|equipe|team|squadra) '
    r'(?:(?:de |di |da )?(?:support|soporte|assistenza|atendimento) )?(?:de |di |da )?ikarao|'
    r'ikarao[ \t-]*(?:サポートチーム|チーム|고객 지원팀|팀|团队|團隊|客服|'
    r'kundendienst|kundenservice|supportteam|team))[ \t.。!！]*\Z', re.I)
_MANUAL_SIGNOFF = re.compile(
    r'\r?\n[ \t]*\r?\n(?:best regards|kind regards|warm regards|sincerely|cordialement|'
    r'mit freundlichen grüßen|saludos cordiales)[ \t,，]*\r?\n'
    r'(?P<name>[^\W\d_]+(?:[ \t-][^\W\d_]+){0,3})[ \t]*\Z', re.I)


def without_named_signoff(body):
    # Narrower than the model cleaner: in hand-authored mail preserve free
    # prose, even when a name or team is mentioned on its last line.
    match = _MANUAL_SIGNOFF.search(body.rstrip())
    if match:
        words = match['name'].replace('-', ' ').split()
        if len(words)==1 or all(word[0].isupper() for word in words):
            return body[:match.start()].rstrip()
    return body


def without_composer_signoff(body):
    # Pasted drafts can contain several copies of the standard sign-off.
    # Preserve the original authored bytes up to the first removed line.
    lines = body.rstrip().splitlines(keepends=True)
    end = len(lines)
    while end and lines[end-1].strip().casefold() == REPLY_SIGNATURE.casefold():
        end -= 1
        if end and re.fullmatch(r'(?:'+_CLOSING+r')[ \t,，.。!！]*', lines[end-1].strip(), re.I):
            end -= 1
        while end and not lines[end-1].strip():
            end -= 1
    if end != len(lines):
        body = ''.join(lines[:end]).rstrip()
    return without_named_signoff(body)


def split_generated_signature(body):
    matches = [m for pattern in (_BRAND_FOOTER, _CLOSING_BLOCK, _TRANSLATED_TEAM)
               if (m := pattern.search(body.rstrip()))]
    match = min(matches, key=lambda m: m.start()) if matches else None
    if not match:
        return body,''
    return body[:match.start()].rstrip(),body[match.start():].strip()


def generated_reply_body(text):
    authored, quote = split_quoted_content(text)
    if not authored or authored.lstrip().startswith('>'):
        return text
    body, footer = split_generated_signature(authored)
    if not body and footer.strip() in {'감사합니다', '감사합니다.'}:
        return text
    return body + quote


def without_footer(body,footer):
    if not footer:return body
    signature=r'\r?\n'.join(re.escape(line) for line in footer.strip().splitlines())
    if not signature:return body
    match=re.search(r'(?:^|\r?\n)'+signature+r'\s*\Z',body)
    return body[:match.start()].rstrip() if match else body
