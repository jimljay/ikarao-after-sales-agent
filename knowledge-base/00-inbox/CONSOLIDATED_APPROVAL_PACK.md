# 知识卡集中审批总单

正式生效 ready **39** ｜ 待审批 **3** ｜ 🔴 红灯 **3** ｜ 🟡 黄灯 **0**

全库校验 通过 ｜ 37 条护栏回归 37/37 通过

按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。

## 🔴 红灯待审区（高风险） · 3

### 跨来源规格差异与客服待审口径

- card_id `products-cross-source-spec-discrepancies` · [原卡](../01-products/revisions-sn/cross-source-spec-discrepancies.md) · `01-products/revisions-sn/cross-source-spec-discrepancies.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id official-manuals-pdf, official-products-catalog, official-support-v4-guided
- 自动定档 声明 yellow，风险词 warrant
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **已由产品部定标**
  - 对客答复功率统一采用官网宣传的峰值功率（Peak Power），Break X1 460W、Break X2 300W、Shell S1 280W、Shell S2 140W、Shell S3 80W。仅在客户专门追问说明书细项时解释，分路功率或额定功率与峰值功率属于不同物理指标，并非参数冲突。不得将峰值当作持续输出或自行换算 RMS。
- **✅ 已核定/已补齐**
  - Shell S1 标配双麦。现售 Shell S1 标准单机版标配 **2 支无线麦克风**，4 麦套装另计。官网对比页概览所写的 1 支为旧标误差。
  - Shell S3 官方 PDF 已上线，见18 页说明书。
  - **Break X2 续航定标**。统一对外采用较低的保守值，主机亮屏 **≥ 6 小时**、主机息屏 **≥ 11 小时**、无线麦克风 **≥ 20 小时**。官网的 8 小时 / 30 小时与说明书第 30 页的 30 小时仅作背景记录，不得作为对客承诺。
- **官网待补与待核实事项**
  - 以下两项待补。
  - 核对项 · 来源差异或缺口 · 建议答复与人工定标
  - 各国站点替换配件购买链接待提供 · 缺少分站购买入口。 · 核对国家、机型和配件版本，勿猜测链接。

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

## 🟡 黄灯待审区（中风险） · 0

## 批量批准

仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。

```sh
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"
```
