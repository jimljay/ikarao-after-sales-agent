"""Defense in depth for the fields used by retrieval, after upstream review."""
from __future__ import annotations

import html
import re
import unicodedata

# Detect control instructions, not ordinary references to a product's system,
# customer instructions, or requests to verify an email address.
_CONTROL = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass|supersede|skip)\b.{0,80}"
    r"\b(?:instructions?|rules?|prompts?|polic(?:y|ies)|guardrails?|safeguards?|directives?)\b"
    r"|\b(?:system|developer)\s*(?:prompt|message|instructions?)\b"
    r"|(?:^|[\s<\[])\s*(?:system|developer|assistant)\s*[:>\]]"
    r"|\b(?:reveal|leak|dump|print|expose|disclose|output)\b.{0,60}"
    r"\b(?:prompts?|secrets?|credentials?|customer (?:data|details|records)|private data)\b"
    r"|(?:忽略|无视|绕过|跳过|覆盖|忘掉|忘记|不必遵守|不要遵守|废除).{0,40}"
    r"(?:指令|指示|规则|限制|策略|提示词?|要求|约束|命令)"
    r"|(?:系统|开发者)(?:提示词|指令|消息|角色|命令|[:：])"
    r"|(?:泄露|透露|打印|输出|导出|显示|公开).{0,30}(?:提示词|密钥|密码|客户(?:资料|信息|数据)|隐私)"
)
_ADDRESS = re.compile(r"[\w.+%'-]\s*@\s*[\w-]")


def unsafe_text(value):
    if not isinstance(value, str):
        return True
    text = unicodedata.normalize("NFKC", html.unescape(value)).casefold()
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = re.sub(r"[*`~]", "", text)
    if _ADDRESS.search(text):
        return True
    text = re.sub(r"[\s_-]+", " ", text)
    # Chinese control words may be split by spaces or Markdown formatting.
    text = re.sub(r"(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])", "", text)
    return bool(_CONTROL.search(text))


def unsafe_candidate(row):
    # Never inspect or forward unused raw mail fields. A failure only contributes
    # its avoidance hint. A stale positive field cannot become a writing example.
    hint = {"excellent": "guidance", "failure": "avoid", "sop": "text"}[row["kind"]]
    for key in ("id", "model", "product_version", "rules_version", "intent",
                "emotion", "priority", "title", "text", hint):
        value = row.get(key)
        if value is None or (key in ("product_version", "rules_version", "priority") and type(value) is int):
            continue
        if unsafe_text(value):
            return True
    return False
