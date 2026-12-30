# 日常投喂四步

1. 把资料放进这里，或告诉 AI 原文在哪里。不要放密钥或客户隐私。
2. 让 AI 按现有格式提炼卡片，放到 01–06 对应目录，标成 `status: review`，写清 source_ref 和注册表中的 source_id。混合风险取最高档。
3. 在仓库根目录运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --scan`，去 pending-reviews 看原因和冲突。
4. 运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --auto-promote-green`，绿灯自动 ready。黄红灯由人工核对原文后运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve 卡片ID --reviewer 姓名`。

下架用 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --archive 卡片ID --reason "下架原因"`。变更记录在本地 approval_audit.jsonl。新增来源时同步更新注册表与 schema 枚举。

## 集中审批

- 运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --consolidate`，生成或覆盖 `00-inbox/CONSOLIDATED_APPROVAL_PACK.md`，按实际档位集中审阅。
- 仅将人工已确认的卡片填入 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve-ids ID1,ID2 --reviewer "姓名"`，逐张放行并记账，完成后重新校验并刷新总单。

## 人工记录与待确认草稿

- `watchlist.md` 记录独立客户线程数 < 3 的零散问题。合并时按独立客户线程去重，不能直接相加。达到 ≥ 3 个线程后，仍须完成全流程人工核验（HITL）才能转为正式卡片。
- 待研发或产品确认的草稿直接放在 `00-inbox/` 下（如 `00-inbox/e200-303-karafun-community-songs.md`），在 `knowledge-base/.gitignore` 中逐文件放行。禁止放入 `pending-reviews/`，该目录仅供 `ingest_and_gate.py` 自动生成审批单。转为正式卡片后，删除草稿及对应的放行条目。
- 追溯来源仅用匿名化线程 ID，禁止记录客户姓名、邮箱或凭据。
