// The composer mode switch, the card countdown and the Settings list.
// Runs the real shipped script against a small fake page and a fake clock.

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
    this.parent = null;
    this.attrs = {};
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.title = '';
    this.hidden = false;
    this.disabled = false;
    this.tabIndex = 0;
    this.id = '';
    this.dataset = {};
    this.vars = {};
    this.style = { setProperty: (name, value) => (this.vars[name] = value) };
    const names = () => this.className.split(' ').filter(Boolean);
    this.classList = {
      contains: (c) => names().includes(c),
      add: (c) => (this.className = [...new Set([...names(), c])].join(' ')),
      remove: (c) =>
        (this.className = names()
          .filter((n) => n !== c)
          .join(' ')),
      toggle: (c, on) => (on ? this.classList.add(c) : this.classList.remove(c)),
    };
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  getAttribute(name) {
    return name in this.attrs ? this.attrs[name] : null;
  }
  removeAttribute(name) {
    delete this.attrs[name];
  }
  append(...nodes) {
    nodes.forEach((n) => this.appendChild(n));
  }
  prepend(node) {
    node.parent = this;
    this.children.unshift(node);
  }
  appendChild(node) {
    node.parent = this;
    this.children.push(node);
    return node;
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  fire(type, extra = {}) {
    const event = {
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      stopPropagation() {},
      ...extra,
    };
    (this.listeners[type] || []).forEach((fn) => fn(event));
    return event;
  }
  click() {
    if (!this.disabled) this.fire('click');
  }
  focus() {
    this.doc.activeElement = this;
  }
  contains(node) {
    return this.all().includes(node);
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
  'chat-input',
  'aa-mode',
  'aa-mode-label',
  'aa-mode-label-short',
  'aa-hint',
  'aa-announce',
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

async function page({ storage = new Map(), ...overrides } = {}) {
  const server = { available: true, editable: true, kinds: KINDS(), fail: new Set(), ...overrides };
  const calls = [];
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
  ['aa-mode', 'aa-hint', 'aa-settings', 'aa-settings-error'].forEach(
    (id) => (byId[id].hidden = true),
  );
  const answer = (method, url, body) => {
    if (server.fail.has(`${method} ${url}`))
      return { ok: false, status: 500, json: async () => ({}) };
    let data = { ok: true };
    if (method === 'GET') {
      data = {
        available: server.available,
        editable: server.editable,
        kinds: server.kinds.map((k) => ({ ...k })),
      };
    } else if (method === 'POST' && url === '/api/auto-approve/kinds') {
      server.kinds.find((k) => k.id === body.id).setting = body.setting;
    } else if (method === 'DELETE') {
      server.kinds.forEach((k) => (k.setting = k.default));
    }
    return { ok: true, status: 200, json: async () => data };
  };
  const fetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : undefined;
    calls.push({ method, url, body, headers: options.headers });
    return answer(method, url, body);
  };
  const clock = { now: 1000, timers: new Map(), next: 1 };
  const window = {
    __CSRF_TOKEN__: 'aigator-fake-api-key',
    addEventListener: (type, fn) => (windowListeners[type] ||= []).push(fn),
  };
  vm.runInNewContext(SOURCE, {
    window,
    document,
    fetch,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    Date: { now: () => clock.now },
    setInterval: (fn) => {
      clock.timers.set(clock.next, fn);
      return clock.next++;
    },
    clearInterval: (id) => clock.timers.delete(id),
  });
  const app = { tab: 'tab-a', opened: 0, suggesting: false, notices: [], waiting: [] };
  const api = window.GatorAutoApprove;
  api.init({
    activeTabId: () => app.tab,
    openSettings: () => (app.opened += 1),
    suggesting: () => app.suggesting,
    notify: (text) => app.notices.push(text),
    waiting: (tabId) => app.waiting.push(tabId),
  });
  await flush();

  const advance = async (ms) => {
    for (let left = ms; left > 0; left -= 100) {
      clock.now += 100;
      [...clock.timers.values()].forEach((fn) => fn());
      await flush();
    }
  };

  // A card as app.js draws one: an outer element, a row of buttons, Deny last.
  const card = (scopes = ['once']) => {
    const words = { always: 'Always allow', tab: 'Allow in this tab', once: 'Allow once' };
    const el = new El(document, 'div');
    const actions = el.appendChild(new El(document, 'div'));
    const buttons = [...scopes, 'deny'].map((scope) => {
      const b = actions.appendChild(new El(document, 'button'));
      b.textContent = words[scope] || 'Deny';
      if (words[scope]) b.dataset.scope = scope;
      return b;
    });
    return { card: el, actions, buttons };
  };
  const foot = (c) => c.card.all().find((e) => e.getAttribute('role') === 'status')?.textContent;

  // Registers a countdown the way a stream event does; `approved` records what was pressed for it.
  const approved = [];
  const start = (cardId, data = {}, tabId = app.tab, result = true) =>
    api.countdown(
      cardId,
      tabId,
      { countdown: { seconds: 5, scope: 'once' }, auto_label: 'Gmail (read)', ...data },
      async (scope) => {
        approved.push([cardId, scope]);
        return typeof result === 'function' ? result() : result;
      },
    );

  return {
    El,
    server,
    calls,
    app,
    api,
    storage,
    el: (id) => byId[id],
    windowListeners,
    document,
    advance,
    card,
    foot,
    start,
    approved,
    shiftTab: (extra = {}) =>
      byId['chat-input'].fire('keydown', { key: 'Tab', shiftKey: true, ...extra }),
  };
}

const allAsk = () => KINDS().map((k) => ({ ...k, setting: 'ask' }));

test('a chat starts in Auto approve, shown in the composer with its key hint', async () => {
  const p = await page();
  const mode = p.el('aa-mode');
  assert.equal(mode.hidden, false);
  assert.equal(p.el('aa-hint').hidden, false);
  assert.equal(p.el('aa-mode-label').textContent, 'Auto approve');
  assert.equal(p.el('aa-mode-label-short').textContent, 'Auto');
  assert.equal(mode.getAttribute('aria-label'), 'Auto approve');
  assert.equal(mode.classList.contains('ask'), false);
  assert.equal(
    mode.title,
    'Auto approve. Covered requests approve themselves after 5 seconds. Shift+Tab to switch.',
  );
  assert.equal(p.api.isAuto('tab-a'), true);
});

test('clicking the switch asks first in that chat only, and stays that way after a restart', async () => {
  const p = await page();
  p.el('aa-mode').click();
  assert.equal(p.el('aa-mode-label').textContent, 'Ask first');
  assert.equal(p.el('aa-mode-label-short').textContent, 'Ask');
  assert.equal(p.el('aa-mode').getAttribute('aria-label'), 'Ask first');
  assert.equal(p.el('aa-mode').classList.contains('ask'), true);
  assert.equal(
    p.el('aa-mode').title,
    'Ask first. Cards wait for your answer. Shift+Tab to switch.',
  );
  assert.equal(p.el('aa-announce').textContent, 'Ask first. Cards wait for your answer.');
  assert.equal(p.api.isAuto('tab-a'), false);
  assert.equal(p.api.isAuto('tab-b'), true);
  p.app.tab = 'tab-b';
  p.api.render();
  assert.equal(p.el('aa-mode-label').textContent, 'Auto approve');

  const again = await page({ storage: p.storage });
  assert.equal(again.el('aa-mode-label').textContent, 'Ask first');
  again.el('aa-mode').click();
  assert.equal(
    again.el('aa-announce').textContent,
    'Auto approve. Covered requests approve themselves after 5 seconds.',
  );
  assert.equal(again.storage.size, 0);
});

test('Shift+Tab in the message box switches the mode', async () => {
  const p = await page();
  const event = p.shiftTab();
  assert.equal(event.defaultPrevented, true);
  assert.equal(p.api.isAuto('tab-a'), false);
  p.shiftTab();
  assert.equal(p.api.isAuto('tab-a'), true);
});

test('Shift+Tab is left alone when something else wants the key', async () => {
  const p = await page();
  p.shiftTab({ ctrlKey: true });
  p.shiftTab({ altKey: true });
  p.shiftTab({ metaKey: true });
  p.shiftTab({ defaultPrevented: true });
  p.el('chat-input').fire('keydown', { key: 'Tab', shiftKey: false });
  p.app.suggesting = true;
  const event = p.shiftTab();
  assert.equal(event.defaultPrevented, false);
  assert.equal(p.api.isAuto('tab-a'), true);
});

test('with every entry set to Ask the switch is greyed and leads to Settings', async () => {
  const p = await page({ kinds: allAsk() });
  assert.equal(p.el('aa-mode-label').textContent, 'Ask first');
  assert.equal(p.el('aa-mode').classList.contains('off'), true);
  assert.equal(
    p.el('aa-mode').title,
    'Ask first. Nothing is set to Allow. Click to choose in Settings.',
  );
  assert.equal(p.api.isAuto('tab-a'), false);
  p.el('aa-mode').click();
  assert.equal(p.app.opened, 1);
  assert.equal(p.storage.size, 0);
  assert.equal(p.shiftTab().defaultPrevented, false);
});

test('an administrator who forbids auto-approve removes the switch, hint and settings', async () => {
  const p = await page({ available: false });
  assert.equal(p.el('aa-mode').hidden, true);
  assert.equal(p.el('aa-hint').hidden, true);
  assert.equal(p.el('aa-settings').hidden, true);
  assert.equal(p.shiftTab().defaultPrevented, false);
  assert.equal(p.api.isAuto('tab-a'), false);
});

test('the Allow button counts down five seconds and then presses itself', async () => {
  const p = await page();
  const c = p.card();
  const [allow, deny] = c.buttons;
  assert.equal(p.start('one', { call_id: 'call-1' }), true);
  assert.equal(p.api.isCounting('one'), true);
  assert.equal(p.api.attach('one', c), true);
  assert.equal(allow.textContent, 'Allow once · 5s');
  assert.equal(allow.getAttribute('aria-label'), 'Allow once');
  assert.equal(allow.classList.contains('aa-count'), true);
  assert.equal(deny.textContent, 'Deny');
  assert.equal(p.foot(c), 'Approves itself after 5 seconds. Deny to stop.');
  assert.equal(p.document.activeElement, null);
  await p.advance(1000);
  assert.equal(allow.textContent, 'Allow once · 4s');
  assert.equal(allow.vars['--aa-p'], '20%');
  await p.advance(3900);
  assert.deepEqual(p.approved, []);
  await p.advance(100);
  assert.deepEqual(p.approved, [['one', 'once']]);
  assert.equal(c.card.children.includes(c.actions), false);
  assert.equal(p.foot(c), 'Approved automatically.');
  assert.equal(p.api.isCounting('one'), false);
  assert.equal(p.api.wasApproved('call-1'), true);
  assert.deepEqual([...p.api.take('tab-a')], ['Gmail (read)']);
  assert.deepEqual([...p.api.take('tab-a')], []);
  await p.advance(6000);
  assert.equal(p.approved.length, 1);
});

test('the server scope picks the button that counts down', async () => {
  const p = await page();
  const c = p.card(['always', 'tab']);
  p.start('one', { countdown: { seconds: 5, scope: 'tab' } });
  p.api.attach('one', c);
  assert.equal(c.buttons[0].textContent, 'Always allow');
  assert.equal(c.buttons[1].textContent, 'Allow in this tab · 5s');
  await p.advance(5000);
  assert.deepEqual(p.approved, [['one', 'tab']]);
});

test('a card with no Allow once button gets one, and the other buttons keep their meaning', async () => {
  const p = await page();
  const c = p.card(['always', 'tab']);
  p.start('one');
  p.api.attach('one', c);
  assert.deepEqual(
    c.actions.children.map((b) => b.textContent),
    ['Allow once · 5s', 'Always allow', 'Allow in this tab', 'Deny'],
  );
  await p.advance(5000);
  assert.deepEqual(p.approved, [['one', 'once']]);
});

test('pressing the added Allow once button approves at once', async () => {
  const p = await page();
  const c = p.card(['always', 'tab']);
  p.start('one');
  p.api.attach('one', c);
  c.actions.children[0].click();
  await flush();
  assert.deepEqual(p.approved, [['one', 'once']]);
  await p.advance(6000);
  assert.equal(p.approved.length, 1);
});

test('the added button goes when the countdown is stopped', async () => {
  const p = await page();
  const c = p.card(['always', 'tab']);
  p.start('one');
  p.api.attach('one', c);
  p.api.stop('tab-a');
  assert.deepEqual(
    c.actions.children.map((b) => b.textContent),
    ['Always allow', 'Allow in this tab', 'Deny'],
  );
});

test('nothing counts down in Ask first, or without the server marking the card', async () => {
  const p = await page();
  assert.equal(
    p.api.countdown('none', 'tab-a', {}, async () => true),
    false,
  );
  p.el('aa-mode').click();
  const c = p.card();
  assert.equal(p.start('one'), false);
  assert.equal(p.api.attach('one', c), false);
  assert.equal(c.buttons[0].textContent, 'Allow once');
  assert.equal(p.foot(c), undefined);
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
});

test('pressing any button on the card stops the countdown', async () => {
  const p = await page();
  const c = p.card();
  p.start('one');
  p.api.attach('one', c);
  c.buttons[1].click();
  assert.equal(c.buttons[0].textContent, 'Allow once');
  assert.equal(c.buttons[0].getAttribute('aria-label'), null);
  assert.equal(c.buttons[0].classList.contains('aa-count'), false);
  assert.equal(p.foot(c), undefined);
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
});

test('switching to Ask first stops every countdown in that chat and no other', async () => {
  const p = await page();
  const c = p.card();
  p.start('one');
  p.start('two');
  p.start('other', {}, 'tab-b');
  p.api.attach('one', c);
  p.el('aa-mode').click();
  assert.equal(c.buttons[0].textContent, 'Allow once');
  p.el('aa-mode').click();
  await p.advance(6000);
  assert.deepEqual(p.approved, [['other', 'once']]);
});

test('the countdown waits while the pointer or the keyboard is on the card', async () => {
  const p = await page();
  const c = p.card();
  p.start('one');
  p.api.attach('one', c);
  await p.advance(1000);
  c.card.fire('pointerenter');
  await p.advance(8000);
  assert.equal(c.buttons[0].textContent, 'Allow once · 4s');
  assert.equal(p.foot(c), 'Paused. It goes on when you leave this card.');
  c.card.fire('focusin');
  c.card.fire('pointerleave');
  c.card.fire('focusout', { relatedTarget: c.buttons[1] });
  await p.advance(8000);
  assert.deepEqual(p.approved, []);
  c.card.fire('focusout', { relatedTarget: null });
  await p.advance(100);
  assert.equal(p.foot(c), 'Approves itself after 5 seconds. Deny to stop.');
  await p.advance(3900);
  assert.equal(p.approved.length, 1);
});

test('a card not on screen keeps counting, and a redraw shows what is left', async () => {
  const p = await page();
  p.start('one', {}, 'tab-b');
  await p.advance(2000);
  const first = p.card();
  p.api.attach('one', first);
  assert.equal(first.buttons[0].textContent, 'Allow once · 3s');
  first.card.fire('pointerenter');
  const second = p.card();
  p.api.attach('one', second);
  await p.advance(3000);
  assert.equal(p.approved.length, 1);
  assert.equal(p.foot(second), 'Approved automatically.');
  assert.deepEqual([...p.api.take('tab-a')], []);
  assert.deepEqual([...p.api.take('tab-b')], ['Gmail (read)']);
});

test('a card taken off the page no longer counts as hovered', async () => {
  const p = await page();
  const c = p.card();
  p.start('one');
  p.api.attach('one', c);
  c.card.fire('pointerenter');
  c.card.isConnected = false;
  await p.advance(5000);
  assert.equal(p.approved.length, 1);
});

test('the same card registered twice approves once', async () => {
  const p = await page();
  p.start('one');
  await p.advance(3000);
  p.start('one');
  await p.advance(6000);
  assert.equal(p.approved.length, 1);
});

test('an event seen again does not restart a countdown that was stopped or used', async () => {
  const p = await page();
  p.start('stopped');
  p.api.cancel('stopped');
  p.start('used');
  await p.advance(5000);
  assert.equal(p.start('stopped'), false);
  assert.equal(p.start('used'), false);
  await p.advance(6000);
  assert.deepEqual(p.approved, [['used', 'once']]);
});

test('stopping leaves alone a button the card itself turned off', async () => {
  const p = await page();
  const c = p.card();
  p.start('one');
  p.api.attach('one', c);
  c.buttons.forEach((b) => b.addEventListener('click', () => (b.disabled = true)));
  c.buttons[0].listeners.click.reverse();
  c.buttons[0].click();
  assert.equal(c.buttons[0].disabled, true);
});

test('lines that only made sense while waiting go once it approves', async () => {
  const p = await page();
  const c = p.card();
  const also = c.card.appendChild(new p.El(p.document, 'div'));
  p.start('one');
  p.api.attach('one', { ...c, also });
  await p.advance(5000);
  assert.equal(c.card.children.includes(also), false);
});

test('buttons are off while approving, and a stop that comes too late changes nothing', async () => {
  const p = await page();
  const c = p.card();
  let finish;
  p.start('one', {}, 'tab-a', () => new Promise((resolve) => (finish = resolve)));
  p.api.attach('one', c);
  await p.advance(5000);
  assert.deepEqual(
    c.buttons.map((b) => b.disabled),
    [true, true],
  );
  p.api.cancel('one');
  p.api.stop('tab-a');
  const redrawn = p.card();
  p.api.attach('one', redrawn);
  assert.equal(redrawn.buttons[0].disabled, true);
  finish(true);
  await flush();
  assert.equal(p.foot(redrawn), 'Approved automatically.');
  assert.deepEqual([...p.api.take('tab-a')], ['Gmail (read)']);
});

test('an approval that fails leaves the card to be answered by hand', async () => {
  const p = await page();
  const c = p.card();
  p.start('one', { call_id: 'call-1' }, 'tab-a', () => Promise.reject(new Error('offline')));
  p.api.attach('one', c);
  await p.advance(5000);
  assert.deepEqual(
    c.buttons.map((b) => b.disabled),
    [false, false],
  );
  assert.equal(c.buttons[0].textContent, 'Allow once');
  assert.equal(p.foot(c), undefined);
  assert.equal(p.api.wasApproved('call-1'), false);
  assert.deepEqual([...p.api.take('tab-a')], []);
});

test('closing a chat stops its countdowns and forgets its mode', async () => {
  const p = await page();
  p.start('one');
  p.api.forgetTab('tab-a');
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
  p.el('aa-mode').click();
  p.api.forgetTab('tab-a');
  assert.equal(p.storage.size, 0);
});

test('why a card is not counting down is shown only in Auto approve', async () => {
  const p = await page();
  const data = { auto_note: 'No countdown: your list says Ask for this.' };
  assert.equal(p.api.note(data, 'tab-a'), data.auto_note);
  assert.equal(p.api.note({}, 'tab-a'), '');
  p.el('aa-mode').click();
  assert.equal(p.api.note(data, 'tab-a'), '');
});

test('coming back to the window asks the server again', async () => {
  const p = await page();
  p.server.available = false;
  p.windowListeners.focus.forEach((fn) => fn());
  await flush();
  assert.equal(p.el('aa-mode').hidden, true);
});

const rows = (p) => p.el('aa-settings-list').children;
const radios = (row) => row.all().filter((e) => e.getAttribute('role') === 'radio');
const checked = (row) =>
  radios(row).find((e) => e.getAttribute('aria-checked') === 'true').textContent;

test('each editable entry is an Ask or Allow choice and locked ones are a plain list', async () => {
  const p = await page();
  assert.equal(p.el('aa-settings').hidden, false);
  assert.equal(
    p.el('aa-settings-sub').textContent,
    'In Auto approve mode, a request set to Allow approves itself after 5 seconds. Ask waits for you.',
  );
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
  const post = p.calls.find((c) => c.method === 'POST');
  assert.deepEqual(post.body, { id: 'shared', setting: 'allow' });
  assert.equal(post.headers['X-CSRF-Token'], 'aigator-fake-api-key');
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

test('the footer names the button that really stops the countdown', async () => {
  const p = await page();
  const c = p.card();
  c.buttons[1].textContent = 'Cancel';
  p.start('one');
  p.api.attach('one', c);
  assert.equal(p.foot(c), 'Approves itself after 5 seconds. Cancel to stop.');
});

test('the footer says when the countdown grants the whole tab', async () => {
  const p = await page();
  const c = p.card();
  p.start('one', { countdown: { seconds: 5, scope: 'tab' } });
  p.api.attach('one', c);
  assert.equal(p.foot(c), 'Approves itself for this tab after 5 seconds. Deny to stop.');
});

const takenBack = (p) =>
  p.calls.filter((c) => c.url === '/api/auto-approve/ask-first').map((c) => c.body.context_id);

test('switching to Ask first takes back what countdowns approved in that chat', async () => {
  const p = await page();
  p.el('aa-mode').click();
  await flush();
  assert.deepEqual(takenBack(p), ['tab-a']);
  const call = p.calls.find((c) => c.url === '/api/auto-approve/ask-first');
  assert.equal(call.method, 'POST');
  assert.equal(call.headers['X-CSRF-Token'], 'aigator-fake-api-key');
  p.shiftTab();
  await flush();
  assert.deepEqual(takenBack(p), ['tab-a']);
});

test('an approval already on its way lands before it is taken back', async () => {
  const p = await page();
  let finish;
  p.start('one', {}, 'tab-a', () => new Promise((resolve) => (finish = resolve)));
  await p.advance(5000);
  p.el('aa-mode').click();
  await flush();
  assert.deepEqual(takenBack(p), []);
  finish(true);
  await flush();
  assert.deepEqual(takenBack(p), ['tab-a']);
});

test('if it cannot be taken back the chat stays in Auto approve and says so', async () => {
  const p = await page();
  p.server.fail.add('POST /api/auto-approve/ask-first');
  p.el('aa-mode').click();
  await flush();
  const said = 'Still auto approving. Could not switch.';
  assert.equal(p.api.isAuto('tab-a'), true);
  assert.equal(p.el('aa-mode-label').textContent, 'Auto approve');
  assert.equal(p.el('aa-announce').textContent, said);
  assert.deepEqual(p.app.notices, [said]);
});

test('the countdown and a click on the added button are told apart', async () => {
  const p = await page();
  const pressed = [];
  const register = (cardId) =>
    p.api.countdown(
      cardId,
      'tab-a',
      { countdown: { seconds: 5, scope: 'once' }, auto_label: 'Gmail (read)', call_id: cardId },
      async (scope, byHand) => pressed.push([cardId, byHand]) > 0,
    );
  const c = p.card(['always', 'tab']);
  register('clicked');
  p.api.attach('clicked', c);
  c.actions.children[0].click();
  await flush();
  assert.equal(p.api.wasApproved('clicked'), false);
  assert.deepEqual([...p.api.take('tab-a')], []);
  assert.equal(p.foot(c), undefined);
  assert.equal(c.card.children.includes(c.actions), false);
  register('timed');
  await p.advance(5000);
  assert.deepEqual(pressed, [
    ['clicked', true],
    ['timed', false],
  ]);
  assert.equal(p.api.wasApproved('timed'), true);
});

test("Ask first set in another window stops this window's countdown", async () => {
  const p = await page();
  assert.equal(p.api.isAuto('tab-a'), true);
  p.start('c1');
  p.storage.set('tab-mode-tab-a', 'ask');
  (p.windowListeners.storage || []).forEach((fn) => fn({ key: 'tab-mode-tab-a', newValue: 'ask' }));
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
  assert.equal(p.api.isAuto('tab-a'), false);
  assert.equal(p.el('aa-mode-label').textContent, 'Ask first');
});

test('a forked chat takes the mode of its source', async () => {
  const p = await page();
  p.shiftTab();
  await flush();
  p.api.copyMode('tab-a', 'tab-b');
  assert.equal(p.api.isAuto('tab-b'), false);
  p.api.copyMode('tab-c', 'tab-d');
  assert.equal(p.api.isAuto('tab-d'), true);
});

test('another window dropping Ask first never restarts Auto approve here', async () => {
  const p = await page({ storage: new Map([['tab-mode-tab-a', 'ask']]) });
  assert.equal(p.api.isAuto('tab-a'), false);
  p.storage.delete('tab-mode-tab-a');
  (p.windowListeners.storage || []).forEach((fn) => fn({ key: 'tab-mode-tab-a', newValue: null }));
  assert.equal(p.api.isAuto('tab-a'), false);
  assert.equal(p.el('aa-mode-label').textContent, 'Ask first');
});

test('setting a row to Ask stops the countdowns already running', async () => {
  const p = await page();
  p.start('c1');
  rows(p)[0].children[1].children[0].click();
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
});

test('a reset stops the countdowns already running', async () => {
  const kinds = KINDS().map((k) => (k.id === 'shared' ? { ...k, setting: 'allow' } : k));
  const p = await page({ kinds });
  p.start('c1');
  p.el('aa-reset').click();
  await p.advance(6000);
  assert.deepEqual(p.approved, []);
});

test('setting a row to Allow leaves running countdowns alone', async () => {
  const p = await page();
  p.start('c1');
  rows(p)[1].children[1].children[1].click();
  await p.advance(6000);
  assert.deepEqual(p.approved, [['c1', 'once']]);
});

test('a countdown stopped or failed off screen marks its tab as waiting', async () => {
  const stops = {
    'a row set to Ask': (p) => rows(p)[0].children[1].children[0].click(),
    'another window': (p) => {
      p.storage.set('tab-mode-tab-b', 'ask');
      p.windowListeners.storage.forEach((fn) => fn({ key: 'tab-mode-tab-b', newValue: 'ask' }));
    },
  };
  for (const [label, act] of Object.entries(stops)) {
    const p = await page();
    p.start('c1', {}, 'tab-b');
    p.start('c2', {}, 'tab-a');
    act(p);
    await p.advance(100);
    assert.deepEqual(p.app.waiting, ['tab-b'], label);
  }
  const p = await page();
  p.start('c1', {}, 'tab-b', false);
  p.start('c2', {}, 'tab-a', false);
  await p.advance(6000);
  assert.deepEqual(p.app.waiting, ['tab-b'], 'a refused approval');
});
