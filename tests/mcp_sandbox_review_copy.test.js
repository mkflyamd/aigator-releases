// The Review-access dialog says the reason a server is not sandboxed exactly once. The backend preview already puts
// "Why it runs here and not in the sandbox: …" in `lines`; the dialog must not add a second copy before the one host step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'),
  'utf8',
);

function element(tag) {
  const node = {
    tag,
    children: [],
    textContent: '',
    className: '',
    style: {},
    attrs: {},
    disabled: false,
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      this.children = this.children.filter((c) => c !== child);
      return child;
    },
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    addEventListener() {},
    focus() {},
  };
  Object.defineProperty(node, 'firstChild', { get: () => node.children[0] || null });
  return node;
}

function allText(node, out = []) {
  if (node.textContent) out.push(node.textContent);
  (node.children || []).forEach((c) => allText(c, out));
  return out;
}

// Run the module with just enough DOM for the review dialog, a preview response, and no desktop shell (so the host
// consent step is the "open the app" note).
async function openReview(preview, shell) {
  const root = element('div');
  const context = {
    document: {
      createElement: (tag) => element(tag),
      createTextNode: (t) => ({ textContent: t, children: [] }),
      getElementById: (id) => (id === 'mcp-modal-root' ? root : null),
      addEventListener() {},
      removeEventListener() {},
      activeElement: null,
      body: element('body'),
    },
    window: shell ? { gatorShell: shell } : {}, // no gatorShell: a backend-only instance
    fetch: async () => ({ ok: true, json: async () => preview }),
    console,
    Set,
    Map,
    setTimeout,
    clearTimeout,
  };
  context.window.document = context.document;
  vm.createContext(context);
  vm.runInContext(source, context);
  context.window.openMcpSandboxReviewModal({ id: 's1', name: 'Shell', transport: 'stdio' }, {});
  // let the preview fetch chain resolve and the dialog render
  for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
  return { root, text: allText(root).join('\n'), window: context.window };
}

test('a host-only server shows its "not sandboxed" reason once, then the host step', async () => {
  const reason = 'Windows will not let the sandbox reach something this server needs.';
  const { text } = await openReview({
    contained: false,
    reason,
    declaration: {},
    lines: [
      'Command: open-computer-use mcp',
      'Runs on this computer with your full user access.',
      'Why it runs here and not in the sandbox: ' + reason,
    ],
    problems: [],
    approved: false,
    launch: { state: 'needs_host', reason, host_consent_available: false },
  });
  const count = (text.match(/Why it runs here and not in the sandbox/gi) || []).length;
  const reasonCount = text.split(reason).length - 1;
  assert.strictEqual(count, 1, 'the "why not sandboxed" line must appear once, not twice');
  assert.strictEqual(reasonCount, 1, 'the reason itself must not be repeated');
  // The one step on a backend with no desktop shell is the instruction to open the app; no dead consent button.
  assert.match(text, /needs the AI Gator desktop app|open the app/i);
});

test('the canonical host state wins over contradictory legacy preview fields', async () => {
  const reason = 'The current launch requires host access.';
  const { text } = await openReview({
    contained: true,
    reason: 'legacy contained reason',
    declaration: {},
    lines: ['Command: open-computer-use mcp', 'Runs on this computer with your full user access.'],
    problems: [],
    approved: true,
    launch: { state: 'needs_host', reason, host_consent_available: false },
  });
  assert.match(text, new RegExp(reason));
  assert.match(text, /needs the AI Gator desktop app|open the app/i);
  assert.doesNotMatch(text, /Folders it can read|Can reach the internet|\bApprove\b/);
});

test('the canonical review state wins over contradictory legacy preview fields', async () => {
  const { text } = await openReview({
    contained: false,
    reason: 'legacy host reason',
    declaration: {},
    lines: ['Command: npx some-pkg'],
    problems: [],
    approved: true,
    launch: {
      state: 'needs_review',
      reason: 'Review before first start.',
      host_consent_available: false,
    },
  });
  assert.match(text, /Review before first start/);
  assert.doesNotMatch(text, /Allow on this computer|legacy host reason/);
});

test('a policy-blocked server is not described as ready for sandbox launch', async () => {
  const reason = 'Administrator policy prevents this server from starting.';
  const { text } = await openReview({
    contained: true,
    reason: '',
    declaration: {},
    lines: ['Command: npx some-pkg', 'Files it can read: only what it is installed with'],
    problems: [],
    approved: true,
    launch: { state: 'blocked', reason, host_consent_available: false },
  });
  assert.match(text, new RegExp(reason));
  assert.doesNotMatch(
    text,
    /will run in a sandbox|Folders it can read|Allow on this computer|\bApprove\b/,
  );
});

test('a connecting server is described as starting without offering another launch action', async () => {
  const { text } = await openReview({
    contained: true,
    reason: '',
    declaration: {},
    lines: ['Command: npx some-pkg'],
    problems: [],
    approved: true,
    launch: { state: 'connecting', reason: '', host_consent_available: false },
  });
  assert.match(text, /server is starting/i);
  assert.doesNotMatch(
    text,
    /Folders it can read|Can reach the internet|Allow on this computer|\\bApprove\\b/,
  );
});

test('a connected host server is not mislabeled as sandboxed', async () => {
  const { text } = await openReview({
    contained: false,
    reason: 'it runs a local server on a port',
    declaration: {},
    lines: ['Command: uvx workspace-mcp', 'Runs on this computer with your full user access.'],
    problems: [],
    approved: false,
    launch: { state: 'connected', reason: '', host_consent_available: false },
  });
  assert.match(text, /Runs on this computer with your full user access/);
  assert.doesNotMatch(text, /approved to run in a sandbox|not currently ready/i);
});

test('a containable server from an older backend still shows the sandbox review', async () => {
  const { text } = await openReview({
    contained: true,
    reason: '',
    declaration: {},
    lines: ['Command: npx some-pkg', 'Files it can read: only what it is installed with'],
    problems: [],
    approved: false,
  });
  assert.match(text, /will run in a sandbox/i);
  assert.doesNotMatch(text, /not sandboxed/i);
});

function findAll(node, pred, out = []) {
  if (pred(node)) out.push(node);
  (node.children || []).forEach((c) => findAll(c, pred, out));
  return out;
}

test('with the desktop shell, a host-only server offers an enabled native approval button and no error', async () => {
  const { root, text } = await openReview(
    {
      contained: false,
      declaration: {},
      lines: ['Runs on this computer with your full user access.'],
      problems: [],
      launch: {
        state: 'needs_host',
        reason: 'Windows will not let the sandbox reach something this server needs.',
        host_consent_available: true,
      },
    },
    { requestHostConsent: async () => ({ ok: true }) },
  );
  assert.ok(!/Network error/.test(text), text);
  const buttons = findAll(
    root,
    (n) => n.tag === 'button' && /Allow on this computer/.test(n.textContent),
  );
  assert.strictEqual(buttons.length, 1, text);
  assert.strictEqual(buttons[0].disabled, false);
});

test('a user-disabled server is described as off in the review dialog, not as one that did not start', async () => {
  const { text } = await openReview({
    contained: true,
    declaration: {},
    lines: ['Command: npx some-pkg'],
    problems: [],
    approved: true,
    launch: { state: 'disabled', reason: '', host_consent_available: false },
  });
  assert.match(text, /\bis off\b|\bswitched off\b/i);
  assert.doesNotMatch(text, /did not start/i);
});
