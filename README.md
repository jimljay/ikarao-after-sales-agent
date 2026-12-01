# Ikarao 售后邮件草稿 Agent

供团队共同维护的售后 Agent 项目。处理 Amazon 和独立站售后，通过领星查询订单与物流，为客服生成 Gmail 草稿，最终由人工审核并发送。

## 项目位置

源码、配置示例、SOP、测试和部署脚本都在 [`ikarao-after-sales-agent-optimized/`](ikarao-after-sales-agent-optimized/)。安装与接口说明见[项目 README](ikarao-after-sales-agent-optimized/README.md)。

## 新成员开始使用

克隆仓库后进入项目目录：

```bash
cd ikarao-after-sales-agent-optimized
bash start.command
```

首次启动会创建本机虚拟环境和 `.env`。推荐 Python 3.12，启动后打开 http://127.0.0.1:8081/docs。默认 mock 模式无需业务密钥。

## 多人协作

1. 成员有写入权限后，每次开始先拉取最新 `main`。
2. 修改代码或 SOP，完成本地测试并提交。
3. 直接推送到 `main`，无需 Pull Request 或他人审核。

详细操作见 [CONTRIBUTING.md](CONTRIBUTING.md)。自动测试会在推送和 Pull Request 时运行；自动部署需另行配置。

## 文件与凭证

仓库收录源码、文档、业务规则、配置模板和测试。`.env`、OAuth 凭证、数据库、邮件运行数据、虚拟环境和本机历史文件均被 Git 忽略；发布 ZIP 由源码重新生成，不纳入版本控制。

每位成员独立配置凭证。需要共享的公司凭证通过公司认可的密码管理器或 Secret Manager 分发，禁止放进代码、Issue、Pull Request 或聊天。保留 `.env.example` 中的占位符。

项目必须保持“只生成草稿、人工审核发送”和领星只读查询原则。业务约束见 [AGENTS.md](ikarao-after-sales-agent-optimized/AGENTS.md)。
