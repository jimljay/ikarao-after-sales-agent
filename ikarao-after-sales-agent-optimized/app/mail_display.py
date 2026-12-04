"""Separate quoted history for display, preserving the exact original text."""
from __future__ import annotations

import re

REPLY_SIGNATURE = 'Ikarao Team'
DEFAULT_CLOSING = 'Best regards,'
DEFAULT_SIGNOFF = DEFAULT_CLOSING + '\n' + REPLY_SIGNATURE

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
        body=view['body']
        reply, quote=split_quoted_content(body)
        # An editor's deliberate trailing newlines otherwise become part of the
        # hidden quote on reopen. Keep the boundary stored with our own MIME.
        size=view.get('quote_chars')
        if size==0:
            reply, quote=body, ''
        elif isinstance(size,int) and 0<size<=len(body):
            reply, quote=body[:-size], body[-size:]
        result['reply_body'],result['quoted_body']=reply,quote
        footer=view.get('managed_footer','')
        if footer:
            result['reply_body']=without_managed_block(result['reply_body'],footer,editable=view.get('editable_body',False))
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
    if not footer and existing_closing(authored):
        lines=authored.rstrip().splitlines(keepends=True)
        body=''.join(lines[:-2]).rstrip()
    if not body and footer.strip() in {'감사합니다', '감사합니다.'}:
        return text
    return body + quote


def without_footer(body,footer):
    if not footer:return body
    signature=r'\r?\n'.join(re.escape(line) for line in footer.strip().splitlines())
    if not signature:return body
    match=re.search(r'(?:^|\r?\n)'+signature+r'\s*\Z',body)
    return body[:match.start()].rstrip() if match else body


# A line must be an entire valediction, not a phrase in a sentence.
_COURTESY = re.compile(r'(?:' + _CLOSING + r'|yours (?:sincerely|faithfully|truly)|'
                       r'warmest regards|with (?:best wishes|gratitude|appreciation)|all the best|'
                       r'cheers|take care|kindest regards|warm wishes|with kind regards|best wishes always|respectfully|many thanks|thanks|thank you|どうぞよろしくお願いいたします|'
                       r'よろしくお願いいたします|敬礼|salutations|beste grüße)[ \t,，.。!！]*', re.I)
_NAME = re.compile(r"[^\W\d_]+(?:[-’.\x27 ][^\W\d_]+){0,4}", re.UNICODE)


def closing_from_signature(signature):
    """Keep the wording of an identified old template, including a custom valediction."""
    lines = [line.rstrip() for line in signature.strip().splitlines() if line.strip()]
    if len(lines) == 2 and _signer(lines[-1].strip()) and not lines[0].lstrip().startswith('>'):
        return lines[0]
    return next((line for line in lines if _COURTESY.fullmatch(line.strip())), '')


def _signer(line):
    if not _NAME.fullmatch(line):
        return False
    words = line.split()
    return len(words) == 1 or all(word[0].isupper() or word in ('de','van','von','da') for word in words)


def migrate_authored_signoff(body, known_closing='', *, existing_only=False):
    """Change an identifiable terminal signer. Never examine the hidden quoted suffix."""
    trimmed = body.rstrip()
    trailing = body[len(trimmed):]
    lines = trimmed.splitlines(keepends=True)
    end = len(lines)
    names = 0
    while end and lines[end-1].strip() == REPLY_SIGNATURE:
        names += 1
        end -= 1
        while end and not lines[end-1].strip():
            end -= 1
    if names and end and end==len(lines)-names and not _COURTESY.fullmatch(lines[end-1].strip()):
        # Adjoining a sentence without a sign-off boundary, the name can be
        # a device label or a quotation in the customer's question.
        if existing_only:
            return body
        return trimmed + '\n\n' + (known_closing or DEFAULT_CLOSING) + '\n' + REPLY_SIGNATURE + trailing
    if end:
        last = lines[end-1].strip()
        if _COURTESY.fullmatch(last) or (known_closing and last==known_closing.strip()):
            if names == 1 or (existing_only and not names):
                return body
            if end > 1 or names or known_closing or last.endswith((',', '，')):
                return ''.join(lines[:end]).rstrip('\r\n') + '\n' + REPLY_SIGNATURE + trailing
        if end > 1 and _COURTESY.fullmatch(lines[end-2].strip()) and _signer(last):
            return ''.join(lines[:end-1]) + REPLY_SIGNATURE + trailing
    if existing_only and not names and not known_closing:
        return body
    return ''.join(lines[:end]).rstrip() + '\n\n' + (known_closing or DEFAULT_CLOSING) + '\n' + REPLY_SIGNATURE + trailing


def initial_reply_body(text, closing=''):
    authored, quote = split_quoted_content(text)
    signoff = (closing or DEFAULT_CLOSING) + '\n' + REPLY_SIGNATURE
    authored = without_footer(authored, signoff)
    return authored.rstrip() + '\n\n' + signoff + quote


def existing_closing(body, trusted=''):
    lines = body.rstrip().splitlines()
    if len(lines)<2 or not _signer(lines[-1].strip()):
        return ''
    line = lines[-2]
    if _COURTESY.fullmatch(line.strip()) or (trusted and line.strip()==trusted.strip()):
        return line
    # The fixed signer anchors an isolated, two-line custom sign-off in a
    # saved reply. Never copy quoted text, addresses or an instruction line.
    isolated = len(lines)==2 or not lines[-3].strip()
    if (isolated and lines[-1].strip()==REPLY_SIGNATURE and
            re.fullmatch(r"[^>:@/\r\n]{1,80}[,，!！]",line.strip())):
        return line
    return ''


def signoff_only(body):
    lines = body.strip().splitlines()
    return (not lines or (lines[-1].strip()==REPLY_SIGNATURE and
            (len(lines)==1 or (len(lines)==2 and _COURTESY.fullmatch(lines[0].strip())))))


def _team_tail(body):
    signer = re.search(r'(?m)^' + re.escape(REPLY_SIGNATURE) + r'[ \t]*(?:\r?\n)*\Z', body)
    if not signer:
        return None
    before=body[:signer.start()].rstrip('\r\n')
    last=before.rsplit('\n',1)[-1]
    if existing_closing(body) and body[:signer.start()].endswith((last+'\n',last+'\r\n')):
        return len(before)-len(last)
    return signer.start()


def with_attachment_links(body, links):
    if not links:
        return body
    start = _team_tail(body)
    if start is not None:
        return body[:start] + links + '\n\n' + body[start:]
    return body + '\n\n' + links


def without_managed_block(body, block, *, editable=False):
    """Remove only the composer-owned attachment block in its original position."""
    if not block:
        return body
    start = _team_tail(body)
    if start is not None:
        before = body[:start]
        match = re.search(r'(?:^|(?<=\n))' + r'\r?\n'.join(re.escape(line) for line in block.splitlines())
                          + r'\r?\n\r?\n\Z', before)
        if match:
            return before[:match.start()] + body[start:]
    if editable:
        return body.removesuffix('\n\n' + block)
    return without_footer(body, block)
