# Ikarao 客服工作台 · 本地 1.2.2

当前本地版本增加网页工作台：[http://127.0.0.1:8082/workbench](http://127.0.0.1:8082/workbench)。
自动 Agent 仍只创建草稿。人工可在工作台修改正文，预览收件人、抄送、密送和完整正文后，确认发送现有 Gmail 草稿。

## 下载或克隆后打开

安装 Python 3.12（支持 3.12/3.13），在项目目录双击 `workbench.command`，或执行 `bash workbench.command`。
其他系统可执行 `python scripts/start_local.py --workbench`。
首次运行会创建本机 `.venv`、安装固定依赖并初始化 `.env`；然后打开 http://127.0.0.1:8082/workbench。

在本机 `.env` 中填写模型、Gmail OAuth 和领星配置；模板中的占位符不能用于真实连接。填写后重启。
启动脚本不再依赖特定用户名或工作区结构；默认只使用当前项目自己的配置和数据目录。
可用 `WORKBENCH_PORT=8090 bash workbench.command` 更换工作台端口。

需要复用独立的私有配置目录时，使用已安装依赖的 Python 执行
`python scripts/start_workbench.py --config-dir /path/to/private-config --port 8082`。
不要把该私有目录上传仓库。当前 Mac 桌面入口已显式传入原来的私有配置目录，仍使用已有邮箱和历史记录。

服务运行时再次启动会重开网页；浏览器使用短时一次性链接登录，访问密钥不会放进 URL。
如果手动打开网页要求登录，可以重新运行启动脚本，也可输入本机 `.env` 的 `CRON_SHARED_SECRET`。

## 页面功能

- **邮件审核**：读取当前 Gmail 草稿和原对话；修改正文并保存；人工二次确认后发送。
- 客户对话逐封显示新增正文，邮件自带的前文引用默认折叠，可展开查看。草稿编辑框只编辑本次回复，保存时保留原引用；发送预览仍展示实际完整正文。
- 重新起草弹窗只默认预览最新客户来信，可展开查看对话。底部确认勾选及继续按钮固定可见；勾选后按钮启用。
- 右上方和底部均有“审核并发送”。列表、原邮件、编辑框分别滚动，长正文不会将操作栏挤出屏幕。
- 草稿标明来源：仅本机有生成记录的才标为 Agent 草稿；其余标为 Gmail 已有草稿、来源未核实。
- 回复默认跟随客户语言，可手动选择德语、英语等。点击“重新起草”，单独确认后调用真实模型，结果先放入编辑框；审核并保存前不会覆盖 Gmail 原草稿。
- 短正文、中文混入外语回复和部分语言不一致会给出提示；语言检测是启发式提示，不能证明回复事实正确。不会自动修订或删除邮箱里的已有草稿。
- 列表每页 20 封改为一次 Gmail HTTP 批量请求读取元数据；只读列表缓存 30 秒。刷新强制重新读取；保存、预览发送和真实发送均复核最新数据。
- 点击草稿先显示本次会话内缓存并后台核对；刷新失败不会覆盖正在编辑的内容。读取有超时提示。
- **历史记录**：按邮箱、主题、订单号及正文关键词检索本地档案；查看原邮件、修改前后版本、生成依据和发送邮件 ID。
- **客户邮件**：从 Gmail 查找旧邮件，打开后保存本地档案；只有单独确认后才将所选邮件和上下文交给已配置模型起草。
- 原邮件附件仅保存文件名、类型和大小等元数据；不在本机历史库复制附件二进制。超长邮件有明确截断提示。
- 保存和搜索历史不调用 LLM。自动定时扫描状态保持原配置，默认关闭。

旧邮件不会自动批量导入。以前未记录的人工修改版本无法还原；新版本开始记录工作台中的修改及发送。
工作台的正文编辑目前为纯文本，保留现有收件人、抄送、密送和附件；地址或加密签名邮件需在 Gmail 中修改。

## 数据与发送限制

当前 Mac 的私有历史库位于 `ikarao-after-sales-agent-optimized/.data/review-history.db`（工作区根目录下的已有私有配置目录），
由启动助手设置 `REVIEW_DB_PATH`，不会放入源码或发布包。关闭网页和重启服务不会删除它。
请保留该数据目录。该版本历史工作台仅支持本机 SQLite；云端需另行接入持久化档案存储。

`HUMAN_SEND_ENABLED=true` 只由本机工作台启动助手设置。默认服务和自动队列不启用发送。
发送入口需要授权会话、预览、短时单次确认，以及发送前对草稿和对话的重新核查。
发送结果不确定时不会自动重发，需要先核查 Gmail 已发送记录。
接口地址 `/review/history` 和 `/review/history/{thread_id}` 可供授权客户端查询，仍需要访问密钥或已登录会话。

本次开发未发送真实邮件。新增测试使用合成邮件和模拟 Gmail；真实邮件发送尚未做端到端验收。

---

以下保留旧版安装与接口参考；“仅建草稿”的描述针对自动 Agent。人工发送以本节工作台说明为准。

# Ikarao 售后邮件草稿 Agent · 优化版 1.1.2

此包保留原项目的售后 SOP、领星只读查询和 Gmail 草稿流程，优化了状态检查、模拟测试、邮箱扫描与自动通知。仅创建草稿，最终由客服审核并手动发送。

当前版本：**1.1.2**，包含基于7d59f44完成的修复和定时扫描功能。修复明细和验证边界见 [审查修复报告](docs/local_review_fixes.md)。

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

在 Gmail 中审核草稿并手动发送。内部升级原因保留在任务结果中，不写入客户可见的草稿正文。

## 自动通知与队列

### 本地定时扫描（1.1.1-local 新增）

无需配置 Pub/Sub。启动 Agent 后，在 `/docs` 的 **5 · 定时自动扫描** 中操作，两个接口均需 `x-cron-secret`：

- `GET /automation/inbox`：查看开关、启用时间、下次扫描时间、模型服务域名及最近任务。
- `PUT /automation/inbox`：开启或暂停。默认关闭，开启时提交 `{"enabled":true,"interval_seconds":300,"max_threads":5}`；暂停提交 `{"enabled":false}`。

开启后每5分钟检查一次未读收件箱，每轮最多处理5个线程（仍受 MAX_SCAN_THREADS 限制），只为**本次启用后收到的新邮件**生成草稿。查询使用 Gmail 接收时间，并在调用模型前再次检查邮件时间；不会自动处理启用前积压的未读邮件。回复引用当前线程所需的历史上下文；邮件及查询资料会提交给当前配置的大模型处理，草稿保存在 Gmail，不自动发送。

设置和分页进度保存在 Operations 数据库中，同一数据库重启后恢复；上一轮未结束时不会不断堆积任务。正常停机/休眠期间不执行，恢复运行后继续处理启用时间之后的未读邮件。手动暂停会停止后续处理，已发出的模型请求可能完成，但保存草稿前会再次检查暂停状态；已经开始的 Gmail 写入仍可能完成，暂停不会删除已有草稿。重新开启会重新设置时间起点，暂停期间的邮件不自动补处理。失败线程可在 `/jobs` 查看并重试，自动任务重试仍保留时间范围与暂停检查。

首次启用后第一个扫描周期为5分钟后。可设置60–3600秒间隔。新成员使用项目内 `start.command` 启动，默认端口8081；需要8082时使用 `PORT=8082 bash start.command`。本机另有仓库外的专用启动器，供沿用现有本机环境使用，不作为团队部署入口。本地多版本并行时，使用独立的 `OPERATIONS_DB_PATH` 保存各自任务；用共同的 `MAILBOX_LEASE_DB_PATH` 和 `SQLITE_DB_PATH` 保持同一邮箱写入互斥和逐邮件去重。

启用 Google Pub/Sub authenticated push，填写：

- `PUBSUB_AUDIENCE`：与推送令牌 audience 完全一致。
- `PUBSUB_SERVICE_ACCOUNT`：推送身份使用的服务账号邮箱。
- `PUBSUB_SUBSCRIPTION`：完整订阅名 `projects/.../subscriptions/...`。

按 Google 官方文档配置 topic、Gmail publisher 权限、authenticated push 及 `users.watch()`；watch 需按其过期时间续期：

- https://developers.google.com/workspace/gmail/api/guides/push
- https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions

缺少配置时通知入口返回503关闭；验证错误返回401/403；存储失败返回503让 Pub/Sub 重投。接收成功返回202和任务ID。启用推送前，先调用需要 x-cron-secret 的 `POST /notifications/initialize`，以当前 Gmail historyId 初始化游标，再配置 `users.watch()`。首次通知无游标时也只初始化到当前 historyId，不回扫旧未读邮件。history 过期（404）时同样不自动回扫，而是在 `/notifications/status` 和任务结果中提示人工检查过期间隔；该间隔内的邮件需明确指定范围补处理。正常通知仍先持久化增量子任务再推进游标。

本地 SQLite 的 `.data` 目录包含持久化任务、游标和消息去重记录，必须保留。进程终止后，未认领任务会重新处理；已认领任务在租约到期后恢复（最长约15分钟）。多个处理器通过邮箱租约串行写入，并以消息ID和现有草稿双重去重。队列任务记录不保存邮件正文或模型密钥，但预览结果包含主题/发件人等邮箱元数据，请保护数据目录。

这是至少一次执行与应用层去重，不承诺与 Gmail 的跨系统原子“恰好一次”；异常网络或人工同时操作时仍需核查草稿。建议定期检查失败任务和备份持久化数据。

## 云端部署

此版后台队列需要处理器持续获得CPU。`deploy.sh` 默认：Firestore 持久化、`--no-cpu-throttling`、最少1实例、私有访问。与旧版缩容到0相比会有持续运行费用。脚本仅供手动执行，本包不会自动部署或创建收费资源。

先启用 Firestore、Cloud Run、Cloud Build、Secret Manager、Gmail 和 Scheduler API，为运行服务账号授予 Firestore读写、Secret读取等必要权限，并按原有名称创建所需凭证 Secret。使用 Firebase CLI 部署本项目的三个查询索引，并等待索引为 READY；部署脚本会只读检查索引，未就绪就停止，避免上线后队列查询失败。

```bash
firebase deploy --only firestore:indexes --project YOUR_PROJECT
```

随后运行：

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

Gmail 实际附件：文本模型只保留媒体文件元数据，不下载二进制；视觉模型最多下载3个附件、单个15MB、合计20MB，未下载附件必须人工核查。保存草稿前只读取最新邮件ID，避免重复下载。草稿去重只查询当前线程的草稿引用头，不再遍历整个草稿箱。内部备注不会写入客户草稿正文。

IDE 的 `.agents/mcp_config.json` 使用项目 `.venv/bin/python`，应先在项目目录运行启动脚本安装依赖，并让 IDE 的工作目录指向本项目。MCP 工具与主服务共用配置，会优先使用远程领星 MCP，也保留旧 OpenAPI 兜底；凭证从本地 `.env` 或真实进程环境读取，不把密钥写进 MCP 配置文件。Windows 需将解释器路径改为 `.venv/Scripts/python.exe`。直接启动 uvicorn 也会加载项目 `.env`，已有环境变量优先。

业务规则仍在 `rules/brand_tone_and_guardrails.md` 和 `skills/`，每次处理工单重新加载。原有命令行连接检查、批量评测与模拟脚本仍可使用；评测真实模型和ERP需自行配置凭证。详细变化见 `CHANGELOG.md`，验证范围见 `docs/verification.md`。
