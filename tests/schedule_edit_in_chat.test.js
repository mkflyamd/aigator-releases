// "Edit in chat" on a schedule opens a chat tab that carries the job id. Nothing is sent until the
// user types, and the server saves only after the approval card.

const assert = require('assert');
const { test } = require('node:test');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '..', 'web', 'static', name), 'utf8');
const app = read('app.js');

function extract(source, name) {
  const match = source.match(
    new RegExp('\\n(?:async )?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
  );
  assert(match, name + ' not found');
  return match[0];
}

function load(source, names, sandbox) {
  const ctx = vm.createContext(sandbox);
  return vm.runInContext(
    names.map((n) => extract(source, n)).join('\n') + '\n({' + names.join(',') + '});',
    ctx,
  );
}

const plain = (value) => JSON.parse(JSON.stringify(value));

class El {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.className = '';
    this.textContent = '';
    this.classList = {
      add: (c) => (this.className += ' ' + c),
      remove: (c) => (this.className = this.className.replace(' ' + c, '')),
    };
  }
  append(...cs) {
    cs.forEach((c) => (c.parent = this));
    this.children.push(...cs);
  }
  appendChild(c) {
    this.append(c);
  }
  prepend(c) {
    c.parent = this;
    this.children.unshift(c);
  }
  remove() {
    this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  querySelectorAll(selector) {
    return this.children.filter((c) => c.className.split(' ').includes(selector.slice(1)));
  }
  addEventListener(name, fn) {
    this.listeners[name] = fn;
  }
  setAttribute(name, value) {
    this.attrs[name] = value;
  }
}

const SCHEDULE = { job_id: 'job-1', name: 'Morning brief' };

test('a schedule tab keeps the job id', () => {
  const { _newTabRecord } = load(app, ['_newTabRecord'], {});
  const tab = plain(
    _newTabRecord('t1', { title: 'Edit: Morning brief', editingSchedule: SCHEDULE }),
  );
  assert.deepStrictEqual(tab.editingSchedule, SCHEDULE);
  assert.strictEqual(
    plain(_newTabRecord('t2', { editingSchedule: { name: 'x' } })).editingSchedule,
    undefined,
  );
});

test('the job id survives a reload', () => {
  const saved = {};
  const { _saveTabs } = load(app, ['_saveTabs'], {
    localStorage: { setItem: (k, v) => (saved[k] = v) },
    TABS_KEY: 'tabs',
    ACTIVE_TAB_KEY: 'active',
    _tabs: [{ id: 't1', title: 'Edit', createdAt: 1, editingSchedule: SCHEDULE }],
    _activeTabId: 't1',
    _syncTabsToServer: () => {},
  });
  _saveTabs();
  assert.deepStrictEqual(JSON.parse(saved.tabs)[0].editingSchedule, SCHEDULE);
});

function chatHarness(tabs, histories = {}, typed = '') {
  const calls = { created: [], switched: [], focused: 0 };
  const input = { textContent: typed, focus: () => calls.focused++ };
  const drafts = {};
  const ctx = {
    _tabs: tabs,
    _activeTabId: 'here',
    localStorage: {
      setItem: (k, v) => (drafts[k] = v),
      removeItem: (k) => delete drafts[k],
    },
    _loadTabHistory: (id) => histories[id] || [],
    createTab: (opts) => calls.created.push(plain(opts)),
    switchTab: (id) => calls.switched.push(id),
    document: { getElementById: (id) => (id === 'chat-input' ? input : null) },
  };
  const { gatorScheduleEditInChat } = load(app, ['gatorScheduleEditInChat'], ctx);
  return { open: gatorScheduleEditInChat, calls, input, drafts };
}

test('Edit in chat opens a chat for that schedule with an empty box and sends nothing', () => {
  const h = chatHarness([]);
  h.open('job-1', 'Morning brief');
  assert.deepStrictEqual(h.calls.created, [
    { title: 'Edit: Morning brief', editingSchedule: SCHEDULE },
  ]);
  assert.strictEqual(h.input.textContent, '');
  assert.strictEqual(h.calls.focused, 1);
});

test('a half-typed message stays with the chat it was typed in', () => {
  const h = chatHarness([], {}, 'half typed');
  h.open('job-1', 'Morning brief');
  assert.strictEqual(h.input.textContent, '');
  assert.deepStrictEqual(h.drafts, { 'tab-draft-here': 'half typed' });
});

test('a second click returns to the unused chat instead of stacking empty ones', () => {
  const tabs = [{ id: 't1', editingSchedule: SCHEDULE }];
  const unused = chatHarness(tabs);
  unused.open('job-1', 'Morning brief');
  assert.deepStrictEqual(unused.calls.switched, ['t1']);
  assert.strictEqual(unused.calls.created.length, 0);

  const used = chatHarness(tabs, { t1: [{ role: 'user', content: 'move it to 9' }] });
  used.open('job-1', 'Morning brief');
  assert.strictEqual(used.calls.created.length, 1);
});

test('only a schedule tab sends editing_schedule with its messages', () => {
  const { _scheduleEditFields } = load(app, ['_scheduleEditFields'], {
    _tabs: [{ id: 't1', editingSchedule: SCHEDULE }, { id: 't2' }],
  });
  assert.deepStrictEqual(plain(_scheduleEditFields('t1')), { editing_schedule: 'job-1' });
  assert.deepStrictEqual(plain(_scheduleEditFields('t2')), {});
  assert.match(app, /\.\.\._scheduleEditFields\(requestContextId\),/);
});

test('the schedule chip follows its tab', () => {
  const row = new El('div');
  row.className = 'chat-chip-row hidden';
  const { _renderScheduleChip } = load(app, ['_renderScheduleChip'], {
    _tabs: [{ id: 't1', editingSchedule: SCHEDULE }, { id: 't2' }],
    document: { createElement: (tag) => new El(tag) },
  });
  _renderScheduleChip('t1', row);
  _renderScheduleChip('t1', row);
  assert.strictEqual(row.children.length, 1);
  assert.strictEqual(row.children[0].textContent, 'Schedule: Morning brief');
  assert(!row.className.includes('hidden'));
  _renderScheduleChip('t2', row);
  assert.strictEqual(row.children.length, 0);
});

test('an empty schedule chat asks what should change', () => {
  const input = { contentEditable: 'true', dataset: {} };
  const run = (activeTab, composerPlaceholder) => {
    const { _updatePlaceholder } = load(app, ['_updatePlaceholder'], {
      _tabs: [{ id: 't1', editingSchedule: SCHEDULE }, { id: 't2' }],
      _activeTabId: activeTab,
      document: { getElementById: (id) => (id === 'chat-input' ? input : null) },
      _composerView: () => ({ placeholder: composerPlaceholder }),
      _commandRunning: () => false,
      _queueCardHold: () => false,
    });
    _updatePlaceholder();
    return input.dataset.placeholder;
  };
  assert.strictEqual(run('t1', ''), 'What should change?');
  assert.strictEqual(run('t2', ''), '');
  assert.strictEqual(run('t1', 'Queue a message'), 'Queue a message');
});

test('a new tab shows its own placeholder', () => {
  assert.match(extract(app, 'createTab'), /_updatePlaceholder\(\)/);
});

test('the Agents pane reloads after a schedule is edited', () => {
  assert.match(app, /msg\.type === 'job_created' \|\| msg\.type === 'job_updated'/);
});

test('"Not now" on the card is a link, not a second button', () => {
  const { _confirmCancelClass } = load(app, ['_confirmCancelClass'], {});
  assert.strictEqual(
    _confirmCancelClass('Not now', false),
    'confirm-card-btn confirm-card-btn-link',
  );
  assert.strictEqual(_confirmCancelClass(undefined, false), 'confirm-card-btn');
  assert.strictEqual(_confirmCancelClass('Deny', true), 'confirm-card-btn confirm-card-btn-ghost');
});

test('the job detail offers Edit in builder and Edit in chat side by side', () => {
  const calls = [];
  const { _apEditRow } = load(read('agents-pane.js'), ['_apEditRow'], {
    document: { createElement: (tag) => new El(tag) },
    _openWorkflowBuilder: (q) => calls.push(['builder', q]),
    gatorScheduleEditInChat: (id, name) => calls.push(['chat', id, name]),
    closeAgentsPane: () => calls.push(['close']),
  });
  const row = _apEditRow(SCHEDULE, (cls, label) =>
    Object.assign(new El('button'), { className: cls, textContent: label }),
  );
  assert.deepStrictEqual(
    row.children.map((b) => b.textContent),
    ['Edit in builder', 'Edit in chat'],
  );
  row.children[1].listeners.click();
  assert.deepStrictEqual(calls, [['close'], ['chat', 'job-1', 'Morning brief']]);
});

test('a scheduled card has no button of its own: opening it offers both kinds of edit', () => {
  const list = new El('div');
  const opened = [];
  const { _renderScheduled } = load(read('agents-pane.js'), ['_renderScheduled'], {
    document: {
      createElement: (tag) => Object.assign(new El(tag), { style: {} }),
      getElementById: (id) => (id === 'ap-scheduled-list' ? list : null),
    },
    _humanSchedule: () => 'Every day at 8:00',
    _fmtDate: (d) => d,
    _openJobDetail: (job) => opened.push(job.job_id),
  });
  _renderScheduled([SCHEDULE]);
  const all = (node) => [node, ...node.children.flatMap(all)];
  assert.deepStrictEqual(
    all(list.children[0]).filter((n) => n.tag === 'button'),
    [],
  );
  list.children[0].listeners.click();
  assert.deepStrictEqual(opened, ['job-1']);
});
