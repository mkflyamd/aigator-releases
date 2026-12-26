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

const appLines = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8').split('\n');
const registryStart = appLines.findIndex((l) => l.startsWith('const SKILL_REGISTRY = ['));
const registryEnd = appLines.findIndex((l) => l.startsWith('const _googleWsConnected'));
const registryIds = appLines
  .slice(registryStart, registryEnd)
  .map((l) => {
    const m = l.match(/^(?: {4}|  \{ )id: '([^']+)'/);
    return m ? m[1] : null;
  })
  .filter(Boolean);

const NOT_SIGN_IN = {
  gator: 'the chat itself',
  ppt: 'local Office file',
  excel: 'local Office file',
  docx: 'local Office file',
  onenote: 'local Office file',
  code_agent: 'local tool',
  browser: 'local tool',
  'gator-demo-recorder': 'local tool',
  skill_manager: 'local tool',
  'g-drive': 'covered by the Google Workspace row',
  'g-calendar': 'covered by the Google Workspace row',
  'g-docs': 'covered by the Google Workspace row',
  'g-sheets': 'covered by the Google Workspace row',
  'g-slides': 'covered by the Google Workspace row',
  'g-forms': 'covered by the Google Workspace row',
  'g-tasks': 'covered by the Google Workspace row',
  'g-contacts': 'covered by the Google Workspace row',
  'g-chat': 'covered by the Google Workspace row',
  'g-search': 'covered by the Google Workspace row',
  'g-script': 'covered by the Google Workspace row',
};

for (const id of api.apps) {
  assert.ok(registryIds.includes(id), `${id}: a Settings checklist app must be a registry id`);
}
for (const id of registryIds) {
  assert.ok(
    api.apps.includes(id) || NOT_SIGN_IN[id],
    `${id}: new registry app has no Settings checklist row; add it to TARGETS or to NOT_SIGN_IN with a reason`,
  );
}

assert.ok(
  indexHtml.includes('id="dock-connect-apps"'),
  'the Connect apps dock button must exist in index.html',
);
assert.ok(indexHtml.includes('id="ac-checklist"'), 'the Settings checklist host must exist');
