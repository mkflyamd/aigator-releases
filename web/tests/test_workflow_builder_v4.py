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
                   'motlab', 'wf-port', 'startConnect', '🐊', '🧠', '⏰'):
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


def test_chain_derived_edges_no_free_connect():
    js = "\n".join(_inline_scripts())
    for banned in ('onConnectMove', 'startConnect', 'wf-temp', 'drag left dot'):
        assert banned not in js, banned


# ── Behavioral contract: run the page's real script under node with a DOM stub ──
_RUNNER = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const stubs = {};
const el = () => ({
  style: {}, className: '', innerHTML: '', value: '', disabled: false, title: '', lastChild: {},
  clientHeight: 700, clientWidth: 900,
  addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
  getBoundingClientRect() { return { top: 0, left: 0 }; },
  querySelector() { return el(); }, remove() {},
});
global.window = { addEventListener() {}, gatorShell: {} };
global.document = {
  getElementById(id) { return stubs[id] || (stubs[id] = el()); },
  addEventListener() {}, querySelector() { return null; },
  createElement() {
    return { set textContent(v) {
      this.innerHTML = String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    } };
  },
  body: { appendChild() {} },
};
global.location = { search: '' };
global.navigator = { platform: 'Win32' };
global.performance = { now: () => 0 };
global.fetch = () => new Promise(() => {});
const body = input.script.replace(/\}\)\(\);\s*$/,
  'window.__t = { S: S, emitGraph: emitGraph, hydrate: hydrate, moveStep: moveStep, ' +
  'dragTarget: dragTarget, undo: undo, redo: redo, render: render, iconFor: iconFor, attr: attr, ' +
  'openPicker: openPicker, closePicker: closePicker, addAt: addAt, pickerList: pickerList, ' +
  'loadPalette: loadPalette, stepName: stepName, palState: function () { return palState; } };})();');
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
];

// 5. reorder + drop-slot math (5 steps, 700px canvas -> z=.7308, ty=65)
t.hydrate({
  nodes: [{ id: 'n1', type: 'trigger', data: { type: 'interval', minutes: 60 } }].concat(
    ['a', 'b', 'c', 'd', 'e'].map((id, i) => ({ id: 'n' + (i + 2), type: 'skill', data: { id: id, instruction: id } }))),
  edges: [1, 2, 3, 4, 5].map(i => ({ source: 'n' + i, target: 'n' + (i + 1) })),
});
const ids = () => t.S.steps.map(s => s.id).join('');
const z = Math.max(.62, Math.min(1, (700 - 130) / (7 * 60 + 6 * 60))), ty = 65;
const clientYOfSlot = (slot) => ty + (slot * 120 + 30) * z;      // slot 0 = trigger, 1..5 = steps, 6 = output
out.slots = [0, 1, 2, 3, 4, 5, 6].map(s => t.dragTarget(clientYOfSlot(s)));
out.slotNoise = [t.dragTarget(clientYOfSlot(3) - 20), t.dragTarget(clientYOfSlot(3) + 20)];
t.render();
out.chainHtml = { edges: count(html(), 'class="rf-edge"'), adds: count(html(), 'data-add='), nodes: count(html(), 'class="rf-node'),
                  minimap: html().includes('rf-minimap'), outNode: html().includes('Report in Gator chat'),
                  marker: html().includes('markerWidth="12.5"') && html().includes('auto-start-reverse') };
const u = t.S.steps.map(s => s.uid);
t.moveStep(u[0], 3); out.afterMove = ids();
t.undo(); out.afterUndo = ids();
t.redo(); out.afterRedo = ids();
t.moveStep(u[0], 99); out.afterBadMove = ids();      // out of range: ignored
t.S.drag = { uid: u[2], moved: true, to: 1, from: 2 };
t.render();
out.dragHtml = { hot: html().includes('class="rf-edge hot"'), hotMarker: html().includes('url(#ah)'),
                 moveHere: html().includes('Move here'), lift: html().includes('rf-node sel lift'),
                 nodes: count(html(), 'class="rf-node') };
t.S.drag = null;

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
  const all = picks(t.pickerList());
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
  console.log(JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    import json

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    from .test_workflow_routes import GRAPH, GRAPH_V4

    d = tmp_path_factory.mktemp("wfharness")
    (d / "runner.js").write_text(_RUNNER, encoding="utf-8")
    (d / "input.json").write_text(json.dumps(
        {"script": _inline_scripts()[-1], "GRAPH": GRAPH, "GRAPH_V4": GRAPH_V4}),
        encoding="utf-8")
    r = subprocess.run([node, str(d / "runner.js"), str(d / "input.json")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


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
    assert harness["presets"] == ["10m", "hourly", "daily", "weekdays", "custom", "once", None]


def test_drop_slot_math_and_history(harness):
    # pointer over chain slot j (0 = trigger, 6 = output) targets step index j-1, clamped
    assert harness["slots"] == [0, 0, 1, 2, 3, 4, 4]
    assert harness["slotNoise"] == [2, 2]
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
    assert ok["sugg"] == ["email", "teams", "browser", "jira", "calendar", "slack"]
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
