const assert = require('assert');
const test = require('node:test');

const { createPartnerRail } = require('../shell/partner-rail');

const BASE = 'http://127.0.0.1:8002';
const HOST = { alive: true, minimized: false, rect: { left: 100, top: 50, right: 900, bottom: 650 } };
const empty = { approvals: [], commands: [], host: null };

function setup(polls, response = 0) {
  const calls = [];
  const windows = [];
  const dialogs = [];
  class FakeWindow {
    constructor(opts) {
      this.opts = opts;
      this.visible = false;
      this.closed = false;
      this.setBoundsCount = 0;
      this.handlers = {};
      this.webContents = {
        session: { clearCache: async () => {} },
        setWindowOpenHandler() {},
        on: (name, fn) => {
          (this.handlers[name] = this.handlers[name] || []).push(fn);
        },
        loadURL: (url) => {
          this.url = url;
        },
        getURL: () => this.url || '',
        executeJavaScript: async (script) => {
          this.scripts.push(script);
        },
      };
      this.scripts = [];
      windows.push(this);
    }
    on() {}
    loadURL(url) {
      this.url = url;
    }
    setBounds(b) {
      this.bounds = b;
      this.setBoundsCount += 1;
    }
    isVisible() {
      return this.visible;
    }
    showInactive() {
      this.visible = true;
    }
    hide() {
      this.visible = false;
    }
    isDestroyed() {
      return this.closed;
    }
    close() {
      this.closed = true;
    }
  }
  const electron = {
    BrowserWindow: FakeWindow,
    dialog: {
      showMessageBox: async (opts) => {
        dialogs.push(opts);
        return { response };
      },
    },
    screen: {
      screenToDipRect: (_win, rect) => rect,
      getDisplayMatching: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1040 } }),
    },
  };
  const backendRequest = async (method, path, opts = {}) => {
    calls.push({ method, path, headers: opts.headers, body: opts.body });
    if (path === '/api/csrf') return { csrf_token: 'aigator-fake-api-key' };
    if (path === '/api/sdk/shell/poll') return polls.shift() || empty;
    return { ok: true };
  };
  const policied = [];
  const outlook = {
    url: 'https://outlook.office.com/mail/',
    session: () => ({ partition: 'persist:outlook' }),
    pinModule: 'PIN_MODULE',
    homeHosts: ['outlook.office.com'],
    applyPolicy: (win) => policied.push(win),
  };
  const rail = createPartnerRail({ electron, backendRequest, backendUrl: BASE, outlook });
  return { rail, calls, windows, dialogs, policied };
}

const open = (host) => ({ approvals: [], commands: [{ type: 'rail.open' }], host });
const follow = (host) => ({ approvals: [], commands: [], host });
const flush = () => new Promise((resolve) => setImmediate(resolve));

test('asks about a pairing request once and relays the answer', async () => {
  const request = { id: 'p1', host_name: 'Synapse', origin: 'https://synapse.example' };
  const { rail, calls, dialogs } = setup([
    { ...empty, approvals: [request] },
    { ...empty, approvals: [request] },
  ]);
  await rail.tick();
  await rail.tick();
  await flush();
  assert.strictEqual(dialogs.length, 1);
  assert(dialogs[0].message.includes('https://synapse.example'));
  const approve = calls.find((c) => c.path === '/api/sdk/shell/approve');
  assert.deepStrictEqual(approve.body, { id: 'p1', allow: true });
  assert.strictEqual(approve.headers['X-CSRF-Token'], 'aigator-fake-api-key');
});

test('rail.open creates a locked-down rail window docked beside the host', async () => {
  const { rail, windows } = setup([open(HOST)]);
  await rail.tick();
  assert.strictEqual(windows.length, 1);
  const win = windows[0];
  assert.strictEqual(win.url, BASE + '/static/partner_rail.html');
  assert.strictEqual(win.opts.webPreferences.nodeIntegration, false);
  assert.strictEqual(win.opts.webPreferences.contextIsolation, true);
  assert.strictEqual(win.opts.webPreferences.sandbox, true);
  assert.deepStrictEqual(win.bounds, { x: 900, y: 50, width: 56, height: 600 });
  assert.strictEqual(win.visible, true);
});

test('the rail follows the host and only repositions when it moved', async () => {
  const moved = { ...HOST, rect: { left: 200, top: 80, right: 1000, bottom: 700 } };
  const { rail, windows } = setup([open(HOST), follow(HOST), follow(moved)]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[0].setBoundsCount, 1);
  await rail.tick();
  assert.strictEqual(windows[0].setBoundsCount, 2);
  assert.deepStrictEqual(windows[0].bounds, { x: 1000, y: 80, width: 56, height: 620 });
});

test('the rail hides while the host is minimized and returns with it', async () => {
  const minimized = { alive: true, minimized: true, rect: null };
  const { rail, windows } = setup([open(HOST), follow(minimized), follow(HOST)]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[0].visible, false);
  await rail.tick();
  assert.strictEqual(windows[0].visible, true);
});

test('the rail closes when the host goes away', async () => {
  const gone = { alive: false, minimized: false, rect: null };
  const { rail, windows } = setup([open(HOST), follow(gone)]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[0].closed, true);
});

test('rail.close closes the rail', async () => {
  const { rail, windows } = setup([
    open(HOST),
    { approvals: [], commands: [{ type: 'rail.close' }], host: null },
  ]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[0].closed, true);
});

test('a window is not created before rail.open', async () => {
  const { rail, windows } = setup([follow(HOST)]);
  await rail.tick();
  assert.strictEqual(windows.length, 0);
});

test('repeated rail.open reuses the one window and rail.close with none open is a no-op', async () => {
  const { rail, windows } = setup([
    { approvals: [], commands: [{ type: 'rail.close' }], host: null },
    { approvals: [], commands: [{ type: 'rail.open' }, { type: 'rail.open' }], host: HOST },
    open(HOST),
  ]);
  await rail.tick();
  assert.strictEqual(windows.length, 0);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows.length, 1);
  assert.strictEqual(windows[0].setBoundsCount, 1);
});

test('commands run in order: open then close leaves no rail', async () => {
  const { rail, windows } = setup([
    { approvals: [], commands: [{ type: 'rail.open' }, { type: 'rail.close' }], host: HOST },
    follow(HOST),
  ]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows.length, 0);
});

test('the pairing dialog defaults to Deny and Allow relays allow true', async () => {
  const request = { id: 'p2', host_name: 'Synapse', origin: 'https://synapse.example' };
  const { rail, calls, dialogs } = setup([{ ...empty, approvals: [request] }]);
  await rail.tick();
  await flush();
  assert.strictEqual(dialogs[0].defaultId, 1);
  assert.strictEqual(dialogs[0].cancelId, 1);
  assert.deepStrictEqual(dialogs[0].buttons, ['Allow', 'Deny']);
  const approve = calls.find((c) => c.path === '/api/sdk/shell/approve');
  assert.deepStrictEqual(approve.body, { id: 'p2', allow: true });
});

test('closing the pairing dialog (the Deny response) relays allow false', async () => {
  const request = { id: 'p3', host_name: 'Synapse', origin: 'https://synapse.example' };
  const { rail, calls } = setup([{ ...empty, approvals: [request] }], 1);
  await rail.tick();
  await flush();
  const approve = calls.find((c) => c.path === '/api/sdk/shell/approve');
  assert.deepStrictEqual(approve.body, { id: 'p3', allow: false });
});

test('a rail window destroyed externally is recreated at the host bounds', async () => {
  const { rail, windows } = setup([open(HOST), follow(HOST)]);
  await rail.tick();
  windows[0].closed = true;
  await rail.tick();
  assert.strictEqual(windows.length, 2);
  assert.deepStrictEqual(windows[1].bounds, { x: 900, y: 50, width: 56, height: 600 });
});

test('stop() while a poll is pending prevents a window from being created', async () => {
  let release;
  const pending = new Promise((resolve) => {
    release = resolve;
  });
  const { rail, windows } = setup([pending]);
  const ticking = rail.tick();
  await flush();
  rail.stop();
  release(open(HOST));
  await ticking;
  assert.strictEqual(windows.length, 0);
});

const pane = (id, host = HOST) => ({
  approvals: [],
  commands: [{ type: 'pane.open', app_id: id }],
  host,
});

test('pane.open puts the pane between the host and the dock', async () => {
  const { rail, windows } = setup([open(HOST), pane('context')]);
  await rail.tick();
  await rail.tick();
  const [dock, ctx] = windows;
  assert.strictEqual(ctx.url, BASE + '/static/partner_context.html');
  assert.strictEqual(ctx.opts.webPreferences.sandbox, true);
  assert.deepStrictEqual(ctx.bounds, { x: 900, y: 50, width: 420, height: 600 });
  assert.deepStrictEqual(dock.bounds, { x: 1320, y: 50, width: 56, height: 600 });
  assert.strictEqual(ctx.visible, true);
});

test('the outlook pane is its own window on the outlook session with the nav policy', async () => {
  const { rail, windows, policied } = setup([open(HOST), pane('outlook')]);
  await rail.tick();
  await rail.tick();
  const out = windows[1];
  assert.strictEqual(out.url, 'https://outlook.office.com/mail/');
  assert.deepStrictEqual(out.opts.webPreferences.session, { partition: 'persist:outlook' });
  assert.deepStrictEqual(policied, [out]);
});

test('only one pane is open at a time and the same icon closes it', async () => {
  const { rail, windows } = setup([open(HOST), pane('context'), pane('outlook'), pane('outlook')]);
  await rail.tick();
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[1].closed, true);
  assert.strictEqual(windows[2].closed, false);
  await rail.tick();
  assert.strictEqual(windows[2].closed, true);
  assert.deepStrictEqual(windows[0].bounds, { x: 900, y: 50, width: 56, height: 600 });
});

test('the dock is told which pane is active', async () => {
  const { rail, windows } = setup([open(HOST), pane('outlook')]);
  await rail.tick();
  await rail.tick();
  assert.deepStrictEqual(windows[0].scripts, ['window.setActive && window.setActive("outlook")']);
});

test('pane and dock follow the host and hide with it', async () => {
  const moved = { ...HOST, rect: { left: 200, top: 80, right: 1000, bottom: 700 } };
  const minimized = { alive: true, minimized: true, rect: null };
  const { rail, windows } = setup([open(HOST), pane('context'), follow(moved), follow(minimized)]);
  await rail.tick();
  await rail.tick();
  await rail.tick();
  assert.deepStrictEqual(windows[1].bounds, { x: 1000, y: 80, width: 420, height: 620 });
  assert.deepStrictEqual(windows[0].bounds, { x: 1420, y: 80, width: 56, height: 620 });
  await rail.tick();
  assert.strictEqual(windows[0].visible, false);
  assert.strictEqual(windows[1].visible, false);
});

test('the pane closes with the rail and pane.open before rail.open is ignored', async () => {
  const gone = { alive: false, minimized: false, rect: null };
  const { rail, windows } = setup([pane('context'), open(HOST), pane('context'), follow(gone)]);
  await rail.tick();
  assert.strictEqual(windows.length, 0);
  await rail.tick();
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows[1].closed, true);
});

test('an unknown app id opens nothing', async () => {
  const { rail, windows } = setup([open(HOST), pane('teams')]);
  await rail.tick();
  await rail.tick();
  assert.strictEqual(windows.length, 1);
});

const layouts = (calls) =>
  calls.filter((c) => c.path === '/api/sdk/shell/layout').map((c) => c.body.inset);

test('the host page is told how much of it the strip covers, only when that changes', async () => {
  const wide = { ...HOST, rect: { left: 0, top: 0, right: 1900, bottom: 1000 } };
  const { rail, calls } = setup([open(wide), follow(wide), pane('context', wide), follow(wide)]);
  await rail.tick();
  await rail.tick();
  await rail.tick();
  await rail.tick();
  await flush();
  assert.deepStrictEqual(layouts(calls), [36, 456]);
});

test('no inset is sent when the strip fits beside the host, and closing resets it', async () => {
  const { rail, calls } = setup([open(HOST), follow(HOST)]);
  await rail.tick();
  await rail.tick();
  await flush();
  assert.deepStrictEqual(layouts(calls), []);
  const wide = { ...HOST, rect: { left: 0, top: 0, right: 1900, bottom: 1000 } };
  const next = setup([open(wide), { approvals: [], commands: [{ type: 'rail.close' }], host: wide }]);
  await next.rail.tick();
  await next.rail.tick();
  await flush();
  assert.deepStrictEqual(layouts(next.calls), [36, 0]);
});

test('the outlook pane gets the pin button and hands a pinned email to the backend', async () => {
  const { rail, windows, calls } = setup([open(HOST), pane('outlook')]);
  await rail.tick();
  await rail.tick();
  const out = windows[1];
  let pending = { id: 'AAMk/1=', label: 'Quarterly numbers' };
  out.webContents.executeJavaScript = async (script) => {
    out.scripts.push(script);
    if (!script.includes('__gatorPinCtx')) return undefined;
    const taken = pending;
    pending = null;
    return taken;
  };
  out.handlers['dom-ready'].forEach((fn) => fn());
  assert.strictEqual(out.scripts[0], 'PIN_MODULE');
  await new Promise((resolve) => setTimeout(resolve, 400));
  const handoffs = calls.filter((c) => c.path === '/api/sdk/shell/handoff');
  assert.strictEqual(handoffs.length, 1);
  assert.deepStrictEqual(handoffs[0].body, {
    label: 'Quarterly numbers',
    url: 'https://outlook.office.com/mail/inbox/id/AAMk%2F1%3D',
  });
  assert.strictEqual(handoffs[0].headers['X-CSRF-Token'], 'aigator-fake-api-key');
});

test('a pin is ignored while the outlook pane is not on an outlook host', async () => {
  const { rail, windows, calls } = setup([open(HOST), pane('outlook')]);
  await rail.tick();
  await rail.tick();
  const out = windows[1];
  out.url = 'https://evil.example/';
  out.webContents.executeJavaScript = async () => ({ id: 'x', label: 'forged' });
  await new Promise((resolve) => setTimeout(resolve, 400));
  assert.strictEqual(calls.filter((c) => c.path === '/api/sdk/shell/handoff').length, 0);
});
