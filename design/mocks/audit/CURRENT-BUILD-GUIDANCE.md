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
- **B** Standalone window stays this release; app chrome *language* inside (40px topbar, tokens, favicon). Embedding = unscoped redesign.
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
   monochrome inline SVG; only *content* carries brand color.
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
