# Ikarao 客服工作台与售后邮件 Agent

当前源码版本 **1.6.13**。本次会话咨询设备与购买证据分开，客户提供的非空资料直接可见并可原位编辑；多型号咨询不代表购买。领星只读关联与本地产品知识为 Agent 提供可追溯佐证，人工决定售后并最终确认发送。

[打开团队工作台](https://ikarao-47-239-27-239.sslip.io/workbench)。线上实际版本与验收结果见 [部署记录](ikarao-after-sales-agent-optimized/docs/cloud_workbench.md)，上传源码不会自动部署。

[1.6.13 更新说明](ikarao-after-sales-agent-optimized/docs/workbench_v1.6.13.md) 记录新回复统一使用 Ikarao Team 签名。[项目说明](ikarao-after-sales-agent-optimized/README.md) 包含安装与配置。

下载后进入 `ikarao-after-sales-agent-optimized`，运行 `bash workbench.command`；需要 Python 3.12/3.13。首次配置由负责人完成，其他客服使用同一服务的独立账号。没有默认密码。

自动 Agent 只建草稿，既有自动起草暂停状态保留。保存和发送独立，发送取当前编辑内容，预览后人工确认；未保存切换丢弃。附件预览/OCR、历史邮件与同线程补充回复保留。

只提交源码、配置模板、SOP 和合成测试。凭据、账号库、邮件、客户资料、原始产品表、运行数据库和真实邮件审计材料不得上传公开仓库。更新包提供 SHA256 manifest；请保留私密数据备份。

协作方式见 [CONTRIBUTING.md](CONTRIBUTING.md)，运行与人工发送边界见 [AGENTS.md](ikarao-after-sales-agent-optimized/AGENTS.md)。本轮不自动推送 GitHub，所有邮件写入测试均使用 mock。
