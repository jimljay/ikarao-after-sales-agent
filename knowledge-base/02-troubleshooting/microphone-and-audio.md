---
id: "troubleshooting-microphone-and-audio"
title: "麦克风充电、配对与音频输出"
domain: "02-troubleshooting"
aliases_en: ["one wireless mic no sound", "microphone no sound", "hdmi video no sound on tv", "aux out external speaker", "one mic not working", "dead mic", "mic shuts off after a few seconds", "microphone turns off", "tablet shows full battery", "mic dies within seconds"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
gate_tier: "yellow"
approved_by: "human"
source_id: ["historical-2026-batch2-1000-and-policy-lock-20261225", "historical-hitl-dec30-31-95-edits"]
source_ref: ["../ikarao-after-sales-agent-optimized/rules/case_sop.json","../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md","raw-sources/official-pages/guided-help.json","raw-sources/official-pages/support-guided-help.json", "1a2af7ce65afb10f"]
updated_at: "2026-12-31"
---

# 麦克风充电、配对与音频输出

覆盖 case_sop.json 场景 04.1、04.2、04.3、04.4。

## 04.1 双麦都不充电

首封只核尚未确认的共同条件。主机是否有电、双麦是否放正、可见触点是否接触。仅在该机说明书有依据时核运输保护贴。**不换槽，不索 SN 或订单号。** 已确认供电和接触正常仍双双无灯，转技术查共用底座。两支均能充电并出声才算恢复。

## 04.2 仅一支异常

机型允许且尚未试过时，用正常麦作对照，互换一次槽位。故障跟麦走，核单麦更换及兼容性。故障留在原槽，核机身槽位维修。已有结果直接分流，修复后复测原故障麦和槽。

**2026-12-25 单麦缺货升级规则**　左右麦互换槽位后，确认故障仅随一支麦移动时，按[两仓共享库存](../04-policies-and-orders/warranty-and-channel-backstop.md)核对兼容备件。**有货优先补发单支麦挽留，全渠道单麦备件无货则直接升级为整机换新**。严禁让客户无限期等待补货。

## 04.2 单麦显示满电却在几秒后关机（mic shuts off after a few seconds）

平板显示一支麦克风满电（full battery），但开机几秒即关机时，先确认无发热等安全风险。仅对有双充电槽的机型，清洁可见充电触点并与正常麦互换一次槽位。Shell S3 用 Type-C 线充电，跳过换槽。对照充电指示与平板电量，实际充电后再开机检查能否持续使用，勿仅凭满电图标判断。

仍在几秒后关机时，收集主机 SN 和一段显示该麦从开机到自行关机的短视频，转技术团队核查。

## 04.3 闪灯、无声与按键

- 区分独立接收器和内置接收器，按匹配版本配对，确认连接稳定且有人声。仍闪灯时进入 `Settings > About`，快速连点 `About` 5 次，下滑拍下 `Microphone RX Version` 和可见的 TX 版本，交技术核兼容性，避免反复重置。Break X1 和旧批 X2 核主机 SN 第 5 位与麦版本，a/b 不通用。
- 开唱即断伴奏，关闭 Mic Priority / Music Ducking。麦上播放、暂停、切歌按键仅按 Local Music 本地音乐指导，不能控制 Spotify、YouTube 或 KaraFun。KaraFun Battle 扫码后用手机麦克风计分。

## 04.4 电视 HDMI 有画无声或外接音箱无声

先确认想从电视、主机、外箱还是多端出声，分别试听伴奏与人声。核主机 HDMI OUT 到 TV HDMI IN、电视所选输入和音频输出、静音及音量。外箱核主机音频 OUT 到音箱 IN、对应音源与音量。已接对就按机型核 HDMI 音频、混音和双路输出能力，给出限制并在目标端复测。
