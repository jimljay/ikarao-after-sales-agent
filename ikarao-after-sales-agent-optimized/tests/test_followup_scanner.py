"""Offline coverage for the draft-only follow-up scanner."""
import ast
import inspect
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from app import followup_scanner
from app.emotion_guardrails import DISPUTE_RISK, SAFETY_RISK
from app.followup_scanner import (
    TIER_HIGH_NPS,
    TIER_RESOLVED_CARE,
    TIER_UNCONFIRMED,
    DraftNotCreatedError,
    FollowupScanner,
    FollowupStore,
    classify_followup_tier,
    evaluate_thread_eligibility,
    generate_followup_draft,
    parse_turn_timestamp,
)


NOW = 1_800_000_000
HOUR = 3600
DAY = 24 * HOUR
CUSTOMER = "customer@example.com"
SUPPORT = "support@ikarao.com"


def make_thread(customer_body="The microphone cuts out. Can you help me?",
                support_body="Please try restarting the device.", *, thread_id="thread-1",
                support_id="gmail-support-1", support_ts=NOW - 5 * DAY,
                support_rfc_id="<support-1@example.com>"):
    return {
        "thread_id": thread_id,
        "subject": "Microphone support",
        "turns": [
            {"id": "customer-1", "from": CUSTOMER, "timestamp": support_ts - HOUR, "body": customer_body},
            {"id": support_id, "from": SUPPORT, "timestamp": support_ts, "body": support_body,
             "payload": {"headers": [{"name": "Message-ID", "value": support_rfc_id}]}},
        ],
    }


class TestFollowupEligibility(unittest.TestCase):
    def test_five_day_boundary(self):
        early = make_thread(support_ts=NOW - (119 * HOUR + 59 * 60))
        due = make_thread(support_ts=NOW - 120 * HOUR)
        result = evaluate_thread_eligibility(early, now_ts=NOW)
        self.assertFalse(result.eligible)
        self.assertEqual(result.reason, "silence_below_threshold")
        self.assertEqual(result.silence_seconds, 119 * HOUR + 59 * 60)
        result = evaluate_thread_eligibility(due, now_ts=NOW)
        self.assertTrue(result.eligible)
        self.assertEqual(result.reason, "eligible")
        self.assertEqual(result.silence_seconds, 120 * HOUR)
        self.assertEqual(result.last_message_id, due["turns"][-1]["id"])
        self.assertEqual(result.recipient_email, CUSTOMER)

    def test_latest_customer_turn_excludes_thread(self):
        thread = make_thread()
        support = thread["turns"][-1]
        support["internalDate"] = str(support.pop("timestamp") * 1000)
        thread["turns"].insert(0, {"id": "customer-2", "from": CUSTOMER,
                                   "ts_ms": (NOW - DAY) * 1000, "body": "Can you help me try this?"})
        result = evaluate_thread_eligibility(thread, now_ts=NOW)
        self.assertFalse(result.eligible)
        self.assertEqual(result.reason, "latest_message_from_customer")
        self.assertEqual(result.last_message_id, "customer-2")

    def test_date_header_skew_does_not_reorder_customer_reply(self):
        support_ts = NOW - 5 * DAY
        support_date = format_datetime(datetime.fromtimestamp(support_ts, tz=timezone.utc))
        reply_date = format_datetime(datetime.fromtimestamp(NOW - 6 * DAY, tz=timezone.utc))
        for support_timestamp in ({"date": support_date}, {"internalDate": str(support_ts * 1000)}):
            with self.subTest(support_timestamp=support_timestamp):
                thread = make_thread()
                opening, support = thread["turns"]
                opening["date"] = format_datetime(datetime.fromtimestamp(opening.pop("timestamp"), tz=timezone.utc))
                del support["timestamp"]
                support.update(support_timestamp)
                thread["turns"].append({
                    "id": "customer-reply", "from": CUSTOMER, "body": "The issue still persists.",
                    "headers": {"Date": reply_date},
                })
                result = evaluate_thread_eligibility(thread, now_ts=NOW)
                self.assertFalse(result.eligible)
                self.assertEqual(result.reason, "latest_message_from_customer")
                self.assertEqual(result.last_message_id, "customer-reply")

    def test_ordered_snapshot_still_uses_date_header_for_silence(self):
        thread = make_thread()
        support = thread["turns"][-1]
        timestamp = support.pop("timestamp")
        support["date"] = format_datetime(datetime.fromtimestamp(timestamp, tz=timezone.utc))

        result = evaluate_thread_eligibility(thread, now_ts=NOW)

        self.assertTrue(result.eligible)
        self.assertEqual(result.silence_seconds, 5 * DAY)

    def test_exclusions_are_skipped_without_creating_drafts_or_records(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = FollowupStore(Path(directory.name) / "followups.db")
        creator = Mock()
        scanner = FollowupScanner(store, draft_creator=creator, enabled=True)
        auto_reply = make_thread()
        auto_reply["turns"][0]["payload"] = {
            "headers": [{"name": "Auto-Submitted", "value": "auto-replied"}],
        }
        bounce = {**make_thread(), "subject": "Delivery Status Notification"}
        delivery_report = make_thread()
        delivery_report["turns"][0]["headers"] = {"Content-Type": "message/delivery-status"}
        pending = {**make_thread(), "has_pending_draft": True}
        draft_turn = make_thread()
        draft_turn["turns"].append({"id": "draft-1", "labelIds": ["DRAFT"]})
        mismatched_form = make_thread(f"Email: {CUSTOMER}\nBody: The microphone cuts out.")
        mismatched_form["turns"][0].update({
            "from": "mailer@shopify.com",
            "subject": "New customer message on December 7",
            "payload": {"headers": [{"name": "Reply-To", "value": "other@example.com"}]},
        })
        refund_after_shipment = make_thread(support_body="Your refund has been issued.")
        refund_after_shipment["turns"].insert(1, {
            "role": "support", "timestamp": NOW - 5 * DAY - HOUR / 2,
            "body": "Your replacement was shipped.",
        })
        cases = (
            ("Auto-Submitted", auto_reply, "automated_message"),
            ("bounce subject", bounce, "automated_message"),
            ("bounce content type", delivery_report, "automated_message"),
            ("customer opt-out", make_thread("Please unsubscribe me"), "customer_opt_out"),
            ("email opt-out", make_thread("Please don't email me again"), "customer_opt_out"),
            ("German opt-out", make_thread("Bitte kontaktieren Sie mich nicht mehr"), "customer_opt_out"),
            ("safety", make_thread("The device started smoking."), "safety_risk"),
            ("dispute", make_thread("I will file a chargeback."), "dispute_risk"),
            ("hostility", make_thread("This is the worst service."), "severe_emotion"),
            ("pending draft flag", pending, "pending_draft"),
            ("Gmail draft label", draft_turn, "pending_draft"),
            ("Shopify recipient mismatch", mismatched_form, "form_recipient_mismatch"),
            ("support confirmed refund", make_thread(support_body="Your refund was processed."), "refund_closed"),
            ("customer received refund", make_thread("I received my refund. The issue is resolved!", "Happy to help."),
             "refund_closed"),
            ("refund after replacement shipment", refund_after_shipment, "refund_closed"),
        )
        for case, thread, reason in cases:
            with self.subTest(case=case):
                result = evaluate_thread_eligibility(thread, now_ts=NOW)
                self.assertFalse(result.eligible)
                self.assertEqual(result.reason, reason)
                if reason == "safety_risk":
                    self.assertIn(SAFETY_RISK, result.triage.business_risks)
                if reason == "dispute_risk":
                    self.assertIn(DISPUTE_RISK, result.triage.business_risks)
                if reason == "severe_emotion":
                    self.assertEqual(result.triage.emotion_level, "E3")
                    self.assertNotIn(DISPUTE_RISK, result.triage.business_risks)

        report = scanner.run([thread for _, thread, _ in cases], dry_run=False, now_ts=NOW)
        self.assertEqual(report["skipped"], len(cases))
        self.assertEqual(report["eligible"], 0)
        self.assertEqual(report["drafts_created"], 0)
        self.assertEqual(
            [(result["action"], result["reason"]) for result in report["results"]],
            [("skipped", reason) for _, _, reason in cases],
        )
        creator.assert_not_called()
        self.assertEqual(store.list_records(), [])

    def test_resolves_current_form_recipient_from_trusted_customer_turn(self):
        for sender, body, reply_to in (
            ("no-reply@powerfulform.com", f"Email: {CUSTOMER}\nBody: Help, please.", ""),
            ("mailer@shopify.com", f"Email: {CUSTOMER}\nBody: Help, please.", f"Customer <{CUSTOMER}>"),
            ("mailer@shopify.com", "Body: Help, please.", CUSTOMER),
        ):
            with self.subTest(sender=sender, body=body):
                thread = make_thread(body)
                thread["website_form"] = {"customer_email": "older-customer@example.com"}
                thread["turns"][0].update({
                    "from": sender, "subject": "New customer message on December 7", "reply_to": reply_to,
                })
                result = evaluate_thread_eligibility(thread, now_ts=NOW)
                self.assertTrue(result.eligible)
                self.assertEqual(result.recipient_email, CUSTOMER)

    def test_refund_exclusion_requires_a_confirmation_and_allows_later_replacement(self):
        for customer_body, support_body in (
            ("Could I get a refund?", "We will let you know once your refund has been processed."),
            ("I haven't received my refund.", "Your refund was not processed."),
            ("The microphone cuts out.", "We are looking into it.\n> Your refund was processed."),
            ("I received my refund.", "Your replacement unit was delivered."),
        ):
            with self.subTest(customer_body=customer_body, support_body=support_body):
                result = evaluate_thread_eligibility(make_thread(customer_body, support_body), now_ts=NOW)
                self.assertTrue(result.eligible)

    def test_additional_opt_out_phrases(self):
        for body in (
            "Don’t email me", "Stop writing", "Stop messaging", "keine weiteren E-Mails",
            "Ne me contactez plus", "No me contacte", "Non mi contatti più", "Não me contate",
            "Mail me niet meer", "请不要再联系我", "今後は連絡しないでください", "더 이상 연락하지 마세요",
        ):
            with self.subTest(body=body):
                result = evaluate_thread_eligibility(make_thread(body), now_ts=NOW)
                self.assertFalse(result.eligible)
                self.assertEqual(result.reason, "customer_opt_out")

    def test_stored_opt_out(self):
        with TemporaryDirectory() as directory:
            store = FollowupStore(Path(directory) / "followups.db")
            store.mark_opted_out(f"Test Customer <{CUSTOMER.upper()}>", "Customer request")
            store = FollowupStore(store.path)
            result = evaluate_thread_eligibility(make_thread(), now_ts=NOW, store=store)
            self.assertFalse(result.eligible)
            self.assertEqual(result.reason, "stored_opt_out")
            creator = Mock()
            scanner = FollowupScanner(store, draft_creator=creator, enabled=True)
            report = scanner.run([make_thread()], dry_run=False, now_ts=NOW)
            self.assertEqual(report["skipped"], 1)
            self.assertEqual(report["results"][0]["reason"], "stored_opt_out")
            creator.assert_not_called()
            self.assertEqual(store.list_records(), [])

    def test_missing_eligibility_inputs_are_excluded(self):
        missing_ids = make_thread(thread_id="", support_id="")
        missing_timestamp = make_thread()
        del missing_timestamp["turns"][-1]["timestamp"]
        invalid_recipient = make_thread()
        invalid_recipient["turns"][0]["from"] = ""
        for thread, reason in (
            ({}, "empty_thread"),
            (missing_ids, "missing_thread_or_message_id"),
            (missing_timestamp, "missing_timestamp"),
            (invalid_recipient, "invalid_customer_email"),
        ):
            with self.subTest(reason=reason):
                result = evaluate_thread_eligibility(thread, now_ts=NOW)
                self.assertFalse(result.eligible)
                self.assertEqual(result.reason, reason)

    def test_parse_turn_timestamp_handles_snapshot_and_gmail_dates(self):
        date = format_datetime(datetime.fromtimestamp(NOW, tz=timezone.utc))
        for turn in (
            {"timestamp": NOW},
            {"timestamp": str(NOW * 1000)},
            {"ts_ms": NOW * 1000},
            {"internalDate": str(NOW * 1000)},
            {"ts_ms": True, "internalDate": "nan", "headers": {"Date": date}},
        ):
            with self.subTest(turn=turn):
                self.assertEqual(parse_turn_timestamp(turn), NOW)
        self.assertIsNone(parse_turn_timestamp({"headers": {"Date": "invalid"}}))


class TestFollowupDrafts(unittest.TestCase):
    def test_classifies_all_three_tiers(self):
        for customer_body, support_body, tier in (
            ("The microphone cuts out.", "Please try restarting the device.", TIER_UNCONFIRMED),
            ("The issue is resolved. Thank you!", "Happy to help.", TIER_RESOLVED_CARE),
            ("The replacement works well.", "Happy to help.", TIER_RESOLVED_CARE),
            ("The microphone cuts out.", "Your replacement has been shipped.", TIER_RESOLVED_CARE),
            ("The microphone cuts out.", "Your replacement was delivered.", TIER_RESOLVED_CARE),
            ("The microphone cuts out.", "Your refund was processed.", TIER_UNCONFIRMED),
            ("The microphone cuts out.", "Your tracking number is ABC123.", TIER_UNCONFIRMED),
            ("The microphone cuts out.", "Your replacement tracking number is ABC123.", TIER_RESOLVED_CARE),
            ("The microphone cuts out.", "We'll share the tracking number once it ships.", TIER_UNCONFIRMED),
            ("I love my Ikarao!", "Happy to help.", TIER_HIGH_NPS),
            ("The replacement works great!", "Happy to help.", TIER_HIGH_NPS),
            ("非常满意，用起来太棒了！", "谢谢您的反馈。", TIER_HIGH_NPS),
            ("It works great, but the mic is still broken.", "We are looking into it.", TIER_UNCONFIRMED),
            ("The issue is resolved, but another problem came up.", "Thanks.", TIER_UNCONFIRMED),
            ("I recommend it, but there is still an error, to friends.", "Thanks.", TIER_UNCONFIRMED),
            ("The microphone cuts out.\n> It works great!", "Thanks.", TIER_UNCONFIRMED),
        ):
            with self.subTest(customer_body=customer_body, support_body=support_body):
                turns = make_thread(customer_body, support_body)["turns"]
                self.assertEqual(classify_followup_tier(turns), tier)

    def test_later_customer_complaint_overrides_shipment_confirmation(self):
        turns = make_thread(support_body="Your replacement was shipped.")["turns"]
        turns.extend([
            {"role": "customer", "timestamp": NOW - 4 * DAY, "body": "The replacement never arrived."},
            {"role": "support", "timestamp": NOW - 3 * DAY, "body": "Thank you for letting us know."},
        ])
        self.assertEqual(classify_followup_tier(turns), TIER_UNCONFIRMED)

    def test_all_localized_tiers_pass_compliance(self):
        for lang in ("en", "de", "fr", "es", "it", "nl", "pt", "zh", "ja", "ko"):
            localized_bodies = set()
            for tier in (TIER_UNCONFIRMED, TIER_RESOLVED_CARE, TIER_HIGH_NPS):
                with self.subTest(lang=lang, tier=tier):
                    draft = generate_followup_draft(tier, [], reply_language=lang, customer_name="Taylor")
                    self.assertEqual(draft["language"], lang)
                    greeting, template_body = draft["body"].split("\n\n", 1)
                    self.assertIn("Taylor", greeting)
                    self.assertEqual(template_body, followup_scanner._FOLLOWUP_TEMPLATES[lang][tier])
                    self.assertFalse(draft["body"].rstrip().endswith("Ikarao Support"))
                    self.assertEqual(draft["compliance_warnings"], [])
                    localized_bodies.add(draft["body"])
            self.assertEqual(len(localized_bodies), 3)

    def test_language_detection_uses_customer_text_with_english_fallback(self):
        turns = [
            {"role": "customer", "body": "Hallo, ich habe eine Frage und kann das Gerät nicht einschalten."},
            {"role": "support", "body": "Please try this with the power cable and let us know what happens."},
        ]
        automatic = generate_followup_draft(TIER_UNCONFIRMED, turns)
        self.assertEqual(automatic["language"], "de")
        self.assertIn("Guten Tag", automatic["body"])
        self.assertEqual(generate_followup_draft(TIER_UNCONFIRMED, [])["language"], "en")
        fallback = generate_followup_draft(TIER_UNCONFIRMED, turns, reply_language="unknown")
        self.assertEqual(fallback["language"], "en")


class TestFollowupScanner(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FollowupStore(Path(directory.name) / "followups.db")
        self.creator = Mock(return_value="draft-1")
        self.scanner = FollowupScanner(self.store, draft_creator=self.creator, enabled=True)

    def test_global_kill_switch_runs_no_eligibility_checks(self):
        scanner = FollowupScanner(self.store, draft_creator=self.creator)
        expected = {"enabled": False, "dry_run": False, "scanned": 0, "eligible": 0,
                    "drafts_created": 0, "queued": 0, "skipped": 0, "blocked_compliance": 0, "results": []}
        with patch.object(followup_scanner, "_evaluate", side_effect=AssertionError("disabled")):
            self.assertEqual(scanner.run([make_thread()], dry_run=False, now_ts=NOW), expected)
            self.assertEqual(self.scanner.run([make_thread()], dry_run=False, enabled=False, now_ts=NOW), expected)
        self.creator.assert_not_called()
        self.assertEqual(self.store.list_records(), [])

    def test_dry_run_returns_preview_without_writes(self):
        threads = [make_thread(), make_thread(thread_id="too-recent", support_ts=NOW - DAY)]
        result = self.scanner.run(threads, dry_run=True, now_ts=NOW)
        self.assertEqual(result["scanned"], 2)
        self.assertEqual(result["eligible"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["drafts_created"], 0)
        self.assertEqual(result["queued"], 0)
        preview, skipped = result["results"]
        self.assertEqual(preview["action"], "preview")
        self.assertEqual(preview["tier"], TIER_UNCONFIRMED)
        self.assertEqual(preview["language"], "en")
        self.assertIn("still need a hand", preview["draft_body"])
        self.assertEqual(skipped["reason"], "silence_below_threshold")
        self.creator.assert_not_called()
        self.assertEqual(self.store.list_records(), [])

    def test_unsafe_template_is_blocked_in_preview_and_live_run(self):
        unsafe = "We'll offer you a gift card if you remove your review."
        warnings = ["草稿合规红线：以退款、折扣、礼品、换机或其他利益换取删除或修改评价"]
        with patch.dict(followup_scanner._FOLLOWUP_TEMPLATES["en"], {TIER_UNCONFIRMED: unsafe}):
            preview = self.scanner.run([make_thread()], now_ts=NOW)
            self.assertEqual(self.store.list_records(), [])
            live = self.scanner.run([make_thread()], dry_run=False, now_ts=NOW)
        for report in (preview, live):
            with self.subTest(dry_run=report["dry_run"]):
                self.assertEqual(report["blocked_compliance"], 1)
                self.assertEqual(report["drafts_created"], 0)
                outcome, = report["results"]
                self.assertEqual(outcome["action"], "blocked_compliance")
                self.assertEqual(outcome["compliance_warnings"], warnings)
                self.assertNotIn("draft_body", outcome)
        record, = self.store.list_records()
        self.assertEqual(record["status"], "blocked_compliance")
        self.assertEqual(record["draft_id"], "")
        self.assertEqual(record["metadata"], {"language": "en", "compliance_warnings": warnings})
        self.creator.assert_not_called()

    def test_creates_one_draft_and_persists_idempotency_and_cooldown(self):
        thread = make_thread(support_id="gmail-support-1")
        rfc_message_id = "<support-1@example.com>"
        thread["turns"][-1]["payload"] = {"headers": [{"name": "Message-ID", "value": rfc_message_id}]}
        thread["rfc_message_id"] = "<thread-context@example.com>"
        eligibility = evaluate_thread_eligibility(thread, now_ts=NOW)
        self.assertEqual(eligibility.last_message_id, "gmail-support-1")
        self.assertEqual(eligibility.rfc_message_id, rfc_message_id)

        result = self.scanner.run([thread], dry_run=False, now_ts=NOW)
        self.assertEqual(result["drafts_created"], 1)
        self.assertEqual(result["results"][0]["action"], "draft_created")
        self.assertEqual(result["results"][0]["draft_id"], "draft-1")
        self.creator.assert_called_once_with(
            thread_id=thread["thread_id"], to_email=CUSTOMER, subject=thread["subject"],
            rfc_message_id=rfc_message_id, status_label="AI-Draft-Ready",
            reply_body=generate_followup_draft(TIER_UNCONFIRMED, [], reply_language="en")["body"],
        )
        record, = self.store.list_records()
        self.assertEqual(record["thread_id"], thread["thread_id"])
        self.assertEqual(record["last_message_id"], thread["turns"][-1]["id"])
        self.assertEqual(record["tier"], TIER_UNCONFIRMED)
        self.assertEqual(record["status"], "draft_created")
        self.assertEqual(record["draft_id"], "draft-1")
        self.assertEqual(record["created_at"], NOW)
        self.assertEqual(record["cooldown_until"], NOW + 14 * DAY)

        reopened = FollowupStore(self.store.path)
        scanner = FollowupScanner(reopened, draft_creator=self.creator, enabled=True)
        thread["turns"][-1]["payload"]["headers"][0]["value"] = "<updated-header@example.com>"
        repeat = scanner.run([thread], dry_run=False, now_ts=NOW)
        self.assertEqual(repeat["skipped"], 1)
        self.assertEqual(repeat["results"][0]["reason"], "already_followed_up")
        later = make_thread(support_id="<support-2@example.com>", support_ts=NOW - 5 * DAY + HOUR)
        cooldown = scanner.run([later], dry_run=False, now_ts=NOW + HOUR)
        self.assertEqual(cooldown["skipped"], 1)
        self.assertEqual(cooldown["results"][0]["reason"], "cooldown")
        self.assertEqual(self.creator.call_count, 1)
        self.assertEqual(len(reopened.list_records()), 1)

    def test_draft_reply_id_falls_back_to_thread_context(self):
        thread = make_thread()
        del thread["turns"][-1]["payload"]
        thread["rfc_message_id"] = "<thread-context@example.com>"

        result = self.scanner.run([thread], dry_run=False, now_ts=NOW)

        self.assertEqual(result["drafts_created"], 1)
        self.creator.assert_called_once()
        self.assertEqual(self.creator.call_args.kwargs["rfc_message_id"], thread["rfc_message_id"])

    def test_missing_rfc_message_id_queues_locally(self):
        thread = make_thread()
        del thread["turns"][-1]["payload"]

        result = self.scanner.run([thread], dry_run=False, now_ts=NOW)

        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["drafts_created"], 0)
        self.assertEqual(result["results"][0]["action"], "queued")
        self.creator.assert_not_called()
        record, = self.store.list_records()
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["last_message_id"], "gmail-support-1")
        self.assertEqual(record["draft_id"], "")
        self.assertEqual(record["metadata"]["queue_reason"], "missing_rfc_message_id")
        self.assertEqual(record["metadata"]["recipient_email"], CUSTOMER)
        self.assertIn("still need a hand", record["metadata"]["draft_body"])

    def test_cooldown_expires_but_the_same_message_remains_idempotent(self):
        first = make_thread()
        self.scanner.run([first], dry_run=False, now_ts=NOW)
        expires_at = NOW + 14 * DAY
        newer = make_thread(support_id="<support-2@example.com>", support_ts=expires_at - 6 * DAY)
        before = self.scanner.run([newer], dry_run=False, now_ts=expires_at - 1)
        self.assertEqual(before["results"][0]["reason"], "cooldown")
        self.creator.assert_called_once()

        self.creator.return_value = "draft-2"
        at_expiration = self.scanner.run([first, newer], dry_run=False, now_ts=expires_at)
        self.assertEqual(at_expiration["results"][0]["reason"], "already_followed_up")
        self.assertEqual(at_expiration["results"][1]["action"], "draft_created")
        self.assertEqual(at_expiration["drafts_created"], 1)
        self.assertEqual(self.creator.call_count, 2)
        self.assertEqual([record["draft_id"] for record in self.store.list_records()], ["draft-2", "draft-1"])

    def test_creates_local_queue_entry_with_reviewable_draft(self):
        scanner = FollowupScanner(self.store)
        thread = make_thread()
        report = scanner.run([thread], enabled=True, dry_run=False, now_ts=NOW)
        self.assertEqual(report["queued"], 1)
        self.assertEqual(report["drafts_created"], 0)
        self.assertEqual(report["results"][0]["action"], "queued")
        record, = self.store.list_records()
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["draft_id"], "")
        self.assertEqual(record["metadata"]["recipient_email"], CUSTOMER)
        self.assertEqual(record["metadata"]["subject"], thread["subject"])
        self.assertEqual(record["metadata"]["language"], "en")
        self.assertIn("still need a hand", record["metadata"]["draft_body"])

    def test_draft_not_created_callback_can_retry_the_same_message(self):
        self.creator.side_effect = [DraftNotCreatedError("draft creation did not start"), "draft-1"]
        thread = make_thread()

        first = self.scanner.run([thread], dry_run=False, now_ts=NOW)
        self.assertEqual(first["drafts_created"], 0)
        self.assertEqual(first["results"][0]["action"], "draft_not_created")
        self.assertEqual(first["results"][0]["error"], "DraftNotCreatedError")
        record, = self.store.list_records()
        self.assertEqual(record["status"], "draft_not_created")
        self.assertEqual(record["draft_id"], "")

        retry = self.scanner.run([thread], dry_run=False, now_ts=NOW)
        self.assertEqual(retry["drafts_created"], 1)
        self.assertEqual(retry["results"][0]["action"], "draft_created")
        self.assertEqual(self.creator.call_count, 2)
        record, = self.store.list_records()
        self.assertEqual(record["status"], "draft_created")
        self.assertEqual(record["draft_id"], "draft-1")

    def test_generic_callback_failure_blocks_retry_and_batch_continues(self):
        self.creator.side_effect = [Exception("callback failure"), "draft-2"]
        failed_thread = make_thread()
        threads = [failed_thread, make_thread(thread_id="thread-2")]
        report = self.scanner.run(threads, dry_run=False, now_ts=NOW)
        self.assertEqual(report["drafts_created"], 1)
        self.assertEqual(report["results"][0]["action"], "draft_failed")
        self.assertEqual(report["results"][0]["error"], "Exception")
        records = {row["thread_id"]: row for row in self.store.list_records()}
        self.assertEqual(records["thread-1"]["status"], "draft_failed")
        self.assertEqual(records["thread-1"]["draft_id"], "")
        self.assertEqual(records["thread-2"]["status"], "draft_created")
        repeat = self.scanner.run([failed_thread], dry_run=False, now_ts=NOW)
        self.assertEqual(repeat["drafts_created"], 0)
        self.assertEqual(repeat["results"][0]["action"], "skipped")
        self.assertEqual(repeat["results"][0]["reason"], "already_followed_up")
        self.assertEqual(self.creator.call_count, 2)

    def test_concurrent_scans_claim_only_one_draft(self):
        barrier = Barrier(2, timeout=5)

        def generate_after_both_pass_eligibility(*args, **kwargs):
            barrier.wait()
            return generate_followup_draft(*args, **kwargs)

        with patch.object(followup_scanner, "generate_followup_draft", generate_after_both_pass_eligibility):
            with ThreadPoolExecutor(max_workers=2) as executor:
                runs = [executor.submit(self.scanner.run, [make_thread()], dry_run=False, now_ts=NOW)
                        for _ in range(2)]
                reports = [run.result() for run in runs]
        self.assertCountEqual([report["results"][0]["action"] for report in reports], ["draft_created", "skipped"])
        self.creator.assert_called_once()
        self.assertEqual(len(self.store.list_records()), 1)


class TestFollowupDraftOnlySafety(unittest.TestCase):
    def test_scanner_has_no_send_methods(self):
        methods = inspect.getmembers(FollowupScanner, predicate=callable)
        self.assertEqual([name for name, _ in methods if "send" in name.lower()], [])

    def test_module_does_not_reference_mail_sending_apis(self):
        syntax = ast.parse(inspect.getsource(followup_scanner))
        # Normalize whitespace and discard comments before checking for send references.
        source = ast.unparse(syntax)
        for forbidden in ("send_review_draft", "users().messages().send", "users().drafts().send"):
            with self.subTest(reference=forbidden):
                self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
