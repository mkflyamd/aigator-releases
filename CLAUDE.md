# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

`AGENTS.md` (imported above so it loads) holds the long detail: Microsoft Graph ID rules, the worktree flow, release steps and the `upper-fixer` skill. This file holds the rules, the commands and the map. Where the two differ, this file was checked against the code more recently.

## Rules (non-negotiable)

### LLM Gateway

All LLM calls must go through `llm.gateway` (`web/llm/gateway.py`) — never construct headers or URLs inline.
Configure your gateway in `config.json` (see `docs/gateway-setup.md`).
Subscription plans (`web/llm/subscriptions/`) are the exception: they call the ChatGPT and GitHub Copilot vendors directly with the user's own sign-in.

How to add a new LLM call site:

```python
# For browser-use ChatAnthropic:
from llm.gateway import create_gateway_chat_anthropic
llm = create_gateway_chat_anthropic(model, api_key, base_url)

# For raw Anthropic SDK client:
from llm.gateway import gateway_headers, get_gateway_url
client = anthropic.Anthropic(
    api_key=api_key,
    base_url=get_gateway_url(),
    default_headers=gateway_headers(api_key),
)
```

### Git

- Do not add `Co-Authored-By` lines in commit messages.
- Never use `--no-verify` or otherwise bypass, disable, skip or suppress Git hooks when committing or pushing. If a hook fails, fix the failure first.

### Naming

This project is called **AI Gator** — never refer to it as a POC.

### Fake credentials

Use `aigator-fake-api-key` as the only fake credential in tests, examples, fixtures, and documentation. Do not invent alternate fake API keys, tokens, passwords, or secrets. A real secret finding must be removed; a false positive goes into `.secrets.baseline` only after manual review.

### New API routes

- Every new POST/PUT/PATCH/DELETE route must use `dependencies=[Depends(verify_csrf)]` from `web/security.py`. `tests/test_csrf_route_inventory.py` fails CI otherwise; do not add routes to `tests/csrf_route_baseline.txt` (that file may only shrink).
- Every new route that sends, creates, edits or deletes user data must also be listed in `SENSITIVE_ROUTES` in `web/security.py`, as `"METHOD /path"` the way OpenAPI shows it. The same test checks each entry exists and is protected.
- Complete the security checklist in `.github/PULL_REQUEST_TEMPLATE.md`. The step-by-step is section 5 of `docs/dev_INSTRUCTIONS.md`.

### Human-in-the-loop

Email, Teams, and Slack messages must NEVER auto-send. Always draft-only and require explicit human approval before sending. The same holds for any route that sends, posts, creates or deletes in an outside app (Jira, calendar): create a draft with `web/skills/_drafts.py` and send only from `POST /api/drafts/{draft_id}/approve` (`web/routes/drafts.py`).

## Commands

Toolchain: `uv` (not pip), Python 3.12 or 3.13, Node 22+.

```bash
uv sync --locked                           # creates .venv/ from uv.lock
npm install --prefix shell                 # Electron shell
uv run pre-commit install --install-hooks  # commit, commit-msg and pre-push hooks
```

Run in dev. Never run a dev backend on `:8000` or `:8001` (see Ports).

```powershell
# Windows: backend with hot reload plus the Electron shell, default :8003
.\launch-dev.ps1
.\launch-dev.ps1 -Shell                  # also relaunch the shell window
.\launch-dev.ps1 -Port 8002 -DebugPort 9223
.\stop.ps1 -Port 8003                    # stop one instance
```

```bash
# macOS/Linux: two terminals
uv run uvicorn web.app:app --host 127.0.0.1 --port 8003 --reload
GATOR_URL=http://127.0.0.1:8003 GATOR_DEV=1 npm --prefix shell start -- --remote-debugging-port=9222
```

`web/*.py` hot-reloads; `web/static/` needs Ctrl+R in the shell; `shell/` needs an Electron restart.

Tests:

```bash
uv run pytest -q                                   # both trees: tests/ and web/tests/ (pytest.ini testpaths)
uv run pytest tests/test_csrf_route_inventory.py -q
uv run pytest tests/test_origin_guard.py::<test_name> -v    # one test
npm --prefix shell test                            # JavaScript tests, as CI runs them
node --test tests/pane-switch.test.js              # one JavaScript file (the npm script is `node --test` over the globs)
```

- `pytest.ini` sets `asyncio_mode = auto`, `--import-mode=importlib` and `pythonpath = web .`, so tests use bare imports (`import shared`, `from security import ...`).
- `tests/conftest.py` points `HOME` at a temp folder before any web module loads and fakes the secret store, so tests never touch a real `~/.gator`. The root `conftest.py` does the secret-store part for `web/tests/`.
- JavaScript tests are `*.test.js` files in `tests/` and `web/tests/`, run by Node's built-in runner. The `test` script lives in `shell/package.json`; the CI job runs it without `npm install`.
- Markers `real_sandbox` and `real_vault` need a real OS sandbox or vault and skip elsewhere.

Before every commit or PR, run pre-commit from `.venv` — never `npx prettier` or a global prettier. CI pins prettier at v3.6.2 in `.pre-commit-config.yaml` and another version fails CI.

```bash
.venv/bin/pre-commit run --all-files        # Windows: .venv\Scripts\pre-commit run --all-files
git add -u
.venv/bin/pre-commit run --all-files        # repeat until it passes with no rewrites
UV_PREVIEW_FEATURES=audit-command uv run pre-commit run --all-files --hook-stage pre-push   # dependency audit
```

Lockfile and build:

```bash
uv lock --check && uv sync --locked         # after editing pyproject.toml: uv lock, then commit uv.lock too
uv run pytest -q tests/test_desktop_packaging.py
uv run python tools/generate_third_party_notices.py
uv run pyinstaller --clean --noconfirm packaging/aigator-backend.spec --distpath dist --workpath build/pyinstaller-desktop
npm --prefix shell run dist -- --linux --x64 --publish never    # or --win / --mac; build on the target OS
```

`version.txt` is the version source; `npm run dist` syncs it into `shell/package.json` through `packaging/sync_version.py`. Full build and release steps: `docs/BUILD_INSTRUCTIONS.md` and `AGENTS.md`.

## Architecture

Two runtime parts, started separately in dev:

- **Backend** — FastAPI under `web/`, entry `web/app.py` (`web.app:app`). At import it injects `truststore`, runs the `~/.config/teamspoc` → `~/.gator` migration (`web/migration.py`) before `import shared`, loads skills and cached MCP connections, then includes every router from `web/routes/`. `web/` is put on `sys.path`, so backend code imports `shared`, `llm.gateway`, `skills.x` without a `web.` prefix.
- **Shell** — Electron under `shell/`, entry `shell/main.js`. The UI is the shell loading the page the backend serves (`web/static/index.html`, `web/static/app.js`); there is no separate browser front end. With `GATOR_URL` set it attaches to that backend; otherwise it spawns the packaged sidecar.

**Ports.** `8000` = the packaged or primary app, `8001` = the watchdog (`web/watchdog.py`, reserved, never use), `8002` = workbench and the default an unpackaged shell attaches to, `8003` = `launch-dev.ps1` default. Use `8003` or higher for a dev instance.

**Shared state** is `web/shared.py`: `shared.cfg` (live config), `shared.TOOLS`, `shared.TOOL_DISPATCH`, `shared.TOOL_STATUS`, `shared.SKILL_TOOLS_MAP`, `shared.SKILL_PROMPTS`, `shared.conversation_store`, `shared.chat_task_store`, `shared.notify_all()`. Route modules import `shared` instead of `app` to avoid import cycles.

**User state on disk** is `~/.gator/` (`GATOR_DIR` in `web/config.py`): `config.json`, `secrets/` (encrypted blobs, `web/secure_store.py`), `tasks.db`, `scheduler.db`, `outputs/`, `work/`, `plugins/`, `skills/`. `~/.agents/skills` is also searched for user skills.

**A chat turn.** `web/static/app.js` posts `/api/chat`, then reads the SSE stream `/api/chat/stream/{task_id}`. `web/routes/chat.py` picks the active skills and filters the tools (`_filter_tools`, `select_tools_with_budget` in `web/tool_pipeline.py`), tries a direct dispatch (`web/skill_router.py`, a skill's `DIRECT_INTENTS`), and otherwise runs `_single_agent_loop` from `web/agent_loop.py` (or `run_three_agent_loop` when config `three_agent_mode` is on). The loop calls the model through `get_provider()` (`web/llm/registry.py`) and runs each tool through `execute_tool` in `web/app.py`, which looks it up in `shared.TOOL_DISPATCH`. Before a tool runs the loop asks `permissions.decision` (`web/permissions/`); after, `content_guard.mark_untrusted` marks outside content. Chunks are buffered in `shared.chat_task_store` (`web/chat_task_store.py`) so a tab can reconnect and replay; history is `web/conversation_store.py`, keyed by tab `context_id`.

**Skills.** `_load_skill_modules()` in `web/app.py` imports `web/skills/<name>/tools.py` at start-up. `tools.py` must export `TOOL_DEFS`, `TOOL_HANDLERS` and `TOOL_STATUS` with matching tool names (`validate_tool_contract` in `web/skills/_skill_utils.py`); optional exports are `SKILL_ID`, `SKILL_ALIASES`, `ALWAYS_ON`, `DIRECT_INTENTS`, `ACTIVATES_ON`. A `SKILL.md` in the folder is the skill's prompt. Folders starting with `_` are helpers and are not loaded as skills (`_always_on` is the exception). Adding a skill needs no change to `app.py`. Contract: `docs/How_to_add_skill.md`. Installed (marketplace) skills are different: their `tools.py` is never imported; `web/marketplace/tool_sandbox.py` runs it in the OS sandbox, one process per call.

**Drafts and approvals.** A sending tool calls `create_draft` in `web/skills/_drafts.py` (in-memory store) and returns a preview; the UI shows an approval card; only the user's click reaches `approve_draft` (`POST /api/drafts/{draft_id}/approve`, `web/routes/drafts.py`), which claims the draft with `claim_for_sending`, sends, and removes it only on success. `web/task_drafts.py` keeps a durable copy of drafts made by scheduled runs. Other user-only clicks follow the same shape: run-on-my-machine cards (`web/routes/host_shell_routes.py`, `web/runs/supervisor.py`) and sandbox access requests (`web/sandbox/approvals.py`).

**Security layers** (`web/security.py` unless named):

- `_origin_guard` middleware in `web/app.py` (`origin_allowed`): state-changing requests must come from the loopback page this server serves.
- Shell key: the shell passes a per-launch secret in `AIGATOR_SHELL_KEY`; `require_shell_key` guards `GET /`, `GET /api/csrf` and the MCP config routes. A backend started by hand has no key and stays open.
- CSRF: `verify_csrf`. The token is per process and per Host, served in the page as `window.__CSRF_TOKEN__`; the fetch wrapper at the top of `web/static/app.js` adds `X-CSRF-Token`. The agent loop cannot read it, which is what makes approval routes user-only.
- `build_csp` sets the page's Content-Security-Policy (per-response script nonce).
- `web/agent_mcp.py` is mounted outside the route table on purpose: coding agents call it with a per-session bearer token, not CSRF.
- `web/sandbox/` is the OS sandbox for model-written code (AppContainer, Seatbelt, bubblewrap); `web/log_sanitizer.py` scrubs what goes to logs and telemetry.

**Scheduling and background work.** `web/scheduler.py` (APScheduler, `scheduler.db`) enqueues a job's prompt into `web/task_queue.py` (`tasks.db`); the worker runs `_bg_run_fn` in the `lifespan` of `web/app.py`. That run is unattended: `ask_user` is removed and a code or shell runner runs only if the schedule was approved with it. `lifespan` also starts the update check, usage report, marketplace catalog sync, remote-control loops, agent suspend, the MCP supervisor and the run supervisor.

## Subsystems a newcomer trips on

- **Coding agents and terminals.** `web/generic_agent.py` spawns terminal agents (Claude Code, Codex, Crush and others in `SUPPORTED_AGENTS`), resolved from PATH. OpenCode now runs the same way as the `OPENCODE_BARE_AGENT`; `web/skills/opencode_agent/binary.py` only finds the bundled binary. `instance_manager.py` and the `opencode serve` lifecycle no longer exist. PTYs live in a separate process, `web/pty_host.py` (client `web/pty_client.py`, keyed by the backend's `--port`), so they survive a backend reload; the WebSocket is in `web/routes/terminal.py`.
- **Agent sessions.** History, handoff, suspend and wake are the `web/agent_*.py` modules; agent state arrives as files under `~/.gator/agent-state/` (`web/agent_state.py`), not over HTTP.
- **Relay** (`web/relay/`, entry `core.py`, routes `web/routes/relay_routes.py`): agents and chat tabs message each other; the core decides whether a message may go.
- **Remote control** (`web/remote/`, entry `loop.py`; switch in `web/routes/remote_control.py`): drives sessions from the user's own Teams or Slack self-chat. `web/teams_remote_control.py` is the older `/code` path.
- **MCP** (`web/mcp/`, entry `manager.py`, routes `web/routes/mcp_routes.py`): connections add namespaced tools to `shared.TOOLS`; stdio servers are contained (`containment.py`) or need signed host consent (`consent.py`).
- **Marketplace and skill sharing** (`web/marketplace/`, `web/skills/_sharing/`): install, kill switch, sandboxed tools.
- **Permissions** (`web/permissions/`): allow or ask per tool call; a run with no `context_id` always gets "ask".
- **Jira and Confluence** have both native skills (`web/skills/jira/`, `web/skills/confluence/`) and an Atlassian MCP fallback used by the draft approve path.
- **Demo recorder, dictation, browser agent**: `web/demo_*.py` with `web/routes/recorder.py` (needs ffmpeg), `web/dictation/`, `web/browser_agent.py`.

## CI (`.github/workflows/`)

- `tests.yml`: pytest with coverage on Ubuntu, Windows and macOS (`tests web/tests`, ffmpeg installed); real sandbox and vault tests on Ubuntu and macOS, where a skip is a failure; `npm --prefix shell test`.
- `quality.yml`: `uv run pre-commit run --all-files`, the same with `--hook-stage pre-push`, and PowerShell analysis on Windows. The hooks include ruff, prettier, detect-secrets, shellcheck, bandit and zizmor.
- `coverage.yml` and `coverage-comment.yml`: coverage summary on pull requests.
- `release-desktop.yml`: builds the installers when a GitHub release is published.

## Detail kept in AGENTS.md

- Microsoft Graph ID encoding and the ID fallback order (`resolve_graph_message_id` in `web/skills/_m365/helpers.py`): read before touching any Graph path.
- Worktree workflow with `dev-workbench.ps1` on `:8002` (also `docs/dev_INSTRUCTIONS.md`).
- Build and release steps, and the `dev.ps1` reload-exclude rule.
- The `upper-fixer` skill (`.claude/skills/upper-fixer/SKILL.md`).
