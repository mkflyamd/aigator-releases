'use strict';

const test = require('node:test');
const assert = require('node:assert');
const { load, flush, buttonNamed, planButton } = require('./byos_dom');

const SUBS = '/api/config/subscriptions';
const SIGN_IN = SUBS + '/copilot/sign-in';
const CODE = { state: 'waiting', url: 'https://github.com/login/device', code: 'ABCD-1234' };
const SIGNED_OUT_STATES = ['sign_in_required', 'signed_out'];

const words = (page) => page.rows.querySelectorAll('.byos-txt').map((n) => n.textContent);

async function choose(page) {
  page.add.click();
  planButton(page.doc.body, 'Continue with GitHub Copilot').click();
  await flush();
}

async function waitingPage(options) {
  const page = await load({ copilot: { state: 'sign_in_required' }, ...options });
  await choose(page);
  page.server.attempt = CODE;
  await page.tick();
  return page;
}

test('choosing Copilot signs in first instead of adding the plan', async () => {
  const page = await load({ copilot: { state: 'sign_in_required' } });
  await choose(page);
  assert.deepStrictEqual(page.posts, [SIGN_IN]);
  assert.strictEqual(buttonNamed(page.rows, 'Getting a code...').disabled, true);
});

test('waiting shows the code, the GitHub address and how to switch accounts', async () => {
  const page = await waitingPage();
  assert.strictEqual(page.rows.querySelector('.device-code-value').textContent, 'ABCD-1234');
  const link = page.rows.querySelector('.device-url');
  assert.deepStrictEqual([link.href, link.target, link.rel], [CODE.url, '_blank', 'noopener']);
  assert.strictEqual(
    page.rows.querySelector('.device-code-hint').textContent,
    "GitHub shows which account you're signed in to. Switch accounts there if it's the wrong one.",
  );
  assert.strictEqual(buttonNamed(page.rows, 'Waiting for GitHub...').disabled, true);
  assert.strictEqual(buttonNamed(page.rows, 'Cancel').className, 'btn-ghost btn-sm');
});

test('approving on GitHub then adds the plan', async () => {
  const page = await waitingPage();
  page.server.attempt = { state: 'signed_in' };
  await page.tick();
  assert.deepStrictEqual(page.posts, [SIGN_IN, SUBS]);
  assert.strictEqual(page.reloads(), 1);
});

test('cancelling stops the sign-in and removes the row', async () => {
  const page = await waitingPage();
  buttonNamed(page.rows, 'Cancel').click();
  await flush();
  assert.deepStrictEqual(page.posts, [SIGN_IN, SIGN_IN + '/a1/cancel']);
  assert.strictEqual(page.rows.children.length, 0);
  page.server.attempt = { state: 'signed_in' };
  await page.tick();
  assert.strictEqual(page.posts.length, 2);
});

test('a sign-in that fails can be tried again', async () => {
  const page = await waitingPage();
  page.server.attempt = { state: 'failed' };
  await page.tick();
  assert.deepStrictEqual(words(page), ["Sign-in didn't finish."]);
  buttonNamed(page.rows, 'Try again').click();
  await flush();
  assert.deepStrictEqual(page.posts, [SIGN_IN, SIGN_IN]);
});

test('a saved plan without a sign-in offers Sign in with GitHub, and no second plan is added', async () => {
  for (const state of SIGNED_OUT_STATES) {
    const page = await load({ profiles: [{ id: 'p1', provider: 'copilot', state }] });
    assert.strictEqual(page.rows.querySelector('.byos-chip').textContent, 'Sign in needed');
    const signIn = buttonNamed(page.rows, 'Sign in with GitHub \u2192');
    assert.strictEqual(signIn.className, 'btn-primary btn-sm');
    signIn.click();
    await flush();
    assert.ok(page.rows.querySelector('.byos-kebab'));
    page.server.attempt = { state: 'signed_in' };
    await page.tick();
    assert.deepStrictEqual(page.posts, [SIGN_IN]);
    assert.strictEqual(page.reloads(), 1);
  }
});

test('a signed in plan names the account and can switch to another', async () => {
  const page = await load({
    profiles: [{ id: 'p1', provider: 'copilot', state: 'ready', email: 'octo-user' }],
  });
  assert.strictEqual(page.rows.querySelector('.llm-card-meta').textContent, 'GitHub Copilot plan');
  assert.deepStrictEqual(words(page), ['Signed in as octo-user']);
  const other = buttonNamed(page.rows, 'Use a different account');
  assert.strictEqual(other.className, 'byos-link');
  other.click();
  await flush();
  assert.deepStrictEqual(page.posts, [SIGN_IN]);
});

test('after installing the helper the sign-in starts', async () => {
  const page = await load({ copilot: { state: 'not_installed', can_install: true } });
  await choose(page);
  buttonNamed(page.rows, 'Install').click();
  await flush();
  page.server.copilot = { state: 'sign_in_required' };
  page.server.install = { state: 'installed' };
  await page.tick();
  assert.deepStrictEqual(page.posts, [SUBS + '/copilot/install', SIGN_IN]);
});

test('a blocked plan says who can fix it, one way per account kind, and can be checked again', async () => {
  const page = await load({ profiles: [{ id: 'p1', provider: 'copilot', state: 'blocked' }] });
  assert.strictEqual(page.rows.querySelector('.byos-chip').textContent, 'Blocked by GitHub');
  const box = page.rows.querySelector('.byos-blocked');
  assert.strictEqual(
    box.querySelector('.byos-lead').textContent,
    'GitHub is blocking Copilot for this account.',
  );
  assert.deepStrictEqual(
    box.querySelectorAll('dt').map((n) => n.textContent),
    ['Your own plan', 'Company account'],
  );
  const link = box.querySelector('a');
  assert.deepStrictEqual(
    [link.textContent, link.href, link.target, link.rel],
    ['github.com/settings/copilot', 'https://github.com/settings/copilot', '_blank', 'noopener'],
  );
  assert.match(
    box.querySelectorAll('dd')[1].textContent,
    /ask a GitHub admin to allow Copilot CLI/i,
  );
  const check = buttonNamed(box, 'Check again');
  assert.strictEqual(check.parent.children.length, 1);
  check.click();
  assert.strictEqual(buttonNamed(page.rows, 'Checking...').className, 'btn-ghost btn-sm');
  await flush();
  assert.deepStrictEqual(page.posts, [SUBS + '/copilot/check']);
});

test('the account line is marked as context, not as the problem', async () => {
  const page = await load({ profiles: [{ id: 'p1', provider: 'copilot', state: 'blocked' }] });
  const account = page.rows.querySelector('.byos-account');
  assert.ok(buttonNamed(account, 'Use a different account'));
});
