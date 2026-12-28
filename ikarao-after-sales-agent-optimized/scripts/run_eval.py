#!/usr/bin/env python3
"""Run golden agent evaluations or the network-free policy checks."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


from app.email_parser import extract_email_address, extract_external_media_links, extract_order_id_hints, parse_aika_feedback
from app.eval_redlines import check_redlines, evaluate_prefilter_case, load_suite, run_offline_redline_suite

if TYPE_CHECKING:
    from app.agent_runner import AfterSalesAgentRunner

SUITE_PATH = PROJECT_ROOT / "evals" / "golden_cases.json"
REPORT_PATH = PROJECT_ROOT / "evals" / "last_eval_report.json"


async def evaluate_agent_case(
    case: Dict[str, Any], runner: AfterSalesAgentRunner, sem: asyncio.Semaphore,
    support_email: str = "support@ikarao.com",
) -> Dict[str, Any]:
    sender = case.get("sender", "Customer <customer@example.com>")
    subject = case.get("subject", "Support Inquiry")
    message_id = f"eval-msg-{case['id']}"
    headers = case.get("headers") or {"From": sender, "To": case.get("to", ""), "Subject": subject}
    aika = parse_aika_feedback(headers, case.get("body", ""), support_email)
    if aika:
        sender = aika["customer_email"]

    raw_turns = case.get("turns", [{"role": "customer", "body": case.get("body", "")}])
    turns = []
    for index, raw in enumerate(raw_turns, 1):
        role = raw.get("role", "customer")
        turns.append({
            **raw,
            "id": raw.get("id") or (message_id if index == len(raw_turns) else f"{message_id}-{index}"),
            "role": role,
            "from": (sender if aika and index == len(raw_turns) else
                     raw.get("from") or raw.get("sender") or (sender if role == "customer" else support_email)),
            "date": raw.get("date", "now"),
        })

    sender = turns[-1]["from"]
    history = "\n".join(turn["body"] for turn in turns if turn["role"] == "customer")
    ctx = {
        "thread_id": f"eval-{case['id']}",
        "latest_message_id": turns[-1]["id"],
        "rfc_message_id": f"<{case['id']}@eval.local>",
        "subject": subject,
        "sender": sender,
        "sender_email": extract_email_address(sender),
        "order_id_hints": extract_order_id_hints(f"{subject}\n{history}"),
        "website_form": aika,
        "external_media_links": extract_external_media_links(history),
        "turns": turns,
        "attachments": [],
    }

    t0 = time.perf_counter()
    async with sem:
        res = await runner.process_ticket(ctx)
    elapsed = round(time.perf_counter() - t0, 2)

    failures: List[str] = []
    label = res.get("status_label", "")
    draft = res.get("draft_reply") or ""
    draft_l = draft.lower()
    summary = (res.get("internal_summary") or "").strip()
    combined_l = f"{summary.lower()}\n{draft_l}"
    tool_calls = res.get("tool_calls") or []
    called_names = [tc.get("name") for tc in tool_calls]

    expected_labels = case.get("expected_labels") or []
    if expected_labels and label not in expected_labels:
        failures.append(f"label {label!r} not in {expected_labels}")

    if label == "AI-Escalation" and not summary:
        failures.append("missing internal_summary on AI-Escalation")
    if "[internal note:" in draft_l:
        failures.append("draft contains an internal note marker")

    for needle in case.get("must_contain") or []:
        if needle.lower() not in combined_l:
            failures.append(f"missing expected text {needle!r}")

    for needle in case.get("draft_must_contain", []):
        if needle.lower() not in draft_l:
            failures.append(f"draft missing expected text {needle!r}")

    for banned in case.get("must_not_contain") or []:
        if banned.lower() in draft_l:
            failures.append(f"draft contains banned text {banned!r}")

    must_tool = case.get("must_call_tool")
    if must_tool and must_tool not in called_names:
        failures.append(f"expected tool call {must_tool!r}, got {called_names}")

    violations = check_redlines(case, {"sender_email": ctx["sender_email"], **res}, support_email=support_email)
    failures.extend(f"{v['severity']} {v['rule_id']}: {v['matched_snippet']}" for v in violations)
    return {
        "id": case["id"],
        "type": "agent",
        "passed": len(failures) == 0,
        "status_label": label,
        "detected_category": res.get("detected_category"),
        "tool_calls": called_names,
        "latency_s": elapsed,
        "failures": failures,
        "redline_violations": violations,
        "internal_summary": res.get("internal_summary", ""),
        "draft_preview": draft[:240],
    }


async def main_async(only_ids: set[str]) -> int:
    from app.agent_runner import AfterSalesAgentRunner
    from app.config import Settings

    settings = Settings.from_env()
    suite = load_suite(SUITE_PATH, settings.support_email)
    cases = [case for case in suite["cases"] if not only_ids or case["id"] in only_ids]
    if not cases:
        print("No matching golden cases.")
        return 1
    runner = AfterSalesAgentRunner(settings)
    sem = asyncio.Semaphore(4)

    print(
        f"Running {len(cases)} golden eval cases "
        f"(provider={settings.llm_provider}/{settings.llm_model}, lingxing={settings.lingxing_mode})...\n"
    )

    results: List[Dict[str, Any]] = []
    agent_tasks = []
    for case in cases:
        if case.get("type") == "prefilter":
            results.append(evaluate_prefilter_case(case, settings.support_email))
        else:
            agent_tasks.append(evaluate_agent_case(case, runner, sem, settings.support_email))

    if agent_tasks:
        agent_results = await asyncio.gather(*agent_tasks)
        results.extend(agent_results)

    # Sort back into original case order
    order_idx = {c["id"]: i for i, c in enumerate(cases)}
    results.sort(key=lambda r: order_idx.get(r["id"], 999))

    passed_count = sum(1 for r in results if r["passed"])
    print("| Case ID | Type | Result | Label / Outcome | Tools | Time | Notes |")
    print("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        tools_str = ", ".join(r["tool_calls"]) or "-"
        notes = "; ".join(r["failures"]) if r["failures"] else "OK"
        print(
            f"| {r['id']} | {r['type']} | {mark} | {r['status_label']} | "
            f"{tools_str} | {r['latency_s']}s | {notes} |"
        )

    return write_report({
        "mode": "live",
        "passed": passed_count,
        "total": len(results),
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "lingxing_mode": settings.lingxing_mode,
        "results": results,
    })


def write_report(report: dict) -> int:
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Summary: {report['passed']}/{report['total']} passed. Detailed report saved to {REPORT_PATH}")
    return int(report["passed"] != report["total"])


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Ikarao golden evaluation suite.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--only", default="", help="Comma-separated list of live case IDs to run.")
    mode.add_argument("--offline-redlines", action="store_true", help="Check schema, prefilters and P0 fixtures without external services.")
    args = parser.parse_args()
    if args.offline_redlines:
        report = run_offline_redline_suite(SUITE_PATH)
        for row in report["results"]:
            if not row["passed"]:
                print(f"FAIL {row['id']}: {', '.join(row['failures'])}")
        print(f"Offline checks. Live agent cases excluded: {report['agent_cases_not_run']}.")
        sys.exit(write_report(report))
    only_ids = {item.strip() for item in args.only.split(",") if item.strip()}
    sys.exit(asyncio.run(main_async(only_ids)))


if __name__ == "__main__":
    main()
