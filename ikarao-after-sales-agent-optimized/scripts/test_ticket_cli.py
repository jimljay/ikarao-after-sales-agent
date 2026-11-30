#!/usr/bin/env python3
"""
Zero-dependency CLI dry-run tool to test Ikarao after-sales draft generation
using whichever LLM_PROVIDER is configured in .env (DeepSeek, Gemini, or OpenAI-compatible).

Usage:
  python3 scripts/test_ticket_cli.py --case karafun_new
  python3 scripts/test_ticket_cli.py --case karafun_existing
  python3 scripts/test_ticket_cli.py --case refund_escalation
  python3 scripts/test_ticket_cli.py --subject "My question" --body "Customer email text..."
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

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
from app.email_parser import extract_email_address, extract_order_id_hints

SAMPLE_CASES = {
    "karafun_new": {
        "sender": "Joe Johnson <joe.johnson@example.com>",
        "subject": "Activate 6-month free KaraFun trial",
        "body": "Hi, we just received our brand new Ikarao Shell S3. How do we activate the free 6-month KaraFun membership?",
    },
    "karafun_existing": {
        "sender": "Claire Martin <claire@example.com>",
        "subject": "6 months free KaraFun on existing account",
        "body": "Hello, I already have a paid KaraFun account. Can I apply the 6-month free Ikarao offer to my existing KaraFun account?",
    },
    "refund_escalation": {
        "sender": "Mark Lee <mark.lee@example.com>",
        "subject": "Break X2 screen cracked - want full refund",
        "body": "My Amazon order 114-1234567-7654321 arrived with a cracked screen. Please give me a full refund and return label immediately or I will leave a 1-star review.",
    },
}


async def run_case(sender: str, subject: str, body: str) -> None:
    settings = Settings.from_env()
    runner = AfterSalesAgentRunner(settings)
    ctx = {
        "thread_id": "cli-test-thread",
        "latest_message_id": "cli-test-msg",
        "rfc_message_id": "<cli-test@local>",
        "sender": sender,
        "sender_email": extract_email_address(sender),
        "subject": subject,
        "order_id_hints": extract_order_id_hints(f"{subject}\n{body}"),
        "turns": [{"role": "customer", "from": sender, "date": "now", "body": body}],
        "attachments": [],
    }
    print(f"==> Running with provider={settings.llm_provider}, model={settings.llm_model}")
    result = await runner.process_ticket(ctx)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Dry-run Ikarao after-sales agent from CLI.")
    parser.add_argument("--case", choices=sorted(SAMPLE_CASES.keys()), default="karafun_new")
    parser.add_argument("--sender", default="")
    parser.add_argument("--subject", default="")
    parser.add_argument("--body", default="")
    args = parser.parse_args()

    if args.body:
        sender = args.sender or "Test Customer <customer@example.com>"
        subject = args.subject or "Support Inquiry"
        body = args.body
    else:
        c = SAMPLE_CASES[args.case]
        sender, subject, body = c["sender"], c["subject"], c["body"]

    asyncio.run(run_case(sender, subject, body))


if __name__ == "__main__":
    main()
