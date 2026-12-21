// The approval card must say which Jira issue a create produced, and must show Jira's own
// reason when a Jira write fails instead of a generic "server error".
// The real helpers are cut out of app.js and run in a sandbox.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { test } = require('node:test');

const source = fs
  .readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8')
  .replace(/\r\n/g, '\n');

function load(name) {
  const start = source.indexOf('function ' + name);
  assert(start >= 0, name + ' found');
  const end = source.indexOf('\nfunction ', start + 10);
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(source.slice(start, end) + '\nthis.fn = ' + name + ';', sandbox);
  return sandbox.fn;
}

test('a created issue is named on the done label', () => {
  const label = load('_createdIssueLabel');
  assert.strictEqual(label({ ok: true, issue_key: 'ARQ-1853' }), 'Created ARQ-1853 \u2713');
});

test('a result with no issue key gives no label', () => {
  const label = load('_createdIssueLabel');
  for (const result of [{ ok: true }, {}, null, undefined]) {
    assert.strictEqual(label(result), '');
  }
});

test('a Jira failure on a 500 shows Jira\u2019s own reason', () => {
  const message = load('_approveFailureMessage');
  const detail = 'Jira issue creation failed: HTTP 403: {"errorMessages":["No permission"]}';
  assert.strictEqual(message(500, detail), detail);
});

test('a non-Jira 500 keeps the generic message so internals are not shown', () => {
  const message = load('_approveFailureMessage');
  assert.match(message(500, 'Traceback: secret path C:\\x'), /Something went wrong on the server/);
  assert.match(message(500, ''), /Something went wrong on the server/);
});

test('other statuses keep their existing wording', () => {
  const message = load('_approveFailureMessage');
  assert.match(message(403, ''), /Session expired/);
  assert.match(message(401, ''), /Not signed in/);
  assert.match(message(502, ''), /not responding/);
  assert.match(message(503, ''), /not responding/);
  assert.strictEqual(message(422, 'bad field'), 'bad field');
  assert.strictEqual(message(418, ''), 'HTTP 418');
});

test('the approve handler uses both helpers', () => {
  assert(source.includes('_approveFailureMessage(res.status, rawDetail)'));
  assert(source.includes('_createdIssueLabel(_json)'));
});
