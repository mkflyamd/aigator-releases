'use strict';

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { makeDoc } = require('./fake_dom');
const { load, buttonNamed } = require('./byos_dom');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const click = (node) => node.listeners.click[0]({ stopPropagation() {} });

// The API-key card code, lifted out of app.js.
function apiCards(activeId) {
  const source = app.slice(
    app.indexOf('// The server refuses to delete'),
    app.indexOf('async function _saveLlmProfile()'),
  );
  const doc = makeDoc();
  const container = doc.createElement('div');
  doc.getElementById = () => container;
  const calls = [];
  const context = {
    document: doc,
    _LLM_PROVIDER_LABELS: {},
    _llmProfiles: [],
    _llmIconBox: () => doc.createElement('div'),
    activateLlmProfile: (id) => calls.push(['activate', id]),
    editLlmProfile: (id) => calls.push(['edit', id]),
    deleteLlmProfile: (id) => calls.push(['remove', id]),
  };
  vm.runInNewContext(source, context);
  context.renderLlmProfileList(
    [
      { id: 'a', name: 'One', models: ['m'] },
      { id: 'b', name: 'Two', models: ['m'] },
    ],
    activeId,
  );
  return { container, calls, items: context._llmCardMenuItems };
}

const labels = (items) => Array.from(items, (i) => [i.label, !!i.disabled]);

test('every API key card has one menu button and no inline actions', () => {
  const { container } = apiCards('a');
  const buttons = container.querySelectorAll('button');
  assert.deepStrictEqual(
    buttons.map((b) => [b.className, b.textContent]),
    [
      ['byos-kebab', '⋮'],
      ['byos-kebab', '⋮'],
    ],
  );
});

test('an inactive API key card can be set active, edited or removed', () => {
  const { items, calls } = apiCards('a');
  const menu = items('b', false);
  assert.deepStrictEqual(labels(menu), [
    ['Set as active', false],
    ['Edit', false],
    ['Remove', false],
  ]);
  menu.forEach((item) => item.run());
  assert.deepStrictEqual(JSON.parse(JSON.stringify(calls)), [
    ['activate', 'b'],
    ['edit', 'b'],
    ['remove', 'b'],
  ]);
});

test('the active API key card keeps all three entries and greys out the two it cannot do', () => {
  const { items } = apiCards('a');
  assert.deepStrictEqual(labels(items('a', true)), [
    ['Set as active', true],
    ['Edit', false],
    ['Remove', true],
  ]);
});

test('the active plan menu greys out Set as active and ignores a click on it', async () => {
  const page = await load({ profiles: [{ id: 'p1', provider: 'copilot', state: 'ready' }] });
  await page.window.byosRefresh('p1');
  click(page.rows.querySelector('button.byos-kebab'));
  const current = buttonNamed(page.doc.body, 'Set as active');
  assert.strictEqual(current.getAttribute('aria-disabled'), 'true');
  click(current);
  assert.deepStrictEqual(page.posts, []);
  assert.ok(buttonNamed(page.doc.body, 'Remove'));
});

test('a plan that is not ready offers Remove only', async () => {
  const page = await load({
    profiles: [{ id: 'p1', provider: 'copilot', state: 'sign_in_required' }],
  });
  click(page.rows.querySelector('button.byos-kebab'));
  assert.strictEqual(buttonNamed(page.doc.body, 'Set as active'), undefined);
  assert.ok(buttonNamed(page.doc.body, 'Remove'));
});
