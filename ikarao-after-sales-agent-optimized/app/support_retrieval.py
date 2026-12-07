"""Read-only selection. Authoritative evidence and writing advice stay separate."""
from __future__ import annotations

import hashlib
import math
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime

from app.support_retrieval_safety import unsafe_candidate, unsafe_text
from app.support_retrieval_vectors import similarities

_HINT = {"excellent": "guidance", "failure": "avoid", "sop": "text"}
_GENERIC = {"", "unknown", "general", "resolved", "safety"}
_STOP = set(("the and for you are with that have this can does please need help about "
             "what how would should could thanks hello support issue order product model "
             "device ikarao break shell customer question problem request want still "
             "我的 请问 问题 帮忙 谢谢 产品 客户 设备 如何 可以").split())


def _norm(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def _terms(value):
    for word in re.findall(r"[a-z]{3,}|[\u4e00-\u9fff]{2,}", _norm(value)):
        if word.isascii():
            if word not in _STOP:
                yield word
        else:
            for i in range(len(word) - 1):
                if word[i:i+2] not in _STOP:
                    yield word[i:i+2]


def _timestamp(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    if isinstance(value, str):
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is not None:
            return date.timestamp()
    raise ValueError("Expected an absolute time")


def _eligible(query, row, now):
    if (not isinstance(row, dict) or not isinstance(row.get("kind"), str)
            or row["kind"] not in _HINT or row.get("scope") != query["scope"]
            or not isinstance(row.get("id"), str) or not row["id"].strip()
            or type(row.get("version")) is not int or row["version"] < 1
            or row.get("status") != "approved" or row.get("redacted") is not True
            or row.get("active", True) is not True or row.get("revoked", False) is not False
            or row.get("revoked_at") is not None or row.get("authorized", True) is not True):
        return False
    hint = row.get(_HINT[row["kind"]])
    if not isinstance(hint, str) or not hint.strip() or len(hint) > (8000 if row["kind"] == "sop" else 500):
        return False
    if unsafe_candidate(row):
        return False
    for key in ("model", "product_version", "rules_version"):
        if row.get(key) not in (None, "") and (not _norm(row[key]) or _norm(row[key]) != _norm(query.get(key))):
            return False
    if "allowed_roles" in row:
        roles, allowed = query.get("roles"), row["allowed_roles"]
        if not all(isinstance(x, (list, tuple)) and all(isinstance(i, str) and i for i in x)
                   for x in (allowed, roles)) or not set(roles).intersection(allowed):
            return False
    try:
        if row.get("valid_from") is not None and not _timestamp(row["valid_from"]) <= now:
            return False
        if row.get("expires_at") is not None and not _timestamp(row["expires_at"]) > now:
            return False
    except (ValueError, OverflowError, OSError):
        return False
    return not row.get("intent") or not query.get("intent") or row["intent"] == query["intent"]


def document_text(row):
    """Stable, redacted search input for both indexing and retrieval."""
    intent = row.get("intent") or ""
    if intent in _GENERIC:
        intent = ""
    return " ".join((intent, str(row.get("title") or ""), str(row.get("text") or ""))).strip()


def _bm25(query, texts):
    terms = set(_terms(query))
    docs = [Counter(_terms(text)) for text in texts]
    df = Counter(term for doc in docs for term in doc.keys() & terms)
    avg = sum(map(Counter.total, docs)) / len(docs) or 1
    for doc in docs:
        hits = doc.keys() & terms
        k = 1.2 * (0.25 + 0.75 * doc.total() / avg)
        score = math.fsum(math.log1p((len(docs) - df[t] + .5) / (df[t] + .5))
                          * 2.2 * doc[t] / (doc[t] + k) for t in hits)
        yield score / (1 + score), len(hits) / (len(terms) or 1)


def _rank(query, rows, *, hybrid, embed, cache):
    if not rows:
        return
    texts = [document_text(r) for r in rows]
    question = document_text(query)
    if unsafe_text(question) or (not query.get("intent") and not any(_terms(question))):
        return
    vectors = similarities(question, texts, embed=embed, cache=cache,
                           scope=query["scope"], rows=rows) if hybrid and question else [0.] * len(rows)
    for row, (lexical, coverage), cosine in zip(rows, _bm25(question, texts), vectors, strict=True):
        intent = query.get("intent") or ""
        exact = intent not in _GENERIC and intent == row.get("intent")
        if not exact and cosine < .68 and (coverage < .4 or lexical == 0):
            continue
        # Only boost context after a substantive text, semantic or intent hit.
        score = .42 * lexical + .23 * coverage + .35 * max(0., cosine)
        score += .55 * exact + .08 * bool(row.get("model")) + .04 * bool(row.get("product_version"))
        score += .04 * bool(row.get("emotion") and row["emotion"] == query.get("emotion"))
        score += .03 * bool(row.get("priority") and row["priority"] == query.get("priority"))
        adjustment = row.get("rank_adjustment")
        if type(adjustment) in (int, float) and math.isfinite(adjustment):
            score += min(.05, max(-.05, adjustment))
        yield score, row


def _select(query, candidates, kinds, limit, *, hybrid=True, embed=None, cache=None):
    if (not isinstance(query.get("scope"), str) or not query["scope"].strip()
            or query.get("authorized", True) is not True or limit <= 0):
        return []
    # Superseded versions remain superseded even when the latest was revoked.
    latest = {}
    for row in candidates:
        if (isinstance(row, dict) and row.get("scope") == query["scope"]
                and isinstance(row.get("id"), str) and type(row.get("version")) is int):
            key = row["id"]
            old = latest.get(key)
            if old is None or row["version"] > old["version"]:
                latest[key] = row
            elif row["version"] == old["version"] and row != old:
                latest[key] = dict(row, revoked=True)
    now = time.time()
    eligible = [r for r in latest.values() if _eligible(query, r, now) and r["kind"] in kinds]
    ranked = []
    for kind in kinds:
        ranked.extend(_rank(query, [r for r in eligible if r["kind"] == kind],
                            hybrid=hybrid, embed=embed, cache=cache))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    output, seen = [], set()
    for _, row in ranked:
        key = _HINT[row["kind"]]
        identity = (key, _norm(row[key]))
        if identity in seen or not _eligible(query, row, time.time()):
            continue
        seen.add(identity)
        output.append({k: row[k] for k in ("id", "version", "kind", "model", "product_version",
                       "rules_version", "intent", "emotion", "priority", key) if k in row})
        if len(output) >= min(3, limit):
            break
    return output


def retrieve_cases(query, candidates, *, limit=3):
    """Backend entry point. Network-free unless explicitly configured by the host."""
    if query.get("intent") in ("safety", "resolved", "general") or query.get("priority") == 5:
        return []
    return _select(query, candidates, ("excellent", "failure"), limit, **_options)


_options = {}


def configure_retrieval(*, embed=None, cache=None, hybrid=True):
    """Trusted process configuration at startup only. No configuration from requests."""
    global _options
    _options = dict(embed=embed, cache=cache, hybrid=hybrid)


def retrieve_sources(query, *, kb=None, sops=(), cases=(), limit=3):
    """Combine separately vetted channels under one budget, evidence first."""
    result = {"product": [], "sop": [], "excellent": [], "failure": []}
    remaining = max(0, min(3, limit))
    if not remaining or not query.get("scope") or query.get("authorized", True) is not True:
        return result
    if kb is not None and query["scope"] in (kb.mailbox, hashlib.sha256(kb.mailbox.encode()).hexdigest()):
        from app.product_knowledge import retrieve
        facts = retrieve({"preferred_product": query.get("model"), "product_version": query.get("product_version"),
                          "turns": [{"role": "customer", "body": query.get("text", "")}]}, kb)
        result["product"] = [r for r in facts["references"] if r["status"] == "ready"][:remaining]
        remaining -= len(result["product"])
    result["sop"] = _select(query, sops, ("sop",), remaining, **_options)
    remaining -= len(result["sop"])
    for row in retrieve_cases(query, cases, limit=remaining):
        result[row["kind"]].append(row)
    return result
