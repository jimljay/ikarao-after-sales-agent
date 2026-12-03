---
name: general-after-sales
description: Production-grade Ikarao general after-sales SOP covering all Top 8 categories (shipping/tracking, power/boot/charging, microphone pairing/RX version & MICBOX PRO, microphone charging isolation, screen/display, firmware error 904/Android Recovery/Parental Controls/HDMI, cancellations/returns/refunds, warranty/damage/replacements), grounded directly in verified support@ikarao.com workflows.
---

# Ikarao General After-Sales Support SOP (Production v2026-11-30)

*(Mined and verified directly from historical `support@ikarao.com` resolutions. Always combine with `rules/brand_tone_and_guardrails.md` and live Lingxing ERP lookups.)*

## Official Ikarao Support Resources & Signature
- **Quick Start Guide**: `https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link`
- **Video Tutorial Index**: `https://docs.google.com/document/d/1TEOzDJIi6PgKrXmtPrJXJpCA7sJEVUQrLcioz5SVBd0/edit?usp=sharing`
- **Tracking URLs**:
  - Independent Store / Yanwen / General (`YT...`, etc.): `https://www.track123.com/track?trackNos=<TRACKING_NO>`
  - Amazon MCF / Replacement (`TBA...`): `https://www.swiship.com/track?id=<TRACKING_NO>`
- **Support Phone**: `+1 302 367 7033`
- **Standard Sign-off**:
  ```text
  Best regards,
  Ikarao Team
  ```

---

## 1. Shipping Progress, Tracking & Not Received
- **Verify First**: Call `query_order_by_id_or_email` (supports Amazon `111-xxxxxxx-xxxxxxx` and Ikarao Store `#IKAxxxx`) and `query_logistics_tracking`.
- **Branches**:
  - **Order verified as Shipped with Tracking Number** (`AI-Draft-Ready`):
    - Confirm order number + product model has shipped and share the verified carrier, tracking number, and clickable tracking link (`track123.com` or `swiship.com`).
    - If a replacement order was just created and tracking is pending carrier pickup, politely advise allowing a few days for carrier tracking updates.
  - **Order Unshipped / Delayed / Marked Delivered-Not-Received / Missing Order ID**:
    - Missing order number & email lookup returns nothing -> `AI-Need-Order-ID` (ask for Order Number and purchase platform).
    - Abnormal delay, stuck transit, or delivered-but-not-received -> `AI-Escalation` (do NOT speculate lost parcel or promise exact arrival dates; route to Logistics Team).

---

## 2. Power / Boot Failure & Device Not Charging
- **Verify**: Device model, Device SN (`Settings → About` or product label on bottom/back), Order ID & purchase channel (verify in Lingxing ERP), short video (10–30s) showing power-on attempt / blinking LED / charging indicator, when it started, and steps already tried.
- **Safety Red Flag**: Any mention of overheating, smoke, burning smell, sparks, or swollen battery -> **IMMEDIATELY advise stopping use and unplugging** -> `AI-Escalation`.
- **Safe Baseline Checks (only if customer has not already tried)**:
  - Check power cable/outlet connection and try a different wall outlet.
  - Do NOT advise opening or disassembling the machine.
- **Routing**:
  - Missing SN or short diagnostic video -> `AI-Escalation` (or `AI-Draft-Ready` if pure first-touch evidence intake with no refund/anger trigger) asking clearly for: (1) Device SN photo, (2) short video showing power-on/charging LED behavior.
  - Video + SN already provided or persistent failure -> `AI-Escalation` with Lingxing order status + summary for Technical Team assessment.

---

## 3. Microphone Pairing, No Sound, Receiver (RX) & MICBOX PRO Compatibility
- **Hidden Diagnostic Procedure — Checking Microphone RX Version** *(Verified Official Ikarao Step, including Break X2 / Shell S2 / Shell S3)*:
  When one or both wireless microphones charge and light up normally, yet produce no sound / fail to pair / disconnect:
  1. Open **Settings** on the Ikarao machine.
  2. Go to the **About** page.
  3. **Quickly tap the word `About` five times (5×)**.
  4. Scroll down to locate the **Microphone RX Version** and send a clear photo or screenshot.
- **Model & Accessory Compatibility Rules**:
  - **MICBOX PRO + Break X1**: Confirmed compatible — up to **6 microphones simultaneously** (connect up to 2 separate MICBOX PRO receivers to the two rear microphone input ports on Break X1 + use the 2 built-in wireless mics).
  - **Break X1 built-in wireless microphones**. Confirm whether the existing setup uses version `a` or `b` before suggesting a spare microphone or pairing reset. If the version or compatibility is unclear, ask for the device SN and a photo of the microphone's version marking for Technical Team confirmation.
  - Do **NOT** blindly give model-specific button-combo pairing steps (e.g., Micbox Pro) to a different speaker model without verifying compatibility.
- **Replacement / Lost Microphone Inquiries**:
  - Collect: (1) Device SN, (2) Order Number, (3) Purchase Platform (Amazon / official website / other retailer).
  - **Regional Stock Caution** (especially Canada / EU / UK): NEVER promise immediate dispatch or free replacement before Logistics Team checks local warehouse stock (stock transfers may be required). -> `AI-Escalation` once order/SN verified.

---

## 4. Microphone Charging Issues
- **Step 0 — Charging contacts and power**. Check for transparent factory insulating film covering the microphone's charging contacts or port and remove it if present. If the microphone has a Type-C charging port, test with a standard Type-C cable and a 5 V power source before the slot-swap test.
- **Verified Step 1 — Slot-Swap Isolation Test** (`AI-Draft-Ready` on first touch):
  1. **Swap the two microphones** into each other's charging slots on the machine and check whether the same microphone still fails to charge (determines whether the fault is the microphone or the charging slot).
  2. Provide the **Device Serial Number (SN)** (under `Settings > About`, or on the back panel label near the ports).
- **Step 2 (Persists after swap test)**:
  - Request a short video showing the charging attempt + Order Number (if not yet in Lingxing ERP) -> `AI-Escalation` for Technical Team / replacement review.

---

## 5. Screen & Display Issues
- **Verify**: Device model, SN label photo, Order ID / proof of purchase, and clear photo/video showing the display behavior (cracked screen, black screen, flicker, touch unresponsive).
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
  - **Return Packaging Guidance** (only after human approves and attaches FedEx return label): drop off at FedEx and **include a piece of paper inside the box with the Device SN and problem description**.

---

## 8. Warranty Verification, Physical Damage & Spare Parts / Power Cables
- **Verify**: Purchase platform, Order ID / proof of purchase, Device Model & SN, clear photos/video of damage, and incident context.
- **Hard Guardrails**:
  - Advise against self-disassembly on damaged/loose hardware.
  - **Do NOT request shipping address during initial intake**; only collect Full Name + Complete Shipping Address + Phone Number AFTER replacement/spare-part dispatch is approved via human review.
  - Escalate all warranty eligibility, accidental damage, unauthorized reseller, and spare-part/power-cable requests (`AI-Escalation`).

---

## Verified English Reply Templates (Reference)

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

Best regards,
Ikarao Team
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

Best regards,
Ikarao Team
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

Best regards,
Ikarao Team
```
