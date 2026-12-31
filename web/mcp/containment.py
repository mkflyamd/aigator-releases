"""What a contained MCP server is given: its three folders, its environment, and whether it can be contained at all."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from mcp.stdio_client import matches_not_containable
from proc_utils import no_window_kwargs
from sandbox import SandboxRequest, build_env, launch_sandboxed
from sandbox.paths import protects_app

_log = logging.getLogger(__name__)

RESERVED_ENV_PREFIX = "AIGATOR_"
_XDG = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def mcp_root() -> Path:
    return Path.home() / ".gator" / "mcp"


@dataclass(frozen=True)
class ServerLayout:
    server: Path        # code that runs; read and execute
    deps: Path | None   # packages produced by preparation; read and execute
    state: Path         # private, writable, persists across starts


def server_home(connection_id: str, root: Path | None = None) -> Path:
    """`~/.gator/mcp/<id hash>`: the folder that holds one server's `state/`, `deps/` and preparation cache."""
    return (root or mcp_root()) / hashlib.sha256(connection_id.encode("utf-8")).hexdigest()[:20]


def layout_for(connection_id: str, server: Path, deps: Path | None = None, root: Path | None = None) -> ServerLayout:
    """The folders for one server. `state/` is created here; `server/` and `deps/` are never created or written."""
    state = server_home(connection_id, root) / "state"
    state.mkdir(parents=True, exist_ok=True)
    return ServerLayout(server=Path(server), deps=Path(deps) if deps else None, state=state)


def contained_env(layout: ServerLayout, declared: Mapping[str, str] | None = None,
                  parent: Mapping[str, str] | None = None, platform: str | None = None) -> dict[str, str]:
    """The server's complete environment: the sandbox allow-list with HOME/TEMP pointing into `state/`, plus the names
    the user approved. Nothing else from the backend's environment, and never the AI Gator keys."""
    platform = platform or sys.platform
    env = build_env(os.environ if parent is None else parent, layout.state, None, platform=platform)
    if platform != "win32":
        for name, folder in zip(_XDG, ("config", "cache", "data", "state")):
            env[name] = str(layout.state / ".xdg" / folder)
    for name, value in (declared or {}).items():
        if name.upper().startswith(RESERVED_ENV_PREFIX):
            raise ValueError(f"{name} is reserved for AI Gator and cannot be passed to a server.")
        env[name] = value
    return env


@dataclass(frozen=True)
class Containment:
    contained: bool
    reason: str | None = None


def classify(conn: dict) -> Containment:
    """Can this server be contained at all, judged by what it does and not by a failed test.

    Takes the connection, not only its command and args: a server that starts a local listener (a preset whose
    process serves streamable-http on a port, or any connection carrying a URL) is never contained by kind — the
    sandbox has no way to expose a port to the rest of the machine."""
    if conn.get("preset") or conn.get("url"):
        return Containment(False, "it runs a local server on a port, which the sandbox can't make reachable.")
    marker = matches_not_containable(conn)
    if marker:
        return Containment(False, f"{marker} starts your own browser and reads its profile, so it cannot run inside the sandbox.")
    return Containment(True)


def launch_fields(conn: dict, server_dir: str | None = None) -> dict:
    """The plain facts a runtime finding is bound to. Equal fields, same launch."""
    return {
        "command": str(conn.get("command", "")),
        "args": [str(a) for a in conn.get("args", [])],
        "cwd": str(conn.get("cwd") or ""),
        "env_names": sorted(str(name) for name in (conn.get("env") or {})),
        "server_dir": str(server_dir or ""),
    }


def runtime_host_reason(conn: dict, server_dir: str | None = None) -> str:
    """The reason a stored start showed the sandbox cannot run this server, or "". Written only by
    `mcp_service.record_needs_host` from an observed failure, never inferred from a name.

    A finding belongs to the launch it was seen on: once the command, args, working folder, environment names or
    server folder change, it no longer describes this server and is ignored (without being deleted, so a revert to
    the old launch shows it again)."""
    finding = (conn.get("sandbox") or {}).get("runtime")
    if not isinstance(finding, dict) or not finding.get("host_reason"):
        return ""
    if finding.get("launch") != launch_fields(conn, server_dir):
        return ""
    return str(finding["host_reason"])


def effective(conn: dict, server_dir: str | None = None) -> Containment:
    """What this server is now: decided by its kind, or by a finding that the sandbox could not run it.

    The finding is evidence, not a label: a fresh approval clears it (the user chose to try the sandbox again), so a
    server is never permanently moved off the sandbox by one bad start. Every start and every consent reads this;
    `classify` alone (the kind) stays the question `approve` asks, so re-approving is always possible."""
    reason = runtime_host_reason(conn, server_dir)
    if reason:
        return Containment(False, reason)
    return classify(conn)


# ── What a failed start means ─────────────────────────────────────────────────────────────────────────────
# A contained server can fail for a reason the sandbox caused: the container cannot reach something the server
# needs (a protected program folder, a device, a registry key). That is not the user's mistake to debug, and it is
# not a reason to silently run the server on the host either — it is a reason to ask the user whether they want it
# to run here with their own access. Recognising it turns "Access is denied" into an offer instead of a dead row.
_HOST_REASONS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), reason) for pattern, reason in (
        # Windows: an AppContainer ACE refuses a path, a device or a registry key outside what it was granted.
        (r"access is denied", "Windows will not let the sandbox reach something this server needs."),
        (r"permission denied", "The sandbox is not allowed to reach something this server needs."),
        (r"\bEPERM\b", "The sandbox is not allowed to reach something this server needs."),
        (r"\bEACCES\b", "The sandbox is not allowed to reach something this server needs."),
        # A server that opens the user's own browser for sign-in cannot do it inside the container: the sandbox
        # cannot spawn the desktop browser process at all (mcp-remote deliberately fails with a "could not open a
        # browser" warning, then crashes trying to spawn it over piped stdio).
        (r"could not open a browser automatically|cannot open.*browser|could not open.*browser",
         "This server signs you in through your web browser, which the sandbox cannot open."),
        # node_shim.js: a child asked for piped stdio, which the AppContainer cannot create. Blaming the server
        # would be a lie — the container is what refused.
        (r"spawn blocked: the AI Gator sandbox cannot create piped stdio",
         "This server starts another program in a way the sandbox does not allow."),
        # A program that is not where the container can see it looks identical to one that is not installed.
        (r"is not recognized as an internal or external command", "The sandbox cannot find a program this server needs."),
        (r"wasn't found on PATH|not found on PATH", "The sandbox cannot find a program this server needs."),
        # The container itself could not be made (a policy, a DACL, a missing Windows feature).
        (r"sandbox (?:is )?unavailable|sandbox could not", "The sandbox could not be started on this computer."),
        # Windows AppContainer: a native module's DllMain failed. node.exe exits 0xC0000142,
        # often because the sandbox cannot read a VC++ redist DLL, an ODBC driver, or a crypto
        # library the module links against. The exit code reaches classify_failure through the
        # stderr tail (the OS dialog writes to the console) or the exit code captured on EOF.
        (r"\b0xc0000142\b|STATUS_DLL_INIT_FAILED|DLL init failed|unable to start correctly",
         "The sandbox could not load a native module this MCP server needs."),
    )
)


def classify_failure(error_text: str) -> str:
    """Why a failed contained start points to running on the host instead, or "" when the failure is the server's
    own (a crash, a bad argument, a missing package) and the host would fail the same way.

    Only the reason, never a decision: the caller decides whether to offer the host. Words are matched, not error
    codes alone, because a server writes its own messages and the same refusal arrives in many spellings."""
    text = str(error_text or "")
    if not text:
        return ""
    for pattern, reason in _HOST_REASONS:
        if pattern.search(text):
            return reason
    return ""


# A server that signs the user in through their own browser (a loopback redirect) cannot do it inside the sandbox:
# the container cannot open the desktop browser, and the host cannot reach a listener inside the container. The
# server does not fail, it reports a login that is pending, so this is read from a successful result.
_BROWSER_LOGIN_STATUSES = frozenset({"browser_login_pending", "browser_auth_pending"})
_BROWSER_LOGIN_REASON = "This server signs you in through your web browser, which the sandbox cannot open."


@dataclass(frozen=True)
class BrowserLogin:
    reason: str
    error_text: str


def detect_browser_login(raw) -> BrowserLogin | None:
    """Whether a tool result says the server is waiting for a browser sign-in, judged by its `status` field only.

    A word in a value, a sign-in link the user is meant to click (Google's) or a result that is not an object is
    not this signal."""
    result = raw
    if isinstance(raw, str):
        if not raw.lstrip().startswith("{"):
            return None
        try:
            result = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(result, dict):
        return None
    status = result.get("status")
    if not isinstance(status, str) or status.strip().lower() not in _BROWSER_LOGIN_STATUSES:
        return None
    return BrowserLogin(_BROWSER_LOGIN_REASON, f"status={status.strip()}")


# ── Windows: can the container read the Node it is asked to run? ──────────────────────────────────────────

@dataclass(frozen=True)
class NodeRuntime:
    folder: Path
    exe: Path
    managed: bool


# stdio:'ignore' because node_shim.js fails any child with piped stdio fast inside the AppContainer (EPERM);
# a piped probe would always fail, making every npx/npm server look like it needs host consent.
_PROBE_SCRIPT = "require('child_process').execFileSync(process.execPath,['--version'],{stdio:'ignore'})"
_probe_cache: dict[tuple[str, int], NodeRuntime] = {}
_probe_lock = threading.Lock()


def runtimes_root() -> Path:
    return Path.home() / ".gator" / "runtimes"


def _node_exe(folder: Path) -> Path:
    return folder / ("node.exe" if sys.platform == "win32" else "bin/node")


def _contained_node_can_start_node(exe: Path) -> bool:
    """True when a contained node can start another node. The first process is created by the host, so
    `node --version` alone passes even where the container cannot read the folder (spike, 2026-12-01)."""
    scratch = runtimes_root() / "probe"
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        result = launch_sandboxed(SandboxRequest(
            argv=[str(exe), "-e", _PROBE_SCRIPT], cwd=scratch, env=build_env(os.environ, scratch, None),
            runtime_paths=[exe.parent], read_paths=[], write_paths=[], network=False, timeout=60,
        ))
    except Exception as exc:  # a sandbox that cannot run the probe means the runtime is not containable
        _log.warning("mcp: contained node probe could not run (%s)", type(exc).__name__)
        return False
    return result.returncode == 0 and not result.timed_out


def _node_version(exe: Path) -> str | None:
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=20, **no_window_kwargs())
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return text.lstrip("v") if out.returncode == 0 and text else None


def _copy_tree(src: Path, dest: Path, progress: Callable[[int, int], None] | None) -> None:
    files = [p for p in src.rglob("*") if p.is_file()]
    done = 0

    def copy_one(source: str, target: str) -> str:
        nonlocal done
        shutil.copy2(source, target)
        done += 1
        if progress:
            progress(done, len(files))
        return target

    partial = dest.with_name(dest.name + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    shutil.copytree(src, partial, copy_function=copy_one)
    os.replace(partial, dest)


def containable_node(exe: Path, progress: Callable[[int, int], None] | None = None) -> NodeRuntime | None:
    """The Node a contained server should run, or None when no readable Node can be had (then every Node-based
    server on this machine needs host consent). Probed once per runtime path and modified time.

    Windows only: elsewhere the launcher reads the runtime path directly and `exe` is returned unchanged."""
    exe = Path(exe)
    if sys.platform != "win32":
        return NodeRuntime(exe.parent, exe, managed=False)
    try:
        key = (os.path.normcase(str(exe)), exe.stat().st_mtime_ns)
    except OSError:
        return None
    with _probe_lock:
        if key in _probe_cache:
            return _probe_cache[key]
        _t0 = time.monotonic()
        found = _resolve_node(exe, progress)
        try:
            from mcp import trace
            trace.record("mcp", "node_runtime_probe", (time.monotonic() - _t0) * 1000.0)
        except Exception:
            pass
        if found is not None:  # a failure is tried again next time, so a repaired machine recovers without a restart
            _probe_cache[key] = found
        return found


def _resolve_node(exe: Path, progress: Callable[[int, int], None] | None) -> NodeRuntime | None:
    # AI Gator's own Node lives where a sandbox ACE would stop Electron starting, so it is never probed or granted.
    if not protects_app(exe.parent) and _contained_node_can_start_node(exe):
        return NodeRuntime(exe.parent, exe, managed=False)
    version = _node_version(exe)
    if version is None:
        return None
    managed = runtimes_root() / f"node-{version}"
    _copied_seconds = 0.0
    try:
        if not _node_exe(managed).exists():
            runtimes_root().mkdir(parents=True, exist_ok=True)
            _ct0 = time.monotonic()
            _copy_tree(exe.parent, managed, progress)
            _copied_seconds = time.monotonic() - _ct0
    except OSError as exc:
        _log.warning("mcp: could not make a managed copy of node (%s)", type(exc).__name__)
        return None
    copy = _node_exe(managed)
    if _contained_node_can_start_node(copy):
        if _copied_seconds:
            try:
                from mcp import trace
                trace.record("mcp", "node_runtime_copy", _copied_seconds * 1000.0)
            except Exception:
                pass
        return NodeRuntime(managed, copy, managed=True)
    return None
