---
id: "troubleshooting-microphone-1page-self-check"
title: "麦克风首封排查与 60 秒自查图解"
domain: "02-troubleshooting"
gate_tier: "yellow"
status: "review"
approved_by: "pending"
models: ["Break X1", "Break X2", "Shell S1", "Shell S2", "Shell S3", "MICBOX PRO"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "first_reply_self_check"
source_id: ["candidate-stage-review-packs", "internal-skills-production", "internal-case-sop-40"]
source_ref: ["../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md", "../ikarao-after-sales-agent-optimized/rules/case_sop.json"]
updated_at: "2026-12-17"
---

# 麦克风首封排查与 60 秒自查图解

## 历史样本与首封原则

139 例实质麦克风工单中，103 例涉及故障排查。其中 **43.7%（45/103）** 属于伪故障、使用误解或兼容问题，包括透明保护膜未撕、满电红灯灭被误判为不充电、Mic Priority 压低伴奏、用实体键控制流媒体、X1/X2 的 a/b 版错配，以及误扔泡棉或独立小盒中的麦克风。另 **56.3%（58/103）** 为硬件或触点故障。比例仅用于安排排查顺序，个案需按现象分流。

## 60 秒一页图文指南（人工审稿参考）

按下表配图，只向客户展示符合其症状的格子。**04.1 首封只取保护膜和共同供电两项，不附整页，不换槽，不索取订单号或 SN。**

| 格 | 配图 | 自查说明 |
| --- | --- | --- |
| ① | 麦底与红灯特写 | 撕除出厂透明绝缘保护膜，轻擦金色触点。红灯亮表示正在充电，刚放上即灭可能已充至 100%。带 USB-C 口的外置款（如 MICBOX PRO）可用接入 5V 电源的 USB-C 线交叉测试。 |
| ② | 磁吸落座与电源 | 对准磁吸位置，确认麦克风落到底。确认主机已开机或底座已接合规电源。 |
| ③ | 双麦与单麦分支 | **04.1 双麦均不充**只查共同供电与保护膜。**04.2 一支正常、一支不充**才左右换槽。异常跟着麦走，指向该支麦克风。异常留在原槽，指向机身槽位。 |
| ④ | 设置页与版本行 | **04.3 已连接且亮灯但无声或断音**，若说话时伴奏变小，关闭 Mic Priority / Music Ducking。麦克风仍无声或断音时，进入 Settings > About，连点 About **5 次**，拍下 Microphone RX Version。 |
| ⑤ | 包装夹层与主机标签 | 开箱缺麦先查黑泡棉与独立小麦盒。增配或替换 Break X1/X2 麦克风时，核对主机 SN **第 5 位字母**，如 BKX1a... 与 BKX1b...。a 与 b 频段互不兼容。 |

## 场景 A · 04.1 双麦均不充

Please make sure the speaker is on or the charging dock is connected to a compatible power supply. Check that the clear protective film has been removed from the bottom of both microphones. Do either of the red charging lights come on now?

## 场景 B · 04.2 单麦异常或 04.3 已连接但无声

人工按症状选用对应英文段。仅无声时跳过换槽。

**04.2** If one microphone charges normally and the other doesn’t, please swap the two microphones between the left and right slots. Does the same microphone still fail to charge, or does the problem stay with the same slot?

**04.3** If the music drops in volume when you speak, please turn off Mic Priority (Music Ducking). If the microphone is connected and its light is on but your voice is silent or cuts out, please go to Settings > About, tap About five times, and send us a photo of the Microphone RX Version line.
