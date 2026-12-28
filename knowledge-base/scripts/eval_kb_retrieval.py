"""Evaluate retrieval without supplying expected domains or IDs to the searcher."""
import argparse
import json
from pathlib import Path

if __package__:
    from . import query_kb
else:
    import query_kb


DEFAULT_QUERIES = Path(__file__).resolve().parents[1] / "evals/golden_kb_queries.json"


def evaluate(queries, index, top_k=5):
    if not queries:
        raise ValueError("Empty evaluation set")
    excluded = {card["id"] for card in index["excluded_cards"]}
    top1 = top3 = 0
    misses = []
    leaks = []
    for q in queries:
        results = query_kb.search_kb(query=q["question"], index=index,
                                     model=q.get("model_context"), top_k=max(top_k, 5))
        for result in results:
            if result.get("status") != "ready" or result["id"] in excluded:
                leaks.append({"query_id": q["query_id"], "id": result["id"],
                              "status": result.get("status")})
        actual = [r["id"] for r in results[:3]]
        expected = q["expected_card_id"]
        top1 += expected in actual[:1]
        top3 += expected in actual
        if expected not in actual:
            misses.append({"query_id": q["query_id"], "expected_card_id": expected,
                           "actual_top3": actual})
    total = len(queries)
    return {"total": total, "top1_hits": top1, "top1_rate": top1 / total,
            "top3_hits": top3, "top3_rate": top3 / total, "misses": misses,
            "leakage": len(leaks), "leaks": leaks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--index", type=Path, default=query_kb.DEFAULT_INDEX_PATH)
    parser.add_argument("--min-top3", type=float, default=0.95)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()
    if not 0 <= args.min_top3 <= 1:
        parser.error("--min-top3 must be between 0 and 1")
    queries = json.loads(args.queries.read_text(encoding="utf-8-sig"))
    report = evaluate(queries, query_kb.load_index(args.index))
    print(f"Top-1: {report['top1_hits']}/{report['total']} ({report['top1_rate']:.2%})")
    print(f"Top-3: {report['top3_hits']}/{report['total']} ({report['top3_rate']:.2%})")
    print(f"Leakage: {report['leakage']}")
    for miss in report["misses"]:
        print(f"Miss {miss['query_id']}: expected {miss['expected_card_id']}, "
              f"got {miss['actual_top3']}")
    for leak in report["leaks"]:
        print("Leak:", leak)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                 encoding="utf-8")
    return int(report["leakage"] != 0 or report["top3_rate"] < args.min_top3)


if __name__ == "__main__":
    raise SystemExit(main())
