// Usage sharing UI: short notice that gates reporting, Settings opt-out, tooltip markup.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'usage-sharing.js'),
  'utf8',
);

class El {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.listeners = {};
    this.parent = null;
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.checked = false;
    this.disabled = false;
    this.classes = new Set();
    this.classList = {
      add: (c) => this.classes.add(c),
      remove: (c) => this.classes.delete(c),
    };
  }
  get tagName() {
    return this.tag.toUpperCase();
  }
  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this.attrs[name] = value;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  fire(type, event = {}) {
    (this.listeners[type] || []).forEach((fn) => fn({ preventDefault() {}, ...event }));
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  focus() {
    this.ownerDocument.activeElement = this;
  }
  walk(visit) {
    visit(this);
    this.children.forEach((c) => c.walk(visit));
  }
  querySelectorAll(selector) {
    assert.strictEqual(selector, 'button');
    const found = [];
    this.walk((n) => n !== this && n.tag === 'button' && found.push(n));
    return found;
  }
}

function setup(status) {
  const document = { activeElement: null, readyState: 'complete' };
  const make = (tag) => {
    const el = new El(tag);
    el.ownerDocument = document;
    return el;
  };
  document.body = make('body');
  document.createElement = make;
  const byId = {};
  for (const id of [
    'usage-sharing-section',
    'usage-sharing-toggle',
    'usage-sharing-status',
    'usage-sharing-tip-wrap',
  ]) {
    byId[id] = make('div');
    document.body.appendChild(byId[id]);
  }
  document.getElementById = (id) => byId[id] || null;
  document.querySelector = (selector) => {
    const cls = selector.slice(1);
    let hit = null;
    document.body.walk((n) => {
      if (!hit && n.className.split(' ').includes(cls)) hit = n;
    });
    return hit;
  };
  document.contains = () => true;
  document.addEventListener = () => {};

  const writes = [];
  const timers = [];
  const state = { acknowledged: false, enabled: true, ...status };
  const ctx = {
    document,
    Array,
    Object,
    JSON,
    Date,
    isNaN,
    Error,
    failWrites: false,
    clearTimeout() {},
    setTimeout(fn, ms) {
      timers.push({ fn, ms });
      return timers.length;
    },
    fetch: async (url, opts = {}) => {
      const method = opts.method || 'GET';
      if (method !== 'GET') {
        writes.push({ url, method, body: opts.body ? JSON.parse(opts.body) : null });
        if (ctx.failWrites) return { ok: false, status: 500, json: async () => ({}) };
        if (url.endsWith('/acknowledge')) state.acknowledged = true;
        if (url.endsWith('/enabled')) {
          state.enabled = JSON.parse(opts.body).enabled;
          state.status = state.enabled ? 'waiting' : 'paused';
        }
      }
      return { ok: true, status: 200, json: async () => ({ ...state }) };
    },
  };
  vm.runInNewContext(source, ctx);
  return { ctx, document, byId, writes, timers, state };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));
const WAITING = { available: true, status: 'waiting', last_sent_at: null };

function overlay(document) {
  return document.querySelector('.usage-notice-overlay');
}
function buttonByText(host, text) {
  return host.querySelectorAll('button').find((b) => b.textContent === text);
}

function textOf(node) {
  let out = node.textContent || '';
  node.children.forEach((c) => {
    out += ' ' + textOf(c);
  });
  return out;
}

(async () => {
  // Hidden when an admin has not made reporting available.
  let t = setup({ available: false, status: 'off', last_sent_at: null });
  await flush();
  assert.strictEqual(t.byId['usage-sharing-section'].hidden, true);
  t.timers[0].fn();
  assert.strictEqual(overlay(t.document), null, 'no notice when reporting is unavailable');

  // First run: the short notice is a title, one sentence and one OK. No fact list.
  t = setup(WAITING);
  await flush();
  assert.strictEqual(t.byId['usage-sharing-section'].hidden, false);
  t.timers[0].fn();
  let host = overlay(t.document);
  assert(host, 'notice opens on first run');
  const box = host.children[0];
  assert.strictEqual(box.attrs.role, 'dialog');
  assert.strictEqual(box.attrs['aria-modal'], 'true');
  assert.deepStrictEqual(
    host.querySelectorAll('button').map((b) => b.textContent),
    ['OK'],
  );
  const noticeText = textOf(host).replace(/\s+/g, ' ').trim();
  assert.strictEqual(
    noticeText,
    'AI Gator collects usage analytics To understand how AI Gator is used and improve it, it collects usage analytics. OK',
  );
  assert(!/sharepoint|mysql/i.test(noticeText), 'the notice names no backend');
  let rows = 0;
  host.walk((n) => (n.tag === 'dt' || n.tag === 'dd') && rows++);
  assert.strictEqual(rows, 0, 'the detail lives in the Settings tooltip, not the notice');

  // Esc closes without acknowledging, so the gate stays shut and the notice returns next launch.
  host.fire('keydown', { key: 'Escape' });
  assert.strictEqual(overlay(t.document), null);
  assert.strictEqual(t.writes.length, 0);
  assert.strictEqual(t.state.acknowledged, false);

  // OK records the acknowledgement on the server and closes.
  t = setup(WAITING);
  await flush();
  t.timers[0].fn();
  buttonByText(overlay(t.document), 'OK').fire('click');
  await flush();
  assert.strictEqual(overlay(t.document), null);
  assert.deepStrictEqual(t.writes, [
    { url: '/api/usage-sharing/acknowledge', method: 'POST', body: null },
  ]);
  assert.strictEqual(t.state.acknowledged, true);

  // If the acknowledgement cannot be saved the notice stays, because it is the gate.
  t = setup(WAITING);
  await flush();
  t.timers[0].fn();
  t.ctx.failWrites = true;
  buttonByText(overlay(t.document), 'OK').fire('click');
  await flush();
  assert(overlay(t.document), 'notice stays open when the acknowledgement fails');

  // Once acknowledged the notice does not return, and neither does it for an opt-out.
  t = setup({ ...WAITING, acknowledged: true });
  await flush();
  t.timers[0].fn();
  assert.strictEqual(overlay(t.document), null);
  t = setup({ ...WAITING, enabled: false, status: 'paused' });
  await flush();
  t.timers[0].fn();
  assert.strictEqual(overlay(t.document), null, 'no notice while opted out');

  // The Settings toggle reflects the saved choice and writes the opt-out.
  t = setup({ ...WAITING, acknowledged: true, enabled: false, status: 'paused' });
  await flush();
  const toggle = t.byId['usage-sharing-toggle'];
  assert.strictEqual(toggle.checked, false);
  assert(t.byId['usage-sharing-status'].textContent.startsWith('Off.'));
  toggle.checked = true;
  toggle.fire('change');
  await flush();
  assert.deepStrictEqual(t.writes, [
    { url: '/api/usage-sharing/enabled', method: 'PUT', body: { enabled: true } },
  ]);
  assert.strictEqual(toggle.checked, true);
  assert.strictEqual(toggle.disabled, false);
  toggle.checked = false;
  toggle.fire('change');
  await flush();
  assert.deepStrictEqual(t.writes[1].body, { enabled: false });
  assert(t.byId['usage-sharing-status'].textContent.startsWith('Off.'));

  // A failed write puts the toggle back.
  t.ctx.failWrites = true;
  toggle.checked = true;
  toggle.fire('change');
  await flush();
  assert.strictEqual(toggle.checked, false);

  // Turning reporting on before the notice was seen shows the notice, so the gate can open.
  t = setup({ ...WAITING, enabled: false, status: 'paused' });
  await flush();
  t.byId['usage-sharing-toggle'].checked = true;
  t.byId['usage-sharing-toggle'].fire('change');
  await flush();
  assert(overlay(t.document), 'notice opens when re-enabling before it was acknowledged');

  // Escape dismisses the tooltip without moving focus; leaving the control brings it back.
  const tip = t.byId['usage-sharing-tip-wrap'];
  tip.fire('keydown', { key: 'Escape' });
  assert(tip.classes.has('dismissed'));
  tip.fire('focusout');
  assert(!tip.classes.has('dismissed'));

  // Status text never names the storage backend.
  for (const status of ['waiting', 'delayed', 'signin', 'sent', 'paused']) {
    t = setup({
      available: true,
      status,
      acknowledged: true,
      last_sent_at: '2026-11-10T09:42:00+00:00',
    });
    await flush();
    const line = t.byId['usage-sharing-status'].textContent;
    assert(line.length > 0, status + ' has text');
    assert(line.includes('Last report'), status + ' shows the last report time');
    assert(!/sharepoint|mysql/i.test(line), status + ' text does not name a backend');
  }

  // Settings markup: the toggle is not locked and a keyboard-reachable tooltip holds the detail.
  const html = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'index.html'), 'utf8');
  const section = html.slice(html.indexOf('id="usage-sharing-section"'));
  const sectionEnd = section.slice(0, section.indexOf('<!-- Browser Engine -->'));
  const input = sectionEnd.match(/<input[^>]*id="usage-sharing-toggle"[^>]*>/)[0];
  assert(!/\sdisabled[\s>]/.test(input), 'the opt-out toggle is not locked');
  assert(!/sharepoint|mysql/i.test(sectionEnd));
  assert(!sectionEnd.includes('usage-sharing-review'), 'no review button');
  const info = sectionEnd.match(/<button[^>]*id="usage-sharing-info"[^>]*>/)[0];
  assert(/type="button"/.test(info) && !/tabindex="-1"/.test(info), 'info control is focusable');
  assert(/aria-describedby="usage-sharing-tip"/.test(info));
  assert(/id="usage-sharing-tip"[^>]*role="tooltip"/.test(sectionEnd));
  const tipText = sectionEnd
    .slice(sectionEnd.indexOf('id="usage-sharing-tip"'))
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ');
  for (const fact of [
    'What is sent',
    'Account info',
    'A random ID for this install',
    'Your operating system and AI Gator version',
    'Counts of messages, tokens, errors, and the features, tools and AI model families you use',
    'Never sent Your messages, prompts, files or paths.',
  ]) {
    assert(tipText.includes(fact), 'tooltip says: ' + fact);
  }
  const css = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'style.css'), 'utf8');
  assert(/\.usage-tip-wrap:focus-within \.usage-tip/.test(css), 'tooltip also opens on focus');
  assert(/\.usage-tip-wrap:hover \.usage-tip/.test(css), 'tooltip opens on hover');

  console.log('usage_sharing_ui ok');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
