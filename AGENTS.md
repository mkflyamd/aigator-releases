# AGENTS.md

High-signal guidance for agents working in the **AI Gator** repo. Supplement to `CLAUDE.md` (which has the non-negotiable project rules — read it first).

## Project rules (from CLAUDE.md — non-negotiable)

- **Name**: "AI Gator" — never "POC".
- **LLM gateway**: every LLM call goes through `web/llm/gateway.py` (`from llm.gateway import ...` works because `web/` is on `sys.path`). Never construct gateway headers/URLs inline. See `docs/gateway-setup.md`. Subscription plans (`web/llm/subscriptions/`) are the exception: they call the ChatGPT and GitHub Copilot vendors directly with the user's own sign-in.
- **Commits**: no `Co-Authored-By` lines.
- **Git verification**: never use `--no-verify` or otherwise bypass, disable, skip, or suppress Git hooks when committing or pushing code, under any circumstances. If a hook fails, fix the failure before continuing.
- **Human-in-the-loop**: email, Teams, and Slack messages are **draft-only** — never auto-send. Exception: a Teams or Slack message may auto-send only when the recipient is verified as the user's own private self-chat or DM; messages to other people, channels, group chats and email stay draft-only with explicit human approval.

## Architecture

Two runtime components, run separately in dev:

- `web/` — FastAPI backend. Entrypoint `web.app:app` (uvicorn). `web/app.py` injects `truststore` into SSL **before** any TLS module loads (corporate MITM roots) and runs config migration (`~/.config/teamspoc` → `~/.gator`) before importing `shared`.
- `shell/` — Electron desktop app (`shell/main.js`). No browser; the UI is the Electron shell. Receives `GATOR_URL` to attach to a dev backend instead of spawning its packaged sidecar.

A third, separate piece is `sidebar/`: the context sidebar as a React + TypeScript package (`aigator-sidebar`) for embedding in other web apps. It has its own `package.json`, takes all data and pins from the host through props, and must not reference `window.gatorShell`, `app.js` globals or `/api/*` outside `sidebar/src/adapters/`. The desktop app does not load it; `web/static/third-pane.js` is still the desktop sidebar. See `sidebar/README.md`.

Mutable shared state lives in `web/shared.py` (`shared.cfg`, `shared.TOOLS`, `shared.TOOL_DISPATCH`, …). Route modules under `web/routes/` import `shared` to avoid circular deps with `app.py`.

User state lives in `~/.gator/` (`config.json`, `tasks.db`, `scheduler.db`, `outputs/`, `work/`, `plugins/`, `skills/`). Config keys: `api_key`, `llm_gateway_url`, `llm_gateway_key_header`, `llm_gateway_user_field`, `gateway_user_id` (env var overrides documented in `docs/gateway-setup.md`).

### Skills

Adding a skill needs **zero changes to `app.py`** — drop `web/skills/<name>/` with `__init__.py` and `tools.py` exporting `TOOL_DEFS`, `TOOL_STATUS`, `TOOL_HANDLERS`. The loader picks it up on restart. Full contract: `docs/How_to_add_skill.md`.

## Toolchain & setup

- **uv** (not pip). Python 3.12–3.13, Node 22+. `uv sync --locked` creates `.venv/` from `uv.lock`.
- After changing `pyproject.toml`: `uv lock`, review `uv.lock`, commit both. CI rejects stale lockfiles.
- `npm install --prefix shell` for the Electron shell.
- No enforced linter/formatter (`.ruff_cache/` exists but no config — ignore it). Follow existing conventions.
- `opencode.json` is gitignored (regenerated per-run by `run-opencode.ps1`); `version.txt` is the version source of truth.

## Dev commands

Windows one-shot (clears the stale backend, starts hot-reload backend, waits for `/health`, opens Electron with `--remote-debugging-port=9222` if no shell is open for that port; an open shell stays and reconnects on its own):

```powershell
.\launch-dev.ps1                 # dev backend + shell on :8003
.\launch-dev.ps1 -Shell          # also close and relaunch the shell window
.\launch-dev.ps1 -Port 8002 -DebugPort 9223
```

Backend only (hot-reload, watched `*.py` under `web/`):

```powershell
.\dev.ps1            # primary instance on :8000
.\dev.ps1 -Port 8002 # workbench instance
```

macOS/Linux dev — two terminals:

```bash
uv run uvicorn web.app:app --host 127.0.0.1 --port 8003 --reload
GATOR_URL=http://127.0.0.1:8003 GATOR_DEV=1 npm --prefix shell start -- --remote-debugging-port=9222
```

**Port conventions** (don't violate): `8000` = primary/stable, `8001` = **watchdog — reserved, never use**, `8002` = workbench, `8003+` = dev instances. A dev server left on `:8000` collides with the packaged app's OpenCode-server ownership — run dev on a non-8000 port.

Reload behavior: `web/*.py` → uvicorn hot-reloads; `web/static/` → Ctrl+R in the shell; `shell/` → restart Electron.

`dev.ps1` reload-exclude patterns use **surrounding-wildcard** forms (`*node_modules*`, `*__pycache__*`), never path-style globs — Click glob-expands path globs on Windows and uvicorn rejects them as extra args.

## Tests

```bash
uv run pytest -q                                    # whole suite
uv run pytest tests/<area>/test_x.py::test_y -v     # single test
uv run pytest -q tests/test_desktop_packaging.py    # pre-release packaging checks
npm --prefix sidebar ci && npm --prefix sidebar run typecheck && npm --prefix sidebar test   # sidebar package
```

- `pytest.ini`: `asyncio_mode = auto` (async tests need no marker).
- `tests/conftest.py` adds `web/` to `sys.path` so bare imports (`import shared`) resolve. Tests live in both `tests/` and `web/tests/`.
- Pre-release: `uv lock --check && uv sync --locked`, then the Python + JS suites.

**Before every commit/PR** run pre-commit using the `.venv` binary — never `npx prettier` or a global install. CI pins prettier at v3.6.2 (`.pre-commit-config.yaml`); using a different version fails CI even if files look clean locally:

```powershell
# Windows — run until "Passed" with no rewrites
.venv\Scripts\pre-commit run --all-files
git add -u
.venv\Scripts\pre-commit run --all-files   # must say Passed, no modifications
```

```bash
# macOS/Linux
.venv/bin/pre-commit run --all-files
git add -u
.venv/bin/pre-commit run --all-files
```

## Worktree workflow

`dev-workbench.ps1` spins up an isolated worktree at `<primary>-agent-work/` on branch `agent-work` (backend on `:8002`). After merging `agent-work` into `main`, sync the worktree with `git reset --hard main` (don't tear it down — that redoes `.venv` for nothing). **Stop the `:8002` server before `reset --hard`** (Windows file-handle issue). Full flow: `docs/dev_INSTRUCTIONS.md`.

## Build & release

PyInstaller sidecar → electron-builder. Build on the target OS (no reliable cross-compile).

```bash
uv run pyinstaller --clean --noconfirm packaging/aigator-backend.spec --distpath dist --workpath build/pyinstaller-desktop
npm --prefix shell run dist -- --win --x64 --publish never   # or --mac/--linux
```

`npm run dist` auto-runs `packaging/sync_version.py` (syncs `version.txt` → `shell/package.json`). Output: `dist/installers/`. Packages are unsigned locally. Publishing a GitHub release triggers `.github/workflows/release-desktop.yml` (Win x64, macOS x64/arm64, Linux x64).

A local `npm run dist` needs `uv run python tools/generate_third_party_notices.py` run first (it writes `dist/THIRD_PARTY_NOTICES.txt`), or `extraResources` fails.

## OpenCode integration

`web/skills/opencode_agent/instance_manager.py` owns one `opencode serve` subprocess per project (ports 8100–8200, idle-reaped after 30 min). Per-project spawn locks prevent duplicate servers. The explore subagent is hardcoded to `gator-gateway/gpt-4.1` regardless of the project's main model. This Gator instance's identity = its uvicorn `--port` (derived from argv, not an env var).

## Microsoft Graph API rules

- **Never use `$filter` on the `id` property** — Graph does not support it. Always fetch a resource by ID using its direct path (e.g. `/me/messages/{id}`), not a filter query.
- **Percent-encode IDs used as path segments** — Graph immutable IDs contain `/`, `+`, `=` which must be encoded (use `safe=""` in `urllib.parse.quote`) so Graph receives them as a single opaque segment, not split path components.
- **Distinguish ID types before fetching** — Graph immutable IDs are ~170 chars. Short IDs (~40 chars) are OWA/EWS format and will fail direct Graph path lookups. Resolve them with `translateExchangeIds` (see the fallback order below) before fetching, and store the resolved restId so a later approve or handoff does not re-fail.
- **Fallback order for unknown ID types**: direct path first → `translateExchangeIds` second (restImmutableEntryId → restId) → conversationId filter third (`$filter=conversationId eq '...'` IS supported) → surface a clear error. This lives in one place: `resolve_graph_message_id` in `web/skills/_m365/helpers.py`. On a send path, do not fall back to a conversationId — replying to whichever message is newest in the thread addresses a recipient the approval card never showed; pass `allow_conversation=False` to refuse it. Do not silently swallow 400s and retry the same broken approach.
- **`GraphClient.get()` leaves `/` unencoded** — it uses `safe="/:..."` so a `/` inside an ID is NOT encoded and splits the path. Always pre-encode IDs with `urllib.parse.quote(id, safe="")` before interpolating into any Graph path, including GETs.
- **`GraphClient.post()` / `patch()` / `delete()` do no encoding at all** — never interpolate a raw Graph ID into these paths. Pre-encode with `urllib.parse.quote(id, safe="")` every time.
- **Non-Graph integrations (Slack, Jira, Confluence, GitHub) are safe** — their IDs are alphanumeric and never need encoding. These rules apply only to Microsoft Graph.
- **Teams chat IDs in Graph paths** — Graph tolerates unencoded `@` in chat IDs in practice, but encode with `safe="@:._-"` to be safe-by-design (keeps `@` and `:` literal, which Graph expects).

### Why this matters — concrete example

Suppose an API resource ID is `ABC+DEF/GHI=JKL` (Graph immutable IDs really do contain these characters).

**Wrong — HTTP client applies partial or no encoding:**

```python
client.get(f"/resource/ABC+DEF/GHI=JKL")
# If "/" is in the safe set, it is NOT encoded:
# → GET /resource/ABC%2BDEF/GHI%3DJKL
# Server sees two path segments instead of one → 400

client.post(f"/resource/ABC+DEF/GHI=JKL/action", {})
# If no encoding at all:
# → POST /resource/ABC+DEF/GHI=JKL/action
# Server splits into three segments → 400
```

**Correct — pre-encode the ID before interpolating:**

```python
from urllib.parse import quote
safe_id = quote(resource_id, safe="")   # encodes /, +, =, everything
client.post(f"/resource/{safe_id}/action", {})
# → POST /resource/ABC%2BDEF%2FGHI%3DJKL/action → 200 OK
```

**This class of bug is silent in testing** — dev/test IDs often happen to be plain alphanumeric and never trigger it. It surfaces only in production when a specific resource has a special character in its ID. Always encode defensively, not reactively.

## upper-fixer skill

`.claude/skills/upper-fixer/SKILL.md` orchestrates GitHub-issue fixing. Works directly on local `main` (no worktree/branch), one commit per issue, never auto-merge/push/comment/close. Risky changes (destructive shell ops, `replace_all`, >30 lines or >1 file, cross-cutting files like `web/static/style.css`) require a change-review subagent before applying. Session state: `.gator-session.json` (gitignored).
