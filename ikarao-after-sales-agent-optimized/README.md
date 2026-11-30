# Ikarao 售后邮件草稿 Agent · 优化版 1.1

此包保留原项目的售后 SOP、领星只读查询和 Gmail 草稿流程，优化了状态检查、模拟测试、邮箱扫描与自动通知。仅创建草稿，最终由客服审核并手动发送。

## Mac 快速打开

1. 解压到一个新文件夹，不要覆盖正在运行的旧版。
2. 双击 `start.command`。如系统不允许双击，在终端进入解压后的目录，执行 `bash start.command`。
3. 首次启动会查找可用 Python、创建 `.venv`、安装已验证版本的依赖，并生成本机专用 `.env`。
4. 打开 **http://127.0.0.1:8081/docs**。此包默认用8081端口，可与原版8080并存。
5. 在“2 · 模拟邮件”展开 `/debug/simulate`，点击 **Try it out**，选择一个 Example，点 **Execute**。默认 mock 模式不需要任何 API 密钥。

推荐 Python **3.12**；启动脚本接受3.12/3.13，交付验证环境为3.12。Python3.9不能安装所需 MCP 依赖。脚本可以使用已有的 Python，包括可用的本机 Codex Python 运行时；不下载或替换系统 Python。首次安装需要网络。其他操作系统可按下方手动步骤启动。

`mock` 只演示返回格式和风险标签，正文会明确标记 DEMO；不代表真实 AI 质量、订单状态或已连接成功。正式验证需要 `live`。

## 四个功能的变化

| 原接口 | 优化后 |
|---|---|
| `GET /healthz` | 保持快速、离线；列出缺少配置、修复提示及最近一次连接检测结果，不再将“已填写”等同于“已连接”。有明确返回 Schema。 |
| `POST /debug/simulate` | 四个预设案例；mock/live；多轮历史；Base64 图片/视频附件；返回分类、内部摘要、工具调用及有限的查询依据。不会操作 Gmail。 |
| `POST /cron/scan-inbox` | 默认只预览；限制单次数量；任务先持久化再执行；返回任务ID，结果列出成功、跳过、失败，可只重试失败线程。 |
| `POST /webhook/gmail-pubsub` | 校验 Google OIDC、服务账号、订阅和邮箱；持久化成功才确认；重复通知去重；使用 Gmail history 增量处理；重启恢复。 |

增加的辅助接口：

- `POST /connections/check`：主动检测模型、领星、Gmail。模型检测会发一条短测试请求，可能产生少量费用。
- `GET /debug/examples`：获取预设工单。
- `GET /jobs`、`GET /jobs/{job_id}`：任务状态和结果。
- `POST /jobs/{job_id}/retry`：重试失败任务；部分失败时仅重试失败线程。

页面已按中文分组。Schemas 是接口的数据格式说明，不需要填写。

## 配置与访问密钥

`start.command` 会调用 `scripts/init_local.py`，生成 `.env` 和随机 `CRON_SHARED_SECRET`。打开 `.env` 查看该值，在私有接口的 **x-cron-secret** 框内填写。密钥不会出现在健康检查或启动日志中。未配置、短密钥及原默认占位符均不可用于访问私有接口。

`/healthz`、`/debug/examples`、mock 模拟无需密钥。连接检测、live 模拟、扫描、任务查看和重试均需要密钥。Pub/Sub 使用独立的 Google 身份验证，不接受访问密钥代替 Google 令牌。

### 先连模型

在 `.env` 填写 `LLM_API_KEY`；其余 DeepSeek 默认配置可先保留。停止服务（Control+C）并重新启动，然后：

1. `/connections/check` 填写 x-cron-secret，提交 `{"targets":["llm"]}`。
2. 返回 `connected` 才表示本次检测成功；`configured_unchecked` 只表示已填写。
3. `/debug/simulate` 将 `mode` 改成 `live`，填写 x-cron-secret，再执行。

### 再连领星

推荐填写 `LINGXING_MCP_URL`、`LINGXING_MCP_KEY`、`LINGXING_MCP_AUTH_HEADER`。使用 OpenAPI 时清空 MCP URL 并填写 `LINGXING_APP_ID`、`LINGXING_APP_SECRET`。连接检测用 `{"targets":["lingxing"]}`。该检测只验证连通性，不代表每种订单/物流查询都已验收。

### 最后连 Gmail

在 Google Cloud 为公司邮箱启用 Gmail API，配置 OAuth consent screen，创建 Desktop OAuth client，将下载文件保存为本地 `client_secret.json`，运行：

```bash
.venv/bin/python scripts/get_gmail_refresh_token.py client_secret.json
```

按脚本提示使用 `SUPPORT_EMAIL` 对应邮箱授权，把生成的 `GMAIL_CLIENT_ID`、`GMAIL_CLIENT_SECRET`、`GMAIL_REFRESH_TOKEN` 写入 `.env`。脚本仅申请项目已有的读取/草稿/标签权限，应用没有自动发送入口。OAuth 授权范围本身不等同于“物理禁止发送”；禁止自动发送由本应用的代码和人工工作流程落实。

重启后，连接检测用 `{"targets":["gmail"]}`。授权邮箱与 SUPPORT_EMAIL 不匹配时会拒绝扫描。

## 模拟邮件怎么填

选择 Example 可直接开始。多轮历史放在 `history`，最新客户消息放在 `body`：

```json
{
  "mode": "mock",
  "sender": "Alex <alex@example.com>",
  "subject": "Microphone charging problem",
  "history": [
    {"role": "customer", "body": "One microphone does not charge."},
    {"role": "support", "body": "Please swap the two charging slots."}
  ],
  "body": "I swapped the slots but the same microphone still does not charge.",
  "order_id_hints": [],
  "attachments": []
}
```

附件格式为 `{"filename":"photo.png","mime_type":"image/png","data_base64":"文件内容的Base64"}`。允许 PNG/JPEG/GIF/WebP、MP4/WebM；最多3个、单个5MB、合计10MB，文件头需与类型匹配。不接受本地路径，不自动下载外部链接。DeepSeek 纯文本模式无法查看图片/视频，会转人工；外部媒体链接同样提醒人工核查。

结果中的 `evidence` 只记录本次工具实际返回的状态、部分订单字段及SOP来源。为空意味着没有记录到工具依据，不能当作已核实订单。`processing_error: true` 表示技术失败，live 接口返回502；真实邮箱处理不会把该失败模板创建为正常草稿。

## 从预览到真实邮箱处理

先调用 `/cron/scan-inbox`：

```json
{"dry_run": true, "max_threads": 3}
```

接口返回202和 `status_url`，表示任务已保存，**不代表已经处理完成**。使用 `/jobs/{job_id}` 查看进度。预览只读取邮件，结果显示主题、发件人、附件数量等；不调用模型、不创建草稿、不标记为已处理。

确认后再提交：

```json
{"dry_run": false, "max_threads": 3}
```

`max_threads` 最多100，仍受 `.env` 的 MAX_SCAN_THREADS 限制。可用 `thread_ids` 指定小范围线程，但数量不能超过该上限。扫描范围为未读收件箱，排除促销和社交分类；业务过滤规则仍会跳过自动回复等。

正式扫描保存分页位置，下一次继续后续页，到末页后从头开始，避免一直停留在已处理但仍未读的邮件。预览不改变位置；要预览下一页，可将结果的 `next_page_token` 填入下一次请求的 `page_token`。Gmail邮箱实时变动会影响分页，消息级去重和定期轮转提供兜底。

任务状态：`queued` 等待、`running` 处理中、`completed` 完成、`completed_with_errors` 部分失败、`failed` 整体失败。结果包括 `scanned`、`succeeded`（已建草稿）、`previewed`、`skipped`、`failed` 和 `retry_thread_ids`。

整体连接/执行异常会按退避策略自动重试，默认最多3次。部分线程失败保留明细，通过重试接口仅重跑这些线程。生成过程中出现客户/客服新回复时，停止创建旧草稿并保留失败项。

在 Gmail 中审核草稿并手动发送。升级草稿顶部的 `[INTERNAL NOTE: ...]` 是内部备注，发送给客户前必须删除。

## 自动通知与队列

启用 Google Pub/Sub authenticated push，填写：

- `PUBSUB_AUDIENCE`：与推送令牌 audience 完全一致。
- `PUBSUB_SERVICE_ACCOUNT`：推送身份使用的服务账号邮箱。
- `PUBSUB_SUBSCRIPTION`：完整订阅名 `projects/.../subscriptions/...`。

按 Google 官方文档配置 topic、Gmail publisher 权限、authenticated push 及 `users.watch()`；watch 需按其过期时间续期：

- https://developers.google.com/workspace/gmail/api/guides/push
- https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions

缺少配置时通知入口返回503关闭；验证错误返回401/403；存储失败返回503让 Pub/Sub 重投。接收成功返回202和任务ID。首次收到通知、或历史游标过期（404）时，会分页扫描全部未读候选线程，并先保存子任务再推进游标；之后增量读取 Gmail 新消息历史。首次恢复最多10000个未读候选线程，超出时明确失败，不静默截断。

本地 SQLite 的 `.data` 目录包含持久化任务、游标和消息去重记录，必须保留。进程终止后，未认领任务会重新处理；已认领任务在租约到期后恢复（最长约15分钟）。多个处理器通过邮箱租约串行写入，并以消息ID和现有草稿双重去重。队列任务记录不保存邮件正文或模型密钥，但预览结果包含主题/发件人等邮箱元数据，请保护数据目录。

这是至少一次执行与应用层去重，不承诺与 Gmail 的跨系统原子“恰好一次”；异常网络或人工同时操作时仍需核查草稿。建议定期检查失败任务和备份持久化数据。

## 云端部署

此版后台队列需要处理器持续获得CPU。`deploy.sh` 默认：Firestore 持久化、`--no-cpu-throttling`、最少1实例、私有访问。与旧版缩容到0相比会有持续运行费用。脚本仅供手动执行，本包不会自动部署或创建收费资源。

先启用 Firestore、Cloud Run、Cloud Build、Secret Manager、Gmail 和 Scheduler API，为运行服务账号授予 Firestore读写、Secret读取等必要权限，并按原有名称创建所需凭证 Secret。运行：

```bash
PROJECT_ID=YOUR_PROJECT REGION=asia-east1 ./deploy.sh
```

可通过环境变量传入 `PUBSUB_AUDIENCE`、`PUBSUB_SERVICE_ACCOUNT`、`PUBSUB_SUBSCRIPTION`。若未填写，先用定时扫描，通知入口保持关闭。Cloud Run IAM 仍需为 Scheduler 和推送服务账号配置 invoker 权限，OIDC audience 与推送配置保持一致。

定时扫描请求必须携带 x-cron-secret，并明确发送 `{"dry_run":false,"max_threads":5}`。空请求默认预览，不会建立草稿。生产环境不允许使用容器临时 SQLite，启动时会检查 STATE_BACKEND。

## 手动安装、验证与启动

在项目目录使用 Python3.12：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt -c constraints-tested.txt
python scripts/init_local.py
python -m unittest discover -s tests -v
python -m uvicorn app.main:app --host 127.0.0.1 --port 8081 --env-file .env
```

云端依赖用 `requirements-cloud.txt`；Dockerfile 已包含。`constraints-tested.txt` 是交付验证时的依赖版本快照，避免自动跨大版本升级导致本地 FastMCP 接口失效。`start.command` 不会打包或复用旧虚拟环境，也不会覆盖已有业务密钥；将项目移动后建议重新创建虚拟环境。

业务规则仍在 `rules/brand_tone_and_guardrails.md` 和 `skills/`，每次处理工单重新加载。原有命令行连接检查、批量评测与模拟脚本仍可使用；评测真实模型和ERP需自行配置凭证。详细变化见 `CHANGELOG.md`，验证范围见 `docs/verification.md`。
