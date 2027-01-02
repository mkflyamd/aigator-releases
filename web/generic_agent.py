"""Generic terminal-based coding agents (Claude Code CLI, Codex CLI, Crush,
...) — an alternative to OpenCode for users who already have one of these
installed and configured with their own provider/API keys.

Deliberately the opposite of instance_manager.py's OpenCode integration:
- No bundled binary, no self-heal, no version pinning — BYO install, resolved
  via PATH (shutil.which) same as running it in a normal terminal.
- No server/health-check lifecycle — these are single foreground processes
  per session, not a `serve` + `attach` split like OpenCode.
- No config injection — the tool reads its own native config exactly as it
  would outside Gator. Gator only decides WHICH command to spawn and WHERE
  (repo_path as cwd); everything else is the tool's own business.

This intentionally does not share code with instance_manager.py/
opencode_routes.py — OpenCode's path is deliberately left untouched to avoid
any regression risk to it while this is being built out.

OPENCODE_BARE_AGENT is the one deliberate exception to the "no config
injection" rule above: it's a same-machine A/B test of instance_manager.py's
`opencode serve` + `opencode attach` split against a single bare `opencode`
process (issue #156 — repeated "connection problem" disconnects that don't
reproduce with a bare process, standalone or through Gator's own terminal
bridge, only with the serve+attach split). It reuses instance_manager's
config-building helpers to talk to the same gateway, but is otherwise spawned
exactly like Claude/Codex/Crush: one foreground process, no server, no
health-check, no --session resume across a lost PTY (same v1 tradeoff already
accepted below for the other agents).
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import agent_capabilities
import agent_state

# name -> argv. Extend here to add a new agent; no other file needs to know
# the executable name. Values are lists (not a bare string) so a future entry
# needing fixed flags (e.g. a non-interactive/resume flag) can just add them.
SUPPORTED_AGENTS: dict[str, list[str]] = {
    "claude": ["claude"],
    "codex": ["codex"],
    "crush": ["crush"],
}

# Further terminal agents, using Orca's agent catalog (stablyai/orca, MIT) for
# ids and executable names: id -> (label, argv, alternate executable names).
# They are plain PATH-resolved terminals with no gateway wiring, and the "+"
# menu lists one only when it is installed. OpenCode is the PATH-resolved, gateway-
# routed "opencode-bare" agent, so there are no separate opencode entries here. Orca's workspace-trust flags
# (command-code --trust, muse --trust-workspace) are deliberately left out.
EXTRA_AGENTS: dict[str, tuple[str, list[str], tuple[str, ...]]] = {
    "openclaude": ("OpenClaude", ["openclaude"], ()),
    "grok": ("Grok", ["grok"], ()),
    "copilot": ("GitHub Copilot", ["copilot"], ()),
    "mimo-code": ("MiMo Code", ["mimo"], ()),
    "ante": ("Ante", ["ante"], ()),
    "trae": ("Trae", ["traecli"], ()),
    "muse": ("Muse", ["muse"], ()),
    "dsh": ("DeepSeek Harness", ["dsh-tui", "."], ("dst",)),
    "qoder": ("Qoder CLI", ["qodercli"], ("qoder",)),
    "qoder-cn": ("Qoder CLI China", ["qoderclicn"], ("qodercn",)),
    "zcode": ("ZCode", ["zcode"], ()),
    "pi": ("Pi", ["pi"], ()),
    "omp": ("OMP", ["omp"], ()),
    "prime-agent": ("Prime Agent", ["prime-agent"], ()),
    "gemini": ("Gemini", ["gemini"], ()),
    "antigravity": ("Antigravity", ["agy"], ()),
    "aider": ("Aider", ["aider"], ()),
    "goose": ("Goose", ["goose"], ()),
    "amp": ("Amp", ["amp"], ()),
    "kilo": ("Kilocode", ["kilo"], ()),
    "kiro": ("Kiro", ["kiro-cli", "chat", "--tui"], ()),
    "aug": ("Auggie", ["auggie"], ()),
    "autohand": ("Autohand Code", ["autohand"], ()),
    "cline": ("Cline", ["cline"], ()),
    "codebuff": ("Codebuff", ["codebuff"], ()),
    "freebuff": ("Freebuff", ["freebuff"], ()),
    "command-code": ("Command Code", ["command-code"], ()),
    "continue": ("Continue", ["cn"], ()),
    "cursor": ("Cursor", ["cursor-agent"], ()),
    "droid": ("Droid", ["droid"], ()),
    "kimi": ("Kimi", ["kimi"], ("kimi-code",)),
    "mistral-vibe": ("Mistral Vibe", ["vibe"], ("mistral-vibe",)),
    "qwen-code": ("Qwen Code", ["qwen"], ()),
    "rovo": ("Rovo Dev", ["acli", "rovodev", "run"], ()),
    "hermes": ("Hermes", ["hermes", "--tui"], ()),
    "devin": ("Devin", ["devin"], ()),
    "openclaw": ("OpenClaw", ["openclaw"], ()),
    "codebuddy": ("CodeBuddy", ["codebuddy"], ("cbc",)),
    "jcode": ("JCode", ["jcode"], ()),
}
SUPPORTED_AGENTS.update({agent: argv for agent, (_, argv, _) in EXTRA_AGENTS.items()})
EXTRA_AGENT_LABELS: dict[str, str] = {agent: label for agent, (label, _, _) in EXTRA_AGENTS.items()}

# A bare shell in the project directory - the maximally-flexible fallback for
# a tool not in SUPPORTED_AGENTS (or no tool at all), rather than maintaining
# an ever-growing fixed list. Not in SUPPORTED_AGENTS since it needs no
# binary resolution at all - it's just create_pty_session(command=None) with
# cwd set to the project, identical to what the general terminal.js panel
# already spawns, just scoped to a specific repo instead of Gator's own cwd.
TERMINAL_AGENT = "terminal"

# Bare-process OpenCode test (see module docstring). Not in SUPPORTED_AGENTS
# since its binary is bundled (found via instance_manager.find_bundled_
# opencode), not PATH-resolved, and it needs Gator's gateway config injected
# via env — build_opencode_bare_command/_env below handle both.
OPENCODE_BARE_AGENT = "opencode-bare"


CORE_AGENT_LABELS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "crush": "Crush",
    OPENCODE_BARE_AGENT: "OpenCode",
}
# Agents whose launch always injects the AI Gator gateway config. Claude Code is
# routed when the profile has an Anthropic endpoint, and Codex when its own
# config already points at the gateway; everything else runs on whatever
# configuration the user already has.
GATEWAY_ROUTED = frozenset({"crush", OPENCODE_BARE_AGENT})


def agent_label(agent: str) -> str:
    if agent == TERMINAL_AGENT:
        return "Terminal"
    return CORE_AGENT_LABELS.get(agent) or EXTRA_AGENT_LABELS.get(agent) or agent


def is_gateway_routed(agent: str) -> bool:
    from llm.registry import get_active_profile

    if agent in GATEWAY_ROUTED:
        # On a subscription profile nothing is injected — the agent signs in
        # with its own credentials, so "managed" would be a lie.
        return get_active_profile().get("type") != "subscription"
    if agent == "codex":
        return codex_config_routes_to_gateway(get_active_profile())
    if agent == "claude":
        from llm.gateway import check_claude_format

        # A launch asks the provider first, so this answer has to as well.
        check_claude_format(get_active_profile())
    return effective_binding(agent) is not None


def handoff_targets() -> list[dict]:
    """Every agent a session can be continued in: the core agents, listed even
    when missing so the dialog can say so. The other catalog agents are launchable
    terminals but not handoff targets."""
    return [
        {
            "agent": a,
            "label": agent_label(a),
            "gateway_routed": is_gateway_routed(a),
            "installed": is_installed(a),
        }
        for a in CORE_AGENT_LABELS
    ]


def is_handoff_target(agent: str) -> bool:
    return agent in CORE_AGENT_LABELS


def is_supported(agent: str) -> bool:
    return agent in SUPPORTED_AGENTS or agent == TERMINAL_AGENT or agent == OPENCODE_BARE_AGENT


def is_bare_terminal(agent: str) -> bool:
    return agent == TERMINAL_AGENT


def is_opencode_bare(agent: str) -> bool:
    return agent == OPENCODE_BARE_AGENT


def _windows_registry_path() -> str:
    """The PATH Windows would give a freshly started process (machine + user).
    A running server keeps the PATH it started with, so an install made since
    (winget, npm -g) is only visible here."""
    if sys.platform != "win32":
        return ""
    import winreg

    keys = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    )
    parts = []
    for hive, sub in keys:
        try:
            with winreg.OpenKey(hive, sub) as key:
                parts.append(os.path.expandvars(winreg.QueryValueEx(key, "Path")[0]))
        except OSError:
            continue
    return os.pathsep.join(parts)


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    registry_path = _windows_registry_path()
    return shutil.which(name, path=registry_path) if registry_path else None


def find_agent_binary(agent: str) -> str | None:
    """Resolve the agent's binary on PATH. None if not installed - the route
    layer turns this into a clear "not installed" error rather than a
    confusing PTY that dies instantly."""
    if agent == OPENCODE_BARE_AGENT:
        return _which("opencode")
    argv = SUPPORTED_AGENTS.get(agent)
    if not argv:
        return None
    aliases = EXTRA_AGENTS[agent][2] if agent in EXTRA_AGENTS else ()
    for name in (argv[0], *aliases):
        found = _which(name)
        if found:
            return found
    return None


# Agents installed inside WSL rather than on the Windows PATH. Crush is left out
# because its gateway config is a Windows file path; OpenCode is not in
# SUPPORTED_AGENTS at all.
_WSL_TTL_SECONDS = 60
_WSL_PROBE_TIMEOUT = 20
# Asking a running distro keeps it running: a distro with nothing to do stops
# after about a minute, so a probe every minute would hold it up for good.
_WSL_REPROBE_SECONDS = 1800
_WSL_STATE = Path.home() / ".gator" / "wsl-agents.json"
_wsl_state_lock = threading.Lock()
_wsl_cache: tuple[float, tuple[str | None, dict[str, str]]] = (0.0, (None, {}))
_wsl_first_probe = threading.Lock()


def _wsl_state_all() -> dict:
    try:
        data = json.loads(_WSL_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _wsl_state(distro: str) -> dict:
    """What the last probe of this distro found, kept on disk so a stopped
    distro never has to be started just to be asked again."""
    entry = _wsl_state_all().get(distro)
    return entry if isinstance(entry, dict) else {}


def _wsl_state_save(distro: str, **fields) -> None:
    with _wsl_state_lock:
        data = _wsl_state_all()
        data[distro] = {**_wsl_state(distro), **fields}
        tmp = _WSL_STATE.with_name(_WSL_STATE.name + ".tmp")
        try:
            _WSL_STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, _WSL_STATE)
        except OSError:
            pass


def _wsl_state_usable(saved: dict, key: str, distro: str, max_age: float) -> bool:
    """Whether the saved copy of `key` can stand in for asking the distro: it is
    recent, or the distro is stopped and asking would start it."""
    if key not in saved:
        return False
    return time.time() - saved.get(key + "_at", 0) < max_age or not wsl_distro_running(distro)


def wsl_distro_running(distro: str) -> bool:
    """Whether the distro is up right now. Listing running distros asks the WSL
    service and does not start anything."""
    try:
        proc = subprocess.run(
            ["wsl.exe", "--list", "--running", "-q"],
            capture_output=True,
            timeout=_WSL_PROBE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    names = proc.stdout.decode("utf-16-le", "replace").lstrip("\ufeff").split()
    return distro.casefold() in {n.casefold() for n in names}


def _wsl_capable(agent: str) -> bool:
    return agent in SUPPORTED_AGENTS and agent != "crush"


def _wsl_run(args: list[str], script: str | None = None) -> str | None:
    try:
        proc = subprocess.run(
            ["wsl.exe", *args],
            input=script.encode() if script is not None else None,
            capture_output=True,
            timeout=_WSL_PROBE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def _wsl_default_distro() -> str | None:
    # `wsl -l` writes UTF-16, so it is decoded from the raw bytes.
    try:
        proc = subprocess.run(
            ["wsl.exe", "-l", "-q"],
            capture_output=True,
            timeout=_WSL_PROBE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for name in proc.stdout.decode("utf-16-le", "replace").lstrip("\ufeff").split():
        if not name.startswith("docker-desktop"):
            return name
    return None


def _wsl_probe(max_age: float = _WSL_REPROBE_SECONDS) -> tuple[str | None, dict[str, str]]:
    """(distro, {agent id: executable name}) for catalog agents found inside the
    default WSL distro. Hits under /mnt are the Windows PATH leaking in, which the
    Windows lookup already covers."""
    if sys.platform != "win32" or not shutil.which("wsl.exe"):
        return None, {}
    distro = _wsl_default_distro()
    if not distro:
        return None, {}
    saved = _wsl_state(distro)
    if _wsl_state_usable(saved, "found", distro, max_age):
        return distro, saved["found"]
    if time.time() - saved.get("probe_failed_at", 0) < max_age:
        # The last ask failed, and failures age out on the same clock as results: asking
        # again would start a stopped distro once a minute instead of once per re-probe.
        return distro, saved.get("found", {})
    names: dict[str, str] = {}
    for agent in SUPPORTED_AGENTS:
        if _wsl_capable(agent):
            for name in (SUPPORTED_AGENTS[agent][0], *(EXTRA_AGENTS[agent][2] if agent in EXTRA_AGENTS else ())):
                names[name] = agent
    script = 'for n in %s; do p=$(command -v "$n") && echo "$n=$p"; done; exit 0' % " ".join(shlex.quote(n) for n in names)
    # A cold distro can return nothing on the first call, so try twice.
    out = None
    for _ in range(2):
        # The script goes in on stdin: wsl.exe runs its argv through a shell that
        # would expand the loop's $variables before bash sees them.
        out = _wsl_run(["-d", distro, "--", "bash", "-l"], script)
        if out and "=" in out:
            break
    found: dict[str, str] = {}
    for line in (out or "").splitlines():
        name, _, path = line.strip().partition("=")
        if name in names and path.startswith("/") and not path.startswith("/mnt/"):
            found.setdefault(names[name], name)
    if out is None:
        # Remember only that the ask failed. Saving found={} here would mark a stopped
        # distro as probed for good, so its agents would never be seen after an install.
        _wsl_state_save(distro, probe_failed_at=time.time())
        return distro, saved.get("found", {})
    _wsl_state_save(distro, found=found, found_at=time.time(), probe_failed_at=0)
    return distro, found


_refresh_lock = threading.Lock()
_refreshing: set[str] = set()


def _stale_while_revalidate(key: str, refresh) -> None:
    """Re-run `refresh` off-thread so a caller holding an expired cache entry is
    never made to wait on a WSL cold start."""
    with _refresh_lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def run():
        try:
            refresh()
        finally:
            with _refresh_lock:
                _refreshing.discard(key)

    threading.Thread(target=run, daemon=True, name=f"gator-{key}-refresh").start()


def _refresh_wsl_cache() -> None:
    global _wsl_cache
    _wsl_cache = (time.monotonic(), _wsl_probe())


def wsl_agents() -> tuple[str | None, dict[str, str]]:
    stamp, value = _wsl_cache
    if not stamp:
        with _wsl_first_probe:
            if not _wsl_cache[0]:
                _refresh_wsl_cache()
        return _wsl_cache[1]
    if time.monotonic() - stamp > _WSL_TTL_SECONDS:
        _stale_while_revalidate("wsl", _refresh_wsl_cache)
    return value


def redetect_wsl_agents() -> None:
    """Look again for a WSL agent the user may just have installed. Only a distro
    that is already running is asked, so this never starts one."""
    global _wsl_cache
    distro, _found = wsl_agents()
    if distro and wsl_distro_running(distro):
        _wsl_cache = (time.monotonic(), _wsl_probe(max_age=_WSL_TTL_SECONDS))


_codex_cfg_cache: tuple[float, str] = (0.0, "")


def _read_codex_config() -> str:
    if find_agent_binary("codex"):
        home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        try:
            return (Path(home) / "config.toml").read_text(encoding="utf-8")
        except OSError:
            return ""
    distro, found = wsl_agents()
    if distro and "codex" in found:
        saved = _wsl_state(distro)
        if _wsl_state_usable(saved, "codex_config", distro, _WSL_REPROBE_SECONDS):
            return saved["codex_config"]
        if not wsl_distro_running(distro):
            return ""
        text = _wsl_run(
            ["-d", distro, "--", "bash"],
            'cat "${CODEX_HOME:-$HOME/.codex}/config.toml" 2>/dev/null; exit 0',
        )
        if text is not None:
            _wsl_state_save(distro, codex_config=text, codex_config_at=time.time())
        return text or ""
    return ""


def _refresh_codex_config() -> None:
    global _codex_cfg_cache
    _codex_cfg_cache = (time.monotonic(), _read_codex_config())


def _codex_config_text() -> str:
    """The user's Codex config.toml: the Windows file when Codex is installed
    on Windows, otherwise the one inside the WSL distro that has it."""
    stamp, text = _codex_cfg_cache
    if not stamp:
        _refresh_codex_config()
        return _codex_cfg_cache[1]
    if time.monotonic() - stamp > _WSL_TTL_SECONDS:
        _stale_while_revalidate("codex-config", _refresh_codex_config)
    return text


def warm_agent_caches() -> None:
    """Probe WSL and read Codex's config in the background at startup, so the
    first "+" menu or handoff dialog does not pay for a WSL cold start."""
    def run():
        wsl_agents()
        _codex_config_text()

    threading.Thread(target=run, daemon=True, name="gator-agent-warmup").start()


def codex_config_routes_to_gateway(profile: dict) -> bool:
    """Whether Codex's own config selects a provider hosted on the profile's
    gateway (the bundled Codex build is set up this way and refuses other providers,
    so AI Gator leaves its launch alone)."""
    import tomllib
    from urllib.parse import urlparse

    gateway_hosts = {
        urlparse(profile.get(k) or "").hostname
        for k in ("base_url", "anthropic_url")
    } - {None}
    if not gateway_hosts:
        return False
    try:
        cfg = tomllib.loads(_codex_config_text())
    except tomllib.TOMLDecodeError:
        return False
    provider = (cfg.get("model_providers") or {}).get(cfg.get("model_provider", ""), {})
    return urlparse(provider.get("base_url") or "").hostname in gateway_hosts


def _wsl_command(
    agent: str,
    repo_path: str,
    extra_args: tuple[str, ...] = (),
    model: str | None = None,
) -> list[str] | None:
    distro, found = wsl_agents()
    name = found.get(agent)
    if not distro or not name:
        return None
    argv = [name, *SUPPORTED_AGENTS[agent][1:], *extra_args]
    if model and agent == "claude":
        argv += ["--model", model]
    cmd = ["wsl.exe", "-d", distro]
    if repo_path:
        cmd += ["--cd", repo_path]
    return [*cmd, "--", "bash", "-lc", "exec " + shlex.join(argv)]


def is_installed(agent: str) -> bool:
    """Whether this agent can be spawned right now. The Windows PATH is checked
    per call so an agent installed mid-session shows up without a restart; WSL comes
    from the saved probe, because asking a distro starts it and keeps it up."""
    if agent == TERMINAL_AGENT:
        return True
    if agent == OPENCODE_BARE_AGENT:
        try:
            return build_opencode_bare_command("") is not None
        except Exception:
            # A probe failure means "not installable right now", never a crash
            # that hides every other agent from the list and handoff targets.
            return False
    if find_agent_binary(agent) is not None:
        return True
    return _wsl_capable(agent) and agent in wsl_agents()[1]


def launchable_agents() -> list[str]:
    core = [a for a in SUPPORTED_AGENTS if a not in EXTRA_AGENTS]
    return [*core, OPENCODE_BARE_AGENT, TERMINAL_AGENT, *EXTRA_AGENTS]


def build_command(
    agent: str,
    repo_path: str = "",
    extra_args: tuple[str, ...] = (),
    model: str | None = None,
) -> list[str] | None:
    """Full argv to spawn for this agent, with the resolved absolute binary
    path in place of the bare name (matches OpenCode's own build_opencode_
    command pattern of never relying on child-process PATH resolution).

    `model` (optional) is passed as argv `--model`, which outranks an
    ANTHROPIC_MODEL pin in the user's settings/env — so a restarted Claude tab
    comes back on the model the user chose in /model."""
    argv = SUPPORTED_AGENTS.get(agent)
    if not argv:
        return None
    resolved = find_agent_binary(agent)
    if not resolved:
        return (
            _wsl_command(agent, repo_path, extra_args, model)
            if _wsl_capable(agent)
            else None
        )
    cmd = [resolved, *argv[1:], *extra_args]
    if model and agent == "claude":
        cmd += ["--model", model]
    return cmd


_RESUME_VERBS = {
    "claude": ("--resume",),
    "codex": ("resume",),
    "crush": ("--session",),
    OPENCODE_BARE_AGENT: ("--session",),
}


def can_resume(agent: str) -> bool:
    return agent in _RESUME_VERBS


_RESUME_NAME_MAX = 200


def _is_batch_shim(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in (".cmd", ".bat")


def _resume_name(title: str) -> str:
    """The session title as a safe `-n` value: control and invisible characters
    removed, trimmed, capped. Empty when nothing usable is left."""
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in (title or "")
        if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")
    )
    return kept.strip()[:_RESUME_NAME_MAX].strip()


def with_model(command: list[str], model: str) -> list[str]:
    """A built Claude command with `--model`, inside the shell string when it runs in WSL."""
    if Path(command[0]).stem.lower() != "wsl":
        return [*command, "--model", model]
    if command[-2:-1] != ["-lc"]:
        return command
    return [*command[:-1], f"{command[-1]} --model {shlex.quote(model)}"]


def build_resume_command(
    agent: str,
    repo_path: str,
    session_id: str,
    source: str = "windows",
    extra_args: tuple[str, ...] = (),
    title: str = "",
) -> list[str] | None:
    """argv that reopens a stored session in the agent's own resume mode, in the
    place the session lives. A WSL session resumes inside its distro with the
    Linux path, never a UNC path. Claude keeps the session's stored title as its
    name; without `-n` it derives a new one from the directory."""
    verb = _RESUME_VERBS.get(agent)
    if not verb:
        return None
    name = _resume_name(title) if agent == "claude" else ""
    if source == "windows":
        resolved = find_agent_binary(agent)
        if not resolved:
            return None
        # A title is untrusted transcript text. An npm .cmd/.bat shim runs through cmd.exe, where
        # quotes plus & break argument isolation, so a shim never receives it.
        if _is_batch_shim(resolved):
            name = ""
        tail = (session_id, "-n", name) if name else (session_id,)
        return [resolved, *SUPPORTED_AGENTS[agent][1:], *extra_args, *verb, *tail]
    tail = (session_id, "-n", name) if name else (session_id,)
    distro, _found = wsl_agents()
    if not distro or source != f"wsl:{distro}":
        return None
    return _wsl_command(agent, repo_path, (*extra_args, *verb, *tail))


# (project_id, agent) -> pty_session_id of that project+agent's current
# terminal. In-memory only: a backend restart empties it, but the agent keeps
# running in the PTY host, which holds the same (project, agent) labels, so the
# terminal route repopulates this from the host (routes.terminal.find_host_session)
# instead of starting a second agent.
#
# Real bug found via user report: this was keyed by project_id ALONE. A
# project switched from Claude to Terminal (or vice versa) would still find
# the OTHER agent's still-alive session under that same project_id key and
# silently reattach to it - "Start Claude" would hand back a live PowerShell
# PTY, or switching away from Claude to anything else would just reload
# Claude again, regardless of what was actually requested. The agent must be
# part of the identity of "this project's active session", not just the
# project - each agent has its own independent process per project.
_active_sessions: dict[tuple[str, str], str] = {}

# pty_session_id -> the folder (normalized) that terminal runs in. The Code tab
# can open several terminals for one project — each a different worktree — so
# ownership must carry the cwd, not just (project_id, agent): without it a cold
# Start for the project matches an agent running in a DIFFERENT worktree and
# reattaches the wrong one. Kept apart from _active_sessions so the (project,
# agent) lookup stays keyed that way; this answers "where does this PTY live?".
_pty_cwd: dict[str, str] = {}


def normalize_cwd(path: str | None) -> str:
    """One canonical form for a folder, so a path recorded at spawn and the same
    path sent by the UI compare equal across OS case/separator differences."""
    return os.path.normcase(os.path.realpath(path)) if path else ""


def get_active_session(project_id: str, agent: str) -> str | None:
    return _active_sessions.get((project_id, agent))


def set_active_session(project_id: str, agent: str, pty_session_id: str) -> None:
    _active_sessions[(project_id, agent)] = pty_session_id


def clear_active_session(project_id: str, agent: str) -> None:
    _active_sessions.pop((project_id, agent), None)


def remember_session_cwd(pty_session_id: str, cwd: str | None) -> None:
    if cwd:
        _pty_cwd[pty_session_id] = normalize_cwd(cwd)


def forget_session_cwd(pty_session_id: str) -> None:
    _pty_cwd.pop(pty_session_id, None)


def is_folder_in_use(path: str | None) -> bool:
    """True if any live agent terminal still runs in `path`. Used to refuse
    removing a worktree out from under a running process."""
    wanted = normalize_cwd(path)
    if not wanted:
        return False
    return any(cwd == wanted for cwd in _pty_cwd.values())


def new_session_id() -> str:
    return str(uuid.uuid4())


# Claude Code is launched with a session id Gator chose, so a handoff reads that
# conversation's transcript and not whichever one in the folder is newest.
_pinned_sessions: dict[str, str] = {}


# Every terminal whose stored session Gator knows (resumed, or a WSL Claude launch), whatever
# the agent, so the history panel can link it. Kept apart from _pinned_sessions, which handoff
# reads for native Claude only.
_linked_sessions: dict[str, tuple[str, str]] = {}


def pin_session(agent: str, command: list[str], pty_session_id: str) -> list[str]:
    if agent != "claude" or not command:
        return command
    transcript_id = str(uuid.uuid4())
    if Path(command[0]).stem.lower() == "wsl":
        # Handoff keeps looking WSL transcripts up unpinned; only the history link is recorded.
        if command[-2:-1] != ["-lc"]:
            return command
        _linked_sessions[pty_session_id] = (agent, transcript_id)
        return [*command[:-1], f"{command[-1]} --session-id {transcript_id}"]
    _pinned_sessions[pty_session_id] = transcript_id
    return [*command, "--session-id", transcript_id]


def pin_resume(agent: str, command: list[str], pty_session_id: str, session_id: str) -> list[str]:
    if command:
        _linked_sessions[pty_session_id] = (agent, session_id)
        if agent == "claude" and Path(command[0]).stem.lower() != "wsl":
            _pinned_sessions[pty_session_id] = session_id
    return command


def pinned_session_id(pty_session_id: str) -> str | None:
    return _pinned_sessions.get(pty_session_id)


def linked_session_id(pty_session_id: str) -> str | None:
    linked = _linked_sessions.get(pty_session_id)
    return linked[1] if linked else _pinned_sessions.get(pty_session_id)


def ptys_for_session(agent: str, session_id: str) -> list[str]:
    found = [pty for pty, (a, sid) in _linked_sessions.items() if a == agent and sid == session_id]
    if agent == "claude":
        found += [pty for pty, sid in _pinned_sessions.items() if sid == session_id and pty not in found]
    return found


def relink_session(agent: str, pty_session_id: str, session_id: str) -> None:
    _linked_sessions[pty_session_id] = (agent, session_id)


def unpin_session(pty_session_id: str) -> None:
    _pinned_sessions.pop(pty_session_id, None)
    _linked_sessions.pop(pty_session_id, None)


def build_opencode_bare_command(repo_path: str, session_id: str | None = None) -> list[str] | None:
    """argv for a single bare `opencode` process rooted at repo_path — no
    `serve`, no `attach`. None if opencode can't be found (mirrors
    build_command's contract for the route layer's "not installed" error).

    Resolution order:
      1. PATH via shutil.which("opencode") — same model as crush/codex/claude.
         This is what makes it work in the PACKAGED app: find_bundled_opencode()
         computes a path relative to __file__, which in a PyInstaller onefile
         build lands in the %TEMP%\\_MEI… extraction dir and never resolves. PATH
         has no such problem, so a user-installed `opencode` just works.
      2. Bundled binary via find_bundled_opencode() — the dev fallback, where the
         repo ships node\\opencode.cmd next to web/ (WakeGator provisions it).

    A lost/restarted PTY just starts a fresh OpenCode session, same tradeoff
    _active_sessions already documents for every other agent here; only a
    History "Resume" passes session_id.
    """
    import shutil

    resume = [*_RESUME_VERBS[OPENCODE_BARE_AGENT], session_id] if session_id else []

    resolved = _which("opencode")
    if resolved:
        # The relay plugin and its token only reach a private server; the shared background
        # service does not inherit this terminal's environment.
        standalone = ["--standalone"] if agent_capabilities.relayable(OPENCODE_BARE_AGENT) else []
        return [_wrap_windows_cmd(resolved), *standalone, *resume, repo_path]

    from skills.opencode_agent.binary import find_bundled_opencode

    # find_bundled_opencode self-heals the shim's target and can raise when the
    # bundled binary is missing and unrepairable. That is "opencode is not
    # usable here", which this function reports as None — not a crash that takes
    # down is_installed's agent list and the handoff targets with it.
    try:
        bundled = find_bundled_opencode()
    except RuntimeError:
        return None
    if bundled:
        return [str(bundled), *resume, repo_path]
    return None


def _wrap_windows_cmd(path: str) -> str:
    """Return an argv[0] safe for PtyProcess.spawn.

    shutil.which("opencode") on Windows can return a .cmd/.bat shim (npm global
    installs are .cmd). PtyProcess.spawn can exec those directly here because the
    caller wraps the command list, but we normalise to the resolved path so the
    child never re-resolves the bare name through PATH (which could hit a
    different shim). Kept trivial and platform-agnostic on purpose.
    """
    return path


def build_opencode_bare_env() -> dict[str, str]:
    """OPENCODE_CONFIG_CONTENT + GATOR_OPENCODE_KEY for the bare process,
    built from the same active LLM profile instance_manager.py uses for the
    real serve+attach path — so this is an apples-to-apples A/B test of the
    process split, not a different gateway/model setup.

    Deliberately simpler than instance_manager._build_provider_config: no
    gpt-5/Responses-API provider (skipped — irrelevant to the Claude/gateway
    connectivity issue this is testing). Raises RuntimeError with the same
    "no API key configured" message instance_manager uses if the profile
    isn't set up, so the route layer's existing error handling applies as-is.

    A subscription profile (ChatGPT/Copilot sign-in) has no API key at all,
    so there is nothing to inject: opencode starts with an empty config (plus
    the Gator plugin/MCP wiring when the machine supports it) and signs in
    through its own /auth flow.
    """
    import json

    from llm.registry import get_active_profile, available_models

    profile = get_active_profile()
    subscription = profile.get("type") == "subscription"
    if not subscription and not profile.get("api_key"):
        raise RuntimeError("No API key configured — set one up in Gator's Settings first.")

    if subscription:
        config = {"$schema": "https://opencode.ai/config.json"}
        if agent_capabilities.relayable(OPENCODE_BARE_AGENT):
            import agent_mcp

            config["plugins"] = [agent_state.opencode_plugin_dir()]
            config["mcp"] = {"servers": {agent_mcp.SERVER_NAME: agent_mcp.opencode_mcp_server()}}
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(config, ensure_ascii=False)}

    models = available_models()
    api_key_header = profile.get("api_key_header", "")
    anthropic_url = (profile.get("anthropic_url") or "").rstrip("/")
    if anthropic_url and not anthropic_url.endswith("/v1"):
        anthropic_url += "/v1"
    unified_url = (profile.get("base_url") or "").rstrip("/")
    if unified_url and not unified_url.endswith("/v1"):
        unified_url += "/v1"

    claude_models = [m for m in models if "claude" in m.lower()]
    other_models = [m for m in models if "claude" not in m.lower()]

    def _model_ref(m: str) -> str:
        return f"gator-anthropic/{m}" if "claude" in m.lower() else f"gator-gateway/{m}"

    active = profile.get("active_model", "")
    default_model = _model_ref(active) if active in models else (
        _model_ref(claude_models[0]) if claude_models else
        (_model_ref(other_models[0]) if other_models else "")
    )

    # attachment + modalities.input ["image"] on every model entry — custom
    # provider ids deliberately bypass OpenCode's built-in model catalog (same
    # reason as instance_manager._build_provider_config), which is also where
    # OpenCode would normally learn a model supports image input. `attachment`
    # alone only enables the attach button; the runtime image-read check tests
    # capabilities.input.image, which OpenCode derives from
    # modalities.input containing "image" (no fallback for unknown providers).
    # Without modalities, OpenCode refuses image reads even though every Gator
    # LLM provider already declares supports_vision = True (llm/base.py,
    # llm/anthropic_provider.py).
    #
    # options.thinking.blockBinding = False on every Claude model: OpenCode
    # auto-enables Anthropic's "adaptive thinking" block-binding beta
    # (thinking.block_binding on the wire) for Claude models whose version is
    # 5.1+ (e.g. Claude-Sonnet-5.5), but the gateway
    # rejects that field with "thinking.adaptive.block_binding: Extra inputs
    # are not permitted" (confirmed directly against the real gateway with
    # the official anthropic Python SDK - thinking:{type:"adaptive"} alone
    # works, adding block_binding fails every time, with or without the
    # anthropic-beta header). blockBinding=false is OpenCode's opt-out; it
    # strips block_binding before the wire. Verified end-to-end against the
    # real gateway through opencode itself (isolated from this machine's
    # ambient OPENCODE_CONFIG_CONTENT env var, which otherwise silently
    # shadows custom providers and produces misleading errors that look
    # like a config/compat problem but aren't): Claude-Sonnet-5,
    # Claude-Sonnet-5.5, and Claude-Haiku-4.5 all responded successfully
    # with this option set, including against the global npm install, so it's safe on every Claude model.
    provider = {}
    enabled_providers = []

    def _provider_options(url: str) -> dict:
        options = {"baseURL": url, "apiKey": "{env:GATOR_OPENCODE_KEY}"}
        if api_key_header:
            options["headers"] = {api_key_header: "{env:GATOR_OPENCODE_KEY}"}
        return options

    if claude_models:
        enabled_providers.append("gator-anthropic")
        provider["gator-anthropic"] = {
            "npm": "@ai-sdk/anthropic",
            "options": _provider_options(anthropic_url),
            "models": {m: {"name": m, "attachment": True,
                           "modalities": {"input": ["text", "image"], "output": ["text"]},
                           "options": {"thinking": {"blockBinding": False}}}
                       for m in claude_models},
        }
    if other_models:
        enabled_providers.append("gator-gateway")
        provider["gator-gateway"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Gator Gateway",
            "options": _provider_options(unified_url),
            "models": {m: {"name": m, "attachment": True,
                           "modalities": {"input": ["text", "image"], "output": ["text"]}}
                       for m in other_models},
        }

    config = {
        "$schema": "https://opencode.ai/config.json",
        "enabled_providers": enabled_providers,
        "model": default_model,
        "provider": provider,
    }
    if agent_capabilities.relayable(OPENCODE_BARE_AGENT):
        import agent_mcp

        config["plugins"] = [agent_state.opencode_plugin_dir()]
        config["mcp"] = {"servers": {agent_mcp.SERVER_NAME: agent_mcp.opencode_mcp_server()}}
    return {
        "OPENCODE_CONFIG_CONTENT": json.dumps(config, ensure_ascii=False),
        "GATOR_OPENCODE_KEY": profile["api_key"],
    }


_CRUSH_CONFIG_DIR = Path.home() / ".gator" / "crush"


def _build_crushrc(profile: dict, models: list[str]) -> str:
    """Generate a crushrc from the active Gator LLM profile.

    Mirrors setup_standalone_crush_llm.ps1's verified config shape: custom
    provider ids (gator-anthropic for Claude, gator-gateway for everything
    else), every model explicitly declared, default-providers off so nothing
    bleeds in from ambient credentials. Crush has no env-content equivalent of
    OPENCODE_CONFIG_CONTENT, so the crushrc is written to a file under
    ~/.gator/crush/ and the directory is injected via CRUSH_GLOBAL_CONFIG.

    URL convention difference from OpenCode (verified empirically against
    this gateway — see the standalone script): Crush's Go Anthropic client
    appends /v1/messages itself, so the Anthropic base URL must NOT include
    /v1. The OpenAI-compat client expects /v1 in the base URL.
    """
    api_key_header = profile.get("api_key_header", "")
    # Anthropic URL: NO /v1 suffix (Crush's Go client appends /v1/messages).
    anthropic_url = (profile.get("anthropic_url") or "").rstrip("/")
    if anthropic_url.endswith("/v1"):
        anthropic_url = anthropic_url[:-3]
    # Gateway URL: /v1 suffix required (openai-compat client).
    unified_url = (profile.get("base_url") or "").rstrip("/")
    if unified_url and not unified_url.endswith("/v1"):
        unified_url += "/v1"

    claude_models = [m for m in models if "claude" in m.lower()]
    other_models = [m for m in models if "claude" not in m.lower()]

    def _model_ref(m: str) -> str:
        return f"gator-anthropic/{m}" if "claude" in m.lower() else f"gator-gateway/{m}"

    active = profile.get("active_model", "")
    if active and active in models:
        default_ref = _model_ref(active)
    elif claude_models:
        default_ref = _model_ref(claude_models[0])
    elif other_models:
        default_ref = _model_ref(other_models[0])
    else:
        default_ref = ""

    haiku = next((m for m in claude_models if "haiku" in m.lower()), None)
    small_ref = _model_ref(haiku) if haiku else default_ref

    lines: list[str] = [
        "# Generated by AI Gator — do not edit by hand.",
        "# Regenerated on each Crush session start from the active LLM profile.",
        "",
    ]

    def _model_add_line(provider_id: str, model_id: str, is_claude: bool) -> str:
        can_reason = "true" if is_claude else "false"
        supports_images = "true" if model_id.lower().split("-")[0] in ("claude", "gpt", "gemini") else "false"
        escaped = model_id.replace('"', '\\"')
        return (
            f'model add {provider_id}/{model_id} --name "{escaped}" '
            f"--context-window 200000 --default-max-tokens 8000 "
            f"--can-reason {can_reason} --supports-images {supports_images} "
            f"--price-input 0 --price-output 0 --price-cache-create 0 --price-cache-hit 0"
        )

    def _provider_add_lines(provider_id: str, provider_type: str, url: str) -> list[str]:
        lines = [
            f"provider add {provider_id} \\",
            f"  --type {provider_type} \\",
            f'  --base-url "{url}" \\',
            '  --api-key "$GATOR_CRUSH_KEY"',
        ]
        if api_key_header:
            lines[-1] += " \\"
            lines.append(f'  --extra-header {api_key_header} "$GATOR_CRUSH_KEY"')
        return lines

    if claude_models:
        lines += _provider_add_lines("gator-anthropic", "anthropic", anthropic_url)
        lines.append("")
        lines += [_model_add_line("gator-anthropic", m, True) for m in claude_models]
        lines.append("")

    if other_models:
        lines += _provider_add_lines("gator-gateway", "openai-compat", unified_url)
        lines.append("")
        lines += [_model_add_line("gator-gateway", m, False) for m in other_models]
        lines.append("")

    lines += [
        "option default-providers false",
        "option provider-auto-update false",
    ]
    if models:
        lines += [
            "",
            f"model large {default_ref}",
            f"model small {small_ref}",
        ]
    if agent_state.crush_supports_hooks(find_agent_binary("crush")):
        import agent_mcp

        lines += ["", *agent_state.crush_hook_lines(), agent_mcp.crush_mcp_line()]
    return "\n".join(lines)


def build_crush_env() -> dict[str, str]:
    """CRUSH_GLOBAL_CONFIG + GATOR_CRUSH_KEY for the Crush process, built from
    the active Gator LLM profile — same model split (gator-anthropic /
    gator-gateway) as OpenCode's config injection, adapted to Crush's crushrc
    format (Crush has no env-content equivalent of OPENCODE_CONFIG_CONTENT).

    Writes the crushrc to ~/.gator/crush/crushrc and points CRUSH_GLOBAL_CONFIG
    at that directory, so nothing is written into the user's repo. Raises
    RuntimeError with the same "no API key configured" message the other
    agents use if the profile isn't set up.

    A subscription profile (ChatGPT/Copilot sign-in) has no API key: the
    crushrc carries no gateway wiring and GATOR_CRUSH_KEY is omitted, so
    Crush signs in through its own `crush login` flow.
    """
    from llm.registry import get_active_profile, available_models

    profile = get_active_profile()
    subscription = profile.get("type") == "subscription"
    if not subscription and not profile.get("api_key"):
        raise RuntimeError("No API key configured — set one up in Gator's Settings first.")

    models = [] if subscription else available_models()
    crushrc = _build_crushrc(profile, models)
    _CRUSH_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (_CRUSH_CONFIG_DIR / "crushrc").write_text(crushrc, encoding="utf-8")
    env = {"CRUSH_GLOBAL_CONFIG": str(_CRUSH_CONFIG_DIR)}
    if not subscription:
        env["GATOR_CRUSH_KEY"] = profile["api_key"]
    return env


def _claude_env_from_profile(profile: dict, models: list[str]) -> dict[str, str] | None:
    """Env that points Claude Code at the active profile — directly when the
    provider accepts Claude-format requests, otherwise through the local
    Anthropic-format bridge (agent_llm_bridge.py), so any profile works.
    None only when there is nothing to serve at all (no key, not a subscription)."""
    from agent_llm_bridge import bridge_base_url, bridge_token
    from llm.gateway import claude_format_key, claude_format_root, profile_headers, speaks_claude_format

    anthropic_url = (profile.get("anthropic_url") or "").strip()
    via_bridge = False
    if profile.get("type") == "subscription":
        # Served by the bridge through the subscription provider (the user's
        # own ChatGPT/Copilot sign-in); the agent never sees those tokens.
        root, key, via_bridge = bridge_base_url(), bridge_token(), True
        claude_models = []
    elif anthropic_url:
        root, key = claude_format_root(anthropic_url), profile.get("api_key")
        claude_models = [m for m in models if "claude" in m.lower()]
    elif speaks_claude_format(profile):
        # Only the active model was checked. A Claude one vouches for the other Claude
        # models; otherwise every model slot runs the active model.
        root, key = claude_format_root(profile.get("base_url")), claude_format_key(profile)
        checked_claude = "claude" in (profile.get("active_model") or "").lower()
        claude_models = [m for m in models if "claude" in m.lower()] if checked_claude else []
    elif not profile.get("api_key"):
        return None
    else:
        # An OpenAI-format provider (or anything else the provider layer
        # serves): translate Anthropic requests in the backend.
        root, key, via_bridge = bridge_base_url(), bridge_token(), True
        claude_models = []
    if not key:
        return None

    pool = claude_models or models
    active = profile.get("active_model", "")
    default = active if active in pool else next(iter(pool), "")

    def _family(name: str) -> str:
        return next((m for m in claude_models if name in m.lower()), default)

    headers = {} if via_bridge else profile_headers(profile)
    env = {
        "ANTHROPIC_BASE_URL": root,
        "ANTHROPIC_API_KEY": key,
    }
    if headers:
        env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(f"{k}: {v}" for k, v in headers.items())
    if default:
        env["ANTHROPIC_MODEL"] = default
        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = _family("opus")
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = _family("sonnet")
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = _family("haiku")
        env["ANTHROPIC_SMALL_FAST_MODEL"] = _family("haiku")
        # Without this a provider with no Claude models keeps a Fable entry it can't serve.
        if not claude_models or any("fable" in m.lower() for m in claude_models):
            env["ANTHROPIC_DEFAULT_FABLE_MODEL"] = _family("fable")
    return env


_PI_EXTENSION_DIR = Path.home() / ".gator" / "pi"


def _pi_extension_source(profile: dict, models: list[str]) -> str:
    """A Pi extension registering the gateway as providers, so Pi's own
    ~/.pi/agent configuration stays untouched."""
    import json

    from llm.gateway import normalize_openai_base_url, profile_headers
    from llm.registry import context_window

    headers = {
        name: ("GATOR_GATEWAY_KEY" if name == profile.get("api_key_header") else value)
        for name, value in profile_headers(profile).items()
    }

    def entries(ids: list[str]) -> list[dict]:
        return [
            {"id": m, "name": m, "input": ["text", "image"], "contextWindow": context_window(m), "maxTokens": 16384, "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}
            for m in ids
        ]

    providers = {}
    anthropic_url = (profile.get("anthropic_url") or "").strip().rstrip("/")
    if anthropic_url.endswith("/v1"):
        anthropic_url = anthropic_url[: -len("/v1")]
    claude = [m for m in models if "claude" in m.lower()]
    if anthropic_url and claude:
        providers["gator-anthropic"] = {
            "name": "AI Gator (Anthropic)",
            "baseUrl": anthropic_url,
            "api": "anthropic-messages",
            "apiKey": "GATOR_GATEWAY_KEY",  # pragma: allowlist secret
            "headers": headers,
            "models": entries(claude),
        }
    others = [m for m in models if "claude" not in m.lower()]
    openai_url = normalize_openai_base_url(profile.get("base_url") or "")
    if openai_url and others:
        providers["gator-gateway"] = {
            "name": "AI Gator",
            "baseUrl": openai_url,
            "api": "openai-completions",
            "apiKey": "GATOR_GATEWAY_KEY",  # pragma: allowlist secret
            "headers": headers,
            "models": entries(others),
        }
    body = "".join(
        f"  pi.registerProvider({json.dumps(name)}, {json.dumps(cfg)});\n"
        for name, cfg in providers.items()
    )
    return f"export default function (pi) {{\n{body}}}\n"


def _pi_binding_from_profile(
    profile: dict, models: list[str]
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    if not profile.get("api_key"):
        return None
    source = _pi_extension_source(profile, models)
    if "registerProvider" not in source:
        return None
    active = profile.get("active_model", "")
    default = active if active in models else models[0]
    provider = "gator-anthropic" if "claude" in default.lower() else "gator-gateway"
    if f'"{provider}"' not in source:
        provider = "gator-gateway" if provider == "gator-anthropic" else "gator-anthropic"
        default = next(
            m for m in models if ("claude" in m.lower()) == (provider == "gator-anthropic")
        )
    _PI_EXTENSION_DIR.mkdir(parents=True, exist_ok=True)
    extension = _PI_EXTENSION_DIR / "gateway.mjs"
    extension.write_text(source, encoding="utf-8")
    args = ("-e", str(extension), "--provider", provider, "--model", default)
    return args, {"GATOR_GATEWAY_KEY": profile["api_key"]}


def gateway_binding(agent: str) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Extra argv and env that route this agent through the active profile's
    gateway, or None when it can't be bound (the agent then starts on the
    user's own config)."""
    from llm.registry import get_active_profile, available_models

    if agent == "claude":
        env = _claude_env_from_profile(get_active_profile(), available_models())
        return ((), env) if env else None
    if agent == "pi":
        return _pi_binding_from_profile(get_active_profile(), available_models())
    return None


def effective_binding(agent: str) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """gateway_binding, minus agents whose argv would have to cross into WSL
    (Windows paths mean nothing there)."""
    binding = gateway_binding(agent)
    if binding and binding[0] and not find_agent_binary(agent):
        return None
    return binding


def with_wsl_env(command: list[str] | None, env: dict[str, str] | None) -> dict[str, str] | None:
    """Agents launched inside WSL only see Windows variables named in WSLENV."""
    if not env or not command or os.path.basename(command[0]).lower() != "wsl.exe":
        return env
    names = [k for k in env if k != "WSLENV"]
    existing = os.environ.get("WSLENV", "")
    return {**env, "WSLENV": ":".join(filter(None, [existing, *names]))}
