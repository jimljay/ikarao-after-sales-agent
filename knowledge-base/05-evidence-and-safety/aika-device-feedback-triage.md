---
id: "evidence-aika-device-feedback-triage"
title: "AIKA 设备端用户反馈通知｜防漏回提取与高优分诊规范"
domain: "05-evidence-and-safety"
aliases_en: ["aika user feedback notification", "aika device feedback"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "first_reply_self_check"
status: "ready"
gate_tier: "yellow"
approved_by: "human"
source_id: ["historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["conversation://145a13f9-dfd5-4b7a-996f-4ff77c079e2b"]
updated_at: "2026-12-28"
---

# AIKA 设备端用户反馈通知｜防漏回提取与高优分诊规范

`AIKA 用户反馈通知` 是设备端直发的客户反馈，邮件显示 `From: support@ikarao.com`、`To: support@ikarao.com`。Batch 2 共捕获 111 封（占总量 11.1%），其中 **44.1%（49/111）从未获得任何客服回复**。

**严禁因系统自发自收而忽略或直接关闭通知。** 必须从通知正文提取客户的**真实邮箱、机型、SN 与问题描述**。回复时使用客户真实邮箱，**严禁直接回复发件地址 `support@ikarao.com`**。

- 第三方流媒体或 App 异常（包括 Spotify、YouTube）占 22.5%，按软件/App 流程回复。
- 涉及充电、麦克风等硬件故障时，直接标为高优先级并转人工（`AI-Escalation`）。
