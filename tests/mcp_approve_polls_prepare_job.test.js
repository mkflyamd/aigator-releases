// The sandbox review dialog's Approve now starts a background prepare JOB. The POST returns at once with {ok, job};
// a build that then fails must surface as an error and must NOT close the dialog as a success (the half-configured
// case). The dialog polls GET .../sandbox/prepare/{job} to done/failed before closing.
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

function findButton(node, label) {
  if (node.tag === 'button' && (node.textContent || '').indexOf(label) !== -1) return node;
  for (const c of node.children || []) {
    const hit = findButton(c, label);
    if (hit) return hit;
  }
  return null;
}

// Drive the review dialog's Approve. `prepareState` is what the job polls back ("done" or "failed").
async function approveFlow(prepareState) {
  const root = element('div');
  const calls = [];
  const preview = {
    contained: true,
    declaration: {},
    lines: ['Command: npx x'],
    problems: [],
    approved: false,
    launch: { state: 'needs_review', reason: '', host_consent_available: false },
  };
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
    window: {},
    fetch: async (url, init) => {
      calls.push({ url, method: (init && init.method) || 'GET' });
      if (url.endsWith('/sandbox')) return { ok: true, json: async () => preview };
      if (url.endsWith('/sandbox/approve')) return { ok: true, json: async () => ({ ok: true }) };
      if (url.endsWith('/sandbox/prepare'))
        return { ok: true, json: async () => ({ ok: true, job: 'j1' }) };
      if (url.includes('/sandbox/prepare/j1'))
        return {
          ok: true,
          json: async () => ({
            ok: true,
            state: prepareState,
            error: prepareState === 'failed' ? 'uv is not installed' : '',
          }),
        };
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
  const refreshes = [];
  context.window.openMcpSandboxReviewModal(
    { id: 's1', name: 'Shell', transport: 'stdio' },
    { onSuccess: () => refreshes.push(calls.length) },
  );
  for (let i = 0; i < 8; i++) await new Promise((r) => setTimeout(r, 0));
  const approve = findButton(root, 'Allow');
  assert.ok(approve, 'the Allow button rendered');
  approve.onclick();
  for (let i = 0; i < 20; i++) await new Promise((r) => setTimeout(r, 0));
  return { calls, root, refreshes };
}

test('a failing prepare job shows its reason and does not close as success', async () => {
  const { calls, root } = await approveFlow('failed');
  assert.ok(
    calls.some((c) => c.url.includes('/sandbox/prepare/j1')),
    'the dialog polls the prepare job',
  );
  assert.match(allText(root), /uv is not installed/);
});

test('a successful prepare job polls to done before closing', async () => {
  const { calls } = await approveFlow('done');
  assert.ok(
    calls.some((c) => c.url.includes('/sandbox/prepare/j1')),
    'the dialog polls the prepare job',
  );
});

test('the Settings list is refreshed as soon as the build starts, and again when it ends', async () => {
  const done = await approveFlow('done');
  assert.strictEqual(done.refreshes.length, 2);
  assert.ok(
    done.refreshes[0] < done.calls.findIndex((c) => c.url.includes('/sandbox/prepare/j1')) + 1,
    'the first refresh happens before the job is polled',
  );
  const failed = await approveFlow('failed');
  assert.strictEqual(failed.refreshes.length, 2);
});
