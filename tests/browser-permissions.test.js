const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');

const { EventEmitter } = require('events');
const { applyBrowserPermissions, createPermissionPrompt } = require('../shell/browser-permissions');

function fakeSession() {
  const s = {};
  s.setPermissionRequestHandler = (fn) => (s.request = fn);
  s.setPermissionCheckHandler = (fn) => (s.check = fn);
  s.setDisplayMediaRequestHandler = (fn, opts) => {
    s.display = fn;
    s.displayOpts = opts;
  };
  return s;
}

const PERMISSIONS = [
  'media',
  'display-capture',
  'clipboard-read',
  'clipboard-sanitized-write',
  'notifications',
  'local-network-access',
  'idle-detection',
  'geolocation',
];

test('the Browser pane denies every permission request and check', () => {
  const ses = fakeSession();
  applyBrowserPermissions(ses);
  for (const p of PERMISSIONS) {
    let granted;
    ses.request(null, p, (ok) => (granted = ok), { requestingUrl: 'https://app.slack.com/' });
    assert.strictEqual(granted, false, `request ${p}`);
    assert.strictEqual(ses.check(null, p, 'https://teams.microsoft.com'), false, `check ${p}`);
  }
});

test('the Browser pane refuses screen capture without a system picker', () => {
  const ses = fakeSession();
  applyBrowserPermissions(ses);
  let result;
  ses.display({}, (r) => (result = r));
  assert.deepStrictEqual(result, {});
  assert.strictEqual(ses.displayOpts, undefined);
});

test('main.js gives only the Browser pane the deny-all policy', () => {
  const src = fs.readFileSync(path.join(__dirname, '../shell/main.js'), 'utf8');
  assert.match(
    src,
    /if \(id === BROWSER_PANE_ID\) applyBrowserPermissions\(ses, _browserPrompt\);\s*else applyMediaPermissions\(ses\);/,
  );
});

function setup() {
  const events = [];
  const prompt = createPermissionPrompt({ onChange: (ev) => events.push(ev) });
  const ses = fakeSession();
  applyBrowserPermissions(ses, prompt);
  const ask = (url, wc = null, permission = 'local-network-access') => {
    const out = { value: undefined };
    ses.request(wc, permission, (ok) => (out.value = ok), { requestingUrl: url });
    return out;
  };
  const settle = () => new Promise((r) => setImmediate(r));
  const shown = () => events.filter((e) => e.type === 'show').pop();
  const answer = (allowed) => prompt.answer(shown().token, allowed);
  return { events, prompt, ses, ask, settle, shown, answer };
}

test('a local-network request shows the bar and waits for an answer', async () => {
  const { events, ask, settle, shown, answer } = setup();
  const r = ask('https://sso.example.com/login');
  await settle();
  assert.deepStrictEqual(events, [{ type: 'show', host: 'sso.example.com', token: shown().token }]);
  assert.match(shown().token, /\|https:\/\/sso\.example\.com$/);
  assert.strictEqual(r.value, undefined);
  answer(true);
  await settle();
  assert.strictEqual(r.value, true);
  assert.deepStrictEqual(events[1], { type: 'closed', host: 'sso.example.com', allowed: true });
});

test('Not now denies, and Allow this time is not remembered', async () => {
  const { events, ask, settle, answer } = setup();
  const first = ask('https://sso.example.com/');
  await settle();
  answer(false);
  await settle();
  assert.strictEqual(first.value, false);
  const second = ask('https://sso.example.com/');
  await settle();
  assert.strictEqual(second.value, undefined, 'asks again');
  answer(true);
  await settle();
  assert.strictEqual(second.value, true);
  const third = ask('https://sso.example.com/');
  await settle();
  assert.strictEqual(third.value, undefined, 'still asks after an allow');
  assert.strictEqual(events.filter((e) => e.type === 'show').length, 3);
});

test('no other permission ever prompts', async () => {
  const { events, ask, settle } = setup();
  for (const p of PERMISSIONS.filter((x) => x !== 'local-network-access')) {
    const r = ask('https://sso.example.com/', null, p);
    await settle();
    assert.strictEqual(r.value, false, p);
  }
  assert.deepStrictEqual(events, []);
});

test('non-web origins and a missing URL are denied without prompting', async () => {
  const { events, ask, settle } = setup();
  for (const url of ['file:///C:/x.html', 'chrome://settings', 'not a url', undefined]) {
    const r = ask(url);
    await settle();
    assert.strictEqual(r.value, false, String(url));
  }
  assert.deepStrictEqual(events, []);
});

test('the permission check stays denied even after an allow', async () => {
  const { ses, ask, settle, answer } = setup();
  ask('https://sso.example.com/');
  await settle();
  answer(true);
  await settle();
  assert.strictEqual(ses.check(null, 'local-network-access', 'https://sso.example.com'), false);
});

test('a second site queues behind the first and shows after it closes', async () => {
  const { events, ask, settle, answer } = setup();
  const a = ask('https://a.example.com/');
  const b = ask('https://b.example.com/');
  await settle();
  assert.deepStrictEqual(events, [{ type: 'show', host: 'a.example.com', token: events[0].token }]);
  answer(true);
  await settle();
  assert.strictEqual(a.value, true);
  assert.strictEqual(b.value, undefined);
  assert.deepStrictEqual(
    events.slice(1).map((e) => `${e.type}:${e.host}`),
    ['closed:a.example.com', 'show:b.example.com'],
  );
  answer(false);
  await settle();
  assert.strictEqual(b.value, false);
});

test('repeat requests from one origin share a single prompt and answer', async () => {
  const { events, ask, settle, answer } = setup();
  const a = ask('https://sso.example.com/a');
  const b = ask('https://sso.example.com/b');
  await settle();
  assert.strictEqual(events.filter((e) => e.type === 'show').length, 1);
  answer(true);
  await settle();
  assert.strictEqual(a.value, true);
  assert.strictEqual(b.value, true);
});

test('navigating the asking page away denies and closes the bar', async () => {
  const { events, ask, settle } = setup();
  const wc = new EventEmitter();
  const r = ask('https://sso.example.com/', wc);
  await settle();
  wc.emit('did-start-navigation', {}, 'https://elsewhere.example.com/', false, true);
  await settle();
  assert.strictEqual(r.value, false);
  assert.deepStrictEqual(events[1], { type: 'closed', host: 'sso.example.com', allowed: false });
});

test('same-document navigation and subframe loads keep the prompt open', async () => {
  const { events, ask, settle, answer } = setup();
  const wc = new EventEmitter();
  const r = ask('https://sso.example.com/', wc);
  await settle();
  wc.emit('did-start-navigation', {}, 'https://sso.example.com/#x', true, true);
  wc.emit('did-start-navigation', {}, 'https://ads.example.com/', false, false);
  await settle();
  assert.strictEqual(r.value, undefined);
  assert.strictEqual(events.length, 1);
  answer(true);
  await settle();
  assert.strictEqual(r.value, true);
});

test('navigation events in the single-argument shape also deny', async () => {
  const { ask, settle } = setup();
  const wc = new EventEmitter();
  const r = ask('https://sso.example.com/', wc);
  await settle();
  wc.emit('did-start-navigation', {
    url: 'https://x.example.com/',
    isMainFrame: true,
    isSameDocument: false,
  });
  await settle();
  assert.strictEqual(r.value, false);
});

test('closing the asking window denies, and a queued entry whose page left is dropped', async () => {
  const { events, prompt, ask, settle } = setup();
  const wcA = new EventEmitter();
  const wcB = new EventEmitter();
  const a = ask('https://a.example.com/', wcA);
  const b = ask('https://b.example.com/', wcB);
  await settle();
  wcB.emit('destroyed');
  await settle();
  assert.strictEqual(b.value, false);
  assert.deepStrictEqual(events, [{ type: 'show', host: 'a.example.com', token: events[0].token }]);
  wcA.emit('destroyed');
  await settle();
  assert.strictEqual(a.value, false);
  assert.deepStrictEqual(events[1], { type: 'closed', host: 'a.example.com', allowed: false });
  assert.strictEqual(prompt.host(), '');
});

test('answering releases the page listeners', async () => {
  const { ask, settle, answer } = setup();
  const wc = new EventEmitter();
  ask('https://sso.example.com/', wc);
  await settle();
  assert.strictEqual(wc.listenerCount('did-start-navigation'), 1);
  answer(true);
  await settle();
  assert.strictEqual(wc.listenerCount('did-start-navigation'), 0);
  assert.strictEqual(wc.listenerCount('destroyed'), 0);
});

test('only an explicit true allows', async () => {
  const { ask, settle, answer } = setup();
  const r = ask('https://sso.example.com/');
  await settle();
  answer('yes');
  await settle();
  assert.strictEqual(r.value, false);
});

test('a stale approval for a removed prompt neither allows nor denies the next one', async () => {
  const { events, prompt, ask, settle, shown } = setup();
  const wcA = new EventEmitter();
  const a = ask('https://a.example.com/', wcA);
  const b = ask('https://b.example.com/');
  await settle();
  const staleA = shown().token;
  wcA.emit('destroyed');
  await settle();
  assert.strictEqual(a.value, false, 'A is denied when its page goes away');
  assert.strictEqual(shown().host, 'b.example.com');
  assert.notStrictEqual(shown().token, staleA);
  assert.strictEqual(prompt.answer(staleA, true), false);
  await settle();
  assert.strictEqual(b.value, undefined, 'B is not granted by the stale answer');
  assert.strictEqual(prompt.host(), 'b.example.com');
  assert.strictEqual(
    events.filter((e) => e.type === 'closed' && e.host === 'b.example.com').length,
    0,
  );
  assert.strictEqual(prompt.answer(shown().token, true), true);
  await settle();
  assert.strictEqual(b.value, true);
});

test('answers with a missing, forged or malformed token change nothing', async () => {
  const { prompt, ask, settle, shown } = setup();
  const r = ask('https://sso.example.com/');
  await settle();
  const good = shown().token;
  for (const bad of [
    undefined,
    null,
    '',
    'sso.example.com',
    `${good}x`,
    `x${good}`,
    1,
    {},
    [good],
  ]) {
    assert.strictEqual(prompt.answer(bad, true), false, String(bad));
  }
  assert.strictEqual(prompt.answer(), false);
  await settle();
  assert.strictEqual(r.value, undefined);
  assert.strictEqual(prompt.host(), 'sso.example.com');
  assert.strictEqual(prompt.answer(good, true), true);
  await settle();
  assert.strictEqual(r.value, true);
});

test('a token answers its prompt once; a repeat for the same token is ignored', async () => {
  const { prompt, ask, settle, shown } = setup();
  const a = ask('https://a.example.com/');
  const b = ask('https://b.example.com/');
  await settle();
  const first = shown().token;
  assert.strictEqual(prompt.answer(first, true), true);
  await settle();
  assert.strictEqual(prompt.answer(first, true), false);
  await settle();
  assert.strictEqual(a.value, true);
  assert.strictEqual(b.value, undefined, 'the repeat does not allow the next site');
});

test('every prompt for the same origin gets a fresh token', async () => {
  const { prompt, ask, settle, shown } = setup();
  ask('https://sso.example.com/');
  await settle();
  const one = shown().token;
  prompt.answer(one, false);
  await settle();
  ask('https://sso.example.com/');
  await settle();
  const two = shown().token;
  assert.notStrictEqual(one, two);
  assert.strictEqual(prompt.answer(one, true), false, 'the old token cannot answer the new prompt');
  assert.strictEqual(prompt.host(), 'sso.example.com');
});

test('several waiters on one origin share one prompt, one token and one answer', async () => {
  const { events, prompt, ask, settle, shown } = setup();
  const wc1 = new EventEmitter();
  const wc2 = new EventEmitter();
  const a = ask('https://sso.example.com/a', wc1);
  const b = ask('https://sso.example.com/b', wc2);
  const c = ask('https://sso.example.com/c', null);
  await settle();
  assert.strictEqual(events.filter((e) => e.type === 'show').length, 1);
  prompt.answer(shown().token, true);
  await settle();
  assert.deepStrictEqual([a.value, b.value, c.value], [true, true, true]);
  assert.strictEqual(events.filter((e) => e.type === 'closed').length, 1);
});

test('main.js wires the bar: answer channels are main-toolbar only, Esc closes it before pick mode', () => {
  const main = fs.readFileSync(path.join(__dirname, '../shell/main.js'), 'utf8');
  for (const ch of ['toolbar:permission-answer', 'toolbar:permission-height']) {
    const i = main.indexOf(`ipcMain.on('${ch}'`);
    assert.ok(i >= 0, ch);
    assert.match(main.slice(i, i + 150), /_isMainToolbar\(e\)/, ch);
  }
  assert.match(main, /_browserPrompt\.answer\(_permBarToken, false\)/);
  assert.match(main, /_permBarH/);
  const top = main.match(/const top = TOOLBAR_H \+ _permBarOffset\(\);/g) || [];
  assert.strictEqual(top.length, 2, 'both layout branches push the pane down');
  assert.match(main, /permHost: _permBarShown\(\) \? _permBarHost : ''/);
  assert.match(main, /permToken: _permBarShown\(\) \? _permBarToken : ''/);
  const webPin = fs.readFileSync(path.join(__dirname, '../shell/web-pin.js'), 'utf8');
  assert.match(
    webPin,
    /if \(event\.defaultPrevented\) return;\s*event\.preventDefault\(\);\s*stop\(CANCELLED\)/,
  );
});

test('toolbar renders the bar with the agreed copy, button order and Esc handling', () => {
  const tb = fs.readFileSync(path.join(__dirname, '../shell/toolbar.html'), 'utf8');
  assert.match(tb, /wants to connect to devices on your local network\./);
  assert.match(tb, /Some company sign-in checks need this\./);
  assert.match(tb, /id="tb-pbar-no">Not now<[\s\S]*id="tb-pbar-yes">Allow this time</);
  assert.match(tb, /role="group"/);
  assert.match(tb, /@container \(max-width: 520px\)/);
  assert.match(tb, /@container \(max-width: 300px\)/);
  assert.match(tb, /if \(e\.key === 'Escape' && permOpen\(\)\) \{[\s\S]{0,80}answerPerm\(false\)/);
  assert.match(tb, /renderPerm\(state\)/);
  assert.match(tb, /'toolbar:permission-answer'/);
  assert.match(tb, /'toolbar:permission-height'/);
});

function toolbarPermBlock() {
  const tb = fs.readFileSync(path.join(__dirname, '../shell/toolbar.html'), 'utf8');
  const start = tb.indexOf('const elPerm = document.getElementById');
  const end = tb.indexOf('// ── Keyboard shortcuts');
  assert.ok(start > 0 && end > start, 'permission block found in toolbar.html');
  return tb.slice(start, end);
}

function runToolbarPerm() {
  const els = {};
  const el = (id) => {
    if (!els[id]) {
      const listeners = {};
      els[id] = {
        id,
        hidden: true,
        textContent: '',
        offsetHeight: 0,
        focused: false,
        listeners,
        addEventListener: (type, fn) => (listeners[type] = fn),
        focus() {
          this.focused = true;
        },
        click() {
          listeners.click();
        },
      };
    }
    return els[id];
  };
  const sent = [];
  const announced = [];
  const api = new Function(
    'document',
    'ipcRenderer',
    'announcePin',
    'ResizeObserver',
    `${toolbarPermBlock()}\nreturn { renderPerm, answerPerm, permOpen };`,
  )(
    { getElementById: el },
    { send: (channel, payload) => sent.push({ channel, payload }) },
    (msg) => announced.push(msg),
    class {
      observe() {}
    },
  );
  return { api, el, sent, announced };
}

test('toolbar buttons answer with the token of the prompt that is showing', () => {
  const { api, el, sent } = runToolbarPerm();
  api.renderPerm({ permHost: 'a.example.com', permToken: 'tok-a', permTake: true });
  assert.strictEqual(el('tb-perm').hidden, false);
  assert.strictEqual(el('tb-pbar-host').textContent, 'a.example.com');
  el('tb-pbar-yes').click();
  el('tb-pbar-no').click();
  assert.deepStrictEqual(sent, [
    { channel: 'toolbar:permission-answer', payload: { token: 'tok-a', allow: true } },
    { channel: 'toolbar:permission-answer', payload: { token: 'tok-a', allow: false } },
  ]);
});

test('toolbar picks up a new token when the next prompt replaces the shown one', () => {
  const { api, el, sent } = runToolbarPerm();
  api.renderPerm({ permHost: 'a.example.com', permToken: 'tok-a', permTake: true });
  api.renderPerm({ permHost: 'b.example.com', permToken: 'tok-b', permTake: true });
  el('tb-pbar-yes').click();
  api.renderPerm({ permHost: 'b.example.com', permToken: 'tok-b2', permTake: true });
  el('tb-pbar-no').click();
  assert.deepStrictEqual(
    sent.map((s) => s.payload),
    [
      { token: 'tok-b', allow: true },
      { token: 'tok-b2', allow: false },
    ],
  );
});

test('toolbar hides the bar and sends no token once the prompt is gone or untokened', () => {
  const { api, el, sent } = runToolbarPerm();
  api.renderPerm({ permHost: 'a.example.com', permToken: 'tok-a', permTake: true });
  api.renderPerm({ permHost: '', permToken: '' });
  assert.strictEqual(el('tb-perm').hidden, true);
  assert.strictEqual(api.permOpen(), false);
  el('tb-pbar-yes').click();
  api.renderPerm({ permHost: 'a.example.com' });
  el('tb-pbar-no').click();
  assert.deepStrictEqual(
    sent.map((s) => s.payload),
    [
      { token: '', allow: true },
      { token: '', allow: false },
    ],
  );
});

function loadNavigationPolicy() {
  const Module = require('module');
  const created = [];
  const stub = {
    shell: { openExternal: () => Promise.resolve() },
    BrowserWindow: class {
      constructor(opts) {
        created.push(opts);
        this.webContents = new EventEmitter();
        this.loadURL = () => {};
      }
    },
  };
  const policyPath = require.resolve('../shell/navigation-policy');
  const realLoad = Module._load;
  Module._load = function (request, ...rest) {
    return request === 'electron' ? stub : realLoad.call(this, request, ...rest);
  };
  delete require.cache[policyPath];
  try {
    return { policy: require(policyPath), created };
  } finally {
    Module._load = realLoad;
    delete require.cache[policyPath];
  }
}

function policyView(opts) {
  const { policy, created } = loadNavigationPolicy();
  const parentSession = fakeSession();
  applyBrowserPermissions(parentSession, createPermissionPrompt({ onChange() {} }));
  const wc = new EventEmitter();
  wc.session = parentSession;
  wc.isDestroyed = () => false;
  wc.setMaxListeners = () => {};
  wc.setWindowOpenHandler = (fn) => (wc.openHandler = fn);
  wc.loadURL = () => {};
  policy.applyNavigationPolicy({ webContents: wc }, opts);
  return { wc, parentSession, created };
}

test('auth, blank and home-host popups reuse the restrictive parent session', () => {
  const { wc, parentSession } = policyView({
    homeHosts: ['example.com'],
    openLinksInPane: true,
  });
  for (const url of [
    'https://login.microsoftonline.com/common/oauth2/authorize',
    'https://sso.corp.example.net/saml/login',
    'about:blank',
    '',
    'https://app.example.com/popout',
  ]) {
    const result = wc.openHandler({ url });
    if (url === 'https://app.example.com/popout') {
      assert.strictEqual(result.action, 'deny', 'non-auth links stay in the pane');
      continue;
    }
    assert.strictEqual(result.action, 'allow', url);
    const prefs = result.overrideBrowserWindowOptions.webPreferences;
    assert.strictEqual(prefs.session, parentSession, `${url} shares the parent session object`);
    assert.strictEqual(prefs.partition, undefined, url);
    assert.strictEqual(prefs.contextIsolation, true);
    assert.strictEqual(prefs.nodeIntegration, false);
    assert.strictEqual(prefs.sandbox, true);
  }
});

test('an auth child window stays under the deny-by-default permission handlers', async () => {
  const { wc, parentSession } = policyView({ homeHosts: [] });
  const { overrideBrowserWindowOptions } = wc.openHandler({
    url: 'https://login.microsoftonline.com/common/oauth2/authorize',
  });
  const childSession = overrideBrowserWindowOptions.webPreferences.session;
  assert.strictEqual(childSession, parentSession);
  for (const p of PERMISSIONS.filter((x) => x !== 'local-network-access')) {
    let granted;
    childSession.request(null, p, (ok) => (granted = ok), {
      requestingUrl: 'https://login.microsoftonline.com/',
    });
    assert.strictEqual(granted, false, p);
    assert.strictEqual(childSession.check(null, p, 'https://login.microsoftonline.com'), false, p);
  }
  let result;
  childSession.display({}, (r) => (result = r));
  assert.deepStrictEqual(result, {});
});

test('file-open child windows also reuse the parent session', () => {
  const { wc, parentSession, created } = policyView({
    homeHosts: ['example.com'],
    fileOpenPattern: /\/files\//,
  });
  const viaOpen = wc.openHandler({ url: 'https://app.example.com/files/a.docx' });
  assert.strictEqual(viaOpen.overrideBrowserWindowOptions.webPreferences.session, parentSession);
  wc.emit('will-navigate', { preventDefault() {} }, 'https://app.example.com/files/b.docx');
  assert.strictEqual(created.length, 1);
  assert.strictEqual(created[0].webPreferences.session, parentSession);
  assert.strictEqual(created[0].webPreferences.sandbox, true);
});

test('popup windows opened from a pane are sandboxed with isolation and no node', () => {
  const src = fs.readFileSync(path.join(__dirname, '../shell/navigation-policy.js'), 'utf8');
  const blocks = src.match(/session: parentSession,[^}]*\}/g) || [];
  assert.ok(blocks.length >= 3);
  for (const b of blocks) {
    assert.match(b, /contextIsolation: true/);
    assert.match(b, /nodeIntegration: false/);
    assert.match(b, /sandbox: true/);
  }
});
