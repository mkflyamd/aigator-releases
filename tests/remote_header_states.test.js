// Remote control eye popover: the setup states (not set up, replies off, blocked by admin, ended) and the
// first-run panel, drawn through a small fake DOM.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { viewModel, create } = require('../web/static/remote-header.js');

const HOUR = 3600;
const status = (over) => ({
  state: 'off',
  reason: null,
  channels: [
    { name: 'teams', enabled: true, armed: false },
    { name: 'slack', enabled: false, armed: false },
  ],
  armed_at: null,
  expires_at: null,
  now: 1000,
  needs_you: [],
  failed: [],
  held: [],
  activity: [],
  ...over,
});

// ── model ──
const SETUP_COPY = {
  not_set_up: 'Connect Teams or Slack to use Remote control.',
  replies_off: 'Replies to your own chat are off, so Gator could not answer you.',
  replies_blocked_admin: 'Your admin has turned off replies from chat.',
};
for (const [state, body] of Object.entries(SETUP_COPY)) {
  const vm = viewModel(status({ state, reason: 'server text' }), 0);
  assert.strictEqual(vm.setup.blocked, true, state);
  assert.strictEqual(vm.setup.body, body, state);
  assert.strictEqual(vm.setup.reason, null, state);
  assert.strictEqual(vm.dot, '', state);
  assert.strictEqual(vm.eye, 'off', state);
}
assert.deepStrictEqual(viewModel(status({ state: 'not_set_up' }), 0).setup.action, {
  kind: 'button',
  label: 'Open Settings > Remote',
});
assert.deepStrictEqual(viewModel(status({ state: 'replies_off' }), 0).setup.action, {
  kind: 'link',
  label: 'Turn on in Settings > Remote',
});
assert.strictEqual(viewModel(status({ state: 'replies_blocked_admin' }), 0).setup.action, null);

let vm = viewModel(
  status({ state: 'expired', reason: 'Remote control reached its 12 hour limit.' }),
  0,
);
assert.strictEqual(vm.setup.blocked, false);
assert.strictEqual(vm.setup.reason, 'Ended after 12 h');
vm = viewModel(status({ state: 'stopped_from_chat', reason: 'You stopped it.' }), 0);
assert.strictEqual(vm.setup.blocked, false);
assert.strictEqual(vm.setup.reason, 'Stopped from chat');

// plain off ignores the server's "Arm it in Settings" line and shows the normal copy
vm = viewModel(
  status({ state: 'off', reason: 'Remote control is not turned on. Arm it in Settings.' }),
  0,
);
assert.strictEqual(vm.setup.reason, null);
assert(vm.setup.body.startsWith('Message Gator from Teams and Slack'));
// a state with no setup copy of its own keeps the server's reason
vm = viewModel(status({ state: 'expiring', reason: 'The time is up.' }), 0);
assert.strictEqual(vm.setup.reason, 'The time is up.');
assert.strictEqual(vm.setup.body, null);
// no setup block while on
assert.strictEqual(viewModel(status({ state: 'on', expires_at: 1000 + 12 * HOUR }), 0).setup, null);

// ── DOM ──
class Node {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = tag;
    this.children = [];
    this.parent = null;
    this.attrs = {};
    this.className = '';
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.hidden = false;
    this.offsetWidth = 340;
    this.offsetHeight = 40;
    this._text = '';
  }
  get classList() {
    const node = this;
    return {
      toggle(name, on) {
        const set = new Set(node.className.split(/\s+/).filter(Boolean));
        if (on) set.add(name);
        else set.delete(name);
        node.className = [...set].join(' ');
      },
      contains: (name) => node.className.split(/\s+/).includes(name),
    };
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v);
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set innerHTML(_html) {
    const svg = new Node(this.doc, 'svg');
    svg.className = 'gator-eye';
    svg.parent = this;
    this.children = [svg];
  }
  get firstChild() {
    return this.children[0];
  }
  set type(v) {
    this.attrs.type = v;
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  getAttribute(k) {
    return k in this.attrs ? this.attrs[k] : null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  append(...nodes) {
    nodes.forEach((n) => {
      const node = typeof n === 'string' ? this.doc.createTextNode(n) : n;
      node.parent = this;
      this.children.push(node);
    });
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  replaceWith(next) {
    const siblings = this.parent.children;
    siblings[siblings.indexOf(this)] = next;
    next.parent = this.parent;
    this.parent = null;
  }
  contains(node) {
    for (let n = node; n; n = n.parent) if (n === this) return true;
    return false;
  }
  get isConnected() {
    return this.doc.body.contains(this);
  }
  focus() {
    this.doc.activeElement = this;
  }
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
  getBoundingClientRect() {
    return { bottom: 30, right: 300 };
  }
  matches(compound) {
    const tag = compound.match(/^[a-z]+/);
    if (tag && tag[0] !== this.tagName) return false;
    const attrs = [...compound.matchAll(/\[([\w-]+)="([^"]*)"\]/g)];
    if (!attrs.every(([, k, v]) => this.getAttribute(k) === v)) return false;
    const classes = (compound.match(/\.[\w-]+/g) || []).map((c) => c.slice(1));
    const own = this.className.split(/\s+/);
    return classes.every((c) => own.includes(c));
  }
  all(selector) {
    const chain = selector.split(/\s+/);
    const found = [];
    const walk = (node, ancestors) => {
      node.children.forEach((child) => {
        if (child.tagName === '#text') return;
        let at = 0;
        const path = ancestors.concat(child);
        if (
          child.matches(chain[chain.length - 1]) &&
          chain.slice(0, -1).every((part) => {
            while (at < path.length - 1 && !path[at].matches(part)) at += 1;
            at += 1;
            return at <= path.length - 1;
          })
        )
          found.push(child);
        walk(child, path);
      });
    };
    walk(this, []);
    return found;
  }
  querySelector(selector) {
    return this.all(selector)[0] || null;
  }
  querySelectorAll(selector) {
    return this.all(selector);
  }
}

function makeDoc() {
  const doc = {
    listeners: {},
    activeElement: null,
    documentElement: { style: { setProperty() {} } },
    createElement: (tag) => new Node(doc, tag),
    querySelector: (selector) => doc.body.querySelector(selector),
    createTextNode(text) {
      const node = new Node(doc, '#text');
      node._text = text;
      return node;
    },
    addEventListener(type, fn) {
      (doc.listeners[type] = doc.listeners[type] || []).push(fn);
    },
  };
  doc.body = new Node(doc, 'body');
  return doc;
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

function setup(current, { seen = false, refuseArm = null } = {}) {
  const doc = makeDoc();
  const calls = [];
  const store = new Map(seen ? [['gator.remote-pill.sheet-seen', '1']] : []);
  const opened = [];
  let live = current;
  const env = {
    document: doc,
    fetch: async (url, init) => {
      calls.push((init && init.method) + ' ' + url);
      if (refuseArm && url.endsWith('/arm'))
        return { ok: false, json: async () => ({ detail: refuseArm }) };
      const next = url.endsWith('/arm')
        ? status({ state: 'on', expires_at: 1000 + 12 * HOUR, channels: live.channels })
        : live;
      return { ok: true, json: async () => next };
    },
    now: () => 0,
    clock: () => '9:41 AM',
    innerWidth: () => 1200,
    onResize() {},
    every() {},
    setBannerHeight() {},
    storage: { getItem: (k) => store.get(k) || null, setItem: (k, v) => store.set(k, v) },
    openSettings: (name) => opened.push(name),
  };
  const inst = create(env);
  const eye = inst.button();
  doc.body.append(eye);
  const tab = doc.createElement('button');
  tab.className = 'smodal-tab';
  tab.setAttribute('data-tab', 'remote');
  const tabEye = doc.createElement('svg');
  tabEye.className = 'gator-eye';
  tabEye.setAttribute('data-state', 'off');
  tab.append(tabEye);
  doc.body.append(tab);
  return {
    doc,
    inst,
    eye,
    tabEye,
    calls,
    store,
    opened,
    tab,
    setStatus(next) {
      live = next;
    },
    async open() {
      await inst.refresh();
      eye.click();
      await flush();
      return inst._state().popover;
    },
  };
}

const find = (node, selector) => node.querySelector(selector);
const switchOf = (pop) => find(pop, '.rc-switch');
const key = (doc, name) =>
  doc.listeners.keydown.forEach((fn) => fn({ key: name, stopPropagation() {} }));

(async () => {
  // not set up: switch disabled, one secondary button that opens Settings > Remote
  {
    const t = setup(status({ state: 'not_set_up' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Connect Teams or Slack to use Remote control.'));
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), 'true');
    assert.strictEqual(switchOf(pop).getAttribute('aria-checked'), 'false');
    const btn = find(pop, '.rc-pa .rc-btn-sm');
    assert.strictEqual(btn.textContent, 'Open Settings > Remote');
    assert(!btn.classList.contains('pri'));
    assert.strictEqual(pop.querySelectorAll('.rc-btn-sm.pri').length, 0);
    switchOf(pop).click();
    await flush();
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
    );
    assert.strictEqual(find(pop, '.rc-first'), null);
    btn.click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.inst._state().popover, null);
  }

  // replies off: one reason line and a link, switch disabled
  {
    const t = setup(status({ state: 'replies_off' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Replies to your own chat are off'));
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), 'true');
    const link = find(pop, '.rc-link');
    assert.strictEqual(link.textContent, 'Turn on in Settings > Remote');
    link.click();
    assert.deepStrictEqual(t.opened, ['remote']);
  }

  // admin block: a line, no action, no dot on the eye
  {
    const t = setup(status({ state: 'replies_blocked_admin' }));
    const pop = await t.open();
    assert(pop.textContent.includes('Your admin has turned off replies from chat.'));
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), 'true');
    assert.strictEqual(find(pop, '.rc-link'), null);
    assert.strictEqual(find(pop, '.rc-btn-sm'), null);
    assert.strictEqual(find(t.eye, '.rc-dot').className, 'rc-dot');
  }

  // ended and stopped from chat: reason line, then the normal off copy, switch ready, no banner
  for (const [state, line] of [
    ['expired', 'Ended after 12 h'],
    ['stopped_from_chat', 'Stopped from chat'],
  ]) {
    const t = setup(status({ state }), { seen: true });
    const pop = await t.open();
    assert(pop.textContent.includes(line), state);
    assert(pop.textContent.includes('Message Gator from Teams and Slack'), state);
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), null, state);
    assert.strictEqual(find(t.doc.body, '.rc-banner'), null, state);
    switchOf(pop).click();
    await flush();
    assert(t.calls.includes('POST /api/remote/arm'), state);
  }

  // first run: the switch shows an inline panel instead of arming; Turn on arms and remembers
  {
    const t = setup(status({ state: 'off' }));
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    const panel = find(t.inst._state().popover, '.rc-first');
    assert(panel, 'first-run panel');
    assert(panel.textContent.includes('only in your own Teams and Slack chat'));
    assert(panel.textContent.includes('stays a draft'));
    assert(t.doc.body.contains(panel), 'inside the popover, not a modal');
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
    );
    const primaries = panel.querySelectorAll('.rc-btn-sm.pri');
    assert.strictEqual(primaries.length, 1);
    assert.strictEqual(primaries[0].textContent, 'Turn on');
    assert.strictEqual(t.doc.activeElement, primaries[0]);
    primaries[0].click();
    await flush();
    assert(t.calls.includes('POST /api/remote/arm'));
    assert.strictEqual(t.store.get('gator.remote-pill.sheet-seen'), '1');
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null);
  }

  // Not now closes the panel without arming or remembering; Esc closes the popover and refocuses the eye
  {
    const t = setup(status({ state: 'off' }));
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    const notNow = t.inst
      ._state()
      .popover.querySelectorAll('.rc-first .rc-btn-sm')
      .find((b) => b.textContent === 'Not now');
    notNow.click();
    await flush();
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null);
    assert.strictEqual(t.store.size, 0);
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
    );
    assert.strictEqual(t.doc.activeElement, switchOf(t.inst._state().popover));
    key(t.doc, 'Escape');
    assert.strictEqual(t.inst._state().popover, null);
    assert.strictEqual(t.doc.activeElement, t.eye);
  }

  // the Settings > Remote tab eye follows the state
  {
    const t = setup(status({ state: 'off' }));
    await t.inst.refresh();
    assert.strictEqual(t.tabEye.getAttribute('data-state'), 'off');
    const on = status({ state: 'on', expires_at: 1000 + 12 * HOUR });
    const live = setup(on);
    await live.inst.refresh();
    assert.strictEqual(live.tabEye.getAttribute('data-state'), 'on');
  }

  // the Settings > Remote tab carries the 16px eye in place of the arrow glyph
  {
    const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');
    const tab = html.match(/<button class="smodal-tab" data-tab="remote">[\s\S]*?<\/button>/)[0];
    assert(tab.includes('class="gator-eye"'));
    assert(/width="16"\s+height="16"/.test(tab));
    assert(tab.includes('aria-hidden="true"'));
    assert(!tab.includes('⇄'));
    assert(tab.includes('Remote control'));
  }

  // window running while replies are blocked: the eye shows on, and the switch still turns it off
  for (const [state, text, link, headline] of [
    [
      'replies_off',
      'Replies in your own chat are off, so Gator cannot answer you.',
      true,
      'On, replies off',
    ],
    [
      'replies_blocked_admin',
      'Your admin has turned off replies from chat.',
      false,
      'On, blocked by admin',
    ],
  ]) {
    const running = status({
      state,
      blocked_by: state,
      armed_at: 900,
      expires_at: 1000 + 12 * HOUR,
      channels: [
        { name: 'teams', enabled: true, armed: true },
        { name: 'slack', enabled: false, armed: false },
      ],
    });
    const model = viewModel(running, 0);
    assert.strictEqual(model.live, true, state);
    assert.strictEqual(model.eye, 'on', state);
    assert.strictEqual(model.dot, 'warn', state);
    assert(model.tip.startsWith('Remote control on, '), state);
    const t = setup(running);
    const pop = await t.open();
    assert.strictEqual(t.eye.querySelector('.gator-eye').getAttribute('data-state'), 'on', state);
    assert.strictEqual(switchOf(pop).getAttribute('aria-checked'), 'true', state);
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), null, state);
    assert(pop.textContent.includes(text), state);
    assert.deepStrictEqual(model.headline, ['wait', headline], state);
    const line = find(pop, '.rc-pst');
    assert.strictEqual(line.textContent, headline, state);
    assert(find(line, '.rc-sdot').classList.contains('wait'), state);
    assert.strictEqual(pop.dataset.bar, 'ok', state);
    assert.strictEqual(!!find(pop, '.rc-link'), link, state);
    assert.strictEqual(find(pop, '.rc-first'), null, state);
    switchOf(pop).click();
    await flush();
    assert(t.calls.includes('POST /api/remote/disarm'), state);
    assert(!t.calls.includes('POST /api/remote/arm'), state);
  }

  // a channel armed with no armed_at still counts as running
  assert.strictEqual(
    viewModel(
      status({
        state: 'replies_off',
        channels: [{ name: 'teams', enabled: true, armed: true }],
      }),
      0,
    ).live,
    true,
  );

  // a window that ended while replies are off or blocked: blocked wins, the end reason stays
  for (const [blockedBy, body] of [
    ['replies_off', 'Replies to your own chat are off'],
    ['replies_blocked_admin', 'Your admin has turned off replies from chat.'],
  ]) {
    const ended = status({ state: 'expired', blocked_by: blockedBy });
    assert.strictEqual(viewModel(ended, 0).setup.blocked, true, blockedBy);
    const t = setup(ended);
    const pop = await t.open();
    assert.strictEqual(switchOf(pop).getAttribute('aria-disabled'), 'true', blockedBy);
    assert(pop.textContent.includes('Ended after 12 h'), blockedBy);
    assert(pop.textContent.includes(body), blockedBy);
    switchOf(pop).click();
    await flush();
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null, blockedBy);
    assert.deepStrictEqual(
      t.calls.filter((c) => c.startsWith('POST')),
      [],
      blockedBy,
    );
  }
  // no policy block: the ended window can start again
  assert.strictEqual(
    viewModel(status({ state: 'expired', blocked_by: null }), 0).setup.blocked,
    false,
  );

  // a refused arm shows the server's reason and does not remember the first run
  {
    const t = setup(status({ state: 'off' }), { refuseArm: 'Replies to your own chat are off.' });
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    find(t.inst._state().popover, '.rc-first .rc-btn-sm.pri').click();
    await flush();
    assert(t.calls.includes('POST /api/remote/arm'));
    assert(t.inst._state().popover.textContent.includes('Replies to your own chat are off.'));
    assert.strictEqual(t.store.size, 0);
  }

  // a refused arm leads with "Could not turn on", and the Settings words are a link to Settings > Remote
  {
    const t = setup(status({ state: 'off' }), {
      seen: true,
      refuseArm: 'Replies to your own chat are off. Turn them on in Settings first.',
    });
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    const open = t.inst._state().popover;
    const [lead, reason] = open.querySelectorAll('.rc-note');
    assert.strictEqual(lead.textContent, 'Could not turn on');
    assert(lead.classList.contains('w'));
    assert(reason.textContent.startsWith('Replies to your own chat are off. Turn them on in '));
    const link = find(reason, '.rc-link');
    assert.strictEqual(link.textContent, 'Settings');
    link.click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.doc.activeElement, t.tab);
    assert.strictEqual(t.inst._state().popover, null);
    // a reason without Settings in it is plain text
    const plain = setup(status({ state: 'off' }), { seen: true, refuseArm: 'Try again later.' });
    await plain.open();
    switchOf(plain.inst._state().popover).click();
    await flush();
    assert.strictEqual(find(plain.inst._state().popover, '.rc-link'), null);
  }

  // the panel closes when a block arrives while it is open
  {
    const t = setup(status({ state: 'off' }));
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    assert(find(t.inst._state().popover, '.rc-first'));
    t.setStatus(status({ state: 'replies_off', blocked_by: 'replies_off' }));
    await t.inst.refresh();
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null);
    t.setStatus(status({ state: 'off' }));
    await t.inst.refresh();
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null, 'does not come back');
  }

  // Esc inside the panel acts like Not now; a second Esc closes the popover
  {
    const t = setup(status({ state: 'off' }));
    const pop = await t.open();
    switchOf(pop).click();
    await flush();
    key(t.doc, 'Escape');
    assert(t.inst._state().popover, 'popover stays open');
    assert.strictEqual(find(t.inst._state().popover, '.rc-first'), null);
    assert.strictEqual(t.doc.activeElement, switchOf(t.inst._state().popover));
    assert.strictEqual(t.store.size, 0);
    key(t.doc, 'Escape');
    assert.strictEqual(t.inst._state().popover, null);
    assert.strictEqual(t.doc.activeElement, t.eye);
  }

  // opening Settings from the popover leaves focus on the Remote tab, not nowhere
  {
    const t = setup(status({ state: 'not_set_up' }));
    const pop = await t.open();
    find(pop, '.rc-pa .rc-btn-sm').click();
    assert.deepStrictEqual(t.opened, ['remote']);
    assert.strictEqual(t.doc.activeElement, t.tab);
  }

  console.log('remote_header_states ok');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
