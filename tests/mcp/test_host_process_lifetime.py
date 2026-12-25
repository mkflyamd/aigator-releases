"""A server started outside the sandbox must not outlive the backend: a leftover keeps its port and auth lock (Linear's
mcp-remote holds both), so every later start of the same server fails until someone ends it by hand."""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from mcp import consent, stdio_client


class _FakeProc:
    def __init__(self, pid=4321):
        self.pid = pid
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        self.stderr = io.BytesIO()

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def test_a_host_process_is_tied_to_the_backends_lifetime(monkeypatch):
    bound = []
    monkeypatch.setattr(stdio_client, "bind_to_backend_lifetime", bound.append)
    proc = _FakeProc()
    stdio_client.HostProcess(proc)
    assert bound == [proc]


class _Records:
    def __init__(self, order):
        self.calls = []
        self._order = order

    def reclaim(self, container):
        self._order.append("reclaim")
        self.calls.append(("reclaim", container))
        return True

    def record(self, container, pid):
        self.calls.append(("record", container, pid))

    def forget(self, container):
        self.calls.append(("forget", container))


def test_a_host_start_ends_the_servers_leftover_then_records_the_new_one(monkeypatch, tmp_path):
    order = []
    records = _Records(order)

    def fake_popen(argv, **kw):
        order.append("popen")
        return _FakeProc(pid=777)

    monkeypatch.setattr(consent, "host_records", lambda: records)
    monkeypatch.setattr(consent.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(consent, "server_home", lambda _cid: tmp_path)
    monkeypatch.setattr(stdio_client, "bind_to_backend_lifetime", lambda proc: None)
    monkeypatch.setattr(stdio_client.HostProcess, "kill_tree", lambda self: None)

    process = consent.spawn_host({"id": "linear"}, Path("npx"))

    assert order == ["reclaim", "popen"]
    assert records.calls == [("reclaim", "linear"), ("record", "linear", 777)]
    process.close()
    assert records.calls[-1] == ("forget", "linear")


def test_backend_start_ends_host_servers_a_dead_backend_left_running(monkeypatch, tmp_path):
    import config
    from marketplace import mcp_service

    swept = []

    class Records:
        def sweep(self, running):
            swept.append(running)
            return 1

    monkeypatch.setattr(consent, "host_records", lambda: Records())
    monkeypatch.setattr(mcp_service, "sweep_containers", lambda live: 0)
    monkeypatch.setattr(mcp_service, "sweep_stale_grants", lambda: 0)
    monkeypatch.setattr(mcp_service, "mcp_root", lambda: tmp_path)
    monkeypatch.setattr(config, "config_is_readable", lambda: True)

    result = mcp_service.sweep_orphans(["linear"])

    assert swept == [set()]  # nothing this backend started is running yet
    assert result["host"] == 1
