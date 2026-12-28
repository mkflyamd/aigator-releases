const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = source.indexOf('let _googleSignInRun');
const end = source.indexOf('async function _disconnectGoogleWorkspace');
assert(start !== -1 && end > start, 'Google save/connect functions not found in app.js');
const helpersStart = source.indexOf('function _setSignInMsg');
const helpersEnd = source.indexOf('/* ── end sign-in messages');
assert(helpersStart !== -1 && helpersEnd > helpersStart, 'sign-in message helper not found');
const code = source.slice(helpersStart, helpersEnd) + source.slice(start, end);

function el() {
  const classes = new Set();
  const kids = [];
  let text = '';
  return {
    value: '',
    get textContent() {
      return text + kids.map((k) => k.textContent ?? k).join('');
    },
    set textContent(v) {
      text = String(v);
      kids.length = 0;
    },
    className: '',
    disabled: false,
    style: {},
    append(...more) {
      kids.push(...more);
    },
    appendChild(kid) {
      kids.push(kid);
    },
    addEventListener() {},
    setAttribute() {},
    removeAttribute() {},
    classList: {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
    },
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
    document: { getElementById: (id) => els[id] || null, createElement: () => el() },
    setInterval: () => 0,
    clearInterval: () => {},
    window: extra.window || {},
    setTimeout: (fn) => fn(),
    googleAccountValues: extra.accounts || (() => ['a@example.com']),
    openExternal: (url) => extra.opened?.push(url),
    checkSkillConnectionStatus: async () => extra.refreshed?.push(true),
    _refreshGoogleWsCredentials: () => {},
    fetch: (url) => {
      if (url === '/api/config/google/signin')
        return json({ url: 'https://accounts.google.com/x' });
      if (url === '/api/config/google/status') return json(extra.statuses.shift());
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
  assert.match(msg.textContent, /Saved, but Google Workspace didn't reconnect\. Try again\./);
  assert.match(msg.textContent, /Port 8000 is in use by another program/);
  assert.ok(msg.classList.contains('si-msg--warn'));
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
test('a host-only server asks for consent from canonical launch state, ignoring the legacy flag', async () => {
  const asked = [];
  const shell = {
    requestHostConsent: (id) => {
      asked.push(id);
      return Promise.resolve({ ok: true });
    },
  };
  const launch = {
    state: 'needs_host',
    reason: 'Host access is needed',
    host_consent_available: true,
  };
  const { context } = load(
    [
      { ok: false, launch, connection_id: 'preset:abc' },
      { ok: true, ready: true, launch },
    ],
    { window: { gatorShell: shell } },
  );
  assert.strictEqual(await context.connect(), true);
  assert.deepStrictEqual(asked, ['preset:abc']);
});

test('non-host launch states ignore a contradictory legacy consent flag', async () => {
  const asked = [];
  const { context, els } = load(
    [
      {
        ok: false,
        needs_host_consent: true,
        launch: { state: 'blocked', reason: 'Blocked by policy', host_consent_available: false },
        connection_id: 'preset:abc',
        error: 'Blocked by policy',
      },
    ],
    {
      window: {
        gatorShell: {
          requestHostConsent: (id) => {
            asked.push(id);
            return Promise.resolve({ ok: true });
          },
        },
      },
    },
  );
  assert.strictEqual(await context.connect(), false);
  assert.deepStrictEqual(asked, []);
  assert.match(els['google-ws-detail'].textContent, /Blocked by policy/);
});

test('a cancelled consent leaves the server unstarted and says so', async () => {
  const { context, els } = load(
    [
      {
        ok: false,
        launch: {
          state: 'needs_host',
          reason: 'Host access required.',
          host_consent_available: true,
        },
        connection_id: 'preset:abc',
      },
    ],
    {
      window: {
        gatorShell: { requestHostConsent: () => Promise.resolve({ ok: false, cancelled: true }) },
      },
    },
  );
  assert.strictEqual(await context.connect(), false);
  assert.match(els['google-ws-detail'].textContent, /did not allow/);
});

test('without host consent availability, the wizard does not call the desktop bridge', async () => {
  let asked = false;
  const { context, els } = load(
    [
      {
        ok: false,
        launch: {
          state: 'needs_host',
          reason: 'it runs a local server on a port',
          host_consent_available: false,
        },
        connection_id: 'preset:abc',
      },
    ],
    {
      window: {
        gatorShell: {
          requestHostConsent: () => {
            asked = true;
            return Promise.resolve({ ok: true });
          },
        },
      },
    },
  );
  assert.strictEqual(await context.connect(), false);
  assert.strictEqual(asked, false);
  // The wizard states the missing channel itself; it does not repeat the backend's description of the server.
  assert.match(els['google-ws-detail'].textContent, /started without its consent channel/);
  assert.doesNotMatch(els['google-ws-detail'].textContent, /local server on a port/);
});

const modal = { window: { gatorAppConnect: { isOpen: () => true } } };
const account = (signedIn) => ({ accounts: [{ email: 'a@example.com', signed_in: signedIn }] });

test('the sign-in modal opens Google after connecting and waits until the account is signed in', async () => {
  const opened = [];
  const refreshed = [];
  const statuses = [account(false), account(false), account(true)];
  const { context, els } = load(
    { ok: true, ready: true },
    { ...modal, opened, refreshed, statuses },
  );
  await context.save();
  await new Promise((r) => setImmediate(r));
  assert.deepStrictEqual(opened, ['https://accounts.google.com/x']);
  assert.strictEqual(statuses.length, 0);
  assert.strictEqual(refreshed.length, 2, 'once after connecting, once after signing in');
  assert.strictEqual(els['google-ws-cred-msg'].textContent, '');
});

test('an account that is already signed in does not open Google again', async () => {
  const opened = [];
  const { context } = load(
    { ok: true, ready: true },
    { ...modal, opened, statuses: [account(true)] },
  );
  await context.save();
  assert.deepStrictEqual(opened, []);
});

test('the sign-in modal asks for the account before saving', async () => {
  const { context, els } = load({ ok: true, ready: true }, { ...modal, accounts: () => [] });
  await context.save();
  assert.match(els['google-ws-cred-msg'].textContent, /account email/);
});

test('saving from Settings does not start a sign-in', async () => {
  const opened = [];
  const { context } = load({ ok: true, ready: true }, { opened });
  await context.save();
  assert.deepStrictEqual(opened, []);
});
