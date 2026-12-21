// A resume that fails while other agent tabs are open must still leave a Resume control.
// Runs the real shipped _genAgentStart with its collaborators stubbed.

const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'tp-generic-agent-terminal.js'),
  'utf8',
);
const start = SRC.indexOf('async function _genAgentStart(');
const end = SRC.indexOf('function _genAgentAttachTerminal');
const startFn = SRC.slice(start, end);

function run(order, opts) {
  const prompts = [];
  const messages = [];
  const state = {
    agent: 'claude',
    projectId: 'p',
    repoPath: '/r',
    order: [...order],
    sessions: {},
    seq: 0,
    termsEl: { appendChild() {} },
  };
  const box = () => ({ remove() {}, style: {} });
  const ctx = {
    _genAgentTerminals: { k: state },
    _caSessionKey: () => 'k',
    _genAgentEnsureTermsContainer: () => state,
    _genAgentHideStartPrompt() {},
    _genAgentHideLoadingState() {},
    _genAgentShowLoadingState() {},
    _genAgentLabel: (a) => a,
    _ocSpawnTerm() {},
    _ocFit() {},
    requestAnimationFrame: (cb) => cb(),
    _caHeadersAsync: async () => ({}),
    _ocFetch: async () => ({
      ok: false,
      json: async () => ({ detail: 'Session not found in this project.' }),
    }),
    _genAgentShowStartPrompt: (...a) => prompts.push(a),
    _genAgentActiveSess: () => null,
    _genAgentActivateSession() {},
    addMessage: (_r, m) => messages.push(m),
    document: { createElement: box },
    Promise,
    JSON,
  };
  vm.createContext(ctx);
  vm.runInContext(startFn + '\nthis._start = _genAgentStart;', ctx);
  return ctx._start('t', 'claude', 'p', '/r', opts).then(() => ({ prompts, messages }));
}

test('a failed resume with other tabs open offers Resume on the start prompt', async () => {
  const { prompts } = await run(['other'], { resumeId: 'stored-1' });
  assert.strictEqual(prompts.length, 1);
  assert.strictEqual(prompts[0][4], 'Session not found in this project.');
  assert.strictEqual(prompts[0][5], 'stored-1');
});

test('a failed new tab with other tabs open keeps the tabs and only reports the error', async () => {
  const { prompts, messages } = await run(['other'], { forceNew: true });
  assert.strictEqual(prompts.length, 0);
  assert.strictEqual(messages.length, 1);
});
