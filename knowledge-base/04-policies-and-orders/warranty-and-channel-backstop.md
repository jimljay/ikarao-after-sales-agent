---
id: "policies-and-orders-warranty-and-channel-backstop"
title: "有限保修、渠道兜底与配件维修"
domain: "04-policies-and-orders"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_ref: ["../ikarao-after-sales-agent-optimized/rules/case_sop.json","../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md","raw-sources/official-pages/support-policy.json","raw-sources/official-pages/faqs.json","raw-sources/official-pages/warranty-extension.json"]
updated_at: "2026-12-16"
---

# 有限保修、渠道兜底与配件维修

覆盖 case_sop.json 场景 06.1、06.2、06.3、06.4。

## 06.1 保修期限与四类渠道

官网 Support Policy 是政策目录。按购买地区、卖家、日期和机型核适用的 Limited Warranty 正文、除外条件及登记要求。官网 FAQ 说明保修 1 年，填写资料可额外延长 6 个月。延保页快照只有 Warranty Extension 标题，表单为占位状态，无法据此确认提交或生效。人工核入口与登记回执，不自动承诺 18 个月。仅问登记无需视频或地址。

- 官网订单核 #IKA 订单及购买日期。
- Amazon 核订单号和实际卖家，区分直营和第三方。
- Walmart 核订单或小票及销售方，区分平台订单与品牌保修。
- 经销商、线下零售及平台第三方核发票或订单截图上的卖家、日期与商品。

**一手正品兜底**。即使卖家未经授权，也不让客户自行追经销商。故障案复用 SN 照片、购买凭证及 10–30 秒故障视频，转人工。收到 SN 和购买凭证后 3 个工作日内由内部核查供货记录。届满仍未解决，由 Ikarao 品牌直接接手安排保修方案，具体处理须团队批准，不预承诺免费换新。

## 06.2 单买配件

核机型、版本、部件、数量和国家。麦、线、适配器、支架逐项核兼容性、价格、库存、配送和购买入口，缺货交人工核替代渠道，不推荐未经确认的通用件。

## 06.3 多件补寄

写明线、墙插或两者。批准后只补承运商必需的地址和联系方式。分包逐件对应运单和状态，少一件查该包裹。逐件确认收到并适配，换线后仍不开机转 03.1。

## 06.4 寄修或换机进度

按退件单号 → 承运商签收 → 仓库入库 → 维修决定 → 换新订单 → 出库运单核查。首个未知节点交人工，要求取回原机时另查其去向。核实交付和原故障恢复后结案。
