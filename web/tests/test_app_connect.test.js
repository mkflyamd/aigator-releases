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
  const msg = h.make('span', 'device-msg', entry);
  msg.textContent = 'The code expired before sign-in finished.';
  msg.classList.add('si-msg--error');
  const opener = h.make('button', '', h.dock);
  opener.focus();
  h.api.statusReady();

  assert.strictEqual(h.api.openForDock('teams'), true);
  assert.ok(h.api.isOpen());
  assert.strictEqual(h.find('h2').textContent, 'Sign in to Microsoft 365');
  assert.strictEqual(
    h.find('.ac-sub').textContent,
    'Also connects Calendar, Teams, OneDrive and OneNote.',
  );
  assert.deepStrictEqual(
    h.find('.ac-body').children.map((c) => c.id),
    ['device-code-box', 'device-flow-entry'],
    'the status line sits under the code box',
  );
  assert.ok(h.find('.ac-foot').children[1] === start, 'the primary button sits beside Not now');
  assert.ok(h.doc.activeElement === start, 'the sign-in button takes focus');
  assert.strictEqual(msg.textContent, '', 'an old error is gone on open');
  assert.ok(!msg.classList.contains('si-msg--error'));
  assert.strictEqual(start.textContent, 'Sign in with Microsoft');
  assert.strictEqual(h.hidden, 1, 'the native pane is hidden while the modal is open');

  h.button('Not now').click();
  assert.ok(!h.api.isOpen());
  assert.ok(h.overlay().classList.contains('hidden'));
  assert.deepStrictEqual(
    panel.children.map((c) => c.id),
    ['device-flow-entry', 'device-code-box', 'atlassian-row'],
  );
  assert.ok(panel.children[2] === after);
  assert.deepStrictEqual(
    entry.children.filter((c) => c.id).map((c) => c.id),
    ['device-start-btn', 'device-msg'],
  );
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
  const foot = h.find('.ac-foot');
  assert.ok(!foot.hidden);
  assert.ok(foot.children[0] === notNow && foot.children[1] === save, 'Not now, then Connect');

  h.doc.fire('keydown', { key: 'Escape', preventDefault: () => {} });
  assert.ok(!h.api.isOpen(), 'Escape closes');
  assert.ok(!entry.contains(notNow), 'Settings gets no stray button');
  assert.ok(save.parentNode === entry, 'Connect goes back to the Settings form');
  assert.ok(!save.classList.contains('ac-relabel'));
  assert.strictEqual(save.attrs['data-ac-label'], undefined);
  assert.strictEqual((h.doc.listeners.keydown || []).length, 0);
}

// Reopening during a sign-in keeps its waiting state.
{
  const h = harness();
  const panel = h.make('div', 'spanel-integrations');
  const entry = h.make('div', 'device-flow-entry', panel);
  const start = h.make('button', 'device-start-btn', entry);
  start.textContent = 'Sign in with Microsoft';
  const msg = h.make('span', 'device-msg', entry);
  msg.textContent = 'Waiting for you to sign in…';
  msg.classList.add('si-msg--progress');
  h.api.statusReady();
  h.api.openForDock('email');
  assert.strictEqual(msg.textContent, 'Waiting for you to sign in…');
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
  assert.ok(group.primary && group.msg, `${key}: needs a primary button and a message slot`);
  const ids = [...group.nodes, group.primary, group.msg, ...Object.keys(group.relabel || {})];
  for (const id of ids) {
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

// The Google services are added in a loop, so the registry scan above does not see them.
const googleIds = [...appJs.matchAll(/id: '(g-[a-z]+)'/g)].map((m) => m[1]);
assert.deepStrictEqual(
  [...new Set(googleIds)].sort(),
  [...groups.google.apps].sort(),
  'every Google service belongs to the Google sign-in pop-up, and only those',
);

// The connected flags the modal trusts, from the real status function.
async function connectedFlags(responses, { apps, popups = groups, githubOk = false } = {}) {
  const start = appJs.indexOf('async function checkSkillConnectionStatus()');
  const end = appJs.indexOf('/* ── Context window meter', start);
  assert.ok(start > 0 && end > start);
  const registry = (apps || ['email', 'teams', 'slack', 'g-gmail', 'g-drive']).map((id) =>
    id.startsWith('g-') ? { id, _googleService: true, connected: false } : { id },
  );
  const ctx = {
    SKILL_REGISTRY: registry,
    SKILL_MAP: {},
    githubOk,
    gatorAppConnect: { groups: popups, statusReady: () => {} },
    URL,
    document: { querySelectorAll: () => [] },
    fetch: async (url) => ({ json: async () => responses[url] || {} }),
  };
  ctx.window = ctx;
  vm.runInNewContext(appJs.slice(start, end), ctx);
  await ctx.checkSkillConnectionStatus();
  return Object.fromEntries(registry.map((s) => [s.id, s.connected]));
}

// Slack can save a sign-in without a user id; the status check has already tested the token with Slack.
(async () => {
  const url = '/api/auth/slack/status';
  const flags = await connectedFlags({ [url]: { configured: true, user: '' } });
  assert.strictEqual(flags.slack, true);
  const out = await connectedFlags({ [url]: { configured: false, error: 'token_revoked' } });
  assert.strictEqual(out.slack, false);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});

// Each answer holds only the yes/no field, so a rule that asks for more than that fails here.
const SIGNED_IN = {
  '/api/auth/status': { authenticated: true },
  '/api/config/jira/status': { configured: true },
  '/api/config/confluence/status': { configured: true },
  '/api/auth/slack/status': { configured: true },
  '/api/config/google/status': { signed_in: true },
  '/api/config/mcp': {
    connections: [
      {
        id: 'mcp-google-workspace',
        service_tool_counts: Object.fromEntries(groups.google.apps.map((id) => [id, 1])),
      },
    ],
  },
};
const MODEL_KEY_ONLY = { '/api/config/apikey/status': { configured: true } };

(async () => {
  const connected = await connectedFlags(SIGNED_IN, { apps: signIn, githubOk: true });
  const signedOut = await connectedFlags(MODEL_KEY_ONLY, { apps: signIn });
  for (const id of signIn) {
    assert.strictEqual(connected[id], true, `${id}: signed in, but not shown as connected`);
    assert.strictEqual(signedOut[id], false, `${id}: not signed in, but shown as connected`);
  }

  // A new app with a pop-up and no rule of its own must ask to sign in.
  const added = await connectedFlags(MODEL_KEY_ONLY, {
    apps: ['newapp', 'my-skill'],
    popups: { ...groups, newapp: { apps: ['newapp'] } },
  });
  assert.strictEqual(added.newapp, false);
  // An app that needs no sign-in of its own follows the model key.
  assert.strictEqual(added['my-skill'], true);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});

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

// Every text box the modal shows has a visible label there.
for (const id of [
  'atlassian-email-input',
  'atlassian-token-input',
  'github-url-input',
  'github-token-input',
  'google-ws-client-id-input',
  'google-ws-client-secret-input',
]) {
  assert.match(indexHtml, new RegExp(`<label[^>]*\\bac-only\\b[^>]*for="${id}"`), id);
}
for (const text of ['Jira site', 'Confluence site', 'Google account email']) {
  assert.match(indexHtml, new RegExp(`<label[^>]*\\bac-only\\b[^>]*>\\s*${text}\\s*<`), text);
}

// The modal's fields are labelled, so their placeholders are short examples; Settings keeps the long ones.
{
  const h = harness();
  const entry = h.make('div', 'atlassian-entry', h.make('div', 'spanel-integrations'));
  const field = (id, long, short) => {
    const input = h.make('input', id, entry);
    input.placeholder = long;
    input.dataset.acPlaceholder = short;
    return input;
  };
  const email = field(
    'atlassian-email-input',
    'Atlassian email (e.g. you@company.com)',
    'you@company.com',
  );
  const token = field('atlassian-token-input', 'API token', '');
  h.api.statusReady();
  h.api.openForDock('jira');
  assert.strictEqual(email.placeholder, 'you@company.com');
  assert.strictEqual(token.placeholder, '');
  // Site rows are rebuilt when the saved status arrives.
  const row = field('', 'Primary Jira URL', 'https://your-org.atlassian.net');
  h.api.shortenPlaceholders();
  h.api.shortenPlaceholders();
  assert.strictEqual(row.placeholder, 'https://your-org.atlassian.net');
  h.api.close();
  assert.strictEqual(email.placeholder, 'Atlassian email (e.g. you@company.com)');
  assert.strictEqual(token.placeholder, 'API token');
  assert.strictEqual(row.placeholder, 'Primary Jira URL');
  h.api.shortenPlaceholders();
  assert.strictEqual(row.placeholder, 'Primary Jira URL', 'Settings keeps the long text');
}
for (const [id, short] of [
  ['atlassian-email-input', 'you@company.com'],
  ['atlassian-token-input', ''],
  ['github-token-input', ''],
  ['google-ws-client-id-input', '1234567890-abc.apps.googleusercontent.com'],
  ['google-ws-client-secret-input', 'GOCSPX-…'],
]) {
  const tag = indexHtml.match(new RegExp(`<input[^>]*id="${id}"[^>]*>`))[0];
  assert.ok(tag.includes(`data-ac-placeholder="${short}"`), id);
}
for (const [name, kind] of [
  ['addAtlassianSiteRow', 'jira'],
  ['addAtlassianSiteRow', 'confluence'],
  ['addGoogleAccountRow', ''],
]) {
  const h = harness();
  const list = h.make('div', 'list');
  let shortened = 0;
  const ctx = {
    document: { createElement: h.doc.createElement, querySelector: () => list },
    atlassianSiteLists: { jira: list, confluence: list },
    window: { gatorAppConnect: { shortenPlaceholders: () => (shortened += 1) } },
  };
  const from = appJs.indexOf(`function ${name}(`);
  const to = appJs.indexOf('\n}\n', from) + 3;
  const consts = appJs.indexOf('const ATLASSIAN_SITE_');
  vm.runInNewContext(
    appJs.slice(consts, appJs.indexOf('// First row is the primary site', consts)) +
      appJs.slice(from, to),
    ctx,
  );
  const input = kind ? ctx[name](kind) : ctx[name]();
  assert.strictEqual(
    input.dataset.acPlaceholder,
    {
      jira: 'https://your-org.atlassian.net',
      confluence: 'https://your-org.atlassian.net/wiki',
      '': 'you@gmail.com',
    }[kind],
  );
  assert.strictEqual(shortened, 1, name);
}

assert.strictEqual(harness().api.groups.slack.relabel['slack-signin-btn'], 'Continue in Slack');
assert.ok(appJs.includes("'Client ID and client secret are both required.'"));
assert.match(appJs, /link\.className = 'si-reopen'/);
assert.match(read('style.css'), /\.si-reopen \{\s*display: block;/);

// The progress line shows connect stages, never the status the row had before the connect began.
{
  const h = harness();
  const detail = h.make('div', 'google-ws-detail');
  detail.textContent = 'Not connected';
  const msg = h.make('p', 'progress-msg');
  let paint;
  const ctx = {
    document: h.doc,
    Date,
    setInterval: (fn) => (paint = fn),
    clearInterval: () => {},
    _setSignInMsg: () => {},
  };
  vm.createContext(ctx);
  const from = appJs.indexOf('function _showGoogleWsProgress');
  const to = appJs.indexOf('// A local Workspace MCP server can need', from);
  vm.runInContext(appJs.slice(from, to) + '; this.show = _showGoogleWsProgress;', ctx);
  ctx.show(msg);
  const label = msg.children[msg.children.length - 1];
  assert.strictEqual(label.textContent, ' Saved. Connecting…');
  detail.textContent = 'Resolving credentials…';
  paint();
  assert.strictEqual(label.textContent, ' Saved. Resolving credentials…');
}
assert.match(read('style.css'), /\.si-msg--progress \.gator-chomp \{\s*margin-right: 4px;/);

// Atlassian and GitHub word the check the same way; the modal's remove button is a quiet icon.
assert.ok(appJs.includes("_setSignInMsg(atlassianMsg, 'progress', 'Checking your token…')"));
assert.match(
  read('style.css'),
  /\.ac-dialog \.site-remove \{[^}]*width: 28px;[^}]*height: 28px;[^}]*border: 0;/,
);
assert.match(read('style.css'), /\.ac-dialog \.site-remove:hover \{\s*color: var\(--danger\);/);

// The real Microsoft device-flow code, driven to the end of one poll.
async function deviceFlow(pollError, label) {
  const h = harness();
  const ids = ['start-btn', 'msg', 'code-box', 'url', 'code-value', 'url-alt', 'open-btn'];
  for (const id of ids) h.make('div', 'device-' + id);
  const byId = (id) => h.doc.getElementById(id);
  const copied = [];
  const opened = [];
  const polls = [];
  const ctx = {
    document: h.doc,
    navigator: { clipboard: { writeText: async (t) => copied.push(t) } },
    openExternal: (u) => opened.push(u),
    setTimeout: (fn) => polls.push(fn),
    clearTimeout: () => {},
    settingsDrawer: { classList: { contains: () => true } },
    checkAuthStatus: () => {},
    checkSkillConnectionStatus: () => {},
    fetch: async (url) => ({
      ok: true,
      json: async () =>
        url.endsWith('/start')
          ? { ok: true, url: 'https://microsoft.com/devicelogin', user_code: 'ABCD-EFGH' }
          : pollError
            ? { ok: false, pending: false, error: pollError }
            : { ok: true },
    }),
  };
  ctx.window = ctx;
  const part = (from, to) => {
    const a = appJs.indexOf(from);
    const b = appJs.indexOf(to, a);
    assert.ok(a > 0 && b > a, from);
    return appJs.slice(a, b);
  };
  vm.runInNewContext(
    part('/* ── Sign-in messages', '/* ── end sign-in messages') +
      part('/* ── OAuth device flow', '/* ── Slack OAuth Sign-in'),
    ctx,
  );
  const start = byId('device-start-btn');
  if (label) start.textContent = label;
  await Promise.all(start.listeners.click.map((fn) => fn()));
  const labelWhileWaiting = start.textContent;
  const waiting = {
    msg: byId('device-msg').textContent,
    progress: byId('device-msg').classList.contains('si-msg--progress'),
    buttonHidden: start.classList.contains('si-waiting'),
    link: byId('device-url-alt').textContent,
  };
  byId('device-open-btn').click();
  await polls.shift()();
  return { waiting, labelWhileWaiting, copied, opened, start, msg: byId('device-msg') };
}

async function signInErrors() {
  const raw = 'expired_token: AADSTS70020: device_code is not valid. Trace ID: f4ddc9ed';
  const r = await deviceFlow(raw);
  assert.deepStrictEqual(r.waiting, {
    msg: 'Waiting for you to sign in…',
    progress: true,
    buttonHidden: true,
    link: 'microsoft.com/devicelogin',
  });
  assert.deepStrictEqual(r.copied, ['ABCD-EFGH']);
  assert.deepStrictEqual(r.opened, ['https://microsoft.com/devicelogin']);
  const [line, details] = r.msg.children;
  assert.strictEqual(line.textContent, 'The code expired before sign-in finished.');
  assert.ok(r.msg.classList.contains('si-msg--error'));
  assert.strictEqual(r.msg.attrs.role, 'alert');
  assert.strictEqual(details.tagName, 'DETAILS');
  assert.ok(!details.open, 'the raw error starts collapsed');
  assert.ok(details.textContent.includes(raw));
  details.querySelector('button').click();
  assert.strictEqual(r.copied[1], raw);
  assert.strictEqual(r.start.textContent, 'Get a new code');
  assert.ok(!r.start.disabled && !r.start.classList.contains('si-waiting'));

  for (const [error, text] of [
    ['authorization_declined: AADSTS70018', 'Sign-in was cancelled.'],
    ['invalid_grant: AADSTS50034', "Microsoft sign-in didn't work."],
  ]) {
    const f = await deviceFlow(error);
    assert.strictEqual(f.msg.children[0].textContent, text);
    assert.strictEqual(f.start.textContent, 'Try again');
  }
}

(async () => {
  await signInErrors();
  const retried = await deviceFlow(null, 'Get a new code');
  assert.strictEqual(retried.labelWhileWaiting, 'Sign in with Microsoft');
  assert.strictEqual(retried.start.textContent, 'Sign in with Microsoft', 'after success too');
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

// A dock refresh must not turn a Google app green just because the server lists its tools.
(async () => {
  const start = appJs.indexOf('async function _refreshGoogleServiceConnected()');
  const end = appJs.indexOf('const LAUNCHER_CATEGORIES', start);
  assert.ok(start > 0 && end > start);
  for (const signed_in of [true, false]) {
    const responses = {
      '/api/config/mcp': {
        connections: [
          { id: 'mcp-google-workspace', enabled: true, service_tool_counts: { 'g-gmail': 3 } },
        ],
      },
      '/api/config/google/status': { signed_in },
    };
    const ctx = {
      _GOOGLE_SERVICES: [{ id: 'g-gmail' }],
      SKILL_MAP: { 'g-gmail': { connected: false } },
      loadDockFavs: () => [],
      saveDockFavs: () => {},
      renderDock: () => {},
      renderLauncher: () => {},
      fetch: async (url) => ({ json: async () => responses[url] }),
    };
    vm.runInNewContext(appJs.slice(start, end), ctx);
    await ctx._refreshGoogleServiceConnected();
    assert.strictEqual(ctx.SKILL_MAP['g-gmail'].connected, signed_in);
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
