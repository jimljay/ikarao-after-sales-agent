"""Search ready Ikarao cards with bilingual BM25 and optional metadata filters."""
import argparse
import json
import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path


DEFAULT_INDEX_PATH = Path(__file__).resolve().parents[1] / "index/kb_index.json"
RESULT_FIELDS = ("id", "title", "domain", "models", "channels", "regions",
                 "turn_stage", "status", "updated_at", "path", "source_ref")
ALIASES = {"x1": "break x1", "x2": "break x2", "s1": "shell s1",
           "s2": "shell s2", "s3": "shell s3", "k1": "sparkle k1"}
WILDCARDS = {"all", "global", "any"}
# One-hop expansion only. Keep related symptoms separate from broad product terms.
SYNONYMS = (
    ("麦", "话筒", "麦克风", "mic", "mics", "microphone", "microphones"),
    ("续航", "电量", "能用多久", "多久", "battery", "runtime", "小时", "hours"),
    ("快充", "充电器", "充电头", "电源", "pd", "adapter", "charger", "charging", "charge", "充电"),
    ("断连", "掉线", "重连", "wifi", "联网", "disconnect", "disconnects", "disconnecting", "network"),
    ("固件", "更新", "升级", "firmware", "update", "ota"),
    ("换屏", "碎屏", "屏裂", "摔碎", "屏幕损坏", "外伤", "cracked", "display"),
    ("保价", "降价", "退差价", "补差", "price", "policies"),
    ("大视频", "视频超限", "25mb", "云盘", "发不出去", "google drive", "large video", "large videos"),
    ("差评", "愤怒", "高怒", "e3", "angry", "negative review"),
    ("回访", "关怀", "5天", "follow up", "followup"),
    ("家长控制", "锁住", "监护人", "parental"),
    ("退货", "退运费", "退换货", "运费", "30天", "return", "returns"),
    ("退款", "refund", "refunded"),
    ("实体店", "线下门店", "门店", "经销商", "渠道", "dealer", "retailer"),
    ("会员", "激活", "兑换", "新邮箱", "提示付费", "仍见付费", "karafun", "membership", "redeem", "activate", "activation"),
    ("保护膜", "麦槽", "不充", "触点", "dock", "protective film"),
    ("铭牌", "原配", "nameplate"),
    ("功率", "峰值", "rms", "wattage", "peak power"),
    ("未上线", "未发布", "没发布", "上市", "unreleased"),
    ("保修", "warranty"), ("配对", "pair", "pairing"),
    ("冒烟", "起火", "smoke", "smoking", "fire", "急停", "安全"),
    ("序列号", "sn"),
    ("查找", "find", "locate"),
    ("各机型", "对比", "对照", "比较", "compare", "comparison", "lineup"),
    ("拆箱", "开箱", "装箱", "上手", "unboxing", "quick start"),
    ("儿童", "亲子", "kids", "children"),
    ("双麦", "两支麦", "两只麦", "both mics"),
    ("卡槽", "插槽", "存储", "storage", "slot"),
    ("英文", "话术", "模板", "english", "template", "templates"),
    ("错误", "报错", "error", "troubleshooting"),
)
# Translate common phrases before tokenization to keep negation and multiword
# concepts together. Otherwise "not charging" mostly matches charger listings.
PHRASES = (
    (r"\b(?:not charging|won['’]t charge|doesn['’]t charge|cannot charge)\b", "不充电"),
    (r"\bserial number\b", "sn"),
    (r"\b(?:battery life|run time)\b", "续航 battery"),
    (r"\b(\d+)[ -]days?\b", r"\1天"),
)
CJK = r"[\u3400-\u9fff]"
WORDS = re.compile(r"[a-z0-9]+|" + CJK + "+")
STOP = set("a an the and or for to of my is in it on with i can how do does what are".split())
STOP.update("me your you this that where from why has have will should about".split())
STOP.update("怎么 什么 是否 能否 客户 哪种 哪些 多少 么办".split())


def load_index(index_path=None):
    path = Path(index_path or DEFAULT_INDEX_PATH)
    return json.loads(path.read_text(encoding="utf-8"))


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\b(wi|type|usb)[\s‐‑–-]+(fi|c)\b", r"\1\2", text, flags=re.ASCII)
    text = re.sub(r"([≥≤<>])\s+(?=\d)", r"\1", text)
    text = re.sub(r"(?<=\d)\s+(?=(?:mah|wh|w|v|a|h|hz|gb|mb|tb|mm|cm)\b|天|小时)",
                  "", text, flags=re.ASCII)
    return " ".join(text.split())


def tokens(text):
    for word in WORDS.findall(text):
        if re.match(CJK, word):
            yield from word
            for i in range(len(word) - 1):
                yield word[i:i + 2]
        else:
            yield word
    yield from re.findall(r"\d+(?:天|小时)", text)


def query_weights(text):
    english = text.isascii()
    for pattern, replacement in PHRASES:
        text = re.sub(pattern, replacement, text, flags=re.ASCII)
    weights = {}
    for term in tokens(text):
        if term not in STOP:
            weights[term] = 0.1 if re.fullmatch(CJK, term) else 1.0
    for group in SYNONYMS:
        if any(phrase in text if re.search(CJK, phrase) else
               re.search(r"\b" + re.escape(phrase) + r"\b", text, re.ASCII) for phrase in group):
            for term in tokens(" ".join(group)):
                if not re.fullmatch(CJK, term) and term not in STOP:
                    # English queries often have no literal overlap with Chinese headings.
                    boost = 0.7 if english and re.search(CJK, term) else 0.28
                    weights.setdefault(term, boost)
    return weights


def plain(text):
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return " ".join(text.replace("**", "").replace("`", "").strip("> -").split())


@lru_cache(maxsize=1024)
def counts(text):
    return Counter(tokens(normalize(plain(text))))


def model_name(value):
    name = " ".join((value or "all").casefold().split())
    return ALIASES.get(name, name)


def matches(values, requested):
    return not requested or any(v.casefold() in WILDCARDS or
                                v.casefold() == requested.casefold() for v in values)


def best_excerpt(card, weights):
    # Rank short passages by term coverage, without rewarding repeated boilerplate.
    def relevance(text):
        terms = counts(text)
        return sum(w for term, w in weights.items() if term in terms)

    best = -1
    heading, snippet = card["title"], card["summary"]
    for section in card["sections"]:
        heading_score = 0.6 * relevance(section["heading"])
        for paragraph in re.split(r"\n\s*\n", section["content"]):
            text = plain(paragraph)
            if not text:
                continue
            for start in range(0, len(text), 120):
                part = text[start:start + 180]
                score = heading_score + relevance(part)
                if score > best:
                    best = score
                    heading = section["heading"] or card["title"]
                    snippet = ("…" if start else "") + part
                    if start + len(part) < len(text):
                        snippet += "…"
    return heading, snippet


def search_kb(query, index=None, model=None, channel=None, region=None, stage=None,
              domain=None, top_k=5):
    if top_k <= 0 or not query.strip():
        return []
    if index is None:
        index = load_index()
    excluded = {c["id"] for c in index.get("excluded_cards", [])}
    cards = [c for c in index["cards"] if c.get("status") == "ready" and c["id"] not in excluded]
    if not cards:
        return []

    text = normalize(query)
    requested = model_name(model)
    mentioned = {name for code, name in ALIASES.items()
                 if re.search(r"\b" + code + r"\b", text, re.ASCII)}
    weights = query_weights(text)
    # Keep corpus IDF independent of which filters were selected.
    bodies = [counts(c["body"]) for c in cards]
    avg_len = sum(sum(body.values()) for body in bodies) / len(cards) or 1
    for term in weights:
        df = sum(term in body for body in bodies)
        weights[term] *= math.log(1 + (len(cards) - df + 0.5) / (df + 0.5))
        # Numeric error codes carry more information than individual symptom words.
        if term.isdigit() and len(term) >= 3:
            weights[term] *= 2

    ranked = []
    for card, body in zip(cards, bodies):
        models = {model_name(m) for m in card["models"]}
        if requested != "all" and requested not in models and "all" not in models:
            continue
        if domain and card["domain"] != domain:
            continue
        if not (matches(card["channels"], channel) and matches(card["regions"], region)
                and matches([card["turn_stage"]], stage)):
            continue
        title = counts(card["title"])
        headings = counts(" ".join(card["headings"]))
        summary = counts(card["summary"])
        domain_terms = set(card["domain"].split("-")[1:]) - {"and"}
        # BM25 body saturation (k1=1.2, b=0.55) plus bounded field bonuses.
        norm = 1.2 * (0.45 + 0.55 * sum(body.values()) / avg_len)
        score = 0.0
        for term, weight in weights.items():
            tf = body[term]
            score += weight * (2.2 * tf / (tf + norm) + 1.8 * (term in title)
                               + 0.95 * (term in headings) + 0.55 * (term in summary)
                               + 1.2 * (term in domain_terms))
        if score <= 0:
            continue
        if requested != "all" and requested in models:
            score *= 1 + 0.7 / len(models)
            # The customer's device is the anchor for cross-model compatibility.
            if mentioned - {requested} and requested in normalize(card["title"]):
                score *= 1.6
        if mentioned & models or any(m in text for m in models if m != "all"):
            score *= 1 + 0.22 / len(models)
        ranked.append((round(score, 6), card))

    ranked.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    results = []
    for score, card in ranked[:top_k]:
        heading, snippet = best_excerpt(card, weights)
        results.append({**{key: card[key] for key in RESULT_FIELDS},
                        "score": score, "matched_heading": heading, "snippet": snippet})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", required=True)
    for name in ("model", "channel", "region", "stage", "domain"):
        parser.add_argument("--" + name)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX_PATH)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    results = search_kb(args.query, load_index(args.index), model=args.model,
                        channel=args.channel, region=args.region, stage=args.stage,
                        domain=args.domain, top_k=args.top_k)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for rank, item in enumerate(results, 1):
            print(f"{rank}. {item['score']:.3f}  {item['id']}  [{item['domain']}] {item['title']}")
            print(f"   {item['path']}  # {item['matched_heading']}")
            print("  ", item["snippet"])


if __name__ == "__main__":
    main()
