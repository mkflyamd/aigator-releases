/**
 * Connect apps: the wizard and the Settings checklist read one registry.
 * Every app's Settings anchor and icon must exist, so a renamed section fails here.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticDir = path.join(__dirname, '..', 'static');
const source = fs.readFileSync(path.join(staticDir, 'app-connect.js'), 'utf8');
const indexHtml = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');

class FakeNode {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parent = null;
    this.listeners = {};
    this.dataset = {};
    this.hidden = false;
    this.classes = new Set();
    this.classList = {
      add: (...c) => c.forEach((x) => this.classes.add(x)),
      remove: (...c) => c.forEach((x) => this.classes.delete(x)),
      toggle: (c, on) => {
        const want = on ?? !this.classes.has(c);
        if (want) this.classes.add(c);
        else this.classes.delete(c);
        return want;
      },
      contains: (c) => this.classes.has(c),
    };
  }
  get className() {
    return [...this.classes].join(' ');
  }
  set className(v) {
    this.classes = new Set(String(v).split(/\s+/).filter(Boolean));
  }
  get textContent() {
    return (this._text || '') + this.children.map((c) => c.textContent).join('');
  }
  set textContent(v) {
    this.children.forEach((c) => (c.parent = null));
    this.children = [];
    this._text = String(v);
  }
  appendChild(node) {
    node.remove();
    node.parent = this;
    this.children.push(node);
    return node;
  }
  append(...nodes) {
    nodes.forEach((n) => (typeof n === 'string' ? (this._text = (this._text || '') + n) : this.appendChild(n)));
  }
  insertBefore(node, ref) {
    if (!ref) return this.appendChild(node);
    node.remove();
    node.parent = this;
    this.children.splice(this.children.indexOf(ref), 0, node);
    return node;
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  setAttribute(name, value) {
    this[name] = value;
  }
  addEventListener(type, fn) {
    const list = (this.listeners[type] ||= []);
    if (!list.includes(fn)) list.push(fn);
  }
  removeEventListener(type, fn) {
    this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn);
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
  focus() {
    this.doc.activeElement = this;
  }
  scrollIntoView() {}
  contains(node) {
    for (let n = node; n; n = n.parent) if (n === this) return true;
    return false;
  }
  matches(sel) {
    const notHidden = sel.includes(':not([hidden])');
    if (notHidden && this.hidden) return false;
    const base = sel.replace(':not([hidden])', '').trim();
    const attr = base.match(/^\[data-app-id="([^"]*)"\]$/);
    if (attr) return this.dataset.appId === attr[1];
    if (base.startsWith('.')) return this.classes.has(base.slice(1));
    return base.split(',').map((s) => s.trim().toUpperCase()).includes(this.tagName);
  }
  descendants() {
    return this.children.flatMap((c) => [c, ...c.descendants()]);
  }
  querySelectorAll(sel) {
    return this.descendants().filter((n) => n.matches(sel));
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function fakeDocument() {
  const doc = {
    readyState: 'complete',
    activeElement: null,
    listeners: {},
    byId: {},
    createElement: (tag) => new FakeNode(doc, tag),
    getElementById: (id) => doc.byId[id] || null,
    querySelectorAll: () => [],
    addEventListener(type, fn) {
      const list = (doc.listeners[type] ||= []);
      if (!list.includes(fn)) list.push(fn);
    },
    removeEventListener(type, fn) {
      doc.listeners[type] = (doc.listeners[type] || []).filter((f) => f !== fn);
    },
    fire(type, ev) {
      (doc.listeners[type] || []).slice().forEach((fn) => fn(ev));
    },
  };
  doc.body = new FakeNode(doc, 'body');
  return doc;
}

const doc = fakeDocument();
const ctx = {
  SKILL_MAP: {
    email: { id: 'email', label: 'Outlook', connected: true },
    slack: { id: 'slack', label: 'Slack', connected: true },
    jira: { id: 'jira', label: 'Jira', connected: false },
    'g-gmail': { id: 'g-gmail', label: 'Gmail', connected: false },
  },
  loadDockFavs: () => ['jira', 'email'],
  document: doc,
  setTimeout: () => 0,
};
ctx.window = ctx;
vm.runInNewContext(source, ctx);
const api = ctx.gatorAppConnect;
assert.ok(api, 'window.gatorAppConnect must be defined');

assert.deepStrictEqual(api.orderSteps(['jira', 'email', 'nope'], ['email', 'slack', 'jira']), [
  'jira',
  'email',
  'slack',
]);
assert.deepStrictEqual(api.orderSteps([], ['email', 'slack']), ['email', 'slack']);

assert.strictEqual(api.isConnected('email'), true);
assert.strictEqual(api.isConnected('jira'), false);
assert.strictEqual(api.isConnected('g-gmail'), false);
ctx.SKILL_MAP['g-gmail'].connected = true;
assert.strictEqual(api.isConnected('g-gmail'), true, 'the Gmail dock favourite and its row share one flag');
ctx.SKILL_MAP['g-gmail'].connected = false;

assert.ok(api.gapFor('teams'), 'M365 signed in without a Teams token gets the fallback sentence');
assert.strictEqual(api.gapFor('jira'), null);
ctx.SKILL_MAP.email.connected = false;
assert.strictEqual(api.gapFor('teams'), null, 'no Teams fallback before M365 sign-in');
ctx.SKILL_MAP.email.connected = true;

assert.strictEqual(api.openForDock('email'), false, 'connected app keeps its normal click');
assert.strictEqual(api.openForDock('browser'), false, 'non-connectable app keeps its normal click');

const atlassianControl = doc.createElement('button');
const atlassianEntry = doc.createElement('div');
atlassianEntry.appendChild(atlassianControl);
doc.byId['atlassian-entry'] = atlassianEntry;
const dockButton = doc.createElement('button');
doc.activeElement = dockButton;
assert.strictEqual(api.openForDock('jira'), true);
doc.body.children
  .find((c) => c.classes.has('ac-overlay'))
  .querySelectorAll('button')
  .find((b) => b.textContent === 'Connect')
  .click();
assert.ok(
  doc.activeElement === atlassianControl,
  'Connect moves focus to the first control in the Settings section',
);

const keyTab = (focused, shiftKey) => {
  doc.activeElement = focused;
  let prevented = false;
  doc.fire('keydown', { key: 'Tab', shiftKey, preventDefault: () => (prevented = true) });
  return { prevented, active: doc.activeElement };
};

doc.activeElement = dockButton;
assert.strictEqual(api.openForDock('jira'), true);
const overlay = doc.body.children.find((c) => c.classes.has('ac-overlay'));
assert.ok(
  doc.activeElement === overlay.querySelector('.btn-primary'),
  'opening the wizard focuses its primary button',
);
const wizardButtons = overlay.querySelectorAll('button:not([hidden])');
const firstWizardButton = wizardButtons[0];
const lastWizardButton = wizardButtons[wizardButtons.length - 1];
assert.ok(wizardButtons.length > 2, 'the wizard shows more than two buttons to trap between');

const forward = keyTab(lastWizardButton, false);
assert.ok(
  forward.prevented && forward.active === firstWizardButton,
  'Tab on the last wizard button wraps to the first',
);
const backward = keyTab(firstWizardButton, true);
assert.ok(
  backward.prevented && backward.active === lastWizardButton,
  'Shift+Tab on the first wizard button wraps to the last',
);
const middle = keyTab(wizardButtons[1], false);
assert.strictEqual(middle.prevented, false, 'Tab between inner wizard buttons is left to the browser');

doc.fire('keydown', { key: 'Escape', preventDefault: () => {} });
assert.ok(overlay.classList.contains('hidden'), 'Escape closes the wizard');
assert.ok(doc.activeElement === dockButton, 'closing the wizard restores focus to the dock button');
assert.strictEqual((doc.listeners.keydown || []).length, 0, 'the wizard removes its key listener on close');

const checklistHost = doc.createElement('div');
doc.byId['ac-checklist'] = checklistHost;
api.refresh();
const oldJiraRow = checklistHost.descendants().find((n) => n.dataset.appId === 'jira');
doc.activeElement = oldJiraRow;
api.refresh();
const newJiraRow = checklistHost.descendants().find((n) => n.dataset.appId === 'jira');
assert.notStrictEqual(newJiraRow, oldJiraRow, 'refresh rebuilds the checklist rows');
assert.ok(doc.activeElement === newJiraRow, 'refresh keeps focus on the same app row');

for (const id of api.apps) {
  const anchor = api.anchorFor(id);
  assert.ok(
    indexHtml.includes(`id="${anchor}"`),
    `${id}: Settings anchor #${anchor} must exist in index.html`,
  );
  const iconFile = path.join(staticDir, api.iconPath(id).replace('/static/', ''));
  assert.ok(fs.existsSync(iconFile), `${id}: icon ${api.iconPath(id)} must exist`);
}

const appLines = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8').split('\n');
const registryStart = appLines.findIndex((l) => l.startsWith('const SKILL_REGISTRY = ['));
const registryEnd = appLines.findIndex((l) => l.startsWith('const _googleWsConnected'));
const registryIds = appLines
  .slice(registryStart, registryEnd)
  .map((l) => {
    const m = l.match(/^(?: {4}|  \{ )id: ['"]([^'"]+)['"]/);
    return m ? m[1] : null;
  })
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
  'g-drive': 'covered by the Google Workspace row',
  'g-calendar': 'covered by the Google Workspace row',
  'g-docs': 'covered by the Google Workspace row',
  'g-sheets': 'covered by the Google Workspace row',
  'g-slides': 'covered by the Google Workspace row',
  'g-forms': 'covered by the Google Workspace row',
  'g-tasks': 'covered by the Google Workspace row',
  'g-contacts': 'covered by the Google Workspace row',
  'g-chat': 'covered by the Google Workspace row',
  'g-search': 'covered by the Google Workspace row',
  'g-script': 'covered by the Google Workspace row',
};

for (const id of api.apps) {
  assert.ok(registryIds.includes(id), `${id}: a Settings checklist app must be a registry id`);
}
for (const id of registryIds) {
  assert.ok(
    api.apps.includes(id) || NOT_SIGN_IN[id],
    `${id}: new registry app has no Settings checklist row; add it to TARGETS or to NOT_SIGN_IN with a reason`,
  );
}

assert.ok(
  indexHtml.includes('id="dock-connect-apps"'),
  'the Connect apps dock button must exist in index.html',
);
assert.ok(indexHtml.includes('id="ac-checklist"'), 'the Settings checklist host must exist');
