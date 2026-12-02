// The "Model pinned to …" note lives in the terminal pane (not Gator chat),
// floats over the first row without resizing the terminal, self-clears after
// 8 seconds on screen, and can be dismissed early. The real functions are cut
// out of tp-generic-agent-terminal.js and run against a fake page.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tp-generic-agent-terminal.js'),
  'utf8',
);

function fn(name) {
  const match = source.match(new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\}`));
  assert(match, `${name} not found`);
  return match[0];
}

function constant(name) {
  const match = source.match(new RegExp(`const ${name} = [^;]+;`));
  assert(match, `${name} not found`);
  return match[0];
}

const code = [
  constant('GEN_AGENT_MODEL_NOTE_MS'),
  constant('GEN_AGENT_MODEL_NOTE_FADE_MS'),
  constant('GEN_AGENT_MODEL_NOTE_TITLE'),
  ...[
    '_genAgentShowModelNote',
    '_genAgentModelNoteArm',
    '_genAgentModelNoteDismiss',
  ].map(fn),
].join('\n');

class FakeElement {
  constructor() {
    this.className = '';
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.classes = new Set();
    this.textContent = '';
    this.title = '';
    this.removed = false;
    this.hovered = false;
    this.classList = {
      add: (...names) => names.forEach((n) => this.classes.add(n)),
      remove: (...names) => names.forEach((n) => this.classes.delete(n)),
    };
  }
  setAttribute(k, v) {
    this.attributes[k] = v;
  }
  append(...kids) {
    this.children.push(...kids);
  }
  appendChild(kid) {
    this.children.push(kid);
    kid.parent = this;
  }
  addEventListener(type, handler) {
    this.listeners[type] = handler;
  }
  matches(selector) {
    return selector === ':hover' ? this.hovered : false;
  }
  remove() {
    this.removed = true;
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  fire(type) {
    if (this.listeners[type]) this.listeners[type]();
  }
  findByClass(cls) {
    return this.children.find((c) => c.className === cls);
  }
}

function world({ reducedMotion = false } = {}) {
  const timers = [];
  let io = null;
  const fits = [];
  const ctx = {
    document: { createElement: () => new FakeElement() },
    window: { matchMedia: () => ({ matches: reducedMotion }) },
    IntersectionObserver: class {
      constructor(callback) {
        this.callback = callback;
        io = this;
      }
      observe() {}
      disconnect() {}
    },
    setTimeout: (callback, ms) => {
      const timer = { callback, ms, live: true };
      timers.push(timer);
      return timer;
    },
    clearTimeout: (timer) => {
      if (timer) timer.live = false;
    },
    _ocFit: (sess) => fits.push(sess),
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  const sess = { container: new FakeElement() };
  return {
    ctx,
    sess,
    fits,
    live: () => timers.filter((t) => t.live),
    onScreen: (visible) => io.callback([{ isIntersecting: visible }]),
    show: (id) => ctx._genAgentShowModelNote(sess, id),
    notes: () => sess.container.children.filter((c) => c.className === 'gtp-model-note'),
  };
}

// the note renders inside the terminal container with the model id spelled out
{
  const w = world();
  w.show('claude-sonnet-5-5');
  const notes = w.notes();
  assert.strictEqual(notes.length, 1, 'one note in the pane');
  assert.strictEqual(w.sess.container.children[0], notes[0]);
  const note = notes[0];
  assert.strictEqual(note.attributes.role, 'status');
  assert.strictEqual(note.title, '/model still changes this session.');
  assert.strictEqual(note.findByClass('gtp-model-note-name').textContent, 'claude-sonnet-5-5');
  assert.strictEqual(note.findByClass('gtp-model-note-lead').textContent, 'Model pinned to ');
  assert.match(note.findByClass('gtp-model-note-tail').textContent, /ANTHROPIC_MODEL/);
  assert.strictEqual(note.findByClass('gtp-model-note-dismiss').attributes['aria-label'], 'Dismiss');
}

// it never enters Gator chat
{
  assert(!/addMessage\([^)]*data\.model_hint/.test(source), 'the chat emission is gone');
  assert(!/__gatorModelHintShown/.test(source), 'the once-per-run global is gone');
}

// the timer starts only once the note is on screen, and it is exactly 8 seconds
{
  const w = world();
  w.show('claude-sonnet-5-5');
  assert.strictEqual(w.live().length, 0, 'a note on a background tab does not count down');
  w.onScreen(true);
  assert.strictEqual(w.live().length, 1);
  assert.strictEqual(w.live()[0].ms, 8000, 'the dismiss timer is 8 seconds');
}

// when the timer fires it fades, then is removed
{
  const w = world();
  w.show('claude-sonnet-5-5');
  const note = w.notes()[0];
  w.onScreen(true);
  w.live()[0].callback();
  assert.strictEqual(w.sess._modelNote, null);
  assert(note.classes.has('gtp-model-note--leaving'), 'it fades before it goes');
  w.live()[0].callback();
  assert(note.removed);
  assert.strictEqual(w.notes().length, 0);
}

// reduced motion skips the fade
{
  const w = world({ reducedMotion: true });
  w.show('claude-sonnet-5-5');
  const note = w.notes()[0];
  w.onScreen(true);
  w.live()[0].callback();
  assert(note.removed, 'removed straight away');
  assert.strictEqual(w.live().length, 0);
}

// the × dismisses immediately
{
  const w = world();
  w.show('claude-sonnet-5-5');
  const note = w.notes()[0];
  note.findByClass('gtp-model-note-dismiss').fire('click');
  assert(note.removed);
  assert.strictEqual(w.sess._modelNote, null);
}

// hovering holds the countdown; leaving starts the full 8 seconds again
{
  const w = world();
  w.show('claude-sonnet-5-5');
  const note = w.notes()[0];
  w.onScreen(true);
  note.fire('mouseenter');
  assert.strictEqual(w.live().length, 0, 'no countdown while the mouse is on it');
  note.fire('mouseleave');
  assert.strictEqual(w.live().length, 1);
  assert.strictEqual(w.live()[0].ms, 8000);
}

// a second call for the same session does not stack a duplicate
{
  const w = world();
  w.show('claude-sonnet-5-5');
  w.show('claude-sonnet-5-5');
  assert.strictEqual(w.notes().length, 1);
}

// the note floats: showing and dismissing it never refits the terminal, because
// a refit changes the row count and every row-count change makes the agent
// repaint its screen
{
  const w = world();
  w.show('claude-sonnet-5-5');
  w.onScreen(true);
  w.live()[0].callback();
  w.live()[0].callback();
  assert.strictEqual(w.fits.length, 0, 'no refit when the note appears or goes');
}

// and the stylesheet floats it rather than padding the terminal
{
  const css = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'style.css'), 'utf8');
  assert(/\.gtp-model-note\s*\{[^}]*position:\s*absolute/.test(css), 'the note is absolute');
  assert(!/\.gtp-model-note[^{]*\.xterm\s*\{/.test(css), 'no rule resizes .xterm for the note');
}

console.log('terminal model note: ok');
