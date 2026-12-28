from __future__ import annotations

import base64
import re
import socket
import threading
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Dict, List, Optional, Set, Tuple
from functools import partial

import httplib2

from app.gmail_quota import counted_request, identity_keys

from app.email_parser import (
    extract_email_address,
    extract_external_media_links,
    extract_order_id_hints,
    html_to_plain_text,
    is_aika_feedback_envelope,
    is_website_support_form,
    parse_aika_feedback,
    parse_website_form_submission,
    should_skip_message,
    strip_quoted_reply,
    form_recipient,
)

# These OAuth scopes can include sending capabilities. Draft-only is enforced
# by this application's API calls, not by the absence of gmail.send alone.
DRAFT_ONLY_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
]

STATUS_LABELS = ("AI-Draft-Ready", "AI-Need-Order-ID", "AI-Escalation")
PROCESSED_LABEL = "AI-Processed"


class _NoPostRetryHttp(httplib2.Http):
    """A lost response can follow a successful Gmail write. Never replay it here."""

    def request(self, uri, method='GET', body=None, headers=None,
                redirections=httplib2.DEFAULT_MAX_REDIRECTS, connection_type=None):
        if str(method or 'GET').upper() not in ('GET', 'HEAD', 'OPTIONS'):
            previous = self.follow_redirects
            try:
                self.follow_redirects = False
                return super().request(uri, method=method, body=body, headers=headers,
                                       redirections=0, connection_type=connection_type)
            finally:
                self.follow_redirects = previous
        return super().request(uri, method=method, body=body, headers=headers,
                               redirections=redirections, connection_type=connection_type)

    def _conn_request(self, conn, request_uri, method, body, headers):
        if str(method).upper() in ('GET', 'HEAD', 'OPTIONS'):
            return super()._conn_request(conn, request_uri, method, body, headers)

        try:
            if conn.sock is None:
                conn.connect()
            conn.request(method, request_uri, body, headers)
            response = conn.getresponse()
            content = response.read()
        except socket.gaierror:
            conn.close()
            raise httplib2.ServerNotFoundError(f"Unable to find the server at {conn.host}") from None
        except Exception:
            conn.close()
            raise

        response = httplib2.Response(response)
        content = httplib2._decompressContent(response, content, getattr(self, 'limit_kwargs', {}))
        return response, content


def _make_http() -> _NoPostRetryHttp:
    return _NoPostRetryHttp(timeout=30)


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
        download_images: bool = False,
        download_videos: bool = False,
        max_attachment_bytes: int = 15 * 1024 * 1024,
        max_total_attachment_bytes: int = 20 * 1024 * 1024,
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
        from google_auth_httplib2 import AuthorizedHttp
        import copy
        self._worker_clients=threading.local()
        self._quota_keys=identity_keys(client_id,support_email)
        self._request_builder=partial(counted_request,quota_keys=self._quota_keys)
        self._sync_credentials=copy.copy(creds)
        self._sync_reader=None
        self._document_credentials=copy.copy(creds)
        self._document_reader=None
        self.service = build("gmail", "v1", http=AuthorizedHttp(creds, http=_make_http()),
                             requestBuilder=self._request_builder,cache_discovery=False)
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
        self.download_images = download_images
        self.download_videos = download_videos
        self.max_attachment_bytes = max_attachment_bytes
        self.max_total_attachment_bytes = max_total_attachment_bytes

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

    def list_candidate_page(self, max_results: int, page_token: str = "", received_after_ms: int | None = None) -> Dict[str, Any]:
        query = "in:inbox is:unread -category:promotions -category:social"
        if received_after_ms is not None:
            # Reading a new email in Gmail must not prevent its draft from
            # being prepared. Per-message deduplication still prevents repeats.
            query = f"in:inbox -category:promotions -category:social after:{int(received_after_ms) // 1000}"
        response = self.service.users().threads().list(
            userId="me", q=query,
            maxResults=max_results, pageToken=page_token or None,
        ).execute()
        result = {"thread_ids": [item["id"] for item in response.get("threads", [])],
                  "next_page_token": response.get("nextPageToken", "")}
        if received_after_ms is not None:
            result["thread_versions"] = {item["id"]:item["historyId"] for item in response.get("threads", [])
                                         if item.get("historyId")}
        return result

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
        thread = self.service.users().threads().get(
            userId="me", id=thread_id, format="metadata", metadataHeaders=["In-Reply-To", "References"],
            fields="messages(id,labelIds,payload(headers))",
        ).execute()
        for msg in thread.get("messages", []):
            if "DRAFT" not in msg.get("labelIds", []):
                continue
            headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
            references = (headers.get("in-reply-to", "") + " " + headers.get("references", "")).split()
            if rfc_message_id in references:
                return True
        return False

    def get_latest_message_id(self, thread_id: str) -> str:
        thread = self.service.users().threads().get(
            userId="me", id=thread_id, format="minimal", fields="messages(id,labelIds)",
        ).execute()
        messages = [m for m in thread.get("messages", []) if "DRAFT" not in m.get("labelIds", [])]
        return messages[-1]["id"] if messages else ""

    def label_thread_for_review(self, thread_id: str) -> None:
        label_id = self.get_or_create_label(self.label_map["AI-Escalation"])
        self.service.users().threads().modify(userId="me", id=thread_id,
                                            body={"addLabelIds": [label_id]}).execute()

    def fetch_thread_context(self, thread_id: str, listed_revision=None) -> Dict[str, Any]:
        """Fetch full thread history, run anti-loop pre-filters, clean bodies, and extract images/videos."""
        from app.review_attachments import mirrored_thread
        thread = mirrored_thread(self.support_email, thread_id, listed_revision) if listed_revision else None
        if thread is None:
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

        latest_parts = None
        if is_aika_feedback_envelope(latest_headers, self.support_email):
            latest_parts = self._parse_parts(latest_msg["id"], latest_msg.get("payload", {}), collect_media=False)
        skip, reason = should_skip_message(latest_headers, support_email=self.support_email,
                                           body=latest_parts[0] if latest_parts else "")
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
            body_text, _ = (latest_parts if is_latest and latest_parts else
                            self._parse_parts(msg["id"], msg.get("payload", {}), collect_media=False))
            aika = parse_aika_feedback(msg_headers, body_text, self.support_email)
            if is_latest:
                from app.away_receipt import receipt
                from app.review_attachments import file_parts
                if receipt({'subject':msg_headers.get('subject'), 'body':body_text}) and not file_parts(msg.get('payload',{})):
                    return {'skip':True, 'reason':'away_receipt', 'latest_message_id':msg['id']}
            from app.email_parser import customer_evidence_body
            cleaned_body = customer_evidence_body(body_text)

            for hint in extract_order_id_hints(cleaned_body):
                order_hints.add(hint)
            for link in extract_external_media_links(body_text):
                if link not in external_media_links:
                    external_media_links.append(link)

            if aika or is_website_support_form(msg_headers):
                parsed_form = aika or parse_website_form_submission(body_text)
                if parsed_form:
                    website_form.update(parsed_form)
                    if parsed_form.get("order_number"):
                        for hint in extract_order_id_hints(parsed_form["order_number"]):
                            order_hints.add(hint)

            sender_addr = extract_email_address(msg_headers.get("from", ""))
            from_support = sender_addr == self.support_email or "SENT" in msg.get("labelIds", [])
            role = "support" if from_support and not aika else "customer"
            turns.append(
                {
                    "id": msg["id"],
                    "role": role,
                    "human_reply": bool(aika) or msg_headers.get("auto-submitted", "no").lower() in ("", "no"),
                    "to":msg_headers.get("to",""),
                    "from": aika.get("customer_email") or msg_headers.get("from", ""),
                    "reply_to":msg_headers.get("reply-to",""),
                    "subject": msg_headers.get("subject", ""),
                    "date": msg_headers.get("date", ""),
                    "received_ms": int(msg.get("internalDate") or 0),
                    "body": cleaned_body,
                }
            )
            if role == 'customer':
                from app.review_attachments import file_parts
                for index, part in enumerate(file_parts(msg.get('payload', {}))):
                    attachments.append({'message_id':msg['id'],'index':index,'filename':part['filename'],
                        'mime_type':part.get('mimeType','application/octet-stream'),
                        'size':int((part.get('body') or {}).get('size',0))})

        subject = latest_headers.get("subject", "")
        for hint in extract_order_id_hints(subject):
            order_hints.add(hint)

        raw_sender = latest_headers.get("from", "")
        raw_sender_email = extract_email_address(raw_sender)
        reply_to_email = raw_sender
        customer_email = raw_sender_email
        manual_reason = ""
        latest_aika = parse_aika_feedback(latest_headers, body_text, self.support_email) if latest_parts else {}
        if latest_aika:
            customer_email = reply_to_email = latest_aika["customer_email"]
        elif is_website_support_form(latest_headers):
            # Only the latest trusted gateway message may override To. Old
            # form fields must never override a customer's subsequent reply.
            latest_form = parse_website_form_submission(body_text)
            customer_email = form_recipient(latest_headers,latest_form,self.support_email)
            if customer_email:
                reply_to_email = formataddr((latest_form.get("customer_name", ""), customer_email))
            else:
                manual_reason = "website_form_missing_customer_email"
                reply_to_email = ""

        excluded = {"TRASH", "SPAM", "DRAFT", "CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL"}
        if not latest_aika:
            excluded.add("SENT")
        from app.stability_scope import scope_context
        return scope_context({
            "skip": False,
            "thread_id": thread_id,
            "latest_message_id": latest_msg["id"],
            "latest_received_ms": int(latest_msg.get("internalDate") or 0),
            "automatic_inbox_eligible": ("INBOX" in latest_msg.get("labelIds",[]) and
                not set(latest_msg.get("labelIds",[])).intersection(excluded)),
            "rfc_message_id": latest_headers.get("message-id", ""),
            "subject": subject,
            "sender": reply_to_email,
            "sender_email": customer_email,
            "manual_review_reason": manual_reason,
            "order_id_hints": sorted(order_hints),
            "website_form": website_form,
            "external_media_links": external_media_links,
            "turns": turns,
            "attachments": attachments,
        },self.support_email)

    def _parse_parts(
        self, message_id: str, payload: Dict[str, Any], collect_media: bool
    ) -> Tuple[str, List[Dict[str, Any]]]:
        plain_texts: List[str] = []
        html_texts: List[str] = []
        files: List[Dict[str, Any]] = []

        downloaded = 0
        downloaded_count = 0

        def walk(part: Dict[str, Any]) -> None:
            nonlocal downloaded, downloaded_count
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
                record = {"filename": filename, "mime_type": mime, "size": size}
                supported = (mime.startswith("image/") and getattr(self, "download_images", False)) or (mime.startswith("video/") and getattr(self, "download_videos", False))
                maximum = getattr(self, "max_attachment_bytes", 15 * 1024 * 1024)
                total = getattr(self, "max_total_attachment_bytes", 20 * 1024 * 1024)
                if not supported:
                    record["download_status"] = "model_cannot_inspect"
                elif size > maximum or downloaded + size > total or downloaded_count >= 3:
                    record["download_status"] = "size_limit"
                elif size < self.min_attachment_bytes:
                    record["download_status"] = "below_minimum"
                elif att_id:
                    att = (
                        self.service.users()
                        .messages()
                        .attachments()
                        .get(userId="me", messageId=message_id, id=att_id)
                        .execute()
                    )
                    data = att.get("data", "")
                    remaining = min(maximum, total - downloaded)
                    if len(data) > (remaining + 2) // 3 * 4 + 8:
                        record["download_status"] = "size_limit"
                    else:
                        raw_bytes = base64.urlsafe_b64decode(data)
                        if len(raw_bytes) <= remaining:
                            record.update(bytes=raw_bytes, size=len(raw_bytes), download_status="downloaded")
                            downloaded += len(raw_bytes)
                            downloaded_count += 1
                        else:
                            record["download_status"] = "size_limit"
                else:
                    record["download_status"] = "no_attachment_id"
                files.append(record)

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
        partial_attachments: bool=False,
    ) -> str:
        """Create a Gmail reply draft in the original thread and apply triage status labels."""
        msg = EmailMessage()
        msg['X-Ikarao-Draft-Source'] = 'agent-v1'
        msg['X-Ikarao-Editable-Body'] = 'v2'
        msg['X-Ikarao-Attachment-Processing'] = 'partial-v1' if partial_attachments else 'complete-v1'
        from app.mailboxes import sender, current
        if current.get():
            msg['From']=sender(self)
        msg["To"] = to_email
        msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        if rfc_message_id:
            msg["In-Reply-To"] = rfc_message_id
            msg["References"] = rfc_message_id
        # Internal summaries belong in the Agent result, not customer-facing
        # reply content. Refuse malformed notes rather than leaking them.
        customer_body = re.sub(r"^\s*\[INTERNAL NOTE:.*?\]\s*\n\s*---\s*\n", "", reply_body, count=1, flags=re.S)
        if customer_body.lstrip().startswith("[INTERNAL NOTE") or not customer_body.strip():
            raise RuntimeError("unsafe_or_empty_customer_draft")
        from app.review_mail import set_plain_body
        if current.get():
            from app.mail_display import DEFAULT_SIGNOFF
            from app.workbench_compose import join_signature, signature_fields
            from app.feature_routes import personal_store
            c=current.get()
            uid=c.job_actor or c.actor_id
            sig=signature_fields(personal_store().settings(uid) if uid else {})['signature']
            customer_body=join_signature(customer_body.removesuffix('\n\n'+DEFAULT_SIGNOFF),sig)
            msg['X-Ikarao-Signature']=base64.urlsafe_b64encode(sig.encode()).decode()
            msg['X-Ikarao-Quote-Length']='0'
            import hashlib
            msg['X-Ikarao-Body-Hash']=hashlib.sha256(customer_body.encode()).hexdigest()
        set_plain_body(msg,customer_body)

        from app.mailboxes import recheck
        recheck()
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

    # Human review actions. The automatic Agent has no tool for sending mail.
    def create_workbench_mail(self, headers, body, signature, channel):
        from app.review_mail import create_mail
        return create_mail(self,headers,body,signature,channel)

    def list_review_drafts(self, page_token: str = '') -> dict:
        from app.review_mail import list_drafts
        return list_drafts(self, page_token)

    def read_review_draft(self, draft_id: str) -> dict:
        from app.review_mail import read_draft
        return read_draft(self, draft_id)

    def read_review_draft_bundle(self, draft_id: str) -> dict:
        from app.review_mail import read_draft_bundle
        return read_draft_bundle(self, draft_id)

    def read_review_draft_light(self, draft_id: str) -> dict:
        from app.review_mail import read_draft
        return read_draft(self, draft_id, light_thread=True)

    def update_review_draft(self, draft_id: str, revision: str, body: str, options: dict | None = None) -> dict:
        from app.review_mail import update_draft
        return update_draft(self, draft_id, revision, body, options)

    def prepare_review_send(self, draft_id: str, revision: str, thread_revision: str) -> dict:
        from app.review_mail import validate_send
        return validate_send(self, draft_id, revision, thread_revision)

    def send_review_draft(self, draft_id: str, revision: str, thread_revision: str) -> dict:
        from app.review_mail import send_draft
        return send_draft(self, draft_id, revision, thread_revision)

    def prepare_review_snapshot(self,draft_id,revision,thread_revision,body,options=None,preloaded=None):
        from app.review_mail import prepare_snapshot
        return prepare_snapshot(self,draft_id,revision,thread_revision,body,options,preloaded=preloaded)

    def check_sent_marker(self,thread_id,marker):
        thread=self.service.users().threads().get(userId='me',id=thread_id,format='metadata',
            metadataHeaders=['X-Ikarao-Delivery']).execute()
        for m in thread.get('messages',[]):
            if 'SENT' in m.get('labelIds',[]) and m.get('threadId')==thread_id and any(
                    h.get('name','').lower()=='x-ikarao-delivery' and h.get('value','').strip()==marker
                    for h in m.get('payload',{}).get('headers',[])):
                return {'message_id':m['id'],'thread_id':thread_id}

    def send_review_snapshot(self,draft_id,revision,thread_revision,raw):
        from app.review_mail import send_snapshot
        return send_snapshot(self,draft_id,revision,thread_revision,raw)

    def prepare_manual_reply(self,thread_id,expected_message_id):
        from app.review_mail import prepare_supplement
        return prepare_supplement(self,thread_id,pending=True,expected_message_id=expected_message_id)

    def prepare_manual_supplement(self,thread_id):
        from app.review_mail import prepare_supplement
        return prepare_supplement(self,thread_id)

    def search_review_threads(self, query: str = '', page_token: str = '') -> dict:
        from app.review_mail import search_threads
        return search_threads(self, query, page_token)

    def read_review_thread(self, thread_id: str) -> dict:
        from app.review_mail import read_thread
        return read_thread(self, thread_id)

    def list_workbench_threads(self, state: str, query: str = '', page_token: str = '') -> dict:
        from app.mailbox_workflow import list_threads
        return list_threads(self, state, query, page_token)

    def find_workbench_draft(self, thread_id: str, rfc_id: str) -> dict | None:
        from app.mailbox_workflow import find_agent_draft
        return find_agent_draft(self, thread_id, rfc_id)

    def read_workbench_attachment(self, thread_id: str, message_id: str, index: int) -> dict:
        from app.review_attachments import read_attachment
        return read_attachment(self, thread_id, message_id, index)

    def read_archived_thread(self, thread_id):
        from app.mail_sync import fetch_thread
        return fetch_thread(self, thread_id)

    def worker_client(self,lane):
        """Even sequential work may move pool threads. Keep each transport thread-owned."""
        clients=getattr(self._worker_clients,'clients',None)
        if clients is None:
            clients=self._worker_clients.clients={}
        if lane not in clients:
            import copy
            from google_auth_httplib2 import AuthorizedHttp
            from googleapiclient.discovery import build
            reader=copy.copy(self)
            credentials=copy.copy(self._sync_credentials)
            http=AuthorizedHttp(credentials,http=_make_http())
            reader.service=build('gmail','v1',http=http,requestBuilder=self._request_builder,cache_discovery=False)
            reader._label_cache={}
            reader._document_reader=reader
            clients[lane]=reader
        return clients[lane]

    def reset_worker_client(self, lane):
        """Discard only this thread's broken transport before the next call."""
        clients = getattr(getattr(self, '_worker_clients', None), 'clients', {})
        worker = clients.pop(lane, None)
        if worker is None:
            return
        try:
            service = worker.service
            close = getattr(service, 'close', None) or getattr(getattr(service, '_http', None), 'close', None)
            if close:
                close()
        except Exception:
            # A failed close must not mask the original transport error.
            pass

    def sync_reader(self):
        return self.worker_client('mirror')

    def archive_retry_one(self,tid):
        from app.mail_sync import retry_one
        return retry_one(self,tid)

    def archive_sync_page(self, query, token=''):
        from app.mail_sync import sync_page
        return sync_page(self, query, token)

    def archive_history_changes(self, history_id, token=''):
        from app.mail_sync import changes
        return changes(self, history_id, token)

    def prepare_document_files(self, context):
        from app.document_reading import prepare_context
        # Independent HTTP connection so a large attachment cannot monopolize
        # the transport used to open a thread, find a draft, or finish a save.
        if self._document_reader is None:
            from google_auth_httplib2 import AuthorizedHttp
            from googleapiclient.discovery import build
            from types import SimpleNamespace
            http=AuthorizedHttp(self._document_credentials,http=_make_http())
            self._document_reader=SimpleNamespace(support_email=self.support_email,
                service=build('gmail','v1',http=http,requestBuilder=self._request_builder,cache_discovery=False))
        return prepare_context(self._document_reader, context)

    def search_customer_threads(self, thread_id, page_token=''):
        from app.customer_history import search
        return search(self, thread_id, page_token)
