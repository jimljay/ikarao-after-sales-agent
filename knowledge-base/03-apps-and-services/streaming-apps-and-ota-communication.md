---
id: "apps-streaming-and-ota-communication"
title: "第三方流媒体 App 使用与 OTA 更新沟通"
domain: "03-apps-and-services"
gate_tier: "yellow"
status: "ready"
approved_by: "human"
aliases_en: ["youtube 15 song playlist limit", "playlist only shows 15 songs", "youtube buffering", "youtube playlist limit", "youtube login", "install spotify", "spotify missing", "where is spotify", "music library", "download spotify app", "lyrics not displaying", "Spotify has no lyrics", "lyrics not showing", "Bluetooth lyrics", "preinstalled Spotify"]
models: ["Break X1", "Break X2", "Shell S1", "Shell S2", "Shell S3"]
hardware_rev: "ALL"
channels: ["ALL"]
regions: ["GLOBAL"]
turn_stage: "any"
source_id: ["official-support-v4-guided", "candidate-feishu-docs", "internal-skills-production", "historical-dec-welcome-audit-30", "historical-hitl-dec30-31-95-edits"]
source_ref: ["raw-sources/official-pages/guided-help.json", "raw-sources/official-pages/videos.json", "../ikarao-after-sales-agent-optimized/skills/general-after-sales/SKILL.md", "1a2a802fb620ce79", "1a2c0656bb446d27"]
updated_at: "2026-12-31"
---

# 第三方流媒体 App 使用与 OTA 更新沟通

## 机内联网与播放控制

先确认主机已联网，再从当前应用列表打开可用的 YouTube、Spotify、Apple Music、Smule 或 StarMaker。按应用提示登录，在屏幕内选歌并测试播放。以当前机型和版本实际显示的入口为准。

麦克风实体播放、暂停和切歌键仅控制 **Local Music**，部分型号也支持基础蓝牙播放控制。第三方流媒体 App 不支持这些实体键，请使用 App 内的播放控件。若屏幕操作正常，仅实体键无法切歌，先解释控制范围。

官方教学视频参考 ID 为 `sCTsgLwce_c`、`1Lnbj2-sU8A`、`l1cZt7frhrM`、`DWO5aJ6Bdqw`。发送前核对视频内容与客户界面。

## Spotify 预装入口与禁装第三方 APK

Ikarao 机型（如 Shell S1/S2/S3、Break X2 等）已预装 Spotify。在设备主屏点击 **`Music` / `Music Library`** 即可进入 Spotify 并登录使用。

**无需单独下载安装，严禁手动安装第三方 Spotify APK**。第三方版本容易与预装版本冲突，导致闪退或无法登录。若手动安装后出现异常，先卸载手动安装的第三方包，再从主屏 `Music` / `Music Library` 进入。

若仍找不到入口或登录异常，核对当前机型的主屏图标和系统 OTA 版本。官方教学视频参考 ID 为 `1Lnbj2-sU8A`，发送前核对视频界面与客户主屏是否一致。

## 歌词不显示（Lyrics Not Displaying）与 Shell S3 自行下载 Spotify 后想退货

1. **歌曲授权**。部分歌曲没有获授权的歌词。同一应用里有些歌显示、有些不显示时，建议换一首有歌词的歌对照，不保证每首歌都能显示。
2. **播放来源**。手机或平板通过蓝牙（Bluetooth）串流时只传音频，Ikarao 屏幕不会同步显示歌词。建议直接在主机上使用内置 KaraFun 或预装 Spotify 播放。

Shell S3 客户因自行下载的 Spotify 不显示歌词而想退货时，先说明主屏 `Music / Music Library` 内已预装官方 Spotify，建议先用内置版测试，严禁手动安装第三方 Spotify APK。若客户仍希望退货，按原渠道退货流程处理，不以测试作为退货前提。

## 端内 App 已知限制与替代用法

**YouTube 歌单显示数量上限**（如仅显示前 15 首，`1a28f7b2a25a214d`）属于端内客户端或第三方接口的显示限制，非硬件故障。**严禁因此索要 SN 或 10–30 秒视频挂起工单**。仅在全局闪退或无法加载时按动态故障取证。

可直接建议客户打开 `More Apps → YouTube Web` 网页端、搜索单曲播放或把长歌单拆成短歌单，也可通过手机蓝牙播放伴奏。

**建曲库与歌词/输入边界**。先区分在线流媒体歌单与本地 U 盘/TF 卡曲库。未核实具体机型时，不承诺离线歌词同步或支持特定第三方输入法。

## 先判断客户遇到的具体问题

| 痛点 | 判断与处理 |
| --- | --- |
| 真实硬件故障 | 确认故障能否在 Local Music 等其他音源复现，记录异常部件和复现条件后转相应硬件排查。 |
| 使用方法误解 | 若仅在第三方 App 内无法用麦克风切歌，说明按键适用范围，并指引屏幕操作。 |
| 物流响应摩擦 | 若客户在等待到货或回复，先核查物流节点和上次跟进记录，说明已确认的进度与下一步。 |
| 场景期望错位 | 若大功率派对机型在小房间最低音量仍偏大，引导分别细调主音量、伴奏音量和麦克风音量。选型时可对比便携 Shell 系列。 |

## OTA 后列表或界面变化

先确认更新后缺少的入口、当前界面和客户想完成的操作。说明固件更新旨在修复第三方 App 闪退并改善底层兼容性，系统不支持固件降级回退。按客户当前可见的入口提供替代路径，例如打开 `More Apps -> YouTube Web`，或将机内相关 App 升级到当前可用的最新版本。

**英文参考**

I’m sorry the update made it harder to find the app you use. The firmware update was designed to address third-party app crashes and improve compatibility. The system doesn’t support rolling back to an earlier firmware version. If you see YouTube Web under More Apps, you can open it there. For other apps, please check whether a newer version is available on the speaker. If you still can’t find the app, please tell us its name and what you see under More Apps so we can guide you.

## 已剔除的旧飞书口径

严禁承诺下次 OTA 会重新预装 Netflix 或任何特定未经授权的第三方 App。严禁提供未经当前研发团队确认的上线时间。历史文档中的计划不能作为对客承诺。
