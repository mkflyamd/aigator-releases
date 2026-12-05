const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = source.indexOf('async function _saveGoogleWsCredentials');
const end = source.indexOf('async function _disconnectGoogleWorkspace');
assert(start !== -1 && end > start, 'Google save/connect functions not found in app.js');
const code = source.slice(start, end);

function el() {
  const classes = new Set();
  return {
    value: '',
    textContent: '',
    className: '',
    disabled: false,
    style: {},
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
  };
}

function load(spawnReply, extra = {}) {
  const els = {};
  for (const id of [
    'google-ws-client-id-input',
    'google-ws-client-secret-input',
    'google-ws-cred-save-btn',
    'google-ws-cred-msg',
    'google-ws-connect-btn',
    'google-ws-disconnect-btn',
    'google-ws-detail',
    'google-ws-dot',
  ])
    els[id] = el();
  els['google-ws-client-id-input'].value = 'aigator-fake-api-key';
  els['google-ws-client-secret-input'].value = 'aigator-fake-api-key';
  const json = (body, ok = true) => Promise.resolve({ ok, json: () => Promise.resolve(body) });
  const server = {
    name: 'google',
    transport: 'http',
    command: 'uvx',
    args: ['workspace-mcp'],
    url: 'http://127.0.0.1:8000/mcp',
  };
  const spawnQueue = Array.isArray(spawnReply) ? spawnReply.slice() : null;
  const context = {
    document: { getElementById: (id) => els[id] || null },
    window: extra.window || {},
    setTimeout: (fn) => fn(),
    googleAccountValues: () => ['a@example.com'],
    _refreshGoogleWsCredentials: () => {},
    fetch: (url) => {
      if (url === '/api/config/google') return json({ ok: true });
      if (url === '/api/config/mcp/presets/google') return json({ servers: [server] });
      if (url === '/api/config/mcp/presets/resolve')
        return json({ transport: 'http', command: 'uvx', name: 'google', url: server.url });
      if (url === '/api/config/mcp/presets/spawn')
        return json(spawnQueue ? spawnQueue.shift() : spawnReply);
      if (url === '/api/config/mcp') return json({ id: 'c1', name: 'Google Workspace' });
      throw new Error('unexpected fetch ' + url);
    },
  };
  vm.createContext(context);
  vm.runInContext(
    code + '\nthis.save = _saveGoogleWsCredentials; this.connect = _connectGoogleWorkspace;',
    context,
  );
  return { context, els };
}

test('a failed reconnect after a save says saved-but-reconnect-failed and keeps the reason', async () => {
  const { context, els } = load({ ok: false, error: 'Port 8000 is in use by another program' });
  await context.save();
  const msg = els['google-ws-cred-msg'];
  assert.match(msg.textContent, /Saved/);
  assert.match(msg.textContent, /reconnecting to Google Workspace failed/);
  assert.match(msg.textContent, /Port 8000 is in use by another program/);
  assert.strictEqual(msg.style.color, 'var(--warning)');
});

test('a successful reconnect after a save clears the message', async () => {
  const { context, els } = load({ ok: true, ready: true });
  await context.save();
  assert.strictEqual(els['google-ws-cred-msg'].textContent, '');
  assert.match(els['google-ws-detail'].textContent, /^Connected/);
});

test('connect reports true on success and false on failure', async () => {
  assert.strictEqual(await load({ ok: true, ready: true }).context.connect(), true);
  assert.strictEqual(await load({ ok: true, ready: false }).context.connect(), false);
  assert.strictEqual(await load({ ok: false, error: 'x' }).context.connect(), false);
});

// Google Workspace's server serves a local port, so it is host-only: the backend refuses to start it until the
// user's native-dialog approval is stored. The wizard must ask for that consent and retry, not just throw.
test('a host-only server asks for the native consent and starts once it is stored', async () => {
  const asked = [];
  const shell = {
    requestHostConsent: (id) => {
      asked.push(id);
      return Promise.resolve({ ok: true });
    },
  };
  const { context } = load(
    [{ ok: false, needs_host_consent: true, connection_id: 'preset:abc' }, { ok: true, ready: true }],
    { window: { gatorShell: shell } },
  );
  assert.strictEqual(await context.connect(), true);
  assert.deepStrictEqual(asked, ['preset:abc']);
});

test('a cancelled consent leaves the server unstarted and says so', async () => {
  const { context, els } = load([{ ok: false, needs_host_consent: true, connection_id: 'preset:abc' }], {
    window: { gatorShell: { requestHostConsent: () => Promise.resolve({ ok: false, cancelled: true }) } },
  });
  assert.strictEqual(await context.connect(), false);
  assert.match(els['google-ws-detail'].textContent, /did not allow/);
});

test('without the desktop shell, a host-only server says where to approve it', async () => {
  const { context, els } = load([{ ok: false, needs_host_consent: true, connection_id: 'preset:abc' }]);
  assert.strictEqual(await context.connect(), false);
  assert.match(els['google-ws-detail'].textContent, /desktop app/);
});
