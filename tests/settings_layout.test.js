// Settings rows that are not apps stay out of the app list.
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');

function panel(id) {
  const start = html.indexOf(`id="${id}"`);
  assert.ok(start > 0, `${id} exists`);
  const next = html.indexOf('class="smodal-panel', start);
  return html.slice(start, next === -1 ? undefined : next);
}

const apps = panel('spanel-integrations');
const access = panel('spanel-permissions');

for (const id of ['host-shell-row', 'sandbox-row']) {
  assert.ok(!apps.includes(`id="${id}"`), `${id} is not an app`);
  const at = access.indexOf(`id="${id}"`);
  assert.ok(at > 0, `${id} is in Access`);
  assert.ok(at < access.indexOf('id="permissions-row"'), `${id} is above the saved permissions`);
}

// Clearing credentials affects every app, so it closes the list instead of splitting it.
const clear = apps.indexOf('id="clear-credentials-btn"');
assert.ok(clear > apps.indexOf('id="search-engine-row"'), 'stored credentials is last in Apps');
assert.ok(!apps.slice(clear).includes('class="srow-label"'), 'no row follows stored credentials');

const text = (s) => s.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ');

assert.ok(
  text(access).includes(
    'What AI Gator may do on this computer, and what it may do in your apps without asking.',
  ),
);
const detail = access.indexOf('Set this for each app and kind of action');
assert.ok(detail > access.indexOf('id="permissions-row"'), 'the Ask rules sit with their list');
assert.ok(detail < access.indexOf('id="permissions-admin-note"'));

assert.ok(
  text(apps).includes(
    'Signs you out of Microsoft 365, Slack, Google and MCP servers, and removes saved Jira, ' +
      'Confluence and GitHub tokens. Your AI model key, ChatGPT and Copilot plan ' +
      'sign-ins, Web Apps logins and keys typed into MCP settings stay.',
  ),
);
assert.match(apps, /id="clear-credentials-btn" class="btn-danger"/);
assert.ok(
  apps.indexOf('id="storage-level-notice"') < apps.indexOf('class="srow"'),
  'the storage warning is at the top of the page',
);
const appJs = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
assert.ok(appJs.includes('use Clear stored credentials at the bottom of this page'));
assert.ok(appJs.includes("'Remove stored sign-in tokens and API tokens from this computer?"));
