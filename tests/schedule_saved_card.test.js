// The schedule approval card is removed on Allow. A small card in the same chat says what was saved
// and opens it in the builder.

const assert = require('assert');
const { test } = require('node:test');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function load(names, sandbox) {
  const code = names.map((name) => {
    const match = app.match(
      new RegExp('\\n(?:async )?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
    );
    assert(match, name + ' not found');
    return match[0];
  });
  return vm.runInNewContext(code.join('\n') + '\n({' + names.join(',') + '});', sandbox);
}

const element = (tag) => ({
  tag,
  className: '',
  textContent: '',
  dataset: {},
  children: [],
  listeners: {},
  append(...nodes) {
    this.children.push(...nodes);
  },
  addEventListener(name, fn) {
    this.listeners[name] = fn;
  },
});

const flat = (node) => (typeof node === 'string' ? [node] : [node, ...node.children.flatMap(flat)]);
const textOf = (node) =>
  flat(node)
    .map((n) => (typeof n === 'string' ? n : n.textContent))
    .join('');

const SAVED = {
  draft_id: 'schedule:job 1',
  job_id: 'job 1',
  name: 'Unread <b>check</b>',
  when: 'Every day at 8:00',
};

function harness() {
  const messages = element('div');
  messages.appendChild = (c) => messages.append(c);
  const opened = [];
  const shown = () => messages.children.map((c) => `[data-draft-id="${c.dataset.draftId}"]`);
  const { _renderDraftItems } = load(['_renderDraftItems', '_showScheduleSaved'], {
    document: {
      createElement: element,
      getElementById: (id) => (id === 'messages' ? messages : null),
      querySelector: (selector) => (shown().includes(selector) ? {} : null),
    },
    _openWorkflowBuilder: (q) => opened.push(q),
    _injectDraftApprovalCard: () => assert.fail('a saved schedule is not an approval'),
  });
  const render = () => _renderDraftItems('t1', [{ draft: 'schedule-saved', data: SAVED }], false);
  return { render, messages, opened };
}

test('the saved card names the schedule and its time', () => {
  const h = harness();
  h.render();
  const [card] = h.messages.children;
  assert.strictEqual(card.className, 'system-card');
  assert.strictEqual(
    textOf(card),
    '✓ Scheduled: Unread <b>check</b>Every day at 8:00 · Edit in builder',
  );
});

test('Edit in builder is a button that opens that job', () => {
  const h = harness();
  h.render();
  const button = flat(h.messages.children[0]).find((n) => n.tag === 'button');
  assert.strictEqual(button.type, 'button');
  button.listeners.click();
  assert.deepStrictEqual(h.opened, ['?job_id=job%201']);
});

test('drawing the tab again does not repeat the card', () => {
  const h = harness();
  h.render();
  h.render();
  assert.strictEqual(h.messages.children.length, 1);
});

test('the stream event is kept with the tab that asked', () => {
  assert.match(
    app,
    /msg\.schedule_saved\) \{\s*_routeDraftToTab\(requestTabId, 'schedule-saved', msg\.schedule_saved\);/,
  );
});

test('only a schedule card without a diagram says where to see one', () => {
  const { _confirmHint } = load(['_confirmHint'], { document: { createElement: element } });
  const hint = _confirmHint('schedule_task', undefined);
  assert.strictEqual(hint.className, 'confirm-card-hint');
  assert.strictEqual(
    hint.textContent,
    'After you allow it, you can see it as a diagram in the builder.',
  );
  assert.strictEqual(_confirmHint('schedule_task', 'flowchart TD'), null);
  assert.strictEqual(_confirmHint('update_schedule', undefined), null);
  assert.strictEqual(_confirmHint(undefined, undefined), null);
  assert.match(app, /outline,\s+category,\s+card: scopeOpts/);
});
