// The shell must use the keys its launcher gave it. The installer track spawns its own backend and keeps generating
// them; the tray track (and any dev shell pointed at a running backend) attaches and generates nothing, so it can
// only work if it reads the launcher's keys from the environment. These are source-shape assertions because main.js
// needs a live Electron app to load; the behavior they pin is small and literal.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');

const main = fs.readFileSync(path.join(__dirname, '..', 'shell', 'main.js'), 'utf8');

// Prettier may wrap these declarations, so read the whole statement rather than pinning its line shape.
function declaration(name) {
  const m = main.match(new RegExp(`(?:const|let) ${name} =[\\s\\S]*?;`));
  assert.ok(m, `${name} declaration not found in main.js`);
  return m[0];
}

test('the shell prefers a launcher-provided shell key over a generated one', () => {
  assert.match(declaration('SHELL_KEY'), /process\.env\.AIGATOR_SHELL_KEY/);
});

test('the shell starts with the launcher-provided consent key', () => {
  assert.match(declaration('CONSENT_KEY'), /process\.env\.AIGATOR_CONSENT_KEY \|\| ''/);
});

test('the consent channel is registered whenever a key exists, not only on self-spawn', () => {
  assert.match(main, /if \(CONSENT_KEY\) \{\n\s*registerHostConsent\(/);
});
