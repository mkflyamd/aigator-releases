"""Replacing the local Google Workspace server must wait for the old one to exit and release its port."""
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from routes import mcp_routes  # noqa: E402

# Like uvicorn, set SO_REUSEADDR so probe connections to the old listener (TIME_WAIT) cannot block the rebind. Not on Windows, where it would allow binding over a live listener.
LISTENER = (
    "import os,socket,sys,time\n"
    "s=socket.socket()\n"
    "if os.name!='nt':s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\n"
    "s.bind(('127.0.0.1',int(sys.argv[1])));s.listen(5)\n"
    "while True:\n"
    "    c,_=s.accept();c.close()\n"
)
PARENT_OF_LISTENER = (
    "import subprocess,sys,time\n"
    "subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]])\n"
    "time.sleep(120)\n"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _blocker() -> socket.socket:
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)

    def accept_forever():
        while True:
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                return

    threading.Thread(target=accept_forever, daemon=True).start()
    return srv


def _wait_open(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if mcp_routes._port_open("127.0.0.1", port, timeout=0.3):
            return
        time.sleep(0.1)
    raise AssertionError(f"nothing listening on {port}")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    spawned = []
    real_popen = subprocess.Popen

    def tracking_popen(*a, **kw):
        p = real_popen(*a, **kw)
        spawned.append(p)
        return p

    monkeypatch.setattr(mcp_routes.subprocess, "Popen", tracking_popen)
    mcp_routes._spawned_pids.clear()
    yield spawned
    mcp_routes._spawned_pids.clear()
    for p in spawned:
        try:
            mcp_routes._kill_process_tree(p.pid, timeout=2)
        except Exception:
            pass


def _fast_waits(monkeypatch):
    real = mcp_routes._wait_port_free
    monkeypatch.setattr(mcp_routes, "_wait_port_free", lambda port, timeout: real(port, min(timeout, 0.6)))


@pytest.fixture
def _host_start_spawns(monkeypatch):
    """A preset spawn now goes through the consent-gated `mcp_service.host_start`. These tests exercise the
    replace-before-start behaviour (kill the old tree, free the port, then start the new one), not the gating
    decision, so stand in a plain spawn that brings up a real listener on the requested port."""
    from marketplace import mcp_service

    class _Proc:
        def __init__(self, proc):
            self.pid = proc.pid
            self._proc = proc

        def poll(self):
            return self._proc.poll()

    def fake_host_start(conn):
        proc = mcp_routes.subprocess.Popen(
            [conn["command"], *conn["args"]],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return _Proc(proc)

    monkeypatch.setattr(mcp_service, "host_start", fake_host_start)


def test_stale_tracked_server_and_its_child_are_gone_before_the_new_one_starts(_clean, _host_start_spawns):
    port = _free_port()
    old = subprocess.Popen([sys.executable, "-c", PARENT_OF_LISTENER, str(port), LISTENER])
    _clean.append(old)
    _wait_open(port)
    key = f"{sys.executable}:-c {LISTENER} {port}"
    mcp_routes._spawned_pids[key] = old.pid

    result = mcp_routes._spawn_server_process(
        sys.executable, ["-c", LISTENER, str(port)], {}, f"http://127.0.0.1:{port}/mcp"
    )

    assert result["ok"] is True and result["ready"] is True, result
    assert result["pid"] != old.pid
    assert old.poll() is not None
    new = next(p for p in _clean if p.pid == result["pid"])
    assert new.poll() is None


def test_untracked_leftover_workspace_mcp_listener_is_replaced(_clean, monkeypatch, _host_start_spawns):
    port = _free_port()
    leftover = subprocess.Popen([sys.executable, "-c", LISTENER, str(port), "workspace-mcp"])
    _clean.append(leftover)
    _wait_open(port)
    monkeypatch.setattr(mcp_routes, "_listener_pids", lambda p: [leftover.pid])

    result = mcp_routes._spawn_server_process(
        sys.executable, ["-c", LISTENER, str(port)], {}, f"http://127.0.0.1:{port}/mcp"
    )

    assert result["ok"] is True and result["ready"] is True, result
    assert leftover.poll() is not None


def test_port_held_by_another_program_is_reported_and_nothing_is_spawned(monkeypatch):
    _fast_waits(monkeypatch)
    blocker = _blocker()
    port = blocker.getsockname()[1]
    monkeypatch.setattr(mcp_routes, "_listener_pids", lambda p: [os.getpid()])
    started = []
    monkeypatch.setattr(mcp_routes.subprocess, "Popen", lambda *a, **kw: started.append(a))
    try:
        result = mcp_routes._spawn_server_process(
            sys.executable, ["-c", "pass"], {}, f"http://127.0.0.1:{port}/mcp"
        )
        assert result["ok"] is False
        assert f"Port {port} is in use by another program" in result["error"]
        assert started == []
        assert mcp_routes._port_open("127.0.0.1", port, timeout=0.3)
    finally:
        blocker.close()


def test_port_that_never_frees_is_reported_and_nothing_is_spawned(monkeypatch):
    _fast_waits(monkeypatch)
    blocker = _blocker()
    port = blocker.getsockname()[1]
    monkeypatch.setattr(mcp_routes, "_listener_pids", lambda p: [])
    started = []
    monkeypatch.setattr(mcp_routes.subprocess, "Popen", lambda *a, **kw: started.append(a))
    try:
        result = mcp_routes._spawn_server_process(
            sys.executable, ["-c", "pass"], {}, f"http://127.0.0.1:{port}/mcp"
        )
        assert result["ok"] is False and "still in use" in result["error"]
        assert started == []
    finally:
        blocker.close()


def test_stop_kills_the_whole_tree(_clean):
    port = _free_port()
    old = subprocess.Popen([sys.executable, "-c", PARENT_OF_LISTENER, str(port), LISTENER])
    _clean.append(old)
    _wait_open(port)
    mcp_routes._spawned_pids["cmd:a"] = old.pid
    mcp_routes._remove_spawn_spec = lambda *a, **kw: None
    mcp_routes.stop_spawned_server(mcp_routes._SpawnStopRequest(command="cmd", args=["a"]))
    assert old.poll() is not None
    assert mcp_routes._wait_port_free(port, 5.0)
