# 后端接入与上游选择 · 2026-12-14

**主参考**　Google LangExtract 的 langextract-usage。GitHub 仓库当日 39,699 stars，Apache-2.0。真实 SKILL.md 讲解如何给文本、抽取类别和 few-shot 样例，返回带字符区间的抽取。支持本地 Ollama；输入为文本，图片须先取得本地观察。此模板采用其「最短原文值 + 对应源段位置」方法。没有复制上游代码，本模板依赖仅为 Python 标准库。[固定版本技能](https://github.com/google/langextract/blob/0c2cd083f42a4ea5a38fdf6b135eca5e405cc271/skills/langextract-usage/SKILL.md) · [许可证](https://github.com/google/langextract/blob/0c2cd083f42a4ea5a38fdf6b135eca5e405cc271/LICENSE)

**附件参考**　Docling 的 docling skill。GitHub 仓库当日 71,940 stars，MIT。真实 SKILL.md 描述本地 PDF、扫描页、图片、Office 和 HTML 转换为统一文档结构。可供抽取层使用页码、文字、表格和版面；它不决定客户身份、SN 所有权或照片故障原因。当前复用工作台已有附件链即可，零新增模型或许可证费用。两处星数均为仓库统计。[固定版本技能](https://github.com/docling-project/docling/blob/8020a63ab69d73335a8f2d50ff5a58f24eca3fb4/docling/.agents/skills/docling/SKILL.md) · [许可证](https://github.com/docling-project/docling/blob/8020a63ab69d73335a8f2d50ff5a58f24eca3fb4/LICENSE)

## 正常业务入口

1. 在 `app/feature_routes.py` 的资料读取流程、`app/customer_profiles.py::ingest/ingest_enriched` 使用同一份已授权线程快照。利用 `scoped_view`、客户原创/引文拆分、`customer_inquiry.order_subject` 和既有平台表单校验。提取可用的历史原文，避免回读 Gmail；新来信重算仅本线程及当前客户范围。保留既有非空人工字段和人工清空标志。
2. `app/document_reading.py`、`app/image_evidence.py` 提供附件 ID、原消息、原页/区域、可信文字、条码和局限。每个设备/包裹用独立实体。图片若还在处理中，先返回文字；异步完成后重新核对邮箱、消息版本和人工编辑状态。无文字的图走获准的本地视觉或人工观察，再传 `visual`；没有可用视觉返回 unknown，不由 OCR、文件名或邮件正文代填。
3. 将本地语义提取结果作为 `candidates` 附在源段上，或用已存在的规范化解析器产生可信字段观察。输入三方数据只复用 `customer_erp`、`company_device_lookup`、`shipment_channel` 的身份限定结果。普通邮件适配器 [workbench_input.py](../scripts/workbench_input.py) 复用 scoped_view、order_subject、customer_evidence_body；平台表单与业务回执由宿主另外传入。先在本地导出 `scripts/extract.py::extract(snapshot)` 的返回值给 `product_summary`/资料投影使用；`serial_number=observed` 不自行触发正式查号。由宿主维护字段溯源和资料修订，校验 thread/message/revision 后再投影，避免跨客户、跨设备、迟到结果与人工操作冲突。
4. 后端可把函数纳入应用模块，模板本身放在项目业务 skills 目录。仅将文件放入技能目录不会自动接上 `customer_profiles` 或 `agent_runner`。起草侧只取允许给模型的已验证或明确标注客户自述的最小信息。当前正式激活字段/内部渠道保持原工作台的用途与可见范围。候选、冲突以及空值只提示客服，禁止自动填作定论。
5. 先做同版快照的并行只读对照，再在隔离环境走一次真实资料 API → 回复准备 → 重新打开的链路。分别测试客服更正后照片迟到、两台机器相似 SN、换箱同线程编号、手工清空、历史回电和填表人/收件人不同。按字段统计精确匹配率、可读字段漏填率、人工覆盖冲突数和无依据确认数。记录分母与来源；示例通过仅代表模板契约，不等于生产业务入口已经接通。

**复核命令**　在技能目录运行 `python3 examples/check.py`；`python3 scripts/extract.py examples/thread.json` 打印完整证据。examples 中均为人工构造数据，输出不包含真实客户材料。

**业务回放**　把本地应用根加入 PYTHONPATH，在应用原有 Python 环境运行 examples/workbench_replay.py。同一组合成邮件分别走适配器和宿主已有的 customer_profiles.ingest，后者仅写临时 SQLite。该回放验证接入边界；两个入口在对照中分别调用，运行系统仍需显式调用新模板。文本偏移相对于送入抽取器的消息片段，若界面使用原始 MIME 需以来源映射换算。
