"""Synthetic routing and end-to-end provider checks. No mailbox or model access."""
import asyncio
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agent_runner import AfterSalesAgentRunner, apply_safety_guardrails
from app.config import Settings
from app.llm_providers import LLMGenerationResult
from app.support_examples import Pattern
from app.support_plan import plan_reply


def plan(body, subject=""):
    return plan_reply([{"role": "customer", "body": body}], subject)


class SupportPlanTest(unittest.TestCase):
    def test_offline_cases(self):
        cases = Path(__file__).resolve().parents[1] / "evals/support/cases.json"
        for case in json.loads(cases.read_text()):
            with self.subTest(case=case["id"]):
                self.assertEqual(plan(case["message"], case["subject"])["intent"], case["intent"])

    def test_update_first_reuses_evidence_and_covers_missing_update_option(self):
        for body in ("I need to update KaraFun. My app version is 1.2, firmware 3.4, SN DEMO1234.",
                     "The update option is missing in the app.",
                     "How do I upgrade the firmware?",
                     "I already activated my membership. How do I update the app?",
                     "I need a KaraFun update, not an activation tutorial.",
                     "会员激活成功，如何进行软件升级？"):
            with self.subTest(body=body):
                result = plan(body)
                self.assertEqual(result["intent"], "software_update")
                self.assertNotIn("membership", result["also_address"])
                step = result["next_step"]
                self.assertIn("Answer the requested app or firmware update", step)
                self.assertIn("Reuse supplied versions, serial number", step)
                self.assertIn("If the update option is missing", step)
                self.assertIn("check availability and compatibility", step)
                self.assertIn("Do not treat membership activation as an update prerequisite", step)
                self.assertNotIn("Guide activation first", step)
                self.assertIn("verify the installed version", step)
                self.assertIn("original symptom", step)

    def test_prior_tutorial_is_not_a_prerequisite_and_later_resolution_is_independent(self):
        turns = [{"role":"customer","body":"How can I update the app?"},
                 {"role":"support","body":"Please activate your membership first."},
                 {"role":"customer","body":"Your activation tutorial did not help. I need to update the app."}]
        result = plan_reply(turns)
        self.assertEqual((result["intent"], result["also_address"]), ("software_update", []))
        turns.append({"role":"customer","body":"The update worked and the problem is resolved."})
        self.assertEqual(plan_reply(turns)["intent"], "resolved")

    def test_activation_and_update_keep_both_open_goals_and_activation_alone_stays_separate(self):
        both = plan("How do I activate my membership and update the app?")
        self.assertCountEqual([both["intent"], *both["also_address"]], ["membership", "software_update"])
        self.assertIn("verify the installed version", both["next_step"])
        blocked = plan("I need to update the app. My membership activation failed.")
        self.assertEqual(blocked["intent"], "software_update")
        self.assertIn("membership", blocked["also_address"])
        only = plan("How can I activate my membership?")
        self.assertEqual(only["intent"], "membership")
        self.assertNotIn("software_update", only["also_address"])
        self.assertNotIn("installed version", only["next_step"])

    def test_charge_requires_a_charge_and_retains_independent_microphone_fault(self):
        for body in ("I can't take a video", "I cannot hold a microphone"):
            self.assertNotEqual(plan(body)["intent"], "charging")
        for body in ("It won't take a charge", "It cannot hold a charge"):
            self.assertEqual(plan(body)["intent"], "charging")
        p = plan("My microphone sounds bad and my speaker won't charge.")
        self.assertEqual([p["intent"], *p["also_address"]], ["microphone", "charging"])
        self.assertEqual(plan("Both microphones won't charge.")["also_address"], [])

    def test_resolved_only_when_affirmed_without_a_new_request(self):
        for body in ("The issue is not resolved", "The problem is unresolved", "The problem was never fixed",
                     "Is the problem fixed?", "问题尚未解决"):
            with self.subTest(body=body):
                self.assertNotEqual(plan(body)["intent"], "resolved")
        self.assertEqual(plan("The problem is fixed. Please send a return label.")["intent"], "return_packing")
        self.assertEqual(plan("It works now. I need to register my device.", "Refund")["intent"], "device_registration")
        self.assertEqual(plan("The issue was resolved.", "Refund")["intent"], "resolved")
        self.assertEqual(plan("My speaker won't charge. The microphone works fine.")["intent"], "charging")
        self.assertEqual(plan("I want my money back. The software issue is resolved.")["intent"], "refund")
        self.assertEqual(plan("I have not received my order. The app works fine.")["intent"], "delivery")
        self.assertEqual(plan("I don't want a refund. Please send a return label.")["intent"], "return_packing")

    def test_unfinished_and_conditional_repairs_are_not_closure(self):
        for body in ("The issue has yet to be resolved.", "My issue remains to be fixed.",
                     "The problem should be fixed soon.", "The issue might be resolved.",
                     "The app works fine, the problem is not resolved.",
                     "It works now but the problem persists.", "麦克风恢复正常，但充电问题仍未解决。"):
            with self.subTest(body=body):
                self.assertNotEqual(plan(body)["intent"], "resolved")

    def test_uncertain_resolution_cannot_dismiss_prior_human_review(self):
        for text in ("Is the issue resolved?", "I hope the problem is fixed.",
                     "The problem is fixed, the other one persists.",
                     "The issue is far from resolved.", "The problem was fixed but came back."):
            with self.subTest(text=text):
                self.assertNotEqual(plan(text)["intent"], "resolved")
                result = apply_safety_guardrails(
                    {"status_label": "AI-Draft-Ready", "draft_reply": "Thank you for the details."},
                    text, customer_history_text="Please send me a replacement unit.")
                self.assertEqual(result["status_label"], "AI-Escalation")

    def test_mic_and_main_unit_in_either_order_including_subject_only(self):
        for title in ("Both microphones sound bad and it won't charge.",
                      "Both mics won't charge and the speaker won't charge.",
                      "It won't charge and both mics sound bad.",
                      "双麦没声音，音箱开不了机。"):
            with self.subTest(title=title):
                p = plan("Sent from my iPhone", title)
                self.assertCountEqual([p["intent"], *p["also_address"]], ["microphone", "charging"])
        self.assertEqual(plan("My microphones cannot charge.")["also_address"], [])

    def test_holiday_usage_requires_a_live_deadline(self):
        for message in ("We need it for Christmas.", "Can you deliver by New Year?",
                        "I need this in time for Thanksgiving.", "需要在春节前收到。"):
            with self.subTest(message=message):
                self.assertEqual(plan(message)["dimensions"]["deadline"], 4)
        for message in ("I received this gift before Christmas.", "It was a Christmas gift.",
                        "圣诞节前买的礼物。", "I used it before Thanksgiving."):
            with self.subTest(message=message):
                self.assertEqual(plan(message)["dimensions"]["deadline"], 1)
        p = plan_reply([{"body": "Need it before Christmas."}, {"body": "It arrived. How do I register my device?"}],
                       "Re: Need it before Christmas")
        self.assertEqual(p["dimensions"]["deadline"], 1)

    def test_requests_prioritize_remedy_and_distinguish_policy_from_missing_parcel(self):
        p = plan("I sent the speaker back. I want a refund.")
        self.assertEqual((p["intent"], p["also_address"]), ("refund", ["return_status"]))
        p = plan("I still have not received the parcel. I want my money back.")
        self.assertEqual((p["intent"], p["also_address"]), ("refund", ["delivery"]))
        self.assertGreaterEqual(p["priority"], 2)
        self.assertEqual(plan("What is your refund policy?")["priority"], 1)
        self.assertEqual(plan("I have not received my order.")["intent"], "delivery")

    def test_timing_is_contextual(self):
        self.assertEqual(plan("This is a gift for tomorrow.")["dimensions"]["deadline"], 5)
        for message in ("It was a birthday gift last year.", "A gift bought by my wife."):
            self.assertEqual(plan(message)["dimensions"]["deadline"], 1)
        p = plan("Delivery arrived today. The screen is broken.")
        self.assertEqual((p["intent"], p["dimensions"]["deadline"]), ("damage", 1))


class SupportPlanRunnerTest(unittest.TestCase):
    def run_ticket(self, verdict, approved=False, unread=False):
        calls = []
        async def generate(**kw):
            calls.append(kw)
            output = {"status_label": "AI-Draft-Ready", "draft_reply": "Please tell us the app version."} if len(calls) == 1 else verdict
            return LLMGenerationResult(json.dumps(output), "fake", "fake", [], [])

        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        provider = SimpleNamespace(provider_name="fake", supports_images=False, generate_with_tools=generate)
        runner = AfterSalesAgentRunner(settings, provider=provider)
        refs = [{"status": status, "value": "marker-" + status} for status in ("ready", "unknown", "review")]
        knowledge = {"status": "matched", "models": ["Break X2"], "requires_version": False, "references": refs}
        thread = {"subject": "Break X2 app", "turns": [
                  {"role": "customer", "body": "What a joke!"},
                  {"role": "customer", "body":
                  "How do I update the app? How do I register my device?"}]}
        if unread:
            thread["attachment_readings"] = [{"filename": "demo.mov", "status": "unsupported"}]
        pattern = Pattern("device_registration", "E1", 1, "marker-guidance", approved)
        with patch("app.customer_erp.prepare", AsyncMock(return_value={"status": "not_needed", "orders": []})), \
             patch("app.product_knowledge.retrieve", return_value=knowledge) as retrieve, \
             patch("app.support_examples._PATTERNS", (pattern,)):
            result = asyncio.run(runner.process_ticket(thread))
        self.assertEqual(retrieve.call_args.args[0]["knowledge_subject"], thread["subject"])
        self.assertEqual(result["knowledge_references"], refs)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertNotIn("Guide activation first", call["user_prompt"])
            self.assertIn("If the update option is missing", call["user_prompt"])
            self.assertIn("Reuse supplied versions, serial number", call["user_prompt"])
            self.assertIn("verify the installed version", call["user_prompt"])
            self.assertIn("marker-ready", call["user_prompt"])
            self.assertNotIn("marker-unknown", call["user_prompt"])
            self.assertNotIn("marker-review", call["user_prompt"])
            self.assertEqual("marker-guidance" in call["user_prompt"], approved)
            self.assertEqual("approved_style_examples" in call["user_prompt"], approved)
        self.assertIn("Emotion Level: E1", calls[0]["user_prompt"])
        self.assertIn("Historical peak (context only, not current tone): E3", calls[0]["user_prompt"])
        self.assertEqual(result["emotion_level"], "E3")
        self.assertEqual(calls[1]["tools"], [])
        self.assertEqual(json.loads(calls[1]["user_prompt"])["focus"]["support_plan"], result["support_plan"])
        return result

    def test_revision_addresses_both_requests_with_approved_style_only(self):
        text = "Which registration screen do you see, and what is the current app version?"
        result = self.run_ticket({"accepted": False, "revised_reply": text}, approved=True)
        self.assertEqual(result["support_plan"]["also_address"], ["software_update"])
        self.assertEqual(result["reply_focus_review"]["status"], "revised")
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["draft_reply"], text)

    def test_unread_attachment_cannot_bypass_a_failed_or_rejected_review(self):
        for verdict, expected in (({}, "failed"), ({"accepted": False}, "blocked")):
            with self.subTest(expected=expected):
                result = self.run_ticket(verdict, unread=True)
                self.assertEqual(result["reply_focus_review"]["status"], expected)
                self.assertTrue(result["processing_error"])
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertEqual(result["draft_reply"], "")

    def test_review_cannot_leak_an_internal_note_or_use_pending_examples(self):
        result = self.run_ticket({"accepted": False, "revised_reply":
                                  "Which screen do you see?\nInternal note: route to the supervisor."})
        self.assertTrue(result["processing_error"])
        self.assertEqual(result["status_label"], "AI-Escalation")
        self.assertEqual(result["draft_reply"], "")
