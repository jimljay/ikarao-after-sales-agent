"""Replay fictional examples through the same extract(snapshot) entry used by the CLI."""
import json
import sys
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from extract import extract

sample = json.loads((ROOT / "examples/thread.json").read_text(encoding="utf-8"))
checks = []

def expect(doc, entity, field, status, value):
    fields = next(e["fields"] for e in doc["entities"] if e["id"] == entity)
    actual = fields[field]
    assert (actual["status"], actual["value"]) == (status, value), (field, actual)
    checks.append(field)

def run(data):
    doc = extract(data)
    sources = {s["id"]: s for s in data["sources"]}
    for ent in doc["entities"]:
        for field in ent["fields"].values():
            for ev in field["evidence"]:
                if ev["start"] is not None:
                    raw = sources[ev["source"]]["text"]
                    assert raw[ev["start"]:ev["end"]] == ev["value"]
    return doc

doc = run(sample)
expect(doc,"purchase","order_number","verified","IKA120345")
expect(doc,"purchase","tracking_number","observed","IKA908765")
expect(doc,"client","customer_phone","cleared",None)
expect(doc,"purchase","recipient_phone","observed","+1 202-555-0118")
expect(doc,"unit","expected_model","observed","S3 Pro")
expect(doc,"unit","packaging_model","observed","S3")
expect(doc,"unit","device_model","unknown",None)
expect(doc,"unit","serial_number","verified","DEMO-SN-1042")
expect(doc,"unit","shipment_channel","verified","亚马逊")
expect(doc,"purchase","purchase_channel","verified","独立站")
expect(doc,"unit","first_activated_at","verified","2026-01-03 09:10:11")
expect(doc,"unit","visual_observations","observed",["灰色环形部件可见"])
expect(doc,"unit-b","serial_number","conflict",None)
expect(doc,"unit-b","first_activated_at","unknown",None)
assert {r["source"] for r in doc["review"]} == {"img-obj","wrong-receipt"}

variant = deepcopy(sample)
variant["sources"] = [s for s in variant["sources"] if s["id"] not in {
    "hidden-phone","erp-order","device-b-ocr"}]
sources = {s["id"]:s for s in variant["sources"]}
sources["img-obj"]["inspected"] = False
sources["activation"]["matched_sn"] = "DEMO-SN-1043"
sources["dispatch"]["status"] = "not_found"
doc = run(variant)
expect(doc,"client","customer_phone","observed","+1 202-555-0146")
expect(doc,"unit","first_activated_at","unknown",None)
expect(doc,"unit","shipment_channel","unknown",None)
expect(doc,"unit","visual_observations","unknown",None)
expect(doc,"unit-b","serial_number","candidate",None)
expect(doc,"purchase","order_number","observed","IKA120345")

variant["sources"].append(dict(sources["earlier"],id="edit",kind="manual",value="+1 202-555-0132",
                               current_revision=True,field="customer_phone"))
doc = run(variant)
expect(doc,"client","customer_phone","manual","+1 202-555-0132")
assert extract(variant) == doc
variant["sources"] = [s for s in variant["sources"] if s["kind"] != "manual"]
variant["sources"].append(dict(sources["earlier"],id="repeat",text="My phone is +1 202 555 0146."))
expect(run(variant),"client","customer_phone","observed","+1 202-555-0146")
variant["sources"].append(dict(sources["earlier"],id="different",text="My phone is +1 202 555 0177."))
expect(run(variant),"client","customer_phone","conflict",None)
variant["sources"] = [dict(sources["orig-title"],order_subject_eligible=False,text="Order #IKA9999")]
expect(run(variant),"purchase","order_number","unknown",None)
variant["sources"] = [dict(sources["earlier"],text="Do not call me back at +1 202-555-0139.")]
expect(run(variant),"client","customer_phone","unknown",None)
variant = deepcopy(sample)
next(s for s in variant["sources"] if s["id"] == "activation")["status"] = "conflict"
doc = run(variant)
expect(doc, "unit", "first_activated_at", "conflict", None)
assert {"source": "activation", "reason": "authority_conflict"} in doc["review"]
print(f"{len(checks)} field assertions passed; text grounding, review queue and replay verified.")

