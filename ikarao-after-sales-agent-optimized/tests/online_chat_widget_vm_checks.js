'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'app', 'static', 'chat-widget.js'),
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

function fakeUi() {
  function node() {
    return {
      hidden: false,
      textContent: '',
      style: {},
      href: '',
      children: [],
      replaceChildren() { this.children = []; },
      appendChild(child) { this.children.push(child); return child; }
    };
  }
  return {
    root: node(),
    launcher: node(),
    panel: node(),
    notice: node(),
    messages: node(),
    error: node(),
    form: node(),
    input: { value: '', style: {} },
    send: { disabled: false },
    degraded: node(),
    degradedLink: node()
  };
}

function makeWidgetEnvironment(options = {}) {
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
    emit(type, data) {
      if (this.closed) return;
      const event = { data: typeof data === 'string' ? data : JSON.stringify(data || {}) };
      for (const fn of (this.listeners[type] || []).slice()) fn.call(this, event);
    }
  }
  const documentListeners = {};
  let document = options.document;
  if (!document) {
    document = {
      readyState: 'complete',
      currentScript: null,
      hidden: false,
      visibilityState: 'visible',
      createElement(tag) { return genericDomNode(tag); },
      addEventListener(type, fn) {
        (documentListeners[type] = documentListeners[type] || []).push(fn);
      },
      dispatchEvent(event) {
        for (const fn of documentListeners[event.type] || []) fn.call(document, event);
      }
    };
  }
  const context = {
    console,
    document,
    location: options.location || { href: 'https://shop.example.com/product' },
    URL,
    AbortController,
    EventSource: FakeEventSource,
    fetch(url, init) {
      const record = {
        url: String(url),
        method: String((init && init.method) || 'GET').toUpperCase(),
        init: init || {},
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
  if (options.noAutoBoot !== false) {
    context.__IKARAO_CHAT_TEST_NO_AUTO_BOOT__ = true;
  }
  vm.createContext(context);
  vm.runInContext(SOURCE, context, { filename: 'chat-widget.js' });
  return { context, eventSources, fetchCalls, state, storage, document };
}

function activeWidget(env) {
  const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w.ui = fakeUi();
  w.expanded = true;
  w.operationEpoch = 1;
  w.state = 'online';
  w.applySession({
    csrf_token: 'csrf',
    active_conversation_id: 'c1',
    db_epoch: 'epoch-1',
    identity_level: 'anonymous',
    expires_at: 2000000000
  });
  w.conversation = { id: 'c1', status: 'open', public_state_version: 1 };
  w.renderState();
  return w;
}

async function scenarioH03() {
  const env = makeWidgetEnvironment();
  const w = activeWidget(env);
  w.connectStream();
  assert(env.eventSources.length === 1, 'stream not created');
  const es = env.eventSources[0];
  env.state.handler = function (call) {
    if (call.url.includes('/messages') && call.method === 'POST') {
      return jsonResponse(200, {
        db_epoch: 'epoch-1',
        message: {
          id: 'm2', conversation_id: 'c1', public_seq: 2,
          sender_type: 'visitor', body: 'visitor two', created_at: 1700000002000
        }
      });
    }
    return jsonResponse(404, {});
  };
  w.ui.input.value = 'visitor two';
  await w.sendMessage();
  assert(w.cursor === 0, 'HTTP ACK jumped contiguous cursor to ' + w.cursor);
  assert(w.messages.map(function (m) { return m.public_seq; }).join(',') === '2',
    'HTTP ACK message not retained: ' + JSON.stringify(w.messages));
  es.emit('message.created', {
    conversation_id: 'c1',
    public_seq: 1,
    message: {
      id: 'm1', conversation_id: 'c1', public_seq: 1,
      sender_type: 'agent', body: 'agent one', created_at: 1700000001000
    }
  });
  assert(w.cursor === 2, 'cursor did not advance to contiguous 2: ' + w.cursor);
  assert(w.messages.map(function (m) { return m.public_seq; }).join(',') === '1,2',
    'messages not sorted [1,2]: ' + JSON.stringify(w.messages.map(function (m) { return m.public_seq; })));
  assert(w.messages.map(function (m) { return m.body; }).join(',') === 'agent one,visitor two',
    'late seq=1 message was dropped');
  await new Promise(function (resolve) { setTimeout(resolve, 260); });
  assert(!env.fetchCalls.some(function (c) { return c.method === 'GET' && c.url.includes('/messages?after_seq='); }),
    'unnecessary catchup ran after contiguous messages arrived');

  const env2 = makeWidgetEnvironment();
  const w2 = activeWidget(env2);
  w2.connectStream();
  const es2 = env2.eventSources[0];
  let catchupUrl = null;
  env2.state.handler = function (call) {
    if (call.url.includes('/messages?after_seq=')) {
      catchupUrl = call.url;
      return jsonResponse(200, {
        db_epoch: 'epoch-1',
        public_state_version: 1,
        has_more: false,
        messages: [
          { id: 'm1', public_seq: 1, sender_type: 'agent', body: 'one', created_at: 1700000001000 },
          { id: 'm2', public_seq: 2, sender_type: 'visitor', body: 'two', created_at: 1700000002000 }
        ]
      });
    }
    return jsonResponse(404, {});
  };
  es2.emit('message.created', {
    conversation_id: 'c1',
    public_seq: 2,
    message: {
      id: 'm2', conversation_id: 'c1', public_seq: 2,
      sender_type: 'visitor', body: 'two', created_at: 1700000002000
    }
  });
  assert(w2.cursor === 0, 'gap incorrectly advanced cursor');
  await waitFor(function () { return Boolean(catchupUrl); }, 'gap catchup request');
  await flush(8);
  assert(catchupUrl.includes('after_seq=0') && catchupUrl.includes('db_epoch=epoch-1'),
    'catchup used wrong cursor: ' + catchupUrl);
  assert(w2.cursor === 2, 'catchup did not advance contiguous cursor');
  assert(w2.messages.map(function (m) { return m.public_seq; }).join(',') === '1,2',
    'catchup did not merge missing earlier message');
}

async function scenarioH04Widget() {
  const env = makeWidgetEnvironment();
  const w = activeWidget(env);
  w.connectStream();
  const es = env.eventSources[0];
  es.emit('state.changed', { state: 'offline_message', reason: 'outside_hours' });
  await flush(4);
  assert(es.closed === false, 'online -> offline_message closed SSE');
  assert(w.es === es, 'online -> offline_message replaced SSE');
  assert(w.state === 'offline_message', 'widget state not updated to offline_message');
  assert(w.ui.notice.textContent.includes('客服离线'), 'offline_message notice not updated in place');
  es.emit('state.changed', { state: 'online', reason: '' });
  await flush(4);
  assert(es.closed === false && w.state === 'online', 'offline_message -> online broke SSE');
  assert(w.ui.notice.textContent.includes('客服在线'), 'online notice not restored in place');
  es.emit('state.changed', { state: 'disabled', reason: 'maintenance' });
  await flush(4);
  assert(es.closed === true, 'disabled state did not close SSE');
  assert(w.es === null, 'disabled state kept EventSource reference');
  assert(w.state === 'disabled', 'widget not switched to disabled');
  assert(w.ui.root.hidden === true, 'disabled view not applied');
  assert(w.expanded === false, 'disabled panel not closed');

  const env2 = makeWidgetEnvironment();
  const w2 = activeWidget(env2);
  w2.connectStream();
  const es2 = env2.eventSources[0];
  const epochBefore = w2.operationEpoch;
  es2.emit('state.changed', { state: 'degraded', reason: 'gate_timeout' });
  await flush(4);
  assert(es2.closed === true, 'degraded state did not close SSE');
  assert(w2.state === 'degraded', 'widget not switched to degraded');
  assert(w2.ui.degraded.hidden === false, 'degraded view not shown');
  assert(w2.operationEpoch > epochBefore, 'degraded transition did not advance operationEpoch');
}

function genericDomNode(tag) {
  const node = {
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
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    addEventListener(type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); },
    attachShadow() { return genericDomNode('shadow'); }
  };
  return node;
}

async function runH05Scenario(scriptSpec, expectedOrigin) {
  const document = {
    readyState: 'loading',
    currentScript: scriptSpec,
    hidden: false,
    visibilityState: 'visible',
    listeners: {},
    body: genericDomNode('body'),
    documentElement: genericDomNode('html'),
    createElement(tag) { return genericDomNode(tag); },
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of this.listeners[event.type] || []) fn.call(this, event);
    }
  };
  const env = makeWidgetEnvironment({
    document: document,
    noAutoBoot: false,
    location: { href: 'https://shop.example.com/product' }
  });
  env.state.handler = function (call) {
    if (call.url.includes('/api/chat/visitor/status')) {
      return jsonResponse(200, {
        state: 'disabled',
        deployment_enabled: true,
        enabled: false,
        support_email: 'support@ikarao.com'
      });
    }
    return jsonResponse(404, {});
  };
  document.currentScript = null;
  document.dispatchEvent({ type: 'DOMContentLoaded' });
  await waitFor(function () { return env.fetchCalls.length > 0; }, 'autoBoot status request');
  assert(env.fetchCalls[0].url === expectedOrigin + '/api/chat/visitor/status',
    'wrong status URL: ' + env.fetchCalls[0].url);
  const widget = env.context.__ikaraoChatWidgetInstance;
  assert(widget && widget.baseUrl === expectedOrigin,
    'widget baseUrl not captured: ' + (widget && widget.baseUrl));
  widget.destroy();
}

async function scenarioH05() {
  await runH05Scenario(
    { src: 'https://chat.example.com/widget/ikarao-chat.js', dataset: {} },
    'https://chat.example.com'
  );
  await runH05Scenario(
    {
      src: 'https://cdn.shop.example.com/widget/ikarao-chat.js',
      dataset: { chatBase: 'https://chat-api.example.com/base' }
    },
    'https://chat-api.example.com'
  );
}

async function scenarioH06() {
  const env = makeWidgetEnvironment();
  const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w.ui = fakeUi();
  w.state = 'online';
  env.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      return jsonResponse(200, {
        csrf_token: 'csrf-1',
        active_conversation_id: 'conv-existing',
        db_epoch: 'epoch-existing',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/conv-existing')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-existing',
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'conv-existing', status: 'open' },
        messages: []
      });
    }
    return jsonResponse(500, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };
  await w.openPanel();
  assert(!env.fetchCalls.some(function (c) {
    return c.method === 'POST' && c.url.endsWith('/api/chat/visitor/conversations');
  }), 'existing active_conversation_id still triggered POST /conversations');
  assert(w.session && w.session.active_conversation_id === 'conv-existing',
    'normalized active_conversation_id missing');
  assert(env.eventSources.length === 1, 'SSE not established for restored conversation');
  assert(env.eventSources[0].url.includes('/conversations/conv-existing/events'),
    'SSE URL wrong: ' + env.eventSources[0].url);
  w.closePanel();

  const env2 = makeWidgetEnvironment();
  const w2 = new env2.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w2.ui = fakeUi();
  w2.expanded = true;
  w2.operationEpoch = 1;
  w2.state = 'online';
  w2.applySession({
    csrf_token: 'csrf-a',
    active_conversation_id: 'conv-A',
    db_epoch: 'epoch-old',
    identity_level: 'anonymous',
    expires_at: 2000000000
  });
  w2.dbEpoch = 'epoch-old';
  w2.cursor = 7;
  w2.conversation = { id: 'conv-A', status: 'open' };
  w2.mergeMessage({
    id: 'old-a', public_seq: 1, sender_type: 'visitor', body: 'old A message',
    created_at: 1700000000000
  });
  const order = [];
  const originalClear = w2.clearTimelineCache.bind(w2);
  w2.clearTimelineCache = function () {
    order.push('clear');
    return originalClear();
  };
  const originalApply = w2.applySession.bind(w2);
  w2.applySession = function (data) {
    order.push('apply:' + (data && data.active_conversation_id));
    return originalApply(data);
  };
  env2.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      return jsonResponse(200, {
        csrf_token: 'csrf-b',
        active_conversation_id: 'conv-B',
        db_epoch: 'epoch-new',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/conv-B')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-new',
        snapshot_public_seq: 1,
        public_state_version: 1,
        conversation: { id: 'conv-B', status: 'open' },
        messages: [
          { id: 'new-b', public_seq: 1, sender_type: 'visitor', body: 'new B message', created_at: 1700000010000 }
        ]
      });
    }
    return jsonResponse(500, { detail: 'unexpected ' + call.url });
  };
  await w2.reconnectWithProbe();
  const clearIndex = order.indexOf('clear');
  const applyIndex = order.indexOf('apply:conv-B');
  assert(clearIndex >= 0 && applyIndex > clearIndex,
    'clearTimelineCache must run before applySession: ' + JSON.stringify(order));
  assert(w2.session && w2.session.active_conversation_id === 'conv-B',
    'session A->B switch lost active_conversation_id: ' + JSON.stringify(w2.session));
  assert(w2.cursor === 1 && w2.dbEpoch === 'epoch-new',
    'timeline cursor/epoch not reset to new conversation: ' + w2.cursor + '/' + w2.dbEpoch);
  assert(w2.messages.map(function (m) { return m.body; }).join(',') === 'new B message',
    'old timeline leaked into conversation B');
  assert(env2.eventSources.length === 1, 'SSE not re-established for conversation B');
  assert(env2.eventSources[0].url.includes('/conversations/conv-B/events') &&
    env2.eventSources[0].url.includes('after_seq=1') &&
    env2.eventSources[0].url.includes('db_epoch=epoch-new'),
    'SSE URL for B wrong: ' + env2.eventSources[0].url);

  const env3 = makeWidgetEnvironment();
  const w3 = new env3.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w3.ui = fakeUi();
  w3.state = 'online';
  const firstSession = deferredResponse();
  let sessionCalls = 0;
  env3.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      sessionCalls += 1;
      if (sessionCalls === 1) return firstSession.promise;
      return jsonResponse(200, {
        csrf_token: 'csrf-new',
        active_conversation_id: 'conv-C2',
        db_epoch: 'epoch-2',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/conv-C2')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-2',
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'conv-C2', status: 'open' },
        messages: []
      });
    }
    return jsonResponse(500, { detail: 'unexpected ' + call.url });
  };
  const p1 = w3.openPanel();
  await waitFor(function () { return sessionCalls === 1; }, 'first stale session request');
  const oldEpoch = w3.operationEpoch;
  w3.closePanel({ userInitiated: true });
  assert(w3.operationEpoch > oldEpoch, 'closePanel did not increment operationEpoch');
  const p2 = w3.openPanel();
  await p2;
  assert(w3.session && w3.session.active_conversation_id === 'conv-C2',
    'reopened panel did not bind conv-C2');
  firstSession.resolve(200, {
    csrf_token: 'csrf-old',
    active_conversation_id: 'conv-C1',
    db_epoch: 'epoch-1',
    identity_level: 'anonymous',
    expires_at: 2000000000
  });
  await p1;
  await flush(8);
  assert(w3.session && w3.session.active_conversation_id === 'conv-C2',
    'stale session response overwrote new conversation');
  assert(w3.conversation && w3.conversation.id === 'conv-C2',
    'stale response overwrote conversation binding');
  assert(!env3.fetchCalls.some(function (c) { return c.url.includes('conv-C1'); }),
    'stale session response started loading old conversation');
  assert(env3.eventSources.length === 1 &&
    env3.eventSources[0].url.includes('/conversations/conv-C2/events'),
    'stale response corrupted active SSE');

  const env4 = makeWidgetEnvironment();
  const w4 = new env4.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w4.ui = fakeUi();
  w4.state = 'online';
  w4.operationEpoch = 5;
  env4.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      return jsonResponse(200, {
        csrf_token: 'csrf-r',
        active_conversation_id: 'conv-R',
        db_epoch: 'epoch-r',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/conv-R')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-r',
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'conv-R', status: 'open' },
        messages: []
      });
    }
    return jsonResponse(500, { detail: 'unexpected ' + call.url });
  };
  await w4.restorePanel();
  assert(w4.operationEpoch > 5, 'restorePanel did not increment operationEpoch');
  assert(w4.session && w4.session.active_conversation_id === 'conv-R',
    'restorePanel did not restore active conversation');
}

async function runH01CrossConversationCase(oldEpoch, newEpoch, label) {
  const env = makeWidgetEnvironment();
  const w = activeWidget(env);
  w.dbEpoch = oldEpoch;
  w.connectStream();
  const sendDeferred = deferredResponse();
  const catchDeferred = deferredResponse();
  let postStarted = false;
  let catchStarted = false;
  env.state.handler = function (call) {
    if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
      postStarted = true;
      return sendDeferred.promise;
    }
    if (call.method === 'GET' && call.url.includes('/conversations/c1/messages?')) {
      catchStarted = true;
      return catchDeferred.promise;
    }
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      return jsonResponse(200, {
        csrf_token: 'csrf-c2',
        active_conversation_id: 'c2',
        db_epoch: newEpoch,
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/c2')) {
      return jsonResponse(200, {
        db_epoch: newEpoch,
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'c2', status: 'open' },
        messages: []
      });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };
  w.ui.input.value = 'old C1 body';
  const sendPromise = w.sendMessage();
  await waitFor(function () { return postStarted; }, label + ' old send started');
  const catchPromise = w.catchupFromCursor();
  await waitFor(function () { return catchStarted; }, label + ' old catchup started');

  await w.reconnectWithProbe();
  assert(w.session && w.session.active_conversation_id === 'c2',
    label + ': reconnect did not bind C2');
  assert(w.messages.length === 0, label + ': C2 timeline not empty after switch');
  assert(w.cursor === 0, label + ': C2 cursor not zero');
  assert(w.dbEpoch === newEpoch, label + ': C2 dbEpoch wrong: ' + w.dbEpoch);
  const epochAfterSwitch = w.timelineEpoch;
  w.ui.input.value = 'draft for C2';

  sendDeferred.resolve(200, {
    db_epoch: oldEpoch,
    message: {
      id: 'm-old-send', conversation_id: 'c1', public_seq: 1,
      sender_type: 'visitor', body: 'old C1 body', created_at: 1700000000000
    }
  });
  catchDeferred.resolve(200, {
    db_epoch: oldEpoch,
    public_state_version: 9,
    has_more: false,
    messages: [{
      id: 'm-old-catchup', conversation_id: 'c1', public_seq: 1,
      sender_type: 'visitor', body: 'old catchup body', created_at: 1700000000000
    }]
  });
  await Promise.all([sendPromise, catchPromise]);
  await flush(10);
  assert(w.messages.length === 0,
    label + ': stale C1 responses polluted C2 timeline: ' + JSON.stringify(w.messages));
  assert(w.cursor === 0, label + ': stale response advanced C2 cursor: ' + w.cursor);
  assert(w.dbEpoch === newEpoch, label + ': stale response overwrote C2 dbEpoch: ' + w.dbEpoch);
  assert(w.ui.input.value === 'draft for C2',
    label + ': stale response cleared C2 draft: ' + JSON.stringify(w.ui.input.value));
  assert(w.session && w.session.active_conversation_id === 'c2',
    label + ': stale response switched active conversation');
  assert(w.timelineEpoch === epochAfterSwitch,
    label + ': stale response changed timelineEpoch');
}

async function scenarioR2H01() {
  await runH01CrossConversationCase('epoch-1', 'epoch-1', 'same-epoch');
  await runH01CrossConversationCase('epoch-1', 'epoch-2', 'epoch-change');

  // Same conversation: editing a new draft while a send response is in flight
  // must not be cleared by the late success response.
  const env = makeWidgetEnvironment();
  const w = activeWidget(env);
  const sendDeferred = deferredResponse();
  let postStarted = false;
  env.state.handler = function (call) {
    if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
      postStarted = true;
      return sendDeferred.promise;
    }
    return jsonResponse(404, {});
  };
  w.ui.input.value = 'first draft body';
  const sendPromise = w.sendMessage();
  await waitFor(function () { return postStarted; }, 'same conversation send started');
  w.ui.input.value = 'second draft still typing';
  w.draftVersion += 1;
  sendDeferred.resolve(200, {
    db_epoch: 'epoch-1',
    message: {
      id: 'm-first', conversation_id: 'c1', public_seq: 1,
      sender_type: 'visitor', body: 'first draft body', created_at: 1700000000000
    }
  });
  await sendPromise;
  await flush(6);
  assert(w.ui.input.value === 'second draft still typing',
    'late send success cleared newer same-conversation draft');
}

async function scenarioR3H01() {
  const env = makeWidgetEnvironment();
  const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w.ui = fakeUi();
  w.state = 'online';
  const firstGet = deferredResponse();
  let getCount = 0;
  let postCount = 0;
  let messagePosts = 0;
  env.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      getCount += 1;
      if (getCount === 1) return firstGet.promise;
      return jsonResponse(500, { detail: 'unexpected second session GET' });
    }
    if (call.method === 'POST' && call.url.endsWith('/api/chat/visitor/session')) {
      postCount += 1;
      return jsonResponse(200, {
        csrf_token: 'csrf-1',
        active_conversation_id: 'C1',
        db_epoch: 'epoch-1',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/C1')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-1',
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'C1', status: 'open' },
        messages: []
      });
    }
    if (call.method === 'POST' && call.url.includes('/conversations/C1/messages')) {
      messagePosts += 1;
      return jsonResponse(200, {
        db_epoch: 'epoch-1',
        message: {
          id: 'm1', conversation_id: 'C1', public_seq: 1,
          sender_type: 'visitor', body: 'first', created_at: 1700000001000
        }
      });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };
  const openPromise = w.openPanel();
  await waitFor(function () { return getCount === 1; }, 'R3_H01 first session GET');
  w.ui.input.value = 'first';
  w.draftVersion += 1;
  const sendPromise = w.sendMessage();
  assert(w.sending === true && w.ui.send.disabled === true,
    'R3_H01 send lock not applied before await');
  assert(getCount === 1, 'R3_H01 sendMessage issued a second GET /session');
  // User keeps typing a new draft while connect+send are still pending.
  w.ui.input.value = 'new draft while sending';
  w.draftVersion += 1;
  firstGet.resolve(401, {});
  await Promise.all([openPromise, sendPromise]);
  await flush(12);
  assert(getCount === 1, 'R3_H01 expected exactly 1 GET /session: ' + getCount);
  assert(postCount === 1, 'R3_H01 expected exactly 1 POST /session: ' + postCount);
  assert(messagePosts === 1, 'R3_H01 expected exactly 1 POST /messages: ' + messagePosts);
  assert(w.session && w.session.active_conversation_id === 'C1',
    'R3_H01 session not bound to C1: ' + JSON.stringify(w.session));
  assert(w.messages.map(function (m) { return m.body; }).join(',') === 'first',
    'R3_H01 sent message missing from C1: ' + JSON.stringify(w.messages));
  assert(w.ui.input.value === 'new draft while sending',
    'R3_H01 new draft was cleared: ' + JSON.stringify(w.ui.input.value));
  assert(w.sending === false && w.ui.send.disabled === false,
    'R3_H01 send lock not released');
  w.closePanel();

  // Late POST /session from an older generation must never overwrite a live session.
  const env2 = makeWidgetEnvironment();
  const w2 = new env2.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w2.ui = fakeUi();
  w2.state = 'online';
  const oldPost = deferredResponse();
  let post2 = 0;
  let get2 = 0;
  env2.state.handler = function (call) {
    if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
      get2 += 1;
      if (get2 === 1) return jsonResponse(401, {});
      return jsonResponse(200, {
        csrf_token: 'csrf-c2',
        active_conversation_id: 'C2',
        db_epoch: 'epoch-2',
        identity_level: 'anonymous',
        expires_at: 2000000000
      });
    }
    if (call.method === 'POST' && call.url.endsWith('/api/chat/visitor/session')) {
      post2 += 1;
      return oldPost.promise;
    }
    if (call.method === 'GET' && call.url.includes('/conversations/C2')) {
      return jsonResponse(200, {
        db_epoch: 'epoch-2',
        snapshot_public_seq: 0,
        public_state_version: 1,
        conversation: { id: 'C2', status: 'open' },
        messages: []
      });
    }
    if (call.method === 'GET' && call.url.includes('/conversations/C1')) {
      return jsonResponse(500, { detail: 'stale C1 loaded' });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };
  const oldOpen = w2.openPanel();
  await waitFor(function () { return post2 === 1; }, 'R3_H01 old POST /session');
  w2.closePanel({ userInitiated: true });
  const newOpen = w2.openPanel();
  await newOpen;
  assert(w2.session && w2.session.active_conversation_id === 'C2',
    'R3_H01 reopened session not C2');
  oldPost.resolve(200, {
    csrf_token: 'csrf-old',
    active_conversation_id: 'C1',
    db_epoch: 'epoch-1',
    identity_level: 'anonymous',
    expires_at: 2000000000
  });
  await oldOpen;
  await flush(10);
  assert(w2.session && w2.session.active_conversation_id === 'C2',
    'R3_H01 late POST /session overwrote C2: ' + JSON.stringify(w2.session));
  assert(w2.conversation && w2.conversation.id === 'C2',
    'R3_H01 late POST /session overwrote conversation');
  assert(!env2.fetchCalls.some(function (c) { return c.url.includes('conversations/C1'); }),
    'R3_H01 late POST /session loaded stale C1');
  assert(env2.eventSources.length === 1 &&
    env2.eventSources[0].url.includes('/conversations/C2/events'),
    'R3_H01 late POST /session corrupted SSE');
}

async function scenarioR4M01() {
  // Case 1: session GET and initial snapshot are both delayed while the user
  // presses send.  No POST /messages may start until connectPromise finishes,
  // and the ACK must survive the snapshot timeline reset.
  {
    const env = makeWidgetEnvironment();
    const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
    w.ui = fakeUi();
    w.state = 'online';
    const sessionDeferred = deferredResponse();
    const snapshotDeferred = deferredResponse();
    let messagePosts = 0;
    let sseAtPost = 0;
    let postBody = null;
    env.state.handler = function (call) {
      if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
        return sessionDeferred.promise;
      }
      if (call.method === 'GET' && call.url.includes('/conversations/C1')) {
        return snapshotDeferred.promise;
      }
      if (call.method === 'POST' && call.url.includes('/conversations/C1/messages')) {
        messagePosts += 1;
        sseAtPost = env.eventSources.length;
        postBody = JSON.parse(call.body || '{}');
        return jsonResponse(200, {
          db_epoch: 'epoch-1',
          message: {
            id: 'm1', conversation_id: 'C1', public_seq: 1,
            sender_type: 'visitor', body: 'hello delayed', created_at: 1700000001000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    const openPromise = w.openPanel();
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'GET' && c.url.endsWith('/api/chat/visitor/session');
    }); }, 'R4_M01 session GET started');
    w.ui.input.value = 'hello delayed';
    w.draftVersion += 1;
    const sendPromise = w.sendMessage();
    await flush(4);
    assert(messagePosts === 0 && sseAtPost === 0,
      'R4_M01 sent before delayed session completed');
    sessionDeferred.resolve(200, {
      csrf_token: 'csrf-1',
      active_conversation_id: 'C1',
      db_epoch: 'epoch-1',
      identity_level: 'anonymous',
      expires_at: 2000000000
    });
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'GET' && c.url.includes('/conversations/C1');
    }); }, 'R4_M01 snapshot GET started');
    await flush(4);
    assert(messagePosts === 0, 'R4_M01 sent before delayed snapshot completed');
    const timelineBeforeSnapshot = w.timelineEpoch;
    snapshotDeferred.resolve(200, {
      db_epoch: 'epoch-1',
      snapshot_public_seq: 0,
      public_state_version: 1,
      conversation: { id: 'C1', status: 'open' },
      messages: []
    });
    await Promise.all([openPromise, sendPromise]);
    await flush(10);
    assert(messagePosts === 1, 'R4_M01 expected one POST after connect: ' + messagePosts);
    assert(sseAtPost === 1, 'R4_M01 POST ran before SSE initialization: ' + sseAtPost);
    assert(postBody && postBody.client_msg_id, 'R4_M01 missing client_msg_id');
    assert(w.messages.map(function (m) { return m.body; }).join(',') === 'hello delayed',
      'R4_M01 ACK dropped after snapshot timeline change: ' + JSON.stringify(w.messages));
    assert(w.cursor === 1, 'R4_M01 ACK cursor lost: ' + w.cursor);
    assert(w.timelineEpoch > timelineBeforeSnapshot,
      'R4_M01 test did not exercise a timeline epoch change');
    assert(w.ui.input.value === '', 'R4_M01 successful send did not clear matching draft');
  }

  // Case 2: conversationId is already assigned, but the initial snapshot is
  // still in flight.  sendMessage must await connectPromise instead of
  // posting immediately with a pre-snapshot timeline context.
  {
    const env = makeWidgetEnvironment();
    const w = activeWidget(env);
    const snapshotDeferred = deferredResponse();
    let messagePosts = 0;
    let sseAtPost = 0;
    env.state.handler = function (call) {
      if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
        return jsonResponse(200, {
          csrf_token: 'csrf',
          active_conversation_id: 'c1',
          db_epoch: 'epoch-1',
          identity_level: 'anonymous',
          expires_at: 2000000000
        });
      }
      if (call.method === 'GET' && call.url.includes('/conversations/c1')) {
        return snapshotDeferred.promise;
      }
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        messagePosts += 1;
        sseAtPost = env.eventSources.length;
        return jsonResponse(200, {
          db_epoch: 'epoch-1',
          message: {
            id: 'm2', conversation_id: 'c1', public_seq: 2,
            sender_type: 'visitor', body: 'bound conversation send', created_at: 1700000002000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    const openPromise = w.openPanel();
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'GET' && c.url.includes('/conversations/c1');
    }); }, 'R4_M01 bound snapshot GET started');
    assert(w.session && w.session.active_conversation_id === 'c1',
      'R4_M01 conversationId not assigned before send');
    w.ui.input.value = 'bound conversation send';
    w.draftVersion += 1;
    const epochWhileWaiting = w.timelineEpoch;
    const sendPromise = w.sendMessage();
    await flush(6);
    assert(messagePosts === 0,
      'R4_M01 posted while snapshot was pending despite bound conversationId');
    snapshotDeferred.resolve(200, {
      db_epoch: 'epoch-1',
      snapshot_public_seq: 1,
      public_state_version: 1,
      conversation: { id: 'c1', status: 'open' },
      messages: [{
        id: 'm1', conversation_id: 'c1', public_seq: 1,
        sender_type: 'agent', body: 'old snapshot message', created_at: 1700000001000
      }]
    });
    await Promise.all([openPromise, sendPromise]);
    await flush(10);
    assert(messagePosts === 1, 'R4_M01 expected one POST for bound conversation');
    assert(sseAtPost === 1, 'R4_M01 POST ran before SSE connected');
    assert(w.timelineEpoch > epochWhileWaiting,
      'R4_M01 snapshot did not advance timeline epoch');
    assert(w.messages.map(function (m) { return m.body; }).join(',') ===
      'old snapshot message,bound conversation send',
      'R4_M01 snapshot overwrote ACK or ACK dropped: ' + JSON.stringify(w.messages));
    assert(w.cursor === 2, 'R4_M01 contiguous cursor wrong after ACK: ' + w.cursor);
    assert(w.ui.input.value === '', 'R4_M01 draft not cleared after ACK');
  }

  // Case 3: retrying the same content after a network failure reuses the
  // same idempotent client_msg_id and keeps the draft until success.
  {
    const env = makeWidgetEnvironment();
    const w = activeWidget(env);
    const postedIds = [];
    let postCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        postCalls += 1;
        const body = JSON.parse(call.body || '{}');
        postedIds.push(body.client_msg_id);
        if (postCalls === 1) return Promise.reject(new Error('network down'));
        return jsonResponse(200, {
          db_epoch: 'epoch-1',
          message: {
            id: 'm1', conversation_id: 'c1', public_seq: 1,
            sender_type: 'visitor', body: 'same content retry', created_at: 1700000001000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    w.ui.input.value = 'same content retry';
    w.draftVersion += 1;
    await w.sendMessage();
    assert(postCalls === 1, 'R4_M01 first retry POST missing');
    assert(w.pendingSend && w.pendingSend.client_msg_id === postedIds[0],
      'R4_M01 pending client_msg_id not preserved after network error');
    assert(w.ui.input.value === 'same content retry',
      'R4_M01 draft cleared after failed send');
    await w.sendMessage();
    assert(postCalls === 2, 'R4_M01 retry POST missing');
    assert(postedIds[0] === postedIds[1],
      'R4_M01 retry changed client_msg_id: ' + JSON.stringify(postedIds));
    assert(w.pendingSend === null, 'R4_M01 pendingSend not cleared after ACK');
    assert(w.messages.map(function (m) { return m.body; }).join(',') === 'same content retry',
      'R4_M01 retry ACK missing');
  }

  // Case 4: initial snapshot returns 503 degraded -> zero POST /messages,
  // draft and pending client_msg_id retained for recovery retry.
  {
    const env = makeWidgetEnvironment();
    const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
    w.ui = fakeUi();
    w.state = 'online';
    const snapshotDeferred = deferredResponse();
    const postedIds = [];
    let messagePosts = 0;
    let snapshotCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
        return jsonResponse(200, {
          csrf_token: 'csrf-503',
          active_conversation_id: 'C503',
          db_epoch: 'epoch-503',
          identity_level: 'anonymous',
          expires_at: 2000000000
        });
      }
      if (call.method === 'GET' && call.url.includes('/conversations/C503')) {
        snapshotCalls += 1;
        if (snapshotCalls === 1) return snapshotDeferred.promise;
        return jsonResponse(200, {
          db_epoch: 'epoch-503',
          snapshot_public_seq: 0,
          public_state_version: 1,
          conversation: { id: 'C503', status: 'open' },
          messages: []
        });
      }
      if (call.method === 'POST' && call.url.includes('/conversations/C503/messages')) {
        messagePosts += 1;
        const body = JSON.parse(call.body || '{}');
        postedIds.push(body.client_msg_id);
        return jsonResponse(200, {
          db_epoch: 'epoch-503',
          message: {
            id: 'm503', conversation_id: 'C503', public_seq: 1,
            sender_type: 'visitor', body: 'kept draft after 503', created_at: 1700000001000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    const openPromise = w.openPanel();
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'GET' && c.url.includes('/conversations/C503');
    }); }, 'R4_M01 503 snapshot GET started');
    w.ui.input.value = 'kept draft after 503';
    w.draftVersion += 1;
    const sendPromise = w.sendMessage();
    await flush(4);
    assert(messagePosts === 0, 'R4_M01 posted before snapshot 503 response');
    snapshotDeferred.resolve(503, { detail: 'degraded' });
    await Promise.all([openPromise, sendPromise]);
    await flush(8);
    assert(messagePosts === 0,
      'R4_M01 sent POST /messages despite snapshot 503: ' + messagePosts);
    assert(w.state === 'degraded', 'R4_M01 state not degraded after snapshot 503');
    assert(w.pendingSend && w.pendingSend.body === 'kept draft after 503' &&
      typeof w.pendingSend.client_msg_id === 'string' && w.pendingSend.client_msg_id,
      'R4_M01 pending client_msg_id lost after snapshot 503');
    const preservedId = w.pendingSend.client_msg_id;
    assert(w.ui.input.value === 'kept draft after 503',
      'R4_M01 draft lost after snapshot 503');
    assert(w.sending === false && w.ui.send.disabled === false,
      'R4_M01 send lock not released after snapshot 503');

    // Recovery retry sends the preserved draft with the exact same ID.
    w.setState('online');
    await w.sendMessage();
    assert(messagePosts === 1, 'R4_M01 recovery retry POST missing');
    assert(postedIds[0] === preservedId,
      'R4_M01 recovery retry changed preserved client_msg_id: ' +
      JSON.stringify(postedIds) + ' vs ' + preservedId);
    assert(w.pendingSend === null, 'R4_M01 pendingSend not cleared after recovery ACK');
  }

  // Case 5: initial snapshot returns 410 disabled -> also zero POST /messages
  // while keeping the draft and pending id in memory for a later recovery.
  {
    const env = makeWidgetEnvironment();
    const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
    w.ui = fakeUi();
    w.state = 'online';
    const snapshotDeferred = deferredResponse();
    let messagePosts = 0;
    env.state.handler = function (call) {
      if (call.method === 'GET' && call.url.endsWith('/api/chat/visitor/session')) {
        return jsonResponse(200, {
          csrf_token: 'csrf-410',
          active_conversation_id: 'C410',
          db_epoch: 'epoch-410',
          identity_level: 'anonymous',
          expires_at: 2000000000
        });
      }
      if (call.method === 'GET' && call.url.includes('/conversations/C410')) {
        return snapshotDeferred.promise;
      }
      if (call.method === 'POST' && call.url.includes('/conversations/C410/messages')) {
        messagePosts += 1;
        return jsonResponse(200, {});
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    const openPromise = w.openPanel();
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'GET' && c.url.includes('/conversations/C410');
    }); }, 'R4_M01 410 snapshot GET started');
    w.ui.input.value = 'kept draft after 410';
    w.draftVersion += 1;
    const sendPromise = w.sendMessage();
    snapshotDeferred.resolve(410, { detail: 'disabled' });
    await Promise.all([openPromise, sendPromise]);
    await flush(8);
    assert(messagePosts === 0, 'R4_M01 sent POST /messages despite snapshot 410');
    assert(w.state === 'disabled', 'R4_M01 state not disabled after snapshot 410');
    assert(w.ui.input.value === 'kept draft after 410',
      'R4_M01 draft lost after snapshot 410');
    assert(w.pendingSend && w.pendingSend.body === 'kept draft after 410',
      'R4_M01 pendingSend lost after snapshot 410');
  }
}

async function scenarioR5M01() {
  const results = [];
  const retryableCases = [
    { label: '500', status: 500 },
    { label: '502', status: 502 },
    { label: '504', status: 504 },
    { label: 'network', network: true }
  ];
  for (const failure of retryableCases) {
    const env = makeWidgetEnvironment();
    const w = activeWidget(env);
    const postedIds = [];
    let postCalls = 0;
    const bodyText = 'retry after ' + failure.label;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        postCalls += 1;
        const body = JSON.parse(call.body || '{}');
        postedIds.push(body.client_msg_id);
        if (postCalls === 1) {
          if (failure.network) return Promise.reject(new Error('network down'));
          return jsonResponse(failure.status, {
            detail: 'transient ' + failure.label
          });
        }
        return jsonResponse(200, {
          db_epoch: 'epoch-1',
          message: {
            id: 'm-r5-' + failure.label,
            conversation_id: 'c1',
            public_seq: 1,
            sender_type: 'visitor',
            body: bodyText,
            created_at: 1700000001000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    w.ui.input.value = bodyText;
    w.draftVersion += 1;
    await w.sendMessage();
    assert(postCalls === 1, 'R5_M01 first POST missing for ' + failure.label);
    assert(w.pendingSend && w.pendingSend.client_msg_id === postedIds[0],
      'R5_M01 pendingSend cleared after retryable ' + failure.label);
    assert(w.ui.input.value === bodyText,
      'R5_M01 draft cleared after retryable ' + failure.label);
    await w.sendMessage();
    assert(postCalls === 2, 'R5_M01 retry POST missing for ' + failure.label);
    assert(postedIds.length === 2 && postedIds[0] === postedIds[1],
      'R5_M01 retry changed client_msg_id after ' + failure.label + ': ' +
      JSON.stringify(postedIds));
    assert(w.pendingSend === null,
      'R5_M01 pendingSend not cleared after final ACK for ' + failure.label);
    assert(w.messages.length === 1 &&
      w.messages[0].body === bodyText,
      'R5_M01 ACK missing for ' + failure.label);
    results.push({
      failure: failure.label,
      status: failure.status || 0,
      body: bodyText,
      clientMsgIds: postedIds
    });
  }

  // 408 and 429 are also retryable and must retain pendingSend.
  for (const status of [408, 429]) {
    const env = makeWidgetEnvironment();
    const w = activeWidget(env);
    const postedIds = [];
    let postCalls = 0;
    const bodyText = 'retry after ' + status;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        postCalls += 1;
        const body = JSON.parse(call.body || '{}');
        postedIds.push(body.client_msg_id);
        if (postCalls === 1) return jsonResponse(status, { detail: 'retry ' + status });
        return jsonResponse(200, {
          db_epoch: 'epoch-1',
          message: {
            id: 'm-r5-' + status,
            conversation_id: 'c1',
            public_seq: 1,
            sender_type: 'visitor',
            body: bodyText,
            created_at: 1700000001000
          }
        });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    w.ui.input.value = bodyText;
    w.draftVersion += 1;
    await w.sendMessage();
    assert(w.pendingSend && w.pendingSend.client_msg_id === postedIds[0],
      'R5_M01 pendingSend cleared after retryable ' + status);
    await w.sendMessage();
    assert(postCalls === 2 && postedIds[0] === postedIds[1],
      'R5_M01 retry did not reuse client_msg_id after ' + status);
    assert(w.pendingSend === null,
      'R5_M01 pendingSend not cleared after ACK for ' + status);
  }

  // Explicit non-retryable business rejections clear pendingSend.
  for (const status of [400, 403, 404, 413, 422]) {
    const env = makeWidgetEnvironment();
    const w = activeWidget(env);
    let postCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        postCalls += 1;
        return jsonResponse(status, { detail: 'rejected ' + status });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
    };
    w.ui.input.value = 'rejected ' + status;
    w.draftVersion += 1;
    await w.sendMessage();
    assert(postCalls === 1, 'R5_M01 rejection POST missing for ' + status);
    assert(w.pendingSend === null,
      'R5_M01 pendingSend retained after non-retryable ' + status);
  }

  console.log('R5_M01_RESULT ' + JSON.stringify(results));
}

async function scenarioP2AWidget() {
  const env = makeWidgetEnvironment();
  const xhrs = [];
  class FakeXHR {
    constructor() {
      this.upload = {};
      this.headers = {};
      this.status = 0;
      this.method = '';
      this.url = '';
      this.progressEvents = [];
      xhrs.push(this);
    }
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader(name, value) { this.headers[String(name).toLowerCase()] = String(value); }
    abort() { if (typeof this.onabort === 'function') this.onabort(); }
    send(file) {
      this.file = file;
      const self = this;
      if (self.upload.onprogress) {
        self.progressEvents.push(41);
        self.upload.onprogress({ lengthComputable: true, loaded: 5, total: 12 });
      }
      setTimeout(function () {
        if (self.upload.onprogress) {
          self.progressEvents.push(100);
          self.upload.onprogress({ lengthComputable: true, loaded: 12, total: 12 });
        }
        self.status = 200;
        if (typeof self.onload === 'function') self.onload();
      }, 5);
    }
  }
  env.context.XMLHttpRequest = FakeXHR;
  function node(tag) { return env.document.createElement(tag); }
  const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
  w.ui = {
    root: node('div'), launcher: node('button'), panel: node('section'),
    notice: node('div'), messages: node('div'), error: node('div'),
    form: node('form'), input: { value: '', style: {} }, send: { disabled: false },
    degraded: node('div'), degradedLink: node('a'),
    attachBar: node('div'), attachButton: node('button'), fileInput: node('input'),
    attachStatus: node('span'), uploads: node('div'), pendingList: node('div')
  };
  w.expanded = true;
  w.operationEpoch = 1;
  w.state = 'online';
  w.applyStatusPayload({
    state: 'online', enabled: true, deployment_enabled: true,
    support_email: 'support@ikarao.com', attachments_enabled: true,
    max_image_bytes: 10485760, max_video_bytes: 104857600,
    max_attachments_per_message: 5,
    allowed_mime_types: ['image/png', 'image/jpeg']
  });
  w.applySession({
    csrf_token: 'csrf-p2a', active_conversation_id: 'c1',
    db_epoch: 'epoch-p2a', identity_level: 'anonymous', expires_at: 2000000000
  });
  w.conversation = { id: 'c1', status: 'open', public_state_version: 1 };
  w.renderState();
  assert(w.attachmentsEnabled === true, 'P2A status did not enable attachments');
  assert(w.ui.attachBar.hidden === false, 'P2A attachment bar not shown');
  const postBodies = [];
  let messagePostCount = 0;
  let presignCount = 0;
  let completeCount = 0;
  const urlsRequested = [];
  env.state.handler = function (call) {
    if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
      presignCount += 1;
      const body = JSON.parse(call.body || '{}');
      assert(body.filename === 'photo.png' && body.mime_type === 'image/png' && body.size_bytes === 12,
        'P2A bad presign body: ' + JSON.stringify(body));
      assert(call.init.headers && call.init.headers['X-CSRF-Token'] === 'csrf-p2a',
        'P2A presign missing CSRF header');
      return jsonResponse(200, {
        attachment_id: 'att-p2a-1', storage_backend: 'r2',
        upload_url: 'https://r2.upload.test/bucket/online-chat/conv/c1/att-p2a-1.png?X-Amz-Signature=sig',
        upload_method: 'PUT',
        required_headers: { 'Content-Type': 'image/png', 'Content-Length': '12' },
        expires_at: 1700000300000
      });
    }
    if (call.method === 'POST' && call.url.includes('/attachments/att-p2a-1/complete')) {
      completeCount += 1;
      return jsonResponse(200, {
        id: 'att-p2a-1', filename: 'photo.png', mime_type: 'image/png',
        size_bytes: 12, status: 'ready', visibility: 'public',
        created_at: 1700000000000
      });
    }
    if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
      messagePostCount += 1;
      const body = JSON.parse(call.body || '{}');
      postBodies.push(body);
      if (messagePostCount === 1) return jsonResponse(500, { detail: 'retry me' });
      return jsonResponse(200, {
        db_epoch: 'epoch-p2a',
        message: {
          id: 'm-p2a-1', conversation_id: 'c1', public_seq: 1,
          sender_type: 'visitor', body: body.body || '[Attachment] photo.png',
          created_at: 1700000001000,
          attachments: [{
            id: 'att-p2a-1', filename: 'photo.png', mime_type: 'image/png',
            size_bytes: 12, status: 'ready', visibility: 'public',
            created_at: 1700000000000
          }]
        }
      });
    }
    if (call.method === 'GET' && call.url.includes('/attachments/att-p2a-1/url')) {
      urlsRequested.push(call.url);
      assert(call.init.headers && call.init.headers['X-CSRF-Token'] === 'csrf-p2a',
        'P2A attachment URL missing CSRF header');
      return jsonResponse(200, {
        attachment_id: 'att-p2a-1',
        url: call.url.includes('download=1')
          ? 'https://r2.download.test/photo-download?X-Amz-Signature=sig2'
          : 'https://r2.download.test/photo-inline?X-Amz-Signature=sig1',
        expires_at: 1700000120000, mime_type: 'image/png',
        filename: 'photo.png', size_bytes: 12
      });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };

  await w.handleAttachmentFiles([
    { name: 'photo.png', type: 'image/png', size: 12 }
  ]);
  await waitFor(function () { return xhrs.length === 1; }, 'P2A presign -> XHR PUT');
  assert(xhrs[0].method === 'PUT', 'P2A upload method was not PUT');
  assert(xhrs[0].url.startsWith('https://r2.upload.test/'), 'P2A upload URL wrong');
  assert(xhrs[0].headers['content-type'] === 'image/png', 'P2A missing signed content-type');
  assert(xhrs[0].headers['content-length'] === '12', 'P2A missing signed content-length');
  await waitFor(function () { return w.attachmentUploads.length === 1; }, 'P2A upload entry present');
  assert(w.attachmentUploads[0].progress >= 41, 'P2A progress not tracked');
  assert(w.ui.uploads.children.length === 1, 'P2A progress UI missing');
  await waitFor(function () { return w.pendingAttachments.length === 1; }, 'P2A complete -> pending attachment');
  assert(presignCount === 1 && completeCount === 1, 'P2A presign/complete count wrong');
  assert(xhrs[0].progressEvents.indexOf(41) >= 0 && xhrs[0].progressEvents.indexOf(100) >= 0,
    'P2A XHR progress events missing');
  assert(w.ui.pendingList.children.length === 1, 'P2A pending attachment UI missing');
  assert(w.pendingAttachments[0].id === 'att-p2a-1', 'P2A pending id wrong');

  w.ui.input.value = '';
  w.draftVersion += 1;
  await w.sendMessage();
  assert(messagePostCount === 1, 'P2A first send POST missing');
  assert(w.pendingSend && Array.isArray(w.pendingSend.attachment_ids) &&
    w.pendingSend.attachment_ids[0] === 'att-p2a-1',
    'P2A pendingSend lost attachment_ids after 5xx');
  assert(w.pendingAttachments.length === 1, 'P2A pending attachments lost after 5xx');
  await w.sendMessage();
  assert(messagePostCount === 2, 'P2A retry POST missing');
  assert(postBodies[0].client_msg_id === postBodies[1].client_msg_id,
    'P2A retry changed client_msg_id');
  assert(JSON.stringify(postBodies[0].attachment_ids) === JSON.stringify(postBodies[1].attachment_ids),
    'P2A retry changed attachment_ids');
  assert(postBodies[0].attachment_ids[0] === 'att-p2a-1', 'P2A POST missing attachment_ids');
  await waitFor(function () { return w.pendingAttachments.length === 0; }, 'P2A sent attachments cleared');
  assert(w.pendingSend === null, 'P2A pendingSend not cleared after ACK');

  await waitFor(function () { return urlsRequested.length >= 1; }, 'P2A preview URL request');
  assert(urlsRequested[0].includes('/api/chat/visitor/conversations/c1/attachments/att-p2a-1/url?download=0'),
    'P2A preview URL path wrong: ' + urlsRequested[0]);
  await waitFor(function () {
    function hasTag(list, tag) {
      for (const child of list || []) {
        if (String(child.tagName || '').toUpperCase() === tag) return true;
        if (hasTag(child.children, tag)) return true;
      }
      return false;
    }
    return hasTag(w.ui.messages.children, 'IMG');
  }, 'P2A image preview rendered');
  await w.openAttachmentDownload('c1', { id: 'att-p2a-1', filename: 'photo.png' });
  await waitFor(function () {
    return urlsRequested.some(function (u) { return u.includes('download=1'); });
  }, 'P2A download URL request');
  assert(JSON.stringify(w.messages).indexOf('storage_key') === -1,
    'P2A messages leaked storage_key');
}

async function scenarioP2H03Widget() {
  function setupWidget(options = {}) {
    const env = makeWidgetEnvironment();
    const xhrs = [];
    class FakeXHR {
      constructor() {
        this.upload = {};
        this.headers = {};
        this.status = 0;
        this.method = '';
        this.url = '';
        xhrs.push(this);
      }
      open(method, url) { this.method = method; this.url = url; }
      setRequestHeader(name, value) { this.headers[String(name).toLowerCase()] = String(value); }
      abort() { if (typeof this.onabort === 'function') this.onabort(); }
      send(file) {
        this.file = file;
        const self = this;
        setTimeout(function () {
          if (options.xhrStatus && options.xhrStatus !== 200) {
            self.status = options.xhrStatus;
            if (typeof self.onload === 'function') self.onload();
            return;
          }
          self.status = 200;
          if (typeof self.onload === 'function') self.onload();
        }, 5);
      }
    }
    env.context.XMLHttpRequest = FakeXHR;
    function node(tag) { return env.document.createElement(tag); }
    const w = new env.context.IkaraoChatWidget({ baseUrl: 'https://chat.test' });
    w.ui = {
      root: node('div'), launcher: node('button'), panel: node('section'),
      notice: node('div'), messages: node('div'), error: node('div'),
      form: node('form'), input: { value: '', style: {} }, send: { disabled: false },
      degraded: node('div'), degradedLink: node('a'),
      attachBar: node('div'), attachButton: node('button'), fileInput: node('input'),
      attachStatus: node('span'), uploads: node('div'), pendingList: node('div')
    };
    w.expanded = true;
    w.operationEpoch = 1;
    w.state = 'online';
    w.applyStatusPayload({
      state: 'online', enabled: true, deployment_enabled: true,
      support_email: 'support@ikarao.com', attachments_enabled: true,
      max_image_bytes: 10485760, max_video_bytes: 104857600,
      max_attachments_per_message: 5,
      allowed_mime_types: ['image/png', 'image/jpeg']
    });
    w.applySession({
      csrf_token: 'csrf-p2h03', active_conversation_id: 'c1',
      db_epoch: 'epoch-p2h03', identity_level: 'anonymous', expires_at: 2000000000
    });
    w.conversation = { id: 'c1', status: 'open', public_state_version: 1 };
    w.renderState();
    return { env, w, xhrs };
  }

  // Case 1: closing the panel while presign is in flight must not PUT/complete.
  {
    const { env, w, xhrs } = setupWidget();
    const presignDeferred = deferredResponse();
    let completeCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        return presignDeferred.promise;
      }
      if (call.url.includes('/complete')) {
        completeCalls += 1;
        return jsonResponse(200, {});
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'a.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'POST' && c.url.includes('/attachments/presign');
    }); }, 'P2H03 close presign start');
    w.closePanel({ userInitiated: true });
    presignDeferred.resolve(200, {
      attachment_id: 'att-closed',
      upload_url: 'https://r2.upload.test/closed',
      required_headers: {}
    });
    await flush(10);
    assert(xhrs.length === 0, 'P2H03 widget sent PUT after panel close');
    assert(completeCalls === 0, 'P2H03 widget sent complete after panel close');
    assert(w.attachmentUploads.length === 0, 'P2H03 widget upload entry survived close');
  }

  // Case 2: switching conversations while presign is in flight must not PUT,
  // complete, or display the stale error in the new conversation.
  {
    const { env, w, xhrs } = setupWidget();
    const presignDeferred = deferredResponse();
    let completeCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        return presignDeferred.promise;
      }
      if (call.url.includes('/complete')) {
        completeCalls += 1;
        return jsonResponse(200, {});
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'b.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'POST' && c.url.includes('/attachments/presign');
    }); }, 'P2H03 switch presign start');
    w.applySession({
      csrf_token: 'csrf-p2h03', active_conversation_id: 'c2',
      db_epoch: 'epoch-p2h03', identity_level: 'anonymous', expires_at: 2000000000
    });
    w.conversation = { id: 'c2', status: 'open', public_state_version: 1 };
    w.clearError();
    presignDeferred.resolve(500, { detail: 'stale c1 failure' });
    await flush(10);
    assert(xhrs.length === 0, 'P2H03 widget sent PUT after conversation switch');
    assert(completeCalls === 0, 'P2H03 widget sent complete after conversation switch');
    assert(w.ui.error.hidden === true && w.ui.error.textContent === '',
      'P2H03 widget showed stale presign error in new conversation');
    assert(w.ui.input.value === '' && w.ui.panel.hidden === false,
      'P2H03 widget conversation switch damaged new panel state');
  }

  // Case 3: an upload error arriving after a conversation/timeline switch must
  // not leak into the new conversation's error UI.
  {
    const { env, w, xhrs } = setupWidget({ xhrStatus: 500 });
    let completeCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        return jsonResponse(200, {
          attachment_id: 'att-err',
          upload_url: 'https://r2.upload.test/err',
          required_headers: {}
        });
      }
      if (call.url.includes('/complete')) {
        completeCalls += 1;
        return jsonResponse(200, {});
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'c.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return xhrs.length === 1; }, 'P2H03 stale error PUT start');
    w.applySession({
      csrf_token: 'csrf-p2h03', active_conversation_id: 'c3',
      db_epoch: 'epoch-p2h03', identity_level: 'anonymous', expires_at: 2000000000
    });
    w.conversation = { id: 'c3', status: 'open', public_state_version: 1 };
    w.clearError();
    await new Promise(function (resolve) { setTimeout(resolve, 20); });
    await flush(8);
    assert(completeCalls === 0, 'P2H03 sent complete after failed PUT');
    assert(w.ui.error.hidden === true && w.ui.error.textContent === '',
      'P2H03 stale upload error polluted new conversation');
  }

  // Case 4: /complete reads the latest CSRF after an identity/session rotation.
  {
    const { env, w } = setupWidget();
    const presignDeferred = deferredResponse();
    let completeHeaders = null;
    let completeCalls = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        return presignDeferred.promise;
      }
      if (call.url.includes('/complete')) {
        completeCalls += 1;
        completeHeaders = call.init.headers || {};
        return jsonResponse(200, {
          id: 'att-csrf', filename: 'd.png', mime_type: 'image/png',
          size_bytes: 12, status: 'ready', visibility: 'public'
        });
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'd.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return env.fetchCalls.some(function (c) {
      return c.method === 'POST' && c.url.includes('/attachments/presign');
    }); }, 'P2H03 CSRF presign start');
    w.applySession({
      csrf_token: 'csrf-rotated', active_conversation_id: 'c1',
      db_epoch: 'epoch-p2h03', identity_level: 'anonymous', expires_at: 2000000000
    });
    presignDeferred.resolve(200, {
      attachment_id: 'att-csrf',
      upload_url: 'https://r2.upload.test/csrf',
      required_headers: {}
    });
    await waitFor(function () { return completeCalls === 1; }, 'P2H03 complete with rotated CSRF');
    assert(completeHeaders['X-CSRF-Token'] === 'csrf-rotated',
      'P2H03 complete reused stale CSRF: ' + JSON.stringify(completeHeaders));
    await waitFor(function () { return w.pendingAttachments.length === 1; },
      'P2H03 rotated CSRF pending attachment');
  }

  // Case 5: 410 ATTACHMENTS_DISABLED hides only attachments; text chat stays usable.
  {
    const { env, w } = setupWidget();
    let presignCalls = 0;
    let messagePosts = 0;
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        presignCalls += 1;
        return jsonResponse(410, { code: 'ATTACHMENTS_DISABLED', detail: '附件功能暂未开放' });
      }
      if (call.method === 'POST' && call.url.includes('/conversations/c1/messages')) {
        messagePosts += 1;
        return jsonResponse(200, {
          db_epoch: 'epoch-p2h03',
          message: {
            id: 'm-410-ok', conversation_id: 'c1', public_seq: 1,
            sender_type: 'visitor', body: 'still chatting', created_at: 1700000000000
          }
        });
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'e.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return presignCalls === 1 && w.attachmentsEnabled === false; },
      'P2H03 attachments disabled');
    await flush(6);
    assert(w.state === 'online', 'P2H03 ATTACHMENTS_DISABLED disabled chat state');
    assert(w.expanded === true && w.ui.panel.hidden === false,
      'P2H03 ATTACHMENTS_DISABLED closed chat panel');
    assert(w.ui.attachBar.hidden === true, 'P2H03 attachment bar not hidden');
    assert(String(w.ui.error.textContent || '').indexOf('附件功能暂未开放') >= 0,
      'P2H03 attachment disabled prompt missing');
    w.ui.input.value = 'still chatting';
    w.draftVersion += 1;
    await w.sendMessage();
    assert(messagePosts === 1, 'P2H03 text chat broken after ATTACHMENTS_DISABLED');
    assert(w.state === 'online' && w.ui.panel.hidden === false,
      'P2H03 text chat panel unavailable after ATTACHMENTS_DISABLED');
  }

  // Case 6: 410 FEATURE_DISABLED still fully disables/closes the chat panel.
  {
    const { env, w } = setupWidget();
    env.state.handler = function (call) {
      if (call.method === 'POST' && call.url.includes('/conversations/c1/attachments/presign')) {
        return jsonResponse(410, { code: 'FEATURE_DISABLED', detail: '在线聊天当前已关闭' });
      }
      return jsonResponse(404, {});
    };
    await w.handleAttachmentFiles([{ name: 'f.png', type: 'image/png', size: 12 }]);
    await waitFor(function () { return w.state === 'disabled'; }, 'P2H03 FEATURE_DISABLED state');
    assert(w.expanded === false, 'P2H03 FEATURE_DISABLED did not close panel');
    assert(w.ui.panel.hidden === true, 'P2H03 FEATURE_DISABLED panel still visible');
  }
}

const scenarios = {
  H03: scenarioH03,
  H04_WIDGET: scenarioH04Widget,
  H05: scenarioH05,
  H06: scenarioH06,
  R2_H01: scenarioR2H01,
  R3_H01: scenarioR3H01,
  R4_M01: scenarioR4M01,
  R5_M01: scenarioR5M01,
  P2A_WIDGET: scenarioP2AWidget,
  P2H03_WIDGET: scenarioP2H03Widget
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
