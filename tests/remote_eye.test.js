// Remote control eye in the shell toolbar: what main.js lets the toolbar page ask for, how the toolbar
// view is sized, and that the wiring stays inside the toolbar's security limits.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const eye = require('../shell/remote-eye.js');

const read = (...parts) => fs.readFileSync(path.join(__dirname, '..', ...parts), 'utf8');

// ── allow-list ──
for (const call of [
  ['GET', '/api/remote/status'],
  ['POST', '/api/remote/arm'],
  ['POST', '/api/remote/disarm'],
  ['POST', '/api/remote/restart'],
  ['POST', '/api/remote/held/send-anyway'],
  ['POST', '/api/remote/held/cancel'],
  ['GET', '/api/remote/away'],
  ['GET', '/api/remote/away/idle'],
  ['POST', '/api/remote/away'],
])
  assert.strictEqual(eye.isAllowedCall(...call), true, call.join(' '));
for (const call of [
  ['POST', '/api/remote/status'],
  ['GET', '/api/remote/arm'],
  ['DELETE', '/api/remote/arm'],
  ['GET', '/api/remote/status?x=1'],
  ['GET', '/api/remote/status/'],
  ['GET', '/api/remote/../csrf'],
  ['POST', '/api/remote/held/other'],
  ['PUT', '/api/remote/away'],
  ['DELETE', '/api/remote/away'],
  ['POST', '/api/remote/away/'],
  ['POST', '/api/remote/away/idle'],
  ['GET', '/api/remote/away/idle/'],
  ['POST', '/api/chat'],
  ['GET', 'http://example.com/api/remote/status'],
  ['get', '/api/remote/status'],
  [undefined, undefined],
  [{}, []],
])
  assert.strictEqual(eye.isAllowedCall(...call), false, String(call));

// ── cleanCall ──
assert.deepStrictEqual(
  eye.cleanCall({ method: 'GET', path: '/api/remote/status', body: { x: 1 } }),
  {
    method: 'GET',
    path: '/api/remote/status',
    body: {},
  },
);
assert.deepStrictEqual(
  eye.cleanCall({ method: 'POST', path: '/api/remote/arm', body: { channels: ['teams'] } }),
  { method: 'POST', path: '/api/remote/arm', body: {} },
);
assert.deepStrictEqual(
  eye.cleanCall({
    method: 'POST',
    path: '/api/remote/held/send-anyway',
    body: { session_id: 'abc', extra: 'dropped' },
  }),
  { method: 'POST', path: '/api/remote/held/send-anyway', body: { session_id: 'abc' } },
);
for (const body of [
  undefined,
  {},
  { session_id: '' },
  { session_id: 7 },
  { session_id: 'x'.repeat(201) },
])
  assert.strictEqual(
    eye.cleanCall({ method: 'POST', path: '/api/remote/held/cancel', body }),
    null,
    JSON.stringify(body),
  );
assert.deepStrictEqual(
  eye.cleanCall({
    method: 'POST',
    path: '/api/remote/away',
    body: { session_ids: ['a', 'b'], extra: 'dropped' },
  }),
  { method: 'POST', path: '/api/remote/away', body: { session_ids: ['a', 'b'] } },
);
assert.deepStrictEqual(
  eye.cleanCall({ method: 'POST', path: '/api/remote/away', body: { session_ids: [] } }),
  { method: 'POST', path: '/api/remote/away', body: { session_ids: [] } },
);
assert.deepStrictEqual(eye.cleanCall({ method: 'GET', path: '/api/remote/away', body: { x: 1 } }), {
  method: 'GET',
  path: '/api/remote/away',
  body: {},
});
for (const body of [
  undefined,
  {},
  { session_ids: 'a' },
  { session_ids: [7] },
  { session_ids: [''] },
  { session_ids: ['x'.repeat(201)] },
  { session_ids: Array.from({ length: 201 }, (_, i) => 's' + i) },
])
  assert.strictEqual(
    eye.cleanCall({ method: 'POST', path: '/api/remote/away', body }),
    null,
    JSON.stringify(body),
  );
for (const req of [null, undefined, 'POST /api/remote/arm', 5, { method: 'POST', path: '/x' }])
  assert.strictEqual(eye.cleanCall(req), null);

// ── sizing ──
assert.strictEqual(eye.pixels(40), 40);
assert.strictEqual(eye.pixels(40.6), 41);
assert.strictEqual(eye.pixels(-5), 0);
assert.strictEqual(eye.pixels(100000), 900);
for (const bad of [NaN, undefined, null, 'x', Infinity]) assert.strictEqual(eye.pixels(bad), 0);

assert.deepStrictEqual(eye.toolbarLayout(40, 0, 0), { appY: 40, viewHeight: 40 });
assert.deepStrictEqual(eye.toolbarLayout(40, 40, 0), { appY: 80, viewHeight: 80 });
// the popover grows the toolbar view but never moves the app
assert.deepStrictEqual(eye.toolbarLayout(40, 0, 300), { appY: 40, viewHeight: 300 });
assert.deepStrictEqual(eye.toolbarLayout(40, 40, 300), { appY: 80, viewHeight: 300 });
assert.deepStrictEqual(eye.toolbarLayout(40, 40, 50), { appY: 80, viewHeight: 80 });
assert.deepStrictEqual(eye.toolbarLayout(40, 'x', 'y'), { appY: 40, viewHeight: 40 });

// ── shared dismissals ──
assert.deepStrictEqual(eye.cleanDismissed([]), []);
assert.deepStrictEqual(eye.cleanDismissed(['a', 'b', 'a']), ['a', 'b']);
for (const bad of [
  null,
  'a',
  {},
  [1],
  [''],
  ['x'.repeat(201)],
  Array.from({ length: 21 }, (_, i) => 'i' + i),
])
  assert.strictEqual(eye.cleanDismissed(bad), null, JSON.stringify(bad));

// ── wiring ──
const main = read('shell', 'main.js');
const toolbar = read('shell', 'toolbar.html');
const preload = read('shell', 'preload.js');
const pkg = JSON.parse(read('shell', 'package.json'));

// shipped with the app
assert(pkg.build.files.includes('remote-eye.js'));

// every remote:* channel from the toolbar is checked against the main toolbar's webContents
for (const channel of [
  'remote:call',
  'remote:ready',
  'remote:banner-height',
  'remote:popover-bottom',
  'remote:open-settings',
  'remote:dismissed',
]) {
  const at =
    main.indexOf("ipcMain.on('" + channel + "'") +
    main.indexOf("ipcMain.handle('" + channel + "'") +
    1;
  assert(at > 0, channel + ' has a handler');
  const handler = main.slice(at, at + 400);
  assert(/_isMainToolbar\(e\)/.test(handler), channel + ' checks the sender');
}
// the Gator-side channels only trust the Gator view
assert(/ipcMain\.on\('remote:dismissed-from-gator'[\s\S]{0,120}_isGatorSender\(e\)/.test(main));
assert(/ipcMain\.handle\('remote:get-toolbar-eye',[^\n]*_isGatorSender\(e\)/.test(main));
// the page's calls go through the allow-list, not straight to the backend
assert(/remoteEye\.cleanCall\(req\)/.test(main));
assert(!/ipcMain\.handle\('remote:call'[\s\S]{0,300}_backendRequest\(req/.test(main));
// a missing CSRF token stops the request instead of sending it bare
assert(/typeof csrf_token !== 'string' \|\| !csrf_token\) return \{ ok: false/.test(main));
// the settings jump is limited to the Remote tab and the Apps tab, where a chat is signed in
assert(/tab !== 'remote' && tab !== 'integrations'/.test(main));
// the toolbar view sits above the app while the popover is open, and the app starts below the banner
assert(
  /addChildView\(toolbarView\)/.test(
    main.slice(main.indexOf("ipcMain.on('remote:popover-bottom'")),
  ),
);
assert(/remoteEye\.toolbarLayout\(TOOLBAR_H, _remoteBannerH, _remotePopoverBottom\)/.test(main));
assert(!/y: TOOLBAR_H, width: extW/.test(main));
// the grow animation honours reduced motion
assert(/prefersReducedMotion/.test(main));
// only the main window's toolbar is injected, from did-finish-load of toolbarView
assert(/toolbarView\.webContents\.on\('did-finish-load'/.test(main));
assert(!/attachChildToolbar[\s\S]{0,2000}_ensureRemoteEye/.test(main));
// the in-app eyes step aside while the toolbar has one
assert(/_sendToGator\('remote:toolbar-eye'/.test(main));

// the toolbar's CSP is untouched, and the page gets nothing beyond its own preload
const csp = toolbar.match(/http-equiv="Content-Security-Policy"\s+content="([^"]*)"/);
assert.strictEqual(
  csp && csp[1],
  "default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com data:; connect-src https://fonts.gstatic.com; script-src 'unsafe-inline';",
);
assert(!/webSecurity\s*:\s*false|allowRunningInsecureContent/.test(main));
const preloadToolbar = read('shell', 'toolbar-preload.js');
assert(!/remote:/.test(preloadToolbar), 'toolbar preload stays generic');

// the page asks only for the allow-listed routes
const calls = [...toolbar.matchAll(/ipcRenderer\.(?:send|invoke)\('(remote:[\w-]+)'/g)].map(
  (m) => m[1],
);
assert(calls.length > 0);
assert(!/fetch\(/.test(toolbar.slice(toolbar.indexOf('gatorToolbarRemoteEye'))));

// pop-out windows reuse toolbar.html, but nothing injects the eye into them
assert(/gatorToolbarRemoteEye/.test(toolbar));
assert(!/gatorToolbarRemoteEye\.start\(\)/.test(toolbar));

// Gator-side bridge names match what main.js listens for
for (const channel of [
  'remote:toolbar-eye',
  'remote:get-toolbar-eye',
  'remote:dismissed-from-gator',
  'remote:dismissed-changed',
  'remote:get-dismissed',
])
  assert(preload.includes("'" + channel + "'"), channel + ' in preload');
// and the module wires the bridge
assert(/shell\.onToolbarEye/.test(read('web', 'static', 'remote-header.js')));

// only the toolbar that is showing prunes and reports dismissals; main says when that is
assert(
  /suppressed:\s*\(\)\s*=>\s*!active/.test(toolbar),
  'toolbar instance is suppressed while hidden',
);
assert(/ipcRenderer\.on\('remote:active'/.test(toolbar));
const eyeSync = main.slice(
  main.indexOf('function _remoteEyeSync'),
  main.indexOf('function _prefersReducedMotion'),
);
assert(/send\('remote:active', active\)/.test(eyeSync), 'main tells the toolbar when it is active');
assert(
  eyeSync.indexOf("'remote:active'") < eyeSync.indexOf('_remotePush()') &&
    eyeSync.indexOf('_remotePush()') < eyeSync.indexOf("'remote:dismissed'"),
  'active, then a fresh status, then the shared dismissals',
);

console.log('remote_eye ok');
