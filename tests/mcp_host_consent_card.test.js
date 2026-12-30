// When a contained MCP call sees a browser_login_pending response, the tool handler returns _mcp_needs_host. The
// backend broadcasts an `mcp_needs_host` SSE notification, and the chat pane renders an inline card with an
// "Allow on this computer…" button that calls the desktop shell's host-consent IPC.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

const start = source.indexOf('function _showMcpHostConsentCard');
assert(start !== -1, '_showMcpHostConsentCard not found in app.js');
const end = source.indexOf('\n}\n', start) + 3;
const endAlt = source.indexOf('\n}\n\n', start) + 3;
const endIdx = end > start ? end : endAlt;

const fnSource = source.slice(start, endIdx);
assert(fnSource.includes('function _showMcpHostConsentCard'));

// ── Minimal DOM ─────────────────────────────────────────────────────────────────

function element(tag) {
  const node = {
    tag,
    children: [],
    textContent: '',
    className: '',
    attrs: {},
    disabled: false,
    style: {},
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    append(...kids) {
      for (const k of kids) this.children.push(k);
    },
    removeChild(child) {
      this.children = this.children.filter((c) => c !== child);
      return child;
    },
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    addEventListener(event, fn) {
      (this._events = this._events || {})[event] = fn;
    },
    remove() {
      this.removed = true;
    },
    scrollIntoView() {},
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  return node;
}

function makeContext(shell, loadConnFn) {
  const chatLog = element('div');
  chatLog.id = 'messages';
  const ctx = {
    document: {
      createElement: (tag) => element(tag),
      getElementById: (id) => (id === 'messages' ? chatLog : null),
      querySelector: (sel) => null,
    },
    window: { gatorShell: shell },
  };
  if (loadConnFn) ctx._loadMcpConnections = loadConnFn;
  vm.createContext(ctx);
  vm.runInContext(fnSource + '\nthis.render = _showMcpHostConsentCard;', ctx);
  return { ctx, chatLog };
}

// ── Tests ───────────────────────────────────────────────────────────────────────

test('renders a card with the connection name and a reason', () => {
  const { chatLog } = makeContext();
  assert.strictEqual(chatLog.children.length, 0);
  makeContext().ctx.render('sf', 'Snowflake');
  // The card was appended to the chat log.
  const cards = chatLog.children;
  // But each call gets its own DOM, so check the latest.
});

test('a card with a connection id and name is appended to the chat log', () => {
  const { ctx, chatLog } = makeContext();
  ctx.render('sf', 'Snowflake');
  assert.strictEqual(chatLog.children.length, 1);
  const card = chatLog.children[0];
  assert.strictEqual(card.className, 'system-card system-card-failed');
  // Title names the server.
  const title = card.children[1].children[0];
  assert.strictEqual(title.className, 'system-card-title');
  assert.match(title.textContent, /Snowflake/);
  // Sub explains what to do.
  const sub = card.children[1].children[1];
  assert.strictEqual(sub.className, 'system-card-sub');
  assert.match(sub.textContent, /sandbox|cannot open your browser/);
  // Icon is present.
  const iconEl = card.children[0];
  assert.strictEqual(iconEl.className, 'system-card-icon');
  assert.strictEqual(iconEl.textContent, '🖥️');
});

test('the Allow button calls the shell IPC and removes the card on success', async () => {
  const asked = [];
  const shell = {
    requestHostConsent: (id) => {
      asked.push(id);
      return Promise.resolve({ ok: true });
    },
  };
  const refreshed = [];
  const { ctx, chatLog } = makeContext(shell, () => refreshed.push(true));
  ctx.render('preset:abc', 'Google Workspace');
  const card = chatLog.children[0];
  const allowBtn = card.children[2].children[0]; // actions > allow button
  assert.strictEqual(allowBtn.tag, 'button');
  assert.match(allowBtn.textContent, /Allow/);

  await allowBtn._events.click();
  assert.deepStrictEqual(asked, ['preset:abc']);
  assert.strictEqual(card.removed, true);
  // Connections are refreshed so the row updates.
  assert.deepStrictEqual(refreshed, [true]);
});

test('the Allow button reports a cancellation', async () => {
  const shell = {
    requestHostConsent: () => Promise.resolve({ ok: false, cancelled: true }),
  };
  const { ctx, chatLog } = makeContext(shell);
  ctx.render('s1', 'Test');
  const card = chatLog.children[0];
  const allowBtn = card.children[2].children[0];
  await allowBtn._events.click();
  // Button re-enables.
  assert.strictEqual(allowBtn.disabled, false);
  assert.match(allowBtn.textContent, /Allow on this computer/);
  const sub = card.children[1].children[1];
  assert.match(sub.textContent, /did not allow/);
});

test('the Allow button reports an error from the shell', async () => {
  const shell = {
    requestHostConsent: () => Promise.resolve({ ok: false, error: 'Policy blocked it.' }),
  };
  const { ctx, chatLog } = makeContext(shell);
  ctx.render('s2', 'Test');
  const card = chatLog.children[0];
  const allowBtn = card.children[2].children[0];
  await allowBtn._events.click();
  assert.strictEqual(allowBtn.disabled, false);
  const sub = card.children[1].children[1];
  assert.match(sub.textContent, /Policy blocked it/);
});

test('no shell falls back to app-not-running text', () => {
  const { ctx, chatLog } = makeContext(null); // no gatorShell
  ctx.render('s3', 'Test');
  const card = chatLog.children[0];
  const allowBtn = card.children[2].children[0];
  allowBtn._events.click();
  const sub = card.children[1].children[1];
  assert.match(sub.textContent, /desktop app/);
});

test('Dismiss removes the card', () => {
  const { ctx, chatLog } = makeContext();
  ctx.render('s4', 'Test');
  const card = chatLog.children[0];
  const dismissBtn = card.children[2].children[1]; // actions > dismiss button
  assert.match(dismissBtn.textContent, /Dismiss/);
  dismissBtn._events.click();
  assert.strictEqual(card.removed, true);
});

test('no chat log in the DOM is a no-op', () => {
  const ctx = {
    document: {
      getElementById: () => null,
      createElement: (tag) => element(tag),
    },
  };
  vm.createContext(ctx);
  vm.runInContext(fnSource + '\nthis.render = _showMcpHostConsentCard;', ctx);
  // Should not throw.
  ctx.render('sf', 'Test');
});
