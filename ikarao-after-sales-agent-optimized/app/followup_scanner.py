"""Draft-only follow-ups for conversation snapshots with decoded text bodies."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal

from app.agent_runner import RESOLUTION_CONFIRMATION, UNRESOLVED_MARKERS
from app.email_parser import (
    AUTO_REPLY_HEADERS,
    extract_email_address,
    form_recipient,
    is_website_support_form,
    parse_website_form_submission as parse_website_support_form,
    should_skip_message,
    valid_customer_email,
)
from app.emotion_guardrails import (
    DISPUTE_RISK,
    SAFETY_RISK,
    CustomerTriage,
    analyze_customer_emotion_and_risk,
    clean_customer_text,
    inspect_draft_reply_compliance,
)
from app.reply_quality import target_language

DEFAULT_SILENCE_SECONDS = 5 * 86400
DEFAULT_COOLDOWN_SECONDS = 14 * 86400
TIER_UNCONFIRMED = "unconfirmed_check_in"
TIER_RESOLVED_CARE = "resolved_care"
TIER_HIGH_NPS = "high_nps_advocacy"
FOLLOWUP_STATUS_LABEL = "AI-Draft-Ready"

FollowupTier = Literal["unconfirmed_check_in", "resolved_care", "high_nps_advocacy"]


class DraftNotCreatedError(Exception):
    """The draft creator has verified that this attempt created no Gmail draft."""


class FollowupStore:
    """Private SQLite audit log and local review queue."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS followup_records (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    last_message_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    draft_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    cooldown_until REAL NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}'
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_followup_thread_msg
                    ON followup_records(thread_id, last_message_id);
                CREATE INDEX IF NOT EXISTS idx_followup_cooldown
                    ON followup_records(thread_id, cooldown_until DESC);
                CREATE TABLE IF NOT EXISTS followup_optouts (
                    email TEXT PRIMARY KEY,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
            """)

    @contextmanager
    def _connection(self):
        # One connection per operation, shared only through the database file.
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _already_followed_up(db, thread_id, last_message_id) -> bool:
        return db.execute(
            """SELECT 1 FROM followup_records WHERE thread_id = ? AND last_message_id = ?
               AND status != 'draft_not_created'""",
            (thread_id, last_message_id),
        ).fetchone() is not None

    @staticmethod
    def _in_cooldown(db, thread_id, now_ts) -> bool:
        return db.execute(
            """SELECT 1 FROM followup_records WHERE thread_id = ? AND cooldown_until > ?
               AND status != 'draft_not_created' LIMIT 1""",
            (thread_id, now_ts),
        ).fetchone() is not None

    @staticmethod
    def _opted_out(db, email) -> bool:
        return db.execute(
            "SELECT 1 FROM followup_optouts WHERE email = ?", (extract_email_address(email),),
        ).fetchone() is not None

    def is_already_followed_up(self, thread_id: str, last_message_id: str) -> bool:
        with self._connection() as db:
            return self._already_followed_up(db, thread_id, last_message_id)

    def in_cooldown(self, thread_id: str, now_ts: float) -> bool:
        with self._connection() as db:
            return self._in_cooldown(db, thread_id, now_ts)

    def is_opted_out(self, email: str) -> bool:
        with self._connection() as db:
            return self._opted_out(db, email)

    def mark_opted_out(self, email: str, reason: str = "") -> None:
        address = extract_email_address(email)
        if not address:
            raise ValueError("An email address is required for an opt-out")
        with self._connection() as db:
            db.execute(
                """INSERT INTO followup_optouts (email, reason, created_at) VALUES (?, ?, ?)
                   ON CONFLICT(email) DO UPDATE SET reason = excluded.reason""",
                (address, reason, time.time()),
            )

    @staticmethod
    def _insert_record(db, thread_id, last_message_id, tier, draft_id, status,
                       now_ts, cooldown_seconds, metadata) -> None:
        db.execute(
            """INSERT INTO followup_records
                   (id, thread_id, last_message_id, tier, draft_id, status, created_at, cooldown_until, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(thread_id, last_message_id) DO UPDATE SET
                   tier = excluded.tier, draft_id = excluded.draft_id, status = excluded.status,
                   created_at = excluded.created_at, cooldown_until = excluded.cooldown_until,
                   metadata = excluded.metadata
               WHERE followup_records.status = 'draft_not_created'""",
            (uuid.uuid4().hex, thread_id, last_message_id, tier, draft_id, status,
             now_ts, now_ts + cooldown_seconds, json.dumps(metadata or {}, ensure_ascii=False)),
        )

    def record_followup(
        self, thread_id: str, last_message_id: str, tier: FollowupTier, draft_id: str = "",
        status: str = "draft_created", now_ts: float | None = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS, metadata: dict | None = None,
    ) -> None:
        now_ts = time.time() if now_ts is None else now_ts
        with self._connection() as db:
            self._insert_record(db, thread_id, last_message_id, tier, draft_id, status,
                                now_ts, cooldown_seconds, metadata)

    def list_records(self, limit: int = 100) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM followup_records ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(0, limit),),
            ).fetchall()
        return [dict(row, metadata=json.loads(row["metadata"])) for row in rows]

    def _claim(self, thread_id, last_message_id, email, tier, status,
               now_ts, cooldown_seconds, metadata) -> str:
        """Recheck exclusions and persist the reservation in one write transaction."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._opted_out(db, email):
                return "stored_opt_out"
            if self._already_followed_up(db, thread_id, last_message_id):
                return "already_followed_up"
            if self._in_cooldown(db, thread_id, now_ts):
                return "cooldown"
            self._insert_record(db, thread_id, last_message_id, tier, "", status,
                                now_ts, cooldown_seconds, metadata)
        return ""

    def _finish_draft(self, thread_id, last_message_id, status, draft_id) -> None:
        with self._connection() as db:
            db.execute(
                """UPDATE followup_records SET status = ?, draft_id = ?
                   WHERE thread_id = ? AND last_message_id = ? AND status = 'draft_creation_pending'""",
                (status, draft_id, thread_id, last_message_id),
            )


_TURN_HEADERS = (*AUTO_REPLY_HEADERS, "from", "reply-to", "subject", "date", "message-id",
                 "precedence", "list-id", "list-unsubscribe", "content-type")


def _headers(turn: dict) -> dict[str, str]:
    headers = turn.get("headers") or (turn.get("payload") or {}).get("headers") or {}
    if isinstance(headers, list):
        headers = {header["name"]: header.get("value", "") for header in headers if header.get("name")}
    normalized = {key.lower(): str(value or "") for key, value in headers.items()}
    fields = {key.lower(): value for key, value in turn.items()}
    for key in _TURN_HEADERS:
        if key in fields and fields[key]:
            normalized[key] = str(fields[key])
    if not normalized.get("from"):
        normalized["from"] = turn.get("sender") or turn.get("sender_email") or ""
    if not normalized.get("reply-to") and turn.get("reply_to"):
        normalized["reply-to"] = str(turn["reply_to"])
    return normalized


def _numeric_turn_timestamp(turn: dict) -> float | None:
    for key in ("ts_ms", "internalDate", "timestamp"):
        value = turn.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            timestamp = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(timestamp):
            if key != "timestamp" or abs(timestamp) >= 100_000_000_000:
                timestamp /= 1000
            return timestamp
    return None


def parse_turn_timestamp(turn: dict) -> float | None:
    """Read an epoch timestamp in seconds, falling back to the email Date header."""
    timestamp = _numeric_turn_timestamp(turn)
    if timestamp is not None:
        return timestamp
    try:
        parsed = parsedate_to_datetime(_headers(turn).get("date", ""))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _is_draft(turn: dict) -> bool:
    return bool(turn.get("is_draft") or turn.get("role") == "draft"
                or "DRAFT" in (turn.get("labelIds") or []))


def _conversation_turns(turns: list[dict], support_email: str) -> list[dict]:
    support_address = extract_email_address(support_email)
    messages = []
    for turn in turns:
        if _is_draft(turn):
            continue
        is_support = (turn.get("role") == "support" or turn.get("is_support") is True
                      or bool(support_address and extract_email_address(_headers(turn)["from"]) == support_address))
        messages.append({**turn, "is_support": is_support, "body": turn.get("body") or ""})
    # Client Date headers may be skewed. Use them for silence, never for ordering.
    timestamps = [_numeric_turn_timestamp(turn) for turn in messages]
    if all(timestamp is not None for timestamp in timestamps):
        messages = [turn for _, turn in sorted(zip(timestamps, messages), key=lambda item: item[0])]
    return messages


_OPT_OUT = re.compile(
    r"\b(?:unsubscribe|stop\s+(?:emailing|contacting|writing|messaging)|"
    r"(?:do not|don['’]t)\s+(?:contact|e-?mail\s+(?:me|us))|opt[ -]out|no more emails|leave me alone|"
    r"kontaktieren\s+Sie\s+mich\s+nicht\s+mehr|keine\s+weiteren\s+E[-‑ ]?Mails|"
    r"ne\s+(?:(?:me|nous)\s+contact(?:ez|er)\s+plus|plus\s+(?:me|nous)\s+contacter)|"
    r"no\s+me\s+(?:contact(?:e|es|en)|escrib(?:a|as|an))|"
    r"non\s+(?:mi\s+contatt(?:i|ate)|contatt(?:armi|atemi)|scrivetemi)\s+pi[ùu]|"
    r"n[ãa]o\s+(?:me\s+contat(?:e|em)|entre\s+(?:mais\s+)?em\s+contato\s+comigo)|"
    r"neem\s+geen\s+contact\s+meer\s+met\s+mij\s+op|mail\s+me\s+niet\s+meer)\b|"
    r"(?:不要再|请勿再?)联系我|連絡しないでください|더\s*이상\s*연락하지\s*마세요",
    re.I,
)
_AUTOMATED_SUBJECT = re.compile(
    r"\b(?:automatic repl(?:y|ies)|auto[ -]?reply|out of (?:the )?office|undeliverable|"
    r"undelivered mail|delivery (?:failure|failed|status notification|has failed)|mail delivery subsystem)\b",
    re.I,
)
_DELIVERY_REPORT = re.compile(r"\b(?:message/delivery-status|report-type\s*=\s*\"?delivery-status)\b", re.I)


@dataclass(frozen=True)
class FollowupEligibility:
    eligible: bool
    reason: str
    last_message_id: str = ""
    recipient_email: str = ""
    silence_seconds: float = 0
    triage: CustomerTriage | None = None
    rfc_message_id: str = ""


def _thread_id(thread_ctx: dict) -> str:
    return thread_ctx.get("thread_id") or thread_ctx.get("id") or ""


def _recipient(thread_ctx: dict, latest_customer: dict, support_email: str) -> tuple[str, str]:
    headers = _headers(latest_customer)
    sender = headers["from"]
    if is_website_support_form(headers):
        form = parse_website_support_form(latest_customer["body"])
        email = form_recipient(headers, form, support_email)
        return email, "" if email else "form_recipient_mismatch"
    if not sender:
        sender = (thread_ctx.get("customer_email") or thread_ctx.get("sender_email")
                  or thread_ctx.get("sender") or thread_ctx.get("customer") or "")
    email = valid_customer_email(sender, support_email)
    return email, "" if email else "invalid_customer_email"


def _automated(turn: dict, fallback_subject: str = "") -> bool:
    headers = _headers(turn)
    headers["subject"] = headers.get("subject") or fallback_subject
    # The normal inbound pipeline excludes our own address. This scanner
    # expects the latest turn from support and still checks its other headers.
    skipped, reason = should_skip_message(headers, support_email="")
    return bool(
        (skipped and reason != "missing_sender") or _AUTOMATED_SUBJECT.search(headers["subject"])
        or _DELIVERY_REPORT.search(headers.get("content-type", ""))
    )


def _evaluate(
    thread_ctx: dict, turns: list[dict], *, support_email: str, now_ts: float,
    silence_seconds: float, store: FollowupStore | None,
) -> FollowupEligibility:
    if not turns:
        return FollowupEligibility(False, "empty_thread")
    latest = turns[-1]
    last_id = (latest.get("id") or latest.get("message_id") or thread_ctx.get("latest_message_id")
               or thread_ctx.get("last_message_id") or "")
    if not latest["is_support"]:
        return FollowupEligibility(False, "latest_message_from_customer", last_id)
    if not _thread_id(thread_ctx) or not last_id:
        return FollowupEligibility(False, "missing_thread_or_message_id", last_id)
    last_ts = parse_turn_timestamp(latest)
    if last_ts is None:
        return FollowupEligibility(False, "missing_timestamp", last_id)
    silence = now_ts - last_ts
    if silence < silence_seconds:
        return FollowupEligibility(False, "silence_below_threshold", last_id, silence_seconds=silence)

    latest_headers = _headers(latest)
    subject = thread_ctx.get("subject") or latest_headers.get("subject", "")
    if any(_automated(turn, subject if turn is latest else "") for turn in turns):
        return FollowupEligibility(False, "automated_message", last_id, silence_seconds=silence)
    customers = [turn for turn in turns if not turn["is_support"]]
    if not customers:
        return FollowupEligibility(False, "invalid_customer_email", last_id, silence_seconds=silence)
    email, recipient_error = _recipient(thread_ctx, customers[-1], support_email)
    if recipient_error:
        return FollowupEligibility(False, recipient_error, last_id, silence_seconds=silence)
    if any(_OPT_OUT.search(clean_customer_text(turn["body"], strip_signature=False)) for turn in customers):
        return FollowupEligibility(False, "customer_opt_out", last_id, email, silence)
    triage = analyze_customer_emotion_and_risk(turns, subject=subject)
    reason = ""
    if SAFETY_RISK in triage.business_risks:
        reason = "safety_risk"
    elif DISPUTE_RISK in triage.business_risks:
        reason = "dispute_risk"
    elif triage.emotion_level == "E3":
        reason = "severe_emotion"
    elif thread_ctx.get("has_pending_draft") or any(
        _is_draft(turn) for turn in (thread_ctx.get("turns") or thread_ctx.get("messages") or [])
    ):
        reason = "pending_draft"
    elif _refund_closed(turns):
        reason = "refund_closed"
    elif store is not None:
        if store.is_opted_out(email):
            reason = "stored_opt_out"
        elif store.is_already_followed_up(_thread_id(thread_ctx), last_id):
            reason = "already_followed_up"
        elif store.in_cooldown(_thread_id(thread_ctx), now_ts):
            reason = "cooldown"
    rfc_message_id = (
        latest_headers.get("message-id", "").strip()
        or (thread_ctx.get("rfc_message_id") or "").strip()
    )
    return FollowupEligibility(not reason, reason or "eligible", last_id, email, silence, triage,
                               rfc_message_id=rfc_message_id)


def evaluate_thread_eligibility(
    thread_ctx: dict, *, support_email: str = "support@ikarao.com",
    now_ts: float | None = None, silence_seconds: float = DEFAULT_SILENCE_SECONDS,
    store: FollowupStore | None = None,
) -> FollowupEligibility:
    turns = _conversation_turns(thread_ctx.get("turns") or thread_ctx.get("messages") or [], support_email)
    return _evaluate(thread_ctx, turns, support_email=support_email,
                     now_ts=time.time() if now_ts is None else now_ts, silence_seconds=silence_seconds, store=store)


_STRONG_PRAISE = re.compile(
    r"\b(?:love(?:d|s)?\s+(?:this|it|the\s+\w+|my\s+\w+)|over\s+the\s+moon|"
    r"awesome|amazing|fantastic|wonderful|best\s+\w+\s+ever|5[- ]?stars?|"
    r"works?\s+(?:great|perfectly|beautifully|wonderfully))\b|非常满意|太棒了|好评",
    re.I,
)
_PRAISE_RECOMMENDATION = re.compile(r"\brecommend\b[^.!?\n]*[ \t](?:friends|family|others)\b", re.I)
_FULFILLMENT_CONFIRMATION = re.compile(
    r"\b(?:replacement (?:unit |device )?(?:has been |was )?(?:shipped|delivered)|"
    r"replacement tracking number)\b",
    re.I,
)
_REFUND_CONFIRMATION = re.compile(
    r"\b(?:refund (?:has been |was )?(?:processed|issued|completed)|"
    r"(?:we|i)(?: have|['’]ve)? (?:already )?(?:processed|issued|completed) "
    r"(?:(?:your|the|a) )?(?:full |partial )?refund)\b", re.I,
)
_CUSTOMER_REFUND_RECEIPT = re.compile(
    r"\b(?:(?:i|we)(?: have|['’]ve)? (?:already )?(?:received|got) "
    r"(?:(?:my|our|the|a) )?(?:full |partial )?refund|"
    r"refund (?:came through|(?:has been |was )?(?:received|credited)))\b", re.I,
)
_CUSTOMER_REPLACEMENT_CONFIRMATION = re.compile(
    r"\b(?:(?:received|got) (?:the |my |our |a )?replacement|"
    r"replacement (?:unit |device )?(?:(?:has )?arrived|works?))\b", re.I,
)
_UNCONFIRMED_FULFILLMENT = re.compile(
    r"\b(?:will|would|if|once|when|not|yet|never|pending|cannot|\w+n['’]t|waiting|looking|"
    r"check(?:ing)?|no (?:valid )?tracking number|unavailable|please (?:provide|send|share))\b|\?",
    re.I,
)
_UNRESOLVED_AFTER_FULFILLMENT = re.compile(
    r"\b(?:hasn['’]t arrived|haven['’]t received|didn['’]t (?:arrive|get|receive)|"
    r"cuts? out|stopped working)\b",
    re.I,
)


def _has_unresolved_markers(text: str) -> bool:
    remaining = _STRONG_PRAISE.sub("", RESOLUTION_CONFIRMATION.sub("", text))
    return bool(UNRESOLVED_MARKERS.search(remaining))


def _confirmed_clauses(text: str) -> list[str]:
    return [clause for clause in re.split(r"(?<=[.!?])\s+|\n+", text)
            if not _UNCONFIRMED_FULFILLMENT.search(clause)]


def _refund_closed(turns: list[dict]) -> bool:
    for turn in reversed(turns):
        clauses = _confirmed_clauses(clean_customer_text(turn["body"], strip_signature=False))
        replacement = (_FULFILLMENT_CONFIRMATION if turn["is_support"]
                       else _CUSTOMER_REPLACEMENT_CONFIRMATION)
        if any(replacement.search(clause) for clause in clauses):
            return False
        if any(_REFUND_CONFIRMATION.search(clause) or (
            not turn["is_support"] and _CUSTOMER_REFUND_RECEIPT.search(clause)
        ) for clause in clauses):
            return True
    return False


def classify_followup_tier(
    turns: list[dict], subject: str = "", *, support_email: str = "support@ikarao.com",
) -> FollowupTier:
    """Use current message bodies to distinguish praise, resolution, and silence."""
    messages = _conversation_turns(turns, support_email)
    customers = [turn for turn in messages if not turn["is_support"]]
    if not customers:
        return TIER_UNCONFIRMED
    latest_text = clean_customer_text(customers[-1]["body"], strip_signature=False)
    if not _has_unresolved_markers(latest_text):
        # The words between "recommend" and its audience can contain a complaint.
        if _STRONG_PRAISE.search(latest_text) or _PRAISE_RECOMMENDATION.search(latest_text):
            return TIER_HIGH_NPS
        if RESOLUTION_CONFIRMATION.search(latest_text):
            return TIER_RESOLVED_CARE

    for turn in reversed(messages):
        body = clean_customer_text(turn["body"], strip_signature=False)
        if not turn["is_support"]:
            if _has_unresolved_markers(body) or _UNRESOLVED_AFTER_FULFILLMENT.search(body):
                break
            continue
        if any(_FULFILLMENT_CONFIRMATION.search(clause) for clause in _confirmed_clauses(body)):
            return TIER_RESOLVED_CARE
    return TIER_UNCONFIRMED


_FOLLOWUP_GREETINGS = {
    "en": ("Hello,", "Hello {name},"),
    "de": ("Guten Tag,", "Guten Tag, {name},"),
    "fr": ("Bonjour,", "Bonjour {name},"),
    "es": ("Hola,", "Hola, {name}:"),
    "it": ("Buongiorno,", "Buongiorno {name},"),
    "nl": ("Hallo,", "Hallo {name},"),
    "pt": ("Olá,", "Olá, {name}!"),
    "zh": ("您好！", "{name}，您好！"),
    "ja": ("こんにちは。", "{name}様"),
    "ru": ("Здравствуйте!", "Здравствуйте, {name}!"),
    "ko": ("안녕하세요.", "{name} 님, 안녕하세요."),
}

_FOLLOWUP_TEMPLATES = {
    "en": {
        TIER_UNCONFIRMED: "Did the steps in our last email help, or do you still need a hand? "
                          "If you're stuck, just reply and let us know where you left off.",
        TIER_RESOLVED_CARE: "We wanted to check that your Ikarao is working smoothly. "
                            "If anything new has come up, just reply and we'll be happy to help.",
        TIER_HIGH_NPS: "Thanks for letting us know you're enjoying your Ikarao! "
                       "For your next karaoke night, try putting together a short playlist and testing the mic "
                       "volume before guests arrive. If you'd like, invite friends or family to sing along.",
    },
    "de": {
        TIER_UNCONFIRMED: "Haben die Schritte aus unserer letzten E-Mail geholfen, oder brauchen Sie noch Hilfe? "
                          "Antworten Sie einfach auf diese Nachricht und sagen Sie uns, wo Sie nicht weiterkommen.",
        TIER_RESOLVED_CARE: "Wir wollten nachfragen, ob mit Ihrem Ikarao-Gerät alles rundläuft. "
                            "Wenn neue Fragen auftauchen, helfen wir Ihnen gerne weiter.",
        TIER_HIGH_NPS: "Danke, dass Sie uns erzählt haben, wie viel Freude Ihnen Ihr Ikarao-Gerät macht! "
                       "Für Ihren nächsten Karaokeabend können Sie vorab eine kurze Playlist erstellen und "
                       "die Mikrofonlautstärke testen. Wenn Sie mögen, laden Sie Freunde oder Familie zum Mitsingen ein.",
    },
    "fr": {
        TIER_UNCONFIRMED: "Les étapes de notre dernier message vous ont-elles aidé, ou avez-vous encore besoin d'aide ? "
                          "Si vous êtes bloqué, répondez simplement en nous disant où vous en êtes.",
        TIER_RESOLVED_CARE: "Nous voulions vérifier que votre appareil Ikarao fonctionne bien. "
                            "Si une nouvelle question se pose, répondez à ce message et nous vous aiderons avec plaisir.",
        TIER_HIGH_NPS: "Merci de nous avoir dit que vous appréciez votre appareil Ikarao ! "
                       "Pour votre prochaine soirée karaoké, préparez une courte playlist et testez le volume "
                       "du micro avant l'arrivée des invités. Si le cœur vous en dit, invitez vos proches à chanter avec vous.",
    },
    "es": {
        TIER_UNCONFIRMED: "¿Le sirvieron los pasos de nuestro último correo o todavía necesita ayuda? "
                          "Si necesita ayuda con algún paso, responda a este mensaje y cuéntenos en cuál se quedó.",
        TIER_RESOLVED_CARE: "Queríamos saber si su equipo Ikarao está funcionando bien. "
                            "Si le ha surgido alguna duda, responda a este mensaje y con gusto le ayudaremos.",
        TIER_HIGH_NPS: "¡Gracias por contarnos que está disfrutando de su equipo Ikarao! "
                       "Para su próxima noche de karaoke, pruebe a preparar una lista corta de canciones y a ajustar "
                       "el volumen del micrófono antes de que lleguen los invitados. Si le apetece, invite a sus amigos o familiares a cantar.",
    },
    "it": {
        TIER_UNCONFIRMED: "Le indicazioni della nostra ultima email sono state utili o ha ancora bisogno di aiuto? "
                          "Se si è bloccato a un passaggio, ci risponda indicando quale.",
        TIER_RESOLVED_CARE: "Volevamo sapere se il suo dispositivo Ikarao funziona bene. "
                            "Se ha altre domande, risponda a questo messaggio e saremo lieti di aiutarla.",
        TIER_HIGH_NPS: "Grazie per averci raccontato quanto si sta divertendo con il suo dispositivo Ikarao! "
                       "Per la prossima serata karaoke, provi a preparare una breve playlist e a regolare il volume "
                       "del microfono prima che arrivino gli ospiti. Se le va, inviti amici o familiari a cantare con lei.",
    },
    "nl": {
        TIER_UNCONFIRMED: "Hebben de stappen in onze vorige e-mail geholpen, of hebt u nog hulp nodig? "
                          "Als u ergens vastloopt, laat ons dan gerust weten bij welke stap.",
        TIER_RESOLVED_CARE: "We wilden even vragen of uw Ikarao-apparaat goed werkt. "
                            "Als u nieuwe vragen hebt, antwoord dan gerust op deze e-mail. We helpen u graag.",
        TIER_HIGH_NPS: "Bedankt dat u ons liet weten dat u plezier hebt met uw Ikarao-apparaat! "
                       "Maak voor uw volgende karaokeavond alvast een korte afspeellijst en test het microfoonvolume "
                       "voordat uw gasten komen. Nodig gerust vrienden of familie uit om mee te zingen.",
    },
    "pt": {
        TIER_UNCONFIRMED: "Os passos do nosso último e-mail ajudaram ou ainda precisa de ajuda? "
                          "Se tiver dificuldade em algum passo, basta responder a esta mensagem e dizer-nos em qual.",
        TIER_RESOLVED_CARE: "Gostaríamos de saber se o seu equipamento Ikarao está a funcionar bem. "
                            "Se surgir alguma dúvida, basta responder a este e-mail. Teremos todo o gosto em ajudar.",
        TIER_HIGH_NPS: "Agradecemos por nos contar que está a gostar do seu equipamento Ikarao! "
                       "Para a próxima sessão de karaoke, experimente preparar uma lista curta de músicas e testar "
                       "o volume do microfone antes de os convidados chegarem. Se quiser, convide amigos ou familiares a cantar consigo.",
    },
    "zh": {
        TIER_UNCONFIRMED: "想跟您确认一下，上封邮件里的步骤有帮您解决问题吗？"
                          "如果还需要帮助，直接回信告诉我们卡在哪一步就好。",
        TIER_RESOLVED_CARE: "想问问您的 Ikarao 设备最近用起来是否顺利。"
                            "如果遇到新的问题，欢迎随时回信，我们很乐意帮忙。",
        TIER_HIGH_NPS: "谢谢您告诉我们您喜欢用 Ikarao 唱歌！下次聚会前，可以先挑几首想唱的歌，"
                       "趁客人到来前试一下麦克风音量。也欢迎邀请亲友一起唱。",
    },
    "ja": {
        TIER_UNCONFIRMED: "前回のメールでご案内した手順で、問題は解消しましたか。"
                          "まだお困りでしたら、どの手順で止まったかをこのメールへの返信でお知らせください。",
        TIER_RESOLVED_CARE: "その後、Ikaraoの機器は問題なくお使いいただけていますか。"
                            "新たにご不明な点がありましたら、お気軽にこのメールにご返信ください。",
        TIER_HIGH_NPS: "Ikaraoでカラオケを楽しんでいただけていると伺い、嬉しく思います。"
                       "次回は、集まりの前に数曲選んでおき、マイクの音量を試しておくとスムーズです。"
                       "よろしければ、ご友人やご家族も誘って一緒に歌ってみてください。",
    },
    "ru": {
        TIER_UNCONFIRMED: "Помогли ли шаги из нашего предыдущего письма? Если проблема осталась, подскажите, пожалуйста, на каком этапе возникла трудность.",
        TIER_RESOLVED_CARE: "Подскажите, пожалуйста, всё ли сейчас работает как ожидалось? Если возникли новые вопросы, мы будем рады помочь.",
        TIER_HIGH_NPS: "Спасибо, что поделились впечатлениями! Перед следующим вечером караоке можно заранее составить список песен и проверить громкость микрофона.",
    },
    "ko": {
        TIER_UNCONFIRMED: "지난 이메일에서 안내해 드린 방법으로 문제가 해결되었나요? "
                          "아직 도움이 필요하시다면 어느 단계에서 어려움이 있었는지 회신해 주세요.",
        TIER_RESOLVED_CARE: "그동안 Ikarao 기기를 문제없이 사용하고 계신지 궁금해서 연락드렸습니다. "
                            "새로 궁금한 점이 생기면 언제든 이 이메일에 회신해 주세요.",
        TIER_HIGH_NPS: "Ikarao로 즐겁게 노래하고 계신다니 기쁩니다! 다음 모임에서는 미리 노래 몇 곡을 골라 두고 "
                       "손님이 오기 전에 마이크 볼륨을 확인해 보세요. 원하시면 친구나 가족과 함께 노래를 즐겨 보세요.",
    },
}


def generate_followup_draft(
    tier: FollowupTier, turns: list[dict], *, customer_name: str = "", reply_language: str = "auto",
) -> dict:
    language = target_language(turns) if reply_language == "auto" else reply_language
    if language not in _FOLLOWUP_TEMPLATES:
        language = "en"
    name = " ".join(customer_name.split())
    greeting, named_greeting = _FOLLOWUP_GREETINGS[language]
    if name:
        greeting = named_greeting.format(name=name)
    body = f"{greeting}\n\n{_FOLLOWUP_TEMPLATES[language][tier]}"
    return {"language": language, "body": body, "compliance_warnings": inspect_draft_reply_compliance(body)}


class FollowupScanner:
    """Scan snapshots and prepare follow-up drafts for human review."""

    def __init__(
        self, store: FollowupStore, *, draft_creator=None,
        support_email: str = "support@ikarao.com", silence_seconds: float = DEFAULT_SILENCE_SECONDS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS, enabled: bool = False,
    ) -> None:
        self.store = store
        self.draft_creator = draft_creator
        self.support_email = support_email
        self.silence_seconds = silence_seconds
        self.cooldown_seconds = cooldown_seconds
        self.enabled = enabled

    def run(
        self, threads: list[dict], *, dry_run: bool = True, enabled: bool | None = None,
        now_ts: float | None = None,
    ) -> dict:
        active = self.enabled if enabled is None else enabled
        report = {"enabled": active, "dry_run": dry_run, "scanned": 0, "eligible": 0,
                  "drafts_created": 0, "queued": 0, "skipped": 0, "blocked_compliance": 0, "results": []}
        if not active:
            return report

        now_ts = time.time() if now_ts is None else now_ts
        for thread in threads:
            report["scanned"] += 1
            tid = _thread_id(thread)
            turns = _conversation_turns(thread.get("turns") or thread.get("messages") or [], self.support_email)
            elig = _evaluate(thread, turns, support_email=self.support_email,
                             now_ts=now_ts, silence_seconds=self.silence_seconds, store=self.store)
            result = {"thread_id": tid, "last_message_id": elig.last_message_id}
            report["results"].append(result)
            if not elig.eligible:
                report["skipped"] += 1
                result.update(action="skipped", reason=elig.reason)
                continue

            report["eligible"] += 1
            subject = thread.get("subject") or _headers(turns[-1]).get("subject", "")
            tier = classify_followup_tier(turns, subject, support_email=self.support_email)
            draft = generate_followup_draft(tier, turns, customer_name=thread.get("customer_name") or "",
                                            reply_language=thread.get("reply_language") or "auto")
            body = draft["body"]
            warnings = draft["compliance_warnings"]
            result.update(tier=tier, language=draft["language"])
            metadata = {"language": draft["language"]}
            if warnings:
                report["blocked_compliance"] += 1
                result.update(action="blocked_compliance", compliance_warnings=warnings)
                if not dry_run:
                    self.store.record_followup(tid, elig.last_message_id, tier, status="blocked_compliance",
                                               now_ts=now_ts, cooldown_seconds=self.cooldown_seconds,
                                               metadata={**metadata, "compliance_warnings": warnings})
                continue
            if dry_run:
                result.update(action="preview", draft_body=body)
                continue

            status = "draft_creation_pending" if self.draft_creator is not None and elig.rfc_message_id else "queued"
            if status == "queued":
                metadata.update(subject=subject, recipient_email=elig.recipient_email, draft_body=body)
                if self.draft_creator is not None:
                    metadata["queue_reason"] = "missing_rfc_message_id"
            reason = self.store._claim(tid, elig.last_message_id, elig.recipient_email, tier, status,
                                       now_ts, self.cooldown_seconds, metadata)
            if reason:
                report["skipped"] += 1
                result.update(action="skipped", reason=reason)
                continue
            if status == "queued":
                report["queued"] += 1
                result.update(action="queued")
                continue

            try:
                draft_id = self.draft_creator(thread_id=tid, to_email=elig.recipient_email, subject=subject,
                                              rfc_message_id=elig.rfc_message_id, reply_body=body,
                                              status_label=FOLLOWUP_STATUS_LABEL)
                draft_id = str(draft_id or "")
            except DraftNotCreatedError as exc:
                self.store._finish_draft(tid, elig.last_message_id, "draft_not_created", "")
                result.update(action="draft_not_created", error=type(exc).__name__)
                continue
            except Exception as exc:
                # A callback may have created a draft before raising. Retain
                # the reservation so a repeat scan cannot create a second one.
                self.store._finish_draft(tid, elig.last_message_id, "draft_failed", "")
                result.update(action="draft_failed", error=type(exc).__name__)
                continue

            self.store._finish_draft(tid, elig.last_message_id, "draft_created", draft_id)
            report["drafts_created"] += 1
            result.update(action="draft_created", draft_id=draft_id)
        return report
