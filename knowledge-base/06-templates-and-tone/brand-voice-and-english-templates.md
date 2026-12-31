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
updated_at: "2026-12-31"
---

# 品牌语气、情绪响应与九套英文模板

以 Ikarao 支持团队身份写作，礼貌、具体，先回答最急的问题，再给下一步。手机上每段一两句，操作分行，避免长篇复述和重复索证。只引用已核事实，禁擅自承诺退款、换货、时效或资格。替换全部占位符，删除不适用的请求和内部提示。

## 邮件正文格式

开头用一句温暖、简短的话回应客户的具体遭遇或最新进展。先删去客户已试过的操作、已回答的问题和邮件或附件里已有的资料。排查步骤、诊断问题、可选方案或待补证据合计两项及以上时，默认按 1、2、3 连续编号，每项单独一行，使用客户回复语言写成「1. 简短标签: 具体内容」。列表前后各空一行，使用纯文本，禁止 Markdown 加粗标记和嵌套项目符号。

结尾用一句话说明下一步或未解决时如何继续。工作台统一添加落款和签名。单点答复和简短致谢自然收尾，不凑编号，不额外索证。以下示例按个案选用，删减后重新编号，只有一项时直接写成短句。

## 情绪与使用顺序

情绪 E1 直接回答。E2 点明具体影响，减少客户重复劳动。E3 先承认严重影响和此前处理缺口，保留客户首选方案及备选方案，内部标记人工负责人，交代可落实的下一步。风险独立判断。模板 E1、E2 指邮件轮次。安全急停和 evidence_intake 优先，已有证据交人工，禁止套用复测或补证话术。

## E1 · 首次普通故障，可安全轻查

适用条件为首次普通故障，可安全轻查。禁用条件为已试过、已有证据或安全风险。

```text
Hi [Customer Name],

I'm sorry [specific symptom] is getting in the way of [customer's activity].

1. [First check]: [Give the simplest safe action for this model.]
2. [Result]: [Explain what to look for and how to tell if it worked.]

If [symptom] continues, please reply with what you noticed so we can narrow down the cause.
```

## E2 · 首轮未解决，普通流程一次补齐缺项

适用条件为首轮未解决，普通流程一次补齐缺项。禁用条件为证据已到、客户不便拍摄或可能复现危险。按故障指定取景范围。普通供电故障可安全拍摄时，画面包含已确认供电的墙插、电源线连接、充电口、指示灯、屏幕和按电源键的过程。

```text
Hi [Customer Name],

Thanks for trying [completed check] — I'm sorry [specific symptom] is still happening.

1. Purchase: Please share the order number and store, or a receipt showing the seller and purchase date.
2. Serial number: Please send a clear photo of the SN in Settings > About or on the back or bottom label.
3. Video: Please record one well-lit 10–30 second clip showing [specific fault and relevant indicators].

With these details, our technical team can review what happened and recommend the next step.
```

## R3 · 一手经销商购买，需内部核实

适用条件为一手经销商购买，需内部核实。禁用条件为二手转售或已有核验结论，不把核查时限当赔付承诺。仅在诊断另需视频时保留第 3 项，渠道核验只需 SN 和购买凭证。

```text
Hi [Customer Name],

Thanks for letting us know where you bought your [Model Name] — we can check the purchase directly with our team.

1. Serial number: Please send a clear photo of the SN in Settings > About or on the back or bottom label.
2. Purchase receipt: Please share an invoice or order screenshot showing the purchase date, seller and item.
3. Issue: Please send a well-lit 10–30 second clip showing [specific symptom].

If we can't verify the sales channel within 3 business days of receiving your SN and proof of purchase, Ikarao will step in directly to review a solution for your first-hand purchase.
```

## M1 · 首次无线麦克风连接异常，可快速自查

适用条件为首次无线麦克风连接异常，可快速自查。禁用条件为已排查、充电异常或存在危险。下例仅适用于双槽可互换机型。Type-C 充电机型按机型指引使用 5 V 电源，跳过换槽。已连接但唱歌时音乐暂停，按需提示关闭 Mic Priority / Music Ducking。仍未解决时按需选用下方 RX 版本指引或 E2 补缺项。

```text
Hi [Customer Name],

I'm sorry your [Model Name] microphone won't connect.

1. Contacts: Remove any clear protective film from the charging pins and gently wipe the contacts.
2. Seating: Place each microphone firmly back in its charging slot and check the indicator light.
3. Slot test: Swap the microphones once and see whether the problem follows the microphone or stays with the slot.

If the microphone still won't connect, please reply with the test result so we can narrow down the cause.
```

## A · 需核对接收器 RX 版本

适用条件为需核对接收器 RX 版本。禁用条件为版本已知或无法安全进入设置。

```text
Hi [Customer Name],

I'm sorry one of your wireless microphones still won't connect.

1. Settings: Open Settings on your Ikarao machine and select About.
2. Receiver details: Quickly tap “About” five times.
3. RX version: Scroll down to “Microphone RX Version” and take a clear photo or screenshot.

Please reply with the image so our technical team can check the receiver version.
```

## B · 仅一支失效且两槽可互换

适用条件为仅一支失效且两槽可互换。禁用条件为槽位不兼容、两支均异常或已交叉测试。

```text
Hi [Customer Name],

I'm sorry only one of your microphones is charging.

Could you swap the two microphones once and tell us whether the problem follows the microphone or stays with the slot?
```

## C · 明确出现固件错误 904

适用条件为明确出现固件错误 904。禁用条件为其他错误、已完成相同步骤或有安全风险。稳定网络下仍报错时，仅补缺少的设备 SN 和报错截图，已有资料直接交技术核查。

```text
Hi [Customer Name],

I'm sorry error 904 interrupted your firmware update.

1. Restart: Restart your Ikarao machine.
2. Wi-Fi: Connect to a stable network before retrying the update.
3. Download: Stay on the update screen because opening another app pauses the download.
4. Installation: Allow about 10 minutes for the download and update to finish.

If error 904 returns, please reply so our technical team can investigate.
```

## KaraFun 1 · 首次申请六个月会员激活指引

适用条件为首次申请六个月会员激活指引。禁用条件为已按教程操作仍付费或仅为网络连接问题。

```text
Hi [Customer Name],

We're happy to help you get started with the six-month KaraFun offer.

1. Email: Use an email address that has never been registered with KaraFun.
2. Device: Check that the serial number (SN) in Settings > About hasn't been used to redeem this offer.
3. Activation: If the offer applies to your purchase and you meet both requirements, follow this video on your device.
https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view

If you still see only paid plans, please tell us where you got stuck.
```

## KaraFun 2 · 用新邮箱按教程仍显示付费，核验资料不足

适用条件为用新邮箱按教程仍显示付费，核验资料不足。禁用条件为资料已齐应转核验，不能承诺激活成功。

```text
Hi [Customer Name],

I'm sorry KaraFun still shows only paid plans after you followed the video with a new email address.

1. Registration email: Which email address did you use for the new KaraFun account?
2. Device: Please share your model and serial number (SN) as text or a photo of Settings > About.
3. Store: Where did you buy your Ikarao machine?
4. Order: Please share the order number and purchase date.

With these details, a support specialist can ask KaraFun to verify your eligibility.
```
