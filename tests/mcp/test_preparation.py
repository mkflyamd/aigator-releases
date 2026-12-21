"""The preparation sandbox: what it is allowed to write, reach and see."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import preparation as prep
from sandbox import SandboxResult, SandboxUnavailable


@pytest.fixture
def runs(monkeypatch, tmp_path):
    class Calls(list):
        outcome = {"results": []}

    calls = Calls()
    calls.outcome = {"results": []}

    def fake_launch(req):
        calls.append(req)
        if calls.outcome["results"]:
            return calls.outcome["results"].pop(0)
        return SandboxResult(0, "", "", False)

    monkeypatch.setattr(prep, "launch_sandboxed", fake_launch)
    monkeypatch.setenv("GITHUB_TOKEN", "aigator-fake-api-key")
    monkeypatch.setenv("AIGATOR_SHELL_KEY", "aigator-fake-api-key")
    return calls


UV = Path("/tools/bin/uv")


def test_it_creates_a_venv_then_installs_the_pinned_packages(runs, tmp_path):
    result = prep.prepare_python("conn-1", ["mcp==1.2.0", "httpx==0.27.0"], "3.12", UV, root=tmp_path)
    assert result.ok and result.python == prep.venv_python(prep.deps_dir("conn-1", tmp_path))
    venv, install = runs
    deps = prep.deps_dir("conn-1", tmp_path)
    assert venv.argv[1:] == ["venv", "--managed-python", "--python", "3.12", str(deps / "venv")]
    assert install.argv[1:4] == ["pip", "install", "--python"]
    assert install.argv[-2:] == ["mcp==1.2.0", "httpx==0.27.0"]


def test_it_writes_only_to_deps_and_its_cache_and_reads_only_the_runtime(runs, tmp_path):
    prep.prepare_python("conn-1", ["mcp==1.2.0"], "", UV, root=tmp_path)
    for req in runs:
        assert req.write_paths == [prep.deps_dir("conn-1", tmp_path)]
        assert req.cwd == prep.cache_dir("conn-1", tmp_path)
        assert req.read_paths == [] and req.runtime_paths == [UV.parent]
        assert req.network is True


def test_the_environment_has_no_host_variables_and_keeps_caches_inside_the_folders(runs, tmp_path):
    prep.prepare_python("conn-1", ["mcp==1.2.0"], "", UV, root=tmp_path)
    deps = prep.deps_dir("conn-1", tmp_path)
    for req in runs:
        assert "GITHUB_TOKEN" not in req.env and "AIGATOR_SHELL_KEY" not in req.env
        assert req.env["UV_CACHE_DIR"] == str(prep.cache_dir("conn-1", tmp_path))
        assert req.env["UV_PYTHON_INSTALL_DIR"] == str(deps / "python")
        assert req.env["UV_NO_CONFIG"] == "1"
        assert req.env["UV_NATIVE_TLS"] == "1"


def test_the_cache_is_removed_and_deps_stay_after_success(runs, tmp_path):
    result = prep.prepare_python("conn-1", [], "", UV, root=tmp_path)
    assert result.ok
    assert not prep.cache_dir("conn-1", tmp_path).exists()
    assert prep.deps_dir("conn-1", tmp_path).is_dir()
    assert len(runs) == 1  # nothing to install, only the venv


def test_a_failed_step_removes_deps_and_reports_the_error(runs, tmp_path):
    runs.outcome["results"] = [SandboxResult(0, "", "", False), SandboxResult(1, "", "No matching distribution", False)]
    result = prep.prepare_python("conn-1", ["nope==1"], "", UV, root=tmp_path)
    assert not result.ok and "No matching distribution" in result.error
    assert not prep.deps_dir("conn-1", tmp_path).exists()
    assert not prep.cache_dir("conn-1", tmp_path).exists()


def test_a_timeout_is_reported_and_leaves_nothing(runs, tmp_path):
    runs.outcome["results"] = [SandboxResult(-1, "", "", True)]
    result = prep.prepare_python("conn-1", ["x==1"], "", UV, root=tmp_path)
    assert not result.ok and "too long" in result.error
    assert not prep.deps_dir("conn-1", tmp_path).exists()


def test_a_cancel_during_the_venv_step_skips_the_install_and_leaves_nothing(runs, tmp_path, monkeypatch):
    progress = {}
    real = prep.launch_sandboxed

    def cancel_while_running(req):
        progress["cancelled"] = True  # the user cancels while uv is still creating the venv
        return real(req)

    monkeypatch.setattr(prep, "launch_sandboxed", cancel_while_running)
    result = prep.prepare_python("conn-1", ["x==1"], "", UV, root=tmp_path, progress=progress)
    assert not result.ok and result.error == prep.CANCELLED_MSG
    assert len(runs) == 1  # the install never ran
    assert not prep.deps_dir("conn-1", tmp_path).exists()


def test_an_unavailable_sandbox_prepares_nothing_and_never_falls_back_to_the_host(monkeypatch, tmp_path):
    def unavailable(req):
        raise SandboxUnavailable("no sandbox here")

    monkeypatch.setattr(prep, "launch_sandboxed", unavailable)
    result = prep.prepare_python("conn-1", ["x==1"], "", UV, root=tmp_path)
    assert not result.ok and result.error == "no sandbox here"


@pytest.mark.parametrize("dependencies,python", [(["--index-url=http://evil"], ""), (["x==1"], "--python-preference")])
def test_option_shaped_values_are_refused_before_anything_runs(runs, tmp_path, dependencies, python):
    result = prep.prepare_python("conn-1", dependencies, python, UV, root=tmp_path)
    assert not result.ok and runs == []


def test_a_folder_a_running_process_still_holds_is_reported_not_crashed(runs, tmp_path, monkeypatch):
    """Windows refuses to delete a folder whose contents a process holds open, so the wipe of `deps/` can leave it in
    place and `mkdir` then raises FileExistsError. The caller ends the server's processes first; when one is left the
    user gets a readable reason instead of a raw WinError."""
    deps = prep.deps_dir("conn-1", tmp_path)
    deps.mkdir(parents=True)
    monkeypatch.setattr(prep.shutil, "rmtree", lambda *a, **k: None)  # every delete is refused

    result = prep.prepare_python("conn-1", ["mcp==1.2.0"], "", UV, root=tmp_path)

    assert not result.ok and "still running" in result.error
    assert runs == []  # nothing was installed over the folder it could not replace


def test_a_second_preparation_replaces_the_first(runs, tmp_path):
    deps = prep.deps_dir("conn-1", tmp_path)
    deps.mkdir(parents=True)
    (deps / "stale.txt").write_text("old")
    prep.prepare_python("conn-1", [], "", UV, root=tmp_path)
    assert not (deps / "stale.txt").exists()


def test_a_prepared_folder_is_relabelled_for_the_host_once(monkeypatch, tmp_path):
    """Packages installed inside the sandbox carry its Low integrity label, which the host's own interpreter cannot run
    from. The label is reset before the first host start and not again until the folder is prepared anew."""
    deps = tmp_path / "deps"
    deps.mkdir()
    ran = []
    monkeypatch.setattr(prep.sys, "platform", "win32")
    monkeypatch.setattr(prep.subprocess, "run", lambda argv, **kw: ran.append(argv) or type("R", (), {"returncode": 0, "stderr": ""})())

    prep.make_host_runnable(deps)
    prep.make_host_runnable(deps)

    assert len(ran) == 1
    assert ran[0][1:] == [str(deps), "/setintegritylevel", "M", "/T", "/Q"]
    assert list(deps.iterdir()) == []  # deps/ is digested at every start; the marker must not change it


def test_a_new_preparation_forgets_that_the_old_folder_was_relabelled(runs, tmp_path, monkeypatch):
    monkeypatch.setattr(prep.sys, "platform", "win32")
    monkeypatch.setattr(prep.subprocess, "run", lambda argv, **kw: type("R", (), {"returncode": 0, "stderr": ""})())
    deps = prep.deps_dir("p1", tmp_path)
    assert prep.prepare_python("p1", [], "", UV, root=tmp_path).ok
    prep.make_host_runnable(deps)
    assert (deps.parent / prep.HOST_RUNNABLE_MARKER).exists()
    prep.prepare_python("p1", [], "", UV, root=tmp_path)
    assert not (deps.parent / prep.HOST_RUNNABLE_MARKER).exists()


def test_a_failed_relabel_is_reported_and_retried(monkeypatch, tmp_path):
    deps = tmp_path / "deps"
    deps.mkdir()
    monkeypatch.setattr(prep.sys, "platform", "win32")
    monkeypatch.setattr(prep.subprocess, "run", lambda argv, **kw: type("R", (), {"returncode": 5, "stdout": "", "stderr": "Access is denied."})())
    with pytest.raises(RuntimeError, match="Access is denied"):
        prep.make_host_runnable(deps)
    assert not (deps.parent / prep.HOST_RUNNABLE_MARKER).exists()


def test_a_failed_relabel_reports_icacls_exit_code_and_its_stdout(monkeypatch, tmp_path):
    # icacls writes its errors to stdout, so a reason read from stderr alone was empty ("runnable on this computer: ").
    deps = tmp_path / "deps"
    deps.mkdir()
    monkeypatch.setattr(prep.sys, "platform", "win32")
    monkeypatch.setattr(prep.subprocess, "run", lambda argv, **kw: type(
        "R", (), {"returncode": 3221225794, "stdout": "venv\\Lib\\x.pyd: The process cannot access the file.", "stderr": ""})())
    with pytest.raises(RuntimeError) as err:
        prep.make_host_runnable(deps)
    assert "0xC0000142" in str(err.value)
    assert "cannot access the file" in str(err.value)


def test_a_relabel_that_runs_out_of_time_is_reported_not_raised_as_a_timeout(monkeypatch, tmp_path):
    deps = tmp_path / "deps"
    deps.mkdir()
    monkeypatch.setattr(prep.sys, "platform", "win32")

    def slow(argv, **kw):
        raise prep.subprocess.TimeoutExpired(argv, kw.get("timeout"))

    monkeypatch.setattr(prep.subprocess, "run", slow)
    with pytest.raises(RuntimeError, match="took too long"):
        prep.make_host_runnable(deps)
    assert not (deps.parent / prep.HOST_RUNNABLE_MARKER).exists()


def test_other_platforms_have_no_label_to_reset(monkeypatch, tmp_path):
    monkeypatch.setattr(prep.sys, "platform", "linux")
    monkeypatch.setattr(prep.subprocess, "run", lambda *a, **k: pytest.fail("no icacls off Windows"))
    prep.make_host_runnable(tmp_path)
