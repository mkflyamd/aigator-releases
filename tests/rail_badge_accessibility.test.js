// The rail and launcher controls that own a badge are named with their unread count, and a change
// is announced once through a polite status region. The real functions are cut out of app.js.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function functionSource(name) {
  const start = source.indexOf(`function ${name}(`);
  assert(start > 0, `${name} found in app.js`);
  let depth = 0;
  for (let i = source.indexOf('{', start); i < source.length; i++) {
    if (source[i] === '{') depth++;
    if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`${name} not closed`);
}

function element(label) {
  const classes = new Set(['hidden']);
  const el = {
    dataset: label ? { railLabel: label } : {},
    attrs: {},
    textContent: '',
    parentElement: null,
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    setAttribute(name, value) {
      el.attrs[name] = value;
    },
  };
  return el;
}

function load() {
  const els = {};
  const dock = element('Teams');
  const dockBadge = element();
  dockBadge.parentElement = dock;
  const launcher = element('Teams');
  const launcherBadge = element();
  launcherBadge.parentElement = launcher;
  els['dock-badge-teams'] = dockBadge;
  els['launcher-badge-teams'] = launcherBadge;
  els['rail-badge-live'] = element();
  const ctx = { window: {}, document: { getElementById: (id) => els[id] || null } };
  vm.createContext(ctx);
  for (const fn of ['_railBadgeName', '_setRailBadge', 'updateRailBadge']) {
    vm.runInContext(functionSource(fn), ctx);
  }
  return { ctx, dock, launcher, dockBadge, live: els['rail-badge-live'] };
}

// The owning dock and launcher controls carry the count in their accessible name.
{
  const { ctx, dock, launcher, dockBadge } = load();
  ctx.updateRailBadge('teams', 5);
  assert.strictEqual(dock.attrs['aria-label'], 'Teams, 5 unread');
  assert.strictEqual(launcher.attrs['aria-label'], 'Teams, 5 unread');
  assert.strictEqual(dockBadge.textContent, '5');
  ctx.updateRailBadge('teams', 250);
  assert.strictEqual(dock.attrs['aria-label'], 'Teams, 250 unread');
  assert.strictEqual(dockBadge.textContent, '99+');
  ctx.updateRailBadge('teams', 0);
  assert.strictEqual(dock.attrs['aria-label'], 'Teams');
  assert.strictEqual(launcher.attrs['aria-label'], 'Teams');
  assert(dockBadge.classList.contains('hidden'));
}

// Changes are announced; the first value and an unchanged value are not.
{
  const { ctx, live } = load();
  ctx.updateRailBadge('teams', 2);
  assert.strictEqual(live.textContent, '', 'first value is not announced');
  ctx.updateRailBadge('teams', 5);
  assert.strictEqual(live.textContent, 'Teams, 5 unread');
  live.textContent = '';
  ctx.updateRailBadge('teams', 5);
  assert.strictEqual(live.textContent, '', 'unchanged value is not announced');
  ctx.updateRailBadge('teams', 0);
  assert.strictEqual(live.textContent, 'Teams, no unread');
}

// The shipped markup: the status region exists and the badge elements are hidden from readers.
{
  const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');
  assert.match(html, /id="rail-badge-live"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(
    source,
    /badge\.id = 'dock-badge-' \+ skill\.id;\s+badge\.setAttribute\('aria-hidden', 'true'\)/,
  );
  assert.match(
    source,
    /badge\.id = 'launcher-badge-' \+ skill\.id;\s+badge\.setAttribute\('aria-hidden', 'true'\)/,
  );
}

console.log('rail badge accessibility ok');
