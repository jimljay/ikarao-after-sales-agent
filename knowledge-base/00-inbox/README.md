# 日常投喂四步

1. 把资料放进这里，或告诉 AI 原文在哪里。不要放密钥或客户隐私。
2. 让 AI 按现有格式提炼卡片，放到 01–06 对应目录，标成 `status: review`，写清 source_ref 和注册表中的 source_id。混合风险取最高档。
3. 在仓库根目录运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --scan`，去 pending-reviews 看原因和冲突。
4. 运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --auto-promote-green`，绿灯自动 ready。黄红灯由人工核对原文后运行 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --approve 卡片ID --reviewer 姓名`。

下架用 `/usr/bin/python3 knowledge-base/scripts/ingest_and_gate.py --archive 卡片ID --reason "下架原因"`。变更记录在本地 approval_audit.jsonl。新增来源时同步更新注册表与 schema 枚举。
