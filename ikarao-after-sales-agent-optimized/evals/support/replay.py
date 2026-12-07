"""Offline Promptfoo provider. Only synthetic local cases and no business tools."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.support_plan import plan_reply, internal_leak
from app.emotion_guardrails import inspect_draft_reply_compliance
from app.reply_quality import draft_readiness_error

CASES = {row["id"]: row for row in json.loads(Path(__file__).with_name("cases.json").read_text())}


def evaluate(case_id, draft=None):
    case = CASES[case_id]
    plan = plan_reply([{"role": "customer", "body": case["message"]}], case["subject"])
    result = {"intent": plan["intent"], "priority": plan["priority"], "also_address": plan["also_address"]}
    if draft is not None:
        # Never emit the supplied body or forward it to another model.
        result["draft_ok"] = not (internal_leak(draft) or draft_readiness_error(draft, "en")
                                  or inspect_draft_reply_compliance(draft))
    return result


def call_api(prompt, options, context):
    request = json.loads(prompt)
    return {"output": json.dumps(evaluate(request["id"], request.get("draft")), sort_keys=True)}


if __name__ == "__main__":
    print(call_api(sys.stdin.read(), {}, {})["output"])
