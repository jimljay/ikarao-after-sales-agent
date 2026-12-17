# 知识卡集中审批总单

正式生效 ready **27** ｜ 待审批 **12** ｜ 🔴 红灯 **7** ｜ 🟡 黄灯 **5**

全库校验 通过 ｜ 32 条护栏回归 32/32 通过

按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。

## 🔴 红灯待审区（高风险） · 7

### 主机供电｜先辨机型、批次与接口，再判断是否换修

- card_id `products-charging-specs-by-revision` · [原卡](../01-products/revisions-sn/charging-specs-by-model-and-revision.md) · `01-products/revisions-sn/charging-specs-by-model-and-revision.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id historical-sep-nov-return-audit-1377, official-manuals-pdf
- 自动定档 声明 yellow，风险词 安全，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 先核对机型、SN 前缀和实际接口。信息矛盾时转人工核版，严禁跨版套用。任何插口打火立即 P5 安全急停，停止使用和充电，不要求复现或通电拍摄。
  - 机型与版本 · 供电边界与首封说明
  - Break X1 · 两脚 AC 电源线，严禁套用 USB-C PD 充电头排障。
- **何时停止换头测试**
  - 历史核查中约 75%–82% 的供电求助涉及硬件、电池、BMS 或接口损坏，该比例仅适用于该批邮件。已用符合该版要求的单口 45W/65W PD 头仍失败、接口松动、插头断在口内，或换头短暂亮灯数日后复发，任一情形即停止试换，严禁反复要求购头。二封只补缺失的版本、已有适配器铭牌与断电外观证据，转人工换修。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 跨来源规格差异与客服待审口径

- card_id `products-cross-source-spec-discrepancies` · [原卡](../01-products/revisions-sn/cross-source-spec-discrepancies.md) · `01-products/revisions-sn/cross-source-spec-discrepancies.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id official-manuals-pdf, official-products-catalog, official-support-v4-guided
- 自动定档 声明 yellow，风险词 warrant
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 以下答复均待人工审批。先核对订单 SKU、机身型号和说明书版本。
- **功率标注**
  - 机型 · 导购 Peak Power · 说明书功率栏 · 建议答复与待定项
  - Break X1 · 460 W · 80 W + 15 W × 2 · 保留分路标法，请产品确认各路输出测试条件。
  - Break X2 · 300 W · 70 W · 按来源分别说明，待确认连续输出定义。
- **套装、续航与资料缺口**
  - 核对项 · 来源差异或缺口 · 建议答复与人工定标
  - Shell S1 随箱麦 · 导购概览 1 支，蓝色和金色商品标题均写 2 支自充电无线麦，另有 4 麦套装。 · 请提供下单页和到货合照。按 SKU 核对外箱、分箱与独立配件包，再判定缺件。请销售确认各套装清单。
  - Break X2 主机 · 导购概览最长 11 小时。手册各处与导购表的亮屏、灭屏数值见下方原文。 · 请分别记录满电亮屏和灭屏时长、音量与播放方式。请产品按屏幕状态确认适用版本和测试条件，暂不承诺固定时长。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 官网独立站｜30 天退换货细则与美加发货关税条款

- card_id `policies-official-store-30day-return-and-shipping` · [原卡](../04-policies-and-orders/official-store-30day-return-and-shipping-terms.md) · `04-policies-and-orders/official-store-30day-return-and-shipping-terms.md`
- 机型 ALL ｜ 渠道 official_site
- source_id official-site-policies
- 自动定档 声明 red，政策与订单，风险词 退款，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 仅适用于 IKARAO.COM 独立站美加订单。Support Policy 是目录，人工按现行政策正文、订单和结账明细核定。
- **退换货与费用**
  - 签收后 30 个自然日内须退回。先邮件联系 support@ikarao.com，附订单号、照片或视频及购买凭证。客服在 3 个工作日内判定资格。取得授权、退货地址和指引再寄，未经授权退回将拒收。
  - 保持收货原状，未穿戴或使用，保留标签、原包装，按装箱清单核齐配件。客户造成的损坏或遗失不退款。使用可追踪物流，建议加签收服务并保存单号。
  - 获批可视库存同型号换新，或退还含税商品全款。不收重新入库费，礼品包装费和原运费通常不退。官网概述列免费预付退货面单，费用细则按责任区分。错发、质量问题等我方责任，核准后提供免费预付面单，全额退款含运费。买错或不想要由买家承担退运费，勿无条件承诺免费。责任不清转人工。
  - 收到退件后 3–5 个工作日验货，再换货或通知退款审核结果。获批后 2–3 个工作日原路退款，银行入账可能更晚。已付款未发货可及时申请取消并全额退款，发货后不能取消或改址。
- **美国仓直发美国和加拿大**
  - 付款后 Express 通常 3–5 个工作日，Standard 多数 4–6 个工作日。周末或工作时间外（周一至周五 9:00–17:30 CST）下单、14:30 CST 后下加急单，下一工作日发货。偏远地址、天气和清关可能延误，不保证到货日。
  - 美国多数订单免运费，夏威夷、阿拉斯加、波多黎各、美属维京群岛及美军邮区除外。加拿大商品和运费看结账页。
  - 仅美国订单明确由商家代缴，结账含预估税费。适用预估条款时，海关实际收费超估算由我方补差，低于估算不退差额。加拿大不可直接套用美国含税承诺。跨区或跨国非本地仓发货且未声明关税时，收件人承担关税、税款（含 VAT）和可能的报关代理费。遇额外收费核对结账记录和海关单据，交人工判断。
- **其他渠道**
  - Amazon、Walmart、线下经销商按实际卖家和对应渠道办理退换。按内部保修兜底，一手正品故障案收齐 SN 和购买凭证后，内部在 3 个工作日内核查供货。逾期未解决由品牌直接接手保修方案，不推回经销商，不预承诺换新。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 5 天未回复分层自动回访规范｜8 项准入门槛与三级关怀边界

- card_id `evidence-followup-5day-tiered-sop` · [原卡](../05-evidence-and-safety/followup-5day-tiered-sop.md) · `05-evidence-and-safety/followup-5day-tiered-sop.md`
- 机型 ALL ｜ 渠道 ALL
- source_id internal-brand-guardrails, internal-skills-production
- 自动定档 声明 red，风险词 safety，红灯来源，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **八项须全部通过**
  - 线程最新非草稿邮件来自客服 support@ikarao.com，客户已回信则退出。
  - 从该邮件起静默 ≥120 小时（5 天，432000 秒），不足不进入。
  - 全线程排除退信、投递通知、自动回复、休假回复、群发垃圾邮件和 noreply、mailer-daemon、postmaster 等自动发件人。
  - 全线程排除 E3、SAFETY_RISK、DISPUTE_RISK，包括安全风险、法律、拒付、BBB/FTC、欺诈指控和差评威胁，转人工或主管。
  - 任一客户轮次出现 unsubscribe、stop emailing、do not contact 等拒联意图，或邮箱、线程已有退订标记，均跳过。
  - 按 (thread_id, last_message_id) 去重。线程在 14 天冷却期或有待审回访草稿时跳过。仅明确未建稿 draft_not_created 可重试，draft_failed 保留占位，先查是否已建稿。
  - 客户邮箱须有效且未被忽略。核当前表单，Shopify 邮箱与 Reply-To 冲突则跳过并标记 form_recipient_mismatch。
  - 已确认退款结案 refund_closed 排除。之后确认换货才可重新评估全部门槛。
- **通过后分层**
  - Tier 1 `unconfirmed_check_in` 默认档。排查、OTA 或收证后未确认结果，轻问是否有效或卡在哪一步。沉默不代表解决。
  - Tier 2 `resolved_care` 客户确认解决且无未解决信号，或客服确认换机已发出或送达且无后续投诉。关心使用情况，单有运单号不够。
  - Tier 3 `high_nps_advocacy` 确认解决或明确高度满意且无遗留故障，按客户实际表述致谢、给技巧，可自愿邀请亲友同唱。严禁返现、礼品卡、折扣或任何利益诱导好评。
- **Draft-only，绝不自动直发**
  - 设计默认关闭。启用后默认 dry_run 只预览，不建稿、不记去重。按客户语言起草，合规检查未通过记 blocked_compliance 并阻断。非预览模式仅建 Gmail 线程草稿或进入本地待审队列，缺 RFC Message-ID 或建稿回调时留本地。记录线程、末封、层级和草稿标识。正文不加签名，人工审核发送环节只加一次。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 收证与履约｜视频超限、拆包追踪和签收跟进

- card_id `evidence-large-video-and-fulfillment-hygiene` · [原卡](../05-evidence-and-safety/large-video-intake-and-fulfillment-hygiene.md) · `05-evidence-and-safety/large-video-intake-and-fulfillment-hygiene.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-sep-nov-return-audit-1377, historical-case-study-2006
- 自动定档 声明 yellow，风险词 safety，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 索取 10–30 秒故障视频时，同封说明超过 25MB 可发送 Google Drive、Google Photos、iCloud 或 Dropbox 设为持链接者可查看的链接。只分享去除个人信息的片段，无需反复裁剪。危险情形禁止要求复现。
  - 国际件必须同时给出承运商、单号及可点击查件链接。YT… 对应 YunExpress 与 Track123，TBA… 对应 Amazon MCF 与 Swiship。独立站主机和支架或配件分包时主动说明拆单，逐包列明内容和全部子单号。
  - DNR 显示送达未收，客户已查门口、信箱并询问邻居时，跳过重复模板，直接转人工发起承运商调查。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 高怒与失约｜承责、跟进节点及五条红线

- card_id `templates-escalation-recovery-and-antipatterns` · [原卡](../06-templates-and-tone/escalation-recovery-and-anti-patterns.md) · `06-templates-and-tone/escalation-recovery-and-anti-patterns.md`
- 机型 ALL ｜ 渠道 ALL
- source_id historical-case-study-2006
- 自动定档 声明 red，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **已核实 FBA 混仓误发开封件且未兑现跟进时**
  - 停止争辩是否收到邮件、曾否回电及客户是否接听。 “You’ve already explained what happened. I’m sorry we made you repeat it.”
  - 无条件承担发错货和失约责任。 “We sent you an opened unit and missed the update we promised. Both were our responsibility.”
  - 指定一人跟到底，填入可兑现的时间和时区。 “I’ll ask our fulfillment team to check how opened stock was mixed with new units. I’ll update you in this thread by [date, time and time zone], even if the review is still open.”
- **五条红线**
  - 禁以仓库搬迁等内部理由推诿已承诺的售后。
  - 禁用站外 PayPal、返现或赠品换删差评，禁要求先发删评截图再发货。
  - 禁在外语回复中混入中文机翻或附失效电话。唯一官方热线为 +1 302 367 7033。
  - 禁因措辞冷静、无脏话而忽视逐项列时间线追责。按至少 E2 与失约风险升级。
  - 禁未经审批承诺价保或退差金额。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 售前机型推荐、5 天分层回访与高频补充英文话术积木

- card_id `templates-presales-and-followup` · [原卡](../06-templates-and-tone/pre-sales-and-followup-templates.md) · `06-templates-and-tone/pre-sales-and-followup-templates.md`
- 机型 ALL ｜ 渠道 ALL
- source_id official-products-catalog, internal-skills-production, historical-sep-nov-return-audit-1377
- 自动定档 声明 yellow，风险词 safety，非产品域，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **售前选型**
  - 适用英文选购咨询。先问场地、携带和亲子需求，再择一段回复。未核 SKU 时禁承诺随机麦数、接口、价格或库存。导购列五款，K1 参考六机型对照。
  - 大型或移动聚会。For a large party, I’d pick the Break X1 for its 13.3-inch screen. For a medium-sized gathering, the lighter Break X2 is easier to carry and has a guitar input.
  - 家庭娱乐。For a dedicated karaoke room, I’d suggest the Shell S1 for its 10.1-inch screen. If your family enjoys a light show in the living room, try the Shell S2.
- **5 天回访英文草稿**
  - 仅通过全部八项门槛且静默 ≥120 小时后选用。退订、风险或已退款结案禁用。仅供人工审稿，禁止自动发送。
  - 排查步骤未确认效果时使用，禁推定已解决。
  - 确认解决或换机已送达且无新投诉时使用。仅有单号禁用，尚在途勿暗示已使用。
- **视频超限**
  - 仅在需要补充视频时附加。证据已足勿重复索取，危险情形禁止复现。
- **OTA 后希望恢复旧版**
  - 适用于系统固件更新后找不到 YouTube 入口。先核界面，禁承诺回退或保证入口可用。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

## 🟡 黄灯待审区（中风险） · 5

### Sense 500｜说明书待发布

- card_id `products-sense-500` · [原卡](../01-products/models/sense-500.md) · `01-products/models/sense-500.md`
- 机型 Sense 500 ｜ 渠道 ALL
- source_id 未登记，原始引用 raw-sources/official-pages/sense-500-user-manual.json, raw-sources/official-pages/support-manuals.json
- 自动定档 缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 官网 Sense 500 用户手册 当前为 “coming soon” 占位。
  - **禁止客服或 AI 猜测未发布参数。** 功率、电池、接口、随箱件、配对与兼容性均不得从其他机型推算。记录客户问题和外箱型号，转产品团队核实。正式手册发布并核对版本后再更新本卡。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 首次回复自查｜六类官方自助指引与适用边界

- card_id `troubleshooting-guided-help-step-by-step-flows` · [原卡](../02-troubleshooting/guided-help-step-by-step-flows.md) · `02-troubleshooting/guided-help-step-by-step-flows.md`
- 机型 ALL ｜ 渠道 ALL
- source_id official-support-v4-guided
- 自动定档 声明 yellow，非产品域
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **要点**
  - 先确认型号、当前连接方式和故障表现。按对应型号说明书操作。以下待核项仅供内部审核，不能作为已确认的官方操作发给客户。
- **1. 开箱开唱与音量**
  - 对照本机指南找到屏幕、麦克风收纳位和播放控件，按指南开机并播放伴奏。
  - 确认麦克风已开机，以舒适音量试唱，分清伴奏无声还是人声无声。记录麦克风指示灯和听到的声音。
  - 按本机指南核对主音量、伴奏音量、麦克风音量。DSP 混响调节须先核实该机型的控件，通用指引未给出统一按键或参数。
- **2. 手机蓝牙伴奏与 App 投唱**
  - 仅需播放手机声音时，确认机型支持手机蓝牙音频，按本机指南配对兼容手机，在手机播放伴奏并确认音箱出声。
  - 使用手机 App 点歌时，先确认 App 名称和希望传输的是声音还是画面。蓝牙音频连接不能证明支持手机镜像、无线投屏或任意蓝牙麦克风。电视 HDMI 属于有线连接，App 投唱步骤须按型号另核。
- **3. 电吉他与外接音源**
  - 先确认本机接口标识并索取接线照片。按说明书区分电吉他接入端 Guitar In、外部音源输入端 AUX IN 和送往外部音箱的输出端 AUX OUT。无声时先核对信号方向、哪一端无声及本机指南中的连接和音量说明。指定通用资料未给出各机型切换步骤，勿承诺全系具备这些接口。
- **4. USB 与 MicroSD（TF）本地曲库**
  - FAQ 提及可通过 USB 导入本地文件。先按本机指南导入，再检查本地播放。未识别时区分设备未出现、找不到歌曲和歌曲无法播放，记录介质类型、文件格式及屏幕提示。MicroSD（TF）支持情况、容量和格式限制待查本机手册，不建议直接格式化。
- **5. 户外使用**
  - FAQ 仅明确 Break X1、Break X2 为 IPX4。避免开放接口接触水，远离雨水、泳池溅水和潮湿环境，不据此推定可淋雨或浸水。其他机型须另查防护等级。高温直晒限制待核对应手册，勿给出未经证实的温度阈值。
- **6. 电池与长期存放**
  - 先询问存放时长、上次充电时间及当前电源指示。无法开机时按对应型号指南核对供电并记录反应。存放前补电、定期复充及长期亏电可能触发电池保护的说法需产品核实。指定通用指引未明确复充周期或保护恢复方法，不能据此认定无法开机的原因。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 麦克风首封排查与 60 秒自查图解

- card_id `troubleshooting-microphone-1page-self-check` · [原卡](../02-troubleshooting/microphone-1page-self-check-and-isolation.md) · `02-troubleshooting/microphone-1page-self-check-and-isolation.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3、MICBOX PRO ｜ 渠道 ALL
- source_id candidate-stage-review-packs, internal-skills-production, internal-case-sop-40
- 自动定档 声明 yellow，非产品域，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **历史样本与首封原则**
  - 139 例实质麦克风工单中，103 例涉及故障排查。其中 **43.7%（45/103）** 属于伪故障、使用误解或兼容问题，包括透明保护膜未撕、满电红灯灭被误判为不充电、Mic Priority 压低伴奏、用实体键控制流媒体、X1/X2 的 a/b 版错配，以及误扔泡棉或独立小盒中的麦克风。另 **56.3%（58/103）** 为硬件或触点故障。比例仅用于安排排查顺序，个案需按现象分流。
- **60 秒一页图文指南（人工审稿参考）**
  - 按下表配图，只向客户展示符合其症状的格子。**04.1 首封只取保护膜和共同供电两项，不附整页，不换槽，不索取订单号或 SN。**
  - 格 · 配图 · 自查说明
  - ① · 麦底与红灯特写 · 撕除出厂透明绝缘保护膜，轻擦金色触点。红灯亮表示正在充电，刚放上即灭可能已充至 100%。带 USB-C 口的外置款（如 MICBOX PRO）可用接入 5V 电源的 USB-C 线交叉测试。
- **场景 A · 04.1 双麦均不充**
  - Please make sure the speaker is on or the charging dock is connected to a compatible power supply. Check that the clear protective film has been removed from the bottom of both microphones. Do either of the red charging lights come on now?
- **场景 B · 04.2 单麦异常或 04.3 已连接但无声**
  - 人工按症状选用对应英文段。仅无声时跳过换槽。
  - **04.2** If one microphone charges normally and the other doesn’t, please swap the two microphones between the left and right slots. Does the same microphone still fail to charge, or does the problem stay with the same slot?
  - **04.3** If the music drops in volume when you speak, please turn off Mic Priority (Music Ducking). If the microphone is connected and its light is on but your voice is silent or cuts out, please go to Settings > About, tap About five times, and send us a photo of the Microphone RX Version line.

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 现场排障｜家庭网络、YouTube、麦槽与触屏分流

- card_id `troubleshooting-wifi-youtube-mic-field-fixes` · [原卡](../02-troubleshooting/wifi-youtube-and-mic-dock-field-fixes.md) · `02-troubleshooting/wifi-youtube-and-mic-dock-field-fixes.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id historical-sep-nov-return-audit-1377, historical-case-study-2006
- 自动定档 声明 yellow，非产品域，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **热点能连，家庭 Wi-Fi 连不上或几分钟掉线**
  - Break X2 等机型先对比手机热点。热点也断则收固件版本与 SN 转技术评估 OTA。仅家庭网络异常时，检查 Band Steering，分开 2.4GHz 与 5GHz 独立测试，检查 WPA3 单一模式能否改用 WPA2/WPA3 混合模式，关闭导致断网的过度休眠。分频无效同样转技术。
- **YouTube 播放故障与系统改版**
  - 无法播放、搜歌中断或播放到一半退出，优先更新至机内最新版 YouTube App。若询问 OTA 改版后能否卸载更新，直接说明系统固件不支持回退降级，提供 More Apps → YouTube Web，并记录界面反馈。
- **麦槽充至 70% 或放不稳**
  - 先查麦底出厂透明防刮绝缘保护膜是否已揭除、槽内磁吸触点是否有异物。两麦换槽，若故障跟随同一支麦且主机与另一支正常，核对 SN 第 5 位 a/b 版本，提交单支替换麦补发审批，避免整机退货。若故障固定在槽位，转查充电槽。
- **触控失灵**
  - 首次开机卡在语言页且触控无响应，按出厂触控硬件异常收证换修。35mm 支架倾倒跌落碎屏，即使音箱仍可出声也须停用，按物理外伤转人工评估维修或配件，勿做软件重置。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

### 第三方流媒体 App 使用与 OTA 更新沟通

- card_id `apps-streaming-and-ota-communication` · [原卡](../03-apps-and-services/streaming-apps-and-ota-communication.md) · `03-apps-and-services/streaming-apps-and-ota-communication.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id official-support-v4-guided, candidate-feishu-docs, internal-skills-production
- 自动定档 声明 yellow，非产品域，缺少 source_id 或来源未全部获官方绿灯授信
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **机内联网与播放控制**
  - 先确认主机已联网，再从当前应用列表打开可用的 YouTube、Spotify、Apple Music、Smule 或 StarMaker。按应用提示登录，在屏幕内选歌并测试播放。以当前机型和版本实际显示的入口为准。
  - 麦克风实体播放、暂停和切歌键仅控制 **Local Music**，部分型号也支持基础蓝牙播放控制。第三方流媒体 App 不支持这些实体键，请使用 App 内的播放控件。若屏幕操作正常，仅实体键无法切歌，先解释控制范围。
  - 官方教学视频参考 ID 为 `sCTsgLwce_c`、`1Lnbj2-sU8A`、`l1cZt7frhrM`、`DWO5aJ6Bdqw`。发送前核对视频内容与客户界面。
- **先判断客户遇到的具体问题**
  - 痛点 · 判断与处理
  - 真实硬件故障 · 确认故障能否在 Local Music 等其他音源复现，记录异常部件和复现条件后转相应硬件排查。
  - 使用方法误解 · 若仅在第三方 App 内无法用麦克风切歌，说明按键适用范围，并指引屏幕操作。
- **OTA 后列表或界面变化**
  - 先确认更新后缺少的入口、当前界面和客户想完成的操作。说明固件更新旨在修复第三方 App 闪退并改善底层兼容性，系统不支持固件降级回退。按客户当前可见的入口提供替代路径，例如打开 `More Apps -> YouTube Web`，或将机内相关 App 升级到当前可用的最新版本。
  - **英文参考**
  - I’m sorry the update made it harder to find the app you use. The firmware update was designed to address third-party app crashes and improve compatibility. The system doesn’t support rolling back to an earlier firmware version. If you see YouTube Web under More Apps, you can open it there. For other apps, please check whether a newer version is available on the speaker. If you still can’t find the app, please tell us its name and what you see under More Apps so we can guide you.
- **已剔除的旧飞书口径**
  - 严禁承诺下次 OTA 会重新预装 Netflix 或任何特定未经授权的第三方 App。严禁提供未经当前研发团队确认的上线时间。历史文档中的计划不能作为对客承诺。

- [ ] 批准上架 `ready`
- [ ] 继续留 `review` 挂起
- [ ] 退回修改

## 批量批准

仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。

```sh
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"
```
