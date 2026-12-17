---
id: "evidence-followup-5day-tiered-sop"
title: "5 天未回复分层自动回访规范｜8 项准入门槛与三级关怀边界"
domain: "05-evidence-and-safety"
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "review"
gate_tier: "red"
approved_by: "pending"
source_id: ["internal-brand-guardrails", "internal-skills-production"]
source_ref: ["../ikarao-after-sales-agent-optimized/docs/followup_5day_tiered_design.md"]
updated_at: "2026-12-17"
---

# 5 天未回复分层自动回访规范｜8 项准入门槛与三级关怀边界

## 八项须全部通过

1. 线程最新非草稿邮件来自客服 support@ikarao.com，客户已回信则退出。
2. 从该邮件起静默 ≥120 小时（5 天，432000 秒），不足不进入。
3. 全线程排除退信、投递通知、自动回复、休假回复、群发垃圾邮件和 noreply、mailer-daemon、postmaster 等自动发件人。
4. 全线程排除 E3、SAFETY_RISK、DISPUTE_RISK，包括安全风险、法律、拒付、BBB/FTC、欺诈指控和差评威胁，转人工或主管。
5. 任一客户轮次出现 unsubscribe、stop emailing、do not contact 等拒联意图，或邮箱、线程已有退订标记，均跳过。
6. 按 (thread_id, last_message_id) 去重。线程在 14 天冷却期或有待审回访草稿时跳过。仅明确未建稿 draft_not_created 可重试，draft_failed 保留占位，先查是否已建稿。
7. 客户邮箱须有效且未被忽略。核当前表单，Shopify 邮箱与 Reply-To 冲突则跳过并标记 form_recipient_mismatch。
8. 已确认退款结案 refund_closed 排除。之后确认换货才可重新评估全部门槛。

## 通过后分层

- Tier 1 `unconfirmed_check_in` 默认档。排查、OTA 或收证后未确认结果，轻问是否有效或卡在哪一步。沉默不代表解决。
- Tier 2 `resolved_care` 客户确认解决且无未解决信号，或客服确认换机已发出或送达且无后续投诉。关心使用情况，单有运单号不够。
- Tier 3 `high_nps_advocacy` 确认解决或明确高度满意且无遗留故障，按客户实际表述致谢、给技巧，可自愿邀请亲友同唱。严禁返现、礼品卡、折扣或任何利益诱导好评。

## Draft-only，绝不自动直发

设计默认关闭。启用后默认 dry_run 只预览，不建稿、不记去重。按客户语言起草，合规检查未通过记 blocked_compliance 并阻断。非预览模式仅建 Gmail 线程草稿或进入本地待审队列，缺 RFC Message-ID 或建稿回调时留本地。记录线程、末封、层级和草稿标识。正文不加签名，人工审核发送环节只加一次。
