"""Run against local workbench code on PYTHONPATH, with synthetic mail and a temporary DB."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from extract import extract
from workbench_input import mail_snapshot
from app.customer_profiles import ingest
from app.workbench_features import FeatureStore

box = "team@example.test"
buyer = "buyer@example.test"
def mail(mid, sender, subject, body):
    return {"id":mid, "role":"customer", "sender":sender, "subject":subject,
            "body":body, "received_ms":int(mid)*1000}
view = {"thread_id":"thread-demo", "turns":[
    mail("1",buyer,"Order #IKA120345","Please call me back at +1 202-555-0146."),
    mail("2","unrelated@example.test","Order #IKA88888","My phone is +1 202-555-0199."),
    mail("3",buyer,"Delivery enquiry","Recipient phone: +1 202-555-0118\nTracking number: IKA908765\n\nOn Monday, somebody wrote:\n> My phone is +1 202-555-0198.")]}
inventory = {"client":"customer","parcel":"order"}
snap = mail_snapshot(view, mailbox=box,email=buyer,message="3",entities=inventory,
                     bindings={"1":inventory,"3":inventory})
doc = {e["id"]:e["fields"] for e in extract(snap)["entities"]}
assert doc["client"]["customer_phone"]["value"] == "+1 202-555-0146"
assert doc["parcel"]["order_number"]["value"] == "IKA120345"
assert doc["parcel"]["tracking_number"]["value"] == "IKA908765"
assert doc["parcel"]["recipient_phone"]["value"] == "+1 202-555-0118"
assert "2" not in {s["message"] for s in snap["sources"]}
with TemporaryDirectory() as temp:
    s = FeatureStore(Path(temp)/"records.db",box)
    ingest(view,s=s)
    profile = s.customer(buyer)
    assert profile["fields"]["phone"] == "+1 202-555-0146"
    assert any(p.get("order_number") == "IKA120345" for p in profile["purchases"])
print("Scoped adapter and current workbench customer_profiles.ingest passed on the same synthetic thread.")

