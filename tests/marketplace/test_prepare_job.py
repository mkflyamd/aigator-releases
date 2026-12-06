import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from marketplace import mcp_service


def test_a_started_job_runs_the_existing_prepare_once(monkeypatch):
    calls = []
    release = threading.Event()

    def fake_prepare(conn, only_if_unbuilt=False):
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
                        lambda conn, only_if_unbuilt=False: mcp_service.Result(False, (conn["id"],), "uv is not installed"))
    mcp_service._PREPARE_JOBS.clear()
    job = mcp_service.start_prepare_job({"id": "c2", "launch_deps": {"dependencies": []}})
    for _ in range(200):
        if mcp_service.prepare_job(job)["state"] != "running":
            break
        time.sleep(0.01)
    out = mcp_service.prepare_job(job)
    assert out["state"] == "failed" and "uv" in out["error"]
