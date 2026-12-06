// One stepping dialog renders the backend's `setup` list. The front end never computes a step or a state: it shows
// what the row's `setup` says and runs the one action for the current step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'mcp_setup_stepper.js'), 'utf8');

function fakeDom() {
  const make = (tag) => ({
    tag, children: [], className: '', style: {}, attrs: {},
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener() {}, focus() {}, remove() { this.removed = true; },
    set textContent(v) { this._t = v; }, get textContent() { return this._t || ''; },
  });
  const root = make('div');
  return {
    root,
    document: {
      createElement: make,
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: () => root,
      body: make('body'),
      addEventListener() {}, removeEventListener() {}, activeElement: null,
    },
  };
}

function text(node, out = []) {
  if (node && node.textContent) out.push(node.textContent);
  (node && node.children || []).forEach((c) => text(c, out));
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
    document, window: {}, console, setTimeout, clearTimeout, Set, Map,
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
  const h = context.window.openMcpSetupStepper({ id: 'c1', name: 'Snowflake', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'prepare', state: 'pending', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] }, { entry: 'connect' });
  // The dot strip is a numbered chain (1..N), not a list of names — the step name is the body heading.
  assert.match(text(root), /Snowflake/);
  assert.match(text(root), /Step 1 of 2/, 'prepare and start are one Set up step');
  const dots = [];
  (function walk(n) { if (n && n.className && /(^|\s)mcp-step-dot(\s|$)/.test(n.className)) dots.push(n); (n && n.children || []).forEach(walk); })(root);
  assert.equal(dots.length, 2);
  assert.ok(dots[0].className.includes('cur'));
  assert.match(dots[0].attrs['aria-label'], /Allow — current step/);
  assert.equal(dots[0].attrs['aria-current'], 'step');
  assert.match(dots[1].attrs['aria-label'], /Set up — pending/);
  assert.match(text(root), /Allow Snowflake to run on this computer/);
  assert.ok(findButton(root, 'Allow and set up'));
  h.close();
});

// A fetch double that records each URL and answers per path. `conn` is mutated the way the backend would after each
// step, so the refetch returns a row whose `setup` has advanced.
function scriptedFetch(conn, calls) {
  return async (url, init) => {
    calls.push({ url, body: init && init.body });
    if (url.endsWith('/sandbox/approve')) return { ok: true, json: async () => ({ ok: true }) };
    if (url.endsWith('/sandbox/prepare')) return { ok: true, json: async () => ({ ok: true, job: 'j1' }) };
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
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
}

test('Allow runs approve, prepare and start in one go, ending on Connected without another click', async () => {
  const calls = [];
  const conn = { id: 'c1', name: 'S', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] };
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
    if (url.endsWith('/sandbox/prepare')) return { ok: true, json: async () => ({ ok: true, job: 'jf' }) };
    if (url.includes('/sandbox/prepare/jf'))
      return { ok: true, json: async () => ({ ok: true, state: 'failed', error: 'uv is not installed' }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /S didn’t start/);
  assert.match(t, /uv is not installed/);
  assert.match(t, /Try again|Retry/i);
  assert.equal(calls.filter((c) => c.url.endsWith('/sandbox/prepare')).length, 1, 'a failure is not retried on its own');
});

// Defect 3: when every step is done the dialog shows a Connected / Done screen, never a live Start button.
test('an all-done setup shows a Connected body and a Done button, not a Start action', () => {
  let closed = false;
  const conn = { id: 'c3', name: 'Snowflake', tool_count: 12, setup: [
    { key: 'review', state: 'done', detail: '' },
    { key: 'prepare', state: 'done', detail: '' },
    { key: 'start', state: 'done', detail: '' },
  ] };
  const { context, root } = boot();
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect', onDone: () => { closed = true; } });
  const t = text(root);
  assert.match(t, /Snowflake is ready/, 'the finished state is named');
  assert.match(t, /12 tools available\. Type \/ in chat to use them\./);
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
  const conn = { id: 'c4', name: 'S', setup: [
    { key: 'review', state: 'done', detail: '' },
    { key: 'start', state: 'current', detail: '' },
  ] };
  const fetch = async (url) => {
    if (url.endsWith('/health'))
      return { ok: true, json: async () => ({ ok: false, error: 'The server exited with code 1.' }) };
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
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
  const conn = { id: 'c6', name: 'Snowflake', transport: 'stdio', command: 'uvx', args: ['mcp-server-snowflake'],
    setup: [{ key: 'review', state: 'current', detail: '' }, { key: 'start', state: 'pending', detail: '' }] };
  const { context, root } = boot({});
  context.window.openMcpManualForm = (prefill) => { manualCalls.push(prefill); };
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  const link = findButton(root, 'Configure manually');
  assert.ok(link, 'a Configure-manually control is offered');
  link.onclick();
  assert.strictEqual(manualCalls.length, 1, 'the manual form is opened');
  assert.strictEqual(manualCalls[0].transport, 'stdio', 'the row pre-fills the manual form');
  assert.strictEqual(manualCalls[0].name, 'Snowflake');
});

test('a secrets save the backend rejects shows its reason and does not advance', async () => {
  const conn = { id: 'c5', name: 'S', setup: [
    { key: 'secrets', state: 'current', detail: 'API_KEY' },
    { key: 'start', state: 'pending', detail: '' },
  ] };
  const fetch = async (url) => {
    if (url.endsWith('/complete-secrets'))
      return { ok: true, json: async () => ({ ok: false, error: 'Missing value(s) for: API_KEY' }) };
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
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
  const context = { document, window: { document }, console, setTimeout, clearTimeout, Set, Map,
    fetch: async () => ({ ok: true, json: async () => ({}) }) };
  vm.createContext(context);
  vm.runInContext(source, context);
  let closed = 0;
  context.window.openMcpSetupStepper({ id: 'c6', name: 'S', setup: [
    { key: 'review', state: 'current', detail: '' }, { key: 'start', state: 'pending', detail: '' },
  ] }, { entry: 'connect', onClose: () => { closed += 1; } });
  const esc = listeners.find((l) => l.type === 'keydown');
  assert.ok(esc, 'the stepper listens for Escape');
  assert.strictEqual(esc.capture, true, 'capture phase, so it runs before the drawer handler');
  let stopped = false;
  esc.fn({ key: 'Escape', stopPropagation() { stopped = true; }, preventDefault() {} });
  assert.ok(stopped, 'the Escape does not reach the drawer handler');
  assert.strictEqual(closed, 1, 'the caller is told the user left');
  assert.strictEqual(listeners.filter((l) => l.type === 'keydown').length, 0, 'the key handler is removed with the dialog');
});

test('a start the sandbox refuses moves on to the host step the backend now reports, not the raw error', async () => {
  const conn = { id: 'c7', name: 'Linear', setup: [
    { key: 'review', state: 'done', detail: '' },
    { key: 'start', state: 'current', detail: '' },
  ] };
  const fetch = async (url) => {
    if (url.endsWith('/health')) {
      // The refused start is what makes the backend say the server needs the host: the row's setup moves on.
      conn.setup = [
        { key: 'review', state: 'done', detail: '' },
        { key: 'host', state: 'current', detail: 'This server needs to run on this computer.' },
        { key: 'start', state: 'pending', detail: '' },
      ];
      return { ok: true, json: async () => ({ ok: false, error: 'linear: subprocess closed stdout\nAccess is denied.' }) };
    }
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  const t = text(root);
  assert.match(t, /Step 1 of 2/, 'the swap from review to host does not add a step');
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
  const conn = { id: 'd1', name: 'Linear', setup: [
    { key: 'host', state: 'current', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] };
  const fetch = async (url) => (url.endsWith('/api/config/mcp')
    ? { ok: true, json: async () => ({ connections: [conn] }) }
    : { ok: true, json: async () => ({ ok: true }) });
  const { context, root } = boot({ fetch });
  context.window.gatorShell = { requestHostConsent: async () => ({ ok: false, cancelled: true }) };
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'host' });
  const line = findNode(root, (n) => n.textContent === 'Not allowed. Nothing was installed or started.');
  assert.ok(line, 'the decline is said plainly');
  assert.doesNotMatch(line.className, /error/, 'a decline is not an error');
  assert.ok(findButton(root, 'Try again'));
  assert.doesNotMatch(text(root), /didn’t start/);
});

test('while Set up runs the dialog shows an indeterminate bar, one status line and a background close', () => {
  const conn = { id: 'r1', name: 'Linear', setup: [
    { key: 'host', state: 'done', detail: '' },
    { key: 'start', state: 'current', detail: '' },
  ] };
  const { context, root } = boot({ fetch: () => new Promise(() => {}) });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  assert.match(text(root), /Starting Linear…/);
  const bar = findNode(root, (n) => /(^|\s)mcp-prog(\s|$)/.test(n.className));
  assert.ok(bar, 'a progress bar is shown');
  assert.equal(bar.attrs.role, 'progressbar');
  assert.equal(bar.children[0].attrs.style, undefined, 'no inline width: the bar is indeterminate');
  const status = findNode(root, (n) => n.attrs && n.attrs.role === 'status');
  assert.equal(status.attrs['aria-live'], 'polite');
  assert.ok(findButton(root, 'Close, keep going in the background'));
  assert.doesNotMatch(text(root), /\d+\s*%/, 'no percent');
});

test('after 20 seconds the status adds a still-working line', () => {
  const timers = [];
  const conn = { id: 'r2', name: 'Linear', setup: [{ key: 'start', state: 'current', detail: '' }] };
  const { context, root } = boot({
    fetch: () => new Promise(() => {}),
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return { unref() {} }; },
  });
  context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  assert.doesNotMatch(text(root), /Still working/);
  const hint = timers.find((t) => t.ms === 20000);
  assert.ok(hint, 'a 20 second timer is armed');
  hint.fn();
  assert.match(text(root), /Still working\. The first run can take a few minutes\./);
});

test('Connected focuses Done and does not close by itself', () => {
  let focused = null;
  let done = 0;
  const conn = { id: 'f1', name: 'Linear', tool_count: 1, setup: [{ key: 'start', state: 'done', detail: '' }] };
  const { context, root } = boot();
  const create = context.document.createElement;
  context.document.createElement = (tag) => { const el = create(tag); el.focus = () => { focused = el; }; return el; };
  context.window.openMcpSetupStepper(conn, { entry: 'connect', onDone: () => { done += 1; } });
  assert.ok(focused && focused.textContent === 'Done', 'Done takes focus');
  assert.match(text(root), /1 tool available\./);
  assert.equal(done, 0, 'nothing closes until the user does');
});

test('closing while Set up runs does not stop it; setup finishes in the background', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const conn = { id: 'b1', name: 'Linear', setup: [{ key: 'start', state: 'current', detail: '' }] };
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/health')) { await gate; conn.setup = [{ key: 'start', state: 'done', detail: '' }]; return { ok: true, json: async () => ({ ok: true }) }; }
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  let closed = 0;
  const { context, root } = boot({ fetch });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect', onClose: () => { closed += 1; } });
  await new Promise((r) => setTimeout(r, 0));
  findButton(root, 'Close, keep going in the background').onclick();
  assert.equal(closed, 1);
  release();
  await h.whenIdle();
  assert.equal(calls.filter((u) => u.endsWith('/health')).length, 1);
  assert.equal(conn.setup[0].state, 'done');
});

test('a server that is already connecting is waited on before its health is checked', async () => {
  const conn = { id: 'w1', name: 'Linear', connect_status: 'connecting', setup: [{ key: 'start', state: 'current', detail: '' }] };
  let listed = 0;
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/api/config/mcp')) {
      listed += 1;
      if (listed >= 2) { conn.connect_status = null; conn.setup = [{ key: 'start', state: 'done', detail: '' }]; }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch, setTimeout: (fn) => { fn(); return { unref() {} }; } });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.match(text(root), /Linear is ready/);
});

test('a server the backend already reports healthy is not health-checked again', async () => {
  const conn = { id: 'h1', name: 'Snowflake', connect_status: 'connecting', setup: [{ key: 'start', state: 'current', detail: '' }] };
  let listed = 0;
  const calls = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.endsWith('/api/config/mcp')) {
      listed += 1;
      if (listed >= 2) { conn.connect_status = 'healthy'; conn.setup = [{ key: 'start', state: 'done', detail: '' }]; }
      return { ok: true, json: async () => ({ connections: [conn] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const { context, root } = boot({ fetch, setTimeout: (fn) => { fn(); return { unref() {} }; } });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.whenIdle();
  assert.equal(calls.filter((u) => u.endsWith('/health')).length, 0);
  assert.match(text(root), /Snowflake is ready/);
});
