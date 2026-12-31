---
id: "templates-action-slot-rendering-contract"
title: "五大核心售后动作英文槽位模板与渲染契约（供 AI-Escalation 接入）"
domain: "06-templates-and-tone"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "manual_escalation"
status: "ready"
gate_tier: "red"
approved_by: "human"
source_id: ["historical-dec-welcome-audit-30", "internal-brand-guardrails", "internal-skills-production", "historical-2026-batch2-1000-and-policy-lock-20261225", "historical-hitl-dec30-31-95-edits"]
source_ref: ["schema/action_slot_templates.json", "04-policies-and-orders/returns-exchanges-and-refunds.md", "04-policies-and-orders/keep-unit-discount-and-wrong-item-matrix.md", "05-evidence-and-safety/electrical-safety-waiver-and-legacy-channel-policy.md", "schema/trusted_sources.json"]
updated_at: "2026-12-31"
---

# 五大核心售后动作英文槽位模板与渲染契约（供 AI-Escalation 接入）

Ikarao After-Sales AI Upgrade 接入 [模板源文件 v1.0](../schema/action_slot_templates.json)。五套模板已核准用于 `AI-Escalation` 生成人工复核草稿，禁止自动发送。

1. 先查未解除的安全风险。P5 立即急停并升级，保护性提示不等商业审批。普通场景按触发条件选用，命中排除项即停用该模板。
2. 表内槽位均为必填字符串。按指定来源填入英文，逐一替换方括号及槽名。无审批记录不推算金额、比例或豁免上限。
3. 对替换后的全文检查禁语及同义表达，区分危险操作请求与禁止操作的提示。下列任一规则命中即阻断，修正后重检，最终由人工核准。

## 1. 退货指引与面单 · `RETURN_GUIDANCE_AND_LABEL`

**触发**　客户已同意退回商品，人工已核准渠道、原因及退件路径。适用于官网 30 天内退货，也适用于 Amazon 客户邮件报障后需寄回原机的 MCF 换新。

**排除**　退件未获授权、无需寄回，或 Amazon 故障客户拒绝换新、坚持纯退款且仍待人工协商。安全风险未解除。

```text
Here are the return instructions for your order.

Return destination: [RETURN_DESTINATION]
Items to include: [RETURN_ITEMS]
[SHIPPING_COST] [LABEL_INSTRUCTIONS]

[PACKING_AND_HANDOFF]
Please keep your tracking receipt.
```

| 槽位 | 取值来源 | 格式或可选值 | 用途 |
|---|---|---|---|
| `RETURN_DESTINATION` | 退货授权单或原平台指引 | 完整退件地址或平台退货入口 | 按渠道指定去向 |
| `RETURN_ITEMS` | 订单明细与退货授权单 | 英文物品和数量清单 | 逐项列出需退主机及配件 |
| `SHIPPING_COST` | 渠道政策与个案审批 | 英文完整句，注明承担方 | 官网 30 天内获批退货及 Amazon 故障换新退件由 Ikarao 承担退运费 |
| `LABEL_INSTRUCTIONS` | 面单记录与本封附件 | 英文完整句，说明已附、何时发、平台领取或不提供 | 官网 30 天内获批退货及 Amazon 故障换新退件须注明 FedEx 预付面单已附或何时发送 |
| `PACKING_AND_HANDOFF` | 退货授权单与承运要求 | 英文完整句，含包装、交寄及追踪要求 | 按封箱状态给出操作步骤 |

**禁语示例**　`Ship it back at your own expense regardless of the reason`、`All returns are free`

**发送前（2026-12-25 政策定稿）**

- 官网 30 天退货政策内，包括个人原因，均由 Ikarao 承担退运费并提供 FedEx Prepaid Return Label。
- Amazon 客户因故障或体验问题发邮件联系品牌时，严禁默认引导回 Amazon 自助退货。优先站外处理，先快速排查，再补发适用的单件，仍需换新时由 Ikarao 提供 FedEx Prepaid Return Label 并通过 MCF 换新。
- Amazon 故障客户拒绝换新、坚持纯退款时，转人工议价挽留，AI 严禁自报任何退款或折扣比例、金额。
- Amazon 仅因个人原因或错发且无故障或体验问题时走订单页，其他平台优先找原卖家。核对退件去向、清单、运费及每包面单与附件。
- 官网未封箱附 SN 和简短问题纸条，已封箱用邮件确认 SN，无需拆箱。使用可追踪运输。

## 2. 留机折让与退货二选一 · `KEEP_UNIT_DISCOUNT_CHOICE`

**触发**　客户主动询问折让或明确愿意保留可用商品，人工已核准折让及退货两种方案。

**排除**　客户已明确只退货。错发不兼容、功能缺陷或安全风险。静态微瑕申请部分退款走专用模板。

```text
Yes, we can offer a discount if you keep the [ITEM]. You have two options.

1. Keep it and receive a discount of [DISCOUNT_AMOUNT_OR_PERCENT].
2. Return it. [RETURN_TERMS]

Which option would you prefer?
```

| 槽位 | 取值来源 | 格式或可选值 | 用途 |
|---|---|---|---|
| `ITEM` | 订单与客户确认 | 英文商品名及型号 | 指明可保留的商品 |
| `DISCOUNT_AMOUNT_OR_PERCENT` | 个案折让审批单 | 带币种的金额或注明计算基数的百分比 | 照录获批折让 |
| `RETURN_TERMS` | 退货审批单与渠道政策 | 英文完整句，含退款范围、退运费归属和面单安排 | 说明退货选项 |

**禁语示例**　`You must keep it`、`This is your only option`

**发送前**　未批先回应折让诉求并提审，禁止自行报价。错发须确认兼容、可用且客户愿留。同封列明两种选择，核对币种或折让基数，不代客户选择。

## 3. 错发补发或换货 · `WRONG_ITEM_RESHIP_REPLACEMENT`

**触发**　已核实错发、正确适配款及获批的补发或换货路径。

**排除**　正确型号或兼容性未核实。仅缺件或存在安全风险。

```text
I’m sorry we sent the [WRONG_ITEM] instead of the [CORRECT_ITEM]. We can [REMEDY].

[WRONG_ITEM_INSTRUCTIONS]
[NEXT_STEP]
```

| 槽位 | 取值来源 | 格式或可选值 | 用途 |
|---|---|---|---|
| `WRONG_ITEM` | 订单与客户已有证据 | 英文品名或型号 | 标明误发物品 |
| `CORRECT_ITEM` | 原订单与适配核验记录 | 英文品名及适配型号 | 明确正确款式 |
| `REMEDY` | 履约审批单 | send the correct item 或 arrange an exchange | 仅选已批动作 |
| `WRONG_ITEM_INSTRUCTIONS` | 错件处置审批单 | 英文完整句，需退时含费用和面单安排 | 说明错件如何处理 |
| `NEXT_STEP` | 履约工单 | 英文完整句，仅含已核实的下一步 | 说明谁跟进或仅补问缺失信息 |

**禁语示例**　`Keep it for a discount`、`Your replacement has already shipped`

**发送前**　不兼容直接走补发或换货，不以折让挽留。核对适配、库存、收件资料和错件去向。区分已批准与已出库，避免重复索取地址。

## 4. 静态微瑕部分退款 · `MINOR_DEFECT_PARTIAL_REFUND`

**触发**　清晰照片已确认静态微瑕，不影响核心功能，客户愿意留机并申请部分退款，金额已获批。

**排除**　功能异常、安全风险或不兼容错发。客户要求退货或退款已执行。

```text
Thank you for the photo. I’m sorry about the [DEFECT_DESCRIPTION]. We don’t need a video.

We can offer a partial refund of [PARTIAL_REFUND_AMOUNT] if you keep the unit. [REFUND_NEXT_STEP]
```

| 槽位 | 取值来源 | 格式或可选值 | 用途 |
|---|---|---|---|
| `DEFECT_DESCRIPTION` | 客户既有照片与审核结论 | 英文名词短语 | 描述可见微瑕 |
| `PARTIAL_REFUND_AMOUNT` | 个案退款审批单 | 币种代码及获批金额 | 写明实际退款金额 |
| `REFUND_NEXT_STEP` | 退款工单与客户确认记录 | 英文完整句，按当前进度填写 | 仅在仍需同意时请客户确认 |

**禁语示例**　`Please send a video`、`Your refund has been issued`

**发送前**　清晰照片足够，不追加视频。核对留机意愿、金额、币种及退款状态。不得把报价写成已退款，不承诺未经确认的到账时间。

## 5. 电气安全急停与人工升级 · `ELECTRICAL_SAFETY_FAST_TRACK`

**触发**　任何渠道报告火花、冒烟、过热、熔线等电气危险，或历史危险尚未解除，立即按 P5 升级。

**排除**　仅咨询规格且无危险迹象。已明确排除危险且无未解除的历史风险。

```text
Please stop using and charging the [AFFECTED_ITEM] immediately. Stay away from it. If there’s immediate danger, leave the area and call local emergency services.

Do not approach, touch, move, or test the device or cable. Please don’t ship either item back. We don’t need any new photos or videos.

Your safety comes first. Our safety team will need to review the next steps.
```

| 槽位 | 取值来源 | 格式或可选值 | 用途 |
|---|---|---|---|
| `AFFECTED_ITEM` | 客户报告或既有工单 | 英文物品名，型号未知可用 device | 只用已知信息，无需核单或索取 SN |

**禁语示例**　`Please record a video`、`Turn it back on`、`Ship the device back to us`、`Your replacement is guaranteed`

**发送前**　立即提示停用、停充、远离并暂停退运，不等订单、SN 或豁免审批。只复用已有证据。核对安全负责人接手记录。渠道豁免、免寄回、处置与换新分别审批，未批不承诺。

## 全局发送前检查

| 规则 ID | 阻断条件 | 修正方式 |
|---|---|---|
| `unresolved_slot_blocker` | 必填值缺失、空白、格式错误，或成稿残留占位符、未声明槽位 | 退回补核来源，再渲染全文 |
| `online_paid_repair_blocker` | 线上购买时提及或暗示付费寄修、付费换件或换屏 | 删除付费维修话术，转人工核定可行方案 |
| `incompatible_wrong_item_keep_discount_blocker` | 错发且不兼容或不可用，仍以折让或部分退款劝留 | 改走正确适配款补发或换货 |
| `safety_video_or_power_on_blocker` | 危险未解除时索取新影像、要求通电复现、靠近、触碰、搬动或寄回 | 立即切换 P5 急停并暂停退运，保留禁止操作的安全提示 |
| `quality_complaint_refurbished_upsell_blocker` | 质量或配件兼容投诉中推销官翻机 | 移除推销内容，转人工核定售后方案 |
| `karafun_negative_trigger_guard` | 仅因说明书二维码失效、开机邮箱错误、普通登录或密码、新机上手、联网、蓝牙、配件、退换或保修问题而引入 KaraFun | 回到原诉求。仅在明确涉及 KaraFun 会员、试用激活、试听限制、扣费或续订时单独分流 |
