"""Build the ready-card index, or verify a committed copy with --check."""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

if __package__:
    from .validate_kb import ROOT, parse
else:
    from validate_kb import ROOT, parse


DEFAULT_INDEX_PATH = ROOT / "index/kb_index.json"
DOMAINS = ("01-products", "02-troubleshooting", "03-apps-and-services",
           "04-policies-and-orders", "05-evidence-and-safety", "06-templates-and-tone")
FIELDS = ("id", "title", "domain", "models", "hardware_rev", "channels", "regions",
          "turn_stage", "status", "updated_at", "source_ref")
SKIP_DIRS = {"00-inbox", "raw-sources", "evals", "guardrail-rules"}
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", re.MULTILINE)


def split_sections(body):
    sections = []
    heading = ""
    start = 0
    for match in HEADING.finditer(body):
        content = body[start:match.start()].strip()
        if heading or content:
            sections.append({"heading": heading, "content": content})
        heading = match[1].strip()
        start = match.end()
    sections.append({"heading": heading, "content": body[start:].strip()})
    return sections


def summarize(sections):
    for section in sections:
        for paragraph in re.split(r"\n\s*\n", section["content"]):
            text = " ".join(paragraph.split())
            text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
            if text and not text.startswith(("<!--", "---", "覆盖 case_sop.json")):
                return text if len(text) <= 180 else text[:179] + "…"
    return ""


def build_index(root=ROOT):
    cards = []
    excluded = []
    seen = set()
    paths = (path for domain in DOMAINS for path in (root / domain).rglob("*.md"))
    for path in sorted(paths):
        relative = path.relative_to(root)
        if path.name == "README.md" or SKIP_DIRS.intersection(relative.parts):
            continue
        text = path.read_text(encoding="utf-8-sig")
        fields = parse(text)
        card_id = fields["id"]
        if card_id in seen:
            raise ValueError(f"duplicate id {card_id} at {relative}")
        seen.add(card_id)
        if fields["status"] != "ready":
            excluded.append({"id": card_id, "status": fields["status"],
                             "path": relative.as_posix()})
            continue
        lines = text.splitlines()
        body = "\n".join(lines[lines.index("---", 1) + 1:]).strip()
        sections = split_sections(body)
        cards.append({
            **{key: fields[key] for key in FIELDS},
            **{key: fields[key] for key in ("aliases_en", "negative_triggers") if key in fields},
            "path": relative.as_posix(),
            "headings": [s["heading"] for s in sections if s["heading"]],
            "summary": summarize(sections),
            "sections": sections,
            "body": body,
        })

    content = {
        "cards": sorted(cards, key=lambda c: c["id"]),
        "excluded_cards": sorted(excluded, key=lambda c: c["id"]),
        "guardrail_files": [
            {"path": path.relative_to(root).as_posix(),
             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(root.glob("05-evidence-and-safety/guardrail-rules/*.yaml"))
        ],
    }
    canonical = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        **content,
        "schema_version": "1.0",
        "content_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "latest_updated_at": max((c["updated_at"] for c in cards), default=None),
        "stats": {"ready_count": len(cards), "excluded_count": len(excluded),
                  "by_domain": dict(Counter(c["domain"] for c in cards))},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_INDEX_PATH)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    index = build_index()
    data = (json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if args.check:
        if not args.output.is_file():
            print(f"Missing index: {args.output}", file=sys.stderr)
            return 1
        if args.output.read_bytes() != data:
            print(f"Stale index: {args.output}. Rebuild without --check.", file=sys.stderr)
            return 1
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(data)
    print("Verified" if args.check else "Built", args.output, index["stats"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
