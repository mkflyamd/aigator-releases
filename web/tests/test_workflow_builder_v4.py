"""Static wiring checks for the v4 builder page (DOM behavior is exercised
against the mock by hand; see the plan's manual step). The page is one
self-contained document served under a nonce-only CSP."""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parent.parent / "static"
       / "workflow-builder.html").read_text(encoding="utf-8")


VALIDATION_CASES = Path(__file__).resolve().parent / "fixtures" / "workflow_validation_cases.json"


def _inline_scripts():
    return re.findall(r'<script nonce="__CSP_NONCE__">(.*?)</script>', SRC, re.S)


def test_page_links_style_css_and_uses_nonce_only_scripts():
    assert '<link rel="stylesheet" href="/static/style.css" />' in SRC or \
           '<link rel="stylesheet" href="/static/style.css">' in SRC
    assert '<script nonce="__CSP_NONCE__">' in SRC
    assert '<script src=' not in SRC


def test_inline_scripts_parse_under_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    body = _inline_scripts()
    assert body, "no nonce-tagged inline script found"
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write("\n".join(body))
        path = f.name
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_titlebar_shell():
    for needle in (
        'class="wc"', 'data-w="close"', 'data-w="max"', 'data-w="min"',
        'id="wfname"', 'id="tb-status"', 'id="btn-schedule"', 'id="btn-cancel"',
        'winClose', 'winMaximizeToggle', 'winMinimize',
        'winDragStart', 'winDragMove', 'winDragEnd',
        'gator-theme-effective', 'colorScheme',
    ):
        assert needle in SRC, needle


def test_no_banned_patterns():
    for banned in ('<select', '-webkit-app-region', 'window.prompt',
                   'motlab', 'startConnect', '🐊', '🧠', '⏰'):
        assert banned not in SRC, banned


def test_canvas_engine_wiring():
    for needle in (
        'function render()', 'function chain()', 'function emitGraph()',
        'function hydrate(', 'function commit(', 'function undo(',
        'arrowclosed', 'markerWidth="12.5"', 'auto-start-reverse',
        'deletable', 'nodesConnectable', 'snap', 'Move here',
        'Add your first step', 'When should this run?', 'Report in Gator chat',
        'rf-minimap', 'rf-controls', 'ntb',
    ):
        assert needle in SRC, needle


def test_old_free_connect_helpers_stay_gone():
    js = "\n".join(_inline_scripts())
    for banned in ('onConnectMove', 'startConnect', 'wf-temp', 'drag left dot', 'rf-handle'):
        assert banned not in js, banned


# ── Behavioral contract: run the page's real script under node with a DOM stub ──
_RUNNER = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const stubs = {};
const el = () => ({
  style: {}, className: '', innerHTML: '', value: '', disabled: false, title: '', lastChild: {},
  clientHeight: 700, clientWidth: 900,
  ls: {}, addEventListener(n, f) { this.ls[n] = f; }, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
  getBoundingClientRect() { return { top: 0, left: 0 }; },
  querySelector() { return el(); }, remove() {},
});
const dragStarts = [];
global.window = { addEventListener() {}, gatorShell: input.electron
  ? { winClose() {}, winDragStart(x, y) { dragStarts.push([x, y]); }, winDragMove() {}, winDragEnd() {} }
  : {} };
const docLs = {};      // document-level listeners the page registered, by event name
const toasts = [];     // elements the page appended to <body> (setToast), oldest first
const bodyClasses = [];
global.document = {
  getElementById(id) { return stubs[id] || (stubs[id] = el()); },
  addEventListener(n, f) { (docLs[n] = docLs[n] || []).push(f); }, removeEventListener() {}, querySelector() { return null; },
  createElement() {
    return { setAttribute() {}, remove() {}, set textContent(v) {
      this.innerHTML = String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    } };
  },
  body: { classList: { add(c) { bodyClasses.push(c); } }, appendChild(n) { toasts.push(n); } },
};
global.location = { search: input.search || '' };
Object.defineProperty(globalThis, 'navigator', { value: { platform: input.platform }, configurable: true });
global.performance = { now: () => 0 };
global.fetch = () => new Promise(() => {});
const body = input.script.replace(/\}\)\(\);\s*$/,
  'window.__t = { S: S, emitGraph: emitGraph, hydrate: hydrate, moveStep: moveStep, ' +
  'onDragMove: onDragMove, onDragUp: onDragUp, onDragCancel: onDragCancel, hotEdgeAt: hotEdgeAt, enterFree: enterFree, ' +
  'tidy: tidy, nudge: nudge, duplicate: duplicate, addNote: addNote, removeNote: removeNote, edgeGeom: edgeGeom, nodePos: nodePos, ' +
  'resolveFree: resolveFree, zoomBy: zoomBy, isReady: isReady, undo: undo, redo: redo, render: render, iconFor: iconFor, attr: attr, ' +
  'openPicker: openPicker, closePicker: closePicker, addAt: addAt, pickerList: pickerList, ' +
  'loadPalette: loadPalette, stepName: stepName, palState: function () { return palState; }, ' +
  'triggerData: triggerData, onInspClick: onInspClick, onInspInput: onInspInput, onInspKey: onInspKey, ' +
  'act: act, layout: layout, validateGraph: validateGraph, healthIssues: healthIssues, connect: connect, removeEdge: removeEdge, ' +
  'edgeList: edgeList, arranged: arranged, runOrder: runOrder, idMap: idMap, runRows: runRows, stepHTML: stepHTML, ' +
  'setFlow: function (v) { FLOW_ON = v; }, ' +
  'editJobId: function () { return editJobId; } };})();');
(0, eval)(body);
const t = global.window.__t;
const out = {};
const html = () => stubs['canvas'].innerHTML;
const count = (s, needle) => s.split(needle).length - 1;

// 1. legacy free-position graph -> chain -> emit equals the v4 literal
t.hydrate(input.GRAPH);
out.legacy = { preset: t.S.preset, kind: t.S.cronKind, minutes: t.S.minutes, mem: t.S.mem,
               name: t.S.name, steps: t.S.steps.map(s => [s.id, s.ins]) };
out.legacyEmit = t.emitGraph();
t.hydrate(input.GRAPH_V4);
out.v4Emit = t.emitGraph();

// 2. memory off -> no m1
t.S.mem = false;
out.memOff = t.emitGraph();

// 3. out-of-order edges, an orphan, and an id-less holder step
t.hydrate({
  nodes: [
    { id: 'n3', type: 'skill', data: { id: 'c', instruction: '3' } },
    { id: 'n1', type: 'trigger', data: { label: 'X', type: 'cron', day_of_week: '1-5', hour: 9, minute: 0 } },
    { id: 'n2', type: 'skill', data: { id: 'b', instruction: '2' } },
    { id: 'n9', type: 'skill', data: { id: 'orph', instruction: 'lost' } },
    { id: 'n4', type: 'skill', data: { instruction: 'chat prompt' } },
  ],
  edges: [{ source: 'n2', target: 'n3' }, { id: 'ez', source: 'n1', target: 'n2' },
          { source: 'n3', target: 'n4' }],
});
out.walk = { preset: t.S.preset, steps: t.S.steps.map(s => [s.id, s.ins, s.holder]), mem: t.S.mem };
out.walkEmit = t.emitGraph();
t.hydrate(out.walkEmit);
out.walkRound = t.S.steps.map(s => [s.id, s.ins]);

// 4. preset detection table
const pre = (d) => { t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: d }], edges: [] }); return t.S.preset; };
out.presets = [
  pre({ type: 'interval', minutes: 10 }), pre({ type: 'interval', minutes: '60' }),
  pre({ type: 'cron', day_of_week: '*', hour: 9, minute: 0 }),
  pre({ type: 'cron', day_of_week: '1-5', hour: 9, minute: 0 }),
  pre({ type: 'cron', day_of_week: '1', hour: 7, minute: 30 }),
  pre({ type: 'date', run_date: '2026-12-15 08:30' }), pre({}),
  pre({ type: 'cron', day_of_week: 'mon-fri', hour: 9, minute: 0 }),   // current form
  pre({ type: 'cron', day_of_week: 'mon-fri', hour: 8, minute: 0 }),   // other time: custom, not weekdays
];
// a legacy '1-5' graph hydrates as Weekdays and re-saves normalised to 'mon-fri'
pre({ type: 'cron', day_of_week: '1-5', hour: 9, minute: 0 });
out.legacyWeekdaysEmit = t.emitGraph().nodes[0].data;
pre({ type: 'cron', day_of_week: 'mon-fri', hour: 8, minute: 0 });
out.monFriCustom = { kind: t.S.cronKind, dow: t.S.cronDow, data: t.emitGraph().nodes[0].data };

// 5. reorder (5 steps, vertical, 700px canvas)
const five = () => t.hydrate({
  nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } }].concat(
    ['a', 'b', 'c', 'd', 'e'].map((id, i) => ({ id: 'n' + (i + 2), type: 'skill', data: { id: id, instruction: id } }))),
  edges: [1, 2, 3, 4, 5].map(i => ({ source: 'n' + i, target: 'n' + (i + 1) })),
});
five();
const ids = () => t.S.steps.map(s => s.id).join('');
t.render();
out.chainHtml = { edges: count(html(), 'class="rf-edge"'), adds: count(html(), 'data-add='), nodes: count(html(), 'class="rf-node'),
                  minimap: html().includes('rf-minimap'), outNode: html().includes('Report in Gator chat'),
                  marker: html().includes('markerWidth="12.5"') && html().includes('auto-start-reverse') };
const u = t.S.steps.map(s => s.uid);
t.moveStep(u[0], 3); out.afterMove = ids();
t.undo(); out.afterUndo = ids();
t.redo(); out.afterRedo = ids();
t.moveStep(u[0], 99); out.afterBadMove = ids();      // out of range: ignored

// 5b. pointer drags, through the page's real pointerdown handler. Distances are in world units.
const hit = (map) => ({ closest: (s) => map[s] || null });
const nodeEl = (k) => ({ getAttribute: (a) => (a === 'data-n' ? k : null) });
const noteEl = (id) => { const n = { getAttribute: (a) => (a === 'data-note' ? id : null), closest() { return n; } }; return n; };
const onNode = (k) => hit({ '.rf-node': nodeEl(k) });
const onNote = (id) => hit({ '.note .nh': noteEl(id), '.note': noteEl(id) });
const onBg = hit({});
const drag = (target, dxw, dyw, end, screenPx) => {
  const z = screenPx ? 1 : t.layout().z;       // a pan travels in screen pixels, a node or note in world units
  stubs['canvas'].ls.pointerdown({ button: 0, clientX: 500, clientY: 300, target: target });
  t.onDragMove({ clientX: 500 + dxw * z, clientY: 300 + dyw * z });
  const mid = { drag: t.S.drag ? { kind: t.S.drag.kind, hot: t.S.drag.hot } : null, html: html() };
  if (end === 'cancel') t.onDragCancel(); else t.onDragUp();
  return mid;
};
const apart = (g) => {       // no two chain nodes within the 20px clearance
  const n = g.nodes.filter(x => x.type !== 'note');
  return n.every((a, i) => n.every((b, j) => i === j || a.position.x >= b.position.x + 300 || b.position.x >= a.position.x + 300 ||
                                                       a.position.y >= b.position.y + 80 || b.position.y >= a.position.y + 80));
};
five(); let u5 = t.S.steps.map(s => s.uid); t.S.sel = u5[2];
const dA = drag(onNode(u5[2]), 0, -180);              // step c's centre onto the a -> b arrow
out.dragHtml = { hot: dA.html.includes('class="rf-edge hot"'), hotMarker: dA.html.includes('url(#ah)'),
                 moveHere: dA.html.includes('Move here'), lift: dA.html.includes('rf-node sel lift'),
                 nodes: count(dA.html, 'class="rf-node') };
out.dragReorder = { kind: dA.drag.kind, hot: dA.drag.hot, order: ids(), free: t.S.free, pos: Object.keys(t.S.pos).length,
                    hist: t.S.hist.length, placement: (t.emitGraph().placement || null), sel: t.S.sel === u5[2] };
t.undo(); out.dragReorderUndo = { order: ids(), free: t.S.free };
five(); u5 = t.S.steps.map(s => s.uid);
const dB = drag(onNode(u5[2]), 0, 20);                // a nudge along its own arrows: moves, never re-orders
const gB = t.emitGraph();
out.dragMove = { hot: dB.drag.hot, order: ids(), free: t.S.free, pos: t.S.pos[u5[2]], d: t.S.pos[u5[3]], hist: t.S.hist.length,
                 placement: gB.placement || null, outPos: gB.outputPosition, badges: count(html(), 'class="bd"'),
                 badgeText: [1, 2, 3, 4, 5].every(n => html().includes('title="Run order">' + n + '</span>')),
                 positions: gB.nodes.map(n => [n.position.x, n.position.y]) };
t.undo(); out.dragMoveUndo = { free: t.S.free, pos: Object.keys(t.S.pos).length, placement: (t.emitGraph().placement || null) };
five(); u5 = t.S.steps.map(s => s.uid);
drag(onNode(u5[2]), 0, -180, 'cancel');
out.dragCancel = { order: ids(), free: t.S.free, hist: t.S.hist.length, drag: t.S.drag };
const before = JSON.stringify(t.emitGraph());
drag(onBg, 30, 40, 'up', true);                       // empty canvas pans: no history, no free mode, same saved graph
out.panArranged = { x: t.S.panX, y: t.S.panY, hist: t.S.hist.length, free: t.S.free, same: JSON.stringify(t.emitGraph()) === before };
drag(onNode(u5[2]), 0, 20); const v0 = Object.assign({}, t.S.view); drag(onBg, 30, 40, 'up', true);
out.panFree = { dx: t.S.view.x - v0.x, dy: t.S.view.y - v0.y, z: t.S.view.z === v0.z, hist: t.S.hist.length };
five(); u5 = t.S.steps.map(s => s.uid);
const dG = drag(onNode(u5[2]), 100, 120);             // onto step d, clear of every arrow: lands on the nearest free cell
const gG = t.emitGraph();
out.dragOverlap = { hot: dG.drag.hot, pos: t.S.pos[u5[2]], apart: apart(gG), moved: t.S.pos[u5[2]].x !== 100 || t.S.pos[u5[2]].y !== 480 };
five(); u5 = t.S.steps.map(s => s.uid); t.S.lock = true;
stubs['canvas'].ls.pointerdown({ button: 0, clientX: 0, clientY: 0, target: onNode(u5[2]) });
out.lockedNode = t.S.drag; t.S.drag = null;
stubs['canvas'].ls.pointerdown({ button: 0, clientX: 0, clientY: 0, target: onBg });
out.lockedPan = t.S.drag && t.S.drag.kind; t.onDragCancel(); t.S.lock = false;
five(); t.S.sel = null;
const keyDown = (k, extra) => {
  const ev = Object.assign({ key: k, prevented: false, preventDefault() { this.prevented = true; } }, extra || {});
  (docLs.keydown || []).forEach(f => f(ev)); return ev;
};

// 6. ghost / empty state renders trigger + output, no fake step; text is escaped
t.hydrate({ nodes: [], edges: [] });
t.render();
out.empty = { ghost: html().includes('rf-node ghost'), ask: html().includes('When should this run?'),
              hint: html().includes('Add your first step'), nodes: count(html(), 'class="rf-node'),
              emit: t.emitGraph().nodes.map(n => n.type) };
t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } },
                    { id: 'n2', type: 'skill', data: { id: 'x', instruction: '<img src=x onerror=1>' } }],
            edges: [{ source: 'n1', target: 'n2' }] });
t.render();
out.escaped = !html().includes('<img src=x') && html().includes('&lt;img');

// 7. Add-step picker: icons, attr escaping, fetch lifecycle, rows, insert wiring
const ICON_IDS = ['browser', 'calendar', 'contacts', 'docx', 'email', 'excel', 'jira', 'onenote',
                  'people', 'ppt', 'slack', 'teams'];
out.icons = ICON_IDS.map(id => t.iconFor(id));
out.iconHolder = t.iconFor('').includes('<svg');
out.attr = t.attr('a"b\'c<d>&');
const picks = (s) => (s.match(/data-pick="([^"]*)"/g) || []).map(x => x.slice(11, -1));
const ROWS = ['browser', 'calendar', 'contacts', 'docx', 'email', 'excel', 'jira', 'onenote', 'people', 'ppt', 'slack', 'teams',
              'azure', 'github', 'sharepoint', 'zoom'].map(id => ({ id: id, label: id.toUpperCase(), description: 'About ' + id }));
const mkFetch = (ok, body) => () => Promise.resolve({ ok: ok, json: () => Promise.resolve(body) });
// 8. final trigger resolver table (every chip -> compiler-valid args), midnight, model pin
const trig = (patch, preset) => {
  t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { label: 'L', type: 'interval', minutes: 60 } }], edges: [] });
  Object.assign(t.S, patch); t.S.preset = preset;
  return t.triggerData();
};
out.trig = {
  m10: trig({}, '10m'), hourly: trig({}, 'hourly'),
  daily: trig({ tz: 'Asia/Kolkata' }, 'daily'), weekdays: trig({}, 'weekdays'),
  dailyAt: trig({ runTime: '00:30' }, 'daily'),
  once: trig({ runDate: '2026-12-20', runTime: '' }, 'once'),
  onceAt: trig({ runDate: '2026-12-20', runTime: '14:05' }, 'once'),
  cInt: trig({ cronKind: 'interval', minutes: '15' }, 'custom'),
  cIntEmpty: trig({ cronKind: 'interval', minutes: '' }, 'custom'),
  cDate: trig({ cronKind: 'date', runDate: '2027-01-02', runTime: '' }, 'custom'),
  cCron: trig({ cronKind: 'cron', cronDow: '1', cronHour: '7', cronMin: '30', tz: 'UTC' }, 'custom'),
  cCronDef: trig({ cronKind: 'cron', cronDow: '', cronHour: '', cronMin: '', tz: '' }, 'custom'),
  none: trig({}, null), hourlyTz: trig({ tz: 'UTC' }, 'hourly'),
  pinned: trig({ model: 'claude-x' }, 'hourly'), unpinned: trig({ model: '' }, 'hourly'),
};
out.midnight = [[0, 0], ['0', '0'], [0, 15]].map(([h, m]) => {
  t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { label: 'M', type: 'cron', day_of_week: '*', hour: h, minute: m } }], edges: [] });
  return { preset: t.S.preset, kind: t.S.cronKind, data: t.emitGraph().nodes[0].data };
});

// 9. inspector paints (pure strings on the stub) and its handlers
const insp = () => stubs['insp'].innerHTML;
const evt = (map) => ({ preventDefault() {}, target: { closest: (s) => map[s] ? { getAttribute: (k) => map[s][k] } : null } });
const inp = (f, value, extra) => ({ target: { value: value, getAttribute: (k) => Object.assign({ 'data-f': f }, extra || {})[k] } });
t.hydrate(input.GRAPH_V4);                         // memory on, one jira step, interval 30 custom
t.S.sel = null; t.render(); out.inspSettings = insp();
t.S.sel = 'out'; t.render(); out.outSameAsSettings = insp() === out.inspSettings;
t.S.mem = false; t.S.sel = null; t.render(); out.inspMemOff = insp(); t.S.mem = true;
t.S.dd = true; t.render(); out.inspDd = insp(); t.S.dd = false;
t.S.sel = 'trig'; t.render(); out.inspTrig = insp();
t.S.tz = 'x"><b>y'; t.render(); out.inspTrigEvil = insp(); t.S.tz = '';
t.S.preset = 'weekdays'; t.render(); out.inspWeekdays = insp();
t.S.preset = 'once'; t.S.runDate = '2026-12-20'; t.render(); out.inspOnce = insp();
t.S.preset = 'custom'; t.S.cronKind = 'cron'; t.render(); out.inspCustomCron = insp();
t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } },
                    { id: 'n2', type: 'skill', data: { id: 'email', instruction: '</textarea><img src=x onerror=1>' } },
                    { id: 'n3', type: 'skill', data: { id: 'jira', instruction: '' } }],
            edges: [{ source: 'n1', target: 'n2' }, { source: 'n2', target: 'n3' }] });
t.S.sel = t.S.steps[0].uid; t.render(); out.inspStep = insp();

// interactions through the real handlers
t.S.sel = 'trig'; t.render();
t.onInspClick(evt({ '[data-pre]': { 'data-pre': 'once' } }));
out.pickOnce = { preset: t.S.preset, runDate: /^\d{4}-\d{2}-\d{2}$/.test(t.S.runDate), hist: t.S.hist.length, dirty: t.S.dirty };
t.S.runTime = '';
t.onInspClick(evt({ '[data-pre]': { 'data-pre': 'daily' } }));
t.onInspInput(inp('time', '08:30'));
out.timeEdit = { data: (({ hour, minute, type }) => ({ hour, minute, type }))(t.triggerData()), saved: stubs['inssaved'].textContent };
t.onInspInput(inp('tz', 'Europe/London'));
out.tzEdit = { tz: t.S.tz, saved: stubs['inssaved'].textContent, canvas: html().includes('Europe/London') };
t.onInspClick(evt({ '[data-pre]': { 'data-pre': 'custom' } }));
t.onInspClick(evt({ '[data-ck]': { 'data-ck': 'interval' } }));
t.onInspInput(inp('minutes', '45'));
out.kindEdit = { kind: t.S.cronKind, data: t.triggerData(), label: html().includes('Every 45 min') };

t.S.sel = t.S.steps[1].uid; t.render();
const h0 = t.S.hist.length, uid1 = t.S.steps[1].uid;
t.onInspInput(inp('ins', 'sum', { 'data-uid': uid1 }));
t.onInspInput(inp('ins', 'summarize', { 'data-uid': uid1 }));
out.insEdit = { ins: t.S.steps[1].ins, hist: t.S.hist.length - h0, canvas: html().includes('summarize'), dirty: t.S.dirty };
t.undo(); out.insUndo = t.S.steps[1].ins;
t.S.sel = t.S.steps[1].uid;
t.onInspClick(evt({ '[data-act]': { 'data-act': 'del' } }));
out.removed = { n: t.S.steps.length, sel: t.S.sel };
t.S.sel = 'trig'; t.onInspClick(evt({ '[data-act]': { 'data-act': 'desel' } }));
out.desel = t.S.sel;
t.S.mem = false; t.onInspClick(evt({ '#memsw': {} })); out.memOn = t.S.mem;
t.undo(); out.memUndo = t.S.mem;
t.S.model = 'claude-x'; t.S.dd = true; t.S.sel = null; t.render();
out.ddNoStatus = count(insp(), 'class="dd-o');
t.onInspClick(evt({ '.dd-o': { 'data-mi': '0' } }));
out.ddClear = { model: t.S.model, open: t.S.dd };
// edit-mode page (?job_id=): unresolved facts/model fetches must not break painting
t.hydrate(input.GRAPH_V4); t.S.sel = null; t.render();
out.editSettings = { facts: insp().includes('id="inspfacts"'), staticCopy: insp().includes('Save this workflow first') };
out.editModel = trig({ model: '' }, 'hourly').model;
// undo must repaint the inspector even when its markup equals the last paint (a typed-in textarea ignores its HTML content)
t.hydrate(input.GRAPH_V4); t.S.sel = t.S.steps[0].uid; t.render();
stubs['insp'].ls.focusout();                       // end any earlier typing session so this one snapshots
t.onInspInput(inp('ins', 'typed', { 'data-uid': t.S.steps[0].uid }));
stubs['insp'].innerHTML = 'DIRTY'; t.undo();
out.undoRepaint = stubs['insp'].innerHTML !== 'DIRTY';
stubs['insp'].innerHTML = 'DIRTY'; t.redo();
out.redoRepaint = stubs['insp'].innerHTML !== 'DIRTY';
// trigger end_date survives hydrate -> emit -> hydrate (a time-boxed job must stay time-boxed)
const g1 = (data) => ({ nodes: [{ id: 'n1', type: 'trigger', data: data },
                                { id: 'n2', type: 'skill', data: { id: 'jira', instruction: 'x' } }],
                        edges: [{ source: 'n1', target: 'n2' }] });
t.hydrate(g1({ type: 'interval', minutes: 30, end_date: '2027-01-01' }));
const ed1 = t.emitGraph(); t.hydrate(ed1); const ed2 = t.emitGraph();
t.hydrate(g1({ type: 'interval', minutes: 30 }));
out.endDate = { first: ed1.nodes[0].data.end_date, idem: JSON.stringify(ed2) === JSON.stringify(ed1),
                cleared: !('end_date' in t.emitGraph().nodes[0].data) };
// chat cron with a minute but no hour is really hourly: it must stay hourly, not become Daily 09:00
out.hourlyCron = {};
[0, 30].forEach((m) => {
  t.hydrate(g1({ type: 'cron', minute: m }));
  t.S.sel = 'trig'; t.render();
  const first = t.triggerData(), shown = insp();
  t.hydrate(t.emitGraph()); const again = t.triggerData();
  out.hourlyCron[m] = { preset: t.S.preset, hour: first.hour, minute: first.minute, again: JSON.stringify(again) === JSON.stringify(first),
                        form: shown.includes('id="f-chour"') && shown.includes('value="*"'),
                        saved: shown.includes('cron · ' + m + ' * * * *'), noDailyChip: !shown.includes('id="pre-daily" data-pre="daily" aria-pressed="true"') };
});
// an open picker must not steal focus from a field being typed into in the inspector
t.hydrate(g1({ type: 'interval', minutes: 30 })); t.openPicker(0, false);
let pkFocus = 0; const ta = {};
stubs['pkq'] = Object.assign(el(), { focus() { pkFocus++; }, value: '' });
stubs['insp'].contains = (x) => x === ta;
document.activeElement = ta; t.render(); const whileTyping = pkFocus;
document.activeElement = null; t.render();
out.pickerFocus = { whileTyping: whileTyping, otherwise: pkFocus - whileTyping };
t.closePicker();
// zoom: the +/- buttons and the wheel share zoomBy; the range is the signed-off mock's [.3, 1.5]
t.hydrate(g1({ type: 'interval', minutes: 30 }));
for (let i = 0; i < 40; i++) t.zoomBy(1 / 1.2);
const zMin = t.S.zoomAdj;
for (let i = 0; i < 40; i++) t.zoomBy(1.2);
out.zoom = { min: zMin, max: t.S.zoomAdj };
// layout direction (Design Head ruling 2026-12-24): vertical stays the default; horizontal steps x by W+80 on one row
const chainOf = (n) => ({
  nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } }].concat(
    Array.from({ length: n }, (_, i) => ({ id: 'n' + (i + 2), type: 'skill', data: { id: 's' + i, instruction: 'i' + i } }))),
  edges: Array.from({ length: n }, (_, i) => ({ id: 'e' + i, source: 'n' + (i + 1), target: 'n' + (i + 2) })),
});
t.hydrate(chainOf(2)); t.render();
const vHtml = html();
out.dirV = { dir: t.S.dir, noKey: !('layout' in t.emitGraph()), vertEdge: vHtml.includes('d="M140,60 L140,120"'),
             title: vHtml.includes('title="Horizontal layout"'), aria: vHtml.includes('aria-label="Horizontal layout"'),
             sep: vHtml.includes('class="seph"') };
t.S.zoomAdj = 1.2; t.S.sel = t.S.steps[0].uid;
t.act('dir'); t.render();
const hHtml = html();
const hg = t.emitGraph();
out.dirH = {
  dir: t.S.dir, fitReset: t.S.zoomAdj === null, layout: hg.layout,
  pos: hg.nodes.map(n => [n.position.x, n.position.y]),
  edge: hHtml.includes('d="M280,30 L360,30"') && hHtml.includes('d="M640,30 L720,30"'),
  lefts: [0, 360, 720].every(x => x === 0 ? hHtml.includes('top:0px"') : hHtml.includes('left:' + x + 'px')),
  noVert: !hHtml.includes('d="M140,60'),
  title: hHtml.includes('title="Vertical layout"') && hHtml.includes('aria-label="Vertical layout"'),
  ntbTop: hHtml.includes('class="ntb top"'), moveLeft: hHtml.includes('title="Move left"') && hHtml.includes('title="Move right"'),
  noMoveUp: !hHtml.includes('title="Move up"'),
};
t.hydrate(hg); out.dirRound = t.S.dir; t.render();
out.dirRoundEmit = t.emitGraph().layout;
t.hydrate(chainOf(2)); out.dirReset = t.S.dir;          // no saved value loads vertical (synthesized / pre-existing graphs)
// 6 steps = 8 chain nodes on a 900px canvas: auto-fit floors at .6 and anchors the Trigger's left edge (manual zoom still reaches .3)
t.hydrate(Object.assign(chainOf(6), { layout: 'horizontal' })); t.render();
const Lh = t.layout();
out.dirFit = { z: Lh.z, left: Lh.tx, right: Lh.tx + (8 * 280 + 7 * 80) * Lh.z, minimap: html().includes('rf-minimap'),
               mm: (html().match(/rf-minimap[\s\S]*?<\/div><\/div>/) || [''])[0] };
// horizontal: step 3 (slot 3, x=1080) dragged onto the arrow between steps 1 and 2 (x 640..720) re-orders
const hu = t.S.steps.map(s => s.uid); t.S.sel = hu[2];
const hd = drag(onNode(hu[2]), -540, 0);
out.dirDrag = { hotEdge: hd.html.includes('class="rf-edge hot"'), moveHere: hd.html.includes('Move here'),
                lift: hd.html.includes('rf-node sel lift'), hot: hd.drag.hot, order: t.S.steps.map(s => s.id).join(',') };
t.hydrate({ nodes: [], edges: [], layout: 'horizontal' }); t.render();
out.dirEmpty = html().includes('Add your first step') && html().includes('translate(-50%,-100%)');

// 8. sticky notes, Duplicate, arrow nudge, Tidy, save / load of a hand-arranged layout
five(); u5 = t.S.steps.map(s => s.uid); t.render();
out.tidyOffArranged =html().includes('data-act="tidy" title="Tidy up" aria-label="Tidy up" disabled');
t.addNote();
const nid = t.S.notes[0].uid;
out.note = { count: t.S.notes.length, sel: t.S.sel === nid, pos: [t.S.notes[0].x, t.S.notes[0].y], hist: t.S.hist.length,
             emitted: t.emitGraph().nodes.filter(n => n.type === 'note').length, field: html().includes('data-nt="' + nid + '"'),
             free: t.S.free, placement: (t.emitGraph().placement || null) };
const typeIn = (v) => stubs['canvas'].ls.input({ target: { getAttribute: (a) => (a === 'data-nt' ? nid : null), value: v, id: '' } });
typeIn('h'); typeIn('hi <img src=x onerror=1>');
out.noteType = { text: t.S.notes[0].text, hist: t.S.hist.length };      // one undo step for the whole typing run
t.render(); out.noteEscaped = !html().includes('<img src=x') && html().includes('&lt;img');
stubs['canvas'].ls.focusout();
t.undo(); out.noteTypeUndo = t.S.notes[0].text; t.redo();
drag(onNote(nid), 40, 20);
out.noteDrag = { pos: [t.S.notes[0].x, t.S.notes[0].y], free: t.S.free, hist: t.S.hist.length };
t.undo(); out.noteDragUndo = [t.S.notes[0].x, t.S.notes[0].y]; t.redo();
t.S.sel = nid; keyDown('d', { ctrlKey: true });
out.noteDup = { count: t.S.notes.length, text: t.S.notes[1].text, at: [t.S.notes[1].x - t.S.notes[0].x, t.S.notes[1].y - t.S.notes[0].y], sel: t.S.sel === t.S.notes[1].uid };
keyDown('Delete');
out.noteDelete = { count: t.S.notes.length, kept: t.S.notes[0].uid === nid };
t.act('delnote', nid); out.noteDeleteBtn = t.S.notes.length;
t.S.notes = []; t.S.hist = []; t.S.redo = []; t.S.sel = null;

t.S.sel = u5[1]; const evDup = keyDown('D', { ctrlKey: true });
out.stepDup = { order: ids(), id: t.S.steps[2].id, ins: t.S.steps[2].ins, sel: t.S.sel === t.S.steps[2].uid, prevented: evDup.prevented };
keyDown('Backspace'); out.stepDupDelete = ids();

t.S.sel = u5[2];
const e1 = keyDown('ArrowRight');
out.nudge1 = { pos: t.S.pos[u5[2]], free: t.S.free, prevented: e1.prevented, other: t.S.pos[u5[3]] };
keyDown('ArrowLeft'); keyDown('ArrowLeft');
out.nudge2 = t.S.pos[u5[2]];
const e3 = keyDown('ArrowDown', { shiftKey: true });                         // 100px down would sit on step d: refused
out.nudgeBlocked = { pos: t.S.pos[u5[2]], prevented: e3.prevented };
const hist0 = t.S.hist.length;
keyDown('ArrowRight', { ctrlKey: true }); keyDown('ArrowRight', { altKey: true });
t.S.lock = true; keyDown('ArrowRight'); t.S.lock = false;
t.S.pk = { at: 0 }; keyDown('ArrowRight'); t.S.pk = null;
out.nudgeIgnored = { pos: t.S.pos[u5[2]], hist: t.S.hist.length === hist0 };
t.S.sel = null; const e4 = keyDown('ArrowRight'); out.nudgeNoSel = e4.prevented;
out.badgesFree = count(html(), 'class="bd"');

t.S.notes.push({ uid: 'noteX', x: 100, y: 100, w: 200, h: 120, text: 'in the way' });
t.S.notes.push({ uid: 'noteY', x: 500, y: 100, w: 200, h: 120, text: 'clear' });
t.render(); out.tidyOn = !html().includes('data-act="tidy" title="Tidy up" aria-label="Tidy up" disabled');
const nToasts = toasts.length;
t.act('tidy');
out.tidy = { free: t.S.free, pos: Object.keys(t.S.pos).length, view: t.S.view, x: t.S.notes[0].x, other: t.S.notes[1].x, toast: toasts.length > nToasts,
             placement: (t.emitGraph().placement || null), badges: count(html(), 'class="bd"'), c: t.nodePos(u5[2], 3) };
t.undo(); out.tidyUndo = { free: t.S.free, x: t.S.notes[0].x, c: t.S.pos[u5[2]] };

const gFree = t.emitGraph();
t.hydrate(gFree);
out.roundTrip = { same: JSON.stringify(t.emitGraph()) === JSON.stringify(gFree), free: t.S.free, notes: t.S.notes.length,
                  text: t.S.notes[0].text, order: ids(), c: t.S.pos[t.S.steps[2].uid], out: t.S.pos.out,
                  placement: gFree.placement, outputPosition: gFree.outputPosition,
                  noteNodes: gFree.nodes.filter(n => n.type === 'note').map(n => [n.id, n.position.x, n.position.y, n.data.w, n.data.h]) };
const broken = JSON.parse(JSON.stringify(gFree)); broken.nodes[2].position = { x: null, y: 'a' };
t.hydrate(broken); out.brokenPos = { free: t.S.free, pos: Object.keys(t.S.pos).length, order: ids() };
const noOut = JSON.parse(JSON.stringify(gFree)); delete noOut.outputPosition;
t.hydrate(noOut); out.noOutPos = { free: t.S.free };
const oldG = JSON.parse(JSON.stringify(gFree)); delete oldG.placement;
t.hydrate(oldG); out.noPlacement = { free: t.S.free, pos: Object.keys(t.S.pos).length, noKey: !('placement' in t.emitGraph()) };
t.hydrate(input.GRAPH); out.legacyPlacement = t.S.free;
t.hydrate({ nodes: gFree.nodes.concat([
  { id: 'nb', type: 'note', position: { x: 'a', y: 1 }, data: { text: 'bad' } },
  { id: 'nc', type: 'note', position: { x: 41, y: 63 }, data: { text: 'big', w: 99999, h: 5 } }]), edges: gFree.edges });
out.noteClamp = { n: t.S.notes.length, last: t.S.notes[t.S.notes.length - 1] };
t.hydrate(gFree); t.act('dir');
out.dirFree = { dir: t.S.dir, free: t.S.free, pos: Object.keys(t.S.pos).length, layout: t.emitGraph().layout, placement: (t.emitGraph().placement || null) };
t.undo(); out.dirFreeUndo = { dir: t.S.dir, free: t.S.free, c: t.S.pos[t.S.steps[2].uid] };
t.hydrate(chainOf(6)); t.S.dir = 'h'; t.addNote(); t.render();
out.miniNote = ((html().match(/rf-minimap[\s\S]*?<\/div><\/div>/) || [''])[0]).includes('class="nt');
t.hydrate(chainOf(1));
// one-shot run_date round-trips verbatim until the Date/Time fields are edited
const onceOut = (rd) => { t.hydrate(g1({ type: 'date', run_date: rd })); return t.triggerData().run_date; };
out.runDate = { dateOnly: onceOut('2026-12-13'), offset: onceOut('2026-12-20T17:00:00-05:00'),
                seconds: onceOut('2026-12-20T17:00:30') };
t.hydrate(g1({ type: 'date', run_date: '2026-12-20T17:00:00-05:00' }));
t.S.sel = 'trig'; t.render();
t.onInspInput(inp('time', '08:15'));
out.runDate.timeEdit = t.triggerData().run_date;
t.hydrate(g1({ type: 'date', run_date: '2026-12-20T17:00:00-05:00' }));
t.onInspInput(inp('date', '2027-01-02'));
out.runDate.dateEdit = t.triggerData().run_date;
t.hydrate(g1({ type: 'interval', minutes: 30 }));        // brand-new Once: composite from the fields
t.S.preset = 'once'; t.S.runDate = '2027-02-03'; t.S.runTime = '';
out.runDate.fresh = t.triggerData().run_date;
t.hydrate(g1({ type: 'date', run_date: '2026-12-20T17:00:00-05:00' }));
t.hydrate(g1({ type: 'date', run_date: '2026-12-21' }));  // a later load must not inherit the previous raw
out.runDate.noLeak = t.triggerData().run_date;
// an empty prompt-holder step (no skill id, no text) must not be saveable
t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 30 } },
                    { id: 'n2', type: 'skill', data: { id: '', instruction: '   ' } }],
            edges: [{ source: 'n1', target: 'n2' }] });
out.holderReady = { empty: t.isReady() };
t.S.sel = t.S.steps[0].uid; t.render();
t.onInspInput(inp('ins', 'do the thing', { 'data-uid': t.S.steps[0].uid }));
out.holderReady.typed = t.isReady();
const kept = { id: 'n2', type: 'skill', data: { id: '', instruction: 'count', skills: ['onedrive', 'ppt'] } };
const toolsTrig = { id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 2 } };
t.hydrate({ nodes: [toolsTrig, kept], edges: [{ source: 'n1', target: 'n2' }] });
out.stepTools = { chain: t.emitGraph().nodes[1].data };
t.S.sel = t.S.steps[0].uid; t.duplicate();
out.stepTools.copy = t.emitGraph().nodes.filter(n => n.type === 'skill').map(n => n.data.skills);
t.setFlow(true);
t.hydrate({ nodes: [toolsTrig, kept, { id: 'n3', type: 'skill', data: { id: 'email', instruction: 'tell' } }],
            edges: [{ source: 'n1', target: 'n2' }, { source: 'n1', target: 'n3' }] });
out.stepTools.graph = t.emitGraph().nodes.filter(n => n.type === 'skill').map(n => n.data.skills || null);
t.setFlow(false);
t.hydrate(g1({ type: 'interval', minutes: 30 }));
out.holderReady.skillStep = t.isReady();                  // a skill step needs no text

(async () => {
  global.fetch = () => Promise.reject(new Error('offline'));
  t.hydrate({ nodes: [], edges: [] });
  t.openPicker(0, false);
  out.pkLoading = t.pickerList().includes('Loading skills');
  await t.loadPalette(); await new Promise(r => setTimeout(r, 0));
  out.pkErr = { state: t.palState(), body: t.pickerList(), html: html() };
  global.fetch = mkFetch(false, {});
  t.loadPalette(); await new Promise(r => setTimeout(r, 0));
  out.pkErr500 = t.palState();
  const evil = { id: 'x"y', label: '<b>"L"</b>', description: "d'<i>" };
  global.fetch = mkFetch(true, { skills: ROWS.concat([evil]) });
  t.loadPalette(); await new Promise(r => setTimeout(r, 0));
  out.pkOk = { state: t.palState(), sugg: picks(t.pickerList()), more: t.pickerList().includes('Show all 17 steps') };
  t.S.all = true;
  const all = picks(t.pickerList()).filter(x => x !== '__note');
  out.pkAll = { n: all.length, rest: all.slice(6), unique: new Set(all).size === all.length };
  out.pkEvil = { noRaw: !t.pickerList().includes('<b>"L"') && !t.pickerList().includes('data-pick="x"y"'),
                 escLabel: t.pickerList().includes('&lt;b&gt;"L"&lt;/b&gt;'), attrId: t.pickerList().includes('data-pick="x&quot;y"') };
  t.S.all = false;
  t.S.qry = 'ABOUT GIT';
  out.pkSearch = picks(t.pickerList());
  t.S.qry = 'zzz<q>';
  out.pkNone = t.pickerList();
  t.S.qry = '';
  // anchoring and insertion
  t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } }].concat(
      ['a', 'b', 'c'].map((id, i) => ({ id: 'n' + (i + 2), type: 'skill', data: { id: id, instruction: id } }))),
    edges: [1, 2, 3].map(i => ({ source: 'n' + i, target: 'n' + (i + 1) })) });
  t.openPicker(1, true);
  const left = (h) => Number(/class="pk" style="left:([\d.]+)px;top:([\d.]+)px/.exec(h).slice(1, 3)[0]);
  const top = (h) => Number(/class="pk" style="left:([\d.]+)px;top:([\d.]+)px/.exec(h)[2]);
  out.pkEdge = { at: t.S.pk.at, from: t.S.pk.from, left: left(html()), top: top(html()), on: html().includes('class="eb on"') };
  t.openPicker(3, false);
  out.pkPanel = { at: t.S.pk.at, from: t.S.pk.from, left: left(html()), top: top(html()) };
  t.openPicker(3, false);
  out.pkToggled = t.S.pk === null && !html().includes('class="pk"');
  t.openPicker(1, true);
  t.S.qry = 'q'; t.S.all = true;
  t.addAt('jira', 1);
  out.added = { ids: t.S.steps.map(s => s.id).join(''), sel: t.S.sel === t.S.steps[1].uid, pk: t.S.pk, qry: t.S.qry, all: t.S.all,
                ins: t.S.steps[1].ins, holder: t.S.steps[1].holder, closed: !html().includes('class="pk"') };
  t.undo(); out.addedUndo = t.S.steps.map(s => s.id).join('');
  t.addAt('slack', 3); out.addedEnd = t.S.steps.map(s => s.id).join('');
  t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } },
                      { id: 'n2', type: 'skill', data: { id: 'email', instruction: 'x' } },
                      { id: 'n3', type: 'skill', data: { instruction: 'hold' } }], edges: [{ source: 'n1', target: 'n2' }, { source: 'n2', target: 'n3' }] });
  t.render();
  out.names = [t.stepName('email'), t.stepName('nope'), t.stepName('')];
  out.holderHtml = html().includes('Run prompt') && html().includes('hold') && html().includes('src="/static/icons/outlook.svg"');
  // model dropdown: status fetched on open, keyboard moves and picks
  global.fetch = mkFetch(true, { model: 'm-a', available: ['m-b', 'm-c'] });
  t.hydrate({ nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60, model: 'm-c' } }], edges: [] });
  t.S.sel = null; t.S.dd = false; t.render();
  t.onInspClick(evt({ '.dd-t': {} }));
  await new Promise(r => setTimeout(r, 0));
  out.ddOpen = { open: t.S.dd, opts: count(insp(), 'class="dd-o'), first: insp().includes('Active model — m-a') };
  const key = (k) => ({ key: k, preventDefault() {}, target: { closest: (s) => s === '.dd' ? {} : null } });
  t.onInspKey(key('ArrowUp'));     // current m-c is index 2 -> 1
  t.onInspKey(key('ArrowUp'));     // -> 0
  t.onInspKey(key('ArrowDown'));   // -> 1 (m-b)
  t.onInspKey(key('Enter'));
  out.ddKeys = { model: t.S.model, closed: t.S.dd === false };

  // save(): drive the real Schedule button against a recording fetch
  global.window.__CSRF_TOKEN__ = 'aigator-fake-api-key';
  const calls = [];
  const rec = (reply) => (url, opts) => {
    // the Settings pane may fetch memories after a save (needs a real DOM host to paint, so it stays
    // pending here); only /api/workflow/save is recorded
    if (url !== '/api/workflow/save') return new Promise(() => {});
    calls.push({ url: url, method: opts.method, headers: opts.headers, body: JSON.parse(opts.body) });
    return reply instanceof Error ? Promise.reject(reply)
      : Promise.resolve({ ok: true, json: () => Promise.resolve(reply) });
  };
  const tick = () => new Promise(r => setTimeout(r, 0));
  const lastToast = () => toasts.length ? { text: toasts[toasts.length - 1].innerHTML, cls: toasts[toasts.length - 1].className } : null;
  const clickSchedule = async (reply) => {
    calls.length = 0; toasts.length = 0;
    global.fetch = rec(reply);
    stubs['btn-schedule'].onclick();
    await tick(); await tick();
    return { calls: calls.slice(), toast: lastToast() };
  };
  const ready = () => { t.hydrate(input.GRAPH_V4); t.S.dirty = true; };
  const ok = { ok: true, job_id: 'j9', name: 'Morning digest', next_run_time: '2026-12-13T09:00:00' };
  ready();
  const expectGraph = JSON.stringify(t.emitGraph());      // what the Schedule click must send
  const first = await clickSchedule(ok);
  out.saveFirst = { n: first.calls.length, call: first.calls[0], dirty: t.S.dirty,
                    graphMatches: JSON.stringify(first.calls[0].body.graph) === expectGraph,
                    editJobId: t.editJobId(), nextRun: !!t.S.nextRun, toast: first.toast };
  t.S.dirty = true;
  const second = await clickSchedule({ ok: true, job_id: 'j9', name: 'Morning digest', next_run_time: null });
  out.saveSecond = { call: second.calls[0], dirty: t.S.dirty, editJobId: t.editJobId(), toast: second.toast,
                     button: stubs['btn-schedule'].disabled };
  t.S.dirty = true;
  const bad = await clickSchedule({ ok: false, error: 'Invalid workflow graph' });
  out.saveBad = { n: bad.calls.length, dirty: t.S.dirty, editJobId: t.editJobId(), toast: bad.toast,
                  button: stubs['btn-schedule'].disabled };
  const net = await clickSchedule(new Error('offline'));
  out.saveNet = { toast: net.toast, button: stubs['btn-schedule'].disabled };
  // guards: Once without a date, and nothing to schedule yet -> no request at all
  ready(); t.S.preset = 'once'; t.S.runDate = ''; t.render();
  const nodate = await clickSchedule(ok);
  out.saveNoDate = { n: nodate.calls.length, toast: nodate.toast };
  t.S.preset = null; t.render();
  const notReady = await clickSchedule(ok);
  out.saveNotReady = { n: notReady.calls.length, disabled: stubs['btn-schedule'].disabled };

  // ── branching graphs: the JS validator against the shared fixture, then the page model ──
  const norm = (l) => JSON.stringify(l.map(x => [x.code, x.node_id, x.message]));
  out.fixtureMismatch = input.CASES.map(c => {
    const got = t.validateGraph(c.graph, c.flow_enabled);
    return norm(got) === norm(c.expected) ? null : { name: c.name, got: norm(got), expected: norm(c.expected) };
  }).filter(Boolean);
  out.fixtureCount = input.CASES.length;

  const FL = (extra) => Object.assign({ nodes: [
    { id: 'n1', type: 'trigger', position: { x: 0, y: 0 }, data: { type: 'interval', minutes: 60 } },
    { id: 's2', type: 'skill', position: { x: 0, y: 120 }, data: { id: 'email', instruction: 'List three fruits, one per line' } },
    { id: 's3', type: 'if', position: { x: 0, y: 240 }, data: { question: 'Did the list include a citrus fruit?' } },
    { id: 's4', type: 'skill', position: { x: -200, y: 360 }, data: { id: 'email', instruction: 'Write the single word CITRUS' } },
    { id: 's5', type: 'skill', position: { x: 200, y: 360 }, data: { id: 'email', instruction: 'Write the single word OTHER' } },
    { id: 's6', type: 'merge', position: { x: 0, y: 480 }, data: { mode: 'all' } },
    { id: 'out1', type: 'output', position: { x: 0, y: 600 }, data: {} }],
    edges: [['n1', 's2'], ['s2', 's3'], ['s3', 's4', 'yes'], ['s3', 's5', 'no'], ['s4', 's6'], ['s5', 's6'], ['s6', 'out1']]
      .map((e, i) => ({ id: 'e' + i, source: e[0], target: e[1], sourceHandle: e[2] || 'out', targetHandle: 'in' })),
    version: 2, min_reader: 2 }, extra || {});
  t.setFlow(true);
  t.hydrate(FL());
  const types = () => t.S.steps.map(s => s.type || 'skill').join(',');
  out.flowLoad = { edges: t.S.edges.length, types: types(), ro: t.S.ro, health: t.healthIssues().length, ready: t.isReady(),
                   free: t.S.free, runOrder: Object.values(t.runOrder()).join(',') };
  const flowEmit = t.emitGraph();
  out.flowEmit = { ids: flowEmit.nodes.map(n => n.id + ':' + n.type).join(' '),
                   handles: flowEmit.edges.map(e => e.source + '>' + e.target + ':' + e.sourceHandle + '/' + e.targetHandle).join(' '),
                   valid: t.validateGraph(flowEmit, true), q: flowEmit.nodes[2].data.question, mode: flowEmit.nodes[5].data };
  t.hydrate(flowEmit);
  out.flowStable = JSON.stringify(t.emitGraph()) === JSON.stringify(flowEmit);
  t.render();
  out.flowHtml = { port: count(html(), 'wf-port'), yesNo: html().includes('data-port="out" data-k="' + t.S.steps[1].uid + '" data-h="yes"') && html().includes('data-h="no"'),
                   edgeHit: count(html(), 'rf-edge-hit') };
  // a missing No branch is named on the If and blocks Save and Test
  const noNo = FL(); noNo.edges = noNo.edges.filter(e => !(e.source === 's3' && e.target === 's5'));
  t.hydrate(noNo);
  const hl = t.healthIssues();
  out.flowHealth = { list: hl.map(x => [x.code, x.text]), ifKey: hl[0] && hl[0].key === t.S.steps[1].uid, ready: t.isReady() };
  t.S.sel = t.S.steps[1].uid;
  out.flowInsp = t.stepHTML().includes('If needs both branches') && t.stepHTML().includes('maxlength="500"');
  t.connect(t.S.steps[1].uid, 'no', t.S.steps[3].uid);
  out.flowFixed = { health: t.healthIssues().length, edges: t.S.edges.length, hist: t.S.hist.length > 0 };
  t.undo(); out.flowUndo = t.S.edges.length;
  // refusals: loop, second entry, second exit, trigger target, output source; nothing changes
  t.hydrate(FL());
  const U = t.S.steps.map(s => s.uid);                 // s2 s3 s4 s5 s6
  const refuse = (s, h, d) => { toasts.length = 0; const n0 = t.S.edges.length; t.connect(s, h, d); return [t.S.edges.length === n0, toasts.length ? toasts[toasts.length - 1].innerHTML : '']; };
  out.refusals = {
    loop: refuse(U[3], 'out', U[0]),                     // s5 -> s2 would loop
    secondExit: refuse(U[0], 'out', U[2]),               // s2 already leads to the If
    secondBranch: refuse(U[1], 'yes', U[3]),             // the Yes branch already leads to s4
    trigger: refuse(U[0], 'out', 'trig'),
    output: refuse('out', 'out', U[0]),
  };
  t.removeEdge('e:' + U[2] + '|out|' + U[4]);                     // free s4, then point it at s5, which the If already feeds
  out.refusals.secondEntry = refuse(U[2], 'out', U[3]);
  t.hydrate(FL());
  U.splice(0, U.length, ...t.S.steps.map(s => s.uid));
  // deleting a plain step bridges its neighbours; deleting an If drops its edges and bridges nothing
  t.removeEdge('e:' + U[1] + '|yes|' + U[2]);
  out.edgeRemoved = t.S.edges.length;
  t.hydrate(FL()); t.S.sel = t.S.steps[0].uid; t.act('del');
  out.bridged = t.S.edges.some(e => e.s === 'trig' && e.t === t.S.steps[0].uid) && t.S.steps.length === 4;
  t.hydrate(FL()); t.S.sel = t.S.steps[1].uid; t.act('del');
  out.ifDeleted = { steps: t.S.steps.length, anyToIf: t.S.edges.some(e => e.s === t.S.steps[0].uid && e.t === t.S.steps[1].uid),
                    edges: t.S.edges.length };
  // Parallel -> Merge
  t.hydrate({ nodes: [
    { id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } },
    { id: 's2', type: 'parallel', data: {} },
    { id: 's3', type: 'skill', data: { id: 'email', instruction: 'Write A' } },
    { id: 's4', type: 'skill', data: { id: 'email', instruction: 'Write B' } },
    { id: 's5', type: 'merge', data: { mode: 'all' } },
    { id: 'out1', type: 'output', data: {} }],
    edges: [['n1', 's2'], ['s2', 's3'], ['s2', 's4'], ['s3', 's5'], ['s4', 's5'], ['s5', 'out1']].map((e, i) => ({ id: 'e' + i, source: e[0], target: e[1] })),
    version: 2, min_reader: 2 });
  out.par = { types: types(), health: t.healthIssues().length, ready: t.isReady(), order: Object.values(t.runOrder()).join(',') };
  // flow off: the validator names the flow nodes and a saved branching graph loads view-only
  t.setFlow(false);
  t.hydrate(FL(), true);
  out.ro = { ro: t.S.ro, msg: t.S.roMsg, health: t.healthIssues().length, ready: t.isReady() };
  const roBefore = JSON.stringify(t.S.edges);
  t.connect(t.S.steps[0].uid, 'out', t.S.steps[3].uid); t.removeEdge(t.S.edges.length ? t.S.edges[0].s : '');
  out.roLocked = JSON.stringify(t.S.edges) === roBefore;
  t.hydrate(FL({ min_reader: 3 }), true);
  out.roNewer = t.S.roMsg;
  t.setFlow(true);
  // an unknown node type is kept and re-saved as it was
  const odd = FL(); odd.nodes[3] = { id: 's4', type: 'wait', position: { x: 0, y: 0 }, data: { secs: 5 } };
  t.hydrate(odd);
  out.unsupported = { type: t.S.steps[2].type, health: t.healthIssues().map(x => x.text), emit: t.emitGraph().nodes[3] };
  // run rows map back onto canvas keys; an If answer reads as yes/no
  t.hydrate(FL());
  const rr = t.runRows([{ node_id: 's2', status: 'done', result: 'x' }, { node_id: 's3', status: 'done', result: 'Answer: Yes' },
    { node_id: 's4', status: 'running' }, { node_id: 's5', status: 'skipped' }, { node_id: 's6', status: 'failed', error: 'boom' },
    { node_id: 'zz', status: 'done' }]);
  out.runRows = { if: rr[t.S.steps[1].uid], skipped: rr[t.S.steps[3].uid].state, failed: rr[t.S.steps[4].uid],
                  running: rr[t.S.steps[2].uid].state, n: Object.keys(rr).length };
  t.S.run = { taskId: 't', status: 'running', nodes: rr, active: false };
  t.render();
  out.runPills = { yes: html().includes('>Yes<'), skipped: html().includes('>Skipped<'), failed: html().includes('>Failed<'), done: html().includes('>Done<') };
  // layered Tidy: Yes and No sit side by side below the If, the Merge below both
  t.S.run = null;
  const lay = t.arranged();
  const U2 = t.S.steps.map(s => s.uid);
  out.flowTidy = { yesNoSameRow: lay[U2[2]].y === lay[U2[3]].y && lay[U2[2]].x !== lay[U2[3]].x, mergeBelow: lay[U2[4]].y > lay[U2[2]].y,
               ifBelow: lay[U2[1]].y > lay[U2[0]].y };

  // Test button: run-now with the CSRF token, then poll the run; an edit drops the pills
  const runCalls = [];
  global.fetch = (url, opts) => {
    runCalls.push(url + ' ' + ((opts && opts.method) || 'GET') + ' ' + ((opts && opts.headers && opts.headers['X-CSRF-Token']) || ''));
    if (/run-now$/.test(url)) return Promise.resolve({ ok: true, json: () => Promise.resolve({ task_id: 'tk1' }) });
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ task_id: 'tk1', status: 'running',
      nodes: [{ node_id: 's2', status: 'running' }] }) });
  };
  t.setFlow(true); t.hydrate(FL()); t.render();
  const gateOn = t.isReady();
  stubs['btn-test'].onclick();
  const startedActive = !!(t.S.run && t.S.run.active);
  await tick(); await tick(); await tick();
  out.testRun = { gateOn: gateOn, startedActive: startedActive, calls: runCalls.slice(), active: !!(t.S.run && t.S.run.active),
                  node: t.S.run && t.S.run.nodes[t.S.steps[0].uid], status: t.S.run && t.S.run.status, btn: stubs['btn-test'].disabled };
  t.S.dirty = false; t.S.sel = t.S.steps[0].uid; t.act('del');
  out.testRunCleared = t.S.run === null;

  // a run that stops for the person ends the test run too
  global.fetch = (url) => Promise.resolve({ ok: true, json: () => Promise.resolve(
    /run-now$/.test(url) ? { task_id: 'tk2' } : { task_id: 'tk2', status: 'needs_you', nodes: [] }) });
  t.hydrate(FL()); t.render();
  stubs['btn-test'].onclick();
  await tick(); await tick(); await tick();
  const needsToast = toasts[toasts.length - 1] || {};
  out.testRunNeedsYou = { active: !!(t.S.run && t.S.run.active), toast: needsToast.innerHTML };

  out.bodyClasses = bodyClasses;
  const press = stubs['tb'] && stubs['tb'].ls.pointerdown;
  if (press) press({ screenX: 11, screenY: 22, target: { closest: () => null } });
  out.dragStarts = dragStarts;
  process.stdout.write(JSON.stringify(out), () => process.exit(0));   // toast timers must not hold the process
})();
"""


def _run_harness(tmp_path_factory, search, platform="Win32", electron=False):
    import json

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    from .test_workflow_routes import GRAPH, GRAPH_V4

    d = tmp_path_factory.mktemp("wfharness")
    (d / "runner.js").write_text(_RUNNER, encoding="utf-8")
    (d / "input.json").write_text(json.dumps(
        {"script": _inline_scripts()[-1], "GRAPH": GRAPH, "GRAPH_V4": GRAPH_V4,
         "CASES": json.loads(VALIDATION_CASES.read_text(encoding="utf-8")),
         "search": search, "platform": platform, "electron": electron}), encoding="utf-8")
    r = subprocess.run([node, str(d / "runner.js"), str(d / "input.json")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    return _run_harness(tmp_path_factory, "")


@pytest.fixture(scope="module")
def harness_mac(tmp_path_factory):
    # navigator.platform is pinned, so the mac branch runs on every CI OS
    return _run_harness(tmp_path_factory, "", platform="MacIntel", electron=True)


@pytest.fixture(scope="module")
def harness_mac_browser(tmp_path_factory):
    return _run_harness(tmp_path_factory, "", platform="MacIntel")


@pytest.fixture(scope="module")
def harness_edit(tmp_path_factory):
    # same page opened as ?job_id=j1: facts / model fetches fire (the stub never resolves them)
    return _run_harness(tmp_path_factory, "?job_id=j1")


def test_window_chrome_follows_the_platform_the_page_reports(harness, harness_mac):
    assert harness["bodyClasses"] == []
    assert harness_mac["bodyClasses"] == ["mac"]
    assert harness_mac["v4Emit"] == harness["v4Emit"]


def test_a_mac_browser_tab_gets_no_traffic_light_inset(harness_mac_browser):
    assert harness_mac_browser["bodyClasses"] == []


def test_the_mac_app_window_can_be_dragged_by_its_titlebar(harness_mac):
    assert harness_mac["dragStarts"] == [[11, 22]]


def test_emit_graph_of_legacy_graph_equals_v4_shape(harness):
    from .test_workflow_routes import GRAPH_V4

    assert harness["legacy"] == {"preset": "custom", "kind": "interval", "minutes": "30",
                                 "mem": True, "name": "WF", "steps": [["jira", "Check issues"]]}
    assert harness["legacyEmit"] == GRAPH_V4
    assert harness["v4Emit"] == GRAPH_V4          # emit(hydrate(v4)) is a fixed point
    nodes = harness["legacyEmit"]["nodes"]
    assert "output" not in [n["type"] for n in nodes]
    assert [n["id"] for n in nodes] == ["n1", "s2", "m1"]
    assert [n["position"]["y"] for n in nodes] == [0, 120, 240]


def test_emit_graph_memory_node_gated_on_toggle(harness):
    g = harness["memOff"]
    assert [n["id"] for n in g["nodes"]] == ["n1", "s2"]
    assert g["edges"] == [{"id": "e0", "source": "n1", "target": "s2"}]


def test_a_step_keeps_the_tools_it_carries_when_saved_and_copied(harness):
    tools = ["onedrive", "ppt"]
    assert harness["stepTools"]["chain"] == {"id": "", "instruction": "count", "skills": tools}
    assert harness["stepTools"]["copy"] == [tools, tools]
    assert harness["stepTools"]["graph"] == [tools, None]


def test_hydrate_walks_edges_keeps_orphans_and_holders(harness):
    w = harness["walk"]
    assert w["preset"] == "weekdays" and w["mem"] is False
    # edge-walk order b,c then the id-less holder; the orphan is appended last, not dropped
    assert w["steps"] == [["b", "2", False], ["c", "3", False],
                          ["", "chat prompt", True], ["orph", "lost", False]]
    skills = [n for n in harness["walkEmit"]["nodes"] if n["type"] == "skill"]
    assert [n["data"] for n in skills] == [
        {"id": "b", "instruction": "2"}, {"id": "c", "instruction": "3"},
        {"id": "", "instruction": "chat prompt"}, {"id": "orph", "instruction": "lost"}]
    assert harness["walkRound"] == [["b", "2"], ["c", "3"], ["", "chat prompt"], ["orph", "lost"]]


def test_preset_detection_table(harness):
    assert harness["presets"] == ["10m", "hourly", "daily", "weekdays", "custom", "once", None,
                                  "weekdays", "custom"]    # legacy '1-5' and 'mon-fri' at 9:00 both -> Weekdays


def test_weekdays_use_mon_fri_not_crontab_numbers(harness):
    # APScheduler numbers weeks from Monday=0, so '1-5' would fire Tue-Sat
    assert harness["legacyWeekdaysEmit"]["day_of_week"] == "mon-fri"     # re-save normalises the legacy form
    m = harness["monFriCustom"]                                          # mon-fri at 8:00 is NOT the Weekdays chip
    assert m["kind"] == "cron" and m["dow"] == "mon-fri"
    assert m["data"]["day_of_week"] == "mon-fri" and str(m["data"]["hour"]) == "8"
    assert "mon-fri, mon,wed,fri, 0-4 (0=Mon)" in harness["inspCustomCron"]
    assert "cron · 0 9 * * mon-fri" in harness["inspWeekdays"]           # "Saved as" derives from triggerData


def test_arrow_drop_reorders_and_history(harness):
    r = harness["dragReorder"]
    assert r["kind"] == "node" and r["hot"] == 1        # c's centre sits on the a -> b arrow: insert at step index 1
    assert r["order"] == "acbde"
    assert r["free"] is False and r["pos"] == 0         # the arranged layout stays arranged
    assert r["hist"] == 1 and r["placement"] is None and r["sel"]
    assert harness["dragReorderUndo"] == {"order": "abcde", "free": False}
    assert harness["afterMove"] == "bcdae"
    assert harness["afterUndo"] == "abcde"
    assert harness["afterRedo"] == "bcdae"
    assert harness["afterBadMove"] == "bcdae"


def test_render_chain_markup(harness):
    c = harness["chainHtml"]
    assert c["nodes"] == 7 and c["edges"] == 6 and c["adds"] == 6   # trigger + 5 steps + output
    assert c["minimap"] and c["outNode"] and c["marker"]
    d = harness["dragHtml"]
    assert d["hot"] and d["hotMarker"] and d["moveHere"] and d["lift"]
    assert d["nodes"] == 7          # dragged node leaves the chain, reappears as the lifted copy


def test_empty_and_escaping(harness):
    e = harness["empty"]
    assert e["ghost"] and e["ask"] and e["hint"] and e["nodes"] == 2
    assert e["emit"] == ["trigger"]
    assert harness["escaped"] is True


def test_add_step_picker():
    for needle in (
        '/api/workflow/palette', 'Suggested', 'Show all', 'No step matches',
        'Could not load skills', 'Retry', 'data-pick', 'pk-list', 'pk-foot',
        '/static/icons/', 'function attr(',
    ):
        assert needle in SRC, needle
    assert "['email', 'teams', 'browser', 'jira', 'calendar', 'slack']" in SRC
    assert '/api/skills' not in SRC          # wrong endpoint (5 manifests); palette is the only source
    assert 'onerror=' not in SRC             # CSP forbids inline handlers; icon fallback is a capture listener


def test_picker_icons_and_escaping(harness):
    got = [(' class="fb"' in s, re.search(r'src="([^"]+)"', s).group(1)) for s in harness["icons"]]
    assert got == [
        (False, "/static/icons/browser.svg"), (False, "/static/icons/calendar.svg"),
        (True, "/static/icons/globe.svg"), (False, "/static/icons/word-file.png"),
        (False, "/static/icons/outlook.svg"), (False, "/static/icons/excel-file.png"),
        (False, "/static/icons/jira.svg"), (False, "/static/icons/onenote.png"),
        (True, "/static/icons/globe.svg"), (False, "/static/icons/ppt-file.png"),
        (False, "/static/icons/slack.svg"), (False, "/static/icons/teams.svg")]
    assert harness["iconHolder"] is True
    assert harness["attr"] == "a&quot;b&#39;c&lt;d&gt;&amp;"


def test_picker_fetch_lifecycle_and_rows(harness):
    assert harness["pkLoading"] is True
    e = harness["pkErr"]
    assert e["state"] == "err"
    assert "Could not load skills" in e["body"] and 'id="pkretry"' in e["body"] and "Retry" in e["body"]
    assert 'class="pk"' in e["html"] and "Could not load skills" in e["html"]
    assert harness["pkErr500"] == "err"                        # non-ok response is a failure too
    ok = harness["pkOk"]
    assert ok["state"] == "ok" and ok["more"] is True
    assert ok["sugg"] == ["__note", "email", "teams", "browser", "jira", "calendar", "slack"]   # a note row leads; it is not a step
    a = harness["pkAll"]
    assert a["n"] == 17 and a["unique"] is True                # six suggested + the other eleven
    assert a["rest"] and "email" not in a["rest"]
    assert harness["pkEvil"] == {"noRaw": True, "escLabel": True, "attrId": True}
    assert harness["pkSearch"] == ["github"]                   # description is searched, case-insensitive
    assert 'No step matches "zzz&lt;q&gt;"' in harness["pkNone"]


def test_picker_anchor_insert_and_holder_rows(harness):
    assert harness["pkEdge"] == {"at": 1, "from": "edge", "left": 564, "top": 248, "on": True}
    assert harness["pkPanel"] == {"at": 3, "from": None, "left": 12, "top": 52}
    assert harness["pkToggled"] is True
    assert harness["added"] == {"ids": "ajirabc", "sel": True, "pk": None, "qry": "", "all": False,
                                "ins": "", "holder": False, "closed": True}
    assert harness["addedUndo"] == "abc" and harness["addedEnd"] == "abcslack"
    assert harness["names"] == ["EMAIL", "nope", "Run prompt"]  # palette label, raw id fallback, holder
    assert harness["holderHtml"] is True


def test_inspector_states():
    for needle in (
        'Workflow', 'Settings', 'Remember across runs', 'What it knows now',
        'Report in Gator chat', 'Nothing is sent to anyone', 'Summary',
        'Every 10 min', 'Hourly', 'Daily', 'Weekdays', 'Once', 'Custom cron',
        'Saved as', 'Timezone', 'What should ', 'Remove step',
        'About this step', 'dd-t', 'dd-p', 'dd-o',
    ):
        assert needle in SRC, needle
    assert 'ensureModelStatus' in SRC
    assert 'loadFacts' in SRC
    assert '<select' not in SRC and 'role="switch"' in SRC


def test_trigger_resolver_maps_every_chip_to_compiler_args(harness):
    t = harness["trig"]
    base = {"label": "L"}
    assert t["m10"] == {**base, "type": "interval", "minutes": 10}
    assert t["hourly"] == {**base, "type": "interval", "minutes": 60}
    assert t["daily"] == {**base, "type": "cron", "day_of_week": "*", "hour": 9, "minute": 0,
                          "timezone": "Asia/Kolkata"}
    assert t["weekdays"] == {**base, "type": "cron", "day_of_week": "mon-fri", "hour": 9, "minute": 0}
    # a chosen Time on Daily is honoured; hour stays a string so a midnight 0 survives
    # the compiler's `hour or cron_hour or 9`
    assert t["dailyAt"] == {**base, "type": "cron", "day_of_week": "*", "hour": "0", "minute": 30}
    assert t["once"] == {**base, "type": "date", "run_date": "2026-12-20T09:00:00"}
    assert t["onceAt"]["run_date"] == "2026-12-20T14:05:00"
    assert t["cInt"] == {**base, "type": "interval", "minutes": "15"}
    assert t["cIntEmpty"]["minutes"] == "60"
    assert t["cDate"] == {**base, "type": "date", "run_date": "2027-01-02T09:00:00"}
    assert t["cCron"] == {**base, "type": "cron", "day_of_week": "1", "hour": "7",
                          "minute": "30", "timezone": "UTC"}
    assert t["cCronDef"] == {**base, "type": "cron", "day_of_week": "*", "hour": "9", "minute": "0"}
    assert t["none"] == {**base, "type": "interval", "minutes": 60}
    assert "timezone" not in t["hourlyTz"]                 # only cron carries a timezone
    assert t["pinned"]["model"] == "claude-x"
    assert "model" not in t["unpinned"]                    # new job: no pin, nothing to clear


def test_midnight_cron_round_trips_as_hour_zero(harness):
    for m in harness["midnight"]:
        assert m["preset"] == "custom" and m["kind"] == "cron"
        assert str(m["data"]["hour"]) == "0"               # never coerced to the 9 default
        assert m["data"]["type"] == "cron" and m["data"]["day_of_week"] == "*"
    assert harness["midnight"][2]["data"]["minute"] == "15"


def test_edit_mode_clears_model_pin_with_empty_string(harness, harness_edit):
    assert "editModel" not in harness
    assert harness_edit["editModel"] == ""                 # update_job: '' clears the pin
    assert harness_edit["editSettings"] == {"facts": True, "staticCopy": False}


def _assert_save_request(call):
    assert call["url"] == "/api/workflow/save" and call["method"] == "POST"
    assert call["headers"] == {"Content-Type": "application/json", "X-CSRF-Token": "aigator-fake-api-key"}


def test_save_creates_then_updates(harness):
    f = harness["saveFirst"]
    assert f["n"] == 1
    _assert_save_request(f["call"])
    assert set(f["call"]["body"]) == {"graph"}              # create: no job_id at all
    assert f["graphMatches"] is True                        # body.graph IS emitGraph()
    assert f["call"]["body"]["graph"]["nodes"][0]["type"] == "trigger"
    assert f["dirty"] is False and f["editJobId"] == "j9" and f["nextRun"] is True
    assert 'Scheduled "Morning digest".' in f["toast"]["text"] and "Next run:" in f["toast"]["text"]
    assert "err" not in f["toast"]["cls"]
    s = harness["saveSecond"]                               # the same window now updates the job it created
    _assert_save_request(s["call"])
    assert s["call"]["body"]["job_id"] == "j9"
    assert s["dirty"] is False and s["editJobId"] == "j9"
    assert 'Updated "Morning digest".' in s["toast"]["text"] and "Next run:" not in s["toast"]["text"]
    assert s["button"] is False                             # Schedule is usable again after a save


def test_save_in_edit_mode_sends_job_id_and_clears_model_pin(harness_edit):
    f = harness_edit["saveFirst"]
    _assert_save_request(f["call"])
    assert f["call"]["body"]["job_id"] == "j1"
    assert f["call"]["body"]["graph"]["nodes"][0]["data"]["model"] == ""   # '' clears the pin on update
    assert 'Updated "Morning digest".' in f["toast"]["text"]
    assert f["editJobId"] == "j1" and f["dirty"] is False   # an update keeps the job it edits


def test_save_failures_keep_state_and_report(harness):
    b = harness["saveBad"]
    assert b["n"] == 1 and b["dirty"] is True and b["editJobId"] == "j9"    # nothing is marked saved
    assert "Invalid workflow graph" in b["toast"]["text"] and "err" in b["toast"]["cls"]
    assert b["button"] is False
    n = harness["saveNet"]
    assert "Save failed: offline" in n["toast"]["text"] and "err" in n["toast"]["cls"]
    assert n["button"] is False                             # a failed save does not wedge the button


def test_save_guards_send_no_request(harness):
    d = harness["saveNoDate"]
    assert d["n"] == 0 and "Pick a date" in d["toast"]["text"] and "err" in d["toast"]["cls"]
    r = harness["saveNotReady"]
    assert r["n"] == 0 and r["disabled"] is True            # no schedule -> Schedule is disabled and inert


def test_inspector_settings_state(harness):
    h = harness["inspSettings"]
    for needle in ('Workflow', 'Settings', 'Remember across runs', 'role="switch"',
                   'aria-checked="true"', 'Recalls on start, learns after each run.',
                   'What it knows now', 'Save this workflow first', 'Report in Gator chat',
                   'Always. Nothing is sent to anyone.', 'Summary', '<b>1 step</b>',
                   'Memory <b>on</b>', 'class="dd-t"', 'Active model'):
        assert needle in h, needle
    assert 'dd-p' not in h                                 # closed by default
    assert harness["outSameAsSettings"] is True            # Output click falls through to settings
    off = harness["inspMemOff"]
    assert 'What it knows now' not in off and 'aria-checked="false"' in off and 'Memory <b>off</b>' in off
    dd = harness["inspDd"]
    assert 'dd-p' in dd and 'role="listbox"' in dd and 'dd-o sel' in dd


def test_inspector_trigger_state(harness):
    h = harness["inspTrig"]
    for needle in ('When this runs', 'Repeat', 'Every 10 min', 'Hourly', 'Daily', 'Weekdays',
                   'Once', 'Custom cron', 'Timezone', 'Saved as', 'id="inssaved"'):
        assert needle in h, needle
    assert 'class="chip on"' in h                          # hydrated custom interval -> Custom cron chip
    ev = harness["inspTrigEvil"]
    assert '<b>y' not in ev and 'x&quot;&gt;&lt;b&gt;y' in ev
    assert 'data-f="time"' in harness["inspWeekdays"] and 'data-f="date"' not in harness["inspWeekdays"]
    assert 'data-f="date"' in harness["inspOnce"] and 'value="2026-12-20"' in harness["inspOnce"]
    c = harness["inspCustomCron"]
    assert 'data-f="cdow"' in c and 'data-f="chour"' in c and 'data-f="cmin"' in c


def test_inspector_step_state_escapes_and_lists_actions(harness):
    h = harness["inspStep"]
    for needle in ('Step 1', 'Instruction',
                   'placeholder="What should email do? For example: summarize unread from leadership"',
                   'About this step', 'Runs as part of the schedule, in the order shown on the canvas.',
                   'Remove step', 'data-act="del"', 'data-act="desel"'):
        assert needle in h, needle
    assert '&lt;/textarea&gt;&lt;img' in h and '</textarea><img' not in h


def test_inspector_handlers_drive_state(harness):
    p = harness["pickOnce"]
    assert p == {"preset": "once", "runDate": True, "hist": 1, "dirty": True}   # preset change is undoable
    assert harness["timeEdit"]["data"] == {"type": "cron", "hour": "8", "minute": 30}
    assert harness["timeEdit"]["saved"] == "cron · 30 8 * * *"
    assert harness["tzEdit"] == {"tz": "Europe/London", "canvas": True,
                                 "saved": "cron · 30 8 * * * · Europe/London"}
    k = harness["kindEdit"]
    assert k["kind"] == "interval" and k["label"] is True
    assert k["data"]["type"] == "interval" and k["data"]["minutes"] == "45"
    # typing an instruction: canvas + state follow, ONE history entry per typing session
    assert harness["insEdit"] == {"ins": "summarize", "hist": 1, "canvas": True, "dirty": True}
    assert harness["insUndo"] == ""
    assert harness["removed"] == {"n": 1, "sel": None}
    assert harness["desel"] is None
    assert harness["memOn"] is True and harness["memUndo"] is False
    assert harness["ddNoStatus"] == 2                      # Active model + the pinned name (status not loaded)
    assert harness["ddClear"] == {"model": "", "open": False}   # Active-model option clears the pin


def test_undo_redo_repaint_a_dirty_inspector(harness):
    assert harness["undoRepaint"] is True
    assert harness["redoRepaint"] is True


def test_trigger_end_date_survives_resave(harness):
    assert harness["endDate"] == {"first": "2027-01-01", "idem": True, "cleared": True}


def test_picker_does_not_steal_focus_from_the_inspector(harness):
    assert harness["pickerFocus"] == {"whileTyping": 0, "otherwise": 1}


@pytest.mark.parametrize("minute", ["0", "30"])
def test_chat_cron_without_hour_stays_hourly(harness, minute):
    c = harness["hourlyCron"][minute]
    assert c["preset"] == "custom"                      # never Daily/Weekdays: those pin hour 9
    assert c["hour"] == "*" and c["minute"] == minute   # '*' is truthy for the compiler: still every hour
    assert c["again"] is True and c["form"] is True and c["saved"] is True and c["noDailyChip"] is True


def test_zoom_range_matches_the_signed_off_mock(harness):
    assert harness["zoom"]["min"] == pytest.approx(0.3)
    assert harness["zoom"]["max"] == pytest.approx(1.5)


def test_layout_direction_defaults_vertical_and_vertical_graphs_are_unchanged(harness):
    v = harness["dirV"]
    assert v["dir"] == "v" and v["noKey"]              # old saves stay byte-identical: no layout key when vertical
    assert v["vertEdge"] and v["title"] and v["aria"] and v["sep"]   # toggle names the direction a click switches to


def test_horizontal_layout_geometry_and_saved_value(harness):
    h = harness["dirH"]
    assert h["dir"] == "h" and h["fitReset"]            # switching re-fits so nothing lands off-screen
    assert h["layout"] == "horizontal"
    assert h["pos"] == [[0, 0], [360, 0], [720, 0]]     # x step = W(280) + 80, every node on one row
    assert h["edge"] and h["lefts"] and h["noVert"]
    assert h["title"] and h["ntbTop"] and h["moveLeft"] and h["noMoveUp"]
    assert harness["dirRound"] == "h" and harness["dirRoundEmit"] == "horizontal"
    assert harness["dirReset"] == "v"                   # a graph with no saved value loads vertical


def test_horizontal_fit_drag_and_empty_hint(harness):
    f = harness["dirFit"]
    assert f["z"] == 0.6                               # auto-fit never goes below .6 (Design Head)
    assert f["left"] == 40 and f["right"] > 900        # 8 chain nodes are wider than the canvas: anchored left, the user pans
    assert f["minimap"]
    d = harness["dirDrag"]
    assert d["hotEdge"] and d["moveHere"] and d["lift"]
    assert d["hot"] == 1 and d["order"] == "s0,s2,s1,s3,s4,s5"   # dropped on the arrow between steps 1 and 2
    assert harness["dirEmpty"]


def test_dragging_a_node_places_it_freely_without_changing_order(harness):
    m = harness["dragMove"]
    assert m["hot"] == -1 and m["order"] == "abcde"     # along its own arrows: a move, never a re-order
    assert m["free"] is True and m["hist"] == 1         # the whole drag is one undo step
    assert m["pos"] == {"x": 0, "y": 380} and m["d"] == {"x": 0, "y": 480}   # snapped to the grid; the rest stay pinned
    assert m["placement"] == "free" and m["outPos"] == {"x": 0, "y": 720}
    assert m["positions"] == [[0, 0], [0, 120], [0, 240], [0, 380], [0, 480], [0, 600]]
    assert m["badges"] == 5 and m["badgeText"]          # run-order badge on every step once hand-arranged
    assert harness["dragMoveUndo"] == {"free": False, "pos": 0, "placement": None}


def test_cancelled_drag_and_pan_leave_no_history(harness):
    c = harness["dragCancel"]
    assert c["order"] == "abcde" and c["free"] is False and c["hist"] == 0 and c["drag"] is None
    p = harness["panArranged"]
    assert p["x"] == pytest.approx(30) and p["y"] == pytest.approx(40)
    assert p["hist"] == 0 and p["free"] is False and p["same"]     # the saved graph does not change
    f = harness["panFree"]
    assert f["dx"] == pytest.approx(30) and f["dy"] == pytest.approx(40) and f["z"] and f["hist"] == 1
    assert harness["lockedNode"] is None and harness["lockedPan"] == "pan"   # a locked canvas still pans


def test_dropped_node_never_overlaps_another(harness):
    o = harness["dragOverlap"]
    assert o["hot"] == -1 and o["moved"] and o["apart"]


def test_sticky_notes_add_type_drag_duplicate_delete(harness):
    n = harness["note"]
    assert n["count"] == 1 and n["sel"] and n["pos"] == [340, 0] and n["hist"] == 1
    assert n["emitted"] == 1 and n["field"]
    assert n["free"] is False and n["placement"] is None     # a note alone does not make the layout hand-arranged
    assert harness["tidyOffArranged"]
    t = harness["noteType"]
    assert t["text"].startswith("hi ") and t["hist"] == 2    # one undo step for a typing run
    assert harness["noteEscaped"]
    assert harness["noteTypeUndo"] == ""
    d = harness["noteDrag"]
    assert d["pos"] == [380, 20] and d["free"] is False and d["hist"] == 3
    assert harness["noteDragUndo"] == [340, 0]
    u = harness["noteDup"]
    assert u["count"] == 2 and u["text"].startswith("hi ") and u["at"] == [40, 40] and u["sel"]
    assert harness["noteDelete"] == {"count": 1, "kept": True}
    assert harness["noteDeleteBtn"] == 0


def test_duplicate_step_and_arrow_key_nudge(harness):
    s = harness["stepDup"]
    assert s["order"] == "abbcde" and s["id"] == "b" and s["ins"] == "b" and s["sel"] and s["prevented"]
    assert harness["stepDupDelete"] == "abcde"
    n = harness["nudge1"]
    assert n["pos"] == {"x": 20, "y": 360} and n["free"] is True and n["prevented"] and n["other"] == {"x": 0, "y": 480}
    assert harness["nudge2"] == {"x": -20, "y": 360}
    assert harness["nudgeBlocked"] == {"pos": {"x": -20, "y": 360}, "prevented": True}   # would sit on the next step
    assert harness["nudgeIgnored"] == {"pos": {"x": -20, "y": 360}, "hist": True}        # modifiers, locked, picker open
    assert harness["nudgeNoSel"] is False
    assert harness["badgesFree"] == 5


def test_tidy_returns_to_the_arranged_layout_and_undo_restores_it(harness):
    assert harness["tidyOn"]
    t = harness["tidy"]
    assert t["free"] is False and t["pos"] == 0 and t["view"] is None and t["toast"]
    assert t["x"] == 340 and t["other"] == 500            # only the note in the way steps aside
    assert t["placement"] is None and t["badges"] == 0 and t["c"] == {"x": 0, "y": 360}
    assert harness["tidyUndo"] == {"free": True, "x": 100, "c": {"x": -20, "y": 360}}


def test_hand_arranged_layout_round_trips_and_old_graphs_fall_back(harness):
    r = harness["roundTrip"]
    assert r["same"] and r["free"] is True and r["notes"] == 2 and r["text"] == "in the way" and r["order"] == "abcde"
    assert r["c"] == {"x": -20, "y": 360} and r["out"] == {"x": 0, "y": 720}
    assert r["placement"] == "free" and r["outputPosition"] == {"x": 0, "y": 720}
    assert r["noteNodes"] == [["note1", 100, 100, 200, 120], ["note2", 500, 100, 200, 120]]
    assert harness["brokenPos"] == {"free": False, "pos": 0, "order": "abcde"}   # one bad position: slots, never a half layout
    assert harness["noOutPos"] == {"free": False}
    assert harness["noPlacement"] == {"free": False, "pos": 0, "noKey": True}   # positions without the marker are ignored
    assert harness["legacyPlacement"] is False
    c = harness["noteClamp"]
    assert c["n"] == 3                                    # the note with an unusable position is dropped
    assert (c["last"]["x"], c["last"]["y"], c["last"]["w"], c["last"]["h"]) == (40, 60, 600, 60)


def test_direction_toggle_while_arranged_tidies_and_undoes(harness):
    d = harness["dirFree"]
    assert d == {"dir": "h", "free": False, "pos": 0, "layout": "horizontal", "placement": None}
    assert harness["dirFreeUndo"] == {"dir": "v", "free": True, "c": {"x": -20, "y": 360}}
    assert harness["miniNote"]                            # notes show on the minimap


def test_once_run_date_round_trips_verbatim_unless_edited(harness):
    r = harness["runDate"]
    assert r["dateOnly"] == "2026-12-13"                         # fires at 00:00; must not become 09:00
    assert r["offset"] == "2026-12-20T17:00:00-05:00"            # keeps its UTC offset
    assert r["seconds"] == "2026-12-20T17:00:30"
    assert r["timeEdit"] == "2026-12-20T08:15:00"                # edited: rebuilt from the fields
    assert r["dateEdit"] == "2027-01-02T17:00:00"
    assert r["fresh"] == "2027-02-03T09:00:00"                   # new Once job: unchanged behaviour
    assert r["noLeak"] == "2026-12-21"


def test_empty_prompt_holder_step_is_not_schedulable(harness):
    assert harness["holderReady"] == {"empty": False, "typed": True, "skillStep": True}


def test_model_dropdown_fetches_on_open_and_is_keyboard_operable(harness):
    assert harness["ddOpen"] == {"open": True, "opts": 3, "first": True}
    assert harness["ddKeys"] == {"model": "m-b", "closed": True}


def test_toast_sits_above_the_minimap_and_auto_dismisses():
    """The minimap occupies the canvas's bottom-right 12px..122px; the toast must clear it."""
    toast = re.search(r"\.wf-toast\s*\{[^}]*?bottom:\s*(\d+)px", SRC)
    mini = re.search(r"\.rf-minimap\s*\{\s*width:\s*\d+px;\s*height:\s*(\d+)px", SRC)
    offset = re.search(r"\.rf-panel\.br\s*\{\s*bottom:\s*(\d+)px", SRC)
    assert int(toast.group(1)) >= int(offset.group(1)) + int(mini.group(1)) + 2
    assert re.search(r"setTimeout\(\s*function \(\) \{\s*t\.remove\(\);\s*\},\s*6000", SRC)


def test_inspector_ports_old_page_data_helpers():
    assert "'/api/workflow/memory/'" in SRC and "'/api/config/model/status'" in SRC
    assert "X-CSRF-Token" in SRC and "'/api/workflow/save'" in SRC
    assert "textContent = f" in SRC                        # facts are model-authored: textContent only
    assert 'id="inspfacts"' in SRC


def test_js_validator_matches_the_shared_fixture(harness):
    assert harness["fixtureMismatch"] == []
    assert harness["fixtureCount"] >= 30


def test_branching_graph_loads_validates_and_round_trips(harness):
    assert harness["flowLoad"] == {"edges": 7, "types": "skill,if,skill,skill,merge", "ro": False, "health": 0,
                                   "ready": True, "free": False, "runOrder": "1,2,3,4,5"}
    emit = harness["flowEmit"]
    assert emit["ids"] == "n1:trigger s2:skill s3:if s4:skill s5:skill s6:merge out1:output"
    assert emit["handles"] == ("n1>s2:out/in s2>s3:out/in s3>s4:yes/in s3>s5:no/in "
                               "s4>s6:out/in s5>s6:out/in s6>out1:out/in")
    assert emit["valid"] == [] and emit["mode"] == {"mode": "all"}
    assert emit["q"] == "Did the list include a citrus fruit?"
    assert harness["flowStable"] is True


def test_branching_canvas_draws_ports_and_edges(harness):
    assert harness["flowHtml"]["port"] > 0 and harness["flowHtml"]["yesNo"] is True
    assert harness["flowHtml"]["edgeHit"] == 7


def test_health_names_the_unfinished_if_and_blocks_save_and_test(harness):
    assert harness["flowHealth"]["list"] == [["if_missing_branch", "If needs both branches"],
                                             ["not_connected", "Not connected"]]
    assert harness["flowHealth"]["ifKey"] is True and harness["flowHealth"]["ready"] is False
    assert harness["flowInsp"] is True
    assert harness["flowFixed"] == {"health": 0, "edges": 7, "hist": True}
    assert harness["flowUndo"] == 6


def test_wiring_refuses_loops_second_entry_second_exit_and_bad_ends(harness):
    r = harness["refusals"]
    assert r["loop"] == [True, "That would loop back to an earlier step."]
    assert r["secondEntry"] == [True, "A step can follow one step. Add a Merge step to join paths."]
    assert r["secondExit"] == [True, "A step can lead to one next step. Add a Parallel step to split."]
    assert r["secondBranch"] == [True, "A branch can lead to one next step. Add a Parallel step to split."]
    assert r["trigger"] == [True, "The trigger has nothing before it."]
    assert r["output"] == [True, "Output is the last step."]


def test_delete_bridges_plain_steps_but_not_flow_steps(harness):
    assert harness["edgeRemoved"] == 6
    assert harness["bridged"] is True
    assert harness["ifDeleted"] == {"steps": 4, "anyToIf": False, "edges": 4}


def test_parallel_then_merge_is_ready_and_ordered(harness):
    assert harness["par"] == {"types": "parallel,skill,skill,merge", "health": 0, "ready": True, "order": "1,2,3,4"}


def test_flow_graph_is_view_only_when_flow_is_off_or_format_is_newer(harness):
    assert harness["ro"] == {"ro": True, "msg": "If, Parallel and Merge are not available yet. View only.",
                             "health": 0, "ready": False}
    assert harness["roLocked"] is True
    assert harness["roNewer"] == "Made in a newer version of AI Gator. View only."


def test_unknown_node_type_is_kept_flagged_and_re_saved_untouched(harness):
    u = harness["unsupported"]
    assert u["type"] == "unsupported" and "Unsupported step" in u["health"]
    assert u["emit"]["type"] == "wait" and u["emit"]["data"] == {"secs": 5}


def test_run_rows_map_onto_canvas_nodes_and_pills(harness):
    rr = harness["runRows"]
    assert rr["if"] == {"state": "done", "detail": "yes"} and rr["n"] == 5
    assert rr["skipped"] == "skipped" and rr["running"] == "running"
    assert rr["failed"] == {"state": "failed", "detail": "boom"}
    assert harness["runPills"] == {"yes": True, "skipped": True, "failed": True, "done": True}


def test_test_button_runs_the_saved_workflow_and_follows_it(harness_edit):
    t = harness_edit["testRun"]
    assert t["gateOn"] is True and t["startedActive"] is True and t["active"] is True
    assert re.fullmatch(r"/api/scheduler/jobs/j\d+/run-now POST aigator-fake-api-key", t["calls"][0])
    assert t["calls"][1:] == ["/api/workflow/run/tk1 GET "]
    assert t["node"] == {"state": "running", "detail": None} and t["status"] == "running"
    assert harness_edit["testRunCleared"] is True
    assert harness_edit["testRunNeedsYou"] == {"active": False, "toast": "Test run needs you. See it in Agents."}


def test_tidy_lays_branches_side_by_side(harness):
    assert harness["flowTidy"] == {"yesNoSameRow": True, "mergeBelow": True, "ifBelow": True}


def test_memory_cards_are_clamped_text_nodes_with_a_show_more_path():
    body = SRC[SRC.index("function renderFacts"):SRC.index("function loadFacts")]
    assert "t.textContent = f" in body and "innerHTML" not in re.sub(r"//.*", "", body)
    assert "Nothing learned yet. It learns after each run." in body
    assert "factsShown" in body and "'Show less'" in body and "'Show more'" in body and "'Show fewer'" in body
    assert re.search(r"\.fact \.clamp\s*\{[^}]*-webkit-line-clamp:\s*4", SRC)
    assert 'id="factcount"' in SRC


def test_wiring_marks_every_node_and_read_only_hides_the_insert_buttons():
    assert re.search(r"S\.wire\.moved && S\.wire\.k !== k\)\s*o\.cls =", SRC)
    assert re.search(r"\.rf-node\.nodrop\s*\{[^}]*opacity:\s*0?\.5", SRC)
    assert re.search(r"#canvas\.ro \.eb\s*\{\s*display:\s*none", SRC)


@pytest.mark.parametrize("memory", [False, True])
@pytest.mark.parametrize("branching", [True, False])
def test_a_schedule_built_from_chat_reopens_with_the_same_nodes(tmp_path, branching, memory):
    import json

    import schedule_steps

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    plain = {"type": "step", "instruction": "Say nothing new."}
    mail = {"type": "step", "skill": "email", "instruction": "List unread mail."}
    steps = [mail, plain]
    if branching:
        steps = [mail, {"type": "if", "question": "Any mail?",
                        "yes": [{"type": "parallel", "branches": [[mail], [plain]]}], "no": [plain]}]
    graph = schedule_steps.to_graph("Unread", {"type": "cron", "hour": "8", "minute": 0},
                                    schedule_steps.check(steps), memory)
    script = _RUNNER.split("// 1. legacy")[0] + (
        "t.setFlow(true); t.hydrate(input.G);\n"
        "const g = t.emitGraph();\n"
        "const report = { graph: g, health: t.healthIssues(), issues: t.validateGraph(g, true) };\n"
        "process.stdout.write(JSON.stringify(report), () => process.exit(0));\n"
    )
    (tmp_path / "runner.js").write_text(script, encoding="utf-8")
    (tmp_path / "input.json").write_text(json.dumps({"script": _inline_scripts()[-1], "G": graph}), encoding="utf-8")
    r = subprocess.run([node, str(tmp_path / "runner.js"), str(tmp_path / "input.json")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout.strip().splitlines()[-1])
    saved = report["graph"]
    # The builder must accept it as it is, or Schedule is greyed out until the user rewires it.
    assert report["health"] == [] and report["issues"] == []

    def shape(g):
        steps = [n for n in g["nodes"] if n["type"] in ("skill", "if", "parallel", "merge")]
        return ([(n["type"], (n.get("data") or {}).get("instruction"), (n.get("data") or {}).get("question"),
                  bool((n.get("data") or {}).get("skill_free"))) for n in steps], len(g["edges"]))

    assert shape(saved)[0] == shape(graph)[0]
    assert any(n["type"] == "memory" for n in saved["nodes"]) is memory
    if branching:
        assert shape(saved)[1] == shape(graph)[1]
