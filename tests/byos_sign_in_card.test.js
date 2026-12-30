'use strict';

const test = require('node:test');
const assert = require('node:assert');
const { load, flush, buttonNamed, planButton } = require('./byos_dom');

async function startSignIn(page) {
  page.add.click();
  planButton(page.doc.body, 'Continue with ChatGPT').click();
  await flush();
}

const FAILED = { ok: false, status: 500, json: async () => ({}) };

test('a failed sign-in offers a solid Try again button right after the message', async () => {
  const page = await load({ signIn: FAILED });
  await startSignIn(page);
  const line = page.rows.querySelector('.byos-fix');
  assert.deepStrictEqual(
    line.children.map((c) => c.textContent),
    ["Sign-in didn't finish.", 'Try again'],
  );
  assert.strictEqual(line.children[1].className, 'btn-primary btn-sm');
  line.children[1].click();
  await flush();
  assert.strictEqual(page.posts.length, 2);
});

test('the sign-in help is one closed disclosure with both error pages explained', async () => {
  for (const signIn of [FAILED, undefined]) {
    const page = await load({ signIn });
    await startSignIn(page);
    const help = page.rows.querySelector('details.byos-help');
    assert.ok(!help.open);
    assert.strictEqual(help.querySelector('summary').textContent, 'Sign-in page showed an error?');
    const terms = help.querySelectorAll('dt').map((n) => n.textContent);
    assert.deepStrictEqual(terms, [
      'A required permission is unavailable',
      '3p_delegated_access_policy_denied',
    ]);
    const [free, blocked] = help.querySelectorAll('dd').map((n) => n.textContent);
    assert.match(free, /Go, Plus, Pro or Business/);
    assert.match(blocked, /global admin.*admin\.openai\.com > Tenant settings > External access/);
    assert.match(blocked, /"Use ChatGPT plan" to Allowed.*request_id/);
    assert.strictEqual(page.rows.querySelector('.llm-card-meta'), null);
  }
});

test('an opened help stays open when the rows are redrawn', async () => {
  const page = await load({ signIn: FAILED });
  await startSignIn(page);
  const help = page.rows.querySelector('details.byos-help');
  help.open = true;
  help.listeners.toggle.forEach((fn) => fn());
  await page.window.byosRefresh();
  assert.strictEqual(page.rows.querySelector('details.byos-help').open, true);
});

test('waiting keeps Cancel quiet', async () => {
  const page = await load();
  await startSignIn(page);
  assert.strictEqual(buttonNamed(page.rows, 'Cancel').className, 'btn-ghost btn-sm');
});

test('an ended sign-in says so and offers a solid Sign in button', async () => {
  const page = await load({
    profiles: [{ id: 'p1', provider: 'chatgpt', state: 'sign_in_required' }],
  });
  const line = page.rows.querySelector('.byos-fix');
  assert.strictEqual(
    line.children[0].textContent,
    'Your ChatGPT sign-in ended. Sign in again to keep using this model.',
  );
  assert.strictEqual(buttonNamed(line, 'Sign in').className, 'btn-primary btn-sm');
  assert.strictEqual(page.rows.querySelector('details.byos-help'), null);
});

const PENDING = { 'byos.firstUseNotice.pending': '1' };
const CHATGPT_PLAN = { id: 'p1', provider: 'chatgpt', state: 'signed_in' };

test('the plan notice waits until the ChatGPT plan is the one in use', async () => {
  const page = await load({ profiles: [CHATGPT_PLAN], storage: { ...PENDING } });
  await page.window.byosRefresh('a1');
  assert.strictEqual(page.rows.querySelector('.byos-notice'), null);
  await page.window.byosRefresh('p1');
  assert.ok(page.rows.querySelector('.byos-notice'));
});
