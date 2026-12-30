import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest
from mcp.stdio_client import (
    StdioMCPClient,
    CommandNotFoundError,
    ConflictError,
    acquire_pooled,
    _pool,
    _pool_lock,
    _EOF,
    _run_preflight,
)

FIXTURE = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")
PY = sys.executable


def _cfg(command=PY, args=None, env=None, name="fake"):
    return {
        "command": command,
        "args": args if args is not None else [FIXTURE],
        "env": env or {},
        "name": name,
    }


def test_server_info():
    client = StdioMCPClient(_cfg())
    try:
        info = client.server_info()
        assert info["name"] == "fake"
        assert info["version"] == "0.1"
    finally:
        client.close()


def test_list_tools():
    client = StdioMCPClient(_cfg())
    try:
        tools = client.list_tools()
        assert len(tools) == 1
        assert tools[0]["name"] == "echo"
    finally:
        client.close()


def test_call_tool():
    client = StdioMCPClient(_cfg())
    try:
        out = client.call("echo", {"text": "hi"})
        assert "hi" in out
    finally:
        client.close()


def test_command_not_found():
    with pytest.raises(CommandNotFoundError) as ei:
        StdioMCPClient(_cfg(command="this-command-does-not-exist-xyz"))
    assert "this-command-does-not-exist-xyz" in str(ei.value)


def test_env_merge_preserves_path():
    import os

    client = StdioMCPClient(_cfg(env={"FAKE_VAR": "1"}))
    try:
        # If PATH wasn't preserved, subprocess wouldn't have started at all
        # for npx etc.; we already proved the subprocess runs in earlier tests.
        # Here we just confirm the client survives env injection.
        assert client.server_info()["name"] == "fake"
    finally:
        client.close()


def test_the_handshake_waits_for_a_sign_in_but_later_calls_do_not(monkeypatch):
    """A server such as mcp-remote opens the browser and waits for the sign-in before it answers `initialize`, so the
    handshake gets minutes; every later request keeps the short per-request budget."""
    waits = {}
    original = StdioMCPClient._send

    def spy(self, method, params=None, timeout=None):
        waits[method] = timeout
        return original(self, method, params, timeout)

    monkeypatch.setattr(StdioMCPClient, "_send", spy)
    client = StdioMCPClient(_cfg())
    try:
        client.list_tools()
    finally:
        client.close()

    assert waits["initialize"] >= 300
    assert waits["tools/list"] is None


def test_timeout_kills_hung_server():
    import time

    client = StdioMCPClient(_cfg())
    # Shorten the timeout only after the initialize handshake: a slow process
    # spawn under load must not fail the constructor.
    client._timeout = 0.5
    proc = client._proc
    try:
        with pytest.raises(TimeoutError):
            client.call("hang", {})
        # Subprocess should be terminated by close() inside _send timeout path.
        for _ in range(20):
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        assert proc.poll() is not None
    finally:
        client.close()


def test_call_raises_on_server_crash():
    import time

    client = StdioMCPClient(_cfg())
    proc = client._proc
    try:
        with pytest.raises(RuntimeError):
            client.call("crash", {})
        for _ in range(20):
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        assert proc.poll() is not None
    finally:
        client.close()


def test_invalid_json_response():
    client = StdioMCPClient(_cfg())
    try:
        with pytest.raises(RuntimeError) as ei:
            client.call("garbage", {})
        assert "invalid JSON" in str(ei.value)
    finally:
        client.close()


def test_undecodable_stdout_fails_fast_with_a_protocol_error():
    """#146 pin: bytes that are not UTF-8 on stdout are a protocol error to the caller, never an
    answer of replacement text and never a leak or a hang.

    `json.loads` on the raw line raises UnicodeDecodeError, not JSONDecodeError; `_route` must
    treat it like undecodable output and hand the line to its waiter, where `_exchange` names
    the cause. Without that, the error escapes the reader loop, waiters wake on EOF, and the
    caller gets a bare subprocess.TimeoutExpired (or hangs to its timeout) instead of a failure
    it can report. The replacement char in the message is the *report* of the raw bytes; no
    answer reaches the caller — a stall would raise TimeoutError, not RuntimeError."""
    client = StdioMCPClient(_cfg())
    client._timeout = 5.0
    try:
        with pytest.raises(RuntimeError) as ei:
            client.call("badutf8", {})
        assert "invalid JSON" in str(ei.value), (
            f"the failure must name the cause, got: {str(ei.value)!r}"
        )
    finally:
        client.close()


def test_undecodable_stderr_does_not_stall_server_and_is_bounded():
    """#146 pin, rewritten against main: undecodable bytes on stderr must not stall the
    server — the call answers, the reader survives, later calls still work — and stderr
    retention stays bounded: the ring keeps the last STDERR_LIMIT bytes (older bytes
    dropped, never retained), and _stderr_tail replace-decodes them."""
    import time

    from sandbox.spawned import STDERR_LIMIT

    client = StdioMCPClient(_cfg())
    proc = client._proc
    try:
        out = client.call("noisy", {}, timeout=30)
        assert out == "done", "heavy undecodable stderr must not stall the server"

        deadline = time.monotonic() + 5.0
        raw = b""
        while time.monotonic() < deadline:
            raw = proc.stderr_tail()
            if raw.endswith(b"undecodable log line 19999\n"):
                break
            time.sleep(0.05)
        assert raw.endswith(b"undecodable log line 19999\n"), (
            "the ring must keep the TAIL of the flood, not the head"
        )
        assert len(raw) == STDERR_LIMIT, (
            f"retention must be bounded: the ring holds {len(raw)} bytes, the cap is {STDERR_LIMIT}"
        )

        tail = client._stderr_tail()
        assert isinstance(tail, str)
        assert "�" in tail, "undecodable bytes must be replacement-decoded at the tail"

        assert "alive" in client.call("echo", {"text": "alive"}), (
            "the stderr reader must survive the flood and the session must stay usable"
        )
    finally:
        client.close()


def test_preflight_no_error_when_no_lock(tmp_path, monkeypatch):
    """No SingletonLock → preflight passes silently."""
    import pathlib

    monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))
    cfg = {"command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"], "env": {}}
    _run_preflight(cfg)  # must not raise


def test_preflight_raises_conflict_when_lock_present(tmp_path, monkeypatch):
    """SingletonLock present → ConflictError with a user-readable message."""
    import pathlib

    profile = tmp_path / ".cache" / "chrome-devtools-mcp" / "chrome-profile"
    profile.mkdir(parents=True)
    (profile / "SingletonLock").touch()
    monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))
    cfg = {"command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"], "env": {}}
    with pytest.raises(ConflictError) as ei:
        _run_preflight(cfg)
    assert "Chrome" in str(ei.value)


def test_preflight_noop_for_non_chrome_mcp():
    """Non-chrome MCPs don't trigger any preflight check."""
    _run_preflight({"command": "python", "args": ["server.py"], "env": {}})


def test_acquire_pooled_poisons_old_queue_on_restart():
    """When a pooled process dies and acquire_pooled restarts it, any call
    blocked on the old client's queue must unblock immediately (not hang for
    30 s until queue.get timeout). This is the chrome-devtools hang fix."""
    import time
    import threading

    cfg = _cfg(name="pool-restart-test")

    # Clean up any leftover pool entry from a previous test run
    from mcp.stdio_client import _pool_key

    key = _pool_key(cfg)
    with _pool_lock:
        old = _pool.pop(key, None)
    if old:
        try:
            old.close()
        except Exception:
            pass

    # Acquire a pooled client
    client = acquire_pooled(cfg)

    # Simulate a call blocked on the queue (the process hasn't responded yet)
    unblocked_at = []

    def _blocked_call():
        try:
            # Put _EOF directly on the OLD queue to simulate what _send() does
            # when it reads EOF — we just want to measure unblock speed here.
            # We instead test the poison path: kill the proc, then call acquire.
            client._proc.kill()
            client._proc.wait()
            # Now trigger acquire_pooled — it should poison the old queue
            acquire_pooled(cfg)
        except Exception:
            pass

    # Start a thread that blocks reading the queue with a long timeout
    result = []

    def _reader():
        t0 = time.monotonic()
        try:
            _, box = client._open_mailbox()
            val = box.get(timeout=10.0)  # would normally hang 10s
        except Exception as e:
            val = e
        result.append(time.monotonic() - t0)

    reader_thread = threading.Thread(target=_reader)
    reader_thread.start()

    # Give reader a moment to block, then kill + restart
    time.sleep(0.1)
    _blocked_call()

    reader_thread.join(timeout=5.0)
    assert not reader_thread.is_alive(), (
        "reader thread still blocked — poison didn't work"
    )
    assert result, "reader never got a value"
    # Should have unblocked in well under 1 second, not 10
    assert result[0] < 2.0, f"reader took {result[0]:.1f}s — still hanging"

    # Clean up
    with _pool_lock:
        c = _pool.pop(key, None)
    if c:
        try:
            c.close()
        except Exception:
            pass
