/**
 * On-demand sign-in: the modal borrows Settings nodes and gives them back.
 * Every borrowed node must exist in index.html, so a renamed section fails here.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticDir = path.join(__dirname, '..', 'static');
const read = (name) => fs.readFileSync(path.join(staticDir, name), 'utf8').replace(/\r\n/g, '\n');
const source = read('app-connect.js');
const indexHtml = read('index.html');
const appJs = read('app.js');

class FakeNode {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.listeners = {};
    this.dataset = {};
    this.attrs = {};
    this.hidden = false;
    this.disabled = false;
    this.id = '';
    this.classes = new Set();
    this.classList = {
      add: (...c) => c.forEach((x) => this.classes.add(x)),
      remove: (...c) => c.forEach((x) => this.classes.delete(x)),
      toggle: (c, on) => (on ? this.classes.add(c) : this.classes.delete(c)),
      contains: (c) => this.classes.has(c),
    };
  }
  set className(v) {
    this.classes = new Set(String(v).split(/\s+/).filter(Boolean));
  }
  get textContent() {
    return (this._text || '') + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this.children.forEach((c) => (c.parentNode = null));
    this.children = [];
    this._text = String(v);
  }
  get firstChild() {
    return this.children[0] || null;
  }
  appendChild(node) {
    return this.insertBefore(node, null);
  }
  append(...nodes) {
    nodes.forEach((n) => this.appendChild(n));
  }
  insertBefore(node, ref) {
    node.remove();
    node.parentNode = this;
    this.children.splice(ref ? this.children.indexOf(ref) : this.children.length, 0, node);
    return node;
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    }
    this.parentNode = null;
  }
  setAttribute(name, value) {
    this.attrs[name] = value;
  }
  removeAttribute(name) {
    delete this.attrs[name];
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
  focus() {
    this.doc.activeElement = this;
  }
  contains(node) {
    for (let n = node; n; n = n.parentNode) if (n === this) return true;
    return false;
  }
  matches(selector) {
    return selector.split(',').some((part) => {
      const s = part.trim();
      if (s.endsWith(':not([hidden])'))
        return !this.hidden && this.matches(s.replace(':not([hidden])', ''));
      if (s.startsWith('.')) return this.classes.has(s.slice(1));
      return this.tagName === s.toUpperCase();
    });
  }
  querySelectorAll(sel) {
    return this.children.flatMap((c) => [
      ...(c.matches(sel) ? [c] : []),
      ...c.querySelectorAll(sel),
    ]);
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function harness() {
  const doc = {
    readyState: 'complete',
    activeElement: null,
    listeners: {},
    dockItems: [],
    createElement: (tag) => new FakeNode(doc, tag),
    getElementById(id) {
      const walk = (n) => (n.id === id ? n : n.children.map(walk).find(Boolean));
      return walk(doc.body) || null;
    },
    querySelector: () => null,
    querySelectorAll: () => doc.dockItems,
    addEventListener(type, fn) {
      (doc.listeners[type] ||= []).push(fn);
    },
    removeEventListener(type, fn) {
      doc.listeners[type] = (doc.listeners[type] || []).filter((f) => f !== fn);
    },
    fire(type, ev) {
      (doc.listeners[type] || []).slice().forEach((fn) => fn(ev));
    },
  };
  doc.body = new FakeNode(doc, 'body');

  const make = (tag, id, parent = doc.body) => {
    const node = doc.createElement(tag);
    node.id = id;
    parent.appendChild(node);
    return node;
  };

  const store = {};
  const h = { doc, make, opened: [], timers: new Map(), hidden: 0, restored: [] };
  let nextTimer = 1;
  const skill = (id, label) => [id, { id, label, connected: false }];
  const ctx = {
    SKILL_MAP: Object.fromEntries([
      skill('email', 'Outlook'),
      skill('calendar', 'Calendar'),
      skill('teams', 'Teams'),
      skill('onedrive', 'OneDrive'),
      skill('jira', 'Jira'),
      skill('confluence', 'Confluence'),
      skill('slack', 'Slack'),
      skill('github', 'GitHub'),
      skill('g-gmail', 'Gmail'),
      skill('g-drive', 'Drive'),
    ]),
    document: doc,
    localStorage: {
      getItem: (k) => store[k] ?? null,
      setItem: (k, v) => (store[k] = v),
    },
    setTimeout: (fn) => {
      h.timers.set(nextTimer, fn);
      return nextTimer++;
    },
    clearTimeout: (t) => h.timers.delete(t),
    selectSkill: (id) => h.opened.push(id),
    _hideNativePaneForOverlay: () => {
      h.hidden += 1;
      return 'slack';
    },
    _restoreNativePaneAfterOverlay: (app) => h.restored.push(app),
  };
  ctx.window = ctx;
  h.ctx = ctx;
  h.runTimers = () => {
    const due = [...h.timers.values()];
    h.timers.clear();
    due.forEach((fn) => fn());
  };
  h.dock = make('div', 'dock');
  vm.runInNewContext(source, ctx);
  h.api = ctx.gatorAppConnect;
  h.overlay = () => doc.body.children.find((c) => c.classes.has('ac-overlay'));
  h.find = (sel) => h.overlay().querySelector(sel);
  h.button = (text) =>
    h
      .overlay()
      .querySelectorAll('button')
      .find((b) => b.textContent === text);
  return h;
}

// Before the first status check nothing is known, so clicks behave as usual.
{
  const h = harness();
  assert.strictEqual(h.api.openForDock('slack'), false);
  h.api.statusReady();
  assert.strictEqual(h.api.openForDock('browser'), false, 'an app with no sign-in keeps its click');
  h.ctx.SKILL_MAP.slack.connected = true;
  assert.strictEqual(h.api.openForDock('slack'), false, 'a connected app keeps its click');
  assert.strictEqual(h.hidden, 0);
}

// The Microsoft 365 nodes move into the modal and go back where they were.
{
  const h = harness();
  const panel = h.make('div', 'spanel-integrations');
  const entry = h.make('div', 'device-flow-entry', panel);
  const start = h.make('button', 'device-start-btn', entry);
  const codeBox = h.make('div', 'device-code-box', panel);
  const after = h.make('div', 'atlassian-row', panel);
  const opener = h.make('button', '', h.dock);
  opener.focus();
  h.api.statusReady();

  assert.strictEqual(h.api.openForDock('teams'), true);
  assert.ok(h.api.isOpen());
  assert.strictEqual(h.find('h2').textContent, 'Sign in to Microsoft 365');
  assert.strictEqual(h.find('.ac-sub').textContent, 'Also connects Calendar, Teams and OneDrive.');
  assert.ok(h.overlay().contains(entry) && h.overlay().contains(codeBox));
  assert.ok(h.doc.activeElement === start, 'the sign-in button takes focus');
  assert.strictEqual(h.hidden, 1, 'the native pane is hidden while the modal is open');

  h.button('Not now').click();
  assert.ok(!h.api.isOpen());
  assert.ok(h.overlay().classList.contains('hidden'));
  assert.deepStrictEqual(
    panel.children.map((c) => c.id),
    ['device-flow-entry', 'device-code-box', 'atlassian-row'],
  );
  assert.ok(panel.children[2] === after);
  assert.ok(h.doc.activeElement === opener, 'focus returns to the dock icon');
  assert.deepStrictEqual(h.restored, ['slack'], 'the hidden pane is restored');
}

// Buttons get the modal's label only while the modal is open; Confluence focuses its own site.
{
  const h = harness();
  const panel = h.make('div', 'spanel-integrations');
  const entry = h.make('div', 'atlassian-entry', panel);
  h.make('input', 'atlassian-email-input', entry);
  const sites = h.make('div', 'atlassian-confluence-sites', entry);
  const site = h.make('input', '', sites);
  const save = h.make('button', 'atlassian-save-btn', entry);
  h.api.statusReady();

  h.api.openForDock('confluence');
  assert.ok(h.doc.activeElement === site);
  assert.strictEqual(save.attrs['data-ac-label'], 'Connect');
  assert.ok(save.classList.contains('ac-relabel'));
  const notNow = h.button('Not now');
  assert.ok(entry.children[entry.children.indexOf(save) - 1] === notNow, 'beside Connect');
  assert.ok(h.find('.ac-foot').hidden);

  h.doc.fire('keydown', { key: 'Escape', preventDefault: () => {} });
  assert.ok(!h.api.isOpen(), 'Escape closes');
  assert.ok(!entry.contains(notNow), 'Settings gets no stray button');
  assert.ok(h.find('.ac-foot').contains(notNow));
  assert.ok(!save.classList.contains('ac-relabel'));
  assert.strictEqual(save.attrs['data-ac-label'], undefined);
  assert.strictEqual((h.doc.listeners.keydown || []).length, 0);
}

// Once connected: one success line, then close and open the clicked app.
{
  const h = harness();
  h.make('div', 'slack-auth-entry', h.make('div', 'spanel-integrations'));
  h.api.statusReady();
  h.api.openForDock('slack');
  h.ctx.SKILL_MAP.slack.connected = true;
  h.api.refresh();
  h.api.refresh();
  assert.strictEqual(h.find('.ac-success').textContent, 'Connected. Opening Slack…');
  assert.strictEqual(h.timers.size, 1, 'a second status update does not restart the timer');
  h.runTimers();
  assert.ok(!h.api.isOpen());
  assert.deepStrictEqual(h.opened, ['slack']);
}

// Closing during the success line opens nothing.
{
  const h = harness();
  h.api.statusReady();
  h.api.openForDock('github');
  h.ctx.SKILL_MAP.github.connected = true;
  h.api.refresh();
  h.api.close();
  h.runTimers();
  assert.deepStrictEqual(h.opened, []);
}

// Picking something else in the dock dismisses the modal.
{
  const h = harness();
  h.api.statusReady();
  h.api.openForDock('slack');
  h.dock.click();
  assert.ok(!h.api.isOpen());
}

// Tab stays inside the dialog.
{
  const h = harness();
  h.api.statusReady();
  h.api.openForDock('slack');
  const first = h.button('×');
  const last = h.button('Not now');
  const tab = (from, shiftKey) => {
    from.focus();
    h.doc.fire('keydown', { key: 'Tab', shiftKey, preventDefault: () => {} });
    return h.doc.activeElement;
  };
  assert.ok(tab(last, false) === first);
  assert.ok(tab(first, true) === last);
}

// Google: any connected service counts, and the how-to is open only the first time.
{
  const h = harness();
  const entry = h.make('div', 'google-ws-entry', h.make('div', 'spanel-integrations'));
  const hint = h.make('div', '', entry);
  hint.className = 'key-hint';
  h.make('input', 'google-ws-client-id-input', entry);
  h.api.statusReady();

  h.api.openForDock('g-drive');
  assert.strictEqual(h.find('details').open, true);
  assert.ok(h.find('details').contains(hint));
  assert.ok(h.find('.ac-body').firstChild === h.find('details'), 'the how-to sits above the form');
  h.api.close();
  assert.ok(entry.children[0] === hint, 'the hint returns to the Settings form');
  h.api.openForDock('g-gmail');
  assert.strictEqual(h.find('details').open, false);
  h.api.close();

  h.ctx.SKILL_MAP['g-gmail'].connected = true;
  assert.strictEqual(h.api.openForDock('g-drive'), false);
}

// An Atlassian MCP connection is enough for Jira and Confluence.
{
  const h = harness();
  h.api.statusReady();
  h.ctx.GATOR_ATLASSIAN_MCP = true;
  assert.strictEqual(h.api.openForDock('jira'), false);
}

// Dock dots: neutral until connected, then green.
{
  const h = harness();
  const item = h.make('button', '', h.dock);
  item.dataset.skillId = 'jira';
  h.doc.dockItems = [item];
  h.api.refresh();
  assert.ok(!item.classList.contains('dock-needs-connect'), 'no dot before status is known');
  h.api.statusReady();
  assert.ok(item.classList.contains('dock-needs-connect'));
  h.ctx.SKILL_MAP.jira.connected = true;
  h.api.refresh();
  assert.ok(!item.classList.contains('dock-needs-connect'));
  assert.ok(item.querySelector('.dock-connected'));
}

// Everything the modal borrows or relabels must exist in index.html.
const { groups } = harness().api;
for (const [key, group] of Object.entries(groups)) {
  for (const id of [...group.nodes, ...Object.keys(group.relabel || {})]) {
    assert.ok(indexHtml.includes(`id="${id}"`), `${key}: #${id} must exist in index.html`);
  }
}

// A new registry app must say how it signs in.
const lines = appJs.split('\n');
const registryIds = lines
  .slice(
    lines.findIndex((l) => l.startsWith('const SKILL_REGISTRY = [')),
    lines.findIndex((l) => l.startsWith('const _googleWsConnected')),
  )
  .map((l) => l.match(/^(?: {4}| {2}\{ )id: ['"]([^'"]+)['"]/)?.[1])
  .filter(Boolean);
assert.ok(registryIds.length > 0, 'the registry scan finds app ids in app.js');

const NOT_SIGN_IN = {
  gator: 'the chat itself',
  ppt: 'local Office file',
  excel: 'local Office file',
  docx: 'local Office file',
  onenote: 'local Office file',
  code_agent: 'local tool',
  browser: 'local tool',
  'gator-demo-recorder': 'local tool',
  skill_manager: 'local tool',
};
const signIn = Object.values(groups).flatMap((g) => g.apps);
for (const id of registryIds) {
  assert.ok(
    signIn.includes(id) || NOT_SIGN_IN[id],
    `${id}: new registry app; add it to a group in app-connect.js or to NOT_SIGN_IN with a reason`,
  );
}

// The connected flags the modal trusts, from the real status function.
async function connectedFlags(responses) {
  const start = appJs.indexOf('async function checkSkillConnectionStatus()');
  const end = appJs.indexOf('/* ── Context window meter', start);
  assert.ok(start > 0 && end > start);
  const registry = [
    { id: 'email' },
    { id: 'teams' },
    { id: 'g-gmail', _googleService: true, connected: false },
    { id: 'g-drive', _googleService: true, connected: false },
  ];
  const ctx = {
    SKILL_REGISTRY: registry,
    SKILL_MAP: {},
    githubOk: false,
    URL,
    document: { querySelectorAll: () => [] },
    fetch: async (url) => ({ json: async () => responses[url] || {} }),
  };
  ctx.window = ctx;
  vm.runInNewContext(appJs.slice(start, end), ctx);
  await ctx.checkSkillConnectionStatus();
  return Object.fromEntries(registry.map((s) => [s.id, s.connected]));
}

// Clearing credentials reloads, so no app still looks connected.
async function clearCredentials(ok) {
  const start = appJs.indexOf('function _initClearCredentialsSettings()');
  const end = appJs.indexOf('function _sandboxNoticeText', start);
  assert.ok(start > 0 && end > start);
  const calls = [];
  let onClick;
  const ctx = {
    document: {
      getElementById: (id) =>
        id === 'clear-credentials-btn' ? { addEventListener: (_, fn) => (onClick = fn) } : null,
    },
    confirm: () => true,
    alert: () => {},
    closeDrawer: () => calls.push('closeDrawer'),
    location: { reload: () => calls.push('reload') },
    fetch: async () => ({ ok, status: ok ? 200 : 500 }),
  };
  ctx.window = ctx;
  vm.runInNewContext(appJs.slice(start, end) + '_initClearCredentialsSettings();', ctx);
  await onClick();
  return calls;
}

(async () => {
  assert.deepStrictEqual([...(await clearCredentials(true))], ['closeDrawer', 'reload']);
  assert.deepStrictEqual([...(await clearCredentials(false))], []);

  const google = {
    '/api/auth/status': { authenticated: true, teams_token_ok: false },
    '/api/config/apikey/status': { configured: true },
    '/api/config/mcp': {
      connections: [
        {
          id: 'mcp-google-workspace',
          name: 'Google Workspace',
          enabled: true,
          service_tool_counts: { 'g-gmail': 3, 'g-drive': 0 },
        },
      ],
    },
  };
  const flags = await connectedFlags({
    ...google,
    '/api/config/google/status': { signed_in: true },
  });
  assert.strictEqual(flags.teams, true, 'the Microsoft 365 sign-in covers Teams');
  assert.strictEqual(flags['g-gmail'], true);
  assert.strictEqual(flags['g-drive'], false);

  const signedOut = await connectedFlags({
    ...google,
    '/api/config/google/status': { signed_in: false },
  });
  assert.strictEqual(signedOut['g-gmail'], false, 'listed tools are not a Google sign-in');

  const none = await connectedFlags({
    '/api/config/apikey/status': { configured: true },
    '/api/config/mcp': { connections: [] },
  });
  assert.strictEqual(none['g-gmail'], false, 'an API key does not connect Google');

  console.log('test_app_connect: all assertions passed');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
