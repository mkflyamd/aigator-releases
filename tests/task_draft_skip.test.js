// A draft left by a background run can be skipped from its card, so it stops waiting on the user.
// The real helpers are cut out of app.js and run against a stub DOM.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

function cut(name) {
  const match = source.match(
    new RegExp('(?:async )?function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}'),
  );
  assert(match, name + ' found in app.js');
  return match[0];
}

function button(text) {
  return {
    textContent: text,
    disabled: false,
    removed: false,
    listeners: {},
    addEventListener(type, fn) {
      this.listeners[type] = fn;
    },
    remove() {
      this.removed = true;
    },
  };
}

function wire(response) {
  const skip = button('Skip');
  const approve = button('Send');
  const refine = { textContent: '' };
  const byClass = { '.gcc-skip-btn': skip, '.gcc-approve-btn': approve, '.gcc-refine': refine };
  const card = { querySelector: (s) => byClass[s] || null };
  const calls = { fetch: [], removed: [], refreshed: 0, toasts: [] };
  const sandbox = {
    window: { __CSRF_TOKEN__: 'aigator-fake-api-key' },
    fetch: async (url, opts) => {
      calls.fetch.push({ url, opts });
      return response;
    },
    _removeTabDraft: (tab, id) => calls.removed.push([tab, id]),
    _refreshWaitingApprovals: () => calls.refreshed++,
    _showConnectivityToast: (text) => calls.toasts.push(text),
  };
  vm.createContext(sandbox);
  vm.runInContext(cut('_wireDraftSkip') + '\nthis.fn = _wireDraftSkip;', sandbox);
  sandbox.fn(card, 'd1', 'tab1');
  return { skip, approve, refine, calls, click: () => skip.listeners.click() };
}

test('skipping tells the server, closes the card and updates the waiting count', async () => {
  const s = wire({ ok: true, status: 200, json: async () => ({ ok: true }) });
  await s.click();
  assert.strictEqual(s.calls.fetch[0].url, '/api/drafts/d1/skip');
  assert.strictEqual(s.calls.fetch[0].opts.method, 'POST');
  assert.strictEqual(s.calls.fetch[0].opts.headers['X-CSRF-Token'], 'aigator-fake-api-key');
  assert.strictEqual(s.approve.disabled, true);
  assert.strictEqual(s.approve.textContent, 'Skipped');
  assert.strictEqual(s.skip.removed, true);
  assert.strictEqual(s.refine.textContent, 'Nothing was sent.');
  assert.deepStrictEqual(s.calls.removed, [['tab1', 'd1']]);
  assert.strictEqual(s.calls.refreshed, 1);
});

test('a skip the server refuses leaves the card usable and says why', async () => {
  const s = wire({ ok: false, status: 409, json: async () => ({ detail: 'Already being sent.' }) });
  await s.click();
  assert.strictEqual(s.approve.disabled, false);
  assert.strictEqual(s.approve.textContent, 'Send');
  assert.strictEqual(s.skip.disabled, false);
  assert.strictEqual(s.skip.removed, false);
  assert.deepStrictEqual(s.calls.toasts, ['Already being sent.']);
  assert.deepStrictEqual(s.calls.removed, []);
});

test('only a draft from a task result gets the Skip button, and the result view marks it', () => {
  assert(
    /data\.task_draft\s*\?\s*'<button type="button" class="gcc-skip-btn">Skip<\/button>'/.test(
      source,
    ),
  );
  const render = cut('_renderTaskDraft');
  assert(render.includes('d.draft_data.task_draft = true;'));
  assert(render.includes("skipped: 'You skipped this draft. Nothing was sent.'"));
});

test('sending or handing off a draft updates the waiting count', () => {
  const card = cut('_injectDraftApprovalCard');
  assert.strictEqual(card.match(/_closeWaitingDraft\(card, data\)/g).length, 3);
  const done = cut('_closeWaitingDraft');
  assert(done.includes('_refreshWaitingApprovals()'));
});
