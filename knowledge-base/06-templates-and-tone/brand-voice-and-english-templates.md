---
id: "templates-and-tone-brand-voice-and-english-templates"
title: "品牌语气、情绪响应与九套英文模板"
domain: "06-templates-and-tone"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_ref: ["../ikarao-after-sales-agent-optimized/rules/brand_tone_and_guardrails.md", "../ikarao-after-sales-agent-optimized/rules/support_workflow.md", "../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md", "../ikarao-after-sales-agent-optimized/skills/app-6month-activation/SKILL.md"]
updated_at: "2026-12-16"
---

# 品牌语气、情绪响应与九套英文模板

以 Ikarao 支持团队身份写作，礼貌、具体，先回答最急的问题，再给下一步。手机上每段一两句，操作分行，避免长篇复述和重复索证。只引用已核事实，禁擅自承诺退款、换货、时效或资格。替换全部占位符，删除不适用的请求和内部提示。

## 情绪与使用顺序

情绪 E1 直接回答。E2 点明具体影响，减少客户重复劳动。E3 先承认严重影响和此前处理缺口，保留客户首选方案及备选方案，内部标记人工负责人，交代可落实的下一步。风险独立判断。模板 E1、E2 指邮件轮次。安全急停和 evidence_intake 优先，已有证据交人工，禁止套用复测或补证话术。

## E1 · 首次普通故障，可安全轻查

适用条件为首次普通故障，可安全轻查。禁用条件为已试过、已有证据或安全风险。

```text
Hi [Customer Name],

Thank you for reaching out to Ikarao Support, and we are truly sorry to hear about the trouble with your [Model Name / Ikarao machine]—[Optional Event Empathy: especially with your upcoming birthday/party/event right around the corner, we want to get this sorted for you as quickly as possible].

Before we arrange a replacement or repair, could you please try these quick 1-minute checks first?

[INSERT SCENARIO-SPECIFIC 1-3 STEP MINIMAL CHECK]

If this resolves the issue, you're all set—please let us know!
If the problem persists after trying these steps, simply reply to this email and we will move straight into our fast diagnostic and warranty resolution for you.
```

## E2 · 首轮未解决，普通流程一次补齐缺项

适用条件为首轮未解决，普通流程一次补齐缺项。禁用条件为证据已到、客户不便拍摄或可能复现危险。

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

## R3 · 一手经销商购买，需内部核实

适用条件为一手经销商购买，需内部核实。禁用条件为二手转售或已有核验结论，不把核查时限当赔付承诺。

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

## M1 · 首次无线麦克风连接异常，可快速自查

适用条件为首次无线麦克风连接异常，可快速自查。禁用条件为已排查、充电异常或存在危险。

```text
Hi [Customer Name],

Thank you for reaching out to Ikarao Support! We're sorry to hear that you're having trouble with your [Model Name / wireless microphones].

Most microphone charging and connection issues can be fixed in under 60 seconds. Before we arrange a replacement, could you please try these 3 quick steps?

1. Remove Film & Re-Seat: Check the charging pins at the bottom of BOTH microphones for any transparent protective film and peel it off. Wipe the metal contacts gently and place each mic firmly back into its slot (if your mic has a Type-C port, also test a standard Type-C cable with a 5 V power source). Note: if the light turns off right away, the battery may already be 100% full.
2. Swap Slots (30-Second Test): Swap the two microphones into each other's charging slots and note whether the issue follows the same mic or stays in the same slot.
3. If Connected (Solid Light) But No Sound / Music Stops: Turn OFF Mic Priority / Music Ducking in settings if music pauses while singing. To check mic firmware, go to Settings > About, quickly tap "About" five times, and scroll down to Microphone RX Version.

If this fixes it, you're all set! If the issue persists, simply reply with your slot-swap result, Microphone RX Version (if shown), a clear photo of your Device SN (Settings > About or back panel sticker), your Order Number, and a short 10-30s well-lit video. (We don't need your shipping address yet!)
```

## A · 需核对接收器 RX 版本

适用条件为需核对接收器 RX 版本。禁用条件为版本已知或无法安全进入设置。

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

## B · 仅一支失效且两槽可互换

适用条件为仅一支失效且两槽可互换。禁用条件为槽位不兼容、两支均异常或已交叉测试。

```text
Hi [Customer Name],

Since one microphone still charges, could you swap the two microphones once and tell us whether the problem follows the microphone or stays with the same slot? That will help us determine which part needs attention.
```

## C · 明确出现固件错误 904

适用条件为明确出现固件错误 904。禁用条件为其他错误、已完成相同步骤或有安全风险。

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

## KaraFun 1 · 首次申请六个月会员激活指引

适用条件为首次申请六个月会员激活指引。禁用条件为已按教程操作仍付费或仅为网络连接问题。

```text
Dear friend,

Thank you for contacting the Ikarao support team.

To claim your 6-month KaraFun VIP membership, please note the following two requirements:

1. You will need an email address that has never been registered with KaraFun before.
2. Your device serial number (SN, found in Settings > About) must not have previously redeemed this offer.

Once you have both ready, please follow our step-by-step video tutorial to activate your membership:
https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view

If you still cannot complete the activation after trying, please feel free to contact us again.

Thank you for your understanding and patience.

Quick Start Guide: https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link
Contact Us: +1 302 367 7033
```

## KaraFun 2 · 用新邮箱按教程仍显示付费，核验资料不足

适用条件为用新邮箱按教程仍显示付费，核验资料不足。禁用条件为资料已齐应转核验，不能承诺激活成功。

```text
Hi [Customer Name],

Thank you for getting back to us. We're sorry to hear that you're still unable to activate your complimentary 6-month KaraFun Premium membership.

We'd be happy to investigate this further and contact the official KaraFun team to verify your membership eligibility. To help us check the activation details, could you please provide the following information (if not already shared)?

1. Registration Email: The new email address you used to register your KaraFun account.
2. Device Serial Number (SN): A clear photo or text of your SN (found under Settings > About).
3. Purchase Platform: Where did you purchase your Ikarao machine (Amazon, our official website, or another retailer)?
4. Order Number & Purchase Date: Your original purchase order number and date of purchase.

Once we receive these details, we'll forward your case to KaraFun for further verification and do our best to help you activate your complimentary membership.

Thank you for your patience and cooperation!
```
