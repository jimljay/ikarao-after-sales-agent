# Ikarao 售后知识库

六个核心库共 52 张卡片，50 张 `ready` 可供检索，2 张社交媒体私信卡保留 `review`，与邮件渠道隔离。先核对[机型](01-products/official-links/manuals-and-video-tutorials.md)、[硬件版本](01-products/revisions-sn/sn-and-hardware-revisions.md)和购买渠道，再选处理步骤。

| 目录 | 用途 |
|---|---|
| 01-products | 型号、随箱件、兼容性和说明书 |
| 02-troubleshooting | 故障排查 |
| 03-apps-and-services | 应用、账户和服务 |
| 04-policies-and-orders | 订单、配送、退换与保修 |
| 05-evidence-and-safety | 取证、安全与升级条件 |
| 06-templates-and-tone | 回复模板与语气 |

[五大动作槽位模板契约](schema/action_slot_templates.json)列出英文模板、必填槽位和发送前检查规则。

[Break X2](01-products/models/break-x2.md) 满电续航按保守口径答复，主机亮屏 ≥ 6 小时、息屏 ≥ 11 小时、无线麦克风 ≥ 20 小时。音量、亮度和灯光会影响实际续航。

## 校验与检索

从仓库根目录运行。卡片按 [Schema](schema/card.schema.json) 标注机型、硬件版本、渠道、地区和处理阶段。`raw-sources/` 保存来源资料，`evals/` 保存测试样本。

```sh
python3 knowledge-base/scripts/validate_kb.py
python3 knowledge-base/scripts/check_guardrail_rules.py
python3 knowledge-base/scripts/sync_official_support.py --verify
```

[编译索引](index/kb_index.json) 的 `cards` 仅收录 `ready` 正文，`excluded_cards` 只记录排除项的 ID、状态和路径。卡片或护栏变更后重新构建，日常检查用 `--check` 比对文件，不会覆盖索引。

```sh
python3 knowledge-base/scripts/build_kb_index.py
python3 knowledge-base/scripts/build_kb_index.py --check
python3 knowledge-base/scripts/query_kb.py --query "Break X2 续航多久" --model "Break X2"
python3 knowledge-base/scripts/eval_kb_retrieval.py --min-top3 0.95
python3 -m unittest discover -s knowledge-base/tests -v
```

[知识库 CI 模板](ci/knowledge-base-ci.yml)定义了对知识库或工作流变更的 push 和 pull request 检查（卡片校验、37 条护栏回归、索引比对、57 条黄金查询评测和单元测试）。将模板复制到 `.github/workflows/knowledge-base-ci.yml`（推送需 GitHub Token 具备 `workflow` 权限）即可启用自动 CI。评测命令要求 Top-3 ≥ 95% 且零泄漏，单测另核对 57 条全部命中 Top-3。本地 `raw-sources/pdfs/` 下的 PDF 不入库，CI 不单独运行官网资料核验。

## 集中审批

将脱敏材料放入 `00-inbox/`，核实来源并登记到 [可信来源表](schema/trusted_sources.json)，再提炼为对应目录的 `review` 卡，保留 `source_id` 和 `source_ref`。生成 [审批总单](00-inbox/CONSOLIDATED_APPROVAL_PACK.md) 后，仅用人工确认的 ID 和审核人替换占位符执行审批。

```sh
python3 knowledge-base/scripts/ingest_and_gate.py --consolidate
python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids ID1,ID2 --reviewer "姓名"
```

审批记录写入 `00-inbox/approval_audit.jsonl`。审批后重新校验、构建索引并运行评测。
