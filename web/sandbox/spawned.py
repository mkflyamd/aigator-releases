"""Long-lived sandboxed child: the part of spawn_sandboxed that is the same on every OS.

Standard library only (tests/code_sandbox/posix_sandbox_check.py imports this package from a bare WSL python3).
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_log = logging.getLogger(__name__)

STDERR_LIMIT = 64 * 1024
_STDERR_CHUNK = 4096
_SIGKILL = getattr(signal, "SIGKILL", 9)


@dataclass(frozen=True)
class SpawnRequest:
    argv: list[str]
    cwd: Path                  # the server's state folder; always read/write
    env: dict[str, str]        # complete child environment (already filtered)
    runtime_paths: list[Path]  # read+execute: interpreter, stdlib, server/, deps/
    read_paths: list[Path]     # extra read-only paths the user approved
    write_paths: list[Path]    # read-write paths: state/ and anything the user approved
    network: bool
    container: str             # stable id of the server (the connection id); one container per id


class StderrRing:
    """The last `limit` bytes the child wrote to stderr. Never forwarded anywhere on its own."""

    def __init__(self, limit: int = STDERR_LIMIT):
        self._limit = limit
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.dropped = 0

    def add(self, data: bytes) -> None:
        with self._lock:
            self._buf += data
            extra = len(self._buf) - self._limit
            if extra > 0:
                del self._buf[:extra]
                self.dropped += extra

    def value(self) -> bytes:
        with self._lock:
            return bytes(self._buf)


class SandboxProcess:
    """A contained child that outlives the call that created it.

    The owner reads `stdout` and writes `stdin` (both binary and unbuffered) and decides the lifetime:
    `close()` ends the whole process tree. Subclasses supply `poll`, `wait`, `kill_tree` and `_release`.
    """

    def __init__(self, pid: int, stdin, stdout, stderr):
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self._stderr = stderr
        self._ring = StderrRing()
        self._closed = False
        self._close_lock = threading.Lock()
        self._pump = threading.Thread(target=self._drain_stderr, name=f"sandbox-stderr-{pid}", daemon=True)
        self._pump.start()

    def _drain_stderr(self) -> None:
        try:
            while True:
                data = self._stderr.read(_STDERR_CHUNK)
                if not data or not isinstance(data, (bytes, bytearray)):
                    return
                self._ring.add(data)
        except Exception:  # a closed or broken pipe ends the pump; it must never raise into the host
            return

    def stderr_tail(self) -> bytes:
        return self._ring.value()

    def poll(self) -> int | None:
        raise NotImplementedError

    def wait(self, timeout: float | None = None) -> int:
        raise NotImplementedError

    def kill_tree(self) -> None:
        raise NotImplementedError

    def kill(self) -> None:
        self.kill_tree()

    def _release(self) -> None:
        """Free OS handles. Called once, after the tree is dead."""

    def close(self) -> None:
        """Close stdin, end the whole tree, stop the stderr reader. Safe to call twice and from any thread."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        # The tree is ended before stdin closes: a server that exits on EOF would otherwise leave its children
        # behind as orphans that can no longer be found from the root.
        try:
            self.kill_tree()
        except Exception as exc:
            _log.warning("sandbox: could not end a server's process tree (%s)", type(exc).__name__)
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass
        self._pump.join(5)
        # Off-thread: closing a pipe another thread is blocked reading can wait on that read.
        threading.Thread(target=self._close_streams, daemon=True).start()
        self._release()

    def _close_streams(self) -> None:
        for stream in (self.stdout, self._stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class PosixProcess(SandboxProcess):
    """A Popen in its own session; the whole group is ended with killpg."""

    def __init__(self, proc: subprocess.Popen, on_release: Callable[[], None] | None = None):
        self._proc = proc
        self._on_release = on_release
        super().__init__(proc.pid, proc.stdin, proc.stdout, proc.stderr)

    def _release(self) -> None:
        if self._on_release:
            self._on_release()

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._proc.wait(timeout)

    def kill_tree(self) -> None:
        try:
            os.killpg(self._proc.pid, _SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()


def popen_group(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.Popen:
    """Start argv with pipes for all three streams, unbuffered, in a new session (its own process group)."""
    return subprocess.Popen(
        argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, start_new_session=True,
    )


# ── macOS: process groups recorded so a crashed backend's servers can be ended at the next start ──────────

def _ps_start_time(pid: int) -> str | None:
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return text or None


class ProcessRecords:
    """`~/.gator/sandbox/mcp-procs.json`: container -> {pgid, started, owner, owner_started}. Written before the
    server is used. `owner` is the backend that started it, so a second live backend's servers are left alone."""

    def __init__(self, path: Path, start_time: Callable[[int], str | None] = _ps_start_time,
                 killpg: Callable[[int, int], None] | None = None, own_pid: int | None = None):
        self._path = Path(path)
        self._start_time = start_time
        self._killpg = killpg or (lambda pgid, sig: os.killpg(pgid, sig))
        self._own_pid = os.getpid() if own_pid is None else own_pid
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self._path)

    def record(self, container: str, pgid: int) -> None:
        started = self._start_time(pgid)
        if started is None:
            return
        with self._lock:
            data = self._load()
            data[container] = {"pgid": pgid, "started": started, "owner": self._own_pid,
                               "owner_started": self._start_time(self._own_pid)}
            self._save(data)

    def forget(self, container: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(container, None) is not None:
                self._save(data)

    def reclaim(self, container: str) -> bool:
        """Before a new start of `container`: end its recorded group when this backend or a dead one started it. A
        leftover keeps the server's port and lock files, so the new start would fail. Another live backend's server
        and a reused pid are left alone."""
        with self._lock:
            data = self._load()
            rec = data.get(container)
            if rec is None:
                return False
            try:
                pgid, started = int(rec["pgid"]), rec["started"]
                owner, owner_started = int(rec["owner"]), rec["owner_started"]
            except (KeyError, TypeError, ValueError):
                del data[container]
                self._save(data)
                return False
            if owner != self._own_pid and owner_started is not None and self._start_time(owner) == owner_started:
                return False
            del data[container]
            self._save(data)
            if self._start_time(pgid) != started:
                return False
            try:
                self._killpg(pgid, _SIGKILL)
            except (ProcessLookupError, PermissionError):
                return False
            return True

    def sweep(self, running: set[str]) -> int:
        """End the recorded group of every server whose owner backend is gone (or is this backend and the server
        is not in `running`), when the group's leader is still the process that was recorded. A reused pid (the
        start time differs) is dropped, not killed."""
        killed = 0
        with self._lock:
            data = self._load()
            for container in list(data):
                rec = data[container]
                try:
                    pgid, started = int(rec["pgid"]), rec["started"]
                    owner, owner_started = int(rec["owner"]), rec["owner_started"]
                except (KeyError, TypeError, ValueError):
                    del data[container]
                    continue
                alive = owner_started is not None and self._start_time(owner) == owner_started
                if alive and (owner != self._own_pid or container in running):
                    continue  # its backend is alive (another one, or this one and the server is running)
                del data[container]
                if self._start_time(pgid) != started:
                    continue
                try:
                    self._killpg(pgid, _SIGKILL)
                    killed += 1
                except (ProcessLookupError, PermissionError):
                    pass
            self._save(data)
        return killed
