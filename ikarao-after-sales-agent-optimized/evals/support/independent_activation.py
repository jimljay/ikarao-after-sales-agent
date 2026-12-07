"""Offline activation/update regression. Only anonymous synthetic tickets and provider stubs."""
import asyncio
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.agent_runner import AfterSalesAgentRunner
from app.config import Settings
from app.llm_providers import LLMGenerationResult
from app.support_plan import plan_reply


def plan(text, previous=None):
    turns = [{"role": "customer", "body": text}]
    if previous:
        turns[:0] = [{"role": "customer", "body": previous},
                     {"role": "support", "body": "Please complete activation, then continue the update."}]
    return plan_reply(turns)


class UpdatePath(unittest.TestCase):
    def test_activation_alone_or_incomplete_is_not_skipped(self):
        self.assertEqual(plan("How can I activate my membership?")["intent"], "membership")
        for text in ("I cannot activate my membership or update the app.",
                     "How do I activate my membership and update the app?"):
            row = plan(text)
            self.assertCountEqual([row["intent"], *row["also_address"]], ["membership", "software_update"])

    def test_separate_sign_in_failure_is_not_lost(self):
        row = plan("I already activated my membership. Now I cannot sign in or update the app.")
        self.assertIn("software_update", [row["intent"], *row["also_address"]])
        self.assertTrue("membership" in row["also_address"] or "login" in row["also_address"]
                        or "sign in" in row["next_step"], row["also_address"])

    def test_completed_activation_and_separate_update_failure(self):
        for text in ("I already activated my membership but cannot update the app.",
                     "I already activated my membership. The firmware update failed.",
                     "会员激活成功了，系统更新失败。"):
            with self.subTest(text=text):
                row = plan(text)
                self.assertEqual((row["intent"], row["also_address"]), ("software_update", []))

    def test_simple_past_activation_does_not_reopen_membership(self):
        row = plan("I activated my membership yesterday. How do I update my app?")
        self.assertEqual((row["intent"], row["also_address"]), ("software_update", []))

    def test_followup_moves_back_to_update_without_repeating_activation(self):
        row = plan("Activation is complete. What now?", "My music app needs an update.")
        self.assertEqual((row["intent"], row["also_address"]), ("software_update", []))
        self.assertIn("without asking for them again", row["next_step"])

    def test_evidence_and_conditional_step_reach_generation_and_review(self):
        for title, question, status in (
            ("Music software", "How do I update my music app?", "ready"),
            ("KaraFun", "I need the latest KaraFun app update. App 1.0, device 2.0, SN DEMO1234.", "unknown"),
            ("Device software", "Can I update my device firmware?", "unknown")
        ):
            with self.subTest(status=status):
                calls = []
                async def stub(**request):
                    calls.append(request)
                    result = ({"status_label": "AI-Draft-Ready", "draft_reply":
                               "Please check the installed version after the update."}
                              if len(calls) == 1 else {"accepted": True})
                    return LLMGenerationResult(json.dumps(result), "offline", "qa", [], [])
                provider = SimpleNamespace(provider_name="offline", supports_images=False,
                                           generate_with_tools=stub)
                with patch.dict(os.environ, {}, clear=True):
                    runner = AfterSalesAgentRunner(Settings.from_env(), provider=provider)
                marker = "QA-WORKFLOW: check the installed version in settings."
                kb = dict(status="matched", models=["Demo"], requires_version=False,
                          references=[dict(status=status, value=marker)])
                context = dict(subject=title, turns=[dict(role="customer", body=question)])
                with patch("app.customer_erp.prepare", AsyncMock(return_value={"status": "not_needed", "orders": []})), \
                     patch("app.product_knowledge.retrieve", return_value=kb):
                    result = asyncio.run(runner.process_ticket(context))
                self.assertEqual(result["support_plan"]["intent"], "software_update")
                self.assertEqual(len(calls), 2)
                for call in calls:
                    prompt = call["user_prompt"]
                    self.assertEqual(marker in prompt, status == "ready")
                    self.assertIn("Reuse supplied versions, serial number", prompt)
                    self.assertIn("If the update option is missing", prompt)
                    self.assertIn("check availability and compatibility", prompt)
                    self.assertIn("Do not treat membership activation as an update prerequisite", prompt)
                    self.assertNotIn("Guide activation first", prompt)
                    self.assertIn("verify the installed version", prompt)
                    self.assertNotIn("Do not send a membership tutorial", prompt)
                self.assertEqual(calls[1]["tools"], [])
