const assert = require('assert');
const fs = require('fs');
const path = require('path');

const root = path.join(__dirname, '..', 'web', 'static');
const css = fs.readFileSync(path.join(root, 'style.css'), 'utf8');
const js = fs.readFileSync(path.join(root, 'app.js'), 'utf8');

// keyboard users reach the hidden pin actions
assert(/\.pin-card:focus-within \.pin-card-actions/.test(css), 'actions must show on focus-within');
assert(/\.pin-card-btn:focus-visible/.test(css), 'pin buttons need a focus ring');

// a failed scope change or unpin is announced, keeps state and returns focus
const scope = js.match(/\.pin-card-scope'\)\.addEventListener\('click'[\s\S]*?scopeNote = /);
assert(scope, 'scope handler not found');
assert(scope[0].includes('btn.focus()') && scope[0].includes('showCardError('));
const remove = js.match(
  /\.pin-card-remove'\)\.addEventListener\('click'[\s\S]*?_cachedPins = _cachedPins\.filter/,
);
assert(remove, 'remove handler not found');
assert(remove[0].includes('removeBtn.focus()') && remove[0].includes('showCardError('));
assert(/err\.setAttribute\('role', 'alert'\)/.test(js), 'error must be role=alert');
assert(
  /setAttribute\('aria-label', scopeLabel/.test(js),
  'scope button needs a dynamic aria-label',
);
console.log('pin_card_a11y: all assertions passed');
