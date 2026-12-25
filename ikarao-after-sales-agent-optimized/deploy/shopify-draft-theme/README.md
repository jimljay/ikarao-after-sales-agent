# IKARAO Online Chat — Shopify 草稿主题本地交付包（Draft/Preview Theme）

本目录仅用于 **Shopify Draft Theme / Preview Theme** 的本地导入与验收。
**严禁直接修改、覆盖或发布当前线上正式主题（Live/Published Theme）。**

## 1. 交付文件

- `snippets/ikarao-online-chat.liquid`：在线客服挂件 Liquid 片段。
- `config/settings_schema_chat_fragment.json`：主题设置片段（合并进草稿主题的 `config/settings_schema.json`）。
- `README.md`：安装、CSP 核查、端到端验证与一键关闭回滚说明。

片段严格由 `{% if settings.ikarao_chat_enabled %}` 包裹，默认关闭时输出零 HTML、零 `<script>`。
模板不会输出或嵌入任何密钥、HMAC secret、Shopify Admin token 或验证 token。

## 2. 导入步骤（仅 Draft / Preview Theme）

1. 在 Shopify Admin 中进入 **Online Store → Themes**，点击 **Add theme → Upload zip file** 或 **Duplicate** 当前主题生成独立草稿主题；不要点击 **Publish**。
2. 在草稿主题中：
   - 将 `snippets/ikarao-online-chat.liquid` 复制到草稿主题的 `snippets/` 目录；
   - 将 `config/settings_schema_chat_fragment.json` 中的 `settings` 条目合并进草稿主题的 `config/settings_schema.json`（不要替换整个文件）；
   - 在草稿主题的 `layout/theme.liquid` 的 `</body>` 前加入 `{% render 'ikarao-online-chat' %}`。
3. 在 **Customize** 中打开草稿主题设置 **IKARAO Online Chat**：
   - `ikarao_chat_enabled` 默认 `false`，确认保持关闭时页面源码零 `<script src=".../widget/ikarao-chat.js">` 输出；
   - `ikarao_chat_base_url` 默认 `https://chat.ikarao.com`；
   - 如需 Shopify 已登录客户自动升级，配置同源 App Proxy 相对路径 `ikarao_chat_token_endpoint`（例如 `/apps/ikarao-chat/identity/token`），该端点由外部 App Proxy 返回短时 `assertion_token`，模板仅输出 `data-shopify-token-endpoint` 属性，绝不下发任何共享密钥。
4. 仅在 Preview 链接中验证后，再由变更负责人按正式发布流程审批；本交付包不包含正式发布操作。

## 3. CSP 白名单核查清单

在草稿主题/店铺的 Content-Security-Policy 中按需放行：

- `script-src`：`https://chat.ikarao.com`
- `connect-src`：`https://chat.ikarao.com` 以及 Cloudflare R2 私有桶直传/下载域名（例如 `https://*.r2.cloudflarestorage.com`，如配置自定义 R2 下载域名也需加入）
- `img-src`：`https://chat.ikarao.com`、Cloudflare R2 私有桶直传/下载域名
- `media-src`：Cloudflare R2 私有桶直传/下载域名
- 若启用 App Proxy token 端点，确认其对当前店铺域名为同源相对路径；挂件会拒绝任何外链 token endpoint。

请勿在 CSP 中放行通配符 `*`，也请勿把任何密钥写入主题配置、Liquid 或前端脚本。

## 4. 端到端测试步骤

1. 在草稿主题 Preview（非正式域名/非发布状态）中打开页面，确认 Network 仅加载 `https://chat.ikarao.com/widget/ikarao-chat.js`，无重定向到 Gmail/SMTP 或第三方邮件服务。
2. 打开挂件，创建匿名会话并发送测试消息；确认无需 Shopify 登录也可正常聊天。
3. 使用 Shopify 店铺前端已登录客户账号打开挂件：确认请求同源 `data-shopify-token-endpoint`，成功后挂件头部出现“已验证客户”徽标，并自动轮换会话 Cookie/CSRF、重连 SSE。
4. 未登录或 App Proxy 返回 401/204 时，确认挂件静默保持匿名聊天且不弹出错误、不阻断发送消息。
5. 在后端启用邮箱验证开关时，通过受控内部端点派发一次性验证 token 完成邮箱验证，确认升级为“已验证邮箱”，且响应不回显任何历史订单、ERP 数据或其他访客会话。
6. 在工作台/Workbench 观察 `identity.updated` SSE 事件后，会话列表与详情徽标（`匿名访客` / `已验证邮箱` / `已验证 Shopify 客户`）及 `version` 实时更新。
7. 检查浏览器控制台与页面 DOM 中不存在 `verification_token`、HMAC secret、Shopify Admin token 或任何共享密钥。

## 5. 一键关闭回滚

- 在草稿主题设置中将 `ikarao_chat_enabled` 设为 `false`（或取消勾选“启用 IKARAO 在线客服”），即可让 Liquid 片段输出零 HTML/零 `<script>`；
- 如需彻底移除，删除 `layout/theme.liquid` 中的 `{% render 'ikarao-online-chat' %}` 并移除草稿主题中的片段与设置项；
- 回滚后重新加载页面，确认 Network 不再请求 `chat.ikarao.com/widget/ikarao-chat.js`，且页面不残留挂件 DOM。
- 发布态正式主题不应被本包直接改动；若线上出现异常，按既有正式主题回滚流程处理，不要发布本草稿主题。
