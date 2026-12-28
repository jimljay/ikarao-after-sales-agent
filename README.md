# Ikarao 售后邮件工作台

客服可以在同一页面阅读来信、核对设备和订单资料、编辑回复。Agent 根据当前对话、附件和产品知识起草。**每封邮件都须由客服预览并确认后才能发出。**

[打开团队工作台](https://ikarao-47-239-27-239.sslip.io/workbench)（需个人账号） · [本地启动](#本地启动) · [离线测试](#离线测试) · [部署与版本](#部署与版本)

## 处理一封来信

1. **选择来信。** 统一收件箱按时间混排已授权邮箱的邮件，可按邮箱、草稿状态筛选，或切换到紧急优先。回复沿用收到这封邮件的邮箱。
2. **核对资料。** 对照原文和附件，检查咨询设备、序列号（SN）、购买渠道、订单号和电话。识别有误时可原位更正。客户询问某个型号不代表已购买，订单、物流和保修情况需另行核实。
   客户回电号码与收件人号码分别处理。视频按需播放，附件读取失败时仍可使用已确认的邮件资料。
3. **审核回复。** 打开已有草稿，或按客户语言起草、指定语言重写。发送预览使用编辑器当前内容，无需先保存。核对收件人、抄送、密送、正文和附件后再确认。要保留修改，请在切换邮件前保存。

Gmail 限流时仍可查看已缓存的对话和草稿。恢复同步后，已成功写入的同页邮件可复用，发送前仍须核对最新状态。

开启自动起草后，系统可在 Gmail 创建草稿并添加标签。退款、换机、补发等决定由人工处理。已回复的会话可在原线程补充回复，旧邮件可从历史邮件中查找。

## 本地启动

已有团队账号的客服直接登录工作台即可。首次在本机运行需要 Python 3.12（推荐）或 3.13，并联网安装依赖。从仓库根目录执行以下命令。

```bash
cd ikarao-after-sales-agent-optimized
bash workbench.command
```

启动器会创建 `.venv`，按需初始化 `.env` 和 `.data/`，并打开本机工作台。默认地址为 `http://127.0.0.1:8082/workbench`。首次由负责人设置管理员账号，系统没有默认密码。

### 配置

在应用目录的私有 `.env` 中按需配置，变量说明见 [配置模板](ikarao-after-sales-agent-optimized/.env.example)。修改后重启服务。

| 用途 | 需要配置的内容 |
| --- | --- |
| 收取邮件与保存 Gmail 草稿 | `SUPPORT_EMAIL` 和 Gmail OAuth 授权 |
| 生成回复 | `LLM_PROVIDER`、`LLM_MODEL` 和相应服务凭据 |
| 查询订单和物流 | 领星只读接口及授权，见 [应用配置说明](ikarao-after-sales-agent-optimized/README.md) |

**连接真实邮箱前，请先核对同步和自动起草设置。** 本机工作台也能写入真实邮箱。启动器会保留管理员已设置的起草暂停状态。

## 离线测试

从仓库根目录另开终端，在独立环境中使用模拟邮箱和合成样本。以下命令与 [离线测试工作流](.github/workflows/tests.yml) 的基础依赖和单元测试步骤一致，无需配置真实邮箱。

```bash
cd ikarao-after-sales-agent-optimized
python3.12 -m venv .venv-test
source .venv-test/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt -c constraints-tested.txt
python -m pip check
python -m unittest discover -s tests -v
```

更多检查见 [浏览器回归](.github/workflows/browser-checks.yml)、[图片识别与证据](ikarao-after-sales-agent-optimized/docs/image-evidence.md) 和 [售后起草验收](ikarao-after-sales-agent-optimized/docs/support-quality.md)。

## 部署与版本

- **源码版本**以当前提交的 [版本文件](ikarao-after-sales-agent-optimized/app/version.py) 为准。版本沿革见 [提交历史](https://github.com/jimljay/ikarao-after-sales-agent/commits/main/) 和 [更新日志](ikarao-after-sales-agent-optimized/CHANGELOG.md)。
- **运行版本**查看目标服务 `/healthz` 返回的 `version`，并通过 `/ready` 检查服务就绪状态。推送源码不会自动部署。[历史部署记录](ikarao-after-sales-agent-optimized/docs/cloud_workbench.md) 仅反映当次发布与验收。
- **升级已有 ECS 工作台**前，备份私有配置和持久化数据，保留可回滚镜像。使用 [打包脚本](ikarao-after-sales-agent-optimized/scripts/package_release.py) 生成的更新包时，核验 SHA-256 校验清单。Docker 构建前，在应用目录运行 `python scripts/stage_structured_kb.py`，将已审核知识库索引及检索脚本纳入镜像。按 [升级脚本](ikarao-after-sales-agent-optimized/scripts/upgrade_ecs.py) 的要求在隔离环境验证后再切换。

仅提交源码、配置模板、业务规则和合成样本。请勿上传凭据、账号库、运行数据库、邮件及附件、客户资料、原始产品表或真实审计记录。

## 延伸阅读

[运行与人工审核规则](ikarao-after-sales-agent-optimized/AGENTS.md) · [回复敬语与署名说明](ikarao-after-sales-agent-optimized/docs/workbench_v1.6.15.md) · [验证记录](ikarao-after-sales-agent-optimized/docs/verification.md) · [协作指南](CONTRIBUTING.md)
