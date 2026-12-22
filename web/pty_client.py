"""Backend-side client for the PTY host (see pty_host.py).

RemotePty looks like the object spawn_pty returns (blocking read, write, resize,
isalive, close), so PtySession can mirror a session that actually lives in the
host process.
"""

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from pty_host import (
    PROTOCOL_VERSION,
    host_command,
    host_file,
    host_log_file,
    probe,
    probe_state,
)

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 5.0
_START_TIMEOUT = 15.0
# Spawning an agent can be slow on a cold start (Windows shell lookup).
CREATE_TIMEOUT = 30.0
_spawn_lock = threading.Lock()


class HostError(Exception):
    pass


def host_enabled() -> bool:
    """GATOR_PTY_HOST=0/1 forces it off/on. By default it is on in a source
    checkout and off in frozen (packaged) builds, which keep their PTYs in the
    backend as before: the host is launched as `python pty_host.py`, which a
    packaged exe cannot do, and its install, update and uninstall handling is not
    set up. Also off under pytest, so tests never leave a detached host behind."""
    forced = os.environ.get("GATOR_PTY_HOST")
    if forced in ("0", "1"):
        return forced == "1"
    return not getattr(sys, "frozen", False) and "PYTEST_CURRENT_TEST" not in os.environ


def instance_key() -> str:
    """Hosts are per backend instance so dev (:8003) and prod (:8000) never share."""
    explicit = os.environ.get("GATOR_PTY_HOST_KEY")
    if explicit:
        return explicit
    argv = sys.argv
    for i, arg in enumerate(argv):
        if arg == "--port" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--port="):
            return arg.split("=", 1)[1]
    return "8000"


def find_host(key: str) -> dict | None:
    """Connection info for a running host, or None. Never starts one."""
    if not host_file(key).exists():
        return None
    return probe(key)


def host_process_running(key: str) -> bool:
    """True if the host file names a process that is still running. With a host that
    did not answer, this tells a hung host from a stale file left by one that died."""
    try:
        pid = int(json.loads(host_file(key).read_text(encoding="utf-8"))["pid"])
        import psutil

        return psutil.pid_exists(pid)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def host_alive_but_unreachable(key: str) -> bool:
    """True when the host file names a running process that find_host could not reach
    (slow hello, other protocol version). Its terminals exist but cannot be listed.
    A missing or stale host file means there is no host holding anything."""
    try:
        pid = int(json.loads(host_file(key).read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return psutil.pid_exists(pid)


def _launch_host(key: str) -> None:
    """Run the short-lived --detach launcher. The host it starts is orphaned when
    the launcher exits, so killing the backend's process tree cannot reach it."""
    cmd = [*host_command(key)[:2], "--detach", "--key", key]
    kwargs: dict = dict(
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(Path(__file__).parent),
        timeout=_START_TIMEOUT + 5,
    )
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    subprocess.run(cmd, **kwargs)


def ensure_host(key: str) -> dict | None:
    """Connection info for this instance's host, starting it if needed. None means
    run PTYs in-process: the host could not start, or a host from another version
    of the app is still running and speaks a different protocol."""
    info = find_host(key)
    if info is not None:
        return info
    with _spawn_lock:
        info = find_host(key)
        if info is not None:
            return info
        if probe_state(key)[0] == "incompatible":
            logger.warning("PTY host for %s speaks another protocol; using in-process PTYs", key)
            return None
        try:
            _launch_host(key)
        except (OSError, subprocess.SubprocessError):
            logger.exception("could not start the PTY host")
            return None
        info = find_host(key)
        if info is not None:
            return info
    logger.error("PTY host did not come up; see %s", host_log_file(key))
    return None


def _connect(info: dict, timeout: float = _CONNECT_TIMEOUT):
    sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout)
    reader = None
    try:
        sock.settimeout(timeout)
        reader = sock.makefile("rb")
        _send(sock, {"op": "hello", "token": info["token"], "proto": PROTOCOL_VERSION})
        reply = _read(reader)
        if not reply.get("ok"):
            raise HostError(f"host refused connection: {reply.get('error')}")
        return sock, reader
    except BaseException:
        if reader is not None:
            reader.close()
        sock.close()
        raise


def _send(sock: socket.socket, obj: dict) -> None:
    sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))


def _read(reader) -> dict:
    line = reader.readline()
    if not line:
        raise HostError("host closed the connection")
    return json.loads(line)


def host_request(info: dict, msg: dict, timeout: float = _CONNECT_TIMEOUT) -> dict:
    """One request on a short-lived connection."""
    try:
        sock, reader = _connect(info, timeout)
    except OSError as exc:
        raise HostError(f"cannot reach PTY host: {exc}") from exc
    try:
        _send(sock, msg)
        return _read(reader)
    except (OSError, ValueError) as exc:
        raise HostError(f"PTY host request failed: {exc}") from exc
    finally:
        # makefile() keeps the fd open until the reader is closed too; a timed-out
        # create must actually hang up so the host sees the caller is gone.
        reader.close()
        sock.close()


class RemotePty:
    """A PTY that lives in the host. close() kills it there; detach() only drops
    this connection and leaves the process running."""

    def __init__(self, info: dict, session_id: str, offset: int = 0):
        self._info = info
        self._id = session_id
        self._wlock = threading.Lock()
        self._alive = True
        try:
            self._sock, self._reader = _connect(info)
            _send(self._sock, {"op": "attach", "id": session_id, "offset": offset})
            reply = _read(self._reader)
        except (OSError, ValueError) as exc:
            raise HostError(f"cannot attach to {session_id}: {exc}") from exc
        if not reply.get("ok"):
            self._sock.close()
            raise HostError(f"attach failed: {reply.get('error')}")
        self.start_offset = int(reply["start"])
        self.end_offset = int(reply.get("end", self.start_offset))
        self._sock.settimeout(None)
        self._size_listener = None

    def set_size_listener(self, listener) -> None:
        """listener(offset, cols, rows) is called, from read(), for each size the host reports."""
        self._size_listener = listener

    def wait_readable(self, timeout: float) -> bool:
        # The host sends sizes in-band with output, so a mirror never needs to poll.
        return True

    def read(self, n: int = 4096) -> str:
        while True:
            try:
                line = self._reader.readline()
            except (OSError, ValueError):
                line = b""
            if not line:
                self._alive = False
                raise EOFError
            msg = json.loads(line)
            kind = msg.get("t")
            if kind == "out":
                return msg["data"]
            if kind == "size":
                if self._size_listener:
                    self._size_listener(int(msg["off"]), int(msg["cols"]), int(msg["rows"]))
                continue
            if kind == "exit":
                self._alive = False
                raise EOFError

    def _write_msg(self, obj: dict) -> None:
        with self._wlock:
            _send(self._sock, obj)

    def write(self, data: str) -> None:
        self._write_msg({"op": "write", "data": data})

    def resize(self, cols: int, rows: int) -> None:
        self._write_msg({"op": "resize", "cols": cols, "rows": rows})

    def isalive(self) -> bool:
        return self._alive

    def detach(self) -> None:
        self._alive = False
        try:
            self._sock.shutdown(socket.SHUT_RDWR)  # wakes a reader blocked in read()
        except OSError:
            pass
        self._sock.close()

    def close(self) -> None:
        try:
            host_request(self._info, {"op": "close", "id": self._id})
        except HostError:
            logger.warning("could not close PTY session %s on the host", self._id)
        self.detach()
