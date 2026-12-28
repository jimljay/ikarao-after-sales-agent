import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from app.hitl_metrics import DAY, evaluate_hitl_edits, normalize_text
from app.review_archive import ReviewArchive
from scripts.evaluate_hitl_edits import render_markdown

STAMP = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()


def event(archive, ident, thread, draft, action, seconds, **data):
    with archive.connection() as db:
        db.execute("INSERT INTO review_events VALUES (?, ?, ?, ?, ?, ?)",
                   (ident, thread, draft, action, STAMP + seconds, json.dumps(data)))


def generated(archive, ident, thread, draft, seconds, text="Please try again.", **data):
    event(archive, ident, thread, draft, "generated", seconds, draft_reply=text, **data)


def sent(archive, ident, thread, draft, seconds, text="Please try again.", **data):
    event(archive, ident, thread, draft, "sent", seconds, body=text, **data)


class TestHitlMetrics(unittest.TestCase):
    def setUp(self):
        self.temp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = ReviewArchive(str(self.temp_path / "history #?%.db"))

    def test_prefers_latest_exact_draft_and_does_not_use_future_or_cross_thread_events(self):
        archive = self.archive
        generated(archive, "older-exact", "t", "d", 1, "Old draft")
        generated(archive, "exact", "t", "d", 2, detected_category="microphone", status_label="AI-Draft-Ready")
        generated(archive, "other-draft", "t", "d2", 3, "Unrelated")
        generated(archive, "other-thread", "x", "d", 3, "Unrelated")
        sent(archive, "sent", "t", "d", 4, "Please try again.  \r\n\r\nBest regards,\r\nIkarao Support Team", actor="casey")
        generated(archive, "late", "t", "d", 5, "Follow-up", parent_message_id="new")
        result = evaluate_hitl_edits(archive.path, now=STAMP + 10 * DAY, min_samples=1)
        row, = result["observations"]
        self.assertEqual(row["generated_event_id"], "exact")
        self.assertEqual(row["pairing"], "exact_draft_id")
        self.assertEqual(row["similarity_ratio"], 1)
        self.assertEqual(row["edit_ratio"], 0)
        self.assertEqual(row["char_delta"], 0)
        self.assertEqual(row["bucket"], "verbatim")
        self.assertEqual(row["followup_source"], "review_event_proxy")
        self.assertEqual(result["by_iso_week"]["2026-W50"]["total_sent"], 1)
        self.assertEqual(result["by_actor"]["casey"]["total_sent"], 1)
        self.assertEqual(result["by_status_label"]["AI-Draft-Ready"]["total_sent"], 1)
        self.assertIs(result["by_category"]["microphone"]["shadow_mode_candidate"], False)

    def test_fallback_and_same_turn_isolation(self):
        archive = self.archive
        generated(archive, "g1", "t", "before-recreation", 1)
        sent(archive, "s1", "t", "recreated", 2)
        sent(archive, "s2", "t", "manual", 3)
        sent(archive, "s3", "t", "before-recreation", 4)
        generated(archive, "g2", "t", "draft", 5, parent_message_id="unrelated-customer-turn")
        sent(archive, "s4", "t", "manual-two", 6, parent_message_id="current-customer-turn")
        generated(archive, "g3", "t", "old-draft", 7)
        sent(archive, "s5", "t", "new-draft", 31 * DAY)
        report = evaluate_hitl_edits(archive.path, now=STAMP + 40 * DAY)
        first, *others = report["observations"]
        self.assertEqual(first["generated_event_id"], "g1")
        self.assertEqual(first["pairing"], "same_thread_since_previous_send")
        self.assertTrue(all(r["bucket"] == "manual_without_ai_draft" for r in others))
        self.assertEqual(report["overall"]["manual_without_ai_draft"], 4)
        self.assertEqual(report["overall"]["verbatim_rate"], 1)
        self.assertEqual(report["overall"]["major_rewrite_rate"], 0)

    def test_same_timestamp_and_cutoff_consider_origin_draft_and_previous_send(self):
        archive = self.archive
        generated(archive, "g1", "t", "one", 0)
        sent(archive, "s1", "t", "another", DAY)
        generated(archive, "g2", "t", "three", 2 * DAY)
        sent(archive, "s2", "t", "three", 2 * DAY)
        sent(archive, "s3", "t", "none", 3 * DAY)
        report = evaluate_hitl_edits(archive.path, days=1, now=STAMP + 3 * DAY)
        self.assertEqual([(row["sent_event_id"], row["generated_event_id"]) for row in report["observations"]], [
                ("s2", "g2"), ("s3", None)
            ])

    def test_bucket_boundaries(self):
        fixtures = [
            ("a" * 20, "a" * 19 + "x", 0.05, "verbatim"),
            ("a" * 20, "a" * 18 + "xx", 0.10, "light_edit"),
            ("a" * 20, "a" * 15 + "x" * 5, 0.25, "light_edit"),
            ("a" * 20, "a" * 14 + "x" * 6, 0.30, "major_rewrite"),
        ]
        for index, (draft, reply, ratio, bucket) in enumerate(fixtures):
            with self.subTest(edit_ratio=ratio):
                thread = f"thread-{index}"
                generated(self.archive, f"g-{index}", thread, "d", 1, draft)
                sent(self.archive, f"s-{index}", thread, "d", 2, reply)
                report = evaluate_hitl_edits(self.archive.path, now=STAMP + 10 * DAY)
                row = next(row for row in report["observations"] if row["sent_event_id"] == f"s-{index}")
                self.assertEqual(row["edit_ratio"], ratio)
                self.assertEqual(row["bucket"], bucket)
                self.assertEqual(row["char_delta"], 0)

    def test_normalization_supports_signature_control_without_removing_prose(self):
        self.assertEqual(normalize_text("Please retry.   \r\n\r\nKind regards,\r\nIkarao Support Team"), "Please retry.")
        self.assertEqual(normalize_text("Please retry.\n--\nAgent footer"), "Please retry.")
        self.assertEqual(normalize_text("Please retry.\nTEAM FOOTER", signature_patterns=(r"(?m)^TEAM FOOTER\Z",)), "Please retry.")
        self.assertTrue(normalize_text("Please retry.\nBest regards,\nRiley", strip_signature=False).endswith("Riley"))
        self.assertEqual(normalize_text("Please contact the Ikarao Support Team."), "Please contact the Ikarao Support Team.")
        self.assertEqual(normalize_text("Line 1  \r\n  Line 2\t\n"), "Line 1\n  Line 2")

    def test_followup_uses_customers_and_events_but_ignores_same_parent_and_out_of_window(self):
        archive = self.archive
        for thread in ("snapshot", "edge", "late", "same", "proxy"):
            generated(archive, f"g-{thread}", thread, "d", 0, parent_message_id="original")
            sent(archive, f"s-{thread}", thread, "d", 1)
        archive.save_thread({"thread_id": "snapshot", "turns": [
            {"role": "support", "received_ms": (STAMP + 2) * 1000},
            {"is_support": True, "received_ms": (STAMP + 3) * 1000},
            {"role": "customer", "received_ms": (STAMP + 1) * 1000},
            {"role": "customer", "profile_eligible": False, "received_ms": (STAMP + 4) * 1000},
            {"role": "customer", "date": "Tue, 8 Dec 2026 12:00:00 +0000"},
        ]})
        generated(archive, "edge-next", "edge", "next", 7 * DAY + 1)
        generated(archive, "late-next", "late", "next", 7 * DAY + 2)
        generated(archive, "regenerated", "same", "next", 3, parent_message_id="original")
        sent(archive, "proxy-next", "proxy", "manual", 4)
        report = evaluate_hitl_edits(archive.path, now=STAMP + 10 * DAY)
        sources = {r["sent_event_id"]: r["followup_source"] for r in report["observations"]}
        self.assertEqual(sources, {"s-edge": "review_event_proxy", "s-late": None, "s-proxy": "review_event_proxy",
                               "proxy-next": None, "s-same": None, "s-snapshot": "customer_turn"})
        self.assertEqual(report["overall"]["followup_within_7d_rate"], 0.5)

    def test_gate_uses_scored_pairs_and_observed_followup_windows(self):
        archive = self.archive
        for i in range(20):
            generated(archive, f"g{i}", f"t{i}", "d", 1, detected_category="charger")
            sent(archive, f"s{i}", f"t{i}", "d", 2)
        sent(archive, "manual-new", "extra", "manual", 9 * DAY)
        fresh = evaluate_hitl_edits(archive.path, now=STAMP + DAY)
        self.assertIs(fresh["by_category"]["charger"]["shadow_mode_candidate"], False)
        self.assertIs(fresh["overall"]["followup_within_7d_rate"], None)
        report = evaluate_hitl_edits(archive.path, now=STAMP + 10 * DAY)
        self.assertIs(report["by_category"]["charger"]["shadow_mode_candidate"], True)
        self.assertEqual(report["overall"]["complete_followup_windows"], 20)
        self.assertTrue(report["overall"]["mean_edit_ratio"] == report["overall"]["median_edit_ratio"] == 0)
        stricter = evaluate_hitl_edits(archive.path, now=STAMP + 10 * DAY, min_samples=21)
        self.assertEqual(stricter["by_category"]["charger"]["gate_reasons"], ["scored_pairs 20 below 21"])
        self.assertIn("| charger | 20 | 20 | 0 | 100.0%", render_markdown(report))

    def test_reads_real_archive_generated_payload_from_wal_without_allowing_writes(self):
        archive = self.archive
        archive.save_generated(
            {"thread_id": "thread", "latest_message_id": "parent", "turns": [{"role": "customer", "id": "parent"}]},
            {"draft_reply": "Answer", "detected_category": "activation", "status_label": "AI-Draft-Ready"},
            "draft",
        )
        archive.event("thread", "draft", "sent", {"body": "Answer", "actor": "sam"})
        real_connect = sqlite3.connect

        def readonly(db_uri, **kwargs):
            self.assertTrue(db_uri.startswith("file:") and db_uri.endswith("?mode=ro"))
            self.assertIn("%23%3F%25", db_uri)
            self.assertEqual(kwargs, {"uri": True, "timeout": 5})
            db = real_connect(db_uri, **kwargs)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("CREATE TABLE forbidden(id TEXT)")
            return db

        with closing(real_connect(archive.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO review_events VALUES ('uncommitted', 'thread', 'd', 'sent', 0, '{}')")
            with patch("app.hitl_metrics.sqlite3.connect", side_effect=readonly):
                report = evaluate_hitl_edits(archive.path)
            self.assertEqual(report["overall"]["verbatim_rate"], 1)
            self.assertEqual(report["overall"]["total_sent"], 1)
            self.assertEqual(report["by_category"]["activation"]["paired_with_ai_draft"], 1)

    def test_missing_empty_invalid_and_legacy_sent_body(self):
        tmp_path = self.temp_path
        archive = self.archive
        self.assertEqual(evaluate_hitl_edits(None)["status"], "no_data")
        report = evaluate_hitl_edits(archive.path)
        self.assertEqual(report["status"], "no_data")
        self.assertEqual(report["overall"]["total_sent"], 0)
        self.assertIn("**no_data**", render_markdown(report))
        with self.assertRaises(FileNotFoundError):
            evaluate_hitl_edits(tmp_path / "absent.db")
        with self.assertRaisesRegex(ValueError, "days"):
            evaluate_hitl_edits(archive.path, days=0)
        generated(archive, "g", "t", "d", 1)
        event(archive, "s", "t", "d", "sent", 2, actor="old")
        report = evaluate_hitl_edits(archive.path, now=STAMP + 10 * DAY)
        self.assertTrue(report["overall"]["paired_with_ai_draft"] == report["overall"]["unscorable_pairs"] == 1)
        self.assertIs(report["overall"]["verbatim_rate"], None)
        self.assertEqual(report["overall"]["manual_without_ai_draft"], 0)

    def test_cli_writes_json_and_markdown_and_never_reuses_consumed_draft(self):
        generated(self.archive, "generated", "thread", "draft", 1, detected_category="charger")
        sent(self.archive, "paired", "thread", "recreated", 2,
             "Please try again.\r\n\r\nKind regards,\r\nIkarao Support Team", actor="agent")
        sent(self.archive, "manual-reused-id", "thread", "draft", 3, "Manual reply.", actor="agent")
        sent(self.archive, "manual-new-id", "thread", "manual", 4, "Another manual reply.", actor="agent")
        json_out = self.temp_path / "report.json"
        md_out = self.temp_path / "report.md"
        cli = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_hitl_edits.py"
        result = subprocess.run(
            [sys.executable, str(cli), "--db", self.archive.path, "--min-samples", "1",
             "--json-out", str(json_out), "--md-out", str(md_out)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "ok")
        self.assertIs(report["strip_signature"], True)
        self.assertEqual(report["overall"]["total_sent"], 3)
        self.assertEqual(report["overall"]["paired_with_ai_draft"], 1)
        self.assertEqual(report["overall"]["manual_without_ai_draft"], 2)
        self.assertEqual(report["overall"]["major_rewrite_rate"], 0)
        self.assertEqual([(row["sent_event_id"], row["generated_event_id"], row["bucket"])
                          for row in report["observations"]], [
            ("paired", "generated", "verbatim"),
            ("manual-reused-id", None, "manual_without_ai_draft"),
            ("manual-new-id", None, "manual_without_ai_draft"),
        ])
        self.assertEqual(md_out.read_text(encoding="utf-8"), result.stdout)
        self.assertIn("| **Overall** | 3 | 1 | 2 | 100.0% |", result.stdout)
        self.assertIn("| charger | 1 | 1 | 0 | 100.0% |", result.stdout)
