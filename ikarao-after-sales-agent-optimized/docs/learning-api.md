# 学习中心接口（七阶段分支）

同一工作台登录、同源 Origin、禁止缓存。服务端决定当前邮箱和操作者。客服可查看和提交已发送回复的逐目标评价，管理员可审批、拒绝、撤销和切换排序版本。无本地持久化服务时返回 503，不影响正常起草。学习记录不含邮件正文、姓名、地址、标题或任意自由文本。原稿、定稿及回信由已有受权处理详情查看。

- GET /review/learning/summary → {can_review, total, pending, approved, rejected, revoked, excellent, average, needs_improvement, unknown, resolved, known, resolved_rate, ranking_version, ranking_versions, strategies}。解决率为 0 到 1，全部未知返回 null。strategies 是 [{id,label}]，可选通用策略。ranking_versions 为整数列表，0 为基准。
- GET /review/learning/cases?status=pending&offset=0&limit=25 → {records,total,offset,limit}。status 可省略或 all/pending/approved/rejected/revoked。可加 thread_id、draft_id 精确筛选。记录字段 id, revision, thread_id, draft_id, goal, intent, outcome, rating, score, coverage, critical_error, strategy_id, guidance, kind, status, model, rules_version, references, customer_turns, followups, edit_ratio, metrics, created_at, updated_at。时间为 Unix 秒，score 及 coverage 为 0–100，未知得分或改写比例为 null。references 只含版本与匿名标识。kind 为 positive 或 avoid。rating 为 excellent / average / needs_improvement / unknown。
- POST /review/learning/feedback → 单条记录。请求示例 {"thread_id":"t1","draft_id":"d1","goal":1,"intent":"microphone","outcome":"resolved","metrics":{"intent":true,"rounds":true,"accuracy":true,"emotion":true,"tone":true},"critical_error":false,"strategy_id":"reuse_evidence"}。thread_id、draft_id 指向当前邮箱已有已发送记录，goal 为从 1 开始的目标编号，默认 1。outcome 取 resolved / partial / unresolved / unknown，默认 unknown。intent 可省略，默认使用原计划分类。metrics 各项可省略或为 null，true 表示达标。rounds 表示无可避免往返。critical_error 必须明确提交布尔值。策略可省略由服务端提炼。rating 由后端按证据计算，无需提交。修改同一目标需附 revision，会回到待审，旧版立即失效。
- POST /review/learning/cases/{id}/review 请求 {"action":"approve","revision":1}，action 取 approve / reject / revoke，可附 strategy_id 调整受控策略。返回单条记录。严重错误、证据不足、未知结果不得批准，需改进的案例仅可用作避错。撤销已批准项后不可再检索。
- POST /review/learning/ranking 请求 {"action":"publish","version":0} 或 {"action":"rollback","version":1,"target":0}。仅管理员，version 为当前版本。返回 summary。发布需有足够可比的已审核开发样本，盲测不参与。409 表示版本或状态冲突，422 表示证据不足或输入无效，404 表示无可用的当前邮箱记录。

后端独立挂载路由。按反馈请求只读关联现有生成及发送事件，服务端为新生成记录附加版本证据。不会在发送时绕过人工审批。历史无可信邮箱归属时拒绝关联。已批准策略只供写作与避错，不携带授权或产品事实。

## 联调状态

后端已挂载。独立验收 10:37 的内部信息与部分解决用例均通过。旧评分的 test_edited_rewrite_does_not_resurrect_old_score 当时仍从 E1/1 回退到 E3/5，请前端组按其文件范围核对。反馈侧使用已有 reviewed_preview_id 对应的原预览做差异基准，不采用未确认的重写。客服提交时可以不传 intent，服务端优先按生成时的主次诉求顺序关联目标，无法确认时归 general，不允许这类策略启用。

## 评分与权限边界

- 评分版本 quality-v1。解决 30，意图 20，往返 15，准确 15，情绪 10，改写 5，语气 5。解决、部分解决、未解决分别取 1、0.5、0。改写基于去除引用后字符二元组增删比例，只保留计数，不复制原稿与人工定稿。该比例只描述变化，不评价改写正确性。缺失维度不计权重，按覆盖权重归一。结果未知、缺少准确或意图评价、覆盖低于 80 时不评分。严重错误单列需改进且不可启用。已解决、得分至少 85、准确且意图达标为优秀。未解决、事实或意图不达标、低于 65 为需改进，其他为一般。仅优秀或非严重的需改进策略可审批。以上阈值为初始假设。
- 仅采用当前邮箱镜像中可匹配 sent.message_id 的客服发信。未同步时返回 404，等待现有同步，不发起 Gmail 查询。客户同一邮箱的历史轮次和发出后回信数是线程观察值，不能据此认定对应目标解决或失败。GET 列表按镜像刷新后续回信，不自动重评。版本与案例引用沿用 reply_focus_review.learning 存于现有生成事件，标识仅供审计。缺失旧证据保持未知，不用最新模型版本回填。每次提交、决策、发布、回滚均写入同一事务的版本审计。
- 排序仅基于同邮箱、同意图、同情绪、同优先级、同模型和规则、同评分版本、同正反类型的已审批开发组评价。每种策略至少 10 个不同匿名客户组，至少两种策略可比，单项差异限制在 ±0.05。只调整已通过相关性与权限检查的策略顺序。启用期 180 天。管理员手动发布或切换至先前版本，0 为不调整。策略只来自固定目录，不能修改退款、保修或安全规则。
- 在项目目录用 python -m app.learning_blind <本地学习库路径> --mailbox <工作邮箱> --split holdout 只读输出盲测汇总。使用带私有随机盐的客户分组，约 20% 留出。同一客户使用不同地址仍可能跨组，需独立评审核验。该留出用于排序效果观察，不自动评判因果。匿名组、逐封记录和正文不会写入报告。没有人工标注时不报告提升。

## 后端交付快照

READY_FOR_REVIEW。2026-12-07 最新补充的内部标识、评分标签和部分解决变体已通过独立验收。按有无剩余未解释陈述判断整件是否解决，不针对某封邮件给出指定答案。旧评分复测也已通过。独立回归 independent_review 及 independent_learning.LearningLifecycle 共 14 项通过。tests/test_learning_center.py 及 evals/support 的 Pytest 36 项通过。检索组独立接口的恶意候选测试需单独核对，学习中心只允许固定策略目录，实际起草会按有效版本重新取回策略，拒绝检索返回的外来正文。本地后端冻结校验文件存于 .data/sq-tmp/backend-freeze.sha256。

最终联合复测更新：检索组加入候选防护后，independent_review 与 independent_learning 共 21 项全部通过，包含直接注入脏候选。全量 unittest 602 项中 598 通过、4 项因未启动 Firestore 模拟器跳过。以上均为离线合成验证。

## 前端联调与评分归属

READY_FOR_REVIEW。设置目录的「学习中心」使用当前邮箱汇总，解决率以结果已知的目标为分母。表格按规则、模型和可用的排序版本分组。超过 25 项时明确标注当前页，避免将分页数据当作全量统计。处理详情中仅已有发送记录提供「评价回复」。目标编号 1–100，按线程和已发送草稿精确读取；无变化时不写入，更新附带原 revision。审核按钮同时要求管理员身份和 can_review，服务端独立鉴权。

草稿详情按线程、草稿及最新客户消息核对归档 parent_message_id。缺少可核对的关联时隐藏评分。重写响应的 reviewed_preview_id 仅在采纳后随保存或人工发送预览提交。后端核对预览所属操作者、原修订、线程版本和消息。手改后可保留该轮情绪与优先级，不把已修改正文当作原文照搬的知识证据。旧评分独立两例均已复测通过。

2026-12-07 前端离线实测通过 Chrome 布局与学习中心 27 项、快速回复 24 项。浏览器连接进程内 FastAPI，使用临时合成归档完成评价、采纳及撤销，12 个接口响应均为 200。未发送邮件。可复查结果位于应用目录 .data/learning-qa/ 下，源文件校验清单位于 .data/learning-qa/frontend-freeze.sha256。

## 直接审核发送的归属

IN_PROGRESS。前端组请在 sent 事件中持久化已由服务端核对且绑定本次确认快照的 reviewed_preview_id，禁止采信未经核验的请求字段。学习中心负责以该次 sent 的关联优先，其次是已保存采纳的预览，再回到原始生成事件。同线程、同草稿、预览早于采纳，不使用最后一个未采纳预览。

后端兼容接线已完成，第 22 个用例模拟发送通过。现有后端确认快照从 FeatureStore.preview 通过令牌、草稿、邮箱、操作者及完整性校验后，将其 reviewed_preview_id 作为 knowledge_generation_id 经原有知识审计白名单存入 sent。学习中心优先识别原生 sent.reviewed_preview_id，兼容此知识来源标识。前端组如已实现 sent.reviewed_preview_id，请在这里说明，后端将去掉重复写入。无须改起草策略。

READY_FOR_REVIEW。直接发送归属的独立第 22 例已从失败变为通过。独立学习与检索 15 项通过，学习中心、工作台及业务回归 61 项通过。新增第 23 例为安全兜底语句问题，联合复测 22 通过、1 失败。按本次冻结起草策略的要求未改该项。已更新后端校验清单，未改回测输入。
