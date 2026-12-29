---
name: app-6month-activation
description: Handle customer inquiries about activating the complimentary 6-month KaraFun VIP/Premium built-in App membership on Ikarao devices (Shell S1/S2/S3, Break X1/X2, etc.), including eligibility guidance, existing-account handling, failed-redemption escalation to KaraFun, and connection errors.
---

# Built-in App (KaraFun) 6-Month Free VIP Membership SOP (Top 1 Issue)

*(Grounded directly in verified `support@ikarao.com` historical support workflows.)*

## Official Links & Signature Details
- **Step-by-Step KaraFun Activation Video Tutorial**:
  `https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view`
- **Ikarao Quick Start Guide**:
  `https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link`
- **Support Phone**: `+1 302 367 7033`

## Eligibility for initial redemption only

Only use these steps for a current request to redeem the offer. Skip them for updates, warranty registration, payment cancellation and already diagnosed account conflicts.
To claim the complimentary **6-month KaraFun VIP / Premium membership**, BOTH conditions must be met:
1. **New KaraFun Email Address**: The customer must use an email address that has **never been registered with KaraFun before**. (The offer is strictly for new KaraFun accounts.)
2. **Unredeemed Device Serial Number (SN)**: The device SN (found under **Settings → About** on the machine) must **not** have previously been used to redeem this offer.

*(Note: No special speaker firmware update is required to follow this activation procedure.)*

---

## Decision Tree & Routing Rules

### Branch A: Initial Activation Inquiry ("How do I activate?" / asks us to activate)
- **Label**: `AI-Draft-Ready`
- **Action**:
  - On first contact, explain both requirements (an email never registered with KaraFun and an unredeemed device SN). Eligibility depends on region, seller, promotion and device. Never promise entitlement. If the offer applies and both conditions are met, guide the customer through the official KaraFun Activation Video Tutorial (`https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view`).
  - **K_SIGNUP** (01.1 and 01.2) — Avoid the asterisk (`*`) in the registration password. If Sign Up stalls, remove any asterisk and retry. Never request a password or verification code. The customer does not need to enter the SN manually. After registration, follow the activation screen and check full-song playback.
  - If a new account still shows only paid options after these steps, follow Branch C.
  - Match the customer's language (English by default; French/German/etc. if they wrote in that language).

### Branch B: Customer Already Has an Existing KaraFun Account (Asks for Exception)
- **Label**: `AI-Draft-Ready`
- **Action**:
  - Politely explain that the complimentary 6-month offer is reserved for **new KaraFun accounts** and cannot be applied to an existing KaraFun account.
  - Only for an initial redemption with an unredeemed SN, explain how to use an email never registered with KaraFun. Include the verified tutorial and the K_SIGNUP reminder to avoid an asterisk (`*`) in the password. No special firmware update is needed. Never promise an exception or ask for credentials.

### Branch C: Followed Tutorial With a New Email, Still Only Sees Paid Subscription / No Free Option
First check what details are already present in the email thread, readable attachments and human-verified notes.
If self-service activation still fails after the eligibility steps, use the official KaraFun verification handoff below. Ask only for missing verification details, then prepare the case for a human agent to contact KaraFun Support directly.

#### C1. Missing Required Verification Details
If sign-up itself is still blocked, use K_SIGNUP first (remove the asterisk `*` and retry privately). Never ask for passwords or verification codes. Once registration succeeds, do not ask the customer to register again or pay to test the offer.

For **Membership Redemption Verification**, reuse the thread, readable attachments and verified notes. Ask only for missing fields among these six:
1. **KaraFun Registration Email** (the new email address used)
2. **Device Model & Clear SN** (text or photo of **Settings → About**)
3. **Purchase Platform** (Amazon, official website, or another retailer), **Order Number**, and **Purchase Date**

- **Label**: `AI-Need-Order-ID` (if Order Number/Platform is required and missing from available evidence) or `AI-Draft-Ready` (if only SN / Registration Email is missing).
- **Action** — Request only the missing details. Explain that a specialist can ask KaraFun to verify eligibility once the information is complete. Do not claim a handoff or activation has occurred.

#### C2. All Verification Details Collected (Ready for KaraFun Team Verification)
- **Label**: `AI-Escalation`
- **Special Note for Third-Party / Non-Official Resellers (e.g., eBay / independent store)**:
  - Gently note that for non-official sellers there is a possibility the SN may have been used previously, **but do NOT draw conclusions or deny the offer prematurely**—always confirm we will check the SN status with the official KaraFun team first.
- **Draft Reply**. Thank the customer for the details and explain that the next step is for a support specialist to ask the official KaraFun team to verify the device's redemption status and eligibility.
- **Internal Note (Chinese)**: Include the structured handoff fields (`Registration Email`, `Device Model`, `Device SN`, `Purchase Platform`, `Order Number`, `Purchase Date`, plus the outstanding manual check) so the human agent can send the `Membership Redemption Verification` email to KaraFun Support directly.

### Branch D: KaraFun App Connection Error (`Cannot connect to KaraFun`)
- **Label**: `AI-Draft-Ready` (or `AI-Escalation` if customer already supplied both SN and error video)
- **Action**:
  - Check that Wi-Fi is stable. If the router offers separate 2.4 GHz and 5 GHz Wi-Fi networks and both are available on the device, try each band and report whether KaraFun connects reliably on either one.
  - Apologize for the connection trouble and ask for (1) **Device SN** (`Settings → About`) and (2) a **short video** showing the KaraFun connection error, so our Technical Team can investigate.

For **standalone firmware/OTA update issues, Error `904`, or the Android Recovery screen**, follow Section 6 of [General After-Sales SOP](../general-after-sales/SKILL.md). When the customer has already supplied the device SN and an Error `904` screenshot, route to `AI-Escalation`.

---

## Verified Reference Templates (English)

### Template 1: Standard First-Touch Activation Reply (Branch A)
```text
Dear friend,

Thank you for contacting the Ikarao support team.

The six-month KaraFun offer has two requirements:

1. You will need an email address that has never been registered with KaraFun before.
2. Your device serial number (SN, found in Settings > About) must not have previously redeemed this offer.

If the offer applies to your purchase and you meet both requirements, follow this video on your device. Choose a password without an asterisk (*) when signing up. You do not need to enter the SN manually.
https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view

After you register, follow the activation screen and try playing a full song. If you still see only paid options, please reply and let us know.
```

### Template 2: Requesting Verification Details for KaraFun Escalation (Branch C1)
```text
Thank you for trying the steps. I'm sorry you still see only paid options. A support specialist can ask KaraFun to verify eligibility.

Could you send the following missing details?
[Include only missing fields: registration email, device model, SN from Settings > About, purchase platform, order number, purchase date.]

Please keep your password and verification codes private.
```
