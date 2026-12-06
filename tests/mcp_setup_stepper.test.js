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
  assert.match(text(root), /Step 1 of 3/);
  const dots = [];
  (function walk(n) { if (n && n.className && /(^|\s)mcp-step-dot(\s|$)/.test(n.className)) dots.push(n); (n && n.children || []).forEach(walk); })(root);
  assert.equal(dots.length, 3);
  assert.ok(dots[0].className.includes('cur'));
  assert.match(dots[0].attrs['aria-label'], /Review access — current step/);
  assert.match(dots[1].attrs['aria-label'], /Prepare packages — pending/);
  // The current step's name is the heading above its action, not a repeated strip label.
  assert.match(text(root), /Review access/);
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
        { key: 'prepare', state: 'current', detail: '' },
        { key: 'start', state: 'pending', detail: '' },
      ];
      return { ok: true, json: async () => ({ ok: true, state: 'done', error: '' }) };
    }
    if (url.endsWith('/api/config/mcp')) return { ok: true, json: async () => ({ connections: [conn] }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
}

test('review runs approve then prepare, polls the job, and advances when done', async () => {
  const calls = [];
  const conn = { id: 'c1', name: 'S', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] };
  const { context, root } = boot({ fetch: scriptedFetch(conn, calls) });
  const h = context.window.openMcpSetupStepper(conn, { entry: 'connect' });
  await h.runAction({ key: 'review' });
  assert.ok(calls.some((c) => c.url.endsWith('/sandbox/approve')));
  assert.ok(calls.some((c) => c.url.endsWith('/sandbox/prepare')));
  assert.ok(calls.some((c) => c.url.includes('/sandbox/prepare/j1')));
  assert.match(text(root), /Prepare|Start/);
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
  await h.runAction({ key: 'prepare' });
  const t = text(root);
  assert.match(t, /uv is not installed/);
  assert.match(t, /Try again|Retry/i);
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
  assert.match(t, /Connected/i, 'the finished state is named');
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
  await h.runAction({ key: 'start' });
  const t = text(root);
  assert.match(t, /The server exited with code 1\./);
  assert.match(t, /Try again|Retry/i);
  // It must not have marked the start done and advanced.
  assert.doesNotMatch(t, /Connected/i);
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
  await h.runAction({ key: 'start' });
  const t = text(root);
  assert.match(t, /Step 2 of 3/);
  assert.match(t, /This server needs to run on this computer\./);
  assert.doesNotMatch(t, /Access is denied/);
  assert.ok(findButton(root, 'Allow'), 'the host step offers its Allow action');
});
