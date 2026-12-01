# Ikarao 客服工作台与售后邮件 Agent

当前源码版本：**1.2.2-local**。读取 Gmail 客户对话，调用已配置的模型和领星只读工具生成回复草稿，由客服在网页中审核、修改并确认发送。

自动 Agent 始终只建草稿，不自动发送。人工发送仅在本机工作台启动模式中启用，并要求预览和单次确认。自动扫描默认关闭。

## 下载后在自己的电脑打开

项目源码在 [`ikarao-after-sales-agent-optimized/`](ikarao-after-sales-agent-optimized/)。推荐 Python 3.12，支持 Python 3.12/3.13。

Mac 下载或克隆仓库后，进入项目目录并双击 `workbench.command`，也可执行：

```bash
cd ikarao-after-sales-agent-optimized
bash workbench.command
```

其他系统安装 Python 后可运行 `python scripts/start_local.py --workbench`。
首次启动会在当前项目创建 `.venv`、安装固定依赖并准备本机 `.env`。工作台默认打开 [http://127.0.0.1:8082/workbench](http://127.0.0.1:8082/workbench)。

每位使用者需要在自己的 `.env` 配置模型 API、Gmail OAuth 和领星连接。填写示例或打开网页不代表邮箱已经连接。修改配置后重启服务。新成员不会下载到原使用者的邮箱授权、邮件和数据库。

仅查看 API / mock 演示可运行 `bash start.command`，默认地址为 [http://127.0.0.1:8081/docs](http://127.0.0.1:8081/docs)。

## 工作台功能

- **邮件审核**：查看 Gmail 已有草稿及客户对话，编辑本次回复，保存后人工确认发送。来源未核实的草稿会明确标注。
- **重新起草**：默认跟随客户语言，也可选择其他语言；确认后将该邮件及相关上下文交给已配置模型。先预览，人工保存后才改写原稿。
- **对话展示**：历史引用默认折叠，可展开；编辑正文时保留原引用，发送预览展示实际完整内容。
- **历史记录**：本机保存对话、修改版本、生成依据和发送回执，支持关键词检索。
- **客户邮件**：从 Gmail 搜索历史对话；打开和归档不调用模型，生成回复需单独确认。
- **发送保护**：最新草稿与线程校验、短时单次确认、并发去重，以及结果不确定时阻止重复发送。

本地 **142 项测试全部通过**（含临时官方 Firestore 模拟器中的事务检查），另有前端合成操作逻辑检查。测试不发送真实邮件。浏览器实际布局和真实发送仍需人工验收；GitHub CI 以具体提交结果为准。

## 云端部署状态

仓库包含 Agent 的 Docker / Cloud Run 部署参考，但当前**人工审核工作台的档案存储仅支持本机 SQLite**。Firestore 模式会明确拒绝工作台档案接口。
将工作台长期开放给多人使用前，需要完成云端持久化档案存储、成员登录与权限、HTTPS、备份和部署验收。当前代码上传 GitHub 不会自动部署服务器。

## 多人协作与文件安全

有写入权限的成员可直接更新 `main`，不要求 Pull Request 或他人审核。修改前先同步最新代码，验证后提交，避免覆盖同事改动。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

只提交源码、配置模板、SOP 和合成测试。禁止上传 `.env`、OAuth 文件、真实客户邮件、数据库、日志、虚拟环境和一次性登录链接。凭证通过团队认可的独立渠道分发。

业务规则及人工发送边界见 [AGENTS.md](ikarao-after-sales-agent-optimized/AGENTS.md)，完整配置说明见 [项目 README](ikarao-after-sales-agent-optimized/README.md)。
