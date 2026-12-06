// One stepping dialog renders the backend's `setup` list. The front end never computes a step or a state: it shows
// what the row's `setup` says and runs the one action for the current step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'mcp_setup_stepper.js'), 'utf8');

function fakeDom() {
  const make = (tag) => ({
    tag, children: [], className: '', style: {}, attrs: {},
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener() {}, focus() {}, remove() { this.removed = true; },
    set textContent(v) { this._t = v; }, get textContent() { return this._t || ''; },
  });
  const root = make('div');
  return {
    root,
    document: {
      createElement: make,
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: () => root,
      body: make('body'),
      addEventListener() {}, removeEventListener() {}, activeElement: null,
    },
  };
}

function text(node, out = []) {
  if (node && node.textContent) out.push(node.textContent);
  (node && node.children || []).forEach((c) => text(c, out));
  return out.join('\n');
}

function boot(extra = {}) {
  const { root, document } = fakeDom();
  const context = {
    document, window: {}, console, setTimeout, clearTimeout, Set, Map,
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    ...extra,
  };
  context.window.document = document;
  vm.createContext(context);
  vm.runInContext(source, context);
  return { context, root };
}

test('the stepper lists every setup step with its state, current one marked', () => {
  const { context, root } = boot();
  context.window.openMcpSetupStepper({ id: 'c1', name: 'Snowflake', setup: [
    { key: 'review', state: 'current', detail: '' },
    { key: 'prepare', state: 'pending', detail: '' },
    { key: 'start', state: 'pending', detail: '' },
  ] }, { entry: 'connect' });
  const t = text(root);
  assert.match(t, /Snowflake/);
  assert.match(t, /Review access/);
  assert.match(t, /Prepare/);
  assert.match(t, /current/i);
});
