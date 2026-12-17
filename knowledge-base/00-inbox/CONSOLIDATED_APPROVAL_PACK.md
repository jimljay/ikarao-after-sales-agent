# 知识卡集中审批总单

正式生效 ready **34** ｜ 待审批 **6** ｜ 🔴 红灯 **6** ｜ 🟡 黄灯 **0**

全库校验 通过 ｜ 32 条护栏回归 32/32 通过

按实际最高风险分区。摘要供复核，勾选不会改变卡片状态，重新生成会覆盖本单。

## 🔴 红灯待审区（高风险） · 6

### 跨来源规格差异与客服待审口径

- card_id `products-cross-source-spec-discrepancies` · [原卡](../01-products/revisions-sn/cross-source-spec-discrepancies.md) · `01-products/revisions-sn/cross-source-spec-discrepancies.md`
- 机型 Break X1、Break X2、Shell S1、Shell S2、Shell S3 ｜ 渠道 ALL
- source_id official-manuals-pdf, official-products-catalog, official-support-v4-guided
- 自动定档 声明 yellow，风险词 warrant
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

- **已由产品部定标**
  - 对客答复功率统一采用官网宣传的峰值功率（Peak Power），Break X1 460W、Break X2 300W、Shell S1 280W、Shell S2 140W、Shell S3 80W。仅在客户专门追问说明书细项时解释，分路功率或额定功率与峰值功率属于不同物理指标，并非参数冲突。不得将峰值当作持续输出或自行换算 RMS。
- **官网待补与待核实事项**
  - 以下四项待审。先核对订单 SKU、机身型号和说明书版本。
  - 核对项 · 来源差异或缺口 · 建议答复与人工定标
  - Shell S1 随箱麦 · 导购概览 1 支，蓝色和金色商品标题均写 2 支自充电无线麦，另有 4 麦套装。 · 请提供下单页和到货合照。按 SKU 核对外箱、分箱与独立配件包，再判定缺件。请销售确认各套装清单。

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

### 5 天分层回访、视频超限与 OTA 回退英文话术

- card_id `templates-presales-and-followup` · [原卡](../06-templates-and-tone/pre-sales-and-followup-templates.md) · `06-templates-and-tone/pre-sales-and-followup-templates.md`
- 机型 ALL ｜ 渠道 ALL
- source_id internal-skills-production, historical-sep-nov-return-audit-1377
- 自动定档 声明 yellow，风险词 safety，非产品域，缺少 source_id 或来源未全部获官方绿灯授信，排障决策
- 冲突检查 无重复 ID 或同机型同标题

**正文核心要点**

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

## 🟡 黄灯待审区（中风险） · 0

## 批量批准

仅替换为人工已确认通过的 ID 和审核人，在仓库根目录执行。

```sh
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids CARD_ID_1,CARD_ID_2 --reviewer "姓名"
```
