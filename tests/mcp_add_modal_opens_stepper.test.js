// A manual Connect whose saved server still needs setup must flow into the setup stepper, not close to a toast and
// leave the user to find it in Settings. When the saved row has no setup work (a plain http server, or a server that
// is already ready) the existing success toast stays.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'),
  'utf8',
);

function element(tag) {
  const node = {
    tag,
    children: [],
    textContent: '',
    className: '',
    style: {},
    attrs: {},
    disabled: false,
    value: '',
    appendChild(c) {
      this.children.push(c);
      return c;
    },
    removeChild(c) {
      this.children = this.children.filter((x) => x !== c);
      return c;
    },
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    getAttribute(k) {
      return this.attrs[k];
    },
    addEventListener() {},
    focus() {},
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  return node;
}

function allText(node, out = []) {
  if (node && node.textContent) out.push(node.textContent);
  ((node && node.children) || []).forEach((c) => allText(c, out));
  return out.join('\n');
}

// Every input value in the tree (the manual form fills its fields via .value, not textContent).
function allValues(node, out = []) {
  if (node && node.value) out.push(node.value);
  ((node && node.children) || []).forEach((c) => allValues(c, out));
  return out;
}

// A fetch double: the POST save returns a row; the refetch returns the same row (with whatever `row.setup` we set).
function boot({ row, onToast, onStepper, analyze, save }) {
  const posts = [];
  const root = element('div');
  const stepperCalls = [];
  const toasts = [];
  const context = {
    document: {
      createElement: (tag) => element(tag),
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: (id) => (id === 'mcp-modal-root' ? root : null),
      querySelectorAll: () => [],
      addEventListener() {},
      removeEventListener() {},
      activeElement: null,
      body: element('body'),
    },
    window: {
      openMcpSetupStepper: (conn, opts) => {
        stepperCalls.push({ conn, opts });
        if (onStepper) onStepper(conn, opts);
        return { close() {} };
      },
      _showConnectivityToast: (msg) => {
        toasts.push(msg);
        if (onToast) onToast(msg);
      },
    },
    fetch: async (url, init) => {
      const method = (init && init.method) || 'GET';
      if (method === 'POST' && /\/api\/config\/mcp\/analyze$/.test(url))
        return { ok: true, json: async () => analyze };
      if (method === 'POST' && /\/api\/config\/mcp$/.test(url)) {
        posts.push(JSON.parse(init.body));
        return save ? save() : { ok: true, json: async () => row };
      }
      if (method === 'GET' && /\/api\/config\/mcp$/.test(url))
        return { ok: true, json: async () => ({ connections: [row] }) };
      return { ok: true, json: async () => ({ ok: true }) };
    },
    console,
    Set,
    Map,
    setTimeout,
    clearTimeout,
  };
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(source, context);
  // doConnect reads module-level `state`/`modal`, which openModal sets up; open it first.
  context.window._mcpModal.openModal({});
  return { context, root, stepperCalls, toasts, posts };
}

test('a connect whose row still needs setup opens the stepper, not a success toast', async () => {
  const row = {
    id: 'c1',
    name: 'Snowflake',
    transport: 'stdio',
    tool_count: 0,
    setup: [
      { key: 'review', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const { context, stepperCalls, toasts } = boot({ row });
  await context.window._mcpModal.doConnect({
    transport: 'stdio',
    name: 'Snowflake',
    command: 'uvx',
    args: [],
  });
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(stepperCalls.length, 1, 'the stepper opens once');
  assert.strictEqual(stepperCalls[0].opts.entry, 'connect');
  assert.strictEqual(toasts.length, 0, 'no success toast when setup remains');
});

test('a connect whose row is ready keeps the existing success path', async () => {
  const row = {
    id: 'c2',
    name: 'CRM',
    transport: 'http',
    tool_count: 3,
    setup: [{ key: 'start', state: 'done', detail: '' }],
  };
  const { context, stepperCalls, toasts } = boot({ row });
  await context.window._mcpModal.doConnect({
    transport: 'http',
    name: 'CRM',
    url: 'http://h/mcp',
    auth_type: 'none',
  });
  await new Promise((r) => setTimeout(r, 1000)); // renderSuccess auto-closes after 900ms
  assert.strictEqual(stepperCalls.length, 0, 'no stepper when nothing is left to do');
});

test('openMcpManualForm opens the existing manual entry form with prefill', () => {
  const row = { id: 'c9' };
  const { context, root } = boot({ row });
  // The public hand-off the stepper calls: open the modal straight to the manual form (no step 1), carrying prefill.
  context.window.openMcpManualForm({
    transport: 'stdio',
    name: 'Snowflake',
    command: 'uvx',
    args: ['x'],
  });
  const t = allText(root);
  assert.match(t, /Enter server details/, 'the manual form is shown');
  assert.ok(allValues(root).includes('Snowflake'), 'the name is pre-filled into the Name field');
  assert.ok(allValues(root).includes('uvx'), 'the command is pre-filled');
});

test('with no stepper module present the old success path is unchanged', async () => {
  const row = {
    id: 'c3',
    name: 'Snowflake',
    transport: 'stdio',
    tool_count: 0,
    setup: [{ key: 'review', state: 'current', detail: '' }],
  };
  const { context } = boot({ row });
  delete context.window.openMcpSetupStepper;
  // Should not throw: falls back to renderSuccess.
  await context.window._mcpModal.doConnect({
    transport: 'stdio',
    name: 'Snowflake',
    command: 'uvx',
    args: [],
  });
  await new Promise((r) => setTimeout(r, 0));
});

const NEEDS_ALLOW_ROW = {
  id: 'c4',
  name: 'Linear',
  transport: 'stdio',
  tool_count: 0,
  setup: [
    { key: 'host', state: 'current', detail: '' },
    { key: 'prepare', state: 'pending', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ],
};

test('one detected stdio server is saved without starting and goes straight to the stepper', async () => {
  const analyze = {
    ok: true,
    transport: 'stdio',
    name: 'Linear',
    command: 'npx',
    args: ['-y', 'mcp-remote', 'https://x/mcp'],
    env: {},
    all_results: [],
    prerequisite_warning: 'npx must be installed on your machine',
  };
  const { context, stepperCalls, posts, toasts } = boot({ row: NEEDS_ALLOW_ROW, analyze });
  await context.window._mcpModal.doAnalyze('npx -y mcp-remote https://x/mcp');
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(posts.length, 1, 'saved once, with no review or Connecting screen in between');
  assert.strictEqual(posts[0].defer_start, true, 'the save must not start the server');
  assert.strictEqual(posts[0].command, 'npx');
  assert.strictEqual(stepperCalls.length, 1);
  assert.strictEqual(stepperCalls[0].opts.entry, 'connect');
  assert.strictEqual(stepperCalls[0].opts.prerequisite, 'npx must be installed on your machine');
  assert.strictEqual(toasts.length, 0);
});

test('a detected stdio server that needs values typed in still shows the review form', async () => {
  const analyze = {
    ok: true,
    transport: 'stdio',
    name: 'Snowflake',
    command: 'uvx',
    args: [],
    env: { SNOWFLAKE_ACCOUNT: '{account}' },
    all_results: [],
  };
  const { context, stepperCalls, posts, root } = boot({ row: NEEDS_ALLOW_ROW, analyze });
  await context.window._mcpModal.doAnalyze('uvx snowflake');
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(posts.length, 0, 'nothing is saved before the user fills the values');
  assert.strictEqual(stepperCalls.length, 0);
  assert.match(allText(root), /requires environment variables/);
});

test('a detected http server still goes through the review form', async () => {
  const analyze = {
    ok: true,
    transport: 'http',
    name: 'CRM',
    url: 'http://h/mcp',
    auth_type: 'none',
    headers: {},
    env: {},
    all_results: [],
  };
  const { context, stepperCalls, posts } = boot({ row: NEEDS_ALLOW_ROW, analyze });
  await context.window._mcpModal.doAnalyze('http://h/mcp');
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(posts.length, 0);
  assert.strictEqual(stepperCalls.length, 0);
});

test('a failed deferred save returns to the review form with the error', async () => {
  const analyze = {
    ok: true,
    transport: 'stdio',
    name: 'Linear',
    command: 'npx',
    args: [],
    env: {},
    all_results: [],
  };
  const save = () => ({ ok: false, json: async () => ({ detail: 'Name already in use' }) });
  const { context, stepperCalls, root } = boot({ row: NEEDS_ALLOW_ROW, analyze, save });
  await context.window._mcpModal.doAnalyze('npx linear');
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(stepperCalls.length, 0);
  assert.match(allText(root), /Name already in use/);
});
