---
id: "apps-known-software-regressions-hotlist"
title: "已知软件与固件回归热表｜闪退、HDMI 断流与预装镜像异常（动态维护）"
domain: "03-apps-and-services"
aliases_en: ["karafun crashes to home screen", "karafun crashes", "karafun keeps crashing", "hdmi blackout during playback", "hdmi screen flicker", "app install login error"]
models: ["Break X1", "Break X2", "Shell S1"]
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

# 已知软件与固件回归热表｜闪退、HDMI 断流与预装镜像异常（动态维护）

## Break X1｜启动 KaraFun 后闪退回桌面

Device `1.4.37` + KaraFun `1.3.17`。清缓存、重启均无效，系统提示无可用更新。证据为 `1a2a3c1fb9e822f0`、`1a2a57f0b58853eb`。

**严禁因 “home screen” 误判为屏幕硬件故障（`03.3`）或直接按硬件故障退机。** 向客户说明这是已知软件兼容异常，收集 SN、系统版本号和 App 版本号，转技术团队（`AI-Escalation`）。临近节日或演出时，优先建议用 YouTube 或蓝牙播放伴奏应急。

## Break X2｜播放歌曲时电视 HDMI 画面间歇丢失

Firmware `0.4.69`。菜单与暂停画面稳定，仅开始播放后间歇黑屏。证据为 `1a2a438767623e24`。

按固件回归处理，勿判为屏幕或 HDMI 接口损坏。向客户重申**不支持固件降级回退**，收集 SN 和电视型号，转技术团队跟进补丁方案。

## Shell S1｜预装应用安装或登录异常

SN 批次 `SHS1a 2508` 在 Batch 2 中有 `8/16 = 50%` 的案例涉及 App 安装或登录，硬件故障仅 1 例。优先引导客户在 `Settings > About > Check for Updates` 检查更新，再排查账号和网络，避免误判为硬件缺陷。
