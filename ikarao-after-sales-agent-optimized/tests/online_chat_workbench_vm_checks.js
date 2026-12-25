'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SOURCE = fs.readFileSync(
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

function delay(ms) {
  return new Promise(function (resolve) { setTimeout(resolve, ms); });
}

async function flush(rounds = 6) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
    await new Promise(function (resolve) { setImmediate(resolve); });
  }
}

function createElement(tag) {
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
    getAttribute(key) { return Object.prototype.hasOwnProperty.call(this.attributes, key) ? this.attributes[key] : null; },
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
    },
    click() {
      if (typeof this.onclick === 'function') return this.onclick({ target: this });
      this.dispatchEvent({ type: 'click', target: this });
    }
  };
  return node;
}

function makeEnvironment() {
  const elements = new Map();
  const ids = [
    'chat-view', 'online-chat-entry', 'online-chat-unread', 'chat-unread-count',
    'chat-disabled-banner', 'chat-disabled-text', 'chat-degraded-banner',
    'chat-degraded-text', 'chat-list', 'chat-messages', 'chat-thread-title',
    'chat-thread-status', 'chat-thread-assignment', 'chat-waiting',
    'chat-status-line', 'chat-reply-state', 'chat-body', 'chat-visibility',
    'chat-send', 'chat-claim', 'chat-release', 'chat-close', 'chat-reopen',
    'chat-transfer', 'chat-colleague-select', 'chat-transfer-reason',
    'chat-refresh', 'chat-recheck', 'chat-recovery-recheck',
    'chat-sound-toggle', 'chat-notify-toggle', 'chat-load-more',
    'chat-load-earlier', 'chat-attach-area', 'chat-attach-input',
    'chat-attach-button', 'chat-attach-status', 'chat-attachment-progress',
    'chat-pending-attachments'
  ];
  for (const id of ids) {
    const tag = (id === 'chat-visibility' || id === 'chat-colleague-select')
      ? 'select' : (id === 'chat-attach-input' ? 'input' : 'div');
    const node = createElement(tag);
    node.id = id;
    node._elements = elements;
    if (id === 'chat-attach-input') node.files = [];
    elements.set(id, node);
  }
  elements.get('chat-attach-area').hidden = true;
  elements.get('chat-attach-input').accept = '';
  elements.get('chat-view').hidden = false;
  elements.get('chat-disabled-banner').hidden = true;
  elements.get('chat-degraded-banner').hidden = true;
  elements.get('chat-load-more').hidden = true;
  elements.get('chat-load-earlier').hidden = true;
  elements.get('chat-visibility').value = 'public';
  const workspace = createElement('div');
  const documentListeners = {};
  const windowListeners = {};
  const document = {
    hidden: false,
    visibilityState: 'visible',
    getElementById(id) { return elements.get(id) || null; },
    createElement(tag) {
      const node = createElement(tag);
      node._elements = elements;
      return node;
    },
    querySelectorAll() { return []; },
    querySelector(selector) { return selector === '.workspace' ? workspace : null; },
    addEventListener(type, fn) {
      (documentListeners[type] = documentListeners[type] || []).push(fn);
    },
    dispatchEvent(event) {
      for (const fn of documentListeners[event.type] || []) fn.call(document, event);
    }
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
    triggerError() {
      if (typeof this.onerror === 'function') this.onerror({});
    }
  }
  const timers = new Map();
  let timerSeq = 1;
  const fetchCalls = [];
  const xhrs = [];
  const state = { handler: null };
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
        self.progressEvents.push(50);
        self.upload.onprogress({ lengthComputable: true, loaded: 6, total: 12 });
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
  const context = {
    console,
    document,
    AbortController,
    EventSource: FakeEventSource,
    XMLHttpRequest: FakeXHR,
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
        body: parsedBody,
        signal: options.signal || null
      };
      fetchCalls.push(record);
      const handler = state.handler;
      if (!handler) return Promise.resolve(jsonResponse(500, { detail: 'no handler' }));
      return Promise.resolve().then(function () { return handler(record); });
    },
    crypto: {
      randomUUID() {
        return 'uuid-' + (timerSeq++);
      }
    },
    Option: function Option(text, value) {
      this.text = text;
      this.value = value === undefined ? '' : String(value);
    }
  };
  context.window = context;
  context.globalThis = context;
  context.self = context;
  context.addEventListener = function (type, fn) {
    (windowListeners[type] = windowListeners[type] || []).push(fn);
  };
  context.URL = URL;
  context.location = { href: 'https://workbench.example.com/workbench' };
  vm.createContext(context);
  vm.runInContext(SOURCE, context, { filename: 'workbench_online_chat.js' });
  return {
    context,
    elements,
    document,
    eventSources,
    fetchCalls,
    xhrs,
    state,
    timers,
    runTimers(ms) {
      for (const [id, timer] of Array.from(timers.entries())) {
        if (timer.interval) continue;
        if (ms === undefined || timer.ms === ms) {
          timers.delete(id);
          timer.fn.apply(null, timer.args);
        }
      }
    }
  };
}

function rowFor(env, conversationId) {
  const list = env.elements.get('chat-list');
  return list.children.find(function (child) {
    return child.dataset && child.dataset.conversationId === conversationId;
  });
}

function clickRow(env, conversationId) {
  const row = rowFor(env, conversationId);
  assert(row, 'row not found: ' + conversationId);
  row.dispatchEvent({ type: 'click' });
}

function setVisibility(env, value) {
  const select = env.elements.get('chat-visibility');
  select.value = value;
  assert(typeof select.onchange === 'function', 'visibility onchange not bound');
  select.onchange();
}

function userFixture() {
  return { id: 'u1', username: 'alice', name: 'Alice', role: 'staff' };
}

function summaryOnline() {
  return {
    enabled: true,
    state: 'online',
    deployment_enabled: true,
    reason: '',
    counts: { unassigned: 0, mine: 0, all: 0, closed: 0, unread: 0 }
  };
}

function conversationFixture(id, overrides) {
  return Object.assign({
    id: id,
    visitor_id: 'visitor-' + id,
    status: 'open',
    version: 1,
    assigned_agent_id: 'u1',
    assigned_agent_username: 'alice',
    waiting_since: null,
    last_message_seq: 0,
    last_public_seq: 0,
    unread_count: 0,
    last_message_preview: ''
  }, overrides || {});
}

async function waitFor(predicate, label, timeoutMs = 2000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    if (predicate()) return;
    await flush(2);
    await delay(2);
  }
  throw new Error('timeout waiting for ' + (label || 'condition'));
}

async function scenarioB01() {
  const env = makeEnvironment();
  const user = userFixture();
  const A = conversationFixture('A', { last_message_seq: 1 });
  const B = conversationFixture('B', { version: 2, last_message_seq: 0 });
  let deferBDetail = false;
  let slowSendDeferred = null;
  const detailBDeferred = deferredResponse();
  let detailBResolved = false;
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 5,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [A, B],
        counts: { unassigned: 0, mine: 2, all: 2, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/A')) {
      return jsonResponse(200, {
        conversation: conversationFixture('A', { last_message_seq: 1 }),
        messages: [{
          id: 'msg-a1', conversation_id: 'A', seq: 1, public_seq: 1,
          sender_type: 'visitor', visibility: 'public', body: 'visitor A first',
          created_at: 1700000000000
        }],
        assignment: { id: 'assign-a', agent_id: 'u1', status: 'active' },
        has_more: false
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/B')) {
      if (url.includes('/messages')) {
        if (call.body && call.body.body === 'slow message') {
          slowSendDeferred = deferredResponse();
          return slowSendDeferred.promise;
        }
        return jsonResponse(200, {
          message: {
            id: 'msg-b-send', conversation_id: 'B', seq: 1, public_seq: 1,
            sender_type: 'agent', visibility: 'public', body: call.body.body,
            created_at: 1700000001000
          },
          duplicate: false,
          conversation_version: 3,
          delivered_to_visitor: true
        });
      }
      if (deferBDetail && !detailBResolved) {
        return detailBDeferred.promise;
      }
      return jsonResponse(200, {
        conversation: conversationFixture('B', { version: 2, last_message_seq: 0 }),
        messages: [],
        assignment: null,
        has_more: false
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, {
        items: [A, B],
        next_cursor: null,
        db_epoch: 'epoch-1'
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, 'A'); }, 'initial bootstrap');
  clickRow(env, 'A');
  await waitFor(function () { return env.context.workbenchOnlineChat && env.elements.get('chat-send').disabled === false; }, 'A detail bound');

  const body = env.elements.get('chat-body');
  body.value = 'draft for A public';
  setVisibility(env, 'internal');
  assert(body.value === '', 'public draft leaked into internal visibility');
  body.value = 'A internal note';
  setVisibility(env, 'public');
  assert(body.value === 'draft for A public', 'public draft was not restored');
  setVisibility(env, 'internal');
  assert(body.value === 'A internal note', 'internal draft was not restored');
  setVisibility(env, 'public');
  assert(body.value === 'draft for A public', 'public draft not restored second time');

  deferBDetail = true;
  clickRow(env, 'B');
  assert(env.elements.get('chat-body').value === '', 'old conversation draft was not cleared on switch');
  assert(env.elements.get('chat-thread-title').textContent === '正在加载会话…', 'old conversation was not detached immediately');
  for (const id of ['chat-send', 'chat-claim', 'chat-release', 'chat-close', 'chat-transfer', 'chat-reopen']) {
    assert(env.elements.get(id).disabled === true, id + ' was not disabled during detail load');
  }
  body.value = 'blocked while loading';
  env.elements.get('chat-send').onclick();
  await flush(3);
  assert(!env.fetchCalls.some(function (c) { return c.method === 'POST' && c.url.includes('/messages'); }),
    'send was dispatched while target conversation was still loading');
  body.value = '';
  detailBDeferred.resolve(200, {
    conversation: conversationFixture('B', { version: 2, last_message_seq: 0 }),
    messages: [],
    assignment: null,
    has_more: false
  });
  detailBResolved = true;
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'B detail bound');

  body.value = 'hello B';
  env.elements.get('chat-send').onclick();
  await flush(10);
  const sendB = env.fetchCalls.find(function (c) { return c.method === 'POST' && c.url.includes('/conversations/B/messages'); });
  assert(sendB, 'send for B was not issued');
  assert(!env.fetchCalls.some(function (c) { return c.method === 'POST' && c.url.includes('/conversations/A/messages'); }),
    'message was sent to A after selecting B');
  assert(body.value === '', 'input not cleared after successful B send');

  body.value = 'slow message';
  env.elements.get('chat-send').onclick();
  await waitFor(function () { return Boolean(slowSendDeferred); }, 'deferred B send');
  body.value = '';
  clickRow(env, 'A');
  await waitFor(function () { return env.elements.get('chat-thread-title').textContent.includes('tor-A'); }, 'A rebound');
  assert(body.value === 'draft for A public', 'A draft was not restored after switching back');
  body.value = 'new A draft';
  slowSendDeferred.resolve(200, {
    message: {
      id: 'msg-b-slow', conversation_id: 'B', seq: 2, public_seq: 2,
      sender_type: 'agent', visibility: 'public', body: 'slow message',
      created_at: 1700000002000
    },
    duplicate: false,
    conversation_version: 4,
    delivered_to_visitor: true
  });
  await flush(12);
  assert(body.value === 'new A draft', 'late send response cleared the new conversation input');
  const messageText = env.elements.get('chat-messages').children.map(function (c) { return c.textContent; }).join('|');
  assert(!messageText.includes('slow message'), 'late send response wrote old conversation message into A');

  body.value = 'unsaved before close';
  env.context.workbenchOnlineChat.close();
  assert(body.value === '', 'close did not clear editor');
  assert(env.eventSources[0].closed === true, 'close did not close SSE');
  assert(env.elements.get('chat-send').disabled === true, 'close did not disable send');
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 2 && rowFor(env, 'A'); }, 'reinit bootstrap');
  clickRow(env, 'A');
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'A detail after reinit');
  assert(body.value === '', 'drafts survived close/re-login');

  deferBDetail = false;
  detailBResolved = false;
  deferBDetail = true;
  const beforeDetailCalls = env.fetchCalls.filter(function (c) { return c.url.startsWith('/api/chat/agent/conversations/B?'); }).length;
  clickRow(env, 'B');
  await waitFor(function () {
    return env.fetchCalls.filter(function (c) { return c.url.startsWith('/api/chat/agent/conversations/B?'); }).length > beforeDetailCalls;
  }, 'inflight B detail');
  const inflight = env.fetchCalls.filter(function (c) { return c.url.startsWith('/api/chat/agent/conversations/B?'); }).pop();
  assert(inflight.signal && inflight.signal.aborted === false, 'detail signal missing');
  clickRow(env, 'A');
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'A rebind after aborting B detail');
  assert(inflight.signal.aborted === true, 'switching conversation did not abort previous detail request');
  clickRow(env, 'B');
  await waitFor(function () {
    return env.fetchCalls.filter(function (c) { return c.url.startsWith('/api/chat/agent/conversations/B?'); }).length > beforeDetailCalls + 1;
  }, 'second inflight B detail');
  const secondInflight = env.fetchCalls.filter(function (c) { return c.url.startsWith('/api/chat/agent/conversations/B?'); }).pop();
  assert(secondInflight.signal && secondInflight.signal.aborted === false, 'second detail signal missing');
  body.value = 'temporary';
  env.context.workbenchOnlineChat.close();
  assert(secondInflight.signal.aborted === true, 'close did not abort in-flight detail request');
  assert(body.value === '', 'close after detail did not clear editor');
}

async function scenarioH04Workbench() {
  const env = makeEnvironment();
  const user = userFixture();
  let bootstrapCount = 0;
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      bootstrapCount += 1;
      if (bootstrapCount === 1) {
        return jsonResponse(200, {
          snapshot_event_id: 10,
          db_epoch: 'epoch-1',
          state: 'online',
          items: [],
          counts: { unassigned: 0, mine: 0, all: 0, closed: 0, unread: 0 }
        });
      }
      return jsonResponse(200, {
        snapshot_event_id: 20,
        db_epoch: 'epoch-2',
        state: 'online',
        items: [],
        counts: { unassigned: 0, mine: 0, all: 0, closed: 0, unread: 0 }
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    if (url.startsWith('/review/online-chat/status')) {
      return jsonResponse(200, { enabled: true, state: 'online', deployment_enabled: true, reason: '' });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1; }, 'initial SSE');
  const es1 = env.eventSources[0];
  assert(es1.url.includes('after_event_id=10'), 'initial SSE cursor mismatch: ' + es1.url);

  es1.emit('state.changed', {
    event_id: 11,
    event_type: 'state.changed',
    state: 'offline_message',
    mode: 'offline_message',
    reason: ''
  });
  await flush(4);
  assert(es1.closed === false, 'online -> offline_message closed the SSE');
  assert(env.eventSources.length === 1, 'online -> offline_message reconnected SSE');

  es1.triggerError();
  env.runTimers(1000);
  await waitFor(function () { return env.eventSources.length === 2; }, 'reconnect SSE after offline');
  const es2 = env.eventSources[1];
  assert(es2.url.includes('after_event_id=11'), 'state.changed event_id did not advance cursor first: ' + es2.url);

  es2.emit('state.changed', {
    event_id: 12,
    event_type: 'state.changed',
    state: 'disabled',
    mode: 'disabled',
    reason: 'maintenance'
  });
  await flush(4);
  assert(es2.closed === true, 'disabled state did not close SSE');
  assert(env.eventSources.length === 2, 'disabled state created an unexpected SSE');
  assert(env.elements.get('chat-disabled-banner').hidden === false, 'disabled banner not shown');
  assert(env.elements.get('chat-send').disabled === true, 'disabled state did not disable send');

  await env.context.workbenchOnlineChat.recheck();
  await waitFor(function () { return env.eventSources.length === 3; }, 'recovery bootstrap SSE');
  const es3 = env.eventSources[2];
  assert(bootstrapCount === 2, 'recovery did not perform a full bootstrap');
  assert(es3.url.includes('after_event_id=20'), 'recovery did not use fresh snapshot_event_id: ' + es3.url);
  assert(es3.url.includes('db_epoch=epoch-2'), 'recovery did not use fresh db_epoch: ' + es3.url);
  assert(!es3.url.includes('after_event_id=12'), 'recovery replayed stale disabled cursor');
}

async function scenarioM03Workbench() {
  const env = makeEnvironment();
  const user = userFixture();
  const C = conversationFixture('C', { version: 1, last_message_seq: 6, last_public_seq: 6 });
  const D = conversationFixture('D', { version: 1, last_message_seq: 0 });
  let listPageCalls = 0;
  let readCalls = 0;
  let detailCalls = 0;
  let lastReadBody = null;
  let lastSendBody = null;
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 5,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [C],
        next_cursor: '2',
        counts: { unassigned: 0, mine: 1, all: 2, closed: 0, unread: 0 }
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      listPageCalls += 1;
      if (url.includes('cursor=2')) {
        return jsonResponse(200, { items: [D], next_cursor: null, db_epoch: 'epoch-1' });
      }
      return jsonResponse(200, { items: [C], next_cursor: '2', db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/conversations/C/read')) {
      readCalls += 1;
      lastReadBody = call.body;
      return jsonResponse(200, { last_read_seq: call.body.last_read_seq, unread_count: 0 });
    }
    if (url.startsWith('/api/chat/agent/conversations/C/messages')) {
      lastSendBody = call.body;
      return jsonResponse(200, {
        message: {
          id: 'agent-reply-1', conversation_id: 'C', seq: 9, public_seq: 9,
          sender_type: 'agent', visibility: 'public', body: call.body.body,
          created_at: 1700000090000
        },
        duplicate: false,
        conversation_version: Number(call.body.expected_version) + 1,
        delivered_to_visitor: true
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/C')) {
      detailCalls += 1;
      if (url.includes('before_seq=5')) {
        return jsonResponse(200, {
          conversation: conversationFixture('C', { version: 1, last_message_seq: 6, last_public_seq: 6 }),
          messages: [{
            id: 'm4', conversation_id: 'C', seq: 4, public_seq: 4,
            sender_type: 'visitor', visibility: 'public', body: 'four',
            created_at: 1700000004000
          }],
          assignment: null,
          has_more: false
        });
      }
      if (url.includes('before_seq=')) {
        return jsonResponse(200, {
          conversation: conversationFixture('C', { version: 1, last_message_seq: 6, last_public_seq: 6 }),
          messages: [],
          assignment: null,
          has_more: false
        });
      }
      return jsonResponse(200, {
        conversation: conversationFixture('C', { version: 1, last_message_seq: 6, last_public_seq: 6 }),
        messages: [
          { id: 'm5', conversation_id: 'C', seq: 5, public_seq: 5, sender_type: 'visitor', visibility: 'public', body: 'five', created_at: 1700000005000 },
          { id: 'm6', conversation_id: 'C', seq: 6, public_seq: 6, sender_type: 'agent', visibility: 'public', body: 'six', created_at: 1700000006000 }
        ],
        assignment: null,
        has_more: true
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, 'C'); }, 'M03 bootstrap');
  assert(env.elements.get('chat-load-more').hidden === false, 'load-more button not shown with next_cursor');
  env.elements.get('chat-load-more').onclick();
  await waitFor(function () { return Boolean(rowFor(env, 'D')); }, 'load more conversations');
  assert(env.fetchCalls.some(function (c) { return c.url.startsWith('/api/chat/agent/conversations?') && c.url.includes('cursor=2'); }),
    'load-more did not request next cursor');
  assert(env.elements.get('chat-load-more').hidden === true, 'load-more still visible after exhausted cursor');

  clickRow(env, 'C');
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'C bound');
  assert(env.elements.get('chat-load-earlier').hidden === false, 'load-earlier button not shown for has_more');
  env.elements.get('chat-load-earlier').onclick();
  await waitFor(function () { return env.elements.get('chat-messages').children.length === 3; }, 'load earlier messages');
  assert(env.fetchCalls.some(function (c) { return c.url.includes('/conversations/C?') && c.url.includes('before_seq=5'); }),
    'load-earlier did not request before_seq');
  assert(env.elements.get('chat-load-earlier').hidden === true, 'load-earlier still visible after exhausted history');

  const es = env.eventSources[0];
  es.emit('message.created', {
    event_id: 6,
    event_type: 'message.created',
    conversation_id: 'C',
    conversation_version: 2,
    waiting_since: 1700000080000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 7,
    last_message_seq: 7,
    message: {
      id: 'm7', conversation_id: 'C', seq: 7, public_seq: 7,
      sender_type: 'visitor', visibility: 'public', body: 'new visitor message',
      created_at: 1700000007000
    }
  });
  await flush(6);
  assert(env.elements.get('chat-waiting').hidden === false, 'waiting_since was not updated from event payload');
  const body = env.elements.get('chat-body');
  body.value = 'reply after realtime event';
  env.elements.get('chat-send').onclick();
  await waitFor(function () { return Boolean(lastSendBody); }, 'send after realtime event');
  assert(lastSendBody.expected_version === 2,
    'send used stale conversation version: ' + JSON.stringify(lastSendBody));
  await flush(8);

  const readsBeforeHidden = readCalls;
  env.document.visibilityState = 'hidden';
  env.document.hidden = true;
  es.emit('message.created', {
    event_id: 7,
    event_type: 'message.created',
    conversation_id: 'C',
    conversation_version: 4,
    waiting_since: 1700000080000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 8,
    last_message_seq: 8,
    message: {
      id: 'm8', conversation_id: 'C', seq: 8, public_seq: 8,
      sender_type: 'visitor', visibility: 'public', body: 'hidden visitor message',
      created_at: 1700000008000
    }
  });
  await flush(8);
  assert(readCalls === readsBeforeHidden, 'hidden page marked message as read');
  await env.context.workbenchOnlineChat.refresh();
  await flush(6);
  assert(readCalls === readsBeforeHidden, 'hidden silent refresh marked message as read');
  env.document.visibilityState = 'visible';
  env.document.hidden = false;
  env.document.dispatchEvent({ type: 'visibilitychange' });
  await waitFor(function () { return readCalls > readsBeforeHidden; }, 'read catch-up on visible');
  assert(lastReadBody && lastReadBody.last_read_seq === 8,
    'visibility catch-up read seq mismatch: ' + JSON.stringify(lastReadBody));

  const beforeDetail = detailCalls;
  es.emit('message.created', {
    event_id: 8,
    event_type: 'message.created',
    conversation_id: 'C',
    message: {
      id: 'm9', conversation_id: 'C', seq: 9, public_seq: 9,
      sender_type: 'visitor', visibility: 'public', body: 'missing version payload',
      created_at: 1700000009000
    }
  });
  await waitFor(function () { return detailCalls > beforeDetail; }, 'detail refresh on missing version');
}

async function scenarioR2H02() {
  const env = makeEnvironment();
  const user = userFixture();
  const B = conversationFixture('B', {
    version: 1, last_message_seq: 0, last_public_seq: 0, unread_count: 0
  });
  const detailDeferred = deferredResponse();
  let detailCalls = 0;
  const readBodies = [];
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 5,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [B],
        counts: { unassigned: 0, mine: 1, all: 1, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [B], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/conversations/B/read')) {
      readBodies.push(call.body);
      return jsonResponse(200, {
        last_read_seq: call.body.last_read_seq,
        unread_count: 0
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/B?')) {
      detailCalls += 1;
      return detailDeferred.promise;
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, 'B'); }, 'H02 bootstrap');
  const es = env.eventSources[0];
  clickRow(env, 'B');
  await waitFor(function () { return detailCalls === 1; }, 'H02 detail request');

  // First SSE message arrives while the old detail snapshot is still pending.
  es.emit('message.created', {
    event_id: 6,
    event_type: 'message.created',
    conversation_id: 'B',
    conversation_version: 2,
    waiting_since: 1700000000000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 1,
    last_message_seq: 1,
    message: {
      id: 'b1', conversation_id: 'B', seq: 1, public_seq: 1,
      sender_type: 'visitor', visibility: 'public', body: 'first B message',
      created_at: 1700000001000
    }
  });
  await flush(4);
  assert(env.elements.get('chat-messages').children.filter(function (child) {
    return String(child.className || '').includes('chat-message');
  }).length === 0,
    'message displayed before pending detail resolved');
  assert(readBodies.length === 0, 'read sent while detail was still loading');

  detailDeferred.resolve(200, {
    conversation: conversationFixture('B', {
      version: 1, last_message_seq: 0, last_public_seq: 0, unread_count: 0
    }),
    messages: [],
    assignment: null,
    has_more: false
  });
  await waitFor(function () {
    return env.elements.get('chat-send').disabled === false &&
      env.elements.get('chat-messages').children.length === 1;
  }, 'H02 detail merged pending SSE');
  await waitFor(function () { return readBodies.length >= 1; }, 'H02 first read');
  assert(readBodies.every(function (body) { return body.last_read_seq === 1; }),
    'read watermark jumped past displayed first message: ' + JSON.stringify(readBodies));
  const beforeSecond = readBodies.length;

  es.emit('message.created', {
    event_id: 7,
    event_type: 'message.created',
    conversation_id: 'B',
    conversation_version: 3,
    waiting_since: 1700000000000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 2,
    last_message_seq: 2,
    message: {
      id: 'b2', conversation_id: 'B', seq: 2, public_seq: 2,
      sender_type: 'visitor', visibility: 'public', body: 'second B message',
      created_at: 1700000002000
    }
  });
  await waitFor(function () { return readBodies.length > beforeSecond; }, 'H02 second read');
  await flush(6);
  function collectText(node) {
    if (!node) return '';
    let text = String(node.textContent || '');
    for (const child of node.children || []) {
      text += '|' + collectText(child);
    }
    return text;
  }
  const messageText = env.elements.get('chat-messages').children
    .map(function (child) { return collectText(child); })
    .join('|');
  assert(messageText.includes('first B message') && messageText.includes('second B message'),
    'stale snapshot lost SSE messages: ' + messageText);
  assert(readBodies[readBodies.length - 1].last_read_seq === 2,
    'continuous read did not reach seq 2: ' + JSON.stringify(readBodies));
  assert(readBodies.every(function (body) { return body.last_read_seq <= 2; }),
    'read watermark exceeded displayed messages: ' + JSON.stringify(readBodies));
}

async function scenarioR2M01() {
  const env = makeEnvironment();
  const user = userFixture();
  const A = conversationFixture('A', { version: 1, last_message_seq: 0 });
  const B = conversationFixture('B', { version: 1, last_message_seq: 0 });
  const sendDeferred = deferredResponse();
  let sendStarted = false;
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 5,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [A, B],
        counts: { unassigned: 0, mine: 2, all: 2, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [A, B], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/conversations/A/messages')) {
      sendStarted = true;
      return sendDeferred.promise;
    }
    if (url.startsWith('/api/chat/agent/conversations/A?')) {
      return jsonResponse(200, {
        conversation: A,
        messages: [],
        assignment: null,
        has_more: false
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/B?')) {
      return jsonResponse(200, {
        conversation: B,
        messages: [],
        assignment: null,
        has_more: false
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, 'A'); }, 'M01 bootstrap');
  clickRow(env, 'A');
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'M01 A bound');
  const body = env.elements.get('chat-body');
  const colleague = env.elements.get('chat-colleague-select');
  const reason = env.elements.get('chat-transfer-reason');
  body.value = 'first text';
  assert(typeof body.oninput === 'function', 'editor oninput not bound');
  body.oninput();
  env.elements.get('chat-send').onclick();
  await waitFor(function () { return sendStarted; }, 'M01 deferred send');
  body.value = 'second unsent draft';
  body.oninput();
  sendDeferred.resolve(200, {
    message: {
      id: 'sent-a', conversation_id: 'A', seq: 1, public_seq: 1,
      sender_type: 'agent', visibility: 'public', body: 'first text',
      created_at: 1700000001000
    },
    duplicate: false,
    conversation_version: 2,
    delivered_to_visitor: true
  });
  await flush(10);
  assert(body.value === 'second unsent draft',
    'late send success cleared newer editor input: ' + JSON.stringify(body.value));

  colleague.value = 'u2';
  reason.value = 'handoff reason';
  clickRow(env, 'B');
  await waitFor(function () { return env.elements.get('chat-send').disabled === false; }, 'M01 B bound');
  assert(colleague.value === '', 'transfer colleague select survived conversation switch');
  assert(reason.value === '', 'transfer reason survived conversation switch');

  colleague.value = 'u2';
  reason.value = 'another handoff';
  env.context.workbenchOnlineChat.close();
  assert(colleague.value === '', 'transfer colleague select survived close');
  assert(reason.value === '', 'transfer reason survived close');
}

async function scenarioR3H02() {
  function collectText(node) {
    if (!node) return '';
    let text = String(node.textContent || '');
    for (const child of node.children || []) text += '|' + collectText(child);
    return text;
  }
  const env = makeEnvironment();
  const user = userFixture();
  const A = conversationFixture('A', { version: 1, last_message_seq: 0 });
  const B = conversationFixture('B', { version: 1, last_message_seq: 0, unread_count: 0 });
  const detailB = deferredResponse();
  const detailA = deferredResponse();
  let notifications = 0;
  env.context.Notification = function (title, options) {
    notifications += 1;
    this.title = title;
    this.options = options;
  };
  env.context.Notification.permission = 'granted';
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 10,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [A, B],
        counts: { unassigned: 0, mine: 2, all: 2, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [A, B], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/conversations/B/read')) {
      return jsonResponse(200, { last_read_seq: call.body.last_read_seq, unread_count: 0 });
    }
    if (url.startsWith('/api/chat/agent/conversations/B?')) {
      return detailB.promise;
    }
    if (url.startsWith('/api/chat/agent/conversations/A?')) {
      return detailA.promise;
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: { unread: 1 } });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, 'B'); }, 'R3_H02 bootstrap');
  const notifyToggle = env.elements.get('chat-notify-toggle');
  notifyToggle.checked = true;
  notifyToggle.onchange();
  const es = env.eventSources[0];
  assert(es.url.includes('after_event_id=10'), 'R3_H02 initial cursor wrong: ' + es.url);
  clickRow(env, 'B');
  await waitFor(function () { return env.elements.get('chat-thread-title').textContent.includes('正在加载'); }, 'R3_H02 B detail loading');
  es.emit('message.created', {
    event_id: 11,
    event_type: 'message.created',
    conversation_id: 'B',
    conversation_version: 2,
    waiting_since: 1700000000000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 1,
    last_message_seq: 1,
    message: {
      id: 'b1', conversation_id: 'B', seq: 1, public_seq: 1,
      sender_type: 'visitor', visibility: 'public', body: 'B unread preview',
      created_at: 1700000001000
    }
  });
  await flush(4);
  const rowB = rowFor(env, 'B');
  assert(collectText(rowB).includes('B unread preview'),
    'R3_H02 B list preview not updated during detail load: ' + collectText(rowB));
  assert(collectText(rowB).includes('1'),
    'R3_H02 B list unread badge not updated: ' + collectText(rowB));
  assert(env.elements.get('online-chat-unread').textContent === '1',
    'R3_H02 total unread badge not updated: ' + env.elements.get('online-chat-unread').textContent);
  assert(notifications === 1, 'R3_H02 notification not triggered: ' + notifications);

  // Switch to A before B detail resolves: pending buffer is dropped but the
  // list preview/unread/alert state for B must remain.
  clickRow(env, 'A');
  detailA.resolve(200, {
    conversation: conversationFixture('A', { version: 1, last_message_seq: 0 }),
    messages: [],
    assignment: null,
    has_more: false,
    agent_last_read_seq: 0,
    has_unloaded_unread: false
  });
  await waitFor(function () { return env.elements.get('chat-thread-title').textContent.includes('访客'); }, 'R3_H02 A selected');
  await flush(6);
  const rowBAfter = rowFor(env, 'B');
  assert(collectText(rowBAfter).includes('B unread preview'),
    'R3_H02 B preview lost after switch: ' + collectText(rowBAfter));
  assert(collectText(rowBAfter).includes('1'),
    'R3_H02 B unread lost after switch: ' + collectText(rowBAfter));

  // Reconnect must resume after event 11 (already consumed) while keeping
  // the unread reminder that was applied to the list.
  es.triggerError();
  env.runTimers();
  await waitFor(function () { return env.eventSources.length >= 2; }, 'R3_H02 SSE reconnect');
  const reconnected = env.eventSources[env.eventSources.length - 1];
  assert(reconnected.url.includes('after_event_id=11'),
    'R3_H02 reconnect cursor wrong: ' + reconnected.url);
  assert(collectText(rowFor(env, 'B')).includes('B unread preview'),
    'R3_H02 B reminder lost after reconnect');

  // Detail failure path: list metadata already applied must survive failure
  // and switching back to the conversation.
  const env2 = makeEnvironment();
  const detailB2 = deferredResponse();
  let detailBCalls = 0;
  const A2 = conversationFixture('A', { version: 1, last_message_seq: 0 });
  const B2 = conversationFixture('B', { version: 1, last_message_seq: 0, unread_count: 0 });
  env2.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 20,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [A2, B2],
        counts: { unassigned: 0, mine: 2, all: 2, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [A2, B2], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.startsWith('/api/chat/agent/conversations/B/read')) {
      return jsonResponse(200, { last_read_seq: call.body.last_read_seq, unread_count: 0 });
    }
    if (url.startsWith('/api/chat/agent/conversations/B?')) {
      detailBCalls += 1;
      if (detailBCalls === 1) return detailB2.promise;
      return jsonResponse(200, {
        conversation: conversationFixture('B', {
          version: 2, last_message_seq: 1, last_public_seq: 1, unread_count: 1
        }),
        messages: [],
        assignment: null,
        has_more: false,
        agent_last_read_seq: 0,
        has_unloaded_unread: false
      });
    }
    if (url.startsWith('/api/chat/agent/conversations/A?')) {
      return jsonResponse(200, {
        conversation: A2,
        messages: [],
        assignment: null,
        has_more: false,
        agent_last_read_seq: 0,
        has_unloaded_unread: false
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env2.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env2.eventSources.length === 1 && rowFor(env2, 'B'); }, 'R3_H02 env2 bootstrap');
  const es2 = env2.eventSources[0];
  clickRow(env2, 'B');
  await waitFor(function () { return detailBCalls === 1; }, 'R3_H02 env2 detail request');
  es2.emit('message.created', {
    event_id: 21,
    event_type: 'message.created',
    conversation_id: 'B',
    conversation_version: 2,
    waiting_since: 1700000000000,
    assigned_agent_id: 'u1',
    status: 'open',
    last_public_seq: 1,
    last_message_seq: 1,
    message: {
      id: 'b21', conversation_id: 'B', seq: 1, public_seq: 1,
      sender_type: 'visitor', visibility: 'public', body: 'failed detail preview',
      created_at: 1700000001000
    }
  });
  await flush(4);
  detailB2.resolve(500, { detail: 'detail failed', code: 'INTERNAL_ERROR' });
  await waitFor(function () {
    return env2.elements.get('chat-status-line').textContent.includes('detail failed');
  }, 'R3_H02 detail failure handled');
  assert(collectText(rowFor(env2, 'B')).includes('failed detail preview'),
    'R3_H02 list preview lost on detail failure');
  assert(collectText(rowFor(env2, 'B')).includes('1'),
    'R3_H02 unread lost on detail failure');
  clickRow(env2, 'A');
  await flush(4);
  clickRow(env2, 'B');
  await waitFor(function () { return detailBCalls >= 2; }, 'R3_H02 reopen B detail');
  await flush(6);
  assert(collectText(rowFor(env2, 'B')).includes('failed detail preview'),
    'R3_H02 list preview lost after switching back');
}

async function scenarioR3H03() {
  const configPath = process.argv[3];
  if (!configPath) throw new Error('R3_H03 requires a config JSON path');
  const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  const env = makeEnvironment();
  const user = userFixture();
  const initial = config.initialDetail;
  const earlier = config.earlierDetail || null;
  const B = conversationFixture(initial.conversation.id, initial.conversation);
  const readCalls = [];
  let detailCalls = 0;
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 1,
        db_epoch: 'epoch-1',
        state: 'online',
        items: [B],
        counts: { unassigned: 0, mine: 1, all: 1, closed: 0, unread: B.unread_count },
        me: user
      });
    }
    if (url.startsWith('/api/chat/agent/conversations?')) {
      return jsonResponse(200, { items: [B], next_cursor: null, db_epoch: 'epoch-1' });
    }
    if (url.includes('/conversations/' + B.id + '/read')) {
      readCalls.push(call.body.last_read_seq);
      return jsonResponse(200, {
        last_read_seq: call.body.last_read_seq,
        unread_count: 0
      });
    }
    if (url.includes('/conversations/' + B.id + '?')) {
      detailCalls += 1;
      if (url.includes('before_seq=')) {
        if (!earlier) return jsonResponse(404, { detail: 'no earlier fixture' });
        return jsonResponse(200, earlier);
      }
      return jsonResponse(200, initial);
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'not found', code: 'NOT_FOUND' });
  };
  env.context.workbenchOnlineChat.init(summaryOnline(), user);
  await waitFor(function () { return env.eventSources.length === 1 && rowFor(env, B.id); }, 'R3_H03 bootstrap');
  clickRow(env, B.id);
  await waitFor(function () {
    return env.elements.get('chat-messages').children.filter(function (child) {
      return String(child.className || '').includes('chat-message');
    }).length === initial.messages.length;
  }, 'R3_H03 initial detail rendered');
  await flush(8);
  const expectedInitial = config.expectInitialRead;
  if (expectedInitial === null || expectedInitial === undefined) {
    assert(readCalls.length === 0,
      'R3_H03 must not POST /read while unloaded unread gap exists: ' + JSON.stringify(readCalls));
  } else {
    assert(readCalls.length >= 1 && readCalls[readCalls.length - 1] === expectedInitial,
      'R3_H03 initial read expected ' + expectedInitial + ' got ' + JSON.stringify(readCalls));
  }
  if (earlier) {
    const loadEarlier = env.elements.get('chat-load-earlier');
    assert(typeof loadEarlier.onclick === 'function', 'R3_H03 load earlier handler missing');
    loadEarlier.onclick();
    await waitFor(function () { return detailCalls >= 2; }, 'R3_H03 earlier page request');
    await waitFor(function () {
      return readCalls.length > 0 &&
        readCalls[readCalls.length - 1] === config.expectFinalRead;
    }, 'R3_H03 final read after earlier page');
  } else if (config.expectFinalRead !== undefined && config.expectFinalRead !== null) {
    assert(readCalls.length > 0 &&
      readCalls[readCalls.length - 1] === config.expectFinalRead,
      'R3_H03 final read expected ' + config.expectFinalRead + ' got ' + JSON.stringify(readCalls));
  }
}

async function scenarioP2AWorkbench() {
  const env = makeEnvironment();
  const user = userFixture();
  const A = conversationFixture('A', { last_message_seq: 0 });
  const summary = Object.assign(summaryOnline(), {
    attachments_enabled: true,
    max_image_bytes: 10485760,
    max_video_bytes: 104857600,
    max_attachments_per_message: 5,
    allowed_mime_types: ['image/png', 'image/jpeg']
  });
  let presignCount = 0;
  let completeCount = 0;
  let postCount = 0;
  const postBodies = [];
  const urlsRequested = [];
  const sentMessages = [];
  const visibilityByAttachment = {};
  env.state.handler = function (call) {
    const url = call.url;
    if (url.startsWith('/api/chat/agent/bootstrap')) {
      return jsonResponse(200, {
        snapshot_event_id: 1, db_epoch: 'epoch-1', state: 'online',
        items: [A], counts: { unassigned: 0, mine: 1, all: 1, closed: 0, unread: 0 },
        me: user
      });
    }
    if (url.includes('/conversations/A/attachments/presign')) {
      presignCount += 1;
      const body = call.body || {};
      assert(body.filename === 'review.png' && body.mime_type === 'image/png' && body.size_bytes === 12,
        'P2A workbench presign body wrong: ' + JSON.stringify(body));
      const id = 'att-w-' + presignCount;
      visibilityByAttachment[id] = body.visibility;
      return jsonResponse(200, {
        attachment_id: id, storage_backend: 'r2',
        upload_url: 'https://r2.upload.test/bucket/online-chat/conv/A/' + id + '.png?X-Amz-Signature=sig',
        upload_method: 'PUT',
        required_headers: { 'Content-Type': 'image/png', 'Content-Length': '12' },
        expires_at: 1700000300000
      });
    }
    if (url.includes('/conversations/A/attachments/') && url.includes('/complete')) {
      completeCount += 1;
      const parts = url.split('/attachments/')[1].split('/');
      const id = parts[0];
      return jsonResponse(200, {
        id: id, filename: 'review.png', mime_type: 'image/png', size_bytes: 12,
        status: 'ready', visibility: visibilityByAttachment[id] || 'public',
        created_at: 1700000000000
      });
    }
    if (url.includes('/conversations/A/attachments/') && url.includes('/url?')) {
      urlsRequested.push(url);
      return jsonResponse(200, {
        attachment_id: 'att-w-1',
        url: url.includes('download=1')
          ? 'https://r2.download.test/review-download?X-Amz-Signature=sig2'
          : 'https://r2.download.test/review-inline?X-Amz-Signature=sig1',
        expires_at: 1700000120000, mime_type: 'image/png',
        filename: 'review.png', size_bytes: 12
      });
    }
    if (url.includes('/conversations/A/messages')) {
      postCount += 1;
      const body = call.body || {};
      postBodies.push(body);
      if (postCount === 1) return jsonResponse(500, { detail: 'retry workbench send' });
      const message = {
        id: 'm-w-1', conversation_id: 'A', seq: 1, public_seq: 1,
        sender_type: 'agent', visibility: body.visibility || 'public',
        body: body.body || '[Attachment] review.png',
        created_at: 1700000001000,
        attachments: [{
          id: 'att-w-1', filename: 'review.png', mime_type: 'image/png',
          size_bytes: 12, status: 'ready', visibility: 'public',
          created_at: 1700000000000
        }]
      };
      sentMessages.push(message);
      return jsonResponse(200, {
        message: message, duplicate: false, conversation_version: 2,
        delivered_to_visitor: true
      });
    }
    if (url.includes('/conversations/A/read')) {
      return jsonResponse(200, { last_read_seq: 1, unread_count: 0 });
    }
    if (url.includes('/conversations/A?')) {
      return jsonResponse(200, {
        conversation: conversationFixture('A', { version: postCount ? 2 : 1, last_message_seq: sentMessages.length }),
        messages: sentMessages.slice(),
        assignment: { id: 'assign-a', agent_id: 'u1', status: 'active' },
        has_more: false,
        agent_last_read_seq: 0,
        has_unloaded_unread: false
      });
    }
    if (url.startsWith('/api/chat/agent/status')) {
      return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
    }
    return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url });
  };
  env.context.workbenchOnlineChat.init(summary, user);
  await waitFor(function () {
    return env.eventSources.length === 1 && rowFor(env, A.id);
  }, 'P2A workbench bootstrap');
  assert(env.elements.get('chat-attach-area').hidden === false,
    'P2A workbench attachment area hidden when enabled');
  clickRow(env, A.id);
  await waitFor(function () {
    return env.elements.get('chat-send').disabled === false;
  }, 'P2A workbench detail bound');
  assert(env.elements.get('chat-attach-area').hidden === false,
    'P2A workbench attachment area hidden after detail');

  const input = env.elements.get('chat-attach-input');
  input.files = [{ name: 'review.png', type: 'image/png', size: 12 }];
  assert(typeof input.onchange === 'function', 'P2A workbench file input handler missing');
  input.onchange();
  await waitFor(function () { return env.xhrs.length === 1; }, 'P2A workbench presign -> XHR');
  assert(env.xhrs[0].method === 'PUT', 'P2A workbench upload method wrong');
  assert(env.xhrs[0].headers['content-type'] === 'image/png',
    'P2A workbench missing signed content-type');
  assert(env.xhrs[0].headers['content-length'] === '12',
    'P2A workbench missing signed content-length');
  await waitFor(function () {
    return env.elements.get('chat-attachment-progress').children.length === 1;
  }, 'P2A workbench progress UI');
  await waitFor(function () {
    return env.elements.get('chat-pending-attachments').children.length === 1;
  }, 'P2A workbench pending attachment');
  assert(presignCount === 1 && completeCount === 1,
    'P2A workbench presign/complete count wrong');
  assert(env.xhrs[0].progressEvents.indexOf(50) >= 0 && env.xhrs[0].progressEvents.indexOf(100) >= 0,
    'P2A workbench XHR progress events missing');

  const body = env.elements.get('chat-body');
  body.value = '';
  env.elements.get('chat-send').onclick();
  await waitFor(function () { return postCount === 1; }, 'P2A workbench first send');
  await waitFor(function () {
    return env.elements.get('chat-send').disabled === false;
  }, 'P2A workbench send re-enabled after 5xx');
  assert(postBodies[0].attachment_ids && postBodies[0].attachment_ids[0] === 'att-w-1',
    'P2A workbench first send missing attachment_ids');
  assert(env.elements.get('chat-pending-attachments').children.length === 1,
    'P2A workbench pending attachments lost after 5xx');
  env.elements.get('chat-send').onclick();
  await waitFor(function () { return postCount === 2; }, 'P2A workbench retry send');
  assert(postBodies[0].client_msg_id === postBodies[1].client_msg_id,
    'P2A workbench retry changed client_msg_id');
  assert(JSON.stringify(postBodies[0].attachment_ids) === JSON.stringify(postBodies[1].attachment_ids),
    'P2A workbench retry changed attachment_ids');
  await waitFor(function () {
    return env.elements.get('chat-pending-attachments').children.length === 0;
  }, 'P2A workbench pending cleared after send');

  function findNodes(list, predicate, output) {
    const found = output || [];
    for (const child of list || []) {
      if (predicate(child)) found.push(child);
      findNodes(child.children, predicate, found);
    }
    return found;
  }
  await waitFor(function () {
    return findNodes(env.elements.get('chat-messages').children, function (node) {
      return node.textContent === '查看' && typeof node.onclick === 'function';
    }).length === 1;
  }, 'P2A workbench attachment view button');
  const viewButton = findNodes(env.elements.get('chat-messages').children, function (node) {
    return node.textContent === '查看' && typeof node.onclick === 'function';
  })[0];
  viewButton.onclick();
  await waitFor(function () {
    return urlsRequested.some(function (url) {
      return url.includes('/attachments/att-w-1/url?download=0');
    });
  }, 'P2A workbench preview URL request');
  await waitFor(function () {
    return findNodes(env.elements.get('chat-messages').children, function (node) {
      return String(node.tagName || '').toUpperCase() === 'IMG' &&
        String(node.src || '').indexOf('r2.download.test') >= 0;
    }).length === 1;
  }, 'P2A workbench image preview');
  const downloadButton = findNodes(env.elements.get('chat-messages').children, function (node) {
    return node.textContent === '下载' && typeof node.onclick === 'function';
  })[0];
  downloadButton.onclick();
  await waitFor(function () {
    return urlsRequested.some(function (url) {
      return url.includes('/attachments/att-w-1/url?download=1');
    });
  }, 'P2A workbench download URL request');

  // Draft isolation: switching visibility clears staged attachments.
  input.files = [{ name: 'review.png', type: 'image/png', size: 12 }];
  input.onchange();
  await waitFor(function () {
    return env.elements.get('chat-pending-attachments').children.length === 1;
  }, 'P2A workbench second pending attachment');
  setVisibility(env, 'internal');
  assert(env.elements.get('chat-pending-attachments').children.length === 0,
    'P2A workbench visibility change did not clear pending attachments');
  assert(JSON.stringify(env.elements.get('chat-messages').children).indexOf('storage_key') === -1,
    'P2A workbench rendered storage_key');
}

async function scenarioP2H03Workbench() {
  function setupEnv(presignBehavior) {
    const env = makeEnvironment();
    const user = userFixture();
    const A = conversationFixture('A', { last_message_seq: 0 });
    const B = conversationFixture('B', { last_message_seq: 0 });
    const summary = Object.assign(summaryOnline(), {
      attachments_enabled: true,
      max_image_bytes: 10485760,
      max_video_bytes: 104857600,
      max_attachments_per_message: 5,
      allowed_mime_types: ['image/png', 'image/jpeg']
    });
    const counters = { presign: 0, complete: 0, message: 0 };
    env.state.handler = function (call) {
      const url = call.url;
      if (url.startsWith('/api/chat/agent/bootstrap')) {
        return jsonResponse(200, {
          snapshot_event_id: 1,
          db_epoch: 'epoch-1',
          state: 'online',
          items: [A, B],
          counts: { unassigned: 0, mine: 1, all: 2, closed: 0, unread: 0 },
          me: user
        });
      }
      if (url.includes('/conversations/A/attachments/presign')) {
        counters.presign += 1;
        return presignBehavior(call, counters);
      }
      if (url.includes('/conversations/A/attachments/') && url.includes('/complete')) {
        counters.complete += 1;
        return jsonResponse(200, {
          id: 'att-p2h03-old',
          filename: 'old.png',
          mime_type: 'image/png',
          size_bytes: 12,
          status: 'ready',
          visibility: 'public',
          created_at: 1700000000000
        });
      }
      if (url.includes('/conversations/A/messages')) {
        counters.message += 1;
        const body = call.body || {};
        return jsonResponse(200, {
          message: {
            id: 'm-p2h03',
            conversation_id: 'A',
            seq: 1,
            public_seq: 1,
            sender_type: 'agent',
            visibility: body.visibility || 'public',
            body: body.body || 'still chatting',
            created_at: 1700000001000
          },
          duplicate: false,
          conversation_version: 2,
          delivered_to_visitor: true
        });
      }
      if (url.includes('/conversations/B/read') || url.includes('/conversations/A/read')) {
        return jsonResponse(200, { last_read_seq: 0, unread_count: 0 });
      }
      if (url.includes('/conversations/B?')) {
        return jsonResponse(200, {
          conversation: B,
          messages: [],
          assignment: null,
          has_more: false,
          agent_last_read_seq: 0,
          has_unloaded_unread: false
        });
      }
      if (url.includes('/conversations/A?')) {
        return jsonResponse(200, {
          conversation: A,
          messages: [],
          assignment: null,
          has_more: false,
          agent_last_read_seq: 0,
          has_unloaded_unread: false
        });
      }
      if (url.startsWith('/api/chat/agent/status')) {
        return jsonResponse(200, { state: 'online', enabled: true, counts: {} });
      }
      return jsonResponse(404, { detail: 'unexpected ' + call.method + ' ' + call.url, code: 'NOT_FOUND' });
    };
    env.context.workbenchOnlineChat.init(summary, user);
    return { env, user, A, B, counters };
  }

  async function openConversationA(presignBehavior) {
    const ctx = setupEnv(presignBehavior);
    await waitFor(function () {
      return ctx.env.eventSources.length === 1 && rowFor(ctx.env, 'A');
    }, 'P2H03 workbench bootstrap');
    clickRow(ctx.env, 'A');
    await waitFor(function () {
      return ctx.env.elements.get('chat-send').disabled === false;
    }, 'P2H03 workbench A detail bound');
    assert(ctx.env.elements.get('chat-attach-area').hidden === false,
      'P2H03 workbench attachment area hidden');
    return ctx;
  }

  function triggerUpload(env) {
    const input = env.elements.get('chat-attach-input');
    input.files = [{ name: 'race.png', type: 'image/png', size: 12 }];
    assert(typeof input.onchange === 'function', 'P2H03 workbench file input handler missing');
    input.onchange();
  }

  async function selectConversationB(env, B) {
    clickRow(env, 'B');
    await waitFor(function () {
      const title = String(env.elements.get('chat-thread-title').textContent || '');
      return title.indexOf(String(B.visitor_id || 'B').slice(-6)) >= 0 &&
        env.elements.get('chat-send').disabled === false;
    }, 'P2H03 workbench switched to B');
  }

  // Case 1: switching conversation while presign is in flight must not PUT/complete.
  {
    const presignDeferred = deferredResponse();
    const ctx = await openConversationA(function () {
      return presignDeferred.promise;
    });
    triggerUpload(ctx.env);
    await waitFor(function () { return ctx.counters.presign === 1; }, 'P2H03 presign start');
    await selectConversationB(ctx.env, ctx.B);
    presignDeferred.resolve(200, {
      attachment_id: 'att-p2h03-switch',
      upload_url: 'https://r2.upload.test/switch',
      required_headers: {}
    });
    await flush(10);
    assert(ctx.env.xhrs.length === 0, 'P2H03 workbench sent PUT after conversation switch');
    assert(ctx.counters.complete === 0, 'P2H03 workbench sent complete after conversation switch');
    assert(ctx.env.elements.get('chat-pending-attachments').children.length === 0,
      'P2H03 workbench staged attachment leaked into new conversation');
  }

  // Case 2: a stale presign error after switching must not pollute the new conversation.
  {
    const presignDeferred = deferredResponse();
    const ctx = await openConversationA(function () {
      return presignDeferred.promise;
    });
    triggerUpload(ctx.env);
    await waitFor(function () { return ctx.counters.presign === 1; }, 'P2H03 error presign start');
    await selectConversationB(ctx.env, ctx.B);
    const statusBefore = String(ctx.env.elements.get('chat-reply-state').textContent || '');
    presignDeferred.resolve(500, {
      detail: 'stale A upload failure',
      code: 'ATTACHMENT_PRESIGN_FAILED'
    });
    await flush(10);
    assert(ctx.env.xhrs.length === 0, 'P2H03 workbench stale error triggered PUT');
    assert(ctx.counters.complete === 0, 'P2H03 workbench stale error triggered complete');
    assert(ctx.env.elements.get('chat-attach-status').textContent === '',
      'P2H03 workbench stale error overwrote attachment status');
    assert(String(ctx.env.elements.get('chat-reply-state').textContent || '') === statusBefore,
      'P2H03 workbench stale error overwrote reply state');
  }

  // Case 3: closing the workbench panel while presign is in flight aborts upload.
  {
    const presignDeferred = deferredResponse();
    const ctx = await openConversationA(function () {
      return presignDeferred.promise;
    });
    triggerUpload(ctx.env);
    await waitFor(function () { return ctx.counters.presign === 1; }, 'P2H03 close presign start');
    ctx.env.context.workbenchOnlineChat.close();
    presignDeferred.resolve(200, {
      attachment_id: 'att-p2h03-closed',
      upload_url: 'https://r2.upload.test/closed',
      required_headers: {}
    });
    await flush(10);
    assert(ctx.env.xhrs.length === 0, 'P2H03 workbench sent PUT after close');
    assert(ctx.counters.complete === 0, 'P2H03 workbench sent complete after close');
  }

  // Case 4: 410 ATTACHMENTS_DISABLED hides attachments only; chat remains usable.
  {
    const ctx = await openConversationA(function () {
      return jsonResponse(410, {
        code: 'ATTACHMENTS_DISABLED',
        detail: '附件功能暂未开放'
      });
    });
    triggerUpload(ctx.env);
    await waitFor(function () {
      return ctx.env.elements.get('chat-attach-area').hidden === true;
    }, 'P2H03 workbench attachments disabled');
    await flush(4);
    assert(ctx.env.elements.get('chat-view').hidden === false,
      'P2H03 workbench ATTACHMENTS_DISABLED hid chat view');
    assert(ctx.env.elements.get('chat-disabled-banner').hidden === true,
      'P2H03 workbench ATTACHMENTS_DISABLED showed disabled banner');
    assert(ctx.env.elements.get('chat-attach-area').hidden === true,
      'P2H03 workbench attachment area still visible');
    assert(ctx.env.elements.get('chat-attach-button').disabled === true,
      'P2H03 workbench attachment button still enabled');
    assert(String(ctx.env.elements.get('chat-reply-state').textContent || '').indexOf('附件功能暂未开放') >= 0,
      'P2H03 workbench attachment disabled prompt missing');
    assert(ctx.env.elements.get('chat-send').disabled === false,
      'P2H03 workbench text chat disabled after ATTACHMENTS_DISABLED');
    const body = ctx.env.elements.get('chat-body');
    body.value = 'still chatting';
    ctx.env.elements.get('chat-send').onclick();
    await waitFor(function () { return ctx.counters.message === 1; },
      'P2H03 workbench text chat send after ATTACHMENTS_DISABLED');
  }
}

const scenarios = {
  B01: scenarioB01,
  H04_WORKBENCH: scenarioH04Workbench,
  M03_WORKBENCH: scenarioM03Workbench,
  R2_H02: scenarioR2H02,
  R2_M01: scenarioR2M01,
  R3_H02: scenarioR3H02,
  R3_H03: scenarioR3H03,
  P2A_WORKBENCH: scenarioP2AWorkbench,
  P2H03_WORKBENCH: scenarioP2H03Workbench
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
