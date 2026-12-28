#!/usr/bin/env python3
"""Report human edit distance from a local SQLite review archive."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.hitl_metrics import evaluate_hitl_edits


def _percent(rate: float | None) -> str:
    return "—" if rate is None else f"{rate:.1%}"


def render_markdown(report: dict) -> str:
    lines = ["# HITL edit-distance summary", ""]
    if report["status"] == "no_data":
        reason = ("No local review archive was found." if report["reason"] == "archive_not_discovered"
                  else "No sent events were found in the reporting window.")
        lines.extend([f"**no_data** · {reason}", ""])
    lines.extend([
        "| Category | Sent | Paired | Manual | Verbatim | Light edit | Major rewrite | Mean edit | Median edit | 7-day follow-up | Shadow mode |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])
    for category, group in [("**Overall**", report["overall"]), *report["by_category"].items()]:
        name = category.replace("|", r"\|").replace("\n", " ").replace("\r", " ")
        ready = group.get("shadow_mode_candidate")
        shadow = "—" if ready is None else "Candidate" if ready else "Hold"
        rates = ("verbatim_rate", "light_edit_rate", "major_rewrite_rate", "mean_edit_ratio", "median_edit_ratio")
        cells = [name, group["total_sent"], group["paired_with_ai_draft"], group["manual_without_ai_draft"],
                 *(_percent(group[key]) for key in rates), _percent(group["followup_within_7d_rate"]), shadow]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    lines.extend(["", "Edit rates use scored AI draft pairs. Follow-up rates use completed seven-day windows and include a same-thread review-event proxy."])
    return "\n".join(lines) + "\n"


def _report_paths(parser: argparse.ArgumentParser, db_path: Path | None, *outputs: Path | None) -> None:
    paths = [p.expanduser().resolve() for p in outputs if p is not None]
    if db_path is not None:
        base = db_path.expanduser().resolve()
        paths.extend(Path(f"{base}{suffix}") for suffix in ("", "-wal", "-shm", "-journal"))
    for index, path in enumerate(paths[:sum(output is not None for output in outputs)]):
        for other in paths[index + 1:]:
            if path == other or (path.exists() and other.exists() and path.samefile(other)):
                parser.error("report outputs must be distinct from each other and from the archive files")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Review archive path (default: local .data/review-history.db).")
    parser.add_argument("--days", type=int, help="Only report sends within this many days.")
    parser.add_argument("--min-samples", type=int, default=20, help="Minimum scored draft pairs per category.")
    parser.add_argument("--json-out", type=Path, help="Optional path for the JSON report.")
    parser.add_argument("--md-out", type=Path, help="Optional path for a copy of the Markdown summary.")
    parser.add_argument("--strip-signature", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    db_path = args.db
    local = PROJECT_ROOT / ".data" / "review-history.db"
    if db_path is None and local.is_file():
        db_path = local
    try:
        _report_paths(parser, db_path, args.json_out, args.md_out)
        report = evaluate_hitl_edits(db_path, days=args.days, min_samples=args.min_samples,
                                     strip_signature=args.strip_signature)
        markdown = render_markdown(report)
        if args.json_out is not None:
            args.json_out.expanduser().write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.md_out is not None:
            args.md_out.expanduser().write_text(markdown, encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(markdown, end="")


if __name__ == "__main__":
    main()
