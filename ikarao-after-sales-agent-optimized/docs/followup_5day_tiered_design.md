# 5-Day No-Reply Tiered Auto Follow-Up — Architecture & MVP Design

## 1. Purpose & Alignment
Historical case audits (2026-12-04 review of 50 core threads) showed that many `E1`/`E2` tickets stall silently after support sends troubleshooting steps, OTA push instructions, or return/shipping guidance—resulting in unresolved customer issues, silent churn, or missed advocacy opportunities.

This document defines the architecture and MVP for a **5-Day No-Reply Tiered Auto Follow-Up** scanner (`app/followup_scanner.py`) aligned with Ikarao's existing architecture:
- **Gmail Draft-Only Scope**: Never calls `gmail.send` / `users.drafts.send` in automated jobs. Generates Gmail drafts via `GmailServiceClient.create_thread_draft_and_label` (or local review-queue records) for human inspection in `/workbench`.
- **SQLite Idempotency & Auditability**: Follows `SQLiteStateStore` / `ReviewArchive` patterns with an isolated `followup_records` table and cooldown window.
- **Compliance Redline Gate**: Every generated draft is validated by `inspect_draft_reply_compliance()` before queuing.

---

## 2. Eligibility Rules (Silence Detector)
A thread is eligible for follow-up **only if ALL** of the following hold:
1. **Last Message From Support**: The latest non-draft message in the thread was sent by `support@ikarao.com` (`role == "support"` or `is_support == True`).
2. **5-Day Silence Threshold (`>= 120 hours`)**: `now_ts - last_message_ts >= 5 * 86400` seconds (432,000s).
3. **Exclude Auto-Replies, Bounces & Automated Senders**:
   - Skip if any message headers/metadata match `should_skip_message()` rules (auto-submitted, OOO, bulk/junk precedence, `noreply`/`mailer-daemon`/`postmaster@`, delivery status notifications).
4. **Exclude Open Disputes, Legal Threats & Safety Escalations**:
   - Run `analyze_customer_emotion_and_risk()` across the thread.
   - If `SAFETY_RISK` or `DISPUTE_RISK` (legal/chargeback/BBB/FTC/fraud/1-star threats) is present, or `emotion_level == "E3"`, **exclude** from automated follow-up (these belong to dedicated human/supervisor handling, not automated check-in templates).
5. **Exclude Opt-Out / Unsubscribe Requests**:
   - Skip if any customer turn expresses opt-out / stop-contacting intent (e.g., `unsubscribe`, `stop emailing`, `do not contact`, `leave me alone`, `no more emails`) or if the customer email/thread is marked opted-out in `FollowupStore`.
6. **Idempotency & Cooldown Guard**:
   - Skip if `(thread_id, last_message_id)` already has a recorded follow-up in `followup_records`. A `draft_not_created` record permits another attempt.
   - Skip if `thread_id` is currently within an active `cooldown_until > now_ts` window (default cooldown: 14 days / `14 * 86400`s) or already has an open follow-up draft pending human review.
7. **Valid Customer Recipient**:
   - Must have a valid non-ignored customer email address (`valid_customer_email`).
   - Resolve the recipient from the current website form with `form_recipient`. A conflict between a Shopify form email and `Reply-To` skips the thread with `form_recipient_mismatch`.
8. **Exclude Closed Refunds**:
   - A confirmed refund closes the case for follow-up (`refund_closed`). A later confirmed replacement can make the thread eligible again.

---

## 3. 3-Tier Follow-Up Classification
Eligible threads are deterministically classified into one of three tiers:

| Tier Key | Name | Trigger Condition | Goal & Tone |
| :--- | :--- | :--- | :--- |
| `high_nps_advocacy` | **Tier 3: High-NPS Advocacy & Tips** | Thread shows confirmed resolution or strong praise/high satisfaction (e.g., `"works great"`, `"over the moon"`, `"love this"`, `"awesome"`, `"5 star"`, `"recommend"`, without unresolved fault markers). | Thank the customer warmly, share helpful feature/KaraFun/party usage tips, and offer a **strictly compliant** organic sharing touchpoint (e.g., inviting them to share karaoke moments with friends/family). **STRICTLY NO** review incentives, cashbacks, gift cards, or quid-pro-quo discounts. |
| `resolved_care` | **Tier 2: Resolved / Delivered Care Check-In** | Customer previously confirmed resolution (`RESOLUTION_CONFIRMATION` without `UNRESOLVED_MARKERS`), or support confirmed replacement shipment or delivery without subsequent complaint. A tracking number alone does not qualify. | Warm care check-in confirming the machine/replacement is still running smoothly and inviting them to reach out if any new questions come up. |
| `unconfirmed_check_in` | **Tier 1: Unconfirmed / Silent Check-In** | Default for silent threads where support gave troubleshooting steps, OTA push instructions, or evidence requests and the customer has not replied in 5+ days. | Polite, low-friction check-in asking whether the previous steps worked or if they still need help (including a quick reminder of one-step options if stuck). |

---

## 4. Strict Safety & Compliance Baseline
1. **NEVER Auto-Send**:
   - `FollowupScanner` has **no** send method and **never** imports or invokes `send_review_draft`, `users.messages.send`, or `users.drafts.send`.
   - Output targets are strictly:
     - `dry_run=True` (default): scan & classify only, returning candidate list and draft previews without writing Gmail drafts or marking idempotency records.
     - `dry_run=False`: create a Gmail draft via the injected `draft_creator` callback when the support message has an RFC `Message-ID` header or the thread context supplies `rfc_message_id`. If both are absent, save the draft locally with `queue_reason="missing_rfc_message_id"`. Without a callback, save to the local review queue. Both paths record `(thread_id, last_message_id, tier, draft_id)` in SQLite `followup_records`.
   - `generate_followup_draft()` returns the body only. The human review send flow applies the chosen signature once.
   - `DraftNotCreatedError` records `draft_not_created` and allows a retry. Other callback exceptions record `draft_failed` and keep the reservation because a Gmail draft may already exist.
2. **Global Kill Switch**:
   - Controlled via `enabled: bool = False` (and env var `FOLLOWUP_AUTO_ENABLED=false` by default). When disabled, `run()` immediately returns `{"enabled": False, "scanned": 0, "drafts_created": 0, ...}` with zero side effects.
3. **Compliance Redline Gate**:
   - Every generated follow-up draft is checked with `inspect_draft_reply_compliance(draft_body)`. Any non-empty violation aborts draft creation for that thread and records status `blocked_compliance`.
4. **Language Localization**:
   - Uses `detect_language` from `app/reply_quality.py` on customer turns to select localized templates (English default, plus supported languages such as `de`, `fr`, `es`, `it`, `nl`, `pt`, `zh`, `ja`, `ko`, falling back cleanly to English).

---

## 5. MVP Data Model (`FollowupStore` SQLite Schema)
Stored in SQLite (e.g. `.data/followups.db` or configured `path`):
```sql
CREATE TABLE IF NOT EXISTS followup_records (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    last_message_id TEXT NOT NULL,
    tier TEXT NOT NULL,
    draft_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,          -- includes 'draft_creation_pending', 'draft_created', 'draft_not_created', 'draft_failed', 'queued', 'blocked_compliance'
    created_at REAL NOT NULL,
    cooldown_until REAL NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_followup_thread_msg
    ON followup_records(thread_id, last_message_id);
CREATE INDEX IF NOT EXISTS idx_followup_cooldown
    ON followup_records(thread_id, cooldown_until DESC);

CREATE TABLE IF NOT EXISTS followup_optouts (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
```

---

## 6. Integration Roadmap (Phase 3B / Stage 2 Rollout)
- **Phase 3A (Current MVP)**: Standalone deterministic module `app/followup_scanner.py` + unit tests `tests/test_followup_scanner.py` + design spec.
- **Phase 3B / Operator Rollout**:
  - Wire optional `/cron/scan-followups` (authenticated via `x-cron-secret`, gated by `FOLLOWUP_AUTO_ENABLED`) and `/workbench` review filter (`AI-Followup-Draft`) once Stage 2 pilot sign-off is complete.
  - Add operator metrics (tier counts, reply-back rate, resolution confirmation rate) to `ReviewArchive`.
