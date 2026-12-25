/**
 * Connect apps: the wizard and the Settings checklist read one registry.
 * Every app's Settings anchor and icon must exist, so a renamed section fails here.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticDir = path.join(__dirname, '..', 'static');
const source = fs.readFileSync(path.join(staticDir, 'app-connect.js'), 'utf8');
const indexHtml = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');

const connected = new Set(['email', 'slack']);
const ctx = {
  SKILL_MAP: {
    email: { id: 'email', label: 'Outlook', connected: true },
    slack: { id: 'slack', label: 'Slack', connected: true },
    jira: { id: 'jira', label: 'Jira', connected: false },
    'g-gmail': { id: 'g-gmail', label: 'Gmail', connected: false },
  },
  loadDockFavs: () => ['jira', 'email'],
  document: {
    readyState: 'complete',
    getElementById: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
};
ctx.window = ctx;
vm.runInNewContext(source, ctx);
const api = ctx.gatorAppConnect;
assert.ok(api, 'window.gatorAppConnect must be defined');

assert.deepStrictEqual(api.orderSteps(['jira', 'email', 'nope'], ['email', 'slack', 'jira']), [
  'jira',
  'email',
  'slack',
]);
assert.deepStrictEqual(api.orderSteps([], ['email', 'slack']), ['email', 'slack']);

assert.strictEqual(api.isConnected('email'), true);
assert.strictEqual(api.isConnected('jira'), false);
assert.strictEqual(api.isConnected('g-gmail'), false);
ctx.SKILL_MAP['g-gmail'].connected = true;
assert.strictEqual(api.isConnected('g-gmail'), true, 'the Gmail dock favourite and its row share one flag');
ctx.SKILL_MAP['g-gmail'].connected = false;

assert.ok(api.gapFor('teams'), 'M365 signed in without a Teams token gets the fallback sentence');
assert.strictEqual(api.gapFor('jira'), null);
ctx.SKILL_MAP.email.connected = false;
assert.strictEqual(api.gapFor('teams'), null, 'no Teams fallback before M365 sign-in');
ctx.SKILL_MAP.email.connected = true;

assert.strictEqual(api.openForDock('email'), false, 'connected app keeps its normal click');
assert.strictEqual(api.openForDock('browser'), false, 'non-connectable app keeps its normal click');

for (const id of api.apps) {
  const anchor = api.anchorFor(id);
  assert.ok(
    indexHtml.includes(`id="${anchor}"`),
    `${id}: Settings anchor #${anchor} must exist in index.html`,
  );
  const iconFile = path.join(staticDir, api.iconPath(id).replace('/static/', ''));
  assert.ok(fs.existsSync(iconFile), `${id}: icon ${api.iconPath(id)} must exist`);
}

assert.ok(
  indexHtml.includes('id="dock-connect-apps"'),
  'the Connect apps dock button must exist in index.html',
);
assert.ok(indexHtml.includes('id="ac-checklist"'), 'the Settings checklist host must exist');
