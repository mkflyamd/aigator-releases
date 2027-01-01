// A background run ends Done, Failed, Needs you or Cancelled. No screen treats Needs you or Failed
// as success or drops it.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '..', 'web', 'static', name), 'utf8');
const pull = (source, names) =>
  names
    .map((name) => {
      const match = source.match(
        new RegExp('\\n(?:async )?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
      );
      assert(match, name + ' not found');
      return match[0];
    })
    .join('\n');

const paneSource = pull(read('agents-pane.js'), [
  '_apStatusTasks',
  '_apRunLine',
  '_renderStatus',
  '_apNeedsApproval',
  '_apApprovalTotal',
  '_apBadgeCounts',
]);
const appSource = pull(read('app.js'), [
  '_taskDoneTitle',
  '_taskDoneIcon',
  '_showSystemCard',
  '_openTaskResult',
]);

class El {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this.className = '';
    this.style = {};
    this._text = '';
    this.classList = {
      add: (c) => (this.className += ' ' + c),
      toggle: () => {},
    };
  }
  get textContent() {
    return this._text;
  }
  set textContent(value) {
    this._text = value;
    if (value === '') this.children = [];
  }
  appendChild(c) {
    c.parent = this;
    this.children.push(c);
    return c;
  }
  append(...cs) {
    cs.forEach((c) => (c.parent = this));
    this.children.push(...cs);
  }
  remove() {
    this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  addEventListener(name, fn) {
    this.listeners[name] = fn;
  }
  setAttribute() {}
  querySelectorAll() {
    return [];
  }
  find(pred, out = []) {
    this.children.forEach((c) => {
      if (pred(c)) out.push(c);
      c.find(pred, out);
    });
    return out;
  }
  texts() {
    return this.find((c) => c.textContent).map((c) => c.textContent);
  }
}

function pane(tasks) {
  const list = new El('div');
  const context = {
    document: {
      createElement: (tag) => new El(tag),
      getElementById: (id) => (id === 'ap-status-list' ? list : new El('span')),
    },
    _truncate: (s) => s,
    _fmtTokens: () => '10',
    _fmtDate: () => 'Dec 31',
    _timeAgo: () => 'now',
  };
  vm.createContext(context);
  vm.runInContext(paneSource, context);
  context._renderStatus(tasks);
  return { list, context };
}

const task = (status, extra = {}) => ({
  task_id: status,
  prompt: status + ' job',
  status,
  ...extra,
});

// Needs you is listed with its reason, can be opened and deleted, and is not cleared.
{
  const { list } = pane([task('needs_you', { reason: 'which market?' })]);
  const [card] = list.find((c) => c.className.startsWith('ap-card '));
  assert(card && card.className.includes('ap-card-attention'), 'needs_you card is not flagged');
  const texts = list.texts();
  assert(texts.includes('Needs you'), 'no "Needs you" label');
  assert(texts.includes('which market?'), 'reason not shown');
  assert(texts.includes('View in this chat') && texts.includes('Delete'), 'cannot open or delete');
  assert(!texts.includes('Clear completed'), 'Clear completed offered for a task that needs you');
  assert(texts.includes('⚠️ needs_you job'), 'no warning icon on the card');
}

// A waiting approval is already named by the label, so its reason is not repeated.
{
  const reason = 'An action is waiting for your approval.';
  const { list } = pane([task('needs_you', { reason, pending_approvals: 1 })]);
  assert(!list.texts().includes(reason), 'approval reason repeated under the label');
}

// Failed shows its reason.
{
  const { list } = pane([task('failed', { reason: 'The AI model returned an error.' })]);
  assert(list.texts().includes('The AI model returned an error.'), 'failed reason not shown');
  assert(list.texts().includes('❌ failed job'), 'no failure icon on the card');
}

// Needs you sorts with what waits on the user and is never cut off.
{
  const { context } = pane([]);
  const many = Array.from({ length: 40 }, (_, i) => task('done', { task_id: 'd' + i }));
  const shown = context._apStatusTasks([...many, task('needs_you'), task('cancelled')]);
  assert.strictEqual(shown[0].status, 'needs_you');
  assert(!shown.some((t) => t.status === 'cancelled'));
}

// The badge and the approval count include it.
{
  const { context } = pane([]);
  const counts = context._apBadgeCounts([task('needs_you'), task('failed')]);
  assert.deepStrictEqual([counts.needsYou, counts.failed, counts.done], [1, 1, 0]);
  assert.strictEqual(context._apNeedsApproval(task('needs_you', { pending_approvals: 1 })), true);
}

// A job's last run says how it ended.
{
  const { context } = pane([]);
  const line = (status) => context._apRunLine({ status, completed_at: 'x' });
  assert.strictEqual(line('done'), '✅ Dec 31 · 10 tokens');
  assert.strictEqual(line('needs_you'), '⚠️ Needs you · Dec 31 · 10 tokens');
  assert.strictEqual(line('failed'), '❌ Failed · Dec 31 · 10 tokens');
  assert.strictEqual(line('cancelled'), '⚠️ Cancelled · Dec 31 · 10 tokens');
}

function app({ response } = {}) {
  const messages = new El('div');
  const timers = [];
  const toasts = [];
  const context = {
    document: {
      createElement: (tag) => new El(tag),
      getElementById: () => messages,
      contains: () => true,
    },
    setTimeout: (fn) => timers.push(fn),
    fetch: async () => response,
    console,
    _cleanSubtitleText: (s) => s,
    _showConnectivityToast: (text) => toasts.push(text),
  };
  vm.createContext(context);
  vm.runInContext(appSource, context);
  return { messages, timers, toasts, context };
}

// Each ending has its own notification title.
{
  const { context } = app();
  const titles = (name) =>
    ['done', 'failed', 'needs_you', 'cancelled'].map((s) => context._taskDoneTitle(name, s));
  assert.deepStrictEqual(Array.from(titles('Brief')), [
    'Brief completed',
    'Brief failed',
    'Brief needs you',
    'Brief cancelled',
  ]);
  assert.deepStrictEqual(Array.from(titles(undefined)), [
    'Background task complete',
    'Task failed',
    'Task needs you',
    'Task cancelled',
  ]);
}

// The chat notice uses the same icon as the card and the run line.
{
  const { context } = app();
  assert.deepStrictEqual(
    ['done', 'failed', 'needs_you', 'cancelled'].map((s) => context._taskDoneIcon(s)),
    ['✅', '❌', '⚠️', '⚠️'],
  );
  assert(read('app.js').includes('icon: _taskDoneIcon(msg.status),'));
}

// Needs you and Failed cards can be opened and stay until handled; a done card goes by itself.
for (const [status, stays] of [
  ['needs_you', true],
  ['failed', true],
  ['done', false],
]) {
  const { context, messages, timers } = app();
  context._showSystemCard({ taskId: 't', status, title: status });
  assert(messages.texts().includes('Open in this tab'), status + ' cannot be opened');
  assert.strictEqual(timers.length, stays ? 0 : 1, status + ' auto-removal');
  if (status === 'needs_you') {
    assert(messages.children[0].className.includes('system-card-needs-you'));
  }
}

// A card that stays can also be put away without opening it.
for (const status of ['needs_you', 'failed']) {
  const { context, messages } = app();
  context._showSystemCard({ taskId: 't', status, title: status });
  const [dismiss] = messages.find((c) => c.textContent === 'Dismiss');
  assert(dismiss, status + ' cannot be dismissed');
  assert(messages.texts().includes('Open in new tab'), status + ' lost its open buttons');
  dismiss.listeners.click();
  assert.strictEqual(messages.children.length, 0, status + ' card still there');
}

{
  const { context, messages } = app();
  context._showSystemCard({ taskId: 't', status: 'done', title: 'done' });
  assert(!messages.texts().includes('Dismiss'), 'a done card goes by itself');
}

// A result that is gone says so.
(async () => {
  const { context, messages, toasts } = app({
    response: { ok: false, status: 404, json: async () => ({}) },
  });
  await context._openTaskResult('gone', false);
  assert.deepStrictEqual(toasts, ["This run's result is no longer saved."]);
  assert.strictEqual(messages.children.length, 0);
  console.log('task_run_status: ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
