'use strict';

// The Terms and Privacy feature: the About dialog's Legal row, the Settings
// row and the document viewer. The Terms are accepted on the Windows installer
// page, so there is no in-app first-run notice to test.
//
// No browser or jsdom here. legal-docs.js is a plain IIFE over a small DOM
// surface, so a focused shim is enough to run the real file and inspect what it
// builds. If the About wiring or the viewer is deleted the assertions fail.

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

  function fetch(url, init) {
    calls.push({ url, method: (init && init.method) || 'GET' });
    if (url.indexOf('/api/legal/') === 0) {
      return Promise.resolve({ ok: true, text: () => Promise.resolve('# doc\n') });
    }
    return Promise.reject(new Error('unexpected ' + url));
  }

  const ctx = vm.createContext({
    document: dom.document,
    window: {},
    fetch: fetch,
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

  return { dom, ctx, calls, aboutRow, settingsRow };
}

async function settle(times = 4) {
  for (let i = 0; i < times; i++) await new Promise((r) => setImmediate(r));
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

  // 2. No first-run notice: init only wires the two rows and fetches no status.
  {
    const h = load();
    await settle();
    assert.ok(!h.calls.some((c) => c.url === '/api/terms-notice'), 'no terms status is fetched');
    assert.ok(!h.calls.some((c) => c.method === 'POST'), 'nothing is acknowledged on start-up');
    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('confirm-modal-overlay'),
    );
    assert.strictEqual(overlay, undefined, 'no notice is opened on start-up');
    assert.strictEqual(h.dom.appRoot.inert, false, 'background is never made inert');
  }

  // 3. A Legal link opens the document viewer and reads the allow-listed name.
  {
    const h = load();
    await settle();
    const terms = h.aboutRow.children.find((c) => c.getAttribute('data-legal-doc') === 'TERMS.md');
    terms.dispatch('click', { preventDefault() {} });
    await settle();

    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('legal-viewer-overlay'),
    );
    assert.ok(overlay, 'the viewer overlay was opened');
    const box = findByClass(overlay, 'legal-viewer-box');
    assert.ok(box, 'viewer box exists');
    assert.strictEqual(box.getAttribute('role'), 'dialog', 'viewer is a dialog');
    assert.strictEqual(box.getAttribute('aria-modal'), 'true', 'viewer is modal');
    assert.ok(
      h.calls.some((c) => c.url === '/api/legal/TERMS.md'),
      'the viewer fetched the chosen document',
    );

    const close = findByText(overlay, 'Close');
    close.dispatch('click', { preventDefault() {} });
    assert.ok(h.dom.appended.indexOf(overlay) === -1, 'Close removes the viewer');
  }

  // 4. Only the five shipped names can be opened.
  {
    const h = load();
    await settle();
    h.ctx.window.GatorLegal.openDoc('SECRET.txt');
    const overlay = h.dom.appended.find((el) =>
      (el.className || '').split(' ').includes('legal-viewer-overlay'),
    );
    assert.strictEqual(overlay, undefined, 'a name outside the allow-list opens nothing');
  }

  console.log('legal-docs.test.js: all assertions passed');
})().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
