# 团队协作说明

## 成员直接更新 main

仓库管理员在 GitHub 的 Settings → Collaborators 邀请成员，并授予写入权限。成员可直接提交和推送到 `main`，不要求 Pull Request 或他人审核。

自动测试继续运行，用于发现问题，不作为必须经他人批准的流程。若仓库已启用“必须通过 Pull Request”或“必须批准”的分支保护 / Ruleset，请管理员在 GitHub Settings → Rules → Rulesets 或 Branches 检查并关闭对应要求。本文不会自动更改远程仓库权限。

## 开始修改

首次在自己的电脑克隆仓库：

```bash
git clone https://github.com/jimljay/ikarao-after-sales-agent.git
cd ikarao-after-sales-agent
```

已经克隆的成员，每次修改前先确认工作目录没有待处理改动，再更新：

```bash
git switch main
git pull --ff-only origin main
```

如本地还有未提交的改动，先提交自己的改动，或另行保存后再拉取，不要执行强制重置。拉取失败或提示分叉时先处理冲突，不要强制推送覆盖同事的提交。

## 安装和验证

在项目目录使用 Python 3.12：

```bash
cd ikarao-after-sales-agent-optimized
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt -c constraints-tested.txt
python scripts/init_local.py
python -m unittest discover -s tests -v
# 如安装了 Node.js，再执行前端合成检查：
node tests/workbench_ui_checks.js
```

自动测试使用离线替身，无需真实 Gmail、领星或模型凭证。不要在 CI 中配置生产邮箱或运行真实扫描。

## 修改后直接更新 GitHub

在仓库根目录检查并提交本次实际修改的文件：

```bash
git status --short
git diff
git add README.md
git diff --cached
git commit -m "docs: clarify setup instructions"
git push origin main
```

文件名和提交说明仅为示例，请替换为本次实际修改。`git push` 成功后，GitHub 的 `main` 即更新，无需再导入文件或申请审核。若同事先推送导致拒绝，先拉取并处理冲突、验证后再推送，不要使用 `--force`。

每位成员首次提交前需设置自己的 Git 作者姓名和邮箱；可使用 GitHub 隐私邮箱。推送时还需登录自己的 GitHub 账号并有仓库写权限。不会 Git 命令的成员可以使用 GitHub Desktop，同步流程为 Pull → 修改 → Commit to main → Push origin。

GitHub 更新不等于已经运行新版：各自电脑仍需拉取最新代码，按变更安装依赖并重启 Agent；服务器部署需另行执行。

## 发布前架构审查

每次修改上线前，由工作台架构负责人检查变更在正式入口、跨模块调用、数据来源、权限及人工编辑和发送流程上的影响，并记录候选版本、涉及文件、回归结果及待验证事项。独立发布负责人按审查通过的同一版本验收、部署并核对线上结果。候选内容变动后，架构负责人复核相应影响。

## 长期发布顺序（本地 → GitHub → 云服务器）

用户已明确规定，所有获授权的正式发布必须按以下顺序逐项完成。三步缺一不得将任务报告为完整上线。主协调聊天继续遵守既有职责限制，由独立执行聊天承担实际操作和验收。

1. **本地保存与验收**：核对用户授权范围、实际远端正式分支和云服务器运行版本及源码差异。保留其他同事的更改、现网独有修复、已有配置和业务数据。在隔离工作树安全合并，解决冲突并复验。保存本地完整源码和可追溯的 Git 提交，沿用既有本地发布目录留存源码包及校验，记录版本、提交号及实测结果。涉及跨模块修改，执行既有架构审查及独立验收；冻结候选后有改动则复验。
2. **上传并确认 GitHub**：仅推送已验收且获授权的变更到正式发布分支，遵守远端实际权限、保护规则和检查。禁止强推、改写历史、覆盖同事更改或上传任何业务数据及凭据。推送后重新从真实远端读取正式发布分支的具体提交号，核对与拟部署源码的逐文件一致性；若通过 PR 流程，须正式合入并确认。推送失败、未合入或无法确认远端提交时，应停在本步并报告具体阻塞，不得进入云端发布。
3. **云服务器发布与确认**：以第二步已确认的确切 GitHub 提交构建正式交付物并部署，保留既有备份及回退保护。部署后核对实际运行版本、对应提交或镜像及部署应用源码、就绪/健康、关键功能和数据读回；若恢复到旧版，报告实际回退状态及原因。不得使用未同步的本地变更直接部署，也不得用较旧的远端源码覆盖现网尚未收录的功能。

每次直接反馈本地、GitHub、云服务器三步各自的实际状态、版本或提交号、可验证依据及剩余阻塞。用户明确要求只做本地、暂停、仅调查或限制上线范围时，按该次指令执行。此长期规则不代表每个单独开发任务都已获得发布授权。

## 维护位置

| 内容 | 位置（项目目录内） |
|---|---|
| 售后 SOP | `skills/` |
| 品牌语气与升级规则 | `rules/brand_tone_and_guardrails.md` |
| API、邮件与队列逻辑 | `app/` |
| 领星 MCP 服务 | `mcp_servers/` |
| 测试与评测案例 | `tests/`、`evals/` |
| 环境配置模板 | `.env.example` |

自动 Agent 禁止发送邮件、编造订单依据或扩大领星写入权限。人工工作台的显式确认发送按 AGENTS.md 中的例外边界维护。修改SOP时核对已有评测案例，涉及新行为时补充相应验证。

## 本机文件

`.env`、凭证、数据库和虚拟环境留在各自电脑，不要通过 `git add -f` 强行上传。不要把真实客户邮件、截图、订单信息或日志放进测试样例。发布包由 `scripts/package_release.py` 生成，打包前仍需检查文件清单。
