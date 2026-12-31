// The model and Keep open ribbon floats over the terminal's first row for the whole life of the
// tab. It must never change the terminal's row count (the agent would repaint and ghost its
// scrollback), and it must not cover the "Woken by" strip. These checks read the shipped CSS and
// terminal script as text; the ribbon's behaviour is covered in tab_model_chip.test.js and
// terminal_tabs_a11y.test.js.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const read = (f) => fs.readFileSync(path.join(__dirname, '..', 'web', 'static', f), 'utf8');
const css = read('style.css');
const terminal = read('tp-generic-agent-terminal.js');

function rule(selector) {
  const start = css.indexOf(`\n${selector} {`);
  assert(start >= 0, `${selector} rule not found`);
  return css.slice(start, css.indexOf('}', start));
}

test('the ribbon floats over the first row and reserves no height', () => {
  const ribbon = rule('.gtp-ribbon');
  assert.match(ribbon, /position:\s*absolute/);
  assert.match(ribbon, /top:\s*0/);
  assert.match(ribbon, /height:\s*28px/);
  assert.match(ribbon, /container-type:\s*inline-size/);
  assert.doesNotMatch(css, /\.gtp-term--ribbon\s*\{[^}]*(padding|margin|height)/);
});

test('the Woken by strip and the reconnect banner sit below the ribbon', () => {
  assert.match(css, /\.gtp-term--ribbon \.gtp-woken-strip\s*\{\s*top:\s*28px/);
  assert.match(css, /\.gtp-term--ribbon \.gtp-reconnect-banner\s*\{\s*top:\s*36px/);
});

test('author display rules do not defeat the hidden attribute', () => {
  assert.match(css, /\.gtp-ribbon \[hidden\][^{]*\{\s*display:\s*none/);
});

test('the ribbon narrows by dropping the countdown, the long name, then the lead word', () => {
  assert.match(
    css,
    /@container \(max-width: 420px\)\s*\{\s*\.gtp-ribbon-note--warn\s*\{\s*display:\s*none/,
  );
  assert.match(
    css,
    /@container \(max-width: 320px\)\s*\{\s*\.gtp-ribbon-name-full\s*\{\s*display:\s*none/,
  );
  assert.match(
    css,
    /@container \(max-width: 240px\)\s*\{\s*\.gtp-ribbon-lead\s*\{\s*display:\s*none/,
  );
});

test('the ribbon has no dismiss timer: it is mounted with the tab and removed with it', () => {
  assert.doesNotMatch(terminal, /MODEL_NOTE/);
  const mounts = terminal.match(/_genAgentMountRibbon\(sess\)/g) || [];
  assert.ok(mounts.length >= 4, 'spawn, attach, woken and the definition');
  const unmounts = terminal.match(/_genAgentUnmountRibbon\(sess\)/g) || [];
  assert.ok(unmounts.length >= 3, 'restart overlay, detach and the remount');
});

test('the Keep open switch is a small one scoped to the ribbon', () => {
  assert.match(rule('.gtp-ribbon-keep .toggle-track'), /width:\s*24px;[\s\S]*height:\s*14px/);
  assert.match(rule('.gtp-ribbon-keep .toggle-track::after'), /width:\s*8px;[\s\S]*height:\s*8px/);
  assert.match(rule('.gtp-ribbon-keep input:checked + .toggle-track::after'), /translateX\(10px\)/);
});
