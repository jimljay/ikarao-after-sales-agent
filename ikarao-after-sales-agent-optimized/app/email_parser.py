from __future__ import annotations

import re
from email.utils import getaddresses, parseaddr
from html import unescape
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

AUTO_REPLY_HEADERS = ("auto-submitted", "x-autoreply", "x-autorespond")
BULK_PRECEDENCE_VALUES = {"bulk", "junk", "list", "auto_reply"}
IGNORED_SENDER_SUBSTRINGS = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster@",
    "notifications@",
    "mailsuite",
    "mailtrack",
)

POWERFULFORM_SENDERS = ("powerfulform.com",)

# Ikarao's own official links (must not be flagged as customer-uploaded fault media)
OFFICIAL_IKARAO_DOC_IDS = (
    "1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p",  # KaraFun activation video tutorial
    "1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V",  # Ikarao Quick Start guide
    "1TEOzDJIi6PgKrXmtPrJXJpCA7sJEVUQrLcioz5SVBd0",  # Video tutorial index
)

# Common reply quote headers across Gmail, Apple Mail, Outlook, etc.
from app.mail_display import MOBILE_ORIGINAL_HEADER

QUOTE_CUTOFF_PATTERNS = [
    MOBILE_ORIGINAL_HEADER,
    re.compile(r"(?im)^\s*on\s.+?wrote:\s*$"),
    re.compile(r"(?im)^\s*-{2,}\s*original message\s*-{2,}\s*$"),
    re.compile(r"(?im)^\s*-{2,}\s*forwarded message\s*-{2,}\s*$"),
    re.compile(r"(?im)^\s*from:\s.+\n\s*(sent|date):\s.+"),
    re.compile(r"(?im)^\s*发件人[:：]\s.+"),
    re.compile(r"(?im)^\s*在\s*\d{4}年.+?写道[:：]\s*$"),
]

AMAZON_ORDER_RE = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")
STORE_ORDER_RE = re.compile(
    r"(?:#|order\s*(?:id|no\.?|number)?\s*[:#]?\s*)#?([A-Z0-9-]{4,20})\b",
    re.IGNORECASE,
)
IKA_ORDER_RE = re.compile(r"\b(IKA\d{3,10})\b", re.IGNORECASE)

URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
MEDIA_EXT_RE = re.compile(r"\.(?:jpg|jpeg|png|gif|webp|heic|mp4|mov|m4v|avi|webm)(?:[?#]|$)", re.IGNORECASE)


class _HTMLTextExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-plain-text converter for HTML-only emails."""

    _BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}
    _SKIP_TAGS = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        if tag_l in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag_l in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and tag_l in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = unescape("".join(self._parts))
        lines = [line.strip() for line in raw.splitlines()]
        collapsed = "\n".join(line for line in lines if line)
        return collapsed.strip()


def html_to_plain_text(html_body: str) -> str:
    if not html_body:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(html_body)
    parser.close()
    return parser.get_text()


def extract_email_address(header_value: str) -> str:
    _, addr = parseaddr(header_value or "")
    return addr.strip().lower()


def shopify_notice(headers):
    sender=extract_email_address(headers.get('from',''))
    if sender not in {'mailer@shopify.com','payments@shopify.com','payouts@shopify.com'}:
        return ''
    subject=headers.get('subject','').strip()
    if re.fullmatch(r'(?i)your [^?\r\n]{1,80} payout is on its way[.!]?',subject):
        return 'shopify_payout'
    if re.match(r'(?i)^(?:\d{4}年\s*\d{1,2}月\s*\d{1,2}日\s*的\s*(?:交易|收入)款项|(?:your |shopify payments? )?payout (?:for|of|has been|is on|was sent|is scheduled|on its way)\b|已更改付款设置$)',subject):
        return 'shopify_payout'
    return ''


_SEEL_DATE = r'(?:january|february|march|april|may|june|july|august|september|october|november|december) [0-9]{1,2}, [0-9]{4}'
_SEEL_WEEKLY = re.compile(rf'your weekly billing statement from seel(?: \({_SEEL_DATE} [-–—] {_SEEL_DATE}\))?')


def seel_statement(sender, subject):
    """Match the automated subject, including its optional billing period, never a forward."""
    return (extract_email_address(sender) == 'merchant@seel.com'
            and _SEEL_WEEKLY.fullmatch(' '.join((subject or '').casefold().split())) is not None)


def platform_notice(headers):
    if seel_statement(headers.get('from',''), headers.get('subject','')):
        return 'seel_weekly_statement'
    return shopify_notice(headers)


def thread_notice(view):
    turns=view.get('turns') or []
    latest=turns[-1] if turns else {}
    return platform_notice({'from':latest.get('sender') or latest.get('from') or view.get('sender',''),
                          'subject':latest.get('subject') or view.get('subject','')})


def is_website_support_form(headers: Dict[str, str]) -> bool:
    """Detect Ikarao official website support form emails (e.g., PowerfulForm)."""
    lowered = {k.lower(): (v or "").strip() for k, v in headers.items()}
    sender_addr = extract_email_address(lowered.get("from", ""))
    # A reply subject never proves that the current sender is the form gateway.
    domain = sender_addr.rpartition("@")[2]
    if sender_addr=='mailer@shopify.com' and re.match(r'(?i)^(?:new customer message(?: on| from|$)|new message from (?:your online store|a customer)|来自客户的新消息|新的客户消息)',lowered.get('subject','')):
        return True
    return any(domain == trusted or domain.endswith("." + trusted) for trusted in POWERFULFORM_SENDERS)


def valid_customer_email(value: str, support_email: str = "") -> str:
    address = extract_email_address(value)
    if not re.fullmatch(r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+", address):
        return ""
    if address == support_email.lower() or any(token in address for token in IGNORED_SENDER_SUBSTRINGS):
        return ""
    return address


_AIKA_SUBJECTS = {"aika user feedback notification", "aika 用户反馈通知", "aika用户反馈通知"}
_AIKA_FIELDS = {
    "customer_email": r"(?:customer |user )?e-?mail(?: address)?|用户邮箱|客户邮箱|邮箱",
    "product_model": r"(?:(?:device|product) )?model|设备型号|产品型号|型号",
    "serial_number": r"(?:device )?(?:s/?n|serial number)|设备序列号|序列号",
    "problem_description": r"(?:issue|problem)(?: description)?|description of problem|feedback|问题描述|反馈内容",
}
_AIKA_FIELD_PATTERNS = {
    key: re.compile(rf"^[ \t]*(?:[-*][ \t]*)?(?:{labels})[ \t]*[:：][ \t]*(\S[^\r\n]*)$", re.I | re.M)
    for key, labels in _AIKA_FIELDS.items()
}


def is_aika_feedback_envelope(headers: Dict[str, str], support_email: str) -> bool:
    lowered = {key.lower(): (value or "").strip() for key, value in headers.items()}
    mailbox = support_email.strip().lower()
    return bool(
        mailbox and extract_email_address(lowered.get("from", "")) == mailbox
        and [addr.lower() for _, addr in getaddresses([lowered.get("to", "")])] == [mailbox]
        and " ".join(lowered.get("subject", "").casefold().split()) in _AIKA_SUBJECTS
        and lowered.get("auto-submitted", "").lower() in ("", "no", "auto-generated")
        and all(lowered.get(header, "").lower() in ("", "no") for header in AUTO_REPLY_HEADERS[1:])
    )


def parse_aika_feedback(headers: Dict[str, str], body: str, support_email: str) -> Dict[str, str]:
    """Recognize the unquoted device template before using its embedded address."""
    if not body or not is_aika_feedback_envelope(headers, support_email):
        return {}
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    cutoff = min((m.start() for pattern in QUOTE_CUTOFF_PATTERNS if (m := pattern.search(text))),
                 default=len(text))
    fields = {}
    for key, pattern in _AIKA_FIELD_PATTERNS.items():
        matches = pattern.findall(text[:cutoff])
        if len(matches) != 1:
            return {}
        fields[key] = matches[0].strip()
    email = valid_customer_email(fields["customer_email"], support_email)
    local, at, domain = email.partition("@")
    if (email != fields["customer_email"].casefold() or not email
            or local.split("+")[0] + at + domain == support_email.strip().casefold()
            or not re.fullmatch(r"[a-zA-Z0-9-]{6,40}", fields["serial_number"])):
        return {}
    return {**fields, "customer_email": email}


def form_recipient(headers, form, mailbox):
    """Shopify contact notices may identify the customer in Reply-To."""
    address=valid_customer_email(form.get('customer_email',''),mailbox)
    if extract_email_address(headers.get('from',''))!='mailer@shopify.com' or not is_website_support_form(headers):
        return address
    from email.utils import getaddresses
    targets=getaddresses([headers.get('reply-to','')])
    reply_to=valid_customer_email(targets[0][1],mailbox) if len(targets)==1 else ''
    if reply_to.endswith('@shopify.com'):
        reply_to=''
    if address and reply_to and address!=reply_to:
        return ''
    return address or reply_to


def should_skip_message(headers: Dict[str, str], support_email: str, *, body: str = "") -> Tuple[bool, str]:
    """
    Deterministic pre-filter that prevents bot-to-bot reply loops and skips
    marketing/automated emails before consuming any LLM tokens.
    Website support forms (e.g. no-reply@powerfulform.com) are allowed through.
    """
    lowered = {k.lower(): (v or "").strip() for k, v in headers.items()}
    if parse_aika_feedback(lowered, body, support_email):
        return False, ""
    if notice:=platform_notice(lowered):
        return True,notice
    is_web_form = is_website_support_form(lowered)

    # 1. Auto-reply / OOO headers
    for hdr in AUTO_REPLY_HEADERS:
        val = lowered.get(hdr, "").lower()
        if val and val != "no" and not (is_web_form and hdr == "auto-submitted" and val == "auto-generated"):
            return True, f"auto_reply_header:{hdr}"

    precedence = lowered.get("precedence", "").lower()
    if precedence in BULK_PRECEDENCE_VALUES and not (is_web_form and precedence == "bulk"):
        return True, f"bulk_precedence:{precedence}"

    if not is_web_form and ("list-unsubscribe" in lowered or "list-id" in lowered):
        return True, "mailing_list_or_marketing"

    # 2. Sender checks
    sender_raw = lowered.get("from", "")
    sender_addr = extract_email_address(sender_raw)
    if not sender_addr:
        return True, "missing_sender"

    if support_email and sender_addr == support_email.lower():
        return True, "latest_message_from_support_self"

    if not is_web_form and any(token in sender_addr for token in IGNORED_SENDER_SUBSTRINGS):
        return True, f"ignored_sender:{sender_addr}"

    if sender_addr.endswith('@stripe.com') and any(x in lowered.get('subject','').lower() for x in ('receipt', 'invoice', 'payment')):
        return True, 'automated_payment_receipt'

    # 3. Subject auto-reply heuristics
    subject_l = lowered.get("subject", "").lower()
    if "delivery status notification" in subject_l or (
        not re.match(r"^\s*(?:re|fw|fwd|aw|sv|回复|转发)\s*[:：]",subject_l)
        and any(phrase in subject_l for phrase in ("automatic reply:", "auto-reply:", "out of office"))
    ):
        return True, "auto_reply_subject"

    return False, ""


def customer_evidence_body(text: str) -> str:
    """Preserve explicitly forwarded receipts as unverified customer evidence.

    Ordinary quoted replies remain excluded. Forwarded From/To headers never
    establish the identity of the person currently contacting support.
    """
    value=text or ''
    marker=re.search(r'(?im)^\s*(?:-{2,}\s*(?:forwarded message|转发邮件)\s*-{2,}|begin forwarded message:)\s*$',value)
    if marker and re.search(r'(?i)receipt|invoice|order|订单|收据|凭证|发票',value[marker.start():]):
        return strip_quoted_reply(value[:marker.start()],max_chars=len(value))+ '\n\n[Customer-provided forwarded receipt; identity and contents unverified]\n'+value[marker.start():]
    return strip_quoted_reply(value,max_chars=max(4000,len(value)))


def strip_quoted_reply(text: str, max_chars: int = 4000) -> str:
    """Remove trailing email reply quotes and excessive whitespace."""
    if not text:
        return ""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    cutoff_idx = len(normalized)
    for pattern in QUOTE_CUTOFF_PATTERNS:
        match = pattern.search(normalized)
        if match and match.start() < cutoff_idx:
            cutoff_idx = match.start()

    cleaned = normalized[:cutoff_idx]

    # Drop '>' quoted lines while preserving inline content
    kept_lines: List[str] = []
    for line in cleaned.splitlines():
        if line.lstrip().startswith(">"):
            continue
        kept_lines.append(line.rstrip())

    result = "\n".join(kept_lines).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)

    # Fallback if everything looked quoted
    if not result:
        result = re.sub(r"\n{3,}", "\n\n", normalized.strip())

    return result[:max_chars]


def extract_order_id_hints(text: str) -> List[str]:
    """Extract likely Amazon or independent store order numbers as hints for the agent."""
    if not text:
        return []
    found: List[str] = []
    for m in AMAZON_ORDER_RE.findall(text):
        if m not in found:
            found.append(m)
    for m in IKA_ORDER_RE.findall(text):
        up = m.upper()
        if up not in found:
            found.append(up)
    for m in STORE_ORDER_RE.findall(text):
        cleaned = m.strip()
        if cleaned and cleaned not in found and any(ch.isdigit() for ch in cleaned):
            found.append(cleaned)
    return found


def parse_website_form_submission(body: str) -> Dict[str, Any]:
    """
    Parse structured fields from Ikarao website support form emails (PowerfulForm / Shopify).
    Example fields:
      - Name: ...
      - Email: ...
      - Country: ...
      - Purchase Platform: ...
      - Order Number : IKA5257
      - Select Product Model: Ikarao Shell S1
      - Description Of Problem: ...
    """
    if not body:
        return {}

    field_patterns = {
        "customer_name": re.compile(r"(?im)^[\s*-]*name\s*:\s*(.+)$"),
        "customer_email": re.compile(r"(?im)^[\s*-]*email\s*:\s*([^\s<>]+@[^\s<>]+)"),
        "country": re.compile(r"(?im)^[\s*-]*country\s*:\s*(.+)$"),
        "purchase_platform": re.compile(r"(?im)^[\s*-]*purchase\s+platform\s*:\s*(.+)$"),
        "order_number": re.compile(r"(?im)^[\s*-]*order\s+number\s*:\s*(.+)$"),
        "product_model": re.compile(r"(?im)^[\s*-]*select\s+product\s+model\s*:\s*(.+)$"),
    }

    extracted: Dict[str, Any] = {}
    for key, pat in field_patterns.items():
        m = pat.search(body)
        if m:
            val = m.group(1).strip()
            if key == "customer_email":
                val = val.lower()
            if val:
                extracted[key] = val

    # Description Of Problem may span multiple lines until the next bullet/section
    desc_match = re.search(
        r"(?is)^[\s*•-]*description\s+of\s+problem\s*:[ \t]*(.*?)"
        r"(?=\n\s*(?:[-*•]\s*(?:send\s+a\s+photo|after-sales|proof\s+of\s+purchase)"
        r"|if\s+you\s+have\s+any\s+questions|click\s+here|$)|\Z)",
        body,
        re.MULTILINE,
    )
    if not desc_match:
        desc_match=re.search(r'(?ims)^\s*(?:body|comment|message|留言|消息)\s*[:：]\s*(.+?)\s*\Z',body)
    if desc_match:
        desc = re.sub(r"\s+\n", "\n", desc_match.group(1)).strip()
        if desc:
            extracted["problem_description"] = desc

    return extracted


def extract_external_media_links(text: str) -> List[str]:
    """
    Extract customer-shared external photo/video links (Google Photos, Google Drive, Dropbox,
    iCloud, YouTube, or PowerfulForm CDN uploads), excluding Ikarao's own official links
    and unsubscribe/tracking links.
    """
    if not text:
        return []

    found: List[str] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        for raw_url in URL_RE.findall(line):
            url = raw_url.rstrip(".,;)>]}")
            url_l = url.lower()

            if any(doc_id.lower() in url_l for doc_id in OFFICIAL_IKARAO_DOC_IDS):
                continue
            if "unsubscribe" in url_l or "/tr/un/" in url_l or "opt-out" in url_l:
                continue

            is_known_media_host = any(
                host in url_l
                for host in (
                    "photos.app.goo.gl/",
                    "photos.google.com/",
                    "drive.google.com/file/",
                    "dropbox.com/",
                    "icloud.com/",
                    "youtu.be/",
                    "youtube.com/watch",
                    "globo.sfo2.cdn.digitaloceanspaces.com/",
                )
            )

            # PowerfulForm wraps uploaded image/video links via sendibt3/awstrack with a filename on the line/next line
            is_form_upload_redirect = False
            if any(h in url_l for h in ("sendibt3.com/tr/cl/", "sendibt2.com/tr/cl/", "awstrack.me/")):
                nearby = line + ("\n" + lines[idx + 1] if idx + 1 < len(lines) else "")
                if MEDIA_EXT_RE.search(nearby):
                    is_form_upload_redirect = True

            if (is_known_media_host or is_form_upload_redirect) and url not in found:
                found.append(url)

    return found
