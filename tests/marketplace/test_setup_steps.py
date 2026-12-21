import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from marketplace import mcp_service


def _conn(**extra):
    conn = {
        "id": "c1", "name": "srv", "transport": "stdio", "enabled": False,
        "command": "npx", "args": ["-y", "x"], "env": {}, "server_dir": "/tmp/s",
        "cached_tools": [],
    }
    conn.update(extra)
    return conn


def _runtime_finding(conn):
    """A finding bound to this connection's exact launch, as record_needs_host writes it: the sandbox was tried on this
    server and could not run it, so it is a host server now even though its kind is containable."""
    from mcp.containment import launch_fields

    return {"host_reason": "The sandbox is not allowed to reach something this server needs.",
            "error": "Access is denied", "launch": launch_fields(conn, mcp_service.server_dir_name(conn))}


def test_a_plugin_server_waiting_for_secrets_lists_secrets_as_the_current_step():
    conn = _conn(missing_secrets=["API_KEY"])
    steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["review", "secrets", "start"]
    assert [s["state"] for s in steps] == ["pending", "current", "pending"]


def test_a_prepared_server_needing_review_lists_review_then_prepare():
    conn = _conn(launch_deps={"dependencies": ["fastmcp"], "python": ">=3.11,<3.13"})
    steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["review", "prepare", "start"]
    assert [s["state"] for s in steps] == ["current", "pending", "pending"]


def test_a_connected_server_lists_every_step_done():
    conn = _conn(enabled=True, cached_tools=[{"name": "t"}],
                 sandbox={"approval": {"digest": "sha256:x"}, "baseline": {"content": "sha256:y"}})
    with mock.patch.object(mcp_service, "approval_is_current", return_value=True):
        steps = mcp_service.setup_steps(conn)
    assert {s["state"] for s in steps} == {"done"}
    assert steps[-1]["key"] == "start"


def test_a_server_the_sandbox_failed_offers_the_host_step_not_review():
    """Defect 1: a stored runtime finding makes this a host server (launch_state is needs_host), so the stepper must
    offer Allow-on-this-computer, judged by `effective`, not by the kind alone (`classify` would say contained)."""
    conn = _conn()
    conn["sandbox"] = {"runtime": _runtime_finding(conn)}
    # Sanity: the row really is a host server now.
    assert mcp_service.launch_state(conn)["state"] == mcp_service.LAUNCH_NEEDS_HOST
    steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["host", "start"]
    assert steps[0]["state"] == "current"


def test_a_just_consented_host_server_shows_the_host_step_done_before_it_connects():
    """Defect 2: consent is stored before the server connects, so a host server that granted consent but has not
    connected yet must read host=done (by has_host_consent), with start still current. The host step's done-state is
    the stored consent, not `_is_on`; a server mid-connect is not "on" yet, which would loop the Allow step."""
    conn = _conn(enabled=False, connect_status="connecting")
    from mcp.containment import Containment

    host_only = Containment(False, "it runs a local server on a port, which the sandbox can't make reachable.")
    with mock.patch.object(mcp_service, "effective", return_value=host_only), \
            mock.patch.object(mcp_service, "has_host_consent", return_value=True), \
            mock.patch.object(mcp_service, "_is_on", return_value=False):
        steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["host", "start"]
    assert steps[0]["state"] == "done"        # consent recorded (has_host_consent), not _is_on
    assert steps[1]["state"] == "current"     # start still to do


def test_an_approval_that_is_no_longer_current_puts_the_user_back_on_the_review_step():
    """The row says needs_review when the stored approval does not match the server as it is now. The stepper must
    agree: Allow is the step to do, not a finished step followed by a Start that is refused."""
    conn = _conn(sandbox={"approval": {"digest": "sha256:old"}})
    with mock.patch.object(mcp_service, "approval_is_current", return_value=False):
        assert mcp_service.launch_state(conn)["state"] == mcp_service.LAUNCH_NEEDS_REVIEW
        steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["review", "start"]
    assert [s["state"] for s in steps] == ["current", "pending"]


def test_a_prepare_that_failed_in_the_background_shows_its_reason_when_the_dialog_opens_again(monkeypatch):
    # "Close, keep going in the background" then a failed build: reopening must say why, not offer a blank Prepare.
    conn = _conn(launch_deps={"dependencies": ["fastmcp"]}, sandbox={"approval": {"digest": "sha256:x"}})
    monkeypatch.setattr(mcp_service, "_PREPARE_JOBS", {
        "old": {"id": "old", "connection_id": "c1", "state": "done", "error": "", "seq": 1},
        "new": {"id": "new", "connection_id": "c1", "state": "failed", "error": "No matching distribution", "seq": 2},
    })
    with mock.patch.object(mcp_service, "approval_is_current", return_value=True):
        steps = mcp_service.setup_steps(conn)
    prepare = next(s for s in steps if s["key"] == "prepare")
    assert prepare == {"key": "prepare", "state": "failed", "detail": "No matching distribution"}
    assert steps[-1]["state"] == "pending"


def test_a_retried_prepare_no_longer_shows_the_old_failure(monkeypatch):
    conn = _conn(launch_deps={"dependencies": ["fastmcp"]}, sandbox={"approval": {"digest": "sha256:x"}})
    monkeypatch.setattr(mcp_service, "_PREPARE_JOBS", {
        "old": {"id": "old", "connection_id": "c1", "state": "failed", "error": "boom", "seq": 1},
        "new": {"id": "new", "connection_id": "c1", "state": "running", "error": "", "seq": 2},
    })
    with mock.patch.object(mcp_service, "approval_is_current", return_value=True):
        steps = mcp_service.setup_steps(conn)
    assert next(s for s in steps if s["key"] == "prepare")["state"] == "current"
