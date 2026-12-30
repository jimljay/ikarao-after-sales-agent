"""Exercise the real draft runner with synthetic mail and an offline reviewer."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.reply_focus import context
import test_api


def turn(role, body, *, sender=None):
    return {
        "role": role,
        "body": body,
        "from": sender or ("buyer@example.com" if role == "customer" else "support@ikarao.com"),
    }


class CustomerIntentFocus(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_api.TestAPI.setUp
    tearDown = test_api.TestAPI.tearDown

    def replay(self, subject, turns, initial, revised, language="auto"):
        write_calls, reviews = [], []

        async def generate(**request):
            if request["system_instruction"].startswith("You review"):
                review = json.loads(request["user_prompt"])
                reviews.append((request, review))
                response = {"accepted": False, "reason": "The first draft omits part of the current request.",
                            "revised_reply": revised}
            else:
                write_calls.append(request)
                response = {"status_label": "AI-Draft-Ready", "draft_reply": initial}
            return LLMGenerationResult(json.dumps(response), "fixture", "fixture", [], [])

        provider = SimpleNamespace(provider_name="fixture", supports_images=False, generate_with_tools=generate)
        runner = AfterSalesAgentRunner(self.settings, provider=provider)
        with patch("app.customer_erp.prepare", AsyncMock(return_value={"status": "not_needed", "orders": []})):
            result = asyncio.run(runner.process_ticket({"subject": subject, "turns": turns,
                                                       "reply_language": language, "requested_language": language}))
        self.assertEqual(len(write_calls), 1)
        self.assertEqual(len(reviews), 1, (result.get("reply_focus_review"), result.get("support_plan")))
        self.assertEqual(reviews[0][0]["tools"], [])
        prompt = write_calls[0]["user_prompt"]
        section = prompt.split("Current reply focus (", 1)[1].split("\n", 1)[1]
        focus, _ = json.JSONDecoder().raw_decode(section)
        self.assertEqual(focus, reviews[0][1]["focus"])
        self.assertEqual(result["reply_focus_review"]["status"], "revised")
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["draft_reply"], revised)
        return result, focus["customer_intent_evidence"], focus

    def test_selected_break_x1_and_discount_are_distinct_in_a_french_reply(self):
        choice = "Je vais choisir le Break X1."
        question = "Auriez vous un code promo à me partager ?"
        quoted = "Le lundi, le support a écrit :\nDo you still want to compare the X2?"
        result, brief, focus = self.replay(
            "Re: Break X1 ou Break X2",
            [turn("customer", choice + " " + question + "\n\n" + quoted)],
            "Nous pouvons vous présenter les différences entre les deux modèles.",
            "Vous avez choisi le Break X1. Nous allons vérifier si un code promotionnel est disponible pour ce modèle.",
        )
        self.assertEqual(result["target_reply_language"], "fr")
        self.assertEqual(brief["current_requests"], [question])
        self.assertEqual(brief["current_choices"], [choice])
        self.assertNotIn("Do you still want", focus["latest_customer_update"])
        self.assertEqual(result["support_plan"]["also_address"], [])
        explicit, _, _ = self.replay(
            "Re: Break X1 ou Break X2",
            [turn("customer", choice + " " + question)],
            "We can describe the differences between the two models.",
            "You chose the Break X1. We will check whether a promotional code is available for this model.",
            language="en",
        )
        self.assertEqual(explicit["target_reply_language"], "en")

    def test_two_questions_inside_one_routing_category_get_one_coverage_review(self):
        questions = ["Is a carrying case included?", "Can I buy a second case separately?"]
        _, brief, _ = self.replay(
            "Break X1 carrying case", [turn("customer", " ".join(questions))],
            "We will check whether the carrying case is included.",
            "We will check both the box contents and whether an extra carrying case is available separately.",
        )
        self.assertEqual(brief["current_requests"], questions)

    def test_two_questions_in_one_sentence_get_one_coverage_review(self):
        _, brief, _ = self.replay(
            "Break X1 carrying case",
            [turn("customer", "Is the carrying case included and can I buy a second one separately?")],
            "We will check whether the carrying case is included.",
            "We will check both the box contents and whether an extra carrying case is available separately.",
        )
        self.assertEqual(brief["current_requests"],
                         ["Is the carrying case included", "can I buy a second one separately?"])

    def test_refusing_reshipment_and_asking_for_refund_survive_old_suggestion(self):
        refusal = "I don't want a replacement."
        selected = "I want a full refund."
        _, brief, focus = self.replay(
            "Re: Replacement parcel",
            [turn("customer", "The parcel never arrived."), turn("support", "We can send a replacement."),
             turn("customer", refusal + " " + selected)],
            "We can look into a replacement parcel.",
            "I understand you declined a replacement and requested a full refund. Our team can review that request and confirm the next step.",
        )
        self.assertEqual(brief["current_choices"], [refusal, selected])
        self.assertEqual(focus["previous_exchange"][-1]["role"], "support")
        self.assertNotIn("We can send a replacement.", brief["current_choices"])

    def test_short_follow_up_reuses_already_supplied_fields_without_reopening_old_quote(self):
        _, brief, focus = self.replay(
            "Re: LED issue",
            [turn("customer", "My delivery is missing. Order number: IKA91234"),
             turn("support", "We will check the shipment."),
             turn("customer", "Any update?\n\n> Can you show me how to update the software?")],
            "Please send the order number.",
            "We can use the order number you already provided to check the missing shipment and follow up with the carrier.",
        )
        self.assertEqual(brief["continuation_turns"], {"customer": 1, "support": 2})
        self.assertEqual(brief["customer_supplied_fields"], [{"turn": 1, "fields": ["order_number"]}])
        self.assertNotIn("update the software", focus["latest_customer_update"])

    def test_short_answer_to_support_uses_new_serial_with_provenance(self):
        _, brief, _ = self.replay(
            "Re: Shell S2",
            [turn("customer", "The unit shuts off unexpectedly."),
             turn("support", "What is the serial number?"),
             turn("customer", "Serial number: JKR93671285")],
            "Please send the serial number again.",
            "Thank you for providing the serial number. Our team can now review the unexpected shutdown.",
        )
        self.assertEqual(brief["customer_supplied_fields"], [{"turn": 3, "fields": ["serial_number"]}])
        self.assertEqual(brief["continuation_turns"], {"customer": 1, "support": 2})

    def test_quote_only_and_other_sender_cannot_create_requests_or_supplied_fields(self):
        focus = context([
            turn("customer", "What about my refund? Order number: IKA91234", sender="other@example.com"),
            turn("support", "We can look into your refund."),
            turn("customer", "Le lundi, l’équipe a écrit :\nHow do I cancel this order?"),
        ], subject="Re: Why no refund?", mailbox="support@ikarao.com")
        brief = focus["customer_intent_evidence"]
        self.assertEqual(focus["latest_customer_update"], "")
        self.assertEqual(focus["previous_exchange"], [])
        self.assertEqual(brief["standalone_subject_if_needed"], "")
        self.assertEqual(brief["current_requests"], [])
        self.assertEqual(brief["customer_supplied_fields"], [])
        self.assertFalse(focus["review_needed"])

    def test_standalone_bodyless_subject_can_supply_request_but_reported_option_cannot(self):
        focus = context([turn("customer", "")], subject="How do I update the app?")
        self.assertEqual(focus["customer_intent_evidence"]["current_requests"], ["How do I update the app?"])
        focus = context([turn("customer", "Your agent offered a replacement. I want a full refund.")])
        self.assertEqual(focus["customer_intent_evidence"]["current_choices"], ["I want a full refund."])

    def test_short_choice_stays_linked_to_the_support_question(self):
        _, brief, _ = self.replay(
            "Break X1 and Break X2",
            [turn("customer", "I'm comparing the two models."),
             turn("support", "Which model would you prefer?"),
             turn("customer", "The X1, please.")],
            "Which model would you prefer?",
            "Thank you for confirming your choice of the Break X1.",
        )
        self.assertEqual(brief["current_choices"], ["The X1, please."])
        self.assertEqual(brief["continuation_turns"], {"customer": 1, "support": 2})

    def test_same_sender_new_topic_does_not_borrow_old_order(self):
        focus = context([
            turn("customer", "My order number is IKA91234. Can you check delivery?"),
            turn("support", "We can look into it."),
            turn("customer", "New question: how do I use Karaoke on the Shell S2?"),
            turn("customer", "Any update?"),
        ], subject="Re: Delivery", mailbox="support@ikarao.com")
        brief = focus["customer_intent_evidence"]
        self.assertEqual(brief["customer_supplied_fields"], [])
        self.assertEqual(brief["continuation_turns"], {"customer": 3})

    def test_compound_questions_and_contracted_choice_survive_an_automated_notice(self):
        update = "I’ll take the X1. Do you have stock, and when will you ship?"
        turns = [
            turn("customer", update),
            dict(turn("customer", "Please cancel this order."), human_reply=False),
            dict(turn("customer", "What is the return address?"), profile_eligible=False),
            dict(turn("customer", "How do I use this?"), is_draft=True),
        ]
        focus = context(turns)
        self.assertEqual(focus["latest_customer_update"], update)
        brief = focus["customer_intent_evidence"]
        self.assertEqual(brief["current_choices"], ["I’ll take the X1."])
        self.assertEqual(brief["current_requests"], ["Do you have stock", "when will you ship?"])
        self.assertTrue(focus["review_needed"])

    def test_compound_question_without_a_model_choice_also_gets_reviewed(self):
        focus = context([turn("customer", "Can I purchase two and how much is delivery?")])
        self.assertEqual(focus["customer_intent_evidence"]["current_requests"],
                         ["Can I purchase two", "how much is delivery?"])
        self.assertTrue(focus["review_needed"])

    def test_bare_model_is_a_choice_only_after_an_options_question(self):
        original = turn("customer", "I'm comparing two models.")
        selected = turn("customer", "The X1")
        for question, expected in [("Which model would you prefer?", ["The X1"]),
                                   ("Which model is broken?", [])]:
            focus = context([original, turn("support", question), selected])
            self.assertEqual(focus["customer_intent_evidence"]["current_choices"], expected)
