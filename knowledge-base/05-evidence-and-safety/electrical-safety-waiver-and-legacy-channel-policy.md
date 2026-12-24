---
id: "evidence-electrical-safety-waiver-and-legacy-channel"
title: "非官方渠道电气安全豁免与第三方/老款麦芯片兜底政策（待定标）"
domain: "05-evidence-and-safety"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "manual_escalation"
status: "review"
gate_tier: "red"
approved_by: "pending"
source_id: ["historical-dec-welcome-audit-30", "internal-brand-guardrails", "code-emotion-safety-priority"]
source_ref: ["05-evidence-and-safety/safety-compliance-and-triage.md", "04-policies-and-orders/warranty-and-channel-backstop.md"]
updated_at: "2026-12-24"
---

# 非官方渠道电气安全豁免与第三方/老款麦芯片兜底政策（待定标）

## 电气安全红线与绿色通道

客户从 Amazon 二手拍卖商购入 Break X2，报告过热、拔电时冒火花、充电线熔化（`1a28671761bc7237`）。所有渠道立即触发 P5 安全急停，先保护人身安全，免等核单或豁免审批。

- **立即停用、停止充电并远离。** 仅在无需靠近或触碰故障机、受损线材且能安全操作时拔电。仍有紧急危险时先撤离并联系当地应急服务。禁止通电复现、拍视频或要求客户靠近、触碰、搬动设备。
- **无接触取证。** 仅复用已有的安全距离照片、熔毁外观照及 SN 照片。SN 可从包装或购买记录查找，缺失也立即升级，严禁要求翻转带电设备。
- **暂停退运。** 锂电池和烧毁件有运输风险，未经安全负责人批准，严禁要求客户寄回隐患机或熔毁线材。

## 安全事件需管理层分别签核

- [待定标] 电气安全事件是否豁免非官方渠道或二手拍卖渠道限制。
- [待定标] 是否免寄回原机，在书面或已有照片确认安全处置后直接走绿色通道换新。用 `ELECTRICAL_SAFETY_FAST_TRACK` 提交人工复核，未获批不得承诺豁免、处置或换新。

## eBay / 第三方真机与老款停产麦芯片兜底

- **质量故障或配件兼容性客诉中，严禁向客户推销官翻机（Refurbished）。** 适用于第三方真机和停产麦芯片个案（`1a27b64187c821bf`）。
- 排除安全风险后，先核机型及主机 SN 第 5 位字母（适用机型的 a/b 频段互不兼容）。在 `Settings > About` 连点 `About` 5 次查看 `Microphone RX Version`，静态照片或文字即可，免拍视频。
- [待定标] 由管理层明确第三方渠道真机与已停产老款麦芯片的统一兜底方案，包括原厂替代件、跨代升级折抵及部分退款上限。核准前不承诺适配、库存或金额。
