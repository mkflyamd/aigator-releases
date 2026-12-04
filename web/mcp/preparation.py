"""The preparation sandbox: fetch and install a server's Python packages without running them on the host.

Runs through `launch_sandboxed` with network on (per-host rules cannot be enforced), writes only to the server's
`deps/` folder and its own package cache, and receives the minimal environment (no tokens, no host variables).
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from mcp.containment import server_home
from sandbox import SandboxRequest, SandboxUnavailable, build_env, launch_sandboxed, run_profile_name

_log = logging.getLogger(__name__)

PREPARE_STEP_SECONDS = 540
_MAX_ERROR_CHARS = 600


def _create_container_temp(cache: Path) -> None:
    """Create the folder an AppContainer's GetTempPath resolves to, under the run dir. A no-op off Windows.

    TMP/TEMP point at the run dir (`sandbox.build_env`), and an AppContainer process resolves those to
    `<LOCALAPPDATA>\\Packages\\<profile>\\AC\\Temp`. uv writes there during an install and fails with "the system
    cannot find the path specified" when it is missing. Creating it under `cache` means the per-run write grant
    on `cache` already covers it."""
    profile = run_profile_name()
    if profile is None:
        return
    (cache / "Packages" / profile / "AC" / "Temp").mkdir(parents=True, exist_ok=True)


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
                   root: Path | None = None) -> PrepareResult:
    """Build `deps/venv` with `dependencies` installed, in the preparation sandbox. A uv-managed Python is downloaded
    into `deps/python`, so the container never needs the user's own interpreter folder."""
    uv = Path(uv)
    bad = next((d for d in (*dependencies, python or "") if _option_like(d)), None)
    if bad is not None:
        return PrepareResult(False, f"{bad!r} is not a package name or Python version.")
    deps, cache = deps_dir(connection_id, root), cache_dir(connection_id, root)
    shutil.rmtree(deps, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    deps.mkdir(parents=True)
    cache.mkdir(parents=True)
    _create_container_temp(cache)
    try:
        python_args = ["--python", python] if python else []
        ok, error = _run([str(uv), "venv", "--managed-python", *python_args, str(deps / "venv")], uv, deps, cache)
        if ok and dependencies:
            ok, error = _run([str(uv), "pip", "install", "--python", str(venv_python(deps)), *dependencies], uv, deps, cache)
    finally:
        shutil.rmtree(cache, ignore_errors=True)
    if not ok:
        _log.info("mcp: preparation for a server failed")
        shutil.rmtree(deps, ignore_errors=True)
        return PrepareResult(False, error)
    return PrepareResult(True, python=venv_python(deps))
