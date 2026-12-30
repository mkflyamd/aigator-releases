// Entry point B: installing a skill/plugin that registers MCP servers should finish each server's setup in the one
// stepping dialog, one at a time, instead of telling the user to hunt for the row in Settings. The front end never
// computes a step: it reads each row's backend `setup` list and opens the stepper only for rows that still have work.
// The second connection opens only after the first dialog reports done.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'marketplace-pane.js'),
  'utf8',
);

// Pull the named top-level functions out of the IIFE and run them together in a fresh context seeded with `sandbox`.
// This matches marketplace-verified-consent.test.js's DOM-free extraction pattern, scoped to the helpers this task adds.
function loadFns(names, sandbox) {
  const parts = names.map((n) => {
    const re = new RegExp('(?:async )?function ' + n + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n  \\}');
    const m = source.match(re);
    assert(m, n + ' not found in marketplace-pane.js');
    return m[0];
  });
  const returned = names.map((n) => n + ': ' + n).join(', ');
  const script = parts.join('\n') + '\n({' + returned + '});';
  return vm.runInNewContext(script, sandbox);
}

function fakeWindow(openCalls) {
  return {
    openMcpSetupStepper: (conn, opts) => openCalls.push({ conn, opts }),
  };
}

const THREE_ROWS = {
  ok: true,
  json: async () => ({
    connections: [
      { id: 'm1', name: 'Keys', setup: [{ key: 'secrets', state: 'current', detail: 'API_KEY' }] },
      { id: 'm2', name: 'Start', setup: [{ key: 'start', state: 'pending', detail: '' }] },
      { id: 'm3', name: 'Ready', setup: [{ key: 'start', state: 'done', detail: '' }] },
    ],
  }),
};

test('install opens the stepper for each connection that still needs setup, one after the other', async () => {
  const openCalls = [];
  const fetchCalls = [];
  const fns = loadFns(['_openSetupQueue', '_openSetupQueueForInstall'], {
    window: fakeWindow(openCalls),
    fetch: async (url) => {
      fetchCalls.push(url);
      return THREE_ROWS;
    },
    Promise,
    Object,
    Array,
    String,
  });

  let allDone = 0;
  await fns._openSetupQueueForInstall(['m1', 'm2', 'm3'], { name: 'MyPlugin' }, () => {
    allDone += 1;
  });

  assert.ok(
    fetchCalls.some((u) => /\/api\/config\/mcp$/.test(u)),
    'reads the rows to find setup work',
  );
  assert.strictEqual(openCalls.length, 1, 'only the first connection opens up front');
  assert.strictEqual(
    openCalls[0].conn.id,
    'm1',
    'the ready connection (m3) and second (m2) wait their turn',
  );
  assert.strictEqual(openCalls[0].opts.entry, 'install');
  assert.match(openCalls[0].opts.title, /MyPlugin/);

  openCalls[0].opts.onDone(); // first finishes -> second opens
  assert.strictEqual(openCalls.length, 2);
  assert.strictEqual(openCalls[1].conn.id, 'm2');

  openCalls[1].opts.onDone(); // second finishes -> queue exhausted, ready row never opened
  assert.strictEqual(openCalls.length, 2, 'a ready connection is never opened');
  assert.strictEqual(allDone, 1, 'onAllDone fires once after the last queued connection');
});

test('closing a stepper mid-setup advances the queue instead of stranding the rest', async () => {
  const openCalls = [];
  const fns = loadFns(['_openSetupQueue', '_openSetupQueueForInstall'], {
    window: fakeWindow(openCalls),
    fetch: async () => THREE_ROWS,
    Promise,
    Object,
    Array,
    String,
  });
  await fns._openSetupQueueForInstall(['m1', 'm2'], { name: 'P' }, () => {});
  assert.strictEqual(openCalls.length, 1);
  assert.strictEqual(openCalls[0].conn.id, 'm1');
  // The user dismisses the first dialog; onClose must open the next queued server.
  openCalls[0].opts.onClose();
  assert.strictEqual(openCalls.length, 2, 'the dismissed dialog does not strand the queue');
  assert.strictEqual(openCalls[1].conn.id, 'm2');
});

test('connections with no setup field (older backend) are skipped, not opened', async () => {
  const openCalls = [];
  const fns = loadFns(['_openSetupQueue', '_openSetupQueueForInstall'], {
    window: fakeWindow(openCalls),
    fetch: async () => ({
      ok: true,
      json: async () => ({ connections: [{ id: 'x', name: 'X' }] }),
    }),
    Promise,
    Object,
    Array,
    String,
  });
  let allDone = 0;
  await fns._openSetupQueueForInstall(['x'], { name: 'P' }, () => {
    allDone += 1;
  });
  assert.strictEqual(openCalls.length, 0, 'no setup list means the Settings path is unchanged');
  assert.strictEqual(allDone, 1, 'reported done so the caller does not hang');
});

test('with no stepper module the install path is unchanged', async () => {
  const fns = loadFns(['_openSetupQueue', '_openSetupQueueForInstall'], {
    window: {},
    fetch: async () => THREE_ROWS,
    Promise,
    Object,
    Array,
    String,
  });
  // Should resolve without throwing and open nothing.
  await fns._openSetupQueueForInstall(['m1'], { name: 'P' }, () => {});
});

test('the consent preview note points at the stepper only when it is available', () => {
  // The note is built inside a DOM-heavy modal builder, so assert on the source's guard + copy (the DOM-less style
  // other marketplace-pane tests use). Both the new and old strings must be present, gated on the stepper.
  assert.match(source, /You'll finish its setup right after install\./);
  assert.match(source, /After install, complete MCP setup under Settings/);
  assert.match(
    source,
    /typeof window\.openMcpSetupStepper === 'function'[\s\S]{0,200}?You'll finish its setup right after install\./,
    'the new note is gated on the stepper being available',
  );
});

test('the dialog mount point is not inside a settings panel that is hidden while another tab is showing', () => {
  // Installing from the Skills tab opens the stepper while the MCP panel is display:none. A mount point inside that panel
  // keeps the dialog invisible until the user switches to the MCP tab.
  const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');
  const at = html.indexOf('id="mcp-modal-root"');
  assert.ok(at > 0, 'the mount point exists');
  const panelStart = html.indexOf('id="spanel-mcp"');
  const panelEnd = html.indexOf('id="spanel-skills"');
  assert.ok(panelStart > 0 && panelEnd > panelStart);
  assert.ok(at < panelStart || at > panelEnd, 'the mount point must live outside #spanel-mcp');
});
