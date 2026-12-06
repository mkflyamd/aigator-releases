// The Settings row shows exactly one next step, and that step comes from the backend's launch state — not from
// `sandbox_approved`, not from a count of tools, and not from a name. Every state the model can produce has one row
// shape, and none of them shows both a review and an "allow on this computer" button at once.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = source.indexOf('function _renderMcpConnections');
const end = source.indexOf('// Async health check — pings server', start);
assert(start !== -1 && end > start, '_renderMcpConnections not found in app.js');
// The render now calls _mcpDotClass (a9762c5f), so the sandbox needs that helper too or every row throws.
const dotStart = source.indexOf('function _mcpDotClass');
assert(dotStart !== -1, '_mcpDotClass not found in app.js');
const dotEnd = source.indexOf('\n}\n', dotStart) + 3;
const code = source.slice(dotStart, dotEnd) + '\n' + source.slice(start, end);

function element(tag) {
  const classes = new Set();
  const node = {
    tag,
    children: [],
    textContent: '',
    className: '',
    dataset: {},
    style: { cssText: '' },
    title: '',
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    addEventListener() {},
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  node.removeChild = (child) => {
    node.children = node.children.filter((c) => c !== child);
    return child;
  };
  return node;
}

function render(connection) {
  const list = element('div');
  const context = {
    document: { createElement: (tag) => element(tag) },
    mcpList: list,
    _checkMcpHealth: () => {},
    window: {},
    _loadMcpConnections: () => {},
    _deleteMcpConnection: () => {},
    SKILL_MAP: {},
  };
  vm.createContext(context);
  vm.runInContext(code + '\nthis.render = _renderMcpConnections;', context);
  context.render([connection]);
  const row = list.children[0];
  const info = row.children[1];
  const actions = row.children[2];
  return {
    notes: info.children.map((c) => c.textContent),
    buttons: actions.children.map((c) => c.textContent),
  };
}

function stdio(launch, extra = {}) {
  return {
    id: 's1',
    name: 'Shell',
    transport: 'stdio',
    command_hint: 'npx some-pkg',
    tool_count: 4,
    launch,
    ...extra,
  };
}

test('a server awaiting review offers exactly the review, never a count of tools it cannot call yet', () => {
  const row = render(stdio({ state: 'needs_review', reason: 'This server needs your approval before it can start.', host_consent_available: false }, { tool_count: 0 }));
  assert.deepStrictEqual(row.buttons, ['Review access', 'Edit', 'Remove']);
  assert.ok(!row.notes.some((n) => /0\/0/.test(n)), 'no meaningless 0/0 tool count');
  assert.ok(row.notes.some((n) => /approval before it can start/.test(n)));
});

test('a host-only server with its dialog available offers the review that carries the one approval', () => {
  const row = render(stdio({ state: 'needs_host', reason: 'it runs a local server on a port', host_consent_available: true }));
  assert.deepStrictEqual(row.buttons, ['Review access', 'Edit', 'Remove']);
  assert.ok(row.notes.some((n) => /local server on a port/.test(n)));
  // Never both at once: a review button and a separate consent button would be two approvals for one server.
  assert.strictEqual(row.buttons.filter((b) => /allow|review/i.test(b)).length, 1);
});

test('a host-only server without its dialog says where to approve it and offers no dead button', () => {
  const row = render(stdio({ state: 'needs_host', reason: 'it serves a port', host_consent_available: false }));
  assert.deepStrictEqual(row.buttons, ['Edit', 'Remove']);
  assert.ok(row.notes.some((n) => /desktop app/.test(n)));
});

test('a policy-blocked server shows the administrator’s reason and offers no action that could bypass it', () => {
  const row = render(stdio({ state: 'blocked', reason: 'Blocked by your administrator’s policy', host_consent_available: false }));
  assert.deepStrictEqual(row.buttons, ['Edit', 'Remove']);
  assert.ok(row.notes.some((n) => /administrator/.test(n)));
});

test('a connected server offers Access and a failed one keeps its reason next to the same button', () => {
  assert.deepStrictEqual(render(stdio({ state: 'connected', reason: '', host_consent_available: false })).buttons, ['Access', 'Edit', 'Remove']);
  const failed = render(stdio({ state: 'failed', reason: 'Could not list tools: timed out', host_consent_available: false }));
  assert.deepStrictEqual(failed.buttons, ['Access', 'Edit', 'Remove']);
  assert.ok(failed.notes.some((n) => /timed out/.test(n)));
});

test('a row from an older backend without a launch state still has a way in', () => {
  const row = render(stdio(undefined));
  assert.deepStrictEqual(row.buttons, ['Access', 'Edit', 'Remove']);
});

test('sandbox_approved alone never changes the row: only the launch state does', () => {
  const withFlag = render(stdio({ state: 'connected' }, { sandbox_approved: false }));
  assert.deepStrictEqual(withFlag.buttons, ['Access', 'Edit', 'Remove']);
  assert.ok(!withFlag.notes.some((n) => /runs in a sandbox/.test(n)));
});

test('a user-disabled server says it is off and offers no start action', () => {
  const row = render(stdio({ state: 'disabled', reason: '', host_consent_available: false }, { enabled: false, tool_count: 0 }));
  assert.ok(/Off\b/.test(row.notes.join(' | ')), 'the row must say the server is off: ' + row.notes.join(' | '));
  assert.ok(!row.notes.some((n) => /did not start|failed|Starting/i.test(n)), row.notes.join(' | '));
  assert.deepStrictEqual(row.buttons, ['Edit', 'Remove']); // nothing to "Access" until it is switched back on
});
