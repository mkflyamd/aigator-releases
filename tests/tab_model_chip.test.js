// The ribbon, its model menu and the suspended screen, built by the real module in a vm context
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
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.focused = false;
    this.scrolledTo = 0;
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
    const e = { preventDefault() {}, ...event };
    if (this.listeners[type]) this.listeners[type](e);
  }
  focus() {
    this.focused = true;
  }
  scrollIntoView() {
    this.scrolledTo += 1;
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
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    this.children.forEach((c) => c.findAll(pred, out));
    return out;
  }
}

const doc = { createElement: (tag) => new FakeElement(tag) };
const win = {};
vm.runInNewContext(source, { window: win, document: doc });
const api = win.tabModelChip;
const has = (n, cls) => n.classList.contains(cls);
const byClass = (node, cls) => node.find((n) => has(n, cls));
const allByClass = (node, cls) => node.findAll((n) => has(n, cls));

const ribbonOpts = (over = {}) => ({
  model: 'claude-opus-5-5',
  source: '',
  keepOpen: false,
  keepFailed: false,
  keptCount: 0,
  remaining: null,
  loading: false,
  failed: false,
  onOpenMenu() {},
  onKeepOpen() {},
  ...over,
});

const menuOpts = (over = {}) => ({
  models: [
    { id: 'claude-opus-5-5', label: 'Opus 5.5' },
    { id: 'claude-sonnet-5', label: 'Sonnet 5' },
    { id: 'DeepSeek-V4.1-Flash' },
  ],
  model: 'claude-opus-5-5',
  busy: false,
  pinned: false,
  close() {},
  onPick() {},
  ...over,
});

const rowsOf = (menu) => allByClass(menu, 'gtp-chip-model');
const visibleRows = (menu) => rowsOf(menu).filter((r) => !r.hidden);

test('labels read as the ribbon and menu show them', () => {
  assert.strictEqual(api.modelLabel('claude-opus-5-5'), 'Opus 5.5');
  assert.strictEqual(api.modelLabel('claude-sonnet-5'), 'Sonnet 5');
  assert.strictEqual(api.modelLabel('DeepSeek-V4.1-Flash'), 'DeepSeek-V4.1-Flash');
  assert.strictEqual(api.shortModelName('claude-opus-5-5'), 'Opus');
  assert.strictEqual(api.shortModelName('DeepSeek-V4.1-Flash'), 'DeepSeek-V4.1-Flash');
});

test('the model button reads "Model <name>" with the reason in its tooltip', () => {
  assert.deepStrictEqual(
    { ...api.modelText({ model: 'claude-opus-5-5' }) },
    { lead: 'Model', full: 'Opus 5.5', short: 'Opus' },
  );
  assert.strictEqual(api.modelText({ loading: true }).full, 'Changing model...');
  const failed = api.modelText({ failed: true });
  assert.strictEqual(failed.full, "Couldn't change model. Try again.");
  assert.ok(failed.failed);
  assert.match(api.modelTitle({ source: 'saved', model: 'x' }), /last \/model choice/);
  assert.match(api.modelTitle({ source: 'pinned', model: 'x' }), /ANTHROPIC_MODEL/);
  assert.strictEqual(api.modelTitle({ model: 'x' }), 'Model for this tab: x');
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

test('memory figures round half up and the notes use the 3 and 5 kept-tab thresholds', () => {
  assert.strictEqual(api.memoryRange(3), '1.7-2.9 GB');
  assert.strictEqual(api.memoryRange(5), '2.8-4.9 GB');
  assert.doesNotMatch(api.keepTipText(2), /kept open/);
  assert.match(api.keepTipText(2), /550-970 MB/);
  assert.match(api.keepTipText(3), /3 tabs are kept open, using about 1\.7-2\.9 GB\./);
  assert.strictEqual(
    api.keepAskText(5),
    '5 tabs are already kept open, using about 2.8-4.9 GB. Keep this one open too?',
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

test('the ribbon is a labelled group with a listbox dropdown and a Keep open switch', () => {
  const r = api.buildRibbon(ribbonOpts());
  assert.strictEqual(r.el.attributes.role, 'group');
  assert.strictEqual(r.modelBtn.tagName, 'button');
  assert.strictEqual(r.modelBtn.attributes['aria-haspopup'], 'listbox');
  assert.strictEqual(r.modelBtn.attributes['aria-expanded'], 'false');
  r.setExpanded(true);
  assert.strictEqual(r.modelBtn.attributes['aria-expanded'], 'true');
  assert.strictEqual(byClass(r.el, 'gtp-ribbon-lead').textContent, 'Model');
  assert.strictEqual(byClass(r.el, 'gtp-ribbon-name-full').textContent, 'Opus 5.5');
  assert.strictEqual(byClass(r.el, 'gtp-ribbon-name-short').textContent, 'Opus');
  assert.strictEqual(r.keepInput.attributes.role, 'switch');
  assert.match(r.keepInput.attributes['aria-describedby'], /^gtp-ribbon-tip-/);
  assert.match(r.el.text(), /Keep open/);
});

test('an unmanaged agent gets a hint ribbon instead of the model dropdown', () => {
  const r = api.buildRibbon({ signinHint: 'Own sign-in — use /connect in this tab' });
  assert.strictEqual(r.el.attributes.role, 'status');
  assert.strictEqual(r.modelBtn, undefined);
  const note = byClass(r.el, 'gtp-ribbon-note');
  assert.match(note.text(), /\/connect/);
  r.update({ signinHint: 'Own sign-in — run `crush login` in this tab' });
  assert.match(note.text(), /crush login/);
});

test('clicking the model button opens the menu', () => {
  let opened = 0;
  const r = api.buildRibbon(ribbonOpts({ onOpenMenu: () => opened++ }));
  r.modelBtn.fire('click');
  assert.strictEqual(opened, 1);
});

test('the ribbon warns with a countdown only while Keep open is off', () => {
  const r = api.buildRibbon(ribbonOpts({ remaining: 165 }));
  const note = byClass(r.el, 'gtp-ribbon-note');
  const dot = byClass(r.el, 'gtp-ribbon-dot');
  assert.strictEqual(note.textContent, 'Suspends in 2:45');
  assert.ok(has(note, 'gtp-ribbon-note--warn'));
  assert.strictEqual(dot.hidden, false);

  r.update(ribbonOpts({ remaining: 165, keepOpen: true }));
  assert.strictEqual(note.textContent, '');
  assert.strictEqual(dot.hidden, true);
  assert.strictEqual(r.keepInput.checked, true);

  r.update(ribbonOpts({ remaining: 900 }));
  assert.strictEqual(note.textContent, '');
  assert.strictEqual(dot.hidden, true);
});

test('update changes the ribbon in place so a focused control keeps focus', () => {
  const r = api.buildRibbon(ribbonOpts());
  const before = [r.modelBtn, r.keepInput, byClass(r.el, 'gtp-ribbon-name-full')];
  r.modelBtn.focus();
  r.update(ribbonOpts({ model: 'claude-sonnet-5', remaining: 100 }));
  assert.strictEqual(byClass(r.el, 'gtp-ribbon-name-full').textContent, 'Sonnet 5');
  assert.strictEqual(r.el.children[0], before[0]);
  assert.strictEqual(
    r.el.find((n) => n === before[1]),
    before[1],
  );
  assert.strictEqual(r.modelBtn.focused, true);
});

test('model failure and Keep open failure show their own wording', () => {
  const r = api.buildRibbon(ribbonOpts({ failed: true }));
  assert.strictEqual(
    byClass(r.el, 'gtp-ribbon-name-full').textContent,
    api.modelText({ failed: true }).full,
  );
  assert.ok(has(r.modelBtn, 'gtp-ribbon-model--failed'));

  r.update(ribbonOpts({ keepFailed: true, remaining: 100 }));
  const note = byClass(r.el, 'gtp-ribbon-note');
  assert.strictEqual(note.textContent, "Couldn't change Keep open. Try again.");
  assert.ok(has(note, 'gtp-ribbon-note--fail'));
  assert.strictEqual(byClass(r.el, 'gtp-ribbon-dot').hidden, true);
});

test('a screen reader hears the countdown at 3 minutes and at 30 seconds, not every second', () => {
  const r = api.buildRibbon(ribbonOpts());
  const live = r.el.find((n) => n.attributes['aria-live'] === 'polite');
  const heard = [];
  const spoken = () => live.textContent;
  [200, 179, 178, 177, 31, 30, 29, 28].forEach((s) => {
    const before = spoken();
    r.update(ribbonOpts({ remaining: s }));
    if (spoken() !== before) heard.push(spoken());
  });
  assert.deepStrictEqual(heard, ['Suspends in 2:59', 'Suspends in 0:30']);
  r.update(ribbonOpts({ remaining: 900 }));
  assert.strictEqual(spoken(), '');
});

test('turning Keep open on with 3 kept tabs reports the toggle and shows the tip', () => {
  let toggled = null;
  const r = api.buildRibbon(ribbonOpts({ keptCount: 3, onKeepOpen: (v) => (toggled = v) }));
  const tip = r.el.find((n) => n.id === r.keepInput.attributes['aria-describedby']);
  assert.match(tip.textContent, /3 tabs are kept open, using about 1\.7-2\.9 GB\./);
  r.keepInput.checked = true;
  r.keepInput.fire('change');
  assert.strictEqual(toggled, true);
  assert.strictEqual(byClass(r.el, 'gtp-chip-ask').hidden, true);
});

test('with 5 kept tabs, turning on asks first and only Keep open confirms', () => {
  let toggled = null;
  const r = api.buildRibbon(ribbonOpts({ keptCount: 5, onKeepOpen: (v) => (toggled = v) }));
  const ask = byClass(r.el, 'gtp-chip-ask');
  assert.strictEqual(ask.hidden, true);
  assert.strictEqual(ask.attributes.role, 'dialog');

  r.keepInput.checked = true;
  r.keepInput.fire('change');
  assert.strictEqual(toggled, null, 'no change before the user confirms');
  assert.strictEqual(r.keepInput.checked, false, 'the switch stays off until confirmed');
  assert.strictEqual(ask.hidden, false);
  assert.strictEqual(byClass(ask, 'gtp-chip-ask-cancel').focused, true, 'focus starts on Cancel');
  assert.match(
    ask.text(),
    /5 tabs are already kept open, using about 2\.8-4\.9 GB\. Keep this one open too\?/,
  );

  r.keepInput.focused = false;
  byClass(ask, 'gtp-chip-ask-cancel').fire('click');
  assert.strictEqual(ask.hidden, true);
  assert.strictEqual(r.keepInput.focused, true, 'Cancel returns focus to the switch');
  assert.strictEqual(toggled, null);

  r.keepInput.checked = true;
  r.keepInput.fire('change');
  byClass(ask, 'gtp-chip-ask-confirm').fire('click');
  assert.strictEqual(toggled, true);
  assert.strictEqual(ask.hidden, true);
});

test('Esc on the confirmation cancels it', () => {
  const r = api.buildRibbon(ribbonOpts({ keptCount: 5 }));
  const ask = byClass(r.el, 'gtp-chip-ask');
  r.keepInput.checked = true;
  r.keepInput.fire('change');
  let stopped = false;
  ask.fire('keydown', { key: 'Escape', stopPropagation: () => (stopped = true) });
  assert.strictEqual(ask.hidden, true);
  assert.ok(stopped, 'Esc does not reach the menu or the terminal');
});

test('turning Keep open off never asks', () => {
  let toggled = null;
  const r = api.buildRibbon(
    ribbonOpts({ keepOpen: true, keptCount: 5, onKeepOpen: (v) => (toggled = v) }),
  );
  r.keepInput.checked = false;
  r.keepInput.fire('change');
  assert.strictEqual(toggled, false);
  assert.strictEqual(byClass(r.el, 'gtp-chip-ask').hidden, true);
});

test('the menu is a search combobox over a listbox of options', () => {
  const { menu, search } = api.buildMenu(menuOpts());
  const list = byClass(menu, 'gtp-chip-list');
  assert.ok(has(list, 'pin-popover-list'), 'reuses the thin scrollbar list');
  assert.strictEqual(list.attributes.role, 'listbox');
  assert.strictEqual(search.attributes.role, 'combobox');
  assert.strictEqual(search.attributes['aria-controls'], list.id);
  const rows = rowsOf(menu);
  assert.strictEqual(rows.length, 3);
  rows.forEach((r) => assert.strictEqual(r.attributes.role, 'option'));
  assert.deepStrictEqual(
    rows.map((r) => r.attributes['aria-selected']),
    ['true', 'false', 'false'],
  );
  assert.strictEqual(search.attributes['aria-activedescendant'], rows[0].id);
  assert.ok(has(rows[0], 'gtp-chip-model--active'));
});

test('typing filters the options by name and by id', () => {
  const { menu, search } = api.buildMenu(menuOpts());
  const names = () => visibleRows(menu).map((r) => r.title);
  search.value = 'sonnet';
  search.fire('input');
  assert.deepStrictEqual(names(), ['claude-sonnet-5']);
  search.value = 'opus 5.5';
  search.fire('input');
  assert.deepStrictEqual(names(), ['claude-opus-5-5'], 'matches the shown name');
  search.value = 'claude-opus';
  search.fire('input');
  assert.deepStrictEqual(names(), ['claude-opus-5-5'], 'matches the id');
  search.value = 'deepseek';
  search.fire('input');
  assert.deepStrictEqual(names(), ['DeepSeek-V4.1-Flash']);
  assert.strictEqual(search.attributes['aria-activedescendant'], visibleRows(menu)[0].id);

  search.value = 'nothing like this';
  search.fire('input');
  assert.strictEqual(visibleRows(menu).length, 0);
  assert.strictEqual(byClass(menu, 'gtp-chip-empty').hidden, false);
  assert.strictEqual(search.attributes['aria-activedescendant'], '');

  search.value = '';
  search.fire('input');
  assert.strictEqual(visibleRows(menu).length, 3);
  assert.strictEqual(byClass(menu, 'gtp-chip-empty').hidden, true);
});

test('the tick marks the active model even when settings and the profile spell its id differently', () => {
  const models = [{ id: 'Claude-Sonnet-5.5' }, { id: 'Claude-Haiku-5.5' }];
  const ticked = (model) => {
    const { menu } = api.buildMenu(menuOpts({ models, model }));
    return rowsOf(menu)
      .filter((r) => r.attributes['aria-selected'] === 'true')
      .map((r) => r.title);
  };
  assert.deepStrictEqual(ticked('claude-sonnet-5-5'), ['Claude-Sonnet-5.5']);
  assert.deepStrictEqual(ticked('Claude-Haiku-5.5'), ['Claude-Haiku-5.5']);
  assert.deepStrictEqual(ticked('claude-opus-5-5'), []);
  const { menu } = api.buildMenu(menuOpts({ models, model: 'claude-sonnet-5-5' }));
  assert.strictEqual(rowsOf(menu)[0].children[0].textContent, '✓');
  assert.strictEqual(rowsOf(menu)[1].children[0].textContent, '');
});

test('Up and Down move the highlight, wrap, and scroll it into view', () => {
  const { menu, search } = api.buildMenu(menuOpts());
  const rows = rowsOf(menu);
  const key = (k) => {
    let prevented = false;
    menu.fire('keydown', { key: k, target: search, preventDefault: () => (prevented = true) });
    return prevented;
  };
  const active = () => rows.findIndex((r) => has(r, 'gtp-chip-model--active'));
  assert.strictEqual(active(), 0);
  assert.ok(key('ArrowDown'));
  assert.strictEqual(active(), 1);
  assert.strictEqual(search.attributes['aria-activedescendant'], rows[1].id);
  assert.ok(rows[1].scrolledTo > 0, 'the highlighted row scrolls into view');
  key('ArrowDown');
  key('ArrowDown');
  assert.strictEqual(active(), 0, 'wraps to the top');
  key('ArrowUp');
  assert.strictEqual(active(), 2, 'wraps to the bottom');
});

test('arrows only walk the rows the search left visible', () => {
  const { menu, search } = api.buildMenu(menuOpts());
  search.value = 'claude';
  search.fire('input');
  const rows = visibleRows(menu);
  assert.strictEqual(rows.length, 2);
  menu.fire('keydown', { key: 'ArrowDown', target: search });
  assert.ok(has(rows[1], 'gtp-chip-model--active'));
  menu.fire('keydown', { key: 'ArrowDown', target: search });
  assert.ok(has(rows[0], 'gtp-chip-model--active'));
});

test('Enter picks the highlighted model and closes the menu', () => {
  let picked = null;
  let closed = 0;
  const { menu, search } = api.buildMenu(
    menuOpts({ close: () => closed++, onPick: (id) => (picked = id) }),
  );
  menu.fire('keydown', { key: 'ArrowDown', target: search });
  menu.fire('keydown', { key: 'Enter', target: search });
  assert.strictEqual(picked, 'claude-sonnet-5');
  assert.strictEqual(closed, 1);
});

test('Enter with no match picks nothing, and clicking a row picks it', () => {
  let picked = null;
  const { menu, search } = api.buildMenu(menuOpts({ onPick: (id) => (picked = id) }));
  search.value = 'zzz';
  search.fire('input');
  menu.fire('keydown', { key: 'Enter', target: search });
  assert.strictEqual(picked, null);
  rowsOf(menu)[2].fire('click');
  assert.strictEqual(picked, 'DeepSeek-V4.1-Flash');
});

test('typing from a row sends focus to the search box, and Home and End stay caret keys', () => {
  const { menu, search } = api.buildMenu(menuOpts());
  const row = rowsOf(menu)[0];
  menu.fire('keydown', { key: 'o', target: row });
  assert.strictEqual(search.focused, true);

  search.focused = false;
  let prevented = false;
  ['Home', 'End'].forEach((k) =>
    menu.fire('keydown', { key: k, target: search, preventDefault: () => (prevented = true) }),
  );
  assert.strictEqual(prevented, false, 'Home and End are left to the search box');
  assert.strictEqual(search.focused, false);

  menu.fire('keydown', { key: 'a', ctrlKey: true, target: row });
  assert.strictEqual(search.focused, false, 'shortcuts are not typing');
});

test('busy greys the options, says so, and picks nothing', () => {
  let picked = null;
  const { menu } = api.buildMenu(menuOpts({ busy: true, onPick: (id) => (picked = id) }));
  const rows = rowsOf(menu);
  rows.forEach((r) => assert.strictEqual(r.attributes['aria-disabled'], 'true'));
  assert.match(menu.text(), /Agent is working\. Change after this reply\./);
  rows[1].fire('click');
  assert.strictEqual(picked, null);
});

test('the suspended screen offers Resume and Keep open and resume for Claude', () => {
  let resumed = 0;
  let keptAndResumed = 0;
  const box = api.buildSuspended({
    claude: true,
    keptCount: () => 2,
    onResume: () => resumed++,
    onKeepAndResume: () => keptAndResumed++,
  });
  assert.match(
    box.text(),
    /This tab was suspended to save memory\. A running Claude tab uses about 550-970 MB\. Your conversation is saved\./,
  );
  assert.match(box.text(), /Keeping it open uses 550-970 MB\./);
  const buttons = box.findAll((n) => n.tagName === 'button');
  assert.deepStrictEqual(
    buttons.slice(0, 2).map((b) => b.textContent),
    ['Resume', 'Keep open and resume'],
  );
  buttons[0].fire('click');
  buttons[1].fire('click');
  assert.strictEqual(resumed, 1);
  assert.strictEqual(keptAndResumed, 1);
});

test('with 5 kept tabs, Keep open and resume asks first', () => {
  let keptAndResumed = 0;
  const box = api.buildSuspended({
    claude: true,
    keptCount: () => 5,
    onResume() {},
    onKeepAndResume: () => keptAndResumed++,
  });
  const keep = byClass(box, 'gtp-suspended-keep');
  const ask = byClass(box, 'gtp-chip-ask');
  keep.fire('click');
  assert.strictEqual(keptAndResumed, 0);
  assert.strictEqual(ask.hidden, false);
  assert.match(ask.text(), /5 tabs are already kept open/);
  byClass(ask, 'gtp-chip-ask-cancel').fire('click');
  assert.strictEqual(ask.hidden, true);
  assert.strictEqual(keep.focused, true);
  keep.fire('click');
  byClass(ask, 'gtp-chip-ask-confirm').fire('click');
  assert.strictEqual(keptAndResumed, 1);
});

test('a non-Claude suspended screen has Resume only', () => {
  const box = api.buildSuspended({ claude: false, onResume() {}, onKeepAndResume() {} });
  assert.doesNotMatch(box.text(), /Keep open/);
  assert.doesNotMatch(box.text(), /550-970/);
});
