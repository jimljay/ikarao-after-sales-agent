---
id: "troubleshooting-power-and-charging"
title: "主机不开机、充电异常与续航"
domain: "02-troubleshooting"
aliases_en: ["won't turn on", "dead speaker", "no power light", "not charging", "shuts off unplugged", "no charging light"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_id: ["historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["../ikarao-after-sales-agent-optimized/rules/case_sop.json","../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md","raw-sources/official-pages/guided-help.json","01-products/models/break-x1.md","01-products/models/break-x2.md","01-products/models/shell-s1.md","01-products/models/shell-s2.md"]
updated_at: "2026-12-28"
---

# 主机不开机、充电异常与续航

覆盖 case_sop.json 场景 03.1、03.2。

**安全优先。** 有火花、冒烟、焦味、异常发热、鼓包或外伤，立即停止使用和充电，不触碰、不搬动、不拆机、不复现，转人工安全处理。存在即时危险时先远离并联系当地紧急服务。

## 2026-12-25 补发 PD 充电头授权规则

仅适用于 USB-C 供电且随箱不含充电头的机型。排除安全风险后，首轮先核对**当前充电头功率铭牌照片**，缺少时请客户拍摄。按机型和硬件版本核对实际使用端口的输出功率。

- **仅当明确确认充电头功率不足导致无法充电时**，经人工审批后免费补发符合该机型要求的 PD 充电头。
- **已使用该机型达标的 PD 充电头仍无法充电**，立即停止换头测试和补发充电头，直接转整机换新。

## 03.1 不开机或无充电灯 · Guided Help power/dead、power/notcharging

- 复用上次接电表现。无灯先核原配适配器输出、可见连接、充电口与本批说明书是否相符。有灯但屏幕不亮，区分有无声音或启动反应。有声音走[显示排查](display-and-hardware-damage.md)，卡启动画面记录原文，出现 Recovery 走[系统处理](system-firmware-and-network.md)。
- 无法开机用机背或底部标签、包装或购买记录识别型号及 SN。已有照片、视频直接交人工，打不开接受文字。不要追加通电测试、强制重启或要求重拍。到货即坏、临近活动或持续无反应立即转人工，核购买年份、凭证和保修资格。

## 03.2 拔电即关、续航短或突然关机 · power/unplugged、power/shutdown

记录插电是否稳定、此前能否脱线、关机前充电指示、播放内容、运行时长和警告。区分从未脱线成功、拔电即关、运行一段时间后关机。按对应手册核便携与边充边用条件，不要求再次拔电，也不直接判电池坏。若使用达标 PD 头仍无法充电，按上文规则直接转整机换新。其他续航或关机问题更换匹配电源后仍未解决，停止换线交技术。分别验证能开机、能脱线、实际续航恢复。

## 充电器丢失或损坏 · power/replacement

人工先核型号、硬件批次、机身输入、原配输出和接口协议。Break X1 按原配与铭牌，不能套用 X2。确认属不附充电头的新款 Break X2 时用 USB-C PD ≥45 W，推荐 65 W。Shell S1/S2 手册列 5–20 V、最高 45 W，不推及 S3。规格不清不得凭瓦数试接。仅需单买转[配件 06.2](../04-policies-and-orders/warranty-and-channel-backstop.md)。
