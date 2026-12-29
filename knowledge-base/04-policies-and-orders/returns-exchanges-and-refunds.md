---
id: "policies-and-orders-returns-exchanges-and-refunds"
title: "取消订单、退换货与退款追踪"
domain: "04-policies-and-orders"
aliases_en: ["amazon order refund", "return replacement policy", "amazon faulty refund"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_id: ["internal-case-sop-40", "internal-skills-production", "official-site-policies", "historical-dec-welcome-audit-30", "historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["../ikarao-after-sales-agent-optimized/rules/case_sop.json","../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md","raw-sources/official-pages/return-exchange-policy.json","raw-sources/official-pages/support-policy.json"]
updated_at: "2026-12-28"
---

# 取消订单、退换货与退款追踪

覆盖 case_sop.json 场景 08.1、08.2、08.3、08.4。

官网直购按下列流程办理，其他渠道按 08.2 分流。**08.* 审批全部转人工**，不得代批取消、面单、退换、费用或退款。

## 08.1 取消或重复订单

锁定要取消和要保留的订单或商品，目标清楚无需问原因。付款后未发货由人工查拦截，取消成功全额退款。已发货按官网政策不能取消，可另核承运商拦截可能。已送达仍要退款转退货。分别核取消结果和款项。

## 08.2 官网 Return & Exchange Policy 与交寄

- 签收后 30 个自然日内退回。先邮件联系 support@ikarao.com，提供订单号、照片或视频及购买凭证，客服在 3 个工作日内判定资格。未经授权不收件。保持收货原状、未穿用或使用、标签齐全及原包装，客户造成的损坏或遗失不退款。
- 错发或质量问题全额退含原运费。一般退商品款含税，礼品包装费和原运费不退，无补货费。
- **2026-12-25 定稿**。官网 30 天退货政策内的退货，包括重复购买、买错、改变主意等个人原因，获批后**统一由 Ikarao 承担退运费并提供 FedEx 预付退货面单（Prepaid Return Label）**。
- 尊重退货决定。获批后在发送退件仓地址的同一封邮件中写清退运费归属、面单已附或何时发送、交寄方式及需退的主机、麦克风、线材和附件清单（反例 `1a2863a1171ba597`）。原箱已丢时经人工确认可用坚固替代箱并充分缓冲。箱内附写有 **SN 和简短问题描述** 的纸条。已封箱无需拆开，邮件确认 SN 即可。
- 使用可追踪运输，建议签收服务，保留运单。面单打不开、方向错误或多包分退，由人工逐包核对并补发，说明旧单处理。收件后 3–5 个工作日内检查，再安排换货或退款。

> 业务同步提醒：请核对官网公开退换货条款页的退运费与面单措辞，确保与上述口径一致。

**其他渠道退货分流**

| 渠道 | 原因 | 退运费、标签与回复要求 |
|---|---|---|
| Amazon | 单纯个人原因或错发，不涉及故障或体验问题 | 引导客户在 Amazon 订单页申请平台退货标签。 |
| Amazon | 故障或体验问题 | 按下方邮件流程处理。超过平台退货窗的一手正品质量故障，收齐 SN 与购买凭证后，转 3 个工作日内部核查，品牌兜底须人工审批。 |
| eBay / 第三方卖家 | 个人原因/质量缺陷/错发 | 优先由实际卖家或原平台办理退换。涉及品牌兜底时先核 SN 与购买凭证，未经人工批准**不得承诺跨平台免费 Prepaid Label**。 |

**Amazon 故障或体验问题退货（2026-12-25 定稿）**。客户已通过邮件联系品牌，**严禁默认引导其回 Amazon 站内自助退货**。优先在站外按“快速排查 → 补发单件 → 品牌提供 FedEx 预付退货面单并通过 MCF 换新”处理。

客户拒绝换新、坚持纯退款时，AI 仅收齐订单号、SN 与故障描述，标记 `AI-Escalation` 转人工。由人工客服协商部分退款或提出站外换新方案挽留，**AI 严禁自行报出任何退款比例或金额**。

待审动作槽位模板 `RETURN_GUIDANCE_AND_LABEL`（`../06-templates-and-tone/action-slot-templates-and-rendering-contract.md`）。

## 08.3 仅换不退

保留换货选择，复用原凭证及故障结论，人工核同型号库存与资格。已寄回查入库和换新单，临近预计日期仍无运单主动查出库。分别确认收到新机和恢复使用。

## 08.4 已签收未到账

已有订单号或退件运单号就直接查，两者均缺只补一个。按承运商签收 → 仓库入库与验货 → 退款批准 → 实际发起 → 支付结果 → 到账逐项核实，首个缺口交对应责任人。官网批准后 2–3 个工作日内原路退款，银行入账可能另需时间。超期主动查失败、撤回及交易参考号，仅在确已发起后说明渠道时效，重新发起仍需核实到账。
