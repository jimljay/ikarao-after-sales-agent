"""Summarize human-reviewed customer outcomes locally, without mail or LLM access."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
from statistics import median

_FIELDS = {"group", "goal", "version", "intent", "outcome", "extra_replies",
           "avoidable", "actionable", "critical_error", "reviewed"}
_OUTCOMES = ("resolved", "partial", "unresolved", "unknown")


def split_for(group: str) -> str:
    """Keep all goals in one linked conversation group on the same side."""
    digest = hashlib.sha256(("support-v1/" + group).encode()).digest()
    return "holdout" if int.from_bytes(digest[:8], "big") % 5 == 0 else "development"


def _valid(row: dict) -> bool:
    # Strict schema: reject unreviewed labels, free-form mail and duplicate targets.
    return (
        isinstance(row, dict) and set(row) == _FIELDS and row["reviewed"] is True
        and isinstance(row["group"], str) and re.fullmatch("[0-9a-f]{32}", row["group"])
        and type(row["goal"]) is int and row["goal"] >= 1
        and isinstance(row["version"], str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", row["version"])
        and isinstance(row["intent"], str) and re.fullmatch("[a-z_]{1,40}", row["intent"])
        and row["outcome"] in _OUTCOMES
        and type(row["extra_replies"]) is int and row["extra_replies"] >= 0
        and all(type(row[field]) is bool for field in ("avoidable", "actionable", "critical_error"))
        and (not row["avoidable"] or row["extra_replies"] > 0)
    )


def summarize(rows: list[dict]) -> dict:
    totals = Counter(row["outcome"] for row in rows)
    n = len(rows)
    known = n - totals["unknown"]
    return {
        "goals": n,
        "outcomes": {key: totals[key] for key in _OUTCOMES},
        "resolved_rate_known_only": totals["resolved"] / known if known else None,
        "first_actionable_rate": sum(row["actionable"] for row in rows) / n,
        "avoidable_followup_rate": sum(row["avoidable"] for row in rows) / n,
        "median_extra_customer_replies": median(row["extra_replies"] for row in rows),
        "critical_errors": sum(row["critical_error"] for row in rows),
    }


def evaluate(lines, split: str) -> dict:
    if split not in ("development", "holdout"):
        raise ValueError("unknown split")
    seen = set()
    cohorts = defaultdict(list)
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            raise ValueError(f"invalid JSON on line {i}") from None
        if not _valid(row):
            raise ValueError(f"invalid or unreviewed observation on line {i}")
        key = (row["group"], row["goal"])
        if key in seen:
            raise ValueError(f"duplicate goal on line {i}")
        seen.add(key)
        if split_for(row["group"]) == split:
            cohorts[row["version"]].append(row)
    reports = {}
    for version, rows in sorted(cohorts.items()):
        reports[version] = summarize(rows)
        if split == "development":
            by_intent = defaultdict(list)
            for row in rows:
                by_intent[row["intent"]].append(row)
            reports[version]["by_intent"] = {
                intent: summarize(group) for intent, group in sorted(by_intent.items())
            }
    return {"split": split, "status": "observed" if reports else "no_data", "versions": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path, help="Private reviewed JSONL, one row per customer goal")
    parser.add_argument("--split", choices=("development", "holdout"), default="development")
    args = parser.parse_args()
    try:
        with args.labels.open(encoding="utf-8") as source:
            report = evaluate(source, args.split)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
