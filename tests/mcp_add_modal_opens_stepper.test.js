// A manual Connect whose saved server still needs setup must flow into the setup stepper, not close to a toast and
// leave the user to find it in Settings. When the saved row has no setup work (a plain http server, or a server that
// is already ready) the existing success toast stays.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'), 'utf8');

function element(tag) {
  const node = {
    tag, children: [], textContent: '', className: '', style: {}, attrs: {}, disabled: false, value: '',
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    setAttribute(k, v) { this.attrs[k] = v; },
    getAttribute(k) { return this.attrs[k]; },
    addEventListener() {}, focus() {},
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  return node;
}

// A fetch double: the POST save returns a row; the refetch returns the same row (with whatever `row.setup` we set).
function boot({ row, onToast, onStepper }) {
  const root = element('div');
  const stepperCalls = [];
  const toasts = [];
  const context = {
    document: {
      createElement: (tag) => element(tag),
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: (id) => (id === 'mcp-modal-root' ? root : null),
      querySelectorAll: () => [],
      addEventListener() {}, removeEventListener() {}, activeElement: null, body: element('body'),
    },
    window: {
      openMcpSetupStepper: (conn, opts) => { stepperCalls.push({ conn, opts }); if (onStepper) onStepper(conn, opts); return { close() {} }; },
      _showConnectivityToast: (msg) => { toasts.push(msg); if (onToast) onToast(msg); },
    },
    fetch: async (url, init) => {
      const method = (init && init.method) || 'GET';
      if (method === 'POST' && /\/api\/config\/mcp$/.test(url)) return { ok: true, json: async () => row };
      if (method === 'GET' && /\/api\/config\/mcp$/.test(url)) return { ok: true, json: async () => ({ connections: [row] }) };
      return { ok: true, json: async () => ({ ok: true }) };
    },
    console, Set, Map, setTimeout, clearTimeout,
  };
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(source, context);
  // doConnect reads module-level `state`/`modal`, which openModal sets up; open it first.
  context.window._mcpModal.openModal({});
  return { context, root, stepperCalls, toasts };
}

test('a connect whose row still needs setup opens the stepper, not a success toast', async () => {
  const row = { id: 'c1', name: 'Snowflake', transport: 'stdio', tool_count: 0,
    setup: [{ key: 'review', state: 'current', detail: '' }, { key: 'start', state: 'pending', detail: '' }] };
  const { context, stepperCalls, toasts } = boot({ row });
  await context.window._mcpModal.doConnect({ transport: 'stdio', name: 'Snowflake', command: 'uvx', args: [] });
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(stepperCalls.length, 1, 'the stepper opens once');
  assert.strictEqual(stepperCalls[0].opts.entry, 'connect');
  assert.strictEqual(toasts.length, 0, 'no success toast when setup remains');
});

test('a connect whose row is ready keeps the existing success path', async () => {
  const row = { id: 'c2', name: 'CRM', transport: 'http', tool_count: 3,
    setup: [{ key: 'start', state: 'done', detail: '' }] };
  const { context, stepperCalls, toasts } = boot({ row });
  await context.window._mcpModal.doConnect({ transport: 'http', name: 'CRM', url: 'http://h/mcp', auth_type: 'none' });
  await new Promise((r) => setTimeout(r, 1000)); // renderSuccess auto-closes after 900ms
  assert.strictEqual(stepperCalls.length, 0, 'no stepper when nothing is left to do');
});

test('with no stepper module present the old success path is unchanged', async () => {
  const row = { id: 'c3', name: 'Snowflake', transport: 'stdio', tool_count: 0,
    setup: [{ key: 'review', state: 'current', detail: '' }] };
  const { context } = boot({ row });
  delete context.window.openMcpSetupStepper;
  // Should not throw: falls back to renderSuccess.
  await context.window._mcpModal.doConnect({ transport: 'stdio', name: 'Snowflake', command: 'uvx', args: [] });
  await new Promise((r) => setTimeout(r, 0));
});
