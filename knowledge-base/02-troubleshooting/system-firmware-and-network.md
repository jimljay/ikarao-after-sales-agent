---
id: "troubleshooting-system-firmware-and-network"
title: "系统更新、联网与本地播放"
domain: "02-troubleshooting"
aliases_en: ["firmware acquisition failed 904", "ota update failed", "hidden wifi network"]
models: ["ALL"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
status: "ready"
source_ref: ["../ikarao-after-sales-agent-optimized/rules/case_sop.json","../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md","raw-sources/official-pages/guided-help.json","raw-sources/official-pages/support-guided-help.json"]
updated_at: "2026-12-17"
---

# 系统更新、联网与本地播放

覆盖 case_sop.json 场景 02.1、02.2、02.3、02.4。

## 02.1 找不到更新或版本不匹配

区分系统和应用，逐台核机型、硬件批次及 About 当前版本。内置 KaraFun 随系统 OTA 推送，应用内没有手动更新按钮。保持 Wi-Fi 在线、电量高于 50%，进入 `Settings > About > Check for Updates`。30 分钟自动休眠不阻断排队推送。入口缺失或版本不符交技术核推送资格。

Shell S3 在 `Settings > Parental Controls` 限制 YouTube 等应用或设置屏幕时间。功能分批开放，入口缺失时收 SN 转技术核远程推送，保持联网。

## 02.2 Wi-Fi、下载循环与 Recovery

**家庭 Wi-Fi 反复掉线或断连**

先确认同一家庭网络上的其他设备能否正常上网，排除宽带断网。无需客户修改路由器频段或加密设置。

1. 请客户让设备保持联网，可临时连接手机热点。
2. 请客户提供机身 SN，可在 `Settings > About` 或机背贴纸查看。
3. 客服将 SN 转交技术团队，直接为该设备定向推送固件（OTA Firmware Push）。

**在线功能或下载失败**

用另一项已安装的在线功能对照。全部失败先核 Wi-Fi 连接，再用稳定热点对照。仅更新失败记录版本、阶段和提示。

**Error 904 四步**，切换应用会暂停下载。

1. 重启主机。
2. 连接稳定 Wi-Fi。
3. 停留在更新页，不打开或播放其他应用。
4. 等约 10 分钟完成下载和安装，再打开目标功能确认不再循环。

稳定网络或热点仍立即报错，带 SN 和报错截图转技术。卡 Android Recovery 时短按电源键关机再重启一次。仍卡住或已重启无效，收 SN 和画面照片，转技术按 SN 远程取消 OTA 推送，不要求反复恢复出厂。

## 02.3 应用闪退或歌单冻结

区分启动、播放中和私人歌单故障。用同应用普通歌曲对照，保留歌单及数据，版本异常转技术。活动临近先用已验证的播放备选，以目标歌单或整曲播完验收。

## 02.4 U 盘 / TF 卡

先核机型是否支持对应介质和接口。未识别查插口及存储规格，已识别但无文件查本地播放器、目录和支持格式，能打开却中断则用已知可播文件对照。不要反复格式化。同一文件仍失败，记录表现和版本交兼容性复核。退机后停止排障。
