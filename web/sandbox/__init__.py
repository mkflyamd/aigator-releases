"""OS-level sandbox for model-written code.

One small interface over three mechanisms: Windows AppContainer
(launcher_windows), macOS Seatbelt (launcher_macos) and Linux bubblewrap
(launcher_linux).

Standard library only: tests/code_sandbox/posix_sandbox_check.py imports this
package from a bare WSL python3.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

_log = logging.getLogger(__name__)


class SandboxUnavailable(RuntimeError):
    """The platform sandbox cannot run this request; nothing was executed."""

    teardown_failed = False  # set when access granted before the refusal could not be fully revoked yet


class SandboxCancelled(SandboxUnavailable):
    """Stop arrived before the command started; nothing was executed."""

    def __init__(self):
        super().__init__("The command was stopped before it started.")


class SandboxPathNotGrantable(SandboxUnavailable):
    """Requested folders the sandbox cannot be given access to on this computer; nothing was executed."""

    def __init__(self, paths, reason=None):
        self.paths = [str(p) for p in paths]
        self.reason = reason
        super().__init__(
            reason or (
                "The sandbox cannot be given access to " + ", ".join(self.paths) + ". Windows does not let this "
                "account change permissions there, and sandboxed code cannot read it by default."
            )
        )


class SandboxRunError(RuntimeError):
    """The sandboxed process may already have run when the launcher failed.

    Deliberately not a SandboxUnavailable: callers must never treat it as "nothing
    was executed" and fall back to running the code again without a sandbox."""


class RawArg(str):
    """An argv element the Windows launcher puts on the command line exactly as given.

    Normal elements go through subprocess.list2cmdline, which writes an inner double
    quote as backslash-quote. cmd.exe does not understand that, so a command line meant
    for cmd /s /c must be passed verbatim. Other platforms treat it as a plain str."""


# The longest a single sandboxed run may last; the Windows run lock waits for this plus a margin.
MAX_RUN_SECONDS = 600


def clamp_run_timeout(timeout: int) -> int:
    return max(1, min(int(timeout), MAX_RUN_SECONDS))


@dataclass(frozen=True)
class SandboxRequest:
    argv: list[str]            # command to run (python/node + script)
    cwd: Path                  # run folder; always read/write
    env: dict[str, str]        # complete child environment (already filtered)
    runtime_paths: list[Path]  # read+execute: interpreter, stdlib, site-packages, SKILL_DIR, NODE_PATH root
    read_paths: list[Path]     # extra read-only paths the user approved for this run
    write_paths: list[Path]    # extra read-write paths the user approved for this run
    network: bool              # outbound network approved for this run
    timeout: int
    scratch_path: Path | None = None  # app-owned scratch folder; Windows grants it once instead of per run
    cancel: threading.Event | None = None      # set by Stop: kill the process tree, then clean up
    on_start: Callable[[int], None] | None = None  # called with the pid once the process is running
    setup_seconds: float | None = None         # budget for granting access (Windows); None = launcher default
    teardown_seconds: float | None = None      # budget for revoking access (Windows); None = launcher default


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool = False
    teardown_failed: bool = False  # access granted for the run could not be fully revoked yet


from .spawned import SandboxProcess, SpawnRequest  # noqa: E402  (re-exported)

_PROBE_LOCK = threading.Lock()
_PROBE: tuple[str, str | None] | None = None


def _launcher():
    """The launcher module for this OS, or None when there is none."""
    if sys.platform == "win32":
        from . import launcher_windows as module
    elif sys.platform == "darwin":
        from . import launcher_macos as module
    elif sys.platform.startswith("linux"):
        from . import launcher_linux as module
    else:
        return None
    return module


def _probe() -> tuple[str, str | None]:
    global _PROBE
    with _PROBE_LOCK:
        if _PROBE is None:
            try:
                module = _launcher()
                if module is None:
                    reason = f"No sandbox is available for platform {sys.platform}."
                else:
                    reason = module.probe()
            except Exception as exc:  # a broken probe must fail closed, never crash
                reason = f"The sandbox check failed ({type(exc).__name__})."
            _PROBE = ("enforced", None) if reason is None else ("unavailable", reason)
            if reason is not None:
                _log.warning("code sandbox unavailable: %s", reason)
        return _PROBE


def sandbox_level() -> str:
    """'enforced' or 'unavailable'. Probed once per process."""
    return _probe()[0]


def sandbox_unavailable_reason() -> str | None:
    return _probe()[1]


def launch_sandboxed(req: SandboxRequest) -> SandboxResult:
    if sandbox_level() != "enforced":
        raise SandboxUnavailable(sandbox_unavailable_reason() or "The sandbox is unavailable.")
    return _launcher().launch(req)


def spawn_sandboxed(req: SpawnRequest) -> SandboxProcess:
    """Start a long-lived contained process (an MCP server). The caller owns it and must close() it.

    Unlike launch_sandboxed this does not hold the sandbox run lock, so one-shot runs continue while it lives."""
    if sandbox_level() != "enforced":
        raise SandboxUnavailable(sandbox_unavailable_reason() or "The sandbox is unavailable.")
    return _launcher().spawn(req)


def remove_container(container: str) -> None:
    """Forget a server's sandbox identity: Windows revokes its ACEs and deletes its profile. Never raises."""
    try:
        module = _launcher()
        if module is not None and hasattr(module, "remove_container"):
            module.remove_container(container)
    except Exception as exc:
        _log.warning("sandbox: could not remove a server's container (%s)", type(exc).__name__)


def sweep_containers(live: Sequence[str]) -> int:
    """Remove the sandbox state of every server not in `live`: Windows ACEs and profiles, macOS process groups.
    Never raises. Returns the number of servers cleaned up."""
    try:
        module = _launcher()
        if module is not None and hasattr(module, "sweep_containers"):
            return module.sweep_containers(set(live))
    except Exception as exc:
        _log.warning("sandbox: server container sweep failed (%s)", type(exc).__name__)
    return 0


def ungrantable_paths(read_paths: Sequence[Path], write_paths: Sequence[Path]) -> list[Path]:
    """Requested paths the sandbox could never be given access to (Windows only; empty elsewhere)."""
    if sys.platform != "win32" or sandbox_level() != "enforced":
        return []
    from . import launcher_windows

    return launcher_windows.ungrantable_paths(list(read_paths), list(write_paths))


def sweep_stale_grants() -> int:
    """Remove sandbox ACEs a crashed run left behind (Windows only). Never raises."""
    if sys.platform != "win32":
        return 0
    try:
        from . import launcher_windows

        return launcher_windows.sweep_stale_grants()
    except Exception as exc:
        _log.warning("sandbox: stale grant sweep failed (%s)", type(exc).__name__)
        return 0


# ── Environment allow-list ────────────────────────────────────────────────────
# Everything not listed here (every token, API key, proxy credential) is dropped.
_WINDOWS_ENV = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    # The signed-in account's name. Nothing secret, and code that identifies the user (SSO helpers) needs it;
    # a redirected profile has no other way to learn it.
    "USERNAME",
)
_WINDOWS_RUN_DIR_ENV = ("TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "USERPROFILE")
_POSIX_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE")
# Node in an AppContainer fails with `EPERM lstat 'C:\'` unless symlinks are
# preserved (spike, 2026-10-05). NODE_OPTIONS reaches Node started by user code.
_NODE_OPTIONS_WINDOWS = "--preserve-symlinks --preserve-symlinks-main"
# Preloaded into Node on Windows (NODE_OPTIONS --require). The AppContainer cannot read the drive
# root, so Node's JS realpath fails with EPERM, and libuv hangs creating piped child stdio.
# node_shim.js routes realpath to the native implementation and fails piped spawns fast.
_NODE_SHIM = Path(__file__).with_name("node_shim.js")
_NODE_SHIM_RELPATH = (".gator", "node-shim.js")


_NODE_SHIM_REQUIRE = re.compile(r'--require="([^"]+)"')


def _node_options_windows(run_dir: Path) -> str:
    """Windows NODE_OPTIONS preloading the shim from a hidden run-dir subfolder (not listed as output)."""
    shim = run_dir.joinpath(*_NODE_SHIM_RELPATH)
    # Forward slashes: NODE_OPTIONS treats a backslash inside quotes as an escape.
    return f'{_NODE_OPTIONS_WINDOWS} --require="{shim.as_posix()}"'


def install_node_shim(env: Mapping[str, str]) -> None:
    """Write the shim to the path env's NODE_OPTIONS requires. The launcher calls this while holding its
    run lock, right before spawning, so sandboxed code from an earlier run cannot have altered it."""
    match = _NODE_SHIM_REQUIRE.search(env.get("NODE_OPTIONS", ""))
    if match is None:
        return
    shim = Path(match.group(1))
    parent = shim.parent
    if _is_link(parent) or (parent.exists() and not parent.is_dir()):
        _remove_planted(parent)
    parent.mkdir(parents=True, exist_ok=True)
    if _is_link(shim) or shim.exists():
        _remove_planted(shim)
    shim.write_text(_NODE_SHIM.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")


def _is_link(path: Path) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _remove_planted(path: Path) -> None:
    """Remove whatever sandboxed code left at path (file, read-only file, hard link, directory, or a link
    that would send our write outside the run folder) so the shim can always be rewritten."""
    if _is_link(path):
        try:
            os.unlink(path)
        except OSError:  # Windows removes a directory link or junction with rmdir
            os.rmdir(path)
    elif path.is_dir():
        shutil.rmtree(path, onexc=lambda func, p, _exc: (os.chmod(p, stat.S_IWRITE), func(p)))
    else:
        try:
            path.unlink()
        except PermissionError:  # Windows refuses to delete a read-only file
            if path.lstat().st_nlink > 1:  # chmod would change the shared inode of a file outside the run folder
                raise
            os.chmod(path, stat.S_IWRITE)
            path.unlink()


def build_env(parent: Mapping[str, str], run_dir: Path, node_path: str | None,
              platform: str | None = None, path_prepend: Sequence[str] = ()) -> dict[str, str]:
    """The sandboxed child's environment. path_prepend dirs go first on the CHILD's PATH only
    (enabled skills' bin/ shims); the app's own os.environ is never touched."""
    platform = platform or sys.platform
    if platform == "win32":
        upper = {k.upper(): v for k, v in parent.items()}
        env = {k: upper[k] for k in _WINDOWS_ENV if k in upper}
        for key in _WINDOWS_RUN_DIR_ENV:
            env[key] = str(run_dir)
        env["NODE_OPTIONS"] = _node_options_windows(run_dir)
    else:
        env = {k: parent[k] for k in _POSIX_ENV if k in parent}
        env["HOME"] = str(run_dir)
        env["TMPDIR"] = str(run_dir)
    if node_path:
        env["NODE_PATH"] = node_path
    extra = [str(d) for d in path_prepend if d]
    if extra:
        sep = ";" if platform == "win32" else ":"
        env["PATH"] = sep.join(extra + ([env["PATH"]] if env.get("PATH") else []))
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def telemetry_record(run_id: str, skill_id: str, level: str, network: bool,
                     extra_read: int, extra_write: int, approval: str | None) -> dict:
    """One metadata-only line per run for turn telemetry. Never paths, hosts, code or output."""
    return {
        "run_id": run_id,
        "skill_id": skill_id or "",
        "level": level,
        "network": bool(network),
        "extra_read": int(extra_read),
        "extra_write": int(extra_write),
        "approval": approval,
    }


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_process_group(argv: list[str], cwd: Path, env: dict[str, str], timeout: int,
                      cancel: threading.Event | None = None,
                      on_start: Callable[[int], None] | None = None) -> SandboxResult:
    """POSIX: run in a new session and kill the whole group on timeout or Stop."""
    proc = subprocess.Popen(
        argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    if on_start is not None:
        try:
            on_start(proc.pid)
        except Exception:
            _log.warning("sandbox: the run-start hook failed")
    timed_out = cancelled = False
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=max(0.0, min(0.2, deadline - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            cancelled = cancel is not None and cancel.is_set()
            timed_out = not cancelled and time.monotonic() >= deadline
            if not (cancelled or timed_out):
                continue
            _kill_group(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                for stream in (proc.stdout, proc.stderr):
                    stream.close()
                proc.wait()
                out, err = b"", b""
            break
    stopped = timed_out or cancelled
    return SandboxResult(
        returncode=-1 if stopped else proc.returncode,
        stdout=(out or b"").decode("utf-8", "replace"),
        stderr=(err or b"").decode("utf-8", "replace"),
        timed_out=timed_out,
        cancelled=cancelled,
    )
