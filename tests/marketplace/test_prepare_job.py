import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from marketplace import mcp_service


def test_a_started_job_runs_the_existing_prepare_once(monkeypatch):
    calls = []
    release = threading.Event()

    def fake_prepare(conn, only_if_unbuilt=False, progress=None):
        calls.append(conn["id"])
        release.wait(2)  # hold the job open so "while it runs" is deterministic, not a race
        return mcp_service.Result(True, (conn["id"],))

    monkeypatch.setattr(mcp_service, "prepare", fake_prepare)
    mcp_service._PREPARE_JOBS.clear()
    job = mcp_service.start_prepare_job({"id": "c1", "launch_deps": {"dependencies": []}})
    again = mcp_service.start_prepare_job({"id": "c1", "launch_deps": {"dependencies": []}})
    assert job == again  # one job per connection while it runs
    release.set()
    for _ in range(200):
        if mcp_service.prepare_job(job)["state"] != "running":
            break
        time.sleep(0.01)
    assert mcp_service.prepare_job(job)["state"] == "done"
    assert calls == ["c1"]


def test_a_failed_prepare_records_its_reason_on_the_job(monkeypatch):
    monkeypatch.setattr(mcp_service, "prepare",
                        lambda conn, only_if_unbuilt=False, progress=None: mcp_service.Result(False, (conn["id"],), "uv is not installed"))
    mcp_service._PREPARE_JOBS.clear()
    job = mcp_service.start_prepare_job({"id": "c2", "launch_deps": {"dependencies": []}})
    for _ in range(200):
        if mcp_service.prepare_job(job)["state"] != "running":
            break
        time.sleep(0.01)
    out = mcp_service.prepare_job(job)
    assert out["state"] == "failed" and "uv" in out["error"]


def test_prepare_running_is_true_only_while_a_job_is_in_flight(monkeypatch):
    release = threading.Event()

    def fake_prepare(conn, only_if_unbuilt=False, progress=None):
        release.wait(2)
        return mcp_service.Result(True, (conn["id"],))

    monkeypatch.setattr(mcp_service, "prepare", fake_prepare)
    mcp_service._PREPARE_JOBS.clear()
    assert mcp_service.prepare_running("c3") is False
    job = mcp_service.start_prepare_job({"id": "c3", "launch_deps": {"dependencies": []}})
    assert mcp_service.prepare_running("c3") is True
    release.set()
    for _ in range(200):
        if not mcp_service.prepare_running("c3"):
            break
        time.sleep(0.01)
    assert mcp_service.prepare_running("c3") is False
    assert mcp_service.prepare_job(job)["state"] == "done"


def test_a_successful_job_runs_the_route_supplied_start(monkeypatch):
    """The prepare route starts the server once packages are built; the job calls that start only on success."""
    started = []
    monkeypatch.setattr(mcp_service, "prepare",
                        lambda conn, only_if_unbuilt=False, progress=None: mcp_service.Result(True, (conn["id"],)))
    mcp_service._PREPARE_JOBS.clear()
    job = mcp_service.start_prepare_job({"id": "c4", "launch_deps": {"dependencies": []}},
                                        on_success=lambda cid: started.append(cid))
    for _ in range(200):
        if mcp_service.prepare_job(job)["state"] != "running":
            break
        time.sleep(0.01)
    assert started == ["c4"]


def test_a_failed_job_does_not_run_the_start(monkeypatch):
    started = []
    monkeypatch.setattr(mcp_service, "prepare",
                        lambda conn, only_if_unbuilt=False, progress=None: mcp_service.Result(False, (conn["id"],), "boom"))
    mcp_service._PREPARE_JOBS.clear()
    job = mcp_service.start_prepare_job({"id": "c5", "launch_deps": {"dependencies": []}},
                                        on_success=lambda cid: started.append(cid))
    for _ in range(200):
        if mcp_service.prepare_job(job)["state"] != "running":
            break
        time.sleep(0.01)
    assert started == []
    assert mcp_service.prepare_job(job)["state"] == "failed"
