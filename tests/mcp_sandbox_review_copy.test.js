// The Review-access dialog says the reason a server is not sandboxed exactly once. The backend preview already puts
// "Why it is not sandboxed: …" in `lines`; the dialog must not add a second copy before the one host step.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'mcp_add_modal.js'), 'utf8');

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
async function openReview(preview) {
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
    window: {}, // no gatorShell.requestHostConsent: this is a backend-only instance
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
    lines: ['Command: open-computer-use mcp', 'Runs on this computer with your full user access.', 'Why it is not sandboxed: ' + reason],
    problems: [],
    approved: false,
  });
  const count = (text.match(/Why (?:it is not|not in the) sandbox/gi) || []).length;
  const reasonCount = text.split(reason).length - 1;
  assert.strictEqual(count, 1, 'the "why not sandboxed" line must appear once, not twice');
  assert.strictEqual(reasonCount, 1, 'the reason itself must not be repeated');
  // The one step on a backend with no desktop shell is the instruction to open the app; no dead consent button.
  assert.match(text, /needs the AI Gator desktop app|open the app/i);
});

test('a containable server still shows the sandbox review, never the host step', async () => {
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
