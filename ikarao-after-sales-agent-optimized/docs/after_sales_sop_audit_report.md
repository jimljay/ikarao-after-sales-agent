# Ikarao 售后邮箱历史工单挖掘与 SOP 审核报告

- **数据源**：`support@ikarao.com` 近期真实已发送回复与多标签工单（全程只读检索，未对邮箱做任何修改）
- **生成日期**：2026-11-30
- **隐私处理**：本报告已做全量脱敏，不包含客户真实姓名、邮箱、电话、地址或具体私密单号

---

## 一、挖掘发现的 6 项关键业务事实（可直接提升 AI 准确率）

相比通用的抽象框架，本次直接读取真实历史邮件发现了大量只有一线客服才知道的“隐性 SOP”：

1. **KaraFun 6 个月免费会员激活（Top 1 咨询）**：
   - 官方固定两前提：① **从未注册过 KaraFun 的全新邮箱**；② **设备 SN（`Settings > About`）未兑换过该权益**（无需固件升级）。
   - 官方激活视频教程：`https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view`
   - 异常升级流：客户用新邮箱仍只见月付订阅 → 收集「KaraFun 注册邮箱 + 机型/SN 照片 + 购买平台/订单号/购买日期」→ 发邮件给官方 KaraFun 团队做 `Membership Redemption Verification`（即使是非官方卖家如 eBay，也不武断拒绝，先发 KaraFun 核验）。
2. **无线麦克风隐藏诊断入口（Microphone RX Version）**：
   - 麦克风正常充电/亮灯但无声音或配对失败时，一线客服会要求客户查看隐藏版本号：`Settings → About → 快速连点 "About" 5 次 → 下滑找到 Microphone RX Version` 并拍照发回技术团队。
3. **麦克风充不上电标准隔离法**：
   - 第一步并非直接补发，而是让客户**互换两支麦克风的充电槽位**（排查是麦故障还是槽位故障）+ 提供机身 SN（`Settings > About` 或机身背面接口旁标签）。
4. **固件更新报错 `904` 与 Android Recovery 卡死**：
   - `Error 904`：系统在切到其他 App 时会自动暂停固件下载；标准 4 步法为「重启 → 稳定 Wi-Fi → 停留在更新页不切 App → 等待约 10 分钟」。
   - 卡死在 `Android Recovery` 界面：先短按电源重启测试；若重置后仍循环，提供 SN 转技术团队**远程取消该设备的 OTA 固件推送**。
5. **Shell S3 家长控制（屏蔽 YouTube）与 MICBOX PRO 扩展**：
   - 家长控制位于 `Settings → Parental Controls`（推荐替代 App：KaraFun、Smule）；该功能为分批推送，若客户菜单里没有，收集 SN 由技术团队远程推送新版本。
   - **MICBOX PRO + Break X1**：确认可同时连接 2 套 MICBOX PRO 接收器（插背面 2 个麦孔）+ 原机 2 支无线麦，实现 **6 支麦克风同时使用**。
6. **两类极易踩坑的真实邮件形态**：
   - **官网表单工单（`no-reply@powerfulform.com`，主题 `Thanks for submitting!`）**：客户在官网提交售后时，发件人是 `no-reply@powerfulform.com`，真实客户邮箱、单号、机型与上传的图片/视频链接都在正文列表里。如果直接按 `no-reply` 过滤就会漏单；如果直接回复 `From` 就会退信。
   - **外部视频/相册链接**：客户经常发 Google Photos（`photos.app.goo.gl`）、Google Drive（`drive.google.com`）或官网表单托管 CDN 链接而非邮件附件，系统必须单独提取并在 `[INTERNAL NOTE]` 高亮提示人工查看。

---

## 二、已沉淀的官方链接与追踪模板清单

| 用途 | 官方地址 / 规范 |
| :--- | :--- |
| KaraFun 6 个月激活视频教程 | `https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view` |
| Ikarao Quick Start 快速入门 | `https://drive.google.com/file/d/1qLfyVQU84D_vlVWdm2HUSqCyXhVEm09V/view?usp=drive_link` |
| 视频教程合集文档 | `https://docs.google.com/document/d/1TEOzDJIi6PgKrXmtPrJXJpCA7sJEVUQrLcioz5SVBd0/edit?usp=sharing` |
| 独立站物流追踪（Track123） | `https://www.track123.com/track?trackNos=<TRACKING_NO>` |
| 亚马逊 MCF / 补发追踪（Swiship） | `https://www.swiship.com/track?id=<TRACKING_NO>` |
| 客服热线 | `+1 302 367 7033` |

---

## 三、已同步落地的知识库与工程升级

- [skills/app-6month-activation/SKILL.md](../skills/app-6month-activation/SKILL.md)：已包含完整 4 分支决策树 + 官方教程链接 + 原版模板。
- [skills/general-after-sales/SKILL.md](../skills/general-after-sales/SKILL.md)：已全部升级为上述生产级排查步骤、隐藏菜单、错误码和原版模板。
- [app/email_parser.py](../app/email_parser.py)：已新增官网表单（`powerfulform.com`）解析、外部媒体链接提取、以及 `Mailsuite` 提醒过滤。
- [evals/golden_cases.json](../evals/golden_cases.json)：基于本次挖掘构建了 16 条覆盖全场景的脱敏评测集，可直接用 DeepSeek / Gemini + 领星 MCP 批量验收。
