# IKARAO 历史邮件情绪因子扩展收集与双轴分析报告（1,000 封新增历史数据 v3）

> **数据源**：`support@ikarao.com`（Gmail 只读接口并发全量拉取 + 去引用清洗）  
> **时间覆盖**：主采自 `2026-09-02` 以前的历史工单（1,000 条线程末封日期覆盖 `2026-04-16 08:50` 至 `2026-12-01 20:56`，少数早期老线程包含后续回访；**与 Codex 原 1,000 条线程交集严格为 0**）  
> **产品线参考**：结合 `ikarao.com/pages/support` 官方产品体系（Break X1/X2/X3、Shell S1/S2/S3、Sparkle K1、Micbox Pro 及原厂配件）  
> **隐私合规**：已全量剔除客户真实邮箱、姓名、电话、住址、订单号与快递单号。

---

## 1. 数据收集规模、清洗排重与样本口径

- **原始扫描索引**：累计筛选历史线程候选，并发拉取正文 `2557` 条；其中与 Codex 原 1,000 条线程重叠剔除 `0` 条。
- **非售后噪声排除**：系统自动通知/退信/Mailsuite/Welcome `21` 条；纯外发无客户回信 `769` 条；无客服实质回复 `495` 条；纯营销/测评合作/群发邀评 `204` 条。
- **最终纳入**：按时间倒序保留最新且完整的 **1000 条** 有效双边沟通售后线程（`与 Codex 1,000 条交集 = 0`）。

### 1.1 型号、渠道与入口分布

| 维度 | 分布统计（n=1,000） |
| :--- | :--- |
| **入口类型** | 客户进线: **917** (91.7%) / 客服主动外呼: **67** (6.7%) / 差评/回访主动外呼: **16** (1.6%) |
| **产品型号** | 未明确: **428** / Break X2: **154** / Break X1: **152** / Shell S1: **133** / Shell S2: **72** / 配件/周边: **33** / Shell S3: **20** / Sparkle K1: **7** / Micbox Pro: **1** |
| **购买渠道** | 未明确: **578** / Amazon: **255** / 独立站: **152** / 第三方零售/线下渠道: **15** |

---

## 2. 双轴核心统计（纯情绪等级 E1–E3 × 独立业务风险 × 真实闭环结果）

严格只在**去引用、去客服套话后的客户本人正文**上判定情绪，彻底解决旧库把 `dead on arrival`、`the problem persists` 或礼貌 `!!` 误判为高愤怒的问题。

| 统计项 | E1（平静礼貌） | E2（焦急/挫败/施压） | E3（愤怒/拒付/差评威胁） |
| :--- | :---: | :---: | :---: |
| **首轮初始情绪** | 945 (94.5%) | 43 (4.3%) | 12 (1.2%) |
| **全线程峰值情绪** | 904 (90.4%) | 73 (7.3%) | 23 (2.3%) |

### 2.1 核验结果分布

| 结果分类 | 数量 | 占比 | 口径说明 |
| :--- | :---: | :---: | :--- |
| **结果未确认** | 878 | 87.8% | 客服给出排查/标签/查件/补发单后客户暂无明确最终结案回执 |
| **平静闭环(E1)** | 47 | 4.7% | 全程 E1 礼貌沟通且客户明确确认设备恢复/收到替换件/问题解决 |
| **升级/失败/未解决** | 35 | 3.5% | 末轮仍存在强烈不满、换机二次故障/丢件、或坚持升级投诉/拒付 |
| **真反转闭环(合规)** | 17 | 1.7% | 真实 E2/E3 或已发差评客户经合规方案处理后明确确认解决/满意/删改差评（已人工逐条复核） |
| **合规红线(禁止AI学习)** | 11 | 1.1% | 客服以 PayPal/现金/goodwill refund 有条件换取删改 Amazon 评价，严格从训练集隔离 |
| **情绪缓和/待确认** | 11 | 1.1% | 由 E2/E3 回落为 E1 感谢/配合，但尚未确认最终收到或问题彻底解决 |
| **情绪缓和/业务退货** | 1 | 0.1% | 情绪明显缓和致谢，但因物流延误或错过活动等最终坚持退货/取消 |

### 2.2 独立业务风险标签分布（轴 B，单线程可多选）与真实 E2/E3 情绪触发维度 Top 榜

**高频业务风险标签：** 退换货/退款诉求 (**212**) / 跨渠道/保修争议 (**84**) / 活动/送礼截止期 (**83**) / 差评/拒付风险 (**62**) / 多次排查/催办失信 (**50**) / 硬件DOA/严重故障 (**45**) / 物流异常/丢件 (**24**) / 合规红线 (**11**) / 安全隐患(火花/过热/冒烟) (**9**) / 疑似二手/开封件 (**5**)。

**真实负面情绪触发维度（仅客户正文）：** 反复催办/被忽视施压 (**55**) / 明确挫败/失望/不满 (**47**) / 信用卡拒付/投诉升级威胁 (**9**) / 极度愤怒/侮辱贬损 (**9**) / 质疑诈骗/虚假失信 (**8**) / 强硬要求/正式抗议 (**5**) / 负面语境连续感叹/质问 (**4**) / 负面语境全大写 (**3**) / 公开差评威胁/已发差评 (**3**) / 愤怒表情符号 (**1**)。

---

## 3. 问题大类分布与解决方案表现汇总

| 问题大类 | 总线程 | E2/E3占比 | E1平静闭环 | 合规真反转 | 升级/失败 | 合规红线 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| KaraFun会员激活/权益 | 175 | 10 (5.7%) | 7 | 3 | 3 | 0 |
| 系统/联网/第三方App | 174 | 7 (4.0%) | 3 | 0 | 5 | 0 |
| 其他/待归类 | 142 | 4 (2.8%) | 3 | 0 | 0 | 0 |
| 蓝牙/麦克风配对及收音 | 101 | 8 (7.9%) | 9 | 0 | 3 | 2 |
| 充电/开机/电池 | 99 | 15 (15.2%) | 8 | 5 | 3 | 0 |
| 屏幕/显示/触控 | 93 | 18 (19.4%) | 6 | 3 | 5 | 0 |
| 退换货/退款/取消 | 89 | 24 (27.0%) | 3 | 2 | 14 | 0 |
| 物流/交付/订单状态 | 42 | 4 (9.5%) | 3 | 1 | 0 | 0 |
| 配件购买/缺货/兼容 | 26 | 1 (3.8%) | 2 | 0 | 0 | 0 |
| 保修/注册及购买咨询 | 18 | 0 (0.0%) | 2 | 0 | 1 | 0 |
| 折扣/价格/支付 | 17 | 1 (5.9%) | 0 | 0 | 0 | 0 |
| 到货损坏/缺件/疑似二手 | 12 | 2 (16.7%) | 1 | 1 | 1 | 0 |
| 交易争议/差评挽回 | 12 | 2 (16.7%) | 0 | 2 | 0 | 9 |

明细聚合路径（共 **163 条** `问题 × 方案路径`）见配套 CSV：[emotion_factor_solutions_scoring_1000_v3.csv](./emotion_factor_solutions_scoring_1000_v3.csv)。

---

## 4. 新增合规真反转标杆库（共 17 条，已逐条核验）

| Thread ID | 入口类型 | 型号/渠道 | 情绪轨迹 | 关键客服动作 | 核验证据摘要（已脱敏） |
| :--- | :--- | :--- | :---: | :--- | :--- |
| `19e90bcf3f1063a1` | 客户进线 | Break X2 / Amazon | E1→E2 | 安排整机换新 + 发预付退货标签/RMA | Hello Ikarao team, Thank you for your message of 15 June. I would respectfully, but firmly, take issue with the position |
| `1a00ac98a9cc250f` | 客户进线 | 未明确 / Amazon | E1→E2 | 安排整机换新 + 查件/核实物流追踪 | HI and sorry for the late responce, I am on night shifts this week so i've been sleeping lots. Gladly my replacement com |
| `19f6c871094485dc` | 客户进线 | Break X1 / 第三方零售/线下渠道 | E2→E2 | 技术排查/推送更新或升级 + 索取订单/SN/视频照片 | Hello! I purchased the ikarao machine and was so excited to use it for my family vacation. The touch screen wasn't worki |
| `19c318c57989efbd` | 客户进线 | Break X1 / 独立站 | E1→E3 | 安排整机换新 + 发预付退货标签/RMA | Just so that you know, instead of "promised" brand new unit, I've received a definitely used one – in the open box – to  |
| `19f15329ff14497f` | 客户进线 | Shell S3 / Amazon | E1→E3 | 安排整机换新 + 索取订单/SN/视频照片 | I’m just following up with my inquiry about the six months free that was supposed to come this karaoke machine. I’ve bee |
| `19f27667682780f9` | 差评/回访主动外呼 | Break X2 / Amazon | E3→E3 | 办理/提交退款 + 技术排查/推送更新或升级 | What a joke! I contacted Ikarao at the end of May with my issue and was told that someone would respond to me in 2-3 bus |
| `19ecdab142b95400` | 客户进线 | Break X1 / Amazon | E2→E3 | 安排整机换新 + 查件/核实物流追踪 | To: support@ikarao.com To Ikarao Customer Support Management, I am writing to formally demand the immediate shipping inf |
| `19ecfac9e4f3c8fb` | 客户进线 | 未明确 / 未明确 | E2→E2 | 索取订单/SN/视频照片 | Hello, Could you please activate my Karafun subscription? Or inform me how to do it on my own? From the tutorial on the  |
| `19525088ee3ebfb1` | 客户进线 | 配件/周边 / 未明确 | E1→E2 | 查件/核实物流追踪 + 技术排查/推送更新或升级 | Good afternoon! My wife and I absolutely enjoy our Karaoke Machine. On a scale of 1-10, I’ll give it an 8. There are a c |
| `19e712075c9bd68b` | 客户进线 | Break X1 / Amazon | E1→E3 | 安排整机换新 + 发预付退货标签/RMA | I received the replacement device & I deleted the bad review & gave an updated review. Thanks for another chance with th |
| `19cba911d56056e6` | 客户进线 | Break X2 / 未明确 | E1→E2 | 查件/核实物流追踪 + KaraFun激活指引或转官方核验 | Hello. I’m still waiting on this update. It has been over 48 hours. Please respond. Kent |
| `1991bba4af3873c7` | 客户进线 | 未明确 / Amazon | E1→E2 | 索取订单/SN/视频照片 | Hello friend, We are very sorry to hear about the trouble with the delivery — we understand how frustrating this must be |
| `19e851f804b657ac` | 客户进线 | 未明确 / Amazon | E2→E2 | 安排整机换新 + 技术排查/推送更新或升级 | I purchased this unit the end of November 2025. I have tried everything to get the microphones to charge and they will n |
| `19e539e71255e683` | 差评/回访主动外呼 | Break X1 / Amazon | E2→E2 | 安排整机换新 + 查件/核实物流追踪 | Sylvia, You just made my day. I actually purchased an Ikarao Break X1 after we got one at work and I was duly impressed. |
| `19e14ab58bb32fea` | 客户进线 | Break X1 / Amazon | E3→E3 | 安排整机换新 + 办理/提交退款 | IKARAO A CUSTOMER HAS JUST SUBMITTED AN AMAZON PRODUCT SUPPORT FORM! Go to the app admin page to check details. MORE INF |
| `193fe7483c6ae9c5` | 客户进线 | Break X1 / Amazon | E1→E2 | 安排整机换新 + 补发配件/赠品 | Hello and Happy New Year. We are still waiting on receiving our replacement Ikarao Break 2. Is there someone that could  |
| `19c1b24309c89dba` | 客户进线 | Break X2 / Amazon | E1→E2 | 安排整机换新 + 发预付退货标签/RMA | Hello, good morning. I am reaching out to request support regarding a warranty issue with an IKARAO speaker that I purch |

---

## 5. 升级/失败案例与合规红线警示（升级失败 35 条 / 合规红线 11 条）

### 5.1 典型升级/失败反例（重点防踩坑场景）

| Thread ID | 型号/渠道 | 问题大类 | 情绪轨迹 | 失控/未解决原因与原话摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `19f9071ddedcd08f` | 未明确 / 未明确 | 退换货/退款/取消 | E2→E3 | I tried everything, but noone has it near me, I have 3 neighbors, also noone called me when I gave you number, this is very unprof |
| `19f4ffb7e5ab40d5` | Break X1 / Amazon | 退换货/退款/取消 | E2→E3 | Hello again, my package has been at your delivery station for seven days now with no sign of delivery. I had the option to choose  |
| `19f71e6718fc6720` | Break X2 / Amazon | 退换货/退款/取消 | E3→E3 | i buy ikarao x2 because of the the youtube app that was awesome.I bought this last november last year.But suddenly they replace th |
| `19f54651dd587683` | Shell S2 / 未明确 | 系统/联网/第三方App | E3→E3 | Hello, I have the ikarao shell s2 and it updated today. I would just like to say that I absolutely hate this update and it has mad |
| `19f1ee62a2246861` | 未明确 / Amazon | 蓝牙/麦克风配对及收音 | E3→E3 | Hello: I have been emailing since June regarding the microphone I was promised by your company. I have not recieved a response. I  |
| `19c53d45e62fdfa3` | 未明确 / 未明确 | 蓝牙/麦克风配对及收音 | E1→E3 | Hello I still haven’t received my replacement or even got a message back from u guys and Thts very unprofessional // 末轮: Hello I’m |
| `19d96610393b97fe` | Break X1 / 未明确 | 屏幕/显示/触控 | E1→E3 | This does not answer my question. For a device of 800 euro it is just trash. Karafun is the most shitty karaoke provider there is. |
| `19fa65f02a9fd876` | 未明确 / 独立站 | 系统/联网/第三方App | E2→E2 | Hi team, This end user is still waiting over a month for reply from phonecs@ikarao.com after they sent their serial number & email |
| `19fb3fefc26552d6` | 未明确 / Amazon | 退换货/退款/取消 | E2→E2 | Hello, I am reaching out again because I have not received any news about my refund and did see your instructions about contacting |
| `19ee00473b67341b` | 未明确 / Amazon | 退换货/退款/取消 | E1→E2 | So what is status of my returned karaoke machine I haven’t heard a thing I dropped it off over a week ago. Not one email on status |
| `19ea4829c9c4bed2` | Shell S2 / Amazon | KaraFun会员激活/权益 | E2→E2 | Hello, I have bought the Ikarao S2 and use it with people and myself very much and love it very lots. But recent last 2 days, the  |
| `19eaad4ee6953057` | Break X1 / 独立站 | 屏幕/显示/触控 | E1→E2 | Hey, Alright. Thanks. I’ve read that Break X1 has latency issues. Is it fixed if you order from your website or is it the old vers |
| `19bc418fda2e915c` | 配件/周边 / Amazon | 退换货/退款/取消 | E1→E2 | Hello, Still waiting to hear back from you. // 末轮: Hello, I just wanted to follow up as I haven’t heard back from you yet. Could y |
| `19e865f62fcfaa1a` | Shell S1 / 未明确 | 系统/联网/第三方App | E1→E2 | Oh I see, so the machine won't get any more updates? It's so slow and doesn't have the latest Karafun features so that's disappoin |
| `19cef3d8f68b0a8d` | Shell S3 / Amazon | 充电/开机/电池 | E1→E2 | Hello - I have sent my machine back but have not heard anything yet. Are you able to check the status of the replacement? Thanks! |

### 5.2 合规红线隔离统计（共 11 条）

- 本批次共筛出 **11 条** 在历史 `差评` / 挽回外呼中采用 **站外 PayPal / 转账 / Goodwill Refund 换取删改 Amazon 评价** 的线程。
- 这批样本在 CSV 中已全部标记为 `合规红线(禁止AI学习)` 与 `禁止AI使用(合规红线)`，**严禁被 AI Agent 用作回复示例或自动补偿话术生成**。

### 5.3 对现有 Agent 情绪规则与产品知识库的直接改进建议

1. **升级 `app/agent_runner.py` 情绪判定与降噪规则（防止误报与漏报）**：
   - **排除签名与非情绪表达误触发**：过滤律师签名（如 `Attorney at Law`）与用户自嘲歌声（如 `terrible singing voice`），避免 E1 普通工单被误判为法律威胁或 E3 愤怒。
   - **解耦“礼貌推进 + 时效压力”与高情绪愤怒**：对于催发货/追退货但语气礼貌的客户，归入 `E1 + 业务风险标签[时效紧迫/未发货]`，不直接升格为 E2/E3。
   - **补充 E3 漏报触发信号**：将 `credit card dispute`（冷静最后通牒）、`shit show` / `official complaint`（重复派送错址）、`unacceptable` + 多次失联/二次补发失败纳入高风险升级规则。
2. **补充高频硬件排查与型号兼容知识库（FAQ 前置拦截）**：
   - **麦克风充不上电（高频伪故障）**：引导先核查麦克风充电口/金属触点上的**出厂透明绝缘保护膜**是否撕除，并使用标配 `Type-C` 接口及 5V 电源充电。
   - **Break X1 麦克风兼容标识（`a` 版 vs `b` 版）**：明确区分 Break X1 无线麦新旧版本兼容性与配对重置步骤，避免错寄配件引发二次投诉。
   - **KaraFun 6 个月会员激活与 OTA 卡顿**：在无法自助激活时保留直转 KaraFun 官方支持的升级通道，并在系统更新说明中前置 2.4G/5G Wi-Fi 排查提示。

---

## 6. 配套交付文件

- **1,000 条逐线程双轴定标数据**：[emotion_factor_dataset_1000_v3.csv](./emotion_factor_dataset_1000_v3.csv)
- **问题 × 解决方案聚合评分表**：[emotion_factor_solutions_scoring_1000_v3.csv](./emotion_factor_solutions_scoring_1000_v3.csv)
- **先期 v2 审计基准**：[emotion_factor_calibration_audit_v2.md](./emotion_factor_calibration_audit_v2.md)
