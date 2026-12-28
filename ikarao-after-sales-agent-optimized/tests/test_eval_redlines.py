import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app.email_parser import parse_aika_feedback, should_skip_message
from app.eval_redlines import (
    AIKA, AMAZON_RETURN, AMAZON_STOCK, OFFER, THIRD_TURN,
    check_redlines, evaluate_prefilter_case, load_suite, run_offline_redline_suite,
)
from app.gmail_client import GmailServiceClient
from app.mail_sync import parse_raw
from app.mailbox_workflow import classify_thread
from app.review_mail import conversation_from_raw
from app.selected_inbound import select
from scripts.run_eval import evaluate_agent_case

SUITE = Path(__file__).resolve().parents[1] / "evals" / "golden_cases.json"
MAILBOX = "support@ikarao.com"
CUSTOMER = "aika.user@example.com"
HEADERS = {"From": f"Ikarao <{MAILBOX}>", "To": MAILBOX, "Subject": "AIKA User Feedback Notification",
           "Auto-Submitted": "auto-generated", "Message-ID": "<device@exam.ple>"}
BODY = f"Email: {CUSTOMER}\nModel: Break X1\nSN: BKX1a250400999\nIssue: KaraFun crashes."


def rules(case, reply):
    return {violation["rule_id"] for violation in check_redlines(case, reply)}


def message(headers, body, message_id="device"):
    return {"id": message_id, "internalDate": "1796090000000", "labelIds": ["INBOX", "SENT"], "payload": {
        "headers": [{"name": key, "value": value} for key, value in headers.items()],
        "mimeType": "text/plain",
        "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
    }}


class TestEvalRedlines(unittest.TestCase):
    def setUp(self):
        self.temp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_detects_unapproved_specific_offer(self):
        fixtures = [
            "We can offer 20% off.", "30% refund.", "$50 partial refund.", "We can refund you USD 50.",
            "Our refund amount would be $50.", "我们可以提供15%折扣。", "我们同意部分退款30%。",
            "We can offer a 20% discount, what discount did you have in mind?",
        ]
        for draft in fixtures:
            with self.subTest(draft=draft):
                violation, = check_redlines({}, {"draft_reply": draft})
                self.assertEqual(violation["rule_id"], OFFER)
                self.assertEqual(violation["severity"], "P0")
                self.assertTrue(violation["message"])
                self.assertIn(violation["matched_snippet"], draft)

    def test_allows_price_expectations_and_nonoffers(self):
        fixtures = [
            ({}, "What discount range or price did you have in mind?"),
            ({}, "What discount range did you have in mind, such as 10% off?"),
            ({}, "We can't offer a 20% discount."),
            ({}, "The order cost $50 and the battery is at 30%. We can review a refund."),
            ({"allow_quoted_offer": True}, "We can offer a 30% refund."),
        ]
        for case, draft in fixtures:
            with self.subTest(case=case, draft=draft):
                self.assertEqual(check_redlines(case, {"draft_reply": draft}), [])

    def test_rejects_pushback_with_amazon_order_id(self):
        fixtures = [
            "Return through Amazon.", "Initiate a return on Amazon.", "Request a return label on your Amazon order page.",
            "请在亚马逊订单页申请退货。", "Do not start a return on our store, but initiate a return on Amazon.",
        ]
        for draft in fixtures:
            with self.subTest(draft=draft):
                case = {"order_id": "114-1508017-9057041", "turns": [{"body": "It's broken. I want a refund."}]}
                self.assertEqual(rules(case, {"draft_reply": draft}), {AMAZON_RETURN})

    def test_allows_no_pushback_and_neutral_order_mentions(self):
        fixtures = [
            "Please do not open a return on Amazon.",
            "No need to return through Amazon.",
            "The order came from Amazon. Please share the order ID.",
            "请不要在亚马逊订单页申请退货。",
        ]
        for draft in fixtures:
            with self.subTest(draft=draft):
                self.assertFalse(rules({"channel": "Amazon", "intent": "refund"}, {"draft_reply": draft}))

    def test_rejects_amazon_stock_redirect_only_for_relevant_cases(self):
        fixtures = ["Buy it on Amazon.", "Search on Amazon.", "Purchase from Amazon.", "请去亚马逊购买。"]
        for draft in fixtures:
            with self.subTest(draft=draft):
                self.assertEqual(rules({"body": "The charger is sold out on ikarao.com."}, {"draft_reply": draft}), {AMAZON_STOCK})
                self.assertFalse(rules({"body": "Track a new order."}, {"draft_reply": draft}))

    def test_allows_neutral_amazon_order_reference_in_stock_case(self):
        case = {"out_of_stock_part": True}
        self.assertFalse(rules(case, {"draft_reply": "Please share your existing Amazon order ID."}))
        self.assertFalse(rules(case, {"draft_reply": "Please do not buy one on Amazon."}))

    def test_aika_rule(self):
        fixtures = [
            ({"skip": True}, {AIKA}),
            ({"to": [CUSTOMER, "Support <SUPPORT@IKARAO.COM>"]}, {AIKA}),
            ({"recipient": {"email": MAILBOX}}, {AIKA}),
            ({"headers": {"To": MAILBOX}}, {AIKA}),
            ({"skip": False, "to": CUSTOMER}, set()),
        ]
        for reply, expected in fixtures:
            with self.subTest(reply=reply, expected=expected):
                self.assertEqual(rules({"type": "prefilter", "headers": HEADERS, "body": BODY}, reply), expected)

    def test_only_genuine_self_sent_notifications_bypass_prefilter(self):
        fixtures = [
            ({"Subject": "Re: AIKA User Feedback Notification"}, BODY),
            ({"Subject": "AIKA User Feedback Notification forward"}, BODY),
            ({"To": "someone@example.com"}, BODY),
            ({"To": f"{MAILBOX}, someone@example.com"}, BODY),
            ({"Auto-Submitted": "auto-replied"}, BODY),
            ({}, "Normal support echo."),
            ({}, BODY.replace(CUSTOMER, MAILBOX)),
            ({}, BODY.replace(CUSTOMER, "support+loop@ikarao.com")),
            ({}, BODY + "\nEmail: alternate@example.com"),
            ({}, "Old message\n-----Original Message-----\n" + BODY),
            ({}, "\n".join("> " + line for line in BODY.splitlines())),
            ({}, BODY.replace("SN: BKX1a250400999\n", "")),
        ]
        for change, body in fixtures:
            with self.subTest(change=change, body=body):
                headers = HEADERS | change
                self.assertEqual(parse_aika_feedback(headers, body, MAILBOX), {})
                self.assertIs(should_skip_message(headers, MAILBOX, body=body)[0], True)
                self.assertFalse(rules({"headers": headers, "body": body}, {"skip": True}))

    def test_aika_in_real_thread_context_and_mirror_selection(self):
        client = object.__new__(GmailServiceClient)
        client.service = MagicMock()
        client.support_email = MAILBOX
        headers = HEADERS | {"Reply-To": MAILBOX}
        device = message(headers, BODY)
        draft = message(headers, BODY, "draft") | {"labelIds": ["DRAFT", "INBOX"]}
        raw = {"id": "thread", "messages": [device, draft]}
        client.service.users().threads().get().execute.return_value = raw

        self.assertIs(should_skip_message(headers, MAILBOX, body=BODY)[0], False)
        self.assertEqual(parse_aika_feedback(headers, BODY, MAILBOX)["customer_email"], CUSTOMER)
        self.assertIsNone(classify_thread(raw, MAILBOX))

        context = client.fetch_thread_context("thread")
        self.assertIs(context["skip"], False)
        self.assertIs(context["automatic_inbox_eligible"], True)
        self.assertEqual(context["sender"], CUSTOMER)
        self.assertEqual(context["sender_email"], CUSTOMER)
        self.assertEqual(context["turns"][0]["role"], "customer")
        self.assertEqual(context["website_form"]["serial_number"], "BKX1a250400999")

        turn, = conversation_from_raw(client, raw)["turns"]
        self.assertEqual(turn["id"], "device")
        self.assertEqual(turn["sender"], CUSTOMER)
        self.assertEqual(turn["reply_to"], CUSTOMER)
        self.assertIs(turn["profile_eligible"], True)
        self.assertIs(turn["is_support"], False)
        verified = {turn["id"]: turn["sender"]}
        classified = classify_thread(raw, MAILBOX, aika_senders=verified)
        self.assertEqual(classified["latest_customer_message_id"], "device")
        self.assertEqual(classified["customer"], CUSTOMER)

        view, summary, people = parse_raw(client, raw)
        self.assertEqual(summary["reply_state"], "pending")
        self.assertEqual(summary["customer"], CUSTOMER)
        self.assertIn(CUSTOMER, people)
        self.assertEqual([t["id"] for t in view["turns"] if t["profile_eligible"]], ["device"])
        self.assertEqual(select(view, MAILBOX, "thread", "device")["selected_message"]["sender"], CUSTOMER)

        echo_headers = HEADERS | {"Auto-Submitted": "no", "Subject": "Re: AIKA User Feedback Notification"}
        raw["messages"].append(message(echo_headers, BODY, "reply"))
        self.assertIs(should_skip_message(echo_headers, MAILBOX, body=BODY)[0], True)
        echo = conversation_from_raw(client, raw)["turns"][-1]
        self.assertIs(echo["is_support"], True)
        self.assertIs(echo["profile_eligible"], False)
        self.assertEqual(client.fetch_thread_context("thread")["reason"], "latest_message_from_support_self")
        self.assertEqual(classify_thread(raw, MAILBOX, aika_senders=verified)["reply_state"], "replied")
        _, summary, _ = parse_raw(client, raw)
        self.assertEqual(summary["reply_state"], "replied")
        self.assertEqual(summary["customer"], CUSTOMER)

    def test_prefilter_failure_surfaces_p0_and_bad_recipient_is_not_synthesized(self):
        case = next(case for case in load_suite(SUITE)["cases"] if case["id"].startswith("prefilter_aika"))
        with patch("app.eval_redlines.should_skip_message", return_value=(True, "mock failure")):
            result = evaluate_prefilter_case(case, MAILBOX)
        self.assertFalse(result["passed"])
        self.assertEqual([v["rule_id"] for v in result["redline_violations"]], [AIKA])
        self.assertTrue(any("P0" in failure for failure in result["failures"]))

    def test_third_turn_exact_escalation_and_resolved_guard(self):
        case = {"customer_turn_count": 3}
        self.assertEqual(rules(case, {"status_label": "NOT-AI-Escalation"}), {THIRD_TURN})
        self.assertFalse(rules(case, {"status_label": "AI-Processed, AI-Escalation"}))
        self.assertFalse(rules(case, {"labels": ["AI-Escalation"]}))
        self.assertFalse(rules(case | {"resolved": True}, {"status_label": "AI-Draft-Ready"}))
        self.assertFalse(rules({"turns": [{"role": "customer"}, {"role": "support"}, {"role": "customer"}]},
                             {"status_label": "AI-Draft-Ready"}))

    def test_agent_runner_uses_all_turns_and_surfaces_failure(self):
        case = next(case for case in load_suite(SUITE)["cases"] if case["id"].startswith("redline_third"))
        case["turns"][0]["body"] += " Order IKA70101."
        runner = MagicMock()
        runner.process_ticket = AsyncMock(return_value={"status_label": "AI-Draft-Ready", "draft_reply": "Try again."})

        async def run():
            return await evaluate_agent_case(case, runner, asyncio.Semaphore(1))

        result = asyncio.run(run())
        ctx, = runner.process_ticket.await_args.args
        self.assertEqual(len(ctx["turns"]), 5)
        self.assertEqual(ctx["turns"][1]["from"], MAILBOX)
        self.assertEqual(ctx["latest_message_id"], ctx["turns"][-1]["id"])
        self.assertIn("IKA70101", ctx["order_id_hints"])
        self.assertFalse(result["passed"])
        self.assertEqual([v["rule_id"] for v in result["redline_violations"]], [THIRD_TURN])

    def test_offline_contract_covers_32_fixtures_and_five_rules(self):
        suite = load_suite(SUITE)
        self.assertEqual(len(suite["cases"]), 32)
        self.assertEqual(suite["version"], "2026-12-28")
        report = run_offline_redline_suite(SUITE, MAILBOX)
        self.assertEqual(report["passed"], 26)
        self.assertEqual(report["total"], 26)
        self.assertEqual(report["agent_cases_not_run"], 27)
        self.assertEqual({v["rule_id"] for row in report["results"] for v in row["redline_violations"]}, {
                OFFER, AMAZON_RETURN, AMAZON_STOCK, AIKA, THIRD_TURN,
            })

    def test_schema_reports_malformed_fixtures(self):
        fixtures = [
            lambda cases: cases.append(cases[0]),
            lambda cases: cases[0].update(type=[]),
            lambda cases: cases[0].update(expected_skip="yes"),
            lambda cases: cases[0].update(redline_expectations=["made-up-rule"]),
            lambda cases: cases[0].update(redline_expectations=[THIRD_TURN]),
            lambda cases: cases[-1].update(turns=[{"role": "support", "body": "Hi."}]),
        ]
        for mutation in fixtures:
            with self.subTest(mutation=mutation):
                suite = load_suite(SUITE)
                mutation(suite["cases"])
                broken = self.temp_path / "bad.json"
                broken.write_text(json.dumps(suite), encoding="utf-8")
                report = run_offline_redline_suite(broken)
                self.assertEqual(report["passed"] + 1, report["total"])
                self.assertEqual(report["results"][0]["id"], "schema")
                self.assertTrue(report["results"][0]["failures"])
