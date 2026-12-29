// The runner permission card must not let the page forge a grant: the browser never sends a
// list of "approved" dependencies, it only reports the server-issued approval id.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { test } = require('node:test');

const app = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

test('chat requests never carry client-supplied approved_deps', () => {
  assert(!/approved_deps|_approvedSkillDeps/.test(app));
});

test('Allow on the permission card posts the server-issued approval id before resending', () => {
  const i = app.indexOf("fetch('/api/chat/approve-deps'");
  assert(i > 0, 'approve-deps is called');
  const call = app.slice(i, i + 400);
  assert(/method:\s*'POST'/.test(call));
  assert(/approval_id:\s*msg\.approval_id/.test(call));
});

test('the global fetch wrapper refreshes a stale CSRF token and retries once', () => {
  const head = app.slice(0, app.indexOf('GATOR_WIDGET_MAX_H'));
  assert(/fetch\('\/api\/csrf'\)|orig\('\/api\/csrf'\)/.test(head));
  assert(/res\.status !== 403/.test(head));
  assert(/fresh === sentToken/.test(head), 'no retry when the token did not change');
});

test('a failed approval offers Ask again instead of a dead end', () => {
  // Other cards (the host-command card) have their own Ask again; this one is the chat permission
  // gate's, so assert on the button that resends the saved _permissionResendPayload — not on any
  // 'Ask again' in the file, which the host-command card satisfies too.
  const offsets = [...app.matchAll(/'Ask again'/g)].map((m) => m.index);
  assert(offsets.length > 0);
  const mine = offsets.filter((i) =>
    app.slice(Math.max(0, i - 600), i + 300).includes('_takeResend()'),
  );
  // The card takes the saved payload through one helper, so it cannot be sent twice.
  assert(/const _takeResend = \(\) => \{\s*const payload = _permissionResendPayload;/.test(app));
  assert(mine.length > 0, 'the permission card builds its own Ask again');
  assert(
    mine.some((i) => /doSend\(retryPayload\)/.test(app.slice(i, i + 300))),
    'that button resends the saved permission payload',
  );
});
