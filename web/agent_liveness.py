"""Which OS processes currently hold a coding-agent session open.

Gator only knows about the terminals it spawned itself. A probe asks the agent's own
on-disk registry about every process on this machine, so a session resumed from another
window is seen too. Each live process is a dict:

    {"pid": int, "session_id": str, "name": str | None, "started_at": float, "source": str}

To support another agent, write ``def probe(session_id=None) -> list[dict]`` and add it
to ``PROBES``. Nothing else needs to change.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Callable

import psutil

logger = logging.getLogger(__name__)

_FILETIME_UNIX_EPOCH = 11644473600
_START_TOLERANCE_S = 2.0

Probe = Callable[..., list]


def _filetime_to_epoch(filetime: int) -> float:
    return filetime / 1e7 - _FILETIME_UNIX_EPOCH


def _domain_os(domain) -> str | None:
    """The OS part of a pidDomain ("win32:HOST" -> "win32", "linux:Ubuntu" -> "linux"), or None."""
    if not isinstance(domain, str):
        return None
    return domain.split(":", 1)[0] or None


def _native_domain_os() -> str:
    """The pidDomain OS of pids that belong to this machine (WSL's Linux pids are not Windows pids)."""
    if sys.platform == "win32":
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform


def _is_native_domain(domain) -> bool:
    """A missing domain is an older entry; a present one must belong to this OS or its pid means nothing here."""
    return domain is None or _domain_os(domain) == _native_domain_os()


def _same_process(entry: dict) -> bool:
    """True if the pid is alive and is the process that wrote the entry, not a reused pid.

    procStart uses a platform-specific clock: a Windows FILETIME (100ns ticks since 1601) only for a
    win32 domain. Linux writes jiffies since boot and macOS a wall-clock time, so neither can be
    compared to create_time(); those entries are checked by their recorded startedAt instead.
    """
    try:
        created = psutil.Process(int(entry["pid"])).create_time()
    except (psutil.Error, KeyError, TypeError, ValueError):
        return False
    proc_start = entry.get("procStart")
    if proc_start is not None and _domain_os(entry.get("pidDomain")) == "win32":
        try:
            return abs(created - _filetime_to_epoch(int(proc_start))) <= _START_TOLERANCE_S
        except (TypeError, ValueError):
            return False
    started_ms = entry.get("startedAt")
    if isinstance(started_ms, (int, float)):
        return created <= started_ms / 1000 + _START_TOLERANCE_S
    return False


def _claude_probe(session_id: str | None = None) -> list[dict]:
    root = Path.home() / ".claude" / "sessions"
    try:
        files = sorted(root.glob("*.json"))
    except OSError:
        return []
    found = []
    for path in files:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or not entry.get("sessionId") or "pid" not in entry:
            continue
        if session_id is not None and entry["sessionId"] != session_id:
            continue
        if not _is_native_domain(entry.get("pidDomain")):
            continue
        if not _same_process(entry):
            continue
        started = entry.get("startedAt")
        found.append({
            "pid": int(entry["pid"]),
            "session_id": entry["sessionId"],
            "name": entry.get("name") or None,
            "started_at": started / 1000 if isinstance(started, (int, float)) else 0.0,
            "source": "claude-registry",
        })
    return found


def _no_registry(session_id: str | None = None) -> list[dict]:
    return []


PROBES: dict[str, Probe] = {
    "claude": _claude_probe,
    "codex": _no_registry,
    "crush": _no_registry,
}


def owning_pty(pid: int, pty_pids: dict[int, str]) -> str | None:
    """The Gator PTY whose child process is pid or one of its ancestors, else None."""
    if not pty_pids:
        return None
    try:
        proc = psutil.Process(pid)
        chain = [proc, *proc.parents()]
    except psutil.Error:
        return None
    for p in chain:
        owner = pty_pids.get(p.pid)
        if owner:
            return owner
    return None


def live_processes(agent: str, session_id: str | None = None) -> list[dict]:
    probe = PROBES.get(agent)
    if probe is None:
        return []
    try:
        return probe(session_id)
    except Exception:
        logger.exception("live-session probe failed for %s", agent)
        return []
