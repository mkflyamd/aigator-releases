import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

import agent_liveness as live


def filetime(epoch: float) -> str:
    return str(int((epoch + 11644473600) * 1e7))


def own_created() -> float:
    return psutil.Process(os.getpid()).create_time()


DOMAINS = {"win32": "win32:HOST", "linux": "linux:Ubuntu", "darwin": "darwin:HOST"}


def on(monkeypatch, platform):
    monkeypatch.setattr(live.sys, "platform", platform)


def write_entry(pid, session_id, name="work", domain="win32:HOST", **extra):
    root = Path.home() / ".claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    entry = {"pid": pid, "sessionId": session_id, "name": name, "startedAt": 1_700_000_000_000,
             "pidDomain": domain, **extra}
    (root / f"{pid}.json").write_text(json.dumps(entry), encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_registry():
    root = Path.home() / ".claude" / "sessions"
    if root.exists():
        for f in root.glob("*.json"):
            f.unlink()
    yield


def test_claude_probe_reports_a_live_process_with_matching_start_time(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", procStart=filetime(own_created()))
    [p] = live.live_processes("claude", "s-1")
    assert p["pid"] == os.getpid() and p["session_id"] == "s-1" and p["name"] == "work"
    assert p["started_at"] == 1_700_000_000 and p["source"] == "claude-registry"


def test_claude_probe_rejects_a_reused_pid(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", procStart=filetime(own_created() - 3600))
    assert live.live_processes("claude", "s-1") == []


def test_claude_probe_rejects_a_dead_pid(monkeypatch):
    on(monkeypatch, "win32")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    write_entry(dead.pid, "s-1", procStart=filetime(own_created()))
    assert live.live_processes("claude", "s-1") == []


def test_claude_probe_without_proc_start_falls_back_to_started_at(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", startedAt=int((own_created() + 5) * 1000))
    assert len(live.live_processes("claude", "s-1")) == 1
    write_entry(os.getpid(), "s-1", startedAt=int((own_created() - 3600) * 1000))
    assert live.live_processes("claude", "s-1") == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_non_windows_proc_start_is_not_read_as_a_filetime(monkeypatch, platform):
    on(monkeypatch, platform)
    domain = DOMAINS[platform]
    # A clock-tick count or a date string is not a FILETIME: it must neither match nor reject a live process.
    for foreign_clock in ("2991634", "Mon Nov 30 09:15:00 2026"):
        write_entry(os.getpid(), "s-1", domain=domain, procStart=foreign_clock,
                    startedAt=int((own_created() + 5) * 1000))
        assert len(live.live_processes("claude", "s-1")) == 1
    write_entry(os.getpid(), "s-1", domain=domain, procStart="2991634",
                startedAt=int((own_created() - 3600) * 1000))
    assert live.live_processes("claude", "s-1") == []


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_entries_from_a_foreign_pid_domain_are_skipped_on_every_platform(monkeypatch, platform):
    on(monkeypatch, platform)
    for other, domain in DOMAINS.items():
        if other == platform:
            continue
        write_entry(os.getpid(), "s-1", domain=domain, procStart=filetime(own_created()))
        assert live.live_processes("claude", "s-1") == [], f"{domain} read as a {platform} pid"
    write_entry(os.getpid(), "s-1", domain=DOMAINS[platform], procStart=filetime(own_created()),
                startedAt=int((own_created() + 5) * 1000))
    assert len(live.live_processes("claude", "s-1")) == 1


def test_wsl_session_seen_from_windows_is_not_matched_by_its_linux_pid(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", domain="linux:Ubuntu-22.04", procStart="2991634")
    assert live.live_processes("claude", "s-1") == []


def test_wsl_entry_is_live_inside_wsl_where_its_pid_is_real(monkeypatch):
    on(monkeypatch, "linux")
    write_entry(os.getpid(), "s-1", domain="linux:Ubuntu-22.04", procStart="2991634",
                startedAt=int((own_created() + 5) * 1000))
    assert len(live.live_processes("claude", "s-1")) == 1


def test_an_entry_without_a_domain_is_checked_by_started_at(monkeypatch):
    on(monkeypatch, "linux")
    root = Path.home() / ".claude" / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    (root / "old.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "s-1", "procStart": "2991634",
        "startedAt": int((own_created() + 5) * 1000)}), encoding="utf-8")
    assert len(live.live_processes("claude", "s-1")) == 1


def test_claude_probe_filters_by_session_and_lists_all_without_one(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", procStart=filetime(own_created()))
    assert live.live_processes("claude", "other") == []
    assert [p["session_id"] for p in live.live_processes("claude")] == ["s-1"]


def test_claude_probe_skips_wsl_entries_and_unreadable_files(monkeypatch):
    on(monkeypatch, "win32")
    write_entry(os.getpid(), "s-1", procStart=filetime(own_created()), domain="linux:Ubuntu")
    (Path.home() / ".claude" / "sessions" / "junk.json").write_text("{not json", encoding="utf-8")
    assert live.live_processes("claude") == []


def test_agents_without_a_registry_report_nothing_and_unknown_agents_are_ignored():
    assert live.live_processes("codex", "s-1") == []
    assert live.live_processes("crush", "s-1") == []
    assert live.live_processes("nope", "s-1") == []


def test_a_new_agent_only_needs_a_probe_registered(monkeypatch):
    proc = {"pid": 1, "session_id": "s-1", "name": None, "started_at": 0.0, "source": "x"}
    monkeypatch.setitem(live.PROBES, "newagent", lambda session_id=None: [proc])
    assert live.live_processes("newagent", "s-1") == [proc]


def test_a_failing_probe_is_treated_as_nothing_live(monkeypatch):
    def boom(session_id=None):
        raise RuntimeError("x")

    monkeypatch.setitem(live.PROBES, "claude", boom)
    assert live.live_processes("claude", "s-1") == []


def test_owning_pty_matches_a_process_to_the_pty_whose_process_is_its_ancestor():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert live.owning_pty(child.pid, {os.getpid(): "p1"}) == "p1"
        assert live.owning_pty(os.getpid(), {os.getpid(): "p1"}) == "p1"
        assert live.owning_pty(child.pid, {os.getpid() + 100000: "p2"}) is None
        assert live.owning_pty(child.pid, {}) is None
    finally:
        child.kill()
        child.wait()


def test_owning_pty_ignores_a_process_that_is_gone():
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    assert live.owning_pty(gone.pid, {os.getpid(): "p1"}) is None
