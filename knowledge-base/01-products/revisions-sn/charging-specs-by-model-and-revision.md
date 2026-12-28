---
id: "products-charging-specs-by-revision"
title: "主机供电｜先辨机型、批次与接口，再判断是否换修"
domain: "01-products"
models: ["Break X1", "Break X2", "Shell S1", "Shell S2", "Shell S3", "Sparkle K1", "MICBOX PRO"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
gate_tier: "red"
approved_by: "human"
source_id: ["historical-sep-nov-return-audit-1377", "official-manuals-pdf", "historical-dec-welcome-audit-30", "historical-2026-batch2-1000-and-policy-lock-20261225"]
source_ref: ["conversation://145a13f9-dfd5-4b7a-996f-4ff77c079e2b", "raw-sources/extracted-manuals/"]
updated_at: "2026-12-28"
---

# 主机供电｜先辨机型、批次与接口，再判断是否换修

先核对机型、SN 前缀和实际接口。信息矛盾时转人工核版，严禁跨版套用。任何插口打火立即 P5 安全急停，停止使用和充电，不要求复现或通电拍摄。

| 机型与版本 | 供电边界与首封说明 |
|---|---|
| Break X1 | 两脚 AC 电源线，严禁套用 USB-C PD 充电头排障。 |
| Break X2 A 版 BKX2a… | 18.5V DC 圆口适配器。插口冒火花立即执行上述急停。 |
| Break X2 D 版 BKX2d… 等已确认 USB-C 版 | 随箱有线无头，单口 ≥45W USB-C PD，推荐 65W。5V/20W 手机头、40W 头或多口分流造成单口功率不足，可能表现为假性不开机或电量卡在 10%。按对应版本手册解释充电指示灯状态，短暂亮灯不能证明电量持续上升。 |
| Shell S1 / Shell S2 | 随箱有线无头，5–20V Max 45W，单口 45W USB-C PD 即可，无需购买 65W（`1a2437a94b5e314b`）。 |
| Shell S3 | 快充上限约 30W。 |
| Sparkle K1 | 使用随箱 DC 20V 电源适配器供电，[快速指南](../models/sparkle-k1.md)未注明功率。 |
| MICBOX PRO | 接收器通过 Type-C 充电，红色呼吸灯表示充电中。[配件卡](../accessories/micbox-pro-and-spare-parts.md)未注明充电电压或功率。 |

## 2026-12-25 补发 PD 充电头授权规则

仅适用于 USB-C 供电且随箱不含充电头的机型。排除安全风险后，首轮先核对**当前充电头功率铭牌照片**，缺少时请客户拍摄。按机型和硬件版本核对实际使用端口的输出功率。

- **仅当明确确认充电头功率不足导致无法充电时**，经人工审批后免费补发符合该机型要求的 PD 充电头。
- **已使用该机型达标的 PD 充电头仍无法充电**，立即停止换头测试和补发充电头，直接转整机换新。

## 何时停止换头测试

历史核查中约 75%–82% 的供电求助涉及硬件、电池、BMS 或接口损坏，该比例仅适用于该批邮件。Break X2 D 版已用符合该版要求的单口 45W/65W PD 头仍无法充电，按上条直接转整机换新。其他情形如接口松动、插头断在口内，或换头短暂亮灯数日后复发，任一情形即停止试换，严禁反复要求购头。二封只补缺失的版本、已有适配器铭牌与断电外观证据，转人工换修。
