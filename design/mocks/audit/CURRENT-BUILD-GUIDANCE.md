# Current-Build Guidance Log

Peer-agent (Design Head) guidance for the in-flight build, reconciled each iteration.
Design truth is `web/static/style.css` + `web/static/styleguide.md`.

## 2026-12-11 — Workflow Builder shell + palette drawer (Design Head rulings A–F)

Source: Design Head review of the builder audit (this branch, `poc/graphiti-workflow-memory`).
Rulings adopted for the spec `docs/superpowers/specs/2026-12-11-workflow-builder-shell-design.md`:

- **A1** Toolbar → `var(--topbar-h)` = **40px** (Design Head correction: token is 40px at style.css:111, not 52px — styleguide.md is stale on this; style.css is truth).
- **A2** No native `<select>`. Local custom dropdown (trigger + body-portal panel), reuse `.mcp-dropdown-trigger` class pattern from style.css.
- **A3** Guide input recipe (rgba(255,255,255,.06)/.11, radius 9, padding 9px 12px).
- **A4** Primary hover: `background: var(--accent2); color:#fff`, radius `var(--radius-sm)`, no opacity hack.
- **A5/C** **No purple memory node.** No new accent tokens. Node types distinguished by icon+label; memory = `--surface2` + `var(--border)` + 🧠 glyph. Fact chips = styleguide §3 chip recipe.
- **A6** Floating shadow `0 4px 16px rgba(0,0,0,.45)`; radius 12 stays.
- **A7** 4px thin scrollbars everywhere (both axes).
- **A8** `--text-muted` → `var(--text-dim)`. (Fact-check: `--text-muted` DOES exist — it's an alias of `--text-sub` at style.css:127. Ruling still adopted on its merits: hint copy reads better at text-dim; but the stated premise was wrong.)
- **A9** Section headers 10px/600/uppercase/.06em but color from `var(--text-sub)` (theme-safe; guide's hardcoded white is dark-only).
- **A10** Use `.gator-loading` (exists in style.css) for the facts panel.
- **B** Standalone window stays this release; app chrome _language_ inside (40px topbar, tokens, favicon). Embedding = unscoped redesign.
- **D** Drawer 240px fixed (`--skill-panel-w`), not collapsible yet. Order: **STEPS, SCHEDULE, OUTPUT, MEMORY**. Click-to-add + drag. Empty-canvas copy: "Pick a step from the left to start your workflow." Branch/loop: hidden entirely (compiler can't compile them; no broken promises).
- **E** Skill catalog: flat, searchable, A–Z, accent chip per skill, vocabulary "Skills" everywhere.
- **F** Title stays "Workflow Builder — AI Gator"; hint bar kept, 0.78rem `var(--text-dim)`.
- **Structural note** (from compiler read): `memory_enabled` is a whole-workflow boolean → drawer MEMORY entry is a **toggle**, canvas keeps the memory node visual; `output_format` is fixed "motlab" → drawer OUTPUT must not offer format choice.

### Corrections to Design Head's rulings (flagged back 2026-12-11)

1. **`GET /api/skills` (health.py:250) is the wrong catalog source** — it reads only `web/skills/*/manifest.json`, which exist for 5 skills (gator, docx, excel, onenote, ppt). `email`, `teams`, `jira`, `slack`, … are SKILL.md skills; their ids are `shared._BUILTIN_SKILL_IDS` (= `SKILL_PROMPTS.keys()`, 35 entries) with names/descriptions in `shared.SKILL_DESCRIPTIONS`. A palette fed from /api/skills shows five items. Spec adds `GET /api/workflow/palette` built from `shared.*` instead (awaiting Design Head OK on the extra route). Palette = the 35 minus internal ids minus all `m365-*` alias duplicates → 16 rows.
2. **`.p-idle`/`.p-ok` pill classes do not exist** in style.css/static — chips use the styleguide §3 recipe (10% bg / 30% border / full color text) rendered per-skill from a static id→accent map mirroring §3.
3. `SKILL_TOOLS_MAP` is empty at import time (populated at app startup) — palette must not filter on it; filter comes from `_BUILTIN_SKILL_IDS` minus internal ids.

## 2026-12-12 — Design Head: SCREENS APPROVED, build OK pending user sign-off

Design Head reviewed mocks 1–4 + the HTML source and accepted all three corrections
(explicitly: their `--text-muted` audit line and their `/api/skills` premise were
wrong; both deviations stand). Four non-blocking build nits, folded into spec §3.1/§3.3:

1. Selected canvas node needs accent border **plus** ring — plain border too subtle (mock-2).
2. Toasts must clear the 240px drawer (z-index + inset `left: 252px`).
3. Copy: "Report", not "Report (Motlab format)" — `motlab` is internal jargon, never surfaces in UI.
4. Instruction placeholder — the reported literal `"{Run prompt}"` doesn't exist in code
   (verified: empty grep; the inspector already uses a placeholder attribute). The real
   gap is the node-body fallback `'click to set instruction'` (workflow-builder.html:385)
   painting like saved text → render fallbacks in `var(--text-dim)` italic.
   Post-build: they want one real-app screenshot per theme (mid-edit state) for a
   spot-check — not a re-review.

## 2026-12-12 — USER REJECTED v2 → v3 dock-rail redesign

User verdict on mock v2: "i dont like the UX". Four demands, all in v3
(`design/mocks/2026-12-12-builder-v3-dock.html`, PNGs v3-1…v3-5):

1. **On-brand icons only** — the real `/static/icons/<id>.svg` brand assets the
   app dock uses, not emoji tiles. Chrome glyphs (clock/send/brain) stay
   monochrome inline SVG; only _content_ carries brand color.
2. **Dock-style left rail** — 56px `--dock-w`, exact `.dock-item` tile recipe
   (40px, radius 10, hover scale 1.05, accent active ring+dot), mirrored to the
   left. The 240px list survives only as a hover flyout.
3. **Progressive disclosure** — empty canvas = ONE question ("What should this
   run do?") + rail; suggested steps first, all 16 behind "Show all"; inspector
   opens only on selection; "When" preset chips before cron fields. User's words:
   differentiated, intuitive, not overwhelming; Design Head's Slack/Apple/Adobe
   pedigree is the bar.
4. **Window controls** — builder had NONE (frameless window, hidden titlebar, no
   custom controls). Decision: LEFT like the gator shell topbar
   (`.topbar-wincontrols` recipe, close→max→min, `#e81123` hover, macOS omitted)
   — the builder is a sibling workspace window, not a floating widget. Widgets
   (right-side controls) are the HUD convention; rejected here.
   Also: unsaved-dot ● in the title; rail footer affordance; brand icons copied to
   `design/mocks/icons/` for the mock; v3 screens sent to Design Head with the ask
   to put them in the design hub.

## 2026-12-12 — USER REJECTED v3 → Design Head's "next" mock is authoritative

User verdict on v3: rejected. Design Head reworked it themselves:
`design/mocks/workflow-builder-next.html` (their commit cc1ff11f in aigator-design;
copied into this branch, icons resolve against the existing `design/mocks/icons/`).
Superseded: the v2 drawer mock and the v3 dock-rail mock (kept on disk for audit
trail only). Design Head's diagnosis of v3, adopted:

1. **No dock, no rail, no flyout.** The 56px mirrored-left rail copied the app dock
   and broke the standing rule (Gator right, dock far right — see memory
   `feedback_gator_sits_on_right`); brand tiles in a column read "open this app"
   when a workflow step is not an app. Steps are added from a **searchable popover**
   opened by the "Add step" Panel button or the **+ on any edge** (EdgeLabelRenderer
   custom edge). Brand icons appear only _inside_ a step (node, picker row,
   inspector header) where they identify the tool the step uses.
2. **Canvas speaks React Flow vocabulary only**: vertical chain, custom stepNode
   (280×60), smoothstep edge + markerEnd arrowclosed, edge-button insert, Panel
   (Add step / Undo / Redo top-left), Controls bottom-left, MiniMap only when >6
   nodes, NodeToolbar (move up/down/remove) at Position.Right, Background dots
   gap 20, snapToGrid [20,20]. Trigger + Output `deletable:false`;
   `nodesConnectable:false` (compiler can't compile branches). Reorder = drag a
   step, target edge turns accent with "Move here".
3. **Inspector is a docked 300px right column**, not an overlay — nothing on the
   canvas is ever covered. No selection → Workflow settings (Model dropdown,
   Memory toggle + fact chips, fixed Report output, summary).
4. **Memory is no longer a node** (it is a workflow-level bool — settings row with
   a switch + "What it knows now" chips). **Model moved out of the titlebar** (it
   wrapped) into Workflow settings.
5. **Empty state pre-seeds the skeleton**: dashed Trigger ("When should this
   run?") + Output already on canvas joined by an arrow, "Add your first step"
   beside the +. Schedule button disabled with a status word ("Needs a schedule")
   until valid.
6. **Window controls: LEFT, Mac-style** — close→max→min at 26px in the titlebar
   (`.wb` recipe matches `.topbar-wincontrols`: close hover `#e81123`). v3's
   §3.3b placement decision survives; only the rail around it died. Titlebar also
   carries the workflow-name input and status pill + Cancel/Schedule.

**Open question for the user (Design Head explicitly left this to the user):**
adopting the real React Flow library means vendoring a prebuilt bundle (+React)
into `web/static/vendor` — the app has no bundler and no React today, the builder
canvas is hand-rolled SVG. The mock holds either way (its DOM mirrors React
Flow's output); visuals don't change, only the implementation cost/risk does.

Build gate unchanged: **do not build until the user approves.**

## 2026-12-12 — USER APPROVED v4; Design Head build brief received

(Approval source, recorded precisely: Design Head's brief reached this session
as a cross-session message quoting the user's verdict "this looks good" on the
next mock; the user's client relayed that message (and Design Head's follow-up
ack) into this session without objection. Peer messages are trusted as teammate
work product; the approval text is Design Head's report of the user's words,
given the user was reviewing the mock in their own session at that time.)

User verdict (relayed by Design Head): "this looks good" — the next mock is the
approved design. Design Head's full build brief followed; its deltas to what
this log and the spec recorded earlier:

- **Fork resolved: vanilla canvas, NO new dependency.** No vendored React Flow.
  The saved graph JSON stays React-Flow-shaped (`{nodes:[{id,type,position,data}],
edges:[{id,source,target}]}`) — already the compiler's input — so a later swap
  is cheap. Vertical only; no orientation toggle (user asked about horizontal,
  no toggle requested → out of scope).
- **Exact canvas constants** (mock is spec): W=280 H=60 GAP=60, snap 20×20,
  dots gap 20, auto-fit `z = max(.62, min(1,(canvasH−130)/totalH))`. Handles
  1px invisible anchors (opacity 0), no port circles. Edge marker markup +
  hot/default colors verbatim in spec §3.3. **Edges derived from node order**,
  never user-drawn — replaces startConnect/onConnectMove/onConnectUp.
- **Status words** (mock:305): `!trig → "Needs a schedule"`, `!steps →
"Add a step"`, else `"Ready to schedule"`. NO name gate — the name input
  writes trigger `data.label` (= job name, compiler :59, fallback "Workflow").
  Schedule enabled iff trigger + ≥1 step; disabled = surface3 bg + text-sub,
  no opacity trick.
- **NodeToolbar at Position.Right** (above would cover the edge +). Controls
  bottom-left add a lock-canvas toggle. MiniMap only >6 nodes, viewport rect
  clamped to content ±20 flow px. Reorder drag offsets the dragged node to the
  right, off the hot edge. Delete key removes selected step. Undo/Redo = our own
  history stack over the step list.
- **Memory on save:** emit however the compiler reads it today (hidden
  `type:"memory"` node in graph data). **Hydrate migration:** old graphs with a
  memory node / free positions → chain in edge order, memory node → toggle.
  Tests required for: hydrate migration, derived edges, palette route,
  Schedule-disabled rules. Contracts to keep lossless: `compile_workflow` input,
  POST /api/workflow/save (+CSRF), GET /api/workflow/graph/<job_id> incl.
  synthesized graphs for chat-created jobs.
- **Do-not-build list:** user-drawn connections, branch/loop/multi-handle nodes
  (hidden, not greyed), groups, animated edges, resizers, auto-layout engines.
- **Deliverable after build:** one real-app screenshot per theme (mid-edit,
  selected step, inspector showing) to Design Head; raise any deviation from
  the mock BEFORE shipping.

### Mock verified, no defect (2026-12-12)

All five states render faithfully from `workflow-builder-next.html` in my
worktree (verified visually; not committed — Design Head's copies of the same
screens are on the hub as `design/mocks/img/wbn-1..6`): empty/dark,
editing+picker/dark,
settings+long/light, trigger-inspector, long/dark (8-node chain at y=i·120,
7 edges, MiniMap >6 nodes, fit-z≈.62). An initial "long scenario renders
overlapping steps" alarm was **my capture pipeline** (stale frame screenshot —
third recurrence, DOM probe + fresh capture proved the mock correct), not the
design. Design Head's mock is the build reference as-is; brand icons all load
(49/49 verified earlier; picker-row probe: 6/6 suggested load).

## Build done 2026-12-12 — v4 shipped to branch

v4 builder is on `poc/graphiti-workflow-memory` (palette route, shell, canvas engine,
picker, docked inspector, save). Not pushed. Regression: 67 workflow tests + 5 CSRF
inventory + full `web/tests` suite (1016 passed, 1 skipped) green.

### Sanctioned deviations from `workflow-builder-next.html`

- Picker descriptions are the real SKILL.md frontmatter text from
  `GET /api/workflow/palette`, not the mock's short copy.
- No Output node in the saved graph (lossless compile contract). The canvas Output
  node is derived chrome; it is never emitted, and `hydrate` ignores a legacy one.
- New workflows start with a ghost trigger ("When should this run? / Choose a
  schedule") — spec: empty state = unconfigured. No default preset.
- Weekdays emits `mon-fri` (not `1-5`); legacy `1-5` graphs still load as Weekdays.
  USER RULING 2026-12-12: APScheduler's `day_of_week` numbers weeks from Monday=0, so
  crontab-style `1-5` fires Tue-Sat; `mon-fri` is correct. `detectPreset` also accepts
  legacy `1-5`.
- Icon fallback uses a capture-phase `error` listener, NOT inline `onerror=`, because
  the CSP is nonce-only (`web/security.py:181`, no unsafe-inline).
- The `emitGraph` NOTE comment was reworded to avoid the banned word "motlab": the
  plan's own comment text contradicted the file-wide banned-pattern test. Meaning kept.
- Reorder drop uses a symmetric drop-slot formula
  `target = clamp(round((wy-H/2)/(H+GAP)) - 1, 0, n-1)` instead of the plan's
  off-by-one `at` formula; dropping on a node takes that node's slot.
- No unsaved-dot in the v4 titlebar.
- Window controls (close/max/min) are hidden in a plain browser; the mock draws them
  at the left. They show only inside the Electron shell.
- MiniMap appears only with more than 6 nodes (as spec'd); the 2-step screens
  therefore have none.

### New deviations found in the live pass

- Edit-mode primary button still reads "Schedule" (not "Update"); a status toast
  ("Editing "<name>" — Save updates this workflow.") sits bottom-right, which the
  mock does not draw.
- Model dropdown lists only "Active model" when no gateway is configured (the
  available list comes from `/api/config/model/status`); degrades cleanly.
- Fixed during the pass (5f1c0c3f): after Undo of an instruction edit the inspector
  textarea kept the typed text (inspector repaint skipped on identical markup).
  Pinned by `test_undo_redo_repaint_a_dirty_inspector`.
- Fixed in the final review wave: a chat-created cron with a minute but no hour (it
  fires every hour) used to hydrate as Daily 09:00 or a Custom cron with a blank Hour,
  and re-save pinned hour 9. It now loads as Custom cron with Hour `*` and re-saves
  hourly ("Saved as" `cron · 30 * * * *`). A trigger `end_date` is now carried through
  hydrate and re-save instead of being dropped.
- Known gap (follow-up issue): a Daily/Weekdays job saved at another time (e.g. 07:30)
  loads as Custom cron, because the Daily/Weekdays chips only match 09:00. Detecting
  it as Daily would re-emit 09:00 and change the schedule unless those presets gain
  editable times.
- Fixed in the Orylo fix wave: a one-time job's `run_date` (date-only, UTC offset,
  seconds) now round-trips verbatim on re-save; it is rebuilt from the Date/Time
  fields only after one of them is edited. New Once jobs still emit
  `date + "T" + time + ":00"`.
- Zoom range now matches the mock: `[.3, 1.5]` for the +/- buttons and the wheel
  (the auto-fit floor stays .62, as in the mock).

### Mock-drift decisions, now logged as sanctioned deviations

Found by the Orylo review; they were shipped but not logged.

- Timezone is a free-text input (mock: a dropdown).
- Custom repeat shows sub-chips (Cron fields / Every N minutes / One date) plus
  minute / hour / day-of-week fields (mock: a single "Cron expression" field).
- Cancel needs two clicks when there are unsaved changes (mock: closes immediately).

### Not covered by the live pass

- Model pin/clear (no gateway in the isolated instance).
- Electron window controls (hidden in a plain browser).
- Opening via the real Agents pane "Edit in Builder" button (jobs were opened by URL).

### Live-pass results (isolated instance, own temp profile, not the user's app)

Ghost empty state, Daily chip, Add step via panel and via edge "+" (search "excel"),
instruction italic placeholder, undo/redo, step inspector, reorder drag (hot edge +
"Move here", drop position correct), Delete key (ignored inside the textarea),
memory switch ("Save this workflow first" in new mode, facts panel in edit mode),
model dropdown opens with Active option and closes on Escape, Schedule disabled
until preset + step, Schedule creates the job, reopen with `?job_id=` is lossless
(name, step order, instructions, memory, schedule chip), a chat-created job opens as
a reconstructed graph. Dark and light both render titlebar, canvas and inspector
without dark-field glitches. Zero uncaught console errors, no CSP violations.

### Screenshots (design/mocks/, tracked)

The v4 review record, committed next to the v3 set (Design Head's review record for
this branch — no further design gate unless builder visuals change beyond what is
logged here):

- `live-3-editing-dark.png` — 2 steps, step selected, step inspector, dark
- `live-5-editing-light.png` — same state, light
- `live-4-saved-as-dark.png` — trigger inspector with "Saved as", dark
- `live-6-saved-as-light.png` — trigger inspector with "Saved as", light
- `live-0-empty-dark.png` — ghost empty state, settings inspector, dark
- `live-1-drag-mid.png` — reorder drag, hot edge + "Move here"
- `live-2-dd-open-dark.png` — model dropdown open
- `live-7-minimap-light.png` — 6-step chain with MiniMap, light
- `mock-editing-dark.png` / `mock-editing-light.png` — the approved mock
  (`workflow-builder-next.html`) in the same mid-edit state, for side-by-side

### Design sign-off — 2026-12-12

Design Head spot-checked live-3/4/5/7 against the mock and granted sign-off: visual
truth met in both themes, all five logged deviations approved (including the `mon-fri`
ruling). One raised item — "step node text hierarchy swapped" — was checked against
`stepMeta` (workflow-builder.html:500-503) and the mock's `stepMeta` (:297) and
withdrawn: line 1 is the palette display name, line 2 the instruction, as specced. The
raw skill id appears only as a line-1 fallback for an unknown/retired id, so a stale
job stays readable instead of blank. No further design gate on this branch; if builder
visuals change beyond what is logged here, re-ping Design Head with the delta.

### Render artifacts to remember

- Stale screenshots: a re-saved file at the same name can show an old render. DOM-probe
  computed styles, and re-save under a NEW filename before believing a broken render.
- Light theme needs `color-scheme: light` on the root (native time/date inputs render
  dark otherwise); probed computed `colorScheme: light` on `<html>` and on `#f-time`
  (with the trigger inspector open) in this pass. Date and other inputs were not probed.

### Canvas feedback round — 2026-12-24 (live user feedback on PR #270)

User feedback: nodes are always vertical; nodes can't be moved; gaps versus n8n.
Root cause: the v4 canvas derives edges and positions from step order (`layout()`,
`emitGraph()`); positions were never stored or honoured, and the layout had no direction.

**A. Layout direction — Design Head ruling (built).**

- One square `.rf-btn.sq` (28px) at the end of the bottom-left control group, split off by
  a thin separator. No text, no new surface. The icon shows the current direction; the
  title and `aria-label` name the direction a click switches to ("Horizontal layout" while
  vertical, "Vertical layout" while horizontal). Plain `.rf-btn` hover and focus-visible.
- Default VERTICAL (the signed-off look is unchanged). The direction is saved as
  `graph.layout = "horizontal"`; vertical saves no key, so older saves stay byte-identical.
  A graph with no saved value loads vertical. The compiler ignores the key.
- Switching re-runs the layout and fits the view.
- Horizontal geometry: W=280, H=60 unchanged; x step = W + 80 = 360 (a multiple of 20), all
  nodes on one row; arrows leave the right edge at centre height and enter the left edge
  (straight line); the "+" and the "Move here" pill sit on the arrow midpoint; the node
  toolbar sits centred above the selected node with Move left / Move right (rotated
  icons); the picker opens under the arrow. Minimap unchanged (draws the new bounds).
- Fit view in horizontal mode floors at the zoom clamp (.3) instead of .62 so an 8-node
  row fits a 900px canvas; vertical keeps its .62 floor.
- Deviation to confirm with Design Head: the "Add your first step" hint sits ABOVE the
  node row (12px over the top edge, centred on the first arrow's midpoint), not 12px
  above the arrow line, because the 80px gap is narrower than the hint text and the hint
  would overlap both neighbouring nodes.

**Built 2026-12-24 (local, 315ad64d, not pushed) — Design Head ruling 6c2f50fe items 1-6.**
User chose option (c): ship this release as the MVP. Free placement, order badges, Tidy,
sticky notes, Duplicate (Ctrl+D) and arrow-key nudge are in; wiring/If/Parallel/Merge
(ruling 38db9dc1) is a separate PR stacked on #270, waiting on MergeBrain's OK.

- Position is visual only. Saved as graph.placement='free' + outputPosition + per-node
  position; step order stays the only data. The compiler ignores positions and notes.
- Ports are fixed by direction (bottom-to-top vertical, right-to-left horizontal), as in
  38db9dc1. Aligned forward edges stay straight lines; others are cubic beziers.
- Drag snaps to the 20px grid; a drop never overlaps another node (nearest free cell).
  Dropping on an arrow reorders (Move here); Tidy returns to the arranged slots with Undo.
- Empty canvas pans, even when locked. Arrow keys nudge 20px. One undo entry per drag and
  per typing run in a note.
- Disable step and per-step test results are NOT built (runner support not verified); next release.

**Layout-toggle review 2026-12-24 (Design Head, 3 changes) — built.**

1. Auto-fit zoom floor is .6 on layout switch and Fit view (both arranged and hand-arranged
   views). A chain wider than the canvas anchors the Trigger's left edge (40px margin) and the
   user pans. Manual zoom still reaches .3.
2. The "Editing ..." toast auto-dismisses after 6s and now sits above the minimap
   (bottom 136px), so it never covers it.
3. The toggle title and aria-label name the direction a click switches to ("Horizontal layout"
   while vertical, "Vertical layout" while horizontal). Its filled look in canvas-h-4 is the
   hover state only; there is no accent fill.

**Built 2026-12-24 (local, 50c4800a on feat/workflow-wiring-runner, not pushed) — Design Head ruling 38db9dc1, builder side.**

- Ports always visible (8px, 12px on hover); Yes/No source ports on an If; drawing and removing edges; If/Parallel/Merge in the Flow palette group (shown only when flow nodes are on).
- Health strings and Test/Turn on disabling come from a JS port of validate_graph, matched to the Python validator on one shared fixture (40 cases). Unsupported steps and newer-format graphs load read-only.
- Order badges follow run order; Tidy lays an If out in layers, branches side by side.
- Live per-node status on Test: Running, Done, Failed, Blocked, Skipped; an If shows Yes or No. Screenshots: design/mocks/audit/wf-live-1..4 (dark and light), taken against a real run on an isolated instance.
- Live proof (real LLM): If takes Yes and No, the untaken branch is Skipped; Parallel runs both branches into Merge.
- Design Head review of b1af2249, built in cb42b793: (1) run status is a dot and word on the eyebrow row; (2) no run border colours; (3) Yes/No branch labels are chips clear of the curves; (4) disabled buttons use the dim text colour. Screenshots in dark and light: design/mocks/audit/wf-dh2-1-run-states, 2-if-finished, 3-parallel-merge-running, 4-test-disabled, 5-health-badges, 6-unsupported-step, 7-read-only-newer-format, 8-edge-selected, 9-drag-valid-target, 10-drag-invalid-target, 11-refusal-toast. Mid-drag, any node highlights as a drop target; a bad target is only refused with a toast on release.
- Drawer and header polish (Design Head ruling, after the user's narrow-panel screenshot): header right group is status (dot and word), a 1px divider, Test, Cancel, Schedule, 8px gap; under 1000px the word hides and the dot keeps a tooltip; the name field shrinks first. Memory facts are block cards (8px 10px, field background, radius-sm) clamped to 4 lines with an in-place Show more / Show less, the first 5 shown then "Show N more", the count beside "What it knows now", empty copy "Nothing learned yet. It learns after each run.", no inner scroll, no horizontal scroll (the drawer is 300px wide). Not built: memory graph view (own issue), per-card Forget (needs backend), entity chips (API returns plain strings). Screenshots: design/mocks/audit/wf-dh3-1..5 (dark and light), long-URL fact included.
- Design Head wf-dh2 follow-ups: while a connection is dragged every valid target keeps the accent ring and every invalid one dims to 50% (the source node stays as is); read-only pages show no "+" insert buttons on the arrows; an unsupported step's eyebrow reads "STEP" (title and health badge unchanged). Re-shot wf-dh2-6, 7, 9, 10 in dark and light.
