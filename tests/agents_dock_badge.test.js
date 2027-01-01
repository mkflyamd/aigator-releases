// The Agents dock badge shows the most urgent state: needs you, then failed, then finished.
// Runs the Agents pane has already shown are not counted again.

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

const pane = read('agents-pane.js');
const source =
  pane.match(/\nconst _AP_SEEN_KEY = [^\n]*/)[0] +
  pull(pane, [
    'openAgentsPane',
    'closeAgentsPane',
    '_apMarkSeen',
    '_apSeenAt',
    '_updateAgentsBadge',
    '_apNeedsApproval',
    '_apApprovalTotal',
    '_apBadgeCounts',
    '_apRefreshBadge',
  ]);

function setup(tasks = []) {
  const classes = new Set(['hidden']);
  const badge = {
    textContent: '',
    title: '',
    attrs: {},
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    classList: {
      add: (c) => classes.add(c),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      contains: (c) => classes.has(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
    },
  };
  const open = new Set();
  const paneEl = {
    classList: {
      add: (c) => open.add(c),
      remove: (c) => open.delete(c),
      contains: (c) => open.has(c),
    },
  };
  const store = {};
  const timers = [];
  const context = {
    document: {
      getElementById: (id) => ({ 'dock-agents-badge': badge, 'agents-pane': paneEl })[id] || null,
    },
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => (store[k] = String(v)),
    },
    setTimeout: (fn) => timers.push(fn),
    setInterval: () => 1,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => fn(),
    fetch: async () => ({ ok: true, json: async () => tasks }),
    _apShowSkeleton: () => {},
    _apRefresh: () => {},
    _apSetSubview: () => {},
    _apRenderAttentionChips: () => {},
    console,
  };
  vm.createContext(context);
  vm.runInContext(
    'let _apRefreshTimer, _apSelectedJobId, _apSchedEditorOpen, _apNewFormOpen;',
    context,
  );
  vm.runInContext(source, context);
  const paint = (counts) => {
    context._updateAgentsBadge(counts);
    const tone = ['is-attention', 'is-failed', 'is-done'].filter((c) => classes.has(c));
    return classes.has('hidden') ? null : [badge.textContent, tone.join(' '), badge.title];
  };
  return { context, badge, classes, paint, timers };
}

// The most urgent state wins, and each state has its own shape, colour and words.
{
  const { paint, badge } = setup();
  const cases = [
    [
      { approvals: 2, needsYou: 1, failed: 1, done: 3 },
      '!',
      'is-attention',
      '2 actions need your approval',
    ],
    [{ approvals: 1 }, '!', 'is-attention', '1 action needs your approval'],
    [{ needsYou: 1, failed: 1, done: 1 }, '!', 'is-attention', '1 task needs you'],
    [{ needsYou: 2 }, '!', 'is-attention', '2 tasks need you'],
    [{ failed: 1 }, '✕', 'is-failed', '1 task failed'],
    [{ failed: 2 }, '✕', 'is-failed', '2 tasks failed'],
    [{ failed: 1, done: 2 }, '✕', 'is-failed', '1 task failed, 2 finished'],
    [{ done: 1 }, '1', 'is-done', '1 task finished'],
    [{ done: 3 }, '3', 'is-done', '3 tasks finished'],
  ];
  for (const [counts, text, tone, title] of cases) {
    assert.deepStrictEqual(Array.from(paint(counts)), [text, tone, title]);
    assert.strictEqual(badge.attrs['aria-label'], title);
  }
  assert.strictEqual(paint({ approvals: 0, needsYou: 0, failed: 0, done: 0 }), null);
  assert.strictEqual(paint(undefined), null);
}

// Only ended runs newer than the last look count. Approvals stay until answered.
{
  const { context } = setup();
  const at = (minute) => `2026-12-31T10:${minute}:00+00:00`;
  const counts = context._apBadgeCounts(
    [
      { status: 'done', completed_at: at('00') },
      { status: 'done', completed_at: at('30') },
      { status: 'failed', completed_at: at('00') },
      { status: 'failed', completed_at: at('30') },
      { status: 'needs_you', completed_at: at('00') },
      { status: 'needs_you', completed_at: at('30') },
      { status: 'needs_you', completed_at: at('00'), pending_approvals: 2 },
      { status: 'needs_you', completed_at: at('30'), pending_approvals: 1 },
      { status: 'running' },
      { status: 'cancelled', completed_at: at('30') },
    ],
    Date.parse(at('15')),
  );
  assert.deepStrictEqual({ ...counts }, { approvals: 3, needsYou: 1, failed: 1, done: 1 });
}

(async () => {
  // Closing the pane means its runs were seen, also after a later refresh.
  const old = { status: 'failed', completed_at: new Date(Date.now() - 60000).toISOString() };
  const tasks = [old];
  const { context, badge, classes, timers } = setup(tasks);
  await context._apRefreshBadge();
  assert.strictEqual(badge.textContent, '✕');

  context.openAgentsPane();
  assert(classes.has('hidden'), 'badge shows while the pane is open');
  await context._apRefreshBadge();
  assert(classes.has('hidden'), 'badge shows while the pane is open');
  context.closeAgentsPane();
  timers.splice(0).forEach((fn) => fn());
  await context._apRefreshBadge();
  assert(classes.has('hidden'), 'an already seen failure came back');

  tasks.push({ status: 'done', completed_at: new Date(Date.now() + 60000).toISOString() });
  await context._apRefreshBadge();
  assert.strictEqual(badge.textContent, '1');
  assert.strictEqual(badge.title, '1 task finished');

  // Red and green have their own fills; green takes black text.
  const css = read('style.css');
  assert(/\.dock-badge\.is-failed \{\s*background: #dc2626;\s*color: #fff;\s*\}/.test(css));
  assert(/\.dock-badge\.is-done \{\s*background: #22c55e;\s*color: #000;\s*\}/.test(css));
  console.log('agents_dock_badge: ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
