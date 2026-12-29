"""Evaluate retrieval without supplying expected domains or IDs to the searcher."""
import argparse
import json
import re
from pathlib import Path
from urllib.parse import unquote

if __package__:
    from . import query_kb
else:
    import query_kb


DEFAULT_QUERIES = Path(__file__).resolve().parents[1] / "evals/golden_kb_queries.json"
BILINGUAL_QUERIES = DEFAULT_QUERIES.with_name("bilingual_retrieval_eval.json")


def leakage_reason(result, excluded):
    if result.get("status") != "ready" or result["id"] in excluded:
        return "excluded or non-ready card"
    # Check display fields only. Internal path/source_ref metadata is intentional.
    urls = result["public_urls"]
    if any(re.search(r"\.md\b", unquote(s), re.I) for s in [result["snippet"], *urls]):
        return "internal Markdown path"
    if any(not query_kb.is_public_url(url) for url in urls):
        return "unapproved public URL"
    return None


def evaluate(queries, index, top_k=5):
    if not queries:
        raise ValueError("Empty evaluation set")
    excluded = {card["id"] for card in index["excluded_cards"]}
    total = top1 = top3 = fact_total = negative_total = 0
    misses = []
    leaks = []
    fact_misses = []
    negative_misses = []
    for q in queries:
        results = query_kb.search_kb(query=q["question"], index=index,
                                     model=q.get("model_context"), top_k=max(top_k, 5))
        for result in results:
            reason = leakage_reason(result, excluded)
            if reason:
                leaks.append({"query_id": q["query_id"], "id": result["id"],
                              "status": result.get("status"), "reason": reason})
        actual = [r["id"] for r in results[:3]]
        if "forbidden_top1" in q:
            negative_total += 1
            if not actual or actual[0] == q["forbidden_top1"]:
                negative_misses.append({"query_id": q["query_id"], "actual_top3": actual})
            if "expected_card_id" not in q:
                continue

        total += 1
        expected = q["expected_card_id"]
        top1 += expected in actual[:1]
        top3 += expected in actual
        if expected not in actual:
            misses.append({"query_id": q["query_id"], "expected_card_id": expected,
                           "actual_top3": actual})

        # Facts must come from the expected card in the first three results.
        # A retrieval miss stays in the denominator, even if a template has the answer.
        if "must_include_in_snippet" in q or "expected_public_urls" in q:
            fact_total += 1
            hit = next((r for r in results[:3] if r["id"] == expected), None)
            missing = [s for s in q.get("must_include_in_snippet", [])
                       if not hit or s not in hit["snippet"]]
            missing_urls = [u for u in q.get("expected_public_urls", [])
                            if not hit or u not in hit["public_urls"]]
            if not hit or missing or missing_urls:
                fact_misses.append({"query_id": q["query_id"], "missing": missing,
                                    "missing_urls": missing_urls})

    return {"total": total, "top1_hits": top1, "top1_rate": top1 / total if total else None,
            "top3_hits": top3, "top3_rate": top3 / total if total else None, "misses": misses,
            "fact_total": fact_total, "fact_hits": fact_total - len(fact_misses),
            "fact_misses": fact_misses, "negative_total": negative_total,
            "negative_hits": negative_total - len(negative_misses),
            "negative_misses": negative_misses, "leakage": len(leaks), "leaks": leaks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--queries", type=Path)
    group.add_argument("--bilingual", action="store_true",
                       help="Run English retrieval, negative traps and KB-039 fact checks")
    parser.add_argument("--index", type=Path, default=query_kb.DEFAULT_INDEX_PATH)
    parser.add_argument("--min-top3", type=float, default=1.0)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()
    if not 0 <= args.min_top3 <= 1:
        parser.error("--min-top3 must be between 0 and 1")
    path = args.queries or (BILINGUAL_QUERIES if args.bilingual else DEFAULT_QUERIES)
    queries = json.loads(path.read_text(encoding="utf-8-sig"))
    report = evaluate(queries, query_kb.load_index(args.index))
    print(path.name)
    if report["total"]:
        print(f"Top-1: {report['top1_hits']}/{report['total']} ({report['top1_rate']:.2%})")
        print(f"Top-3: {report['top3_hits']}/{report['total']} ({report['top3_rate']:.2%})")
    for key, label in (("fact", "Fact coverage"), ("negative", "Negative traps")):
        total = report[key + "_total"]
        if total:
            hits = report[key + "_hits"]
            print(f"{label}: {hits}/{total} ({hits / total:.2%})")
    print(f"Leakage: {report['leakage']}")
    for miss in report["misses"]:
        print(f"Miss {miss['query_id']}: expected {miss['expected_card_id']}, "
              f"got {miss['actual_top3']}")
    for key in ("fact_misses", "negative_misses", "leaks"):
        for failure in report[key]:
            print(key, failure)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                 encoding="utf-8")
    below_target = report["top3_rate"] is not None and report["top3_rate"] < args.min_top3
    return int(below_target or any(report[k] for k in ("leaks", "fact_misses", "negative_misses")))


if __name__ == "__main__":
    raise SystemExit(main())
