"""Compute edit and repeat-contact metrics from an offline, read-only review archive."""
from __future__ import annotations

import bisect
import json
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from statistics import mean, median

from app.mail_display import split_generated_signature

DAY = 86400
FOLLOWUP_WINDOW = 7 * DAY
FALLBACK_WINDOW = 30 * DAY
BUCKETS = ("verbatim", "light_edit", "major_rewrite")
DEFAULT_SIGNATURE_PATTERNS = (
    r"(?m)^--[ \t]*\n[\s\S]+\Z",
    r"(?im)^(?:best|kind) regards,[ \t]*(?:\n[ \t]*[^\n.!?]{1,60})?[ \t]*\Z",
)


def normalize_text(text: str, *, strip_signature: bool = True,
                   signature_patterns: tuple[str, ...] = DEFAULT_SIGNATURE_PATTERNS) -> str:
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    value = "\n".join(line.rstrip() for line in value.split("\n")).strip("\n")
    if strip_signature:
        for pattern in signature_patterns:
            if match := re.search(pattern, value):
                value = value[:match.start()]
        value, _ = split_generated_signature(value)
    return value.rstrip()


def _read_archive(path: Path, cutoff: float | None, now: float) -> tuple[list[dict], dict]:
    # as_uri percent-encodes filename characters that can otherwise change URI options.
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Probe the expected schema even if the archive has no sends.
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "review_events" not in tables:
            raise ValueError("database is missing the review_events table")
        rows = db.execute("""
            WITH threads AS (
                SELECT DISTINCT thread_id FROM review_events
                WHERE action = 'sent' AND created_at <= ? AND (? IS NULL OR created_at >= ?)
            )
            SELECT e.id, e.thread_id, e.draft_id, e.action, e.created_at, e.data
            FROM threads JOIN review_events e USING (thread_id)
            WHERE e.action IN ('generated', 'sent') AND e.created_at <= ?
            ORDER BY e.thread_id, e.created_at, e.rowid
        """, (now, cutoff, cutoff, now)).fetchall()
        conversations = {}
        if "conversations" in tables and rows:
            snapshots = db.execute("""
                SELECT c.id, c.snapshot FROM conversations c
                WHERE EXISTS (
                    SELECT 1 FROM review_events e
                    WHERE e.thread_id = c.id AND e.action = 'sent'
                      AND e.created_at <= ? AND (? IS NULL OR e.created_at >= ?)
                )
            """, (now, cutoff, cutoff)).fetchall()
            conversations = {row["id"]: json.loads(row["snapshot"]) for row in snapshots}
    return [{**dict(row), "data": json.loads(row["data"])} for row in rows], conversations


def _turn_time(turn: dict) -> float | None:
    received = turn.get("received_ms")
    if received:
        try:
            seconds = float(received) / 1000
            if seconds > 0:
                return seconds
        except (TypeError, ValueError):
            pass
    raw = turn.get("date")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            stamp = parsedate_to_datetime(raw)
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
    except (ValueError, OverflowError, TypeError):
        return None


def _customer_contact_times(snapshot: dict) -> list[float]:
    return sorted(stamp for turn in snapshot.get("turns", [])
                  if not turn.get("is_support") and not turn.get("is_draft")
                  and turn.get("profile_eligible") is not False
                  and turn.get("role", "customer") == "customer"
                  and (stamp := _turn_time(turn)) is not None)


def _event_followup(events: list[dict], times: list[float], start: int,
                    sent_at: float, end_at: float, parent: str | None) -> bool:
    first = bisect.bisect_right(times, sent_at, lo=start)
    stop = bisect.bisect_right(times, end_at, lo=first)
    return any(
        event["action"] == "sent" or not parent or event["data"].get("parent_message_id") != parent
        for event in events[first:stop]
    )


def _dimensions(generated: dict, sent: dict) -> dict:
    stamp = datetime.fromtimestamp(sent["created_at"], timezone.utc).isocalendar()
    data = sent["data"]
    plan = generated.get("support_plan") or data.get("support_plan") or {}
    return {
        "category": (generated.get("detected_category") or data.get("detected_category") or
                     plan.get("detected_category") or plan.get("category") or "unknown"),
        "status_label": generated.get("status_label") or data.get("status_label") or plan.get("status_label") or "unknown",
        "actor": data.get("actor") or "unknown",
        "iso_week": f"{stamp.year:04d}-W{stamp.week:02d}",
    }


def _thread_rows(events: list[dict], snapshot: dict, cutoff: float | None, now: float,
                 strip_signature: bool, signature_patterns: tuple[str, ...]) -> list[dict]:
    rows = []
    by_draft = {}
    current = []
    contacts = _customer_contact_times(snapshot)
    times = [event["created_at"] for event in events]
    consumed = set()
    for index, sent in enumerate(events):
        if sent["action"] == "generated":
            if isinstance(sent["data"].get("draft_reply"), str) and sent["data"]["draft_reply"].strip():
                if sent["draft_id"]:
                    by_draft[sent["draft_id"]] = sent
                current.append(sent)
            continue

        parent = sent["data"].get("parent_message_id")
        chosen = by_draft.pop(sent["draft_id"], None)
        method = "exact_draft_id"
        if chosen is None or chosen["id"] in consumed or (
                parent and chosen["data"].get("parent_message_id") not in (None, "", parent)):
            chosen = next((candidate for candidate in reversed(current)
                           if candidate["id"] not in consumed
                           and sent["created_at"] - candidate["created_at"] <= FALLBACK_WINDOW
                           and (not parent or candidate["data"].get("parent_message_id") in (None, "", parent))), None)
            method = "same_thread_since_previous_send"
        current.clear()
        if chosen:
            consumed.add(chosen["id"])
        if cutoff is not None and sent["created_at"] < cutoff:
            continue
        generated = chosen["data"] if chosen else {}
        sent_at = sent["created_at"]
        end_at = min(now, sent_at + FOLLOWUP_WINDOW)
        contact_index = bisect.bisect_right(contacts, sent_at)
        followup = contact_index < len(contacts) and contacts[contact_index] <= end_at
        source = "customer_turn" if followup else None
        if not followup and _event_followup(events, times, index + 1, sent_at, end_at,
                                            parent or generated.get("parent_message_id")):
            source = "review_event_proxy"
        body = sent["data"].get("body")
        row = {
            "sent_event_id": sent["id"],
            "generated_event_id": chosen["id"] if chosen else None,
            "sent_at": sent_at,
            "pairing": method if chosen else "manual_without_ai_draft",
            **_dimensions(generated, sent),
            "similarity_ratio": None,
            "edit_ratio": None,
            "char_delta": None,
            "bucket": "unscorable_sent_body" if chosen else "manual_without_ai_draft",
            "followup_within_7d": source is not None,
            "followup_source": source,
            "followup_window_complete": now >= sent_at + FOLLOWUP_WINDOW,
        }
        if chosen and isinstance(body, str):
            options = {"strip_signature": strip_signature, "signature_patterns": signature_patterns}
            draft_norm = normalize_text(generated["draft_reply"], **options)
            sent_norm = normalize_text(body, **options)
            similarity = SequenceMatcher(None, draft_norm, sent_norm, autojunk=False).ratio()
            edit = round(1 - similarity, 4)
            row.update(similarity_ratio=similarity, edit_ratio=edit, char_delta=len(sent_norm) - len(draft_norm),
                       bucket="verbatim" if edit <= 0.05 else "light_edit" if edit <= 0.25 else "major_rewrite")
        rows.append(row)
    return rows


def _summary(rows: list[dict]) -> dict:
    edits = [row["edit_ratio"] for row in rows if row["edit_ratio"] is not None]
    observed = [row for row in rows if row["followup_window_complete"]]
    return {
        "total_sent": len(rows),
        "paired_with_ai_draft": sum(row["generated_event_id"] is not None for row in rows),
        "manual_without_ai_draft": sum(row["pairing"] == "manual_without_ai_draft" for row in rows),
        "scored_pairs": len(edits),
        "unscorable_pairs": sum(row["bucket"] == "unscorable_sent_body" for row in rows),
        **{f"{bucket}_rate": round(sum(row["bucket"] == bucket for row in rows) / len(edits), 4)
           if edits else None for bucket in BUCKETS},
        "mean_edit_ratio": round(mean(edits), 4) if edits else None,
        "median_edit_ratio": round(median(edits), 4) if edits else None,
        "complete_followup_windows": len(observed),
        "followup_within_7d_rate": round(sum(row["followup_within_7d"] for row in observed) / len(observed), 4)
        if observed else None,
    }


def _gate(summary: dict, thresholds: dict) -> dict:
    reasons = []
    if summary["scored_pairs"] < thresholds["min_samples"]:
        reasons.append(f"scored_pairs {summary['scored_pairs']} below {thresholds['min_samples']}")
    for metric, threshold, above in (
        ("verbatim_rate", "min_verbatim_rate", False),
        ("major_rewrite_rate", "max_major_rewrite_rate", True),
        ("followup_within_7d_rate", "max_followup_7d_rate", True),
    ):
        rate, limit = summary[metric], thresholds[threshold]
        if rate is None:
            reasons.append(f"{metric} unavailable")
        elif (rate > limit if above else rate < limit):
            reasons.append(f"{metric} {rate:.2%} {'above' if above else 'below'} {limit:.2%}")
    return {"shadow_mode_candidate": not reasons, "gate_reasons": reasons}


def evaluate_hitl_edits(db_path: str | Path | None, *, days: int | None = None,
                        min_samples: int = 20, min_verbatim_rate: float = 0.90,
                        max_major_rewrite_rate: float = 0.02, max_followup_7d_rate: float = 0.15,
                        strip_signature: bool = True, signature_patterns: tuple[str, ...] = DEFAULT_SIGNATURE_PATTERNS,
                        now: float | None = None) -> dict:
    """Report only metrics and audit IDs; the report contains no mail bodies or addresses."""
    if days is not None and (type(days) is not int or days < 1):
        raise ValueError("days must be a positive integer")
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError("min_samples must be a positive integer")
    if any(not 0 <= rate <= 1 for rate in (min_verbatim_rate, max_major_rewrite_rate, max_followup_7d_rate)):
        raise ValueError("rate thresholds must be between 0 and 1")
    now = time.time() if now is None else now
    cutoff = now - days * DAY if days is not None else None
    thresholds = {"min_samples": min_samples, "min_verbatim_rate": min_verbatim_rate,
                  "max_major_rewrite_rate": max_major_rewrite_rate, "max_followup_7d_rate": max_followup_7d_rate}
    rows = []
    if db_path is not None:
        path = Path(db_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"no_data: archive file not found: {path}")
        events, snapshots = _read_archive(path, cutoff, now)
        threads = defaultdict(list)
        for event in events:
            threads[event["thread_id"]].append(event)
        for thread, group in threads.items():
            rows.extend(_thread_rows(group, snapshots.get(thread, {}), cutoff, now, strip_signature, signature_patterns))
    breakdowns = {}
    for dimension in ("category", "status_label", "actor", "iso_week"):
        groups = defaultdict(list)
        for row in rows:
            groups[row[dimension]].append(row)
        summaries = {key: _summary(group) for key, group in sorted(groups.items())}
        if dimension == "category":
            for summary in summaries.values():
                summary.update(_gate(summary, thresholds))
        breakdowns[f"by_{dimension}"] = summaries
    return {
        "status": "ok" if rows else "no_data",
        "reason": None if rows else ("archive_not_discovered" if db_path is None else "no_sent_events_in_window"),
        "as_of": now,
        "lookback_days": days,
        "strip_signature": strip_signature,
        "thresholds": thresholds,
        "overall": _summary(rows),
        **breakdowns,
        "observations": rows,
    }
