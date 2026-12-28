---
id: "templates-escalation-recovery-and-antipatterns"
title: "高怒与失约｜承责、跟进节点及五条红线"
domain: "06-templates-and-tone"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
gate_tier: "red"
approved_by: "human"
source_id: ["historical-case-study-2006", "historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["conversation://2e013afe-cbef-4ee9-9d6f-6a01e5fcf28f"]
updated_at: "2026-12-28"
---

# 高怒与失约｜承责、跟进节点及五条红线

## 全场景第 3 轮熔断与全量草稿人工审核（2026-12-25 定稿）

全量采用“AI 生成草稿 → 人工点发送”，每封草稿均须人工审核。**任意工单在第 3 轮仍未解决，必须立即熔断，标记 P0 `AI-Escalation` 并转人工**。原常规 5 轮上限废止，需提前升级的情形立即转人工。

Batch 2 退货压力随往来轮次上升。1–3 轮为 `13.5%`，4–5 轮为 `32.8%`，6–9 轮为 `53.3%`，10+ 轮为 `80.7%`。

## 已核实 FBA 混仓误发开封件且未兑现跟进时

1. 停止争辩是否收到邮件、曾否回电及客户是否接听。 “You’ve already explained what happened. I’m sorry we made you repeat it.”
2. 无条件承担发错货和失约责任。 “We sent you an opened unit and missed the update we promised. Both were our responsibility.”
3. 指定一人跟到底，填入可兑现的时间和时区。 “I’ll ask our fulfillment team to check how opened stock was mixed with new units. I’ll update you in this thread by [date, time and time zone], even if the review is still open.”

## 五条红线

1. 禁以仓库搬迁等内部理由推诿已承诺的售后。
2. 禁用站外 PayPal、返现或赠品换删差评，禁要求先发删评截图再发货。
3. 禁在外语回复中混入中文机翻或附失效电话。唯一官方热线为 +1 302 367 7033。
4. 禁因措辞冷静、无脏话而忽视逐项列时间线追责。按至少 E2 与失约风险升级。
5. 禁未经审批承诺价保或退差金额。
