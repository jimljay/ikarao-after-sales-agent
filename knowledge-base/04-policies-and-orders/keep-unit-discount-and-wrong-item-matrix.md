---
id: "policies-keep-unit-discount-and-wrong-item-matrix"
title: "留机折扣阶梯、微瑕部分退款与错发配件一线授权矩阵（待定标）"
domain: "04-policies-and-orders"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "manual_escalation"
status: "review"
gate_tier: "red"
approved_by: "pending"
source_id: ["historical-dec-welcome-audit-30", "internal-brand-guardrails", "historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["04-policies-and-orders/returns-exchanges-and-refunds.md", "05-evidence-and-safety/evidence-intake-and-5-shooting-rules.md"]
updated_at: "2026-12-28"
---

# 留机折扣阶梯、微瑕部分退款与错发配件一线授权矩阵（待定标）

**2026-12-25 政策定稿**　Amazon 故障客户拒绝换新、坚持纯退款时的协商挽留，以及老客户因设备过保（>1 年）或人为损坏申请的复购折扣，均由**人工议价审批**。**AI 严禁自报任何退款或折扣比例、金额。**

## 一线必守的三条规则

1. **主动问留机折扣，必须正面答复。** 未拆箱的 Break X2（`1a27eaf528ae72f5`）客户问能否折价留机。首封回应折扣诉求并提请人工审批，不得只发退货指引。获批后用 `KEEP_UNIT_DISCOUNT_CHOICE` 同封列明留机折让和退货条件，请客户二选一。
2. **错发配件装不下，直接补发或换货。** Break X1 错发音箱包，拉链拉不上（`1a28ecbd05a68997`）。核对适配款后走 `WRONG_ITEM_RESHIP_REPLACEMENT`，严禁用小额补偿劝客户留下无法使用的配件。
3. **静态微瑕有清晰照片，免拍视频。** Break X2 触控屏有像素亮点（`1a261d1dbb2bac97`）。客户愿留机并申请小额部分退款，清晰照片即满足提交审批的取证条件。严禁再索取 10–30 秒视频，获批后用 `MINOR_DEFECT_PARTIAL_REFUND`。

## 红灯授权矩阵 [待管理层定标]

T1–T3 的比例、金额上限和审批人权限均待签核。一线不得自行报价，个案只引用人工批准的条件。T4 优先于其他档位。

| 档位 | 适用情形 | 留机折让权限 | 审批条件与处理 |
|---|---|---|---|
| T1 | 未拆箱或因个人原因考虑留机 | [待定标 % / $ 上限] | 审批人及权限 [待定标]，核准退货选项与运费 |
| T2 | 静态外观微瑕或像素亮点，不影响核心功能 | [待定标 % / $ 上限] | 客户愿留机，清晰照片免视频 |
| T3 | 错发配件仍物理兼容且可用 | [待定标 % / $ 上限] | 先核兼容性，客户须明确愿意保留 |
| T4 | 错发配件物理不兼容、功能缺陷或安全隐患 | **禁止留机折让（0% 授权）** | 错发直接补发或换货，功能缺陷转人工换修，安全隐患立即急停并暂停退运 |
