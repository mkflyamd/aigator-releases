// The old single-chat 'chat-history' key is moved into a tab on first start. It must not stay behind as a second
// copy of the transcript. The real start of _initTabSystem is cut out of app.js and run against a fake localStorage.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

const start = source.indexOf('function _initTabSystem() {');
const end = source.indexOf('// Push current tab list to server on init', start);
assert(start > 0 && end > start, '_initTabSystem start found');
const body = source.slice(start, end).replace('function _initTabSystem() {', '');

function run(store, savedTabs) {
  const ls = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => {
      store[k] = String(v);
    },
    removeItem: (k) => {
      delete store[k];
    },
  };
  const ctx = {
    localStorage: ls,
    HISTORY_KEY: 'chat-history',
    ACTIVE_TAB_KEY: 'gator-active-tab',
    loadHistory: () => JSON.parse(store['chat-history'] || '[]'),
    _loadTabs: () => savedTabs,
    _genTabId: () => 't-new',
    _deriveTitle: () => 'Derived title',
  };
  vm.runInNewContext(
    `(function () {\nlet _tabs, _activeTabId;\n${body}\nreturn { _tabs, _activeTabId };\n})()`,
    ctx,
  );
  return store;
}

const msgs = [{ role: 'user', content: 'private question' }];

// First start after upgrade: no tabs, legacy history present.
let store = run({ 'chat-history': JSON.stringify(msgs) }, []);
assert.strictEqual(store['chat-history'], undefined, 'legacy history is removed after migration');
assert.deepStrictEqual(JSON.parse(store['tab-hist-t-new']), msgs, 'history now lives in the tab');

// Tabs already exist and an older build left the legacy copy behind.
store = run({ 'chat-history': JSON.stringify(msgs) }, [{ id: 't1', title: 'x' }]);
assert.strictEqual(store['chat-history'], undefined, 'a leftover legacy copy is removed');

// Nothing to migrate: no error and no stray keys.
store = run({}, []);
assert.strictEqual(store['chat-history'], undefined);

console.log('legacy_chat_history_migration: all assertions passed');
