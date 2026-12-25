/* IKARAO lightweight visitor chat widget (Shadow DOM isolated, DOM API only). */
(function () {
  "use strict";

  const DEFAULT_SUPPORT_EMAIL = "support@ikarao.com";
  const DEFAULT_MAILTO = "mailto:support@ikarao.com";
  const OPEN_KEY = "ikarao.chat.open";
  const STATUS_TIMEOUT_MS = 5000;
  const REQUEST_TIMEOUT_MS = 12000;
  const SILENCE_TIMEOUT_MS = 45000;
  const RECONNECT_BASE_MS = 1000;
  const RECONNECT_MAX_MS = 30000;
  const ATTACHMENT_ACCEPT = "image/jpeg,image/png,image/webp,image/gif,video/mp4,video/quicktime,video/webm";
  const DEFAULT_ATTACHMENT_LIMITS = {
    max_image_bytes: 10485760,
    max_video_bytes: 104857600,
    max_attachments_per_message: 5,
    allowed_mime_types: [
      "image/jpeg", "image/png", "image/webp", "image/gif",
      "video/mp4", "video/quicktime", "video/webm"
    ]
  };

  function captureScriptBaseUrl(script) {
    if (!script) return "";
    const candidates = [];
    try {
      if (script.dataset && script.dataset.chatBase) {
        candidates.push(String(script.dataset.chatBase).trim());
      }
    } catch (error) {
      /* ignore */
    }
    if (script.src) candidates.push(String(script.src).trim());
    const href = (typeof location !== "undefined" && location && location.href)
      ? location.href
      : "https://localhost/";
    for (const raw of candidates) {
      if (!raw) continue;
      try {
        const parsed = new URL(raw, href);
        if (parsed.protocol !== "https:" && parsed.protocol !== "http:") continue;
        return parsed.origin;
      } catch (error) {
        /* try next candidate */
      }
    }
    return "";
  }

  function normalizeShopifyTokenEndpoint(raw) {
    if (typeof raw !== "string") return "";
    const value = raw.trim();
    if (!value || value.length > 512) return "";
    if (!value.startsWith("/") || value.startsWith("//")) return "";
    if (value.indexOf("\\") >= 0) return "";
    if (/[\x00-\x1f\x7f]/.test(value)) return "";
    try {
      const href = (typeof location !== "undefined" && location && location.href)
        ? location.href
        : "https://shop.invalid/";
      const base = new URL(href);
      const resolved = new URL(value, base.href);
      if (resolved.origin !== base.origin) return "";
      if (!resolved.pathname.startsWith("/")) return "";
      return value;
    } catch (error) {
      return "";
    }
  }

  function captureShopifyTokenEndpoint(script) {
    if (!script) return "";
    let raw = "";
    try {
      if (script.dataset && script.dataset.shopifyTokenEndpoint) {
        raw = script.dataset.shopifyTokenEndpoint;
      } else if (script.dataset && script.dataset["shopify-token-endpoint"]) {
        raw = script.dataset["shopify-token-endpoint"];
      }
    } catch (error) {
      raw = "";
    }
    if (!raw) {
      try {
        if (typeof script.getAttribute === "function") {
          raw = script.getAttribute("data-shopify-token-endpoint") || "";
        }
      } catch (error) {
        raw = "";
      }
    }
    return normalizeShopifyTokenEndpoint(raw);
  }

  const CURRENT_SCRIPT = (typeof document !== "undefined") ? document.currentScript : null;
  const CAPTURED_BASE_URL = captureScriptBaseUrl(CURRENT_SCRIPT);
  const CAPTURED_SHOPIFY_TOKEN_ENDPOINT = captureShopifyTokenEndpoint(CURRENT_SCRIPT);

  const STYLE_TEXT = [
    ":host{all:initial;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#19312c}",
    ".ik-root{position:fixed;right:18px;bottom:18px;z-index:2147483000;font-size:14px;line-height:1.5}",
    ".ik-root[hidden],.ik-panel[hidden],.ik-launcher[hidden],.ik-degraded[hidden]{display:none!important}",
    ".ik-launcher{border:0;border-radius:24px;background:#12664f;color:#fff;padding:11px 17px;font:inherit;font-weight:650;box-shadow:0 6px 22px #123d3133;cursor:pointer}",
    ".ik-panel{width:min(340px,calc(100vw - 28px));height:min(480px,calc(100vh - 40px));background:#fff;border:1px solid #dbe4d9;border-radius:14px;box-shadow:0 16px 48px #123d3138;display:flex;flex-direction:column;overflow:hidden}",
    ".ik-head{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;background:#12664f;color:#fff}",
    ".ik-title{font-weight:650;font-size:14px}",
    ".ik-identity-badge{margin-left:8px;padding:1px 6px;border-radius:8px;background:#ffffff2b;color:#fff;font-size:10px;font-weight:600}",
    ".ik-identity-badge[hidden]{display:none!important}",
    ".ik-close{border:0;background:transparent;color:#fff;font:inherit;font-size:18px;line-height:1;cursor:pointer;padding:2px 6px}",
    ".ik-notice{padding:8px 14px;background:#f5f7f5;color:#586c60;font-size:12px;border-bottom:1px solid #e4eae6}",
    ".ik-messages{flex:1;min-height:0;overflow:auto;padding:12px 14px;display:flex;flex-direction:column;gap:8px;background:#fbfcfa}",
    ".ik-message{max-width:86%;padding:8px 10px;border-radius:10px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}",
    ".ik-message.visitor{align-self:flex-end;background:#e8f0e6;color:#1d3d30}",
    ".ik-message.agent,.ik-message.system{align-self:flex-start;background:#fff;border:1px solid #e1e8e2;color:#354f44}",
    ".ik-meta{display:block;margin-top:4px;font-size:10px;color:#8a988b}",
    ".ik-composer{display:flex;gap:7px;padding:10px 12px;border-top:1px solid #e4eae6;background:#fff}",
    ".ik-input{flex:1;min-width:0;resize:none;border:1px solid #dce5de;border-radius:8px;padding:8px;font:inherit;font-size:13px;min-height:38px;max-height:100px}",
    ".ik-send{border:0;border-radius:8px;background:#12664f;color:#fff;font:inherit;font-weight:600;padding:0 13px;cursor:pointer}",
    ".ik-send:disabled{opacity:.5;cursor:not-allowed}",
    ".ik-degraded{padding:13px 16px;background:#fff;border:1px solid #dbe4d9;border-radius:12px;box-shadow:0 8px 28px #123d3126;max-width:300px;font-size:13px}",
    ".ik-degraded a{color:#12664f;font-weight:650}",
    ".ik-error{padding:0 14px 8px;color:#a24339;font-size:12px}",
    ".ik-error[hidden]{display:none!important}",
    ".ik-attach-bar{padding:8px 12px;border-top:1px solid #e4eae6;background:#fbfcfa;display:flex;flex-direction:column;gap:6px}",
    ".ik-attach-bar[hidden]{display:none!important}",
    ".ik-attach-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}",
    ".ik-attach-btn{border:1px solid #dce5de;border-radius:7px;background:#fff;color:#12664f;font:inherit;font-size:12px;padding:5px 9px;cursor:pointer}",
    ".ik-attach-btn:disabled{opacity:.5;cursor:not-allowed}",
    ".ik-attach-status{font-size:11px;color:#71817b}",
    ".ik-uploads,.ik-pending-list{display:flex;flex-direction:column;gap:4px}",
    ".ik-upload{font-size:11px;color:#586c60;display:flex;flex-direction:column;gap:3px}",
    ".ik-progress{height:4px;background:#e4eae6;border-radius:3px;overflow:hidden}",
    ".ik-progress-bar{height:100%;background:#12664f;width:0}",
    ".ik-pending-item{display:flex;align-items:center;gap:6px;border:1px solid #e1e8e2;border-radius:7px;padding:4px 7px;background:#fff;font-size:11px}",
    ".ik-pending-name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}",
    ".ik-pending-remove{border:0;background:none;color:#8a4a3f;font:inherit;font-size:12px;cursor:pointer;padding:0 2px}",
    ".ik-attachments{display:flex;flex-direction:column;gap:6px;margin-top:6px}",
    ".ik-attachment{border:1px solid #e1e8e2;border-radius:8px;padding:6px;background:#fbfdfb;font-size:11px}",
    ".ik-attachment-name{display:block;color:#354f44;overflow-wrap:anywhere}",
    ".ik-attachment-preview{margin-top:4px}",
    ".ik-attachment-media{max-width:100%;max-height:180px;display:block;border-radius:5px}",
    ".ik-attachment-link{display:inline-block;margin-top:4px;color:#12664f;font-size:11px}"
  ].join("\n");

  function createElement(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeUuid() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return "cm-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
  }

  function parseJsonResponse(response) {
    return response.json().catch(function () { return null; });
  }

  function normalizeAttachmentLimits(source) {
    const data = source && typeof source === "object" ? source : {};
    const nested = data.attachment_limits && typeof data.attachment_limits === "object"
      ? data.attachment_limits : {};
    const allowed = data.allowed_mime_types || nested.allowed_mime_types;
    return {
      max_image_bytes: Number(data.max_image_bytes || nested.max_image_bytes) || DEFAULT_ATTACHMENT_LIMITS.max_image_bytes,
      max_video_bytes: Number(data.max_video_bytes || nested.max_video_bytes) || DEFAULT_ATTACHMENT_LIMITS.max_video_bytes,
      max_attachments_per_message: Number(data.max_attachments_per_message || nested.max_attachments_per_message) || DEFAULT_ATTACHMENT_LIMITS.max_attachments_per_message,
      allowed_mime_types: Array.isArray(allowed) && allowed.length
        ? allowed.filter(function (item) { return typeof item === "string"; })
        : DEFAULT_ATTACHMENT_LIMITS.allowed_mime_types.slice()
    };
  }

  class IkaraoChatWidget {
    constructor(options = {}) {
      this.options = options || {};
      this.baseUrl = String(this.options.baseUrl || "").replace(/\/+$/, "");
      this.host = this.options.host || null;
      this.root = null;
      this.ui = null;
      this.state = "idle";
      this.supportEmail = DEFAULT_SUPPORT_EMAIL;
      this.expanded = false;
      this.session = null;
      this.conversation = null;
      this.messages = [];
      this.messagesBySeq = new Map();
      this.cursor = 0;
      this.publicStateVersion = 0;
      this._dbEpoch = "";
      this.es = null;
      this.reconnectTimer = null;
      this.reconnectAttempt = 0;
      this.pingTimer = null;
      this.inFlight = new Set();
      this.pendingSend = null;
      this.sending = false;
      this.destroyed = false;
      this.operationEpoch = 0;
      this.timelineEpoch = 0;
      this.draftVersion = 0;
      this.catchupToken = 0;
      this.openingPromise = null;
      this.connectPromise = null;
      this.connectEpoch = 0;
      this.sendToken = 0;
      this.stateRecheckTimer = null;
      this.catchupTimer = null;
      this.catchupInFlight = false;
      this._timelineReady = true;
      this.attachmentsEnabled = false;
      this.attachmentLimits = normalizeAttachmentLimits(null);
      this.pendingAttachments = [];
      this.attachmentUploads = [];
      this.attachmentUrlCache = new Map();
      this.attachmentStatusText = "";
      this.activeUploadXhrs = new Set();
      this.attachmentLocalSeq = 0;
      this.shopifyTokenEndpoint = normalizeShopifyTokenEndpoint(
        this.options.shopifyTokenEndpoint || ""
      );
      this.shopifyIdentityEnabled = false;
      this.identityVerificationEnabled = false;
    }

    apiUrl(path) {
      return this.baseUrl + path;
    }

    get dbEpoch() {
      return this._dbEpoch || "";
    }

    set dbEpoch(value) {
      const next = typeof value === "string" ? value : (value ? String(value) : "");
      if (next === (this._dbEpoch || "")) return;
      this._dbEpoch = next;
      if (this._timelineReady) this.timelineEpoch += 1;
    }

    isOperationCurrent(epoch) {
      return !this.destroyed && this.expanded && epoch === this.operationEpoch;
    }

    isConnectCurrent(operationEpoch, connectEpoch) {
      return this.isOperationCurrent(operationEpoch) &&
        connectEpoch === this.connectEpoch;
    }

    connectTaskCurrent(operationEpoch, connectEpoch) {
      if (typeof connectEpoch === "number") {
        return this.isConnectCurrent(operationEpoch, connectEpoch);
      }
      return this.isOperationCurrent(operationEpoch);
    }

    singleFlightConnect(operationEpoch, runner) {
      if (!this.isOperationCurrent(operationEpoch)) return Promise.resolve(false);
      const existing = this.connectPromise;
      const existingMeta = existing && existing.__connectMeta;
      if (existingMeta &&
          existingMeta.operationEpoch === operationEpoch &&
          existingMeta.connectEpoch === this.connectEpoch) {
        return existing;
      }
      const meta = {
        operationEpoch: operationEpoch,
        connectEpoch: ++this.connectEpoch
      };
      const promise = (async () => {
        try {
          return await runner(meta.connectEpoch);
        } finally {
          if (this.connectPromise === promise) this.connectPromise = null;
        }
      })();
      promise.__connectMeta = meta;
      this.connectPromise = promise;
      return promise;
    }

    currentConversationId() {
      if (this.session && this.session.active_conversation_id) {
        return this.session.active_conversation_id;
      }
      if (this.conversation && this.conversation.id) return this.conversation.id;
      return null;
    }

    captureTimelineContext(conversationId, dbEpoch) {
      return {
        timelineEpoch: this.timelineEpoch,
        operationEpoch: this.operationEpoch,
        conversationId: conversationId !== undefined ? conversationId : this.currentConversationId(),
        dbEpoch: dbEpoch !== undefined ? dbEpoch : this.dbEpoch,
        sentDraftVersion: this.draftVersion
      };
    }

    isTimelineResponseCurrent(context) {
      if (!context) return false;
      if (!this.isOperationCurrent(context.operationEpoch)) return false;
      if (context.timelineEpoch !== this.timelineEpoch) return false;
      if (context.conversationId !== this.currentConversationId()) return false;
      if (context.dbEpoch !== this.dbEpoch) return false;
      return true;
    }

    setDbEpoch(value, { bumpTimeline = true } = {}) {
      const next = typeof value === "string" ? value : (value ? String(value) : "");
      if (next === this.dbEpoch) return;
      const previousReady = this._timelineReady;
      this._timelineReady = Boolean(previousReady && bumpTimeline);
      try {
        this.dbEpoch = next;
      } finally {
        this._timelineReady = previousReady;
      }
    }

    async mount() {
      if (this.root) return;
      if (!this.host) {
        this.host = document.createElement("div");
        this.host.id = "ikarao-chat-widget";
        this.host.setAttribute("data-widget", "ikarao-chat");
        (document.body || document.documentElement).appendChild(this.host);
      }
      this.shadow = this.host.attachShadow({mode:'open'});
      const style = document.createElement("style");
      style.textContent = STYLE_TEXT;
      this.shadow.appendChild(style);

      const root = createElement("div", "ik-root");
      root.hidden = true;
      this.root = root;

      const launcher = createElement("button", "ik-launcher", "在线客服");
      launcher.type = "button";
      launcher.setAttribute("aria-label", "打开在线客服");
      launcher.addEventListener("click", () => { void this.openPanel(); });

      const panel = createElement("section", "ik-panel");
      panel.hidden = true;
      panel.setAttribute("role", "dialog");
      panel.setAttribute("aria-label", "在线客服");

      const head = createElement("div", "ik-head");
      const title = createElement("span", "ik-title", "在线客服");
      const identityBadge = createElement("span", "ik-identity-badge");
      identityBadge.hidden = true;
      const close = createElement("button", "ik-close", "×");
      close.type = "button";
      close.setAttribute("aria-label", "关闭在线客服");
      close.addEventListener("click", () => { this.closePanel({ userInitiated: true }); });
      head.appendChild(title);
      head.appendChild(identityBadge);
      head.appendChild(close);

      const notice = createElement("div", "ik-notice");
      const messages = createElement("div", "ik-messages");
      messages.setAttribute("role", "log");
      messages.setAttribute("aria-live", "polite");
      const errorLine = createElement("div", "ik-error");
      errorLine.hidden = true;

      const attachBar = createElement("div", "ik-attach-bar");
      attachBar.hidden = true;
      const attachRow = createElement("div", "ik-attach-row");
      const attachButton = createElement("button", "ik-attach-btn", "添加图片/视频");
      attachButton.type = "button";
      attachButton.setAttribute("aria-label", "添加图片或视频");
      const fileInput = createElement("input", "ik-attach-input");
      fileInput.type = "file";
      fileInput.accept = ATTACHMENT_ACCEPT;
      fileInput.multiple = true;
      fileInput.hidden = true;
      const attachStatus = createElement("span", "ik-attach-status");
      attachRow.appendChild(attachButton);
      attachRow.appendChild(fileInput);
      attachRow.appendChild(attachStatus);
      const uploads = createElement("div", "ik-uploads");
      const pendingList = createElement("div", "ik-pending-list");
      attachBar.appendChild(attachRow);
      attachBar.appendChild(uploads);
      attachBar.appendChild(pendingList);
      attachButton.onclick = () => {
        if (!this.attachmentsEnabled) return;
        if (typeof fileInput.click === "function") fileInput.click();
      };
      fileInput.onchange = () => {
        const files = fileInput.files ? Array.from(fileInput.files) : [];
        fileInput.value = "";
        void this.handleAttachmentFiles(files);
      };

      const composer = createElement("form", "ik-composer");
      const input = createElement("textarea", "ik-input");
      input.rows = 1;
      input.maxLength = 4000;
      input.setAttribute("aria-label", "输入消息");
      input.placeholder = "输入消息…";
      input.addEventListener("input", () => { this.draftVersion += 1; });
      const send = createElement("button", "ik-send", "发送");
      send.type = "submit";
      composer.appendChild(input);
      composer.appendChild(send);
      composer.addEventListener("submit", (event) => {
        event.preventDefault();
        void this.sendMessage();
      });

      panel.appendChild(head);
      panel.appendChild(notice);
      panel.appendChild(messages);
      panel.appendChild(errorLine);
      panel.appendChild(attachBar);
      panel.appendChild(composer);

      const degraded = createElement("div", "ik-degraded");
      degraded.hidden = true;
      const degradedText = createElement("div", "", "在线客服暂时不可用，请发送邮件联系我们：");
      const degradedLink = createElement("a", "", DEFAULT_SUPPORT_EMAIL);
      degradedLink.href = DEFAULT_MAILTO;
      degraded.appendChild(degradedText);
      degraded.appendChild(degradedLink);

      root.appendChild(launcher);
      root.appendChild(panel);
      root.appendChild(degraded);
      this.shadow.appendChild(root);
      this.ui = {
        root: root,
        launcher: launcher,
        panel: panel,
        identityBadge: identityBadge,
        notice: notice,
        messages: messages,
        error: errorLine,
        form: composer,
        input: input,
        send: send,
        degraded: degraded,
        degradedLink: degradedLink,
        attachBar: attachBar,
        attachButton: attachButton,
        fileInput: fileInput,
        attachStatus: attachStatus,
        uploads: uploads,
        pendingList: pendingList
      };
      this.renderState();
    }

    setSupportEmail(value) {
      const candidate = typeof value === "string" ? value.trim() : "";
      this.supportEmail = /^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$/.test(candidate)
        ? candidate
        : DEFAULT_SUPPORT_EMAIL;
      if (this.ui && this.ui.degradedLink) {
        this.ui.degradedLink.textContent = this.supportEmail;
        this.ui.degradedLink.href = this.supportEmail === DEFAULT_SUPPORT_EMAIL
          ? DEFAULT_MAILTO
          : "mailto:" + this.supportEmail;
      }
    }

    setState(nextState) {
      const allowed = ["online", "offline_message", "degraded", "disabled"];
      this.state = allowed.includes(nextState) ? nextState : "degraded";
      this.renderState();
    }

    renderState() {
      if (!this.ui) return;
      this.renderIdentityBadge();
      const state = this.state;
      this.ui.error.hidden = true;
      this.ui.error.textContent = "";
      if (state === "disabled") {
        this.ui.root.hidden = true;
        this.ui.launcher.hidden = true;
        this.ui.panel.hidden = true;
        this.ui.degraded.hidden = true;
        return;
      }
      if (state === "degraded") {
        this.ui.root.hidden = false;
        this.ui.launcher.hidden = true;
        this.ui.panel.hidden = true;
        this.ui.degraded.hidden = false;
        return;
      }
      if (state !== "online" && state !== "offline_message") {
        this.ui.root.hidden = true;
        return;
      }
      this.ui.root.hidden = false;
      this.ui.degraded.hidden = true;
      this.ui.launcher.hidden = this.expanded;
      this.ui.panel.hidden = !this.expanded;
      this.ui.notice.textContent = state === "offline_message"
        ? "客服离线，可留言，留言会保存且不会自动发送邮件"
        : "客服在线，通常会在工作时间内尽快回复。";
      this.renderAttachmentControls();
    }

    renderIdentityBadge() {
      if (!this.ui || !this.ui.identityBadge) return;
      const level = this.session && this.session.identity_level
        ? this.session.identity_level
        : "anonymous";
      let label = "";
      if (level === "verified_shopify_customer") label = "已验证客户";
      else if (level === "verified_email") label = "已验证邮箱";
      this.ui.identityBadge.textContent = label;
      this.ui.identityBadge.hidden = !label;
    }

    showError(message) {
      if (!this.ui) return;
      this.ui.error.textContent = message || "操作未完成，请稍后重试。";
      this.ui.error.hidden = false;
    }

    clearError() {
      if (!this.ui) return;
      this.ui.error.hidden = true;
      this.ui.error.textContent = "";
    }

    renderAttachmentControls() {
      if (!this.ui) return;
      if (this.ui.attachBar) {
        this.ui.attachBar.hidden = !this.attachmentsEnabled;
      }
      if (this.ui.attachStatus) {
        this.ui.attachStatus.textContent = this.attachmentStatusText || "";
      }
      this.renderPendingAttachments();
    }

    renderPendingAttachments() {
      if (!this.ui) return;
      const uploads = this.ui.uploads;
      if (uploads) {
        if (typeof uploads.replaceChildren === "function") uploads.replaceChildren();
        else uploads.children = [];
        for (const entry of this.attachmentUploads) {
          const row = createElement("div", "ik-upload");
          const label = createElement(
            "span",
            "ik-upload-label",
            (entry.filename || "附件") + " · " + (Number(entry.progress) || 0) + "%"
          );
          const track = createElement("div", "ik-progress");
          const bar = createElement("div", "ik-progress-bar");
          bar.style.width = String(Math.max(0, Math.min(100, Number(entry.progress) || 0))) + "%";
          track.appendChild(bar);
          row.appendChild(label);
          row.appendChild(track);
          uploads.appendChild(row);
        }
      }
      const pending = this.ui.pendingList;
      if (pending) {
        if (typeof pending.replaceChildren === "function") pending.replaceChildren();
        else pending.children = [];
        for (const item of this.pendingAttachments) {
          const row = createElement("div", "ik-pending-item");
          const name = createElement("span", "ik-pending-name", item.filename || "附件");
          const remove = createElement("button", "ik-pending-remove", "移除");
          remove.type = "button";
          remove.setAttribute("aria-label", "移除待发送附件");
          remove.onclick = () => {
            this.pendingAttachments = this.pendingAttachments.filter(function (entry) {
              return entry.id !== item.id;
            });
            this.renderAttachmentControls();
          };
          row.appendChild(name);
          row.appendChild(remove);
          pending.appendChild(row);
        }
      }
    }

    clearPendingAttachments() {
      for (const xhr of Array.from(this.activeUploadXhrs || [])) {
        try { xhr.abort(); } catch (error) { /* ignore */ }
      }
      if (this.activeUploadXhrs && typeof this.activeUploadXhrs.clear === "function") {
        this.activeUploadXhrs.clear();
      }
      this.pendingAttachments = [];
      this.attachmentUploads = [];
      this.attachmentUrlCache = new Map();
      this.attachmentStatusText = "";
      this.renderPendingAttachments();
      this.renderAttachmentControls();
    }

    async handleAttachmentFiles(files) {
      if (!this.attachmentsEnabled || !files || !files.length) return;
      const conversationId = this.currentConversationId();
      if (!conversationId || !this.session) {
        this.showError("请先开始对话后再添加附件。");
        return;
      }
      if (!this.session.csrf_token) {
        this.showError("会话凭据不可用，请刷新后重试。");
        return;
      }
      const allowed = this.attachmentLimits.allowed_mime_types || [];
      const maxCount = Number(this.attachmentLimits.max_attachments_per_message) || 5;
      this.clearError();
      let accepted = 0;
      for (const file of files) {
        if (!file || typeof file !== "object") continue;
        const mime = typeof file.type === "string" ? file.type : "";
        const size = Number(file.size) || 0;
        if (!allowed.includes(mime)) {
          this.showError("不支持的文件类型，仅支持常见图片和视频。");
          continue;
        }
        const maxBytes = mime.indexOf("image/") === 0
          ? Number(this.attachmentLimits.max_image_bytes)
          : Number(this.attachmentLimits.max_video_bytes);
        if (size <= 0 || size > maxBytes) {
          this.showError("文件大小超出限制。");
          continue;
        }
        if (this.pendingAttachments.length + this.attachmentUploads.length >= maxCount) {
          this.showError("单条消息最多允许 " + maxCount + " 个附件。");
          break;
        }
        const entry = {
          localId: "local-" + (++this.attachmentLocalSeq),
          filename: typeof file.name === "string" && file.name ? file.name : "attachment",
          mimeType: mime,
          sizeBytes: size,
          progress: 0,
          status: "uploading"
        };
        this.attachmentUploads.push(entry);
        accepted += 1;
        this.renderPendingAttachments();
        void this.uploadAttachmentFile(file, entry, conversationId);
      }
      if (accepted) {
        this.attachmentStatusText = "正在上传附件…";
        this.renderAttachmentControls();
      }
    }

    putToR2WithProgress(uploadUrl, headers, file, onProgress) {
      return new Promise((resolve, reject) => {
        if (typeof XMLHttpRequest === "undefined") {
          reject(new Error("当前浏览器不支持附件上传。"));
          return;
        }
        let xhr;
        try {
          xhr = new XMLHttpRequest();
        } catch (error) {
          reject(new Error("当前浏览器不支持附件上传。"));
          return;
        }
        this.activeUploadXhrs.add(xhr);
        const cleanup = () => { this.activeUploadXhrs.delete(xhr); };
        try {
          xhr.open("PUT", uploadUrl, true);
          const required = headers && typeof headers === "object" ? headers : {};
          for (const name of Object.keys(required)) {
            try { xhr.setRequestHeader(name, String(required[name])); } catch (error) { /* forbidden header */ }
          }
        } catch (error) {
          cleanup();
          reject(new Error("无法准备附件上传。"));
          return;
        }
        if (xhr.upload) {
          xhr.upload.onprogress = function (event) {
            if (!event || !event.lengthComputable || !event.total) return;
            const pct = Math.max(0, Math.min(100, Math.round((event.loaded / event.total) * 100)));
            onProgress(pct);
          };
        }
        xhr.onload = function () {
          cleanup();
          if (xhr.status >= 200 && xhr.status < 300) resolve();
          else reject(new Error("附件上传失败（" + xhr.status + "）。"));
        };
        xhr.onerror = function () {
          cleanup();
          reject(new Error("附件上传失败，请检查网络后重试。"));
        };
        xhr.ontimeout = function () {
          cleanup();
          reject(new Error("附件上传超时，请重试。"));
        };
        xhr.onabort = function () {
          cleanup();
          const error = new Error("附件上传已取消。");
          error.aborted = true;
          reject(error);
        };
        try {
          xhr.send(file);
        } catch (error) {
          cleanup();
          reject(new Error("附件上传失败，请重试。"));
        }
      });
    }

    async handleAttachmentDisabledResponse(response) {
      const data = await parseJsonResponse(response);
      const code = data && data.code;
      if (code === "FEATURE_DISABLED") {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return;
      }
      this.attachmentsEnabled = false;
      this.clearPendingAttachments();
      this.attachmentStatusText = "附件功能暂未开放";
      this.renderAttachmentControls();
      this.showError((data && data.detail) || "附件功能暂未开放");
    }

    async uploadAttachmentFile(file, entry, conversationId) {
      const opEpoch = this.operationEpoch;
      const tlEpoch = this.timelineEpoch;
      const csrfToken = this.session && this.session.csrf_token;
      const uploadCurrent = () => !this.destroyed &&
        this.operationEpoch === opEpoch &&
        this.timelineEpoch === tlEpoch &&
        this.currentConversationId() === conversationId;
      const dropEntry = () => {
        this.attachmentUploads = this.attachmentUploads.filter(function (item) { return item !== entry; });
      };
      if (!csrfToken) {
        dropEntry();
        this.renderPendingAttachments();
        return;
      }
      try {
        const presignResult = await this.request(
          this.apiUrl(
            "/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) +
            "/attachments/presign"
          ),
          {
            method: "POST",
            credentials: "include",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": csrfToken
            },
            body: JSON.stringify({
              filename: entry.filename,
              mime_type: entry.mimeType,
              size_bytes: entry.sizeBytes
            })
          },
          REQUEST_TIMEOUT_MS
        );
        if (!uploadCurrent()) {
          dropEntry();
          this.renderPendingAttachments();
          return;
        }
        if (presignResult.networkError) throw new Error("附件预签名失败，请重试。");
        const presignResponse = presignResult.response;
        if (presignResponse.status === 401) {
          this.clearTimelineCache();
          this.attachmentUploads = this.attachmentUploads.filter(function (item) { return item !== entry; });
          this.attachmentStatusText = "";
          this.renderAttachmentControls();
          this.showError("会话已过期，请重新打开在线客服。");
          throw Object.assign(new Error("会话已过期"), { handled: true });
        }
        if (presignResponse.status === 410) {
          await this.handleAttachmentDisabledResponse(presignResponse);
          throw Object.assign(new Error("附件功能暂未开放"), { handled: true });
        }
        if (!presignResponse.ok) {
          const data = await parseJsonResponse(presignResponse);
          throw new Error((data && data.detail) || "附件预签名失败。");
        }
        const presign = await parseJsonResponse(presignResponse);
        if (!presign || !presign.attachment_id || !presign.upload_url) {
          throw new Error("附件预签名响应异常。");
        }
        if (!uploadCurrent()) {
          dropEntry();
          this.renderPendingAttachments();
          return;
        }
        entry.attachmentId = presign.attachment_id;
        await this.putToR2WithProgress(
          presign.upload_url,
          presign.required_headers || {},
          file,
          (pct) => {
            entry.progress = pct;
            this.renderPendingAttachments();
          }
        );
        if (!uploadCurrent()) {
          dropEntry();
          this.renderPendingAttachments();
          return;
        }
        entry.progress = 100;
        this.renderPendingAttachments();
        const completeCsrfToken = this.session && this.session.csrf_token;
        if (!completeCsrfToken) {
          throw new Error("会话凭据不可用，请刷新后重试。");
        }
        const completeResult = await this.request(
          this.apiUrl(
            "/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) +
            "/attachments/" + encodeURIComponent(presign.attachment_id) + "/complete"
          ),
          {
            method: "POST",
            credentials: "include",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": completeCsrfToken
            },
            body: "{}"
          },
          REQUEST_TIMEOUT_MS
        );
        if (!uploadCurrent()) {
          dropEntry();
          this.renderPendingAttachments();
          return;
        }
        if (completeResult.networkError) throw new Error("附件校验失败，请重试。");
        const completeResponse = completeResult.response;
        if (completeResponse.status === 410) {
          await this.handleAttachmentDisabledResponse(completeResponse);
          throw Object.assign(new Error("附件功能暂未开放"), { handled: true });
        }
        if (!completeResponse.ok) {
          const data = await parseJsonResponse(completeResponse);
          throw new Error((data && data.detail) || "附件校验失败。");
        }
        const metadata = await parseJsonResponse(completeResponse);
        dropEntry();
        if (!uploadCurrent()) {
          this.renderPendingAttachments();
          return;
        }
        this.pendingAttachments.push({
          id: (metadata && metadata.id) || presign.attachment_id,
          filename: (metadata && metadata.filename) || entry.filename,
          mime_type: (metadata && metadata.mime_type) || entry.mimeType,
          size_bytes: Number((metadata && metadata.size_bytes) || entry.sizeBytes) || 0,
          visibility: (metadata && metadata.visibility) || "public",
          status: (metadata && metadata.status) || "ready"
        });
        this.attachmentStatusText = "";
        this.renderAttachmentControls();
      } catch (error) {
        if (error && error.aborted) return;
        if (!uploadCurrent()) {
          dropEntry();
          this.renderPendingAttachments();
          return;
        }
        dropEntry();
        if (error && error.handled) {
          this.renderPendingAttachments();
          return;
        }
        this.attachmentStatusText = "";
        this.renderAttachmentControls();
        this.showError((error && error.message) || "附件上传失败，请重试。");
      }
    }

    setOpenFlag(value) {
      try {
        if (value) sessionStorage.setItem('ikarao.chat.open', "1");
        else sessionStorage.removeItem('ikarao.chat.open');
      } catch (error) {
        /* Storage can be disabled; memory state remains authoritative. */
      }
    }

    async request(url, options = {}, timeoutMs = REQUEST_TIMEOUT_MS) {
      const controller = new AbortController();
      const timer = setTimeout(function () { controller.abort(); }, timeoutMs);
      this.inFlight.add(controller);
      try {
        const response = await fetch(url, {
          ...options,
          credentials: options.credentials || "include",
          signal: controller.signal
        });
        return { response: response };
      } catch (error) {
        return { networkError: true, error: error };
      } finally {
        clearTimeout(timer);
        this.inFlight.delete(controller);
      }
    }

    abortInFlightRequests() {
      if (!this.inFlight) return;
      for (const controller of this.inFlight) {
        try { controller.abort(); } catch (error) { /* ignore */ }
      }
      this.inFlight.clear();
    }

    clearReconnectTimer() {
      if (this.reconnectTimer) {
        clearTimeout(this.reconnectTimer);
        this.reconnectTimer = null;
      }
    }

    clearPingWatchdog() {
      if (this.pingTimer) {
        clearTimeout(this.pingTimer);
        this.pingTimer = null;
      }
    }

    clearStatusTimer() {
      if (this.stateRecheckTimer) {
        clearTimeout(this.stateRecheckTimer);
        this.stateRecheckTimer = null;
      }
    }

    clearCatchupTimer() {
      if (this.catchupTimer) {
        clearTimeout(this.catchupTimer);
        this.catchupTimer = null;
      }
    }

    resetPingWatchdog() {
      this.clearPingWatchdog();
      if (!this.expanded || !this.es) return;
      this.pingTimer = setTimeout(() => {
        this.pingTimer = null;
        if (!this.es) return;
        this.closeStream();
        this.scheduleReconnect();
      }, SILENCE_TIMEOUT_MS);
    }

    closeStream() {
      this.clearPingWatchdog();
      if (this.es) {
        try { this.es.close(); } catch (error) { /* ignore */ }
      }
      this.es = null;
    }

    clearTimelineCache() {
      this.clearCatchupTimer();
      this.timelineEpoch += 1;
      this.catchupToken += 1;
      this.catchupInFlight = false;
      this.messages = [];
      this.messagesBySeq = new Map();
      this.cursor = 0;
      this.publicStateVersion = 0;
      this.setDbEpoch("", { bumpTimeline: false });
      this.conversation = null;
      this.renderMessages();
    }

    renderMessages() {
      if (!this.ui) return;
      const container = this.ui.messages;
      container.replaceChildren();
      for (const message of this.messages) {
        const node = createElement("div", "ik-message " + (message.sender_type || "system"));
        const body = createElement("span", "ik-body", message.body || "");
        node.appendChild(body);
        const attachments = Array.isArray(message.attachments) ? message.attachments : [];
        if (attachments.length) {
          const list = createElement("div", "ik-attachments");
          for (const attachment of attachments) {
            list.appendChild(this.buildAttachmentNode(attachment, this.currentConversationId()));
          }
          node.appendChild(list);
        }
        if (message.created_at) {
          const time = createElement("span", "ik-meta", new Date(message.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
          node.appendChild(time);
        }
        container.appendChild(node);
      }
      if (this.messages.length) container.scrollTop = container.scrollHeight;
    }

    buildAttachmentNode(attachment, conversationId) {
      const att = attachment && typeof attachment === "object" ? attachment : {};
      const card = createElement("div", "ik-attachment");
      card.appendChild(createElement("span", "ik-attachment-name", att.filename || "附件"));
      const preview = createElement("div", "ik-attachment-preview");
      card.appendChild(preview);
      const link = createElement("a", "ik-attachment-link", "下载附件");
      link.href = "#";
      link.download = att.filename || "attachment";
      link.onclick = (event) => {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        void this.openAttachmentDownload(conversationId, att);
      };
      card.appendChild(link);
      const mime = String(att.mime_type || "");
      if (conversationId && att.id && (mime.indexOf("image/") === 0 || mime.indexOf("video/") === 0)) {
        void this.loadAttachmentPreview(conversationId, att, preview);
      }
      return card;
    }

    async fetchAttachmentUrl(conversationId, attachmentId, download) {
      if (!conversationId || !attachmentId || !this.session || !this.session.csrf_token) return null;
      const key = conversationId + ":" + attachmentId + ":" + (download ? "1" : "0");
      const cached = this.attachmentUrlCache.get(key);
      if (cached) return cached;
      const result = await this.request(
        this.apiUrl(
          "/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) +
          "/attachments/" + encodeURIComponent(attachmentId) +
          "/url?download=" + (download ? "1" : "0")
        ),
        {
          method: "GET",
          credentials: "include",
          headers: { "X-CSRF-Token": this.session.csrf_token }
        },
        REQUEST_TIMEOUT_MS
      );
      if (result.networkError || !result.response || !result.response.ok) return null;
      const data = await parseJsonResponse(result.response);
      if (!data || typeof data.url !== "string" || !data.url) return null;
      this.attachmentUrlCache.set(key, data.url);
      return data.url;
    }

    async loadAttachmentPreview(conversationId, attachment, container) {
      const url = await this.fetchAttachmentUrl(conversationId, attachment.id, false);
      if (!url || this.destroyed || !container) return;
      if (typeof container.replaceChildren === "function") container.replaceChildren();
      else container.children = [];
      const mime = String(attachment.mime_type || "");
      if (mime.indexOf("image/") === 0) {
        const img = createElement("img", "ik-attachment-media");
        img.src = url;
        img.alt = attachment.filename || "图片附件";
        img.loading = "lazy";
        container.appendChild(img);
      } else if (mime.indexOf("video/") === 0) {
        const video = createElement("video", "ik-attachment-media");
        video.controls = true;
        video.preload = "metadata";
        video.src = url;
        container.appendChild(video);
      }
    }

    async openAttachmentDownload(conversationId, attachment) {
      const url = await this.fetchAttachmentUrl(conversationId, attachment.id, true);
      if (!url) {
        this.showError("附件链接暂不可用。");
        return;
      }
      if (typeof window !== "undefined" && window && typeof window.open === "function") {
        try { window.open(url, "_blank", "noopener"); } catch (error) { /* ignore */ }
      }
    }

    mergeMessage(message) {
      if (!message || typeof message !== "object") return false;
      const seq = Number(message.public_seq);
      if (!Number.isFinite(seq) || seq <= 0) return false;
      const existing = this.messagesBySeq.get(seq);
      const rawAttachments = Array.isArray(message.attachments) ? message.attachments : null;
      const attachments = rawAttachments
        ? rawAttachments.filter(function (item) {
            return item && typeof item === "object" && typeof item.id === "string" && item.id;
          }).map(function (item) {
            return {
              id: item.id,
              filename: typeof item.filename === "string" ? item.filename : "attachment",
              mime_type: typeof item.mime_type === "string" ? item.mime_type : "",
              size_bytes: Number(item.size_bytes) || 0,
              status: typeof item.status === "string" ? item.status : "ready",
              visibility: item.visibility === "internal" ? "internal" : "public",
              created_at: item.created_at || 0
            };
          })
        : (existing && Array.isArray(existing.attachments) ? existing.attachments : []);
      const normalized = {
        id: message.id || "",
        public_seq: seq,
        sender_type: message.sender_type === "agent" ? "agent" : message.sender_type === "system" ? "system" : "visitor",
        body: typeof message.body === "string" ? message.body : "",
        created_at: message.created_at || 0,
        attachments: attachments
      };
      if (existing) {
        this.messagesBySeq.set(seq, Object.assign({}, existing, normalized, {
          body: normalized.body || existing.body || ""
        }));
      } else {
        this.messagesBySeq.set(seq, normalized);
      }
      this.messages = Array.from(this.messagesBySeq.values());
      this.messages.sort(function (a, b) { return a.public_seq - b.public_seq; });
      this.renderMessages();
      return true;
    }

    advanceContiguousCursor() {
      while (this.messagesBySeq.has(this.cursor + 1)) {
        this.cursor += 1;
      }
      return this.cursor;
    }

    hasSequenceGap() {
      for (const seq of this.messagesBySeq.keys()) {
        if (seq > this.cursor + 1) return true;
      }
      return false;
    }

    scheduleCatchup(delayMs = 200) {
      if (this.catchupTimer) return;
      const epoch = this.operationEpoch;
      const timelineEpoch = this.timelineEpoch;
      this.catchupTimer = setTimeout(() => {
        this.catchupTimer = null;
        if (!this.isOperationCurrent(epoch) || timelineEpoch !== this.timelineEpoch) return;
        if (!this.hasSequenceGap()) return;
        void this.catchupFromCursor();
      }, delayMs);
    }

    normalizeSession(data) {
      if (!data || typeof data !== "object") return null;
      const activeId = typeof data.active_conversation_id === "string"
        ? data.active_conversation_id
        : "";
      return {
        csrf_token: typeof data.csrf_token === "string" ? data.csrf_token : "",
        active_conversation_id: activeId || null,
        db_epoch: typeof data.db_epoch === "string" ? data.db_epoch : "",
        identity_level: typeof data.identity_level === "string" ? data.identity_level : "anonymous",
        expires_at: Number(data.expires_at) || 0
      };
    }

    applySession(data) {
      const normalized = this.normalizeSession(data);
      if (!normalized) return null;
      const previousConversationId = this.currentConversationId();
      const previousIdentity = this.session ? this.session.identity_level : null;
      if (
        previousConversationId &&
        normalized.active_conversation_id &&
        previousConversationId !== normalized.active_conversation_id
      ) {
        this.clearPendingAttachments();
      }
      this.session = normalized;
      if (
        previousConversationId !== normalized.active_conversation_id ||
        (previousIdentity !== null && previousIdentity !== normalized.identity_level)
      ) {
        this.timelineEpoch += 1;
      }
      if (this.session.db_epoch) this.setDbEpoch(this.session.db_epoch);
      if (typeof data.state === "string") this.applyRemoteState(data.state);
      this.renderIdentityBadge();
      return this.session;
    }

    applyRemoteState(state) {
      if (state === "online" || state === "offline_message" || state === "degraded" || state === "disabled") {
        this.setState(state);
        return false;
      }
      return true;
    }

    async fetchStatus() {
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/status"),
        { method: "GET", credentials:'omit' },
        STATUS_TIMEOUT_MS
      );
      if (result.networkError) return null;
      if (!result.response || !result.response.ok) return null;
      const data = await parseJsonResponse(result.response);
      return data && typeof data === "object" ? data : null;
    }

    applyStatusPayload(status) {
      if (!status) {
        this.setSupportEmail(DEFAULT_SUPPORT_EMAIL);
        this.attachmentsEnabled = false;
        this.identityVerificationEnabled = false;
        this.shopifyIdentityEnabled = false;
        this.renderAttachmentControls();
        this.setState("degraded");
        return;
      }
      this.setSupportEmail(status.support_email || DEFAULT_SUPPORT_EMAIL);
      this.attachmentsEnabled = status.attachments_enabled === true;
      this.identityVerificationEnabled = status.identity_verification_enabled === true;
      this.shopifyIdentityEnabled = status.shopify_identity_enabled === true;
      this.attachmentLimits = normalizeAttachmentLimits(status);
      if (!this.attachmentsEnabled) {
        this.clearPendingAttachments();
      }
      this.renderAttachmentControls();
      const rawState = typeof status.state === "string" ? status.state : "";
      if (rawState === "disabled" || status.deployment_enabled === false) {
        this.setState("disabled");
        return;
      }
      if (rawState === "degraded") {
        this.setState("degraded");
        return;
      }
      if (rawState === "offline_message") {
        this.setState("offline_message");
        return;
      }
      if (rawState === "online" && status.enabled !== false) {
        this.setState("online");
        return;
      }
      this.setState(status.enabled === true ? "online" : "disabled");
    }

    async boot() {
      await this.mount();
      const status = await this.fetchStatus();
      this.applyStatusPayload(status);
      if (this.state !== "online" && this.state !== "offline_message") {
        if (this.state === "disabled") this.closePanel({ userInitiated: false });
        return;
      }
      let restore = false;
      try { restore = sessionStorage.getItem('ikarao.chat.open') === "1"; } catch (error) { restore = false; }
      if (restore) await this.restorePanel();
    }

    async restorePanel() {
      const epoch = ++this.operationEpoch;
      this.expanded = true;
      this.setOpenFlag(true);
      this.renderState();
      return this.singleFlightConnect(epoch, (connectEpoch) =>
        this._restorePanelTask(epoch, connectEpoch)
      );
    }

    async _restorePanelTask(epoch, connectEpoch) {
      const current = () => this.isConnectCurrent(epoch, connectEpoch);
      if (!current()) return false;
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/session"),
        { method: "GET", credentials:'include' },
        REQUEST_TIMEOUT_MS
      );
      if (!current()) return false;
      if (result.networkError) {
        this.setState("degraded");
        this.closePanel({ userInitiated: false });
        return false;
      }
      const response = result.response;
      if (response.status === 200) {
        const data = await parseJsonResponse(response);
        if (!current()) return false;
        const normalized = this.normalizeSession(data);
        if (!normalized || !normalized.active_conversation_id) {
          this.setOpenFlag(false);
          this.closePanel({ userInitiated: false });
          return false;
        }
        this.clearTimelineCache();
        this.applySession(data);
        this.renderState();
        await this.maybeUpgradeShopifyIdentity(epoch, connectEpoch);
        if (!current()) return false;
        return await this.loadSnapshotAndConnect(epoch, connectEpoch);
      }
      if (response.status === 401) {
        this.clearTimelineCache();
        this.setOpenFlag(false);
        this.closePanel({ userInitiated: false });
        return false;
      }
      if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return false;
      }
      if (response.status === 503) {
        this.setState("degraded");
        this.closePanel({ userInitiated: false });
      }
      return false;
    }

    async openPanel() {
      if (this.destroyed || this.state === "disabled" || this.state === "degraded") return;
      this.expanded = true;
      this.setOpenFlag(true);
      this.renderState();
      const epoch = ++this.operationEpoch;
      this.openingPromise = this.ensureConnected({ allowCreate: true, epoch: epoch })
        .finally(() => { if (this.operationEpoch === epoch) this.openingPromise = null; });
      return this.openingPromise;
    }

    async ensureConnected({ allowCreate, epoch } = {}) {
      const opEpoch = typeof epoch === "number" ? epoch : this.operationEpoch;
      if (!this.isOperationCurrent(opEpoch)) return false;
      this.clearError();
      return this.singleFlightConnect(opEpoch, (connectEpoch) =>
        this._ensureConnectedTask({ allowCreate, opEpoch, connectEpoch })
      );
    }

    async _ensureConnectedTask({ allowCreate, opEpoch, connectEpoch }) {
      const current = () => this.isConnectCurrent(opEpoch, connectEpoch);
      if (!current()) return false;
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/session"),
        { method: "GET", credentials:'include' },
        REQUEST_TIMEOUT_MS
      );
      if (!current()) return false;
      if (result.networkError) {
        this.setState("degraded");
        return false;
      }
      const response = result.response;
      let sessionData = null;
      if (response.status === 200) {
        const rawSession = await parseJsonResponse(response);
        if (!current()) return false;
        const normalized = this.normalizeSession(rawSession);
        if (!rawSession || !normalized) {
          this.setState("degraded");
          return false;
        }
        const previousEpoch = this.dbEpoch;
        const previousConversation = this.session ? this.session.active_conversation_id : null;
        if ((normalized.db_epoch && normalized.db_epoch !== previousEpoch) ||
            (previousConversation && previousConversation !== normalized.active_conversation_id) ||
            (this.conversation && normalized.active_conversation_id !== this.conversation.id)) {
          this.clearTimelineCache();
        }
        this.applySession(rawSession);
        sessionData = this.session;
      } else if (response.status === 401) {
        this.clearTimelineCache();
        if (!allowCreate) return false;
        const created = await this.createAnonymousSession(opEpoch, connectEpoch);
        if (!created || !current()) return false;
        sessionData = created;
      } else if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return false;
      } else if (response.status === 503) {
        this.setState("degraded");
        return false;
      } else {
        /* 403 and other failures must never create a new anonymous session. */
        this.setState("degraded");
        return false;
      }
      if (!current()) return false;
      if (!sessionData.active_conversation_id && this.session) {
        const conversation = await this.createConversation(opEpoch, connectEpoch);
        if (!conversation || !current()) return false;
      }
      if (!current()) return false;
      await this.maybeUpgradeShopifyIdentity(opEpoch, connectEpoch);
      if (!current()) return false;
      const snapshotOk = await this.loadSnapshotAndConnect(opEpoch, connectEpoch);
      return Boolean(snapshotOk) && current();
    }

    async maybeUpgradeShopifyIdentity(opEpoch, connectEpoch) {
      const op = typeof opEpoch === "number" ? opEpoch : this.operationEpoch;
      const current = () => typeof connectEpoch === "number"
        ? this.isConnectCurrent(op, connectEpoch)
        : this.isOperationCurrent(op);
      try {
        if (!current()) return false;
        if (this.shopifyIdentityEnabled !== true) return false;
        if (!this.shopifyTokenEndpoint) return false;
        if (!this.session || !this.session.csrf_token) return false;
        if (this.session.identity_level === "verified_shopify_customer") return false;
        const endpoint = normalizeShopifyTokenEndpoint(this.shopifyTokenEndpoint);
        if (!endpoint || endpoint !== this.shopifyTokenEndpoint) {
          this.shopifyTokenEndpoint = endpoint;
          if (!endpoint) return false;
        }
        const tokenResult = await this.request(
          endpoint,
          {
            method: "GET",
            credentials: "include",
            headers: { "Accept": "application/json" }
          },
          REQUEST_TIMEOUT_MS
        );
        if (!current()) return false;
        if (tokenResult.networkError || !tokenResult.response) return false;
        const tokenResponse = tokenResult.response;
        if (tokenResponse.status === 204 || tokenResponse.status === 401 ||
            tokenResponse.status === 403 || !tokenResponse.ok) {
          return false;
        }
        const tokenData = await parseJsonResponse(tokenResponse);
        if (!current()) return false;
        const assertion = tokenData && typeof tokenData.assertion_token === "string"
          ? tokenData.assertion_token.trim()
          : "";
        if (!assertion || assertion.length > 4096) return false;
        const csrf = this.session && this.session.csrf_token;
        if (!csrf) return false;
        const verifyResult = await this.request(
          this.apiUrl("/api/chat/visitor/identity/shopify/verify"),
          {
            method: "POST",
            credentials: "include",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": csrf
            },
            body: JSON.stringify({ assertion_token: assertion })
          },
          REQUEST_TIMEOUT_MS
        );
        if (!current()) return false;
        if (verifyResult.networkError || !verifyResult.response ||
            !verifyResult.response.ok) {
          return false;
        }
        const verified = await parseJsonResponse(verifyResult.response);
        if (!current()) return false;
        const allowedLevels = ["anonymous", "verified_email", "verified_shopify_customer"];
        if (!verified || typeof verified.identity_level !== "string" ||
            !allowedLevels.includes(verified.identity_level) ||
            typeof verified.csrf_token !== "string" || !verified.csrf_token) {
          return false;
        }
        const previous = this.session;
        this.applySession({
          csrf_token: verified.csrf_token,
          active_conversation_id: previous ? previous.active_conversation_id : null,
          db_epoch: previous ? previous.db_epoch : this.dbEpoch,
          identity_level: verified.identity_level,
          expires_at: verified.expires_at !== undefined
            ? verified.expires_at
            : (previous ? previous.expires_at : 0),
          state: this.state
        });
        if (this.conversation) {
          this.conversation.identity_level = verified.identity_level;
          const publicVersion = Number(verified.public_state_version);
          if (Number.isFinite(publicVersion) && publicVersion > 0) {
            this.publicStateVersion = Math.max(this.publicStateVersion, publicVersion);
            this.conversation.public_state_version = publicVersion;
          }
        }
        if (this.es) {
          this.closeStream();
          if (this.isOperationCurrent(this.operationEpoch)) this.connectStream();
        }
        this.renderState();
        return true;
      } catch (error) {
        return false;
      }
    }

    async createAnonymousSession(epoch, connectEpoch) {
      const opEpoch = typeof epoch === "number" ? epoch : this.operationEpoch;
      const current = () => this.connectTaskCurrent(opEpoch, connectEpoch);
      if (!current()) return null;
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/session"),
        {
          method: "POST",
          credentials:'include',
          headers: { "Content-Type": "application/json" },
          body: "{}"
        },
        REQUEST_TIMEOUT_MS
      );
      if (!current()) return null;
      if (result.networkError) {
        this.setState("degraded");
        return null;
      }
      const response = result.response;
      if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return null;
      }
      if (response.status === 503) {
        this.setState("degraded");
        return null;
      }
      if (!response.ok) {
        this.setState("degraded");
        return null;
      }
      const data = await parseJsonResponse(response);
      if (!current()) return null;
      if (!data || typeof data !== "object") {
        this.setState("degraded");
        return null;
      }
      this.applySession(data);
      return this.session;
    }

    async createConversation(epoch, connectEpoch) {
      const opEpoch = typeof epoch === "number" ? epoch : this.operationEpoch;
      const current = () => this.connectTaskCurrent(opEpoch, connectEpoch);
      if (!current()) return null;
      if (!this.session || !this.session.csrf_token) return null;
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/conversations"),
        {
          method: "POST",
          credentials:'include',
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": this.session.csrf_token
          },
          body: JSON.stringify({ client_request_id: safeUuid() })
        },
        REQUEST_TIMEOUT_MS
      );
      if (!current()) return null;
      if (result.networkError) {
        this.setState("degraded");
        return null;
      }
      const response = result.response;
      if (response.status === 410) {
        this.setState("disabled");
        return null;
      }
      if (response.status === 503) {
        this.setState("degraded");
        return null;
      }
      if (!response.ok) {
        this.showError("暂时无法开始对话，请稍后重试。");
        return null;
      }
      const data = await parseJsonResponse(response);
      if (!current()) return null;
      if (!data || !data.conversation || !data.conversation.id) {
        this.showError("暂时无法开始对话，请稍后重试。");
        return null;
      }
      const previousConversationId = this.currentConversationId();
      if (this.session) this.session.active_conversation_id = data.conversation.id;
      if (previousConversationId && previousConversationId !== data.conversation.id) {
        this.clearPendingAttachments();
      }
      if (previousConversationId !== data.conversation.id) this.timelineEpoch += 1;
      if (data.db_epoch) this.setDbEpoch(data.db_epoch);
      this.conversation = data.conversation;
      return data.conversation;
    }

    async loadSnapshotAndConnect(epoch, connectEpoch) {
      const opEpoch = typeof epoch === "number" ? epoch : this.operationEpoch;
      if (!this.connectTaskCurrent(opEpoch, connectEpoch)) return false;
      if (!this.session || !this.session.active_conversation_id) return false;
      const conversationId = this.session.active_conversation_id;
      const context = this.captureTimelineContext(conversationId, this.dbEpoch);
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/conversations/" + encodeURIComponent(conversationId)),
        { method: "GET", credentials:'include' },
        REQUEST_TIMEOUT_MS
      );
      if (!this.isTimelineResponseCurrent(context) ||
          !this.connectTaskCurrent(opEpoch, connectEpoch)) return false;
      if (result.networkError) {
        this.setState("degraded");
        return false;
      }
      const response = result.response;
      if (response.status === 401) {
        this.clearTimelineCache();
        return false;
      }
      if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return false;
      }
      if (response.status === 503) {
        this.setState("degraded");
        return false;
      }
      if (!response.ok) {
        this.showError("暂时无法读取聊天记录。");
        return false;
      }
      const data = await parseJsonResponse(response);
      if (!this.isTimelineResponseCurrent(context) ||
          !this.connectTaskCurrent(opEpoch, connectEpoch)) return false;
      if (!data || typeof data !== "object") return false;
      if (this.session && this.session.active_conversation_id &&
          this.session.active_conversation_id !== conversationId) return false;
      this.clearTimelineCache();
      this.setDbEpoch(
        typeof data.db_epoch === "string" ? data.db_epoch : "",
        { bumpTimeline: false }
      );
      this.cursor = Number(data.snapshot_public_seq) || 0;
      this.publicStateVersion = Number(data.public_state_version) || 1;
      this.conversation = data.conversation || null;
      for (const message of Array.isArray(data.messages) ? data.messages : []) {
        this.mergeMessage(message);
      }
      if (this.session) this.session.active_conversation_id = conversationId;
      this.renderState();
      this.renderMessages();
      if (this.isOperationCurrent(opEpoch)) this.connectStream();
      return true;
    }

    connectStream() {
      if (this.destroyed || !this.expanded || !this.session || !this.session.active_conversation_id) return;
      if (this.state !== "online" && this.state !== "offline_message") return;
      this.closeStream();
      const conversationId = this.session.active_conversation_id;
      const query = "?after_seq=" + encodeURIComponent(String(this.cursor)) +
        "&db_epoch=" + encodeURIComponent(this.dbEpoch) +
        "&after_state_ver=" + encodeURIComponent(String(this.publicStateVersion));
      const url = this.apiUrl("/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) + "/events" + query);
      const es = new EventSource(url,{withCredentials: true});
      this.es = es;
      this.resetPingWatchdog();

      es.addEventListener("ready", () => {
        if (this.es !== es) return;
        this.reconnectAttempt = 0;
        this.resetPingWatchdog();
      });
      es.addEventListener("ping", () => {
        if (this.es !== es) return;
        this.resetPingWatchdog();
      });
      es.addEventListener("message.created", (event) => {
        if (this.es !== es) return;
        try {
          const data = JSON.parse(event.data || "{}");
          const message = data.message;
          if (message && message.truncated) {
            void this.catchupFromCursor();
          } else if (message) {
            const seq = Number(message.public_seq);
            this.mergeMessage(message);
            this.advanceContiguousCursor();
            if (Number.isFinite(seq) && seq > this.cursor + 1) this.scheduleCatchup();
            if (message.sender_type === "agent") void this.markRead();
          }
          this.resetPingWatchdog();
        } catch (error) {
          this.closeStream();
          this.scheduleReconnect();
        }
      });
      es.addEventListener("conversation.updated", (event) => {
        if (this.es !== es) return;
        try {
          const data = JSON.parse(event.data || "{}");
          if (this.conversation) {
            if (typeof data.status === "string") this.conversation.status = data.status;
            if (Number.isFinite(Number(data.public_state_version))) {
              this.conversation.public_state_version = Number(data.public_state_version);
            }
            if (data.public_updated_at) this.conversation.public_updated_at = data.public_updated_at;
          }
          if (Number.isFinite(Number(data.public_state_version))) {
            this.publicStateVersion = Math.max(this.publicStateVersion, Number(data.public_state_version));
          }
          if (this.conversation && this.conversation.status === "closed") {
            this.showError("会话已关闭。");
          }
          this.resetPingWatchdog();
        } catch (error) {
          this.closeStream();
          this.scheduleReconnect();
        }
      });
      es.addEventListener("resync_required", (event) => {
        if (this.es !== es) return;
        this.closeStream();
        let data = {};
        try { data = JSON.parse(event.data || "{}"); } catch (error) { data = {}; }
        void this.handleResync(data);
      });
      const onStateChanged = (event) => {
        if (this.es !== es) return;
        void this.handleStateChanged(event);
      };
      es.addEventListener("state.changed", onStateChanged);
      es.addEventListener("state_changed", onStateChanged);
      es.addEventListener("auth_expired", () => {
        if (this.es !== es) return;
        this.closeStream();
        this.clearReconnectTimer();
        this.clearTimelineCache();
        void this.handleAuthExpired();
      });
      es.onerror = () => {
        if (this.es !== es) return;
        this.closeStream();
        this.scheduleReconnect();
      };
    }

    async catchupFromCursor() {
      if (this.catchupInFlight) return false;
      if (!this.isOperationCurrent(this.operationEpoch)) return false;
      if (!this.session || !this.session.active_conversation_id) return false;
      const conversationId = this.session.active_conversation_id;
      const context = this.captureTimelineContext(conversationId, this.dbEpoch);
      const token = ++this.catchupToken;
      this.catchupInFlight = true;
      try {
        let guard = 0;
        while (guard++ < 10) {
          if (!this.isTimelineResponseCurrent(context)) return false;
          const beforeCursor = this.cursor;
          const url = this.apiUrl(
            "/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) +
            "/messages?after_seq=" + encodeURIComponent(String(this.cursor)) +
            "&db_epoch=" + encodeURIComponent(this.dbEpoch) + "&limit=200"
          );
          const result = await this.request(url, { method: "GET", credentials:'include' }, REQUEST_TIMEOUT_MS);
          if (!this.isTimelineResponseCurrent(context)) return false;
          if (result.networkError) {
            this.scheduleReconnect();
            return false;
          }
          const response = result.response;
          if (response.status === 401) {
            this.clearTimelineCache();
            void this.handleAuthExpired();
            return false;
          }
          if (response.status === 409) {
            const body = await parseJsonResponse(response);
            if (!this.isTimelineResponseCurrent(context)) return false;
            if (body && body.code === "RESYNC_REQUIRED") {
              await this.handleResync({
                mode: body.mode || (body.resync_required && body.resync_required.mode) || "full_bootstrap",
                db_epoch: body.db_epoch || (body.resync_required && body.resync_required.db_epoch) || "",
                reason: body.reason || ""
              });
              return false;
            }
          }
          if (!response.ok) {
            this.scheduleReconnect();
            return false;
          }
          const data = await parseJsonResponse(response);
          if (!this.isTimelineResponseCurrent(context)) return false;
          if (!data || typeof data !== "object") return false;
          if (data.db_epoch) this.setDbEpoch(data.db_epoch);
          if (Number.isFinite(Number(data.public_state_version))) {
            this.publicStateVersion = Math.max(this.publicStateVersion, Number(data.public_state_version));
          }
          const received = Array.isArray(data.messages) ? data.messages : [];
          for (const message of received) {
            this.mergeMessage(message);
          }
          this.advanceContiguousCursor();
          if (!data.has_more || !received.length) break;
          if (this.cursor === beforeCursor) break;
        }
        return true;
      } finally {
        if (this.catchupToken === token) this.catchupInFlight = false;
      }
    }

    async handleResync(data) {
      this.closeStream();
      const mode = data && data.mode === "cursor_catchup" ? "cursor_catchup" : "full_bootstrap";
      if (mode === "cursor_catchup") {
        if (data && data.db_epoch) this.setDbEpoch(data.db_epoch);
        const ok = await this.catchupFromCursor();
        if (ok && this.expanded) this.connectStream();
        return;
      }
      this.clearTimelineCache();
      if (data && data.db_epoch) this.setDbEpoch(data.db_epoch, { bumpTimeline: false });
      await this.reloadSessionAfterTimelineLoss();
    }

    async reloadSessionAfterTimelineLoss() {
      const epoch = this.operationEpoch;
      if (!this.isOperationCurrent(epoch)) return;
      return this.singleFlightConnect(epoch, (connectEpoch) =>
        this._reloadSessionAfterTimelineLossTask(epoch, connectEpoch)
      );
    }

    async _reloadSessionAfterTimelineLossTask(epoch, connectEpoch) {
      const current = () => this.isConnectCurrent(epoch, connectEpoch);
      if (!current()) return false;
      const context = this.captureTimelineContext(
        this.currentConversationId(),
        this.dbEpoch
      );
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/session"),
        { method: "GET", credentials:'include' },
        REQUEST_TIMEOUT_MS
      );
      if (!this.isTimelineResponseCurrent(context) || !current()) return false;
      if (result.networkError) {
        this.setState("degraded");
        return false;
      }
      const response = result.response;
      if (response.status === 401) {
        this.clearTimelineCache();
        const created = await this.createAnonymousSession(epoch, connectEpoch);
        if (!created || !current()) return false;
        if (!created.active_conversation_id) {
          const conversation = await this.createConversation(epoch, connectEpoch);
          if (!conversation || !current()) return false;
        }
        if (!current()) return false;
        return await this.loadSnapshotAndConnect(epoch, connectEpoch);
      }
      if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return false;
      }
      if (response.status !== 200) {
        this.setState("degraded");
        return false;
      }
      const data = await parseJsonResponse(response);
      if (!this.isTimelineResponseCurrent(context) || !current()) return false;
      if (!data) {
        this.setState("degraded");
        return false;
      }
      /* Clear old messages/cursor/epoch/state version BEFORE the new session. */
      this.clearTimelineCache();
      this.applySession(data);
      if (!this.session || !this.session.active_conversation_id) {
        const conversation = await this.createConversation(epoch, connectEpoch);
        if (!conversation || !current()) return false;
      }
      if (!current()) return false;
      return await this.loadSnapshotAndConnect(epoch, connectEpoch);
    }

    async handleAuthExpired() {
      if (!this.isOperationCurrent(this.operationEpoch)) return;
      this.clearTimelineCache();
      await this.reloadSessionAfterTimelineLoss();
    }

    async handleStateChanged(event) {
      let data = {};
      if (event && typeof event.data === "string") {
        try { data = JSON.parse(event.data || "{}"); } catch (error) { data = {}; }
      }
      const rawState = data && (typeof data.state === "string" ? data.state
        : (typeof data.mode === "string" ? data.mode : ""));
      if (rawState === "online" || rawState === "offline_message") {
        if (this.state === "online" || this.state === "offline_message") {
          /* Active <-> active is an in-place update; keep the SSE open. */
          this.applyRemoteState(rawState);
          this.resetPingWatchdog();
          return;
        }
      }
      if (rawState === "disabled" || rawState === "degraded") {
        this.closeStream();
        this.clearReconnectTimer();
        this.clearCatchupTimer();
        this.clearStatusTimer();
        this.setState(rawState);
        if (this.expanded) this.closePanel({ userInitiated: false });
        else {
          this.operationEpoch += 1;
          this.abortInFlightRequests();
          this.renderState();
        }
        return;
      }
      const epoch = this.operationEpoch;
      const previousState = this.state;
      const status = await this.fetchStatus();
      if (!this.isOperationCurrent(epoch)) return;
      if (!status) {
        this.setState("degraded");
        if (this.expanded) this.closePanel({ userInitiated: false });
        return;
      }
      this.applyStatusPayload(status);
      if (this.state === "disabled" || this.state === "degraded") {
        this.closeStream();
        this.clearReconnectTimer();
        this.clearCatchupTimer();
        if (this.expanded) this.closePanel({ userInitiated: false });
        return;
      }
      if (!(previousState === "online" || previousState === "offline_message") && this.expanded) {
        await this.reloadSessionAfterTimelineLoss();
      }
    }

    scheduleReconnect() {
      if (this.destroyed || !this.expanded) return;
      if (this.state !== "online" && this.state !== "offline_message") return;
      if (this.reconnectTimer) return;
      const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * Math.pow(2, Math.min(this.reconnectAttempt, 5)));
      this.reconnectAttempt += 1;
      this.reconnectTimer = setTimeout(() => {
        this.reconnectTimer = null;
        void this.reconnectWithProbe();
      }, delay);
    }

    async reconnectWithProbe() {
      const epoch = this.operationEpoch;
      if (!this.isOperationCurrent(epoch)) return;
      if (this.state !== "online" && this.state !== "offline_message") return;
      return this.singleFlightConnect(epoch, (connectEpoch) =>
        this._reconnectWithProbeTask(epoch, connectEpoch)
      );
    }

    async _reconnectWithProbeTask(epoch, connectEpoch) {
      const current = () => this.isConnectCurrent(epoch, connectEpoch);
      if (!current()) return false;
      const probeContext = this.captureTimelineContext(
        this.currentConversationId(),
        this.dbEpoch
      );
      const result = await this.request(
        this.apiUrl("/api/chat/visitor/session"),
        { method: "GET", credentials:'include' },
        REQUEST_TIMEOUT_MS
      );
      if (!this.isTimelineResponseCurrent(probeContext) || !current()) return false;
      if (result.networkError) {
        /* Never create an anonymous session on network errors/timeouts. */
        this.scheduleReconnect();
        return false;
      }
      const response = result.response;
      if (response.status === 401) {
        this.clearTimelineCache();
        const created = await this.createAnonymousSession(epoch, connectEpoch);
        if (!created || !current()) return false;
        if (!created.active_conversation_id) {
          const conversation = await this.createConversation(epoch, connectEpoch);
          if (!conversation || !current()) return false;
        }
        if (!current()) return false;
        return await this.loadSnapshotAndConnect(epoch, connectEpoch);
      }
      if (response.status === 410) {
        this.setState("disabled");
        this.closePanel({ userInitiated: false });
        return false;
      }
      if (response.status === 503) {
        this.setState("degraded");
        return false;
      }
      if (response.status !== 200) {
        this.setState("degraded");
        return false;
      }
      const data = await parseJsonResponse(response);
      if (!this.isTimelineResponseCurrent(probeContext) || !current()) return false;
      if (!data) {
        this.setState("degraded");
        return false;
      }
      const normalized = this.normalizeSession(data);
      if (!normalized) {
        this.setState("degraded");
        return false;
      }
      const previousEpoch = this.dbEpoch;
      const previousConversation = this.session ? this.session.active_conversation_id : null;
      const timelineChanged =
        (normalized.db_epoch && normalized.db_epoch !== previousEpoch) ||
        (previousConversation !== normalized.active_conversation_id);
      if (timelineChanged) {
        /* Clear the old timeline BEFORE applying the new session identity. */
        this.clearTimelineCache();
        this.applySession(data);
        if (!this.session || !this.session.active_conversation_id) {
          const conversation = await this.createConversation(epoch, connectEpoch);
          if (!conversation || !current()) return false;
        }
        if (!current()) return false;
        return await this.loadSnapshotAndConnect(epoch, connectEpoch);
      }
      this.applySession(data);
      if (!this.session || !this.session.active_conversation_id) {
        const conversation = await this.createConversation(epoch, connectEpoch);
        if (!conversation || !current()) return false;
        if (!current()) return false;
        return await this.loadSnapshotAndConnect(epoch, connectEpoch);
      }
      this.connectStream();
      return true;
    }

    async markRead() {
      if (!this.session || !this.session.active_conversation_id || !this.session.csrf_token) return;
      if (this.cursor <= 0) return;
      const conversationId = this.session.active_conversation_id;
      const context = this.captureTimelineContext(conversationId, this.dbEpoch);
      const readCursor = this.cursor;
      try {
        const result = await this.request(
          this.apiUrl("/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) + "/read"),
          {
            method: "POST",
            credentials:'include',
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": this.session.csrf_token
            },
            body: JSON.stringify({ last_public_seq: readCursor })
          },
          REQUEST_TIMEOUT_MS
        );
        if (!this.isTimelineResponseCurrent(context)) return;
        return result;
      } catch (error) {
        /* Read receipts are best-effort. */
      }
    }

    async sendMessage() {
      if (this.sending || this.destroyed || !this.expanded) return;
      if (this.state !== "online" && this.state !== "offline_message") return;
      if (!this.ui) return;
      const body = String(this.ui.input.value || "").trim();
      if (this.attachmentUploads.length) {
        this.showError("请等待附件上传完成后再发送。");
        return;
      }
      const attachmentIds = this.pendingAttachments
        .map(function (item) { return item.id; })
        .filter(function (id) { return typeof id === "string" && id; });
      if (!body && !attachmentIds.length) return;
      const attachmentKey = attachmentIds.slice().sort().join(",");
      const epoch = this.operationEpoch;
      if (!this.isOperationCurrent(epoch)) return;
      const sentDraftVersion = this.draftVersion;
      const sentInputValue = String(this.ui.input.value || "");
      const token = ++this.sendToken;
      this.sending = true;
      if (this.ui.send) this.ui.send.disabled = true;
      this.clearError();
      try {
        // Preserve the idempotency record before any wait.  If the initial
        // snapshot is still loading (or fails), the user's draft and this
        // client_msg_id survive for a later retry.
        const initialConversationId = this.currentConversationId();
        let pending = this.pendingSend;
        const pendingKey = pending && Array.isArray(pending.attachment_ids)
          ? pending.attachment_ids.slice().sort().join(",")
          : "";
        if (!pending || pending.body !== body ||
            pendingKey !== attachmentKey ||
            (pending.conversationId && initialConversationId &&
             pending.conversationId !== initialConversationId)) {
          pending = {
            client_msg_id: safeUuid(),
            body: body,
            attachment_ids: attachmentIds.slice(),
            conversationId: initialConversationId || null
          };
          this.pendingSend = pending;
        }
        // Even when a conversationId is already bound, wait for the active
        // connect/snapshot/SSE initialization before issuing POST /messages.
        if (this.connectPromise) {
          let connected = false;
          try {
            connected = await this.connectPromise;
          } catch (error) {
            connected = false;
          }
          if (!this.isOperationCurrent(epoch) || !connected) return;
        }
        if (!this.isOperationCurrent(epoch)) return;
        if (!this.session || !this.session.active_conversation_id) {
          const ready = await this.ensureConnected({ allowCreate: true, epoch: epoch });
          if (!this.isOperationCurrent(epoch) || !ready) return;
        }
        if (!this.isOperationCurrent(epoch)) return;
        if (this.state !== "online" && this.state !== "offline_message") return;
        const conversationId = this.session && this.session.active_conversation_id;
        const csrfToken = this.session && typeof this.session.csrf_token === "string"
          ? this.session.csrf_token
          : "";
        const dbEpoch = typeof this.dbEpoch === "string" ? this.dbEpoch : "";
        if (!conversationId || !csrfToken || !dbEpoch) return;
        const pendingAttachmentKey = pending && Array.isArray(pending.attachment_ids)
          ? pending.attachment_ids.slice().sort().join(",")
          : "";
        if (!pending || pending.body !== body ||
            pendingAttachmentKey !== attachmentKey ||
            (pending.conversationId && pending.conversationId !== conversationId)) {
          pending = {
            client_msg_id: safeUuid(),
            body: body,
            attachment_ids: attachmentIds.slice(),
            conversationId: conversationId
          };
          this.pendingSend = pending;
        } else if (!pending.conversationId) {
          pending.conversationId = conversationId;
        }
        const context = this.captureTimelineContext(conversationId, dbEpoch);
        const result = await this.request(
          this.apiUrl("/api/chat/visitor/conversations/" + encodeURIComponent(conversationId) + "/messages"),
          {
            method: "POST",
            credentials:'include',
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": csrfToken
            },
            body: JSON.stringify({
              client_msg_id: pending.client_msg_id,
              body: pending.body,
              attachment_ids: Array.isArray(pending.attachment_ids) ? pending.attachment_ids : []
            })
          },
          REQUEST_TIMEOUT_MS
        );
        if (!this.isTimelineResponseCurrent(context)) {
          if (this.pendingSend === pending) this.pendingSend = null;
          return;
        }
        if (result.networkError) {
          this.showError("发送失败，请检查网络后重试（将复用同一消息编号）。");
          return;
        }
        const response = result.response;
        if (response.status === 401) {
          this.clearTimelineCache();
          if (this.pendingSend === pending) this.pendingSend = null;
          await this.handleAuthExpired();
          return;
        }
        if (response.status === 410) {
          if (this.pendingSend === pending) this.pendingSend = null;
          this.setState("disabled");
          this.closePanel({ userInitiated: false });
          return;
        }
        if (response.status === 503) {
          this.setState("degraded");
          return;
        }
        if (response.status === 409) {
          const data = await parseJsonResponse(response);
          if (!this.isTimelineResponseCurrent(context)) return;
          if (this.pendingSend === pending) this.pendingSend = null;
          if (data && data.code === "RESYNC_REQUIRED") {
            await this.handleResync({
              mode: data.mode || "full_bootstrap",
              db_epoch: data.db_epoch || "",
              reason: data.reason || ""
            });
          } else {
            this.showError((data && data.detail) || "消息未发送，请刷新后重试。");
          }
          return;
        }
        if (!response.ok) {
          const data = await parseJsonResponse(response);
          if (!this.isTimelineResponseCurrent(context)) return;
          const status = Number(response.status);
          const retryable = status >= 500 || status === 408 || status === 429;
          if (!retryable && this.pendingSend === pending) {
            this.pendingSend = null;
          }
          this.showError((data && data.detail) || "消息未发送，请稍后重试。");
          return;
        }
        const data = await parseJsonResponse(response);
        if (!this.isTimelineResponseCurrent(context)) return;
        if (this.pendingSend === pending) this.pendingSend = null;
        if (data && data.db_epoch && data.db_epoch !== context.dbEpoch) return;
        const sentIds = new Set(Array.isArray(pending.attachment_ids) ? pending.attachment_ids : []);
        if (sentIds.size) {
          this.pendingAttachments = this.pendingAttachments.filter(function (item) {
            return !sentIds.has(item.id);
          });
          this.renderAttachmentControls();
        }
        if (data && data.message) {
          this.mergeMessage(data.message);
          this.advanceContiguousCursor();
          if (this.hasSequenceGap()) this.scheduleCatchup();
        }
        if (this.ui &&
            context.timelineEpoch === this.timelineEpoch &&
            context.operationEpoch === this.operationEpoch &&
            context.conversationId === this.currentConversationId() &&
            this.draftVersion === sentDraftVersion &&
            String(this.ui.input.value || "") === sentInputValue) {
          this.ui.input.value = "";
          this.ui.input.style.height = "";
        }
      } finally {
        if (this.sendToken === token) {
          this.sending = false;
          if (this.ui && this.ui.send) this.ui.send.disabled = false;
        }
      }
    }

    closePanel({ userInitiated = true } = {}) {
      this.operationEpoch += 1;
      this.timelineEpoch += 1;
      this.connectEpoch += 1;
      this.connectPromise = null;
      this.catchupToken += 1;
      this.catchupInFlight = false;
      this.abortInFlightRequests();
      if (this.es) {
        try { this.es.close(); } catch (error) { /* ignore */ }
      }
      this.es = null;
      this.clearReconnectTimer();
      this.clearPingWatchdog();
      this.clearStatusTimer();
      this.clearCatchupTimer();
      this.reconnectAttempt = 0;
      this.expanded = false;
      this.openingPromise = null;
      this.sendToken += 1;
      this.sending = false;
      if (this.ui && this.ui.send) this.ui.send.disabled = false;
      this.clearPendingAttachments();
      if (userInitiated) this.pendingSend = null;
      try { sessionStorage.removeItem('ikarao.chat.open'); } catch (error) { /* ignore */ }
      this.renderState();
      if (this.ui) {
        this.ui.panel.hidden = true;
        this.ui.launcher.hidden = !(this.state === "online" || this.state === "offline_message");
      }
    }

    destroy() {
      this.destroyed = true;
      this.closePanel({ userInitiated: false });
      if (this.shadow && this.root) {
        try { this.root.remove(); } catch (error) { /* ignore */ }
      }
    }
  }

  if (typeof window !== "undefined") {
    window.IkaraoChatWidget = IkaraoChatWidget;
  }

  function autoBoot(capturedBaseUrl, capturedShopifyTokenEndpoint) {
    if (typeof window === "undefined" || typeof document === "undefined") return;
    if (window.__IKARAO_CHAT_TEST_NO_AUTO_BOOT__) return;
    if (window.__ikaraoChatWidgetInstance) return;
    const baseUrl = capturedBaseUrl || CAPTURED_BASE_URL || "";
    const host = document.createElement("div");
    host.id = "ikarao-chat-widget";
    host.setAttribute("data-widget", "ikarao-chat");
    (document.body || document.documentElement).appendChild(host);
    const widget = new IkaraoChatWidget({
      baseUrl: baseUrl,
      host: host,
      shopifyTokenEndpoint: capturedShopifyTokenEndpoint || ""
    });
    window.__ikaraoChatWidgetInstance = widget;
    void widget.boot();
  }

  if (typeof document !== "undefined") {
    const bootWithCapturedBase = function () {
      autoBoot(CAPTURED_BASE_URL, CAPTURED_SHOPIFY_TOKEN_ENDPOINT);
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", bootWithCapturedBase, { once: true });
    } else {
      bootWithCapturedBase();
    }
  }
})();
