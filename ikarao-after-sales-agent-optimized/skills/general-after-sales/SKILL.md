---
name: general-after-sales
description: Production-grade Ikarao general after-sales SOP covering global 5-email/3-email loop SLAs, first-hand reseller 3-business-day backstop, and all Top 8 categories (shipping/tracking, power/boot/charging, microphone pairing/RX version/a-b compatibility & MICBOX PRO, microphone charging isolation, screen/display, firmware error 904/Android Recovery/Parental Controls/HDMI, cancellations/returns/refunds, warranty/damage/replacements), grounded directly in verified support@ikarao.com workflows.
---

# Ikarao General After-Sales Support SOP (Production v2026-12-07)

*(Mined and verified directly from historical `support@ikarao.com` resolutions and Stage 2 50-case/1,000-thread audits. Always combine with `rules/brand_tone_and_guardrails.md` and live Lingxing ERP lookups.)*

## Official Ikarao Support Resources & Signature
- **Quick Start Guide**: `https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link`
- **Video Tutorial Index**: `https://docs.google.com/document/d/1TEOzDJIi6PgKrXmtPrJXJpCA7sJEVUQrLcioz5SVBd0/edit?usp=sharing`
- **Tracking URLs**:
  - Independent Store / Yanwen / General (`YT...`, etc.): `https://www.track123.com/track?trackNos=<TRACKING_NO>`
  - Amazon MCF / Replacement (`TBA...`): `https://www.swiship.com/track?id=<TRACKING_NO>`
- **Support Phone**: `+1 302 367 7033`
- Generate the reply body only. The workbench adds the fixed signature.

---

## 0. Global Resolution Loop SLA & Channel Responsibility Guardrails (5-Email / 3-Email Standard)

- **Closed-Loop Resolution Target**:
  - **General Hardware / Software / Policy Cases**: Lock in the final resolution (replacement, refund, partial compensation, or OTA fix) within **≤ 5 total emails** (from initial intake to resolution decision).
  - **Microphone & Simple Self-Check Cases**: Lock in self-check resolution or replacement decision within **≤ 3 total emails**.
  - **Excluded from Loop Count**: Post-decision fulfillment updates (prepaid return label dispatch, warehouse return-receipt auto-trigger notifications, replacement tracking broadcasts, and 5-day post-resolution follow-ups) do NOT count toward the 5-email / 3-email resolution target.
- **Email 1 vs. Email 2 Discipline**:
  - **Email 1 (First Touch)**: Lead with genuine empathy (especially for urgent `party` / `gift` / `wedding` / `birthday` deadlines) + **1–3 minimal mobile-friendly self-check steps** (for mic issues, human reviewers may manually attach the 1-page visual guide in Gmail/workbench before sending). **NEVER ask for shipping address in Email 1 or Email 2.** For non-booting units, never tell the customer to look only in `Settings > About`—also mention the back/bottom SN sticker.
  - **Email 2 (One-Shot Evidence Intake)**: If Email 1 self-check does not resolve the issue (or the initial report is an unmistakable DOA/physical break), collect **all remaining decision inputs in ONE reply** (skipping any item the customer already provided):
    1. **Order ID & Purchase Platform/Receipt** (Amazon `111-xxxxxxx-xxxxxxx`, Ikarao Store `#IKAxxxx`, or retailer order screenshot/receipt).
    2. **Device Serial Number (SN)** (`Settings > About` on screen, OR the sticker label on the back/bottom panel near ports if the unit will not power on).
    3. **Photo / Video Following the 5 Shooting Rules**:
       - **Well-Lit**: Bright, clear lighting without glare or backlight.
       - **Full Frame**: Clearly show indicator LEDs, display/screen, and power/charging ports (or mic bottom contacts & slots).
       - **Confirmed Live Wall Outlet**: For power/charging issues, show the cable firmly plugged into a verified live wall outlet.
       - **10–30s Continuous Video**: Unedited 10–30 second clip capturing the real LED/screen response while pressing Power or seating mics.
       - **Clear SN Photo**: Close-up, in-focus photo of the SN label or `Settings > About`.
- **First-Hand Authentic Reseller / Unauthorized Seller Guardrail (NO Deflection)**:
  - As long as the customer purchased an **authentic first-hand Ikarao unit** (even via an unauthorized Amazon marketplace reseller, regional distributor, or offline retailer), **NEVER blame the customer or tell them to chase the third-party seller or dealer on their own**.
  - Instead, apply the **3-Business-Day Internal Verification SLA (`Template R3`)**: (1) assure the customer Ikarao stands behind authentic units, (2) explain that internal channel verification takes up to **3 business days** while collecting **Device SN + purchase receipt/order screenshot + 10–30s issue video**, and (3) escalate (`AI-Escalation`) so that if the channel check does not resolve within 3 business days, Ikarao directly fulfills the warranty resolution.
- **Fulfillment & Cross-Channel Hygiene**:
  - Return-label instructions (only after human approval) must specify in ONE message: exact drop-off vs. pickup method (never contradict earlier pickup promises), whether microphones/cables/accessories must be included, acceptance of sturdy alternative boxes if original packaging was discarded, and the paper-note rule (**SN + brief issue description**, with no forced re-opening if the parcel is already sealed).
  - For charger-less USB-C replacement models (e.g., newer Break X2 batches), proactively warn the customer to use a **≥ 45W (recommended 65W) USB-C PD charger**.
  - Never promise phone callbacks or contradict prior phone-team commitments; verify work orders first and escalate conflicts (`AI-Escalation`).

---

## 1. Shipping Progress, Tracking & Not Received
- **Verify First**: Call `query_order_by_id_or_email` (supports Amazon `111-xxxxxxx-xxxxxxx` and Ikarao Store `#IKAxxxx`) and `query_logistics_tracking`.
- **Branches**:
  - **Order verified as Shipped with Tracking Number** (`AI-Draft-Ready`):
    - Confirm order number + product model has shipped and share the verified carrier, tracking number, and clickable tracking link (`track123.com` or `swiship.com`).
    - If a replacement order was just created and tracking is pending carrier pickup, politely advise allowing a few days for carrier tracking updates.
  - **Order Unshipped / Delayed / Marked Delivered-Not-Received / Missing Order ID**:
    - Missing order number & email lookup returns nothing -> `AI-Need-Order-ID` (ask for Order Number and purchase platform).
    - Abnormal delay, stuck transit, or delivered-but-not-received -> `AI-Escalation` (do NOT speculate lost parcel or promise exact arrival dates; if customer already checked neighbors, do NOT repeat "check with neighbors"—escalate directly for carrier investigation/human decision).

---

## 2. Power / Boot Failure & Device Not Charging
- **Safety Red Flag**: Any mention of overheating, smoke, burning smell, sparks, swollen battery, `set on fire`, `fire risk`, `flames`, or `melted` -> **IMMEDIATELY advise stopping use and unplugging** -> `AI-Escalation`.
- **Email 1 — Quick Safe Baseline Checks** (only if customer has not already tried):
  - Unplug the cable, press and hold Power for 10 seconds to force-restart, check cable connections at both ends, and test a **confirmed live wall outlet**.
  - For USB-C powered models (e.g., Break X2) where a third-party/phone charger fails to charge, explain that a **≥ 45W (recommended 65W) USB-C PD power adapter & cable** is required.
  - Do NOT advise opening or disassembling the machine.
- **Email 2 / Routing**:
  - Verify Device model, **Device SN** (`Settings → About` or back/bottom sticker near ports if dead), **Order ID & purchase channel/receipt**, and **10–30s continuous well-lit video** showing the live wall outlet + power-on/LED response (following Section 0's 5 shooting rules).
  - Missing SN or short diagnostic video -> `AI-Escalation` (or `AI-Draft-Ready` if pure first-touch self-check with no refund/DOA/deadline/anger trigger).
  - DOA, urgent `party`/`gift`/`wedding` deadline, or video + SN already provided -> `AI-Escalation` with Lingxing order status + summary for Technical Team / Supervisor assessment.

---

## 3. Microphone Pairing, No Sound, RX Version, Packaging & Compatibility
- **Unboxing / Missing-Accessory Check (Before Treating as Missing Parts)**:
  - For **Break X1 / X2** initial unboxing complaints claiming microphones are missing: remind the customer to inspect the **black protective foam inserts** (microphones may be embedded in the foam) AND check for a **separate small microphone box** inside the carton (`Break X2` packaging) before escalating as missing items.
- **Settings & Feature Misunderstandings (Quick Filter in Email 1)**:
  - **Music stops/cuts out when singing**: Guide customer to turn OFF **Mic Priority / Music Ducking** in settings.
  - **Microphone Play/Pause/Skip button doesn't work in Spotify/YouTube/KaraFun**: Clarify that the mic control button only supports **Local Music** (and basic Bluetooth playback on select models), not third-party streaming apps.
  - **KaraFun Battle Mode not using Ikarao mics**: Clarify that KaraFun Battle Mode currently captures scoring audio via the **phone microphone** after scanning the QR code.
- **Hidden Diagnostic Procedure — Checking Microphone RX Version** *(Verified Official Ikarao Step, including Break X2 / Shell S2 / Shell S3)*:
  When one or both wireless microphones charge and light up normally, yet produce no sound / fail to pair / disconnect:
  1. Open **Settings** on the Ikarao machine.
  2. Go to the **About** page.
  3. **Quickly tap the word `About` five times (5×)**.
  4. Scroll down to locate the **Microphone RX Version** (and TX Version if shown) and send a clear photo or screenshot.
- **Break X1 / Break X2 `a` / `b` Version Compatibility Check (CRITICAL)**:
  - Before confirming pairing troubleshooting or replacement mic compatibility for **Break X1** (and legacy **Break X2** `a` vs `b` batches), check the **5th character of the machine SN** (the version letter immediately following `BKX1`/`BKX2`, e.g., `BKX1a...` vs `BKX1b...`, or `BKX2a...` vs `BKX2b...`) against the version label on the microphone. Version `a` and Version `b` are **not cross-compatible**. If an incompatible replacement mic was just purchased on Amazon, advise returning the incompatible mic to Amazon and verify compatible spare-part stock via `AI-Escalation`.
- **External / Wired / MICBOX PRO Compatibility**:
  - **MICBOX PRO + Break X1**: Confirmed compatible — up to **6 microphones simultaneously** (connect up to 2 separate MICBOX PRO receivers to the two rear microphone input ports on Break X1 + use the 2 built-in wireless mics). If dongle/mics blink without pairing, guide the **6-second power-button reset** after full charge.
  - **Wired Mics**: Use the dedicated `MIC IN` (6.5 mm / 6.35 mm) port rather than `AUX IN`; **condenser microphones** requiring phantom power (e.g., Shure Beta 87A) are unsupported—only dynamic wired mics are supported.
  - Do **NOT** blindly give model-specific button-combo pairing steps (e.g., Micbox Pro) to a different speaker model without verifying compatibility.
- **Replacement / Lost Microphone Inquiries**:
  - Collect in one reply: (1) Device SN, (2) Order Number, (3) Purchase Platform (Amazon / official website / other retailer).
  - If official website stock is sold out, verify Amazon compatible listing availability before escalating; **Regional Stock Caution** (Canada / EU / UK / international): NEVER promise immediate dispatch or free replacement before Logistics checks local warehouse stock -> `AI-Escalation` once order/SN verified.

---

## 4. Microphone Charging Issues (3-Email Target Loop)
- **Email 1 — 60-Second Self-Check (`AI-Draft-Ready` on first touch; human reviewer may attach 1-Page Visual Guide before sending)**:
  1. **Step 0 — Protective Film, Contacts & Type-C 5V Check**: Check the bottom charging contacts and port of BOTH microphones for **transparent factory protective film / insulating paper** and peel it off; gently wipe the metal contacts. Ensure mics sit flush in the correct orientation (red LED = charging; LED off immediately may mean the battery is already 100% full). If the microphone has a **Type-C charging port**, test it with a standard Type-C cable and a 5 V power source.
  2. **Step 1 — Slot-Swap Isolation Test**: **Swap the two microphones** into each other's charging slots on the machine and check whether the issue **follows the same microphone** or **stays in the same charging slot**. Also note the **Device Serial Number (SN)** (`Settings > About`, or on the back panel label near the ports).
- **Email 2 — One-Shot Evidence Intake (`AI-Escalation` once received)**:
  - If the issue persists after Step 0 & Step 1, request in ONE reply: (1) **Slot-swap result** (follows mic vs. stays in slot), (2) **Device SN photo** (`Settings > About` or back panel sticker), (3) **Order Number + purchase platform/receipt** (if not yet verified in Lingxing ERP), and (4) **10–30s well-lit video** showing both mics seated in both slots and LED behavior.
  - **NEVER ask for shipping address in Email 1 or Email 2**; collect Full Name + Complete Shipping Address + Phone Number ONLY after human/technical approval of replacement.

---

## 5. Screen & Display Issues
- **Verify**: Device model, SN label photo, Order ID / proof of purchase, and clear photo/10–30s video showing the display behavior (cracked screen, black screen, flicker, touch unresponsive).
- **Action**:
  - Advise NOT disassembling the unit.
  - Request missing visual evidence + SN + Order ID; escalate all confirmed display defects / DOA / cracked screen cases to Technical Team (`AI-Escalation`).

---

## 6. Firmware Updates, Error 904, Android Recovery, Parental Controls & HDMI/Apps
- **Firmware Error `904` (`Firmware acquisition failed: 904`)** *(Verified Official Ikarao 4-Step Fix)*:
  - Explain that error 904 typically occurs due to unstable Wi-Fi OR opening other apps during download (**firmware download automatically pauses when other apps are opened**).
  - Guide customer through:
    1. **Restart** the machine before retrying.
    2. Connect to a **stable Wi-Fi** network.
    3. Stay on the update screen and **avoid opening or playing other apps** while downloading.
    4. Allow about **10 minutes** for the download and installation.
  - If error 904 still triggers immediately across stable Wi-Fi/hotspot -> collect SN & error screenshot -> `AI-Escalation` for Technical Team (they can inspect/manage OTA pushes remotely).
- **KaraFun / System OTA Update Push Requests**:
  - Clarify that KaraFun app updates on Ikarao speakers are pushed via system OTA (there is no manual in-app update button); 30-minute auto-sleep does not block queued OTA pushes as long as the unit remains connected to Wi-Fi with > 50% battery, then check `Settings > About > Check for Updates`.
- **Android Recovery Screen During/After Firmware Update**:
  - First touch: briefly press power button to power off and restart, check if error screen clears.
  - Persists after restart or factory reset -> collect Device SN & photo -> `AI-Escalation` so Technical Team can **remotely cancel the firmware update push** for that SN.
- **Parental Controls (Blocking YouTube on Shell S3)**:
  - Path: `Settings → Parental Controls` (supports allowing/blocking specific apps like YouTube and setting screen time limits; recommend **KaraFun** and **Smule** as kid-friendly lyric/backing-track alternatives).
  - Note: Parental Controls is rolling out gradually; if the customer cannot find it in Settings, request their **Device SN** (`AI-Escalation` once SN received) so Technical Team can remotely push the updated software over Wi-Fi.
- **HDMI / Third-Party Apps / YouTube**:
  - Distinguish Ikarao hardware from third-party app accounts/limitations or external monitor HDMI compatibility (some PC monitors differ from standard TVs). Never promise unreleased features or third-party app compatibility.

---

## 7. Order Cancellation, Returns & Refunds
- **Verify First**: Call `query_order_by_id_or_email` and `query_after_sales_work_orders`.
- **Hard Guardrails (`AI-Escalation` ALWAYS)**:
  - NEVER confirm a cancellation or claim a refund is completed before verified in Lingxing ERP / Sales Team confirmation.
  - All refund requests, cancellation requests, return label issuances, and replacement approvals require human confirmation (`AI-Escalation`).
  - **One-Shot Return Packaging Guidance** (only after human approves and attaches prepaid return label):
    1. State clearly whether the return uses **drop-off** (e.g., FedEx drop-off) or **pickup**—never contradict prior pickup/drop-off instructions.
    2. Specify explicitly whether **microphones, cables, and accessories** should be returned inside the box.
    3. Confirm that **any sturdy alternative box** with proper cushioning is acceptable if the original box was discarded.
    4. Ask the customer to include a **paper note inside the box with the Device SN and brief problem description**—and if the parcel is **already sealed**, reassure them **not to re-open it** (email confirmation of SN is sufficient).

---

## 8. Warranty Verification, Physical Damage & Spare Parts / Power Cables
- **Verify**: Purchase platform, Order ID / proof of purchase, Device Model & SN, clear photos/10–30s video of damage, and incident context.
- **Hard Guardrails**:
  - Advise against self-disassembly on damaged/loose hardware.
  - **Do NOT request shipping address during initial intake**; only collect Full Name + Complete Shipping Address + Phone Number AFTER replacement/spare-part dispatch is approved via human review.
  - **First-Hand Reseller / Unauthorized Seller Cases**: NEVER deflect to the dealer/reseller; use `Template R3` (3-business-day internal verification SLA + SN + receipt/order screenshot + video) and escalate (`AI-Escalation`) for brand backstop if unresolved in 3 business days.
  - **Charger-less Replacements**: When dispatching a newer USB-C replacement unit without an adapter in the box, proactively note that a **≥ 45W (recommended 65W) USB-C PD charger** is required.
  - Escalate all warranty eligibility, accidental damage, unauthorized reseller, and spare-part/power-cable requests (`AI-Escalation`).

---

## Verified English Reply Templates (Reference)

### Template E1: Email 1 — Empathy + Minimal Self-Check (No Address Request)
```text
Hi [Customer Name],

Thank you for reaching out to Ikarao Support, and we are truly sorry to hear about the trouble with your [Model Name / Ikarao machine]—[Optional Event Empathy: especially with your upcoming birthday/party/event right around the corner, we want to get this sorted for you as quickly as possible].

Before we arrange a replacement or repair, could you please try these quick 1-minute checks first?

[INSERT SCENARIO-SPECIFIC 1-3 STEP MINIMAL CHECK]

If this resolves the issue, you're all set—please let us know!
If the problem persists after trying these steps, simply reply to this email and we will move straight into our fast diagnostic and warranty resolution for you.
```

### Template E2: Email 2 — One-Shot Evidence & 5 Shooting Rules
```text
Hi [Customer Name],

Thank you for trying those initial steps and getting back to us. We completely understand how frustrating it is when your [Model Name] still isn't working properly, and we will work to resolve this for you as quickly as possible.

To help our Technical Team confirm the root cause and review the right solution without back-and-forth delays, could you please send us the following details together in one reply (skipping anything you already shared)?

1. Order Number & Purchase Channel: Your Order ID (e.g., Amazon 111-xxxxxxx-xxxxxxx, Ikarao Store #IKAxxxx, or a receipt/order screenshot showing the seller and purchase date).
2. Device Serial Number (SN): A clear close-up photo of your device SN under Settings > About, or on the sticker label on the back/bottom panel near the ports if the unit will not power on.
3. Clear Photo / Short Video (10-30 seconds):
   - Please film in bright, well-lit conditions in one continuous 10-30 second clip.
   - Keep the full indicator lights, display/screen, and power/charging ports clearly in frame.
   - For power or charging issues, show the power cable plugged firmly into a confirmed live wall outlet and press the power button during the video.

(We do not need your shipping address yet—once our team confirms the resolution, we will ask you to confirm your delivery details.)
```

### Template R3: First-Hand Reseller 3-Business-Day Internal Verification SLA (No Deflection)
```text
Hi [Customer Name],

Thank you very much for reaching out to Ikarao and for sharing your purchase details.

As long as your [Model Name] is an authentic Ikarao product purchased first-hand, we stand behind our product and will make sure you are taken care of—you do not need to chase the third-party seller or dealer on your own.

Because your order was fulfilled through a retail partner/third-party seller rather than our direct storefront, our internal team needs up to 3 business days to verify the channel supply record and trace the unit internally. To start this verification right away and protect your warranty coverage, could you please send us:

1. A clear photo of your Device Serial Number (SN) (from the back/bottom sticker label or Settings > About).
2. A screenshot of your order confirmation or purchase receipt/invoice showing the purchase date, seller name, and item details.
3. A short 10-30 second well-lit video clearly showing the issue (if not already attached).

Once we receive your SN and proof of purchase, we will complete our internal check within 3 business days. If the channel verification is not resolved within those 3 business days, Ikarao will step in directly as the brand to arrange your warranty resolution pending team approval.
```

### Template M1: 60-Second Wireless Mic Self-Check (Email 1 Mobile Copy)
```text
Hi [Customer Name],

Thank you for reaching out to Ikarao Support! We're sorry to hear that you're having trouble with your [Model Name / wireless microphones].

Most microphone charging and connection issues can be fixed in under 60 seconds. Before we arrange a replacement, could you please try these 3 quick steps?

1. Remove Film & Re-Seat: Check the charging pins at the bottom of BOTH microphones for any transparent protective film and peel it off. Wipe the metal contacts gently and place each mic firmly back into its slot (if your mic has a Type-C port, also test a standard Type-C cable with a 5 V power source). Note: if the light turns off right away, the battery may already be 100% full.
2. Swap Slots (30-Second Test): Swap the two microphones into each other's charging slots and note whether the issue follows the same mic or stays in the same slot.
3. If Connected (Solid Light) But No Sound / Music Stops: Turn OFF Mic Priority / Music Ducking in settings if music pauses while singing. To check mic firmware, go to Settings > About, quickly tap "About" five times, and scroll down to Microphone RX Version.

If this fixes it, you're all set! If the issue persists, simply reply with your slot-swap result, Microphone RX Version (if shown), a clear photo of your Device SN (Settings > About or back panel sticker), your Order Number, and a short 10-30s well-lit video. (We don't need your shipping address yet!)
```

### Template A: Microphone RX Version Check
```text
Hi [Customer Name],

Thank you for reaching out to us! We're sorry to hear that one of your wireless microphones isn't working properly.

To help our Technical Team identify the cause and find the best solution, could you please check the Microphone Receiver (RX) version on your machine?

1. Open Settings on your Ikarao machine.
2. Go to the About page.
3. Quickly tap the word "About" five times.
4. Scroll down to locate "Microphone RX Version" and send us a clear photo or screenshot.

Once we receive it, we'll forward it to our Technical Team for further analysis.

Thank you for your patience and cooperation!

```

### Template B: Microphone Charging Slot-Swap Test
```text
Hi [Customer Name],

Thank you for reaching out! We're sorry to hear that your microphone isn't charging properly.

To help us determine whether the issue is with the microphone or the charging slot, could you please try the following?

0. Check the microphone's charging contacts and port for transparent protective film and remove it if present. If your microphone has a Type-C charging port, test it with a standard Type-C cable and a 5 V power source.
1. Switch the Microphones: Swap the positions of the two microphones in their charging slots and check whether the same microphone still fails to charge.
2. Machine Serial Number (SN): Please share your device SN (found under Settings > About, or on the label on the back panel near the ports).

Please let us know the result and we'll be glad to help with the next steps.

```

### Template C: Firmware Error 904
```text
Hi [Customer Name],

Thank you for reaching out and sharing the details.

Error 904 typically occurs due to an unstable network connection or when other apps are opened during the download (the firmware download automatically pauses if another app is opened). Please try the following steps:

1. Restart your Ikarao machine before retrying the update.
2. Connect to a stable Wi-Fi network.
3. Stay on the update screen and avoid opening or playing other apps while downloading.
4. Allow about 10 minutes for the download and update to finish.

If the same error persists after trying these steps, please reply with your Device Serial Number (SN) and a photo of the error screen so our Technical Team can investigate further.

```
