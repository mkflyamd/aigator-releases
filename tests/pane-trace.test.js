const test = require('node:test');
const assert = require('node:assert');
const { createPaneTrace, summarize } = require('../shell/pane-trace');

function makeTrace(extra = {}) {
  const clock = { t: 0 };
  const lines = [];
  const timers = [];
  const trace = createPaneTrace({
    enabled: true,
    now: () => clock.t,
    log: (line) => lines.push(line),
    schedule: (fn) => {
      timers.push(fn);
      return {};
    },
    ...extra,
  });
  return { trace, clock, lines, timers };
}

test('disabled trace records and logs nothing', () => {
  const lines = [];
  const trace = createPaneTrace({ enabled: false, log: (l) => lines.push(l) });
  trace.click('teams', 1000);
  trace.mark('frame');
  assert.strictEqual(trace.enabled, false);
  assert.strictEqual(lines.length, 0);
});

test('a click summarizes timings, passes and hides', () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('teams', 1000);
  clock.t = 1004;
  trace.mark('ipc-hide', { app: 'outlook', noop: true });
  clock.t = 1006;
  trace.mark('ipc-show', { app: 'teams' });
  clock.t = 1010;
  trace.mark('layout', { active: 'teams' });
  clock.t = 1030;
  trace.mark('frame');
  assert.strictEqual(lines.length, 1);
  assert.ok(lines[0].startsWith('[pane-trace] '));
  assert.deepStrictEqual(JSON.parse(lines[0].slice('[pane-trace] '.length)), {
    app: 'teams',
    clickToShowIpcMs: 6,
    clickToLayoutMs: 10,
    clickToFrameMs: 30,
    layoutPasses: 1,
    nullActivePasses: 0,
    hideIpcs: 1,
    noopHideIpcs: 1,
  });
});

test('layout passes with no active app are counted', () => {
  const rec = {
    app: 'slack',
    t0: 0,
    marks: [
      { event: 'layout', t: 5, detail: { active: null } },
      { event: 'layout', t: 9, detail: { active: 'slack' } },
    ],
  };
  const s = summarize(rec);
  assert.strictEqual(s.layoutPasses, 2);
  assert.strictEqual(s.nullActivePasses, 1);
  assert.strictEqual(s.clickToFrameMs, null);
  assert.strictEqual(s.clickToShowIpcMs, null);
});

test('a new click flushes the unfinished previous click', () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('calendar', 100);
  clock.t = 110;
  trace.mark('layout', { active: null });
  trace.click('teams', 200);
  assert.strictEqual(lines.length, 1);
  assert.strictEqual(JSON.parse(lines[0].slice(13)).app, 'calendar');
});

test('marks after the frame are ignored', () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('teams', 0);
  clock.t = 5;
  trace.mark('frame');
  clock.t = 9;
  trace.mark('layout', { active: 'teams' });
  trace.finish();
  assert.strictEqual(lines.length, 1);
  assert.strictEqual(JSON.parse(lines[0].slice(13)).layoutPasses, 0);
});

test('the settle timer finishes a click that never got a frame', () => {
  const { trace, lines, timers } = makeTrace();
  trace.click('calendar', 0);
  assert.strictEqual(timers.length, 1);
  timers[0]();
  assert.strictEqual(lines.length, 1);
  timers[0]();
  assert.strictEqual(lines.length, 1);
});

test('a stale settle timer does not finish a newer click', () => {
  const { trace, lines, timers } = makeTrace();
  trace.click('calendar', 0);
  trace.click('teams', 10);
  assert.strictEqual(lines.length, 1);
  timers[0]();
  assert.strictEqual(lines.length, 1);
});

test('a late frame probe from an older click is ignored', () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('teams', 0);
  const oldToken = trace.token();
  trace.click('outlook', 10);
  clock.t = 20;
  trace.markFrame(oldToken);
  assert.strictEqual(lines.length, 1);
  trace.markFrame(trace.token());
  assert.strictEqual(lines.length, 2);
  assert.strictEqual(JSON.parse(lines[1].slice('[pane-trace] '.length)).clickToFrameMs, 10);
});

test('a frame probe after the click settled is ignored', () => {
  const { trace, lines, timers } = makeTrace();
  trace.click('teams', 0);
  const tok = trace.token();
  timers[0]();
  trace.click('slack', 5000);
  trace.markFrame(tok);
  assert.strictEqual(lines.length, 1);
});

const fs = require('node:fs');
const path = require('node:path');
const read = (rel) => fs.readFileSync(path.join(__dirname, '..', rel), 'utf8');

test('the trace is wired through main, preload and the rail click', () => {
  const main = read('shell/main.js');
  assert.match(
    main,
    /require\('\.\/pane-trace'\)\.createPaneTrace\(\{\s*enabled: process\.env\.AIGATOR_PANE_TRACE === '1'/,
  );
  assert.match(main, /if \(paneTrace\.enabled\) \{\s*ipcMain\.on\('pane-trace:click'/);
  assert.match(main, /paneTrace\.mark\('ipc-show'/);
  assert.match(main, /paneTrace\.mark\('ipc-hide'/);
  assert.match(main, /paneTrace\.mark\('layout'/);
  assert.match(main, /paneTrace\.armFrame\(/);
  assert.doesNotMatch(
    main,
    /paneTrace\.markFrame\(/,
    'the frame probe is started by the layout pass',
  );
  assert.match(
    main,
    /if \(showToolbar\) _toolbarPushState\(\);\s*paneTrace\.layoutApplied\(\);\s*\}/,
    'the probe starts once the layout is applied',
  );
  assert.match(read('web/static/app.js'), /window\.gatorShell\?\.paneTraceClick\?\.\(id\)/);
});

const flush = () => new Promise((r) => setImmediate(r));

test('the frame probe does not start until the layout has been applied', async () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('teams', 0);
  let probes = 0;
  let frame = () => {};
  trace.armFrame(() => {
    probes += 1;
    return new Promise((resolve) => {
      frame = resolve;
    });
  });
  await flush();
  assert.strictEqual(probes, 0, 'no probe while the layout is still deferred');
  clock.t = 12;
  trace.mark('layout', { active: 'teams' });
  trace.layoutApplied();
  await flush();
  assert.strictEqual(probes, 1);
  assert.strictEqual(lines.length, 0, 'the trace stays open until the frame');
  clock.t = 40;
  frame();
  await flush();
  assert.strictEqual(lines.length, 1);
  const out = JSON.parse(lines[0].slice('[pane-trace] '.length));
  assert.strictEqual(out.layoutPasses, 1);
  assert.strictEqual(out.clickToFrameMs, 40);
});

test('a frame that would beat the deferred layout cannot end the trace early', async () => {
  const { trace, clock, lines } = makeTrace();
  trace.click('teams', 0);
  // A warm hidden renderer answers at once; its answer is only requested after the layout.
  trace.armFrame(() => Promise.resolve(true));
  await flush();
  assert.strictEqual(lines.length, 0, 'nothing is finished before the layout runs');
  clock.t = 8;
  trace.mark('layout', { active: 'teams' });
  trace.layoutApplied();
  await flush();
  assert.strictEqual(lines.length, 1);
  const out = JSON.parse(lines[0].slice('[pane-trace] '.length));
  assert.strictEqual(out.layoutPasses, 1, 'the layout mark is kept, not discarded');
  assert.strictEqual(out.clickToLayoutMs, 8);
});

test('a probe armed for an older click never runs after a newer click', async () => {
  const { trace } = makeTrace();
  trace.click('teams', 0);
  let probes = 0;
  trace.armFrame(() => {
    probes += 1;
    return Promise.resolve(true);
  });
  trace.click('outlook', 10);
  trace.layoutApplied();
  await flush();
  assert.strictEqual(probes, 0);
});

test('a layout pass with nothing armed starts no probe, and a disabled trace arms nothing', async () => {
  const { trace } = makeTrace();
  trace.click('teams', 0);
  trace.layoutApplied();
  const off = createPaneTrace({ enabled: false });
  let probes = 0;
  off.armFrame(() => {
    probes += 1;
    return Promise.resolve(true);
  });
  off.layoutApplied();
  await flush();
  assert.strictEqual(probes, 0);
});

function loadPreload(env) {
  const sent = [];
  const exposed = {};
  const electron = {
    contextBridge: { exposeInMainWorld: (name, api) => (exposed[name] = api) },
    ipcRenderer: {
      send: (...a) => sent.push(a),
      invoke: () => Promise.resolve(),
      on() {},
      removeListener() {},
    },
  };
  const fn = new Function('require', 'process', 'module', read('shell/preload.js'));
  fn(
    (id) => (id === 'electron' ? electron : require(id)),
    { env, platform: 'win32' },
    { exports: {} },
  );
  return { api: exposed.gatorShell, sent };
}

test('with tracing off the rail click sends nothing over IPC', () => {
  const { api, sent } = loadPreload({});
  assert.strictEqual(api.paneTraceClick, undefined);
  api.paneTraceClick?.('teams');
  assert.strictEqual(sent.length, 0);
});

test('with tracing on the rail click is sent once', () => {
  const { api, sent } = loadPreload({ AIGATOR_PANE_TRACE: '1' });
  api.paneTraceClick('teams');
  assert.strictEqual(sent.length, 1);
  assert.strictEqual(sent[0][0], 'pane-trace:click');
  assert.strictEqual(sent[0][1], 'teams');
});
