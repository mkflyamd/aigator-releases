"""Starting, preparing, stopping and sweeping stdio MCP servers through the one service (sandbox calls mocked)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from marketplace import mcp_service as svc
from mcp import consent, containment, preparation
from mcp.containment import NodeRuntime
from mcp.preparation import PrepareResult


@pytest.fixture
def home(monkeypatch, tmp_path):
    root = tmp_path / "mcp"
    monkeypatch.setattr(containment, "mcp_root", lambda: root)
    monkeypatch.setattr(svc, "mcp_root", lambda: root)
    monkeypatch.setattr(consent, "mcp_root", lambda: root)
    monkeypatch.setattr(consent, "_host_records", None)
    monkeypatch.setenv("GITHUB_TOKEN", "aigator-fake-api-key")
    monkeypatch.setenv("AIGATOR_SHELL_KEY", "aigator-fake-api-key")
    return root


@pytest.fixture
def store(monkeypatch):
    from mcp import manager

    state = {"connections": []}
    monkeypatch.setattr(manager, "_load_connections", lambda: [dict(c) for c in state["connections"]])
    monkeypatch.setattr(manager, "_save_connections", lambda conns: state.__setitem__("connections", [dict(c) for c in conns]))
    return state


@pytest.fixture
def spawned(monkeypatch):
    class Spawns(list):
        pass

    calls = Spawns()
    monkeypatch.setattr(svc, "spawn_sandboxed", lambda req: calls.append(req) or "process")
    monkeypatch.setattr(svc, "policy_error", lambda conn: "")
    return calls


@pytest.fixture
def script(tmp_path):
    folder = tmp_path / "srv"
    folder.mkdir()
    (folder / "server.py").write_text("print(1)")
    return folder


def _conn(script, **kw):
    base = {"id": "c1", "transport": "stdio", "command": sys.executable, "args": ["server.py"], "cwd": str(script),
            "env": {"TOKEN": "aigator-fake-api-key", "OTHER": "x"}, "name": "demo"}
    base.update(kw)
    return base


def _approved(store, conn, declaration=None):
    store["connections"] = [conn]
    assert svc.approve(conn["id"], declaration).ok
    return store["connections"][0]


def test_a_server_without_approval_never_starts(home, store, spawned, script):
    conn = _conn(script)
    store["connections"] = [conn]
    with pytest.raises(svc.StartRefused) as refused:
        svc.start_client(conn)
    assert refused.value.needs_approval and spawned == []


def test_a_policy_block_refuses_before_anything_else(home, store, spawned, script, monkeypatch):
    monkeypatch.setattr(svc, "policy_error", lambda conn: "blocked by policy")
    conn = _approved(store, _conn(script))
    with pytest.raises(svc.StartRefused) as refused:
        svc.start_client(conn)
    assert refused.value.policy_blocked and str(refused.value) == "blocked by policy"


def test_an_approved_server_is_spawned_with_exactly_its_declaration(home, store, spawned, script):
    conn = _approved(store, _conn(script), {"env_names": ["TOKEN"], "network": False, "server_dir": str(script)})
    assert svc.spawn(conn) == "process"
    (req,) = spawned
    state = containment.server_home("c1", home) / "state"
    assert Path(req.argv[0]) == Path(sys.executable) and Path(req.argv[1]) == script.resolve() / "server.py"
    assert req.cwd == state and req.container == "c1" and req.network is False
    assert req.write_paths == [state] and req.read_paths == []
    assert script.resolve() in [p.resolve() for p in req.runtime_paths]


def test_only_approved_environment_names_reach_the_server(home, store, spawned, script):
    conn = _approved(store, _conn(script), {"env_names": ["TOKEN"], "server_dir": str(script)})
    svc.spawn(conn)
    (req,) = spawned
    assert req.env["TOKEN"] == "aigator-fake-api-key"
    assert "OTHER" not in req.env and "GITHUB_TOKEN" not in req.env and "AIGATOR_SHELL_KEY" not in req.env
    private_home = req.env.get("HOME") or req.env["USERPROFILE"]
    assert private_home.startswith(str(containment.server_home("c1", home) / "state"))


def test_approved_paths_and_network_are_passed_through(home, store, spawned, script, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    conn = _approved(store, _conn(script), {"fs_read": [str(shared)], "fs_write": [str(out)], "network": True, "server_dir": str(script)})
    svc.spawn(conn)
    (req,) = spawned
    assert req.network is True
    assert shared.resolve() in [p.resolve() for p in req.read_paths]
    assert out.resolve() in [p.resolve() for p in req.write_paths]


def test_files_that_changed_after_approval_stop_the_start(home, store, spawned, script):
    conn = _approved(store, _conn(script))
    (script / "server.py").write_text("print('tampered')")
    with pytest.raises(svc.StartRefused) as refused:
        svc.spawn(conn)
    assert refused.value.needs_approval and spawned == []


def test_a_sandbox_that_is_unavailable_is_reported_never_bypassed(home, store, spawned, script, monkeypatch):
    from sandbox import SandboxUnavailable

    def unavailable(req):
        raise SandboxUnavailable("no sandbox here")

    monkeypatch.setattr(svc, "spawn_sandboxed", unavailable)
    conn = _approved(store, _conn(script))
    with pytest.raises(svc.StartRefused, match="no sandbox here"):
        svc.spawn(conn)


def test_a_browser_server_is_refused_until_the_user_consents_on_this_computer(home, store, spawned):
    conn = {"id": "b", "transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"]}
    store["connections"] = [conn]
    with pytest.raises(svc.StartRefused) as refused:
        svc.start_client(conn)
    assert refused.value.needs_host_consent and spawned == []


def _node_conn(tmp_path):
    return {"id": "n1", "transport": "stdio", "command": "npx", "args": ["-y", "some-pkg@1.0.0"], "env": {}, "name": "node"}


def test_a_node_server_runs_from_the_runtime_the_container_can_read(home, store, spawned, tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(svc, "_which", lambda command: Path("/usr/lib/node/npx.cmd"))
    monkeypatch.setattr(svc, "containable_node", lambda exe: NodeRuntime(managed, managed / "node.exe", managed=True))
    conn = _approved(store, _node_conn(tmp_path))
    svc.spawn(conn)
    (req,) = spawned
    assert Path(req.argv[0]) == managed / "npx.cmd"
    assert req.env["PATH"].split(svc.os.pathsep)[0] == str(managed)
    assert managed in req.runtime_paths and req.network is True
    state = containment.server_home("n1", home) / "state"
    assert req.env["npm_config_cache"].startswith(str(state))


@pytest.mark.skipif(os.name != "nt", reason="npx/npm `.cmd` shims only exist on Windows")
def test_npx_shim_is_rerouted_to_the_managed_nodes_real_program(home, store, spawned, tmp_path, monkeypatch):
    """A `.cmd` batch shim cannot be CreateProcessW'd inside an AppContainer (STATUS_DLL_INIT_FAILED / Access is
    denied), so `npx` must run as `node <managed>/node_modules/npm/bin/npx-cli.js <args>` — the exact command the
    shim would run — with the managed node folder first on PATH so a child `node` resolves to the containable copy."""
    import sys

    managed = tmp_path / "managed"
    bin_dir = managed / "node_modules" / "npm" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "npx-cli.js").write_text("1")
    monkeypatch.setattr(svc, "_which", lambda command: Path("/usr/lib/node/npx.cmd"))
    monkeypatch.setattr(svc, "containable_node",
                        lambda exe: NodeRuntime(managed, managed / "node.exe", managed=True))
    conn = _approved(store, _node_conn(tmp_path))
    svc.spawn(conn)
    (req,) = spawned
    assert Path(req.argv[0]) == managed / "node.exe"
    assert Path(req.argv[1]) == bin_dir / "npx-cli.js"
    assert req.argv[2:] == ["-y", "some-pkg@1.0.0"]
    assert req.env["PATH"].split(svc.os.pathsep)[0] == str(managed)
    assert managed in req.runtime_paths


def test_an_exe_npx_is_not_rewritten(home, store, spawned, tmp_path, monkeypatch):
    """A real .exe launcher (no batch shim) is not routed to a `-cli.js`, only the managed-copy rewrite applies."""
    managed = tmp_path / "managed"
    managed.mkdir()
    real = tmp_path / "npx.exe"
    real.touch()
    (managed / "npx.exe").touch()  # the managed copy carries the sibling exe
    monkeypatch.setattr(svc, "_which", lambda command: real)
    monkeypatch.setattr(svc, "containable_node", lambda exe: NodeRuntime(managed, managed / "node.exe", managed=True))
    conn = _approved(store, _node_conn(tmp_path))
    svc.spawn(conn)
    (req,) = spawned
    assert Path(req.argv[0]) == managed / "npx.exe"  # managed copy, but NOT the -cli.js reroute
    assert req.argv[1:] == ["-y", "some-pkg@1.0.0"]
    assert req.env["PATH"].split(svc.os.pathsep)[0] == str(managed)


def test_contained_npm_forwards_the_host_ca_file_and_grants_read_on_it(tmp_path, monkeypatch, home, store, spawned):
    """The sandbox strips NODE_EXTRA_CA_CERTS, so the plan carries the host's corporate CA back into the container and
    asks for read on the file itself (ProgramData is not grantable as a folder, but the file is)."""
    ca = tmp_path / "srv-ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(ca))
    managed = tmp_path / "managed"
    bin_dir = managed / "node_modules" / "npm" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "npx-cli.js").write_text("1")
    monkeypatch.setattr(svc, "_which", lambda command: Path("/usr/lib/node/npx.cmd"))
    monkeypatch.setattr(svc, "containable_node",
                        lambda exe: NodeRuntime(managed, managed / "node.exe", managed=True))
    conn = _approved(store, _node_conn(tmp_path))
    svc.spawn(conn)
    (req,) = spawned
    assert req.env.get("NODE_EXTRA_CA_CERTS") == str(ca)
    assert ca.resolve() in [p.resolve() for p in req.read_paths]


def test_node_that_cannot_be_contained_needs_consent_on_this_computer(home, store, spawned, tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "_which", lambda command: Path("/usr/lib/node/npx"))
    monkeypatch.setattr(svc, "containable_node", lambda exe: None)
    conn = _approved(store, _node_conn(tmp_path))
    with pytest.raises(svc.StartRefused) as refused:
        svc.spawn(conn)
    assert refused.value.needs_host_consent and spawned == []


def test_a_missing_command_is_reported_in_plain_words(home, store, spawned, tmp_path, monkeypatch):
    conn = _approved(store, {"id": "m", "transport": "stdio", "command": "no-such-command-xyz", "args": [], "env": {}})
    with pytest.raises(svc.StartRefused, match="wasn't found"):
        svc.spawn(conn)


# ── Host starts and the administrator's override ────────────────────────────────────────────────────────

def _host_conn():
    return {"id": "h1", "transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@1.0.0"], "env": {}}


def _host_start_env(monkeypatch):
    """A current native-dialog consent for the host-consent tests; each test decides the administrator's answer."""
    from mcp import consent

    binary = Path("/opt/npx")
    monkeypatch.setattr(consent, "resolve_binary", lambda command: binary)
    monkeypatch.setattr(consent, "consent_is_current", lambda c, b: True)
    called = []
    monkeypatch.setattr(consent, "spawn_host", lambda c, b, argv=None: called.append(c) or "process")
    return consent, called


def test_a_host_start_is_refused_when_no_administrator_exception_matches(home, store, monkeypatch):
    from mcp import consent

    conn = _host_conn()
    store["connections"] = [conn]
    consent_mod, called = _host_start_env(monkeypatch)
    monkeypatch.setattr(consent_mod, "administrator_override_error",
                        lambda c, b: "This server needs an administrator's approval to run on this computer.")

    with pytest.raises(svc.StartRefused, match="administrator's approval"):
        svc.host_start(conn)
    assert called == []


def test_the_policy_requiring_an_admin_exception_is_enforced_at_the_host_start(home, store, monkeypatch):
    """`host_mcp_user_consent: false` is the fail-closed default: the native-dialog consent alone must not start it.
    The exceptions-available check is pinned on so the real enforcement path (building the launch/content/binary
    digests and finding no matching exception) runs on every OS, not just the POSIX jobs where the early return
    does not trigger."""
    from sandbox import policy
    from mcp import consent

    conn = _host_conn()
    store["connections"] = [conn]
    _, called = _host_start_env(monkeypatch)
    monkeypatch.setattr(policy, "load_policy", lambda: policy.Policy(host_mcp_user_consent=False))
    monkeypatch.setattr(consent, "host_mcp_exceptions_available", lambda p: True)

    with pytest.raises(svc.StartRefused, match="(?i)administrator"):
        svc.host_start(conn)
    assert called == []


def test_a_matching_administrator_exception_lets_the_host_start_proceed(home, store, monkeypatch):
    conn = _host_conn()
    store["connections"] = [conn]
    consent_mod, _ = _host_start_env(monkeypatch)
    monkeypatch.setattr(consent_mod, "administrator_override_error", lambda c, b: "")

    assert svc.host_start(conn) == "process"


def test_a_prepared_server_the_sandbox_cannot_run_is_not_refused_for_being_uncontained_at_its_host_start(
        home, store, monkeypatch):
    """A prepared server (it has `launch_deps`) that was moved to the host by a runtime finding re-runs the deps
    baseline check at its host start. That check must not also refuse the server for not being contained: not being
    contained is the reason it is starting on the host."""
    from types import SimpleNamespace

    conn = {**_host_conn(), "command": "uv", "args": ["run", "main.py"], "launch_deps": True,
            "sandbox": {"approval": {"digest": "sha256:review"}}}
    store["connections"] = [conn]
    consent_mod, called = _host_start_env(monkeypatch)
    monkeypatch.setattr(consent_mod, "administrator_override_error", lambda c, b: "")
    monkeypatch.setattr(consent_mod, "needs_consent", lambda c: "This server signs you in through your web browser.")
    monkeypatch.setattr(preparation, "make_host_runnable", lambda deps: None)
    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    monkeypatch.setattr(svc, "effective", lambda c, d: SimpleNamespace(
        contained=False, reason="This server signs you in through your web browser, which the sandbox cannot open."))
    monkeypatch.setattr(svc, "approval_is_current", lambda c: True)
    monkeypatch.setattr(svc, "stored_declaration", lambda c: object())
    monkeypatch.setattr(svc, "validate_declaration", lambda d, c: d)
    monkeypatch.setattr(svc, "server_dir_for", lambda c: None)
    monkeypatch.setattr(svc, "_baseline", lambda c: "same")
    monkeypatch.setattr(svc, "_current_content", lambda c: "same")

    assert svc.host_start(conn) == "process"
    assert called == [conn]


def test_a_sandbox_start_of_the_same_prepared_server_is_still_refused(home, store, monkeypatch):
    from types import SimpleNamespace

    conn = {**_host_conn(), "launch_deps": True}
    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    monkeypatch.setattr(svc, "effective", lambda c, d: SimpleNamespace(contained=False, reason="r"))
    with pytest.raises(svc.StartRefused) as refused:
        svc._gate(conn)
    assert refused.value.needs_host_consent


def test_a_refused_tool_call_names_the_click_that_fixes_it(home, store, monkeypatch):
    from types import SimpleNamespace

    conn = {**_host_conn(), "id": "c1"}
    monkeypatch.setattr(svc, "_find", lambda cid: conn)
    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    monkeypatch.setattr(svc, "effective", lambda c, d: SimpleNamespace(contained=False, reason="r"))
    monkeypatch.setattr(svc, "has_host_consent", lambda c: False)
    with pytest.raises(svc.StartRefused) as refused:
        svc.start_client(conn)
    assert refused.value.needs_host_consent
    assert "Settings" in str(refused.value) and "Allow on this computer" in str(refused.value)


def test_host_start_never_tells_a_preset_listener_it_can_run_in_the_sandbox(home, store, monkeypatch):
    # Google Workspace: a preset whose uvx process serves streamable-http on a port. It is host-only by kind, so
    # host_start must not reach the "can run in the sandbox" refusal that made every respawn log a contradiction.
    conn = {"id": "preset:abc", "transport": "stdio", "preset": True, "command": "uvx",
            "args": ["workspace-mcp", "--transport", "streamable-http"], "url": "http://127.0.0.1:8080/mcp", "env": {}}
    store["connections"] = [conn]
    consent_mod, called = _host_start_env(monkeypatch)
    monkeypatch.setattr(consent_mod, "administrator_override_error", lambda c, b: "")

    assert svc.host_start(conn) == "process"
    assert called == [conn]


# ── The four server shapes decide from what they are, never from their name ──────────────────────────────

def test_every_server_shape_is_judged_by_what_it_is_not_by_its_name():
    shapes = {
        # browser-signin stdio python (snowflake-like): containable
        "snowflake": {"transport": "stdio", "command": "uvx", "args": ["snowflake-mcp"], "env": {}},
        # npx package (adobe-like): containable
        "adobe": {"transport": "stdio", "command": "npx", "args": ["-y", "@adobe/express-developer-mcp@1.0.0"]},
        # desktop/browser driver (open-computer-use-like): not containable, driver marker
        "driver": {"transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@1.14.0"]},
        # uvx listener (workspace-like): not containable, listener
        "workspace": {"transport": "stdio", "preset": True, "command": "uvx",
                      "args": ["workspace-mcp", "--transport", "streamable-http"], "url": "http://127.0.0.1:8080/mcp"},
    }
    from mcp.containment import classify

    results = {name: classify(conn) for name, conn in shapes.items()}
    # The only two that cannot be contained are the ones that drive the screen or serve a port — decided by kind.
    assert results["snowflake"].contained and results["adobe"].contained
    assert not results["driver"].contained and "browser" in results["driver"].reason
    assert not results["workspace"].contained and "port" in results["workspace"].reason


# ── Preparation ──────────────────────────────────────────────────────────────────────────────────────────

def _prepared_conn(script):
    return {"id": "p1", "transport": "stdio", "command": "uv", "args": ["run", "--no-project", "--with=mcp==1.2.0", "server.py"],
            "cwd": str(script), "env": {}, "name": "inferred", "plugin_id": "skill-1", "server_dir": str(script),
            "launch_deps": {"dependencies": ["mcp==1.2.0"], "python": ""}}


@pytest.fixture
def prepared(monkeypatch, home):
    ran = []

    def fake_prepare(connection_id, dependencies, python, uv, root=None, progress=None):
        deps = preparation.deps_dir(connection_id)
        (deps / "venv").mkdir(parents=True, exist_ok=True)
        (deps / "venv" / "lib.py").write_text("x")
        ran.append((connection_id, list(dependencies)))
        return PrepareResult(True, python=preparation.venv_python(deps))

    monkeypatch.setattr(svc.preparation, "prepare_python", fake_prepare)
    monkeypatch.setattr(svc.shutil, "which", lambda name, **kw: "/bin/uv" if name == "uv" else None)
    return ran


def test_prepare_needs_an_approval_first(home, store, prepared, script):
    store["connections"] = [_prepared_conn(script)]
    result = svc.prepare(store["connections"][0])
    assert not result.ok and result.needs_approval and prepared == []


def test_prepare_builds_the_packages_and_stores_the_baseline(home, store, prepared, script):
    conn = _approved(store, _prepared_conn(script))
    assert svc.prepare(conn).ok
    assert prepared == [("p1", ["mcp==1.2.0"])]
    stored = store["connections"][0]["sandbox"]
    assert stored["baseline"]["content"] == svc._current_content(conn)


def test_a_failed_preparation_reports_the_error_and_stores_no_baseline(home, store, prepared, script, monkeypatch):
    monkeypatch.setattr(svc.preparation, "prepare_python", lambda *a, **k: PrepareResult(False, "No matching distribution"))
    conn = _approved(store, _prepared_conn(script))
    result = svc.prepare(conn)
    assert not result.ok and "No matching distribution" in result.error
    assert "baseline" not in store["connections"][0]["sandbox"]


def _runs_on(monkeypatch, host: bool):
    from types import SimpleNamespace

    monkeypatch.setattr(svc, "effective", lambda conn, name: SimpleNamespace(contained=not host, reason=""))


def test_preparing_a_server_that_runs_on_this_computer_relabels_it_as_a_shown_phase(home, store, prepared, script,
                                                                                   monkeypatch):
    # The relabel takes about 30 seconds for a large venv. Done inside Start it was silent, and a failure there left a
    # failed server; done here it is a step the progress bar names, and a failure is a prepare the user can retry.
    conn = _approved(store, _prepared_conn(script))
    _runs_on(monkeypatch, host=True)  # after the approval: approve refuses a server that cannot be contained
    progress, seen = {}, []
    monkeypatch.setattr(svc.preparation, "make_host_runnable", lambda deps: seen.append((deps, progress.get("phase"))))
    assert svc.prepare(conn, progress=progress).ok
    assert seen == [(preparation.deps_dir("p1"), "relabel")]


def test_a_sandboxed_server_is_not_relabelled(home, store, prepared, script, monkeypatch):
    conn = _approved(store, _prepared_conn(script))
    _runs_on(monkeypatch, host=False)
    seen = []
    monkeypatch.setattr(svc.preparation, "make_host_runnable", seen.append)
    assert svc.prepare(conn).ok
    assert seen == []


def test_a_failed_relabel_fails_the_prepare_with_its_reason_and_stores_no_baseline(home, store, prepared, script,
                                                                                  monkeypatch):
    conn = _approved(store, _prepared_conn(script))
    _runs_on(monkeypatch, host=True)

    def refuse(deps):
        raise RuntimeError("Could not make the prepared packages runnable on this computer (icacls exit 5): denied")

    monkeypatch.setattr(svc.preparation, "make_host_runnable", refuse)
    result = svc.prepare(conn)
    assert not result.ok and "icacls exit 5" in result.error
    assert "baseline" not in store["connections"][0]["sandbox"]  # the prepare step stays to do, so Try again rebuilds


def test_a_rebuild_drops_the_old_baseline_before_it_wipes_the_packages(home, store, prepared, script, monkeypatch):
    # A backend killed mid-build must leave a server that needs preparing, not a baseline for a folder that is gone.
    conn = _approved(store, _prepared_conn(script))
    assert svc.prepare(conn).ok
    assert "baseline" in store["connections"][0]["sandbox"]
    seen = {}

    def dies_mid_build(connection_id, dependencies, python, uv, root=None, progress=None):
        seen["baseline"] = "baseline" in store["connections"][0]["sandbox"]
        raise KeyboardInterrupt  # stands in for the process ending: nothing after this line runs

    monkeypatch.setattr(svc.preparation, "prepare_python", dies_mid_build)
    with pytest.raises(KeyboardInterrupt):
        svc.prepare(store["connections"][0])
    assert seen["baseline"] is False


def test_a_build_cancelled_while_it_ran_keeps_nothing(home, store, prepared, script):
    # The running uv step cannot be interrupted, so the cancel is honoured once it returns: a cancelled prepare must
    # not leave a baseline that makes the server look prepared after the user said no.
    conn = _approved(store, _prepared_conn(script))
    result = svc.prepare(conn, progress={"cancelled": True})
    assert not result.ok and result.error == preparation.CANCELLED_MSG
    assert "baseline" not in store["connections"][0]["sandbox"]
    assert not preparation.deps_dir("p1").exists()


def test_cancelling_a_job_reaches_the_build_it_is_running(home, store, prepared, script, monkeypatch):
    import threading

    conn = _approved(store, _prepared_conn(script))
    building, release, seen = threading.Event(), threading.Event(), {}

    def slow_prepare(c, only_if_unbuilt=False, progress=None):
        building.set()
        release.wait(5)
        seen["cancelled"] = preparation.cancelled(progress)
        return svc.Result(False, (c["id"],), preparation.CANCELLED_MSG)

    monkeypatch.setattr(svc, "prepare", slow_prepare)
    started = []
    job_id = svc.start_prepare_job(conn, on_success=started.append)
    assert building.wait(5)
    assert svc.cancel_prepare_job(job_id)
    release.set()
    for _ in range(100):
        if "cancelled" in seen:
            break
        threading.Event().wait(0.02)
    assert seen["cancelled"] is True
    assert svc.prepare_job(job_id)["state"] == "cancelled" and started == []


def test_a_prepared_server_runs_the_venv_python_not_uv(home, store, prepared, spawned, script):
    conn = _approved(store, _prepared_conn(script))
    svc.ensure_prepared(conn)
    conn = store["connections"][0]
    svc.spawn(conn)
    (req,) = spawned
    deps = preparation.deps_dir("p1")
    assert req.argv == [str(preparation.venv_python(deps)), str(script / "server.py")]
    assert deps in req.runtime_paths and req.network is True


def test_a_prepared_server_keeps_the_arguments_meant_for_its_script(home, store, prepared, spawned, script):
    """The prepared launch drops uv's own options, not the arguments addressed to the server script: a server started
    without them fails on its first call."""
    conn = _prepared_conn(script)
    conn["args"] = ["run", "--no-project", "--python", "3.12", "--with=mcp==1.2.0", "server.py", "--port", "8765"]
    conn = _approved(store, conn)
    svc.ensure_prepared(conn)
    conn = store["connections"][0]
    svc.spawn(conn)
    (req,) = spawned
    deps = preparation.deps_dir("p1")
    assert req.argv == [
        str(preparation.venv_python(deps)), str(script / "server.py"), "--port", "8765",
    ]


def test_a_server_with_no_baseline_is_prepared_at_its_first_start(home, store, prepared, spawned, script, monkeypatch):
    conn = _approved(store, _prepared_conn(script))
    captured = {}
    monkeypatch.setattr(svc, "acquire_pooled", lambda cfg, process_factory=None: captured.update(cfg=cfg, factory=process_factory) or "client")
    assert svc.start_client(conn) == "client"
    assert prepared == [("p1", ["mcp==1.2.0"])]
    captured["factory"](captured["cfg"])
    assert len(spawned) == 1
    assert captured["cfg"]["connection_id"] == "p1" and captured["cfg"]["approval_digest"].startswith("sha256:")


def test_callers_waiting_on_a_build_use_it_instead_of_building_again(home, store, prepared, script, monkeypatch):
    """The health check, the save and a start all find no baseline at the same moment. They queue on the connection's
    prepare lock, and each one that gets the lock after the first build is done must see the finished build rather than
    wipe it and build the same packages again (each build is a minute of downloads)."""
    import threading
    import time

    conn = _approved(store, _prepared_conn(script))
    first_build = svc.preparation.prepare_python

    def slow_build(*a, **k):
        time.sleep(0.2)
        return first_build(*a, **k)

    monkeypatch.setattr(svc.preparation, "prepare_python", slow_build)
    callers = [threading.Thread(target=svc.ensure_prepared, args=(dict(conn),)) for _ in range(3)]
    for t in callers:
        t.start()
    for t in callers:
        t.join()
    assert prepared == [("p1", ["mcp==1.2.0"])]


def test_an_explicit_prepare_still_rebuilds_even_when_a_build_exists(home, store, prepared, script):
    conn = _approved(store, _prepared_conn(script))
    svc.prepare(conn)
    svc.prepare(store["connections"][0])
    assert len(prepared) == 2


def test_changed_packages_are_refused_and_never_rebuilt_silently(home, store, prepared, spawned, script):
    conn = _approved(store, _prepared_conn(script))
    svc.prepare(conn)
    conn = store["connections"][0]
    (preparation.deps_dir("p1") / "venv" / "lib.py").write_text("tampered")
    with pytest.raises(svc.StartRefused, match="Prepare it again"):
        svc.spawn(conn)
    prepared.clear()
    svc.ensure_prepared(conn)
    assert prepared == [] and spawned == []


def test_a_new_approval_discards_the_old_baseline(home, store, prepared, script):
    conn = _approved(store, _prepared_conn(script))
    svc.prepare(conn)
    assert "baseline" in store["connections"][0]["sandbox"]
    svc.approve("p1", {"network": False, "server_dir": str(script)})
    assert "baseline" not in store["connections"][0]["sandbox"]


def test_the_pin_policy_blocks_an_unpinned_prepared_server(script, monkeypatch):
    from sandbox import policy

    monkeypatch.setattr(policy, "load_policy", lambda: policy.Policy(require_pinned_installs=True))
    conn = _prepared_conn(script)
    conn["launch_deps"] = {"dependencies": ["mcp"], "python": ""}
    assert svc.policy_error(conn)
    assert svc.policy_error({**conn, "plugin_id": None}) == ""


# ── Pool, removal and the orphan sweep ──────────────────────────────────────────────────────────────

def test_two_connections_with_the_same_command_never_share_a_process():
    from mcp.stdio_client import _pool_key

    one = {"command": "npx", "args": ["x"], "env": {}, "connection_id": "a", "approval_digest": "d"}
    assert _pool_key(one) != _pool_key({**one, "connection_id": "b"})
    assert _pool_key(one) != _pool_key({**one, "approval_digest": "e"})


def test_removing_a_connection_ends_the_process_and_deletes_what_the_sandbox_kept(home, store, script, monkeypatch):
    calls = []
    monkeypatch.setattr(svc, "release_from_pool", lambda cfg: calls.append(("pool", cfg["connection_id"])))
    monkeypatch.setattr(svc, "remove_container", lambda cid: calls.append(("container", cid)))
    kept = containment.server_home("c1", home)
    (kept / "state").mkdir(parents=True)
    (kept / "state" / "f").write_text("x")
    svc.remove(_conn(script))
    assert calls == [("pool", "c1"), ("container", "c1")] and not kept.exists()


def test_the_orphan_sweep_removes_only_what_no_connection_owns(home, monkeypatch):
    seen = {}
    monkeypatch.setattr("config.config_is_readable", lambda: True)
    monkeypatch.setattr(svc, "sweep_containers", lambda live: seen.setdefault("live", list(live)) and 2)
    monkeypatch.setattr(svc, "sweep_stale_grants", lambda: 1)
    live_home = containment.server_home("live", home)
    gone_home = containment.server_home("gone", home)
    other = home / "not-a-server-home"
    for folder in (live_home, gone_home, other):
        folder.mkdir(parents=True)
    result = svc.sweep_orphans(["live"])
    assert live_home.exists() and other.exists() and not gone_home.exists()
    assert seen["live"] == ["live"] and result == {"containers": 2, "grants": 1, "host": 0, "folders": 1}


def test_a_corrupt_config_keeps_every_server_folder(home, monkeypatch):
    """A truncated config.json reads as an empty connection list; the sweep must not treat that as "no connections"
    and delete every folder."""
    monkeypatch.setattr("config.config_is_readable", lambda: False)
    container_calls, grant_calls = [], []
    monkeypatch.setattr(svc, "sweep_containers", lambda live: container_calls.append(list(live)) or 3)
    monkeypatch.setattr(svc, "sweep_stale_grants", lambda: grant_calls.append(True) or 2)
    orphan = containment.server_home("orphan", home)
    (orphan / "state").mkdir(parents=True)
    (orphan / "state" / "f").write_text("x")

    result = svc.sweep_orphans([])

    assert orphan.exists()
    assert result == {"containers": 3, "grants": 2, "host": 0, "folders": 0, "skipped": True}
    assert container_calls == [[]] and grant_calls == [True]


def test_two_starts_of_one_server_never_overlap_and_each_hashes_before_it_grants(home, store, monkeypatch, script):
    import threading
    import time

    conn = _approved(store, _conn(script))
    inside, overlap, order = [0], [False], []
    real_gate = svc._gate

    def gate(c):
        order.append("hash")
        return real_gate(c)

    def slow_spawn(req):
        order.append("grant")
        inside[0] += 1
        overlap[0] = overlap[0] or inside[0] > 1
        time.sleep(0.1)
        inside[0] -= 1
        return "process"

    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    monkeypatch.setattr(svc, "_gate", gate)
    monkeypatch.setattr(svc, "spawn_sandboxed", slow_spawn)
    threads = [threading.Thread(target=svc.spawn, args=(conn,)) for _ in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not overlap[0] and order == ["hash", "grant"] * 3


def test_a_prepared_server_started_on_the_host_runs_the_prepared_environment(home, store, tmp_path, monkeypatch):
    """Prepare already installed the packages into deps/venv. A host start must run that interpreter on the server's
    script, not `uv run --with ...`, which downloads everything again inside the 30 second connect budget."""
    from mcp import consent

    folder = tmp_path / "skill"
    (folder / "scripts").mkdir(parents=True)
    (folder / "scripts" / "main.py").write_text("print()\n")
    conn = {"id": "p1", "transport": "stdio", "command": "uv", "cwd": str(folder), "env": {},
            "args": ["run", "--no-project", "--with=fastmcp>=3.2.0", "scripts/main.py"],
            "launch_deps": {"dependencies": ["fastmcp>=3.2.0"], "python": ">=3.11"}}
    store["connections"] = [conn]
    monkeypatch.setattr(consent, "resolve_binary", lambda command: Path("/opt/uv"))
    monkeypatch.setattr(consent, "consent_is_current", lambda c, b: True)
    monkeypatch.setattr(consent, "administrator_override_error", lambda c, b: "")
    monkeypatch.setattr(consent, "needs_consent", lambda c: "This server signs you in through your web browser.")
    monkeypatch.setattr(svc, "_gate", lambda c, host=False: None)
    monkeypatch.setattr(svc, "server_dir_for", lambda c: folder)
    seen = {}
    monkeypatch.setattr(consent, "spawn_host", lambda c, b, argv=None: seen.update(argv=argv) or "process")
    monkeypatch.setattr(preparation, "make_host_runnable", lambda deps: seen.update(relabelled=deps))

    svc.host_start(conn)

    assert seen["argv"] == [str(preparation.venv_python(preparation.deps_dir("p1"))), str(folder / "scripts" / "main.py")]
    assert seen["relabelled"] == preparation.deps_dir("p1")  # the host can only run what the sandbox wrote once it is relabelled
