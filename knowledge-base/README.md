# Ikarao 售后知识库

从客户的问题出发，先确认机型、硬件版本和购买渠道，再选处理步骤。每张卡片顶部记录适用范围和出处，正文给出可以核对的事实。先看[产品资料](01-products/official-links/manuals-and-video-tutorials.md)或[序列号识别](01-products/revisions-sn/sn-and-hardware-revisions.md)。

## 六个核心库

|目录|用来回答什么|
|---|---|
|01-products|型号、随箱件、兼容性和说明书在哪里查？|
|02-troubleshooting|故障怎样逐步排查？|
|03-apps-and-services|应用、账户和服务如何使用？|
|04-policies-and-orders|订单、配送、退换与保修适用哪些条件？|
|05-evidence-and-safety|需要哪些证据，何时停止排查并升级？|
|06-templates-and-tone|怎样组织客户回复、控制语气？|

两个隔离区分别保留依据和测试材料。raw-sources 存官网快照和手册提取稿，evals 存评测案例。两处内容都不直接作为已审核答复。本批只填充产品库。

## 五维 Frontmatter

每张 Markdown 卡片以两行独立的 `---` 包围 YAML 字段。每行一个键，字符串用双引号，数组采用 JSON 行内写法。以 [Schema](schema/card.schema.json) 为准。

|维度|字段与示例|
|---|---|
|机型|模型数组 `models: ["Break X2"]`|
|硬件|版本 `hardware_rev: "ALL"`，有差异可写版本数组|
|渠道|`channels: ["official_site"]`，也支持 amazon、walmart、dealer、ALL|
|地区|`regions: ["GLOBAL"]`|
|处理阶段|`turn_stage: "any"`，或 first_reply_self_check、evidence_collection、manual_escalation|

另填唯一 id、可读 title、与一级目录一致的 domain、非空来源数组 source_ref、带引号的日期 updated_at 和状态 status。来源路径从 knowledge-base 起算。ready 可按适用条件引用，review 待人工确认，archived 仅供追溯。多源冲突时保留各自适用条件，按订单和实机复核。

## 在仓库根目录使用工具

```sh
/usr/bin/python3 knowledge-base/scripts/validate_kb.py
/usr/bin/python3 knowledge-base/scripts/sync_official_support.py --verify
```

第一条检查卡片格式与字段，第二条核验本地官网资料。退出码 0 表示对应检查通过，仍需人工复核版本和业务结论。需要刷新官网快照时先运行 `/usr/bin/python3 knowledge-base/scripts/sync_official_support.py --help` 查看同步选项，核对变更后再更新卡片与日期，重跑两项检查。

## 从 00-inbox 到准入

将脱敏材料放入 00-inbox，人工核实并登记 schema/trusted_sources.json，提炼为对应 01–06 域的 review 卡，保留 source_id 与 source_ref。扫描只处理域内卡片，不会自动解析原始附件。在仓库根目录运行以下命令。

```sh
/usr/bin/python3 knowledge-base/scripts/check_guardrail_rules.py
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --scan
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --auto-promote-green
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve CARD_ID --reviewer REVIEWER
/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --archive CARD_ID --reason REASON
```

校验器跳过规则文件的 # 注释，回放 32 条合成样本，任何差异返回非零并阻止上架。扫描生成 00-inbox/pending-reviews 待审单。自动上架仅限通过校验和测试的无冲突官方绿灯产品卡。黄红灯核实后由人工批准。审批和下架会移除对应待审单，状态变更写入 00-inbox/approval_audit.jsonl。替换命令中的占位符后按需执行。

## 集中审批

- 运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --consolidate`，生成或覆盖 `00-inbox/CONSOLIDATED_APPROVAL_PACK.md`，按实际档位集中审阅。
- 仅将人工已确认的卡片填入 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids ID1,ID2 --reviewer "姓名"`，逐张放行并记账，完成后重新校验并刷新总单。
