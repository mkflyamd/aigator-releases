"""The preparation sandbox: fetch and install a server's Python packages without running them on the host.

Runs through `launch_sandboxed` with network on (per-host rules cannot be enforced), writes only to the server's
`deps/` folder and its own package cache, and receives the minimal environment (no tokens, no host variables).
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from mcp.containment import server_home
from proc_utils import no_window_kwargs
from sandbox import SandboxRequest, SandboxUnavailable, build_env, launch_sandboxed

_log = logging.getLogger(__name__)

PREPARE_STEP_SECONDS = 540
HOST_RUNNABLE_MARKER = ".host-runnable"
RELABEL_SECONDS = 300
_MAX_ERROR_CHARS = 600


@dataclass(frozen=True)
class PrepareResult:
    ok: bool
    error: str = ""
    python: Path | None = None  # the venv interpreter a prepared server runs with


def deps_dir(connection_id: str, root: Path | None = None) -> Path:
    return server_home(connection_id, root) / "deps"


def cache_dir(connection_id: str, root: Path | None = None) -> Path:
    return server_home(connection_id, root) / "prep-cache"


def venv_python(deps: Path) -> Path:
    return deps / "venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _option_like(value: str) -> bool:
    return value.strip().startswith("-")


def _prepare_env(deps: Path, cache: Path) -> dict[str, str]:
    env = build_env(os.environ, cache, None)
    env.update({
        "UV_CACHE_DIR": str(cache),
        "UV_PYTHON_INSTALL_DIR": str(deps / "python"),
        "UV_LINK_MODE": "copy",
        "UV_NO_CONFIG": "1",
        "UV_NO_PROGRESS": "1",
        # Trust the OS certificate store instead of uv's bundled roots. Behind enterprise TLS inspection the issuing
        # root lives only in the platform store, so without this every download from an MCP server's package index
        # fails with UnknownIssuer and the server can never be prepared.
        "UV_NATIVE_TLS": "1",
    })
    return env


CANCELLED_MSG = "Preparation was cancelled."


def cancelled(progress: dict | None) -> bool:
    """The user cancelled the background job this build reports to. A running step is not interrupted (the sandbox
    launch has no cancel), so the build checks between steps and never keeps what it built after a cancel."""
    return bool(progress and progress.get("cancelled"))


def _run(argv: list[str], uv: Path, deps: Path, cache: Path) -> tuple[bool, str]:
    try:
        result = launch_sandboxed(SandboxRequest(
            argv=argv, cwd=cache, env=_prepare_env(deps, cache),
            runtime_paths=[uv.parent], read_paths=[], write_paths=[deps], network=True,
            timeout=PREPARE_STEP_SECONDS,
        ))
    except SandboxUnavailable as exc:
        return False, str(exc)
    if result.timed_out:
        return False, "Preparing the server's packages took too long."
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "").strip()[-_MAX_ERROR_CHARS:] or "Preparing the server's packages failed."
    return True, ""


def prepare_python(connection_id: str, dependencies: Sequence[str], python: str, uv: Path,
                   root: Path | None = None, progress: dict | None = None) -> PrepareResult:
    """Build `deps/venv` with `dependencies` installed, in the preparation sandbox. A uv-managed Python is downloaded
    into `deps/python`, so the container never needs the user's own interpreter folder.

    `progress` (optional) is a shared dict that the background job reads; keys updated:
    - ``phase``: ``"venv"``, then ``"install"``
    A ``cancelled`` key set by the job is honoured between steps: nothing further runs and what was built is deleted."""
    # The build is the cold-E2E's first and heaviest leg (uv downloads a managed
    # Python + installs packages in the prep sandbox), so per-step and build-total
    # latencies land in /api/perf under mcp.<bucket>.prepare_*. Bucket is derived
    # the same way the rest of the MCP tracing does it, so Snowflake/Linear/Google
    # group under the same names as their connect and call legs.
    from mcp import trace
    bucket = trace.safe_bucket(connection_id, "")
    _call = trace.Call()
    uv = Path(uv)
    bad = next((d for d in (*dependencies, python or "") if _option_like(d)), None)
    if bad is not None:
        return PrepareResult(False, f"{bad!r} is not a package name or Python version.")
    deps, cache = deps_dir(connection_id, root), cache_dir(connection_id, root)
    (deps.parent / HOST_RUNNABLE_MARKER).unlink(missing_ok=True)
    shutil.rmtree(deps, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    try:
        deps.mkdir(parents=True)
        cache.mkdir(parents=True)
    except FileExistsError:
        # A process from an earlier start still holds a file in deps/venv, so Windows refused part of the delete. The
        # caller ends the server's processes before preparing; if one is left it is reported as the reason rather
        # than crashing with a raw WinError.
        return PrepareResult(False, "The server's previous process is still running, so its packages cannot be "
                                    "replaced. Stop it and prepare again.")
    try:
        python_args = ["--python", python] if python else []
        if progress is not None:
            progress["phase"] = "venv"
        with trace.span(bucket, "prepare_venv") as _el:
            ok, error = _run([str(uv), "venv", "--managed-python", *python_args, str(deps / "venv")], uv, deps, cache)
        _call.add("venv", _el())
        if ok and cancelled(progress):
            ok, error = False, CANCELLED_MSG
        if ok and dependencies:
            if progress is not None:
                progress["phase"] = "install"
            with trace.span(bucket, "prepare_install") as _el:
                ok, error = _run([str(uv), "pip", "install", "--python", str(venv_python(deps)), *dependencies], uv, deps, cache)
            _call.add("install", _el())
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    trace.record(bucket, "prepare_total", _call.total_ms(), ok=ok, code="ok" if ok else "error")
    trace.emit(bucket, "prepare", _call)
    if not ok:
        _log.info("mcp: preparation for a server failed")
        shutil.rmtree(deps, ignore_errors=True)
        return PrepareResult(False, error)
    return PrepareResult(True, python=venv_python(deps))


def make_host_runnable(deps: Path) -> None:
    """Reset the integrity label of a prepared `deps/` folder before the first start outside the sandbox.

    Everything the preparation sandbox creates carries its Low integrity label, and the host's own process cannot run
    an interpreter from such files ("No pyvenv.cfg file", a missing-DLL exit). A sandboxed start does not need this,
    so it is done here, once per preparation, rather than on every prepare. The marker sits beside `deps/`, not in it:
    `deps/` is fingerprinted at every start, and a file added there would read as a modified server."""
    if sys.platform != "win32":
        return
    marker = deps.parent / HOST_RUNNABLE_MARKER
    if marker.exists():
        return
    icacls = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
    prefix = "Could not make the prepared packages runnable on this computer"
    try:
        result = subprocess.run([icacls, str(deps), "/setintegritylevel", "M", "/T", "/Q"],
                                capture_output=True, text=True, errors="replace", timeout=RELABEL_SECONDS,
                                **no_window_kwargs())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{prefix}: icacls took too long.") from None
    if result.returncode != 0:
        # icacls reports its errors on stdout; a large unsigned exit (0xC0000142) means it never started at all.
        code = result.returncode & 0xFFFFFFFF
        output = ((result.stdout or "") + (result.stderr or "")).strip()[-300:]
        raise RuntimeError(f"{prefix} (icacls exit {f'0x{code:X}' if code > 0xFFFF else code}): {output or 'no output'}")
    marker.write_text("")
