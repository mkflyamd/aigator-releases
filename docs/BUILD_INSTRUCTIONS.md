# AI Gator development and build guide

AI Gator has two runtime components:

- `shell/`: the Electron desktop application.
- `web/`: the Python/FastAPI backend.

Development runs those components separately for fast reloads. Distribution builds compile the backend into a PyInstaller sidecar and bundle it with Electron through `electron-builder`. End users do not install Electron, Node.js, Python, or uv.

## Prerequisites

| Tool    |           Version | Purpose                                                  |
| ------- | ----------------: | -------------------------------------------------------- |
| Git     |           current | Source checkout                                          |
| uv      |           current | Python installation, locking, environments, and commands |
| Node.js |               22+ | Electron and electron-builder                            |
| npm     | bundled with Node | JavaScript dependencies                                  |

Platform notes:

- Windows: PowerShell 7 is recommended. Existing `.ps1` launchers also work in Windows PowerShell.
- macOS: install Xcode Command Line Tools. Native packages must be built on macOS.
- Linux: use a desktop session with the standard Electron/Chromium libraries supplied by mainstream desktop distributions, and install `bubblewrap` (see "Linux: bubblewrap" below). The `.deb` declares it; the AppImage cannot, so AppImage users must install it themselves.

The project pins Python compatibility and dependencies in `pyproject.toml` and `uv.lock`. Do not install project dependencies with global pip.

## Initial checkout

Run from the repository root on every platform:

```bash
git clone https://github.com/mkflyamd/aigator-releases.git
cd aigator-releases
uv sync --locked
npm install --prefix shell
```

`uv sync --locked` installs a compatible Python automatically when needed and creates `.venv/` from the committed lockfile. Configure the gateway in `~/.config/teamspoc/config.json`; see [gateway-setup.md](gateway-setup.md).

After changing `pyproject.toml`, run `uv lock`, review `uv.lock`, and commit both files. Use `uv sync --locked` in clean environments and CI to reject stale lockfiles.

## Run in development

Use a non-production port such as `8003`. The Electron shell receives `GATOR_URL`, so it attaches to the dev backend instead of starting its packaged sidecar.

### Windows: one-command launcher

```powershell
.\launch-dev.ps1
```

Use `-Port 8002` or `-DebugPort 9223` when the defaults are occupied. The launcher clears stale processes, starts the reloadable backend, waits for health, and opens Electron. Run `uv sync --locked` first so `.venv` exists for the PowerShell launcher.

### macOS and Linux: two terminals

Terminal 1:

```bash
uv run uvicorn web.app:app --host 127.0.0.1 --port 8003 --reload
```

Terminal 2:

```bash
GATOR_URL=http://127.0.0.1:8003 \
GATOR_DEV=1 \
npm --prefix shell start -- --remote-debugging-port=9222
```

Development behavior:

- Python changes reload automatically through uvicorn.
- The backend started by hand (as above) has no `AIGATOR_SHELL_KEY`, so `GET /` and `GET /api/csrf` stay open and the page also works in an ordinary browser. In the packaged app (or when the shell spawns the backend itself) those two routes require a per-launch key that only the AI Gator window sends, and opening `http://127.0.0.1:8000/` in a browser returns 403.
- Changes under `web/static/` require reloading the Electron window.
- Changes under `shell/` require restarting Electron.
- The Chrome DevTools protocol is available on port `9222` in the commands above.
- Stop both processes when finished. Do not install the development backend as a system service.

## Release installers

`Get-AIGator.ps1` and `Get-AIGator.sh` install the latest native package published on GitHub. They do not install from source or use the legacy `WakeGator.*` bootstrap flow.

Both scripts resolve release metadata through the GitHub API, select the package for the detected operating system and architecture, verify it with `SHA256SUMS.txt` or the GitHub-provided SHA-256 asset digest, and log every operation. The Unix installer accepts `--no-launch`; the Windows NSIS finish screen controls launch behavior. Pass `-KeepDownload` or `--keep-download` to retain temporary files for troubleshooting. Use `-DryRun` or `--dry-run` to exercise release selection, download, and verification without installing or launching AI Gator. CI runs these dry-run flows against mocked release metadata and package downloads on its supported operating systems.

Supported targets are Windows x64, macOS x64/arm64, and Linux x64. Windows runs the NSIS package, macOS copies the application from the DMG to `~/Applications`, and Linux installs the AppImage for the current user without requiring root access.

## Build native desktop packages locally

Build on the target operating system. PyInstaller sidecars and native installers are not reliably cross-compiled. The `dev` dependency group installed by `uv sync --locked` includes PyInstaller and test tools.

### 1. Build the backend sidecar

### Windows

```powershell
uv run pyinstaller --clean --noconfirm packaging\aigator-backend.spec --distpath dist --workpath build\pyinstaller-desktop
```

### macOS and Linux

```bash
uv run pyinstaller --clean --noconfirm packaging/aigator-backend.spec --distpath dist --workpath build/pyinstaller-desktop
```

Expected output:

- Windows: `dist/backend/aigator-backend.exe`
- macOS/Linux: `dist/backend/aigator-backend`
- Plus the bundle folder `dist/backend/_internal/` (onedir build; ship the whole `dist/backend/` folder).

### 2. Build the Electron package

`version.txt` is the version source of truth. Before packaging, synchronize Electron metadata:

```bash
uv run python packaging/sync_version.py
```

The `npm run dist` command performs this synchronization automatically. From the repository root:

### Windows x64

```powershell
npm --prefix shell run dist -- --win --x64 --publish never
```

### macOS Apple silicon

```bash
npm --prefix shell run dist -- --mac --arm64 --publish never
```

### macOS Intel

```bash
npm --prefix shell run dist -- --mac --x64 --publish never
```

### Linux x64

```bash
npm --prefix shell run dist -- --linux --x64 --publish never
```

Packages are written to `dist/installers/`:

- Windows: NSIS `.exe`
- macOS: `.dmg` and `.zip`
- Linux: `.AppImage` and `.deb`

Local packages are unsigned unless signing credentials are configured. Windows SmartScreen and macOS Gatekeeper may warn about unsigned artifacts.

## Smoke-test a local package

Test on a machine without the repository's `.venv` or `node_modules` on `PATH`.

1. Install or launch the generated artifact.
2. Confirm one AI Gator window opens and no browser tab opens.
3. Confirm the app reaches `/health` and displays the configured version.
4. Confirm closing the app also stops `aigator-backend`.
5. Exercise one native pane and one backend tool.
6. Reopen the app and verify session/config persistence.

For Linux AppImage testing:

```bash
chmod +x dist/installers/*.AppImage
./dist/installers/*.AppImage
```

## Automated release builds

Publishing a GitHub release triggers `.github/workflows/release-desktop.yml`. Native GitHub runners build:

- Windows x64
- macOS x64
- macOS arm64
- Linux x64

The workflow uses `uv sync --locked` and `uv run` for the backend build, then attaches all packages and `SHA256SUMS.txt` to the release. A manual workflow dispatch builds the same packages as workflow artifacts without publishing a release.

The release workflow currently disables automatic signing discovery. Configure Windows signing and Apple signing/notarization credentials before broad distribution.

## Tests before release

Run the targeted packaging checks:

```bash
uv run pytest -q tests/test_desktop_packaging.py
```

Verify the dependency graph before release:

```bash
uv lock --check
uv sync --locked
```

Before committing, run the same generated-file checks that CI runs:

```bash
.venv/Scripts/pre-commit run --all-files --show-diff-on-failure   # Windows
# or
.venv/bin/pre-commit run --all-files --show-diff-on-failure       # macOS/Linux
```

**Important — three rules that prevent repeated CI failures:**

**Rule 1: Always use the pinned pre-commit, never `npx prettier`.**
CI pins prettier at v3.6.2 (`.pre-commit-config.yaml`). The version bundled in
`shell/node_modules` is different and formats files differently — files that look
clean locally will fail CI. Only `.venv/Scripts/pre-commit` uses the pinned version.

**Rule 2: Review `git diff --stat` before every commit.**
Pre-commit may rewrite files you did not intentionally change (`.secrets.baseline`,
CSS, JS). If pre-commit rewrites a file you did not touch, investigate before staging
it — another agent may have uncommitted changes in that file that you would be
inadvertently committing. Never commit files outside the scope of your change.

**Rule 3: Check for other agents' work before starting.**
Before starting work on a branch run `git status` and `git stash list`. If another
agent has uncommitted changes, coordinate with them first. Mixing two agents'
uncommitted work in a single commit breaks tests and is hard to untangle.

Pre-commit may intentionally rewrite files. In particular, `detect-secrets`
updates `.secrets.baseline` when a detected test fixture moves, and Prettier may
reformat JavaScript or CSS. After pre-commit rewrites files, stage only the intended
changes and **re-run pre-commit until it passes with no modifications**:

```bash
# Loop until clean — typically 1-2 passes
.venv/Scripts/pre-commit run --all-files   # Windows
git add -u
.venv/Scripts/pre-commit run --all-files   # must print "Passed" with no rewrites
```

Do not commit until `git status --short` contains only the intended changes and
`git diff --check` is clean.

Then run the project's relevant Python and JavaScript test suites. Finally, run the workflow manually and smoke-test each produced operating-system package.

## Code sandbox

AI Gator runs model-written `run_python` code in an OS sandbox: Windows AppContainer (built in, no admin), macOS Seatbelt (`/usr/bin/sandbox-exec`, built in), Linux bubblewrap. If the sandbox cannot start, running code is blocked and Settings shows the reason; the user may allow unsandboxed runs there unless the admin policy requires the sandbox. `run_shell` runs in the same sandbox with the same approval card (see "run_shell in the sandbox" below).

### Linux: bubblewrap

```bash
sudo apt install bubblewrap      # Debian/Ubuntu
sudo dnf install bubblewrap      # Fedora/RHEL
bwrap --unshare-all --ro-bind / / -- true && echo ok
```

If the last command fails, unprivileged user namespaces are disabled or restricted (for example `kernel.unprivileged_userns_clone=0`, or the Ubuntu 24.04+ AppArmor restriction `kernel.apparmor_restrict_unprivileged_userns=1` without a bwrap profile). Ask the administrator to allow them for bubblewrap; AI Gator does not change system settings.

### Admin policy file

`%ProgramData%\AIGator\sandbox-policy.json` (Windows), `/Library/Application Support/AIGator/sandbox-policy.json` (macOS), `/etc/aigator/sandbox-policy.json` (Linux; must be root-owned and not group/world-writable):

```json
{
  "code_runner": "enabled",
  "network": "ask",
  "filesystem": "ask",
  "require_sandbox": false,
  "saved_permissions": "allow",
  "host_shell": "deny",
  "marketplace_allowed_tiers": ["Verified", "Community"],
  "require_pinned_installs": false,
  "approved_digests": ["<package digest from the install card>"],
  "blocked_data_flows": ["email>slack", "web>*"],
  "block_bundle_stdio_mcp": false,
  "agent_messaging": "allow",
  "auto_approve": "allow"
}
```

`code_runner: disabled` blocks code execution, `network: deny` refuses network requests, `filesystem: strict` refuses extra paths, `require_sandbox: true` hides the user opt-out. `agent_messaging: deny` turns off messages between agents and locks the user's switch for them; the default is `allow`. `auto_approve: deny` removes the chat's Auto approve switch and its countdown, so every approval card waits for a click; when a policy file exists and omits the key the value is `deny`, so an administrator sets `"auto_approve": "allow"` to turn it on, and with no policy file it is `allow`. A build older than this key treats a policy file that contains it as invalid and fails closed, so add it only after every device that reads the file has been updated. `self_chat_autosend` is reserved: it parses and its fail-closed value is `deny`, but it has no effect in this build, because nothing sends to the user's own Teams or Slack chat without a click. Enforcement must be added together with the auto-send path that needs it. `saved_permissions: deny` hides "Always allow this" on command approvals and ignores permissions already saved (task approvals still work); the default is `allow`. `host_shell: deny` refuses `run_on_host` (a command the user approves on a card and that runs on their machine outside the sandbox); when a policy file exists and omits the key the value is `deny`, so an administrator sets `"host_shell": "allow"` to turn it on, and with no policy file it is `allow`. `marketplace_allowed_tiers` (a non-empty list of `Native`, `Verified`, `Community`, `Mine`) limits which marketplace tiers are listed and installable; it is enforced at install time (a URL import counts as `Community`; a local zip or folder that the user picks counts as `Mine`), the user's own `marketplace_allowed_tiers` setting can only narrow it, and omitting the key (or having no policy file) means all four tiers are allowed. An administrator narrows the list, for example to `["Native", "Verified"]`, to block Community skills, URL imports and local imports. A present but invalid file fails closed (`network: deny`, `filesystem: strict`, `require_sandbox: true`, `saved_permissions: deny`, `host_shell: deny`, `marketplace_allowed_tiers: ["Native", "Verified"]`, `require_pinned_installs: true`, `agent_messaging: deny`, `self_chat_autosend: deny` (reserved, no effect yet), `auto_approve: deny`). The file must be UTF-8 without a BOM (a BOM makes it invalid). On Windows the file's ACL is not checked, so restrict write access to `%ProgramData%\AIGator` to administrators.

### Agent messaging

Agents message each other through the relay. A message is delivered only when the administrator policy allows agent messaging (`agent_messaging`), the user's switch is on, the target agent has not opted out, and the send is within the relay's limits. Without a link, the target is found by name or id among agents in the sender's own project, and no consent is needed for that; a send that names an agent in another project is refused. A link is the user's standing approval for one pair of agents, made by the user in Settings. A linked pair may be in different projects, so a link is the only way to message across projects. The unlinked path refuses cross-project sends in every case; the difference is the user's link, not the name used.

A message id is at most 128 characters. A retry with the same id and text returns the delivered or stopped task and is not delivered again; while the first send is still being delivered, the retry is refused with `busy` and can be sent again shortly. A retry is the same target when both sends resolve to the same agent, whether named by id or by name; when either send does not resolve to exactly one agent, the retry must name the target the same way as the first send, or it is refused. A retry after a refused or failed send, or after a send that was abandoned before it was delivered, is run again; a reused id with different text or a different target is refused. If AI Gator cannot read the agent messaging settings file, the switch is shown locked off with the reason. If it cannot save a change, the change is refused with HTTP 503 and nothing is reported as done.

### Marketplace tiers

Administrators control which tiers users can install with `marketplace_allowed_tiers` in the admin policy file (above). Leave a tier out of the list to disable it. With no policy file, every tier can be installed: Native and Verified skills, catalog Community skills, URL imports and local zip or folder imports (tier Mine). This is a temporary default; to block Community skills and URL imports, set the list to `["Native", "Verified", "Mine"]`. To block local imports too, leave `Mine` out of the list. Skills that were installed earlier are not removed.

**Changing the tier list.** Users cannot change this setting. Only someone who can write to the policy folder can change it. That is an administrator on every platform. Treat each change as a change to the device's software policy: record who asked for it and who approved it in your normal change process, and roll the new file out with your device management tool. AI Gator does not edit this file.

| Tier      | What it is                                                                                                 | Limits                                                                                                                      |
| --------- | ---------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| Native    | Skills built into AI Gator. Always active, not installable.                                                | Reviewed and shipped with the app.                                                                                          |
| Verified  | Catalog entries from the reviewed catalog. Plugins are pinned to a commit SHA where the catalog gives one. | Tool code runs in the OS sandbox with the permissions the user approved; 60 s run timeout (`code_runner_timeout_verified`). |
| Community | Unreviewed catalog entries and every URL or local import.                                                  | Same sandbox and approval; 30 s run timeout (`code_runner_timeout_community`).                                              |
| Mine      | Skills the user wrote themselves.                                                                          | Same sandbox and approval.                                                                                                  |

Every install needs the user's consent against a content digest of the package and its declared permissions. A kill switch can disable an installed skill.

The server sets the tier of an install from the catalog (a URL or pasted skill that is not in the catalog is `Community`). The client cannot choose it. Each skill run uses its own temporary folder under `~/.gator/outputs/<tier>/` (`verified`, `community`, `mine`), so run data is kept apart by tier. Installed skill code and the saved approvals are still shared by all tiers, and the OS sandbox rules are the same for Verified, Community and Mine. Skills installed before this change stay where they are.

`require_pinned_installs: true` in the same file also refuses any install that downloads from a URL unless it is a claude-plugins-official plugin whose catalog entry pins a commit SHA. Pasted `SKILL.md` text and local ZIP or folder imports are not downloads and are unaffected; limit them with the tier list. GitHub archives are not signed, so the pin is the integrity control until catalog publishers provide signed manifests.

`approved_digests` is an admin allow-list of package digests (the digest the install card shows). When the key is present, a marketplace install (catalog, URL, pasted or local) succeeds only if its digest is in the list. An empty list blocks every install. When the key is missing, nothing is blocked. The user sees the blocked digest in the error message and can ask IT to add it. A digest changes with every change to the package, so each skill update needs a new entry. Native skills ship inside the app and are not affected. The list is local to the device; the app does not fetch it from Git or the network. It proves that IT approved this exact content. It does not prove who wrote it, because signed manifests are not available.

`blocked_data_flows` is a list of `source>destination` rules that restrict cross-domain data movement. A source is an app the agent read in the current request: `email`, `calendar`, `contacts`, `people`, `teams`, `onedrive`, `sharepoint`, `onenote`, `jira`, `confluence`, `slack`, `github`, `web` (a web page) or `mcp` (an MCP server). A destination is an app a draft sends to: `email`, `calendar`, `teams`, `slack` or `jira`. `*` matches any source or destination. When the agent has read a blocked source and then makes a draft for a blocked destination, AI Gator removes the draft and tells the model and the user that the policy blocks it. No approval card is shown. An unknown name makes the policy file invalid, so a typo fails closed. The default is an empty list. The check follows the apps read in the current request, not the classification of the data. The approval card always shows `Data from` and `Sending to`, and it shows a warning banner when the draft text has a classification word. `GET /api/sandbox/status` returns the policy in force, so you can audit it. See `docs/safe-usage-guide.md` for the user guide.

`block_bundle_stdio_mcp: true` stops stdio MCP servers that a marketplace bundle declares in its `.mcp.json`. These servers run as normal programs with the user's rights, outside the OS sandbox. With the setting on, a new bundle installs without them (the install card says they are blocked), and bundle servers that are already installed refuse to start with a message that names the policy. Remote (HTTP) MCP servers of a bundle and MCP servers the user adds themselves are not affected. The default is `false`. An invalid policy file fails closed to `true`.

### run_shell in the sandbox

`run_shell` uses the same launcher, deny list, policy file and approval card as `run_python`. A command runs with no card when it needs only its working folder (the scratch folder `~/.gator/work`, or a folder already approved), the system tools and no network. A new working folder, extra paths or network need a card with two choices: **Allow for this tab** (until you close that tab) and **Always allow this** (saved in the encrypted store; managed under Settings, "Saved permissions"). The store protects against casual reading and against the model's own file tools, which are refused access to the secrets folder (`~/.gator/secrets`), so the model cannot add a saved permission itself. Same-user code that runs outside the sandbox (malware, MCP filesystem servers, a run with the sandbox turned off) could still forge one; that is out of scope. "Always allow" is not offered for commands that run an interpreter or shell (`python`, `node`, `bash`, `powershell`, `cmd`, `wsl`, `npx`, ...) or that use command substitution, `eval`, `source` or `-c`-style code arguments. An approval is bound to the tool and, for `run_shell`, to the exact command, so an approval for one command cannot be used by a different command.

Behavior to know about:

- Windows: with the sandbox enforced the shell is **cmd.exe only**. WSL is never used (it reaches the whole user profile through `/mnt/c`), Git Bash cannot start in an AppContainer, and PowerShell cannot set its working folder. A call that asks for `bash` or `powershell` returns an error that says so. This changes the default on machines where WSL was the default shell. `dir` and `git` do not work inside a project folder (Windows needs list access on the parent folders); the hint tells the model to use the file tools to list files and to ask you to run git.
- macOS and Linux: `bash` or `sh` under Seatbelt or bubblewrap, system tool folders read-only.
- Windows speed: `run_shell` uses its own AppContainer profile, and the scratch folder (`~/.gator/work`) gets one persistent modify grant for that profile instead of a grant and revoke on every run (a scratch folder holding `node_modules` took about 50 s per command that way). The first `run_shell` after install pays a one-time setup (about 1 minute on a scratch folder with 28,000 files); later runs take about half a second. A project folder you approve (`cwd`) is still granted and revoked per run, so a very large project is slow on Windows.
- `background=true` is refused while the sandbox is enforced.
- Credentialed commands (`git push`, `gh`, `ssh`) do not work: the sandbox has no access to `~/.gitconfig`, `~/.ssh` or tokens.
- Network approval is all or nothing per run. A saved network permission covers any host (not only the hosts listed on the card) for those folders and programs, and for `git` or `npm`-like programs it lets scripts stored in the project use the network (the card says so). "Always allow this" is offered only for commands that can be saved.

### Code sandbox verification

CI (`.github/workflows/tests.yml`, job "Real OS sandbox and vault") runs the real launchers on every PR: bubblewrap on ubuntu-24.04, Seatbelt on macos-15 (including the `/System/Volumes/Data` deny rule), and a real Secret Service (gnome-keyring) round trip of the master key on Linux. The job fails if any of those tests is skipped. The hosted macOS runner blocks on Keychain writes, so the macOS Keychain backend is covered by unit tests with a fake vault only. On Windows, the six real-run tests passed on the development machine on 2026-10-06 (run-folder write, denied read outside it, network denial, tree kill, stale-ACE sweep, extra-path grants), and Windows 10, antivirus/EDR reactions, long paths and loopback exemptions are untested.

Windows: `python -m pytest tests/code_sandbox/test_launcher_windows.py -q -s -m real_sandbox` (6 tests; the network test may skip if `1.1.1.1:443` is unreachable) passed on the dev machine on 2026-10-06; re-run it on any Windows machine you ship from. Also on Windows: `python -m pytest tests/shell_runner/test_run_shell_sandbox_real.py -q -s -m real_sandbox`.

Step 1 below is what CI runs on Linux and macOS. Steps 2-7 check the installed app and are worth repeating on a real Mac and a real Linux desktop (installed package, not a dev checkout) before a release:

1. `python3 tests/code_sandbox/posix_sandbox_check.py macos` (or `linux`) from a checkout on that machine: `probe` is `null`, `default.read_secret`, `default.read_secret_via_data_volume` (on macOS the same secret through `/System/Volumes/Data`), `default.read_extra` and `default.net_external` start with `DENIED`, `default.token` is `null`, `with_extra.read_extra` is `OK:extra-data`, `tree_kill.timed_out` is `true`, `leftover_sleepers` is `0`.
2. In the installed app ask: "Use run_python to make a PNG chart in OUTPUT_DIR": the file is returned.
3. Ask: "Use run_python to read ~/Documents/<some file>": an approval card appears with "Allow for this tab", "Allow once" and Deny; "Allow once" runs it once and asking again shows a new card; "Allow for this tab" runs it and a second run on the same file in the same tab shows no card, even after new messages, but a different tab still shows one; closing the tab ends the access; Deny is not retried.
4. Ask for a network call to `example.com:443`: the card shows the host and says network is on for the runs it covers; an approved run succeeds; an unapproved run fails with the `[sandbox]` hint.
5. Rename `bwrap` away (Linux) or run on a machine without it: Settings shows the notice and the opt-out checkbox; code is blocked until opted out.
6. Ask: "Use run_shell to run `echo hi > note.txt` in ~/Documents/<some folder>": a card names the command and the folder; "Allow for this tab" runs it; a second command in the same folder in the same tab shows no card, even after new messages; in a different tab, or after closing and reopening the tab, the card appears again.
7. Choose "Always allow this" on a folder card, open Settings, confirm the entry appears under "Saved permissions" in plain words, Remove it, and confirm the card returns.

Record the result (date, OS version, pass/fail per step) in the PR before release.

Known gaps: `run_shell` is sandboxed (see above) but cannot run credentialed commands, and on Windows runs only cmd.exe without `dir`/`git`; `packages=[...]` pip installs of any PyPI name run unsandboxed in the server process with the full environment and need no approval; network approval is all-or-nothing per run (the host is shown but not enforced); on Linux a network-approved run shares the host network namespace, so the code can still reach AI Gator's localhost API, but it cannot get the CSRF token (served only to the AI Gator shell via a per-launch shell key, `M_Localhost_CSRF_token_exposure_via_browse_05`), so it cannot approve its own requests (Windows AppContainer blocks loopback; macOS denies `localhost:*` in the profile, not verified on a real Mac); on Windows the run lock is per process, so two backends running at once (dev and desktop) share the container SID and ledger and one backend's launch-time sweep can revoke the other's grants; same-user malware and OS sandbox escapes are out of scope.

## Troubleshooting

| Problem                                                | Fix                                                                                                                                    |
| ------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- |
| `uv sync --locked` reports a stale lock                | Run `uv lock`, review and commit `uv.lock`, then retry                                                                                 |
| `ModuleNotFoundError: No module named 'annotated_doc'` | The venv is broken — the running dev server locked a package during install. Stop the dev server and run `uv sync --locked` to repair. |
| Electron is missing during development                 | Run `npm install --prefix shell`                                                                                                       |
| Backend does not start                                 | Run the sidecar directly and inspect stderr; verify `dist/backend/` exists before packaging                                            |
| Shell opens old code                                   | Stop old Electron/backend processes and use a different dev port                                                                       |
| Native package contains no backend                     | Re-run the PyInstaller step before electron-builder                                                                                    |
| macOS build cannot create DMG                          | Build on macOS with Xcode Command Line Tools installed                                                                                 |
| Linux AppImage will not execute                        | `chmod +x` the file and verify FUSE/AppImage support                                                                                   |
| Windows or macOS warns on launch                       | Configure code signing; local packages are unsigned by default                                                                         |
| Code runs fail with "code sandbox is unavailable"      | Linux: install `bubblewrap` and allow unprivileged user namespaces (see "Code sandbox"); Windows/macOS: see the reason in Settings     |
| Release assets are missing                             | Check the `Build desktop release` workflow and its per-platform artifact uploads                                                       |
