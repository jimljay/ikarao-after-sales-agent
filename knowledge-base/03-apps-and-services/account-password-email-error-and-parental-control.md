---
id: "apps-account-password-email-error-and-parental-control"
title: "密码重置三场景、开机邮箱报错与家长控制 OTA 排查"
domain: "03-apps-and-services"
aliases_en: ["reset my password", "forgot password", "incorrect email on startup", "parental controls", "parental control PIN"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "first_reply_self_check"
status: "ready"
gate_tier: "yellow"
approved_by: "human"
source_id: ["historical-dec-welcome-audit-30", "internal-case-sop-40", "historical-hitl-dec30-31-95-edits"]
source_ref: ["03-apps-and-services/karafun-6month-membership.md", "02-troubleshooting/system-firmware-and-network.md", "schema/trusted_sources.json"]
updated_at: "2026-12-31"
---

# 密码重置三场景、开机邮箱报错与家长控制 OTA 排查

## Level 0 · 密码重置

若明确显示 `Exit Administrator Mode`，跳过下列重置路径。禁止猜测密码或 PIN、恢复出厂设置或套用 KaraFun 闪退排障。收集提示画面清晰照片和设备 SN，转技术团队核查。

首封按已知场景直接给步骤。场景不明时，同封列出以下三条路径，避免只反问“哪个密码”（`1a23c4681a8d263d`、`1a25b873f8b2d702`）。文字即可，严禁索取密码、PIN 或验证码。

1. **Ikarao 官网账号**　在官网登录页选择 `Forgot password`，用注册邮箱接收重置邮件。
2. **KaraFun 会员账号**　在 KaraFun 登录页重置密码。未收到邮件时核对邮箱拼写并查看垃圾邮件箱。
3. **主机锁屏或家长控制 PIN**　按实际机型和系统版本交技术核查解锁方案，禁止套用其他机型的菜单。

## Level 0 → 1 · 开机提示“邮箱错误”（incorrect email on startup）

- 先确认报错页面及所属 App，核对邮箱拼写、首尾空格、网络连通性和系统日期/时区。严禁套用 KaraFun 6 个月试用流程（`1a2761ac4f57eac5`）。
- 仍失败时只补缺失的静态报错截图、脱敏邮箱和 SN，提醒遮挡截图中的个人信息，转人工核查绑定关系，免拍视频。

## Level 1 · 家长控制（Parental Controls）OTA 推送资格

- **Shell S3**　到 `Settings > Parental Controls` 查看。功能分批开放，未见入口时交技术核查推送资格。
- **Shell S1**　严禁照搬 S3 菜单（`1a25adf16b35b194`）。只需提供 `Settings > About` 当前固件版本号和 SN，静态照片或文字均可，**免拍视频**。交技术确认 OTA 推送资格，不预先承诺推送。
