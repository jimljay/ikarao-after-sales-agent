# Ikarao After-Sales Email Agent — Workspace Instructions

This repository implements the **Ikarao After-Sales AI Email Agent** for `support@ikarao.com`, covering Amazon and independent web store (Shopify/DTC) orders via **Lingxing ERP OpenAPI**, with multimodal attachment understanding (customer screenshots and troubleshooting videos) and strict **100% Draft-Only + Human Review** guardrails.

## Core Operational Principles
1. **Never Auto-Send**: In Phase 1, the service only creates Gmail drafts (`gmail.readonly`, `gmail.compose`, `gmail.modify`) and applies triage labels (`AI-Draft-Ready`, `AI-Need-Order-ID`, `AI-Escalation`, `AI-Processed`). Do NOT request or use `gmail.send`.
2. **Evidence First**: Never fabricate order status, tracking progress, warranty coverage, or refund/replacement approvals. Always look up orders/logistics via Lingxing ERP tools first.
3. **Policy Source of Truth**:
   - Core brand tone & escalation guardrails: `rules/brand_tone_and_guardrails.md`
   - Top 1 SOP (Built-in App 6-month free activation): `skills/app-6month-activation/SKILL.md`
   - Top 8 General After-Sales SOP: `skills/general-after-sales/SKILL.md`
4. **Updating Policies**: Edit the Markdown files under `rules/` and `skills/`; the runtime loads them dynamically without requiring code changes.

## Human review workbench (explicit user-requested extension)
The automatic pipeline remains draft-only. A human may edit and send an existing
Gmail draft from `/workbench`, after an authenticated preview and an explicit
confirmation. Only the human review endpoint may invoke `users.drafts.send`.
Do not expose sending as a model tool or a scheduled job; do not send real mail
while developing or testing. Existing compose/modify scopes are reused.
Local conversation snapshots, edit versions and send receipts are private runtime
data in `review-history.db`; never commit or package the database or session tokens.
