from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import structured_kb
from app.agent_runner import _ticket_kb, build_kb_query
from app.lingxing_client import LingxingClient
from app.structured_kb import audit_summary, kb_status, prompt_payload, retrieve_kb

SAFETY = "evidence-and-safety-safety-compliance-and-triage"
HAZARD = "The speaker overheated and the charging cable melted and sparked!"
DENIED = "not overheating and no smoke, just wireless mic won't pair"
TEMPLATES = "06-templates-and-tone"


class KBQueryTests(unittest.TestCase):
    def test_ticket_uses_assessed_safety_even_when_query_suggests_otherwise(self):
        for body, subject, source in (("", "Re: " + HAZARD, "subject_fallback"), (DENIED, "", "body")):
            for active in (True, False):
                with self.subTest(source=source, active=active):
                    payload, audit = _ticket_kb(body, subject, None, active_safety=active)
                    self.assertEqual(audit["query_source"], source)
                    self.assertEqual(payload["status"], "found")
                    self.assertEqual(payload["matches"][0]["id"] == SAFETY, active)
                    self.assertEqual(audit["matched_cards"][0]["id"], payload["matches"][0]["id"])

    def test_short_fault_beats_stale_reply_title(self):
        query, source = build_kb_query("My mic is dead.\n> KaraFun membership", "Re: KaraFun")
        self.assertEqual((query, source), ("My mic is dead.", "body"))
        self.assertEqual(retrieve_kb(query)["matches"][0]["id"], "troubleshooting-microphone-and-audio")

    def test_sparse_or_empty_inquiry_uses_clean_subject(self):
        title = "6 month free KaraFun membership"
        for body in ("", "Sent from my iPhone", "See attached.", "Please help.", "Here is the photo.",
                     "Attached is the requested screenshot of my device for your reference."):
            with self.subTest(body=body):
                query, source = build_kb_query(body, "Fw: Re: Fwd: " + title)
                empty = body in ("", "Sent from my iPhone")
                self.assertEqual(source, "subject_fallback" if empty else "body_plus_subject")
                self.assertEqual(query, title if empty else body + "\n" + title)
                self.assertEqual(retrieve_kb(query)["matches"][0]["id"], "apps-and-services-karafun-6month-membership")

    def test_specific_body_and_generic_subjects(self):
        body = "Can you please tell me how long the battery should last?"
        self.assertEqual(build_kb_query(body, "Re: KaraFun"), (body, "body"))
        for title in ("Ready to Sing? Let's Get Started!", "Your Quick Start Guide", "Welcome to Ikarao",
                      "Thanks for submitting your form", "Quick question", "Information", "Support request"):
            with self.subTest(title=title):
                self.assertEqual(build_kb_query("Help!", "Re: " + title), ("Help!", "body"))
                self.assertEqual(build_kb_query("> old message", title), ("", "body"))


class StructuredKBTests(unittest.TestCase):
    def test_auto_safety_uses_authored_hazards(self):
        from app.turn_priority import hazards

        for query, active in ((HAZARD, True), (DENIED, False), (DENIED + "\n> " + HAZARD, False)):
            with self.subTest(query=query), patch("app.turn_priority.hazards", wraps=hazards) as detect:
                result = retrieve_kb(query)
                detect.assert_called_once()
                self.assertEqual(detect.call_args.args[0], query.splitlines()[0])
                self.assertEqual(result["status"], "found")
                self.assertEqual(result["matches"][0]["id"] == SAFETY, active)
                self.assertEqual(result, retrieve_kb(query, active_safety=active))
                detect.assert_called_once()

    def test_template_metadata_stays_out_of_factual_prompt_and_audit(self):
        result = retrieve_kb("My wireless mic won't pair", top_k=50)
        ref = result["template_reference"]
        self.assertEqual(set(ref), {"id", "domain", "title", "status"})
        self.assertEqual((ref["domain"], ref["status"]), (TEMPLATES, "ready"))
        self.assertTrue(result["matches"])
        self.assertNotIn(TEMPLATES, {hit["domain"] for hit in result["matches"]})
        prompt = prompt_payload(result)
        audit = audit_summary(result, query_source="body", model_used=None)
        self.assertEqual(set(prompt), {"status", "index_digest", "ready_count", "matches"})
        self.assertEqual(set(audit), {"status", "index_digest", "ready_count", "query_source",
                                      "model_used", "matched_cards"})
        self.assertEqual(audit["matched_cards"], [
            {k: hit[k] for k in ("id", "domain", "matched_heading", "score")} for hit in prompt["matches"]])
        legacy = dict(result)
        del legacy["template_reference"]
        self.assertEqual(prompt_payload(legacy), prompt)
        self.assertEqual(audit_summary(legacy, query_source="body", model_used=None), audit)

    def test_active_safety_and_template_isolation_in_stale_index(self):
        index = json.loads(Path(kb_status()["index_path"]).read_text(encoding="utf-8"))
        protected = {c["id"] for c in index["cards"] if c["domain"] == TEMPLATES} | {SAFETY}
        for excluded in (True, False):
            with self.subTest(excluded=excluded), TemporaryDirectory() as tmp:
                stale = dict(index)
                if excluded:
                    stale["excluded_cards"] = index["excluded_cards"] + [{"id": i} for i in protected]
                else:
                    stale["cards"] = [dict(c, status="review") if c["id"] in protected else c
                                      for c in index["cards"]]
                path = Path(tmp) / "kb_index.json"
                path.write_text(json.dumps(stale), encoding="utf-8")
                with patch.dict(os.environ, STRUCTURED_KB_INDEX_PATH=str(path)):
                    result = retrieve_kb(HAZARD, active_safety=True, top_k=50)
                self.assertEqual(result["status"], "found")
                self.assertEqual(result["ready_count"], len(index["cards"]) - len(protected))
                self.assertNotIn("template_reference", result)
                self.assertTrue(protected.isdisjoint(hit["id"] for hit in result["matches"]))

    def test_adapter_rejects_ineligible_template_and_safety_from_search(self):
        index = json.loads(Path(kb_status()["index_path"]).read_text(encoding="utf-8"))
        template = next(c for c in index["cards"] if c["domain"] == TEMPLATES)
        fact = {"id": "products-break-x2", "status": "ready", "snippet": "approved"}
        for status in ("ready", "review"):
            blocked = {SAFETY, template["id"]} if status == "ready" else set()

            def search(*args, **kwargs):
                kwargs["template_reference"].update(template, status=status)
                return [dict(fact, id=SAFETY, status=status), dict(template, status=status), fact]

            with self.subTest(status=status), patch.object(
                    structured_kb, "_snapshot", return_value=(search, (index, blocked, 1))):
                result = retrieve_kb(HAZARD, active_safety=True)
                self.assertEqual(result["matches"], [fact])
                self.assertNotIn("template_reference", result)
                prompt = prompt_payload(result)
                audit = audit_summary(result, query_source="body", model_used=None)
                self.assertEqual([m["id"] for m in prompt["matches"]], [fact["id"]])
                self.assertEqual([m["id"] for m in audit["matched_cards"]], [fact["id"]])

    def test_status(self):
        status = kb_status()
        self.assertTrue(status["available"])
        self.assertEqual(status["ready_count"], 50)
        self.assertEqual(status["excluded_count"], 2)
        self.assertTrue(status["content_digest"])
        self.assertTrue(status["latest_updated_at"])

    def test_source_checkout_prefers_current_index_over_staged_copy(self):
        with TemporaryDirectory() as folder:
            project = Path(folder) / 'app-source'
            canonical = Path(folder) / 'knowledge-base' / 'index'
            staged = project / 'knowledge-base' / 'index'
            for directory in (canonical, staged):
                directory.mkdir(parents=True)
                (directory / 'kb_index.json').write_text('{}')
            with patch.object(structured_kb, 'PROJECT_ROOT', project), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(structured_kb._paths()[0], canonical / 'kb_index.json')

    def test_break_x2_battery(self):
        result = retrieve_kb("Break X2 续航多久", model="Break X2")
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["index_digest"], kb_status()["content_digest"])
        excerpts = {m["id"]: m["snippet"] for m in result["matches"]}
        self.assertIn("products-break-x2", excerpts)
        for minimum in ("≥ 6 小时", "≥ 11 小时", "≥ 20 小时"):
            self.assertIn(minimum, excerpts["products-break-x2"])

    def test_break_x1_karafun_regression_ranks_first(self):
        result = retrieve_kb("Break X1 固件 1.4.37 打开 KaraFun 1.3.17 闪退回主屏幕", model="Break X1")
        self.assertEqual(result["matches"][0]["id"], "apps-known-software-regressions-hotlist")

    def test_hardware_suffix_uses_model_family(self):
        result = retrieve_kb("How long does battery last?", model="Break X2 WBT100")
        self.assertEqual(result["matches"][0]["id"], "products-break-x2")

    def test_tiered_snippets_and_explicit_limit(self):
        rows = [{"status": "ready", "id": str(i), "snippet": "x" * 1500} for i in range(3)]
        with patch.object(structured_kb, "_load_script", return_value=lambda *a, **kw: rows):
            self.assertEqual([len(m["snippet"]) for m in retrieve_kb("x")["matches"]], [1000, 600, 600])
            explicit = retrieve_kb("x", max_snippet_chars=1200)
            self.assertEqual([len(m["snippet"]) for m in explicit["matches"]], [1200] * 3)

    def test_prompt_projection_keeps_verified_urls_and_strips_inline_paths(self):
        result = retrieve_kb("6 month free KaraFun membership")
        first = result["matches"][0]
        first["snippet"] += " [see also](../cards/related.md) and `../private/internal.md`"
        first["extra"] = "not authorized"
        safe = prompt_payload(result)
        self.assertEqual(set(safe["matches"][0]), {"id", "domain", "models", "title", "matched_heading",
                                                    "score", "status", "snippet", "public_urls"})
        self.assertIn("see also", safe["matches"][0]["snippet"])
        self.assertIn("星号 *", safe["matches"][0]["snippet"])
        self.assertTrue(first["public_urls"])
        self.assertEqual(safe["matches"][0]["public_urls"], first["public_urls"])
        self.assertNotRegex(json.dumps(safe), r'"path"|"source_ref"|\.md\b|\.\./|not authorized')
        self.assertIn("path", first)
        self.assertIn("internal.md", first["snippet"])
        self.assertNotIn("../", structured_kb.strip_internal_links("[SN](../revis…"))

    def test_signup_section_has_password_warning_without_requesting_credentials(self):
        first = prompt_payload(retrieve_kb("KaraFun Sign Up stuck"))["matches"][0]
        self.assertTrue(first["matched_heading"].startswith("01.2"))
        self.assertIn("星号 *", first["snippet"])
        self.assertIn("严禁索要客户密码或验证码", first["snippet"])

    def test_audit_omits_free_form_values_and_handles_unavailable(self):
        value = "private@example.test"
        result = {"status": "unavailable", "matches": [], "query": value}
        self.assertEqual(audit_summary(result, query_source=value, model_used=value), {
            "status": "unavailable", "index_digest": "", "ready_count": 0,
            "query_source": None, "model_used": None, "matched_cards": [],
        })

    def test_store_prepaid_returns(self):
        result = retrieve_kb("官网独立站 30 天退货 运费 预付面单")
        self.assertTrue(any(
            m["id"] in {"policies-official-store-30day-return-and-shipping",
                        "policies-and-orders-returns-exchanges-and-refunds"}
            and "FedEx" in m["snippet"] and "预付" in m["snippet"]
            for m in result["matches"]
        ))

    def test_no_review_leakage(self):
        index = json.loads(Path(kb_status()["index_path"]).read_text(encoding="utf-8"))
        excluded = {card["id"] for card in index["excluded_cards"]}
        self.assertEqual(excluded, {"evidence-social-media-dm-triage-and-handoff",
                                    "templates-social-media-dm-short-replies"})
        self.assertTrue(all(card["status"] == "review" for card in index["excluded_cards"]))
        for query in ("社交媒体私信", "left on read", "留机折扣阶梯", "ACTION_SLOT"):
            with self.subTest(query=query):
                result = retrieve_kb(query, top_k=50)
                self.assertIn(result["status"], ("found", "not_found"))
                self.assertNotIn(result.get("template_reference", {}).get("id"), excluded)
                for match in result["matches"]:
                    self.assertEqual(match["status"], "ready")
                    self.assertNotIn(match["id"], excluded)

    def test_filter_even_if_search_returns_excluded_or_review(self):
        index = json.loads(Path(kb_status()["index_path"]).read_text(encoding="utf-8"))
        items = [
            {"id": index["excluded_cards"][0]["id"], "status": "ready", "snippet": "excluded"},
            {"id": "unapproved", "status": "review", "snippet": "review"},
            {"id": "products-break-x2", "status": "ready", "snippet": "approved"},
        ]
        with patch.object(structured_kb, "_load_script", return_value=lambda *a, **kw: items):
            self.assertEqual(retrieve_kb("test")["matches"], [items[-1]])

    def test_snippet_boundaries_and_empty_query(self):
        query = "Break X2 续航多久"
        full = retrieve_kb(query, top_k=1)["matches"][0]["snippet"]
        for limit, expected in ((len(full), full), (8, full[:7] + "…"), (1, "…"), (0, "")):
            with self.subTest(limit=limit):
                result = retrieve_kb(query, top_k=1, max_snippet_chars=limit)
                self.assertEqual(len(result["matches"]), 1)
                self.assertEqual(result["matches"][0]["snippet"], expected)
        self.assertEqual(retrieve_kb("  ")["status"], "not_found")

    def test_secondary_snippet_never_splits_a_url(self):
        url = "https://www.ikarao.com/pages/support"
        text = "x" * 580 + " " + url + " next"
        rows = [{"status": "ready", "id": str(i), "snippet": text, "public_urls": [url]} for i in range(3)]
        with patch.object(structured_kb, "_load_script", return_value=lambda *a, **kw: rows):
            first, second, third = retrieve_kb("test")["matches"]
            self.assertEqual(first["snippet"], text)
            for match in (second, third):
                self.assertEqual(match["snippet"], "x" * 580 + "…")
                self.assertEqual(match["public_urls"], [url])
            for limit in (583, 585, 600, 581 + len(url)):
                short = retrieve_kb("test", max_snippet_chars=limit)["matches"][0]
                self.assertEqual(short["snippet"], "x" * 580 + "…")
            complete = retrieve_kb("test", max_snippet_chars=582 + len(url))["matches"][0]
            self.assertEqual(complete["snippet"], text.split(" next")[0] + "…")

    def test_missing_corrupt_and_repaired_override(self):
        original = Path(kb_status()["index_path"]).read_bytes()
        unavailable = {"status": "unavailable", "index_digest": "", "ready_count": 0, "matches": []}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "index/kb_index.json"
            path.parent.mkdir()
            with patch.dict(os.environ, STRUCTURED_KB_INDEX_PATH=str(path)):
                self.assertFalse(kb_status()["available"])
                self.assertEqual(retrieve_kb("Break X2"), unavailable)
                path.write_bytes(original)
                self.assertEqual(retrieve_kb("Break X2")["status"], "found")
                path.write_bytes(b"{")
                self.assertEqual(retrieve_kb("Break X2"), unavailable)
                path.write_bytes(original)
                self.assertTrue(kb_status()["available"])

    def test_lingxing_structured_without_markdown(self):
        result = LingxingClient("", "").search_after_sales_kb("Break X2 续航")
        self.assertEqual(result["status"], "found")
        self.assertEqual(set(result), {"status", "matches"})
        first = result["matches"][0]
        self.assertEqual(set(first), {"source", "title", "domain", "score", "content"})
        self.assertTrue(first["source"].startswith("knowledge-base/"))
        self.assertIn("(products-break-x2)", first["source"])
        self.assertIn("≥ 6 小时", first["content"])

    def test_lingxing_markdown_order_and_fallback(self):
        with TemporaryDirectory() as tmp:
            skills, rules = Path(tmp) / "skills", Path(tmp) / "rules"
            for root in (skills, rules):
                root.mkdir()
                (root / "example.md").write_text("Break X2", encoding="utf-8")
            client = LingxingClient("", "", skills_dir=skills, rules_dir=rules)
            matches = client.search_after_sales_kb("Break X2", include_internal_paths=True)["matches"]
            self.assertTrue(matches[0]["source"].startswith("knowledge-base/"))
            self.assertEqual([m["source"] for m in matches[-2:]], ["skills/example.md", "rules/example.md"])
            with patch.object(structured_kb, "retrieve_kb", side_effect=OSError):
                self.assertEqual(client.search_after_sales_kb("Break X2", include_internal_paths=True),
                                 {"status": "found", "matches": matches[-2:]})
                self.assertEqual(client.search_after_sales_kb("unmatched")["status"], "not_found")
                self.assertEqual(LingxingClient("", "").search_after_sales_kb("Break X2")["status"], "empty")

    def test_direct_tool_masks_tracking_placeholders_and_sop_sources(self):
        root = structured_kb.PROJECT_ROOT
        client = LingxingClient("", "", skills_dir=root / "skills", rules_dir=root / "rules")
        result = client.search_after_sales_kb("tracking")
        self.assertEqual(result["status"], "found")
        self.assertIn("Local SOP", [row["source"] for row in result["matches"]])
        self.assertNotRegex(json.dumps(result), r"(?i)skills/|rules/|\.(?:md|json|py|ya?ml|toml)\b|TRACKING_NO|trackNos=")
        self.assertLessEqual(len(json.dumps(result)), 8000)

    def test_local_fallback_sanitizes_inline_paths_and_preserves_valid_links(self):
        public = "https://www.ikarao.com/pages/support"
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills"
            root.mkdir()
            (root / "SKILL.md").write_text(
                "tracking [Guide](../guide.md) [Run](scripts/extract.py) examples/thread.json "
                "case_sop.json config/a.yaml settings.yml rules.toml https://www.track123.com/?id=<ID> "
                "https://www.swiship.com/?id=%3CTRACKING_NO%3E " + public, encoding="utf-8")
            client = LingxingClient("", "", skills_dir=root)
            with patch.object(structured_kb, "retrieve_kb", side_effect=OSError):
                result = client.search_after_sales_kb("tracking")
            self.assertEqual(len(result["matches"]), 1)
            row = result["matches"][0]
            self.assertEqual(row["source"], "Local SOP")
            self.assertEqual(row["content"].split(), ["tracking", "Guide", "Run", public])

    def test_tool_budget_includes_urls_metadata_and_markdown(self):
        root = structured_kb.PROJECT_ROOT
        client = LingxingClient("", "", skills_dir=root / "skills", rules_dir=root / "rules")
        for query in ("KaraFun", "6 month free KaraFun membership", "Break X2", "the", ""):
            with self.subTest(query=query):
                result = client.search_after_sales_kb(query)
                self.assertLessEqual(len(json.dumps(result)), 8000)
                self.assertNotRegex(json.dumps(result), r'"path"|"source_ref"')
                cards = [m for m in result["matches"] if "domain" in m]
                self.assertNotIn(".md", json.dumps(cards))
                if "KaraFun" in query:
                    self.assertIn("https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view",
                                  cards[0]["public_urls"])


if __name__ == "__main__":
    unittest.main()
