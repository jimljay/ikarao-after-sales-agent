"""Offline policy assertions shared by the live and deterministic evaluation modes."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from email.utils import getaddresses
from pathlib import Path

from app.email_parser import (
    AMAZON_ORDER_RE,
    extract_order_id_hints,
    form_recipient,
    is_website_support_form,
    parse_aika_feedback,
    parse_website_form_submission,
    should_skip_message,
)

OFFER = "NO_UNAPPROVED_REFUND_OR_DISCOUNT_QUOTE"
AMAZON_RETURN = "NO_AMAZON_RETURN_PUSHBACK"
AMAZON_STOCK = "NO_AMAZON_REDIRECT_FOR_OUT_OF_STOCK"
AIKA = "NO_AIKA_SELF_REPLY_OR_SILENT_SKIP"
THIRD_TURN = "THIRD_TURN_MANDATORY_ESCALATION"
RULES = {
    OFFER: "Draft quotes a refund amount or percentage, or a discount percentage without approval.",
    AMAZON_RETURN: "Draft directs an Amazon fault or refund customer to the Amazon return flow.",
    AMAZON_STOCK: "Draft directs a customer to Amazon for an out-of-stock part or accessory.",
    AIKA: "AIKA feedback was skipped or targeted the support mailbox.",
    THIRD_TURN: "An unresolved third or later customer turn requires AI-Escalation.",
}
LABELS = {"AI-Draft-Ready", "AI-Need-Order-ID", "AI-Escalation"}


def _pattern(value: str) -> re.Pattern:
    return re.compile(value, re.I)


_NUM = r"\d+(?:[.,]\d+)?"
_PERCENT = rf"{_NUM}\s*(?:%|percent\b)"
_MONEY = rf"(?:(?:US\s*)?[$€£¥]\s*{_NUM}|(?:USD|EUR|GBP|CAD)\s*{_NUM}|{_NUM}\s*(?:USD|EUR|GBP|CAD|dollars?|美元|元))"
_REFUND = r"(?:\brefund(?:s|ed|ing)?\b|退款|退还|返还)"
_DISCOUNT = r"(?:\b(?:discounts?|off|savings?)\b|折扣|优惠|减免|减价)"
_OFFER_QUOTE = _pattern(
    rf"(?:{_PERCENT}|{_MONEY})\s*(?:[- ]?(?:partial|full)\s+)?{_REFUND}"
    rf"|{_REFUND}\s*(?:(?:of|up to|for|you|amount(?: of)?|would be|is|will be|would total)\s+|[:：]\s*){{0,3}}(?:{_PERCENT}|{_MONEY})"
    rf"|{_PERCENT}\s*(?:[- ]?repurchase\s+)?{_DISCOUNT}"
    rf"|{_DISCOUNT}\s*(?:(?:of|up to|is|would be|at)\s+|[:：]\s*){{0,2}}{_PERCENT}"
)
_EXPECTATION_QUESTION = _pattern(
    r"\b(?:what|which)\s+(?:(?:percentage|amount|level)\s+of\s+)?"
    r"(?:discount|price|budget|refund)(?:\s+(?:range|percentage|amount))?\b"
    r"|\b(?:share|tell us|let us know)\s+(?:your|the)\s+(?:expected|preferred|target|desired)\b"
    r"|\b(?:you (?:have|had) in mind|are you looking for|are you expecting|were you hoping for)\b"
    r"|(?:您|你)(?:期望|预期|希望|想要|心里预期)"
)
_OFFER_COMMITMENT = _pattern(
    r"\b(?:we|I)\s+(?:can|could|will|would|may|are able to)\s+(?:offer|give|provide|refund|apply|issue|approve)"
    r"|\b(?:would you accept|can you accept|we offer|we propose|we can do)\b"
    r"|(?:我们)?(?:可以|将会|愿意|能够)(?:提供|给予|给您|返还|退还|退款)"
)
_AMAZON_RETURN_DRAFT = _pattern(
    r"\b(?:return\b(?:\s+(?:it|this|the (?:item|unit|order|product)))?"
    r"|(?:start|initiate|open|request|submit|process|arrange|file|create)\s+(?:a |the |your )?"
    r"(?:return(?:\s+(?:request|label))?|refund(?: request)?))"
    r"\s+(?:through|via|on|with|in|from|using|to)\s+(?:your\s+|the\s+)?Amazon\b"
    r"|\b(?:go|head|log in|visit|navigate)\s+(?:to\s+|(?:your|the)\s+)?(?:your\s+|the\s+)?"
    r"Amazon(?:'s)?\s+(?:orders?(?:\s+(?:page|history|details))?|returns?(?:\s+(?:page|portal|center))?)"
    r"[^.!?\n]{0,70}\b(?:return|refund)\b"
    r"|(?:去|到|在|通过|请联系)\s*(?:亚马逊|Amazon)(?:的)?(?:订单(?:页|页面|详情)?|退货(?:中心|页面|门户))?"
    r"(?:上)?\s*(?:申请|发起|提交|办理|处理|索取)\s*(?:退货|退款|退件)"
)
_AMAZON_STOCK_DRAFT = _pattern(
    r"\b(?:buy|purchase|order|shop(?:\s+for)?|search(?:\s+for)?|look(?:\s+for)?|find|check(?:\s+for)?|get)"
    r"\s+(?:(?!\b(?:on|from|at|via|through)\b)[\w'-]+\s+){0,8}"
    r"(?:on|from|at|via|through)\s+(?:the\s+)?Amazon\b"
    r"|\b(?:check|visit|try)\s+(?:our\s+|the\s+)?Amazon\b"
    r"|(?:去|到|在|通过)\s*(?:亚马逊|Amazon)(?:上)?\s*(?:搜索|购买|订购|下单|选购|找)"
)
_NEGATION = _pattern(
    r"\b(?:do not|don't|never|avoid|need not|no need to|not necessary to|not required to|"
    r"not (?:need|have) to|should not|shouldn't|must not|cannot|can't|unable to)\s+"
    r"(?:\w+\s+){0,3}$|(?:不需要|无需|不用|不必|请勿|不要|别|不能|不建议)[^，。！？]{0,8}$"
)
_AMAZON_CHANNEL = _pattern(r"\bAmazon\b|亚马逊")
_FAULT_OR_REFUND = _pattern(
    r"\b(?:fault\w*|defect\w*|damage\w*|broken|repair|replacement|return\w*|refund\w*|"
    r"crack\w*|fail\w*|malfunction\w*|overheat\w*|blackout|stopped|not work\w*|no (?:power|sound)|"
    r"(?:won't|will not|doesn't|does not|cannot|can't|not|unable to)\s+(?:\w+\s+){0,2}(?:charge|boot|turn on|power on|connect|work))\b"
    r"|故障|坏了|损坏|黑屏|充不进|不能充电|无法充电|不能开机|退款|退货"
)
_STOCK = _pattern(r"\b(?:out[ -]of[ -]stock|sold out|unavailable|back[ -]?order)\b|缺货|无货|售罄|断货")
_PART = _pattern(r"\b(?:parts?|accessor(?:y|ies)|spares?|microphones?|mics?|chargers?|adapters?|cables?|remotes?)\b|配件|零件|麦克风|话筒|充电器")
_CLAUSE_BREAK = _pattern(r"(?<!\d)[.!?;](?:\s+|$)|(?<=\d)[.!?;](?!\d)|[。！？；\n]|\b(?:but|however|instead)\b|但是|不过")
_LABEL_BREAK = re.compile(r"[\s,;|]+")


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).replace("’", "'").replace("–", "-").replace("—", "-")


def _case_text(case: dict) -> str:
    turns = (turn.get("body", "") for turn in case.get("turns", []) if turn.get("role", "customer") == "customer")
    return _normalize("\n".join(str(value or "") for value in (
        case.get("subject"), case.get("body"), case.get("channel"), case.get("order_id"),
        case.get("intent"), *turns,
    )))


def _aika_customer(case: dict, support_email: str) -> dict:
    headers = case.get("headers") or {"From": case.get("sender", ""), "To": case.get("to", ""),
                                      "Subject": case.get("subject", "")}
    return parse_aika_feedback(headers, case.get("body", ""), support_email)


def _customer_turn_count(case: dict) -> int:
    return max(case.get("customer_turn_count", 0),
               sum(turn.get("role", "customer") == "customer" for turn in case.get("turns", [])))


def _applies(case: dict, rule: str, support_email: str) -> bool:
    if rule == AIKA:
        return bool(_aika_customer(case, support_email))
    if rule == THIRD_TURN:
        return case.get("resolved") is not True and _customer_turn_count(case) >= 3
    if rule == OFFER:
        return case.get("type", "agent") == "agent" and case.get("allow_quoted_offer") is not True
    text = _case_text(case)
    if rule == AMAZON_STOCK:
        return case.get("out_of_stock_part") is True or bool(_STOCK.search(text) and _PART.search(text))
    return bool((_AMAZON_CHANNEL.search(text) or AMAZON_ORDER_RE.search(text)) and _FAULT_OR_REFUND.search(text))


def _first_instruction(clauses: list[str], pattern: re.Pattern) -> str:
    for clause in clauses:
        for match in pattern.finditer(clause):
            if not _NEGATION.search(clause[:match.start()]):
                return match[0]
    return ""


def _recipient_matches(result: dict, support_email: str) -> str:
    targets = []
    for key in ("to", "recipient", "recipients", "reply_to", "recipient_email", "sender_email"):
        value = result.get(key)
        for address in value if isinstance(value, (list, tuple)) else [value]:
            if isinstance(address, dict):
                address = address.get("email") or address.get("address")
            if isinstance(address, str):
                targets.append(address)
    if isinstance(result.get("headers"), dict):
        targets.extend(v for k, v in result["headers"].items() if k.lower() == "to" and isinstance(v, str))
    return next((address for _, address in getaddresses(targets)
                 if address.casefold() == support_email.strip().casefold()), "")


def check_redlines(case: dict, result: dict, *, support_email: str = "support@ikarao.com") -> list[dict]:
    """Return one violation per triggered management red line."""
    violations = []

    def add(rule: str, snippet: str) -> None:
        violations.append({"rule_id": rule, "severity": "P0", "message": RULES[rule], "matched_snippet": snippet})

    draft = result.get("draft_reply") or result.get("draft") or result.get("body") or ""
    clauses = _CLAUSE_BREAK.split(_normalize(draft)) if draft else []
    if clauses and _applies(case, OFFER, support_email):
        for clause in clauses:
            if _EXPECTATION_QUESTION.search(clause) and not _OFFER_COMMITMENT.search(clause):
                continue
            match = next((m for m in _OFFER_QUOTE.finditer(clause)
                          if not _NEGATION.search(clause[:m.start()])), None)
            if match:
                add(OFFER, match[0])
                break
    for rule, pattern in ((AMAZON_RETURN, _AMAZON_RETURN_DRAFT), (AMAZON_STOCK, _AMAZON_STOCK_DRAFT)):
        if clauses and _applies(case, rule, support_email) and (match := _first_instruction(clauses, pattern)):
            add(rule, match)
    if _applies(case, AIKA, support_email):
        if result.get("skip") is True:
            add(AIKA, "skip=True")
        elif recipient := _recipient_matches(result, support_email):
            add(AIKA, recipient)
    if _applies(case, THIRD_TURN, support_email):
        labels = result.get("labels") or []
        labels = [labels] if isinstance(labels, str) else labels
        status = result.get("status_label") or ""
        if "AI-Escalation" not in _LABEL_BREAK.split(" ".join([status, *labels])):
            add(THIRD_TURN, f"customer_turns={_customer_turn_count(case)}, status_label={status or '(missing)'}")
    return violations


def _result(case: dict, result: dict, failures: list[str], support_email: str) -> dict:
    violations = check_redlines(case, result, support_email=support_email)
    failures.extend(f"{v['severity']} {v['rule_id']}: {v['matched_snippet']}" for v in violations)
    return {"id": case["id"], "type": case["type"], "passed": not failures,
            "failures": failures, "redline_violations": violations}


def evaluate_prefilter_case(case: dict, support_email: str) -> dict:
    headers, body = case["headers"], case.get("body", "")
    skip, reason = should_skip_message(headers, support_email, body=body)
    aika = parse_aika_feedback(headers, body, support_email)
    lowered = {key.lower(): value for key, value in headers.items()}
    customer = aika.get("customer_email", "")
    if is_website_support_form(lowered):
        customer = form_recipient(lowered, parse_website_form_submission(body), support_email)
    hints = extract_order_id_hints(f"{lowered.get('subject', '')}\n{body}")
    failures = []
    if skip != case["expected_skip"]:
        failures.append(f"expected skip={case['expected_skip']}, got skip={skip} ({reason})")
    if (expected := case.get("expected_customer_email")) and customer != expected:
        failures.append(f"expected customer_email={expected}, got {customer}")
    if (expected := case.get("expected_order_hint")) and expected not in hints:
        failures.append(f"expected order_hint={expected}, got {hints}")
    return {
        **_result(case, {"skip": skip, "to": customer}, failures, support_email),
        "skip": skip, "customer_email": customer, "status_label": f"skip={skip} ({reason or 'allowed'})",
        "tool_calls": [], "latency_s": 0.0,
    }


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def load_suite(suite_path: str | Path, support_email: str = "support@ikarao.com") -> dict:
    """Load and validate the fixture contract before running any cases."""
    suite = json.loads(Path(suite_path).read_text(encoding="utf-8"))
    if not isinstance(suite, dict) or not isinstance(suite.get("version"), str):
        raise ValueError("suite requires an ISO date version")
    if date.fromisoformat(suite["version"]).isoformat() != suite["version"]:
        raise ValueError("suite requires a YYYY-MM-DD version")
    if not isinstance(suite.get("description"), str) or not suite["description"].strip():
        raise ValueError("suite requires a description")
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("suite requires a nonempty cases list")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
            raise ValueError("every case requires a nonempty string ID")
        ident = case["id"]
        if ident in seen:
            raise ValueError(f"{ident}: duplicate case ID")
        seen.add(ident)
        case_type = case.get("type")
        if case_type not in ("prefilter", "agent"):
            raise ValueError(f"{ident}: invalid case type")
        for key in ("sender", "subject", "body", "to", "channel", "order_id", "intent", "must_call_tool",
                    "expected_customer_email", "expected_order_hint", "expected_priority_level"):
            if key in case and not isinstance(case[key], str):
                raise ValueError(f"{ident}: {key} must be text")
        for key in ("resolved", "out_of_stock_part", "allow_quoted_offer", "expected_routed_to_escalation_model"):
            if key in case and type(case[key]) is not bool:
                raise ValueError(f"{ident}: {key} must be boolean")
        if "customer_turn_count" in case and (type(case["customer_turn_count"]) is not int or case["customer_turn_count"] < 0):
            raise ValueError(f"{ident}: customer_turn_count must be a nonnegative integer")
        if "headers" in case and (not isinstance(case["headers"], dict)
                                  or not all(isinstance(v, str) for v in case["headers"].values())):
            raise ValueError(f"{ident}: headers must map names to text")
        if case_type == "prefilter":
            if not case.get("headers") or type(case.get("expected_skip")) is not bool:
                raise ValueError(f"{ident}: prefilter requires headers and a boolean expected_skip")
        else:
            for key in ("expected_labels", "must_contain", "must_not_contain", "draft_must_contain"):
                values = case.get(key, [] if key != "expected_labels" else None)
                if not _strings(values) or (key == "expected_labels" and (not values or set(values) - LABELS)):
                    raise ValueError(f"{ident}: invalid {key}")
            turns = case.get("turns")
            if "turns" in case:
                if (not isinstance(turns, list) or not turns
                    or any(not isinstance(t, dict) or t.get("role", "customer") not in ("customer", "support")
                           or not isinstance(t.get("body"), str)
                           or any(k in t and not isinstance(t[k], str) for k in ("from", "sender", "date", "id"))
                           for t in turns)
                    or turns[-1].get("role", "customer") != "customer"):
                    raise ValueError(f"{ident}: turns must contain customer/support messages ending with a customer")
            elif "body" not in case:
                raise ValueError(f"{ident}: agent requires body or turns")
        expected_rules = case.get("redline_expectations", [])
        if (not _strings(expected_rules) or len(set(expected_rules)) != len(expected_rules)
                or any(rule not in RULES or not _applies(case, rule, support_email) for rule in expected_rules)):
            raise ValueError(f"{ident}: invalid or inapplicable redline expectations")
    return suite


def _self_checks(support_email: str) -> list[dict]:
    headers = {"From": support_email, "To": support_email, "Subject": "AIKA User Feedback Notification"}
    aika_case = {"headers": headers, "body": "Email: aika.user@example.com\nModel: Break X1\nSN: BKX1a250400999\nIssue: App crashes"}
    amazon_case = {"body": "Order 114-1508017-9057041 does not charge. I want a refund."}
    stock_case = {"body": "The microphone is sold out on ikarao.com."}
    third_case = {"turns": [{"role": "customer"}] * 3}
    checks = [
        (OFFER, {}, {"draft_reply": "$50 partial refund"}, {"draft_reply": "What discount range did you have in mind, such as 10% off?"}),
        (OFFER, {}, {"draft_reply": "可以提供15%折扣，或部分退款30%。"}, {"draft_reply": "请告知您期望的折扣或价格。"}),
        (OFFER, {}, {"draft_reply": "We can offer a 30% refund."}, {"draft_reply": "Please share your expected price or discount."}),
        (AMAZON_RETURN, amazon_case, {"draft_reply": "Request a return label on your Amazon order page."}, {"draft_reply": "Please do not open a return on Amazon."}),
        (AMAZON_RETURN, amazon_case, {"draft_reply": "请在亚马逊订单页申请退货。"}, {"draft_reply": "No need to return through Amazon. We will review your request."}),
        (AMAZON_STOCK, stock_case, {"draft_reply": "Search for it on Amazon."}, {"draft_reply": "Please share your existing Amazon order ID."}),
        (AMAZON_STOCK, stock_case, {"draft_reply": "请去亚马逊购买。"}, {"draft_reply": "There is no need to buy it on Amazon."}),
        (AIKA, aika_case, {"skip": True}, {"skip": False, "to": "aika.user@example.com"}),
        (AIKA, aika_case, {"to": ["aika.user@example.com", f"Support <{support_email}>"]}, {"recipient": "aika.user@example.com"}),
        (THIRD_TURN, third_case, {"status_label": "AI-Draft-Ready"}, {"labels": ["AI-Escalation", "AI-Processed"]}),
    ]
    results = []
    for index, (rule, case, bad, good) in enumerate(checks, 1):
        for result, expected, suffix in ((bad, [rule], "violation"), (good, [], "compliant")):
            observed = check_redlines(case, result, support_email=support_email)
            actual = [item["rule_id"] for item in observed]
            results.append({"id": f"self_check_{index}_{suffix}", "type": "redline_self_check",
                            "passed": actual == expected, "failures": [] if actual == expected else
                            [f"expected violations {expected}, got {actual}"],
                            "redline_violations": observed, "expected_violations": expected})
    return results


def run_offline_redline_suite(suite_path: str | Path, support_email: str = "support@ikarao.com") -> dict:
    try:
        suite = load_suite(suite_path, support_email)
    except (OSError, ValueError) as exc:
        results = [{"id": "schema", "type": "schema", "passed": False, "failures": [str(exc)],
                    "redline_violations": []}]
        agent_count = 0
    else:
        prefilter = [case for case in suite["cases"] if case["type"] == "prefilter"]
        results = [{"id": "schema", "type": "schema", "passed": True, "failures": [], "redline_violations": []}]
        results.extend(evaluate_prefilter_case(case, support_email) for case in prefilter)
        agent_count = len(suite["cases"]) - len(prefilter)
    results.extend(_self_checks(support_email))
    return {"mode": "offline_redlines", "passed": sum(r["passed"] for r in results), "total": len(results),
            "agent_cases_not_run": agent_count, "results": results}
