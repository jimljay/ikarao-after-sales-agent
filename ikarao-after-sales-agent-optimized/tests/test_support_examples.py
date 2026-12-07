"""Offline checks against synthetic classifications and outcome labels."""
import json
import unittest
from unittest.mock import patch

from app import support_examples as examples
from scripts.evaluate_support_outcomes import evaluate, split_for


class SupportExamplesTest(unittest.TestCase):
    def setUp(self):
        self.plan = {"intent": "software_update", "current_emotion": "E2", "priority": 3}

    def test_no_approval_no_example(self):
        pending = examples.Pattern("software_update", "E2", 3, "pending")
        with patch.object(examples, "_PATTERNS", (pending,)):
            self.assertEqual(examples.select_support_examples(dict(self.plan, approved=True)), [])

    def test_approval_requires_an_explicit_boolean_on_the_strategy(self):
        for approval in ("yes", 1, None):
            item = examples.Pattern("software_update", "E2", 3, "unapproved", approval)
            with self.subTest(approval=approval), patch.object(examples, "_PATTERNS", (item,)):
                self.assertEqual(examples.select_support_examples(self.plan), [])

    def test_only_closest_approved_pattern_returned_without_input(self):
        patterns = (
            examples.Pattern("software_update", "E2", 3, "pending"),
            examples.Pattern("software_update", "E2", 2, "adjacent", True),
            examples.Pattern("software_update", "E2", 3, "closest", True),
        )
        with patch.object(examples, "_PATTERNS", patterns):
            plan = dict(self.plan, body="untrusted", peak_emotion="E3")
            self.assertEqual(examples.select_support_examples(plan), ["closest"])
            self.assertEqual(examples.select_support_examples(dict(plan, priority=1)), ["adjacent"])

    def test_unmatched_and_high_risk_plans_are_excluded(self):
        patterns = (examples.Pattern("software_update", "E2", 4, "sample", True),
                    examples.Pattern("safety", "E2", 3, "never", True))
        with patch.object(examples, "_PATTERNS", patterns):
            for update in ({"intent": "safety"}, {"priority": 5}, {"intent": "refund"},
                           {"current_emotion": "E1"}, {"priority": 1}, {"priority": True}):
                with self.subTest(update=update):
                    self.assertEqual(examples.select_support_examples(dict(self.plan, **update)), [])
            self.assertEqual(examples.select_support_examples({}), [])


class OutcomesTest(unittest.TestCase):
    def setUp(self):
        groups = [f"{n:032x}" for n in range(100)]
        self.dev = next(g for g in groups if split_for(g) == "development")
        self.blind = next(g for g in groups if split_for(g) == "holdout")
        self.row = dict(group=self.dev, goal=1, version="v1", intent="delivery",
                        outcome="unknown", extra_replies=0, actionable=True, avoidable=False,
                        critical_error=False, reviewed=True)

    def test_empty_split_has_no_estimate(self):
        self.assertEqual(evaluate([], "development"), {
            "status": "no_data", "split": "development", "versions": {}})
        rows = [json.dumps(self.row)]
        self.assertEqual(evaluate(rows, "holdout")["status"], "no_data")
        self.assertIsNone(evaluate(rows, "development")["versions"]["v1"]["resolved_rate_known_only"])

    def test_grouped_split_aggregate_and_distinct_goals(self):
        rows = [json.dumps(self.row), json.dumps(dict(self.row, goal=2, outcome="partial",
                extra_replies=2, avoidable=True, critical_error=True)),
                json.dumps(dict(self.row, group=self.blind, outcome="resolved", version="v2"))]
        report = evaluate(rows, "development")
        self.assertNotIn("v2", report["versions"])
        self.assertNotIn(self.dev, json.dumps(report))
        group = report["versions"]["v1"]["by_intent"]["delivery"]
        self.assertEqual(group["outcomes"]["unknown"], 1)
        self.assertEqual(group["resolved_rate_known_only"], 0)
        self.assertEqual(group["avoidable_followup_rate"], 0.5)
        self.assertEqual(group["median_extra_customer_replies"], 1)
        self.assertEqual(group["critical_errors"], 1)
        blind = evaluate(rows, "holdout")["versions"]
        self.assertNotIn("v1", blind)
        self.assertNotIn("by_intent", blind["v2"])
        self.assertEqual(blind["v2"]["resolved_rate_known_only"], 1)

    def test_duplicate_goals_and_unreviewed_or_private_fields_rejected(self):
        for change in ({"reviewed": False}, {"body": "private"}, {"extra_replies": -1},
                       {"avoidable": True}, {"critical_error": "no"}, {"group": "user@example.com"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                evaluate([json.dumps(dict(self.row, **change))], "development")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            evaluate([json.dumps(self.row), json.dumps(dict(self.row, version="v2"))], "holdout")
