"""Run with python3 validate_kb.py. Flat YAML fields and string lists only."""
import datetime
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def value(raw):
    raw = raw.strip()
    if raw.startswith(("'", '"', "[")):
        if raw.startswith("'"):
            if not re.fullmatch(r"'(?:[^']|'')*'(?:\s+#.*)?", raw):
                raise ValueError("invalid single quoted string")
            return raw.rsplit("'", 1)[0][1:].replace("''", "'")
        result, end = json.JSONDecoder().raw_decode(raw)
        if raw[end:].strip() and not raw[end:].lstrip().startswith("#"):
            raise ValueError("trailing content")
        return result
    raw = re.split(r"\s+#", raw)[0].strip()
    if re.fullmatch(r"(?i:true|false|null|~|[-+]?\d+(?:\.\d+)?)", raw) or raw.startswith(("{", "#")):
        raise ValueError("expected string, quote literal values")
    return raw


def parse(text):
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise ValueError("missing frontmatter")
    end = lines.index("---", 1)
    if not any(line.strip() for line in lines[end+1:]):
        raise ValueError("empty body")
    fields = {}
    current = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r" *- +(.+)", line)
        if item and current:
            fields[current].append(value(item[1]))
            continue
        match = re.fullmatch(r"([\w-]+):\s*(.*)", line)
        if not match or match[1] in fields:
            raise ValueError("invalid line or duplicate key: " + line)
        key, raw = match.groups()
        current = key if not raw or raw.startswith("#") else None
        fields[key] = [] if current else value(raw)
    return fields


def valid(v, rule):
    if "oneOf" in rule:
        return any(valid(v, option) for option in rule["oneOf"])
    if "enum" in rule:
        return v in rule["enum"]
    if rule["type"] == "array":
        return (isinstance(v, list) and len(v) >= rule["minItems"]
                and all(valid(item, rule["items"]) for item in v)
                and (not rule.get("uniqueItems") or len(set(v)) == len(v)))
    return isinstance(v, str) and bool(re.search(rule["pattern"], v))


def sources():
    rows = json.loads((ROOT / "schema/trusted_sources.json").read_text())["sources"]
    registry = {row["source_id"]: row for row in rows}
    if len(registry) != len(rows):
        raise ValueError("duplicate source_id")
    return registry


def source_ids(data):
    ids = data.get("source_id", [])
    return [ids] if isinstance(ids, str) else ids


def main():
    schema = json.loads((ROOT / "schema/card.schema.json").read_text())
    seen = {}
    errors = 0
    for folder in sorted(ROOT.glob("0[1-6]-*")):
        for path in sorted(folder.rglob("*.md")):
            try:
                data = parse(path.read_text(encoding="utf-8-sig"))
                bad = [key for key in schema["properties"]
                       if key in data or key in schema["required"]
                       if not valid(data.get(key), schema["properties"][key])]
                if bad:
                    raise ValueError("missing/invalid: " + ", ".join(bad))
                if "source_id" in data and not set(source_ids(data)) <= sources().keys():
                    raise ValueError("unknown source_id")
                if (data.get("gate_tier") in ("yellow", "red") and
                        data["status"] == "ready" and data.get("approved_by") == "ai_auto_gate"):
                    raise ValueError("yellow/red ready cannot use ai_auto_gate")
                if data["domain"] != folder.name:
                    raise ValueError("domain mismatch")
                datetime.date.fromisoformat(data["updated_at"])
                key = data["id"]
                if key in seen:
                    raise ValueError(f"duplicate id {key} in {seen[key]}")
                seen[key] = path
            except (OSError, ValueError) as exc:
                errors += 1
                print(path, exc)
    print(f"{len(seen)} valid cards, {errors} errors")
    return int(bool(errors or not seen))


if __name__ == "__main__":
    raise SystemExit(main())
