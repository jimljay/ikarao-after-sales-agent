"""Reference adapter for a trusted, scoped snapshot. No I/O in extract()."""
import json
import re
import sys

FIELDS = (
    "customer_phone recipient_phone order_number tracking_number inquiry_model "
    "expected_model packaging_model device_model serial_number purchase_channel "
    "shipment_channel first_activated_at visual_observations"
).split()
DEVICE = {"expected_model", "packaging_model", "device_model", "serial_number",
          "first_activated_at", "shipment_channel", "inquiry_model", "visual_observations"}
ORDER = {"recipient_phone", "order_number", "tracking_number", "purchase_channel"}
TEXT = {"subject", "body", "form", "attachment_text"}
AUTHORITIES = {"metabase_210": "shipment_channel", "aika_production": "first_activated_at"}
KINDS = TEXT | set(AUTHORITIES) | {"visual", "manual", "lingxing", "device_label"}
PHONE = r"(\+?[0-9][0-9() .-]{5,23}[0-9])"
ID = r"([A-Za-z0-9][A-Za-z0-9-]{3,45})"
MODEL = r"((?:(?:Ikarao|Shell|Break|Sparkle|Sense|Prism)\s+)?(?:S[1-3]|X[12]|K1|L1)(?:\s+Pro)?)\b"
PATTERNS = {
    "customer_phone": (r"(?:my\s+(?:callback\s+)?(?:number|phone)|call me(?: back)? at|我的(?:回电|联系)电话|请回电至)", PHONE),
    "recipient_phone": (r"(?:recipient(?:'s)?\s+(?:phone|number)|收件人(?:电话|手机))", PHONE),
    "tracking_number": (r"(?:tracking\s*(?:number|no\.?|#)|运单号|物流单号)", ID),
    "order_number": (r"(?:order\s*(?:number|no\.?|#|id)|订单号)", ID),
    "serial_number": (r"(?:serial\s*(?:number|no\.?)|S/N|SN|序列号)", ID),
    "inquiry_model": (r"(?:asking about|咨询型号)", MODEL),
    "expected_model": (r"(?:I expected(?: an?)?|预期型号)", MODEL),
    "packaging_model": (r"(?:box (?:says|reads)|外箱标注|包装标注)", MODEL),
    "device_model": (r"(?:device label (?:says|reads)|机身铭牌型号)", MODEL),
    "purchase_channel": (r"(?:I bought (?:it )?(?:on|from)|购买平台)", r"(Amazon|Shopify|Walmart|亚马逊|独立站|沃尔玛)"),
}


def compatible(entity, field):
    return (field == "customer_phone" and entity == "customer"
            or field in DEVICE and entity == "device" or field in ORDER and entity == "order")


def observations(src, entity_type):
    kind = src["kind"]
    body = src.get("text", "")
    for field, (label, pattern) in PATTERNS.items():
        if kind == "subject" and field == "order_number" and src.get("order_subject_eligible") is not True:
            continue
        if not compatible(entity_type, field):
            continue
        for match in re.finditer(r"(?<![A-Za-z0-9])" + label + r"\s*(?:is\s+)?[:：#]?\s*" + pattern, body, re.I):
            prefix = body[max(0,match.start()-65):match.start()]
            if re.search(r"(?i)(?:do not|don['’]t|never|not(?: my)?|不是|不要|请勿)\s*$", prefix):
                continue
            value = match[1].strip()
            if field in {"serial_number", "order_number", "tracking_number"} and not any(c.isdigit() for c in value):
                continue
            if field.endswith("_phone") and not 7 <= sum(c.isdigit() for c in value) <= 15:
                continue
            yield field, value, match.start(1), match.start(1) + len(value), "observed"
    if kind == "subject" and entity_type == "order" and src.get("order_subject_eligible") is True:
        for match in re.finditer(r"(?<![\w-])(?:IKA\d{3,12}|\d{3}-\d{7}-\d{7})(?![\w-])", body, re.I):
            if not re.search(r"(?:tracking(?: number)?|运单号|物流单号|S/N|SN|序列号|订单号|order(?: number)?)\s*[:：#]?\s*$", body[:match.start()], re.I):
                yield "order_number", match[0], *match.span(), "observed"


def extract(snapshot):
    entities = snapshot["entities"]
    if not isinstance(entities, dict) or not entities or any(t not in {"customer", "order", "device"} for t in entities.values()):
        raise ValueError("invalid entity inventory")
    scope = snapshot["scope"]
    if not all(isinstance(scope.get(k), str) and scope[k] for k in ("mailbox", "thread", "message")):
        raise ValueError("invalid scope")
    pool = {e: {f: [] for f in FIELDS if compatible(t, f)} for e, t in entities.items()}
    reviews = []
    seen = set()
    for s in snapshot["sources"]:
        sid, kind = s["id"], s["kind"]
        if sid in seen:
            raise ValueError("duplicate source ID")
        seen.add(sid)
        if (s.get("mailbox"), s.get("thread")) != (scope["mailbox"], scope["thread"]) or s.get("bound") is not True:
            continue
        if kind not in KINDS or s.get("role") in {"quote", "staff", "forwarder"}:
            continue
        if kind in TEXT and s.get("role") != ("verified_form" if kind == "form" else "customer"):
            continue
        entity = s.get("entity")
        if entity not in pool:
            reviews.append({"source": sid, "reason": "unbound_entity"})
            continue
        slots = pool[entity]

        def add(field, value, mode, start=None, end=None):
            if field in slots:
                evidence = dict(source=sid, message=s["message"], kind=kind, value=value,
                                strength=mode, start=start, end=end, location=s.get("location", ""))
                if evidence not in slots[field]:
                    slots[field].append(evidence)

        if kind in TEXT:
            for field, value, begin, end, strength in observations(s, entities[entity]):
                add(field, value, strength, begin, end)
            for p in s.get("candidates", []):
                begin, end, value = p.get("start"), p.get("end"), p.get("value")
                if (not (kind == "subject" and p.get("field") == "order_number" and s.get("order_subject_eligible") is not True)
                        and p.get("field") in PATTERNS and isinstance(begin, int) and isinstance(end, int)
                        and isinstance(value, str) and 0 <= begin < end <= len(s["text"])
                        and s["text"][begin:end] == value):
                    add(p["field"], value, "candidate", begin, end)
        elif kind == "manual":
            v = s.get("value")
            if s.get("current_revision") is True and (v is None or isinstance(v, str) and v.strip()):
                add(s["field"], v, "manual")
        elif kind in AUTHORITIES:
            # Join receipts only after resolving serials and all manual overrides.
            pass
        elif kind == "lingxing" and s.get("exact_order_match") is True and s.get("status") == "found":
            for field in ("order_number", "tracking_number", "purchase_channel"):
                v = s.get(field)
                if isinstance(v, str) and v.strip():
                    add(field, v, "verified")
        elif kind == "device_label":
            if s.get("location") and s.get("value") and s.get("field") in {"serial_number", "device_model"}:
                add(s["field"], s["value"], "verified" if s.get("cross_checked") is True else "candidate")
        elif kind == "visual":
            if s.get("location") and s.get("inspected") is True:
                for fact in s.get("visible", []):
                    if isinstance(fact, str) and fact.strip():
                        add("visual_observations", fact, "observed")
            if s.get("limitation") or not s.get("inspected"):
                reviews.append({"source": sid, "reason": s.get("limitation") or "image_not_inspected"})

    for s in snapshot["sources"]:
        kind = s["kind"]
        if kind not in AUTHORITIES or s.get("bound") is not True or s.get("role") in {"quote","staff","forwarder"}:
            continue
        if (s.get("mailbox"), s.get("thread")) != (scope["mailbox"], scope["thread"]):
            continue
        slots = pool.get(s.get("entity"), {})
        if not slots.get("serial_number"):
            reviews.append({"source": s["id"], "reason": "no_bound_serial"})
            continue
        serial = resolve("serial_number", slots["serial_number"])
        value = s.get("value")
        if serial["status"] not in {"verified", "manual"} or serial["value"] != s.get("matched_sn"):
            reviews.append({"source": s["id"], "reason": "unmatched_authority_serial"})
            continue
        status = s.get("status")
        conflict = status == "conflict"
        if status != "found":
            reason = status if status in {"conflict", "not_found", "timeout", "forbidden", "not_configured"} else "unavailable"
            reviews.append({"source": s["id"], "reason": "authority_" + reason})
            if not conflict:
                continue
        if not conflict and (not isinstance(value, str) or not value.strip()
                             or kind == "metabase_210" and value not in {"线下", "亚马逊", "独立站", "沃尔玛"}):
            reviews.append({"source": s["id"], "reason": "invalid_authority_value"})
            continue
        slots[AUTHORITIES[kind]].append(dict(source=s["id"], message=s["message"], kind=kind,
            value=None if conflict else value, strength="conflict" if conflict else "verified",
            start=None, end=None, location=s.get("location", "")))
    return {"version": 1, "scope": scope, "entities": [
        {"id": e, "type": entities[e], "fields": {f: resolve(f, rows) for f, rows in fs.items()}}
        for e, fs in pool.items()], "review": reviews}


def resolve(field, rows):
    manual = [r for r in rows if r["strength"] == "manual"]
    chosen = manual or rows
    # Retain the first spelling for display and all spellings with their sources.
    distinct = {}
    for row in chosen:
        value = row["value"]
        key = re.sub(r"[^0-9]", "", value) if field.endswith("_phone") and isinstance(value, str) else value
        distinct.setdefault(key, value)
    values = list(distinct.values())
    value = None
    if any(r["strength"] == "conflict" for r in chosen):
        status = "conflict"
    elif not values:
        status = "unknown"
    elif field == "visual_observations" and not manual:
        status, value = "observed", values
    elif len(values) > 1:
        status = "conflict"
    elif manual:
        value = values[0]
        status = "cleared" if value is None else "manual"
    elif any(r["strength"] == "verified" for r in chosen):
        status, value = "verified", values[0]
    elif any(r["strength"] == "observed" for r in chosen):
        status, value = "observed", values[0]
    else:
        status = "candidate"
    return {"status": status, "value": value, "evidence": rows}


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as handle:
        print(json.dumps(extract(json.load(handle)), ensure_ascii=False, indent=2))

