"""Presentation of newly generated replies, before the workbench adds its signature."""
from email import policy
from email.errors import HeaderParseError
import re

from app.email_parser import is_website_support_form
from app.mail_display import generated_reply_body, split_quoted_content


_GREETINGS = {
    'en': ('Hello,', 'Hi {name},'),
    'de': ('Guten Tag,', 'Guten Tag {name},'),
    'fr': ('Bonjour,', 'Bonjour {name},'),
    'es': ('Hola,', 'Hola {name},'),
    'it': ('Buongiorno,', 'Buongiorno {name},'),
    'pt': ('Olá,', 'Olá {name},'),
    'nl': ('Hallo,', 'Hallo {name},'),
    'zh': ('您好！', '{name}，您好！'),
    'ja': ('こんにちは。', '{name} 様'),
    'ru': ('Здравствуйте!', 'Здравствуйте, {name}!'),
    'ko': ('안녕하세요.', '{name} 님, 안녕하세요.'),
}

# The Gmail adapter resolves trusted form submissions to the customer's address.
_NON_PERSON = re.compile(
    r"\b(?:team|admin|support|service|sales|shop|store|customer|helpdesk|info|billing|"
    r"office|company|inc|llc|ltd|gmbh|group|corp|shopper|buyer|orders?|no[ -]?reply|unknown|anonymous|test|"
    r"there|friend|user|name|ikarao|shopify|amazon|via|and|family)\b", re.I)
_NAME = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"

# Old Gmail text is user-owned. Only suppress a second, automatic signature
# when a complete team sign-off is already present, never a mention in prose.
# Keep this predicate in sync with showSignature in workbench_features.js.
_SIGNED_REPLY = re.compile(
    r'(?:^|\n)[ \t]*(?:此致(?:[，,]?[ \t]*敬礼)?|祝好|顺祝商祺|(?:best|kind|warm) regards|regards|sincerely)'
    r'[ \t]*(?:[,，][ \t]*(?:\r?\n[ \t]*)?|\r?\n[ \t]*)'
    r'ikarao[ \t]*(?:团队|團隊|客户支持团队|客服团队|客户服务团队|(?:support )?team)[ \t.。!！]*\s*\Z',re.I)


def signed_reply(body):
    return bool(_SIGNED_REPLY.search(body))


def _given_name(context):
    last = next((turn for turn in reversed(context.get('turns') or [])
                 if not turn.get('is_support') and not turn.get('is_draft')
                 and turn.get('role') not in ('support','draft')), {})
    if last.get('profile_eligible') is False:
        return ''
    sender = last.get('from') or last.get('sender') or ''
    recipient = context.get('sender') or sender
    if not recipient or '\n' in recipient or '\r' in recipient:
        return ''
    try:
        header = policy.default.header_factory('To', recipient)
        if header.defects or len(header.addresses) != 1:
            return ''
        address = header.addresses[0]
        email = address.addr_spec.casefold()
        expected = (context.get('sender_email') or email).casefold()
        if not address.domain or email != expected or is_website_support_form({'from': email, 'subject': last.get('subject', '')}):
            return ''
        name = address.display_name.strip()
        if sender and not is_website_support_form({'from': sender, 'subject': last.get('subject', '')}):
            source = policy.default.header_factory('From', sender)
            if source.defects or len(source.addresses) != 1 or source.addresses[0].addr_spec.casefold() != email:
                return ''
            name = name or source.addresses[0].display_name.strip()
    except (HeaderParseError, ValueError, IndexError):
        return ''
    if not name or len(name) > 70 or _NON_PERSON.search(name):
        return ''
    if name.count(',') == 1:
        surname, name = name.split(',')
        if not re.fullmatch(_NAME, surname.strip()):
            return ''
    name = re.sub(r'^(?:Mr|Ms|Mrs|Dr|Miss|Prof)\.?[ \t]+', '', name.strip(), flags=re.I)
    if not re.fullmatch(_NAME + r'(?:[ \t]+(?:' + _NAME + r'|[A-Za-z]\.)){0,3}', name):
        return ''
    first = name.split()[0]
    if len(first) < 2 or len(first) > 30 or not re.fullmatch(r"[A-Za-zÀ-ž'’-]+", first):
        return ''
    return first.capitalize() if first.islower() or first.isupper() else first


# Only the opening salutation is replaceable. The text after its delimiter is authored prose.
_OPENING = re.compile(
    r"^(?:(?:здравствуйте(?:,)?|добрый день|hi|hello|dear|hey|guten tag|hallo|bonjour|hola|ciao|buongiorno|olá|beste|goedemorgen)"
    r"(?:[ \t]+(?:\[name\]|\[customer name\]|(?:mr|ms|mrs|dr)\.|" + _NAME + r")){0,3}[ \t]*(?:[,!:，！]|(?=\r?\n|$))"
    r"|(?:[^\W\d_]{1,8}[，,][ \t]*)?(?:您好|你好)[，,！!。]?"
    r"|こんにちは[、。！!]?|[^\s，,]{1,30}[ \t]*様(?=\r?\n)"
    r"|(?:[^\s,]{1,30}[ \t]*님,?[ \t]*)?안녕하세요[.!]?)", re.I)


def generated_content(text):
    """Remove decorations before the readiness check, including for short replies."""
    authored, quote = split_quoted_content(text)
    if not authored.lstrip().startswith('>'):
        authored = _SIGNED_REPLY.sub('', authored)
    authored = generated_reply_body(authored)
    body = authored.strip()
    # The upstream model guard can have already removed just the final team name.
    body = re.sub(r'(?:^|\n)[ \t]*此致[，,]?(?:\s*敬礼[！!。]?)?\s*\Z', '', body).rstrip()
    while match := _OPENING.match(body):
        body = body[match.end():].lstrip()
    return body + quote if body else ''


# Split only before recognizable next steps or requests, never inside a list item.
_ACTION = re.compile(
    r"(?<=[.!?])(?:[\t ]+|\r?\n)(?=(?:We can|We will|We'll|We’ll|We(?: are|'re|’re) (?:checking|reviewing|looking into)|"
    r"Our team|The next step|You can|"
    r"Please|Could you|Would you|Can you|To help us|If the issue|"
    r"Wir (?:werden|können)|Bitte|Könnten Sie|Nous (?:allons|pouvons)|Pourriez-vous|"
    r"Podemos|Por favor|¿Puede|¿Podría|Possiamo|Può|Potrebbe|Pode|"
    r"We kunnen|We zullen|Kunt u|Kun je|Wilt u)\b)"
    r"|(?<=[。！？])(?:[ \t]*|\r?\n)(?=(?:我们会|我们将|您可以|请您|请问|请提供|请尝试|お手数|まず|恐れ入りますが))")
_STRUCTURED = re.compile(r"^\s*(?:\d+[.)、]|[-*+•>]|https?://|\x60{3}|[A-Za-z]\))")


def format_reply(content, context, language):
    """Keep the model's order and wording. Never synthesize missing actions."""
    if not content:
        return ''
    generic, personal = _GREETINGS[language]
    name = _given_name(context)
    greeting = personal.format(name=name) if name else generic
    authored, quote = split_quoted_content(content)
    blocks = re.split(r'\r?\n(?:[ \t]*\r?\n)+', authored.strip())
    paragraphs = []
    for block in blocks:
        if any(_STRUCTURED.match(line) for line in block.splitlines()):
            paragraphs.append(block)
        else:
            paragraphs.append(_ACTION.sub('\n\n', block))
    return '\n\n'.join([greeting, *paragraphs]) + quote
