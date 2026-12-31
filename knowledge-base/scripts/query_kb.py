"""Search ready Ikarao cards with bilingual BM25 and optional metadata filters."""
import argparse
import json
import math
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit


DEFAULT_INDEX_PATH = Path(__file__).resolve().parents[1] / "index/kb_index.json"
RESULT_FIELDS = ("id", "title", "domain", "models", "channels", "regions",
                 "turn_stage", "status", "updated_at", "path", "source_ref")
ALIASES = {"x1": "break x1", "x2": "break x2", "s1": "shell s1",
           "s2": "shell s2", "s3": "shell s3", "k1": "sparkle k1"}
WILDCARDS = {"all", "global", "any"}
TEMPLATES = "06-templates-and-tone"
TEMPLATE_INTENT = re.compile(
    r"模板|话术|固定回复|措辞|润色|(?:如何|怎样|怎么)(?:组织|写|用英文)?(?:回复|答复|回信)"
    r"|(?:回复|答复|回信).{0,8}(?:组织|写|语气|表达)|(?:组织|撰写).{0,6}回复"
    r"|\b(?:templates?|wording|phrasing|how (?:to|should (?:i|we)|do (?:i|we)) (?:reply|respond)"
    r"|(?:reply|response|email) (?:tone|style|structure)|tone of (?:the |my |our )?(?:reply|response)"
    r"|(?:draft|write|phrase|organize|structure) (?:a |an |the |my |our )?(?:reply|response|email))\b",
    re.ASCII,
)
SAFETY_CARD = "evidence-and-safety-safety-compliance-and-triage"
SAFETY_TERMS = ("冒烟", "起火", "火花", "急停", "安全", "overheat", "overheated", "overheating",
                "melt", "melted", "melting", "spark", "sparked", "sparking", "smoke",
                "smoking", "fire", "burning", "burnt", "scorched", "electric shock")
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
    SAFETY_TERMS,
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
    (r"\b(?:won't|doesn't|cannot|can't) turn on\b", "不开机"),
    (r"\bno sound\b", "无声"),
    (r"\bno (?:power |charging )?light\b", "无灯"),
    (r"\bdoesn't work\b", "失效"),
    (r"\bwon't load\b", "无法加载"),
    (r"\bserial number\b", "sn"),
    (r"\b(?:battery life|run time)\b", "续航 battery"),
    (r"\b(\d+)[ -]days?\b", r"\1天"),
)
CJK = r"[\u3400-\u9fff]"
WORDS = re.compile(r"[a-z0-9]+|" + CJK + "+")
STOP = set("a an the and or for to of my is in it on with i can how do does what are".split())
STOP.update("me your you this that where from why has have will should about".split())
STOP.update("""get got been but doesn don won didn isn aren still just also very really
               please thanks thank hello hi hey want need trying tried using use would could
               only when after before into they them their there here some more like back
               even keep keeps t m s d re ve""".split())
STOP.update("怎么 什么 是否 能否 客户 哪种 哪些 多少 么办".split())


def load_index(index_path=None):
    path = Path(index_path or DEFAULT_INDEX_PATH)
    return json.loads(path.read_text(encoding="utf-8"))


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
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


def _matches_group(text, group):
    return any(phrase in text if re.search(CJK, phrase) else
               re.search(r"\b" + re.escape(phrase) + r"\b", text, re.ASCII) for phrase in group)


def query_weights(text, *, expand_safety=True):
    english = (not re.search(CJK, text) and
               any("LATIN" in unicodedata.name(ch, "") for ch in text))
    for pattern, replacement in PHRASES:
        text = re.sub(pattern, replacement, text, flags=re.ASCII)
    weights = {}
    for term in tokens(text):
        if term not in STOP:
            weights[term] = 0.1 if re.fullmatch(CJK, term) else 1.0
    for group in SYNONYMS:
        if group is SAFETY_TERMS and not expand_safety:
            continue
        if _matches_group(text, group):
            for term in tokens(" ".join(group)):
                if not re.fullmatch(CJK, term) and term not in STOP:
                    # English queries often have no literal overlap with Chinese headings.
                    boost = 0.7 if english and re.search(CJK, term) else 0.28
                    weights.setdefault(term, boost)
    return weights


MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\n]+)\)")
URL = re.compile(r"""https?://[^\s)\x60"'，。；、！？（）]+""", re.I)
INTERNAL_FILE = re.compile(r"[\w./\\-]+\.(?:md|json|ya?ml|toml)\b(?:#[\w-]+)?", re.I)
# Offline allowlist of public destinations used in ready cards. Never consult
# source_ref, follow redirects or resolve a host during retrieval.
PUBLIC_HOSTS = frozenset({
    "ikarao.com", "www.ikarao.com", "cdn.shopify.com", "www.youtube.com",
    "drive.google.com", "docs.google.com", "www.swiship.com", "www.track123.com",
})


def plain(text):
    """Scoring only: destinations and raw file paths contribute no tokens."""
    text = MARKDOWN_LINK.sub(r"\1", text)
    text = INTERNAL_FILE.sub(" ", URL.sub(" ", text))
    return " ".join(text.replace("**", "").replace("`", "").strip("> -").split())


@lru_cache(maxsize=1024)
def counts(text):
    return Counter(tokens(normalize(plain(text))))


def model_name(value):
    name = normalize(value or "all")
    # Strip known revision forms only; an unknown model must not become a wildcard.
    name = re.sub(r"\s+(?:wbt\d+[a-z]?|rev\.?\s*[a-z0-9]+|[a-z])$", "", name)
    compact = re.fullmatch(r"(?:bk)?(x[12])[a-z]?", name)
    if compact:
        name = compact[1]
    return ALIASES.get(name, name)


def matches(values, requested):
    return not requested or any(v.casefold() in WILDCARDS or
                                v.casefold() == requested.casefold() for v in values)


def is_public_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    decoded = unquote(url)
    return (url.startswith("https://") and parts.netloc.lower() in PUBLIC_HOSTS
            and not re.search(r"[<>{}\[\]\\\x00-\x1f]", decoded)
            and not INTERNAL_FILE.search(decoded))


def display_section(text):
    """Render anchors as text and collect only approved links in reading order."""
    urls = {}

    def render_url(match):
        raw = match[0]
        url = raw.rstrip(".,;:!?")
        if not is_public_url(url):
            return ""
        urls[url] = None
        return raw

    def render_link(match):
        label, target = match.groups()
        return f"{label} ({target})" if is_public_url(target) else label

    text = MARKDOWN_LINK.sub(render_link, text)
    text = URL.sub(render_url, text)
    text = INTERNAL_FILE.sub("", text).replace("**", "").replace("\x60", "")
    text = re.sub(r"^> ?", "", text, flags=re.M)
    return text.strip(), list(urls)


@lru_cache(maxsize=512)
def trigger_text(text):
    # Keep negation and small words for exact phrases, ignore punctuation.
    return " " + " ".join(WORDS.findall(normalize(text))) + " "


def alias_bonus(card, phrase, terms):
    # Only the best alias counts. One shared word (e.g. "free") is insufficient.
    best = 0
    for alias in card.get("aliases_en", ()):
        target = trigger_text(alias)
        if target in phrase:
            return 30
        keywords = set(target.split()) - STOP
        overlap = len(keywords & terms)
        if overlap >= 2 and overlap * 3 >= len(keywords) * 2:
            best = max(best, 24 * (overlap / len(keywords)) ** 2)
    return best


# Section cues only disambiguate passages inside a retrieved card. They never
# introduce a candidate or change the card ranking.
SECTION_CUES = (
    (r"充电时间.{0,8}续航|续航.{0,8}充电时间", "charging time battery life"),
    (r"官网|独立站|\bofficial store\b", "官网"),
    (r"\b(?:register(?:ing|ed)?|registration)\b", "登记 保修 凭证 渠道"),
    (r"\b(?:cancel|refund|charged|renewal)\b", "退款 续订 扣款"),
    (r"\b(?:sign up|asterisk|password)\b", "反应 星号 重试"),
    (r"\b(?:faulty|defective)\b", "故障"),
    (r"\b(?:trial|redeem|membership|preview)\b", "首次 兑换 试听"),
    (r"\b(?:phone|bluetooth)\b", "手机 蓝牙"),
    (r"\b(?:tv|projector|lyrics)\b", "电视 投影 歌词"),
    (r"\b(?:one|single) (?:wireless )?mic(?:rophone)?\b", "一支 单麦 槽位"),
    (r"\b(?:buy|spare|replacement)\b", "补配 原装"),
    (r"\b(?:cracked|broken|repair)\b", "损坏 寄修 换屏"),
    (r"\b(?:battery|runtime)\b", "续航 亮屏 息屏"),
)


def excerpt_weights(text, weights):
    # A broad expansion (e.g. KaraFun -> activation, email, payment) may
    # outweigh the customer's specific intent within the very same card.
    direct = set(tokens(text))
    result = {term: w if term in direct else w * 0.35 for term, w in weights.items()}
    for pattern, cues in SECTION_CUES:
        if re.search(pattern, text, re.ASCII):
            for term in cues.split():
                result[term] = max(result.get(term, 0), 4)
    return result


def _section_window(text, weights, limit):
    """Find a child hit, then expand within its rendered parent, never across sections."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    start = 0
    prefix = ""
    if limit >= 64:
        # Mask destinations without changing offsets. Child token sets are transient:
        # don't fill the card/section cache with query-dependent cuts.
        masked = URL.sub(lambda m: " " * len(m[0]), text)
        width = min(160, limit // 2)

        def score(offset, end=None):
            child = masked[offset:end if end is not None else offset + width]
            terms = set(tokens(normalize(child)))
            # On ties prefer a coherent passage over unrelated paragraph tails.
            return sum(w for term, w in weights.items() if term in terms), -child.count("\n\n")

        focus = max(range(0, len(text) - width // 2, width // 2), key=score)
        if not score(focus)[0]:
            focus = 0
        center = min(len(text), focus + width // 2)
        # Keep table scope and column labels when jumping over unrelated rows.
        line_start = text.rfind("\n", 0, center) + 1
        if center > limit // 2 and text.startswith("|", line_start):
            # Only reuse a header connected to this row by other table rows.
            header = re.search(r"(?m)^(\|[^\n]*\n\|[ :|\-]+\|[ \t]*\n)(?:\|[^\n]*\n)*\Z",
                               text[:line_start])
            if header and len(header[1]) <= limit // 2:
                prefix = text[:header.end(1)] if header.end(1) <= limit // 2 else header[1]
        room = limit - len(prefix) - 2
        start = max(len(prefix), min(center - room // 2, len(text) - room - 1))
        for url in URL.finditer(text):
            if url.start() < start < url.end():
                line = text.rfind("\n", 0, url.start()) + 1
                start = line if center + width // 2 <= line + room else url.end()
                break
        if start > len(prefix) and text[start - 1] != "\n":
            # Snap forward to a whole step if that still leaves room for the hit.
            boundary = text.find("\n", start, center)
            if boundary >= 0 and (boundary < focus or
                                  score(boundary + 1, focus + width)[0] >= score(focus)[0]):
                start = boundary + 1
        if start == len(prefix):
            start, prefix = 0, ""
    if start:
        prefix += "…"
    end = start + limit - len(prefix)
    if end >= len(text):
        return prefix + text[start:].lstrip()
    end -= 1
    for url in URL.finditer(text):
        if url.start() < end < url.end():
            end = url.start()
            break
    if limit >= 64 and text[end] != "\n":
        boundary = text.rfind("\n", max(start, end - limit // 5), end)
        if boundary >= 0:
            end = boundary
    return prefix + text[start:end].strip() + "…"


def best_excerpt(card, weights, max_chars=900):
    def relevance(text):
        terms = counts(text)
        return sum(w for term, w in weights.items() if term in terms)

    best = (-1, -1)
    heading, content = card["title"], card["summary"]
    for section in card["sections"]:
        if not section["content"].strip():
            continue
        title = section["heading"]
        score = relevance(section["content"]) + 0.6 * relevance(title)
        # An alias can select a card with no literal overlap. Prefer actual
        # guidance even when all passage scores are zero.
        meta = (not title.strip()
                or re.search(r"触发条件|负向排除|negative triggers", title, re.I)
                or re.fullmatch(r"覆盖\s+.*场景[\s\d.、，,。]+", section["content"].strip()))
        rank = (not meta, score)
        if rank > best:
            best = rank
            heading, content = title or card["title"], section["content"]

    snippet, urls = display_section(content)
    return heading, _section_window(snippet, weights, max_chars), urls


def search_kb(query, index=None, model=None, channel=None, region=None, stage=None,
              domain=None, top_k=5, *, max_snippet_chars=900, secondary_chars=None,
              active_safety=None, template_reference=None):
    """Return ranked hits. Optionally collect a separate, metadata-only tone reference."""
    if template_reference is not None:
        template_reference.clear()
    if top_k <= 0 or (not query.strip() and not active_safety):
        return []
    if index is None:
        index = load_index()
    excluded = {c["id"] for c in index.get("excluded_cards", [])}
    cards = [c for c in index["cards"] if c.get("status") == "ready" and c["id"] not in excluded]
    if not cards:
        return []

    text = normalize(query)
    phrase = trigger_text(text)
    terms = set(phrase.split()) - STOP
    requested = model_name(model)
    mentioned = {name for code, name in ALIASES.items()
                 if re.search(r"\b" + code + r"\b", text, re.ASCII)}
    wants_template = bool(TEMPLATE_INTENT.search(text))
    # The standalone CLI has no turn context. Only the app can explicitly
    # disarm expansion for a denied, hypothetical or historical incident.
    weights = query_weights(text, expand_safety=active_safety is not False)
    if wants_template:
        for term in ("模板", "话术", "回复"):
            weights.setdefault(term, 0.7)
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
        if any(trigger_text(t) in phrase for t in card.get("negative_triggers", ())):
            continue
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
        score += alias_bonus(card, phrase, terms)
        if score <= 0 and not (active_safety and card["id"] == SAFETY_CARD):
            continue
        if requested != "all" and requested in models:
            score *= 1 + 0.7 / len(models)
            # The customer's device is the anchor for cross-model compatibility.
            if mentioned - {requested} and requested in normalize(card["title"]):
                score *= 2.1
        if mentioned & models or any(m in text for m in models if m != "all"):
            score *= 1 + 0.22 / len(models)
        ranked.append((round(score, 6), card))

    ranked.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    # A standalone hazard outranks ordinary troubleshooting, but preserve a
    # more specific safety hit (e.g. electrical incidents at auction resellers).
    # An explicit app decision always wins. Only reorder eligible hits.
    if active_safety or (active_safety is None and ranked
                         and ranked[0][1]["domain"] != "05-evidence-and-safety"
                         and _matches_group(text, SAFETY_TERMS)):
        ranked.sort(key=lambda pair: pair[1]["id"] != SAFETY_CARD)
    results = []
    if domain != TEMPLATES:
        template = next((card for _, card in ranked if card["domain"] == TEMPLATES), None)
        if template and not wants_template and template_reference is not None:
            template_reference.update({key: template[key] for key in ("id", "domain", "title", "status")})
        ranked = [(score, card) for score, card in ranked
                  if card["domain"] != TEMPLATES or (wants_template and card is template)]
    section_weights = excerpt_weights(text, weights)
    for score, card in ranked[:top_k]:
        limit = secondary_chars if results and secondary_chars is not None else max_snippet_chars
        passage = section_weights
        if active_safety and card["id"] == SAFETY_CARD:
            passage = {"火花": 1, "起火": 1, "冒烟": 1, "发热": 1}
        heading, snippet, urls = best_excerpt(card, passage, limit)
        if card["domain"] == TEMPLATES:
            snippet, urls = URL.sub("", snippet), []
        results.append({**{key: card[key] for key in RESULT_FIELDS},
                        "score": score, "matched_heading": heading, "snippet": snippet,
                        "public_urls": urls})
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
