// One headline everywhere a failure is shown. The stored error ends with the server's own stderr (banners, log
// lines); the backend already reduces it with mcp_service._headline to its first non-blank line. The frontend must
// use that same cut in every place, not split('\n')[0] (which keeps a leading blank) in one and the full error in
// another.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const appSource = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

const start = appSource.indexOf('function _mcpErrorHeadline');
assert(start !== -1, '_mcpErrorHeadline not found in app.js');
const end = appSource.indexOf('\n}\n', start) + 3;
const ctx = {};
vm.runInNewContext(appSource.slice(start, end), ctx);
const headline = (text) => ctx._mcpErrorHeadline(text);

test('the headline is the first non-blank line, like the backend _headline', () => {
  assert.strictEqual(
    headline('Could not list tools: timed out\n\nServer stderr:\n INFO Starting MCP server'),
    'Could not list tools: timed out',
  );
});

test('a leading blank line is skipped, not returned', () => {
  assert.strictEqual(headline('\n\n  Access is denied.  \nmore'), 'Access is denied.');
});

test('an empty or missing error yields an empty headline', () => {
  assert.strictEqual(headline(''), '');
  assert.strictEqual(headline(null), '');
  assert.strictEqual(headline(undefined), '');
});

test('the complete-setup modal and the Google details both go through the one helper', () => {
  // No split('\n')[0] anywhere: that cut is what the shared helper replaces.
  assert.ok(
    !/\.split\(\\?'\\n'\\?\)\[0\]/.test(appSource),
    'app.js must not split a headline by hand',
  );
  const modal = fs.readFileSync(
    path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'),
    'utf8',
  );
  assert.ok(
    !/split\(\\?'\\n'\\?\)\[0\]/.test(modal),
    'mcp_add_modal.js must not split a headline by hand',
  );
  assert.ok(/window\._mcpErrorHeadline/.test(modal), 'the modal uses the shared headline helper');
});
