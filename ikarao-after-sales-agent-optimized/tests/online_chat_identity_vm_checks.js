'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const WIDGET_SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'app', 'static', 'chat-widget.js'),
  'utf8'
);
const WORKBENCH_SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'app', 'static', 'workbench_online_chat.js'),
  'utf8'
);

function assert(condition, message) {
  if (!condition) throw new Error(message || 'assertion failed');
}

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    async json() { return body; }
  };
}

function deferredResponse() {
  let resolve;
  const promise = new Promise(function (r) { resolve = r; });
  return {
    promise: promise,
    resolve: function (status, body) { resolve(jsonResponse(status, body)); }
  };
}

async function flush(rounds = 6) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
    await new Promise(function (resolve) { setImmediate(resolve); });
  }
}

async function waitFor(predicate, label, timeoutMs = 2000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    if (predicate()) return;
    await flush(2);
    await new Promise(function (resolve) { setTimeout(resolve, 2); });
  }
  throw new Error('timeout waiting for ' + (label || 'condition'));
}

function genericDomNode(tag) {
  return {
    tagName: String(tag || 'div').toUpperCase(),
    id: '',
    className: '',
    hidden: false,
    disabled: false,
    value: '',
    textContent: '',
    href: '',
    style: {},
    children: [],
    attributes: {},
    _listeners: {},
    setAttribute(key, value) { this.attributes[key] = String(value); },
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(this.attributes, key)
        ? this.attributes[key]
        : null;
    },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    addEventListener(type, fn) {
      (this._listeners[type] = this._listeners[type] || []).push(fn);
    },
    attachShadow() { return genericDomNode('shadow'); }
  };
}

function makeWidgetEnv(options) {
  const eventSources = [];
  const fetchCalls = [];
  const state = { handler: null };
  const storage = new Map();
  class FakeEventSource {
    constructor(url, opts) {
      this.url = String(url);
      this.opts = opts || {};
      this.listeners = {};
      this.closed = false;
      this.onerror = null;
      eventSources.push(this);
    }
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    }
    close() { this.closed = true; }
  }
  const scriptSpec = {
    src: 'https://chat.test/widget/ikarao-chat.js',
    dataset: {
      chatBase: 'https://chat.test',
      shopifyTokenEndpoint: options.tokenEndpoint || ''
    }
  };
  const document = {
    readyState: 'complete',
    currentScript: scriptSpec,
    hidden: false,
    visibilityState: 'visible',
    body: genericDomNode('body'),
    documentElement: genericDomNode('html'),
    createElement(tag) { return genericDomNode(tag); },
    addEventListener() {},
    dispatchEvent() {}
  };
  const context = {
    console,
    document,
    location: { href: 'https://shop.example.com/products/item' },
    URL,
    AbortController,
    EventSource: FakeEventSource,
    fetch(url, init) {
      const record = {
        url: String(url),
        method: String((init && init.method) || 'GET').toUpperCase(),
        init: init || {},
        headers: (init && init.headers) || {},
        body: init && typeof init.body === 'string' ? init.body : undefined,
        signal: init && init.signal ? init.signal : null
      };
      fetchCalls.push(record);
      const handler = state.handler;
      if (!handler) return Promise.resolve(jsonResponse(500, {}));
      return Promise.resolve().then(function () { return handler(record); });
    },
    setTimeout,
    clearTimeout,
    crypto: { randomUUID() { return 'cm-' + Math.random().toString(16).slice(2); } }
  };
  context.window = context;
  context.globalThis = context;
  context.self = context;
  context.sessionStorage = {
    getItem(key) { return storage.has(key) ? storage.get(key) : null; },
    setItem(key, value) { storage.set(key, String(value)); },
    removeItem(key) { storage.delete(key); }
  };
  vm.createContext(context);
  vm.runInContext(WIDGET_SOURCE, context, { filename: 'chat-widget.js' });
  return { context, eventSources, fetchCalls, state, document, scriptSpec };
}

function widgetHandler(env, options) {
  let sessionReady = false;
  return function (call) {
    const url = call.url;
    if (url.endsWith('/api/chat/visitor/status')) {
      return jsonResponse(200, {
        state: 'online',
        enabled: true,
        deployment_enabled: true,
        support_email: 'support@ikarao.com',
        identity_verification_enabled: true,
        shopify_identity_enabled: true
      });
    }
    if (url.endsWith('/api/chat/visitor/session') && call.method === 'GET') {
      if (!sessionReady) return jsonResponse(401, { code: 'SESSION_INVALID' });
      return jsonResponse(200, {
        csrf_token: 'csrf-2',
        active_conversation_id: 'c1',
        db_epoch: 'epoch-1',
        identity_level: 'verified_shopify_customer',
        expires_at: 2000000000,
        state: 'online'
      });
    }
    if (url.endsWith('/api/chat/visitor/session') && call.method === 'POST') {
      sessionReady = true;
      return jsonResponse(200, {
        csrf_token: 'csrf-1',
        active_conversation_id: null,
        db_epoch: 'epoch-1',
        identity_level: 'anonymous',
        expires_at: 2000000000,
        state: 'online'
      });
    }
    if (url.endsWith('/api/chat/visitor/conversations') && call.method === 'POST') {
      return jsonResponse(200, {
        conversation: { id: 'c1', status: 'open', identity_level: 'anonymous', public_state_version: 1 },
        created: true,
        replayed: false,
        db_epoch: 'epoch-1'
      });
    }
    if (url === '/apps/ikarao/chat-token') {
      if (options.tokenStatus === 204) return jsonResponse(204, null);
      if (options.tokenStatus === 401) return jsonResponse(401, {});
      return jsonResponse(200, { assertion_token: 'assertion-abc' });
    }
    if (url.endsWith('/api/chat/visitor/identity/shopify/verify')) {
      if (options.verifyFail) return jsonResponse(403, { code: 'IDENTITY_VERIFICATION_FAILED' });
      return jsonResponse(200, {
        identity_level: 'verified_shopify_customer',
        csrf_token: 'csrf-2',
        expires_at: 2000000000,
        rotated: true,
        public_state_version: 2
      });
    }
    if (url.includes('/api/chat/visitor/conversations/c1') && call.method === 'GET') {
      return jsonResponse(200, {
        db_epoch: 'epoch-1',
        snapshot_public_seq: 0,
        public_state_version: 2,
        conversation: {
          id: 'c1',
          status: 'open',
          identity_level: sessionReady ? 'verified_shopify_customer' : 'anonymous',
          public_state_version: 2,
          public_updated_at: 1700000000000
        },
        messages: [],
        has_more: false
      });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + url });
  };
}

async function bootedWidget(tokenEndpoint, handlerOptions) {
  const env = makeWidgetEnv({ tokenEndpoint: tokenEndpoint });
  env.state.handler = widgetHandler(env, handlerOptions || {});
  const widget = env.context.__ikaraoChatWidgetInstance;
  assert(widget, 'autoBoot did not create widget');
  await waitFor(function () { return widget.state === 'online'; }, 'widget online');
  env.document.currentScript = null;
  return { env, widget };
}

function maybeVerifyCalls(fetchCalls) {
  return fetchCalls.filter(function (call) {
    return call.url.includes('/api/chat/visitor/identity/shopify/verify');
  });
}

async function scenarioWidgetSuccess() {
  const { env, widget } = await bootedWidget('/apps/ikarao/chat-token', {});
  assert(widget.shopifyTokenEndpoint === '/apps/ikarao/chat-token',
    'same-origin token endpoint was not captured');
  await widget.openPanel();
  const tokenCalls = env.fetchCalls.filter(function (call) {
    return call.url === '/apps/ikarao/chat-token';
  });
  assert(tokenCalls.length === 1, 'token endpoint not requested exactly once');
  assert(tokenCalls[0].method === 'GET', 'token endpoint method must be GET');
  const verifyCalls = maybeVerifyCalls(env.fetchCalls);
  assert(verifyCalls.length === 1, 'shopify verify endpoint not called');
  assert(verifyCalls[0].headers['X-CSRF-Token'] === 'csrf-1',
    'shopify verify missing original CSRF token');
  assert(JSON.parse(verifyCalls[0].body).assertion_token === 'assertion-abc',
    'shopify verify assertion token missing');
  assert(widget.session.identity_level === 'verified_shopify_customer',
    'in-memory identity not upgraded');
  assert(widget.session.csrf_token === 'csrf-2', 'in-memory CSRF not rotated');
  assert(widget.ui.identityBadge.textContent === '已验证客户',
    'widget identity badge wrong: ' + widget.ui.identityBadge.textContent);
  assert(widget.ui.identityBadge.hidden === false, 'widget identity badge hidden');
  assert(env.eventSources.length === 1, 'widget did not open/reconnect SSE');
  assert(env.eventSources[0].url.includes('/api/chat/visitor/conversations/c1/events'),
    'SSE URL wrong after upgrade');
  assert(widget.ui.error.hidden === true && widget.ui.error.textContent === '',
    'successful upgrade showed an error');
  widget.destroy();
}

async function scenarioWidgetRejectsExternalEndpoint() {
  const { env, widget } = await bootedWidget('https://evil.example/token', {});
  assert(widget.shopifyTokenEndpoint === '', 'external token endpoint was accepted');
  await widget.openPanel();
  assert(env.fetchCalls.every(function (call) {
    return !call.url.includes('evil.example');
  }), 'widget contacted external token endpoint');
  assert(maybeVerifyCalls(env.fetchCalls).length === 0,
    'external endpoint still triggered verify');
  assert(widget.session && widget.session.identity_level === 'anonymous',
    'anonymous session should remain');
  assert(env.eventSources.length === 1, 'anonymous chat SSE was blocked');
  assert(widget.ui.identityBadge.hidden === true &&
    widget.ui.identityBadge.textContent === '',
    'anonymous badge should be hidden');
  widget.destroy();
}

async function scenarioWidgetSilentFailures() {
  for (const options of [
    { tokenStatus: 401 },
    { tokenStatus: 204 },
    { verifyFail: true }
  ]) {
    const { env, widget } = await bootedWidget('/apps/ikarao/chat-token', options);
    await widget.openPanel();
    assert(widget.session && widget.session.identity_level === 'anonymous',
      'failed Shopify upgrade did not keep anonymous identity');
    assert(widget.session.csrf_token === 'csrf-1',
      'failed Shopify upgrade mutated CSRF');
    assert(env.eventSources.length === 1,
      'failed Shopify upgrade blocked anonymous SSE');
    assert(widget.ui.error.hidden === true && widget.ui.error.textContent === '',
      'failed Shopify upgrade surfaced a blocking error');
    assert(widget.ui.identityBadge.hidden === true,
      'failed Shopify upgrade showed a badge');
    widget.destroy();
  }
}

function createWorkbenchElement(tag) {
  const node = {
    tagName: String(tag || 'div').toUpperCase(),
    id: '',
    className: '',
    hidden: false,
    disabled: false,
    value: '',
    checked: false,
    textContent: '',
    dataset: {},
    style: {},
    children: [],
    options: [],
    attributes: {},
    _listeners: {},
    onclick: null,
    onchange: null,
    oninput: null,
    scrollTop: 0,
    scrollHeight: 0,
    classList: {
      _set: new Set(),
      toggle(name, force) {
        if (force === undefined) {
          if (this._set.has(name)) this._set.delete(name);
          else this._set.add(name);
        } else if (force) this._set.add(name);
        else this._set.delete(name);
      },
      add(name) { this._set.add(name); },
      remove(name) { this._set.delete(name); },
      contains(name) { return this._set.has(name); }
    },
    setAttribute(key, value) { this.attributes[key] = String(value); },
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(this.attributes, key)
        ? this.attributes[key]
        : null;
    },
    appendChild(child) {
      this.children.push(child);
      if (this.tagName === 'SELECT') this.options.push(child);
      if (child && child.id && this._elements) this._elements.set(child.id, child);
      return child;
    },
    replaceChildren(...nodes) {
      this.children = [];
      if (this.tagName === 'SELECT') this.options = [];
      for (const child of nodes) if (child) this.appendChild(child);
    },
    add(...items) {
      for (const item of items) {
        this.options.push(item);
        this.children.push(item);
      }
    },
    addEventListener(type, fn) {
      (this._listeners[type] = this._listeners[type] || []).push(fn);
    },
    dispatchEvent(event) {
      const ev = event || {};
      if (!ev.type) ev.type = 'click';
      for (const fn of this._listeners[ev.type] || []) fn.call(this, ev);
      const handler = this['on' + ev.type];
      if (typeof handler === 'function') handler.call(this, ev);
    }
  };
  return node;
}

function makeWorkbenchEnv() {
  const elements = new Map();
  const ids = [
    'chat-view', 'online-chat-entry', 'online-chat-unread', 'chat-unread-count',
    'chat-disabled-banner', 'chat-disabled-text', 'chat-degraded-banner',
    'chat-degraded-text', 'chat-list', 'chat-messages', 'chat-thread-title',
    'chat-thread-status', 'chat-thread-identity', 'chat-thread-assignment',
    'chat-waiting', 'chat-status-line', 'chat-reply-state', 'chat-body',
    'chat-visibility', 'chat-send', 'chat-claim', 'chat-release', 'chat-close',
    'chat-reopen', 'chat-transfer', 'chat-colleague-select',
    'chat-transfer-reason', 'chat-refresh', 'chat-recheck',
    'chat-recovery-recheck', 'chat-sound-toggle', 'chat-notify-toggle',
    'chat-load-more', 'chat-load-earlier', 'chat-attach-area',
    'chat-attach-input', 'chat-attach-button', 'chat-attach-status',
    'chat-attachment-progress', 'chat-pending-attachments'
  ];
  for (const id of ids) {
    const tag = (id === 'chat-visibility' || id === 'chat-colleague-select')
      ? 'select' : (id === 'chat-attach-input' ? 'input' : 'div');
    const node = createWorkbenchElement(tag);
    node.id = id;
    node._elements = elements;
    if (id === 'chat-attach-input') node.files = [];
    elements.set(id, node);
  }
  elements.get('chat-attach-area').hidden = true;
  elements.get('chat-view').hidden = false;
  elements.get('chat-disabled-banner').hidden = true;
  elements.get('chat-degraded-banner').hidden = true;
  elements.get('chat-load-more').hidden = true;
  elements.get('chat-load-earlier').hidden = true;
  elements.get('chat-visibility').value = 'public';
  const workspace = createWorkbenchElement('div');
  const document = {
    hidden: false,
    visibilityState: 'visible',
    getElementById(id) { return elements.get(id) || null; },
    createElement(tag) {
      const node = createWorkbenchElement(tag);
      node._elements = elements;
      return node;
    },
    querySelectorAll() { return []; },
    querySelector(selector) { return selector === '.workspace' ? workspace : null; },
    addEventListener() {},
    dispatchEvent() {}
  };
  const eventSources = [];
  class FakeEventSource {
    constructor(url, options) {
      this.url = String(url);
      this.options = options || {};
      this.listeners = {};
      this.closed = false;
      this.onerror = null;
      eventSources.push(this);
    }
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    }
    close() { this.closed = true; }
    emit(type, data, lastEventId) {
      if (this.closed) return;
      const payload = typeof data === 'string' ? data : JSON.stringify(data || {});
      const event = { data: payload, lastEventId: lastEventId || '' };
      for (const fn of (this.listeners[type] || []).slice()) fn.call(this, event);
    }
  }
  const timers = new Map();
  let timerSeq = 1;
  const fetchCalls = [];
  const state = { handler: null };
  const context = {
    console,
    document,
    AbortController,
    EventSource: FakeEventSource,
    setTimeout(fn, ms, ...args) {
      const id = timerSeq++;
      timers.set(id, { fn, ms, args: args || [], interval: false });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval(fn, ms, ...args) {
      const id = timerSeq++;
      timers.set(id, { fn, ms, args: args || [], interval: true });
      return id;
    },
    clearInterval(id) { timers.delete(id); },
    fetch(url, init) {
      const options = init || {};
      let parsedBody;
      if (typeof options.body === 'string' && options.body) {
        try { parsedBody = JSON.parse(options.body); } catch (error) { parsedBody = options.body; }
      }
      const record = {
        url: String(url),
        method: String(options.method || 'GET').toUpperCase(),
        init: options,
        body: parsedBody
      };
      fetchCalls.push(record);
      const handler = state.handler;
      if (!handler) return Promise.resolve(jsonResponse(500, { detail: 'no handler' }));
      return Promise.resolve().then(function () { return handler(record); });
    },
    crypto: { randomUUID() { return 'uuid-' + (timerSeq++); } },
    Option: function Option(text, value) {
      this.text = text;
      this.value = value === undefined ? '' : String(value);
    }
  };
  context.window = context;
  context.globalThis = context;
  context.self = context;
  context.addEventListener = function () {};
  context.URL = URL;
  context.location = { href: 'https://workbench.example.com/workbench' };
  vm.createContext(context);
  vm.runInContext(WORKBENCH_SOURCE, context, { filename: 'workbench_online_chat.js' });
  return { context, elements, eventSources, fetchCalls, state };
}

function collectText(node, output) {
  const result = output || [];
  if (!node) return result;
  if (node.textContent) result.push(String(node.textContent));
  for (const child of node.children || []) collectText(child, result);
  return result;
}

function rowFor(env, conversationId) {
  const list = env.elements.get('chat-list');
  return (list.children || []).find(function (child) {
    return child.dataset && child.dataset.conversationId === conversationId;
  });
}

function conversationFixture(overrides) {
  return Object.assign({
    id: 'C1',
    visitor_id: 'visitor-C1',
    status: 'open',
    identity_level: 'anonymous',
    version: 1,
    public_state_version: 1,
    assigned_agent_id: 'u1',
    assigned_agent_username: 'alice',
    waiting_since: null,
    last_message_seq: 0,
    last_public_seq: 0,
    unread_count: 0,
    last_message_preview: ''
  }, overrides || {});
}

async function scenarioWorkbenchIdentityUpdated() {
  const env = makeWorkbenchEnv();
  const user = { id: 'u1', username: 'alice', name: 'Alice', role: 'staff' };
  let serverConversation = conversationFixture();
  let deferRefresh = false;
  const sentBodies = [];
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 1,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [serverConversation],
        counts: { unassigned: 0, waiting: 0, mine: 1, open: 1, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, {
        counts: { unassigned: 0, waiting: 0, mine: 1, open: 1, closed: 0, unread: 0 }
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?') ||
        url.startsWith('/api/chat/agent/conversations?')) {
      if (deferRefresh) return deferredResponse().promise;
      return jsonResponse(200, {
        items: [serverConversation],
        next_cursor: null,
        db_epoch: 'epoch-1'
      });
    }
    if (url.includes('/api/chat/agent/conversations/C1/messages') &&
        call.method === 'POST') {
      sentBodies.push(call.body);
      return jsonResponse(200, {
        message: {
          id: 'm-agent-1', conversation_id: 'C1', seq: 2, public_seq: 2,
          sender_type: 'agent', visibility: 'public', body: call.body.body,
          created_at: 1700000005000
        },
        duplicate: false,
        conversation_version: 3,
        delivered_to_visitor: true
      });
    }
    if (url.includes('/api/chat/agent/conversations/C1')) {
      if (deferRefresh) return deferredResponse().promise;
      return jsonResponse(200, {
        conversation: serverConversation,
        messages: [],
        assignment: null,
        has_more: false
      });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + url });
  };
  env.context.workbenchOnlineChat.init({
    enabled: true,
    state: 'online',
    deployment_enabled: true,
    reason: '',
    attachments_enabled: false
  }, user);
  await waitFor(function () {
    return rowFor(env, 'C1') !== null && env.eventSources.length === 1;
  }, 'workbench bootstrap and SSE');
  const row = rowFor(env, 'C1');
  assert(collectText(row).join(' ').includes('匿名访客'),
    'initial list identity badge missing');
  row.dispatchEvent({ type: 'click' });
  await waitFor(function () {
    return env.elements.get('chat-thread-identity').textContent === '匿名访客';
  }, 'detail identity badge');
  assert(env.elements.get('chat-send').disabled === false,
    'chat send not enabled after detail');

  deferRefresh = true;
  const es = env.eventSources[0];
  serverConversation = conversationFixture({
    identity_level: 'verified_email',
    version: 2,
    public_state_version: 2
  });
  es.emit('identity.updated', {
    event_id: 2,
    conversation_id: 'C1',
    identity_level: 'verified_email',
    conversation_version: 2,
    public_state_version: 2
  });
  await flush(4);
  assert(collectText(rowFor(env, 'C1')).join(' ').includes('已验证邮箱'),
    'list identity badge did not update to verified_email');
  assert(env.elements.get('chat-thread-identity').textContent === '已验证邮箱',
    'detail identity badge did not update to verified_email');

  const bodyInput = env.elements.get('chat-body');
  bodyInput.value = 'hello upgraded visitor';
  const sendButton = env.elements.get('chat-send');
  sendButton.onclick();
  await waitFor(function () { return sentBodies.length === 1; }, 'agent send after identity event');
  assert(sentBodies[0].expected_version === 2,
    'identity.updated did not advance conversation version: ' + sentBodies[0].expected_version);

  serverConversation = conversationFixture({
    identity_level: 'verified_shopify_customer',
    version: 4,
    public_state_version: 3,
    customer_id: 'cust-1',
    external_reference: 'shopify:ikarao.myshopify.com:cust-1'
  });
  es.emit('identity.updated', {
    event_id: 3,
    conversation_id: 'C1',
    identity_level: 'verified_shopify_customer',
    conversation_version: 4,
    public_state_version: 3,
    customer_id: 'cust-1',
    external_reference: 'shopify:ikarao.myshopify.com:cust-1'
  });
  await flush(4);
  assert(collectText(rowFor(env, 'C1')).join(' ').includes('已验证 Shopify 客户'),
    'list identity badge did not update to Shopify customer');
  assert(env.elements.get('chat-thread-identity').textContent === '已验证 Shopify 客户',
    'detail identity badge did not update to Shopify customer');
  env.context.workbenchOnlineChat.close();
}

const scenarios = {
  P2B_WIDGET: async function () {
    await scenarioWidgetSuccess();
    await scenarioWidgetRejectsExternalEndpoint();
    await scenarioWidgetSilentFailures();
  },
  P2B_WORKBENCH: scenarioWorkbenchIdentityUpdated
};

(async function main() {
  const name = process.argv[2];
  if (!scenarios[name]) throw new Error('unknown scenario: ' + name);
  await scenarios[name]();
  console.log('OK ' + name);
})().then(function () {
  process.exit(0);
}).catch(function (error) {
  console.error(error && error.stack ? error.stack : String(error));
  process.exit(1);
});
