// The Windows installer shows the short usage analytics notice before files are copied.

const assert = require('assert');
const fs = require('fs');
const path = require('path');

const shell = path.join(__dirname, '..', 'shell');
const pkg = JSON.parse(fs.readFileSync(path.join(shell, 'package.json'), 'utf8'));
const include = pkg.build.nsis.include;
assert.strictEqual(include, 'installer/usage-notice.nsh');
const script = fs.readFileSync(path.join(shell, include), 'utf8');

assert(script.includes('!macro customWelcomePage'), 'page is inserted before the install pages');
assert(script.includes('Page custom UsageNoticeCreate'));
assert(script.includes('"AI Gator collects usage analytics"'));
assert(
  script.includes(
    '"To understand how AI Gator is used and improve it, it collects usage analytics."',
  ),
);
assert(!/NSD_CreateCheckbox/.test(script), 'no checkbox: the in-app notice is the gate');
assert(!/sharepoint|mysql/i.test(script));

console.log('nsis_usage_notice ok');
