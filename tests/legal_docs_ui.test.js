'use strict';

// The Terms and Privacy feature: the first-run notice, the About dialog's Legal
// row and the document viewer.
//
// No browser or jsdom here. legal-docs.js is a plain IIFE over a small DOM
// surface, so a focused shim is enough to run the real file and inspect what it
// builds. If the notice or the About wiring is deleted the assertions fail.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'legal-docs.js'),
  'utf8',
);

// ── DOM shim ──────────────────────────────────────────────────────────────
function makeDom() {
  const state = { activeElement: null };
  const byId = {};
  const appended = [];

  class FakeEl {
    constructor(tag) {
      this.tag = tag;
      this._text = '';
      this.className = '';
      this.children = [];
      this._attrs = {};
      this.id = '';
      this.inert = false;
      this._listeners = {};
      this._removed = false;
      const self = this;
      this.classList = {
        add(c) {
          const parts = self.className.split(' ').filter(Boolean);
          if (!parts.includes(c)) parts.push(c);
          self.className = parts.join(' ');
        },
        remove(c) {
          self.className = self.className
            .split(' ')
            .filter((p) => p && p !== c)
            .join(' ');
        },
        contains(c) {
          return self.className.split(' ').includes(c);
        },
      };
    }
    appendChild(child) {
      this.children.push(child);
      return child;
    }
    setAttribute(k, v) {
      this._attrs[k] = String(v);
    }
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(this._attrs, k) ? this._attrs[k] : null;
    }
    removeAttribute(k) {
      delete this._attrs[k];
    }
    addEventListener(type, fn) {
      (this._listeners[type] || (this._listeners[type] = [])).push(fn);
    }
    removeEventListener() {}
    dispatch(type, event) {
      (this._listeners[type] || []).forEach((fn) => fn(event));
    }
    focus() {
      state.activeElement = this;
    }
    remove() {
      this._removed = true;
      const i = appended.indexOf(this);
      if (i >= 0) appended.splice(i, 1);
    }
    set textContent(v) {
      this._text = String(v == null ? '' : v);
      this.children = [];
    }
    get textContent() {
      return this._text;
    }
    querySelector() {
      return null;
    }
    querySelectorAll() {
      return [];
    }
    get isConnected() {
      return !this._removed;
    }
  }

  const body = new FakeEl('body');
  body.appendChild = (el) => {
    body.children.push(el);
    appended.push(el);
    return el;
  };

  // A background pane that must become inert while the notice is up.
  const appRoot = new FakeEl('div');
  appRoot.id = 'app';
  body.children.push(appRoot);

  function getElementById(id) {
    return byId[id] || null;
  }
  function register(el) {
    byId[el.id] = el;
    return el;
  }

  const document = {
    readyState: 'complete',
    createElement: (tag) => new FakeEl(tag),
    body,
    get activeElement() {
      return state.activeElement;
    },
    getElementById,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    contains: (el) => !!el && !el._removed,
  };

  return { document, body, appended, byId, register, state, FakeEl, appRoot };
}

function walk(el, visit) {
  visit(el);
  (el.children || []).forEach((c) => walk(c, visit));
}

function findByClass(root, cls) {
  let found = null;
  walk(root, (el) => {
    if (!found && (el.className || '').split(' ').includes(cls)) found = el;
  });
  return found;
}

function findByText(root, text) {
  let found = null;
  walk(root, (el) => {
    if (!found && el.textContent === text) found = el;
  });
  return found;
}

function findByAttr(root, attr, value) {
  let found = null;
  walk(root, (el) => {
    if (!found && el.getAttribute(attr) === value) found = el;
  });
  return found;
}

// ── Harness ───────────────────────────────────────────────────────────────
function load(opts) {
  const dom = makeDom();
  const aboutRow = dom.document.createElement('div');
  aboutRow.id = 'about-legal-links';
  dom.register(aboutRow);
  const settingsRow = dom.document.createElement('div');
  settingsRow.id = 'settings-legal-links';
  dom.register(settingsRow);

  const calls = [];
  const notices = { acknowledged: false };

  function fetch(url, init) {
    calls.push({ url, method: (init && init.method) || 'GET' });
    if (url === '/api/terms-notice') {
      if (opts && opts.failStatus) return Promise.resolve({ ok: false, status: 500 });
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ...notices }) });
    }
    if (url === '/api/terms-notice/acknowledge') {
      notices.acknowledged = true;
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ acknowledged: true }) });
    }
    if (url.indexOf('/api/legal/') === 0) {
      return Promise.resolve({ ok: true, text: () => Promise.resolve('# doc\n') });
    }
    return Promise.reject(new Error('unexpected ' + url));
  }

  const timers = [];
  const ctx = vm.createContext({
    document: dom.document,
    window: {},
    fetch: fetch,
    setTimeout: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    console,
    Promise,
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    JSON,
    Math,
    Date,
    RegExp,
    encodeURIComponent,
  });
  vm.runInContext(SOURCE, ctx, { filename: 'legal-docs.js' });

  return { dom, ctx, calls, notices, timers, aboutRow, settingsRow };
}

async function settle(times = 4) {
  for (let i = 0; i < times; i++) await new Promise((r) => setImmediate(r));
}

function runTimers(h) {
  // The notice is offered after a 3s delay; fire it now.
  const pending = h.timers.splice(0);
  pending.forEach((fn) => fn());
}

// ── Tests ─────────────────────────────────────────────────────────────────
(async () => {
  // 1. About dialog Legal row is populated with all five documents.
  {
    const h = load();
    await settle();
    assert.strictEqual(
      h.aboutRow.children.length,
      5,
      'About dialog Legal row has exactly five links',
    );
    const names = h.aboutRow.children.map((c) => c.getAttribute('data-legal-doc'));
    assert.deepStrictEqual(
      names.sort(),
      ['LICENSE', 'NOTICE', 'PRIVACY.md', 'TERMS.md', 'TRADEMARKS.md'],
      'About Legal row links to the five shipped documents',
    );
    assert.ok(h.aboutRow.getAttribute('data-wired') === '1', 'About row is wired once');
    assert.strictEqual(h.settingsRow.children.length, 5, 'Settings Legal row is populated too');
  }

  // 2. The first-run notice is built with the required title, links and a11y.
  {
    const h = load();
    await settle();
    runTimers(h);
    await settle();

    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('confirm-modal-overlay'),
    );
    assert.ok(overlay, 'a modal overlay was opened on first run');

    const box = findByClass(overlay, 'confirm-modal-box');
    assert.ok(box, 'notice box exists');
    assert.strictEqual(box.getAttribute('role'), 'dialog', 'notice is a dialog');
    assert.strictEqual(box.getAttribute('aria-modal'), 'true', 'notice is modal');
    assert.strictEqual(
      box.getAttribute('aria-labelledby'),
      'terms-notice-title',
      'notice is labelled by its title',
    );

    const title = findByText(overlay, "AI Gator's Terms of Use and Privacy Policy");
    assert.ok(title, 'notice carries the required title');

    const terms = findByText(overlay, 'Terms of Use');
    const privacy = findByText(overlay, 'Privacy Policy');
    assert.ok(terms, 'notice links to Terms of Use');
    assert.ok(privacy, 'notice links to Privacy Policy');

    const ok = findByText(overlay, 'OK');
    assert.ok(ok, 'notice has an OK button');

    // Background content is inert while the notice is up.
    assert.strictEqual(h.dom.appRoot.inert, true, 'background is inert while the notice is open');

    // Escape closes it without acknowledging.
    overlay.dispatch('keydown', { key: 'Escape', preventDefault() {}, shiftKey: false });
    assert.ok(h.dom.appended.indexOf(overlay) === -1, 'Escape closes the notice');
    assert.ok(!h.calls.some((c) => c.method === 'POST'), 'Escape does not acknowledge the notice');
  }

  // 3. OK acknowledges through the dedicated endpoint and closes the notice.
  {
    const h = load();
    await settle();
    runTimers(h);
    await settle();

    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('confirm-modal-overlay'),
    );
    const ok = findByText(overlay, 'OK');
    ok.dispatch('click', { preventDefault() {} });
    await settle();

    assert.ok(
      h.calls.some((c) => c.method === 'POST' && c.url === '/api/terms-notice/acknowledge'),
      'OK posts to the terms-notice acknowledge endpoint',
    );
    assert.strictEqual(h.notices.acknowledged, true, 'acknowledgement recorded');
    assert.ok(h.dom.appended.indexOf(overlay) === -1, 'notice closes after acknowledging');
    assert.strictEqual(
      h.dom.appRoot.inert,
      false,
      'background is interactive again after acknowledging',
    );
  }

  // 4. An acknowledged notice is not shown on the next launch.
  {
    const h = load();
    // Simulate the stored flag by flipping it before init resolves.
    h.notices.acknowledged = true;
    await settle();
    runTimers(h);
    await settle();
    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('confirm-modal-overlay'),
    );
    assert.strictEqual(overlay, undefined, 'an acknowledged notice is not shown again');
  }

  // 5. Without a status endpoint the notice is skipped, not shown every launch.
  {
    const h = load({ failStatus: true });
    await settle();
    runTimers(h);
    await settle();
    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('confirm-modal-overlay'),
    );
    assert.strictEqual(overlay, undefined, 'no status means no notice');
  }

  console.log('legal-docs.test.js: all assertions passed');
})().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
