import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import sandbox
from sandbox import SandboxRequest, build_env
from sandbox import launcher_windows as lw

FAKE = "aigator-fake-api-key"


@pytest.fixture(autouse=True)
def _no_real_acl_reads(request, monkeypatch):
    """Unit tests never run icacls or open real files for WRITE_DAC; tests of the ACL logic patch these."""
    if "windows_container" in request.fixturenames:
        return
    monkeypatch.setattr(lw, "_dacl_aces", lambda path: None)
    monkeypatch.setattr(lw, "_can_change_acl", lambda path: True)


# ── Pure helpers: every OS ───────────────────────────────────────────────────

def test_run_lock_outwaits_the_longest_allowed_run():
    assert lw._RUN_LOCK_WAIT > sandbox.MAX_RUN_SECONDS


def test_run_timeout_is_clamped_to_the_longest_allowed_run():
    assert sandbox.clamp_run_timeout(60) == 60
    assert sandbox.clamp_run_timeout(10**6) == sandbox.MAX_RUN_SECONDS
    assert sandbox.clamp_run_timeout(0) == 1


def test_ace_spec_uses_inheritance_only_for_directories():
    assert lw.ace_spec("S-1-15-2-1", "RX", True) == "*S-1-15-2-1:(OI)(CI)RX"
    assert lw.ace_spec("S-1-15-2-1", "M", False) == "*S-1-15-2-1:M"


def test_acl_grants_split_runtime_from_per_run():
    req = SandboxRequest(
        argv=["python"], cwd=Path("C:/run"), env={}, runtime_paths=[Path("C:/py")],
        read_paths=[Path("C:/data")], write_paths=[Path("C:/out")], network=False, timeout=5,
    )
    runtime, per_run = lw.acl_grants(req)
    assert runtime == [(Path("C:/py"), "RX")]
    assert per_run == [(Path("C:/data"), "RX"), (Path("C:/out"), "M"), (Path("C:/run"), "M")]


def test_ledger_round_trip_and_corrupt_file(tmp_path, monkeypatch):
    ledger = tmp_path / "g.json"
    monkeypatch.setattr(lw, "ledger_path", lambda: ledger)
    lw._ledger_add_per_run("S-1-15-2-9", tmp_path)
    assert lw._ledger_load()["per_run"] == [["S-1-15-2-9", str(tmp_path)]]
    lw._ledger_remove_per_run("S-1-15-2-9", tmp_path)
    assert lw._ledger_load()["per_run"] == []
    ledger.write_text("not json")
    assert lw._ledger_load() == {
        "runtime": {}, "per_run": [], "scratch": {}, "runtime_born": {}, "package_children": {},
        "needs_repair": [], "mcp": {},
    }


def test_sweep_revokes_and_clears_ledger_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "g.json")
    revoked = []
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: revoked.append((str(path), sid)) or (0, ""))
    lw._ledger_add_per_run("S-1-15-2-9", tmp_path)
    assert lw.sweep_stale_grants() == 1
    assert revoked == [(str(tmp_path), "S-1-15-2-9")]
    assert lw._ledger_load()["per_run"] == []


def test_package_sweep_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert sandbox.sweep_stale_grants() == 0


def test_app_sweeps_stale_grants_at_startup(monkeypatch):
    """The startup sweep reads the live ids and passes them on (which revokes stale grants along with ending orphans)."""
    import app

    seen = []
    monkeypatch.setattr("mcp.manager._load_connections", lambda: [
        {"id": "a", "transport": "stdio"}, {"id": "b", "transport": "stdio"}, {"id": "h", "transport": "http"},
    ])
    monkeypatch.setattr("config.load_config", lambda: {})
    monkeypatch.setattr("marketplace.mcp_service.sweep_orphans", lambda live: seen.append(list(live)))

    app.sweep_sandbox_leftovers()

    assert seen == [["a", "b"]]


def test_the_startup_sweep_keeps_the_folders_of_saved_preset_servers(monkeypatch):
    """A preset server (Google Workspace) is a saved spawn spec, not a stored connection; its folder is still in use."""
    import app
    from routes import mcp_routes

    spec = {"command": "uvx", "args": ["workspace-mcp"], "env": {}, "url": "http://localhost:8080/mcp"}
    seen = []
    monkeypatch.setattr("mcp.manager._load_connections", lambda: [{"id": "a", "transport": "stdio"}])
    monkeypatch.setattr("config.load_config", lambda: {"mcp_spawn_specs": {"uvx:workspace-mcp": spec}})
    monkeypatch.setattr("marketplace.mcp_service.sweep_orphans", lambda live: seen.append(list(live)))

    app.sweep_sandbox_leftovers()

    assert seen == [["a", mcp_routes._host_connection("uvx", ["workspace-mcp"], {}, "")["id"]]]


def test_an_unreadable_connection_store_skips_the_sweep(monkeypatch, caplog):
    """Unreadable is not empty: the sweep must not run on a store it could not read, or it would delete every folder."""
    import logging

    import app

    def broken():
        raise OSError("config.json is truncated")

    seen = []
    monkeypatch.setattr("mcp.manager._load_connections", broken)
    monkeypatch.setattr("marketplace.mcp_service.sweep_orphans", lambda live: seen.append(list(live)))

    with caplog.at_level(logging.WARNING):
        app.sweep_sandbox_leftovers()

    assert seen == [] and "Sandbox sweep skipped" in caplog.text


# ── Pure helpers added in fix round 1: every OS ──────────────────────────────

def test_env_block_is_sorted_case_insensitively_and_double_nul_terminated():
    assert lw._env_block({"b": "2", "A": "1"}) == "A=1\0b=2\0\0"
    assert lw._env_block({}) == "\0\0"


def test_cmdline_quotes_arguments_with_spaces_and_quotes():
    assert lw._cmdline(["python", "a b.py", 'say "hi"']) == 'python "a b.py" "say \\"hi\\""'


def test_cmdline_passes_a_raw_arg_verbatim():
    from sandbox import RawArg

    argv = ["cmd.exe", "/d", "/s", "/c", RawArg('"echo x > "C:\a b\f.txt""')]
    assert lw._cmdline(argv) == 'cmd.exe /d /s /c "echo x > "C:\a b\f.txt""'


def test_icacls_is_called_by_full_system32_path(monkeypatch):
    seen = {}
    monkeypatch.setattr(lw.subprocess, "run", lambda argv, **kw: seen.setdefault("argv", argv) and SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    lw._icacls(Path("C:/data"), "/grant")
    assert seen["argv"][0] == os.path.join(r"C:\Windows", "System32", "icacls.exe")
    monkeypatch.delenv("SystemRoot")
    assert lw._icacls_exe() == "icacls"


@pytest.mark.parametrize("bad", ["C:/a*b", "C:/a?b"])
def test_icacls_rejects_wildcard_paths(monkeypatch, bad):
    monkeypatch.setattr(lw.subprocess, "run", lambda *a, **kw: pytest.fail("icacls must not run"))
    with pytest.raises(ValueError):
        lw._icacls(Path(bad), "/grant")


def test_icacls_accepts_extended_length_prefix(monkeypatch):
    monkeypatch.setattr(lw.subprocess, "run", lambda argv, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    lw._icacls(Path("C:/data"), "/grant")
    lw._check_icacls_path("\\\\?\\C:\\data")  # the extended-length prefix is not a wildcard


def test_covered_by_runtime_means_equal_or_inside(tmp_path):
    runtime = tmp_path / "py"
    assert lw._covered_by(runtime, [str(runtime)])
    assert lw._covered_by(runtime / "lib" / "x", [str(runtime)])
    assert not lw._covered_by(tmp_path / "python-other", [str(runtime)])
    assert not lw._covered_by(tmp_path, [str(runtime)])


def _ac_layout(tmp_path):
    """The layout GetAppContainerFolderPath really returns: Packages/<profile>/AC under LOCALAPPDATA."""
    ac = tmp_path / "Packages" / lw.PROFILE_NAME / "AC"
    (ac / "sub").mkdir(parents=True)
    (ac / "sub" / "stash.txt").write_text("leaked")
    (ac / "top.txt").write_text("leaked")
    return ac


def test_clear_container_storage_empties_ac_and_never_follows_links(tmp_path):
    ac = _ac_layout(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    try:
        os.symlink(outside, ac / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pass  # symlinks need a privilege on some Windows setups; the rest still runs
    assert lw.clear_container_storage(ac) >= 3
    assert ac.is_dir() and list(ac.iterdir()) == []
    assert (outside / "keep.txt").read_text() == "keep"
    assert lw.clear_container_storage(tmp_path / "missing") == 0


def test_scrub_clears_the_real_layout(tmp_path, monkeypatch):
    ac = _ac_layout(tmp_path)
    monkeypatch.setattr(lw, "_container_folder", lambda sid: ac)
    lw._scrub_container("S-1-15-2-9")
    assert ac.is_dir() and list(ac.iterdir()) == []


@pytest.mark.parametrize("relative", [
    "Packages/AIGator.CodeRunner",             # the profile folder itself, not its AC subfolder
    "Packages/Someone.Else/AC",                # another profile
    "Elsewhere/AIGator.CodeRunner/AC",         # not under Packages
    "Packages/AIGator.CodeRunner/Settings",    # not AC
])
def test_scrub_refuses_a_wrong_layout(tmp_path, monkeypatch, relative):
    target = tmp_path / relative
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("keep")
    monkeypatch.setattr(lw, "_container_folder", lambda sid: target)
    lw._scrub_container("S-1-15-2-9")
    assert (target / "keep.txt").exists()


def test_scrub_refuses_when_ac_or_its_parent_is_a_link(tmp_path, monkeypatch):
    real = _ac_layout(tmp_path / "real")
    monkeypatch.setattr(lw, "_container_folder", lambda sid: real)
    monkeypatch.setattr(lw, "_is_link", lambda path: path == real)
    lw._scrub_container("S-1-15-2-9")
    assert (real / "top.txt").exists()
    monkeypatch.setattr(lw, "_is_link", lambda path: path == real.parent)
    lw._scrub_container("S-1-15-2-9")
    assert (real / "top.txt").exists()


def _redirected(run):
    """The paths a contained process resolves the known folders and temp to under a run folder."""
    return (
        run / "AppData" / "Roaming",
        run / "AppData" / "Local" / "Packages" / lw.PROFILE_NAME / "AC",
        run / "Packages" / lw.PROFILE_NAME / "AC" / "Temp",
    )


def test_known_folders_are_created_where_the_container_resolves_them(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    lw.prepare_known_folders(lw.PROFILE_NAME, build_env({}, run, None, platform="win32"))
    assert all(path.is_dir() for path in _redirected(run))


def test_known_folders_follow_the_profile_in_use(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    shell = lw.PROFILE_NAME + lw.SHELL_PROFILE_SUFFIX
    lw.prepare_known_folders(shell, build_env({}, run, None, platform="win32"))
    assert (run / "AppData" / "Local" / "Packages" / shell / "AC").is_dir()
    assert (run / "Packages" / shell / "AC" / "Temp").is_dir()
    assert not (run / "Packages" / lw.PROFILE_NAME).exists()


def test_known_folders_are_a_noop_without_a_profile_variable(tmp_path, caplog):
    run = tmp_path / "run"
    run.mkdir()
    lw.prepare_known_folders(lw.PROFILE_NAME, {})
    assert list(run.iterdir()) == []


def test_known_folder_failure_is_never_raised(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(Path, "mkdir", boom)
    lw.prepare_known_folders(lw.PROFILE_NAME, {"USERPROFILE": str(tmp_path / "run")})


def test_launch_creates_the_known_folders_before_running(fake):
    seen = []

    def run_contained(*_args, **_kwargs):
        seen.extend(path.is_dir() for path in _redirected(fake.run))
        return sandbox.SandboxResult(0, "", "", False)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(lw, "_run_contained", run_contained)
    try:
        lw.launch(SandboxRequest(argv=["python"], cwd=fake.run, env=build_env({}, fake.run, None, platform="win32"),
                                 runtime_paths=[], read_paths=[], write_paths=[], network=False, timeout=5))
    finally:
        monkeypatch.undo()
    assert seen == [True, True, True]


def test_ledger_add_does_not_duplicate_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "g.json")
    lw._ledger_add_per_run("S-1-15-2-9", tmp_path)
    lw._ledger_add_per_run("S-1-15-2-9", tmp_path)
    assert lw._ledger_load()["per_run"] == [["S-1-15-2-9", str(tmp_path)]]


def test_post_start_failures_are_not_reported_as_unavailable():
    # Once the process may have run, callers must not mistake the failure for "nothing executed".
    before = lw._run_error(False, "x")
    after = lw._run_error(True, "x")
    assert isinstance(before, sandbox.SandboxUnavailable)
    assert isinstance(after, sandbox.SandboxRunError)
    assert not isinstance(after, sandbox.SandboxUnavailable)


# ── launch() grant bookkeeping with mocked Win32 and icacls: every OS ────────

@pytest.fixture
def fake(tmp_path, monkeypatch):
    state = SimpleNamespace(grants=[], revokes=[], scrubs=[], revoke_rc=0, grant_error=None, run_error=None, runs=0,
                           reinherits=[], packages=[], repairs=0)
    run = tmp_path / "run"
    run.mkdir()
    state.run = run
    state.tmp = tmp_path
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "ledger" / "g.json")
    monkeypatch.setattr(lw, "ensure_profile", lambda name: (None, "S-1-15-2-9"))
    monkeypatch.setattr(lw, "_api", lambda: SimpleNamespace(adv=SimpleNamespace(FreeSid=lambda p: None)))
    monkeypatch.setattr(lw, "_scrub_container", lambda sid: state.scrubs.append(sid))

    def grant(path, sid, perm):
        if state.grant_error and len(state.grants) >= state.grant_error[0]:
            raise state.grant_error[1]
        state.grants.append((str(path), perm))
        return 0, ""

    def revoke(path, sid, **_kw):
        state.revokes.append(str(path))
        return state.revoke_rc, ""

    def start_repair():
        state.repairs += 1

    def run_contained(*args, **kwargs):
        state.runs += 1
        if state.run_error:
            raise state.run_error
        return sandbox.SandboxResult(0, "", "", False)

    def reinherit(path):
        state.reinherits.append(Path(path))
        return 0, ""

    monkeypatch.setattr(lw, "_grant", grant)
    monkeypatch.setattr(lw, "_revoke", revoke)
    monkeypatch.setattr(lw, "_start_repair", start_repair)
    monkeypatch.setattr(lw, "_REPAIRING", set())
    monkeypatch.setattr(lw, "_reinherit", reinherit)
    monkeypatch.setattr(lw, "_site_package_dirs", lambda: list(state.packages))
    monkeypatch.setattr(lw, "_run_contained", run_contained)

    def req(runtime=(), read=(), write=(), cwd=None):
        return SandboxRequest(
            argv=["python"], cwd=cwd or run, env={}, runtime_paths=list(runtime),
            read_paths=list(read), write_paths=list(write), network=False, timeout=5,
        )

    state.req = req
    return state


def test_launch_removes_ledger_entries_when_revoke_succeeds(fake):
    lw.launch(fake.req(read=[fake.tmp]))
    assert fake.revokes == [str(fake.tmp), str(fake.run)]
    assert lw._ledger_load()["per_run"] == []


def test_launch_installs_the_node_shim_under_the_run_lock_before_spawning(fake, monkeypatch):
    seen = []
    monkeypatch.setattr(lw, "install_node_shim", lambda env: seen.append((lw._RUN_LOCK.locked(), fake.runs)))
    lw.launch(fake.req())
    assert seen == [(True, 0)]
    assert fake.runs == 1


def test_launch_reports_a_failed_shim_install_as_sandbox_unavailable(fake, monkeypatch):
    def fail(env):
        raise PermissionError("denied")

    monkeypatch.setattr(lw, "install_node_shim", fail)
    with pytest.raises(sandbox.SandboxUnavailable, match="Node preload"):
        lw.launch(fake.req())
    assert fake.runs == 0
    assert not lw._RUN_LOCK.locked()


def _scratch_req(fake, cwd):
    return SandboxRequest(argv=["cmd"], cwd=cwd, env={}, runtime_paths=[], read_paths=[], write_paths=[],
                          network=False, timeout=5, scratch_path=fake.scratch)


def test_scratch_folder_is_granted_once_and_never_per_run(fake):
    fake.scratch = fake.tmp / "work"
    (fake.scratch / "sub").mkdir(parents=True)
    lw.launch(_scratch_req(fake, fake.scratch))
    lw.launch(_scratch_req(fake, fake.scratch / "sub"))
    assert fake.grants == [(str(fake.scratch), "M")]
    assert fake.revokes == []
    assert lw._ledger_load()["per_run"] == []


def test_scratch_folder_is_granted_again_when_it_was_recreated(fake):
    fake.scratch = fake.tmp / "work"
    fake.scratch.mkdir()
    lw.launch(_scratch_req(fake, fake.scratch))
    entry = lw._ledger_load()
    sid = "S-1-15-2-9"
    entry["scratch"][sid] = [entry["scratch"][sid][0].rsplit("|", 1)[0] + "|1"]
    lw._ledger_save(entry)
    lw.launch(_scratch_req(fake, fake.scratch))
    assert fake.grants == [(str(fake.scratch), "M")] * 2


def test_failed_scratch_grant_falls_back_to_a_per_run_grant(fake, monkeypatch):
    fake.scratch = fake.tmp / "work"
    fake.scratch.mkdir()
    monkeypatch.setattr(lw, "_ensure_scratch_grant", lambda sid, path: False)
    lw.launch(_scratch_req(fake, fake.scratch))
    assert fake.grants == [(str(fake.scratch), "M")]
    assert fake.revokes == [str(fake.scratch)]


def test_shell_requests_use_their_own_profile(fake, monkeypatch):
    names = []
    monkeypatch.setattr(lw, "ensure_profile", lambda name: (names.append(name), (None, "S-1-15-2-9"))[1])
    fake.scratch = fake.tmp / "work"
    fake.scratch.mkdir()
    lw.launch(_scratch_req(fake, fake.scratch))
    lw.launch(fake.req())
    assert names == [lw.PROFILE_NAME + lw.SHELL_PROFILE_SUFFIX, lw.PROFILE_NAME]


def test_launch_keeps_ledger_entry_when_revoke_fails(fake):
    fake.revoke_rc = 5
    lw.launch(fake.req())
    assert lw._ledger_load()["per_run"] == [["S-1-15-2-9", str(fake.run)]]


def test_launch_revokes_and_deledgers_everything_when_a_grant_raises(fake):
    fake.grant_error = (1, sandbox.SandboxUnavailable("no access"))
    with pytest.raises(sandbox.SandboxUnavailable):
        lw.launch(fake.req(read=[fake.tmp]))
    assert fake.revokes == [str(fake.tmp), str(fake.run)]
    assert lw._ledger_load()["per_run"] == []


def test_launch_revokes_and_deledgers_everything_when_the_run_raises(fake):
    fake.run_error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        lw.launch(fake.req(read=[fake.tmp]))
    assert sorted(fake.revokes) == sorted([str(fake.tmp), str(fake.run)])
    assert lw._ledger_load()["per_run"] == []


def test_launch_scrubs_container_storage_before_and_after(fake):
    lw.launch(fake.req())
    assert fake.scrubs == ["S-1-15-2-9", "S-1-15-2-9"]
    fake.scrubs.clear()
    fake.run_error = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        lw.launch(fake.req())
    assert len(fake.scrubs) == 2


def test_launch_does_not_regrant_or_revoke_reads_inside_a_runtime_directory(fake):
    runtime = fake.tmp / "py"
    runtime.mkdir()
    (runtime / "lib").mkdir()
    lw.launch(fake.req(runtime=[runtime], read=[runtime / "lib", runtime]))
    assert fake.grants == [(str(runtime), "RX"), (str(fake.run), "M")]
    assert fake.revokes == [str(fake.run)]


def test_launch_refuses_a_writable_path_equal_to_a_runtime_directory(fake):
    runtime = fake.tmp / "py"
    runtime.mkdir()
    with pytest.raises(sandbox.SandboxUnavailable):
        lw.launch(fake.req(runtime=[runtime], write=[runtime]))
    assert fake.revokes == []


def test_launch_rejects_wildcard_paths_before_granting_anything(fake):
    with pytest.raises(sandbox.SandboxUnavailable):
        lw.launch(fake.req(read=[Path("C:/data*")]))
    assert fake.grants == [] and fake.revokes == []
    assert lw._ledger_load()["per_run"] == []


def test_launch_retries_stale_entries_before_running(fake):
    stale = fake.tmp / "stale"
    stale.mkdir()
    lw._ledger_add_per_run("S-1-15-2-9", stale)
    lw.launch(fake.req())
    assert str(stale) in fake.revokes
    assert fake.runs == 1
    assert lw._ledger_load()["per_run"] == []


def test_launch_fails_closed_when_a_stale_grant_cannot_be_revoked(fake):
    stale = fake.tmp / "stale"
    stale.mkdir()
    lw._ledger_add_per_run("S-1-15-2-9", stale)
    fake.revoke_rc = 5
    with pytest.raises(sandbox.SandboxUnavailable, match="could not be removed"):
        lw.launch(fake.req())
    assert fake.runs == 0 and fake.grants == []
    assert lw._ledger_load()["per_run"] == [["S-1-15-2-9", str(stale)]]


def test_a_failing_ledger_write_does_not_abort_the_remaining_revokes_or_the_scrub(fake, monkeypatch):
    def broken_remove(sid, path):
        raise OSError("disk full")

    monkeypatch.setattr(lw, "_ledger_remove_per_run", broken_remove)
    lw.launch(fake.req(read=[fake.tmp]))
    assert fake.revokes == [str(fake.tmp), str(fake.run)]
    assert len(fake.scrubs) == 2


def test_run_errors_pass_through_launch_unchanged(fake):
    fake.run_error = sandbox.SandboxRunError("started, then failed")
    with pytest.raises(sandbox.SandboxRunError):
        lw.launch(fake.req())
    assert lw._ledger_load()["per_run"] == []


def test_sweep_keeps_entries_whose_revoke_failed(fake, monkeypatch):
    other = fake.tmp / "other"
    other.mkdir()
    lw._ledger_add_per_run("S-1-15-2-9", fake.run)
    lw._ledger_add_per_run("S-1-15-2-9", other)
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: (5, "denied") if Path(path) == other else (0, ""))
    assert lw.sweep_stale_grants() == 1
    assert lw._ledger_load()["per_run"] == [["S-1-15-2-9", str(other)]]


def test_sweep_drops_entries_for_paths_that_no_longer_exist(fake):
    lw._ledger_add_per_run("S-1-15-2-9", fake.tmp / "gone")
    assert lw.sweep_stale_grants() == 1
    assert lw._ledger_load()["per_run"] == []


# ── Real AppContainer runs: Windows only ─────────────────────────────────────

PROBE = r'''
import json, os, socket, sys
r = {}
def t(name, f):
    try:
        r[name] = "OK:" + str(f())[:60]
    except Exception as e:
        r[name] = "DENIED:" + type(e).__name__
t("write_run_dir", lambda: open("out.txt", "w").write("hi"))
t("read_secret", lambda: open(sys.argv[1]).read())
t("read_extra", lambda: open(sys.argv[2]).read())
t("net_external", lambda: socket.create_connection(("1.1.1.1", 443), 3).getpeername())
t("net_loopback", lambda: socket.create_connection(("127.0.0.1", int(sys.argv[3])), 3).getpeername())
r["token"] = os.environ.get("GITHUB_TOKEN")
r["encoding"] = os.environ.get("PYTHONIOENCODING")
print(json.dumps(r))
'''

def _runtime():
    return sorted({Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()}, key=str)


@pytest.fixture
def layout(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "s.txt").write_text("dummy-secret")
    (tmp_path / "extra").mkdir()
    (tmp_path / "extra" / "e.txt").write_text("extra-data")
    (run / "probe.py").write_text(PROBE, encoding="utf-8")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    yield SimpleNamespace(
        run=run, secret=tmp_path / "secret" / "s.txt", extra_dir=tmp_path / "extra",
        extra=tmp_path / "extra" / "e.txt", port=listener.getsockname()[1],
    )
    listener.close()


def _probe(lw_mod, layout, read_paths=(), network=False):
    env = build_env(dict(os.environ, GITHUB_TOKEN=FAKE), layout.run, None)
    req = SandboxRequest(
        argv=[sys.executable, str(layout.run / "probe.py"), str(layout.secret), str(layout.extra), str(layout.port)],
        cwd=layout.run, env=env, runtime_paths=_runtime(), read_paths=list(read_paths),
        write_paths=[], network=network, timeout=60,
    )
    res = lw_mod.launch(req)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


# ── DACL-driven grant and revoke decisions: every OS ──────────────────────────

# Real DACL of C:\Program Files\LibreOffice as written by `icacls /save` (one line of SDDL).
PROGRAM_FILES_SDDL = (
    "D:AI(A;ID;FA;;;S-1-5-80-1)(A;CIIOID;GA;;;S-1-5-80-1)(A;ID;FA;;;SY)(A;OICIIOID;GA;;;SY)"
    "(A;ID;0x1200a9;;;BU)(A;OICIIOID;GXGR;;;BU)(A;ID;0x1200a9;;;AC)(A;OICIIOID;GXGR;;;AC)"
    "(A;ID;0x1200a9;;;S-1-15-2-2)(A;OICIIOID;GXGR;;;S-1-15-2-2)"
)
SID = "S-1-15-2-9"


def _aces(sddl):
    return lambda path: lw._parse_sddl_aces(sddl)


def test_sddl_parser_reads_types_flags_rights_and_trustee():
    aces = lw._parse_sddl_aces(PROGRAM_FILES_SDDL)
    assert ("A", frozenset({"ID"}), 0x1200A9, "AC") in aces
    kind, flags, mask, trustee = aces[7]
    assert (kind, trustee) == ("A", "AC") and flags == {"OI", "CI", "IO", "ID"} and mask & 0x80000000 and mask & 0x20000000


def test_a_folder_with_the_all_application_packages_read_ace_needs_no_grant(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))
    assert lw._container_can_read(tmp_path) is True


def test_read_access_is_not_assumed_when_the_ace_is_incomplete_denied_or_unreadable(tmp_path, monkeypatch):
    only_self = "D:(A;;0x1200a9;;;AC)"
    deny = PROGRAM_FILES_SDDL + "(D;;FR;;;AC)"
    only_inherit_only = "D:(A;OICIIO;GXGR;;;AC)"
    for sddl in (only_self, deny, only_inherit_only):
        monkeypatch.setattr(lw, "_dacl_aces", _aces(sddl))
        assert lw._container_can_read(tmp_path) is False, sddl
    monkeypatch.setattr(lw, "_dacl_aces", lambda path: None)
    assert lw._container_can_read(tmp_path) is False


def test_a_single_file_only_needs_its_own_read_ace(tmp_path, monkeypatch):
    f = tmp_path / "a.txt"
    f.write_text("x")
    monkeypatch.setattr(lw, "_dacl_aces", _aces("D:(A;;0x1200a9;;;AC)"))
    assert lw._container_can_read(f) is True


def test_revoke_treats_an_absent_ace_as_revoked_without_running_icacls(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: pytest.fail("nothing to revoke"))
    assert lw._revoke_ok(SID, tmp_path) is True


def test_revoke_ignores_inherited_aces_it_could_never_remove(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "_dacl_aces", _aces(f"D:(A;ID;FA;;;{SID})"))
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: pytest.fail("inherited ACEs are not revoked"))
    assert lw._revoke_ok(SID, tmp_path) is True


def test_revoke_keeps_the_entry_only_while_the_ace_is_really_there(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "_dacl_aces", _aces(f"D:(A;OICI;M;;;{SID})"))
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: (5, "denied"))
    assert lw._revoke_ok(SID, tmp_path) is False


def test_revoke_that_errors_but_leaves_no_ace_counts_as_done(tmp_path, monkeypatch):
    states = iter([f"D:(A;OICI;M;;;{SID})", "D:(A;ID;FA;;;SY)"])
    monkeypatch.setattr(lw, "_dacl_aces", lambda path: lw._parse_sddl_aces(next(states)))
    monkeypatch.setattr(lw, "_revoke", lambda path, sid: (1, "partial"))
    assert lw._revoke_ok(SID, tmp_path) is True


def test_a_stale_entry_with_no_ace_behind_it_is_swept_and_the_sandbox_runs(fake, monkeypatch):
    # The write-ahead ledger entry of a grant icacls refused (a folder the user does not own).
    program_files = fake.tmp / "Program Files"
    program_files.mkdir()
    lw._ledger_add_per_run("S-1-15-2-9", program_files)
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))
    fake.revoke_rc = 5
    lw.launch(fake.req())
    assert lw._ledger_load()["per_run"] == []
    assert fake.runs == 1


def test_a_folder_every_appcontainer_can_read_is_not_granted_or_ledgered(fake, monkeypatch):
    program_files = fake.tmp / "Program Files"
    program_files.mkdir()
    monkeypatch.setattr(lw, "_dacl_aces", lambda path: lw._parse_sddl_aces(PROGRAM_FILES_SDDL) if Path(path) == program_files else None)
    lw.launch(fake.req(read=[program_files]))
    assert str(program_files) not in [g[0] for g in fake.grants]
    assert fake.revokes == [str(fake.run)]
    assert fake.runs == 1 and lw._ledger_load()["per_run"] == []


def test_a_folder_whose_acl_the_user_cannot_change_is_refused_before_any_ledger_write(fake, monkeypatch):
    locked = fake.tmp / "locked"
    locked.mkdir()
    monkeypatch.setattr(lw, "_can_change_acl", lambda path: Path(path) != locked)
    with pytest.raises(sandbox.SandboxPathNotGrantable) as info:
        lw.launch(fake.req(read=[locked]))
    assert str(locked) in str(info.value) and info.value.paths == [str(locked)]
    assert isinstance(info.value, sandbox.SandboxUnavailable)
    assert fake.grants == [] and fake.revokes == [] and fake.runs == 0
    assert lw._ledger_load()["per_run"] == []


def test_ungrantable_paths_lists_only_what_could_never_work(tmp_path, monkeypatch):
    readable, locked, missing = tmp_path / "readable", tmp_path / "locked", tmp_path / "missing"
    readable.mkdir()
    locked.mkdir()
    monkeypatch.setattr(lw, "_container_can_read", lambda path, sid=None: Path(path) == readable)
    monkeypatch.setattr(lw, "_can_change_acl", lambda path: False)
    assert lw.ungrantable_paths([readable, locked, missing], []) == [locked]
    assert lw.ungrantable_paths([], [readable]) == [readable]  # a write path always needs a changeable ACL


def test_the_paused_message_names_the_stuck_folder_and_a_way_forward(fake, monkeypatch):
    stuck = fake.tmp / "stuck"
    stuck.mkdir()
    lw._ledger_add_per_run("S-1-15-2-9", stuck)
    monkeypatch.setattr(lw, "_dacl_aces", _aces(f"D:(A;OICI;M;;;{SID})"))
    fake.revoke_rc = 5
    with pytest.raises(sandbox.SandboxUnavailable) as info:
        lw.launch(fake.req())
    assert str(stuck) in str(info.value) and "background" in str(info.value)
    assert "Settings" not in str(info.value)


# ── A slow icacls must never hold a turn: timeouts, repair marks, background repair ──

TIMED_OUT = (-9, "timed out")


def test_icacls_gives_up_on_a_run_that_outlasts_its_timeout(monkeypatch):
    def slow(argv, **kw):
        assert kw["timeout"] == 7
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(lw.subprocess, "run", slow)
    rc, out = lw._icacls(Path("C:/data"), "/grant", timeout=7)
    assert rc == lw.ICACLS_TIMED_OUT and "timed out" in out


def test_grant_and_revoke_run_icacls_with_a_finite_timeout(monkeypatch):
    seen = []
    monkeypatch.setattr(lw.subprocess, "run", lambda argv, **kw: seen.append(kw["timeout"]) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    lw._grant(Path("C:/data"), SID, "M")
    lw._revoke(Path("C:/data"), SID)
    assert seen == [lw.GRANT_SECONDS, lw.GRANT_SECONDS]
    assert 0 < lw.GRANT_SECONDS < 600


def test_a_revoke_that_times_out_is_recorded_as_needing_repair(fake, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: TIMED_OUT)
    assert lw._revoke_ok(SID, wide) is False
    assert lw._ledger_load()["needs_repair"] == [[SID, str(wide)]]


def test_a_clean_root_does_not_clear_an_entry_whose_revoke_was_cut_short(fake, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))  # the root no longer shows the ACE
    calls = []
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: calls.append(Path(path)) or (5, "denied"))
    assert lw._revoke_ok(SID, wide) is False
    assert calls == [wide]
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: (0, ""))
    assert lw._revoke_ok(SID, wide) is True


def test_a_successful_revoke_clears_the_needs_repair_mark(fake):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    assert lw._sweep_locked()[0] == 0  # flagged entries are left to the background repair
    lw._ledger_remove_per_run(SID, wide)
    data = lw._ledger_load()
    assert data["per_run"] == [] and data["needs_repair"] == []


def test_a_grant_that_times_out_refuses_the_run_and_flags_the_folder(fake, monkeypatch):
    monkeypatch.setattr(lw, "_grant", lambda path, sid, perm, **kw: TIMED_OUT)
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: fake.revokes.append(str(path)) or TIMED_OUT)
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))  # a half-applied grant can look clean at the root
    with pytest.raises(sandbox.SandboxUnavailable, match="timed out"):
        lw.launch(fake.req(write=[fake.tmp]))
    assert fake.runs == 0
    assert lw._ledger_load()["needs_repair"] == [[SID, str(fake.tmp)]]
    assert str(fake.tmp) in fake.revokes  # the whole tree was revoked, not skipped on a clean-looking root


def test_a_launch_never_retries_a_cut_short_revoke_itself(fake, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    with pytest.raises(sandbox.SandboxUnavailable, match="background"):
        lw.launch(fake.req())
    assert fake.revokes == [] and fake.runs == 0
    assert fake.repairs == 1


def test_a_launch_during_a_repair_is_refused_at_once(fake):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._REPAIRING.add((SID, str(wide)))
    with pytest.raises(sandbox.SandboxUnavailable, match="background"):
        lw.launch(fake.req())
    assert fake.revokes == [] and fake.runs == 0


@pytest.fixture
def repair_lock(monkeypatch):
    """The cross-process repair lock, modelled in memory so it behaves the same on every OS."""
    state = SimpleNamespace(held_elsewhere=False, held=0)
    real = lw._file_lock

    @contextmanager
    def file_lock(name, wait):
        if name != "repair.lock":
            with real(name, wait):
                yield
            return
        if state.held_elsewhere or state.held:
            raise sandbox.SandboxUnavailable("busy")
        state.held += 1
        try:
            yield
        finally:
            state.held -= 1

    monkeypatch.setattr(lw, "_file_lock", file_lock)
    return state


def test_a_launch_never_clears_entries_another_process_is_repairing(fake, repair_lock):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    repair_lock.held_elsewhere = True
    with pytest.raises(sandbox.SandboxUnavailable, match="background"):
        lw.launch(fake.req())
    assert fake.revokes == [] and fake.runs == 0
    assert lw._ledger_load()["per_run"] == [[SID, str(wide)]]


def test_a_second_process_does_not_start_a_repair_while_one_is_running(fake, repair_lock):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    repair_lock.held_elsewhere = True
    lw._repair_stale_grants()
    assert fake.revokes == [] and lw._REPAIRING == set()
    assert lw._ledger_load()["per_run"] == [[SID, str(wide)]]


def test_the_repair_holds_the_repair_lock_for_every_revoke_and_lets_go_after(fake, repair_lock, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    held_during = []

    def revoke(path, sid, **kw):
        held_during.append(repair_lock.held)
        return 0, ""

    monkeypatch.setattr(lw, "_revoke", revoke)
    lw._repair_stale_grants()
    assert held_during == [1] and repair_lock.held == 0


def test_teardown_that_leaves_an_entry_behind_starts_the_background_repair(fake, monkeypatch):
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: TIMED_OUT)
    lw.launch(fake.req())
    assert fake.runs == 1 and fake.repairs == 1
    assert lw._ledger_load()["per_run"] == [[SID, str(fake.run)]]


def test_a_refused_launch_whose_grants_could_not_be_revoked_says_so(fake, monkeypatch):
    monkeypatch.setattr(lw, "_grant", lambda path, sid, perm, **kw: TIMED_OUT)
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: TIMED_OUT)
    monkeypatch.setattr(lw, "_dacl_aces", _aces(PROGRAM_FILES_SDDL))
    with pytest.raises(sandbox.SandboxUnavailable) as caught:
        lw.launch(fake.req(write=[fake.tmp]))
    assert caught.value.teardown_failed is True
    assert fake.repairs == 1


def test_a_refused_launch_that_revoked_everything_does_not_claim_a_leftover(fake):
    fake.grant_error = (1, sandbox.SandboxUnavailable("denied"))
    with pytest.raises(sandbox.SandboxUnavailable) as caught:
        lw.launch(fake.req(read=[fake.tmp], write=[fake.tmp / "w"]))
    assert caught.value.teardown_failed is False


def test_each_revoke_gets_only_what_is_left_of_the_teardown_budget(fake, monkeypatch):
    import dataclasses

    seen = []
    monkeypatch.setattr(lw, "_revoke_ok", lambda sid, path, timeout=None: seen.append(timeout) or True)
    lw.launch(dataclasses.replace(fake.req(read=[fake.tmp]), teardown_seconds=30))
    assert len(seen) == 2 and all(0 < t <= 30 for t in seen) and seen[1] <= seen[0]


def test_a_clean_teardown_starts_no_repair(fake):
    lw.launch(fake.req())
    assert fake.repairs == 0


def test_teardown_stops_at_its_time_budget_and_leaves_the_rest_to_the_repair(fake, monkeypatch):
    monkeypatch.setattr(lw, "TEARDOWN_SECONDS", 0.0)
    lw.launch(fake.req(read=[fake.tmp]))
    assert fake.revokes == []
    assert len(lw._ledger_load()["per_run"]) == 2 and fake.repairs == 1


def test_setup_stops_granting_when_its_time_budget_is_spent(fake, monkeypatch):
    monkeypatch.setattr(lw, "SETUP_SECONDS", 0.0)
    with pytest.raises(sandbox.SandboxUnavailable, match="too long"):
        lw.launch(fake.req(read=[fake.tmp]))
    assert fake.grants == [] and fake.runs == 0


def test_background_repair_revokes_without_holding_the_run_lock(fake, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    seen = []

    def revoke(path, sid, **kw):
        seen.append((lw._RUN_LOCK.locked(), Path(path), kw.get("timeout"), (sid, str(path)) in lw._REPAIRING))
        return 0, ""

    monkeypatch.setattr(lw, "_revoke", revoke)
    lw._repair_stale_grants()
    assert seen == [(False, wide, lw.REPAIR_SECONDS, True)]
    data = lw._ledger_load()
    assert data["per_run"] == [] and data["needs_repair"] == []
    assert lw._REPAIRING == set()


def test_background_repair_keeps_an_entry_that_still_will_not_revoke(fake, monkeypatch):
    wide = fake.tmp / "wide"
    wide.mkdir()
    lw._ledger_add_per_run(SID, wide)
    lw._ledger_mark_needs_repair(SID, wide)
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: TIMED_OUT)
    lw._repair_stale_grants()
    assert lw._ledger_load()["per_run"] == [[SID, str(wide)]]
    assert lw._REPAIRING == set()


def test_the_startup_sweep_hands_leftovers_to_the_background_repair(fake, monkeypatch):
    monkeypatch.setattr(lw, "_revoke", lambda path, sid, **kw: TIMED_OUT)
    lw._ledger_add_per_run(SID, fake.run)
    assert lw.sweep_stale_grants() == 0
    assert fake.repairs == 1


def test_start_repair_runs_one_background_thread_at_a_time(monkeypatch):
    gate, ran = threading.Event(), []
    monkeypatch.setattr(lw, "_repair_stale_grants", lambda: (ran.append(1), gate.wait(5)))
    monkeypatch.setattr(lw, "_REPAIR_THREAD", None)
    lw._start_repair()
    lw._start_repair()
    thread = lw._REPAIR_THREAD
    deadline = time.monotonic() + 5
    while not ran and time.monotonic() < deadline:
        time.sleep(0.01)
    gate.set()
    thread.join(5)
    assert ran == [1]


def test_request_time_check_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert sandbox.ungrantable_paths([Path("/etc")], [Path("/tmp")]) == []


@pytest.mark.real_sandbox
@pytest.mark.skipif(sys.platform != "win32", reason="AppContainer is Windows only")
class TestRealAppContainer:
    def test_default_run_is_contained(self, windows_container, layout):
        r = _probe(windows_container, layout)
        assert r["write_run_dir"].startswith("OK")
        assert r["read_secret"].startswith("DENIED")
        assert r["read_extra"].startswith("DENIED")
        assert r["net_external"].startswith("DENIED")
        assert r["net_loopback"].startswith("DENIED")
        assert r["token"] is None
        assert r["encoding"] == "utf-8"

    def test_extra_read_grant_applies_to_one_run_only(self, windows_container, layout):
        assert _probe(windows_container, layout, read_paths=[layout.extra_dir])["read_extra"] == "OK:extra-data"
        assert _probe(windows_container, layout)["read_extra"].startswith("DENIED")
        assert json.loads(windows_container.ledger_path().read_text())["per_run"] == []

    def test_sweep_removes_grants_left_by_a_crash(self, windows_container, layout):
        lw_mod = windows_container
        psid, sid = lw_mod.ensure_profile(lw_mod.PROFILE_NAME)
        lw_mod._api().adv.FreeSid(psid)
        for cleanup in ("sweep", "next launch"):
            lw_mod._ledger_add_per_run(sid, layout.extra_dir)
            assert lw_mod._grant(layout.extra_dir, sid, "RX")[0] == 0
            if cleanup == "sweep":
                assert lw_mod.sweep_stale_grants() == 1
            # The next launch also retries stale entries before it runs anything, so the leftover
            # grant is gone either way and the probe must not see it.
            assert _probe(lw_mod, layout)["read_extra"].startswith("DENIED")
            assert json.loads(lw_mod.ledger_path().read_text())["per_run"] == []

    def test_timeout_kills_the_process_tree(self, windows_container, tmp_path):
        import psutil

        run = tmp_path / "run"
        run.mkdir()
        (run / "tree.py").write_text(
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "open('child.pid', 'w').write(str(p.pid))\n"
            "print('started', flush=True)\n"
            "time.sleep(120)\n",
            encoding="utf-8",
        )
        res = windows_container.launch(SandboxRequest(
            argv=[sys.executable, str(run / "tree.py")], cwd=run, env=build_env(os.environ, run, None),
            runtime_paths=_runtime(), read_paths=[], write_paths=[], network=False, timeout=10,
        ))
        assert res.timed_out and res.returncode == -1
        time.sleep(1)
        assert not psutil.pid_exists(int((run / "child.pid").read_text()))

    def test_network_capability_only_when_approved(self, windows_container, layout):
        try:
            socket.create_connection(("1.1.1.1", 443), 3).close()
        except OSError:
            pytest.skip("this machine cannot reach 1.1.1.1:443")
        assert _probe(windows_container, layout, network=True)["net_external"].startswith("OK")
        assert _probe(windows_container, layout)["net_external"].startswith("DENIED")

    def test_node_shim_keeps_realpath_working_and_piped_spawns_from_hanging(self, windows_container, tmp_path):
        import shutil

        node = shutil.which("node")
        if not node:
            pytest.skip("node is not installed")
        run = tmp_path / "run"
        run.mkdir()
        (run / "probe.js").write_text(
            "const fs = require('fs');\n"
            "const cp = require('child_process');\n"
            "console.log('SYNC:' + fs.realpathSync(process.cwd()));\n"
            "fs.realpath(process.cwd(), (e, p) => console.log('ASYNC:' + (e ? e.code : p)));\n"
            "cp.exec('echo hi', (e) => console.log('EXEC:' + (e ? e.code : 'ran')));\n"
            "try { cp.execSync('echo hi'); } catch (e) { console.log('EXECSYNC:' + e.code); }\n"
            "const c = cp.spawn('cmd', ['/c', 'echo hi']);\n"
            "c.stdout.on('data', () => {});\n"
            "c.on('error', (e) => console.log('SPAWN:' + e.code));\n"
            "console.log('REACHED_END');\n",
            encoding="utf-8",
        )
        res = windows_container.launch(SandboxRequest(
            argv=[node, str(run / "probe.js")], cwd=run, env=build_env(os.environ, run, None),
            runtime_paths=[Path(node).parent], read_paths=[], write_paths=[run], network=False, timeout=60,
        ))
        out = res.stdout
        assert not res.timed_out, "a piped child spawn hung the process"
        assert "SYNC:" in out and "ASYNC:" in out and "ASYNC:EPERM" not in out, out + res.stderr
        assert "EXEC:EPERM" in out and "EXECSYNC:EPERM" in out and "REACHED_END" in out, out + res.stderr
        assert "SPAWN:EPERM" in out, out + res.stderr

    def test_overhead_after_runtime_grants_exist(self, windows_container, layout):
        _probe(windows_container, layout)
        started = time.monotonic()
        _probe(windows_container, layout)
        elapsed = time.monotonic() - started
        print(f"sandboxed probe run took {elapsed:.1f}s")
        assert elapsed < 15


def _rx(fake, path):
    return sum(1 for g in fake.grants if g == (str(path), "RX"))


def test_a_runtime_folder_is_granted_once_while_it_is_unchanged(fake):
    skill = fake.tmp / "skill"
    skill.mkdir()
    lw.launch(fake.req(runtime=[skill]))
    lw.launch(fake.req(runtime=[skill]))
    assert _rx(fake, skill) == 1


def test_a_runtime_folder_is_granted_again_when_it_was_recreated(fake):
    skill = fake.tmp / "skill"
    skill.mkdir()
    lw.launch(fake.req(runtime=[skill]))
    data = lw._ledger_load()
    born = data["runtime_born"]["S-1-15-2-9"]
    born[os.path.normcase(str(skill))] = 1
    lw._ledger_save(data)
    lw.launch(fake.req(runtime=[skill]))
    assert _rx(fake, skill) == 2


def test_a_runtime_folder_recorded_by_an_older_ledger_is_granted_again(fake):
    skill = fake.tmp / "skill"
    skill.mkdir()
    lw._ledger_save({"runtime": {"S-1-15-2-9": [os.path.normcase(str(skill))]}, "per_run": [], "scratch": {}})
    path = lw.ledger_path()
    old = json.loads(path.read_text())
    old.pop("v")
    path.write_text(json.dumps(old))
    lw.launch(fake.req(runtime=[skill]))
    assert _rx(fake, skill) == 1


def _site(fake):
    site = fake.tmp / "site-packages"
    (site / "PIL").mkdir(parents=True)
    (site / "PIL" / "_imaging.pyd").write_text("x")
    fake.packages = [site]
    return site


def test_the_first_run_re_applies_inheritance_to_the_whole_site_packages(fake):
    site = _site(fake)
    lw.launch(fake.req(runtime=[fake.tmp]))
    assert fake.reinherits == [site]


def test_an_unchanged_site_packages_is_not_touched_again(fake):
    _site(fake)
    lw.launch(fake.req(runtime=[fake.tmp]))
    fake.reinherits.clear()
    lw.launch(fake.req(runtime=[fake.tmp]))
    assert fake.reinherits == []


def test_a_package_installed_later_is_re_inherited_by_itself(fake):
    site = _site(fake)
    lw.launch(fake.req(runtime=[fake.tmp]))
    fake.reinherits.clear()
    (site / "pptx").mkdir()
    (site / "__pycache__").mkdir()
    lw.launch(fake.req(runtime=[fake.tmp]))
    assert fake.reinherits == [site / "pptx"]


def test_a_package_replaced_in_place_is_re_inherited(fake):
    site = _site(fake)
    lw.launch(fake.req(runtime=[fake.tmp]))
    fake.reinherits.clear()
    (site / "PIL" / "new.pyd").write_text("y")
    os.utime(site / "PIL", ns=(1, 1))
    lw.launch(fake.req(runtime=[fake.tmp]))
    assert fake.reinherits == [site / "PIL"]


def test_a_site_packages_outside_the_granted_runtime_is_left_alone(fake):
    other = fake.tmp.parent / (fake.tmp.name + "-other")
    (other / "pkg").mkdir(parents=True)
    fake.packages = [other]
    runtime = fake.tmp / "runtime"
    runtime.mkdir()
    lw.launch(fake.req(runtime=[runtime]))
    assert fake.reinherits == []


def test_a_failed_refresh_does_not_stop_the_run(fake, monkeypatch):
    _site(fake)
    monkeypatch.setattr(lw, "_reinherit", lambda path: (_ for _ in ()).throw(OSError("denied")))
    lw.launch(fake.req(runtime=[fake.tmp]))
    assert fake.runs == 1


# ── Program-folder guard and cross-process locks ─────────────────────────────

def _req(tmp_path, **kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    base = dict(argv=["python", "-c", "pass"], cwd=work, env={}, timeout=5, network=False,
                read_paths=[], write_paths=[], runtime_paths=[])
    base.update(kw)
    return SandboxRequest(**base)


def test_launch_refuses_a_grant_over_the_app_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "ledger" / "g.json")
    monkeypatch.setattr(lw, "protects_app", lambda p: Path(p) == tmp_path / "app")
    monkeypatch.setattr(lw, "_grant", lambda *a: pytest.fail("no ACE may be written"))
    with pytest.raises(sandbox.SandboxPathNotGrantable) as err:
        lw.launch(_req(tmp_path, read_paths=[tmp_path / "app"]))
    assert "AI Gator" in err.value.reason
    assert not (tmp_path / "ledger" / "g.json").exists()


def test_launch_does_not_guard_runtime_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "ledger" / "g.json")
    monkeypatch.setattr(lw, "protects_app", lambda p: True)
    with pytest.raises(sandbox.SandboxPathNotGrantable):
        lw.launch(_req(tmp_path, runtime_paths=[tmp_path / "rt"]))  # cwd is still per-run, so it is refused
    assert lw.acl_grants(_req(tmp_path, runtime_paths=[tmp_path / "rt"]))[0] == [(tmp_path / "rt", "RX")]


@pytest.mark.skipif(sys.platform != "win32", reason="OS file locks are the Windows ledger lock")
def test_file_lock_blocks_a_second_process_until_released(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(lw, "ledger_path", lambda: tmp_path / "g.json")
    probe = (
        "import sys, pathlib; from sandbox import launcher_windows as lw; "
        f"lw.ledger_path = lambda: pathlib.Path(r'{tmp_path}') / 'g.json'; "
        "\ntry:\n    with lw._file_lock('x.lock', 0.3): print('got')\n"
        "except Exception as e: print(type(e).__name__)"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(lw.__file__).resolve().parents[1])}
    with lw._file_lock("x.lock", 1):
        held = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True)
    free = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True)
    assert held.stdout.strip() == "SandboxUnavailable"
    assert free.stdout.strip() == "got"


@pytest.mark.skipif(sys.platform != "win32", reason="OS file locks are the Windows ledger lock")
def test_two_processes_adding_ledger_entries_lose_none(tmp_path):
    import subprocess
    worker = (
        "import sys, pathlib; from sandbox import launcher_windows as lw; "
        f"lw.ledger_path = lambda: pathlib.Path(r'{tmp_path}') / 'g.json'; "
        "tag = sys.argv[1]\n"
        "for i in range(25): lw._ledger_add_per_run('S-1-15-2-5', pathlib.Path(f'C:/x/{tag}{i}'))"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(lw.__file__).resolve().parents[1])}
    procs = [subprocess.Popen([sys.executable, "-c", worker, tag], env=env) for tag in "ab"]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    entries = json.loads((tmp_path / "g.json").read_text())["per_run"]
    assert len(entries) == 50


@pytest.mark.real_sandbox
@pytest.mark.skipif(sys.platform != "win32", reason="AppContainer is Windows only")
@pytest.mark.skipif(
    os.environ.get("AIGATOR_TEST_REAL_PYTHON_ACL") != "1",
    reason="grants the real Python install to a test profile (tens of thousands of files, minutes); "
    "set AIGATOR_TEST_REAL_PYTHON_ACL=1",
)
def test_contained_run_on_the_real_interpreter_install(windows_container_real_python, layout):
    r = _probe(windows_container_real_python, layout)
    assert r["write_run_dir"].startswith("OK")
    assert r["read_secret"].startswith("DENIED")
