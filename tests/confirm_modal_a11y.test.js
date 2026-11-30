// The shared confirm modal is a real dialog: named, described, closed by Escape, keeps Tab inside, and
// hands focus back to the control that opened it.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');
const match = source.match(/\nfunction _showConfirmModal\([^)]*\)\s*\{[\s\S]*?\n\}/);
assert(match, '_showConfirmModal not found in app.js');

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
    doc.listeners.filter((l) => l.name === 'keydown').forEach((l) => l.fn(event));
    return event;
  };
  const opener = new El('button', doc);
  opener.isConnected = true;
  doc.body.appendChild(opener);
  opener.focus();
  const ctx = { document: doc, console };
  vm.createContext(ctx);
  vm.runInContext(match[0], ctx);
  const confirmed = [];
  const open = (opts) =>
    ctx._showConfirmModal(
      'Open elsewhere',
      'Already open.',
      'Take over',
      () => confirmed.push(1),
      opts,
    );
  return { doc, press, opener, open, confirmed };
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
  assert(named && named.innerHTML === 'Open elsewhere', 'title names the dialog');
  assert(described && described.innerHTML === 'Already open.', 'body describes the dialog');
  assert.strictEqual(doc.activeElement, buttonNamed(doc, 'confirm-modal-ok'));
  assert.strictEqual(buttonNamed(doc, 'confirm-modal-ok').type, 'button');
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

// A destructive confirmation starts on Cancel and is an alertdialog.
{
  const { doc, open } = setup();
  open({ cancelFirst: true });
  assert(
    doc.body.all().find((e) => e.attrs.role === 'alertdialog'),
    'destructive box is an alertdialog',
  );
  assert.strictEqual(doc.activeElement, buttonNamed(doc, 'confirm-modal-cancel'));
}

// Focus is not restored to an opener that left the page (a re-render replaced it).
{
  const { doc, press, open, opener } = setup();
  open({ cancelFirst: true });
  opener.isConnected = false;
  press('Escape');
  assert.notStrictEqual(doc.activeElement, opener);
}

console.log('confirm_modal_a11y: all assertions passed');
