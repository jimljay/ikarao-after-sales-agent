# 团队协作说明

## 分支与审核

仓库管理员通过 GitHub 仓库的 Settings → Collaborators 邀请团队成员。建议为 `main` 配置规则：必须通过 Pull Request 合并、至少一人批准、要求 `Offline tests` 检查通过，并限制强制推送和删除。能否启用这些规则取决于账号方案与仓库可见性；本文中的规则尚未在 GitHub 启用。

开始修改前，在仓库根目录执行：

```bash
git switch main
git pull --ff-only
git switch -c codex/describe-your-change
```

`describe-your-change` 替换为本次修改的简短英文说明。每个分支尽量只处理一个问题，避免多人同时修改同一份 SOP。

## 安装和验证

在项目目录使用 Python 3.12：

```bash
cd ikarao-after-sales-agent-optimized
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt -c constraints-tested.txt
python scripts/init_local.py
python -m unittest discover -s tests -v
```

自动测试使用离线替身，无需真实 Gmail、领星或模型凭证。真实连接验证需单独安排，不应在 CI 中配置生产邮箱或运行实际扫描。

## 提交修改

在仓库根目录检查改动和待提交文件：

```bash
git status --short
git diff
git add README.md
git diff --cached
git commit -m "docs: clarify setup instructions"
git push -u origin HEAD
```

上面的文件名和提交说明仅为示例，请替换为本次实际修改的内容。首次提交前，每位成员需要设置自己的 Git 作者姓名和邮箱；可使用 GitHub 提供的隐私邮箱。

随后在 GitHub 创建 Pull Request，说明修改目的、验证方式和业务影响。审核通过后合并，再更新本地 `main`。

## 维护位置

| 内容 | 位置（项目目录内） |
|---|---|
| 售后 SOP | `skills/` |
| 品牌语气与升级规则 | `rules/brand_tone_and_guardrails.md` |
| API、邮件与队列逻辑 | `app/` |
| 领星 MCP 服务 | `mcp_servers/` |
| 测试与评测案例 | `tests/`、`evals/` |
| 环境配置模板 | `.env.example` |

禁止自动发送邮件、编造订单依据或扩大领星写入权限。修改 SOP 时，核对已有评测案例，涉及新行为时补充相应验证。

## 本机文件

`.env`、凭证、数据库和虚拟环境留在各自电脑，不要通过 `git add -f` 强行上传。不要把真实客户邮件、截图、订单信息或日志放进测试样例。发布包由 `scripts/package_release.py` 生成，打包前仍需检查文件清单。
