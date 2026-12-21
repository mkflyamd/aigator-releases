"""The runtime finding end to end: a contained start that failed for a sandbox reason is stored once, fenced, bound to
its launch, cleared by a new review, and shown as the host step — for every server shape, with no product named."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import containment as ct
from mcp import manager
from marketplace import mcp_service as svc


@pytest.fixture(autouse=True)
def stored_reviews(monkeypatch):
    """The two stored-consent checks, lifted the way test_manager's seam lifts them: a record cannot carry a real
    review in a unit test. The sandbox review is current unless a test says otherwise; host consent is absent, so a
    host-shaped row waits for its dialog."""
    monkeypatch.setattr(svc, "approval_is_current", lambda conn: True)
    monkeypatch.setattr(svc, "has_host_consent", lambda conn: False)


@pytest.fixture
def store(monkeypatch):
    state = {"connections": []}
    monkeypatch.setattr(manager, "_load_connections", lambda: [dict(c) for c in state["connections"]])
    monkeypatch.setattr(manager, "_save_connections",
                        lambda conns: state.__setitem__("connections", [dict(c) for c in conns]))
    return state


def _shell_conn(**kw):
    """A containable stdio server whose sandbox review is current, so a failed start is the only thing between it and
    "connected". `sandbox.approval.digest` stands in for a stored review the same way test_manager's seam does."""
    base = {"id": "n1", "transport": "stdio", "command": "npx", "args": ["-y", "some-pkg@1.0.0"], "env": {},
            "name": "shell", "enabled": True, "connect_status": "failed",
            "sandbox": {"approval": {"digest": "sha256:review"}}}
    base.update(kw)
    return base


def test_a_sandbox_failure_is_written_and_the_row_offers_the_host(store):
    store["connections"] = [_shell_conn(connect_error="Access is denied.")]
    assert svc.record_needs_host("n1", "Access is denied.")
    row = store["connections"][0]
    assert row["sandbox"]["runtime"]["host_reason"]
    assert svc.launch_state(row)["state"] == "needs_host"


def test_a_server_failure_writes_nothing_and_keeps_the_row_failed(store):
    store["connections"] = [_shell_conn(connect_error="ModuleNotFoundError: No module named 'mcp'")]
    assert svc.record_needs_host("n1", "ModuleNotFoundError: No module named 'mcp'") is False
    assert "runtime" not in store["connections"][0]["sandbox"]
    assert svc.launch_state(store["connections"][0])["state"] == "failed"


def test_a_cancelled_attempt_never_writes(store):
    store["connections"] = [_shell_conn()]
    assert svc.record_needs_host("n1", "Access is denied.", should_record=lambda: False) is False
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_a_finding_is_never_written_for_a_host_server_by_kind(store):
    conn = _shell_conn(id="w1", preset=True, args=["workspace-mcp"], url="http://127.0.0.1:8080/mcp")
    store["connections"] = [conn]
    assert svc.record_needs_host("w1", "Access is denied.") is False
    assert "sandbox" not in store["connections"][0] or "runtime" not in store["connections"][0]["sandbox"]


def test_a_new_review_clears_the_finding_so_the_sandbox_is_tried_again(store, tmp_path, monkeypatch):
    """A fresh approval is a deliberate new try at the sandbox. On a launch the finding named, re-approving must
    route to host consent (the user has not changed what the server reaches), so the only way a review clears the
    finding is on a changed launch; then the next contained start answers with fresh evidence."""
    folder = tmp_path / "srv"
    folder.mkdir()
    (folder / "server.py").write_text("print(1)")
    launch = ct.launch_fields({"command": sys.executable, "args": ["server.py"], "cwd": str(folder), "env": {}},
                              str(folder.resolve()))
    conn = {"id": "p1", "transport": "stdio", "command": sys.executable, "args": ["server.py"],
            "cwd": str(folder), "env": {},
            "sandbox": {"runtime": {"host_reason": "Access is denied", "launch": launch, "at": "now"}}}
    store["connections"] = [conn]
    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    assert not svc.effective(conn, str(folder.resolve())).contained
    # Re-approving the same launch cannot clear a proved failure: the sandbox has not changed, so it would fail again.
    result = svc.approve("p1", {"server_dir": str(folder)})
    assert not result.ok and result.needs_host_consent
    assert "runtime" in store["connections"][0]["sandbox"]

    # A new review of a *changed* launch clears the finding so the sandbox is tried again. The stored finding keeps
    # its old launch, so runtime_host_reason (a finding's launch must equal the current launch_fields) lets it go
    # stale: the row is embraced by an unchanged sandbox again and the review may clear it.
    conn["args"] = [str(folder / "server.py") + "--fresh"]
    assert svc.approve("p1", {"server_dir": str(folder)}).ok
    assert "runtime" not in store["connections"][0]["sandbox"]
    assert svc.effective(store["connections"][0], str(folder.resolve())).contained


def test_clear_needs_host_forgets_a_finding(store):
    store["connections"] = [_shell_conn()]
    svc.record_needs_host("n1", "Access is denied.")
    assert svc.clear_needs_host("n1")
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_the_connect_failure_write_records_the_finding_on_the_same_save(store):
    store["connections"] = [_shell_conn(connect_status="connecting")]
    manager._mark_connect_failed("n1", "spawn EPERM")
    row = store["connections"][0]
    assert row["connect_status"] == "failed" and row["enabled"] is False
    # The failure is still reported — as its cause, not the raw "spawn EPERM" a surface would read as a crash.
    assert row["connect_error"].startswith("The sandbox is not allowed to reach something this server needs")
    assert row["sandbox"]["runtime"]["error"] == "spawn EPERM"   # the raw symptom stays as evidence
    assert svc.launch_state(row)["state"] == "needs_host"


REAL_CLOSED_STDOUT = "open-computer-use: subprocess closed stdout\nServer stderr:\nAccess is denied."


def test_a_sandbox_refusal_is_stored_leading_with_the_cause_not_the_symptom(store):
    """The raw crash reads "subprocess closed stdout / Server stderr: Access is denied". Every surface that shows the
    stored error (a skill card, a toast, an older row) would lead with the symptom and read like a broken server. The
    finding already knows the cause, so the stored error leads with it — the raw stderr stays for a log."""
    store["connections"] = [_shell_conn(connect_status="connecting")]
    manager._mark_connect_failed("n1", REAL_CLOSED_STDOUT)
    row = store["connections"][0]
    assert row["connect_error"].startswith("Windows will not let the sandbox reach something this server needs")
    assert "subprocess closed stdout" not in row["connect_error"]
    assert "Access is denied" not in row["connect_error"]   # the raw stderr is not piped to the surface
    assert svc.launch_state(row)["state"] == "needs_host"    # the state is unchanged by the copy


def test_a_server_failures_error_is_left_exactly_as_it_arrived(store):
    # No host finding, so no cause to lead with: the error a surface shows is the server's own, unchanged.
    store["connections"] = [_shell_conn(connect_status="connecting")]
    server_err = "n1: subprocess closed stdout\nServer stderr:\nModuleNotFoundError: No module named 'mcp'"
    manager._mark_connect_failed("n1", server_err)
    assert store["connections"][0]["connect_error"] == server_err


def test_a_health_check_that_finds_the_sandbox_refused_the_start_offers_the_host(store, monkeypatch):
    """The failure the app showed for open-computer-use arrives as a process exit, not a refused spawn, and a health
    check is as good a witness as the first connect: both must leave the same evidence."""
    store["connections"] = [_shell_conn(connect_status="failed", connect_error=REAL_CLOSED_STDOUT)]

    def refuse(conn, pooled=True):
        raise RuntimeError(REAL_CLOSED_STDOUT)

    monkeypatch.setattr(manager, "_client_for", refuse)
    assert manager.health_check("n1")["ok"] is False
    row = store["connections"][0]
    assert row["connect_error"] == REAL_CLOSED_STDOUT
    assert row["sandbox"]["runtime"]["host_reason"]
    assert svc.launch_state(row)["state"] == "needs_host"


def test_a_health_check_failure_that_is_the_servers_own_writes_no_finding(store, monkeypatch):
    store["connections"] = [_shell_conn(connect_status="healthy")]

    def crash(conn, pooled=True):
        raise RuntimeError("n1: subprocess closed stdout\nServer stderr:\nModuleNotFoundError: No module named 'x'")

    monkeypatch.setattr(manager, "_client_for", crash)
    assert manager.health_check("n1")["ok"] is False
    assert "runtime" not in store["connections"][0]["sandbox"]
    assert svc.launch_state(store["connections"][0])["state"] == "failed"


class _FakeClient:
    def __init__(self):
        self.closed = False

    def server_info(self):
        return {}

    def close(self):
        self.closed = True


def test_a_health_check_leaves_a_pooled_stdio_server_running(store, monkeypatch):
    """The pool owns a stdio server's process. A ping that closed it would kill the process under any other caller
    using it at the same moment (a second ping, a tool call) and make the next ping spawn it all over again."""
    store["connections"] = [_shell_conn(connect_status="healthy")]
    client = _FakeClient()
    monkeypatch.setattr(manager, "_client_for", lambda conn, pooled=True: client)
    assert manager.health_check("n1")["ok"] is True
    assert client.closed is False


def test_a_health_check_still_closes_a_client_it_owns(store, monkeypatch):
    store["connections"] = [_shell_conn(transport="http", url="https://example.invalid/mcp", connect_status="healthy")]
    client = _FakeClient()
    monkeypatch.setattr(manager, "_client_for", lambda conn, pooled=True: client)
    assert manager.health_check("n1")["ok"] is True
    assert client.closed is True


def test_a_running_contained_server_is_connected_and_a_host_server_waits_for_its_dialog(store):
    contained = _shell_conn(id="c", connect_status="healthy", connect_error=None)
    host = _shell_conn(id="h", command="npx", args=["-y", "chrome-devtools-mcp@1.0.0"], connect_status=None)
    assert svc.launch_state(contained)["state"] == "connected"
    state = svc.launch_state(host)
    assert state["state"] == "needs_host"


def test_a_runtime_finding_for_a_script_server_is_seen_by_the_host_step(store, tmp_path):
    # The folder is hashed once per lookup; a stale name here would make the row offer a sandbox review for a server
    # the sandbox provably cannot run, and the host start would refuse it too.
    folder = tmp_path / "srv"
    folder.mkdir()
    (folder / "server.py").write_text("print(1)")
    conn = {"id": "p1", "transport": "stdio", "command": sys.executable, "args": ["server.py"],
            "cwd": str(folder), "env": {}, "name": "script", "enabled": True, "connect_error": "Access is denied."}
    store["connections"] = [conn]
    assert svc.record_needs_host("p1", "Access is denied.")
    row = store["connections"][0]
    assert svc.launch_state(row)["state"] == "needs_host"
    preview = svc.preview(row)
    assert preview["contained"] is False
    assert preview["launch"] == svc.launch_state(row)


def test_a_connection_awaiting_review_has_the_same_preview_and_row_state(store, monkeypatch):
    conn = _shell_conn(connect_status=None)
    monkeypatch.setattr(svc, "approval_is_current", lambda _conn: False)
    store["connections"] = [conn]

    preview = svc.preview(conn)

    assert preview["launch"] == svc.launch_state(conn)
    assert preview["launch"]["state"] == "needs_review"


def test_host_policy_without_an_admin_exception_is_blocked_in_the_launch_model(store, monkeypatch):
    from sandbox import policy
    from mcp import consent

    conn = _shell_conn(command="npx", args=["chrome-devtools-mcp"], connect_status=None)
    store["connections"] = [conn]
    monkeypatch.setattr(policy, "load_policy", lambda: policy.Policy(host_mcp_user_consent=False))
    monkeypatch.setattr(consent, "resolve_binary", lambda _command: Path("/opt/npx"))
    monkeypatch.setattr(consent, "administrator_override_error", lambda _conn, _binary: "Administrator exception required.")
    monkeypatch.setattr(consent, "have_key", lambda: True)
    monkeypatch.setattr(svc, "has_host_consent", lambda _conn: False)

    preview = svc.preview(conn)
    row_state = svc.launch_state(conn)

    assert row_state["state"] == "blocked"
    assert row_state["reason"] == "Administrator exception required."
    assert row_state["host_consent_available"] is False
    assert preview["launch"] == row_state


def test_a_host_only_preview_matches_row_when_admin_exception_is_available(store, monkeypatch):
    from sandbox import policy
    from mcp import consent

    conn = _shell_conn(command="npx", args=["chrome-devtools-mcp"], connect_status=None)
    store["connections"] = [conn]
    monkeypatch.setattr(policy, "load_policy", lambda: policy.Policy(host_mcp_user_consent=False))
    monkeypatch.setattr(consent, "resolve_binary", lambda _command: Path("/opt/npx"))
    monkeypatch.setattr(consent, "administrator_override_error", lambda _conn, _binary: "")
    monkeypatch.setattr(consent, "have_key", lambda: True)
    monkeypatch.setattr(svc, "has_host_consent", lambda _conn: False)

    preview = svc.preview(conn)
    row_state = svc.launch_state(conn)

    assert row_state["state"] == "needs_host"
    assert preview["launch"] == row_state
    assert preview["launch"]["host_consent_available"] is True


def test_the_listing_carries_the_launch_state_for_every_stdio_row(monkeypatch):
    # list_with_status is the one read the Settings list and the Apps section both use; the state is computed once,
    # there, and not re-derived by a reader from sandbox_approved or a name.
    conn = _shell_conn()
    monkeypatch.setattr(manager, "_load_connections", lambda: [conn])
    monkeypatch.setattr(manager.shared, "MCP_TOOL_DIAGNOSTICS", {})
    rows = manager.list_with_status()
    row = rows[0]
    assert row["launch"]["state"] in svc.LAUNCH_PRECEDENCE
    assert "host_consent_available" in row["launch"]


# ── Inline consent card signal ─────────────────────────────────────────────────────

def test_client_for_propagates_startrefused_needs_host(monkeypatch):
    """_client_for raises StartRefused(needs_host_consent=True) when start_client does,
    so the tool-call handler can detect it and set _mcp_needs_host on the error dict."""
    from marketplace.mcp_service import StartRefused

    refused = StartRefused("needs host on this computer", needs_host_consent=True)
    monkeypatch.setattr("marketplace.mcp_service.start_client",
                        lambda c, pooled=True: _do_raise(refused))

    def _do_raise(exc):
        raise exc

    from mcp import manager as _mgr
    conn = {"id": "t1", "transport": "stdio", "command": "npx", "args": ["-y", "test"], "env": {}, "name": "test"}

    with pytest.raises(StartRefused) as excinfo:
        _mgr._client_for(conn, pooled=True)
    assert excinfo.value.needs_host_consent, "StartRefused should carry needs_host_consent"


def test_client_for_does_not_falsely_flag_normal_errors(monkeypatch):
    """A RuntimeError that is NOT StartRefused and NOT a sandbox failure does NOT
    carry needs_host_consent — the error dict would not set _mcp_needs_host."""
    from marketplace.mcp_service import StartRefused

    # A normal crash like a missing module — should not flag as needs_host
    normal = RuntimeError("ModuleNotFoundError: No module named 'mcp'")
    monkeypatch.setattr("marketplace.mcp_service.start_client",
                        lambda c, pooled=True: _do_raise(normal))

    def _do_raise(exc):
        raise exc

    from mcp import manager as _mgr
    conn = {"id": "t2", "transport": "stdio", "command": "uvx", "args": ["test"], "env": {}}

    with pytest.raises(RuntimeError) as excinfo:
        _mgr._client_for(conn, pooled=True)
    # This RuntimeError is NOT a StartRefused
    assert not isinstance(excinfo.value, StartRefused)
