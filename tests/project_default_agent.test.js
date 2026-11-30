// The "+" menu's default-agent choice and removing the open project change shared state; each must
// move as one transition, not leave the default, badge and remount agent disagreeing.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '..', 'web', 'static', name), 'utf8');
const codeAgent = read('tp-code-agent.js');
const terminal = read('tp-generic-agent-terminal.js');

function extract(source, header) {
  const start = source.indexOf(header);
  assert(start >= 0, header + ' not found');
  const end = source.indexOf('\n}\n', start);
  return source.slice(start, end + 3);
}

function sandbox(extra = {}) {
  const calls = { started: [], remembered: [], detached: [], puts: [] };
  const ctx = {
    console,
    calls,
    _genAgentTerminals: {},
    _caSessionKey: () => '_shared',
    _caProjects: [{ name: 'app', agent: 'claude' }],
    _caProjectAgent: (p) => (p && p.agent) || 'opencode-bare',
    _caHeadersAsync: async () => ({}),
    _caFetchWithCsrfRetry: async (url, init) => {
      calls.puts.push({ url, body: JSON.parse(init.body) });
      return { ok: ctx.saveOk !== false };
    },
    saveOk: true,
    ...extra,
  };
  vm.createContext(ctx);
  vm.runInContext(extract(terminal, 'function _genAgentFolder('), ctx);
  vm.runInContext(extract(terminal, 'async function _genAgentNewSession('), ctx);
  vm.runInContext(extract(codeAgent, 'async function _caRememberProjectAgent('), ctx);
  return ctx;
}

const mountTerminalState = (ctx, agent = 'claude') => {
  ctx._genAgentTerminals._shared = { agent, projectId: 'app', repoPath: 'C:/repo' };
};

(async () => {
  // A successful start plus a saved choice moves the default everywhere at once.
  {
    const ctx = sandbox();
    mountTerminalState(ctx);
    ctx._genAgentStart = async () => true;
    assert.strictEqual(await ctx._genAgentNewSession('t1', 'codex'), true);
    assert.deepStrictEqual(ctx.calls.puts[0].body, { name: 'app', agent: 'codex' });
    assert.strictEqual(ctx._genAgentTerminals._shared.agent, 'codex', 'remount agent follows');
    assert.strictEqual(ctx._caProjects[0].agent, 'codex', 'project model and badge follow');
  }

  // A failed start never saves or changes the default.
  {
    const ctx = sandbox();
    mountTerminalState(ctx);
    ctx._genAgentStart = async () => false;
    await ctx._genAgentNewSession('t1', 'codex');
    assert.strictEqual(ctx.calls.puts.length, 0, 'nothing persisted');
    assert.strictEqual(ctx._genAgentTerminals._shared.agent, 'claude');
    assert.strictEqual(ctx._caProjects[0].agent, 'claude');
  }

  // A failed save leaves the running tab but keeps the old default in every place.
  {
    const ctx = sandbox();
    mountTerminalState(ctx);
    ctx.saveOk = false;
    ctx._genAgentStart = async () => true;
    await ctx._genAgentNewSession('t1', 'codex');
    assert.strictEqual(ctx._genAgentTerminals._shared.agent, 'claude');
    assert.strictEqual(ctx._caProjects[0].agent, 'claude');
  }

  // A plain shell is never the project default.
  {
    const ctx = sandbox();
    mountTerminalState(ctx);
    ctx._genAgentStart = async () => true;
    await ctx._genAgentNewSession('t1', 'terminal');
    assert.strictEqual(ctx.calls.puts.length, 0);
    assert.strictEqual(ctx._genAgentTerminals._shared.agent, 'claude');
  }

  // The tab moved to another project while the save was in flight: do not retarget it.
  {
    const ctx = sandbox();
    mountTerminalState(ctx);
    ctx._genAgentStart = async () => true;
    const pending = ctx._genAgentNewSession('t1', 'codex');
    ctx._genAgentTerminals._shared = { agent: 'crush', projectId: 'other', repoPath: 'C:/x' };
    await pending;
    assert.strictEqual(ctx._genAgentTerminals._shared.agent, 'crush');
  }

  // Removing the open project forces the switch, so its terminals detach even though the active
  // name already moved to the successor (or null) when the project list reloaded.
  {
    const detached = [];
    const ctx = {
      document: { querySelector: () => null, getElementById: () => null },
      _activeTabId: 'tab1',
      _caActiveProject: 'next',
      _caProjects: [{ name: 'next', repo_path: 'C:/next' }],
      _genAgentDetachAllForTab: (id) => detached.push(id),
      _caRenderPane() {},
      _caRenderProjectSwitcher() {},
      _caRefreshSourceControl() {},
      _caSetLeftView() {},
      _caStoredLeftView: () => 'history',
      _caActiveFolder: (project) => project.repo_path,
      _caHeadersAsync: async () => ({}),
      fetch: async () => ({}),
      _caShowAgentStartOrTerminal: (...a) => detached.push(['start', a[2]]),
    };
    vm.createContext(ctx);
    vm.runInContext(extract(codeAgent, 'function _caSetActiveProject('), ctx);
    ctx._caSetActiveProject('next');
    assert.deepStrictEqual(detached, [['start', 'C:/next']], 'same project: nothing detaches');
    detached.length = 0;
    ctx._caSetActiveProject('next', { force: true });
    assert.deepStrictEqual(detached, ['tab1', ['start', 'C:/next']]);
    detached.length = 0;
    ctx._caActiveProject = null;
    ctx._caSetActiveProject(null, { force: true });
    assert.deepStrictEqual(detached, ['tab1'], 'empty state: detach, no start prompt');
  }

  console.log('project_default_agent: all assertions passed');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
