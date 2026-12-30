"""Ports 8000 and 8001 are freed only of AI Gator processes. Anything else holding them is refused and named."""

import importlib.util
import os
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
GATOR_UVICORN = "python -m uvicorn web.app:app --host 0.0.0.0 --port 8000"
GATOR_WATCHDOG = r"C:\Users\someone\aigator\python.exe C:\Users\someone\aigator\web\watchdog.py"
FOREIGN = "python -m http.server 8000"


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_tray():
    return _load("_tray_port_guard", "tray/aigator_tray.py")


def load_watchdog():
    return _load("_watchdog_port_guard", "web/watchdog.py")


def test_watchdog_identity_matches_only_gator_entry_points():
    wd = load_watchdog()
    assert wd._GATOR_LISTENER_RE.search(GATOR_UVICORN)
    assert wd._GATOR_LISTENER_RE.search(GATOR_WATCHDOG)
    assert wd._GATOR_LISTENER_RE.search("python web/watchdog.py")
    assert wd._GATOR_LISTENER_RE.search("python3 web/watchdog.py")
    assert not wd._GATOR_LISTENER_RE.search(FOREIGN)
    assert not wd._GATOR_LISTENER_RE.search("python -m pytest tests/test_watchdog_keys.py")
    assert not wd._GATOR_LISTENER_RE.search("notepad.exe")


def test_watchdog_lists_only_listening_sockets_on_unix(monkeypatch):
    wd = load_watchdog()
    monkeypatch.setattr(wd.sys, "platform", "linux")
    seen = []

    class Done:
        stdout = "321\n"

    monkeypatch.setattr(wd.subprocess, "run", lambda args, **kw: seen.append(args) or Done())
    assert wd._listener_pids(8000) == [321]
    assert "-sTCP:LISTEN" in seen[0] and "-iTCP:8000" in seen[0]


def test_watchdog_free_port_stops_gator_and_refuses_foreign(monkeypatch):
    wd = load_watchdog()
    cmdlines = {111: FOREIGN, 222: GATOR_UVICORN}
    monkeypatch.setattr(wd, "_listener_pids", lambda port: [111, 222])
    monkeypatch.setattr(wd, "_command_line", lambda pid: cmdlines[pid])
    monkeypatch.setattr(wd, "_process_name", lambda pid: "python.exe")
    stopped = []
    monkeypatch.setattr(wd, "_stop_pid", stopped.append)
    refused = wd._free_port(8000)
    assert stopped == [222]
    assert refused == [(111, "python.exe")]


def test_watchdog_preflight_names_the_foreign_owner_and_stops_nothing(monkeypatch):
    wd = load_watchdog()
    monkeypatch.setattr(wd, "_port_in_use", lambda port: True)
    monkeypatch.setattr(wd, "_listener_pids", lambda port: [4321])
    monkeypatch.setattr(wd, "_command_line", lambda pid: FOREIGN)
    monkeypatch.setattr(wd, "_process_name", lambda pid: "someapp.exe")
    stopped = []
    monkeypatch.setattr(wd, "_stop_pid", stopped.append)
    ok, msg = wd._preflight(ports=(8000,))
    assert ok is False
    assert stopped == []
    assert "someapp.exe" in msg and "4321" in msg and "8000" in msg


def test_watchdog_preflight_frees_a_stale_gator_and_continues(monkeypatch):
    wd = load_watchdog()
    states = iter([True, False])
    monkeypatch.setattr(wd, "_port_in_use", lambda port: next(states))
    monkeypatch.setattr(wd, "_listener_pids", lambda port: [222])
    monkeypatch.setattr(wd, "_command_line", lambda pid: GATOR_UVICORN)
    stopped = []
    monkeypatch.setattr(wd, "_stop_pid", stopped.append)
    monkeypatch.setattr(wd.time, "sleep", lambda s: None)
    assert wd._preflight(ports=(8001,)) == (True, "")
    assert stopped == [222]


@pytest.mark.skipif(sys.platform != "win32", reason="reads the real netstat table")
def test_real_foreign_listener_is_refused_not_stopped(monkeypatch):
    wd = load_watchdog()
    stopped = []
    monkeypatch.setattr(wd, "_stop_pid", stopped.append)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    try:
        refused = wd._free_port(port)
    finally:
        listener.close()
    assert stopped == []
    assert any(pid == os.getpid() for pid, _ in refused)


def test_tray_stops_gator_on_port_and_refuses_foreign(monkeypatch):
    tray = load_tray()
    monkeypatch.setattr(tray, "_listening_pids", lambda *ports: {111: 8000, 222: 8001})
    monkeypatch.setattr(tray, "_gator_pids", lambda: {222})
    monkeypatch.setattr(tray, "_process_name", lambda pid: "someapp.exe" if pid == 111 else "python.exe")
    logs, calls = [], []
    monkeypatch.setattr(tray, "_log", logs.append)
    monkeypatch.setattr(tray.time, "sleep", lambda s: None)
    monkeypatch.setattr(tray.subprocess, "run", lambda args, **kw: calls.append(args))
    tray._kill_ports(8000, 8001)
    assert calls == [["taskkill", "/PID", "222", "/T", "/F"]]
    assert any("someapp.exe" in m and "111" in m and "8000" in m for m in logs)


def test_tray_stops_nothing_when_command_lines_are_unreadable(monkeypatch):
    tray = load_tray()
    monkeypatch.setattr(tray, "_listening_pids", lambda *ports: {222: 8001})
    monkeypatch.setattr(tray, "_gator_pids", lambda: None)
    monkeypatch.setattr(tray, "_process_name", lambda pid: "python.exe")
    monkeypatch.setattr(tray, "_log", lambda msg: None)
    calls = []
    monkeypatch.setattr(tray.subprocess, "run", lambda args, **kw: calls.append(args))
    tray._kill_ports(8000, 8001)
    assert calls == []
