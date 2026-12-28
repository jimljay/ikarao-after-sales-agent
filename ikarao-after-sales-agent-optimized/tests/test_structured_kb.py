from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import structured_kb
from app.lingxing_client import LingxingClient
from app.structured_kb import kb_status, retrieve_kb


class StructuredKBTests(unittest.TestCase):
    def test_status(self):
        status = kb_status()
        self.assertTrue(status["available"])
        self.assertEqual(status["ready_count"], 43)
        self.assertEqual(status["excluded_count"], 6)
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
        for query in ("社交媒体私信", "left on read", "留机折扣阶梯", "ACTION_SLOT"):
            with self.subTest(query=query):
                result = retrieve_kb(query, top_k=50)
                self.assertIn(result["status"], ("found", "not_found"))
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
            matches = client.search_after_sales_kb("Break X2")["matches"]
            self.assertTrue(matches[0]["source"].startswith("knowledge-base/"))
            self.assertEqual([m["source"] for m in matches[-2:]], ["skills/example.md", "rules/example.md"])
            with patch.object(structured_kb, "retrieve_kb", side_effect=OSError):
                self.assertEqual(client.search_after_sales_kb("Break X2"), {"status": "found", "matches": matches[-2:]})
                self.assertEqual(client.search_after_sales_kb("unmatched")["status"], "not_found")
                self.assertEqual(LingxingClient("", "").search_after_sales_kb("Break X2")["status"], "empty")


if __name__ == "__main__":
    unittest.main()
