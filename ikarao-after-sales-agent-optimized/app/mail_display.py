"""Separate quoted history for display, preserving the exact original text."""
from __future__ import annotations

import re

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


def split_generated_signature(body):
    match=_BRAND_FOOTER.search(body)
    if not match:
        return body,''
    return body[:match.start()].rstrip(),body[match.start():].strip()


def without_footer(body,footer):
    if not footer:return body
    signature=r'\r?\n'.join(re.escape(line) for line in footer.strip().splitlines())
    if not signature:return body
    match=re.search(r'(?:^|\r?\n)'+signature+r'\s*\Z',body)
    return body[:match.start()].rstrip() if match else body
