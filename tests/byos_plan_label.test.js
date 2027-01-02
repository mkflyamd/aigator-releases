'use strict';

const test = require('node:test');
const assert = require('node:assert');
const { load } = require('./byos_dom');

// A narrow composer shows the short text, so each provider needs one (#320).
for (const [provider, long, short] of [
  ['chatgpt', 'Using ChatGPT plan', 'ChatGPT plan'],
  ['copilot', 'Using GitHub Copilot plan', 'Copilot plan'],
]) {
  test(`the ${provider} plan line has a long and a short text`, async () => {
    const page = await load({ profiles: [{ id: 'p1', provider, state: 'ready', models: [] }] });
    for (const id of [
      'model-plan-label',
      'model-plan-text',
      'model-plan-text-short',
      'model-plan-usage',
    ]) {
      const node = page.doc.createElement('span');
      node.id = id;
      page.doc.body.append(node);
    }
    await page.window.byosRefresh('p1');
    assert.strictEqual(page.doc.getElementById('model-plan-text').textContent, long);
    assert.strictEqual(page.doc.getElementById('model-plan-text-short').textContent, short);
  });
}
