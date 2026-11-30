from __future__ import annotations

import base64
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Set, Tuple

from app.email_parser import (
    extract_email_address,
    extract_external_media_links,
    extract_order_id_hints,
    html_to_plain_text,
    is_website_support_form,
    parse_website_form_submission,
    should_skip_message,
    strip_quoted_reply,
)

# Strictly NO gmail.send scope — physically prevents automated sending in Phase 1.
DRAFT_ONLY_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
]

STATUS_LABELS = ("AI-Draft-Ready", "AI-Need-Order-ID", "AI-Escalation")
PROCESSED_LABEL = "AI-Processed"


class GmailServiceClient:
    """Gmail API client for reading threads, extracting multimodal attachments, and writing reply drafts."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        support_email: str = "support@ikarao.com",
        min_attachment_bytes: int = 10240,
        label_map: Optional[Dict[str, str]] = None,
        processed_label: str = PROCESSED_LABEL,
    ) -> None:
        from google.oauth2.credentials import Credentials  # type: ignore
        from googleapiclient.discovery import build  # type: ignore

        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=DRAFT_ONLY_SCOPES,
        )
        import httplib2
        from google_auth_httplib2 import AuthorizedHttp
        self.service = build("gmail", "v1", http=AuthorizedHttp(creds, http=httplib2.Http(timeout=30)), cache_discovery=False)
        self.support_email = support_email.lower()
        self.min_attachment_bytes = min_attachment_bytes
        self.label_map: Dict[str, str] = {
            "AI-Draft-Ready": "AI-Draft-Ready",
            "AI-Need-Order-ID": "AI-Need-Order-ID",
            "AI-Escalation": "AI-Escalation",
            **(label_map or {}),
        }
        self.processed_label = processed_label or PROCESSED_LABEL
        self._label_cache: Dict[str, str] = {}

    def get_or_create_label(self, label_name: str) -> str:
        if label_name in self._label_cache:
            return self._label_cache[label_name]

        results = self.service.users().labels().list(userId="me").execute()
        for lbl in results.get("labels", []):
            self._label_cache[lbl["name"]] = lbl["id"]

        if label_name in self._label_cache:
            return self._label_cache[label_name]

        created = (
            self.service.users()
            .labels()
            .create(
                userId="me",
                body={
                    "name": label_name,
                    "labelListVisibility": "labelShow",
                    "messageListVisibility": "show",
                },
            )
            .execute()
        )
        self._label_cache[label_name] = created["id"]
        return created["id"]

    def list_candidate_threads(self, max_results: int = 15) -> List[str]:
        """
        Fetch unread inbox threads.
        We deliberately do NOT permanently exclude `AI-Processed` threads here so that if a customer
        replies again later (e.g. supplying Order ID or a video), the new unread message is caught
        and deduplicated per-message rather than skipped forever.
        """
        resp = (
            self.service.users()
            .threads()
            .list(userId="me", q="in:inbox is:unread -category:promotions -category:social", maxResults=max_results)
            .execute()
        )
        return [t["id"] for t in resp.get("threads", [])]

    def get_profile(self) -> Dict[str, Any]:
        return self.service.users().getProfile(userId="me").execute()

    def list_candidate_page(self, max_results: int, page_token: str = "") -> Dict[str, Any]:
        response = self.service.users().threads().list(
            userId="me", q="in:inbox is:unread -category:promotions -category:social",
            maxResults=max_results, pageToken=page_token or None,
        ).execute()
        return {"thread_ids": [item["id"] for item in response.get("threads", [])],
                "next_page_token": response.get("nextPageToken", "")}

    def list_all_candidate_threads(self) -> List[str]:
        """Full paginated bootstrap. Fail explicitly rather than silently truncate."""
        found: List[str] = []
        page = None
        for _ in range(20):
            response = self.service.users().threads().list(
                userId="me", q="in:inbox is:unread -category:promotions -category:social",
                maxResults=500, pageToken=page,
            ).execute()
            found.extend(item["id"] for item in response.get("threads", []))
            page = response.get("nextPageToken")
            if not page:
                return list(dict.fromkeys(found))
        raise RuntimeError("Bootstrap exceeds 10000 threads; reduce unread backlog before enabling push")

    def list_added_messages(self, start_history_id: str) -> List[Dict[str, str]]:
        page = None
        found: Dict[str, Dict[str, str]] = {}
        for _ in range(100):
            response = self.service.users().history().list(
                userId="me", startHistoryId=start_history_id,
                historyTypes=["messageAdded"], maxResults=500, pageToken=page,
            ).execute()
            for change in response.get("history", []):
                for added in change.get("messagesAdded", []):
                    msg = added.get("message", {})
                    labels = set(msg.get("labelIds", []))
                    if ("INBOX" in labels and not labels.intersection(
                        {"DRAFT", "SENT", "SPAM", "TRASH", "CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL"}
                    ) and msg.get("id") and msg.get("threadId")):
                        found[msg["id"]] = {"message_id": msg["id"], "thread_id": msg["threadId"]}
            page = response.get("nextPageToken")
            if not page:
                return list(found.values())
        raise RuntimeError("History pagination limit exceeded; cursor has not advanced")

    def thread_has_draft_for_rfc_id(self, thread_id: str, rfc_message_id: str) -> bool:
        """Secondary stateless safeguard against duplicate drafts after Cloud Run cold restarts."""
        if not rfc_message_id:
            return False
        page = None
        while True:
            drafts_resp = self.service.users().drafts().list(userId="me", maxResults=500, pageToken=page).execute()
            for item in drafts_resp.get("drafts", []):
                msg = item.get("message") or {}
                if msg.get("threadId") != thread_id:
                    continue
                detail = self.service.users().drafts().get(userId="me", id=item["id"], format="full").execute()
                headers = {h["name"].lower(): h["value"] for h in (detail.get("message", {}).get("payload", {}).get("headers") or [])}
                if rfc_message_id in headers.get("in-reply-to", "") or rfc_message_id in headers.get("references", ""):
                    return True
            page = drafts_resp.get("nextPageToken")
            if not page:
                return False

    def fetch_thread_context(self, thread_id: str) -> Dict[str, Any]:
        """Fetch full thread history, run anti-loop pre-filters, clean bodies, and extract images/videos."""
        thread = self.service.users().threads().get(userId="me", id=thread_id, format="full").execute()
        messages = [
            m for m in thread.get("messages", [])
            if "DRAFT" not in set(m.get("labelIds") or [])
        ]
        if not messages:
            return {"skip": True, "reason": "empty_thread"}

        latest_msg = messages[-1]
        latest_headers = {
            h["name"].lower(): h["value"]
            for h in (latest_msg.get("payload", {}).get("headers") or [])
        }

        skip, reason = should_skip_message(latest_headers, support_email=self.support_email)
        if skip:
            return {"skip": True, "reason": reason, "latest_message_id": latest_msg["id"]}

        turns: List[Dict[str, str]] = []
        attachments: List[Dict[str, Any]] = []
        order_hints: Set[str] = set()
        external_media_links: List[str] = []
        website_form: Dict[str, Any] = {}

        for idx, msg in enumerate(messages):
            msg_headers = {
                h["name"].lower(): h["value"]
                for h in (msg.get("payload", {}).get("headers") or [])
            }
            is_latest = idx == len(messages) - 1
            body_text, msg_files = self._parse_parts(msg["id"], msg.get("payload", {}), collect_media=is_latest)
            cleaned_body = strip_quoted_reply(body_text, max_chars=4000)

            for hint in extract_order_id_hints(cleaned_body):
                order_hints.add(hint)
            for link in extract_external_media_links(body_text):
                if link not in external_media_links:
                    external_media_links.append(link)

            if is_website_support_form(msg_headers) or "description of problem:" in body_text.lower():
                parsed_form = parse_website_form_submission(body_text)
                if parsed_form:
                    website_form.update(parsed_form)
                    if parsed_form.get("order_number"):
                        for hint in extract_order_id_hints(parsed_form["order_number"]):
                            order_hints.add(hint)

            sender_addr = extract_email_address(msg_headers.get("from", ""))
            role = "support" if sender_addr == self.support_email else "customer"
            turns.append(
                {
                    "role": role,
                    "from": msg_headers.get("from", ""),
                    "date": msg_headers.get("date", ""),
                    "body": cleaned_body,
                }
            )
            attachments.extend(msg_files)

        subject = latest_headers.get("subject", "")
        for hint in extract_order_id_hints(subject):
            order_hints.add(hint)

        raw_sender = latest_headers.get("from", "")
        raw_sender_email = extract_email_address(raw_sender)
        reply_to_email = raw_sender
        customer_email = raw_sender_email
        if is_website_support_form(latest_headers) and website_form.get("customer_email"):
            customer_email = website_form["customer_email"]
            cname = website_form.get("customer_name")
            reply_to_email = f"{cname} <{customer_email}>" if cname else customer_email

        return {
            "skip": False,
            "thread_id": thread_id,
            "latest_message_id": latest_msg["id"],
            "rfc_message_id": latest_headers.get("message-id", ""),
            "subject": subject,
            "sender": reply_to_email,
            "sender_email": customer_email,
            "order_id_hints": sorted(order_hints),
            "website_form": website_form,
            "external_media_links": external_media_links,
            "turns": turns,
            "attachments": attachments,
        }

    def _parse_parts(
        self, message_id: str, payload: Dict[str, Any], collect_media: bool
    ) -> Tuple[str, List[Dict[str, Any]]]:
        plain_texts: List[str] = []
        html_texts: List[str] = []
        files: List[Dict[str, Any]] = []

        def walk(part: Dict[str, Any]) -> None:
            mime = (part.get("mimeType") or "").lower()
            filename = part.get("filename") or ""
            body = part.get("body") or {}

            if mime == "text/plain" and body.get("data"):
                decoded = base64.urlsafe_b64decode(body["data"]).decode("utf-8", errors="ignore")
                plain_texts.append(decoded)
            elif mime == "text/html" and body.get("data"):
                decoded = base64.urlsafe_b64decode(body["data"]).decode("utf-8", errors="ignore")
                html_texts.append(decoded)
            elif collect_media and filename and (mime.startswith("image/") or mime.startswith("video/")):
                att_id = body.get("attachmentId")
                size = int(body.get("size") or 0)
                if att_id and size >= self.min_attachment_bytes:
                    att = (
                        self.service.users()
                        .messages()
                        .attachments()
                        .get(userId="me", messageId=message_id, id=att_id)
                        .execute()
                    )
                    raw_bytes = base64.urlsafe_b64decode(att["data"])
                    files.append(
                        {
                            "filename": filename,
                            "mime_type": mime,
                            "size": len(raw_bytes),
                            "bytes": raw_bytes,
                        }
                    )

            for sub in part.get("parts") or []:
                walk(sub)

        walk(payload)
        body_text = "\n".join(plain_texts).strip()
        if not body_text and html_texts:
            body_text = html_to_plain_text("\n".join(html_texts))
        return body_text, files

    def create_thread_draft_and_label(
        self,
        thread_id: str,
        to_email: str,
        subject: str,
        rfc_message_id: str,
        reply_body: str,
        status_label: str,
    ) -> str:
        """Create a Gmail reply draft in the original thread and apply triage status labels."""
        msg = EmailMessage()
        msg["To"] = to_email
        msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        if rfc_message_id:
            msg["In-Reply-To"] = rfc_message_id
            msg["References"] = rfc_message_id
        msg.set_content(reply_body)

        encoded_msg = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        draft = (
            self.service.users()
            .drafts()
            .create(userId="me", body={"message": {"raw": encoded_msg, "threadId": thread_id}})
            .execute()
        )

        # Replace any stale AI status labels so the latest turn status is always unambiguous
        status_label_ids = {
            canonical: self.get_or_create_label(mapped_name)
            for canonical, mapped_name in self.label_map.items()
        }
        processed_id = self.get_or_create_label(self.processed_label)
        chosen_id = status_label_ids.get(status_label, status_label_ids["AI-Escalation"])
        remove_ids = [lid for lid in set(status_label_ids.values()) if lid != chosen_id]

        self.service.users().threads().modify(
            userId="me",
            id=thread_id,
            body={"addLabelIds": [chosen_id, processed_id], "removeLabelIds": remove_ids},
        ).execute()

        return draft["id"]
