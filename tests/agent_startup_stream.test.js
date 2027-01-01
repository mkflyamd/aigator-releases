// The startup card tells the user what an agent terminal is doing while it paints but is not yet
// reading input. The real module runs against a fake page and a fake clock.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'agent-startup-stream.js'),
  'utf8',
);

class FakeElement {
  constructor() {
    this.className = '';
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.textContent = '';
    this.removed = false;
  }
  setAttribute(k, v) {
    this.attributes[k] = v;
  }
  addEventListener(type, fn) {
    this.listeners[type] = fn;
  }
  append(...kids) {
    this.children.push(...kids);
  }
  appendChild(kid) {
    this.children.push(kid);
    kid.parent = this;
  }
  replaceChildren(...kids) {
    this.children = kids;
  }
  remove() {
    this.removed = true;
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  text() {
    return [this.textContent, ...this.children.map((c) => c.text())].filter(Boolean).join('\n');
  }
}

function setup() {
  let now = 1000;
  let seq = 0;
  const timers = new Map();
  const ctx = {
    window: {},
    document: { createElement: () => new FakeElement() },
    Date: { now: () => now },
    setTimeout: (fn, ms) => {
      timers.set(++seq, { fn, at: now + ms, every: 0 });
      return seq;
    },
    setInterval: (fn, ms) => {
      timers.set(++seq, { fn, at: now + ms, every: ms });
      return seq;
    },
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id),
  };
  vm.runInNewContext(source, ctx);
  function advance(ms) {
    const target = now + ms;
    for (;;) {
      let nextId = null;
      for (const [id, t] of timers) {
        if (t.at <= target && (!nextId || t.at < timers.get(nextId).at)) nextId = id;
      }
      if (nextId === null) break;
      const t = timers.get(nextId);
      now = t.at;
      if (t.every) t.at += t.every;
      else timers.delete(nextId);
      t.fn();
    }
    now = target;
  }
  const sess = (agent) => ({ agent, container: new FakeElement() });
  return { api: ctx.window.agentStartup, advance, sess, timers };
}

const card = (s) => s.container.children.find((c) => c.className === 'gtp-startup');

test('a fast agent is ready before the card would show: nothing is ever drawn', () => {
  const { api, advance, sess } = setup();
  const s = sess('crush');
  api.begin(s, 'Crush');
  api.mark(s, 'spawned', 'Crush process started');
  advance(300);
  api.noteOutput(s, 'prompt>', true);
  advance(1300);
  assert.strictEqual(card(s), undefined);
  assert.strictEqual(s._startup.state, 'gone');
});

test('a slow agent shows its stream, then ready once its output settles', () => {
  const { api, advance, sess } = setup();
  const s = sess('codex');
  api.begin(s, 'Codex');
  api.mark(s, 'spawned', 'Codex process started');
  api.mark(s, 'connected', 'Connected to the terminal');
  advance(2500);
  api.noteOutput(s, 'banner', true);
  const text = card(s).text();
  assert.match(text, /Starting Codex/);
  assert.match(text, /Codex process started/);
  assert.match(text, /Connected to the terminal/);
  assert.match(text, /Codex is running, finishing startup/);
  advance(1200);
  assert.match(card(s).text(), /Codex ready in 3\.5 s/);
  assert.match(card(s).text(), /Ready for input/);
  advance(2500);
  assert.strictEqual(card(s), undefined);
});

test('Claude going silent after its banner is not read as ready', () => {
  const { api, advance, sess } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  api.noteOutput(s, 'banner', true);
  advance(15000);
  assert.match(card(s).text(), /Starting Claude Code - 15 s/);
  assert.doesNotMatch(card(s).text(), /ready/i);
});

test("Claude's startup handshake, split across chunks, ends the wait after a short grace", () => {
  const { api, advance, sess } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  api.noteOutput(s, 'banner', true);
  advance(8000);
  api.noteOutput(s, 'x\x1b[>', false);
  api.noteOutput(s, '0q', false);
  assert.match(card(s).text(), /finished its startup handshake/);
  advance(900);
  assert.doesNotMatch(card(s).text(), /ready in/);
  advance(200);
  assert.match(card(s).text(), /Claude Code ready in 9\.0 s/);
});

test('typing while it starts adds the held-keys note, and the first echo means ready', () => {
  const { api, advance, sess } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  api.noteOutput(s, 'banner', true);
  advance(3000);
  api.noteInput(s, 'h');
  assert.match(card(s).text(), /What you type now is held/);
  api.noteOutput(s, 'h', true);
  assert.match(card(s).text(), /Claude Code ready in 3\.0 s/);
  assert.doesNotMatch(card(s).text(), /What you type now is held/);
});

test("the terminal's own replies are not typing", () => {
  const { api, advance, sess } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  api.noteOutput(s, 'banner', true);
  advance(3000);
  api.noteInput(s, '\x1b[?1;2c');
  api.noteOutput(s, 'repaint', true);
  assert.doesNotMatch(card(s).text(), /What you type now is held/);
  assert.doesNotMatch(card(s).text(), /ready in/);
});

test('it gives up honestly after two minutes and then clears', () => {
  const { api, advance, sess } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  api.noteOutput(s, 'banner', true);
  advance(120000);
  assert.match(card(s).text(), /Claude Code is taking longer than usual/);
  advance(8000);
  assert.strictEqual(card(s), undefined);
});

test('dismiss and end remove the card and stop every timer', () => {
  const { api, advance, sess, timers } = setup();
  const s = sess('claude');
  api.begin(s, 'Claude Code');
  advance(3000);
  card(s).children[0].children[1].listeners.click();
  assert.strictEqual(card(s), undefined);
  assert.strictEqual(timers.size, 0);

  const t = sess('claude');
  api.begin(t, 'Claude Code');
  api.end(t);
  assert.strictEqual(timers.size, 0);
});
