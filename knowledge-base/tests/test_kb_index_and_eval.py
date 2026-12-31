import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_kb_index
import eval_kb_retrieval
import query_kb
import validate_kb

REVIEW_IDS = {
    "evidence-social-media-dm-triage-and-handoff",
    "templates-social-media-dm-short-replies",
}
PROMOTED_IDS = {
    "policies-keep-unit-discount-and-wrong-item-matrix",
    "evidence-electrical-safety-waiver-and-legacy-channel",
    "apps-account-password-email-error-and-parental-control",
    "templates-action-slot-rendering-contract",
}


class IndexAndRetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = query_kb.load_index()

    def test_index_matches_build(self):
        fresh = build_kb_index.build_index()
        data = json.dumps(fresh, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        self.assertTrue(build_kb_index.DEFAULT_INDEX_PATH.read_bytes() == data.encode("utf-8"),
                        "Stale index. Run build_kb_index.py")
        self.assertEqual(fresh["stats"]["ready_count"], 50)
        self.assertEqual(fresh["stats"]["excluded_count"], 2)
        self.assertIn(("products-cross-source-spec-discrepancies", "ready"),
                      {(c["id"], c["status"]) for c in fresh["cards"]})
        self.assertEqual({c["id"] for c in fresh["excluded_cards"] if c["status"] == "review"},
                         REVIEW_IDS)
        self.assertTrue(REVIEW_IDS.isdisjoint(c["id"] for c in fresh["cards"]))
        self.assertTrue(all(c["status"] == "ready" for c in fresh["cards"]))
        self.assertTrue(all(set(c) == {"id", "status", "path"} for c in fresh["excluded_cards"]))

    def test_human_approval_for_promoted_policies(self):
        cards = {c["id"]: c for c in self.index["cards"]}
        for cid in PROMOTED_IDS:
            with self.subTest(card=cid):
                card = cards[cid]
                data = validate_kb.parse((ROOT / card["path"]).read_text(encoding="utf-8-sig"))
                self.assertEqual(data["approved_by"], "human")
                self.assertEqual(data["updated_at"], "2026-12-31")
                self.assertIn("historical-hitl-dec30-31-95-edits", data["source_id"])
                self.assertNotRegex(card["body"], "待定标|红灯待审")

    def test_pending_review_and_watchlist_are_not_indexed(self):
        data = build_kb_index.DEFAULT_INDEX_PATH.read_text(encoding="utf-8").casefold()
        for marker in (
            "00-inbox/", "pending_rd_confirmation", "E200-303", "community songs",
            "blue icon karafun", "Tone Setting", "Floating Keyboard", "SmartTube Beta",
            "32.38", "唱歌录音保存到 U 盘",
        ):
            with self.subTest(marker=marker):
                self.assertNotIn(marker.casefold(), data)

    def test_filters(self):
        policy = "policies-official-store-30day-return-and-shipping"
        for query, card_id, field, match, mismatch in (
            ("续航", "products-break-x2", "model", "Break X2", "Break X1"),
            ("退货", policy, "channel", "official_site", "amazon"),
            ("退货", policy, "region", "US", "GB"),
            ("退货", policy, "stage", "manual_escalation", "evidence_collection"),
            ("退货", policy, "domain", "04-policies-and-orders", "01-products"),
        ):
            for value in (match, mismatch):
                with self.subTest(field=field, value=value):
                    hits = query_kb.search_kb(query, self.index, top_k=len(self.index["cards"]),
                                              **{field: value})
                    self.assertEqual(card_id in {r["id"] for r in hits}, value == match)

    def test_review_cards_never_returned(self):
        # Exercise both guards even if a stale index contains forbidden entries.
        card = self.index["cards"][0]
        probes = [
            dict(card, id="review-probe", status="review", body="社交媒体私信 left on read"),
            *(dict(card, id=cid, body="社交媒体私信 left on read") for cid in REVIEW_IDS),
        ]
        index = dict(self.index, cards=self.index["cards"] + probes)
        for query in ("社交媒体私信", "left on read"):
            with self.subTest(query=query):
                hits = query_kb.search_kb(query, index, top_k=len(index["cards"]))
                self.assertTrue(REVIEW_IDS.isdisjoint(r["id"] for r in hits))
                self.assertTrue(all(r["status"] == "ready" for r in hits))

    def test_break_x2_battery(self):
        hits = query_kb.search_kb("Break X2 续航多久", self.index, model="Break X2", top_k=3)
        snippets = {r["id"]: r["snippet"] for r in hits}
        self.assertIn("products-break-x2", snippets)
        for standard in ("亮屏续航：≥ 6 小时", "息屏续航：≥ 11 小时", "无线麦克风续航：≥ 20 小时"):
            self.assertIn(standard, snippets["products-break-x2"])

    def test_empty_query_and_zero_limit(self):
        for query in ("", "   "):
            self.assertEqual(query_kb.search_kb(query, self.index), [])
        self.assertEqual(query_kb.search_kb("续航", self.index, top_k=0), [])

    def test_safety_expansion_and_explicit_disarm(self):
        hazard = "The speaker overheated and the charging cable melted and sparked!"
        denied = "not overheating, no smoke, mic won't pair"
        self.assertEqual(query_kb.search_kb(hazard, self.index)[0]["id"], query_kb.SAFETY_CARD)
        self.assertIn("冒烟", query_kb.query_weights(denied))
        disarmed = query_kb.query_weights(denied, expand_safety=False)
        self.assertNotIn("冒烟", disarmed)
        self.assertIn("话筒", disarmed)
        hits = query_kb.search_kb(denied, self.index, active_safety=False)
        self.assertNotEqual(hits[0]["id"], query_kb.SAFETY_CARD)

    def test_active_safety_only_promotes_eligible_cards(self):
        safety = next(c for c in self.index["cards"] if c["id"] == query_kb.SAFETY_CARD)
        query = "My mic won't pair"
        hits = query_kb.search_kb(query, self.index, active_safety=True)
        self.assertEqual(hits[0]["id"], safety["id"])
        for status, excluded in (("review", []), ("ready", [{"id": safety["id"]}])):
            with self.subTest(status=status):
                cards = [dict(c, status=status) if c is safety else c for c in self.index["cards"]]
                index = dict(self.index, cards=cards, excluded_cards=self.index["excluded_cards"] + excluded)
                hits = query_kb.search_kb(query, index, active_safety=True, top_k=50)
                self.assertTrue(hits)
                self.assertNotIn(safety["id"], {r["id"] for r in hits})

    def test_karafun_negative_triggers(self):
        for query in ("Quick Start 链接打不开", "New device how to set up"):
            with self.subTest(query=query):
                hits = query_kb.search_kb(query, self.index, top_k=1)
                self.assertTrue(hits)
                self.assertNotEqual(hits[0]["id"], "apps-and-services-karafun-6month-membership")

    def test_action_slot_templates_schema(self):
        path = ROOT / "schema/action_slot_templates.json"
        contract = json.loads(path.read_text(encoding="utf-8-sig"))
        templates = contract["templates"]
        self.assertCountEqual([t["template_id"] for t in templates], [
            "RETURN_GUIDANCE_AND_LABEL",
            "KEEP_UNIT_DISCOUNT_CHOICE",
            "WRONG_ITEM_RESHIP_REPLACEMENT",
            "MINOR_DEFECT_PARTIAL_REFUND",
            "ELECTRICAL_SAFETY_FAST_TRACK",
        ])
        for template in templates:
            with self.subTest(template_id=template["template_id"]):
                placeholders = set(re.findall(r"\[([A-Z][A-Z0-9_]*)\]", template["en_template"]))
                self.assertCountEqual([slot["name"] for slot in template["slots"]], placeholders)
        self.assertEqual(len(contract["global_pre_send_lint_rules"]), 6)

    def test_karafun_crash_does_not_rank_display_damage_first(self):
        queries = json.loads(eval_kb_retrieval.DEFAULT_QUERIES.read_text(encoding="utf-8-sig"))
        case = next(q for q in queries if q["query_id"] == "KB-046")
        hits = query_kb.search_kb(case["question"], self.index, model=case["model_context"], top_k=1)
        self.assertTrue(hits)
        self.assertNotEqual(hits[0]["id"], "troubleshooting-display-and-hardware-damage")

    def test_golden_queries(self):
        queries = json.loads(eval_kb_retrieval.DEFAULT_QUERIES.read_text(encoding="utf-8-sig"))
        report = eval_kb_retrieval.evaluate(queries, self.index)
        self.assertEqual(report["total"], 57)
        self.assertEqual(report["leakage"], 0, report["leaks"])
        self.assertGreaterEqual(report["top3_rate"], 0.95, report["misses"])
        self.assertEqual(report["top3_hits"], 57, report["misses"])
        self.assertEqual(report["fact_hits"], 6, report["fact_misses"])

    def test_hitl_diagnostics_and_approval_boundaries(self):
        hotlist = "apps-known-software-regressions-hotlist"
        electrical = "evidence-electrical-safety-waiver-and-legacy-channel"
        for question, model, expected, facts in (
            ("Stingray Karaoke crashes on launch", "Shell S2", hotlist,
             ("已付费订阅", "SN", "系统版本", "应用版本", "短视频", "技术团队")),
            ("HDMI drops out while playing Apple Music on firmware 0.4.69", "Break X2", hotlist,
             ("暂停画面稳定", "SN", "固件版本", "HDMI 连接详情", "不支持固件降级回退")),
            ("One mic shuts off after a few seconds but my tablet shows full battery.", "Shell S3",
             "troubleshooting-microphone-and-audio", ("清洁", "跳过换槽", "实际充电", "SN", "短视频")),
            ("YouTube keeps buffering on Wi-Fi", "Shell S2",
             "troubleshooting-wifi-youtube-mic-field-fixes",
             ("其他应用", "2.4 GHz", "5 GHz", "距离路由器", "手机热点", "最新版 YouTube App")),
            ("discount to keep the unit", "ALL", "policies-keep-unit-discount-and-wrong-item-matrix",
             ("人工议价审批", "严禁自报任何退款或折扣比例、金额")),
            ("电气安全事故，充电线熔化冒火花，二手拍卖商", "Break X2", electrical,
             ("立即停用", "严禁要求客户靠近、触碰、拔电", "暂停退运")),
            ("危险解除且获批，FedEx 退运交寄点和手写纸条", "Break X2", electrical,
             ("安全负责人已确认危险解除", "人工已批准", "继续暂停退运", "手写纸条", "FedEx 交寄点")),
        ):
            with self.subTest(question=question):
                first = query_kb.search_kb(question, self.index, model=model)[0]
                self.assertEqual(first["id"], expected)
                for fact in facts:
                    self.assertIn(fact, first["snippet"])


class BilingualRetrievalTests(unittest.TestCase):
    KARAFUN = "apps-and-services-karafun-6month-membership"
    TUTORIAL = "https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view"

    @classmethod
    def setUpClass(cls):
        cls.index = query_kb.load_index()
        cls.cases = json.loads(eval_kb_retrieval.BILINGUAL_QUERIES.read_text(encoding="utf-8"))
        cls.golden = {q["query_id"]: q for q in json.loads(
            eval_kb_retrieval.DEFAULT_QUERIES.read_text(encoding="utf-8-sig"))}

    def test_spotify_retention_alongside_christmas_ota_and_apk_exclusion(self):
        case = self.golden["KB-057"]
        for question in (case["question"], "I downloaded Spotify but there are no lyrics. Can I return it?"):
            with self.subTest(question=question):
                hits = query_kb.search_kb(question, self.index, model=case["model_context"], top_k=3)
                snippets = {hit["id"]: hit["snippet"] for hit in hits}
                for fact in ("授权的歌词", "只传音频", "内置 KaraFun", "Music / Music Library",
                             "预装官方 Spotify", "不以测试作为退货前提"):
                    self.assertIn(fact, snippets["apps-streaming-and-ota-communication"])
        hits = query_kb.search_kb("I want to sideload a Spotify APK from USB.", self.index,
                                  model="Shell S3", top_k=50)
        self.assertNotIn("apps-usb-apk-sideload-and-app-install", {hit["id"] for hit in hits})
        self.assertIn("严禁手动安装第三方 Spotify APK", hits[0]["snippet"])

    def test_factual_queries_collect_only_template_metadata(self):
        for query in ("My wireless mic won't pair", "我的无线麦克风无法配对"):
            with self.subTest(query=query):
                ref = {}
                hits = query_kb.search_kb(query, self.index, top_k=50, template_reference=ref)
                self.assertTrue(hits)
                self.assertNotIn(query_kb.TEMPLATES, {hit["domain"] for hit in hits})
                template = next(c for c in self.index["cards"] if c["id"] == ref["id"])
                self.assertEqual(ref, {k: template[k] for k in ("id", "domain", "title", "status")})
                self.assertEqual((ref["domain"], ref["status"]), (query_kb.TEMPLATES, "ready"))

    def test_template_reference_is_current_and_eligible(self):
        query = "My wireless mic won't pair"
        ref = {}
        query_kb.search_kb(query, self.index, template_reference=ref)
        template = next(c for c in self.index["cards"] if c["id"] == ref["id"])
        for status, excluded in (("review", []), ("ready", [{"id": template["id"]}])):
            with self.subTest(status=status):
                query_kb.search_kb(query, self.index, template_reference=ref)
                self.assertTrue(ref)
                index = dict(cards=[dict(template, status=status)], excluded_cards=excluded)
                self.assertEqual(query_kb.search_kb(query, index, template_reference=ref), [])
                self.assertEqual(ref, {})

    def test_explicit_templates_are_url_free(self):
        case = self.golden["KB-017"]
        for query, domain in ((case["question"], None),
                              ("How should I phrase a reply about a faulty microphone?", None),
                              ("My wireless mic won't pair", query_kb.TEMPLATES)):
            with self.subTest(query=query):
                ref = {}
                hits = query_kb.search_kb(query, self.index, domain=domain, template_reference=ref)
                templates = [r for r in hits if r["domain"] == query_kb.TEMPLATES]
                self.assertTrue(templates)
                self.assertEqual(ref, {})
                if domain:
                    self.assertEqual(hits, templates)
                for hit in templates:
                    self.assertEqual(hit["public_urls"], [])
                    self.assertNotRegex(hit["snippet"], r"(?i)https?://")
        # Force a real, otherwise approved URL into the selected section.
        template = next(c for c in self.index["cards"] if c["id"] == case["expected_card_id"])
        section = {"heading": "Reply", "content": f"Guide {self.TUTORIAL}"}
        index = dict(cards=[dict(template, sections=[section])])
        hit = query_kb.search_kb(case["question"], index)[0]
        self.assertIn("Guide", hit["snippet"])
        self.assertNotIn("https", hit["snippet"])
        self.assertEqual(hit["public_urls"], [])

    def test_template_cap_backfills_in_score_order(self):
        query = "english template reply SN order firmware microphone"
        domain = "06-templates-and-tone"
        templates = query_kb.search_kb(query, self.index, domain=domain)
        self.assertGreater(len(templates), 1)
        self.assertTrue(all(r["domain"] == domain for r in templates))
        # Reconstruct the uncapped fact ranking from individual domains.
        facts = [r for d in build_kb_index.DOMAINS if d != domain
                 for r in query_kb.search_kb(query, self.index, domain=d)]
        expected = sorted(facts + templates[:1], key=lambda r: (-r["score"], r["id"]))
        for k in (1, 3, 5):
            hits = query_kb.search_kb(query, self.index, top_k=k)
            self.assertEqual(len(hits), k)
            self.assertEqual(sum(r["domain"] == domain for r in hits), 1)
            self.assertEqual(hits, expected[:k])
        for key in ("KB-017", "KB-018"):
            case = self.golden[key]
            hits = query_kb.search_kb(case["question"], self.index,
                                      model=case["model_context"], top_k=3)
            self.assertIn(case["expected_card_id"], [r["id"] for r in hits])

    def test_model_revision_filter(self):
        query = "How long does the battery last on my Break X2 with the screen on and off?"
        canonical = query_kb.search_kb(query, self.index, model="Break X2")
        self.assertEqual(canonical[0]["id"], "products-break-x2")
        for revision in ("Break X2 WBT100", "Break X2 WBT1030b", "BKX2d", "X2 D"):
            with self.subTest(model=revision):
                self.assertEqual(query_kb.model_name(revision), "break x2")
                self.assertEqual(query_kb.search_kb(query, self.index, model=revision), canonical)
        self.assertEqual(query_kb.model_name("Shell S1 Rev A"), "shell s1")
        for other in ("Break X1 WBT100", "X20", "Shell S1 Rev A"):
            hits = query_kb.search_kb(query, self.index, model=other, top_k=50)
            self.assertNotIn("products-break-x2", {r["id"] for r in hits})

    def test_language_boost_stopwords_and_negation(self):
        for text in ("microphone", "I’m using my microphone", "café microphone"):
            weights = query_kb.query_weights(query_kb.normalize(text))
            self.assertEqual(weights["话筒"], 0.7)
        self.assertEqual(query_kb.query_weights("我的 microphone")["话筒"], 0.28)
        self.assertFalse(query_kb.query_weights("hi please just still trying very really thanks"))
        for symptom, term in (("not charging", "不充"), ("won’t turn on", "开机"),
                              ("no sound", "无声"), ("no light", "无灯"),
                              ("doesn't work", "失效"), ("won't load", "加载")):
            with self.subTest(symptom=symptom):
                self.assertEqual(query_kb.query_weights(query_kb.normalize(symptom))[term], 1.0)

    def test_optional_trigger_schema_and_index(self):
        schema = json.loads((ROOT / "schema/card.schema.json").read_text(encoding="utf-8"))
        for field in ("aliases_en", "negative_triggers"):
            self.assertNotIn(field, schema["required"])
            rule = schema["properties"][field]
            self.assertTrue(validate_kb.valid(["one mic no sound"], rule))
            for invalid in ("text", [], [" "], [42], ["same", "same"]):
                self.assertFalse(validate_kb.valid(invalid, rule))
        cards = self.index["cards"]
        self.assertGreaterEqual(sum(bool(c.get("aliases_en")) for c in cards), 15)
        card = next(c for c in cards if c["id"] == self.KARAFUN)
        self.assertIn("karafun sign up stuck", card["aliases_en"])
        self.assertIn("free return label", card["negative_triggers"])

    def test_alias_only_match_is_bounded_and_blockable(self):
        # No query words occur in the legacy fields of this card.
        card = dict(self.index["cards"][0], aliases_en=["violet canoe"])
        index = dict(self.index, cards=[card])
        hit = query_kb.search_kb("violet canoe", index)[0]
        self.assertGreater(hit["score"], query_kb.search_kb("canoe violet", index)[0]["score"])
        card["aliases_en"].append("canoe violet")
        self.assertEqual(query_kb.search_kb("violet canoe", index)[0]["score"], hit["score"])
        self.assertEqual(query_kb.search_kb("violet", index), [])
        card["negative_triggers"] = ["violet canoe"]
        self.assertEqual(query_kb.search_kb("violet canoe", index), [])
        del card["aliases_en"], card["negative_triggers"]
        self.assertEqual(query_kb.search_kb("violet canoe", index), [])

    def test_negative_trigger_excludes_even_a_strong_bm25_hit(self):
        for question in ("KaraFun crashes", "KaraFun keeps crashing", "KARAFUN keeps crashing!"):
            with self.subTest(question=question):
                hits = query_kb.search_kb(question, self.index, top_k=50)
                self.assertEqual(hits[0]["id"], "apps-known-software-regressions-hotlist")
                self.assertNotIn(self.KARAFUN, [hit["id"] for hit in hits])
        self.assertEqual(query_kb.search_kb("KaraFun membership", self.index)[0]["id"], self.KARAFUN)

    def test_registration_selects_warranty_guidance_even_for_alias_only_hit(self):
        for question in ("How do I register my device?", "warranty registration"):
            with self.subTest(question=question):
                hit = query_kb.search_kb(question, self.index)[0]
                self.assertEqual(hit["id"], "policies-and-orders-warranty-and-channel-backstop")
                self.assertTrue(hit["matched_heading"].startswith("06.1"))
                self.assertIn("登记回执", hit["snippet"])
                self.assertFalse(hit["snippet"].startswith("覆盖"))
        card = {"title": "Test", "summary": "", "sections": [
            {"heading": "", "content": "Intro"},
            {"heading": "Scope", "content": "覆盖 case_sop.json 场景 06.1、06.2。"},
            {"heading": "Guidance", "content": "Check registration."}]}
        self.assertEqual(query_kb.best_excerpt(card, {})[0], "Guidance")

    def test_late_table_hit_keeps_its_own_header_and_complete_rows(self):
        header = "| Model | Fix |\n| --- | --- |\n"
        rows = "| X1 | none |\n" * 14 + "| X2 | target |\n" + "| S3 | none |\n" * 14
        for intro in ("", "| Old | Data |\n| --- | --- |\n| A | B |\n\n"):
            with self.subTest(intro=intro):
                card = {"title": "Test", "summary": "", "sections": [
                    {"heading": "Steps", "content": intro + header + rows}]}
                heading, snippet, _ = query_kb.best_excerpt(card, {"target": 1}, 64)
                self.assertEqual(heading, "Steps")
                self.assertLessEqual(len(snippet), 64)
                self.assertTrue(snippet.startswith(header), snippet)
                self.assertIn("| X2 | target |", snippet)
                for row in snippet[len(header):].strip("…").splitlines():
                    self.assertIn(row, rows.splitlines())

    def test_excerpt_snaps_to_complete_lines_and_paragraphs(self):
        lines = ["Before this line."] * 10 + ["Find target here."] + ["After this line."] * 8
        for sep in ("\n", "\n\n"):
            with self.subTest(sep=sep):
                snippet = query_kb._section_window(sep.join(lines), {"target": 1}, 64)
                self.assertIn("Find target here.", snippet)
                self.assertLessEqual(len(snippet), 64)
                self.assertTrue(snippet.startswith("…") and snippet.endswith("…"))
                for line in snippet.strip("…").split(sep):
                    self.assertIn(line, lines)

    def test_window_tight_limits_and_trailing_newline(self):
        window = query_kb._section_window
        for limit, expected in ((-1, ""), (0, ""), (1, "…"), (3, "ab…"), (4, "abc\n")):
            self.assertEqual(window("abc\n", {}, limit), expected)
        self.assertEqual(window("", {}, 64), "")
        for padding in range(64, 96):
            text = "x" * padding + "\ntarget\n"
            snippet = window(text, {"target": 1}, 64)
            self.assertLessEqual(len(snippet), 64)
            self.assertIn("target", snippet)

    def test_window_never_splits_url_at_either_edge(self):
        url = self.TUTORIAL + "z" * 64
        for text in (url, url + "\ntarget", "target\n" + url, "old\n" * 40 + url + "\ntarget"):
            for limit in (1, 5, 12, 63, 64, 80, len(url), len(text)):
                with self.subTest(limit=limit, length=len(text)):
                    snippet = query_kb._section_window(text, {"target": 1}, limit)
                    self.assertLessEqual(len(snippet), limit)
                    self.assertIn(snippet.replace(url, "").strip("…"), text.replace(url, ""))
                    if "target" in text and limit >= 64:
                        self.assertIn("target", snippet)

    def test_section_public_urls_and_scoring_text(self):
        support = "https://www.ikarao.com/pages/support"
        content = (f"[Guide]({self.TUTORIAL})\n\n[Details](../internal-only.md#notes) "
                   f"[Policy](../schema/rules.json) {support} {self.TUTORIAL}\n"
                   "https://www.track123.com/track?trackNos=<TRACKING_NO> "
                   "https://www.swiship.com/track?id=%3CTRACKING_NO%3E "
                   "http://www.ikarao.com/unsafe https://www.ikarao.com.fake.test/page "
                   "https://www.ikarao.com@fake.test/page https://localhost/private "
                   "https://www.ikarao.com/internal.md ../more.md")
        card = {"title": "Test", "summary": "", "sections": [
            {"heading": "Other", "content": "https://www.ikarao.com/pages/support-faqs"},
            {"heading": "Help", "content": content}]}
        heading, snippet, urls = query_kb.best_excerpt(card, {"guide": 1})
        self.assertEqual(heading, "Help")
        self.assertEqual(urls, [self.TUTORIAL, support])
        self.assertIn("\n\nDetails Policy", snippet)
        self.assertIn(self.TUTORIAL, snippet)
        self.assertNotRegex(snippet, r"(?i)\.md|\.json|tracking_no|fake\.test|localhost|http://")
        self.assertEqual(query_kb.plain(content), "Guide Details Policy")
        _, short, all_urls = query_kb.best_excerpt(card, {"guide": 1}, max_chars=24)
        self.assertLessEqual(len(short), 24)
        self.assertNotIn("https:", short)
        self.assertEqual(all_urls, urls)

    def test_all_ready_sections_have_clean_display_fields(self):
        for card in self.index["cards"]:
            for section in card["sections"]:
                snippet, urls = query_kb.display_section(section["content"])
                self.assertNotRegex(snippet, r"(?i)\.md\b", card["id"])
                self.assertEqual(len(urls), len(set(urls)))
                for url in urls:
                    self.assertTrue(url.startswith("https://"))
                    self.assertNotRegex(url, r"(?i)\.md\b|[<>]|TRACKING_NO")
                    self.assertIn(url, snippet)

    def test_kb039_and_signup_have_distinct_guidance(self):
        case = self.golden["KB-039"]
        hit = query_kb.search_kb(case["question"], self.index, model=case["model_context"])[0]
        self.assertEqual(hit["id"], self.KARAFUN)
        self.assertTrue(hit["matched_heading"].startswith("01.1"))
        for fact in ("从未注册 KaraFun 的全新邮箱", "从未兑换该权益的设备 SN",
                     "注册密码避免使用星号 *", self.TUTORIAL):
            self.assertIn(fact, hit["snippet"])
        self.assertEqual(hit["public_urls"], [self.TUTORIAL])
        stuck = query_kb.search_kb("KaraFun Sign Up stuck", self.index)[0]
        self.assertEqual(stuck["id"], self.KARAFUN)
        self.assertTrue(stuck["matched_heading"].startswith("01.2"))
        self.assertIn("去掉 * 后重试注册", stuck["snippet"])
        self.assertIn("严禁索要客户密码或验证码", stuck["snippet"])
        self.assertEqual(stuck["public_urls"], [])

    def test_spotify_preinstalled_entry_and_apk_recovery(self):
        for query in ("Where is Spotify?", "How do I install Spotify?", "Music Library"):
            with self.subTest(query=query):
                hit = query_kb.search_kb(query, self.index, model="Break X2", top_k=1)[0]
                self.assertEqual(hit["id"], "apps-streaming-and-ota-communication")
                self.assertEqual(hit["matched_heading"], "Spotify 预装入口与禁装第三方 APK")
                for fact in ("已预装 Spotify", "Music / Music Library", "严禁手动安装第三方 Spotify APK",
                             "先卸载手动安装的第三方包"):
                    self.assertIn(fact, hit["snippet"])

    def test_two_speakers_with_and_without_tws(self):
        for query, model in (("TWS pairing", "Shell S3"), ("pair two Break X1", "Break X1"),
                             ("connect two speakers", None), ("How do I pair two Ikarao speakers together?", None)):
            with self.subTest(query=query):
                hit = query_kb.search_kb(query, self.index, model=model, top_k=1)[0]
                self.assertEqual(hit["id"], "troubleshooting-home-theater-and-buying-setup")
                self.assertEqual(hit["matched_heading"], "TWS 双机无线串联支持边界")
                for fact in ("不支持 TWS 双机无线串联配对", "严禁承诺", "3.5 mm AUX OUT",
                             "Break X1/X2、Shell S1/S2 连接 AUX OUT 时，机身内置扬声器会自动静音",
                             "其余机型未核实前，不承诺主机与外接音箱同时出声"):
                    self.assertIn(fact, hit["snippet"])

    def test_negative_traps(self):
        traps = [q for q in self.cases if "forbidden_top1" in q]
        self.assertGreaterEqual(len(traps), 5)
        for case in traps:
            with self.subTest(query=case["question"]):
                self.assertEqual(case["forbidden_top1"], self.KARAFUN)
                hits = query_kb.search_kb(case["question"], self.index, top_k=1)
                self.assertTrue(hits)
                self.assertNotEqual(hits[0]["id"], self.KARAFUN)

    def test_bilingual_suite(self):
        self.assertEqual(len({q["query_id"] for q in self.cases}), len(self.cases))
        english = [q for q in self.cases if q["query_id"].startswith("EN-")]
        self.assertGreaterEqual(len(english), 22)
        kb039 = next(q for q in self.cases if q["query_id"] == "KB-039")
        self.assertEqual(kb039["question"], self.golden["KB-039"]["question"])
        self.assertIn(self.TUTORIAL, kb039["expected_public_urls"])
        report = eval_kb_retrieval.evaluate(self.cases, self.index)
        self.assertEqual(report["total"], len(english) + 1)
        self.assertEqual(report["top3_hits"], report["total"], report["misses"])
        self.assertEqual(report["fact_hits"], report["total"], report["fact_misses"])
        self.assertGreaterEqual(report["negative_total"], 5)
        self.assertEqual(report["negative_hits"], report["negative_total"], report["negative_misses"])
        self.assertEqual(report["leakage"], 0, report["leaks"])

    def test_eval_rejects_missing_facts_wrong_card_and_lower_rank_leaks(self):
        case = {"query_id": "probe", "question": "test", "expected_card_id": "expected",
                "must_include_in_snippet": ["required"], "expected_public_urls": [self.TUTORIAL]}
        hit = dict(id="expected", status="ready", snippet="required", public_urls=[self.TUTORIAL])
        other = dict(hit, id="other")
        for results in ([other, dict(hit, snippet="")], [other, dict(hit, public_urls=[])],
                        [other, dict(other, id="second"), dict(other, id="third"), hit]):
            with patch.object(query_kb, "search_kb", return_value=results):
                report = eval_kb_retrieval.evaluate([case], self.index)
                self.assertEqual(report["fact_total"], 1)
                self.assertEqual(report["fact_hits"], 0)
        for bad in (dict(other, snippet="../notes.MD#start"),
                    dict(other, public_urls=["https://www.ikarao.com/notes%2Emd"]),
                    dict(other, public_urls=["https://localhost/file"])):
            with patch.object(query_kb, "search_kb", return_value=[hit, other, other, bad]):
                report = eval_kb_retrieval.evaluate([case], self.index)
                self.assertEqual(report["leakage"], 1)
                self.assertEqual(report["fact_hits"], 1)

    def test_eval_rejects_empty_or_forbidden_top1(self):
        case = {"query_id": "trap", "question": "test", "forbidden_top1": self.KARAFUN}
        for results in ([], [dict(id=self.KARAFUN, status="ready", snippet="", public_urls=[])]):
            with patch.object(query_kb, "search_kb", return_value=results):
                report = eval_kb_retrieval.evaluate([case], self.index)
                self.assertEqual(report["negative_hits"], 0)
                self.assertEqual(report["negative_total"], 1)
                self.assertEqual(report["total"], 0)
