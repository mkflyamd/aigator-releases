// The auto-approve strip, menu row and Settings list show only what the server says.
// Runs the real shipped script against a small fake page.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'auto_approve.js'),
  'utf8',
);

class El {
  constructor(doc, tag) {
    this.doc = doc;
    this.tag = tag;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
    this.tabIndex = 0;
    this.id = '';
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }
  append(...nodes) {
    this.children.push(...nodes);
  }
  appendChild(node) {
    this.children.push(node);
    return node;
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  fire(type, extra = {}) {
    const event = { preventDefault() {}, stopPropagation() {}, ...extra };
    (this.listeners[type] || []).forEach((fn) => fn(event));
  }
  click() {
    if (!this.disabled) this.fire('click');
  }
  focus() {
    this.doc.activeElement = this;
  }
  all() {
    return [this, ...this.children.flatMap((c) => c.all())];
  }
  get text() {
    return this.all()
      .map((e) => e.textContent)
      .filter(Boolean)
      .join(' | ');
  }
}

const IDS = [
  'aa-menu',
  'aa-menu-switch',
  'aa-menu-desc',
  'aa-menu-link',
  'aa-menu-error',
  'aa-strip',
  'aa-strip-title',
  'aa-strip-sub',
  'aa-strip-action',
  'aa-settings',
  'aa-settings-sub',
  'aa-settings-error',
  'aa-settings-list',
  'aa-reset',
  'aa-locked-list',
];

const KINDS = () => [
  {
    id: 'read',
    label: 'Look things up',
    description: 'Search and read.',
    default: 'allow',
    setting: 'allow',
    locked: false,
  },
  {
    id: 'shared',
    label: 'Change shared pages',
    description: 'Others see it.',
    default: 'ask',
    setting: 'ask',
    locked: false,
  },
  {
    id: 'messages',
    label: 'Sending messages and invites',
    description: '',
    default: 'ask',
    setting: 'ask',
    locked: true,
  },
];

const flush = async () => {
  for (let i = 0; i < 10; i += 1) await new Promise((r) => setImmediate(r));
};

async function page(overrides = {}) {
  const server = {
    available: true,
    editable: true,
    kinds: KINDS(),
    on_chats: [],
    fail: new Set(),
    ...overrides,
  };
  const calls = [];
  const held = [];
  const byId = {};
  const windowListeners = {};
  const document = {
    activeElement: null,
    createElement: (tag) => new El(document, tag),
    getElementById: (id) => byId[id] || null,
  };
  IDS.forEach((id) => {
    byId[id] = new El(document, 'div');
    byId[id].id = id;
  });
  ['aa-menu', 'aa-menu-error', 'aa-strip', 'aa-settings', 'aa-settings-error'].forEach(
    (id) => (byId[id].hidden = true),
  );
  const answer = (method, url, body) => {
    if (server.fail.has(`${method} ${url.split('?')[0]}`))
      return { ok: false, status: 500, json: async () => ({}) };
    let data = { ok: true };
    if (method === 'GET') {
      data = {
        available: server.available,
        editable: server.editable,
        kinds: server.kinds.map((k) => ({ ...k })),
        on_chats: [...server.on_chats],
      };
    } else if (url === '/api/auto-approve/session') {
      server.on_chats = server.on_chats.filter((c) => c !== body.context_id);
      if (body.on) server.on_chats.push(body.context_id);
      data = { on: body.on };
    } else if (method === 'POST') {
      server.kinds.find((k) => k.id === body.id).setting = body.setting;
    } else {
      server.kinds.forEach((k) => (k.setting = k.default));
    }
    return { ok: true, status: 200, json: async () => data };
  };
  const fetch = (url, options = {}) => {
    const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : undefined;
    calls.push({ method, url, body, headers: options.headers });
    if (server.hold === method) {
      const res = answer(method, url, body);
      return new Promise((resolve) => held.push(() => resolve(res)));
    }
    return Promise.resolve(answer(method, url, body));
  };
  const window = {
    __CSRF_TOKEN__: 'aigator-fake-api-key',
    addEventListener: (type, fn) => (windowListeners[type] ||= []).push(fn),
  };
  vm.runInNewContext(SOURCE, { window, document, fetch });
  const app = { tab: 'tab-a', changes: 0, opened: 0 };
  window.GatorAutoApprove.init({
    activeTabId: () => app.tab,
    onChange: () => (app.changes += 1),
    openSettings: () => (app.opened += 1),
  });
  await flush();
  return {
    server,
    calls,
    held,
    app,
    api: window.GatorAutoApprove,
    el: (id) => byId[id],
    windowListeners,
    document,
  };
}

const rows = (p) => p.el('aa-settings-list').children;
const radios = (row) => row.all().filter((e) => e.getAttribute('role') === 'radio');
const checked = (row) =>
  radios(row).find((e) => e.getAttribute('aria-checked') === 'true').textContent;

test('the strip and tab dot appear only once the server says the chat has it on', async () => {
  const p = await page();
  assert.equal(p.el('aa-menu').hidden, false);
  assert.equal(p.el('aa-strip').hidden, true);
  p.server.hold = 'POST';
  p.el('aa-menu-switch').click();
  await flush();
  assert.equal(p.el('aa-strip').hidden, true);
  assert.equal(p.api.isOn('tab-a'), false);
  p.held.shift()();
  await flush();
  assert.equal(p.el('aa-strip').hidden, false);
  assert.equal(p.el('aa-strip-title').textContent, 'Auto-approve is on');
  assert.equal(p.el('aa-strip-sub').textContent, 'Messages still wait for you.');
  assert.equal(p.el('aa-strip-action').textContent, 'Turn off');
  assert.equal(p.el('aa-menu-switch').getAttribute('aria-checked'), 'true');
  assert.equal(p.api.isOn('tab-a'), true);
  assert.equal(p.app.changes, 1);
  const post = p.calls.find((c) => c.method === 'POST');
  assert.deepEqual(post.body, { context_id: 'tab-a', on: true });
  assert.equal(post.headers['X-CSRF-Token'], 'aigator-fake-api-key');
});

test('a failed turn-on says so under the menu row and shows no strip', async () => {
  const p = await page();
  p.server.fail.add('POST /api/auto-approve/session');
  p.el('aa-menu-switch').click();
  await flush();
  assert.equal(p.el('aa-menu-error').hidden, false);
  assert.equal(p.el('aa-menu-error').textContent, 'Could not turn on auto-approve. Try again.');
  assert.equal(p.el('aa-strip').hidden, true);
});

test('a failed turn-off keeps the strip and offers a retry', async () => {
  const p = await page({ on_chats: ['tab-a'] });
  p.server.fail.add('POST /api/auto-approve/session');
  p.el('aa-strip-action').click();
  await flush();
  assert.equal(p.el('aa-strip').hidden, false);
  assert.equal(p.el('aa-strip-title').textContent, 'Still on.');
  assert.equal(p.el('aa-strip-sub').textContent, 'Could not turn it off.');
  assert.equal(p.el('aa-strip-action').textContent, 'Try again');
  p.server.fail.clear();
  p.el('aa-strip-action').click();
  await flush();
  assert.equal(p.el('aa-strip').hidden, true);
});

test('the strip follows the open chat', async () => {
  const p = await page({ on_chats: ['tab-b'] });
  assert.equal(p.el('aa-strip').hidden, true);
  p.app.tab = 'tab-b';
  p.api.render();
  assert.equal(p.el('aa-strip').hidden, false);
  assert.equal(p.api.isOn('tab-b'), true);
});

test('coming back to the window asks the server again', async () => {
  const p = await page({ on_chats: ['tab-a'] });
  p.server.on_chats = [];
  p.windowListeners.focus.forEach((fn) => fn());
  await flush();
  assert.equal(p.el('aa-strip').hidden, true);
});

test('an answer asked for before a turn-on does not undo it', async () => {
  const p = await page();
  p.server.hold = 'GET';
  p.api.refresh();
  p.server.hold = null;
  p.el('aa-menu-switch').click();
  await flush();
  p.held.shift()();
  await flush();
  assert.equal(p.api.isOn('tab-a'), true);
});

test('with every entry set to Ask it cannot be turned on, but a chat already on can be turned off', async () => {
  const kinds = KINDS().map((k) => ({ ...k, setting: 'ask' }));
  const p = await page({ kinds });
  assert.equal(p.el('aa-menu-switch').disabled, true);
  assert.equal(
    p.el('aa-menu-desc').textContent,
    'Nothing is set to Allow, so there is nothing to skip.',
  );
  const on = await page({ kinds, on_chats: ['tab-a'] });
  assert.equal(on.el('aa-menu-switch').disabled, false);
  assert.equal(on.el('aa-strip').hidden, false);
});

test('an administrator who forbids auto-approve hides the menu and settings sections', async () => {
  const p = await page({ available: false });
  assert.equal(p.el('aa-menu').hidden, true);
  assert.equal(p.el('aa-settings').hidden, true);
  assert.equal(p.el('aa-strip').hidden, true);
});

test('the menu link opens the list in Settings', async () => {
  const p = await page();
  p.el('aa-menu-link').click();
  assert.equal(p.app.opened, 1);
});

test('each editable entry is an Ask or Allow choice and locked ones are a plain list', async () => {
  const p = await page();
  assert.equal(p.el('aa-settings').hidden, false);
  assert.equal(rows(p).length, 2);
  const [read, shared] = rows(p);
  assert.match(read.text, /Look things up \| Search and read\./);
  assert.equal(checked(read), 'Allow');
  assert.equal(checked(shared), 'Ask');
  const group = shared.all().find((e) => e.getAttribute('role') === 'radiogroup');
  assert.equal(group.getAttribute('aria-label'), 'Change shared pages');
  assert.deepEqual(
    radios(shared).map((r) => r.tabIndex),
    [0, -1],
  );
  assert.equal(p.el('aa-locked-list').text, 'Sending messages and invites');
});

test('a choice saves on click and Reset puts the defaults back', async () => {
  const p = await page();
  assert.equal(p.el('aa-reset').disabled, true);
  radios(rows(p)[1])[1].click();
  await flush();
  assert.deepEqual(p.calls.find((c) => c.method === 'POST').body, {
    id: 'shared',
    setting: 'allow',
  });
  assert.equal(checked(rows(p)[1]), 'Allow');
  assert.equal(p.el('aa-reset').disabled, false);
  p.el('aa-reset').click();
  await flush();
  assert.equal(checked(rows(p)[1]), 'Ask');
  assert.equal(p.el('aa-reset').disabled, true);
});

test('arrow keys change the choice and keep focus on it', async () => {
  const p = await page();
  radios(rows(p)[1])[0].fire('keydown', { key: 'ArrowRight' });
  await flush();
  assert.equal(checked(rows(p)[1]), 'Allow');
  assert.equal(p.document.activeElement, radios(rows(p)[1])[1]);
});

test('a save that fails says so under the row and shows the saved value', async () => {
  const p = await page();
  p.server.fail.add('POST /api/auto-approve/kinds');
  radios(rows(p)[1])[1].click();
  await flush();
  assert.equal(checked(rows(p)[1]), 'Ask');
  assert.match(rows(p)[1].text, /Could not save\. Try again\./);
  assert.doesNotMatch(rows(p)[0].text, /Could not save/);
});

test('a list the administrator locked is plain text with no reset', async () => {
  const p = await page({ editable: false });
  assert.equal(p.el('aa-reset').hidden, true);
  assert.equal(p.el('aa-settings-sub').textContent, 'Your administrator set this list.');
  assert.equal(p.el('aa-menu-link').textContent, 'See the list');
  assert.equal(radios(rows(p)[0]).length, 0);
  assert.match(rows(p)[0].text, /Allow$/);
  assert.match(rows(p)[1].text, /Ask$/);
});

test('the saved line names what was approved', async () => {
  const p = await page();
  assert.equal(
    p.api.savedLine(['Python', 'Outlook (read)']),
    'Auto-approved: Python, Outlook (read)',
  );
  assert.equal(p.api.savedLine([]), '');
  assert.equal(p.api.savedLine(undefined), '');
});
