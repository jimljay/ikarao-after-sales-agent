/* IKARAO workbench Online Chat panel (minimal-invasive, independent state). */
(function () {
  "use strict";

  const viewState = {
    inited: false,
    user: null,
    summary: null,
    runtimeState: "disabled",
    deploymentEnabled: false,
    enabled: false,
    view: "unassigned",
    items: new Map(),
    order: [],
    counts: {},
    selectedId: null,
    conversation: null,
    messages: new Map(),
    messageOrder: [],
    loadingDetail: false,
    pendingDetailEvents: [],
    detailBaseSeq: 1,
    agentLastReadSeq: 0,
    hasUnloadedUnread: false,
    conversationEpoch: 0,
    accountEpoch: 0,
    detailController: null,
    drafts: new Map(),
    editorVisibility: "public",
    editorInputVersion: 0,
    hasEarlierMessages: false,
    loadingEarlier: false,
    nextCursor: null,
    loadingMore: false,
    readMarkPending: new Set(),
    assignment: null,
    snapshotEventId: 0,
    dbEpoch: "",
    cursor: 0,
    bootstrapped: false,
    sse: null,
    reconnectTimer: null,
    reconnectAttempt: 0,
    connEpoch: 0,
    controllers: new Set(),
    recoveryTimer: null,
    waitingTimer: null,
    pingTimer: null,
    soundEnabled: false,
    notifyEnabled: false,
    lastAlertAt: 0,
    colleagues: [],
    pendingSends: new Map(),
    connecting: null,
    attachmentsEnabled: false,
    attachmentLimits: {
      max_image_bytes: 10485760,
      max_video_bytes: 104857600,
      max_attachments_per_message: 5,
      allowed_mime_types: [
        "image/jpeg", "image/png", "image/webp", "image/gif",
        "video/mp4", "video/quicktime", "video/webm"
      ]
    },
    pendingAttachments: [],
    attachmentUploads: [],
    activeUploadXhrs: new Set(),
    attachmentUrlCache: new Map(),
    attachmentLocalSeq: 0,
    attachmentStatusText: ""
  };

  const LIST_VIEWS = ["unassigned", "mine", "all", "closed"];
  const AGENT_EVENT_TYPES = [
    "conversation.created",
    "message.created",
    "message.updated",
    "conversation.assigned",
    "conversation.released",
    "conversation.status_changed",
    "read.updated",
    "identity.updated"
  ];
  const ACTIVE_STATES = ["online", "offline_message"];
  const SILENCE_TIMEOUT_MS = 45000;
  const RECONNECT_BASE_MS = 1000;
  const RECONNECT_MAX_MS = 30000;
  const ALERT_THROTTLE_MS = 5000;
  const ATTACHMENT_ACCEPT = "image/jpeg,image/png,image/webp,image/gif,video/mp4,video/quicktime,video/webm";
  const DEFAULT_ALLOWED_MIME_TYPES = [
    "image/jpeg", "image/png", "image/webp", "image/gif",
    "video/mp4", "video/quicktime", "video/webm"
  ];

  let globalListenersBound = false;

  function byId(id) {
    return typeof document !== "undefined" ? document.getElementById(id) : null;
  }

  function safeText(value) {
    if (typeof esc === "function") return esc(value);
    return String(value === null || value === undefined ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  function setText(id, value) {
    const node = byId(id);
    if (node) node.textContent = value === null || value === undefined ? "" : String(value);
  }

  function identityLabel(level) {
    if (level === "verified_shopify_customer") return "已验证 Shopify 客户";
    if (level === "verified_email") return "已验证邮箱";
    return "匿名访客";
  }

  function setHidden(id, hidden) {
    const node = byId(id);
    if (node) node.hidden = Boolean(hidden);
  }

  function setDisabled(id, disabled) {
    const node = byId(id);
    if (node) node.disabled = Boolean(disabled);
  }

  function clearChildren(id) {
    const node = byId(id);
    if (node) node.replaceChildren();
  }

  function makeElement(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function randomId() {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    return "agent-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
  }

  function normalizeAttachmentLimits(source) {
    const data = source && typeof source === "object" ? source : {};
    const nested = data.attachment_limits && typeof data.attachment_limits === "object"
      ? data.attachment_limits : {};
    const allowed = data.allowed_mime_types || nested.allowed_mime_types;
    return {
      max_image_bytes: Number(data.max_image_bytes || nested.max_image_bytes) || 10485760,
      max_video_bytes: Number(data.max_video_bytes || nested.max_video_bytes) || 104857600,
      max_attachments_per_message: Number(data.max_attachments_per_message || nested.max_attachments_per_message) || 5,
      allowed_mime_types: Array.isArray(allowed) && allowed.length
        ? allowed.filter(function (item) { return typeof item === "string"; })
        : DEFAULT_ALLOWED_MIME_TYPES.slice()
    };
  }

  function renderAttachmentControls() {
    const area = byId("chat-attach-area");
    if (area) area.hidden = !(viewState.attachmentsEnabled && viewState.enabled);
    setText("chat-attach-status", viewState.attachmentStatusText || "");
    const button = byId("chat-attach-button");
    if (button) button.disabled = !viewState.attachmentsEnabled || !viewState.enabled;
    renderPendingAttachments();
  }

  function renderPendingAttachments() {
    const progress = byId("chat-attachment-progress");
    if (progress) {
      if (typeof progress.replaceChildren === "function") progress.replaceChildren();
      else progress.children = [];
      for (const entry of viewState.attachmentUploads) {
        const row = makeElement("div", "chat-upload-row");
        row.appendChild(makeElement(
          "span",
          "",
          (entry.filename || "附件") + " · " + (Number(entry.progress) || 0) + "%"
        ));
        const track = makeElement("div", "chat-upload-progress");
        const bar = makeElement("div", "chat-upload-progress-bar");
        bar.style.width = String(Math.max(0, Math.min(100, Number(entry.progress) || 0))) + "%";
        track.appendChild(bar);
        row.appendChild(track);
        progress.appendChild(row);
      }
    }
    const pending = byId("chat-pending-attachments");
    if (pending) {
      if (typeof pending.replaceChildren === "function") pending.replaceChildren();
      else pending.children = [];
      for (const item of viewState.pendingAttachments) {
        const row = makeElement("div", "chat-pending-row");
        const label = (item.visibility === "internal" ? "[内部] " : "") + (item.filename || "附件");
        row.appendChild(makeElement("span", "chat-pending-name", label));
        const remove = makeElement("button", "chat-pending-remove", "移除");
        remove.type = "button";
        remove.setAttribute("aria-label", "移除待发送附件");
        remove.onclick = function () {
          viewState.pendingAttachments = viewState.pendingAttachments.filter(function (entry) {
            return entry.id !== item.id;
          });
          renderAttachmentControls();
        };
        row.appendChild(remove);
        pending.appendChild(row);
      }
    }
  }

  function clearPendingAttachments() {
    for (const xhr of Array.from(viewState.activeUploadXhrs || [])) {
      try { xhr.abort(); } catch (error) { /* ignore */ }
    }
    if (viewState.activeUploadXhrs && typeof viewState.activeUploadXhrs.clear === "function") {
      viewState.activeUploadXhrs.clear();
    }
    viewState.pendingAttachments = [];
    viewState.attachmentUploads = [];
    viewState.attachmentUrlCache = new Map();
    viewState.attachmentStatusText = "";
    renderAttachmentControls();
  }

  async function handleAttachmentFiles(files) {
    if (!viewState.attachmentsEnabled || !files || !files.length) return;
    const conversation = writableConversation();
    if (!conversation || !conversation.id) {
      setText("chat-reply-state", "请先选择会话后再添加附件。");
      return;
    }
    const visibility = selectedVisibility();
    const context = captureConversationContext(conversation, visibility);
    const allowed = viewState.attachmentLimits.allowed_mime_types || [];
    const maxCount = Number(viewState.attachmentLimits.max_attachments_per_message) || 5;
    viewState.attachmentStatusText = "";
    let accepted = 0;
    for (const file of files) {
      if (!file || typeof file !== "object") continue;
      const mime = typeof file.type === "string" ? file.type : "";
      const size = Number(file.size) || 0;
      if (!allowed.includes(mime)) {
        viewState.attachmentStatusText = "不支持的文件类型，仅支持常见图片和视频。";
        renderAttachmentControls();
        continue;
      }
      const maxBytes = mime.indexOf("image/") === 0
        ? Number(viewState.attachmentLimits.max_image_bytes)
        : Number(viewState.attachmentLimits.max_video_bytes);
      if (size <= 0 || size > maxBytes) {
        viewState.attachmentStatusText = "文件大小超出限制。";
        renderAttachmentControls();
        continue;
      }
      if (viewState.pendingAttachments.length + viewState.attachmentUploads.length >= maxCount) {
        viewState.attachmentStatusText = "单条消息最多允许 " + maxCount + " 个附件。";
        renderAttachmentControls();
        break;
      }
      const entry = {
        localId: "local-" + (++viewState.attachmentLocalSeq),
        filename: typeof file.name === "string" && file.name ? file.name : "attachment",
        mimeType: mime,
        sizeBytes: size,
        visibility: visibility,
        progress: 0,
        status: "uploading"
      };
      viewState.attachmentUploads.push(entry);
      accepted += 1;
      renderPendingAttachments();
      void uploadAgentAttachmentFile(file, entry, context);
    }
    if (accepted) {
      viewState.attachmentStatusText = "正在上传附件…";
      renderAttachmentControls();
    }
  }

  function putToR2WithProgress(uploadUrl, headers, file, onProgress) {
    return new Promise(function (resolve, reject) {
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
      viewState.activeUploadXhrs.add(xhr);
      const cleanup = function () { viewState.activeUploadXhrs.delete(xhr); };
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

  async function uploadAgentAttachmentFile(file, entry, context) {
    const uploadCurrent = function () {
      return isConversationContextCurrent(context) &&
        selectedVisibility() === context.visibility;
    };
    const dropEntry = function () {
      viewState.attachmentUploads = viewState.attachmentUploads.filter(function (item) {
        return item !== entry;
      });
    };
    try {
      const presign = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(context.conversationId) +
        "/attachments/presign",
        "POST",
        {
          filename: entry.filename,
          mime_type: entry.mimeType,
          size_bytes: entry.sizeBytes,
          visibility: entry.visibility
        }
      );
      if (!uploadCurrent()) {
        dropEntry();
        renderPendingAttachments();
        return;
      }
      if (!presign || !presign.attachment_id || !presign.upload_url) {
        throw new Error("附件预签名响应异常。");
      }
      await putToR2WithProgress(
        presign.upload_url,
        presign.required_headers || {},
        file,
        function (pct) {
          entry.progress = pct;
          renderPendingAttachments();
        }
      );
      if (!uploadCurrent()) {
        dropEntry();
        renderPendingAttachments();
        return;
      }
      entry.progress = 100;
      renderPendingAttachments();
      const metadata = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(context.conversationId) +
        "/attachments/" + encodeURIComponent(presign.attachment_id) + "/complete",
        "POST",
        {}
      );
      dropEntry();
      if (!uploadCurrent()) {
        renderPendingAttachments();
        return;
      }
      viewState.pendingAttachments.push({
        id: (metadata && metadata.id) || presign.attachment_id,
        filename: (metadata && metadata.filename) || entry.filename,
        mime_type: (metadata && metadata.mime_type) || entry.mimeType,
        size_bytes: Number((metadata && metadata.size_bytes) || entry.sizeBytes) || 0,
        visibility: (metadata && metadata.visibility) || entry.visibility,
        status: (metadata && metadata.status) || "ready"
      });
      viewState.attachmentStatusText = "";
      renderAttachmentControls();
    } catch (error) {
      if (error && error.aborted) return;
      if (!uploadCurrent()) {
        dropEntry();
        renderPendingAttachments();
        return;
      }
      dropEntry();
      if (error && (error.status === 401 || error.status === 403)) {
        handleAuthFailure(error);
        return;
      }
      if (error && error.status === 410) {
        if (error.code === "ATTACHMENTS_DISABLED") {
          markAttachmentsDisabled((error && error.message) || "附件功能暂未开放");
          return;
        }
        handleAvailabilityError(error);
        return;
      }
      viewState.attachmentStatusText = (error && error.message) || "附件上传失败，请重试。";
      renderAttachmentControls();
    }
  }

  function buildMessageAttachmentNode(message, attachment, conversationId) {
    const att = attachment && typeof attachment === "object" ? attachment : {};
    const card = makeElement("div", "chat-message-attachment");
    card.appendChild(makeElement("span", "chat-message-attachment-name", att.filename || "附件"));
    if (att.visibility === "internal") {
      card.appendChild(makeElement("span", "chat-internal-label", "内部附件"));
    }
    const preview = makeElement("div", "chat-message-attachment-preview");
    card.appendChild(preview);
    const actions = makeElement("div", "chat-message-attachment-actions");
    const viewButton = makeElement("button", "button subtle", "查看");
    viewButton.type = "button";
    viewButton.onclick = function () {
      void openAgentAttachment(conversationId, att, false, preview);
    };
    const downloadButton = makeElement("button", "button subtle", "下载");
    downloadButton.type = "button";
    downloadButton.onclick = function () {
      void openAgentAttachment(conversationId, att, true, preview);
    };
    actions.appendChild(viewButton);
    actions.appendChild(downloadButton);
    card.appendChild(actions);
    return card;
  }

  async function fetchAgentAttachmentUrl(conversationId, attachmentId, download) {
    if (!conversationId || !attachmentId) return null;
    const key = conversationId + ":" + attachmentId + ":" + (download ? "1" : "0");
    if (viewState.attachmentUrlCache.has(key)) {
      return viewState.attachmentUrlCache.get(key);
    }
    const data = await chatApi(
      "/api/chat/agent/conversations/" + encodeURIComponent(conversationId) +
      "/attachments/" + encodeURIComponent(attachmentId) +
      "/url?download=" + (download ? "1" : "0") +
      "&expected_actor=" + encodeURIComponent(expectedActorId()),
      "GET"
    );
    if (!data || typeof data.url !== "string" || !data.url) return null;
    viewState.attachmentUrlCache.set(key, data.url);
    return data.url;
  }

  async function openAgentAttachment(conversationId, attachment, download, previewContainer) {
    try {
      const url = await fetchAgentAttachmentUrl(conversationId, attachment.id, download);
      if (!url) {
        setText("chat-reply-state", "附件链接暂不可用。");
        return;
      }
      if (download) {
        if (typeof window !== "undefined" && typeof window.open === "function") {
          try { window.open(url, "_blank", "noopener"); } catch (error) { /* ignore */ }
        }
        return;
      }
      if (!previewContainer) return;
      if (typeof previewContainer.replaceChildren === "function") previewContainer.replaceChildren();
      else previewContainer.children = [];
      const mime = String(attachment.mime_type || "");
      if (mime.indexOf("image/") === 0) {
        const img = makeElement("img", "chat-message-attachment-media");
        img.src = url;
        img.alt = attachment.filename || "图片附件";
        img.loading = "lazy";
        previewContainer.appendChild(img);
      } else if (mime.indexOf("video/") === 0) {
        const video = makeElement("video", "chat-message-attachment-media");
        video.controls = true;
        video.preload = "metadata";
        video.src = url;
        previewContainer.appendChild(video);
      } else {
        const link = makeElement("a", "button subtle", "打开附件");
        link.href = url;
        link.download = attachment.filename || "attachment";
        link.target = "_blank";
        previewContainer.appendChild(link);
      }
    } catch (error) {
      if (error && error.name === "AbortError") return;
      setText("chat-reply-state", (error && error.message) || "附件链接获取失败");
    }
  }

  function formatTime(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function formatWaiting(startedAt) {
    if (!startedAt) return "";
    const started = typeof startedAt === "number" ? startedAt : Date.parse(startedAt);
    if (!Number.isFinite(started)) return "";
    const seconds = Math.max(0, Math.floor((Date.now() - started) / 1000));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;
    const pad = function (value) { return String(value).padStart(2, "0"); };
    return hours > 0 ? hours + ":" + pad(minutes) + ":" + pad(secs) : pad(minutes) + ":" + pad(secs);
  }

  function currentAccountId() {
    return viewState.user && viewState.user.id ? String(viewState.user.id) : "";
  }

  function draftKey(accountId, conversationId, visibility) {
    return String(accountId || "") + "::" + String(conversationId || "") + "::" + String(visibility || "public");
  }

  function selectedVisibility() {
    const select = byId("chat-visibility");
    return select && select.value === "internal" ? "internal" : "public";
  }

  function saveEditorDraftFor(accountId, conversationId, visibility) {
    const editor = byId("chat-body");
    if (!editor || !accountId || !conversationId) return;
    const key = draftKey(accountId, conversationId, visibility);
    const value = String(editor.value || "");
    if (value) viewState.drafts.set(key, value);
    else viewState.drafts.delete(key);
  }

  function saveCurrentEditorDraft() {
    const accountId = currentAccountId();
    if (!accountId || !viewState.selectedId) return;
    saveEditorDraftFor(accountId, viewState.selectedId, viewState.editorVisibility || selectedVisibility());
  }

  function restoreEditorDraftFor(conversationId) {
    const editor = byId("chat-body");
    if (!editor) return;
    const accountId = currentAccountId();
    const visibility = selectedVisibility();
    viewState.editorVisibility = visibility;
    if (!accountId || !conversationId) {
      editor.value = "";
      return;
    }
    editor.value = viewState.drafts.get(draftKey(accountId, conversationId, visibility)) || "";
  }

  function deleteEditorDraftFor(accountId, conversationId, visibility) {
    viewState.drafts.delete(draftKey(accountId, conversationId, visibility));
  }

  function clearTransferForm() {
    const select = byId("chat-colleague-select");
    if (select) select.value = "";
    const reasonInput = byId("chat-transfer-reason");
    if (reasonInput) reasonInput.value = "";
  }

  function captureConversationContext(conversation, visibility) {
    return {
      accountId: currentAccountId(),
      accountEpoch: viewState.accountEpoch,
      conversationId: conversation && conversation.id ? conversation.id : null,
      conversationEpoch: viewState.conversationEpoch,
      visibility: visibility || viewState.editorVisibility || "public"
    };
  }

  function isConversationContextCurrent(context) {
    if (!context || !viewState.inited || viewState.loadingDetail) return false;
    if (viewState.accountEpoch !== context.accountEpoch) return false;
    if (currentAccountId() !== context.accountId) return false;
    if (viewState.conversationEpoch !== context.conversationEpoch) return false;
    if (viewState.selectedId !== context.conversationId) return false;
    if (!viewState.conversation || viewState.conversation.id !== context.conversationId) return false;
    return true;
  }

  function writableConversation() {
    if (!viewState.inited || !viewState.enabled || viewState.loadingDetail) return null;
    const conversation = viewState.conversation;
    if (!conversation || !conversation.id || conversation.id !== viewState.selectedId) return null;
    if (!currentAccountId()) return null;
    return conversation;
  }

  function isPageVisible() {
    return typeof document !== "undefined" &&
      document.visibilityState === "visible" &&
      !document.hidden;
  }

  function messageSequence(message) {
    if (!message) return NaN;
    const raw = message.seq !== undefined && message.seq !== null
      ? message.seq
      : message.public_seq;
    const seq = Number(raw);
    return Number.isFinite(seq) && seq > 0 ? seq : NaN;
  }

  function computeSafeReadSeq() {
    if (!viewState.conversation || !viewState.selectedId) return 0;
    if (viewState.conversation.id !== viewState.selectedId) return 0;
    if (viewState.hasUnloadedUnread) return 0;
    const seqs = new Set();
    for (const id of viewState.messageOrder) {
      const seq = messageSequence(viewState.messages.get(id));
      if (Number.isFinite(seq)) seqs.add(seq);
    }
    if (!seqs.size) return 0;
    let base = Number(viewState.detailBaseSeq) || 1;
    if (!Number.isFinite(base) || base < 1) base = 1;
    let expected = base;
    let maxSafe = 0;
    while (seqs.has(expected)) {
      maxSafe = expected;
      expected += 1;
    }
    if (maxSafe <= 0) return 0;
    const lastMessageSeq = Number(viewState.conversation.last_message_seq) || 0;
    if (lastMessageSeq > 0 && maxSafe > lastMessageSeq) maxSafe = lastMessageSeq;
    return maxSafe;
  }

  function canMarkConversationRead(conversationId) {
    if (!viewState.inited || !viewState.enabled || viewState.loadingDetail) return false;
    if (!isPageVisible() || !isChatVisible()) return false;
    if (!conversationId || viewState.selectedId !== conversationId) return false;
    if (!viewState.conversation || viewState.conversation.id !== conversationId) return false;
    if (viewState.hasUnloadedUnread) return false;
    if (viewState.messageOrder.length === 0) return false;
    const safeSeq = computeSafeReadSeq();
    return safeSeq > 0 && safeSeq > (Number(viewState.agentLastReadSeq) || 0);
  }

  function advanceCursor(eventId) {
    const value = Number(eventId);
    if (Number.isFinite(value) && value > viewState.cursor) {
      viewState.cursor = value;
    }
    return viewState.cursor;
  }

  function abortControllers() {
    for (const controller of viewState.controllers) {
      try { controller.abort(); } catch (error) { /* ignore */ }
    }
    viewState.controllers.clear();
  }

  function abortDetailRequest() {
    if (!viewState.detailController) return;
    try { viewState.detailController.abort(); } catch (error) { /* ignore */ }
    viewState.detailController = null;
    resetPendingDetailEvents();
  }

  function clearTimer(name) {
    if (viewState[name]) {
      clearTimeout(viewState[name]);
      viewState[name] = null;
    }
  }

  function closeSse() {
    if (viewState.pingTimer) {
      clearTimeout(viewState.pingTimer);
      viewState.pingTimer = null;
    }
    if (viewState.sse) {
      try { viewState.sse.close(); } catch (error) { /* ignore */ }
    }
    viewState.sse = null;
  }

  function resetAgentPingWatchdog() {
    if (viewState.pingTimer) clearTimeout(viewState.pingTimer);
    viewState.pingTimer = null;
    if (!viewState.sse) return;
    viewState.pingTimer = setTimeout(function () {
      viewState.pingTimer = null;
      if (!viewState.sse) return;
      closeSse();
      scheduleReconnect();
    }, SILENCE_TIMEOUT_MS);
  }

  function clearRecoveryTimer() {
    if (viewState.recoveryTimer) {
      clearTimeout(viewState.recoveryTimer);
      viewState.recoveryTimer = null;
    }
  }

  function clearReconnectTimer() {
    if (viewState.reconnectTimer) {
      clearTimeout(viewState.reconnectTimer);
      viewState.reconnectTimer = null;
    }
  }

  function startRecoveryPolling() {
    clearRecoveryTimer();
    if (!viewState.inited || !viewState.deploymentEnabled) return;
    if (viewState.runtimeState !== "disabled" && viewState.runtimeState !== "degraded") return;
    viewState.recoveryTimer = setTimeout(function () {
      viewState.recoveryTimer = null;
      void recheckStatus();
    }, 20000);
  }

  function expectedActorId() {
    return viewState.user && viewState.user.id ? viewState.user.id : "";
  }

  function chatApi(path, method = "GET", body, options = {}) {
    const expectedActor = expectedActorId();
    if (!expectedActor) {
      return Promise.reject(Object.assign(new Error("登录账号不可用"), { status: 401, code: "ACTOR_REQUIRED" }));
    }
    const opts = options || {};
    const ownController = !opts.signal;
    const controller = opts.controller || new AbortController();
    if (ownController) viewState.controllers.add(controller);
    const signal = opts.signal || controller.signal;
    if (typeof fetch !== "function" && typeof api === "function") {
      /* api(path, method, body, box, expectedActor) sends X-Workbench-Actor. */
      if (ownController) viewState.controllers.delete(controller);
      return Promise.resolve(api(path, method, body, null, expectedActor));
    }
    const headers = { "X-Workbench-Actor": expectedActor };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const requestInit = {
      method: method,
      credentials: "same-origin",
      headers: headers,
      body: body === undefined ? undefined : JSON.stringify(body)
    };
    if (signal) requestInit.signal = signal;
    return fetch(path, requestInit).then(async function (response) {
      const data = await response.json().catch(function () { return {}; });
      if (!response.ok) {
        const error = new Error((data && data.detail) || "操作未完成");
        error.status = response.status;
        error.code = data && data.code;
        throw error;
      }
      return data;
    }).finally(function () {
      if (ownController) viewState.controllers.delete(controller);
    });
  }

  function isChatVisible() {
    const view = byId("chat-view");
    return Boolean(view && !view.hidden);
  }

  function updateSummary(summary) {
    if (!summary || typeof summary !== "object") return;
    viewState.summary = summary;
    viewState.deploymentEnabled = summary.deployment_enabled === true;
    viewState.runtimeState = typeof summary.state === "string" ? summary.state : "disabled";
    viewState.enabled = summary.enabled === true && ACTIVE_STATES.includes(viewState.runtimeState);
    viewState.attachmentsEnabled = summary.attachments_enabled === true;
    viewState.attachmentLimits = normalizeAttachmentLimits(summary);
    if (!viewState.attachmentsEnabled) clearPendingAttachments();
    else renderAttachmentControls();
  }

  function updateEntryVisibility() {
    const entry = byId("online-chat-entry");
    if (!entry) return;
    entry.hidden = !viewState.deploymentEnabled;
  }

  function renderUnreadBadge() {
    const count = Number(viewState.counts && viewState.counts.unread) || 0;
    const badge = byId("online-chat-unread");
    if (badge) {
      badge.textContent = count > 0 ? String(count) : "";
      badge.hidden = count <= 0;
    }
    setText("chat-unread-count", count > 0 ? String(count) : "0");
  }

  function renderBanners() {
    const disabled = viewState.runtimeState === "disabled" || !viewState.deploymentEnabled;
    const degraded = viewState.runtimeState === "degraded";
    setHidden("chat-disabled-banner", !disabled);
    setHidden("chat-degraded-banner", !degraded);
    if (disabled) {
      const summary = viewState.summary || {};
      const reason = summary.reason ? "（" + summary.reason + "）" : "";
      setText("chat-disabled-text", viewState.deploymentEnabled
        ? "在线聊天当前已停用" + reason + "。可点击重新检查状态。"
        : "在线聊天部署未开启。");
    }
    if (degraded) {
      setText("chat-degraded-text", "在线聊天当前处于降级状态，暂不建立实时连接。请稍后重新检查状态或发送邮件至 support@ikarao.com。");
    }
    const detached = !viewState.enabled || viewState.loadingDetail ||
      !viewState.conversation || viewState.conversation.id !== viewState.selectedId;
    if (detached) {
      for (const id of ["chat-send", "chat-claim", "chat-release", "chat-close", "chat-reopen", "chat-transfer"]) {
        setDisabled(id, true);
      }
    } else {
      updateActionButtons();
    }
  }

  function renderViewTabs() {
    for (const button of document.querySelectorAll("[data-chat-view]")) {
      const active = button.dataset.chatView === viewState.view;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }

  function renderList() {
    const container = byId("chat-list");
    if (container) {
      container.replaceChildren();
      if (!viewState.order.length) {
        const empty = makeElement("p", "chat-empty", viewState.enabled ? "暂无会话。" : "在线聊天当前不可用。");
        container.appendChild(empty);
      } else {
        for (const id of viewState.order) {
          const item = viewState.items.get(id);
          if (!item) continue;
          const button = makeElement("button", "chat-row" + (viewState.selectedId === id ? " selected" : ""));
          button.type = "button";
          button.dataset.conversationId = id;
          button.setAttribute("aria-label", safeText("会话 " + (item.id || id)));
          const top = makeElement("div", "chat-row-top");
          const who = makeElement("strong", "chat-row-name", "访客 " + String(item.visitor_id || id).slice(-6));
          const identity = makeElement(
            "span",
            "chat-tag chat-identity-tag",
            identityLabel(item.identity_level)
          );
          const status = makeElement("span", "chat-tag", item.status === "closed" ? "已关闭" : "进行中");
          top.appendChild(who);
          top.appendChild(identity);
          top.appendChild(status);
          button.appendChild(top);
          const meta = makeElement("small", "chat-row-meta",
            (item.assigned_agent_username ? "认领：" + item.assigned_agent_username : "未认领") +
            (item.waiting_since ? " · 等待 " + formatWaiting(item.waiting_since) : ""));
          button.appendChild(meta);
          const preview = makeElement("span", "chat-row-preview",
            item.last_message_preview || item.last_public_preview || "暂无消息");
          button.appendChild(preview);
          if (Number(item.unread_count) > 0) {
            const unread = makeElement("span", "chat-unread", String(item.unread_count));
            button.appendChild(unread);
          }
          button.addEventListener("click", function () { void selectConversation(id); });
          container.appendChild(button);
        }
      }
    }
    const more = byId("chat-load-more");
    if (more) {
      more.hidden = !viewState.nextCursor || !viewState.enabled;
      more.disabled = viewState.loadingMore;
      more.textContent = viewState.loadingMore ? "正在加载…" : "加载更多会话";
    }
  }

  function renderConversation() {
    const conversation = viewState.conversation;
    if (!conversation) {
      setText("chat-thread-title", viewState.loadingDetail ? "正在加载会话…" : "请选择会话");
      setText("chat-thread-status", "");
      setText("chat-thread-identity", "");
      setText("chat-thread-assignment", "");
      clearChildren("chat-messages");
      updateActionButtons();
      updateWaitingTimer();
      return;
    }
    setText("chat-thread-title", "访客 " + String(conversation.visitor_id || conversation.id).slice(-6));
    setText("chat-thread-identity", identityLabel(conversation.identity_level));
    const statusText = conversation.status === "closed" ? "已关闭" : "进行中";
    setText(
      "chat-thread-status",
      byId("chat-thread-identity")
        ? statusText
        : statusText + " · " + identityLabel(conversation.identity_level)
    );
    setText("chat-thread-assignment",
      conversation.assigned_agent_id
        ? "当前客服：" + (conversation.assigned_agent_username || conversation.assigned_agent_id)
        : "尚未认领");
    updateActionButtons();
    updateWaitingTimer();
  }

  function updateActionButtons() {
    const conversation = viewState.conversation;
    const actorId = expectedActorId();
    const active = viewState.enabled && !viewState.loadingDetail && conversation &&
      conversation.id === viewState.selectedId && conversation.status === "open";
    const assignedToMe = conversation && conversation.assigned_agent_id === actorId;
    const unassigned = conversation && !conversation.assigned_agent_id;
    const isAdmin = viewState.user && viewState.user.role === "admin";
    setDisabled("chat-send", !active);
    setDisabled("chat-claim", !active || assignedToMe || !unassigned);
    setDisabled("chat-release", !active || (!assignedToMe && !isAdmin));
    setDisabled("chat-close", !active || (!assignedToMe && !isAdmin));
    setDisabled("chat-reopen", !viewState.enabled || viewState.loadingDetail || !conversation ||
      conversation.id !== viewState.selectedId || conversation.status !== "closed");
    setDisabled("chat-transfer", !active || (!assignedToMe && !isAdmin));
  }

  function renderMessages() {
    const container = byId("chat-messages");
    const earlier = byId("chat-load-earlier");
    if (earlier) {
      earlier.hidden = !viewState.conversation || !viewState.hasEarlierMessages || viewState.loadingDetail;
      earlier.disabled = viewState.loadingEarlier;
      earlier.textContent = viewState.loadingEarlier ? "正在加载…" : "加载更早消息";
    }
    if (!container) return;
    container.replaceChildren();
    if (!viewState.conversation) {
      container.appendChild(makeElement("p", "chat-empty", "选择会话后查看消息。"));
      return;
    }
    for (const id of viewState.messageOrder) {
      const message = viewState.messages.get(id);
      if (!message) continue;
      const wrapper = makeElement("article", "chat-message " + (message.visibility === "internal" ? "internal" : "public") + " " + (message.sender_type || "system"));
      const meta = makeElement("div", "chat-message-meta");
      const sender = message.sender_type === "visitor" ? "访客" : message.sender_type === "agent" ? "客服" : "系统";
      meta.appendChild(makeElement("strong", "", sender));
      if (message.visibility === "internal") {
        meta.appendChild(makeElement("span", "chat-internal-label", "内部备注 · 仅客服可见"));
      }
      meta.appendChild(makeElement("time", "", formatTime(message.created_at)));
      const body = makeElement("div", "chat-message-body");
      body.textContent = message.body || "";
      wrapper.appendChild(meta);
      wrapper.appendChild(body);
      const attachments = Array.isArray(message.attachments) ? message.attachments : [];
      if (attachments.length) {
        const list = makeElement("div", "chat-message-attachments");
        for (const attachment of attachments) {
          if (!attachment || typeof attachment !== "object" || !attachment.id) continue;
          list.appendChild(
            buildMessageAttachmentNode(message, attachment, viewState.selectedId || message.conversation_id || "")
          );
        }
        wrapper.appendChild(list);
      }
      container.appendChild(wrapper);
    }
    container.scrollTop = container.scrollHeight;
  }

  function updateWaitingTimer() {
    const conversation = viewState.conversation;
    const node = byId("chat-waiting");
    if (!node) return;
    if (!conversation || !conversation.waiting_since || conversation.status !== "open") {
      node.textContent = "";
      node.hidden = true;
      return;
    }
    node.hidden = false;
    node.textContent = "等待 " + formatWaiting(conversation.waiting_since);
  }

  function startWaitingTimer() {
    if (viewState.waitingTimer) clearInterval(viewState.waitingTimer);
    viewState.waitingTimer = setInterval(updateWaitingTimer, 1000);
  }

  function applyCounts(counts) {
    if (!counts || typeof counts !== "object") return;
    viewState.counts = {
      unassigned: Number(counts.unassigned) || 0,
      waiting: Number(counts.waiting) || 0,
      mine: Number(counts.mine) || 0,
      open: Number(counts.open) || 0,
      closed: Number(counts.closed) || 0,
      unread: Number(counts.unread) || 0
    };
    renderUnreadBadge();
  }

  function setItems(items) {
    viewState.items = new Map();
    viewState.order = [];
    for (const item of Array.isArray(items) ? items : []) {
      if (!item || !item.id) continue;
      viewState.items.set(item.id, item);
      viewState.order.push(item.id);
    }
    renderList();
  }

  function appendItems(items) {
    for (const item of Array.isArray(items) ? items : []) {
      if (!item || !item.id) continue;
      const existing = viewState.items.get(item.id);
      if (existing) Object.assign(existing, item);
      else {
        viewState.items.set(item.id, item);
        viewState.order.push(item.id);
      }
    }
  }

  function upsertConversation(conversation) {
    if (!conversation || !conversation.id) return;
    const existing = viewState.items.get(conversation.id);
    const merged = Object.assign({}, existing || {}, conversation);
    viewState.items.set(conversation.id, merged);
    if (!viewState.order.includes(conversation.id)) viewState.order.push(conversation.id);
    if (viewState.selectedId === conversation.id && !viewState.loadingDetail &&
        viewState.conversation && viewState.conversation.id === conversation.id) {
      viewState.conversation = merged;
    }
  }

  function addMessage(message) {
    if (!message) return false;
    const key = message.id || (message.conversation_id || "") + ":" + String(message.seq || message.public_seq || "");
    if (viewState.messages.has(key)) return false;
    viewState.messages.set(key, message);
    viewState.messageOrder.push(key);
    viewState.messageOrder.sort(function (a, b) {
      const left = viewState.messages.get(a) || {};
      const right = viewState.messages.get(b) || {};
      return (Number(left.seq) || 0) - (Number(right.seq) || 0);
    });
    return true;
  }

  function resetPendingDetailEvents() {
    viewState.pendingDetailEvents = [];
  }

  function mergeConversationWithPendingEvents(baseConversation, pendingEvents) {
    const merged = Object.assign({}, baseConversation || {});
    let currentVersion = Number(merged.version) || 0;
    for (const entry of Array.isArray(pendingEvents) ? pendingEvents : []) {
      const type = entry && entry.type;
      const data = (entry && entry.data) || {};
      const hasConversationVersion = Object.prototype.hasOwnProperty.call(
        data, "conversation_version"
      );
      const eventVersionRaw = hasConversationVersion
        ? Number(data.conversation_version)
        : Number(data.version);
      const hasEventVersion = (hasConversationVersion ||
        Object.prototype.hasOwnProperty.call(data, "version")) &&
        Number.isFinite(eventVersionRaw);
      if (hasEventVersion && eventVersionRaw < currentVersion) {
        // Snapshot is newer than this cached event; only retain monotonic seqs.
        if (Object.prototype.hasOwnProperty.call(data, "last_public_seq")) {
          merged.last_public_seq = Math.max(
            Number(merged.last_public_seq) || 0,
            Number(data.last_public_seq) || 0
          );
        }
        if (Object.prototype.hasOwnProperty.call(data, "last_message_seq")) {
          merged.last_message_seq = Math.max(
            Number(merged.last_message_seq) || 0,
            Number(data.last_message_seq) || 0
          );
        }
        continue;
      }
      const patch = {};
      if (hasEventVersion) {
        currentVersion = Math.max(currentVersion, eventVersionRaw);
        patch.version = currentVersion;
      }
      if (Object.prototype.hasOwnProperty.call(data, "waiting_since")) {
        patch.waiting_since = data.waiting_since;
      }
      if (Object.prototype.hasOwnProperty.call(data, "assigned_agent_id")) {
        patch.assigned_agent_id = data.assigned_agent_id;
      }
      if (Object.prototype.hasOwnProperty.call(data, "assigned_agent_username")) {
        patch.assigned_agent_username = data.assigned_agent_username;
      }
      if (typeof data.status === "string") patch.status = data.status;
      if (Object.prototype.hasOwnProperty.call(data, "closed_at")) {
        patch.closed_at = data.closed_at;
      }
      if (Object.prototype.hasOwnProperty.call(data, "last_public_seq")) {
        patch.last_public_seq = Math.max(
          Number(merged.last_public_seq) || 0,
          Number(data.last_public_seq) || 0
        );
      }
      if (Object.prototype.hasOwnProperty.call(data, "last_message_seq")) {
        patch.last_message_seq = Math.max(
          Number(merged.last_message_seq) || 0,
          Number(data.last_message_seq) || 0
        );
      }
      if (Object.prototype.hasOwnProperty.call(data, "public_state_version")) {
        const value = Number(data.public_state_version);
        if (Number.isFinite(value)) patch.public_state_version = value;
      }
      if (typeof data.identity_level === "string") {
        patch.identity_level = data.identity_level;
      }
      if (Object.prototype.hasOwnProperty.call(data, "verified_subject_hash")) {
        patch.verified_subject_hash = data.verified_subject_hash;
      }
      if (Object.prototype.hasOwnProperty.call(data, "customer_id")) {
        patch.customer_id = data.customer_id;
      }
      if (Object.prototype.hasOwnProperty.call(data, "external_reference")) {
        patch.external_reference = data.external_reference;
      }
      if (type === "message.created" && data.message) {
        const seq = messageSequence(data.message);
        if (Number.isFinite(seq)) {
          patch.last_message_seq = Math.max(
            Number(merged.last_message_seq) || 0,
            seq
          );
        }
        const publicSeq = Number(data.message.public_seq);
        if (Number.isFinite(publicSeq) && publicSeq > 0) {
          patch.last_public_seq = Math.max(
            Number(merged.last_public_seq) || 0,
            publicSeq
          );
        }
        patch.last_message_preview = data.message.body || "";
        patch.last_message_visibility = data.message.visibility || "public";
      }
      if (type === "conversation.assigned") {
        if (data.agent_id !== undefined) patch.assigned_agent_id = data.agent_id;
        else if (data.assigned_agent_id !== undefined) patch.assigned_agent_id = data.assigned_agent_id;
        if (data.agent_username !== undefined) patch.assigned_agent_username = data.agent_username;
      }
      if (type === "conversation.released") {
        patch.assigned_agent_id = null;
        patch.assigned_agent_username = null;
      }
      if (type === "conversation.status_changed" && typeof data.status === "string") {
        patch.status = data.status;
      }
      Object.assign(merged, patch);
    }
    merged.version = currentVersion || Number(merged.version) || 0;
    return merged;
  }

  function mergeSnapshotMessages(snapshotMessages, pendingEvents) {
    const bySeq = new Map();
    const add = function (message) {
      if (!message || typeof message !== "object") return;
      const seq = messageSequence(message);
      const key = Number.isFinite(seq)
        ? "seq:" + String(seq)
        : (message.id ? "id:" + String(message.id) : "");
      if (!key) return;
      const existing = bySeq.get(key);
      if (existing) Object.assign(existing, message);
      else bySeq.set(key, Object.assign({}, message));
    };
    for (const message of Array.isArray(snapshotMessages) ? snapshotMessages : []) {
      add(message);
    }
    for (const entry of Array.isArray(pendingEvents) ? pendingEvents : []) {
      const data = (entry && entry.data) || {};
      if (entry && entry.type === "message.created" && data.message) {
        add(data.message);
      } else if (entry && entry.type === "message.updated" && data.message) {
        add(data.message);
      }
    }
    return Array.from(bySeq.values()).sort(function (a, b) {
      return (messageSequence(a) || 0) - (messageSequence(b) || 0);
    });
  }

  function resetConversationState() {
    viewState.conversation = null;
    viewState.messages = new Map();
    viewState.messageOrder = [];
    viewState.assignment = null;
    viewState.loadingDetail = false;
    viewState.pendingDetailEvents = [];
    viewState.detailBaseSeq = 1;
    viewState.agentLastReadSeq = 0;
    viewState.hasUnloadedUnread = false;
    viewState.hasEarlierMessages = false;
    viewState.loadingEarlier = false;
    renderConversation();
    renderMessages();
  }

  function resetAllState() {
    clearPendingAttachments();
    viewState.items = new Map();
    viewState.order = [];
    viewState.counts = {};
    viewState.selectedId = null;
    viewState.nextCursor = null;
    viewState.loadingMore = false;
    viewState.readMarkPending = new Set();
    resetConversationState();
    viewState.snapshotEventId = 0;
    viewState.dbEpoch = "";
    viewState.cursor = 0;
    viewState.bootstrapped = false;
    viewState.colleagues = [];
    viewState.pendingSends = new Map();
    resetPendingDetailEvents();
    clearTransferForm();
    renderList();
    renderUnreadBadge();
    clearChildren("chat-messages");
    clearChildren("chat-list");
    const select = byId("chat-colleague-select");
    if (select) select.replaceChildren();
  }

  function bindUi() {
    const viewButtons = document.querySelectorAll("[data-chat-view]");
    for (const button of viewButtons) {
      button.onclick = function () {
        const view = button.dataset.chatView;
        if (LIST_VIEWS.includes(view)) void loadView(view);
      };
    }
    const refresh = byId("chat-refresh");
    if (refresh) refresh.onclick = function () { void loadView(viewState.view); };
    const loadMore = byId("chat-load-more");
    if (loadMore) loadMore.onclick = function () { void loadMoreConversations(); };
    const loadEarlier = byId("chat-load-earlier");
    if (loadEarlier) loadEarlier.onclick = function () { void loadEarlierMessages(); };
    const recheck = byId("chat-recheck");
    if (recheck) recheck.onclick = function () { void recheckStatus(); };
    const recovery = byId("chat-recovery-recheck");
    if (recovery) recovery.onclick = function () { void recheckStatus(); };
    const send = byId("chat-send");
    if (send) send.onclick = function () { void sendAgentMessage(); };
    const claim = byId("chat-claim");
    if (claim) claim.onclick = function () { void claimSelected(); };
    const transfer = byId("chat-transfer");
    if (transfer) transfer.onclick = function () { void transferSelected(); };
    const release = byId("chat-release");
    if (release) release.onclick = function () { void releaseSelected(); };
    const close = byId("chat-close");
    if (close) close.onclick = function () { void closeSelected(); };
    const reopen = byId("chat-reopen");
    if (reopen) reopen.onclick = function () { void reopenSelected(); };
    const editor = byId("chat-body");
    if (editor) {
      editor.oninput = function () {
        viewState.editorInputVersion += 1;
        saveCurrentEditorDraft();
        updateActionButtons();
      };
    }
    const visibility = byId("chat-visibility");
    if (visibility) {
      viewState.editorVisibility = selectedVisibility();
      visibility.onchange = function () {
        const previous = viewState.editorVisibility || "public";
        const accountId = currentAccountId();
        if (accountId && viewState.selectedId) {
          saveEditorDraftFor(accountId, viewState.selectedId, previous);
        }
        viewState.editorVisibility = selectedVisibility();
        clearPendingAttachments();
        restoreEditorDraftFor(viewState.selectedId);
        updateActionButtons();
      };
    }
    const attachButton = byId("chat-attach-button");
    if (attachButton) {
      attachButton.onclick = function () {
        if (!viewState.attachmentsEnabled || !viewState.enabled) return;
        const input = byId("chat-attach-input");
        if (input && typeof input.click === "function") input.click();
      };
    }
    const attachInput = byId("chat-attach-input");
    if (attachInput) {
      attachInput.accept = ATTACHMENT_ACCEPT;
      attachInput.onchange = function () {
        const files = attachInput.files ? Array.from(attachInput.files) : [];
        attachInput.value = "";
        void handleAttachmentFiles(files);
      };
    }
    const sound = byId("chat-sound-toggle");
    if (sound) {
      sound.checked = false;
      sound.onchange = function () { viewState.soundEnabled = Boolean(sound.checked); };
    }
    const notify = byId("chat-notify-toggle");
    if (notify) {
      notify.checked = false;
      notify.onchange = function () {
        viewState.notifyEnabled = Boolean(notify.checked);
        if (viewState.notifyEnabled && typeof Notification !== "undefined" &&
            Notification.permission === "default" && typeof Notification.requestPermission === "function") {
          void Notification.requestPermission();
        }
      };
    }
  }

  function bindGlobalListeners() {
    if (globalListenersBound || typeof window === "undefined") return;
    globalListenersBound = true;
    const recheckOnReturn = function () {
      if (!viewState.inited) return;
      if (viewState.runtimeState === "disabled" || viewState.runtimeState === "degraded" ||
          (viewState.runtimeState !== "disabled" && !viewState.sse && viewState.deploymentEnabled)) {
        void recheckStatus();
      }
    };
    window.addEventListener("focus", recheckOnReturn);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) {
        recheckOnReturn();
        if (viewState.inited && viewState.conversation &&
            (Number(viewState.conversation.unread_count) > 0 ||
             (viewState.items.get(viewState.conversation.id) &&
              Number(viewState.items.get(viewState.conversation.id).unread_count) > 0))) {
          void markConversationRead();
        }
      }
    });
    window.addEventListener("pagehide", function () { close(); });
    window.addEventListener("beforeunload", function () { close(); });
  }

  function init(summary, user) {
    if (!summary || typeof summary !== "object" || !user || !user.id) return;
    if (viewState.inited && viewState.user && viewState.user.id !== user.id) {
      close();
    }
    if (!viewState.inited) {
      viewState.inited = true;
      bindUi();
      bindGlobalListeners();
      startWaitingTimer();
    }
    viewState.user = user;
    updateSummary(summary);
    updateEntryVisibility();
    renderAttachmentControls();
    renderBanners();
    renderViewTabs();
    if (!viewState.deploymentEnabled) {
      closeSse();
      clearReconnectTimer();
      clearRecoveryTimer();
      viewState.bootstrapped = false;
      renderList();
      renderUnreadBadge();
      return;
    }
    if (ACTIVE_STATES.includes(viewState.runtimeState)) {
      clearRecoveryTimer();
      if (!viewState.bootstrapped && !viewState.connecting) {
        void connect();
      } else if (viewState.bootstrapped && !viewState.sse) {
        openSse();
      }
      if (!viewState.colleagues.length) void loadColleagues();
    } else {
      closeSse();
      clearReconnectTimer();
      viewState.bootstrapped = false;
      renderList();
      renderUnreadBadge();
      startRecoveryPolling();
    }
  }

  function close() {
    viewState.connEpoch += 1;
    viewState.accountEpoch += 1;
    viewState.conversationEpoch += 1;
    if (viewState.detailController) {
      try { viewState.detailController.abort(); } catch (error) { /* ignore */ }
      viewState.detailController = null;
    }
    viewState.inited = false;
    viewState.user = null;
    viewState.summary = null;
    viewState.runtimeState = "disabled";
    viewState.deploymentEnabled = false;
    viewState.enabled = false;
    viewState.attachmentsEnabled = false;
    viewState.attachmentLimits = normalizeAttachmentLimits(null);
    clearPendingAttachments();
    viewState.connecting = null;
    abortControllers();
    closeSse();
    clearReconnectTimer();
    clearRecoveryTimer();
    if (viewState.waitingTimer) {
      clearInterval(viewState.waitingTimer);
      viewState.waitingTimer = null;
    }
    viewState.reconnectAttempt = 0;
    viewState.soundEnabled = false;
    viewState.notifyEnabled = false;
    const sound = byId("chat-sound-toggle");
    if (sound) sound.checked = false;
    const notify = byId("chat-notify-toggle");
    if (notify) notify.checked = false;
    const editor = byId("chat-body");
    if (editor) editor.value = "";
    const visibility = byId("chat-visibility");
    if (visibility) visibility.value = "public";
    viewState.editorVisibility = "public";
    viewState.editorInputVersion += 1;
    viewState.drafts = new Map();
    viewState.loadingDetail = false;
    viewState.pendingDetailEvents = [];
    viewState.detailBaseSeq = 1;
    viewState.agentLastReadSeq = 0;
    viewState.hasUnloadedUnread = false;
    viewState.loadingEarlier = false;
    viewState.hasEarlierMessages = false;
    viewState.detailController = null;
    viewState.readMarkPending = new Set();
    clearTransferForm();
    setText("chat-reply-state", "");
    setText("chat-status-line", "");
    viewState.loop = null;
    resetAllState();
    setHidden("chat-disabled-banner", true);
    setHidden("chat-degraded-banner", true);
    const entry = byId("online-chat-entry");
    if (entry) entry.hidden = true;
    const chatView = byId("chat-view");
    if (chatView) chatView.hidden = true;
    if (typeof document !== "undefined") {
      document.querySelector(".workspace")?.classList?.remove?.("chat-open");
    }
  }

  function handleAuthFailure(error) {
    if (error && (error.status === 401 || error.status === 403)) {
      close();
      return true;
    }
    return false;
  }

  function markAttachmentsDisabled(message) {
    const text = message || "附件功能暂未开放";
    viewState.attachmentsEnabled = false;
    clearPendingAttachments();
    viewState.attachmentStatusText = text;
    renderAttachmentControls();
    setText("chat-reply-state", text);
  }

  function handleAvailabilityError(error) {
    if (handleAuthFailure(error)) return true;
    const status = error && error.status;
    if (status === 410 && error && error.code === "ATTACHMENTS_DISABLED") {
      markAttachmentsDisabled(error.message || "附件功能暂未开放");
      return true;
    }
    if (status === 410 || (error && error.code === "FEATURE_DISABLED")) {
      viewState.runtimeState = "disabled";
      viewState.enabled = false;
      viewState.bootstrapped = false;
      viewState.connecting = null;
      abortDetailRequest();
      updateSummary(Object.assign({}, viewState.summary || {}, {
        enabled: false,
        state: "disabled",
        deployment_enabled: viewState.deploymentEnabled
      }));
      closeSse();
      clearReconnectTimer();
      renderBanners();
      renderList();
      startRecoveryPolling();
      return true;
    }
    if (status === 503 || (error && error.code === "CHAT_DEGRADED")) {
      viewState.runtimeState = "degraded";
      viewState.enabled = false;
      viewState.bootstrapped = false;
      viewState.connecting = null;
      abortDetailRequest();
      updateSummary(Object.assign({}, viewState.summary || {}, {
        enabled: false,
        state: "degraded",
        deployment_enabled: viewState.deploymentEnabled
      }));
      closeSse();
      clearReconnectTimer();
      renderBanners();
      startRecoveryPolling();
      return true;
    }
    if (status === 401 || status === 403 || status === 410 || status === 503) return true;
    return false;
  }

  async function connect() {
    if (!viewState.inited || !viewState.deploymentEnabled || !ACTIVE_STATES.includes(viewState.runtimeState)) return;
    if (viewState.connecting) return viewState.connecting;
    const epoch = ++viewState.connEpoch;
    closeSse();
    clearReconnectTimer();
    const user = viewState.user;
    if (!user || !user.id) return;
    const path = "/api/chat/agent/bootstrap?view=" + encodeURIComponent(viewState.view) +
      "&limit=50&expected_actor=" + encodeURIComponent(user.id);
    const task = (async function () {
      try {
        const data = await chatApi(path, "GET");
        if (epoch !== viewState.connEpoch || !viewState.inited) return;
        viewState.snapshotEventId = Number(data.snapshot_event_id) || 0;
        viewState.dbEpoch = typeof data.db_epoch === "string" ? data.db_epoch : "";
        viewState.cursor = viewState.snapshotEventId;
        viewState.bootstrapped = true;
        viewState.connecting = null;
        updateSummary(Object.assign({}, viewState.summary || {}, {
          state: data.state || viewState.runtimeState,
          enabled: ACTIVE_STATES.includes(data.state || viewState.runtimeState)
        }));
        if (data.me) viewState.user = Object.assign({}, viewState.user, data.me);
        setItems(data.items || []);
        viewState.nextCursor = data.next_cursor || null;
        renderList();
        applyCounts(data.counts || {});
        renderBanners();
        if (viewState.selectedId && viewState.items.has(viewState.selectedId)) {
          void selectConversation(viewState.selectedId, { silent: true });
        } else {
          resetConversationState();
        }
        openSse();
      } catch (error) {
        viewState.connecting = null;
        if (epoch !== viewState.connEpoch || !viewState.inited) return;
        if (handleAvailabilityError(error)) return;
        renderBanners();
        scheduleReconnect();
      }
    })();
    viewState.connecting = task;
    return task;
  }

  function openSse() {
    if (!viewState.inited || !viewState.deploymentEnabled || !ACTIVE_STATES.includes(viewState.runtimeState)) return;
    if (!viewState.user || !viewState.user.id || !viewState.dbEpoch) return;
    closeSse();
    const actor = viewState.user.id;
    const url = "/api/chat/agent/events" +
      "?after_event_id=" + encodeURIComponent(String(viewState.cursor)) +
      "&db_epoch=" + encodeURIComponent(viewState.dbEpoch) +
      "&expected_actor=" + encodeURIComponent(actor);
    const es = new EventSource(url, { withCredentials: true });
    viewState.sse = es;
    resetAgentPingWatchdog();
    es.addEventListener("ready", function () {
      if (viewState.sse !== es) return;
      viewState.reconnectAttempt = 0;
      resetAgentPingWatchdog();
    });
    es.addEventListener("ping", function () {
      if (viewState.sse !== es) return;
      resetAgentPingWatchdog();
    });
    for (const type of AGENT_EVENT_TYPES) {
      es.addEventListener(type, function (event) {
        if (viewState.sse !== es) return;
        let data = {};
        try {
          data = JSON.parse(event.data || "{}");
        } catch (error) {
          closeSse();
          scheduleReconnect();
          return;
        }
        try {
          handleAgentEvent(type, data);
          advanceCursor(data.event_id || event.lastEventId);
          resetAgentPingWatchdog();
        } catch (error) {
          closeSse();
          scheduleReconnect();
        }
      });
    }
    es.addEventListener("resync_required", function (event) {
      if (viewState.sse !== es) return;
      closeSse();
      let data = {};
      try { data = JSON.parse(event.data || "{}"); } catch (error) { data = {}; }
      handleResync(data);
    });
    const handleStateEvent = function (event) {
      if (viewState.sse !== es) return;
      let data = {};
      try { data = JSON.parse(event.data || "{}"); } catch (error) { data = {}; }
      if (data && data.event_id !== undefined && data.event_id !== null) {
        advanceCursor(data.event_id);
      }
      try {
        handleStateChanged(data);
        resetAgentPingWatchdog();
      } catch (error) {
        closeSse();
        scheduleReconnect();
      }
    };
    es.addEventListener("state.changed", handleStateEvent);
    es.addEventListener("state_changed", handleStateEvent);
    es.addEventListener("auth_expired", function () {
      if (viewState.sse !== es) return;
      closeSse();
      clearReconnectTimer();
      void handleAuthExpired();
    });
    es.onerror = function () {
      if (viewState.sse !== es) return;
      closeSse();
      scheduleReconnect();
    };
  }

  function applyConversationEventState(conversationId, data, overrides) {
    const source = data || {};
    const patch = {};
    let hasVersion = false;
    if (Object.prototype.hasOwnProperty.call(source, "conversation_version")) {
      const value = Number(source.conversation_version);
      if (Number.isFinite(value)) {
        patch.version = value;
        hasVersion = true;
      }
    } else if (Object.prototype.hasOwnProperty.call(source, "version")) {
      const value = Number(source.version);
      if (Number.isFinite(value)) {
        patch.version = value;
        hasVersion = true;
      }
    }
    if (Object.prototype.hasOwnProperty.call(source, "waiting_since")) {
      patch.waiting_since = source.waiting_since;
    }
    if (Object.prototype.hasOwnProperty.call(source, "assigned_agent_id")) {
      patch.assigned_agent_id = source.assigned_agent_id;
    }
    if (Object.prototype.hasOwnProperty.call(source, "assigned_agent_username")) {
      patch.assigned_agent_username = source.assigned_agent_username;
    }
    if (Object.prototype.hasOwnProperty.call(source, "unread_count")) {
      const unreadValue = Number(source.unread_count);
      if (Number.isFinite(unreadValue)) patch.unread_count = unreadValue;
    }
    if (Object.prototype.hasOwnProperty.call(source, "status") && typeof source.status === "string") {
      patch.status = source.status;
    }
    if (Object.prototype.hasOwnProperty.call(source, "last_public_seq")) {
      patch.last_public_seq = Number(source.last_public_seq) || 0;
    }
    if (Object.prototype.hasOwnProperty.call(source, "last_message_seq")) {
      patch.last_message_seq = Number(source.last_message_seq) || 0;
    }
    if (Object.prototype.hasOwnProperty.call(source, "public_state_version")) {
      const value = Number(source.public_state_version);
      if (Number.isFinite(value)) patch.public_state_version = value;
    }
    if (Object.prototype.hasOwnProperty.call(source, "closed_at")) {
      patch.closed_at = source.closed_at;
    }
    if (typeof source.identity_level === "string") {
      patch.identity_level = source.identity_level;
    }
    if (Object.prototype.hasOwnProperty.call(source, "verified_subject_hash")) {
      patch.verified_subject_hash = source.verified_subject_hash;
    }
    if (Object.prototype.hasOwnProperty.call(source, "customer_id")) {
      patch.customer_id = source.customer_id;
    }
    if (Object.prototype.hasOwnProperty.call(source, "external_reference")) {
      patch.external_reference = source.external_reference;
    }
    if (overrides) {
      Object.assign(patch, overrides);
      if (Object.prototype.hasOwnProperty.call(overrides, "version")) hasVersion = true;
    }
    const item = conversationId ? viewState.items.get(conversationId) : null;
    if (item) Object.assign(item, patch);
    if (conversationId && viewState.conversation &&
        viewState.conversation.id === conversationId &&
        viewState.selectedId === conversationId) {
      Object.assign(viewState.conversation, patch);
    }
    return hasVersion;
  }

  function cloneEventData(data) {
    const copy = Object.assign({}, data || {});
    if (copy.message && typeof copy.message === "object") {
      copy.message = Object.assign({}, copy.message);
    }
    return copy;
  }

  function bufferPendingDetailEvent(type, data, conversationId) {
    if (!viewState.loadingDetail || !conversationId ||
        conversationId !== viewState.selectedId) return false;
    viewState.pendingDetailEvents.push({
      type: type,
      data: cloneEventData(data)
    });
    return true;
  }

  function isConversationRendered(conversationId) {
    return Boolean(
      conversationId &&
      viewState.selectedId === conversationId &&
      !viewState.loadingDetail &&
      viewState.conversation &&
      viewState.conversation.id === conversationId
    );
  }

  function applyMessagePreviewToItem(item, message) {
    if (!item || !message) return;
    const visibility = message.visibility || item.last_message_visibility || "public";
    const body = typeof message.body === "string" ? message.body : "";
    item.last_message_preview = body || item.last_message_preview || "";
    item.last_message_visibility = visibility;
    if (visibility !== "internal") {
      item.last_public_preview = body || item.last_public_preview || "";
    }
    const seq = messageSequence(message);
    if (Number.isFinite(seq)) {
      item.last_message_seq = Math.max(Number(item.last_message_seq) || 0, seq);
    }
    const publicSeq = Number(message.public_seq);
    if (visibility !== "internal" && Number.isFinite(publicSeq) && publicSeq > 0) {
      item.last_public_seq = Math.max(Number(item.last_public_seq) || 0, publicSeq);
    }
  }

  function handleAgentEvent(type, data) {
    if (!data || typeof data !== "object") return;
    const message = data.message && typeof data.message === "object" ? data.message : null;
    const conversationId = data.conversation_id || (message && message.conversation_id) || null;
    const selected = Boolean(conversationId && viewState.selectedId === conversationId);
    const rendered = isConversationRendered(conversationId);
    const buffered = bufferPendingDetailEvent(type, data, conversationId);
    let item = conversationId ? viewState.items.get(conversationId) : null;
    let hasVersion = false;
    let needsListRefresh = false;

    if (type === "conversation.created") {
      if (data.conversation && data.conversation.id) {
        upsertConversation(data.conversation);
        item = viewState.items.get(data.conversation.id) || null;
      } else if (conversationId) {
        needsListRefresh = true;
      }
      renderList();
      void refreshCounts();
      if (needsListRefresh && !buffered) {
        void loadView(viewState.view, { silent: true });
      }
      return;
    }

    if (conversationId) {
      const overrides = {};
      if (type === "conversation.assigned") {
        overrides.assigned_agent_id =
          data.agent_id !== undefined ? data.agent_id : data.assigned_agent_id;
        overrides.assigned_agent_username =
          data.agent_username !== undefined ? data.agent_username : null;
      } else if (type === "conversation.released") {
        overrides.assigned_agent_id = null;
        overrides.assigned_agent_username = null;
      } else if (type === "conversation.status_changed") {
        if (typeof data.status === "string") overrides.status = data.status;
        if (Object.prototype.hasOwnProperty.call(data, "closed_at")) {
          overrides.closed_at = data.closed_at;
        }
      }
      hasVersion = applyConversationEventState(conversationId, data, overrides);
      item = viewState.items.get(conversationId) || null;
      if (type === "message.created" && message) {
        if (item) {
          applyMessagePreviewToItem(item, message);
        } else {
          needsListRefresh = true;
        }
        if (rendered && viewState.conversation &&
            viewState.conversation.id === conversationId) {
          applyMessagePreviewToItem(viewState.conversation, message);
        }
      }
    }

    if (type === "message.created") {
      if (!message || !conversationId) return;
      const visibility = message.visibility || data.visibility || "public";
      const visitorPublic = message.sender_type === "visitor" && visibility === "public";
      if (visitorPublic && !rendered) {
        // Unconditional list/unread/alert update: never lost when a detail
        // request is pending, switches conversations, fails or is aborted.
        if (item) {
          if (item.status !== "closed") {
            item.unread_count = (Number(item.unread_count) || 0) + 1;
            viewState.counts.unread = (Number(viewState.counts.unread) || 0) + 1;
            renderUnreadBadge();
          }
        } else {
          viewState.counts.unread = (Number(viewState.counts.unread) || 0) + 1;
          renderUnreadBadge();
        }
        notifyIncoming(message);
      }
      if (rendered) {
        if (message.truncated) {
          void refreshConversationDetail(conversationId);
        } else {
          const added = addMessage(message);
          if (added) renderMessages();
        }
        if (viewState.conversation) {
          viewState.conversation.last_message_seq = Math.max(
            Number(viewState.conversation.last_message_seq) || 0,
            Number(message.seq) || 0
          );
          viewState.conversation.last_message_preview = message.body || "";
          viewState.conversation.last_message_visibility = visibility;
          if (visibility !== "internal") {
            viewState.conversation.last_public_preview = message.body || "";
          }
        }
        if (visitorPublic) {
          if (canMarkConversationRead(conversationId)) {
            void markConversationRead();
          } else {
            if (viewState.conversation) {
              viewState.conversation.unread_count =
                (Number(viewState.conversation.unread_count) || 0) + 1;
            }
            if (item) {
              item.unread_count = (Number(item.unread_count) || 0) + 1;
            }
            viewState.counts.unread = (Number(viewState.counts.unread) || 0) + 1;
            renderUnreadBadge();
          }
        }
        renderConversation();
        renderList();
        if (!hasVersion) {
          void refreshConversationDetail(conversationId);
        }
        return;
      }
      renderList();
      if (buffered) return;
      if (needsListRefresh || (!selected && !hasVersion)) {
        void loadView(viewState.view, { silent: true });
      }
      return;
    }

    if (type === "conversation.assigned" ||
        type === "conversation.released" ||
        type === "conversation.status_changed") {
      if (conversationId && !item) {
        needsListRefresh = true;
      }
      if (rendered) {
        renderConversation();
      }
      renderList();
      updateActionButtons();
      if (buffered) return;
      void loadView(viewState.view, { silent: true });
      if (!hasVersion && selected && !viewState.loadingDetail) {
        void refreshConversationDetail(conversationId);
      }
      return;
    }

    if (type === "message.updated" || type === "read.updated" || type === "identity.updated") {
      if (conversationId) {
        if (rendered) renderConversation();
        renderList();
      }
      if (buffered) return;
      if (type === "identity.updated" && conversationId &&
          typeof data.identity_level === "string" && hasVersion &&
          (item || rendered)) {
        return;
      }
      void refreshViewAndDetail();
    }
  }

  function notifyIncoming(message) {
    if (!viewState.soundEnabled && !viewState.notifyEnabled) return;
    const now = Date.now();
    if (now - viewState.lastAlertAt < ALERT_THROTTLE_MS) return;
    viewState.lastAlertAt = now;
    if (viewState.soundEnabled) playAlertTone();
    if (viewState.notifyEnabled && typeof Notification !== "undefined" && Notification.permission === "granted") {
      try {
        const preview = String(message.body || "").slice(0, 120);
        new Notification("IKARAO 在线聊天新消息", { body: preview });
      } catch (error) { /* ignore */ }
    }
  }

  function playAlertTone() {
    try {
      const AudioContextCtor = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextCtor) return;
      const context = new AudioContextCtor();
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = 660;
      gain.gain.value = 0.08;
      oscillator.connect(gain);
      gain.connect(context.destination);
      oscillator.start();
      oscillator.stop(context.currentTime + 0.15);
    } catch (error) { /* ignore */ }
  }

  function handleResync(data) {
    const mode = data && data.mode === "cursor_catchup" ? "cursor_catchup" : "full_bootstrap";
    if (data && data.db_epoch) viewState.dbEpoch = data.db_epoch;
    if (mode === "cursor_catchup") {
      scheduleReconnect(0);
      return;
    }
    /* full_bootstrap: clear local timeline/list state and bootstrap again. */
    closeSse();
    clearReconnectTimer();
    abortDetailRequest();
    viewState.conversationEpoch += 1;
    viewState.loadingDetail = false;
    viewState.bootstrapped = false;
    viewState.snapshotEventId = 0;
    viewState.cursor = 0;
    viewState.dbEpoch = "";
    viewState.items = new Map();
    viewState.order = [];
    viewState.selectedId = null;
    resetConversationState();
    renderList();
    void connect();
  }

  function handleStateChanged(data) {
    const rawMode = data && (typeof data.state === "string" ? data.state
      : (typeof data.mode === "string" ? data.mode : ""));
    const mode = rawMode || "disabled";
    const wasActive = ACTIVE_STATES.includes(viewState.runtimeState);
    const becomingActive = ACTIVE_STATES.includes(mode);
    updateSummary(Object.assign({}, viewState.summary || {}, {
      enabled: becomingActive,
      state: mode,
      reason: data && data.reason ? data.reason : "",
      deployment_enabled: viewState.deploymentEnabled
    }));
    if (becomingActive) {
      clearRecoveryTimer();
      if (wasActive) {
        /* online <-> offline_message stays on the same SSE connection. */
        renderBanners();
        renderConversation();
        updateActionButtons();
        return;
      }
      /* Recovery from disabled/degraded: never replay the old cursor. */
      closeSse();
      clearReconnectTimer();
      abortDetailRequest();
      viewState.bootstrapped = false;
      viewState.connecting = null;
      viewState.snapshotEventId = 0;
      viewState.cursor = 0;
      viewState.dbEpoch = "";
      renderBanners();
      renderList();
      if (viewState.inited && viewState.deploymentEnabled) void connect();
      return;
    }
    closeSse();
    clearReconnectTimer();
    abortDetailRequest();
    viewState.bootstrapped = false;
    viewState.connecting = null;
    viewState.snapshotEventId = 0;
    viewState.cursor = 0;
    viewState.dbEpoch = "";
    renderBanners();
    renderList();
    renderUnreadBadge();
    startRecoveryPolling();
  }

  async function handleAuthExpired() {
    closeSse();
    clearReconnectTimer();
    const accountEpoch = viewState.accountEpoch;
    try {
      const data = await chatApi(
        "/api/chat/agent/status?expected_actor=" + encodeURIComponent(expectedActorId()),
        "GET"
      );
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch) return;
      if (data && data.state) {
        updateSummary(Object.assign({}, viewState.summary || {}, data, {
          deployment_enabled: viewState.deploymentEnabled
        }));
      }
      if (data && data.counts) applyCounts(data.counts);
      renderBanners();
      if (ACTIVE_STATES.includes(viewState.runtimeState)) {
        if (!viewState.bootstrapped) await connect();
        else openSse();
      } else {
        viewState.bootstrapped = false;
        viewState.connecting = null;
        viewState.snapshotEventId = 0;
        viewState.cursor = 0;
        viewState.dbEpoch = "";
        renderList();
        startRecoveryPolling();
      }
    } catch (error) {
      if (handleAvailabilityError(error)) return;
      scheduleReconnect();
    }
  }

  function scheduleReconnect(delayOverride) {
    if (!viewState.inited || !viewState.deploymentEnabled) return;
    if (!ACTIVE_STATES.includes(viewState.runtimeState)) return;
    if (viewState.reconnectTimer) return;
    const delay = typeof delayOverride === "number"
      ? delayOverride
      : Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * Math.pow(2, Math.min(viewState.reconnectAttempt, 5)));
    viewState.reconnectAttempt += 1;
    viewState.reconnectTimer = setTimeout(function () {
      viewState.reconnectTimer = null;
      void reconnectWithStatusProbe();
    }, delay);
  }

  async function reconnectWithStatusProbe() {
    if (!viewState.inited || !viewState.deploymentEnabled) return;
    if (!ACTIVE_STATES.includes(viewState.runtimeState)) return;
    const actor = expectedActorId();
    if (!actor) return;
    const accountEpoch = viewState.accountEpoch;
    try {
      const status = await chatApi(
        "/api/chat/agent/status?expected_actor=" + encodeURIComponent(actor),
        "GET"
      );
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch) return;
      if (status && status.state) {
        updateSummary(Object.assign({}, viewState.summary || {}, status, {
          deployment_enabled: viewState.deploymentEnabled
        }));
      }
      if (status && status.counts) applyCounts(status.counts);
      renderBanners();
      if (!ACTIVE_STATES.includes(viewState.runtimeState)) {
        closeSse();
        clearReconnectTimer();
        abortDetailRequest();
        viewState.bootstrapped = false;
        viewState.connecting = null;
        viewState.snapshotEventId = 0;
        viewState.cursor = 0;
        viewState.dbEpoch = "";
        renderList();
        startRecoveryPolling();
        return;
      }
      if (!viewState.bootstrapped) {
        viewState.connecting = null;
        await connect();
      } else {
        viewState.reconnectAttempt = 0;
        openSse();
      }
    } catch (error) {
      if (handleAvailabilityError(error)) return;
      scheduleReconnect();
    }
  }

  async function recheckStatus() {
    if (!viewState.inited) return;
    const accountEpoch = viewState.accountEpoch;
    clearRecoveryTimer();
    try {
      let summary;
      try {
        summary = await chatApi("/review/online-chat/status", "GET");
      } catch (inner) {
        if (inner && inner.status === 404) {
          const fallback = await chatApi("/review/status", "GET");
          summary = fallback && fallback.online_chat ? fallback.online_chat : null;
        } else {
          throw inner;
        }
      }
      if (!viewState.inited || !summary || viewState.accountEpoch !== accountEpoch) return;
      updateSummary(summary);
      renderBanners();
      updateEntryVisibility();
      if (viewState.deploymentEnabled && ACTIVE_STATES.includes(viewState.runtimeState)) {
        clearRecoveryTimer();
        if (!viewState.bootstrapped) {
          viewState.connecting = null;
          await connect();
        } else if (!viewState.sse) {
          openSse();
        }
      } else {
        closeSse();
        clearReconnectTimer();
        abortDetailRequest();
        viewState.bootstrapped = false;
        viewState.connecting = null;
        viewState.snapshotEventId = 0;
        viewState.cursor = 0;
        viewState.dbEpoch = "";
        renderList();
        renderUnreadBadge();
        startRecoveryPolling();
      }
    } catch (error) {
      if (handleAuthFailure(error)) return;
      renderBanners();
      startRecoveryPolling();
    }
  }

  async function refreshCounts() {
    if (!viewState.inited || !viewState.enabled) return;
    const accountEpoch = viewState.accountEpoch;
    try {
      const status = await chatApi(
        "/api/chat/agent/status?expected_actor=" + encodeURIComponent(expectedActorId()),
        "GET"
      );
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch) return;
      if (status && status.counts) applyCounts(status.counts);
    } catch (error) {
      /* Counts refresh is best-effort; reconnect handles auth/state errors. */
    }
  }

  async function refreshViewAndDetail() {
    if (!viewState.inited || !viewState.enabled) return;
    await loadView(viewState.view, { silent: true });
    if (viewState.selectedId && viewState.conversation &&
        viewState.conversation.id === viewState.selectedId) {
      await refreshConversationDetail(viewState.selectedId);
    }
  }

  async function loadView(view, options = {}) {
    if (!viewState.inited) return;
    if (LIST_VIEWS.includes(view)) viewState.view = view;
    renderViewTabs();
    if (!viewState.enabled) return;
    const actor = expectedActorId();
    if (!actor) return;
    const epoch = viewState.connEpoch;
    const accountEpoch = viewState.accountEpoch;
    const viewName = viewState.view;
    if (options.append !== true) {
      viewState.loadingMore = false;
      viewState.nextCursor = null;
    }
    try {
      const data = await chatApi(
        "/api/chat/agent/conversations?view=" + encodeURIComponent(viewName) +
        "&limit=50&expected_actor=" + encodeURIComponent(actor) +
        (options.cursor ? "&cursor=" + encodeURIComponent(options.cursor) : ""),
        "GET"
      );
      if (epoch !== viewState.connEpoch || !viewState.inited ||
          accountEpoch !== viewState.accountEpoch || viewState.view !== viewName) return;
      if (options.append === true) appendItems(data.items || []);
      else setItems(data.items || []);
      viewState.nextCursor = data.next_cursor || null;
      renderList();
      if (data.db_epoch && !viewState.dbEpoch) viewState.dbEpoch = data.db_epoch;
      if (options.silent !== true) setText("chat-status-line", "");
      void refreshCounts();
    } catch (error) {
      if (handleAvailabilityError(error)) return;
      setText("chat-status-line", (error && error.message) || "会话列表读取失败");
    }
  }

  async function selectConversation(conversationId, options = {}) {
    if (!viewState.inited || !conversationId) return;
    const accountId = currentAccountId();
    if (!accountId) return;
    const accountEpoch = viewState.accountEpoch;
    saveEditorDraftFor(accountId, viewState.selectedId, viewState.editorVisibility || selectedVisibility());
    clearPendingAttachments();
    abortDetailRequest();
    const controller = new AbortController();
    viewState.detailController = controller;
    viewState.conversationEpoch += 1;
    const detailEpoch = viewState.conversationEpoch;
    viewState.selectedId = conversationId;
    viewState.conversation = null;
    viewState.messages = new Map();
    viewState.messageOrder = [];
    viewState.assignment = null;
    resetPendingDetailEvents();
    viewState.detailBaseSeq = 1;
    viewState.agentLastReadSeq = 0;
    viewState.hasUnloadedUnread = false;
    viewState.loadingDetail = true;
    viewState.hasEarlierMessages = false;
    viewState.loadingEarlier = false;
    clearTransferForm();
    restoreEditorDraftFor(conversationId);
    renderList();
    renderConversation();
    renderMessages();
    updateActionButtons();
    try {
      const data = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversationId) +
        "?expected_actor=" + encodeURIComponent(expectedActorId()),
        "GET",
        undefined,
        { controller: controller }
      );
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch ||
          currentAccountId() !== accountId || viewState.selectedId !== conversationId ||
          viewState.conversationEpoch !== detailEpoch || !viewState.loadingDetail) return;
      const conversation = data.conversation || null;
      if (!conversation || conversation.id !== conversationId) {
        viewState.loadingDetail = false;
        resetPendingDetailEvents();
        updateActionButtons();
        setText("chat-status-line", "会话读取失败");
        return;
      }
      const pendingEvents = viewState.pendingDetailEvents.slice();
      resetPendingDetailEvents();
      const mergedConversation = mergeConversationWithPendingEvents(
        conversation,
        pendingEvents
      );
      const mergedMessages = mergeSnapshotMessages(data.messages, pendingEvents);
      viewState.conversation = mergedConversation;
      viewState.assignment = data.assignment || null;
      viewState.loadingDetail = false;
      viewState.messages = new Map();
      viewState.messageOrder = [];
      for (const message of mergedMessages) {
        addMessage(message);
      }
      viewState.hasEarlierMessages = Boolean(data.has_more);
      let minSnapshotSeq = Infinity;
      for (const message of Array.isArray(data.messages) ? data.messages : []) {
        const seq = messageSequence(message);
        if (Number.isFinite(seq) && seq < minSnapshotSeq) minSnapshotSeq = seq;
      }
      viewState.detailBaseSeq = Number.isFinite(minSnapshotSeq) ? minSnapshotSeq : 1;
      viewState.agentLastReadSeq = Number(data.agent_last_read_seq) || 0;
      viewState.hasUnloadedUnread = data.has_unloaded_unread === true;
      upsertConversation(viewState.conversation);
      renderList();
      renderConversation();
      renderMessages();
      updateActionButtons();
      if (!options.silent) setText("chat-status-line", "");
      const pendingIncoming = pendingEvents.some(function (entry) {
        const data = (entry && entry.data) || {};
        const message = data.message || {};
        return entry && entry.type === "message.created" &&
          message.sender_type === "visitor" && message.visibility === "public";
      });
      if (viewState.conversation &&
          (Number(viewState.conversation.unread_count) > 0 || pendingIncoming) &&
          canMarkConversationRead(conversationId)) {
        void markConversationRead();
      }
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch ||
          currentAccountId() !== accountId || viewState.selectedId !== conversationId ||
          viewState.conversationEpoch !== detailEpoch || !viewState.loadingDetail) return;
      viewState.loadingDetail = false;
      resetPendingDetailEvents();
      updateActionButtons();
      if (handleAvailabilityError(error)) return;
      setText("chat-status-line", (error && error.message) || "会话读取失败");
    } finally {
      if (viewState.detailController === controller) viewState.detailController = null;
    }
  }

  async function refreshConversationDetail(conversationId, options = {}) {
    if (!viewState.inited || !viewState.enabled || !conversationId) return;
    if (viewState.selectedId !== conversationId || viewState.loadingDetail) return;
    if (!viewState.conversation || viewState.conversation.id !== conversationId) return;
    const accountId = currentAccountId();
    if (!accountId) return;
    const accountEpoch = viewState.accountEpoch;
    const detailEpoch = viewState.conversationEpoch;
    const controller = new AbortController();
    try {
      const data = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversationId) +
        "?expected_actor=" + encodeURIComponent(accountId),
        "GET",
        undefined,
        { controller: controller }
      );
      if (!viewState.inited || !viewState.enabled ||
          viewState.accountEpoch !== accountEpoch || currentAccountId() !== accountId ||
          viewState.loadingDetail || viewState.conversationEpoch !== detailEpoch ||
          viewState.selectedId !== conversationId ||
          !viewState.conversation || viewState.conversation.id !== conversationId) return;
      const incoming = data.conversation;
      if (incoming && incoming.id === conversationId) {
        const currentVersion = Number(viewState.conversation.version) || 0;
        const incomingVersion = Number(incoming.version) || 0;
        if (incomingVersion >= currentVersion) {
          const previousLastMessageSeq = Number(viewState.conversation.last_message_seq) || 0;
          const previousLastPublicSeq = Number(viewState.conversation.last_public_seq) || 0;
          Object.assign(viewState.conversation, incoming);
          viewState.conversation.last_message_seq = Math.max(
            previousLastMessageSeq,
            Number(incoming.last_message_seq) || 0
          );
          viewState.conversation.last_public_seq = Math.max(
            previousLastPublicSeq,
            Number(incoming.last_public_seq) || 0
          );
          upsertConversation(viewState.conversation);
        }
      }
      if (data.assignment !== undefined) viewState.assignment = data.assignment || null;
      for (const message of Array.isArray(data.messages) ? data.messages : []) {
        addMessage(message);
      }
      if (typeof data.has_more === "boolean") {
        viewState.hasEarlierMessages = Boolean(data.has_more) ||
          (Boolean(viewState.hasEarlierMessages) && options.preserveEarlier !== false);
      }
      if (Object.prototype.hasOwnProperty.call(data, "agent_last_read_seq")) {
        viewState.agentLastReadSeq = Number(data.agent_last_read_seq) || 0;
      }
      if (typeof data.has_unloaded_unread === "boolean") {
        viewState.hasUnloadedUnread = data.has_unloaded_unread;
      }
      renderList();
      renderConversation();
      renderMessages();
      updateActionButtons();
      if (viewState.conversation && Number(viewState.conversation.unread_count) > 0 &&
          canMarkConversationRead(conversationId)) {
        void markConversationRead();
      }
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch ||
          currentAccountId() !== accountId || viewState.conversationEpoch !== detailEpoch) return;
      handleAvailabilityError(error);
    }
  }

  async function loadMoreConversations() {
    if (!viewState.inited || !viewState.enabled || !viewState.nextCursor || viewState.loadingMore) return;
    const cursor = viewState.nextCursor;
    viewState.loadingMore = true;
    renderList();
    try {
      await loadView(viewState.view, { silent: true, append: true, cursor: cursor });
    } finally {
      if (viewState.inited) {
        viewState.loadingMore = false;
        renderList();
      }
    }
  }

  async function loadEarlierMessages() {
    const conversation = writableConversation();
    if (!conversation || viewState.loadingEarlier || !viewState.hasEarlierMessages) return;
    let minSeq = Infinity;
    for (const id of viewState.messageOrder) {
      const message = viewState.messages.get(id);
      const seq = message ? Number(message.seq) : NaN;
      if (Number.isFinite(seq) && seq < minSeq) minSeq = seq;
    }
    if (!Number.isFinite(minSeq) || minSeq <= 1) {
      viewState.hasEarlierMessages = false;
      viewState.hasUnloadedUnread = false;
      renderMessages();
      return;
    }
    const accountId = currentAccountId();
    if (!accountId) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    viewState.loadingEarlier = true;
    renderMessages();
    try {
      const data = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) +
        "?before_seq=" + encodeURIComponent(String(minSeq)) +
        "&limit=50&expected_actor=" + encodeURIComponent(accountId),
        "GET"
      );
      if (!isConversationContextCurrent(context)) return;
      const hadUnloadedUnread = viewState.hasUnloadedUnread;
      for (const message of Array.isArray(data.messages) ? data.messages : []) {
        addMessage(message);
      }
      viewState.hasEarlierMessages = Boolean(data.has_more);
      if (Object.prototype.hasOwnProperty.call(data, "agent_last_read_seq")) {
        viewState.agentLastReadSeq = Number(data.agent_last_read_seq) || 0;
      }
      if (typeof data.has_unloaded_unread === "boolean") {
        viewState.hasUnloadedUnread = data.has_unloaded_unread;
      }
      let minSeqNow = Infinity;
      for (const id of viewState.messageOrder) {
        const seq = messageSequence(viewState.messages.get(id));
        if (Number.isFinite(seq) && seq < minSeqNow) minSeqNow = seq;
      }
      if (Number.isFinite(minSeqNow) &&
          minSeqNow < (Number(viewState.detailBaseSeq) || 1)) {
        viewState.detailBaseSeq = minSeqNow;
      }
      renderMessages();
      renderConversation();
      if (!viewState.hasUnloadedUnread && viewState.conversation &&
          viewState.conversation.id === conversation.id &&
          (Number(viewState.conversation.unread_count) > 0 || hadUnloadedUnread) &&
          canMarkConversationRead(conversation.id)) {
        void markConversationRead();
      }
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (!isConversationContextCurrent(context)) return;
      if (!handleAvailabilityError(error)) {
        setText("chat-status-line", (error && error.message) || "历史消息读取失败");
      }
    } finally {
      if (isConversationContextCurrent(context)) {
        viewState.loadingEarlier = false;
        renderMessages();
      }
    }
  }

  async function markConversationRead() {
    const conversation = writableConversation();
    if (!conversation || !canMarkConversationRead(conversation.id)) return;
    if (viewState.readMarkPending.has(conversation.id)) return;
    const lastSeq = computeSafeReadSeq();
    if (lastSeq <= 0) return;
    if (lastSeq <= (Number(viewState.agentLastReadSeq) || 0)) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    viewState.readMarkPending.add(conversation.id);
    try {
      const data = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/read",
        "POST",
        { last_read_seq: lastSeq }
      );
      if (!viewState.inited || viewState.accountEpoch !== context.accountEpoch ||
          currentAccountId() !== context.accountId) return;
      if (viewState.selectedId !== conversation.id) return;
      if (viewState.conversation && viewState.conversation.id === conversation.id) {
        viewState.conversation.unread_count = Number(data.unread_count) || 0;
      }
      if (data && data.last_read_seq !== undefined) {
        viewState.agentLastReadSeq = Math.max(
          Number(viewState.agentLastReadSeq) || 0,
          Number(data.last_read_seq) || 0
        );
      }
      const item = viewState.items.get(conversation.id);
      if (item) item.unread_count = Number(data.unread_count) || 0;
      renderList();
      void refreshCounts();
    } catch (error) {
      /* Read receipt failures are non-fatal. */
    } finally {
      viewState.readMarkPending.delete(conversation.id);
      if (viewState.inited && viewState.enabled &&
          viewState.selectedId === conversation.id &&
          viewState.conversation &&
          viewState.conversation.id === conversation.id &&
          canMarkConversationRead(conversation.id)) {
        const nextSeq = computeSafeReadSeq();
        if (nextSeq > lastSeq) void markConversationRead();
      }
    }
  }

  async function sendAgentMessage() {
    const conversation = writableConversation();
    const input = byId("chat-body");
    const visibilitySelect = byId("chat-visibility");
    if (!conversation || !input) return;
    const body = String(input.value || "").trim();
    const visibility = visibilitySelect && visibilitySelect.value === "internal" ? "internal" : "public";
    if (viewState.attachmentUploads.length) {
      if (visibility === selectedVisibility()) {
        setText("chat-reply-state", "请等待附件上传完成后再发送。");
      }
      return;
    }
    const attachmentIds = viewState.pendingAttachments
      .filter(function (item) { return item && item.visibility === visibility; })
      .map(function (item) { return item.id; })
      .filter(function (id) { return typeof id === "string" && id; });
    const attachmentKey = attachmentIds.slice().sort().join(",");
    if (!body && !attachmentIds.length) return;
    const sentInputVersion = viewState.editorInputVersion;
    const sentInputValue = String(input.value || "");
    const context = captureConversationContext(conversation, visibility);
    const key = context.accountId + ":" + conversation.id + ":" + visibility + ":" + body + ":" + attachmentKey;
    let pending = viewState.pendingSends.get(key);
    if (!pending) {
      pending = {
        client_msg_id: randomId(),
        body: body,
        visibility: visibility,
        conversationId: conversation.id,
        attachment_ids: attachmentIds.slice()
      };
      viewState.pendingSends.set(key, pending);
    }
    const expectedVersion = Number(conversation.version) || 0;
    setDisabled("chat-send", true);
    setText("chat-reply-state", "正在发送…");
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/messages",
        "POST",
        {
          client_msg_id: pending.client_msg_id,
          body: body,
          visibility: visibility,
          expected_version: expectedVersion,
          attachment_ids: Array.isArray(pending.attachment_ids) ? pending.attachment_ids : []
        }
      );
      viewState.pendingSends.delete(key);
      const draftKeyForSend = draftKey(context.accountId, context.conversationId, visibility);
      if (result && result.duplicate !== true) {
        const savedDraft = viewState.drafts.get(draftKeyForSend);
        if (savedDraft !== undefined && savedDraft.trim() === body) {
          deleteEditorDraftFor(context.accountId, context.conversationId, visibility);
        }
      }
      if (!isConversationContextCurrent(context)) return;
      const sentIds = new Set(Array.isArray(pending.attachment_ids) ? pending.attachment_ids : []);
      if (sentIds.size) {
        viewState.pendingAttachments = viewState.pendingAttachments.filter(function (item) {
          return !sentIds.has(item.id);
        });
        viewState.attachmentStatusText = "";
        renderAttachmentControls();
      }
      const currentConversation = viewState.conversation;
      currentConversation.version = Math.max(
        Number(currentConversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      if (result.assignment) viewState.assignment = result.assignment;
      if (result.message) {
        addMessage(result.message);
        currentConversation.last_message_seq = Math.max(
          Number(currentConversation.last_message_seq) || 0,
          Number(result.message.seq) || 0
        );
        if (result.message.visibility === "public") {
          currentConversation.last_public_seq = Math.max(
            Number(currentConversation.last_public_seq) || 0,
            Number(result.message.public_seq) || 0
          );
          currentConversation.waiting_since = null;
        }
        currentConversation.last_message_preview = result.message.body || "";
        currentConversation.last_message_visibility = result.message.visibility || "public";
      }
      if (result.duplicate !== true && visibility === selectedVisibility() &&
          viewState.editorInputVersion === sentInputVersion &&
          String(input.value || "") === sentInputValue) {
        input.value = "";
      }
      renderMessages();
      renderConversation();
      renderList();
      if (visibility === selectedVisibility()) {
        setText("chat-reply-state", visibility === "internal" ? "内部备注已保存。" : "公开回复已发送给访客。");
      }
      void refreshViewAndDetail();
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (error && error.status === 409) {
        viewState.pendingSends.delete(key);
      }
      if (viewState.accountEpoch === context.accountEpoch) {
        if (handleAvailabilityError(error)) return;
      }
      if (!isConversationContextCurrent(context)) return;
      if (handleAvailabilityError(error)) return;
      if (visibility === selectedVisibility()) {
        const isNetwork = !error || !error.status;
        setText("chat-reply-state", isNetwork
          ? "发送失败，请重试（会复用同一 client_msg_id）。"
          : ((error && error.message) || "发送失败"));
      }
      if (error && error.status === 409) {
        void refreshConversationDetail(conversation.id);
      }
    } finally {
      if (viewState.inited) updateActionButtons();
    }
  }

  function handleWriteFailure(error, context, conversation, label) {
    if (error && error.name === "AbortError") return;
    if (viewState.accountEpoch === context.accountEpoch && handleAvailabilityError(error)) return;
    if (!isConversationContextCurrent(context)) return;
    setText("chat-status-line", (error && error.message) || label);
    if (error && error.status === 409) {
      void refreshConversationDetail(conversation.id);
    }
  }

  async function reloadAfterAction() {
    void refreshViewAndDetail();
    void refreshCounts();
  }

  async function claimSelected() {
    const conversation = writableConversation();
    if (!conversation) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/claim",
        "POST",
        { expected_version: Number(conversation.version) || 0 }
      );
      if (!isConversationContextCurrent(context)) return;
      viewState.conversation.version = Math.max(
        Number(viewState.conversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      if (result.assignment) viewState.assignment = result.assignment;
      setText("chat-status-line", "已认领会话。");
      await reloadAfterAction();
    } catch (error) {
      handleWriteFailure(error, context, conversation, "认领失败");
    }
  }

  async function loadColleagues() {
    const accountEpoch = viewState.accountEpoch;
    try {
      const data = await chatApi("/review/online-chat/colleagues", "GET");
      if (!viewState.inited || viewState.accountEpoch !== accountEpoch) return;
      viewState.colleagues = Array.isArray(data.colleagues) ? data.colleagues : [];
      const select = byId("chat-colleague-select");
      if (!select) return;
      const previous = select.value;
      select.replaceChildren();
      select.add(new Option("选择同事", ""));
      for (const colleague of viewState.colleagues) {
        if (!colleague || !colleague.id) continue;
        select.add(new Option(colleague.name || colleague.username || colleague.id, colleague.id));
      }
      if (Array.from(select.options).some(function (option) { return option.value === previous; })) {
        select.value = previous;
      }
    } catch (error) {
      /* Colleagues are optional until transfer is used. */
    }
  }

  async function transferSelected() {
    const initialConversation = writableConversation();
    if (!initialConversation) return;
    const initialContext = captureConversationContext(initialConversation, viewState.editorVisibility);
    const select = byId("chat-colleague-select");
    if (!viewState.colleagues.length) await loadColleagues();
    if (!isConversationContextCurrent(initialContext)) return;
    const conversation = writableConversation();
    if (!conversation) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    const target = select ? select.value : "";
    if (!target) {
      setText("chat-status-line", "请选择转交同事。");
      return;
    }
    const reasonInput = byId("chat-transfer-reason");
    const reason = reasonInput ? String(reasonInput.value || "").trim() : "";
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/transfer",
        "POST",
        {
          to_agent_id: target,
          expected_version: Number(conversation.version) || 0,
          reason: reason
        }
      );
      if (!isConversationContextCurrent(context)) return;
      viewState.conversation.version = Math.max(
        Number(viewState.conversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      if (result.assignment) viewState.assignment = result.assignment;
      setText("chat-status-line", "会话已转交。");
      await reloadAfterAction();
    } catch (error) {
      handleWriteFailure(error, context, conversation, "转交失败");
    }
  }

  async function releaseSelected() {
    const conversation = writableConversation();
    if (!conversation) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/release",
        "POST",
        { expected_version: Number(conversation.version) || 0 }
      );
      if (!isConversationContextCurrent(context)) return;
      viewState.conversation.version = Math.max(
        Number(viewState.conversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      viewState.conversation.assigned_agent_id = null;
      viewState.conversation.assigned_agent_username = null;
      setText("chat-status-line", "已释放会话。");
      await reloadAfterAction();
    } catch (error) {
      handleWriteFailure(error, context, conversation, "释放失败");
    }
  }

  async function closeSelected() {
    const conversation = writableConversation();
    if (!conversation) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/status",
        "POST",
        { status: "closed", expected_version: Number(conversation.version) || 0 }
      );
      if (!isConversationContextCurrent(context)) return;
      viewState.conversation.version = Math.max(
        Number(viewState.conversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      viewState.conversation.status = "closed";
      viewState.conversation.waiting_since = null;
      if (result.public_state_version) viewState.conversation.public_state_version = result.public_state_version;
      setText("chat-status-line", "会话已关闭。");
      renderConversation();
      await reloadAfterAction();
    } catch (error) {
      handleWriteFailure(error, context, conversation, "关闭失败");
    }
  }

  async function reopenSelected() {
    const conversation = writableConversation();
    if (!conversation) return;
    const context = captureConversationContext(conversation, viewState.editorVisibility);
    try {
      const result = await chatApi(
        "/api/chat/agent/conversations/" + encodeURIComponent(conversation.id) + "/reopen",
        "POST",
        { expected_version: Number(conversation.version) || 0 }
      );
      if (!isConversationContextCurrent(context)) return;
      viewState.conversation.version = Math.max(
        Number(viewState.conversation.version) || 0,
        Number(result.conversation_version) || 0
      );
      viewState.conversation.status = "open";
      if (result.public_state_version) viewState.conversation.public_state_version = result.public_state_version;
      setText("chat-status-line", "会话已重新打开。");
      renderConversation();
      await reloadAfterAction();
    } catch (error) {
      handleWriteFailure(error, context, conversation, "重新打开失败");
    }
  }

  function open() {
    if (!viewState.inited) return;
    renderBanners();
    renderViewTabs();
    if (viewState.deploymentEnabled && ACTIVE_STATES.includes(viewState.runtimeState)) {
      if (!viewState.bootstrapped && !viewState.connecting) void connect();
      else if (viewState.bootstrapped && !viewState.sse) openSse();
      if (!viewState.colleagues.length) void loadColleagues();
    } else if (viewState.deploymentEnabled) {
      void recheckStatus();
    }
  }

  window.workbenchOnlineChat = {
    init: init,
    close: close,
    open: open,
    recheck: recheckStatus,
    refresh: function () { return loadView(viewState.view); }
  };
})();
