// One stepping dialog renders the backend's `setup` list. The front end never computes a step or a state: it shows
// what the row's `setup` says and runs the one action for the current step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'mcp_setup_stepper.js'), 'utf8');

function fakeDom() {
  const make = (tag) => ({
    tag, children: [], className: '', style: {}, attrs: {},
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener() {}, focus() {}, remove() { this.removed = true; },
    set textContent(v) { this._t = v; }, get textContent() { return this._t || ''; },
  });
  const root = make('div');
  return {
    root,
    document: {
      createElement: make,
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: () => root,
      body: make('body'),
      addEventListener() {}, removeEventListener() {}, activeElement: null,
    },
  };
}

function text(node, out = []) {
  if (node && node.textContent) out.push(node.textContent);
  (node && node.children || []).forEach((c) => text(c, out));
  return out.join('\n');
}

function boot(extra = {}) {
  const { root, document } = fakeDom();
  const context = {
    document, window: {}, console, setTimeout, clearTimeout, Set, Map,
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    ...extra,
  };
  context.window.document = document;
  vm.createContext(context);
  vm.runInContext(source, context);
  return { context, root };
}

test('the stepper lists every setup step with its state, current one marked', () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper({ id: 'c1', name: 'Snowflake', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'prepare', state: 'pending', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] }, { entry: 'connect' });
  const t = text(root);
  assert.match(t, /Snowflake/);
  assert.match(t, /Review access/);
  assert.match(t, /Prepare/);
  assert.match(t, /current/i);
});

// A fetch double that records each URL and answers per path. `conn` is mutated the way the backend would after each
// step, so the refetch returns a row whose `setup` has advanced.
function scriptedFetch(conn, calls) {
  return async (url, init) => {
    calls.push({ url, body: init && init.body });
    if (url.endsWith('/sandbox/approve')) return { ok: true, json: async () => ({ ok: true }) };
    if (url.endsWith('/sandbox/prepare')) return { ok: true, json: async () => ({ ok: true, job: 'j1' }) };
    if (url.includes('/sandbox/prepare/j1')) {
      conn.setup = [
        { key: 'prepare', state: 'current', detail: '' },
        { key: 'start', state: 'pending', detail: '' },
      ];
      return { ok: true, json: async () => ({ ok: true, state: 'done', error: '' }) };
    }
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
}

test('review runs approve then prepare, polls the job, and advances when done', async () => {
  const calls = [];
  const conn = { id: 'c1', name: 'S', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] };
  const { context, root } = boot({ fetch: scriptedFetch(conn, calls) });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'review' });
  assert.ok(calls.some((c) => c.url.endsWith('/sandbox/approve')));
  assert.ok(calls.some((c) => c.url.endsWith('/sandbox/prepare')));
  assert.ok(calls.some((c) => c.url.includes('/sandbox/prepare/j1')));
  assert.match(text(root), /Prepare|Start/);
});

test('a prepare job that fails shows its reason and leaves the step to try again', async () => {
  const calls = [];
  const conn = { id: 'c2', name: 'S', setup: [{ key: 'prepare', state: 'current', detail: '' }] };
  const fetch = async (url) => {
    calls.push({ url });
    if (url.endsWith('/sandbox/prepare')) return { ok: true, json: async () => ({ ok: true, job: 'jf' }) };
    if (url.includes('/sandbox/prepare/jf'))
      return { ok: true, json: async () => ({ ok: true, state: 'failed', error: 'uv is not installed' }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'prepare' });
  const t = text(root);
  assert.match(t, /uv is not installed/);
  assert.match(t, /Try again|Retry/i);
});
