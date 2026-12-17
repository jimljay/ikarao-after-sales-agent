import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from validate_kb import parse

CARDS = sorted(ROOT.glob("0[1-6]-*/**/*.md"))


def run_script(name, *args, root=ROOT):
    return subprocess.run([sys.executable, root / "scripts" / name, *args],
                          cwd=root, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)


class KnowledgeBaseTests(unittest.TestCase):
    def test_validate_library(self):
        result = run_script("validate_kb.py")
        self.assertEqual(result.returncode, 0, result.stdout)
        baseline = {
            'apps-and-services-karafun-6month-membership',
            'evidence-and-safety-evidence-intake-and-5-shooting-rules',
            'evidence-and-safety-safety-compliance-and-triage',
            'policies-and-orders-orders-shipping-and-missing-parts',
            'policies-and-orders-returns-exchanges-and-refunds',
            'policies-and-orders-warranty-and-channel-backstop',
            'products-break-x1',
            'products-break-x2',
            'products-manuals-and-video-tutorials',
            'products-micbox-pro-and-spare-parts',
            'products-sense-500',
            'products-shell-s1',
            'products-shell-s2',
            'products-shell-s3',
            'products-sn-and-hardware-revisions',
            'products-sparkle-k1',
            'templates-and-tone-brand-voice-and-english-templates',
            'templates-and-tone-multilingual-10lang-fixed-replies',
            'troubleshooting-display-and-hardware-damage',
            'troubleshooting-home-theater-and-buying-setup',
            'troubleshooting-microphone-and-audio',
            'troubleshooting-power-and-charging',
            'troubleshooting-system-firmware-and-network',
        }
        self.assertEqual(len(baseline), 23)
        self.assertTrue(baseline <= {parse(p.read_text(encoding="utf-8-sig"))["id"] for p in CARDS})
        self.assertEqual(result.stdout.strip(), f"{len(CARDS)} valid cards, 0 errors")

    def test_official_support(self):
        result = run_script("sync_official_support.py", "--verify")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_sop_coverage(self):
        source = ROOT.parent / "ikarao-after-sales-agent-optimized/rules/case_sop.json"
        scenes = set(json.loads(source.read_text(encoding="utf-8")))
        self.assertEqual(scenes, {f"{i:02}.{j}" for i in range(1, 11) for j in range(1, 5)})
        covered = set()
        for path in ROOT.glob("0[2-5]-*/**/*.md"):
            body = path.read_text(encoding="utf-8-sig").split("\n---\n", 1)[1]
            covered.update(re.findall(r"(?<![\d.])\d{2}\.\d(?!\d)", body))
        self.assertFalse(scenes - covered, sorted(scenes - covered))

    def test_golden_queries(self):
        domains = {}
        for path in CARDS:
            card_id = parse(path.read_text(encoding="utf-8-sig"))["id"]
            domains[card_id] = path.relative_to(ROOT).parts[0]
        cases = json.loads((ROOT / "evals/golden_kb_queries.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 26)
        self.assertEqual(len({q["query_id"] for q in cases}), len(cases))
        self.assertEqual({q["expected_domain"] for q in cases}, set(domains.values()))
        for q in cases:
            with self.subTest(query=q["query_id"]):
                self.assertIn(q["expected_card_id"], domains)
                self.assertEqual(domains[q["expected_card_id"]], q["expected_domain"])
                for key in ("question", "model_context", "must_include", "must_not_do"):
                    self.assertTrue(q[key])

    def test_invalid_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("scripts/validate_kb.py", "schema/card.schema.json"):
                (root / rel).parent.mkdir()
                shutil.copyfile(ROOT / rel, root / rel)
            path = root / "01-products/bad.md"
            path.parent.mkdir()
            header = (ROOT / "01-products/models/break-x1.md").read_text(
                encoding="utf-8").split("\n---\n", 1)[0]
            for key, replacement in (("title", ""), ("models", 'models: ["INVALID"]'),
                                     ("domain", 'domain: "INVALID"')):
                with self.subTest(field=key):
                    bad = re.sub(f"^{key}:.*$", replacement, header, flags=re.M)
                    path.write_text(bad + "\n---\nBody\n", encoding="utf-8")
                    result = run_script("validate_kb.py", root=root)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(f"bad.md missing/invalid: {key}\n", result.stdout)
                    self.assertIn("0 valid cards, 1 errors", result.stdout)
