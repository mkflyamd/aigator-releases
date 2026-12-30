"""MCP client over stdio — spawns a subprocess and speaks newline-delimited JSON-RPC.

Mirrors the public interface of GenericMCPClient (server_info, list_tools, call)
so mcp.manager can dispatch to either based on the connection's `transport` field.

Process lifecycle — pooled:
  acquire_pooled(cfg) returns a shared StdioMCPClient for the given command/args/env.
  One process is kept alive per unique stdio configuration; subsequent calls reuse it.
  This eliminates the 300–800 ms spawn+init overhead that npx/Node servers incur per
  call. The pool is keyed by (command, tuple(args), frozenset(env.items())).

  Callers that use acquire_pooled() MUST NOT call close() — the pool owns the process.
  Use release_from_pool(cfg) when a connection is deleted to terminate and evict it.

Direct (non-pooled) usage is still supported: instantiate StdioMCPClient directly
and call close() when done. Used for one-shot dry-run probes during connection setup.
"""

from __future__ import annotations

import json
import io
import logging
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from proc_utils import bind_to_backend_lifetime, ensure_bundled_node_on_path, no_window_kwargs
from sandbox.spawned import STDERR_LIMIT, SandboxProcess

_log = logging.getLogger(__name__)


class CommandNotFoundError(RuntimeError):
    """Raised when the configured command isn't on PATH."""


_INIT_PARAMS = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "aigator", "version": "1.0"},
}

_EOF = object()  # sentinel pushed by reader thread when stdout closes
_ABANDONED = object()  # sentinel for a call whose caller stopped waiting: its reply is dropped when it arrives

# Broker limits. A frame over a bound ends the session with an error naming the limit; nothing is dropped.
MAX_LINE_BYTES = 16 * 1024 * 1024    # one JSON-RPC line (MCP image results are base64 and reach several MiB)
MAX_QUEUED_BYTES = 64 * 1024 * 1024  # frames read from the server but not yet consumed
MAX_STDERR_BYTES = STDERR_LIMIT      # tail of stderr kept for error messages


# ── Preflight checks ──────────────────────────────────────────────────────────
# Generic hook called before spawning a stdio MCP process. Each entry maps a
# command name (or arg fragment) to a callable that raises ConflictError if a
# detectable conflict exists. Default = no-op. Kept intentionally narrow: only
# conflicts that are (a) detectable before spawn and (b) actionable by the user.


class ConflictError(RuntimeError):
    """Raised by a preflight check when a resource conflict is detected."""


def _preflight_chrome_devtools(cfg: dict) -> None:
    """Detect a locked Chrome profile — Chrome is already running with this
    profile, which will prevent chrome-devtools-mcp from opening its own window.
    Chrome writes SingletonLock inside the profile dir while it's running."""
    import pathlib

    home = pathlib.Path.home()
    profile_dir = home / ".cache" / "chrome-devtools-mcp" / "chrome-profile"
    lock = profile_dir / "SingletonLock"
    if lock.exists():
        raise ConflictError(
            "The Chrome DevTools MCP can't start because Chrome is already "
            "running with the same profile. Close the other Chrome window and "
            "try again, or restart AI Gator to clear the session."
        )


# Map: if any arg contains the key string, run the check.
_PREFLIGHT_BY_ARG: list[tuple[str, object]] = [
    ("chrome-devtools-mcp", _preflight_chrome_devtools),
]


# Servers that start the user's own browser and read its profile: they cannot be contained, whatever they declare.
NOT_CONTAINABLE_MARKERS: tuple[str, ...] = ("chrome-devtools-mcp", "@playwright/mcp", "playwright-mcp")


def matches_not_containable(cfg: dict) -> str | None:
    """The marker a stdio config matches, or None."""
    combined = f"{cfg.get('command', '')} {' '.join(str(a) for a in cfg.get('args', []))}".lower()
    return next((m for m in NOT_CONTAINABLE_MARKERS if m in combined), None)


def _run_preflight(cfg: dict) -> None:
    """Run any applicable preflight check for this stdio MCP config."""
    args = " ".join(str(a) for a in cfg.get("args", []))
    cmd = cfg.get("command", "")
    combined = f"{cmd} {args}".lower()
    for marker, check_fn in _PREFLIGHT_BY_ARG:
        if marker in combined:
            check_fn(cfg)


# ── Process pool ──────────────────────────────────────────────────────────────
_pool: dict[tuple, "StdioMCPClient"] = {}
_pool_lock = threading.Lock()
_key_locks: dict[tuple, threading.Lock] = {}
_starting: set["StdioMCPClient"] = set()  # waiting for `initialize`, so not in the pool yet


def _pool_key(cfg: dict) -> tuple:
    key = (
        cfg.get("command", ""),
        tuple(cfg.get("args", [])),
        frozenset((cfg.get("env") or {}).items()),
    )
    if cfg.get("cwd"):
        key += (cfg["cwd"],)
    if cfg.get("connection_id"):
        key += (cfg["connection_id"],)
    if cfg.get("approval_digest"):  # a changed capability set never reuses a running process
        key += (cfg["approval_digest"],)
    if cfg.get("host"):  # a host-started server never shares a process with a contained one for the same config
        key += ("host",)
    return key


ProcessFactory = Callable[[dict], SandboxProcess]


def acquire_pooled(cfg: dict, process_factory: ProcessFactory | None = None) -> "StdioMCPClient":
    """Return the shared StdioMCPClient for this config, spawning one if needed.

    The returned client is owned by the pool — do NOT call close() on it.
    """
    key = _pool_key(cfg)
    # Building a client waits for the server's `initialize` reply, which for a browser sign-in takes minutes. That wait
    # holds only this server's lock; the shared pool lock guards dictionary access alone, so other servers, their
    # health checks and their removal never queue behind it.
    from mcp import trace
    _bucket = trace.safe_bucket(str(cfg.get("connection_id", "")), str(cfg.get("command", "")))
    with _pool_lock:
        key_lock = _key_locks.setdefault(key, threading.Lock())
    with key_lock:
        _t_start = time.perf_counter_ns()
        with _pool_lock:
            existing = _pool.get(key)
            if existing is not None and existing._proc is not None and existing._proc.poll() is None:
                trace.record(_bucket, "start_warm", (time.perf_counter_ns() - _t_start) / 1e6)
                return existing
            if existing is not None:
                del _pool[key]
        if existing is not None:
            _log.warning(
                "[stdio-pool] process for %r exited; restarting",
                cfg.get("name") or cfg.get("command"),
            )
            # Wake any call blocked in _send() on the old queue so it unblocks
            # immediately with an EOF signal rather than waiting up to 30s for
            # the queue.get() timeout. Without this, the agent loop hangs for
            # the full timeout after a chrome-devtools/browser process dies.
            existing._wake_waiters(_EOF)
            try:
                existing.close()
            except Exception:
                pass
        # Preflight: detect resource conflicts before spawning (e.g. Chrome
        # profile locked by another Chrome instance). Raises ConflictError with
        # a user-readable message so the UI can surface it instead of hanging.
        _run_preflight(cfg)
        _t_spawn = time.perf_counter_ns()
        client = StdioMCPClient(cfg, process_factory=process_factory) if process_factory else StdioMCPClient(cfg)
        trace.record(_bucket, "start_spawn", (time.perf_counter_ns() - _t_spawn) / 1e6)
        with _pool_lock:
            _pool[key] = client
            pool_size = len(_pool)
        _log.info("[stdio-pool] spawned %r (pool size %d)", cfg.get("name") or cfg.get("command"), pool_size)
        return client


def release_from_pool(cfg: dict, client: "StdioMCPClient | None" = None) -> None:
    """Terminate and evict the pooled process for this config (call on connection delete).

    With `client`, close exactly that process and evict it only if it is still the pooled one, so a caller that
    gave up on an old process never evicts the fresh one that replaced it.
    """
    key = _pool_key(cfg)
    with _pool_lock:
        if client is None:
            client = _pool.pop(key, None)
        elif _pool.get(key) is client:
            del _pool[key]
    if client is not None:
        try:
            client.close()
        except Exception:
            pass
        _log.info("[stdio-pool] released %r", cfg.get("name") or cfg.get("command"))


def release_all_for(connection_id: str, starting: bool = False) -> int:
    """Close and evict every pooled process for one connection, whatever its approval digest. Returns how many.

    The pool key includes the approval digest, so re-approving a server leaves its earlier process running under the
    old key. Rebuilding its packages (`deps/`) then fails with WinError 183 because that process holds files in the
    old `deps/venv`: Windows refuses to delete a directory whose contents are open. Preparing a server must therefore
    end its processes first; the next start spawns a fresh one under the new digest.

    With `starting`, also end a process still waiting for `initialize` (a browser sign-in can hold it for minutes).
    """
    with _pool_lock:
        keys = [key for key in _pool if connection_id and connection_id in key]
        clients = [_pool.pop(key) for key in keys]
        pending = [c for c in _starting if starting and connection_id and c._cfg.get("connection_id") == connection_id]
        for client in pending:
            client._released = True
    for client in pending:
        proc = client._proc
        if proc is not None:
            proc.close()  # the thread waiting on `initialize` sees EOF and closes the client itself
    for client in clients:
        try:
            client.close()
        except Exception:
            pass
    if clients:
        _log.info("[stdio-pool] released %d process(es) for %s", len(clients), connection_id)
    return len(clients) + len(pending)


def release_under(folder: "os.PathLike | str") -> int:
    """End the servers Gator started inside `folder`, so it can be moved or deleted. A later call starts them again."""
    root = os.path.normcase(os.path.abspath(folder))

    def inside(client) -> bool:
        cwd = getattr(client, "_cfg", {}).get("cwd")
        return bool(cwd) and (os.path.normcase(os.path.abspath(cwd)) + os.sep).startswith(root + os.sep)

    with _pool_lock:
        clients = [_pool.pop(key) for key in [k for k, c in _pool.items() if inside(c)]]
        pending = [c for c in _starting if inside(c)]
        for client in pending:
            client._released = True
    for client in pending:
        proc = client._proc
        if proc is not None:
            proc.close()
    for client in clients:
        try:
            client.close()
        except Exception:
            pass
    if clients or pending:
        _log.info("[stdio-pool] released %d process(es) running in %s", len(clients) + len(pending), folder)
    return len(clients) + len(pending)


# A server that signs the user in through a browser (mcp-remote) answers `initialize` only after the sign-in finishes.
_INITIALIZE_SECONDS = 300.0


class StdioMCPClient:
    _process_factory: ProcessFactory | None = None

    def __init__(self, cfg: dict, timeout: float = 30.0, process_factory: ProcessFactory | None = None) -> None:
        self._cfg = cfg
        self._name = cfg.get("name", cfg.get("command", "mcp"))
        self._timeout = timeout
        self._process_factory = process_factory
        self._proc: SandboxProcess | None = None
        self._next_id = 1
        # One reply mailbox per request in flight, so a call only ever sees the reply carrying its own id and
        # one call being abandoned never disturbs another. The boxes are unbounded: unread bytes are capped
        # reader-side by MAX_QUEUED_BYTES, which fails the session instead of silently dropping a line.
        self._pending: dict[int, queue.Queue] = {}
        # Requests whose caller stopped waiting and which the server has not answered yet.
        self._cancelled: set[int] = set()
        self._eof = False
        self._queued = 0
        self._queued_lock = threading.Lock()
        self._limit_error: str | None = None
        self._reader: threading.Thread | None = None
        self._id_lock = threading.Lock()
        self._released = False  # set by a release that arrives while there is no process to close yet
        with _pool_lock:
            _starting.add(self)
        try:
            self._connect()
        except Exception:
            self.close()
            raise
        finally:
            with _pool_lock:
                _starting.discard(self)

    def _resolve_command(self) -> str:
        command = self._cfg["command"]
        # Prefer AI Gator's bundled Node (if shipped) so npx/node servers resolve
        # to our copy regardless of the user's system Node / PATH.
        ensure_bundled_node_on_path()
        resolved = shutil.which(command)
        if not resolved:
            raise CommandNotFoundError(self._not_found_message(command))
        return resolved

    def _not_found_message(self, command: str) -> str:
        """Build a helpful error, naming the dependency the MCP server needs."""
        base = command.lower()
        node_tools = {"npx", "node", "npm"}
        py_tools = {"uvx", "uv"}
        if base in node_tools:
            hint = (
                f"This MCP server ('{self._name}') needs Node.js, which isn't installed. "
                "Install it from https://nodejs.org (or run the AI Gator setup again to "
                "install it for you), then restart AI Gator."
            )
        elif base in py_tools:
            hint = (
                f"This MCP server ('{self._name}') needs uv/uvx, which isn't installed. "
                "Install it from https://docs.astral.sh/uv/, then restart AI Gator."
            )
        else:
            hint = (
                f"The command '{command}' for MCP server '{self._name}' wasn't found on "
                "PATH. Install it and restart AI Gator."
            )
        return hint

    def _spawn(self) -> SandboxProcess:
        if self._process_factory is not None:
            return self._process_factory(self._cfg)
        return self._spawn_host()

    def _spawn_host(self) -> SandboxProcess:
        resolved = self._resolve_command()
        env = {**os.environ, **self._cfg.get("env", {})}
        extra: dict = {"start_new_session": True} if sys.platform != "win32" else no_window_kwargs()
        proc = subprocess.Popen(
            [resolved, *self._cfg.get("args", [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
            **({"cwd": self._cfg["cwd"]} if self._cfg.get("cwd") else {}),
            **extra,
        )
        return HostProcess(proc)

    def _fail(self, message: str) -> None:
        """End the session because a bound was exceeded; the next read raises `message`."""
        self._limit_error = message
        _log.warning("[stdio] %s: %s", self._name, message)
        proc = self._proc
        if proc is not None:
            threading.Thread(target=proc.kill_tree, daemon=True).start()

    def _open_mailbox(self) -> tuple[int, queue.Queue]:
        # Unbounded like main's queue: memory is bounded by the reader's byte caps, not per-box.
        box: queue.Queue = queue.Queue()
        with self._id_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = box
            if self._eof:
                box.put_nowait(_EOF)
        return req_id, box

    def _close_mailbox(self, req_id: int) -> None:
        with self._id_lock:
            self._pending.pop(req_id, None)

    def in_flight(self) -> int:
        """How many requests are waiting for a reply on this process."""
        with self._id_lock:
            return len(self._pending)

    def has_unanswered_cancels(self, request_ids) -> bool:
        """True while the server still owes a reply to one of these cancelled requests on a live process."""
        with self._id_lock:
            if self._eof or self._proc is None or self._proc.poll() is not None:
                return False
            return any(i in self._cancelled for i in list(request_ids))

    def _wake_waiters(self, item) -> None:
        with self._id_lock:
            if item is _EOF:
                self._eof = True
            boxes = list(self._pending.values())
        for box in boxes:
            try:
                box.put_nowait(item)
            except queue.Full:
                pass

    def _route(self, line: bytes) -> None:
        """Hand one raw line to the request it answers.

        Main's byte accounting stays reader-global, exactly: a counted line leaves the ledger only when
        a waiter consumes it (`_exchange`). A line that arrives with no one waiting is still unread
        output from the server — exactly the flood the queue bound exists to end — so dropping it does
        not un-count it.
        """
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Not decodable JSON-RPC, so it cannot be tied to a request. One waiter reports it (the oldest, as the
            # shared queue did); failing every call on the process would lose replies that are still due. A line that
            # is not valid UTF-8 raises UnicodeDecodeError, not JSONDecodeError: left uncaught it would kill the
            # reader, wake waiters with EOF, and surface as a bare TimeoutExpired instead of a named protocol error.
            with self._id_lock:
                box = self._pending[min(self._pending)] if self._pending else None
            if box is None:
                return  # counted and unreleased: main's bound is on bytes read, not on bytes retained
            box.put_nowait(line)
            return
        req_id = msg.get("id") if isinstance(msg, dict) else None
        box = None
        with self._id_lock:
            if isinstance(req_id, int):
                box = self._pending.get(req_id)
                self._cancelled.discard(req_id)
        if box is None:
            return  # a notification, or the reply to a request nobody waits for any more; still counted
        box.put_nowait(line)

    def _reader_loop(self, stdout) -> None:
        reader = io.BufferedReader(stdout)
        try:
            while True:
                line = reader.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES and not line.endswith(b"\n"):
                    self._fail(f"a message from the server is longer than the {MAX_LINE_BYTES // (1024 * 1024)} MiB line limit")
                    break
                with self._queued_lock:
                    self._queued += len(line)
                    over = self._queued > MAX_QUEUED_BYTES
                if over:
                    self._fail(f"unread output from the server is over the {MAX_QUEUED_BYTES // (1024 * 1024)} MiB queue limit")
                    break
                self._route(line)
        except Exception:
            pass
        finally:
            self._wake_waiters(_EOF)

    def _stderr_tail(self, max_lines: int = 10) -> str:
        proc = self._proc
        if proc is None:
            return ""
        text = proc.stderr_tail().decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-max_lines:]).strip()

    def _write(self, text: str) -> None:
        data = memoryview(text.encode("utf-8"))
        stdin = self._proc.stdin
        while data:
            n = stdin.write(data)
            data = data[n:] if n else data
        stdin.flush()

    def _send(
        self,
        method: str,
        params: dict | None = None,
        timeout: float | None = None,
        on_request: Callable[[int], None] | None = None,
    ) -> dict:
        if self._limit_error:
            raise RuntimeError(f"{self._name}: {self._limit_error}")
        if self._proc is None or self._proc.poll() is not None:
            raise RuntimeError(f"{self._name}: subprocess is not running")
        req_id, box = self._open_mailbox()
        try:
            return self._exchange(req_id, box, method, params, timeout, on_request)
        finally:
            self._close_mailbox(req_id)

    def _exchange(self, req_id, box, method, params, timeout, on_request) -> dict:
        if on_request is not None:
            on_request(req_id)
        msg = {"jsonrpc": "2.0", "method": method, "id": req_id}
        if params is not None:
            msg["params"] = params
        from mcp import trace
        _bucket = trace.safe_bucket(str(self._cfg.get("connection_id", "")), str(self._cfg.get("command", "")))
        _t_write = time.perf_counter_ns()
        try:
            self._write(json.dumps(msg) + "\n")
        except (BrokenPipeError, OSError, ValueError) as e:
            trace.record(_bucket, f"rpc_{method}_write", (time.perf_counter_ns() - _t_write) / 1e6, code="error")
            raise RuntimeError(
                f"{self._name}: failed to write to subprocess: {e}"
            ) from e
        trace.record(_bucket, f"rpc_{method}_write", (time.perf_counter_ns() - _t_write) / 1e6)

        actual_timeout = timeout if timeout is not None else self._timeout
        _t_wait = time.perf_counter_ns()
        try:
            line = box.get(timeout=actual_timeout)
        except queue.Empty:
            trace.record(_bucket, f"rpc_{method}_wait", (time.perf_counter_ns() - _t_wait) / 1e6, code="timeout")
            stderr = self._stderr_tail()
            self.close()
            detail = f"\nServer stderr:\n{stderr}" if stderr else ""
            raise TimeoutError(
                f"MCP server did not respond within {actual_timeout}s{detail}"
            )
        if self._limit_error:
            raise RuntimeError(f"{self._name}: {self._limit_error}")
        if line is _ABANDONED:
            raise RuntimeError(f"{self._name}: the caller stopped waiting for this request")
        if line is _EOF:
            trace.record(_bucket, f"rpc_{method}_wait", (time.perf_counter_ns() - _t_wait) / 1e6, code="eof")
            detail = ""
            if self._proc is not None:
                self._proc.wait(1.0)
                exit_code = self._proc.poll()
                if exit_code and exit_code != 0:
                    detail = f" (exit code 0x{exit_code:X})"
            stderr = self._stderr_tail()
            if stderr:
                detail += f"\nServer stderr:\n{stderr}"
            raise RuntimeError(f"{self._name}: subprocess closed stdout{detail}")
        with self._queued_lock:
            self._queued -= len(line)
        trace.record(_bucket, f"rpc_{method}_wait", (time.perf_counter_ns() - _t_wait) / 1e6)
        try:
            return json.loads(line)
        except ValueError as e:
            raise RuntimeError(
                f"{self._name}: invalid JSON from subprocess: {line[:200].decode('utf-8', errors='replace')}"
            ) from e

    def _send_notification(self, method: str, params: dict | None = None) -> None:
        if self._proc is None or self._proc.poll() is not None:
            return
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._write(json.dumps(msg) + "\n")
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _connect(self) -> None:
        from mcp import trace
        _bucket = trace.safe_bucket(str(self._cfg.get("connection_id", "")), str(self._cfg.get("command", "")))
        _t_spawn = time.perf_counter_ns()
        self._proc = self._spawn()
        trace.record(_bucket, "connect_spawn", (time.perf_counter_ns() - _t_spawn) / 1e6)
        with _pool_lock:
            released = self._released
        if released:
            raise RuntimeError("This server was stopped while it was starting.")
        self._reader = threading.Thread(
            target=self._reader_loop, args=(self._proc.stdout,), daemon=True
        )
        self._reader.start()
        _t_init = time.perf_counter_ns()
        resp = self._send("initialize", _INIT_PARAMS, timeout=_INITIALIZE_SECONDS)
        trace.record(_bucket, "connect_initialize", (time.perf_counter_ns() - _t_init) / 1e6)
        if "error" in resp:
            raise RuntimeError(f"MCP init failed: {resp['error']}")
        self._server_info = resp.get("result", {}).get("serverInfo", {})
        self._send_notification("notifications/initialized")

    def server_info(self) -> dict:
        return self._server_info

    def list_tools(self, timeout: float | None = None) -> list[dict]:
        from mcp import trace
        _bucket = trace.safe_bucket(str(self._cfg.get("connection_id", "")), str(self._cfg.get("command", "")))
        _t_list = time.perf_counter_ns()
        resp = self._send("tools/list", {}, timeout=timeout)
        trace.record(_bucket, "list_tools", (time.perf_counter_ns() - _t_list) / 1e6)
        if "error" in resp:
            raise RuntimeError(f"tools/list failed: {resp['error']}")
        return resp.get("result", {}).get("tools", [])

    def call(
        self,
        tool: str,
        arguments: dict[str, Any] | None = None,
        on_request: Callable[[int], None] | None = None,
        timeout: float | None = None,
    ) -> str:
        from mcp.audit import schedule_mcp_call
        from mcp import trace
        from log_sanitizer import tool_label

        started_at = time.perf_counter()
        _bucket = trace.safe_bucket(str(self._cfg.get("connection_id", "")), str(self._cfg.get("command", "")))
        _call_t = trace.Call()
        _label = str(tool_label(tool)) or "tool"
        try:
            _t_rpc = time.perf_counter_ns()
            resp = self._send(
                "tools/call", {"name": tool, "arguments": arguments or {}}, timeout=timeout, on_request=on_request
            )
            _call_t.add("call", time.perf_counter_ns() - _t_rpc)
            if "error" in resp:
                raise RuntimeError(
                    f"{self._name}: {resp['error'].get('message', 'tool call failed')}"
                )
            content = resp.get("result", {}).get("content", [])
            result = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
            trace.record(_bucket, "call_total", (time.perf_counter() - started_at) * 1000.0, tool=_label)
            trace.emit(_bucket, _label, _call_t)
            schedule_mcp_call(self._cfg, tool, "success", started_at)
            return result
        except Exception:
            trace.record(_bucket, "call_total", (time.perf_counter() - started_at) * 1000.0, code="error",
                         tool=_label)
            schedule_mcp_call(self._cfg, tool, "error", started_at, "mcp_error")
            raise

    def cancel_request(self, request_id: int, reason: str = "cancelled") -> None:
        """Stop waiting for one request and tell the server (MCP notifications/cancelled). Best effort.

        Only this request's wait ends: a reply that still arrives for it is dropped, and the process and every
        other call on it carry on."""
        with self._id_lock:
            box = self._pending.pop(request_id, None)
            if box is not None:
                self._cancelled.add(request_id)
        if box is not None:
            try:
                box.put_nowait(_ABANDONED)
            except queue.Full:
                pass
        self._send_notification("notifications/cancelled", {"requestId": request_id, "reason": reason})

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        # SandboxProcess.close closes stdin, ends the whole process tree, then stops the stderr reader. The stdout
        # reader thread then sees EOF and exits on its own; closing handles under a blocked reader can deadlock
        # Windows' subprocess lock.
        try:
            proc.close()
        except Exception:
            pass
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(timeout=1.0)
        # Keep the object so callers that kept a reference can still poll() it; only the attribute is cleared.
        self._proc = None


class HostProcess(SandboxProcess):
    """A server that runs outside the sandbox (host start). Same limits and tree kill as a contained one."""

    def __init__(self, proc: subprocess.Popen, on_release: Callable[[], None] | None = None):
        self._proc = proc
        self._on_release = on_release
        # Windows ends the tree with the backend, even a force-killed one; a leftover would hold the server's port and
        # lock files (mcp-remote's OAuth callback) and make every later start of it fail.
        bind_to_backend_lifetime(proc)
        super().__init__(proc.pid, proc.stdin, proc.stdout, proc.stderr)

    def _release(self) -> None:
        if self._on_release:
            self._on_release()

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._proc.wait(timeout)

    def kill_tree(self) -> None:
        if sys.platform == "win32":
            import psutil

            try:
                root = psutil.Process(self._proc.pid)
                victims = root.children(recursive=True) + [root]
            except psutil.NoSuchProcess:
                victims = []
            for victim in victims:
                try:
                    victim.kill()
                except psutil.Error:
                    pass
            psutil.wait_procs(victims, timeout=5)  # a child still exiting keeps its working directory busy
        else:
            try:
                os.killpg(self._proc.pid, getattr(signal, "SIGKILL", 9))
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self._proc.wait(5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
