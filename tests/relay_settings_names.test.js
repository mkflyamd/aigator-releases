// Agent messaging settings name agents the way their terminal tabs do, never with a hex id.
// The real functions are cut out of relay-settings.js and run against fake state.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
  path.join(__dirname, '..', 'web', 'static', 'relay-settings.js'),
  'utf8',
);

function fn(name) {
  const match = source.match(new RegExp(`  function ${name}\\([^)]*\\) \\{[\\s\\S]*?\\n  \\}`));
  assert(match, `${name} not found`);
  return match[0];
}

const code = [
  'baseName',
  'agentName',
  'agentState',
  'agentSummary',
  'sortedAgents',
  'agentShown',
  'agentCounts',
  'projectLabel',
  'pickerText',
  'endName',
  'untilText',
  'pausedReason',
]
  .map(fn)
  .join('\n');

function world(agents, tabs, ui) {
  const ctx = {
    state: { agents },
    ui: ui || { query: '', filter: 'all' },
    _genAgentTerminals: { k: { sessions: tabs || {} } },
    _genAgentLabel: (agent) => agent.charAt(0).toUpperCase() + agent.slice(1),
    Date,
  };
  vm.createContext(ctx);
  vm.runInContext(
    `${code};\nthis.api = { agentName, agentSummary, sortedAgents, agentShown, agentCounts, pickerText, endName, untilText, pausedReason };`,
    ctx,
  );
  return ctx.api;
}

const agent = (id, extra) => ({
  id: `pty:${id}`,
  name: '',
  project_id: 'aigator-releases',
  state: 'live',
  agent: 'claude',
  ...extra,
});

// the tab's own name wins
{
  const a = agent('aaaa1111', { name: 'session title' });
  const api = world([a], { aaaa1111: { label: 'Design head' } });
  assert.strictEqual(api.agentName(a), 'Design head');
}

// no tab: the session title, then "<Agent> session"
{
  const titled = agent('aaaa1111', { name: 'Fix the login bug' });
  const bare = agent('bbbb2222');
  const api = world([titled, bare]);
  assert.strictEqual(api.agentName(titled), 'Fix the login bug');
  assert.strictEqual(api.agentName(bare), 'Claude session');
}

// same name twice reads "Opus" and "Opus (2)"
{
  const first = agent('aaaa1111', { name: 'Opus' });
  const second = agent('bbbb2222', { name: 'Opus' });
  const api = world([first, second]);
  assert.strictEqual(api.agentName(first), 'Opus');
  assert.strictEqual(api.agentName(second), 'Opus (2)');
}

// no name shows a hex id
{
  const agents = [agent('a3267b7a'), agent('4da2bc70')];
  const api = world(agents);
  agents.forEach((a) => assert(!/[0-9a-f]{8}/.test(api.agentName(a)), api.agentName(a)));
}

// summary counts running, sleeping and blocked agents
{
  assert(/^No agents are open/.test(world([]).agentSummary()));
  const one = agent('aaaa1111', { name: 'Opus' });
  assert.strictEqual(
    world([one]).agentSummary(),
    '1 agent is open: 1 running, 0 sleeping. All accept messages.',
  );
  const sleeping = agent('bbbb2222', { name: 'Sonnet', state: 'suspended', opted_out: true });
  assert.strictEqual(
    world([one, sleeping]).agentSummary(),
    '2 agents are open: 1 running, 1 sleeping. 1 blocked.',
  );
}

// running first, then sleeping, then by name; the filter and search narrow the list
{
  const zed = agent('aaaa1111', { name: 'Zed' });
  const abe = agent('bbbb2222', { name: 'Abe', state: 'suspended' });
  const bob = agent('cccc3333', { name: 'Bob', opted_out: true });
  const plain = (v) => JSON.parse(JSON.stringify(v));
  const ids = (api) =>
    plain(
      api
        .sortedAgents()
        .filter(api.agentShown)
        .map((a) => a.id),
    );
  assert.deepStrictEqual(ids(world([abe, zed, bob])), [bob.id, zed.id, abe.id]);
  const sleepingOnly = world([zed, abe, bob], null, { query: '', filter: 'Sleeping' });
  assert.deepStrictEqual(ids(sleepingOnly), [abe.id]);
  const blockedOnly = world([zed, abe, bob], null, { query: '', filter: 'Blocked' });
  assert.deepStrictEqual(ids(blockedOnly), [bob.id]);
  const searched = world([zed, abe, bob], null, { query: ' ZE', filter: 'all' });
  assert.deepStrictEqual(ids(searched), [zed.id]);
  assert.deepStrictEqual(plain(world([zed, abe, bob]).agentCounts()), {
    all: 3,
    Running: 2,
    Sleeping: 1,
    Blocked: 1,
  });
}

// the picker names the project only when agents from several projects are open
{
  const one = agent('aaaa1111', { name: 'Opus' });
  const same = agent('bbbb2222', { name: 'Sonnet' });
  const other = agent('cccc3333', { name: 'Memory leak', project_id: 'other-project' });
  assert.strictEqual(world([one, same]).pickerText(one), 'Opus');
  const api = world([one, same, other]);
  assert.strictEqual(api.pickerText(other), 'Memory leak · other-project');
  assert.strictEqual(api.pickerText(one), 'Opus · aigator-releases');
}

// a pair's end shows the live name while open, else the stored name, else a plain fallback
{
  const open = agent('aaaa1111', { name: 'Opus' });
  const api = world([open]);
  assert.strictEqual(api.endName({ id: open.id, name: 'old' }), 'Opus');
  assert.strictEqual(api.endName({ id: 'pty:gone', name: 'Memory leak' }), 'Memory leak (closed)');
  assert.strictEqual(api.endName({ id: 'pty:gone', name: '' }), 'Closed agent');
}

// pause reasons read as sentences
{
  const api = world([]);
  assert.strictEqual(api.pausedReason({ paused: 'limit_reached' }), 'Hourly limit reached');
  assert.strictEqual(api.pausedReason({ paused: 'repeated' }), 'Same message sent several times');
}

// the deadline names tomorrow when it is not today
{
  const api = world([]);
  const now = new Date();
  const laterToday = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59);
  const nextDay = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 30);
  assert(!/tomorrow/.test(api.untilText(laterToday.toISOString())));
  assert(/^tomorrow /.test(api.untilText(nextDay.toISOString())));
}

// a settings file that cannot be read locks the switch off and says why
{
  const el = (tag, props, ...kids) => ({
    tag,
    props: props || {},
    kids,
    setAttribute() {},
    addEventListener() {},
  });
  const walk = (node, found = []) => {
    if (node.tag) found.push(node);
    node.kids.forEach((kid) => walk(kid, found));
    return found;
  };
  const switchFor = (readable) => {
    const ctx = {
      state: { admin_allows: true, enabled: true, settings_readable: readable },
      el,
      act() {},
    };
    vm.createContext(ctx);
    vm.runInContext(`${fn('switchRow')}\n${fn('toggle')}\nthis.switchRow = switchRow;`, ctx);
    const nodes = walk(ctx.switchRow());
    const input = nodes.find((n) => n.tag === 'input');
    const sub = nodes.find((n) => n.props.className === 'srow-sub');
    return {
      disabled: input.props.disabled,
      checked: input.props.checked,
      sub: sub.props.textContent,
    };
  };
  const locked = switchFor(false);
  assert.strictEqual(locked.disabled, true);
  assert.strictEqual(locked.checked, false);
  assert(/cannot read its agent messaging settings file/.test(locked.sub), locked.sub);
  const open = switchFor(true);
  assert.strictEqual(open.disabled, false);
  assert.strictEqual(open.checked, true);
}

// a failed refresh keeps the agents and toggles already on screen
(async () => {
  const refresh = source.match(/  async function refresh\(\) \{[\s\S]*?\n  \}/);
  assert(refresh, 'refresh not found');
  const ctx = vm.createContext({});
  vm.runInContext(
    `let state = null;
    let renders = 0;
    let reads = 0;
    const call = async () => {
      reads += 1;
      if (reads > 1) throw new Error('HTTP 500');
      return { agents: [{ id: 'pty:aaaa1111', name: 'Opus', state: 'live', opted_out: false }], links: [] };
    };
    const render = () => { renders += 1; };
    ${refresh[0]}
    this.api = { refresh, state: () => state, renders: () => renders, reads: () => reads };`,
    ctx,
  );
  const api = ctx.api;
  await api.refresh();
  const onScreen = api.state();
  assert.strictEqual(api.renders(), 1);
  await api.refresh();
  assert.strictEqual(api.reads(), 2);
  assert.strictEqual(api.state(), onScreen);
  assert.strictEqual(api.renders(), 1);
  console.log('relay settings names: ok');
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});

// a first load that fails renders the couldn't-load panel, not an empty screen
(async () => {
  const refresh = source.match(/  async function refresh\(\) \{[\s\S]*?\n  \}/);
  const render = source.match(/  function render\(\) \{[\s\S]*?\n  \}/);
  assert(refresh && render, 'refresh or render not found');
  const ctx = vm.createContext({});
  vm.runInContext(
    `let state = null;
    const shown = [];
    const call = async () => { throw new Error('HTTP 500'); };
    const el = (tag, props, ...kids) => ({
      tag,
      props: props || {},
      kids,
      addEventListener(type, fn) { this.listener = fn; },
    });
    const root = { replaceChildren: (...nodes) => { shown.push(nodes); } };
    const document = { activeElement: null };
    ${refresh[0]}
    ${render[0]}
    this.api = { refresh, shown: () => shown };`,
    ctx,
  );
  await ctx.api.refresh();
  const [[panel]] = ctx.api.shown();
  const texts = [];
  const walk = (node) => {
    if (node.props.textContent) texts.push(node.props.textContent);
    node.kids.forEach(walk);
  };
  walk(panel);
  assert(texts.includes("Couldn't load agent messaging."), texts.join(' | '));
  assert(texts.includes('Retry'), texts.join(' | '));
  console.log('relay settings first load: ok');
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});

// a stale CSRF token is refreshed once and the change is sent again
(async () => {
  const call = source.match(/  async function call\(method, url, body\) \{[\s\S]*?\n  \}/);
  assert(call, 'call not found');
  const ctx = vm.createContext({});
  vm.runInContext(
    `const window = { __CSRF_TOKEN__: 'stale' };
    const sent = [];
    const fetch = async (url, opts) => {
      if (url === '/api/csrf') return { ok: true, json: async () => ({ csrf_token: 'fresh' }) };
      sent.push([url, opts.headers['X-CSRF-Token']]);
      if (sent.length === 1) return { ok: false, status: 403, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => ({ done: true }) };
    };
    ${call[0]}
    this.api = { call, sent: () => JSON.stringify(sent) };`,
    ctx,
  );
  const result = await ctx.api.call('POST', '/api/relay/settings', { enabled: true });
  assert.deepStrictEqual(JSON.parse(JSON.stringify(result)), { done: true });
  assert.strictEqual(
    ctx.api.sent(),
    JSON.stringify([
      ['/api/relay/settings', 'stale'],
      ['/api/relay/settings', 'fresh'],
    ]),
  );
  console.log('relay settings csrf retry: ok');
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});

// a refused change says why in a toast, then reads the state again
(async () => {
  const act = source.match(/  async function act\(method, url, body\) \{[\s\S]*?\n  \}/);
  assert(act, 'act not found');
  const ctx = vm.createContext({});
  vm.runInContext(
    `const toasts = [];
    let refreshes = 0;
    const call = async () => {
      const e = new Error('HTTP 403');
      e.reason = 'Your administrator has turned off agent messaging.';
      throw e;
    };
    const refresh = () => { refreshes += 1; };
    const _showConnectivityToast = (message, kind) => { toasts.push([message, kind]); };
    ${act[0]}
    this.api = { act, toasts: () => JSON.stringify(toasts), refreshes: () => refreshes };`,
    ctx,
  );
  await ctx.api.act('POST', '/api/relay/settings', { enabled: true });
  assert.strictEqual(
    ctx.api.toasts(),
    JSON.stringify([['Your administrator has turned off agent messaging.', 'warn']]),
  );
  assert.strictEqual(ctx.api.refreshes(), 1);
  console.log('relay settings refresh and act: ok');
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
