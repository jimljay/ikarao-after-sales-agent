import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import validate_kb
import check_guardrail_rules


class GuardrailTests(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(check_guardrail_rules.main(), 0)

    def test_adjacent_signals(self):
        classify = check_guardrail_rules.build()
        self.assertEqual(classify(["Following up"]), (False, [], "E1"))
        self.assertEqual(classify(["Following up", "Any updates?"]), (False, ["FOLLOW_UP"], "E2"))
        self.assertEqual(classify(["Not on fire but the charger emits smoke"]), (False, ["SAFETY"], "E1"))
        self.assertEqual(classify(["No smoke and not on fire"]), (False, [], "E1"))

    def test_social_dm(self):
        classify = check_guardrail_rules.build()
        for message in ("left on read", "does anyone actually work at support?",
                        "even tried the email and got no reply", "ruining my party"):
            self.assertEqual(classify([message]), (False, [], "E2"), message)
        for message in ("garbage product", "trash product", "terrible service",
                        "I'm terrible. We're not pros haha. This product is terrible."):
            self.assertEqual(classify([message]), (False, [], "E3"), message)
        self.assertEqual(classify(["you can ignore it now since my issue is resolved"]),
                         (False, [], "E1"))
        self.assertEqual(classify(["left on read", "any updates?"]), (False, ["FOLLOW_UP"], "E2"))

    def test_sources(self):
        registry = validate_kb.sources()
        self.assertTrue(registry)
        for key, row in registry.items():
            self.assertIn(row["default_gate_tier"], ("green", "yellow", "red"))
            for field in ("source_id", "category", "name", "trust_level", "location_or_url",
                          "ingest_status", "description"):
                self.assertTrue(row[field].strip(), key)
        for path in ROOT.glob("0[1-6]-*/**/*.md"):
            data = validate_kb.parse(path.read_text(encoding="utf-8-sig"))
            self.assertFalse(set(validate_kb.source_ids(data)) - registry.keys(), path)

    def test_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("scripts", "schema", "05-evidence-and-safety/guardrail-rules"):
                shutil.copytree(ROOT / folder, root / folder)
            (root / "evals").mkdir()
            shutil.copy(ROOT / "evals/emotion_guardrail_cases.json", root / "evals")
            # Avoid recursively invoking this integration test during auto-promotion.
            (root / "tests").mkdir()
            (root / "tests/test_rules.py").write_text(
                "import unittest, runpy\nclass Replay(unittest.TestCase):\n"
                "    def test_replay(self): self.assertEqual(runpy.run_path(" +
                repr(str(root / "scripts/check_guardrail_rules.py")) + ")['main'](), 0)\n")
            inbox = root / "00-inbox"
            domain = root / "01-products"
            domain.mkdir()
            template = validate_kb.parse((ROOT / "05-evidence-and-safety/emotion-and-risk-factor-matrix.md").read_text())
            template.pop("approved_by")
            paths = {}
            for tier in ("green", "yellow", "red"):
                cid = "sample-" + tier
                data = dict(template, id=cid, title=cid, domain=domain.name, status="review",
                            source_id=["official-manuals-pdf"], source_ref=["manual.pdf"], gate_tier=tier)
                paths[tier] = domain / (cid + ".md")
                paths[tier].write_text("---\n" + "".join(k + ": " + json.dumps(v) + "\n"
                                        for k, v in data.items()) + "---\nDimensions")

            def gate(*args):
                subprocess.run([sys.executable, str(root / "scripts/ingest_and_gate.py"), *args],
                               cwd=root, check=True)

            def read(tier):
                return validate_kb.parse(paths[tier].read_text())

            pack = inbox / "CONSOLIDATED_APPROVAL_PACK.md"
            gate("--consolidate")
            self.assertIn("待审批 **3**", pack.read_text())
            self.assertIn("Dimensions", pack.read_text())
            self.assertEqual(read("green")["status"], "review")
            gate("--auto-promote-green")
            self.assertEqual((read("green")["status"], read("green")["approved_by"]), ("ready", "ai_auto_gate"))
            for tier in ("yellow", "red"):
                self.assertEqual(read(tier)["status"], "review")
                note = inbox / "pending-reviews" / paths[tier].name
                self.assertIn(tier, note.read_text())
                gate("--approve", paths[tier].stem, "--reviewer", "fixture")
                self.assertEqual((read(tier)["status"], read(tier)["approved_by"]), ("ready", "human"))
                self.assertFalse(note.exists())
            gate("--archive", "sample-red", "--reason", "obsolete")
            self.assertEqual(read("red")["status"], "archived")
            audit = [json.loads(line) for line in (inbox / "approval_audit.jsonl").read_text().splitlines()]
            self.assertEqual([row["status"] for row in audit], ["ready"] * 3 + ["archived"])
            self.assertEqual(audit[-1]["reason"], "obsolete")

            for tier in ("yellow", "red"):
                data = dict(template, id="batch-" + tier, title="batch-" + tier,
                            domain=domain.name, status="review", gate_tier=tier,
                            source_id=["official-manuals-pdf"], source_ref=["manual.pdf"])
                paths[tier] = domain / ("batch-" + tier + ".md")
                paths[tier].write_text("---\n" + "".join(k + ": " + json.dumps(v) + "\n"
                                       for k, v in data.items()) + "---\n## 核心结论\n- 复核版本")
            gate("--scan")
            gate("--consolidate")
            content = pack.read_text()
            self.assertIn("核心结论", content)
            self.assertIn("复核版本", content)
            self.assertLess(content.index("batch-red"), content.index("🟡 黄灯待审区"))
            for ids in ("batch-red,unknown", "batch-red,batch-red", "batch-red,sample-green"):
                with self.assertRaises(subprocess.CalledProcessError):
                    gate("--approve-ids", ids, "--reviewer", "fixture")
            with self.assertRaises(subprocess.CalledProcessError):
                gate("--approve-ids", "batch-red")
            self.assertEqual(read("red")["status"], "review")
            gate("--approve-ids", "batch-red, batch-yellow", "--reviewer", "batch")
            self.assertIn("待审批 **0**", pack.read_text())
            self.assertNotIn("batch-red", pack.read_text())
            for tier in ("yellow", "red"):
                self.assertEqual((read(tier)["status"], read(tier)["approved_by"]), ("ready", "human"))
                self.assertFalse((inbox / "pending-reviews" / paths[tier].name).exists())
            rows = [json.loads(line) for line in (inbox / "approval_audit.jsonl").read_text().splitlines()]
            self.assertEqual(len(rows), 6)
            self.assertEqual({(r["card_id"], r["reviewer"]) for r in rows[-2:]},
                             {("batch-red", "batch"), ("batch-yellow", "batch")})
