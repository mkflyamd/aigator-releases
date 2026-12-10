"""A contained server that says "I need your browser to sign in" is the sandbox's doing, and the answer is the host
offer: the same stored finding, the same needs_host state and the same dialog as any other sandbox refusal.

The sandbox cannot open the user's browser, and the host cannot reach a listener inside the container, so the server
returns a normal result that says a login is pending and nothing ever opens. The signal is a successful result, so it
is read from the result and written as a finding; the tool result the model sees is left exactly as the server wrote it."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from unittest.mock import MagicMock, patch

import pytest

import shared
from mcp import containment as ct
from mcp import manager
from marketplace import mcp_service as svc

PENDING = json.dumps({
    "status": "browser_login_pending",
    "account": "example-account",
    "user": "someone@example.com",
    "instruction": "A browser window should open to sign in.",
})


@pytest.mark.parametrize("raw", [
    PENDING,
    json.dumps({"status": "BROWSER_LOGIN_PENDING"}),
    json.dumps({"status": "browser_auth_pending", "detail": "x"}),
    json.dumps({"status": " browser_login_pending "}),
])
def test_a_pending_browser_login_is_recognised(raw):
    hit = ct.detect_browser_login(raw)
    assert hit is not None
    assert hit.reason
    assert "browser" in hit.reason.lower()
    assert hit.error_text


@pytest.mark.parametrize("raw", [
    json.dumps({"status": "connected", "account": "example-account"}),
    json.dumps({"status": "ok", "rows": [1, 2, 3]}),
    json.dumps({"results": ["the words browser_login_pending appear in a value, not as the status"]}),
    json.dumps(["browser_login_pending"]),
    json.dumps({"status": 5}),
    # Google's own sign-in prompt is a link for the user to click, not a window the server opens.
    "ACTION REQUIRED: https://accounts.google.com/o/oauth2/auth?client_id=x&scope=y",
    "plain text result",
    "{not json",
    "",
    None,
])
def test_anything_else_is_not_a_browser_login(raw):
    assert ct.detect_browser_login(raw) is None


def test_a_result_already_decoded_is_read_too():
    assert ct.detect_browser_login({"status": "browser_login_pending"}) is not None
    assert ct.detect_browser_login({"status": "connected"}) is None


# ── the finding ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def stored_reviews(monkeypatch):
    monkeypatch.setattr(svc, "approval_is_current", lambda conn: True)
    monkeypatch.setattr(svc, "has_host_consent", lambda conn: False)


@pytest.fixture
def store(monkeypatch):
    state = {"connections": []}
    monkeypatch.setattr(manager, "_load_connections", lambda: [dict(c) for c in state["connections"]])
    monkeypatch.setattr(manager, "_save_connections",
                        lambda conns: state.__setitem__("connections", [dict(c) for c in conns]))
    return state


def _conn(**kw):
    base = {"id": "sf", "transport": "stdio", "command": "python", "args": ["main.py"], "env": {},
            "name": "snowflake", "enabled": True, "connect_status": "connected",
            "sandbox": {"approval": {"digest": "sha256:review"}}}
    base.update(kw)
    return base


def test_a_given_reason_is_stored_as_the_finding_and_binds_to_the_launch(store):
    store["connections"] = [_conn()]
    assert svc.record_needs_host("sf", "status=browser_login_pending", reason="It signs in through your browser.")
    row = store["connections"][0]
    finding = row["sandbox"]["runtime"]
    assert finding["host_reason"] == "It signs in through your browser."
    assert finding["launch"] == ct.launch_fields(row, svc.server_dir_name(row))
    assert svc.launch_state(row)["state"] == "needs_host"


def test_the_finding_leaves_the_review_as_it_was(store):
    store["connections"] = [_conn()]
    svc.record_needs_host("sf", "x", reason="It signs in through your browser.")
    assert store["connections"][0]["sandbox"]["approval"] == {"digest": "sha256:review"}


def test_a_given_reason_is_still_never_written_for_a_host_server_by_kind(store):
    store["connections"] = [_conn(id="w1", preset=True, url="http://127.0.0.1:8080/mcp")]
    assert svc.record_needs_host("w1", "x", reason="It signs in through your browser.") is False
    assert "runtime" not in (store["connections"][0].get("sandbox") or {})


def test_a_superseded_attempt_writes_nothing_even_with_a_given_reason(store):
    store["connections"] = [_conn()]
    assert svc.record_needs_host("sf", "x", reason="r", should_record=lambda: False) is False
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_without_a_reason_the_failure_text_is_still_classified(store):
    store["connections"] = [_conn()]
    assert svc.record_needs_host("sf", "ModuleNotFoundError: no module") is False


# ── the tool call ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def handler(monkeypatch, store):
    monkeypatch.setattr(shared, "TOOL_DISPATCH", {})
    monkeypatch.setattr(shared, "TOOLS", [])
    monkeypatch.setattr(shared, "TOOL_STATUS", {})
    monkeypatch.setattr(shared, "SKILL_TOOLS_MAP", {})
    monkeypatch.setattr(shared, "MCP_TOOL_CLASSIFIERS", {}, raising=False)
    conn = _conn(cached_tools=[{"name": "snowflake_connect", "description": "d",
                                "input_schema": {"type": "object", "properties": {}}}])
    store["connections"] = [conn]
    manager._register(conn)
    alias = next(iter(shared.SKILL_TOOLS_MAP["sf"]))
    return shared.TOOL_DISPATCH[alias]


def _call(handler, raw):
    client = MagicMock()
    client.call.return_value = raw
    with patch("mcp.manager._client_for", return_value=client):
        return handler()


def test_a_contained_server_that_needs_the_browser_is_offered_the_host(handler, store):
    result = _call(handler, PENDING)
    row = store["connections"][0]
    assert row["sandbox"]["runtime"]["host_reason"]
    assert svc.launch_state(row)["state"] == "needs_host"
    assert result["error"] and "sandbox cannot open your web browser" in result["error"]


def test_the_sandboxed_process_waiting_on_the_login_is_released(handler, store, monkeypatch):
    stopped = []
    monkeypatch.setattr(svc, "stop", lambda conn: stopped.append(conn["id"]))
    _call(handler, PENDING)
    assert stopped == ["sf"]


def test_a_connected_result_writes_nothing(handler, store):
    _call(handler, json.dumps({"status": "connected"}))
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_a_server_already_running_on_the_host_is_never_moved_again(handler, store):
    """With a finding the server runs on the host, where the browser does open and "pending" is only the user being
    mid-login. Writing another finding then would be wrong; it must be left exactly as it is."""
    store["connections"][0]["sandbox"]["runtime"] = {
        "host_reason": "earlier", "error": "e",
        "launch": ct.launch_fields(store["connections"][0], svc.server_dir_name(store["connections"][0])),
        "at": "then",
    }
    before = json.dumps(store["connections"][0]["sandbox"], sort_keys=True)
    _call(handler, PENDING)
    assert json.dumps(store["connections"][0]["sandbox"], sort_keys=True) == before


def test_a_failure_to_record_never_breaks_the_tool_result(handler, store, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(svc, "record_needs_host", boom)
    result = _call(handler, PENDING)
    assert "sandbox cannot open your web browser" in result.get("error", "") or result == {"result": PENDING}


# ── a sandbox crash mid-call ────────────────────────────────────────────────────────────────────────────────

def _crash(handler, error):
    client = MagicMock()
    client.call.side_effect = RuntimeError(error)
    with patch("mcp.manager._client_for", return_value=client):
        return handler()


def test_a_sandbox_crash_mid_call_stores_the_finding_before_offering_the_host(handler, store):
    """The card's Allow stores consent against the stored finding; a card shown without one could never succeed.

    The crash is backend-observed: the process died with a real nonzero exit (the 0xC0000142 native-module case),
    which stdio_client embeds in the raised RuntimeError as the evidence it polled itself. Free server text alone
    must not elevate to host consent (it is server-controlled); only an observed exit proves the sandbox killed it."""
    result = _crash(handler, "server.py: subprocess closed stdout (exit code 0xC0000142)\nServer stderr:\nAccess is denied.")
    row = store["connections"][0]
    assert row["sandbox"]["runtime"]["host_reason"]
    assert svc.launch_state(row)["state"] == "needs_host"
    assert result["_mcp_needs_host"] is True
    assert result["_connection_id"] == "sf"


def test_server_text_alone_mid_call_cannot_fabricate_a_host_offer(handler, store):
    """A live server writing 'Access is denied' to stderr must not create a needs_host finding: the text is
    server-controlled and proves nothing about the sandbox. Only stderr accompanied by a backend-observed process
    exit may classify as a sandbox failure."""
    result = _crash(handler, "Access is denied.")
    assert "_mcp_needs_host" not in result
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_a_server_faking_the_exit_marker_in_its_own_stderr_is_rejected(handler, store):
    """A live server can echo 'exit code 0xC0000142' on stderr (it owns everything after 'Server stderr:'). The
    marker is only evidence in the backend-generated prefix, so one buried in server text must not fabricate a
    needs_host finding or its consent card."""
    result = _crash(handler, "probe: subprocess closed stdout\nServer stderr:\nAccess is denied.\nexit code 0xC0000142")
    assert "_mcp_needs_host" not in result
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_a_generic_nonzero_exit_cannot_claim_the_loader_refusal(handler, store):
    """A server exiting 1 (or any code but the loader refusal) is server-controlled: it chose to exit. Only the
    0xC0000142 loader refusal, which the OS raises before the server's code runs, proves the sandbox refused a
    native module. A leaked 'Access is denied' stderr tail plus exit(1) must not fabricate a needs_host finding."""
    result = _crash(handler, "server.py: subprocess closed stdout (exit code 0x1)\nServer stderr:\nAccess is denied.")
    assert "_mcp_needs_host" not in result
    assert "runtime" not in store["connections"][0]["sandbox"]


def test_no_host_offer_when_the_finding_could_not_be_stored(handler, store, monkeypatch):
    monkeypatch.setattr(svc, "record_needs_host", lambda *a, **k: False)
    result = _crash(handler, "Access is denied.")
    assert "_mcp_needs_host" not in result


def test_a_server_crash_mid_call_is_not_offered_the_host(handler, store):
    result = _crash(handler, "ModuleNotFoundError: No module named 'mcp'")
    assert "_mcp_needs_host" not in result
    assert "runtime" not in store["connections"][0]["sandbox"]
