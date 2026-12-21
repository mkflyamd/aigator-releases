// The shared confirm modal is a real dialog: named, described, closed by Escape, keeps Tab inside, and
// hands focus back to the control that opened it.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

// Extract one top-level function by brace matching so callers can load the confirm modal and the
// overlays it can be replaced by (alert/prompt) together.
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

class El {
  constructor(tag, doc) {
    this.tag = tag;
    this.doc = doc;
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.className = '';
    this.id = '';
    this.parent = null;
    this.innerHTML = '';
    this.textContent = '';
    this.isConnected = false;
    this.style = { cssText: '' };
  }
  appendChild(c) {
    c.parent = this;
    this.children.push(c);
    return c;
  }
  append(...cs) {
    cs.forEach((c) => this.appendChild(c));
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  addEventListener(name, fn) {
    (this.listeners[name] ||= []).push(fn);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  contains(el) {
    for (let n = el; n; n = n.parent) if (n === this) return true;
    return false;
  }
  focus() {
    this.doc.activeElement = this;
  }
  select() {}
  click() {
    (this.listeners.click || []).forEach((fn) => fn({ target: this }));
  }
  all(out = []) {
    this.children.forEach((c) => {
      out.push(c);
      c.all(out);
    });
    return out;
  }
  querySelectorAll() {
    return this.all().filter((c) => c.tag === 'button' && !c.disabled);
  }
}

function setup() {
  const doc = { activeElement: null, listeners: [] };
  doc.body = new El('body', doc);
  doc.createElement = (t) => new El(t, doc);
  doc.getElementById = (id) => doc.body.all().find((e) => e.id === id) || null;
  doc.addEventListener = (name, fn, capture) => doc.listeners.push({ name, fn, capture });
  doc.removeEventListener = (name, fn) => {
    doc.listeners = doc.listeners.filter((l) => !(l.name === name && l.fn === fn));
  };
  const press = (key, extra = {}) => {
    const event = {
      key,
      shiftKey: false,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      stopPropagation() {},
      ...extra,
    };
    // A real keydown fires on the focused element first (it bubbles up to document). The prompt
    // and alert attach Escape handlers on their own controls, so dispatch there too.
    const target = doc.activeElement;
    if (target && target.listeners && target.listeners.keydown)
      target.listeners.keydown.forEach((fn) => fn(event));
    // Document listeners are kept in registration order, so a stale capture handler added by an
    // earlier overlay runs before a later one, exactly as in the browser.
    doc.listeners.filter((l) => l.name === 'keydown').forEach((l) => l.fn(event));
    return event;
  };
  const opener = new El('button', doc);
  opener.isConnected = true;
  doc.body.appendChild(opener);
  opener.focus();
  const ctx = { document: doc, console, window: {}, setTimeout: (fn) => fn && fn() };
  vm.createContext(ctx);
  vm.runInContext(functionSource('_dismissOverlay'), ctx);
  vm.runInContext(functionSource('_showConfirmModal'), ctx);
  vm.runInContext(functionSource('_showAlert'), ctx);
  vm.runInContext(functionSource('_showPromptModal'), ctx);
  const confirmed = [];
  const open = (opts) =>
    ctx._showConfirmModal(
      'Open elsewhere',
      'Already open.',
      'Take over',
      () => confirmed.push(1),
      opts,
    );
  const alert = (msg) => ctx._showAlert(msg, 'error');
  const prompt = () => ctx._showPromptModal('Rename', 'New name', '', '', () => {});
  return { doc, press, opener, open, alert, prompt, confirmed };
}

const buttonNamed = (doc, name) => doc.body.all().find((e) => e.className.includes(name));

// Dialog semantics, name, description, and focus on the safe-to-confirm button.
{
  const { doc, open } = setup();
  open();
  const dialog = doc.body.all().find((e) => e.attrs.role === 'dialog');
  assert(dialog, 'the box is a dialog');
  assert.strictEqual(dialog.attrs['aria-modal'], 'true');
  const named = doc.getElementById(dialog.attrs['aria-labelledby']);
  const described = doc.getElementById(dialog.attrs['aria-describedby']);
  // Titles and bodies are set as plain text (no innerHTML) unless the caller opts into HTML.
  assert(named && named.textContent === 'Open elsewhere', 'title names the dialog');
  assert(described && described.textContent === 'Already open.', 'body describes the dialog');
  assert.strictEqual(doc.activeElement, buttonNamed(doc, 'confirm-modal-ok'));
  assert.strictEqual(buttonNamed(doc, 'confirm-modal-ok').type, 'button');
}

// A destructive caller can start on Cancel instead of the confirm button.
{
  const { doc, open } = setup();
  open({ cancelFirst: true });
  assert.strictEqual(doc.activeElement, buttonNamed(doc, 'confirm-modal-cancel'));
}

// Escape closes without confirming and returns focus to the opener, and the key handler is gone.
{
  const { doc, press, open, opener, confirmed } = setup();
  open();
  const event = press('Escape');
  assert(event.defaultPrevented);
  assert.strictEqual(doc.getElementById('confirm-modal-overlay'), null);
  assert.strictEqual(confirmed.length, 0);
  assert.strictEqual(doc.activeElement, opener, 'focus returns to the opener');
  assert.strictEqual(doc.listeners.length, 0, 'no stale key handler');
}

// Tab and Shift+Tab wrap inside the dialog; focus that escaped is pulled back in.
{
  const { doc, press, open } = setup();
  open();
  const cancel = buttonNamed(doc, 'confirm-modal-cancel');
  const ok = buttonNamed(doc, 'confirm-modal-ok');
  let e = press('Tab');
  assert(
    e.defaultPrevented && doc.activeElement === cancel,
    'Tab from the last control wraps to the first',
  );
  e = press('Tab', { shiftKey: true });
  assert(
    e.defaultPrevented && doc.activeElement === ok,
    'Shift+Tab from the first control wraps to the last',
  );
  e = press('Tab');
  assert(e.defaultPrevented && doc.activeElement === cancel);
  e = press('Tab');
  assert(!e.defaultPrevented, 'Tab between the two controls is left to the browser');
  doc.activeElement = doc.body;
  e = press('Tab');
  assert(
    e.defaultPrevented && doc.activeElement === cancel,
    'focus outside the dialog is pulled back in',
  );
}

// Cancel and Confirm both hand focus back; only Confirm runs the action; backdrop closes.
{
  const { doc, open, opener, confirmed } = setup();
  open();
  buttonNamed(doc, 'confirm-modal-cancel').click();
  assert.strictEqual(confirmed.length, 0);
  assert.strictEqual(doc.activeElement, opener);
  open();
  buttonNamed(doc, 'confirm-modal-ok').click();
  assert.strictEqual(confirmed.length, 1);
  assert.strictEqual(doc.activeElement, opener);
  assert.strictEqual(doc.listeners.length, 0);
  open();
  doc
    .getElementById('confirm-modal-overlay')
    .listeners.click[0]({ target: doc.getElementById('confirm-modal-overlay') });
  assert.strictEqual(doc.getElementById('confirm-modal-overlay'), null);
  assert.strictEqual(doc.activeElement, opener);
}

// Opening a second modal replaces the first without leaving its key handler behind.
{
  const { doc, press, open, opener } = setup();
  open();
  open();
  assert.strictEqual(doc.body.all().filter((e) => e.id === 'confirm-modal-overlay').length, 1);
  assert.strictEqual(doc.listeners.length, 1, 'one live key handler');
  press('Escape');
  assert.strictEqual(doc.listeners.length, 0);
  assert.strictEqual(doc.activeElement, opener);
}

// A confirm replaced by an alert must not leave the confirm's capture key handler behind. The
// confirm's handler calls preventDefault + stopPropagation on Escape before the alert's own
// handler runs, so a stale one would make the first Escape close nothing and leave the alert
// open. After the fix the alert closes on the first Escape and no document handler remains.
{
  const { doc, press, open, alert } = setup();
  open();
  alert('Network error');
  press('Escape');
  assert.strictEqual(
    doc.getElementById('confirm-modal-overlay'),
    null,
    'one Escape closes the alert',
  );
  assert.strictEqual(
    doc.listeners.length,
    0,
    'no stale confirm key handler after the alert closes',
  );
}

// Same with a prompt: confirm → prompt, Escape closes the prompt on the first press and leaves no
// document keydown handler behind. (The prompt's own Escape listener lives on the input element,
// not the document.)
{
  const { doc, press, open, prompt } = setup();
  open();
  prompt();
  press('Escape');
  assert.strictEqual(
    doc.getElementById('confirm-modal-overlay'),
    null,
    'one Escape closes the prompt',
  );
  assert.strictEqual(
    doc.listeners.length,
    0,
    'no stale confirm key handler after the prompt closes',
  );
}

// Tab while the alert owns the modal is left to the browser (no confirm handler preventDefaults it).
{
  const { doc, press, open, alert } = setup();
  open();
  alert('Heads up');
  const e = press('Tab');
  assert(!e.defaultPrevented, 'the replaced confirm no longer swallows Tab');
}

// The body is plain text unless the caller passes html:true, so a caller that pre-escapes its body
// must pass it: otherwise R&D shows as R&amp;D.
{
  const third = fs.readFileSync(
    path.join(__dirname, '..', 'web', 'static', 'third-pane.js'),
    'utf8',
  );
  for (const [name, text] of [
    ['app.js', source],
    ['third-pane.js', third],
  ]) {
    const at = text.indexOf("'Remove global pin'");
    const call = text.slice(at, text.indexOf('return;', at));
    assert(call.includes('escapeHtml'), `${name} global-pin confirm still escapes its label`);
    assert(
      call.includes('html: true'),
      `${name} global-pin confirm renders its escaped body as html`,
    );
  }
}

console.log('confirm_modal_a11y: all assertions passed');
