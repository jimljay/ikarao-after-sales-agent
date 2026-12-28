# 知识卡集中审批总单

正式生效 ready **43** ｜ 待审批 **6** ｜ 🔴 红灯 **5** ｜ 🟡 黄灯 **1**

全库校验 通过 ｜ 37 条护栏回归 37/37 通过

按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。

## 🔴 红灯待审区（高风险） · 5

### 留机折扣阶梯、微瑕部分退款与错发配件一线授权矩阵（待定标）

- card_id `policies-keep-unit-discount-and-wrong-item-matrix` · [原卡](../04-policies-and-orders/keep-unit-discount-and-wrong-item-matrix.md) · `04-policies-and-orders/keep-unit-discount-and-wrong-item-matrix.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-dec-welcome-audit-30, internal-brand-guardrails, historical-2026-batch2-1000-and-policy-lock-20261225
- 自动定档 声明 red，政策与订单，风险词 退款，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - **2026-12-25 政策定稿**　Amazon 故障客户拒绝换新、坚持纯退款时的协商挽留，以及老客户因设备过保（>1 年）或人为损坏申请的复购折扣，均由**人工议价审批**。**AI 严禁自报任何退款或折扣比例、金额。**
- **一线必守的三条规则**
  - **主动问留机折扣，必须正面答复。** 未拆箱的 Break X2（`1a27eaf528ae72f5`）客户问能否折价留机。首封回应折扣诉求并提请人工审批，不得只发退货指引。获批后用 `KEEP_UNIT_DISCOUNT_CHOICE` 同封列明留机折让和退货条件，请客户二选一。
  - **错发配件装不下，直接补发或换货。** Break X1 错发音箱包，拉链拉不上（`1a28ecbd05a68997`）。核对适配款后走 `WRONG_ITEM_RESHIP_REPLACEMENT`，严禁用小额补偿劝客户留下无法使用的配件。
  - **静态微瑕有清晰照片，免拍视频。** Break X2 触控屏有像素亮点（`1a261d1dbb2bac97`）。客户愿留机并申请小额部分退款，清晰照片即满足提交审批的取证条件。严禁再索取 10–30 秒视频，获批后用 `MINOR_DEFECT_PARTIAL_REFUND`。
- **红灯授权矩阵 [待管理层定标]**
  - T1–T3 的比例、金额上限和审批人权限均待签核。一线不得自行报价，个案只引用人工批准的条件。T4 优先于其他档位。
  - 档位 · 适用情形 · 留机折让权限 · 审批条件与处理
  - T1 · 未拆箱或因个人原因考虑留机 · [待定标 % / $ 上限] · 审批人及权限 [待定标]，核准退货选项与运费

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 非官方渠道电气安全豁免与第三方/老款麦芯片兜底政策（待定标）

- card_id `evidence-electrical-safety-waiver-and-legacy-channel` · [原卡](../05-evidence-and-safety/electrical-safety-waiver-and-legacy-channel-policy.md) · `05-evidence-and-safety/electrical-safety-waiver-and-legacy-channel-policy.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-dec-welcome-audit-30, internal-brand-guardrails, code-emotion-safety-priority
- 自动定档 声明 red，风险词 safety，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **电气安全红线与绿色通道**
  - 客户从 Amazon 二手拍卖商购入 Break X2，报告过热、拔电时冒火花、充电线熔化（`1a28671761bc7237`）。所有渠道立即触发 P5 安全急停，先保护人身安全，免等核单或豁免审批。
  - **立即停用、停止充电并远离。** 仅在无需靠近或触碰故障机、受损线材且能安全操作时拔电。仍有紧急危险时先撤离并联系当地应急服务。禁止通电复现、拍视频或要求客户靠近、触碰、搬动设备。
  - **无接触取证。** 仅复用已有的安全距离照片、熔毁外观照及 SN 照片。SN 可从包装或购买记录查找，缺失也立即升级，严禁要求翻转带电设备。
- **安全事件需管理层分别签核**
  - [待定标] 电气安全事件是否豁免非官方渠道或二手拍卖渠道限制。
  - [待定标] 是否免寄回原机，在书面或已有照片确认安全处置后直接走绿色通道换新。用 `ELECTRICAL_SAFETY_FAST_TRACK` 提交人工复核，未获批不得承诺豁免、处置或换新。
- **eBay / 第三方真机与老款停产麦芯片兜底**
  - **质量故障或配件兼容性客诉中，严禁向客户推销官翻机（Refurbished）。** 适用于第三方真机和停产麦芯片个案（`1a27b64187c821bf`）。
  - 排除安全风险后，先核机型及主机 SN 第 5 位字母（适用机型的 a/b 频段互不兼容）。在 `Settings > About` 连点 `About` 5 次查看 `Microphone RX Version`，静态照片或文字即可，免拍视频。
  - [待定标] 由管理层明确第三方渠道真机与已停产老款麦芯片的统一兜底方案，包括原厂替代件、跨代升级折抵及部分退款上限。核准前不承诺适配、库存或金额。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 社交媒体私信（FB Messenger & Instagram DM）｜分流、收证与跨渠道协同规范

- card_id `evidence-social-media-dm-triage-and-handoff` · [原卡](../05-evidence-and-safety/social-media-dm-triage-and-handoff.md) · `05-evidence-and-safety/social-media-dm-triage-and-handoff.md`
- 机型 ALL ｜ 渠道 ALL
- source_id production-social-inbox-815, internal-brand-guardrails
- 自动定档 声明 yellow，风险词 safety，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **1. 先核渠道和长度**
  - FB 377、IG 438，共 815 会话、8,325 条消息。客户单条中位数 32 字符，客服中位数 41 字符，P90 为 329 字符。每条 1–3 句，建议 ≤ 320 字符，只讲一个核心结论或最多两步轻自查。禁用邮件标题、Dear Customer 和 Best regards, Ikarao Team 等长落款。
  - `social_inbox.py` 的 `CHANNELS` 将 page 映射为 facebook、instagram 映射为 instagram。普通回复须有控制权、渠道已配置且距最后入站不足 24 小时。Instagram DM 单条硬上限 **1,000 UTF-8 字节**，预览会剔除首尾空白并拒绝空文或超限文本。替换变量后重算字节，中文和表情不能按字符数估算。
- **2. 合并未回复消息**
  - 统计到 886 次连发，常见为连续 2–6 条。先读完最新未回复窗口内所有短句和附件，例如问候、求助、照片、症状。合并成一个问题统一回答，只补问缺项，严禁只回首句问候。发送前有新消息时重新核对。
- **3. 纯媒体、快拍与撤回**
  - 纯媒体或互动类涉及 206/815 会话（25.3%）。仅有图片、视频、快拍或帖子转发时，粉丝晒唱和展会互动简短致谢，不建故障单。疑似故障或订单截图用一句话确认具体诉求，不猜硬件损坏。遇到 `[消息已撤回]` 忽略该项，不追问隐私或要求重发。
- **4. 六类分流**
  - 主题可交叉，按当前诉求选择。以下将跨渠道协同与售后留档分开处理。
  - **售前选型、价格与渠道**（144 会话，第一大实质主题）。在私信内用 2–3 句回答，X2 有 6.35 mm（1/4"）接口，峰值 300 W，X1 峰值 460 W。实时价格指向 ikarao.com 或 Amazon 官方店，不转邮件，不把峰值当持续功率。
  - **KaraFun、App、麦克风与供电**（合计 172 会话）。按症状给 1–2 步。首次兑换需全新邮箱和未兑换 SN。双麦不充查共同供电、揭除麦底透明保护膜，单麦不充才换槽，S3 无槽。主机按机型核瓦数。Wi-Fi 频繁掉线直接收 SN，保持联网，交技术定向推固件。
- **5. 历史违规反例**
  - 严禁要求 PayPal 私转差价升级换机，包括历史 S1 换 X2 私收 $23 的做法。
  - 不以“现在是中国时间早上 9 点”等内部时差拖延。未经批准不得要求客户先取消 Amazon 退货申请。
  - 发送前校对品牌名与拼写，禁用 amzon、distrubuter、hte 等残缺写法。
- **6. 发送前复核**
  - 核对原工单、现有附件与最新进展，再从短话术选一个适用分支。已读未回先致歉并给下一步，合作、粉丝互动和故障分别处理。只在私信收必要资料，不在公开评论中索取邮箱、订单号或 SN。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 五大核心售后动作英文槽位模板与渲染契约（供 AI-Escalation 接入）

- card_id `templates-action-slot-rendering-contract` · [原卡](../06-templates-and-tone/action-slot-templates-and-rendering-contract.md) · `06-templates-and-tone/action-slot-templates-and-rendering-contract.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-dec-welcome-audit-30, internal-brand-guardrails, internal-skills-production, historical-2026-batch2-1000-and-policy-lock-20261225
- 自动定档 声明 red，风险词 安全，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - Ikarao After-Sales AI Upgrade 接入 模板源文件 v1.0。五套模板均为红灯待审，仅供 `ikarao-after-sales-agent-optimized / AI-Escalation` 生成人工复核草稿，禁止自动发送。
  - 先查未解除的安全风险。P5 立即急停并升级，保护性提示不等商业审批。普通场景按触发条件选用，命中排除项即停用该模板。
  - 表内槽位均为必填字符串。按指定来源填入英文，逐一替换方括号及槽名。无审批记录不推算金额、比例或豁免上限。
- **1. 退货指引与面单 · `RETURN_GUIDANCE_AND_LABEL`**
  - **触发**　客户已同意退回商品，人工已核准渠道、原因及退件路径。适用于官网 30 天内退货，也适用于 Amazon 客户邮件报障后需寄回原机的 MCF 换新。
  - **排除**　退件未获授权、无需寄回，或 Amazon 故障客户拒绝换新、坚持纯退款且仍待人工协商。安全风险未解除。
  - Here are the return instructions for your order.
- **2. 留机折让与退货二选一 · `KEEP_UNIT_DISCOUNT_CHOICE`**
  - **触发**　客户主动询问折让或明确愿意保留可用商品，人工已核准折让及退货两种方案。
  - **排除**　客户已明确只退货。错发不兼容、功能缺陷或安全风险。静态微瑕申请部分退款走专用模板。
  - Yes, we can offer a discount if you keep the [ITEM]. You have two options.
- **3. 错发补发或换货 · `WRONG_ITEM_RESHIP_REPLACEMENT`**
  - **触发**　已核实错发、正确适配款及获批的补发或换货路径。
  - **排除**　正确型号或兼容性未核实。仅缺件或存在安全风险。
  - I’m sorry we sent the [WRONG_ITEM] instead of the [CORRECT_ITEM]. We can [REMEDY].
- **4. 静态微瑕部分退款 · `MINOR_DEFECT_PARTIAL_REFUND`**
  - **触发**　清晰照片已确认静态微瑕，不影响核心功能，客户愿意留机并申请部分退款，金额已获批。
  - **排除**　功能异常、安全风险或不兼容错发。客户要求退货或退款已执行。
  - Thank you for the photo. I’m sorry about the [DEFECT_DESCRIPTION]. We don’t need a video.
- **5. 电气安全急停与人工升级 · `ELECTRICAL_SAFETY_FAST_TRACK`**
  - **触发**　任何渠道报告火花、冒烟、过热、熔线等电气危险，或历史危险尚未解除，立即按 P5 升级。
  - **排除**　仅咨询规格且无危险迹象。已明确排除危险且无未解除的历史风险。
  - Please stop using and charging the [AFFECTED_ITEM] immediately. Stay away from it. If there’s immediate danger, leave the area and call local emergency services.
- **全局发送前检查**
  - 规则 ID · 阻断条件 · 修正方式
  - `unresolved_slot_blocker` · 必填值缺失、空白、格式错误，或成稿残留占位符、未声明槽位 · 退回补核来源，再渲染全文
  - `online_paid_repair_blocker` · 线上购买时提及或暗示付费寄修、付费换件或换屏 · 删除付费维修话术，转人工核定可行方案

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 社交媒体私信（Messenger & IG DM）｜10 套极简短对话标准模板

- card_id `templates-social-media-dm-short-replies` · [原卡](../06-templates-and-tone/social-media-dm-short-templates.md) · `06-templates-and-tone/social-media-dm-short-templates.md`
- 机型 ALL ｜ 渠道 ALL
- source_id production-social-inbox-815, internal-skills-production
- 自动定档 声明 yellow，风险词 safety，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 按分流规范先读完连发消息。每次只发一条匹配的英文引文，已有信息不重问。每条 1–3 句、≤ 300 字符，IG 另核 1,000 UTF-8 字节。
- **1. 售前快速选型**
  - 适用 X1 与 X2 对比。禁把峰值说成持续输出。
- **2. 购买渠道与大促保价**
  - 新购用第一条，降价咨询用第二条。禁承诺补差或金额。
- **3. KaraFun 六个月首次激活**
  - 仅限已核活动资格的首次申请。禁引导重复兑换或索取验证码。
- **4. 麦克风不充，30 秒分流**
  - 有槽机型双麦不充用第一条，仅单麦不充用第二条。禁让双麦同时不充者换槽，S3 跳过。
- **5. 主机快充与 Wi-Fi 频繁掉线**
  - 第一条仅限 X2，第二条用于反复断连。禁跨机型套用瓦数或声称固件已推送。
- **6. 售后一次收证**
  - 适用已明确症状且确需核验的普通故障。禁要求危险故障复现或拍摄。
- **7. 线上与门店维修分流**
  - 线上付费寄修询问用第一条，实体店用第二条。禁承诺换新或门店处理结果。
- **8. 跨渠道催办**
  - 适用邮件或工单未获回复。禁另开重复单或要求已解决者再提交。
- **9. 已读未回**
  - 适用 left on read 且已有问题描述。禁用时差解释或要求复述。
- **10. 合作与粉丝互动**
  - 测评、KOL 或经销商用第一条，粉丝晒唱用第二条。禁私下报价、承诺寄样或误建故障单。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

## 🟡 黄灯待审区（中风险） · 1

### 密码重置三场景、开机邮箱报错与家长控制 OTA 排查

- card_id `apps-account-password-email-error-and-parental-control` · [原卡](../03-apps-and-services/account-password-email-error-and-parental-control.md) · `03-apps-and-services/account-password-email-error-and-parental-control.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-dec-welcome-audit-30, internal-case-sop-40
- 自动定档 声明 yellow，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **Level 0 · 密码重置**
  - 首封按已知场景直接给步骤。场景不明时，同封列出以下三条路径，避免只反问“哪个密码”（`1a23c4681a8d263d`、`1a25b873f8b2d702`）。文字即可，严禁索取密码、PIN 或验证码。
  - **Ikarao 官网账号**　在官网登录页选择 `Forgot password`，用注册邮箱接收重置邮件。
  - **KaraFun 会员账号**　在 KaraFun 登录页重置密码。未收到邮件时核对邮箱拼写并查看垃圾邮件箱。
- **Level 0 → 1 · 开机提示“邮箱错误”**
  - 先确认报错页面及所属 App，核对邮箱拼写、首尾空格、网络连通性和系统日期/时区。严禁套用 KaraFun 6 个月试用流程（`1a2761ac4f57eac5`）。
  - 仍失败时只补缺失的静态报错截图、脱敏邮箱和 SN，提醒遮挡截图中的个人信息，转人工核查绑定关系，免拍视频。
- **Level 1 · 家长控制 OTA 推送资格**
  - **Shell S3**　到 `Settings > Parental Controls` 查看。功能分批开放，未见入口时交技术核查推送资格。
  - **Shell S1**　严禁照搬 S3 菜单（`1a25adf16b35b194`）。只需提供 `Settings > About` 当前固件版本号和 SN，静态照片或文字均可，**免拍视频**。交技术确认 OTA 推送资格，不预先承诺推送。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

## 批量批准

仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。

```sh
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"
```
