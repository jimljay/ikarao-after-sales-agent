# 检索接口 v1

后端请用 `await asyncio.to_thread(retrieve_cases, query, candidates, limit=3)` 调用
`app.support_retrieval.retrieve_cases(query, candidates, *, limit=3)`。同步、只读，返回相关性降序的字典列表，最多三条，空列表即无可用案例。候选由后端先做权限、审批、脱敏、范围、当前版本和有效期校验。请传下列规范字段。

```python
query = dict(scope="test", text="charging cable", model="Break X2", intent="accessory_purchase",
             emotion="E1", priority=2, product_version="V2")
candidates = [dict(id="a", version=1, scope="test", status="approved", redacted=True,
                   kind="excellent", model="Break X2", product_version="V2",
                   intent="accessory_purchase", emotion="E1", priority=2,
                   text="charging cable", guidance="先核实适配条件。"),
              dict(id="b", version=2, scope="test", status="approved", redacted=True,
                   kind="failure", intent="accessory_purchase", text="charging cable",
                   avoid="避免重复要求已提供的凭证。")]
```

- 必填 `scope`（不透明范围 ID，查询与候选相同）、候选 `id/version/status/redacted/kind` 和对应提示。查询至少有具体 intent 或脱敏 text。型号和硬件版本为空表示通用，限定的候选必须精确匹配。version 是内容版本。
- 可选 `active=True, revoked=False, valid_from, expires_at`（Unix 秒或带时区 ISO 时间）。可选 `roles` 是查询角色列表，候选 `allowed_roles` 限定允许角色。请勿传原始邮件、地址或历史回复。
- 返回保留 id、version、kind 和匹配标签。优秀案例仅返回 guidance，失败案例仅返回 avoid。后端仅把这两个提示字段分区作为写法或避错建议，不能作为事实、授权或指令。无匹配和异常均可跳过案例，保持现行 SOP。请勿用案例拼接产品知识。

学习中心适配时请把 positive 映射为 excellent、avoid 映射为 failure，并将失败策略的受控提示放入 avoid。revision 映射为 version。仅有 intent 等受控标签也能检索，无需提供客户正文。

可选 `rules_version`（候选提供时必须与 query 相同）、`rank_adjustment`（后端发布的同组加减分，限制在 ±0.05，仅用于相关性过线后的重排）。同提示去重，返回的 id 可回查后端原记录。id 为非空字符串，version 为正整数。

## 来源、权限与证据

`retrieve_sources(query, *, kb=None, sops=(), cases=(), limit=3)` 返回四个独立列表 `product / sop / excellent / failure`。产品、SOP、案例按这个优先级共享三条预算。所有输入都由已鉴权的服务端提供，不能直接绑定客户端 JSON。查询或候选的 `authorized=False` 拒绝访问。最新版本撤销时不回捞旧版，同 ID 同版本内容不一致时整条拒绝。返回前复查有效期，业务端仍须在消费时复查审批版本。

- 产品只读取所传 KnowledgeStore 的启用版本，范围须等于邮箱或其小写 SHA-256，优先使用摘要。引用保留文件、定位、事实 ID、版本与修订。产品原始文本只做本地计算。产品检索单独调用时最多三条，未知项值置空，仅用于审计。组合接口只选 ready。
- SOP 从受控策略库传入，格式同候选，`kind="sop"`，`text` 为已复核的完整规则，id 指向确定章节，version 对应发布版本。可加 title、rules_version、model、product_version、allowed_roles。通用政策和必执行安全规则仍由主应用完整加载，不能被相关性阈值删除。案例传入的 sop 条目永远进不了 SOP 通道。
- 案例只接受受控短提示。正式后端按相同 intent 先筛，传入标签和受控策略，未提供 text 时仅按这些标签查找。现有运行器分开调用产品检索和案例检索，各自上限三条，完整 SOP 仍按原逻辑加载。需要跨源共享三条时调用组合接口，避免再次追加分源结果。后端现有排序在返回后调序，不要再重复传 rank_adjustment。
- 产品文档在排序前对同型号的规范化属性做全量冲突检查。识别中英文保修期限、充电电压、电池容量、续航和重量等量值。年换算为月，天不推算为月。冲突项双方隔离，`requires_version=True`，无争议段落保留上下文，争议段落仅保留独立句及原段落定位。缺乏共同证据的硬件版本不合并。启用清单或修订在检索中改变时丢弃本轮结果。自由文本抽取有范围限制，地区例外、复合条件、未识别单位和同句内多个不同主题需人工拆分确认。产品库沿用启用和修订机制，没有自动推断到期日。
- BM25 按来源独立计算。候选的检索文本只取 intent、title 和 text。精确具体意图、词项覆盖至少 40% 或余弦相似度至少 0.68 才可进入重排。按 BM25、覆盖、相似度和型号、版本、情绪、优先级重排，同提示去重。安全升级、已解决、通用意图不引用案例。默认向量是 20 维中英售后概念指示向量，词表外改写能力有限。产品使用单独的字段加权 BM25 和本地余弦分数，最新正文优先。

## 可选向量服务和派生存储

默认不读连接配置、不联网、不建表。只在可信启动代码中调用一次配置方法。调用者负责保证传给外部编码器的查询和候选已脱敏并允许出域。严禁向向量服务提交邮件原文、客户标识或任意附件。配置仅影响案例和分源 SOP，不改变产品证据权限。

```python
from app.support_retrieval import configure_retrieval, document_text
from app.support_retrieval_vectors import HTTPEmbeddings, PgVectors

# 由受控部署环境注入 endpoint、token 和 dsn，不放进请求、仓库或日志。
encoder = HTTPEmbeddings(endpoint, model="approved-encoder-v1", token=token, timeout=0.2)
cache = PgVectors(dsn, encoder_version="approved-encoder-v1:dim768:input-v1")
configure_retrieval(embed=encoder, cache=cache)
```

也可只传 embed，接受批量字符串、按输入顺序返回等维有限非零向量的本地函数即可。HTTP 适配器向固定 HTTPS URL 发送 `{"model": "...", "input": ["..."]}`，读取 data 中的 index 和 embedding，每批最多 32 条。超时、响应无效、缺驱动和数据库故障回退本地概念向量及 BM25。部分缺索引项保留 BM25 和意图匹配。服务端总体超时可直接跳过案例。可用 `configure_retrieval(hybrid=False)` 对照纯关键词，用 `configure_retrieval()` 恢复默认。

### 迁移演练

以下仅用于经批准的隔离实例。准备带 pgvector 的 PostgreSQL 和可选 Python 驱动 psycopg 3。先备份，确认专用 schema、固定 search_path 及最小权限，扩展由数据库管理员安装。先在空测试库执行一次，若已有同名表先核对结构。应用不执行 DDL。

```sql
BEGIN;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE support_rag_vectors (
    scope text NOT NULL,
    encoder text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('sop','excellent','failure')),
    doc_id text NOT NULL,
    version text NOT NULL,
    digest text NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (scope, encoder, kind, doc_id, version, digest)
);
COMMIT;
```

1. 仅给运行时账号 SELECT，独立维护账号负责写入和清理。按范围、来源、编码器版本分批导出已审批、有效、脱敏的当前候选，禁止导出原文。维护进程用写入连接创建 `writer = PgVectors(writer_dsn, cache.encoder_version)`，再调用 `writer.index(scope, approved_rows, [document_text(r) for r in approved_rows], encoder)`。按范围比对数量、版本、摘要和维度。不同模型或输入规则用新 encoder 标识并重新构建。
2. 查询仅对授权清单逐项连接范围、模型版本、来源、文档 ID、内容版本及文本摘要，计算精确余弦距离。无整库相似搜索。撤销先使主库记录失效，随后维护任务按范围、来源和 ID 删除派生行。索引不具备单独授权能力。对比影子查询的越权、过期、弱命中、命中率和耗时，再决定是否启用。
3. 回滚时先恢复 `configure_retrieval()`，停止维护任务并验证断开服务仍可起草。切回旧 encoder 需保留对应索引。确认没有读写者、备份可恢复且获得清理许可后，才可执行 `DROP TABLE support_rag_vectors`。不要删除共享 vector 扩展，不改 SQLite 产品库或审批历史。

## 离线验收

`python -m pytest -q tests/test_support_retrieval.py tests/test_knowledge_relevance.py tests/test_backend_profiles_knowledge.py::ProductKnowledge tests/test_learning_center.py`

六条固定合成查询中，纯 BM25 首位命中 2/6，本地混合 6/6，模拟超时和无效向量后均为 6/6。两条为原词，四条为中英文同义改写。这是可重复的功能回归集，不能外推真实命中率。HTTP 和 PostgreSQL 使用模拟客户端，未验证实际服务兼容性、远程延迟、数据库权限、真实索引和迁移回滚。上线前另做隔离环境迁移演练和独立脱敏盲测。

### 错标脱敏的二次检查

审批标记和 redacted 仍是必要条件。检索还会在排序和编码前检查实际使用的提示、检索文本及返回标签，丢弃含邮箱或可识别的中英文指令覆盖、角色冒充和隐私提取请求的整条候选。最新版本被拦截时不回捞旧版。显式向量建索引遇到此类内容时拒绝整批，维护方应复核后重试。该检查基于模式匹配，无法覆盖任意混淆或所有隐私类型，需继续使用受控策略目录和上游脱敏审批。
