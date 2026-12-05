// openThirdPane() must close the Browser pane through its own handler before any third pane or native
// tile opens, otherwise Browser and the tile sit side by side and squeeze the chat.
// The real function is cut out of third-pane.js and run against stubs.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'third-pane.js'), 'utf8')
  .replace(/\r\n/g, '\n');
const start = source.indexOf('function openThirdPane(type) {');
assert(start >= 0, 'openThirdPane found in third-pane.js');
const end = source.indexOf('\n}\n', start) + 3;
const fnSource = source.slice(start, end);

function run(type, { browserOpen, withCloser = true }) {
  const calls = [];
  const classes = new Set(browserOpen ? [] : ['hidden']);
  const pane = { classList: { contains: (c) => classes.has(c) } };
  const sandbox = {
    calls,
    document: { getElementById: (id) => (id === 'browser-pane' ? pane : null) },
    _openThirdPaneImpl: (t) => {
      calls.push(['open', t, classes.has('hidden') ? 'browser-closed' : 'browser-open']);
      return 'opened';
    },
    window: {},
    setTimeout: () => 0,
  };
  if (withCloser)
    sandbox._closeBrowserPane = () => {
      calls.push(['closeBrowser']);
      classes.add('hidden');
    };
  vm.createContext(sandbox);
  vm.runInContext(fnSource + '\nthis.fn = openThirdPane;', sandbox);
  const result = sandbox.fn(type);
  return { calls, result };
}

for (const type of ['teams', 'slack', 'email', 'jira', 'calendar']) {
  test(`opening ${type} with Browser visible closes Browser first`, () => {
    const { calls, result } = run(type, { browserOpen: true });
    assert.deepStrictEqual(calls, [['closeBrowser'], ['open', type, 'browser-closed']]);
    assert.strictEqual(result, 'opened');
  });
}

test('opening a pane with Browser already hidden does not touch Browser', () => {
  const { calls } = run('teams', { browserOpen: false });
  assert.deepStrictEqual(calls, [['open', 'teams', 'browser-closed']]);
});

test('opening a pane still works where the Browser handler is not loaded', () => {
  const { calls } = run('teams', { browserOpen: true, withCloser: false });
  assert.deepStrictEqual(calls, [['open', 'teams', 'browser-open']]);
});
