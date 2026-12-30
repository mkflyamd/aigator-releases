// A Settings drawer that keeps polling after it closes re-fetches the MCP list every 2s in the background for up to
// five minutes, for a list nobody is looking at. Closing Settings must cancel the pending poll.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const test = require('node:test');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'static', 'app.js'), 'utf8');

function functionSource(name) {
  const start = source.indexOf(`function ${name}(`);
  assert(start > 0, `${name} found`);
  let depth = 0;
  for (let i = source.indexOf('{', start); i < source.length; i++) {
    if (source[i] === '{') depth++;
    if (source[i] === '}' && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`${name} not closed`);
}

// A fake timer table shared by the sliced functions.
function harness() {
  const timers = new Map();
  let seq = 0;
  const ctx = {
    setTimeout: (fn, ms) => {
      const id = ++seq;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout: (id) => timers.delete(id),
    _MCP_POLL_MS: 2000,
    _MCP_POLL_MAX: 450,
    _loadMcpConnections: () => {},
  };
  // The poll state is top-level `let` in app.js; slice the declarations together with the functions so the sandbox
  // has them in its script scope (constants like _MCP_POLL_MS also come from the source, not hand-copied).
  const stateStart = source.indexOf('const _MCP_POLL_MS');
  const stateEnd = source.indexOf('async function _loadMcpConnections');
  assert(stateStart !== -1 && stateEnd > stateStart, 'poll state block found');
  const code =
    source.slice(stateStart, stateEnd) +
    '\n' +
    functionSource('_stopMcpPoll') +
    '\nthis.state = () => ({ grace: _mcpPollGrace, count: _mcpPollCount, timer: _mcpPollTimer });';
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  return { ctx, timers };
}

test('a connecting row schedules a poll, and stopping cancels it', () => {
  const { ctx, timers } = harness();
  ctx._scheduleMcpPoll([{ launch: { state: 'connecting' } }]);
  assert.strictEqual(timers.size, 1, 'a connecting row schedules exactly one poll');
  ctx._stopMcpPoll();
  assert.strictEqual(timers.size, 0, 'stopping cancels the pending poll');
  assert.strictEqual(ctx.state().timer, null, 'the timer handle is cleared');
});

test('a row whose prepare job is running keeps the list polling until it finishes', () => {
  const { ctx, timers } = harness();
  ctx._scheduleMcpPoll([{ launch: { state: 'needs_prepare', preparing: true } }]);
  assert.strictEqual(
    timers.size,
    1,
    'a preparing row schedules a poll so the row flips when the job ends',
  );
  ctx._stopMcpPoll();
});

test('a needs_prepare row with no job running does not poll forever', () => {
  const { ctx, timers } = harness();
  ctx._scheduleMcpPoll([{ launch: { state: 'needs_prepare' } }]);
  assert.strictEqual(timers.size, 0, 'nothing is in flight, so there is nothing to wait for');
});

test('stopping also resets the grace and count so a later open starts clean', () => {
  const { ctx } = harness();
  ctx._watchMcpConnections(); // grace = 3
  assert.ok(ctx.state().grace > 0, 'open armed the grace');
  ctx._stopMcpPoll();
  assert.strictEqual(ctx.state().grace, 0);
  assert.strictEqual(ctx.state().count, 0);
});

test('closeDrawer stops the MCP poll', () => {
  const body = functionSource('closeDrawer');
  assert.ok(/_stopMcpPoll\s*\(\s*\)/.test(body), 'closeDrawer must call _stopMcpPoll()');
});
