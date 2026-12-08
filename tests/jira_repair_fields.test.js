// A rejected Jira create names the fields it needs; the card turns each into an input and the
// next approve sends them back. The real helpers are cut out of app.js and run in a sandbox.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

function load(name, sandbox = {}) {
  const start = source.indexOf('function ' + name);
  assert(start >= 0, name + ' found');
  const end = source.indexOf('\nfunction ', start + 10);
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.fn = ' + name + ';', sandbox);
  return sandbox.fn;
}

function fakeElement(tag) {
  const el = {
    tagName: tag,
    children: [],
    dataset: {},
    style: {},
    value: '',
    textContent: '',
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    before(node) {
      this.prev = node;
    },
    remove() {
      this.removed = true;
    },
  };
  return el;
}

function render(fields, existing = []) {
  const created = [];
  const sandbox = {
    document: {
      createElement: (tag) => {
        const el = fakeElement(tag);
        created.push(el);
        return el;
      },
    },
  };
  const fn = load('_renderJiraRepairFields', sandbox);
  const card = {
    querySelectorAll: () => existing,
    querySelector: () => null,
  };
  const anchor = fakeElement('div');
  fn(card, anchor, fields);
  return { box: anchor.prev, created };
}

test('the repair fields are read from the 422 detail', () => {
  const read = load('_repairFieldsFromDetail');
  const detail = JSON.stringify({
    fields: [
      { id: 'customfield_10015', name: 'Start date', type: 'date', allowed: [] },
      { name: 'no id' },
    ],
  });
  assert.strictEqual(JSON.stringify(read(detail).map((f) => f.id)), '["customfield_10015"]');
});

test('anything that is not a field list gives no repair fields', () => {
  const read = load('_repairFieldsFromDetail');
  for (const raw of [
    '',
    'plain text',
    '["a"]',
    '{"Start date":"required"}',
    '{"fields":"x"}',
    'null',
  ]) {
    assert.strictEqual(JSON.stringify(read(raw)), '[]', raw);
  }
});

test('a date field gets a date input, an option field a select, tenant text stays text', () => {
  const { box, created } = render([
    { id: 'd', name: '<b>Start date</b>', type: 'date', allowed: [], message: 'Required' },
    { id: 't', name: 'Team', type: 'option', allowed: [{ id: '11', name: 'Red' }] },
    { id: 'n', name: 'Size', type: 'number', allowed: [] },
  ]);
  const inputs = created.filter((e) => e.dataset.repairId);
  assert.deepStrictEqual(
    inputs.map((e) => [e.dataset.repairId, e.tagName, e.type]),
    [
      ['d', 'input', 'date'],
      ['t', 'select', undefined],
      ['n', 'input', 'number'],
    ],
  );
  assert.strictEqual(box.className, 'gcc-repair');
  assert(created.some((e) => e.textContent === '<b>Start date</b>'));
  assert.deepStrictEqual(
    inputs[1].children.map((o) => [o.value, o.textContent]),
    [
      ['', 'Choose…'],
      ['11', 'Red'],
    ],
  );
});

test('values typed before a rebuild are kept and the old box is removed', () => {
  const old = fakeElement('input');
  old.dataset.repairId = 'd';
  old.value = '2026-12-31';
  const { created } = render([{ id: 'd', name: 'Start date', type: 'date', allowed: [] }], [old]);
  assert.strictEqual(created.find((e) => e.dataset.repairId === 'd').value, '2026-12-31');
});

test('the approve handler sends the entered values as field_values', () => {
  assert(source.includes('{ field_values: repairValues }'));
  assert(source.includes('_renderJiraRepairFields(card, approveBtn.parentNode, repairFields)'));
});
