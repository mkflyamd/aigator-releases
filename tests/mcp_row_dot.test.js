// The Settings row dot comes from the backend launch state (the one source of truth), never from the delayed health
// ping: a row that is connected with tools is green at once, a row that did not start is never green, and a row
// without a launch state (an http server or an older backend) is the only one left to the ping.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = source.indexOf('function _mcpDotClass');
assert(start !== -1, '_mcpDotClass not found in app.js');
const end = source.indexOf('\n}\n', start) + 3;
const ctx = {};
vm.runInNewContext(source.slice(start, end), ctx);
const dot = (c) => ctx._mcpDotClass(c);

test('connected with tools is green', () => {
  assert.strictEqual(
    dot({ enabled: true, tool_count: 3, launch: { state: 'connected' } }),
    'st-ok',
  );
});

test('connected with no tools listed is not green', () => {
  assert.notStrictEqual(
    dot({ enabled: true, tool_count: 0, launch: { state: 'connected' } }),
    'st-ok',
  );
});

test('a disabled server is never green even if its health ping would say healthy', () => {
  assert.strictEqual(
    dot({
      enabled: false,
      tool_count: 0,
      connect_status: 'healthy',
      launch: { state: 'failed', reason: '' },
    }),
    'st-err',
  );
});

test('failed and blocked are red; Preparing is amber; waiting on the user is neutral grey', () => {
  assert.strictEqual(dot({ launch: { state: 'failed' } }), 'st-err');
  assert.strictEqual(dot({ launch: { state: 'blocked' } }), 'st-err');
  for (const state of ['connecting', 'needs_prepare']) {
    assert.strictEqual(dot({ launch: { state } }), 'st-warn', state);
  }
  for (const state of ['needs_host', 'needs_review']) {
    assert.strictEqual(dot({ launch: { state } }), 'st-dim', state);
  }
});

test('no launch state leaves the dot to the health ping', () => {
  assert.strictEqual(dot({ transport: 'http' }), null);
  assert.strictEqual(dot({ transport: 'stdio' }), null);
});

test('a user-disabled server reads as off, not failed', () => {
  assert.strictEqual(
    dot({ enabled: false, tool_count: 0, launch: { state: 'disabled', reason: '' } }),
    'st-dim',
  );
});

// ── Wiring: _renderMcpConnections must actually apply the dot, and still ping liveness for a stdio row ──────────────
// The pure _mcpDotClass above is only half the story: a row that is connected and still needs its liveness confirmed
// must get a health ping even when a launch state exists, or a server that dies after the list was fetched keeps a
// green dot. These tests drive the real render function with a recording health ping.

const renderStart = source.indexOf('function _renderMcpConnections');
const renderEnd = source.indexOf('// Async health check — pings server', renderStart);
assert(renderStart !== -1 && renderEnd > renderStart, '_renderMcpConnections not found in app.js');
// The render calls _mcpDotClass, so both must be in scope in the sandbox.
// The helpers between them (_mcpDisplayName, _mcpStatusChip) are in scope too.
const renderCode = source.slice(start, renderEnd);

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

function renderRow(connection) {
  const list = element('div');
  const pings = [];
  const context = {
    document: { createElement: (tag) => element(tag) },
    mcpList: list,
    _checkMcpHealth: (id) => pings.push(id),
    window: {},
    _loadMcpConnections: () => {},
    _deleteMcpConnection: () => {},
    SKILL_MAP: {},
  };
  vm.createContext(context);
  vm.runInContext(renderCode + '\nthis.render = _renderMcpConnections;', context);
  context.render([connection]);
  const row = list.children[0];
  const dotEl = row.children[0];
  return { dotClass: dotEl.className, title: dotEl.title, pings };
}

function stdioConn(launch, extra = {}) {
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

test('a connected stdio row still gets a health ping, so the dot reflects liveness not just the fetch', () => {
  const row = renderRow(
    stdioConn({ state: 'connected', reason: '', host_consent_available: false }),
  );
  assert.deepStrictEqual(row.pings, ['s1'], 'a connected row must confirm liveness');
});

test('a user-disabled stdio row is painted off and is not pinged', () => {
  const row = renderRow(
    stdioConn(
      { state: 'disabled', reason: '', host_consent_available: false },
      { enabled: false, tool_count: 0 },
    ),
  );
  assert.strictEqual(row.dotClass, 'section-status st-dim');
  assert.deepStrictEqual(
    row.pings,
    [],
    'a server the user switched off is not spawned just to paint its dot',
  );
});
