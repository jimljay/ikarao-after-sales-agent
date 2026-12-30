from __future__ import annotations

import base64
import json
import os
import unittest
from dataclasses import replace
from email import message_from_bytes
from unittest.mock import AsyncMock, MagicMock, patch

from app.agent_runner import (
    ACTIVE_FIRE_HOLDING_REPLIES,
    SAFETY_HOLDING_REPLIES,
    AfterSalesAgentRunner,
    apply_safety_guardrails,
)
from app.config import Settings
from app.emotion_guardrails import (
    EVENT_DEADLINE_RISK,
    HARDWARE_DOA_RISK,
    LEGAL_DISPUTE_REVIEW,
    SAFETY_RISK,
    analyze_customer_emotion_and_risk,
    clean_customer_text,
    has_risk_escalation_signal,
    inspect_draft_reply_compliance,
    split_internal_note,
)
from app.gmail_client import GmailServiceClient
from app.llm_providers import BaseLLMProvider, LLMGenerationResult


READY = {
    "status_label": "AI-Draft-Ready",
    "internal_summary": "客户询问处理进度",
    "draft_reply": "Thank you for contacting us. We can check this for you.",
}


def customer(body: str) -> dict:
    return {"role": "customer", "body": body}


def settings_from_env(**env: str) -> Settings:
    with patch.dict(os.environ, env, clear=True), patch("dotenv.load_dotenv"):
        return Settings.from_env()


class TestCustomerTriage(unittest.TestCase):
    def test_opening_thanks_preserves_dispute_and_trailing_signature_is_removed(self):
        body = "Thank you!\nMy refund is still missing and I will file a credit card dispute."
        self.assertEqual(clean_customer_text(body), body)
        self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E3")
        self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Escalation")

        complaint = body + "\nI returned the unit last month and have already shared the receipt."
        self.assertEqual(clean_customer_text(complaint + "\nThanks!\nJohn\nAttorney at Law"), complaint)

    def test_footer_markers_preserve_prose_and_remove_real_footers(self):
        for marker in ("Quick Start", "Quick Start Guide", "Contact Us"):
            with self.subTest(marker=marker):
                body = f"I followed the instructions.\n{marker}: I restarted it, but I will file a chargeback."
                self.assertEqual(clean_customer_text(body), body)
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E3")
        for footer in ("Quick Start Guide: https://example.com", "Contact Us: +123456789"):
            self.assertEqual(clean_customer_text(f"Hello.\n{footer}"), "Hello.")
        for line in (
            "Contact Us: 2 calls later, I will file a chargeback.",
            "Contact Us: +123456789 is the number I called before filing a chargeback.",
            "Quick Start Guide: https://example.com did not help. I will file a chargeback.",
        ):
            with self.subTest(line=line):
                body = f"I followed the instructions.\n{line}"
                self.assertEqual(clean_customer_text(body), body)
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E3")

    def test_footer_lines_preserve_following_chargeback_threat(self):
        for footer in (
            "Quick Start Guide: https://example.com",
            "Contact Us: +123456789",
            "Sent from my iPhone",
            "Sent from my iPad",
            "Sent from my Android",
        ):
            with self.subTest(footer=footer):
                body = f"I followed the instructions.\n{footer}\nI will file a chargeback."
                self.assertEqual(
                    clean_customer_text(body),
                    "I followed the instructions.\nI will file a chargeback.",
                )
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E3")
                self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Escalation")

    def test_signature_stripping_requires_body_and_short_tail(self):
        self.assertEqual(clean_customer_text(" \nBest regards,\nJohn"), "Best regards,\nJohn")
        for tail in (
            "Where is my refund?",
            "The refund is late. I will file a credit card dispute.",
            "\n".join(f"Line {number}" for number in range(6)),
            "x" * 251,
        ):
            with self.subTest(tail=tail):
                body = f"Hello.\nThanks again,\n{tail}"
                self.assertEqual(clean_customer_text(body), body)
                formal_body = f"Hello.\nBest regards,\n{tail}"
                self.assertEqual(clean_customer_text(formal_body), formal_body)

    def test_formal_signature_preserves_chargeback_after_contact_footer(self):
        body = "I followed the instructions.\nBest regards,\nContact Us: +123456789\nI will file a chargeback."
        self.assertEqual(
            clean_customer_text(body),
            "I followed the instructions.\nBest regards,\nI will file a chargeback.",
        )
        self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Escalation")
        self.assertEqual(clean_customer_text("Hello.\nBest regards,\nJane Doe\nLawyer"), "Hello.")

    def test_legal_signatures_are_ignored_but_a_threat_is_escalated(self):
        for body in (
            "Can you check this?\nBest regards,\nJane Doe\nAttorney at Law",
            "Can you check this?\nSincerely,\nJane Doe\nLawyer",
            "Can you check this?\nJane Doe, Attorney at Law",
            "Can you check this?\nBest regards, Jane Doe, lawyer",
        ):
            with self.subTest(body=body):
                self.assertFalse(has_risk_escalation_signal(body))
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E1")
                self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Draft-Ready")
        threat = "I will contact my attorney."
        self.assertTrue(has_risk_escalation_signal(threat))
        self.assertEqual(apply_safety_guardrails(READY, threat)["status_label"], "AI-Escalation")

    def test_singing_jokes_are_harmless(self):
        for phrase in ("terrible singing voice", "horrible singing", "terrible voice", "terrible singer"):
            text = f"You can probably hear my {phrase}!!"
            with self.subTest(phrase=phrase):
                self.assertEqual(analyze_customer_emotion_and_risk([customer(text)]).emotion_level, "E1")
                self.assertFalse(has_risk_escalation_signal(text))
                self.assertEqual(apply_safety_guardrails(READY, text)["status_label"], "AI-Draft-Ready")

    def test_polite_urgency_is_business_risk(self):
        body = "Hello, the unit was dead on arrival and the problem persists. It's for a birthday party. Thanks!!"
        result = analyze_customer_emotion_and_risk([customer(body)], latest_customer_text=body)
        self.assertEqual(result.emotion_level, "E1")
        self.assertEqual(result.business_risks, ["硬件DOA/严重故障", "活动/送礼截止期"])
        self.assertEqual(result.customer_turn_count, 1)
        self.assertEqual(result.priority_level, "L3")
        self.assertTrue(result.should_route_escalation_model)

    def test_priority_levels_for_calm_customers(self):
        for body, priority, should_route in (
            ("How do I find the serial number?", "L1", False),
            ("I would like to request a refund.", "L2", True),
            ("The unit was dead on arrival.", "L3", True),
        ):
            with self.subTest(body=body):
                result = analyze_customer_emotion_and_risk([customer(body)])
                self.assertEqual(result.emotion_level, "E1")
                self.assertEqual(result.priority_level, priority)
                self.assertEqual(result.should_route_escalation_model, should_route)

    def test_c12_safety_keywords_trigger_l3_and_guardrails(self):
        for body in (
            "The speaker is on fire.",
            "The charger set on fire.",
            "The speaker caught on fire.",
            "The speaker might catch fire.",
            "I was using KaraFun on Fire TV when the speaker caught on fire.",
            "I am concerned about a fire risk.",
            "The charging port melted.",
            "I saw flames coming from the speaker.",
            "充电器着火了。",
            "这个设备有起火隐患。",
        ):
            with self.subTest(body=body):
                result = analyze_customer_emotion_and_risk([customer(body)])
                self.assertIn("安全隐患(火花/过热/冒烟)", result.business_risks)
                self.assertEqual(result.priority_level, "L3")
                self.assertTrue(result.should_route_escalation_model)
                guarded = apply_safety_guardrails(READY, body)
                self.assertEqual(guarded["status_label"], "AI-Escalation")
                self.assertIn("安全异常", guarded["internal_summary"])

    def test_fire_product_names_stay_l1_and_draft_ready(self):
        for product in ("Fire TV", "Fire Stick", "Fire OS", "Fire tablet", "Fire HD", "Fire Cube"):
            with self.subTest(product=product):
                body = f"Can I use KaraFun on {product}?"
                result = analyze_customer_emotion_and_risk([customer(body)])
                self.assertNotIn(SAFETY_RISK, result.business_risks)
                self.assertEqual(result.priority_level, "L1")
                self.assertFalse(result.should_route_escalation_model)
                self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Draft-Ready")

    def test_exploded_view_diagrams_are_not_a_safety_risk(self):
        body = "Could you share the exploded view diagrams for this speaker?"
        result = analyze_customer_emotion_and_risk([customer(body)])
        self.assertNotIn("安全隐患(火花/过热/冒烟)", result.business_risks)
        self.assertEqual(result.priority_level, "L1")
        self.assertFalse(result.should_route_escalation_model)
        self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Draft-Ready")

    def test_event_gift_and_deadline_phrases_trigger_l3(self):
        for body in (
            "I have a party tonight.",
            "My girlfriends birthday party is this Friday.",
            "I have a wedding coming up on Saturday.",
            "This is for my granddaughters birthday.",
            "The speaker is for his 50th bday party.",
            "I'm having a party on 5/2/26.",
            "I bought this as a gift.",
            "I need it by Friday.",
        ):
            with self.subTest(body=body):
                result = analyze_customer_emotion_and_risk([customer(body)])
                self.assertIn("活动/送礼截止期", result.business_risks)
                self.assertEqual(result.priority_level, "L3")
                self.assertTrue(result.should_route_escalation_model)

    def test_party_in_product_and_seller_descriptions_stays_l1(self):
        for body in (
            "Can I use a third-party charger?",
            "I ordered from a third party seller.",
            "The adapter is from a 3rd party.",
            "How do I set up my smart party speaker?",
            "I have a Bluetooth Speaker for Party.",
        ):
            with self.subTest(body=body):
                result = analyze_customer_emotion_and_risk([customer(body)])
                self.assertNotIn("活动/送礼截止期", result.business_risks)
                self.assertEqual(result.priority_level, "L1")
                self.assertFalse(result.should_route_escalation_model)

    def test_threats_and_severe_language_are_e3(self):
        for text in (
            "I am considering a credit card dispute.", "I will file an official complaint.",
            "This is a scam.", "It has been a shit show.", "I'll dispute with the bank.",
            "I will take you to small claims.", "I'll contact the FTC.", "A complaint to the BBB.",
            "I'll leave a one-star review.", "I'll post my worst review.",
            "a rip-off", "what a joke", "a complete joke", "totally shame",
        ):
            with self.subTest(text=text):
                self.assertEqual(analyze_customer_emotion_and_risk([customer(text)]).emotion_level, "E3")
                self.assertTrue(has_risk_escalation_signal(text))
                self.assertEqual(apply_safety_guardrails(READY, text)["status_label"], "AI-Escalation")

    def test_passive_review_mentions_and_usage_are_e1(self):
        for text in ("I saw a negative review about Wi-Fi.", "I use it several times a week."):
            with self.subTest(text=text):
                result = analyze_customer_emotion_and_risk([customer(text)])
                self.assertEqual(result.emotion_level, "E1")
                self.assertEqual(result.business_risks, [])

    def test_rating_threats_escalate_but_passive_mentions_do_not(self):
        for text, level, status in (
            ("I'll give this a one-star rating", "E3", "AI-Escalation"),
            ("one-star rating", "E3", "AI-Escalation"),
            ("1 star rating", "E3", "AI-Escalation"),
            ("I'll leave a 1-star", "E3", "AI-Escalation"),
            ("I saw a negative review about Wi-Fi.", "E1", "AI-Draft-Ready"),
            ("I read a 1-star review", "E1", "AI-Draft-Ready"),
            ("I noticed a 1-star rating", "E1", "AI-Draft-Ready"),
        ):
            with self.subTest(text=text):
                self.assertEqual(bool(LEGAL_DISPUTE_REVIEW.search(text)), level == "E3")
                self.assertEqual(analyze_customer_emotion_and_risk([customer(text)]).emotion_level, level)
                self.assertEqual(apply_safety_guardrails(READY, text)["status_label"], status)

    def test_standalone_rating_subject_escalates(self):
        result = apply_safety_guardrails(READY, "Please contact me.", subject="one-star rating")
        self.assertEqual(result["status_label"], "AI-Escalation")

    def test_postscripts_survive_signature_cleanup(self):
        complaint = "My package arrived late."
        for tail in (
            "Thanks,\nP.S. I will file a chargeback.",
            "Best regards,\nJane Doe, Lawyer\n\np. s. I will file a chargeback.",
            "Best regards, Jane Doe, Lawyer P.S. I will file a chargeback.",
            "Thanks,\nI will file a chargeback.",
        ):
            with self.subTest(tail=tail):
                body = f"{complaint}\n{tail}"
                self.assertIn("I will file a chargeback.", clean_customer_text(body))
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E3")
                self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Escalation")

        for body in (
            f"{complaint}\nThanks!\nJohn\nAttorney at Law",
            "Best regards,\nJane Doe, Lawyer",
        ):
            with self.subTest(body=body):
                self.assertEqual(analyze_customer_emotion_and_risk([customer(body)]).emotion_level, "E1")
                self.assertEqual(apply_safety_guardrails(READY, body)["status_label"], "AI-Draft-Ready")

    def test_support_and_quotes_do_not_feed_triage(self):
        turns = [
            {"role": "support", "body": "Please send me a replacement unit."},
            {"role": "customer", "is_support": True, "body": "A credit card dispute."},
            customer("Where can I find the settings?\nOn Tuesday Albert wrote:\nThis is a scam."),
            customer("> You asked for a full refund."),
        ]
        result = analyze_customer_emotion_and_risk(turns)
        self.assertEqual(result.customer_turn_count, 2)
        self.assertEqual(result.emotion_level, "E1")
        self.assertEqual(result.business_risks, [])
        self.assertFalse(result.should_route_escalation_model)
        self.assertFalse(has_risk_escalation_signal("On Tuesday Albert wrote:\nI will sue my lawyer."))

    def test_subject_and_standalone_body_are_considered(self):
        result = analyze_customer_emotion_and_risk([], "The package is missing.", "Re: Credit card dispute")
        self.assertEqual(result.customer_turn_count, 1)
        self.assertEqual(result.emotion_level, "E3")
        self.assertIn("物流异常/丢件", result.business_risks)
        self.assertIn("差评/拒付风险", result.business_risks)

    def test_repeated_lost_replacement_followups_show_pressure(self):
        result = analyze_customer_emotion_and_risk([
            customer("My replacement never arrived. I'm following up."),
            customer("Any update on my replacement?"),
        ])
        self.assertEqual(result.emotion_level, "E2")
        self.assertIn("多次排查/催办失信", result.business_risks)
        self.assertTrue(result.should_route_escalation_model)

    def test_resolution_preserves_safety_legal_and_dispute_history(self):
        latest = "The replacement unit works beautifully!"
        for prior in ("There were sparks.", "I will contact my attorney.", "Credit card dispute"):
            with self.subTest(prior=prior):
                result = apply_safety_guardrails(READY, latest, customer_history_text=f"{prior}\n{latest}")
                self.assertEqual(result["status_label"], "AI-Escalation")
        result = apply_safety_guardrails(READY, latest, customer_history_text="Please send a replacement.")
        self.assertEqual(result["status_label"], "AI-Draft-Ready")

    def test_hardware_doa_forces_escalation_until_customer_confirms_resolution(self):
        fault = "My speaker was dead on arrival."
        for latest, expected_label in (
            (fault, "AI-Escalation"),
            ("The issue is resolved.", "AI-Draft-Ready"),
        ):
            with self.subTest(latest=latest):
                triage = analyze_customer_emotion_and_risk([customer(fault)])
                self.assertIn(HARDWARE_DOA_RISK, triage.business_risks)
                guarded = apply_safety_guardrails(READY, latest, customer_history_text=fault, triage=triage)
                self.assertEqual(guarded["status_label"], expected_label)
                if expected_label == "AI-Escalation":
                    self.assertIn("需转技术团队人工核查", guarded["internal_summary"])
                else:
                    self.assertEqual(guarded["draft_reply"], READY["draft_reply"])

    def test_partial_resolution_preserves_prior_replacement_request(self):
        history = "Please send me a replacement unit."
        for text, expected_status in (
            ("The speaker works well, but the microphone is still broken.", "AI-Escalation"),
            ("The issue is resolved and the microphone is still broken.", "AI-Escalation"),
            ("The issue is resolved.", "AI-Draft-Ready"),
            ("The problem is fixed.", "AI-Draft-Ready"),
        ):
            with self.subTest(text=text):
                result = apply_safety_guardrails(READY, text, customer_history_text=history)
                self.assertEqual(result["status_label"], expected_status)

    def test_safety_check_keeps_post_signature_text_and_later_turns(self):
        for latest, history in (
            ("Quick Start says restart the unit. I tried and it sparked.", ""),
            ("I followed the instructions.\nQuick Start: I restarted it and it sparked.", ""),
            ("Here is the video.", "Hello.\n\nI tried again.\nBest regards\n\nThe unit sparked."),
        ):
            with self.subTest(latest=latest, history=history):
                result = apply_safety_guardrails(READY, latest, customer_history_text=history)
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertIn("安全异常", result["internal_summary"])


class TestDraftCompliance(unittest.TestCase):
    def test_reseller_referrals_and_support_refusals_are_flagged(self):
        for draft in (
            "Since you purchased from a distributor, we suggest contacting their customer support team.",
            "We recommend contacting the local dealer where you bought it.",
            "Please contact the authorized dealer.",
            "Please contact an unauthorized reseller.",
            "Please contact your local authorized reseller.",
            "Please contact the seller you purchased from for warranty support.",
            "Veuillez contacter votre revendeur.",
            "Bitte kontaktieren Sie Ihren Händler.",
            "Contacte con su vendedor.",
            "Contatti il suo rivenditore.",
            "We cannot assist you because you purchased from an authorized dealer.",
            "Since you purchased from an unauthorized dealer, we cannot assist you.",
            "We cannot assist you because you purchased from an authorised retailer.",
        ):
            with self.subTest(draft=draft):
                self.assertIn(
                    "草稿合规红线：将客户推回经销商，或以经销渠道为由拒绝提供支持",
                    inspect_draft_reply_compliance(draft),
                )

    def test_reseller_proof_of_purchase_requests_pass(self):
        for seller in ("the retailer", "the dealer", "the retailer/dealer", "an authorized dealer", "the seller"):
            with self.subTest(seller=seller):
                draft = (
                    f"Please share your device SN and proof of purchase from {seller} "
                    "so our team can verify within 3 business days."
                )
                self.assertEqual(inspect_draft_reply_compliance(draft), [])

    def test_localized_reseller_proof_of_purchase_and_serial_requests_pass(self):
        for draft in (
            "Veuillez nous envoyer le numéro de série et la preuve d’achat de votre revendeur.",
            "Bitte senden Sie uns die Seriennummer und den Kaufbeleg Ihres Händlers.",
            "Envíenos el número de serie y el comprobante de compra de su vendedor.",
            "Ci invii il numero di serie e la prova di acquisto del suo rivenditore.",
        ):
            with self.subTest(draft=draft):
                self.assertEqual(inspect_draft_reply_compliance(draft), [])

    def test_review_incentives_in_five_languages_are_flagged(self):
        for text in (
            "We can send you a gift card if you take your review down.",
            "We can offer a goodwill refund.\n\nPlease delete your review first.",
            "Wenn Sie Ihre Bewertung löschen, bieten wir Ihnen einen Gutschein an.",
            "Podemos hacer un reembolso si elimina su reseña.",
            "Se rimuovi la recensione possiamo fare un bonifico.",
            "Nous pouvons offrir une carte-cadeau si vous supprimez votre avis.",
            "We can offer a 20% discount if you delete your review.",
        ):
            with self.subTest(text=text):
                violations = inspect_draft_reply_compliance(text)
                self.assertTrue(any("评价" in warning for warning in violations), violations)

    def test_off_platform_payout_without_a_review_is_flagged(self):
        for text in (
            "We can refund you via PayPal.",
            "We cannot ship your item and we can refund you via PayPal.",
            "We will issue a refund by bank transfer.",
            "Please share your IBAN so we can send your refund.",
            "Nous pouvons rembourser par virement bancaire.",
        ):
            with self.subTest(text=text):
                violations = inspect_draft_reply_compliance(text)
                self.assertTrue(any("平台外" in warning for warning in violations), violations)

    def test_unauthorized_commitments_force_escalation_and_warn_in_both_fields(self):
        for text, warning in (
            ("Your refund has already been issued.", "退款"),
            ("We have processed your refund.", "退款"),
            ("We have successfully issued your refund.", "退款"),
            ("I've already processed your refund.", "退款"),
            ("Your refund is approved.", "退款"),
            ("We will issue a refund.", "退款"),
            ("Votre remboursement a été effectué.", "退款"),
            ("Your free replacement has been shipped.", "换机"),
            ("We have approved your replacement.", "换机"),
            ("We have successfully shipped your replacement.", "换机"),
            ("We will send you a free replacement.", "换机"),
            ("We will send you a replacement microphone.", "换机"),
            ("Your package will be delivered by Friday.", "送达日期"),
            ("We guarantee delivery on December 5.", "送达日期"),
            ("We can send you cash if you delete your review.", "评价"),
            ("We can refund you via PayPal if you remove your review.", "平台外"),
        ):
            with self.subTest(text=text):
                result = apply_safety_guardrails({**READY, "draft_reply": text}, "Can you check my order?")
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertIn(warning, result["internal_summary"])
                self.assertTrue(result["draft_reply"].startswith("[INTERNAL NOTE:"))
                note, body = result["draft_reply"].split("\n\n---\n\n", 1)
                self.assertIn(warning, note)
                self.assertIn("Our team is reviewing your case", body)
                self.assertNotIn(text, body)

    def test_holding_language_and_negation_pass(self):
        for text in (
            "Our team is reviewing your refund request.",
            "Your case is pending human review.",
            "We will review your refund request.",
            "We cannot confirm a refund before review.",
            "Once your refund is approved, we will issue your refund.",
            "If your replacement eligibility is confirmed, we will send a free replacement.",
            "We will send you a free replacement, subject to approval.",
            "Your refund has not been processed.",
            "We're checking whether your refund has already been processed.",
            "We cannot refund you via PayPal.",
            "You do not have to change your review to request a refund.",
            "We cannot offer compensation for deleting your review.",
            "Your refund request is under manual review. Feel free to update your review anytime.",
            "The carrier estimates delivery on Friday.",
        ):
            with self.subTest(text=text):
                self.assertEqual(inspect_draft_reply_compliance(text), [])
                self.assertEqual(apply_safety_guardrails({**READY, "draft_reply": text}, "Can you check?")[
                    "status_label"], "AI-Draft-Ready")

    def test_existing_note_is_excluded_but_quoted_draft_text_is_scanned(self):
        draft = (
            "[INTERNAL NOTE: Existing [detail]. Your refund has been issued.]\n\n---\n\n"
            "Our team will review your refund request.\n\n"
        )
        self.assertEqual(inspect_draft_reply_compliance(draft), [])
        self.assertTrue(inspect_draft_reply_compliance("> Your refund has been issued."))
        unsafe = draft + "On Tuesday support wrote:\nWe can refund you via PayPal."
        self.assertTrue(any("平台外" in warning for warning in inspect_draft_reply_compliance(unsafe)))
        result = apply_safety_guardrails({**READY, "draft_reply": unsafe}, "Hello")
        note, body = result["draft_reply"].split("\n\n---\n\n", 1)
        self.assertIn("Existing [detail]", note)
        self.assertIn("草稿合规红线", note)
        self.assertIn("Our team is reviewing your case", body)
        self.assertNotIn("PayPal", body)
        self.assertNotIn("[INTERNAL NOTE", body)

    def test_approval_language_does_not_clear_an_independent_violation(self):
        for text in (
            "Once approved, we will provide a replacement. Your refund has already been processed.",
            "Your refund has been issued, but your replacement is pending human review.",
            "Your refund has been issued and your replacement is pending human review.",
        ):
            with self.subTest(text=text):
                self.assertTrue(any("退款" in warning for warning in inspect_draft_reply_compliance(text)))

    def test_refund_commitment_requires_approval_of_the_refund(self):
        for text in (
            "When you confirm your shipping address, we will issue your refund.",
            "When our team confirms your shipping address, we will issue your refund.",
        ):
            with self.subTest(text=text):
                self.assertTrue(any("退款" in warning for warning in inspect_draft_reply_compliance(text)))
        for text in (
            "Once your refund request is approved by our team, we will process it.",
            "Once your refund request is approved by our team, we will issue your refund.",
            "After our specialist verifies your refund eligibility, we will issue your refund.",
        ):
            with self.subTest(text=text):
                self.assertEqual(inspect_draft_reply_compliance(text), [])

    def test_approval_exemptions_are_scoped_to_future_commitments(self):
        for text, redline in (
            ("Once approved, we will issue your refund.", "承诺退款"),
            ("If eligible, we will send a free replacement.", "承诺换机"),
            ("Once our team confirms your eligibility, we will issue your refund.", "承诺退款"),
            ("Once our team confirms your eligibility, we will ship your replacement.", "承诺换机"),
            ("Once your replacement is approved, we will issue your refund.", "承诺退款"),
            ("Once our team approves your refund, we will ship your replacement.", "承诺换机"),
            ("Once approved, we guarantee delivery by Friday.", "送达日期"),
            ("Your order will arrive on Friday, subject to approval.", "送达日期"),
            ("We guarantee Friday delivery, subject to approval.", "送达日期"),
            ("We guarantee today delivery.", "送达日期"),
            ("We guarantee tomorrow delivery.", "送达日期"),
            ("Monday arrival is guaranteed, subject to approval.", "送达日期"),
            ("Once approved, your refund has already been issued.", "承诺退款"),
            ("Once approved, your replacement has already been shipped.", "承诺换机"),
            ("Your refund was approved, subject to approval.", "承诺退款"),
            ("We will issue your refund, subject to verification of your mailing address.", "承诺退款"),
            ("We will issue your refund, pending review of your mailing address.", "承诺退款"),
            ("Your replacement has been successfully delivered, subject to approval.", "承诺换机"),
            ("Your replacement has been delivered, subject to approval.", "承诺换机"),
            ("Your replacement was delivered, subject to approval.", "承诺换机"),
        ):
            with self.subTest(text=text):
                self.assertTrue(any(redline in warning for warning in inspect_draft_reply_compliance(text)))
        self.assertEqual(inspect_draft_reply_compliance(
            "Once our team approves your replacement, we will ship your replacement."
        ), [])

    def test_safety_draft_always_uses_holding_reply(self):
        for draft in (
            "Please send SN.",
            "Please stop using the device.",
            "Please unplug the device.",
            "[INTERNAL NOTE: stop using the device and unplug it]\n\n---\n\nPlease send SN.",
            "No need to stop using the device, but please unplug it.",
            "Please stop using the device. You don’t need to unplug it.",
            "Please stop using and unplug the device. It is okay to keep using it.",
            "Please stop using the device, but do not unplug it.",
        ):
            with self.subTest(draft=draft):
                result = apply_safety_guardrails(
                    {**READY, "draft_reply": draft}, "The device smoked.", reply_language="en",
                )
                note, body = result["draft_reply"].split("\n\n---\n\n", 1)
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertEqual(body, SAFETY_HOLDING_REPLIES["en"])
                self.assertIn("已强制使用安全暂缓回复", note)
                self.assertIn("已强制使用安全暂缓回复", result["internal_summary"])
        for language, holding in SAFETY_HOLDING_REPLIES.items():
            with self.subTest(language=language):
                draft = holding + "\nPlease send SN."
                result = apply_safety_guardrails(
                    {**READY, "draft_reply": draft}, "The device smoked.", reply_language=language,
                )
                self.assertEqual(split_internal_note(result["draft_reply"])[1], holding)

    def test_active_fire_and_smoke_use_their_respective_holding_replies(self):
        for text, language, expected_reply, expected_note in (
            ("The charger set on fire.", "en", ACTIVE_FIRE_HOLDING_REPLIES["en"], "保持安全距离"),
            ("I saw flames coming from the speaker.", "en", ACTIVE_FIRE_HOLDING_REPLIES["en"], "保持安全距离"),
            ("充电器着火了。", "zh", ACTIVE_FIRE_HOLDING_REPLIES["zh"], "保持安全距离"),
            ("The device smoked.", "en", SAFETY_HOLDING_REPLIES["en"], "不触碰设备"),
        ):
            with self.subTest(text=text):
                result = apply_safety_guardrails(READY, text, reply_language=language)
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertEqual(split_internal_note(result["draft_reply"])[1], expected_reply)
                self.assertIn(expected_note, result["internal_summary"])

    def test_french_negated_safety_advice_is_replaced(self):
        unsafe = "Ne cessez pas d’utiliser l’appareil et ne le débranchez pas."
        result = apply_safety_guardrails(
            {**READY, "draft_reply": f"[INTERNAL NOTE: review] --- {unsafe}"},
            "L’appareil a dégagé de la fumée.",
            reply_language="fr",
        )
        note, body = split_internal_note(result["draft_reply"])
        self.assertEqual(result["status_label"], "AI-Escalation")
        self.assertTrue(note.startswith("review；"))
        self.assertEqual(body, SAFETY_HOLDING_REPLIES["fr"])

    def test_escalation_normalizes_inline_internal_note(self):
        for marker in ("INTERNAL NOTE", "internal note"):
            with self.subTest(marker=marker):
                result = apply_safety_guardrails(
                    {**READY, "status_label": "AI-Escalation",
                     "draft_reply": f"[{marker}: review] --- Please send SN."},
                    "Can you check my order?",
                )
                self.assertEqual(result["draft_reply"], "[INTERNAL NOTE: review]\n\n---\n\nPlease send SN.")

    def test_non_escalation_strips_inline_internal_note(self):
        for status in ("AI-Draft-Ready", "AI-Need-Order-ID"):
            with self.subTest(status=status):
                result = apply_safety_guardrails(
                    {**READY, "status_label": status,
                     "draft_reply": "[internal note: review] --- Please send SN."},
                    "Can you check my order?",
                )
                self.assertEqual(result["status_label"], status)
                self.assertEqual(result["draft_reply"], "Please send SN.")

    def test_split_internal_note_removes_same_line_separator(self):
        note = "[INTERNAL NOTE: review this] \t---"
        self.assertEqual(split_internal_note(note), ("review this", ""))
        self.assertEqual(split_internal_note(note + "\nPlease send SN."), ("review this", "Please send SN."))
        self.assertEqual(split_internal_note(note + " Please send SN."), ("review this", "Please send SN."))

    def test_empty_safety_draft_uses_holding_reply_from_triage(self):
        triage = analyze_customer_emotion_and_risk([customer("The device smoked.")])
        result = apply_safety_guardrails({**READY, "draft_reply": " "}, "Please contact me.", triage=triage)
        self.assertEqual(result["status_label"], "AI-Escalation")
        _, body = result["draft_reply"].split("\n\n---\n\n", 1)
        self.assertIn("stop using the device immediately", body)
        self.assertNotIn("urgently reviewing", body)
        self.assertNotIn("unplug", body)

    def test_safety_holding_reply_avoids_contact_and_unverified_handoff(self):
        for text, language, instructions, urgency in (
            ("The device smoked.", "", ("stop using", "do not touch", "immediately"), "emergency services"),
            ("The device smoked.", "unsupported", ("stop using", "do not touch", "immediately"), "emergency services"),
            ("Bonjour, mon appareil a dégagé de la fumée.", "fr",
             ("cessez", "ne le touchez pas", "immédiatement"), "secours"),
        ):
            with self.subTest(text=text, language=language):
                result = apply_safety_guardrails(
                    {**READY, "draft_reply": "We have issued your refund."}, text, reply_language=language,
                )
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertIn("安全异常", result["internal_summary"])
                self.assertIn("退款", result["internal_summary"])
                _, body = result["draft_reply"].split("\n\n---\n\n", 1)
                for phrase in (*instructions, urgency):
                    self.assertIn(phrase, body.lower())
                self.assertNotIn("refund", body.lower())
                self.assertEqual(inspect_draft_reply_compliance(body), [])


class TestDualTierSettings(unittest.TestCase):
    def test_defaults_apply_only_to_deepseek_chat(self):
        for env, expected in (
            ({"LLM_PROVIDER": "deepseek"}, "deepseek-reasoner"),
            ({"LLM_PROVIDER": "deepseek", "LLM_ESCALATION_MODEL": " "}, "deepseek-reasoner"),
            ({"LLM_PROVIDER": "deepseek", "LLM_MODEL": "deepseek-reasoner"}, ""),
            ({"LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "deepseek-chat"}, ""),
            ({"LLM_PROVIDER": "gemini"}, ""),
        ):
            with self.subTest(env=env):
                self.assertEqual(settings_from_env(**env).llm_escalation_model, expected)

    def test_override_and_disable_values(self):
        for value, expected in ((" model-x ", "model-x"), ("none", ""), ("OFF", ""), ("False", "")):
            with self.subTest(value=value):
                config = settings_from_env(LLM_PROVIDER="deepseek", LLM_ESCALATION_MODEL=value)
                self.assertEqual(config.llm_escalation_model, expected)

    def test_runner_builds_escalation_with_same_api_settings(self):
        settings = settings_from_env(LLM_PROVIDER="deepseek", LLM_API_KEY="synthetic-test")
        runner = AfterSalesAgentRunner(settings)
        self.assertEqual(runner.escalation_provider.settings, replace(settings, llm_model="deepseek-reasoner"))
        self.assertIsNone(AfterSalesAgentRunner(replace(settings, llm_escalation_model="deepseek-chat")).escalation_provider)
        self.assertIsNone(AfterSalesAgentRunner(settings, provider=runner.provider).escalation_provider)


class TestDualTierRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = settings_from_env(LLM_PROVIDER="deepseek")
        self.primary = self.make_provider("deepseek-chat")
        self.escalation = self.make_provider("deepseek-reasoner")
        self.runner = AfterSalesAgentRunner(
            self.settings, provider=self.primary, escalation_provider=self.escalation,
        )

    def make_provider(self, model: str) -> BaseLLMProvider:
        provider = BaseLLMProvider(replace(self.settings, llm_model=model))
        provider.provider_name = "deepseek"
        provider.generate_with_tools = AsyncMock(
            return_value=LLMGenerationResult(json.dumps(READY), "deepseek", model, [], [])
        )
        return provider

    async def test_e1_uses_primary_and_includes_precheck(self):
        result = await self.runner.process_ticket({"turns": [customer("How do I find the serial number?")]})
        self.assertEqual(result["llm_model"], "deepseek-chat")
        self.assertEqual(result["emotion_level"], "E1")
        self.assertEqual(result["priority_level"], "L1")
        self.assertEqual(result["business_risks"], [])
        self.assertFalse(result["routed_to_escalation_model"])
        self.escalation.generate_with_tools.assert_not_awaited()
        prompt = self.primary.generate_with_tools.call_args.kwargs["user_prompt"]
        self.assertIn("[DETERMINISTIC TRIAGE PRE-CHECK]\nEmotion Level: E1\nPriority Level: L1\n", prompt)
        self.assertIn("Customer Turn Count: 1", prompt)

    async def test_routine_software_tickets_stay_on_primary(self):
        for body in (
            "The app is showing Error 904.",
            "How do I install the OTA update?",
            "Can you help with KaraFun activation?",
        ):
            with self.subTest(body=body):
                result = await self.runner.process_ticket({"turns": [customer(body)]})
                self.assertEqual(result["emotion_level"], "E1")
                self.assertEqual(result["priority_level"], "L1")
                self.assertFalse(result["routed_to_escalation_model"])
                self.assertEqual(result["llm_model"], "deepseek-chat")
        self.escalation.generate_with_tools.assert_not_awaited()

    async def test_standalone_event_deadline_keeps_primary_model_draft_ready_label(self):
        runner = AfterSalesAgentRunner(self.settings, provider=self.primary)
        result = await runner.process_ticket({"turns": [customer("I have a party tonight.")]})

        self.primary.generate_with_tools.assert_awaited_once()
        self.assertEqual(result["business_risks"], [EVENT_DEADLINE_RISK])
        self.assertEqual(result["priority_level"], "L3")
        self.assertEqual(result["status_label"], "AI-Draft-Ready")
        self.assertEqual(result["draft_reply"], READY["draft_reply"])

    async def test_each_elevated_path_uses_escalation(self):
        self.primary.generate_with_tools.return_value = LLMGenerationResult(
            '{"accepted": true, "reason": "Covers the follow-up."}', "deepseek", "deepseek-chat", [], [],
        )
        for turns, subject, level, priority, status, tag in (
            ([customer("I'm frustrated.")], "", "E2", "L2", "AI-Draft-Ready", None),
            ([customer("Hello")], "Official complaint", "E3", "L3", "AI-Escalation", "差评/拒付风险"),
            ([customer("Hello"), customer("Adding my order number."), customer("Here's a photo.")],
             "", "E1", "L2", "AI-Draft-Ready", None),
            ([customer("It arrived unsealed.")], "", "E1", "L3", "AI-Draft-Ready", "疑似二手/开封件"),
            ([customer("My replacement never arrived."), customer("Any update?")],
             "", "E2", "L3", "AI-Escalation", "多次排查/催办失信"),
        ):
            with self.subTest(turns=turns, subject=subject):
                result = await self.runner.process_ticket({"turns": turns, "subject": subject})
                self.assertEqual(result["llm_model"], "deepseek-reasoner")
                self.assertTrue(result["routed_to_escalation_model"])
                self.assertEqual(result["emotion_level"], level)
                self.assertEqual(result["priority_level"], priority)
                self.assertEqual(result["status_label"], status)
                if tag:
                    self.assertIn(tag, result["business_risks"])
                prompt = self.escalation.generate_with_tools.call_args.kwargs["user_prompt"]
                # The current follow-up is neutral even when the earlier delivery issue was frustrating.
                current = "E1" if turns[-1]["body"] == "Any update?" else level
                self.assertEqual(result["support_plan"]["current_emotion"], current)
                self.assertIn(
                    f"[DETERMINISTIC TRIAGE PRE-CHECK]\nEmotion Level: {current}\nPriority Level: {priority}\n",
                    prompt,
                )
                self.assertIn(f"Historical peak (context only, not current tone): {level}", prompt)
                self.assertIn("pending human review", prompt)
                expected_review = "accepted" if turns[-1]["body"] == "Any update?" else "not_needed"
                self.assertEqual(result["reply_focus_review"]["status"], expected_review)
        self.primary.generate_with_tools.assert_awaited_once()
        self.assertEqual(self.primary.generate_with_tools.call_args.kwargs["tools"], [])

    async def test_fallback_reports_primary_and_still_applies_guardrails(self):
        self.escalation.generate_with_tools.side_effect = RuntimeError("synthetic failure")
        with self.assertLogs("ikarao.agent_runner", "WARNING"):
            result = await self.runner.process_ticket({"turns": [customer("Credit card dispute.")]})
        self.escalation.generate_with_tools.assert_awaited_once()
        self.primary.generate_with_tools.assert_awaited_once()
        self.assertEqual(result["llm_model"], "deepseek-chat")
        self.assertFalse(result["routed_to_escalation_model"])
        self.assertFalse(result["processing_error"])
        self.assertEqual(result["status_label"], "AI-Escalation")

    async def test_malformed_escalation_response_retries_primary_without_stale_evidence(self):
        async def malformed_response(**kwargs):
            await kwargs["tool_executor"]("search_after_sales_kb", {"topic": "stale-attempt"})
            return LLMGenerationResult("not JSON", "deepseek", "deepseek-reasoner", [], ["photo.png"])

        self.escalation.generate_with_tools.side_effect = malformed_response
        with (
            patch.object(self.runner, "_execute_tool", return_value={"status": "ok", "matches": [{"source": "stale"}]}) as lookup,
            self.assertLogs("ikarao.agent_runner", "WARNING") as logs,
        ):
            result = await self.runner.process_ticket({"turns": [customer("I'm frustrated.")]})

        lookup.assert_awaited_once_with("search_after_sales_kb", {"topic": "stale-attempt"})
        self.escalation.generate_with_tools.assert_awaited_once()
        self.primary.generate_with_tools.assert_awaited_once()
        self.assertIn("Escalation model failed (JSONDecodeError); retrying with primary", logs.output[0])
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["llm_model"], "deepseek-chat")
        self.assertEqual(result["status_label"], "AI-Draft-Ready")
        self.assertFalse(result["processing_error"])
        self.assertFalse(result["routed_to_escalation_model"])

    async def test_history_keeps_real_risks_after_a_signature_and_ignores_support(self):
        turns = [
            customer("Where is the restart button?"),
            customer("Hello.\nBest regards,\nJane Doe\nLawyer"),
            {"role": "support", "body": "We will grant a full refund."},
            customer("I followed the instructions.\nQuick Start: I restarted it and it sparked."),
            customer("Here is the video."),
        ]
        result = await self.runner.process_ticket({"turns": turns})
        self.assertEqual(result["emotion_level"], "E1")
        self.assertEqual(result["support_plan"]["priority_safety"], "history")
        self.assertIn("历史安全异常（本轮需核对进展）", result["business_risks"])
        self.assertEqual(result["status_label"], "AI-Escalation")
        self.assertIn("安全异常", result["internal_summary"])

    async def test_incomplete_escalation_responses_retry_once_without_stale_evidence(self):
        for payload in (
            {},
            {"draft_reply": "Thank you for reaching out."},
            {**READY, "status_label": "invalid"},
            {**READY, "draft_reply": " \n "},
            {**READY, "draft_reply": "[INTERNAL NOTE: review this]\n\n---"},
            {**READY, "draft_reply": "[INTERNAL NOTE: review this] ---"},
            {**READY, "draft_reply": "[INTERNAL NOTE: review this] ---\n  *** == _ "},
            {**READY, "draft_reply": " --- \n *** "},
        ):
            with self.subTest(payload=payload):
                self.escalation.generate_with_tools.reset_mock()
                self.primary.generate_with_tools.reset_mock()

                async def incomplete_response(**kwargs):
                    await kwargs["tool_executor"]("search_after_sales_kb", {"topic": "stale-attempt"})
                    return LLMGenerationResult(json.dumps(payload), "deepseek", "deepseek-reasoner", [], [])

                self.escalation.generate_with_tools.side_effect = incomplete_response
                with (
                    patch.object(self.runner, "_execute_tool", return_value={"status": "ok", "matches": [{"source": "stale"}]}) as lookup,
                    self.assertLogs("ikarao.agent_runner", "WARNING") as logs,
                ):
                    result = await self.runner.process_ticket({"turns": [customer("I'm frustrated.")]})

                lookup.assert_awaited_once_with("search_after_sales_kb", {"topic": "stale-attempt"})
                self.escalation.generate_with_tools.assert_awaited_once()
                self.primary.generate_with_tools.assert_awaited_once()
                self.assertIn("Escalation model failed (ValueError); retrying with primary", logs.output[0])
                self.assertEqual(result["evidence"], [])
                self.assertEqual(result["llm_model"], "deepseek-chat")
                self.assertEqual(result["status_label"], "AI-Draft-Ready")
                self.assertFalse(result["routed_to_escalation_model"])
                self.assertFalse(result["processing_error"])

    async def test_gmail_draft_contains_only_the_localized_holding_reply(self):
        unsafe = "We can refund you via PayPal if you delete your review."
        self.primary.generate_with_tools.return_value = LLMGenerationResult(
            json.dumps({**READY, "draft_reply": unsafe}), "deepseek", "deepseek-chat", [], [],
        )
        gmail = GmailServiceClient.__new__(GmailServiceClient)
        gmail.service = MagicMock()
        gmail.label_map = {"AI-Escalation": "AI-Escalation"}
        gmail.processed_label = "AI-Processed"
        gmail.get_or_create_label = MagicMock(return_value="label")
        create = gmail.service.users().drafts().create
        create().execute.return_value = {"id": "draft"}

        for text, holding_phrase in (
            ("Bonjour, merci pour votre aide. Comment puis-je connecter mon appareil ?", "Notre équipe examine"),
            ("Hallo, ich habe eine Frage. Können Sie mir bitte helfen?", "Unser Support-Team prüft"),
        ):
            with self.subTest(text=text):
                result = await self.runner.process_ticket({"turns": [customer(text), customer("Photo.")]})
                self.assertEqual(result["status_label"], "AI-Escalation")
                self.assertIn("草稿合规红线", result["internal_summary"])
                gmail.create_thread_draft_and_label(
                    "thread", "customer@example.com", "Help", "<original>",
                    result["draft_reply"], result["status_label"],
                )
                raw = create.call_args.kwargs["body"]["message"]["raw"]
                body = message_from_bytes(base64.urlsafe_b64decode(raw)).get_payload(decode=True).decode("utf-8")
                self.assertIn(holding_phrase, body)
                self.assertNotIn("PayPal", body)
                self.assertNotIn("delete your review", body)
                self.assertNotIn("INTERNAL NOTE", body)


if __name__ == "__main__":
    unittest.main()
