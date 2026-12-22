import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_kb_index
import eval_kb_retrieval
import query_kb

REVIEW_IDS = {
    "evidence-social-media-dm-triage-and-handoff",
    "templates-social-media-dm-short-replies",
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
        self.assertEqual(fresh["stats"]["ready_count"], 40)
        self.assertEqual(fresh["stats"]["excluded_count"], 2)
        self.assertIn(("products-cross-source-spec-discrepancies", "ready"),
                      {(c["id"], c["status"]) for c in fresh["cards"]})
        self.assertEqual({c["id"] for c in fresh["excluded_cards"] if c["status"] == "review"},
                         REVIEW_IDS)
        self.assertTrue(REVIEW_IDS.isdisjoint(c["id"] for c in fresh["cards"]))
        self.assertTrue(all(c["status"] == "ready" for c in fresh["cards"]))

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
                    hits = query_kb.search_kb(query, self.index, top_k=42, **{field: value})
                    self.assertEqual(card_id in {r["id"] for r in hits}, value == match)

    def test_review_cards_never_returned(self):
        # Exercise both guards even if a stale index contains forbidden entries.
        card = self.index["cards"][0]
        probes = [
            dict(card, id="review-probe", status="review", body="社交媒体私信 left on read"),
            dict(card, id="templates-social-media-dm-short-replies", body="社交媒体私信 left on read"),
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

    def test_golden_queries(self):
        queries = json.loads(eval_kb_retrieval.DEFAULT_QUERIES.read_text(encoding="utf-8-sig"))
        report = eval_kb_retrieval.evaluate(queries, self.index)
        self.assertEqual(report["total"], 40)
        self.assertEqual(report["leakage"], 0, report["leaks"])
        self.assertGreaterEqual(report["top3_rate"], 0.95, report["misses"])
        self.assertEqual(report["top3_hits"], 40, report["misses"])
