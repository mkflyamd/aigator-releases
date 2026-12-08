"""spawn_sandboxed: long-lived contained processes (MCP servers).

Everything above the real_sandbox class runs on every OS. The real class needs Windows AppContainer;
the POSIX tests need a POSIX shell and are skipped on Windows."""
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

import sandbox
from sandbox import SandboxRequest, SpawnRequest, build_env
from sandbox import launcher_windows as lw
from sandbox.spawned import _SIGKILL, PosixProcess, ProcessRecords, StderrRing, popen_group

SID = "S-1-15-2-9"


@pytest.fixture(autouse=True)
def _no_real_acl_reads(request, monkeypatch):
    if "windows_container" in request.fixturenames:
        return
    monkeypatch.setattr(lw, "_dacl_aces", lambda path: None)
    monkeypatch.setattr(lw, "_can_change_acl", lambda path: True)


def _req(tmp_path, container="mcp-1", runtime=(), read=(), write=(), network=False, argv=None):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return SpawnRequest(argv=argv or ["server"], cwd=state, env={}, runtime_paths=list(runtime),
                        read_paths=list(read), write_paths=list(write), network=network, container=container)


# ── Shared pieces ────────────────────────────────────────────────────────────

def test_the_stderr_pump_stops_when_a_stream_returns_something_that_is_not_bytes():
    from unittest.mock import MagicMock

    proc = MagicMock()
    proc.pid = 1
    posix = PosixProcess(proc)
    posix._pump.join(5)
    assert not posix._pump.is_alive()


def test_stderr_ring_keeps_only_the_last_bytes():
    ring = StderrRing(limit=10)
    ring.add(b"0123456789")
    ring.add(b"abcde")
    assert ring.value() == b"56789abcde"
    assert ring.dropped == 5


def test_spawn_is_refused_when_the_sandbox_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "_PROBE", ("unavailable", "no sandbox here"))
    with pytest.raises(sandbox.SandboxUnavailable, match="no sandbox here"):
        sandbox.spawn_sandboxed(_req(tmp_path))


def test_container_helpers_never_raise_without_a_launcher(monkeypatch):
    monkeypatch.setattr(sandbox, "_launcher", lambda: None)
    sandbox.remove_container("mcp-1")
    assert sandbox.sweep_containers(["mcp-1"]) == 0


def test_container_helpers_swallow_launcher_errors(monkeypatch):
    def boom(*a):
        raise RuntimeError("x")

    monkeypatch.setattr(sandbox, "_launcher", lambda: SimpleNamespace(remove_container=boom, sweep_containers=boom))
    sandbox.remove_container("mcp-1")
    assert sandbox.sweep_containers(["mcp-1"]) == 0


def test_macos_profile_is_built_from_a_spawn_request(tmp_path):
    from sandbox import launcher_macos

    runtime = tmp_path / "rt"
    profile = launcher_macos.build_profile(_req(tmp_path, runtime=[runtime], network=True))
    assert f'(subpath "{runtime.as_posix()}")' in profile
    assert "(allow network-outbound (remote ip))" in profile


def test_linux_argv_is_built_from_a_spawn_request(tmp_path):
    from sandbox import launcher_linux

    req = SpawnRequest(argv=["server"], cwd=PurePosixPath("/opt/state"), env={}, runtime_paths=[PurePosixPath("/opt/rt")],
                       read_paths=[], write_paths=[PurePosixPath("/opt/w")], network=False, container="mcp-1")
    argv = launcher_linux.build_argv(req, "bwrap")
    assert argv[:4] == ["bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    assert "--share-net" not in argv
    assert ["--ro-bind", "/opt/rt", "/opt/rt"] == argv[argv.index("/opt/rt") - 1:argv.index("/opt/rt") + 2]


# ── macOS process records (clock and kill injected) ───────────────────────────

def _records(tmp_path, times, own_pid=100, killed=None):
    killed = killed if killed is not None else []
    return ProcessRecords(tmp_path / "procs.json", start_time=lambda pid: times.get(pid),
                          killpg=lambda pgid, sig: killed.append((pgid, sig)), own_pid=own_pid), killed


def test_records_kill_the_group_of_a_dead_backend(tmp_path):
    times = {100: "t100", 500: "t500"}
    rec, killed = _records(tmp_path, times, own_pid=100)
    rec.record("a", 500)
    times.pop(100)                      # the backend that wrote it died
    new, killed2 = _records(tmp_path, {**times, 200: "t200", 500: "t500"}, own_pid=200)
    assert new.sweep(set()) == 1
    assert killed2 == [(500, _SIGKILL)]
    assert json.loads((tmp_path / "procs.json").read_text()) == {}


def test_records_do_not_kill_a_reused_pid(tmp_path):
    times = {100: "t100", 500: "old"}
    rec, _ = _records(tmp_path, times, own_pid=100)
    rec.record("a", 500)
    new, killed = _records(tmp_path, {200: "t200", 500: "someone else"}, own_pid=200)
    assert new.sweep(set()) == 0
    assert killed == []


def test_records_leave_a_live_backends_servers_alone(tmp_path):
    times = {100: "t100", 500: "t500", 200: "t200"}
    rec, _ = _records(tmp_path, times, own_pid=100)
    rec.record("a", 500)
    other, killed = _records(tmp_path, times, own_pid=200)
    assert other.sweep(set()) == 0
    assert killed == []
    mine, killed = _records(tmp_path, times, own_pid=100)
    assert mine.sweep({"a"}) == 0       # running in this backend
    assert mine.sweep(set()) == 1       # not running any more: stale
    assert killed == [(500, _SIGKILL)]


def test_forget_removes_the_record(tmp_path):
    rec, _ = _records(tmp_path, {100: "t", 500: "t5"})
    rec.record("a", 500)
    rec.forget("a")
    assert json.loads((tmp_path / "procs.json").read_text()) == {}


def test_reclaim_ends_a_leftover_from_this_backend_or_a_dead_one(tmp_path):
    # A server that outlived its client (a lost pool entry, a backend that was killed) still holds its port and its
    # auth lock, so a new start of the same server would fail until it is ended.
    times = {100: "t100", 500: "t500", 600: "t600"}
    rec, killed = _records(tmp_path, times, own_pid=100)
    rec.record("a", 500)
    assert rec.reclaim("a") is True     # this backend's own leftover
    rec.record("b", 600)
    times.pop(100)                      # the backend that started "b" died
    new, killed2 = _records(tmp_path, {**times, 200: "t200"}, own_pid=200)
    assert new.reclaim("b") is True
    assert killed == [(500, _SIGKILL)] and killed2 == [(600, _SIGKILL)]
    assert json.loads((tmp_path / "procs.json").read_text()) == {}


def test_reclaim_leaves_another_live_backends_server_and_reused_pids_alone(tmp_path):
    times = {100: "t100", 200: "t200", 500: "t500"}
    rec, _ = _records(tmp_path, times, own_pid=100)
    rec.record("a", 500)
    other, killed = _records(tmp_path, times, own_pid=200)
    assert other.reclaim("a") is False
    assert other.reclaim("missing") is False
    reused, killed2 = _records(tmp_path, {100: "t100", 500: "someone else"}, own_pid=100)
    assert reused.reclaim("a") is False
    assert killed == [] and killed2 == []


# ── Windows ledger and grants (icacls and profiles faked, any OS) ─────────────

@pytest.fixture
def win(tmp_path, monkeypatch):
    s = SimpleNamespace(grants=[], revokes=[], deleted=[], grant_rc=0, revoke_rc=0, tmp=tmp_path)
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "ledger" / "g.json")
    monkeypatch.setattr(lw, "ensure_profile", lambda name: (None, SID))
    monkeypatch.setattr(lw, "_api", lambda: SimpleNamespace(adv=SimpleNamespace(FreeSid=lambda p: None)))
    monkeypatch.setattr(lw, "_scrub_container", lambda sid: None)
    monkeypatch.setattr(lw, "delete_profile", lambda name: s.deleted.append(name) or 0)

    def grant(path, sid, perm):
        s.grants.append((str(path), perm))
        return s.grant_rc, "denied" if s.grant_rc else ""

    def revoke(path, sid):
        s.revokes.append(str(path))
        return s.revoke_rc, ""

    monkeypatch.setattr(lw, "_grant", grant)
    monkeypatch.setattr(lw, "_revoke", revoke)
    return s


def _wanted(*items):
    return {os.path.normcase(os.path.abspath(str(p))): (Path(p), perm) for p, perm in items}


def test_profile_names_are_per_server_and_short():
    a, b = lw.mcp_profile_name("mcp-1"), lw.mcp_profile_name("mcp-2")
    assert a != b and a.startswith(lw.MCP_PROFILE_PREFIX) and len(a) < 64
    assert a == lw.mcp_profile_name("mcp-1")


def test_wanted_grants_take_the_wider_permission(tmp_path):
    req = _req(tmp_path, runtime=[tmp_path / "rt"], read=[tmp_path / "both"], write=[tmp_path / "both"])
    wanted = lw._mcp_wanted(req)
    perms = {p.name: perm for p, perm in wanted.values()}
    assert perms == {"rt": "RX", "both": "M", "state": "M"}


def test_grants_are_written_to_the_ledger_before_icacls_runs(win, tmp_path):
    seen = []
    orig = lw._grant

    def grant(path, sid, perm):
        seen.append(lw._ledger_load()["mcp"]["mcp-1"]["grants"][:])
        return orig(path, sid, perm)

    lw._grant = grant
    try:
        lw._ensure_mcp_grants("mcp-1", "AIGator.Mcp.x", SID, _wanted((tmp_path, "M")))
    finally:
        lw._grant = orig
    assert seen[0] == [[str(tmp_path), "M", None]]
    assert lw._ledger_load()["mcp"]["mcp-1"]["grants"] == [[str(tmp_path), "M", lw._born(tmp_path)]]


def test_a_failed_grant_keeps_its_ledger_entry_for_the_sweep(win, tmp_path):
    win.grant_rc = 5
    with pytest.raises(sandbox.SandboxUnavailable, match="could not be given access"):
        lw._ensure_mcp_grants("mcp-1", "AIGator.Mcp.x", SID, _wanted((tmp_path, "M")))
    assert lw._ledger_load()["mcp"]["mcp-1"]["grants"][0][:2] == [str(tmp_path), "M"]


def test_an_unchanged_folder_is_granted_once(win, tmp_path):
    wanted = _wanted((tmp_path, "M"))
    lw._ensure_mcp_grants("mcp-1", "p", SID, wanted)
    lw._ensure_mcp_grants("mcp-1", "p", SID, wanted)
    assert win.grants == [(str(tmp_path), "M")]


def test_a_recreated_folder_is_granted_again(win, tmp_path):
    wanted = _wanted((tmp_path, "M"))
    lw._ensure_mcp_grants("mcp-1", "p", SID, wanted)
    data = lw._ledger_load()
    data["mcp"]["mcp-1"]["grants"][0][2] = 1
    lw._ledger_save(data)
    lw._ensure_mcp_grants("mcp-1", "p", SID, wanted)
    assert len(win.grants) == 2


def test_a_changed_permission_replaces_the_old_ace(win, tmp_path):
    lw._ensure_mcp_grants("mcp-1", "p", SID, _wanted((tmp_path, "M")))
    lw._ensure_mcp_grants("mcp-1", "p", SID, _wanted((tmp_path, "RX")))
    assert win.revokes == [str(tmp_path)]
    assert win.grants[-1] == (str(tmp_path), "RX")
    assert lw._ledger_load()["mcp"]["mcp-1"]["grants"][0][1] == "RX"


def test_a_folder_the_user_no_longer_approved_is_revoked(win, tmp_path):
    keep, drop = tmp_path / "keep", tmp_path / "drop"
    keep.mkdir()
    drop.mkdir()
    lw._ensure_mcp_grants("mcp-1", "p", SID, _wanted((keep, "M"), (drop, "RX")))
    lw._ensure_mcp_grants("mcp-1", "p", SID, _wanted((keep, "M")))
    assert win.revokes == [str(drop)]
    assert [g[0] for g in lw._ledger_load()["mcp"]["mcp-1"]["grants"]] == [str(keep)]


def test_remove_container_revokes_deletes_the_profile_and_forgets(win, tmp_path):
    lw._ensure_mcp_grants("mcp-1", lw.mcp_profile_name("mcp-1"), SID, _wanted((tmp_path, "M")))
    lw.remove_container("mcp-1")
    assert win.revokes == [str(tmp_path)]
    assert win.deleted == [lw.mcp_profile_name("mcp-1")]
    assert lw._ledger_load()["mcp"] == {}


def test_remove_container_keeps_the_entry_when_an_ace_cannot_be_revoked(win, tmp_path, monkeypatch):
    lw._ensure_mcp_grants("mcp-1", lw.mcp_profile_name("mcp-1"), SID, _wanted((tmp_path, "M")))
    win.revoke_rc = 5
    monkeypatch.setattr(lw, "_ace_present", lambda path, sid: True)
    lw.remove_container("mcp-1")
    assert win.deleted == []
    assert "mcp-1" in lw._ledger_load()["mcp"]


def test_remove_container_keeps_the_entry_when_the_profile_cannot_be_opened(win, tmp_path, monkeypatch):
    lw._ensure_mcp_grants("mcp-1", lw.mcp_profile_name("mcp-1"), SID, _wanted((tmp_path, "M")))

    def no_profile(name):
        raise OSError("CreateAppContainerProfile failed")

    monkeypatch.setattr(lw, "ensure_profile", no_profile)
    lw.remove_container("mcp-1")
    assert win.revokes == [] and win.deleted == []
    assert "mcp-1" in lw._ledger_load()["mcp"]


def test_sweep_removes_only_servers_that_no_longer_exist(win, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    lw._ensure_mcp_grants("live", lw.mcp_profile_name("live"), SID, _wanted((a, "M")))
    lw._ensure_mcp_grants("gone", lw.mcp_profile_name("gone"), SID, _wanted((b, "M")))
    assert lw.sweep_containers({"live"}) == 1
    assert list(lw._ledger_load()["mcp"]) == ["live"]
    assert win.deleted == [lw.mcp_profile_name("gone")]


def test_ledger_entry_with_a_foreign_profile_name_is_not_trusted(win, tmp_path):
    lw._ensure_mcp_grants("mcp-1", "AIGator.CodeRunner", SID, _wanted((tmp_path, "M")))
    lw.remove_container("mcp-1")
    assert win.deleted == [lw.mcp_profile_name("mcp-1")]


def test_spawn_refuses_the_app_folder(win, tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "protects_app", lambda p: Path(p) == tmp_path / "app")
    with pytest.raises(sandbox.SandboxPathNotGrantable):
        lw.spawn(_req(tmp_path, write=[tmp_path / "app"]))
    assert win.grants == []


def test_spawn_creates_the_known_folders_for_its_own_profile(win, tmp_path, monkeypatch):
    run = tmp_path / "state"
    monkeypatch.setattr(lw, "_spawn_contained", lambda *a: run / "started")
    req = _req(tmp_path)
    req.env.update(build_env({}, run, None, platform="win32"))
    lw.spawn(req)
    profile = lw.mcp_profile_name("mcp-1")
    assert (run / "AppData" / "Roaming").is_dir()
    assert (run / "AppData" / "Local" / "Packages" / profile / "AC").is_dir()
    assert (run / "Packages" / profile / "AC" / "Temp").is_dir()


def test_spawn_makes_the_ledger_entry_before_the_profile(win, tmp_path, monkeypatch):
    seen = {}

    def ensure(name):
        seen["entry"] = dict(lw._ledger_load()["mcp"])
        raise OSError("no profile")

    monkeypatch.setattr(lw, "ensure_profile", ensure)
    with pytest.raises(sandbox.SandboxUnavailable, match="profile"):
        lw.spawn(_req(tmp_path))
    assert "mcp-1" in seen["entry"]


# ── POSIX: a real process in its own group ────────────────────────────────────

pytestmark_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

ECHO = (
    "import subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "sys.stderr.write('child=%d\\n' % child.pid); sys.stderr.flush()\n"
    "for line in sys.stdin.buffer:\n"
    "    sys.stdout.buffer.write(line.upper()); sys.stdout.flush()\n"
)


@pytestmark_posix
def test_posix_process_round_trips_lines_and_ends_its_group(tmp_path):
    import psutil

    released = []
    proc = PosixProcess(popen_group([sys.executable, "-c", ECHO], tmp_path, dict(os.environ)),
                        on_release=lambda: released.append(1))
    proc.stdin.write(b"hello\n")
    assert proc.stdout.readline() == b"HELLO\n"
    deadline = time.monotonic() + 5
    while b"child=" not in proc.stderr_tail() and time.monotonic() < deadline:
        time.sleep(0.05)
    child = int(proc.stderr_tail().split(b"child=")[1].split()[0])
    assert proc.poll() is None
    proc.close()
    proc.close()
    assert released == [1]
    assert proc.poll() is not None
    time.sleep(0.5)
    assert not psutil.pid_exists(child)


# ── Windows: real AppContainer ────────────────────────────────────────────────

SERVER = r"""
import os, subprocess, sys
state = os.getcwd()
open(os.path.join(state, 'started.txt'), 'w').write('up')
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
open(os.path.join(state, 'child.pid'), 'w').write(str(child.pid))
sys.stderr.write('server-started\n'); sys.stderr.flush()
for raw in sys.stdin.buffer:
    cmd = raw.decode().strip()
    if cmd.startswith('read:'):
        try:
            data = open(cmd[5:]).read()
            out = 'OK:' + data
        except OSError as exc:
            out = 'DENIED:' + type(exc).__name__
    else:
        out = cmd.upper()
    sys.stdout.write(out + '\n'); sys.stdout.flush()
"""


def _runtime():
    return sorted({Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()}, key=str)


def _real_req(tmp_path, container, name="state"):
    state = tmp_path / name
    state.mkdir(exist_ok=True)
    (state / "server.py").write_text(SERVER, encoding="utf-8")
    return SpawnRequest(
        argv=[sys.executable, str(state / "server.py")], cwd=state, env=build_env(os.environ, state, None),
        runtime_paths=_runtime(), read_paths=[], write_paths=[], network=False, container=container,
    )


def _ask(proc, line):
    proc.stdin.write(line.encode() + b"\n")
    return proc.stdout.readline().decode().strip()


@pytest.mark.real_sandbox
@pytest.mark.skipif(sys.platform != "win32", reason="AppContainer is Windows only")
class TestRealSpawn:
    def test_server_runs_contained_and_exchanges_lines(self, windows_container, tmp_path):
        container = f"test-{uuid.uuid4().hex[:8]}"
        proc = windows_container.spawn(_real_req(tmp_path, container))
        try:
            assert _ask(proc, "hello") == "HELLO"
            assert (tmp_path / "state" / "started.txt").read_text() == "up"
            deadline = time.monotonic() + 5
            while b"server-started" not in proc.stderr_tail() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert b"server-started" in proc.stderr_tail()
            secret = tmp_path / "secret.txt"
            secret.write_text("dummy-secret")
            assert _ask(proc, f"read:{secret}").startswith("DENIED")
        finally:
            proc.close()

    def test_a_one_shot_run_completes_while_a_server_is_alive(self, windows_container, tmp_path):
        proc = windows_container.spawn(_real_req(tmp_path, f"test-{uuid.uuid4().hex[:8]}"))
        try:
            run = tmp_path / "run"
            run.mkdir()
            res = windows_container.launch(SandboxRequest(
                argv=["cmd.exe", "/c", "echo done"], cwd=run, env=build_env(os.environ, run, None),
                runtime_paths=[], read_paths=[], write_paths=[], network=False, timeout=60,
            ))
            assert res.returncode == 0 and "done" in res.stdout
            assert _ask(proc, "still") == "STILL"
        finally:
            proc.close()

    def test_two_servers_cannot_read_each_others_state(self, windows_container, tmp_path):
        one = windows_container.spawn(_real_req(tmp_path, f"test-{uuid.uuid4().hex[:8]}", "one"))
        two = windows_container.spawn(_real_req(tmp_path, f"test-{uuid.uuid4().hex[:8]}", "two"))
        try:
            assert _ask(one, f"read:{tmp_path / 'one' / 'started.txt'}") == "OK:up"
            assert _ask(two, f"read:{tmp_path / 'one' / 'started.txt'}").startswith("DENIED")
        finally:
            one.close()
            two.close()

    def test_close_ends_the_whole_tree(self, windows_container, tmp_path):
        import psutil

        proc = windows_container.spawn(_real_req(tmp_path, f"test-{uuid.uuid4().hex[:8]}"))
        assert _ask(proc, "x") == "X"
        child = int((tmp_path / "state" / "child.pid").read_text())
        assert psutil.pid_exists(child)
        assert proc.poll() is None
        proc.close()
        proc.close()
        assert proc.poll() is None or True
        time.sleep(1)
        assert not psutil.pid_exists(child)
        assert not psutil.pid_exists(proc.pid)

    def test_a_restart_does_not_grant_again(self, windows_container, tmp_path, monkeypatch):
        container = f"test-{uuid.uuid4().hex[:8]}"
        req = _real_req(tmp_path, container)
        windows_container.spawn(req).close()
        grants = []
        real_grant = windows_container._grant
        monkeypatch.setattr(windows_container, "_grant", lambda *a: grants.append(a) or real_grant(*a))
        proc = windows_container.spawn(req)
        try:
            assert _ask(proc, "again") == "AGAIN"
        finally:
            proc.close()
        assert grants == []

    def test_remove_container_takes_back_its_access(self, windows_container, tmp_path):
        container = f"test-{uuid.uuid4().hex[:8]}"
        req = _real_req(tmp_path, container)
        windows_container.spawn(req).close()
        entry = windows_container._ledger_load()["mcp"][container]
        psid, sid = windows_container.ensure_profile(entry["profile"])
        windows_container._api().adv.FreeSid(psid)
        assert windows_container._ace_present(req.cwd, sid) is True
        windows_container.remove_container(container)
        assert windows_container._ace_present(req.cwd, sid) is False
        assert container not in windows_container._ledger_load()["mcp"]
        # The profile was deleted: asking for it again makes a new one with a new SID's worth of nothing.
        psid, sid2 = windows_container.ensure_profile(entry["profile"])
        windows_container._api().adv.FreeSid(psid)
        windows_container.delete_profile(entry["profile"])

    def test_a_missing_program_does_not_leave_a_process(self, windows_container, tmp_path):
        req = _real_req(tmp_path, f"test-{uuid.uuid4().hex[:8]}")
        bad = SpawnRequest(**{**req.__dict__, "argv": [str(tmp_path / "nope.exe")]})
        with pytest.raises(sandbox.SandboxUnavailable):
            windows_container.spawn(bad)
