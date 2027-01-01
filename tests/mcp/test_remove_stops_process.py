"""Removing a connection ends the process Gator started for it, pooled or still starting.

The pool key carries the connection id (and approval digest, or "host"), so a release built without them matched
nothing: the server kept running with its skill folder as working directory and Windows refused to delete or rename
that folder until AI Gator was restarted.
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from marketplace import mcp_service
from mcp import manager
from mcp import stdio_client as sc

ANSWERS_INITIALIZE = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2024-11-05",
              "capabilities": {}, "serverInfo": {"name": "fixture", "version": "1"}}}), flush=True)
"""
NEVER_ANSWERS = "import time; time.sleep(120)"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(sc, "_pool", {})
    monkeypatch.setattr(sc, "_run_preflight", lambda cfg: None)
    yield
    for client in list(sc._pool.values()):
        client.close()


def _conn(folder: Path, script: str, **over) -> dict:
    conn = {"id": "plugin:demo:server", "name": "server", "transport": "stdio", "command": sys.executable,
            "args": ["-c", script], "env": {}, "cwd": str(folder), "enabled": True, "cached_tools": []}
    conn.update(over)
    return conn


@pytest.fixture
def store(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr(manager, "_load_connections", lambda: list(rows))
    monkeypatch.setattr(manager, "_save_connections", lambda conns: rows.__setitem__(slice(None), conns))
    return rows


@pytest.mark.parametrize("extra", [{}, {"approval_digest": "sha256:approved"}, {"host": True}])
def test_remove_stops_the_pooled_server_so_its_folder_can_go(tmp_path, store, extra):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, ANSWERS_INITIALIZE)
    store.append(conn)
    client = sc.acquire_pooled({**mcp_service.service_cfg(conn), **extra})
    proc = client._proc

    assert manager.remove(conn["id"])["ok"] is True

    assert proc.poll() is not None
    assert sc._pool == {}
    os.replace(folder, tmp_path / "gone")


def test_remove_stops_a_server_that_is_still_starting(tmp_path, store):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, NEVER_ANSWERS)
    store.append(conn)
    errors: list[Exception] = []

    def start():
        try:
            sc.acquire_pooled(mcp_service.service_cfg(conn))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not any(c._proc is not None for c in list(sc._starting)) and time.monotonic() < deadline:
        time.sleep(0.05)

    manager.remove(conn["id"])
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert errors and sc._pool == {} and not sc._starting
    os.replace(folder, tmp_path / "gone")


def test_releasing_a_folder_stops_a_server_in_it_that_is_still_starting(tmp_path, store):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, NEVER_ANSWERS)
    errors: list[Exception] = []

    def start():
        try:
            sc.acquire_pooled(mcp_service.service_cfg(conn))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not any(c._proc is not None for c in list(sc._starting)) and time.monotonic() < deadline:
        time.sleep(0.05)

    sc.release_under(folder)
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert errors and sc._pool == {} and not sc._starting
    os.replace(folder, tmp_path / "gone")


def test_releasing_before_a_rebuild_leaves_a_starting_server_alone(tmp_path, store):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, NEVER_ANSWERS)

    class Starting:
        _cfg = mcp_service.service_cfg(conn)

        @property
        def _proc(self):
            raise AssertionError("a plain release must not touch a server that is still starting")

    starting = Starting()
    sc._starting.add(starting)
    try:
        assert sc.release_all_for(conn["id"]) == 0
    finally:
        sc._starting.discard(starting)


def test_a_start_that_finishes_after_the_removal_does_not_leave_a_process(tmp_path, store, monkeypatch):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, ANSWERS_INITIALIZE)
    store.append(conn)
    monkeypatch.setattr(mcp_service, "_find", lambda cid: next((c for c in store if c["id"] == cid), None))
    monkeypatch.setattr(mcp_service, "ensure_prepared", lambda c: None)
    monkeypatch.setattr(mcp_service, "policy_error", lambda c: "")
    monkeypatch.setattr(mcp_service, "effective", lambda c, name: SimpleNamespace(contained=False))
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda c: True)
    real_acquire = sc.acquire_pooled

    def removed_mid_start(cfg, process_factory=None):
        client = real_acquire(cfg)
        store.clear()
        return client

    monkeypatch.setattr(mcp_service, "acquire_pooled", removed_mid_start)

    with pytest.raises(mcp_service.StartRefused, match="removed while it was starting"):
        mcp_service.start_client(conn, pooled=True)

    assert sc._pool == {}
    os.replace(folder, tmp_path / "gone")


def test_remove_during_the_launch_ends_the_server_before_it_is_waited_on(tmp_path, store):
    """Launching can take long (relabeling packages), and there is no process to close yet."""
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, NEVER_ANSWERS)
    store.append(conn)
    launching, launch = threading.Event(), threading.Event()
    spawned, errors = [], []

    def slow_factory(cfg):
        launching.set()
        launch.wait(10)
        spawned.append(subprocess.Popen([sys.executable, "-c", NEVER_ANSWERS], cwd=folder, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
        return sc.HostProcess(spawned[0])

    def start():
        try:
            sc.acquire_pooled(mcp_service.service_cfg(conn), process_factory=slow_factory)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=start, daemon=True)
    thread.start()
    assert launching.wait(10)

    manager.remove(conn["id"])
    launch.set()
    thread.join(timeout=10)

    try:
        assert not thread.is_alive()
        assert spawned[0].poll() is not None
        assert errors and sc._pool == {}
    finally:
        spawned[0].kill()
        spawned[0].wait()


def test_a_server_removed_during_the_start_checks_is_never_launched(tmp_path, store, monkeypatch):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, ANSWERS_INITIALIZE)
    store.append(conn)
    monkeypatch.setattr(mcp_service, "_find", lambda cid: next((c for c in store if c["id"] == cid), None))
    monkeypatch.setattr(mcp_service, "ensure_prepared", lambda c: store.clear())
    monkeypatch.setattr(mcp_service, "policy_error", lambda c: "")
    monkeypatch.setattr(mcp_service, "effective", lambda c, name: SimpleNamespace(contained=False))
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda c: True)
    launched = []
    monkeypatch.setattr(mcp_service, "acquire_pooled", lambda cfg, process_factory=None: launched.append(cfg))

    with pytest.raises(mcp_service.StartRefused, match="removed while it was starting"):
        mcp_service.start_client(conn, pooled=True)

    assert launched == []


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows locks a folder a process runs in")
def test_releasing_a_server_waits_for_its_child_processes(tmp_path, monkeypatch):
    """A child that is still exiting keeps the folder busy."""
    psutil = pytest.importorskip("psutil")
    waited: list[int] = []
    monkeypatch.setattr(psutil, "wait_procs", lambda procs, timeout=None: waited.extend(p.pid for p in procs))
    proc = subprocess.Popen([sys.executable, "-c", "import subprocess, sys; "
                             "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                             "print(c.pid, flush=True); c.wait()"], stdout=subprocess.PIPE, text=True)
    child = int(proc.stdout.readline())

    sc.HostProcess.kill_tree(SimpleNamespace(_proc=proc, pid=proc.pid))

    assert child in waited


@pytest.mark.parametrize("contained", [False, True], ids=["host", "sandboxed"])
def test_a_start_queued_behind_another_never_launches_a_removed_server(tmp_path, store, monkeypatch, contained):
    folder = tmp_path / "skill"
    folder.mkdir()
    conn = _conn(folder, NEVER_ANSWERS, sandbox={"approval": {"digest": "sha256:approved"}})
    store.append(conn)
    monkeypatch.setattr(mcp_service, "_find", lambda cid: next((c for c in store if c["id"] == cid), None))
    monkeypatch.setattr(mcp_service, "ensure_prepared", lambda c: None)
    monkeypatch.setattr(mcp_service, "policy_error", lambda c: "")
    monkeypatch.setattr(mcp_service, "effective", lambda c, name: SimpleNamespace(contained=contained))
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda c: True)
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda c: contained)
    launched, errors, waiting = [], [], []

    def launch(_conn):
        launched.append(subprocess.Popen([sys.executable, "-c", NEVER_ANSWERS], cwd=folder, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
        return sc.HostProcess(launched[-1])

    real_acquire = sc.acquire_pooled

    def acquire(cfg, process_factory=None):
        waiting.append(cfg)
        return real_acquire(cfg, process_factory=process_factory)

    monkeypatch.setattr(mcp_service, "spawn" if contained else "host_start", launch)
    monkeypatch.setattr(mcp_service, "acquire_pooled", acquire)

    def start():
        try:
            mcp_service.start_client(conn)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=start, daemon=True) for _ in range(2)]
    deadline = time.monotonic() + 10
    threads[0].start()
    while not launched and time.monotonic() < deadline:
        time.sleep(0.05)
    threads[1].start()
    while len(waiting) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.2)

    try:
        manager.remove(conn["id"])
        for thread in threads:
            thread.join(timeout=10)

        assert not any(t.is_alive() for t in threads)
        assert len(launched) == 1
        assert len(errors) == 2 and sc._pool == {}
    finally:
        for proc in launched:
            proc.kill()
            proc.wait()
