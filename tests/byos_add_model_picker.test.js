'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { makeDoc } = require('./fake_dom');
const { load, flush, buttonNamed, planButton } = require('./byos_dom');

const CHATGPT = 'Continue with ChatGPT';
const COPILOT = 'Continue with GitHub Copilot';

async function openPicker(options) {
  const page = await load(options);
  page.add.click();
  page.overlay = () => page.doc.getElementById('byos-overlay');
  return page;
}

const texts = (root, selector) => root.querySelectorAll(selector).map((n) => n.textContent);

test('the API key is the one primary choice and the two plans are whole-row buttons', async () => {
  const page = await openPicker();
  const dialog = page.overlay();
  assert.strictEqual(dialog.querySelector('.byos-primary h3').textContent, 'I have an API key');
  assert.strictEqual(
    dialog.querySelector('.byos-primary p').textContent,
    'Paste a key from OpenAI, Anthropic, Gemini or your gateway. You can add a local model here too.',
  );
  assert.deepStrictEqual(texts(dialog, 'button.btn-primary'), ['Add API key']);
  assert.strictEqual(
    dialog.querySelector('.byos-or').textContent,
    'Or use a plan you already pay for',
  );
  assert.deepStrictEqual(texts(dialog, '.byos-plan b'), [CHATGPT, COPILOT]);
  assert.deepStrictEqual(texts(dialog, '.byos-plan small'), [
    'Needs ChatGPT Go, Plus, Pro or Business.',
    'Uses your GitHub Copilot plan.',
  ]);
  assert.deepStrictEqual(texts(dialog, '.byos-plan .llm-card-icon'), ['GPT', 'GH']);
  assert.strictEqual(
    dialog.querySelector('.byos-note').textContent,
    "Sign-in happens on OpenAI's page or in GitHub's own tool. Gator never sees your password.",
  );
  assert.doesNotMatch(dialog.textContent, /Microsoft|Coming later/);
});

test('the picker opens on Add API key and Tab stays inside it', async () => {
  const page = await openPicker();
  const dialog = page.overlay();
  const add = buttonNamed(dialog, 'Add API key');
  const close = dialog.querySelector('button.byos-x');
  assert.strictEqual(close.getAttribute('aria-label'), 'Close');
  assert.strictEqual(page.doc.activeElement, add);
  const seen = [1, 2, 3, 4].map(() => {
    page.press('Tab');
    return page.doc.activeElement;
  });
  assert.deepStrictEqual(seen, [
    planButton(dialog, CHATGPT),
    planButton(dialog, COPILOT),
    close,
    add,
  ]);
  page.press('Tab', true);
  assert.strictEqual(page.doc.activeElement, close);
});

test('Tab also stays inside the Remove dialog', async () => {
  const page = await load({ profiles: [{ id: 'p1', provider: 'copilot', state: 'ready' }] });
  page.rows.querySelector('button.byos-kebab').listeners.click[0]({ stopPropagation() {} });
  buttonNamed(page.doc.body, 'Remove').listeners.click[0]({ stopPropagation() {} });
  const dialog = page.doc.getElementById('byos-overlay');
  const cancel = buttonNamed(dialog, 'Cancel');
  page.press('Tab', true);
  assert.strictEqual(page.doc.activeElement, buttonNamed(dialog, 'Remove'));
  page.press('Tab');
  assert.strictEqual(page.doc.activeElement, cancel);
});

test('Escape, the close button and the backdrop close the picker and go back to Add a model', async () => {
  const ways = {
    escape: (page) => page.press('Escape'),
    close: (page) => page.overlay().querySelector('button.byos-x').click(),
    backdrop: (page) => page.overlay().click(),
  };
  for (const [name, close] of Object.entries(ways)) {
    const page = await openPicker();
    close(page);
    assert.strictEqual(page.overlay(), null, name);
    assert.strictEqual(page.doc.activeElement, page.add, name);
  }
});

test('Add API key closes the picker and opens the profile form', async () => {
  const page = await openPicker();
  buttonNamed(page.overlay(), 'Add API key').click();
  assert.strictEqual(page.overlay(), null);
  assert.deepStrictEqual(page.forms, ['create']);
});

test('choosing ChatGPT moves focus to the sign-in row', async () => {
  const page = await openPicker({
    profiles: [{ id: 'p1', provider: 'chatgpt', state: 'signed_in' }],
  });
  planButton(page.overlay(), CHATGPT).click();
  assert.strictEqual(page.overlay(), null);
  assert.strictEqual(page.doc.activeElement, buttonNamed(page.rows, 'Cancel'));
});

test('choosing GitHub Copilot moves focus to the setup row', async () => {
  const page = await openPicker({ copilot: { state: 'not_installed', can_install: true } });
  planButton(page.overlay(), COPILOT).click();
  await flush();
  assert.strictEqual(page.doc.activeElement, buttonNamed(page.rows, 'Install'));
});

test('every plan card says which plan it is on its second line', async () => {
  const page = await load({
    profiles: [
      { id: 'p1', provider: 'chatgpt', state: 'signed_in', email: 'name@example.com' },
      { id: 'p2', provider: 'chatgpt', state: 'usage_limit' },
      { id: 'p3', provider: 'copilot', state: 'ready' },
    ],
  });
  assert.deepStrictEqual(texts(page.rows, '.llm-card-meta'), [
    'ChatGPT plan · name@example.com',
    'ChatGPT plan',
    'GitHub Copilot plan',
  ]);
});

test('API model cards use one text code or line icon per connection type', () => {
  const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
  const block = app.match(/const _LLM_PROVIDER_ICONS[\s\S]*?function _llmIconBox[\s\S]*?\r?\n}/)[0];
  const doc = makeDoc();
  doc.createElementNS = (ns, tag) => {
    assert.strictEqual(ns, 'http://www.w3.org/2000/svg');
    return doc.createElement(tag);
  };
  const box = vm.runInNewContext(`${block}; _llmIconBox`, { document: doc });
  for (const [type, code] of [
    ['openai', 'AI'],
    ['anthropic', 'A'],
    ['gemini', 'G'],
    ['mystery', '?'],
  ]) {
    assert.strictEqual(box(type).textContent, code, type);
    assert.strictEqual(box(type).className, 'llm-card-icon');
  }
  const drawings = ['gateway', 'local', 'openai-compatible'].map((type) => {
    const node = box(type);
    assert.strictEqual(node.textContent, '', type);
    const [svg] = node.children;
    assert.strictEqual(svg.tagName, 'svg', type);
    assert.strictEqual(svg.getAttribute('aria-hidden'), 'true', type);
    return svg.children[0].getAttribute('d');
  });
  assert.strictEqual(new Set(drawings).size, 3);
});

test('with no setup row to show, focus goes back to Add a model', async () => {
  const page = await openPicker({ copilot: { state: 'ready' } });
  planButton(page.overlay(), COPILOT).click();
  await flush();
  assert.strictEqual(page.doc.activeElement, page.add);
});
