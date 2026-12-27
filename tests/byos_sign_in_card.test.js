'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { Node, makeDoc } = require('./fake_dom');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'byos.js'), 'utf8');
const flush = () => new Promise((resolve) => setImmediate(resolve));

Node.prototype.appendChild = function (node) {
  this.append(node);
  return node;
};
Node.prototype.replaceChildren = function (...nodes) {
  this.children = [];
  this.append(...nodes);
};

async function load({ profiles = [], signIn } = {}) {
  const doc = makeDoc();
  const byId = (node, id) =>
    node.id === id ? node : node.children.reduce((found, c) => found || byId(c, id), null);
  doc.getElementById = (id) => byId(doc.body, id);
  const host = (id) => {
    const node = doc.createElement('div');
    node.id = id;
    doc.body.append(node);
    return node;
  };
  const rows = host('byos-model-rows');
  const add = host('llm-add-profile-btn');
  const posts = [];
  const window = { addEventListener() {} };
  vm.runInNewContext(source, {
    document: doc,
    window,
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: () => 0,
    clearTimeout() {},
    fetch: async (url, options) => {
      if (options && options.method === 'POST') {
        posts.push(url);
        return signIn || { ok: true, status: 200, json: async () => ({ attempt_id: 'a1' }) };
      }
      return { ok: true, status: 200, json: async () => ({ profiles }) };
    },
  });
  await window.byosRefresh();
  return { doc, rows, add, posts, window };
}

const buttonNamed = (root, text) => root.querySelectorAll('button').find((b) => b.textContent === text);

async function startSignIn(page) {
  page.add.click();
  buttonNamed(page.doc.body, 'Continue with ChatGPT').click();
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

test('Add a model says ChatGPT sign-in needs a paid plan', async () => {
  const page = await load();
  page.add.click();
  assert.match(page.doc.body.textContent, /Needs a paid ChatGPT plan \(Go, Plus, Pro or Business\)\./);
});
