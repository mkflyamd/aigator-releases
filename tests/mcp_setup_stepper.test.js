// One stepping dialog renders the backend's `setup` list. The front end never computes a step or a state: it shows
// what the row's `setup` says and runs the one action for the current step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'mcp_setup_stepper.js'),
  'utf8',
);

function fakeDom() {
  const make = (tag) => ({
    tag,
    children: [],
    className: '',
    style: {},
    attrs: {},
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
    addEventListener() {},
    focus() {},
    remove() {
      this.removed = true;
    },
    set textContent(v) {
      this._t = v;
    },
    get textContent() {
      return this._t || '';
    },
    get firstChild() {
      return this.children[0] || null;
    },
  });
  const root = make('div');
  return {
    root,
    document: {
      createElement: make,
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: () => root,
      body: make('body'),
      addEventListener() {},
      removeEventListener() {},
      activeElement: null,
    },
  };
}

function text(node, out = []) {
  if (node && node.textContent) out.push(node.textContent);
  ((node && node.children) || []).forEach((c) => text(c, out));
  return out.join('\n');
}

function findButton(node, label) {
  if (node && node.tag === 'button' && (node.textContent || '') === label) return node;
  for (const c of (node && node.children) || []) {
    const hit = findButton(c, label);
    if (hit) return hit;
  }
  return null;
}

function boot(extra = {}) {
  const { root, document } = fakeDom();
  const context = {
    document,
    window: {},
    console,
    setTimeout,
    clearTimeout,
    Set,
    Map,
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    ...extra,
  };
  context.window.document = document;
  vm.createContext(context);
  vm.runInContext(source, context);
  return { context, root };
}

test('the stepper shows every step, names the current one, and counts position', () => {
  const { context, root } = boot();
  const h = context.window.openMcpSetupStepper(
    {
      id: 'c1',
      name: 'Snowflake',
      setup: [
        { key: 'review', state: 'current', detail: '' },
        { key: 'prepare', state: 'pending', detail: '' },
        { key: 'start', state: 'pending', detail: '' },
      ],
    },
    { entry: 'connect' },
  );
  // The dot strip is a numbered chain (1..N), not a list of names — the step name is the body heading.
  assert.match(text(root), /Snowflake/);
  assert.doesNotMatch(text(root), /Step \d of \d/, 'the strip carries dots only, no step counter');
  const dots = [];
  (function walk(n) {
    if (n && n.className && /(^|\s)mcp-step-dot(\s|$)/.test(n.className)) dots.push(n);
    ((n && n.children) || []).forEach(walk);
  })(root);
  assert.equal(dots.length, 2);
  assert.ok(dots[0].className.includes('cur'));
  assert.match(
    text(dots[0]),
    /Allow, current step/,
    'the dot keeps its name and state as screen-reader text',
  );
  assert.ok(findNode(dots[0], (n) => /(^|\s)sr-only(\s|$)/.test(n.className)));
  assert.equal(dots[0].attrs['aria-current'], 'step');
  assert.match(text(dots[1]), /Set up, pending/);
  assert.match(text(root), /Review permissions/);
  assert.match(
    text(root),
    /Snowflake runs in Gator’s sandbox and can reach only the following\. Nothing else on this computer\./,
  );
  assert.ok(findButton(root, 'Approve and set up'));
  h.close();
});

// A fetch double that records each URL and answers per path. `conn` is mutated the way the backend would after each
// step, so the refetch returns a row whose `setup` has advanced.
function scriptedFetch(conn, calls) {
  return async (url, init) => {
    calls.push({ url, body: init && init.body });
    if (url.endsWith('/sandbox/approve')) return { ok: true, json: async () => ({ ok: true }) };
    if (url.endsWith('/sandbox/prepare'))
      return { ok: true, json: async () => ({ ok: true, job: 'j1' }) };
    if (url.includes('/sandbox/prepare/j1')) {
      conn.setup = [
        { key: 'prepare', state: 'done', detail: '' },
        { key: 'start', state: 'current', detail: '' },
      ];
      return { ok: true, json: async () => ({ ok: true, state: 'done', error: '' }) };
    }
    if (url.endsWith('/health')) {
      conn.setup = conn.setup.map((x) => ({ ...x, state: 'done' }));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
}

test('Allow runs approve, prepare and start in one go, ending on Connected without another click', async () => {
  const calls = [];
  const conn = {
    id: 'c1',
    name: 'S',
    setup: [
      { key: 'review', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const { context, root } = boot({ fetch: scriptedFetch(conn, calls) });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'review' });
  const urls = calls.map((c) => c.url);
  const at = (suffix) => urls.findIndex((u) => u.endsWith(suffix) || u.includes(suffix));
  assert.ok(at('/sandbox/approve') !== -1 && at('/sandbox/approve') < at('/sandbox/prepare'));
  assert.ok(at('/sandbox/prepare/j1') !== -1);
  assert.ok(at('/health') > at('/sandbox/prepare/j1'), 'start runs by itself after prepare');
  assert.match(text(root), /S is ready/);
});

test('a prepare job that fails shows its reason and leaves the step to try again', async () => {
  const calls = [];
  const conn = { id: 'c2', name: 'S', setup: [{ key: 'prepare', state: 'current', detail: '' }] };
  const fetch = async (url) => {
    calls.push({ url });
    if (url.endsWith('/sandbox/prepare'))
      return { ok: true, json: async () => ({ ok: true, job: 'jf' }) };
    if (url.includes('/sandbox/prepare/jf'))
      return {
        ok: true,
        json: async () => ({ ok: true, state: 'failed', error: 'uv is not installed' }),
      };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /S didn’t start/);
  assert.match(t, /uv is not installed/);
  assert.match(t, /Try again|Retry/i);
  assert.equal(
    calls.filter((c) => c.url.endsWith('/sandbox/prepare')).length,
    1,
    'a failure is not retried on its own',
  );
});

test('a prepare job the backend no longer knows (it restarted) ends the wait at once with a retryable reason', async () => {
  // Jobs live in the backend's memory. After a restart the status route answers 404 with no state; polling on would
  // show the last phase for half an hour before saying anything.
  const calls = [];
  const conn = { id: 'c2', name: 'S', setup: [{ key: 'prepare', state: 'current', detail: '' }] };
  const fetch = async (url) => {
    calls.push({ url });
    if (url.endsWith('/sandbox/prepare'))
      return { ok: true, json: async () => ({ ok: true, job: 'gone' }) };
    if (url.includes('/sandbox/prepare/gone'))
      return { ok: false, status: 404, json: async () => ({ detail: 'Unknown preparation job.' }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /AI Gator restarted/);
  assert.match(t, /Try again|Retry/i);
  assert.equal(calls.filter((c) => c.url.includes('/sandbox/prepare/gone')).length, 1);
});

// Defect 3: when every step is done the dialog shows a Connected / Done screen, never a live Start button.
test('an all-done setup shows a Connected body and a Done button, not a Start action', () => {
  let closed = false;
  const conn = {
    id: 'c3',
    name: 'Snowflake',
    tool_count: 12,
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'prepare', state: 'done', detail: '' },
      { key: 'start', state: 'done', detail: '' },
    ],
  };
  const { context, root } = boot();
  const h = context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onDone: () => {
      closed = true;
    },
  });
  const t = text(root);
  assert.match(t, /Snowflake is ready/, 'the finished state is named');
  assert.doesNotMatch(t, /Step \d of \d/, 'no step counter once everything is done');
  assert.match(t, /12 tools available/);
  assert.match(t, /Type \/ in chat to use them\./);
  assert.match(t, /Done/, 'a Done action is offered');
  assert.doesNotMatch(t, /^\s*Start\s*$/m, 'no stray Start button when everything is done');
  // The Done button closes.
  const done = findButton(root, 'Done');
  assert.ok(done, 'a Done button exists');
  done.onclick();
  assert.strictEqual(closed, true, 'Done closes and reports completion');
});

// Defect 4a: a start whose health check returns {ok:false,error} must show the reason and not advance.
test('a start that the backend reports as not-ok shows the reason and stays on Try again', async () => {
  const conn = {
    id: 'c4',
    name: 'S',
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'start', state: 'current', detail: '' },
    ],
  };
  const fetch = async (url) => {
    if (url.endsWith('/health'))
      return {
        ok: true,
        json: async () => ({ ok: false, error: 'The server exited with code 1.' }),
      };
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /The server exited with code 1\./);
  assert.match(t, /Try again|Retry/i);
  // It must not have marked the start done and advanced.
  assert.doesNotMatch(t, /is ready/i);
});

// Escape hatch: a quiet footer link drops back to the existing review/manual form, reusing the same entry the
// review dialog's "Configure manually" uses, without removing the paste box or manual path.
test('a Configure-manually footer link hands off to the manual form', () => {
  let manualCalls = [];
  const conn = {
    id: 'c6',
    name: 'Snowflake',
    transport: 'stdio',
    command: 'uvx',
    args: ['mcp-server-snowflake'],
    setup: [
      { key: 'review', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const { context, root } = boot({});
  context.window.openMcpManualForm = (prefill) => {
    manualCalls.push(prefill);
  };
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  const link = findButton(root, 'Configure manually');
  assert.ok(link, 'a Configure-manually control is offered');
  link.onclick();
  assert.strictEqual(manualCalls.length, 1, 'the manual form is opened');
  assert.strictEqual(manualCalls[0].transport, 'stdio', 'the row pre-fills the manual form');
  assert.strictEqual(manualCalls[0].name, 'Snowflake');
});

test('a secrets save the backend rejects shows its reason and does not advance', async () => {
  const conn = {
    id: 'c5',
    name: 'S',
    setup: [
      { key: 'secrets', state: 'current', detail: 'API_KEY' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const fetch = async (url) => {
    if (url.endsWith('/complete-secrets'))
      return {
        ok: true,
        json: async () => ({ ok: false, error: 'Missing value(s) for: API_KEY' }),
      };
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'secrets' });
  const t = text(root);
  assert.match(t, /Missing value\(s\) for: API_KEY/);
  assert.match(t, /Try again|Retry/i);
});

test('Escape closes only the stepper: capture-phase, stops propagation so the Settings drawer stays open', () => {
  const { root, document } = fakeDom();
  const listeners = [];
  document.addEventListener = (type, fn, capture) => listeners.push({ type, fn, capture });
  document.removeEventListener = (type, fn) => {
    const i = listeners.findIndex((l) => l.type === type && l.fn === fn);
    if (i !== -1) listeners.splice(i, 1);
  };
  const context = {
    document,
    window: { document },
    console,
    setTimeout,
    clearTimeout,
    Set,
    Map,
    fetch: async () => ({ ok: true, json: async () => ({}) }),
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  let closed = 0;
  context.window.openMcpSetupStepper(
    {
      id: 'c6',
      name: 'S',
      setup: [
        { key: 'review', state: 'current', detail: '' },
        { key: 'start', state: 'pending', detail: '' },
      ],
    },
    {
      entry: 'connect',
      onClose: () => {
        closed += 1;
      },
    },
  );
  const esc = listeners.find((l) => l.type === 'keydown');
  assert.ok(esc, 'the stepper listens for Escape');
  assert.strictEqual(esc.capture, true, 'capture phase, so it runs before the drawer handler');
  let stopped = false;
  esc.fn({
    key: 'Escape',
    stopPropagation() {
      stopped = true;
    },
    preventDefault() {},
  });
  assert.ok(stopped, 'the Escape does not reach the drawer handler');
  assert.strictEqual(closed, 1, 'the caller is told the user left');
  assert.strictEqual(
    listeners.filter((l) => l.type === 'keydown').length,
    0,
    'the key handler is removed with the dialog',
  );
});

test('a start the sandbox refuses moves on to the host step the backend now reports, not the raw error', async () => {
  const conn = {
    id: 'c7',
    name: 'Linear',
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'start', state: 'current', detail: '' },
    ],
  };
  const fetch = async (url) => {
    if (url.endsWith('/health')) {
      // The refused start is what makes the backend say the server needs the host: the row's setup moves on.
      conn.setup = [
        { key: 'review', state: 'done', detail: '' },
        { key: 'host', state: 'current', detail: 'This server needs to run on this computer.' },
        { key: 'start', state: 'pending', detail: '' },
      ];
      return {
        ok: true,
        json: async () => ({
          ok: false,
          error: 'linear: subprocess closed stdout\nAccess is denied.',
        }),
      };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /Allow, current step/, 'the swap from review to host stays on the Allow step');
  assert.match(t, /Needs Allow/);
  assert.doesNotMatch(t, /Access is denied/);
  assert.ok(findButton(root, 'Allow and set up'), 'the host step offers its Allow action');
});

function findNode(node, pred) {
  if (node && pred(node)) return node;
  for (const c of (node && node.children) || []) {
    const hit = findNode(c, pred);
    if (hit) return hit;
  }
  return null;
}

test('declining the Windows dialog is a neutral "Not allowed" with Try again, never red', async () => {
  const conn = {
    id: 'd1',
    name: 'Linear',
    setup: [
      { key: 'host', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const fetch = async (url) =>
    url.endsWith('/api/config/mcp')
      ? { ok: true, json: async () => ({ connections: [conn] }) }
      : { ok: true, json: async () => ({ ok: true }) };
  const { context, root } = boot({ fetch });
  context.window.gatorShell = { requestHostConsent: async () => ({ ok: false, cancelled: true }) };
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'host' });
  const box = findNode(root, (n) => /(^|\s)mcp-cannot(\s|$)/.test(n.className));
  assert.ok(box, 'the decline is said in a status box');
  assert.match(text(box), /Not allowed/);
  assert.match(text(box), /Nothing was installed or started\./);
  assert.doesNotMatch(text(box), /Off/, 'a decline is not the red Off state');
  assert.match(box.children[0].className, /p-idle/);
  assert.ok(findButton(root, 'Try again'));
  assert.doesNotMatch(text(root), /didn’t start/);
});

test('while Set up runs the dialog shows the Gator loader, one status line and a background close', () => {
  const conn = {
    id: 'r1',
    name: 'Linear',
    setup: [
      { key: 'host', state: 'done', detail: '' },
      { key: 'start', state: 'current', detail: '' },
    ],
  };
  const { context, root } = boot({ fetch: () => new Promise(() => {}) });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  assert.match(text(root), /Starting Linear…/, 'a host-run server is not said to be sandboxed');
  assert.ok(
    findNode(root, (n) => /(^|\s)gator-loading(\s|$)/.test(n.className)),
    'the Gator loader is shown',
  );
  assert.ok(findNode(root, (n) => /(^|\s)gator-chomp(\s|$)/.test(n.className)));
  assert.equal(
    findNode(root, (n) => /(^|\s)mcp-prog(\s|$)/.test(n.className)),
    null,
    'the old bar is gone',
  );
  const status = findNode(root, (n) => n.attrs && n.attrs.role === 'status');
  assert.equal(status.attrs['aria-live'], 'polite');
  assert.ok(findButton(root, 'Close, keep going in the background'));
  assert.doesNotMatch(text(root), /\d+\s*%/, 'no percent');
});

test('after 20 seconds the status adds a still-working line', () => {
  const timers = [];
  const conn = {
    id: 'r2',
    name: 'Linear',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  const { context, root } = boot({
    fetch: () => new Promise(() => {}),
    setTimeout: (fn, ms) => {
      timers.push({ fn, ms });
      return { unref() {} };
    },
  });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  assert.doesNotMatch(text(root), /Still working/);
  const hint = timers.find((t) => t.ms === 20000);
  assert.ok(hint, 'a 20 second timer is armed');
  hint.fn();
  assert.match(text(root), /Still working\. This only happens the first time\./);
});

test('Connected focuses Done and does not close by itself', () => {
  let focused = null;
  let done = 0;
  const conn = {
    id: 'f1',
    name: 'Linear',
    tool_count: 1,
    setup: [{ key: 'start', state: 'done', detail: '' }],
  };
  const { context, root } = boot();
  const create = context.document.createElement;
  context.document.createElement = (tag) => {
    const el = create(tag);
    el.focus = () => {
      focused = el;
    };
    return el;
  };
  context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onDone: () => {
      done += 1;
    },
  });
  assert.ok(focused && focused.textContent === 'Done', 'Done takes focus');
  assert.match(text(root), /1 tool available/);
  assert.equal(done, 0, 'nothing closes until the user does');
});

test('closing while Set up runs does not stop it; setup finishes in the background', async () => {
  let release;
  const gate = new Promise((r) => {
    release = r;
  });
  const conn = {
    id: 'b1',
    name: 'Linear',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/health')) {
      await gate;
      conn.setup = [{ key: 'start', state: 'done', detail: '' }];
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  let closed = 0;
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onClose: () => {
      closed += 1;
    },
  });
  await new Promise((r) => setTimeout(r, 0));
  findButton(root, 'Close, keep going in the background').onclick();
  assert.equal(closed, 1);
  release();
  await h.whenIdle();
  assert.equal(calls.filter((u) => u.endsWith('/health')).length, 1);
  assert.equal(conn.setup[0].state, 'done');
});

test('a server that is already connecting is waited on before its health is checked', async () => {
  const conn = {
    id: 'w1',
    name: 'Linear',
    connect_status: 'connecting',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  let listed = 0;
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/api/config/mcp')) {
      listed += 1;
      if (listed >= 2) {
        conn.connect_status = null;
        conn.setup = [{ key: 'start', state: 'done', detail: '' }];
      }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn) => {
      fn();
      return { unref() {} };
    },
  });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.match(text(root), /Linear is ready/);
});

test('a server the backend already reports healthy is not health-checked again', async () => {
  const conn = {
    id: 'h1',
    name: 'Snowflake',
    connect_status: 'connecting',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  let listed = 0;
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/api/config/mcp')) {
      listed += 1;
      if (listed >= 2) {
        conn.connect_status = 'healthy';
        conn.setup = [{ key: 'start', state: 'done', detail: '' }];
      }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn) => {
      fn();
      return { unref() {} };
    },
  });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.equal(calls.filter((u) => u.endsWith('/health')).length, 0);
  assert.match(text(root), /Snowflake is ready/);
});

test('a connect that succeeds (no connect_status on the row) ends the wait on launch.state connected', async () => {
  const conn = {
    id: 'c1',
    name: 'Snowflake',
    launch: { state: 'connecting', reason: '' },
    connect_status: 'connecting',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  let listed = 0;
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/api/config/mcp')) {
      listed += 1;
      if (listed >= 3) {
        delete conn.connect_status;
        conn.launch = { state: 'connected', reason: '' };
        conn.setup = [{ key: 'start', state: 'done', detail: '' }];
      }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn) => {
      fn();
      return { unref() {} };
    },
  });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.ok(
    listed < 10,
    'the wait must end when the backend reports connected, not poll for minutes',
  );
  assert.match(text(root), /Snowflake is ready/);
});

test('Start on a failed server connects it again (turning it on), not a health ping that never enables it', async () => {
  // After a killed backend the row is "failed" with review/host and prepare done, so Start is the step. A health check
  // only pings: the server stays off with no tools and Start never finishes.
  const conn = {
    id: 'f1',
    name: 'Linear',
    launch: { state: 'failed', reason: 'Stopped when AI Gator restarted.' },
    connect_status: 'failed',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  const calls = [];
  const fetch = async (url, opts) => {
    calls.push(url);
    if (url.endsWith('/connect')) {
      conn.launch = { state: 'connecting', reason: '' };
      conn.connect_status = 'connecting';
      return { ok: true, json: async () => ({ ok: true, status: 'connecting' }) };
    }
    if (url.endsWith('/api/config/mcp')) {
      if (
        conn.launch.state === 'connecting' &&
        calls.filter((u) => u.endsWith('/api/config/mcp')).length > 2
      ) {
        delete conn.connect_status;
        conn.launch = { state: 'connected', reason: '' };
        conn.setup = [{ key: 'start', state: 'done', detail: '' }];
      }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn) => {
      fn();
      return { unref() {} };
    },
  });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.equal(calls.filter((u) => u.endsWith('/connect')).length, 1);
  assert.equal(calls.filter((u) => u.endsWith('/health')).length, 0);
  assert.match(text(root), /Linear is ready/);
});

test('a connect that fails again shows the backend reason and stays on Try again', async () => {
  const conn = {
    id: 'f2',
    name: 'Linear',
    launch: { state: 'failed', reason: '' },
    connect_status: 'failed',
    setup: [{ key: 'start', state: 'current', detail: '' }],
  };
  const fetch = async (url) => {
    if (url.endsWith('/connect')) {
      conn.launch = { state: 'failed', reason: '' };
      conn.connect_error = 'Port 22227 is in use.';
      return { ok: true, json: async () => ({ ok: true, status: 'connecting' }) };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn) => {
      fn();
      return { unref() {} };
    },
  });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /Port 22227 is in use/);
  assert.match(t, /Try again|Retry/i);
});

function stepKeys(...keys) {
  return keys.map((k, i) => ({ key: k, state: i === 0 ? 'current' : 'pending', detail: '' }));
}

test('the loader copy names the shape of the server: sandboxed, host-run or hosted', () => {
  const copy = (setup) => {
    const { context, root } = boot({ fetch: () => new Promise(() => {}) });
    context.window.openMcpSetupStepper({ id: 'v', name: 'Linear', setup }, { entry: 'connect' });
    return text(root);
  };
  assert.match(
    copy([
      { key: 'review', state: 'done' },
      { key: 'prepare', state: 'current' },
      { key: 'start', state: 'pending' },
    ]),
    /Set up Linear[\s\S]*its own sandbox/,
  );
  assert.match(
    copy([
      { key: 'review', state: 'done' },
      { key: 'prepare', state: 'done' },
      { key: 'start', state: 'current' },
    ]),
    /Starting Linear in its sandbox…/,
  );
  assert.match(
    copy([
      { key: 'host', state: 'done' },
      { key: 'prepare', state: 'current' },
      { key: 'start', state: 'pending' },
    ]),
    /Set up Linear[\s\S]*runs on your computer/,
  );
  assert.match(
    copy([{ key: 'start', state: 'current' }]),
    /Connecting to Linear…[\s\S]*checking that it answers/,
  );
});

test('a row the backend sends back to review after a failed start shows a neutral Allow screen, not a failure', async () => {
  const conn = {
    id: 'n1',
    name: 'linear',
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'start', state: 'current', detail: '' },
    ],
  };
  const fetch = async (url) => {
    if (url.endsWith('/health')) {
      conn.setup = [
        { key: 'review', state: 'current', detail: '' },
        { key: 'start', state: 'pending', detail: '' },
      ];
      return { ok: true, json: async () => ({ ok: false, error: 'subprocess closed stdout' }) };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /Linear needs your approval to run\./, 'the display name is capitalised');
  assert.match(t, /Needs Allow/);
  assert.doesNotMatch(t, /subprocess closed stdout/);
  assert.doesNotMatch(t, /didn’t start/);
  assert.equal(findButton(root, 'Try again'), null, 'no retry without a real failed attempt');
  assert.ok(findButton(root, 'Approve and set up'));
  const box = findNode(root, (n) => /(^|\s)mcp-cannot(\s|$)/.test(n.className));
  assert.doesNotMatch(box.children[0].className, /p-err/, 'no red state');
});

test('Review permissions lists what the backend declares, and says nothing it was not told', async () => {
  const conn = { id: 'p1', name: 'Linear', setup: stepKeys('review', 'start') };
  const asked = [];
  const fetch = async (url) => {
    asked.push(url);
    if (url.endsWith('/p1/sandbox'))
      return {
        ok: true,
        json: async () => ({ declaration: { network: true, fs_read: ['C:\\data'], fs_write: [] } }),
      };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
  assert.ok(asked.some((u) => u.endsWith('/api/config/mcp/p1/sandbox')));
  const kv = findNode(root, (n) => /(^|\s)mcp-kv(\s|$)/.test(n.className));
  assert.ok(kv, 'a Files / Internet table is shown');
  assert.match(text(kv), /Files/);
  assert.match(text(kv), /Read only: C:\\data/);
  assert.match(text(kv), /Can reach the internet/);
  assert.doesNotMatch(text(root), /Gator has checked/);

  const { context: c2, root: r2 } = boot({
    fetch: async () => ({ ok: false, json: async () => ({}) }),
  });
  c2.window.openMcpSetupStepper(conn, { entry: 'connect' });
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
  assert.equal(
    findNode(r2, (n) => /(^|\s)mcp-kv(\s|$)/.test(n.className)),
    null,
    'no declaration, no rows',
  );
});

test('the primary says Continue / Allow and continue when Secrets follow', () => {
  const rootFor = (setup) => {
    const { context, root } = boot();
    context.window.openMcpSetupStepper({ id: 'k', name: 'S', setup }, { entry: 'connect' });
    return root;
  };
  assert.ok(findButton(rootFor(stepKeys('review', 'secrets', 'start')), 'Continue'));
  assert.ok(findButton(rootFor(stepKeys('host', 'secrets', 'start')), 'Allow and continue'));
  assert.ok(findButton(rootFor(stepKeys('host', 'start')), 'Allow and set up'));
});

test('the host-run Allow body makes no claim Gator has no data for, and a server folder reads in plain words', async () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper(
    { id: 'h1', name: 'S', setup: stepKeys('host', 'start') },
    { entry: 'connect' },
  );
  assert.doesNotMatch(text(root), /Gator has checked/);
  assert.match(text(root), /Windows will ask you to confirm\./);
  const fetch = async (url) =>
    url.endsWith('/h1/sandbox')
      ? {
          ok: true,
          json: async () => ({
            declaration: { network: false, fs_read: [], server_dir: 'C:\\skills\\s' },
          }),
        }
      : { ok: true, json: async () => ({ ok: true }) };
  const b = boot({ fetch });
  b.context.window.openMcpSetupStepper(
    { id: 'h1', name: 'S', setup: stepKeys('review', 'start') },
    { entry: 'connect' },
  );
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
  assert.match(text(b.root), /Read only: the folder it is installed in/);
  assert.doesNotMatch(text(b.root), /C:\\skills/);
});

test('a skill install offers "Skip this server" instead of Cancel', () => {
  const conn = { id: 'i1', name: 'S', setup: stepKeys('review', 'start') };
  const { context, root } = boot();
  context.window.openMcpManualForm = () => {};
  context.window.openMcpSetupStepper(conn, { entry: 'install' });
  assert.ok(findButton(root, 'Skip this server'));
  assert.equal(findButton(root, 'Cancel'), null);
  assert.equal(
    findButton(root, 'Configure manually'),
    null,
    'the install entry has no manual form',
  );
});

test('the failure footer offers Try again and Close, not Configure manually', async () => {
  const conn = { id: 'x1', name: 'S', setup: [{ key: 'prepare', state: 'current', detail: '' }] };
  const fetch = async (url) => {
    if (url.endsWith('/sandbox/prepare'))
      return { ok: true, json: async () => ({ ok: true, job: 'jx' }) };
    if (url.includes('/sandbox/prepare/jx'))
      return { ok: true, json: async () => ({ state: 'failed', error: 'no network' }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  context.window.openMcpManualForm = () => {};
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.ok(findButton(root, 'Try again'));
  assert.ok(findButton(root, 'Close'));
  assert.equal(findButton(root, 'Configure manually'), null);
});

test('without the desktop app the Allow screen explains it and offers only Close', async () => {
  const conn = { id: 'nd', name: 'Linear', setup: stepKeys('host', 'start') };
  const fetch = async (url) =>
    url.endsWith('/api/config/mcp')
      ? { ok: true, json: async () => ({ connections: [conn] }) }
      : { ok: true, json: async () => ({ ok: true }) };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'host' });
  assert.match(text(root), /This needs the Gator desktop app/);
  assert.ok(findButton(root, 'Close'));
  assert.equal(findButton(root, 'Try again'), null);
  assert.equal(findButton(root, 'Allow and set up'), null);
});

test('a server with no tools yet says so without a count', () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper(
    { id: 'z', name: 'S', tool_count: 0, setup: [{ key: 'start', state: 'done' }] },
    { entry: 'connect' },
  );
  assert.match(text(root), /Type \/ in chat to use its tools\./);
  assert.doesNotMatch(text(root), /tools? available/);
});

test('the still-working line survives the hand-off from Prepare to Start', async () => {
  const timers = [];
  const conn = {
    id: 's1',
    name: 'Linear',
    setup: [
      { key: 'review', state: 'done' },
      { key: 'prepare', state: 'current' },
      { key: 'start', state: 'pending' },
    ],
  };
  let release;
  const gate = new Promise((r) => {
    release = r;
  });
  const fetch = async (url) => {
    if (url.endsWith('/sandbox/prepare'))
      return { ok: true, json: async () => ({ ok: true, job: 'js' }) };
    if (url.includes('/sandbox/prepare/js')) {
      conn.setup = [
        { key: 'review', state: 'done' },
        { key: 'prepare', state: 'done' },
        { key: 'start', state: 'current' },
      ];
      return { ok: true, json: async () => ({ state: 'done' }) };
    }
    if (url.endsWith('/health')) {
      await gate;
      conn.setup = conn.setup.map((x) => ({ ...x, state: 'done' }));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({
    fetch,
    setTimeout: (fn, ms) => {
      timers.push({ fn, ms });
      return { unref() {} };
    },
  });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  for (let i = 0; i < 30; i += 1) await Promise.resolve();
  const hint = timers.filter((t) => t.ms === 20000);
  assert.equal(hint.length, 1, 'one hint timer for the whole chain');
  hint[0].fn();
  assert.match(text(root), /Still working\./);
  release();
});

// ── Back, and what will run ────────────────────────────────────────────────────────────────────────────────────────
function backButton(root) {
  return findNode(root, (n) => n.tag === 'button' && n.attrs && n.attrs['aria-label'] === 'Back');
}

test('Back shows on the first Allow screen when the caller can go back, and hands control to it', () => {
  const { context, root } = boot();
  let backed = null;
  const conn = {
    id: 'b1',
    name: 'Linear',
    setup: [
      { key: 'review', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onBack: (c) => {
      backed = c;
    },
  });
  const back = backButton(root);
  assert.equal(back.style.visibility, 'visible');
  back.onclick();
  assert.equal(backed, conn);
});

test('Back is hidden without a caller to go back to, and once Allow has been clicked', async () => {
  const { context, root } = boot();
  const none = context.window.openMcpSetupStepper(
    { id: 'b2', name: 'Linear', setup: [{ key: 'review', state: 'current', detail: '' }] },
    { entry: 'install' },
  );
  assert.equal(backButton(root).style.visibility, 'hidden');
  none.close();

  const conn = {
    id: 'b3',
    name: 'Linear',
    setup: [
      { key: 'review', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const fetch = async (url) => {
    if (url.endsWith('/sandbox/approve'))
      return { ok: false, json: async () => ({ detail: 'Could not approve this server.' }) };
    if (url.endsWith('/api/config/mcp'))
      return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const booted = boot({ fetch });
  let backed = false;
  const h = booted.context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onBack: () => {
      backed = true;
    },
  });
  findButton(booted.root, 'Approve and set up').onclick();
  await h.whenIdle();
  assert.equal(backButton(booted.root).style.visibility, 'hidden');
  backButton(booted.root).onclick();
  assert.equal(backed, false, 'a started flow cannot be backed out of');
  h.close();
});

test('Allow carries a collapsed "Show what will run" button with the command and fully masked env values', () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper(
    {
      id: 'w1',
      name: 'Linear',
      command_hint: 'npx',
      args_hint: ['-y', 'mcp-remote'],
      env_hint: { LINEAR_API_KEY: '••••••••abcd' }, // pragma: allowlist secret
      setup: [{ key: 'review', state: 'current', detail: '' }],
    },
    { entry: 'connect' },
  );
  const btn = findButton(root, 'Show what will run');
  assert.ok(btn, 'a disclosure button is rendered');
  assert.equal(btn.attrs['aria-expanded'], 'false', 'it starts collapsed');
  const code = findNode(root, (n) => n.className === 'mcp-whatrun-code');
  assert.equal(code.hidden, true);
  const t = text(code);
  assert.match(t, /npx -y mcp-remote/);
  assert.match(t, /LINEAR_API_KEY=•{8}$/m);
  assert.ok(!/abcd/.test(t), 'no part of the secret is shown');
  btn.onclick();
  assert.equal(btn.attrs['aria-expanded'], 'true');
  assert.equal(code.hidden, false);
});

test('no command to show means no disclosure', () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper(
    { id: 'w2', name: 'Linear', setup: [{ key: 'review', state: 'current', detail: '' }] },
    { entry: 'connect' },
  );
  assert.equal(findButton(root, 'Show what will run'), null);
});

test('with no consent channel the Allow step says to open the app, not "Network error"', async () => {
  // A shell that attached to a backend started without the channel has preload's requestHostConsent, but the main
  // process never registered the handler, so the invoke rejects. Mapping that to "Network error" sends the user to
  // retry a fetch that was never attempted; the backend already said the channel is absent, so say what to do.
  const conn = {
    id: 'c1',
    name: 'Linear',
    launch: { state: 'needs_host', host_consent_available: false },
    setup: [
      { key: 'host', state: 'current', detail: 'It runs on this computer.' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  const fetch = async (url) =>
    url.endsWith('/api/config/mcp')
      ? { ok: true, json: async () => ({ connections: [conn] }) }
      : { ok: true, json: async () => ({ ok: true }) };
  const { context, root } = boot({ fetch });
  let asked = false;
  context.window.gatorShell = {
    requestHostConsent: () => {
      asked = true;
      return Promise.reject(new Error('No handler registered'));
    },
  };
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'host' });
  await h.whenIdle();
  assert.equal(asked, false, 'the shell is not asked when the backend says there is no channel');
  assert.doesNotMatch(text(root), /Network error/);
  assert.match(text(root), /desktop app/i);
});

// When the user dismisses the stepper while prep runs, the background chain finishes (prepare -> start -> connected)
// but nothing refreshes the Settings MCP table. The chain end must call _loadMcpConnections so the panel shows the
// new state without a manual Ctrl+R.
test('dismissing during prep refreshes the MCP table once the background chain finishes', async () => {
  const conn = {
    id: 'c10',
    name: 'S',
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'prepare', state: 'current', detail: '' },
      { key: 'start', state: 'pending', detail: '' },
    ],
  };
  let jobPolled = 0;
  let mcpLoaded = 0;
  const allData = {
    ok: true,
    json: async () => ({ connections: [conn] }),
  };
  const fetch = async (url) => {
    if (/\/sandbox\/prepare$/.test(url)) {
      return { ok: true, json: async () => ({ ok: true, job: 'j1' }) };
    }
    if (/\/sandbox\/prepare\//.test(url)) {
      // First poll: still running. Second poll: done, the server connected, all steps done.
      jobPolled += 1;
      return {
        ok: true,
        json: async () => (jobPolled >= 2 ? { state: 'done' } : { state: 'running' }),
      };
    }
    if (url === '/api/config/mcp') {
      // After the prepare job completes and the server connects, the backend reports all steps done.
      if (jobPolled >= 2) {
        conn.setup = [
          { key: 'review', state: 'done', detail: '' },
          { key: 'prepare', state: 'done', detail: '' },
          { key: 'start', state: 'done', detail: '' },
        ];
      }
      return allData;
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  var syncSetTimeout = function (fn) {
    fn();
    return {};
  };
  const { context, root } = boot({ fetch, setTimeout: syncSetTimeout });
  context.window._loadMcpConnections = () => {
    mcpLoaded += 1;
  };
  let closed = false;
  const h = context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onClose: () => {
      closed = true;
    },
  });
  // Dismiss while prep (the current auto step) is running: click the × close button.
  const xBtn = findButton(root, '×');
  assert.ok(xBtn, 'the close button exists');
  xBtn.onclick();
  assert.ok(closed, 'onClose fired on dismiss');
  // The chain runs on microtasks; whenIdle waits for it all.
  await h.whenIdle();
  assert.equal(mcpLoaded, 1, 'the MCP table is refreshed after background work finishes');
});

test('no _loadMcpConnections call when the stepper finishes normally (Done button already refreshes)', async () => {
  let mcpLoaded = 0;
  const conn = {
    id: 'c11',
    name: 'S',
    tool_count: 3,
    setup: [
      { key: 'review', state: 'done', detail: '' },
      { key: 'prepare', state: 'done', detail: '' },
      { key: 'start', state: 'done', detail: '' },
    ],
  };
  const { context } = boot();
  context.window._loadMcpConnections = () => {
    mcpLoaded += 1;
  };
  let done = false;
  context.window.openMcpSetupStepper(conn, {
    entry: 'connect',
    onDone: () => {
      done = true;
    },
  });
  // All-done screen: the Done button is shown. Press it.
  await new Promise((r) => setTimeout(r, 5));
  // When done normally, onDone fires, which the caller wires to _loadMcpConnections.
  // The stepper itself should not call it again — that's the caller's job.
  assert.equal(mcpLoaded, 0, 'the stepper does not double-fire the table refresh on normal finish');
});
