---
id: "apps-known-software-regressions-hotlist"
title: "已知软件与固件回归热表｜闪退、HDMI 断流与预装镜像异常（动态维护）"
domain: "03-apps-and-services"
aliases_en: ["karafun crashes to home screen", "karafun crashes", "karafun keeps crashing", "hdmi blackout during playback", "hdmi screen flicker", "app install login error", "YouTube black screen after Christmas update", "YouTube spinning circle", "Christmas theme OTA", "HDMI drops out during playback", "Stingray Karaoke crashes on launch"]
models: ["Break X1", "Break X2", "Shell S1", "Shell S2", "Shell S3"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "first_reply_self_check"
status: "ready"
gate_tier: "yellow"
approved_by: "human"
source_id: ["historical-2026-batch2-1000-and-policy-lock-20261225", "historical-hitl-dec30-31-95-edits"]
source_ref: ["conversation://145a13f9-dfd5-4b7a-996f-4ff77c079e2b", "1a2b83a6bcb3a902", "1a2b4e78c4affca5", "1a2a438767623e24", "1a2bf43d1851b6e9"]
updated_at: "2026-12-31"
---

# 已知软件与固件回归热表｜闪退、HDMI 断流与预装镜像异常（动态维护）

## Break X1｜启动 KaraFun 后闪退回桌面

Device `1.4.37` + KaraFun `1.3.17`。清缓存、重启均无效，系统提示无可用更新。证据为 `1a2a3c1fb9e822f0`、`1a2a57f0b58853eb`。

**严禁因 “home screen” 误判为屏幕硬件故障（`03.3`）或直接按硬件故障退机。** 向客户说明这是已知软件兼容异常，收集 SN、系统版本号和 App 版本号，转技术团队（`AI-Escalation`）。临近节日或演出时，优先建议用 YouTube 或蓝牙播放伴奏应急。

## Break X2｜播放歌曲时电视 HDMI 画面间歇丢失

Firmware `0.4.69`。菜单与暂停画面稳定，仅在 YouTube 或 Apple Music 播放期间电视 HDMI 间歇黑屏、断流。证据为 `1a2a438767623e24`。

按固件回归处理，勿判为屏幕或 HDMI 接口损坏。向客户重申**不支持固件降级回退**，不承诺或指导非官方降级。收集 SN、固件版本、电视型号和 HDMI 连接详情（直连或经其他设备转接、所用端口），转技术团队跟进。

## Shell S1｜预装应用安装或登录异常

SN 批次 `SHS1a 2508` 在 Batch 2 中有 `8/16 = 50%` 的案例涉及 App 安装或登录，硬件故障仅 1 例。优先引导客户在 `Settings > About > Check for Updates` 检查更新，再排查账号和网络，避免误判为硬件缺陷。

## 12 月圣诞主题 OTA 后 YouTube 搜索正常、播放黑屏转圈（Christmas update）

圣诞主题更新后能搜到视频，但点击播放一直黑屏转圈（YouTube black screen / spinning circle）。技术团队正在排查，不承诺回滚或修复日期。请先检查机内 YouTube App 是否有更新，也可暂用 `More Apps → YouTube Web` 播放。若仍转圈，收集设备 SN、系统版本和显示播放黑屏转圈的短视频，转技术团队。

## Shell S2｜Stingray Karaoke 启动即闪退（crash on launch）

先对打开 Stingray Karaoke 就闪退表示歉意，尤其要回应已付费订阅却无法使用的困扰。收集设备 SN、系统版本、Stingray Karaoke 应用版本和启动闪退短视频，转技术团队核查。不要套用其他应用的账号或会员激活流程。
