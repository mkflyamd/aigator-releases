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
// Everything from the dot helper through the render is one run of row helpers (_mcpDotClass, _mcpDisplayName,
// _mcpStatusChip), so the sandbox takes them together.
const code = source.slice(dotStart, end);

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
  return renderAll([connection]);
}

function renderAll(connections) {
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
  context.render(connections);
  const row = list.children[0];
  if (row.className === 'mcp-empty') return { empty: row };
  const info = row.children[1];
  const actions = row.children[2];
  return {
    label: info.children[0].textContent,
    // The first child of actions may be the status chip; only buttons are actions.
    chip: (actions.children.find((c) => c.tag === 'span') || {}).textContent || null,
    notes: info.children.map((c) => c.textContent),
    buttons: actions.children.filter((c) => c.tag === 'button').map((c) => c.textContent),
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
  const row = render(
    stdio(
      {
        state: 'needs_review',
        reason: 'This server needs your approval before it can start.',
        host_consent_available: false,
      },
      { tool_count: 0 },
    ),
  );
  assert.deepStrictEqual(row.buttons, ['Permissions', 'Edit']);
  assert.ok(!row.notes.some((n) => /0\/0/.test(n)), 'no meaningless 0/0 tool count');
  assert.ok(
    !row.notes.some((n) => /approval/.test(n)),
    'the Needs Allow chip says it; the row adds no sentence',
  );
});

test('a host-only server with its dialog available offers the review that carries the one approval', () => {
  const row = render(
    stdio({
      state: 'needs_host',
      reason: 'it runs a local server on a port',
      host_consent_available: true,
    }),
  );
  assert.deepStrictEqual(row.buttons, ['Permissions', 'Edit']);
  assert.ok(row.notes.some((n) => /local server on a port/.test(n)));
  // Never both at once: a review button and a separate consent button would be two approvals for one server.
  assert.strictEqual(row.buttons.filter((b) => /allow|permissions/i.test(b)).length, 1);
});

test('a host-only server without its channel says why, not "open the app" from inside the app', () => {
  const row = render(
    stdio({ state: 'needs_host', reason: 'it serves a port', host_consent_available: false }),
  );
  assert.deepStrictEqual(row.buttons, ['Edit']);
  assert.ok(
    row.notes.some((n) => /consent channel/.test(n)),
    'it says the channel is missing',
  );
  assert.ok(
    row.notes.some((n) => /relaunch/i.test(n)),
    'and that relaunching from the app fixes it',
  );
});

test('a policy-blocked server shows the administrator’s reason and offers no action that could bypass it', () => {
  const row = render(
    stdio({
      state: 'blocked',
      reason: 'Blocked by your administrator’s policy',
      host_consent_available: false,
    }),
  );
  assert.deepStrictEqual(row.buttons, ['Edit']);
  assert.ok(row.notes.some((n) => /administrator/.test(n)));
});

test('a connected server offers Permissions and a failed one keeps its reason next to the same button', () => {
  assert.deepStrictEqual(
    render(stdio({ state: 'connected', reason: '', host_consent_available: false })).buttons,
    ['Permissions', 'Edit'],
  );
  const failed = render(
    stdio({
      state: 'failed',
      reason: 'Could not list tools: timed out',
      host_consent_available: false,
    }),
  );
  assert.deepStrictEqual(failed.buttons, ['Permissions', 'Edit']);
  assert.ok(failed.notes.some((n) => /timed out/.test(n)));
});

test('a row from an older backend without a launch state still has a way in', () => {
  const row = render(stdio(undefined));
  assert.deepStrictEqual(row.buttons, ['Permissions', 'Edit']);
});

test('sandbox_approved alone never changes the row: only the launch state does', () => {
  const withFlag = render(stdio({ state: 'connected' }, { sandbox_approved: false }));
  assert.deepStrictEqual(withFlag.buttons, ['Permissions', 'Edit']);
  assert.ok(!withFlag.notes.some((n) => /runs in a sandbox/.test(n)));
});

test('a user-disabled server says it is off and offers no start action', () => {
  const row = render(
    stdio(
      { state: 'disabled', reason: '', host_consent_available: false },
      { enabled: false, tool_count: 0 },
    ),
  );
  assert.strictEqual(row.chip, 'Off', 'the row must say the server is off');
  assert.ok(
    !row.notes.some((n) => /did not start|failed|Starting/i.test(n)),
    row.notes.join(' | '),
  );
  assert.deepStrictEqual(row.buttons, ['Edit']); // no Permissions until it is switched back on
});

test('a row never offers Remove: removing a server lives in its Edit dialog', () => {
  for (const state of [
    'connected',
    'failed',
    'needs_review',
    'needs_host',
    'blocked',
    'disabled',
    'connecting',
  ]) {
    const row = render(stdio({ state, reason: 'x', host_consent_available: true }));
    assert.ok(!row.buttons.includes('Remove'), state + ': ' + row.buttons.join(','));
    assert.strictEqual(row.buttons[row.buttons.length - 1], 'Edit', state);
  }
});

test('an unhealthy row carries one status word; a healthy row carries none', () => {
  const chip = (state) => render(stdio({ state, reason: '', host_consent_available: true })).chip;
  assert.strictEqual(chip('connected'), null);
  assert.strictEqual(chip('needs_review'), 'Needs Allow');
  assert.strictEqual(chip('needs_host'), 'Needs Allow');
  assert.strictEqual(chip('needs_prepare'), 'Preparing');
  assert.strictEqual(chip('connecting'), 'Preparing');
  assert.strictEqual(chip('failed'), 'Failed');
  assert.strictEqual(chip('blocked'), 'Blocked');
  assert.strictEqual(chip('disabled'), 'Off');
});

test('a server is shown by a readable name, and a chosen name is kept as typed', () => {
  const name = (n, id = 'x') => render(stdio({ state: 'connected' }, { name: n, id })).label;
  assert.strictEqual(name('linear'), 'Linear');
  assert.strictEqual(name('snowflake-mcp'), 'Snowflake MCP');
  assert.strictEqual(name('open-computer-use'), 'Open computer use');
  assert.strictEqual(name('Adobe Express add-on'), 'Adobe Express add-on');
});

test('with no servers the page says so and offers the one Connect button', () => {
  const out = renderAll([]);
  assert.ok(out.empty, 'an empty state is rendered');
  assert.strictEqual(out.empty.children[0].textContent, 'No servers yet.');
  assert.strictEqual(out.empty.children[1].tag, 'button');
});

test('the Google wizard names a missing consent channel in its own words, not the sandbox reason', () => {
  // The wizard used to throw launch.reason ("it runs a local server on a port"), which describes the server rather
  // than what the user must do. A missing channel is a relaunch, and the wizard now says exactly that.
  const snippet = source.slice(source.indexOf("launch.state === 'needs_host'"));
  assert.match(snippet, /started without its consent channel/);
  assert.doesNotMatch(
    source.slice(
      source.indexOf("launch.state === 'needs_host'"),
      source.indexOf("launch.state === 'needs_host'") + 500,
    ),
    /throw new Error\(launch\.reason \|\| 'Open AI Gator from the desktop app/,
  );
});
