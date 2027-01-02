'use strict';

const test = require('node:test');
const assert = require('node:assert');
const { load, flush, planButton } = require('./byos_dom');

// Fake-DOM clicks invoke listeners directly; the kebab/menu handlers call
// event.stopPropagation(), which the helper's { target } event lacks.
const click = (node) => node.listeners.click[0]({ stopPropagation() {} });

// The Copilot setup helper row (shown after "Continue with GitHub Copilot"
// while the CLI is missing) must carry the same ⋮ menu as every other card,
// with a Remove item that dismisses the row (#319).
test('the Copilot setup row has a kebab whose Remove dismisses it', async () => {
  const page = await load({ copilot: { state: 'not_installed' } });
  page.add.click();
  planButton(page.doc.body, 'Continue with GitHub Copilot').click();
  await flush();

  const kebab = page.rows.querySelector('.byos-kebab');
  assert.ok(kebab, 'setup row has a kebab menu button');
  click(kebab);

  const menu = page.doc.body.querySelector('.byos-menu');
  assert.ok(menu, 'kebab opens a menu');
  const remove = Array.from(menu.querySelectorAll('button')).find(
    (b) => b.textContent === 'Remove',
  );
  assert.ok(remove, 'menu offers Remove');
  assert.ok(remove.className.includes('byos-menu-item-danger'), 'Remove is styled as danger');

  click(remove);
  await flush();
  assert.strictEqual(page.rows.querySelector('.byos-kebab'), null, 'setup row is dismissed');
  assert.strictEqual(page.doc.body.querySelector('.byos-menu'), null, 'menu is closed');
});

test('dismissed setup row does not come back on refresh while the CLI is missing', async () => {
  const page = await load({ copilot: { state: 'not_installed' } });
  page.add.click();
  planButton(page.doc.body, 'Continue with GitHub Copilot').click();
  await flush();
  const kebab = page.rows.querySelector('.byos-kebab');
  click(kebab);
  const remove = Array.from(
    page.doc.body.querySelector('.byos-menu').querySelectorAll('button'),
  ).find((b) => b.textContent === 'Remove');
  click(remove);
  await flush();
  await page.window.byosRefresh();
  await flush();
  assert.strictEqual(page.rows.querySelector('.byos-kebab'), null);
});
