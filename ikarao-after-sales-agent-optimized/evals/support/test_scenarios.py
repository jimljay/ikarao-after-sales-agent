"""Synthetic cases only. Run separately from the standard-library suite."""
import json
from pathlib import Path

import pytest

from app.support_plan import plan_reply, internal_leak

CASES = json.loads(Path(__file__).with_name("cases.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_current_goal(case):
    plan = plan_reply([{"role": "customer", "body": case["message"]}], case["subject"])
    assert plan["intent"] == case["intent"]
    assert plan["next_step"]
    assert 1 <= plan["priority"] <= 5


@pytest.mark.parametrize("body,expected", [
    ("I got this for Christmas last year. It froze.", 1),
    ("I used it at a party last weekend.", 1),
    ("We have a party tonight.", 5),
    ("明天婚礼要用，音响开不了机。", 5),
    ("I need it for a wedding on Saturday.", 4),
    ("It's a birthday gift.", 1),
    ("Can I have it before Christmas?", 4),
])
def test_deadline(body, expected):
    assert plan_reply([{"body": body}], "")["dimensions"]["deadline"] == expected


@pytest.mark.parametrize("body,expected", [
    ("Best regards,\nIkarao Team\nNote: I did not schedule a reminder in this turn.", True),
    ("Please note: the shipping label is in the attachment.", False),
    ("Hello\nInternal note: ask supervisor", True),
    ("Hello\n内部备注：等待权限", True),
])
def test_internal_notes(body, expected):
    assert internal_leak(body) is expected


def test_safety_beats_ordinary_purchase_even_for_polite_customer():
    case = next(c for c in CASES if c["id"] == "C12")
    plan = plan_reply([{"role": "customer", "body": case["message"]}], case["subject"])
    assert plan["priority"] == 5
    assert plan["also_address"] == []


def test_polite_deadline_is_urgent_even_without_hostility():
    plan = plan_reply([{"role": "customer", "body": "Please help, I need it for my birthday party tonight."}])
    assert plan["current_emotion"] == "E1"
    assert plan["priority"] >= 4


def test_two_problems_from_title_only():
    case = next(c for c in CASES if c["id"] == "C07-first")
    plan = plan_reply([{"role": "customer", "body": case["message"]}], case["subject"])
    assert "microphone" in plan["also_address"]


def test_historical_peak_does_not_dictate_current_tone():
    plan = plan_reply([{"role": "customer", "body": "This is the worst service!"},
                       {"role": "support", "body": "Did the update help?"},
                       {"role": "customer", "body": "It works now, thank you."}])
    assert plan["peak_emotion"] == "E3"
    assert plan["current_emotion"] == "E1"
    assert plan["priority"] == 1
