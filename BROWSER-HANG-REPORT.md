# /browser hang — root cause, fix, and evidence

Branch: `fix/browser-hang` (rebased onto origin/main `46e25a22`). Worktree:
`C:\Users\maykulka\POCs\aigator-browserfix`.
Test evidence (screenshots): `C:\Users\maykulka\POCs\aigator-releases\ui-test-{1,2,3}*.png`
and `ui-int-*.png`.

## What this PR does, and does not do

This PR makes a stuck tool **visible and bounded** in the chat turn, and fixes the
Browser settings so there is one question ("which browser") and native Chrome/Edge
always run in Gator's own isolated profile. It does **not** prove or cure a defect
inside a native browser launch itself; see "Separate defect" at the end.

## Root cause (two faces of one defect)

The chat stream loop in `web/routes/chat.py` had a two-tier idle watchdog
(`_FIRST_TOKEN_TIMEOUT_S` / `_INTER_CHUNK_TIMEOUT_S`) that sets `_idle_triggered`
and, on the next loop iteration, emits a `stalled` event and ends the turn. Two
problems:

1. **A long-running tool was read as a silent model.** While a tool runs it emits no
   SSE chunk, so the inter-chunk watchdog tripped mid-tool, killed the turn, and
   (worse) DISCARDED the model's follow-up once the tool returned. In the old code the
   stalled banner even quoted the last *tool* error as "(… went silent …)".

2. **A genuinely stuck tool hung the turn forever.** The loop blocked on a bare
   `await _stream_gen.__anext__()`. When the tool never returned, that await never
   completed, so `_idle_triggered` was never re-checked and no `stalled` event was ever
   emitted — the turn sat on "Executing browser_navigate…" indefinitely. This is what
   the live incident (task 38654f87) hit.

## Condition 1 — bounded suspension of the watchdog

- `agent_loop.tool_in_flight(context_id, name, max_seconds)` is a marker around the
  actual `await execute_tool(...)`. It wakes the watchdog on start and end.
- The browser tool passes its OWN cap: `browser_timeout + 15s` margin. Other tools use
  a global fallback `GATOR_TOOL_IN_FLIGHT_MAX_S` (default 370s).
- The watchdog pauses the clock while a tool is in flight, but **bounded by that
  tool's cap**: at the cap it fires `_idle_triggered` with phase `"tool"`, so a stuck
  tool still ends the turn with a clear, named message — never a silent hang.
- Verified live: stuck browser task reported at `browser_timeout(10)+15 = 25s` with
  "Gator stopped waiting on browser_navigate — it didn't return within its time limit.
  Click Continue…" (screenshot `ui-test-2-stalled-tool.png`).

## Condition 2 — was it a silent model or a stuck tool?

**It was a STUCK TOOL, not a silent model.** Evidence from
`aigator-integration/logs/server-20261204-185852.log` for task 38654f87 (context
nzs8c84t):

- `[provider] done … tool_calls=['browser_navigate']` — the model asked for the tool.
- `POST /api/browser/confirm/… 200 OK` — the user allowed it.
- Then `GET /api/browser/status` polling only, and **no further app log line** —
  the turn never emitted `tool_result` or `browser_hitl:done`.
- `~/.gator/tasks.db` has **zero rows** in `turn_log` / `tool_call_log` for 38654f87 —
  the turn never logged completion.
- `=== uvicorn exited after 180s … KILLED EXTERNALLY ===` — the process was killed
  externally while the tool was still in flight.

So the post-tool provider call never happened: the turn was stuck INSIDE
`execute_tool` (the browser task), below run_browser_task's own 300s bound — consistent
with a hang in the native-browser launch/setup path. The old stalled banner wrongly
attributed this to the model "going silent".

**Message fix:** the stalled message is now chosen by phase — `"tool"` → "stopped
waiting on <tool>"; `"first token"` → "the model didn't start responding in time";
`"mid-stream"` → "the model went quiet mid-response". A tool error is never quoted as
"went silent". Verified live in `ui-test-3-error-then-slow-model.png`: the tool error
renders as its own bubble, and the later model stall says "the model didn't start
responding in time", not the old quoted-error text.

## Condition 3 — target branch

This PR is aimed straight at `main` (rebased onto `46e25a22`), not at
`integration/all-prs`. The earlier integration-merge notes no longer apply and are
deliberately dropped: `browser-hang-onto-integration.patch` stays out of this PR.

## Condition 4 — real-UI tests (own instance, port 8055; user's 8006 never touched)

Both driven through the real Gator UI (chrome-devtools), real routes, real idle
watchdog, real SSE. The browser tool was stubbed (no real Chrome); the model was
real in test 2 and scripted in test 3 (documented below) for deterministic timing.

1. `ui-test-1-executing.png` — reproduction: real model + stuck browser tool →
   "Gator is on it… browser_navigate … Executing browser_navigate…", stuck. The symptom.
2. `ui-test-2-stalled-tool.png` — same, but the fix fires at the tool cap (~25s):
   "Gator stopped waiting on browser_navigate — it didn't return within its time limit.
   Click Continue…" + Continue button; prompt bar unblocked. (Real model, real route.)
3. `ui-test-3-error-then-slow-model.png` — tool errors fast, then the follow-up model
   turn exceeds the budget: tool error shown as its own bubble, then "Gator stopped —
   the model didn't start responding in time." The MODEL is named, not the tool.
   (Scripted provider for deterministic 40s follow-up delay; all else real.)

Server side: `[chat] … provider=ScriptedProvider` and `POST /api/browser/confirm/… 200`
confirm the real route/confirm flow; the `stalled` + `[DONE]` frames are what render the
Continue affordance and re-enable the prompt bar (the UI state change is the proof the
frames arrived).

## Tests

- `web/tests/test_idle_watchdog_tool_in_flight.py` (new, 6 tests): long tool delivers;
  stuck tool names itself with exactly one `[DONE]`; silent model still reports as the
  model; marker scoping/nesting/raise; start+end wake.
- Existing `test_idle_watchdog_human_wait.py`, `test_chat_silent_turn_fallback.py`,
  `test_csrf_route_inventory.py` all still pass (10 + 6 green with the new file).

## Condition 4b — live UI on a throwaway worktree

An earlier round ran the same three scenarios against a throwaway worktree of the
integration tree (`9a3a877e`, which had folded an earlier copy of this patch), never the
live tree and never the user's app. The results below are that evidence and still stand;
the current branch is rebased on `main` and needs no integration step.

Throwaway path: `C:\Users\maykulka\POCs\aigator-browserfix-live` (git worktree of
`9a3a877e`). Isolation: a launcher patches `pathlib.Path.home()` to
`C:\Users\maykulka\AppData\Local\Temp\gator-live-home` BEFORE importing web code, so
`config.GATOR_DIR`, `secure_store` secrets and `tasks.db` all resolve inside the throwaway
(the user's live `~/.gator`, incl. its open tasks.db, is never written — verified by
`ISOLATION CHECK` assertions). A copy of `config.json` (provider `api_key` rides inline in
the llm profile) gives real-model auth; no secure_store secrets are needed for the LLM
call. Booted unsandboxed on 8055, no `--reload`. User's app on 8006 was never touched
(still PID 67748 afterwards); the integration live tree was never modified (`git status`
clean).

Screenshots (C:\Users\maykulka\POCs\aigator-releases\):

1. `ui-int-longtool-1-delivered.png` — real model (log: `provider=OpenAIProvider`,
   `tool_calls=['browser_navigate']`), tool succeeds after 12s with the inter-chunk budget
   shrunk to 4s. Result: tool shows **✅ Completed**, follow-up delivered ("Google.com is
   open…") at ~75s, **no stall**. Proves a >budget tool no longer kills the turn.
2. `ui-int-stuck-1-executing.png` — browser stub never returns; UI sits on "Executing
   browser_navigate…" (the original frozen symptom, deliberately reproduced).
   `ui-int-stuck-2-stopped-waiting.png` — at the tool cap (`browser_timeout 10 + 15` =
   ~25s) the turn ends with **"Gator stopped waiting on browser_navigate — it didn't
   return within its time limit. Click Continue…"** + Continue; prompt bar returns to
   "Send message" (unblocked). Condition 1, live.
3. `ui-int-errorslow-3-model-message.png` — tool errors fast (stub returns the "Chrome
   couldn't start with the debug port…" error) → rendered as its **own bubble** with
   Copy/Retry; the follow-up model turn then exceeds the first-token budget → **"Gator
   stopped — the model didn't start responding in time."** The tool error is NOT quoted as
   "went silent"; the phase is named the MODEL.

All three used the real confirm gate (`POST /api/browser/confirm/<id> 200 OK` in every
log) — i.e. the real route, agent loop, `tool_in_flight` marker, idle watchdog and SSE.

## Browser use settings (same PR)

The old Settings block exposed Engine, Prefer (Auto/Chrome/Edge), Profile
(Gator/Personal), and a Chrome-profile dropdown — too many knobs, and one of them
cannot work. It is now a single question:

    BROWSER USE
      Browser   [Chrome] [Edge] [Playwright]

- **Chrome / Edge** always run in Gator's own isolated profile
  (`--user-data-dir=%LOCALAPPDATA%\AIGator\BrowserProfile`). Gator opens its own
  window; the user's everyday browser and tabs are untouched. `headless = False`, so
  the window is visible.
- **Playwright** brings its own clean browser (first-use download note in the tooltip).
- **Personal-profile mode is removed.** Chrome 136+ ignores remote debugging on the
  default user-data directory, and `--profile-directory` does not create a separate
  one. The only way to force CDP into the real profile would be to reuse the user's
  real browser data, which Gator will not do. A legacy `browser_profile: personal`
  config is treated as Gator's isolated profile and written back as `gator`.
- The default Browser is the OS default when it is Chrome/Edge, else the other
  installed one, else Playwright (`GET /api/browser/default-engine`).

Removed with the profile picker: `GET /api/browser/profiles`, `POST /api/browser/open`,
and `list_browser_profiles` / `open_browser_for_signin` / `_profile_signin_known` /
`_browser_user_data_dir`. `_ensure_native_browser` now always takes an isolated
`--user-data-dir`.

## Separate defect — native launch below the bound

The event that started this work (task 38654f87) was stuck **inside** the browser task,
below `run_browser_task`'s own 300s bound. The watchdog fix makes that visible and
bounded in the chat turn; it does not prove or cure a stall inside a native browser
launch. Two things worth knowing, both verified by reading the code (not by a live
launch):

- Port **9224** is reused by any reachable Chrome/Edge endpoint, judged only by
  `/json/version` identity; it is not ownership- or profile-aware. A request can attach
  to an already-listening Chrome/Edge rather than the one just launched.
- `web/capture_token.py` (the MCP/Teams SSO capture flow) also hardcodes port 9224
  without an ownership check, so the two flows can collide.

## History note

The watchdog/stalled machinery was introduced in `577563f0` (2026-08-23) and the named
phase/stalled-event in `66d69319` (2026-09-04) — that is when silence during a tool
started being killed as "the model went silent". `run_browser_task` is bounded at
`browser_timeout` (default 300s), and the confirm gate is bounded at 300s, so "forever"
in practice meant "no feedback for up to ~300s, then a misleading message".

## Tests in this PR

- `web/tests/test_idle_watchdog_tool_in_flight.py` (new) — watchdog behaviour.
- `web/tests/test_browser_profiles.py` — engine default and install detection.
- `tests/test_browser_competitive_fixes.py` — updated for the single Browser choice
  and the always-isolated launch flags.
- Full suite: `python -m pytest -q -m "not real_sandbox"` →
  `6599 passed, 26 skipped, 19 deselected, 2 errors`. The 2 errors are setup
  errors in `tests/marketplace/test_installer.py` (`fixture 'httpserver' not
  found` — `pytest_httpserver` is not installed in this environment); that file
  is unchanged by this branch. The `real_sandbox` test
  (`tests/code_runner/test_run_python.py::test_real_sandboxed_run_on_windows`)
  hangs on this machine, also unrelated to this change.
