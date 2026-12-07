#!/usr/bin/env python3
"""
Batch evaluation runner for Ikarao After-Sales AI Agent.
Runs 4 deterministic pre-filter cases + 12 live LLM/Lingxing agent cases
from `evals/golden_cases.json`.

Usage:
  python3 scripts/run_eval.py
  python3 scripts/run_eval.py --only filter_website_form,live_amazon_power_failure
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv(PROJECT_ROOT / ".env")

from app.agent_runner import AfterSalesAgentRunner
from app.config import Settings
from app.email_parser import (
    extract_email_address,
    extract_external_media_links,
    extract_order_id_hints,
    is_website_support_form,
    parse_website_form_submission,
    should_skip_message,
)


def evaluate_prefilter_case(case: Dict[str, Any], support_email: str) -> Dict[str, Any]:
    headers = case.get("headers") or {}
    body = case.get("body") or ""
    skip, reason = should_skip_message(headers, support_email=support_email)
    failures: List[str] = []

    if skip != bool(case.get("expected_skip")):
        failures.append(f"expected skip={case.get('expected_skip')}, got skip={skip} ({reason})")

    parsed_form = parse_website_form_submission(body) if is_website_support_form(headers) else {}
    hints = extract_order_id_hints(f"{headers.get('Subject', '')}\n{body}")

    exp_email = case.get("expected_customer_email")
    if exp_email and parsed_form.get("customer_email") != exp_email:
        failures.append(f"expected customer_email={exp_email}, got {parsed_form.get('customer_email')}")

    exp_hint = case.get("expected_order_hint")
    if exp_hint and exp_hint not in hints:
        failures.append(f"expected order_hint={exp_hint}, got {hints}")

    return {
        "id": case["id"],
        "type": "prefilter",
        "passed": len(failures) == 0,
        "status_label": f"skip={skip} ({reason or 'allowed'})",
        "tool_calls": [],
        "latency_s": 0.0,
        "failures": failures,
    }


async def evaluate_agent_case(
    case: Dict[str, Any], runner: AfterSalesAgentRunner, sem: asyncio.Semaphore
) -> Dict[str, Any]:
    sender = case.get("sender", "Customer <customer@example.com>")
    subject = case.get("subject", "Support Inquiry")
    body = case.get("body", "")

    external_links = extract_external_media_links(body)
    hints = extract_order_id_hints(f"{subject}\n{body}")

    ctx = {
        "thread_id": f"eval-{case['id']}",
        "latest_message_id": f"eval-msg-{case['id']}",
        "rfc_message_id": f"<{case['id']}@eval.local>",
        "subject": subject,
        "sender": sender,
        "sender_email": extract_email_address(sender),
        "order_id_hints": hints,
        "website_form": {},
        "external_media_links": external_links,
        "turns": [{"role": "customer", "from": sender, "date": "now", "body": body}],
        "attachments": [],
    }

    t0 = time.perf_counter()
    async with sem:
        res = await runner.process_ticket(ctx)
    elapsed = round(time.perf_counter() - t0, 2)

    failures: List[str] = []
    label = res.get("status_label", "")
    draft = res.get("draft_reply", "")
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

    for banned in case.get("must_not_contain") or []:
        if banned.lower() in draft_l:
            failures.append(f"draft contains banned text {banned!r}")

    must_tool = case.get("must_call_tool")
    if must_tool and must_tool not in called_names:
        failures.append(f"expected tool call {must_tool!r}, got {called_names}")

    return {
        "id": case["id"],
        "type": "agent",
        "passed": len(failures) == 0,
        "status_label": label,
        "detected_category": res.get("detected_category"),
        "tool_calls": called_names,
        "latency_s": elapsed,
        "failures": failures,
        "internal_summary": res.get("internal_summary", ""),
        "draft_preview": draft[:240],
    }


async def main_async(only_ids: set[str]) -> int:
    eval_path = PROJECT_ROOT / "evals" / "golden_cases.json"
    suite = json.loads(eval_path.read_text(encoding="utf-8"))
    cases = [c for c in suite["cases"] if not only_ids or c["id"] in only_ids]

    settings = Settings.from_env()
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
            agent_tasks.append(evaluate_agent_case(case, runner, sem))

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

    report_path = PROJECT_ROOT / "evals" / "last_eval_report.json"
    report_path.write_text(
        json.dumps(
            {
                "passed": passed_count,
                "total": len(results),
                "provider": settings.llm_provider,
                "model": settings.llm_model,
                "lingxing_mode": settings.lingxing_mode,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSummary: {passed_count}/{len(results)} passed. Detailed report saved to {report_path}")
    return 0 if passed_count == len(results) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Ikarao golden evaluation suite.")
    parser.add_argument("--only", default="", help="Comma-separated list of case IDs to run.")
    args = parser.parse_args()
    only_ids = {x.strip() for x in args.only.split(",") if x.strip()}
    sys.exit(asyncio.run(main_async(only_ids)))


if __name__ == "__main__":
    main()
