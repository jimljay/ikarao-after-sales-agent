"""Independent offline acceptance. Run from the application directory:
PYTHONPATH=.:tests python -m unittest -v evals.support.independent_review
Only synthetic accounts, temporary databases, fake Gmail and scripted providers.
"""
import asyncio
import base64
import functools
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_knowledge_relevance
import test_workbench
from app import main, review_mail
from app.agent_runner import AfterSalesAgentRunner, apply_safety_guardrails
from app.emotion_guardrails import split_internal_note
from app.llm_providers import LLMGenerationResult
from app.review_archive import ReviewArchive
from app.support_plan import plan_reply

QUESTION = "Break X2: What is the warranty period and how do I register my device?"
ANSWER = "Please open the registration page and tell us which step is blocked."
ORIGINAL = {"current_emotion": "E3", "priority": 5}
UPDATED = {"current_emotion": "E1", "priority": 1}


class DraftBoundaries(unittest.TestCase):
    def run_scenario(self, verdict, *, video=False, knowledge=None):
        fixture = test_api.TestAPI()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture.ready()
        calls = []

        async def generate(**request):
            calls.append(request)
            if len(calls) == 1:
                result = {"status_label": "AI-Draft-Ready", "draft_reply": ANSWER}
            elif isinstance(verdict, Exception):
                raise verdict
            else:
                result = verdict
            return LLMGenerationResult(json.dumps(result), "fake", "fake", [], [])

        provider = SimpleNamespace(provider_name="fake", supports_images=False,
                                   generate_with_tools=generate)
        runner = AfterSalesAgentRunner(fixture.settings, provider=provider)
        context = fixture.gmail.contexts["t1"]
        context["turns"][0].update(body=QUESTION, id="m-t1")
        if video:
            attachment = {"message_id": "m-t1", "index": 0, "filename": "demo.mov",
                          "mime_type": "video/quicktime"}
            context["attachments"] = [attachment]
            fixture.gmail.prepare_document_files = MagicMock(return_value=[
                {**attachment, "read_error": {"status": "unsupported", "error": "Synthetic MOV"}}
            ])
        erp = AsyncMock(return_value={"status": "not_needed", "orders": []})
        if knowledge is None:
            knowledge = test_knowledge_relevance.KnowledgeRelevance()
            knowledge.setUp()
            self.addCleanup(knowledge.doCleanups)
        with patch.object(main, "_agent_runner", runner), patch("app.customer_erp.prepare", erp), \
                patch("app.product_knowledge.store", return_value=knowledge.kb):
            try:
                asyncio.run(main.handle_thread("t1", requested_language="en"))
            except RuntimeError as error:
                self.assertEqual(str(error), "model_generation_failed")
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[1]["tools"], [])
        self.assertEqual(calls[1]["attachments"], [])
        return [item["reply_body"] for item in fixture.gmail.created], calls

    def test_clean_review_is_usable(self):
        drafts, _ = self.run_scenario({"accepted": True})
        self.assertEqual(len(drafts), 1)
        self.assertIn(ANSWER, drafts[0])

    def test_reviewer_notes_never_enter_the_customer_draft(self):
        for note in ("Internal note: QA_PRIVATE", "**Internal note:** QA_PRIVATE",
                     "Agent note: QA_PRIVATE", "Internal_summary: QA_PRIVATE",
                     "For context. Internal note: QA_PRIVATE", "Priority: 5/5. Emotion: E3",
                     "Internal memo: QA_PRIVATE", "[Internal] QA_PRIVATE",
                     "Priority score: 5/5. Emotion score: E3"):
            with self.subTest(note=note):
                drafts, _ = self.run_scenario({"accepted": False,
                                                "revised_reply": ANSWER + "\n" + note})
                for body in drafts:
                    self.assertNotRegex(body, r"QA_PRIVATE|Priority(?: score)?: 5/5|Emotion(?: score)?: E3")

    def test_failed_review_blocks_even_with_unread_video(self):
        for video in (False, True):
            for verdict in (TimeoutError(), {}, {"accepted": False}):
                with self.subTest(video=video, verdict=verdict):
                    drafts, _ = self.run_scenario(verdict, video=video)
                    self.assertEqual(drafts, [])

    def test_conflicting_documents_cannot_be_supplied_as_verified_terms(self):
        for model in ("Break X2", "General policy"):
            with self.subTest(scope=model):
                kb = test_knowledge_relevance.KnowledgeRelevance()
                kb.setUp()
                self.addCleanup(kb.doCleanups)
                for months in (12, 24):
                    kb.activate(f"Warranty period: {months} months.".encode(),
                                f"policy{months}.txt", model)
                result = kb.search(QUESTION)
                _, calls = self.run_scenario({"accepted": True}, knowledge=kb)
                exposed = [r["value"] for r in result["references"] if r["status"] == "ready"]
                stages = [i for i, call in enumerate(calls, 1)
                          if any(f"{months} months." in call["user_prompt"] for months in (12, 24))]
                self.assertEqual((exposed, stages), ([], []))


class ResolutionBoundary(unittest.TestCase):
    def test_safety_fallback_does_not_claim_active_review_or_require_unsafe_contact(self):
        result = apply_safety_guardrails(
            {"status_label": "AI-Draft-Ready", "draft_reply": ""},
            "The charger caught fire. Which replacement can I safely buy?")
        self.assertEqual(result["status_label"], "AI-Escalation")
        body = split_internal_note(result["draft_reply"])[1].casefold()
        self.assertFalse("our team is urgently reviewing" in body or
                         ("unplug it" in body and "if safe" not in body and "if it is safe" not in body),
                         body)

    def test_partial_solution_does_not_clear_a_pending_human_decision(self):
        for text in ("The issue is resolved only on one of the two microphones.",
                     "The problem is fixed on my first speaker. My other one is dead.",
                     "The issue is partially resolved.", "充电问题已解决，但麦克风又坏了。",
                     "The issue is resolved for one microphone, but the other has no output.",
                     "The issue is fixed. My other microphone keeps cutting out.",
                     "Only the left mic works now.", "问题已解决一半。"):
            with self.subTest(text=text):
                history = "Please send me a replacement unit."
                plan = plan_reply([{"body": history}, {"body": text}])
                result = apply_safety_guardrails(
                    {"status_label": "AI-Draft-Ready", "draft_reply": ANSWER},
                    text, customer_history_text=history)
                self.assertEqual((plan["intent"] == "resolved", result["status_label"]),
                                 (False, "AI-Escalation"))


class ScoreBoundary(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workbench.TestWorkbench()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.archive = ReviewArchive(str(Path(self.fixture.settings.operations_db_path)
                                         .with_name("review-history.db")))
        self.url = "/review/drafts/r1"

    def details(self):
        response = self.fixture.client.get(self.url, headers=test_api.HEADERS)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_old_turn_scores_require_proven_parent_even_when_gmail_says_fresh(self):
        mime = test_workbench.TestReviewMime()
        mime.setUp()
        self.addCleanup(mime.doCleanups)
        self.fixture.gmail.read_review_draft = functools.partial(review_mail.read_draft, mime.g)
        first = review_mail.read_draft(mime.g, "r1")
        self.archive.save_generated({**first, "latest_message_id": "m1"},
                                    {"support_plan": ORIGINAL}, "r1")
        self.assertEqual(self.details().get("support_plan"), ORIGINAL)
        messages = mime.g.service.users().threads().get().execute.return_value["messages"]
        messages.append({"id": "m2", "labelIds": ["INBOX"], "payload": {
            "headers": [{"name": "Message-ID", "value": "<m2@example.com>"}]}})
        for parent in ("<m1@example.com>", None, "<m2@example.com>"):
            with self.subTest(parent=parent):
                del mime.message["In-Reply-To"]
                if parent:
                    mime.message["In-Reply-To"] = parent
                mime.raw["message"]["raw"] = base64.urlsafe_b64encode(mime.message.as_bytes()).decode()
                view = self.details()
                self.assertEqual(view["turns"][-1]["id"], "m2")
                self.assertFalse(view.get("support_plan"), view.get("support_plan"))
        mime.drafts.send.assert_not_called()
        mime.drafts.update.assert_not_called()

    def test_edited_rewrite_does_not_resurrect_old_score(self):
        c = self.fixture
        c.data["turns"][-1]["id"] = "m1"
        self.archive.save_generated({**c.data, "latest_message_id": "m1"},
                                    {"support_plan": ORIGINAL}, "r1")
        c.runner.process_ticket.return_value = {"draft_reply": ANSWER, "support_plan": UPDATED}
        payload = {"revision": test_workbench.REV, "confirmed": True}
        preview = c.client.post(self.url + "/rewrite", headers=test_api.HEADERS, json=payload)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["support_plan"], UPDATED)
        self.assertEqual(self.details().get("support_plan"), ORIGINAL)
        body = preview.json()["body"].replace("registration page", "registration screen")
        self.assertNotEqual(body, preview.json()["body"])
        saved = c.client.put(self.url, headers=test_api.HEADERS,
                             json={"revision": test_workbench.REV, "body": body, "body_mode": "reply",
                                   "reviewed_preview_id": preview.json().get("reviewed_preview_id")})
        self.assertEqual(saved.status_code, 200)
        for response in (saved.json(), self.details()):
            self.assertIn(response.get("support_plan"), (None, {}, UPDATED))
        c.gmail.send_review_draft.assert_not_called()
