---
id: "emotion-and-risk-factor-matrix"
title: "情绪与业务风险双轴分诊"
domain: "05-evidence-and-safety"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
gate_tier: "red"
approved_by: "human"
source_id: ["code-emotion-safety-priority", "dataset-emotion-1000-evals"]
source_ref: ["../ikarao-after-sales-agent-optimized/app/emotion_guardrails.py", "../ikarao-after-sales-agent-optimized/app/turn_priority.py", "../ikarao-after-sales-agent-optimized/docs/emotion_factor_dataset_1000_v3.csv"]
updated_at: "2026-12-16"
---

# 情绪与业务风险双轴分诊

先看客户自己的表述。E1 平静，E2 挫败或至少两轮催办，E3 明确敌意、欺诈指控或争议威胁。独立标记安全、差评拒付、退换退款、开封二手、多次排查催办、活动送礼期限、硬件严重故障、物流丢件，可多选。

本轮按 POLICY 排序。P1 已解决或无需处理，P2 常规咨询，P3 功能受阻或等待办理，P4 近期截止或反复失败，P5 当前危险或不可挽回的最后期限。情绪决定语气，不能直接换算成 P 档。历史危险与退运仍需人工复核。

- 抽屉 5 先核对已有证据。即使 E1，当前冒烟也要 P5，立即停用、标记 AI-Escalation 转人工，只收已有资料，禁止要求复现。某部件无烟不能抵消另一部件冒烟。
- 抽屉 6 对 E2/E3 先承认不便，再给可核实的下一步。婚礼急用先核实日期，反复失败跳过重复步骤。禁止利益换评、推回经销商、平台外付款、擅自承诺退款或换机、保证送达日期。

[安全词表](guardrail-rules/safety-lexicon.yaml)、[情绪](guardrail-rules/emotion-factors.yaml)、[业务与优先级](guardrail-rules/business-risks-and-priority.yaml) 在知识库维护，执行由代码确定性硬拦截，绝不降级为普通 RAG。新增词须同步验证运行时代码，定标集仅供评测。
