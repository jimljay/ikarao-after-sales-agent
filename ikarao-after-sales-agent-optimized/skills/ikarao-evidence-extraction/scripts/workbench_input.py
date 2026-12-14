"""Build evidence segments for ordinary mail from the Ikarao workbench view.

Import with the application on sys.path. Business receipts, authenticated forms,
images, and current manual revisions arrive separately from their trusted adapters.
"""
from app.customer_profiles import scoped_view
from app.customer_inquiry import order_subject
from app.email_parser import customer_evidence_body, is_website_support_form


def mail_snapshot(view, *, mailbox, email, message, entities, bindings):
    """bindings maps message ID to eligible entity IDs, supplied by the host."""
    visible = scoped_view(view, email, mailbox)["turns"]
    if message not in {t.get("id") for t in visible}:
        raise ValueError("parent message is outside customer scope")
    src = []
    for turn in visible:
        mid = turn["id"]
        if turn.get("profile_file") or is_website_support_form({
                "from": turn.get("sender") or turn.get("from", ""), "subject": turn.get("subject", "")}):
            # The platform adapter must bind the submitter and supply typed fields.
            continue
        body = customer_evidence_body(turn.get("body", "")).split("[Customer-provided forwarded receipt;", 1)[0]
        title = order_subject(view, turn, mailbox, email)
        for eid in bindings.get(mid, ()):
            if eid not in entities:
                raise ValueError("unknown entity binding")
            for kind, text in (("body", body), ("subject", title)):
                if not text:
                    continue
                src.append({"id": f"{mid}/{kind}/{eid}", "mailbox": mailbox,
                            "thread": view["thread_id"], "message": mid, "entity": eid,
                            "kind": kind, "role": "customer", "bound": True,
                            "order_subject_eligible": bool(title), "text": text,
                            "location": f"{mid}/{kind}"})
    return {"scope": {"mailbox": mailbox, "thread": view["thread_id"], "message": message},
            "entities": entities, "sources": src}

