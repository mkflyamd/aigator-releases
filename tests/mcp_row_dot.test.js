// The Settings row dot comes from the backend launch state (the one source of truth), never from the delayed health
// ping: a row that is connected with tools is green at once, a row that did not start is never green, and a row
// without a launch state (an http server or an older backend) is the only one left to the ping.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const start = source.indexOf('function _mcpDotClass');
assert(start !== -1, '_mcpDotClass not found in app.js');
const end = source.indexOf('\n}\n', start) + 3;
const ctx = {};
vm.runInNewContext(source.slice(start, end), ctx);
const dot = (c) => ctx._mcpDotClass(c);

test('connected with tools is green', () => {
  assert.strictEqual(dot({ enabled: true, tool_count: 3, launch: { state: 'connected' } }), 'st-ok');
});

test('connected with no tools listed is not green', () => {
  assert.notStrictEqual(dot({ enabled: true, tool_count: 0, launch: { state: 'connected' } }), 'st-ok');
});

test('a disabled server is never green even if its health ping would say healthy', () => {
  assert.strictEqual(dot({ enabled: false, tool_count: 0, connect_status: 'healthy', launch: { state: 'failed', reason: '' } }), 'st-err');
});

test('failed and blocked are red; connecting and the needs_* states are amber', () => {
  assert.strictEqual(dot({ launch: { state: 'failed' } }), 'st-err');
  assert.strictEqual(dot({ launch: { state: 'blocked' } }), 'st-err');
  for (const state of ['connecting', 'needs_host', 'needs_review', 'needs_prepare']) {
    assert.strictEqual(dot({ launch: { state } }), 'st-warn', state);
  }
});

test('no launch state leaves the dot to the health ping', () => {
  assert.strictEqual(dot({ transport: 'http' }), null);
  assert.strictEqual(dot({ transport: 'stdio' }), null);
});
