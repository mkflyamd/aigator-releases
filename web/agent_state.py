"""Agent-reported live state.

A hook inside the agent writes one word (working, asking, idle) to
~/.gator/agent-state/<pty id>; the file's mtime is the event time. Files rather than
a network route: hooks cannot hold a CSRF token, and nothing needs to listen.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

from proc_utils import no_window_kwargs

STATE_DIR = Path.home() / ".gator" / "agent-state"
HOOKS_DIR = Path.home() / ".gator" / "agent-hooks"
WORDS = ("working", "asking", "idle")
STATE_MAX_AGE_SECONDS = 86400
CRUSH_HOOKS_MIN = (0, 99)
# Modes a woken session is resumed in, as the value Claude's --permission-mode flag takes. Its
# ask-first mode is `default` in hook output but `manual` on the command line. A mode with no entry
# here is never passed as a flag.
RESUME_MODE_FLAGS = {"default": "manual", "plan": "plan", "auto": "auto"}
UNKNOWN_MODE = "unknown"
OPENCODE_PLUGIN_MIN_MAJOR = 2
OPENCODE_DIR = Path.home() / ".gator" / "opencode" / "relay-plugin"

_PTY_FILE = '"$GATOR_AGENT_STATE_DIR/$GATOR_PTY_ID"'
_MODE_FILE = '"$GATOR_AGENT_STATE_DIR/$GATOR_PTY_ID.mode"'
_GUARD = '[ -n "$GATOR_PTY_ID" ] && '
# The hook's stdin is JSON. Only an unescaped key can match, so text a user types
# cannot forge it: inside a JSON string every quote is escaped.
_MODE_CAPTURE = (
    r"""m=$(sed -n 's/.*"permission_mode" *: *"\([A-Za-z]*\)".*/\1/p' | head -n 1); """
)


def _write_cmd(word: str, with_mode: bool = False) -> str:
    cmd = f"printf {word} > {_PTY_FILE}"
    if with_mode:
        cmd = f'{cmd}; {_MODE_CAPTURE}if [ -n "$m" ]; then printf %s "$m" > {_MODE_FILE}; fi'
    return f"{_GUARD}{{ {cmd}; }}" if with_mode else f"{_GUARD}{cmd}"


_REMOVE_CMD = f"{_GUARD}rm -f {_PTY_FILE} {_MODE_FILE}"
_PROMPT_FILE = '"$GATOR_AGENT_STATE_DIR/$GATOR_PTY_ID.prompt"'
PROMPT_SUFFIX = ".prompt"
PROMPT_MAX_BYTES = 64 * 1024
# The hook payload names the tool and its input; a menu or permission prompt is that payload,
# kept until the agent is working or idle again. Written whole, then moved, so it is never read half-done.
_PROMPT_WRITE_CMD = f"{_GUARD}cat > {_PROMPT_FILE}.tmp && mv -f {_PROMPT_FILE}.tmp {_PROMPT_FILE}"


def _turn_cmd(word: str, with_mode: bool = False) -> str:
    """A state word that also drops the pending prompt: the agent has moved on."""
    return f"{_write_cmd(word, with_mode)}; rm -f {_PROMPT_FILE}"


def launch_env(pty_id: str) -> dict[str, str]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return {"GATOR_PTY_ID": pty_id, "GATOR_AGENT_STATE_DIR": STATE_DIR.as_posix()}


def _command_hook(command: str, matcher: str | None = None) -> list[dict]:
    group: dict = {"hooks": [{"type": "command", "command": command}]}
    if matcher:
        group["matcher"] = matcher
    return [group]


def _claude_settings() -> dict:
    return {
        "hooks": {
            "UserPromptSubmit": _command_hook(_turn_cmd("working", with_mode=True)),
            "PostToolUse": _command_hook(_turn_cmd("working")),
            "PermissionRequest": _command_hook(_PROMPT_WRITE_CMD),
            "Notification": _command_hook(_write_cmd("asking"), "permission_prompt|elicitation_dialog"),
            "Stop": _command_hook(_turn_cmd("idle", with_mode=True)),
            # A woken agent is ready for a message once it has started; compact and clear
            # also fire SessionStart, and those happen mid-turn.
            "SessionStart": _command_hook(_turn_cmd("idle", with_mode=True), "startup|resume"),
            "SessionEnd": _command_hook(f"{_REMOVE_CMD}; rm -f {_PROMPT_FILE}"),
        }
    }


def claude_settings_path(extra: dict | None = None) -> str:
    """Write the settings Claude Code is launched with and return the file's path.
    A provider tab gets its own file, since `extra` carries that provider's key."""
    HOOKS_DIR.mkdir(parents=True, exist_ok=True)
    name = "claude-settings.json"
    if extra:
        env = extra.get("env", {})
        tag = f"{env.get('ANTHROPIC_BASE_URL')}|{env.get('ANTHROPIC_MODEL')}"
        name = f"claude-settings-{hashlib.sha256(tag.encode()).hexdigest()[:12]}.json"
    path = HOOKS_DIR / name
    body = json.dumps({**_claude_settings(), **(extra or {})}, indent=2)
    if not path.exists() or path.read_text(encoding="utf-8") != body:
        path.write_text(body, encoding="utf-8")
        if extra:
            path.chmod(0o600)
    return str(path)


def is_wsl_command(command: list[str] | None) -> bool:
    """WSL does not inherit these variables or the Windows hook shell, so it stays on the output heuristic."""
    return bool(command) and Path(command[0]).stem.lower() == "wsl"


def with_claude_hooks(agent: str, command: list[str] | None, extra: dict | None = None) -> list[str] | None:
    if agent != "claude" or not command or is_wsl_command(command):
        return command
    return [*command, "--settings", claude_settings_path(extra)]


_CRUSH_EVENTS = (
    ("SessionStart", "idle"),
    ("TurnStart", "working"),
    ("PermissionRequest", "asking"),
    ("PermissionResult", "working"),
    ("TurnEnd", "idle"),
    ("Interrupt", "idle"),
    ("StopFailure", "idle"),
)

_SESSION_FILE = '"$GATOR_AGENT_STATE_DIR/$GATOR_PTY_ID.session"'
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _crush_write_cmd(word: str) -> str:
    """Crush does not take a session id at launch, so each hook leaves the one it runs in beside the state."""
    keep = f'{{ [ -z "$CRUSH_SESSION_ID" ] || printf %s "$CRUSH_SESSION_ID" > {_SESSION_FILE}; }}'
    return f"{_GUARD}{keep} && printf {word} > {_PTY_FILE}"


def crush_hook_lines() -> list[str]:
    # A resumed Crush does not fire SessionStart, so loading the config is what marks it ready.
    lines = [f'if [ -n "$GATOR_PTY_ID" ]; then printf idle > {_PTY_FILE}; fi']
    lines += [
        f'hook add {event} --name "gator-{event.lower()}" --command \'{_crush_write_cmd(word)}\''
        for event, word in _CRUSH_EVENTS
    ]
    lines.append(f'hook add SessionEnd --name "gator-sessionend" --command \'{_REMOVE_CMD}\'')
    return lines


def read_session(pty_id: str, taken: frozenset[str] | set[str] = frozenset()) -> str | None:
    """The session id a Crush hook recorded for this terminal, if one has run. An id in `taken`
    (held by another terminal) is refused: the agent writes this file, so it must not be able to
    claim a peer's session."""
    try:
        uuid.UUID(pty_id)
        found = (STATE_DIR / f"{pty_id}.session").read_text(encoding="utf-8").strip()
    except (ValueError, OSError):
        return None
    return found if _SESSION_ID.fullmatch(found) and found not in taken else None


_crush_hooks_cache: dict[str, bool] = {}


def _run_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=5,  # noqa: S603
                             **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout or ""


def crush_supports_hooks(exe: str | None) -> bool:
    """Crush gained `hook add` in 0.99; an older crushrc would fail on the unknown command."""
    if not exe:
        return False
    if exe not in _crush_hooks_cache:
        match = re.search(r"(\d+)\.(\d+)", _run_version(exe))
        _crush_hooks_cache[exe] = bool(match) and (int(match[1]), int(match[2])) >= CRUSH_HOOKS_MIN
    return _crush_hooks_cache[exe]


_opencode_plugin_cache: dict[str, bool] = {}


def opencode_supports_plugin(exe: str | None) -> bool:
    """OpenCode 2.x loads directory plugins and emits the session events the relay plugin reads."""
    if not exe:
        return False
    if exe not in _opencode_plugin_cache:
        match = re.search(r"(\d+)\.(\d+)", _run_version(exe))
        _opencode_plugin_cache[exe] = bool(match) and int(match[1]) >= OPENCODE_PLUGIN_MIN_MAJOR
    return _opencode_plugin_cache[exe]


def hooks_supported(agent: str, exe: str | None) -> bool:
    """Whether this build of the agent can report its state and session; unknown builds fail closed."""
    if agent == "opencode-bare":
        return opencode_supports_plugin(exe)
    return crush_supports_hooks(exe)


_OPENCODE_PLUGIN = """\
import { rmSync, writeFileSync } from "node:fs"

const dir = process.env.GATOR_AGENT_STATE_DIR
const pty = process.env.GATOR_PTY_ID
const file = dir && pty ? `${dir}/${pty}` : ""

const write = (path, text) => {
  try {
    writeFileSync(path, text)
  } catch {}
}

export default {
  id: "gator-relay",
  setup(ctx) {
    if (!file) return
    const running = new Set()
    write(file, "idle")
    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          const id = event.data && event.data.sessionID
          switch (event.type) {
            case "session.execution.started":
              if (id && running.size === 0) write(`${file}.session`, id)
              if (id) running.add(id)
              write(file, "working")
              break
            case "session.execution.succeeded":
            case "session.execution.failed":
            case "session.execution.interrupted":
              running.delete(id)
              if (running.size === 0) write(file, "idle")
              break
            case "permission.asked":
              write(file, "asking")
              break
            case "permission.replied":
              if (running.size > 0) write(file, "working")
              break
          }
        }
      } catch {}
    })()
    return () => {
      controller.abort()
      try {
        rmSync(file, { force: true })
      } catch {}
    }
  },
}
"""


def opencode_plugin_dir() -> str:
    """Write the plugin OpenCode loads to report its state and session, and return its directory."""
    OPENCODE_DIR.mkdir(parents=True, exist_ok=True)
    plugin = OPENCODE_DIR / "index.js"
    if not plugin.exists() or plugin.read_text(encoding="utf-8") != _OPENCODE_PLUGIN:
        plugin.write_text(_OPENCODE_PLUGIN, encoding="utf-8")
    return OPENCODE_DIR.as_posix()


def read_states(pty_ids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for pty in pty_ids:
        try:
            uuid.UUID(pty)
        except ValueError:
            continue
        path = STATE_DIR / pty
        try:
            word = path.read_text(encoding="utf-8").strip().lower()
            at = path.stat().st_mtime
        except OSError:
            continue
        if word in WORDS:
            out[pty] = {"state": word, "at": at}
    return out


def read_prompt(pty_id: str) -> dict | None:
    """The prompt the agent is showing: {"at": event time, "payload": the hook's JSON}, or None when there is none.
    A file that is too large or not a JSON object is still a prompt: its payload is None."""
    try:
        uuid.UUID(pty_id)
        path = STATE_DIR / (pty_id + PROMPT_SUFFIX)
        with open(path, "rb") as fh:
            raw = fh.read(PROMPT_MAX_BYTES + 1)
        at = path.stat().st_mtime
    except (ValueError, OSError):
        return None
    try:
        payload = json.loads(raw.decode("utf-8")) if len(raw) <= PROMPT_MAX_BYTES else None
    except ValueError:
        payload = None
    return {"at": at, "payload": payload if isinstance(payload, dict) else None}


def set_state(pty_id: str, word: str) -> None:
    """Report a state for a terminal whose agent fires no hook for it (Esc at a prompt ends the turn silently)."""
    if word not in WORDS:
        raise ValueError(word)
    uuid.UUID(pty_id)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / pty_id).write_text(word, encoding="utf-8")


def clear_prompt(pty_id: str) -> None:
    try:
        uuid.UUID(pty_id)
        (STATE_DIR / (pty_id + PROMPT_SUFFIX)).unlink(missing_ok=True)
    except (ValueError, OSError):
        pass


def read_mode(pty_id: str) -> str | None:
    """The permission mode the agent last reported (default, plan, acceptEdits,
    bypassPermissions, ...), or None when it has not reported one."""
    try:
        uuid.UUID(pty_id)
        mode = (STATE_DIR / f"{pty_id}.mode").read_text(encoding="utf-8").strip()
    except (ValueError, OSError):
        return None
    return mode if re.fullmatch(r"[A-Za-z]{1,40}", mode) else None


def forget_mode(pty_id: str) -> None:
    """The person switched modes at the keyboard. A word is written, not the file removed, so that a
    mode saved earlier is not brought back."""
    try:
        uuid.UUID(pty_id)
        path = STATE_DIR / f"{pty_id}.mode"
        if path.exists() or (STATE_DIR / pty_id).exists():
            path.write_text(UNKNOWN_MODE, encoding="utf-8")
    except (ValueError, OSError):
        pass


def record_launch_mode(pty_id: str, mode: str) -> None:
    """Note the mode a terminal was launched in, unless the agent has already reported one."""
    if read_mode(pty_id) is not None:
        return
    try:
        (STATE_DIR / f"{pty_id}.mode").write_text(mode, encoding="utf-8")
    except OSError:
        pass


def clear(pty_id: str) -> None:
    """Drop a terminal's reported state, so a reused id does not inherit its last word."""
    try:
        uuid.UUID(pty_id)
        (STATE_DIR / pty_id).unlink(missing_ok=True)
        (STATE_DIR / f"{pty_id}.mode").unlink(missing_ok=True)
        (STATE_DIR / f"{pty_id}.session").unlink(missing_ok=True)
    except (ValueError, OSError):
        pass
    clear_prompt(pty_id)


def cleanup(max_age_seconds: float = STATE_MAX_AGE_SECONDS) -> None:
    cutoff = time.time() - max_age_seconds
    try:
        entries = list(os.scandir(STATE_DIR))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
        except OSError:
            continue
