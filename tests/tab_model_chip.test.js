// The model chip, its menu and the suspended screen, built by the real module in a vm context
// against a small fake DOM.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tab-model-chip.js'),
  'utf8',
);

class FakeElement {
  constructor(tag) {
    this.tagName = tag;
    this.className = '';
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.textContent = '';
    this.title = '';
    this.disabled = false;
    this.hidden = false;
    this.focused = false;
    this.classList = {
      add: (...names) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean));
        names.forEach((n) => set.add(n));
        this.className = [...set].join(' ');
      },
      remove: (...names) => {
        this.className = this.className
          .split(/\s+/)
          .filter((n) => n && !names.includes(n))
          .join(' ');
      },
      contains: (n) => this.className.split(/\s+/).includes(n),
    };
  }
  get classes() {
    return { has: (n) => this.classList.contains(n) };
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
  }
  appendChild(kid) {
    this.children.push(kid);
    return kid;
  }
  append(...kids) {
    this.children.push(...kids);
  }
  addEventListener(type, fn) {
    this.listeners[type] = fn;
  }
  fire(type, event = {}) {
    if (this.listeners[type]) this.listeners[type]({ preventDefault() {}, ...event });
  }
  focus() {
    this.focused = true;
  }
  text() {
    return [this.textContent, ...this.children.map((c) => c.text())].filter(Boolean).join('\n');
  }
  find(pred) {
    if (pred(this)) return this;
    for (const c of this.children) {
      const hit = c.find(pred);
      if (hit) return hit;
    }
    return null;
  }
}

const doc = { activeElement: null, createElement: (tag) => new FakeElement(tag) };
const win = {};
vm.runInNewContext(source, { window: win, document: doc });
const api = win.tabModelChip;
const byClass = (node, cls) => node.find((n) => n.classes.has(cls));
const menuOpts = (over = {}) => ({
  models: [
    { id: 'claude-opus-5-5', label: 'Opus 5.5' },
    { id: 'claude-sonnet-5', label: 'Sonnet 5' },
  ],
  model: 'claude-opus-5-5',
  busy: false,
  pinned: false,
  keepOpen: false,
  keptCount: 0,
  close() {},
  onPick() {},
  onKeepOpen() {},
  ...over,
});

test('labels read as the menu and chip show them', () => {
  assert.strictEqual(api.modelLabel('claude-opus-5-5'), 'Opus 5.5');
  assert.strictEqual(api.modelLabel('claude-sonnet-5'), 'Sonnet 5');
  assert.strictEqual(api.modelLabel('DeepSeek-V4.1-Flash'), 'DeepSeek-V4.1-Flash');
  assert.strictEqual(api.shortModelName('claude-opus-5-5'), 'Opus');
  assert.strictEqual(api.chipLabel({ claude: true, model: 'claude-opus-5-5' }).text, 'Opus 5.5');
  assert.strictEqual(
    api.chipLabel({ claude: true, model: 'claude-opus-5-5', pinned: true }).text,
    'Opus 5.5 (pinned)',
  );
  assert.strictEqual(
    api.chipLabel({ claude: true, model: 'claude-opus-5-5', narrow: true }).text,
    'Opus',
  );
  assert.strictEqual(api.chipLabel({ claude: true, loading: true }).text, 'Model...');
  assert.strictEqual(
    api.chipLabel({ claude: true, failed: true }).text,
    "Couldn't change model. Try again.",
  );
  assert.strictEqual(api.chipLabel({ claude: false, agentName: 'Crush' }).text, 'Crush');
  assert.strictEqual(api.chipLabel({ claude: true, model: 'x' }).title, 'Model for this tab: x');
});

test('footnote says what state the model is in', () => {
  assert.strictEqual(
    api.footnoteText({ busy: true }),
    'Agent is working. Change after this reply.',
  );
  assert.strictEqual(
    api.footnoteText({ pinned: true }),
    'Set by ANTHROPIC_MODEL. Your choice may reset on restart.',
  );
  assert.strictEqual(api.footnoteText({ loading: true }), 'Changing model...');
  assert.strictEqual(api.footnoteText({}), '');
});

test('memory notes use the 3 and 5 kept-tab thresholds', () => {
  assert.strictEqual(api.keptCountText(2), null);
  assert.strictEqual(api.keptCountText(3), '3 tabs kept open, about 1.6-2.9 GB');
  assert.strictEqual(api.memoryRange(5), '2.7-4.9 GB');
  assert.strictEqual(
    api.keepAskText(5),
    '5 tabs are already kept open, about 2.7-4.9 GB. Keep this one open too?',
  );
});

test('the countdown shows only in the last three minutes of the 30-minute timer', () => {
  assert.strictEqual(api.countdownText(165), 'Suspends in 2:45');
  assert.strictEqual(api.countdownText(181), null);
  assert.strictEqual(api.countdownText(5), 'Suspends in 0:05');
  assert.strictEqual(api.countdownText(null), null);
  assert.strictEqual(api.idleRemaining({ state: 'working', at: 1 }, 5000), null);
  // idle for 1000 s of the 1800 s timer leaves 800 s
  assert.strictEqual(api.idleRemaining({ state: 'idle', at: 1000 }, 2000000), 800);
});

test('the chip is a button for Claude and a plain label for other agents', () => {
  const claude = api.buildChip({ claude: true, model: 'claude-opus-5-5' });
  assert.strictEqual(claude.tagName, 'button');
  assert.strictEqual(claude.attributes['aria-haspopup'], 'menu');
  assert.strictEqual(claude.attributes['aria-expanded'], 'false');
  assert.ok(byClass(claude, 'gtp-tab-chip-caret'));

  const other = api.buildChip({ claude: false, agentName: 'Crush' });
  assert.strictEqual(other.tagName, 'span');
  assert.ok(other.classes.has('gtp-tab-chip--readonly'));
  assert.strictEqual(other.attributes['aria-haspopup'], undefined);
  assert.strictEqual(byClass(other, 'gtp-tab-chip-caret'), null);
});

test('the chip warns with a countdown only while Keep open is off', () => {
  const warn = api.buildChip({ claude: true, model: 'claude-opus-5-5', remaining: 165 });
  assert.ok(warn.classes.has('gtp-tab-chip--warn'));
  assert.strictEqual(byClass(warn, 'gtp-tab-chip-countdown').textContent, 'Suspends in 2:45');
  assert.ok(byClass(warn, 'gtp-tab-chip-dot'));

  const kept = api.buildChip({
    claude: true,
    model: 'claude-opus-5-5',
    remaining: 165,
    keepOpen: true,
  });
  assert.strictEqual(byClass(kept, 'gtp-tab-chip-countdown'), null);
});

test('menu items are radios with the current model checked', () => {
  const { menu } = api.buildMenu(menuOpts());
  const collect = (node, out) => {
    if (node.classes.has('gtp-chip-model')) out.push(node);
    node.children.forEach((c) => collect(c, out));
    return out;
  };
  const items = collect(menu, []);
  assert.strictEqual(items.length, 2);
  items.forEach((i) => assert.strictEqual(i.attributes.role, 'menuitemradio'));
  assert.strictEqual(items[0].attributes['aria-checked'], 'true');
  assert.strictEqual(items[1].attributes['aria-checked'], 'false');
});

test('busy greys the model items and says so', () => {
  const { menu } = api.buildMenu(menuOpts({ busy: true }));
  const items = [];
  const collect = (node) => {
    if (node.classes.has('gtp-chip-model')) items.push(node);
    node.children.forEach(collect);
  };
  collect(menu);
  assert.ok(items.every((i) => i.disabled));
  assert.match(menu.text(), /Agent is working\. Change after this reply\./);
});

test('picking a model closes the menu and reports the choice', () => {
  let picked = null;
  let closed = false;
  const { menu } = api.buildMenu(
    menuOpts({
      close: () => (closed = true),
      onPick: (id) => (picked = id),
    }),
  );
  const first = menu.find((n) => n.classes.has('gtp-chip-model'));
  first.fire('click');
  assert.strictEqual(picked, 'claude-opus-5-5');
  assert.ok(closed);
});

test('the keyboard moves between items with arrows, Home and End, and wraps', () => {
  const { menu } = api.buildMenu(menuOpts());
  const items = [];
  const collect = (node) => {
    if (node.classes.has('gtp-new-menu-item')) items.push(node);
    node.children.forEach(collect);
  };
  collect(menu);
  assert.strictEqual(items.length, 3, 'two models and the Keep open switch');
  const focusedAfter = (key, from) => {
    items.forEach((i) => (i.focused = false));
    doc.activeElement = from;
    menu.fire('keydown', { key });
    return items.findIndex((i) => i.focused);
  };
  assert.strictEqual(focusedAfter('ArrowDown', items[0]), 1);
  assert.strictEqual(focusedAfter('ArrowDown', items[2]), 0, 'wraps to the top');
  assert.strictEqual(focusedAfter('ArrowUp', items[0]), 2, 'wraps to the bottom');
  assert.strictEqual(focusedAfter('End', items[0]), 2);
  assert.strictEqual(focusedAfter('Home', items[2]), 0);
});

test('the Keep open switch reports its state and the sub-line', () => {
  const { menu } = api.buildMenu(menuOpts({ keepOpen: true }));
  const sw = byClass(menu, 'gtp-chip-keep');
  assert.strictEqual(sw.attributes.role, 'switch');
  assert.strictEqual(sw.attributes['aria-checked'], 'true');
  assert.match(menu.text(), /Stays running\. Uses about 550-970 MB while open\./);
});

test('turning Keep open on with 3 kept tabs shows the memory note and reports the toggle', () => {
  let toggled = null;
  const { menu } = api.buildMenu(menuOpts({ keptCount: 3, onKeepOpen: (v) => (toggled = v) }));
  assert.match(menu.text(), /3 tabs kept open, about 1\.6-2\.9 GB/);
  byClass(menu, 'gtp-chip-keep').fire('click');
  assert.strictEqual(toggled, true);
});

test('with 5 kept tabs, turning on asks first and only Keep open confirms', () => {
  let toggled = null;
  const { menu } = api.buildMenu(menuOpts({ keptCount: 5, onKeepOpen: (v) => (toggled = v) }));
  byClass(menu, 'gtp-chip-keep').fire('click');
  assert.strictEqual(toggled, null, 'no change before the user confirms');
  const ask = byClass(menu, 'gtp-chip-ask');
  assert.strictEqual(ask.hidden, false);
  assert.match(
    ask.text(),
    /5 tabs are already kept open, about 2\.7-4\.9 GB\. Keep this one open too\?/,
  );
  byClass(ask, 'gtp-chip-ask-cancel').fire('click');
  assert.strictEqual(ask.hidden, true);
  byClass(menu, 'gtp-chip-keep').fire('click');
  byClass(ask, 'gtp-chip-ask-confirm').fire('click');
  assert.strictEqual(toggled, true);
});

test('turning Keep open off never asks', () => {
  let toggled = null;
  const { menu } = api.buildMenu(
    menuOpts({ keepOpen: true, keptCount: 5, onKeepOpen: (v) => (toggled = v) }),
  );
  byClass(menu, 'gtp-chip-keep').fire('click');
  assert.strictEqual(toggled, false);
});

test('the suspended screen offers Resume and Keep open and resume for Claude', () => {
  let resumed = 0;
  let keptAndResumed = 0;
  const box = api.buildSuspended({
    claude: true,
    onResume: () => resumed++,
    onKeepAndResume: () => keptAndResumed++,
  });
  assert.match(
    box.text(),
    /This tab was suspended to save memory\. A running Claude tab uses about 550-970 MB\. Your conversation is saved\./,
  );
  assert.match(box.text(), /Keeping it open uses 550-970 MB\./);
  const buttons = [];
  const collect = (node) => {
    if (node.tagName === 'button') buttons.push(node);
    node.children.forEach(collect);
  };
  collect(box);
  assert.deepStrictEqual(
    buttons.map((b) => b.textContent),
    ['Resume', 'Keep open and resume'],
  );
  buttons[0].fire('click');
  buttons[1].fire('click');
  assert.strictEqual(resumed, 1);
  assert.strictEqual(keptAndResumed, 1);
});

test('a non-Claude suspended screen has Resume only', () => {
  const box = api.buildSuspended({ claude: false, onResume() {}, onKeepAndResume() {} });
  assert.doesNotMatch(box.text(), /Keep open/);
  assert.doesNotMatch(box.text(), /550-970/);
});
