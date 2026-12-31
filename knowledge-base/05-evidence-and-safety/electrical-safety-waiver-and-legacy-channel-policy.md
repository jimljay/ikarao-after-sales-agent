---
id: "evidence-electrical-safety-waiver-and-legacy-channel"
title: "非官方渠道电气安全豁免与第三方/老款麦芯片兜底政策"
domain: "05-evidence-and-safety"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "manual_escalation"
status: "ready"
gate_tier: "red"
approved_by: "human"
source_id: ["historical-dec-welcome-audit-30", "internal-brand-guardrails", "code-emotion-safety-priority", "historical-hitl-dec30-31-95-edits"]
source_ref: ["05-evidence-and-safety/safety-compliance-and-triage.md", "04-policies-and-orders/warranty-and-channel-backstop.md", "schema/trusted_sources.json"]
updated_at: "2026-12-31"
---

# 非官方渠道电气安全豁免与第三方/老款麦芯片兜底政策

## 电气安全红线与绿色通道

客户从 Amazon 二手拍卖商购入 Break X2，报告过热、拔电时冒火花、充电线熔化（`1a28671761bc7237`）。所有渠道立即触发 P5 安全急停，先保护人身安全，免等核单或豁免审批。

- **立即停用、停止充电并远离。** 仍有紧急危险时先撤离并联系当地应急服务。危险尚未解除时，严禁要求客户靠近、触碰、拔电、搬动、打包或寄回设备及线材，禁止通电复现或拍视频。
- **无接触取证。** 仅复用已有的安全距离照片、熔毁外观照及 SN 照片。SN 可从包装或购买记录查找，缺失也立即升级，严禁要求翻转带电设备。
- **暂停退运。** 锂电池和烧毁件有运输风险，未经安全负责人批准，严禁要求客户寄回隐患机或熔毁线材。

## 安全事件需管理层分别签核

- 用 `ELECTRICAL_SAFETY_FAST_TRACK` 提交人工复核。非官方渠道或二手拍卖渠道限制能否豁免、是否免寄回、如何安全处置、是否换新均须分别签核。未获批不得承诺，已有照片或书面处置记录不能代替审批。

## 危险解除且获批后的 FedEx 退运

仅当安全负责人已确认危险解除、物品符合承运要求且人工已批准该个案退运，才可提供以下指引。任一条件未满足，继续暂停退运，严禁要求触碰、拔电、装箱或交寄。

核实 FedEx 预付退货面单已提供后，告知客户仅装入获准退回的物品。未封箱时在箱内附手写纸条，注明 SN 和简短故障描述。已封箱则邮件确认 SN，无需拆箱。贴好预付面单后送至 FedEx 交寄点（drop-off），保留追踪凭证。

## eBay / 第三方真机与老款停产麦芯片兜底

- **质量故障或配件兼容性客诉中，严禁向客户推销官翻机（Refurbished）。** 适用于第三方真机和停产麦芯片个案（`1a27b64187c821bf`）。
- 排除安全风险后，先核机型及主机 SN 第 5 位字母（适用机型的 a/b 频段互不兼容）。在 `Settings > About` 连点 `About` 5 次查看 `Microphone RX Version`，静态照片或文字即可，免拍视频。
- 第三方渠道真机与已停产老款麦芯片转管理层核定原厂替代件、跨代升级折抵及部分退款上限。核准前不承诺适配、库存或金额。
