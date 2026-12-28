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
