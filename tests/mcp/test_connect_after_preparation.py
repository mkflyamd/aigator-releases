"""A server prepared through the review step is started afterwards, and its tools are registered.

Preparing builds `deps/` and stores the baseline but never starts the server, so before this the row stayed disabled
with no tools: the review closed on a prepared-but-never-connected connection. These tests pin the connect that runs
after preparation and the route that fires it."""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import manager
from marketplace import mcp_service


def _prepared_conn(**extra):
    conn = {
        "id": "plugin:snowflake-mcp:snowflake-mcp",
        "name": "snowflake-mcp",
        "transport": "stdio",
        "enabled": False,
        "connect_status": "needs_approval",
        "command": "uv",
        "args": ["run", "--no-project", "scripts/main.py"],
        "env": {},
        "cwd": r"C:\Users\me\.gator\skills\snowflake-mcp",
        "plugin_id": "snowflake-mcp",
        "server_dir": r"C:\Users\me\.gator\skills\snowflake-mcp",
        "launch_deps": {"dependencies": ["fastmcp"], "python": ">=3.11,<3.13"},
        "sandbox": {"approval": {"digest": "sha256:approved"}, "baseline": {"content": "sha256:built"}},
        "cached_tools": [],
    }
    conn.update(extra)
    return conn


@pytest.fixture
def connect_calls(monkeypatch):
    """Record the entry the background connect is handed, and mark it 'connecting' the way the async path does."""
    seen = []
    records = {"conn": None}

    def fake_add_or_update(entry):
        seen.append(entry)
        # The async path persists a 'connecting' record straight away; mirror that so a caller can observe it.
        records["conn"]["connect_status"] = "connecting"
        return {"ok": True, "id": entry["connection_id"], "status": "connecting"}

    monkeypatch.setattr(manager, "add_or_update", fake_add_or_update)
    monkeypatch.setattr(manager, "_load_connections", lambda: [records["conn"]] if records["conn"] else [])
    return SimpleNamespace(calls=seen, records=records)


def test_connects_a_prepared_approved_server_and_keeps_its_launch_fields(monkeypatch, connect_calls):
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda conn: True)
    connect_calls.records["conn"] = _prepared_conn()

    result = manager.connect_after_preparation("plugin:snowflake-mcp:snowflake-mcp")

    assert result["ok"] is True
    entry = connect_calls.calls[0]
    assert entry["connection_id"] == "plugin:snowflake-mcp:snowflake-mcp"
    assert entry["transport"] == "stdio"
    assert entry["command"] == "uv"
    assert entry["cwd"] == r"C:\Users\me\.gator\skills\snowflake-mcp"
    # The rebuilt record must keep ownership and the prepared launch, or add_or_update would re-probe an unprepared
    # server and the start would be refused for a missing baseline.
    assert entry["plugin_id"] == "snowflake-mcp"
    assert entry["launch_deps"]["python"] == ">=3.11,<3.13"
    assert entry["sandbox"]["baseline"]["content"] == "sha256:built"


def test_refuses_to_connect_without_a_current_approval(monkeypatch, connect_calls):
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda conn: False)
    connect_calls.records["conn"] = _prepared_conn(sandbox={})

    result = manager.connect_after_preparation("plugin:snowflake-mcp:snowflake-mcp")

    assert result["ok"] is False
    assert "approval" in result["error"].lower()
    assert connect_calls.calls == []  # nothing was started


def test_an_unknown_or_non_stdio_connection_is_not_connected(connect_calls):
    connect_calls.records["conn"] = None
    assert manager.connect_after_preparation("nope")["ok"] is False

    connect_calls.records["conn"] = {"id": "mcp-http", "transport": "http", "enabled": True}
    assert manager.connect_after_preparation("mcp-http")["ok"] is False
    assert connect_calls.calls == []


def test_does_not_start_a_second_connect_while_one_is_running(monkeypatch, connect_calls):
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda conn: True)
    connect_calls.records["conn"] = _prepared_conn(connect_status="connecting")

    result = manager.connect_after_preparation("plugin:snowflake-mcp:snowflake-mcp")

    assert result["status"] == "connecting"
    assert connect_calls.calls == []


def test_an_edit_hands_the_stored_id_to_the_sandbox_that_plans_from_it(monkeypatch):
    """A prepared server's sandbox plans its container and deps folder from the record id. An edit used to build a
    provisional without it, so the start failed with KeyError: 'id' — the server could not be reconnected after its
    first stop."""
    captured = {}

    def fake_async(entry, skill_id, name, provisional):
        captured["provisional"] = provisional
        return {"ok": True, "id": skill_id, "status": "connecting"}

    conn = _prepared_conn()
    monkeypatch.setattr(manager, "_load_connections", lambda: [conn])
    monkeypatch.setattr(manager, "_add_or_update_stdio_async", fake_async)

    manager.add_or_update({
        "transport": "stdio",
        "command": conn["command"],
        "args": conn["args"],
        "env": conn["env"],
        "cwd": conn["cwd"],
        "connection_id": conn["id"],
    })

    assert captured["provisional"]["id"] == conn["id"]


def test_an_edit_carries_the_fields_the_form_cannot_send(monkeypatch):
    """The Edit dialog sends command/args/env/name and nothing else. An edited prepared server must keep its
    ownership, prepared launch and script folder — dropping them changed the server's identity, voided its approval
    (needs_approval) and made the start run uv on the host instead of the prepared venv."""
    captured = {}

    def fake_async(entry, skill_id, name, provisional):
        captured["provisional"] = provisional
        return {"ok": True, "id": skill_id, "status": "connecting"}

    conn = _prepared_conn()
    monkeypatch.setattr(manager, "_load_connections", lambda: [conn])
    monkeypatch.setattr(manager, "_add_or_update_stdio_async", fake_async)

    manager.add_or_update({
        "transport": "stdio",
        "command": conn["command"],
        "args": conn["args"],
        "env": {},
        "name": "snowflake-mcp",
        "connection_id": conn["id"],
    })

    p = captured["provisional"]
    assert p["plugin_id"] == "snowflake-mcp"
    assert p["launch_deps"]["python"] == ">=3.11,<3.13"
    assert p["server_dir"] == conn["server_dir"]
    assert p["cwd"] == conn["cwd"]  # part of the launch digest: dropping it silently voided the approval
    assert p["sandbox"]["approval"]["digest"] == "sha256:approved"


# ── The route fires it after a successful preparation ────────────────────────────────────────────────────

def _route_client(monkeypatch, *, prepare_ok=True, launch_deps=True, calls=None):
    from fastapi.testclient import TestClient

    from app import app
    from routes import mcp_routes
    import security

    conn = _prepared_conn(id="mcp-x") if launch_deps else {"id": "mcp-x", "transport": "stdio", "command": "python"}
    monkeypatch.setattr(mcp_routes, "_load_connections", lambda: [conn])
    monkeypatch.setattr(security, "_SHELL_KEY", "aigator-fake-api-key")
    monkeypatch.setattr(mcp_service, "prepare", lambda c, progress=None: mcp_service.Result(prepare_ok, (c["id"],), "" if prepare_ok else "nope"))
    monkeypatch.setattr(mcp_routes, "_connect_after_preparation", lambda cid: calls.append(cid))
    headers = {
        "X-CSRF-Token": security.get_csrf_token("testserver"),
        "X-AIGator-Shell-Key": "aigator-fake-api-key",
    }
    return TestClient(app, headers=headers)


def _wait(calls):
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)


def test_prepare_route_starts_the_prepared_server(monkeypatch):
    calls = []
    client = _route_client(monkeypatch, launch_deps=True, calls=calls)
    r = client.post("/api/config/mcp/mcp-x/sandbox/prepare")
    assert r.status_code == 200
    # The route returns a job id at once; the start runs in the worker once the build succeeds.
    assert r.json()["job"]
    _wait(calls)
    assert calls == ["mcp-x"]


def test_prepare_route_does_not_connect_when_preparation_failed(monkeypatch):
    calls = []
    client = _route_client(monkeypatch, prepare_ok=False, calls=calls)
    r = client.post("/api/config/mcp/mcp-x/sandbox/prepare")
    # The request returns the job id; the failure surfaces on the job's status, and the server is never started.
    assert r.status_code == 200
    job = r.json()["job"]
    deadline = time.monotonic() + 5
    state = "running"
    while state == "running" and time.monotonic() < deadline:
        state = client.get(f"/api/config/mcp/mcp-x/sandbox/prepare/{job}").json()["state"]
        time.sleep(0.01)
    assert state == "failed"
    assert calls == []


def test_prepare_route_connects_a_server_with_nothing_to_prepare(monkeypatch):
    calls = []
    client = _route_client(monkeypatch, launch_deps=False, calls=calls)
    assert client.post("/api/config/mcp/mcp-x/sandbox/prepare").status_code == 200
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == ["mcp-x"]


def test_a_host_server_with_stored_host_consent_connects_without_a_contained_approval(monkeypatch, connect_calls):
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda conn: False)
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda conn: True)
    connect_calls.records["conn"] = _prepared_conn(sandbox={"host_consent": {"digest": "sha256:host"}})

    result = manager.connect_after_preparation("plugin:snowflake-mcp:snowflake-mcp")

    assert result["ok"] is True
    assert len(connect_calls.calls) == 1


def _found_host_conn():
    from mcp import containment as ct
    conn = {"id": "mcp-open-computer-use", "name": "open-computer-use", "transport": "stdio", "enabled": False,
            "command": "open-computer-use", "args": ["mcp"], "env": {}, "sandbox": {}}
    conn["sandbox"]["runtime"] = {"host_reason": "Windows will not let the sandbox reach something this server needs.",
                                  "error": "x", "launch": ct.launch_fields(conn, None), "at": "then"}
    return conn


def test_a_server_the_sandbox_could_not_run_connects_once_the_user_has_allowed_the_host(monkeypatch):
    """Allow stores the consent and starts the server through this connect. It used to read the server as containable
    (the stored finding was ignored on a start), ask for the sandbox review and leave the row disabled with no tools
    and nothing registered for the slash menu."""
    monkeypatch.setattr(manager, "_load_connections", lambda: [_found_host_conn()])
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda conn: True)
    assert manager._consent_needed(_found_host_conn(), starting=True) == ""


def test_the_same_server_without_the_users_consent_still_asks_for_the_host_approval(monkeypatch):
    monkeypatch.setattr(manager, "_load_connections", lambda: [_found_host_conn()])
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda conn: False)
    assert "run on this computer" in manager._consent_needed(_found_host_conn(), starting=True)


def test_a_connect_the_previous_run_never_finished_is_not_left_connecting_forever(monkeypatch):
    """The connect worker is a thread of the backend, so a record saved as 'connecting' by an earlier run has no worker.
    Left alone it shows 'connecting' for ever and the 'already in progress' guard refuses every new attempt."""
    stored = [_prepared_conn(connect_status="connecting"), _prepared_conn(id="other", connect_status="healthy", enabled=True)]
    monkeypatch.setattr(manager, "_load_connections", lambda: [dict(c) for c in stored])
    monkeypatch.setattr(manager, "_save_connections", lambda conns: stored.__setitem__(slice(None), conns))

    manager.load_all_from_cache()

    snowflake, other = stored
    assert snowflake["connect_status"] == "failed"
    assert snowflake["enabled"] is False
    assert "closed before" in snowflake["connect_error"]
    assert other["connect_status"] == "healthy"


def test_an_edit_that_changes_the_launch_is_judged_as_edited_not_as_stored(monkeypatch):
    """The form's edit carries the stored approval onto the edited command. Judging the stored record instead of the
    edited one would find its own approval current and start the changed launch without a review."""
    from mcp import containment

    stored = _prepared_conn(args=["run", "a"])
    monkeypatch.setattr(manager, "_load_connections", lambda: [stored])
    monkeypatch.setattr(mcp_service, "policy_error", lambda c: "")
    monkeypatch.setattr(containment, "effective", lambda c, name: SimpleNamespace(contained=True))
    monkeypatch.setattr(mcp_service, "approval_is_current", lambda c: c["args"] == ["run", "a"])
    monkeypatch.setattr(manager, "_can_probe", lambda c: False)

    assert manager._consent_needed(dict(stored), starting=True) == ""
    assert "approval" in manager._consent_needed(dict(stored, args=["run", "b"]), starting=True)


# ── An edit form is filled from masked hints; leaving a field alone must not store the mask ──────────────

def test_an_unchanged_masked_field_keeps_the_stored_secret_and_a_typed_value_replaces_it():
    existing = {
        "transport": "stdio",
        "command": "uv",
        "args": ["run", "--api-key", "sk-secret-abcd", "main.py"],
        "env": {"TOKEN": "tok-secret-wxyz", "REGION": "us"},
    }
    entry = {
        "transport": "stdio",
        "command": "uv",
        "args": ["run", "--api-key", manager._mask_secret("sk-secret-abcd"), "main.py"],
        "env": {"TOKEN": manager._mask_secret("tok-secret-wxyz"), "REGION": "eu"},
    }
    out = manager._keep_stored_where_unchanged(entry, existing)
    assert out["args"] == existing["args"]
    assert out["env"] == {"TOKEN": "tok-secret-wxyz", "REGION": "eu"}


def test_a_changed_or_moved_masked_arg_is_not_restored_from_the_wrong_slot():
    existing = {"transport": "stdio", "command": "uv", "args": ["--token", "aaaa-1111"], "env": {}}
    entry = {"transport": "stdio", "command": "uv", "args": ["--token", "bbbb-2222"], "env": {}}
    assert manager._keep_stored_where_unchanged(entry, existing)["args"] == ["--token", "bbbb-2222"]


def test_an_unchanged_masked_url_and_header_keep_the_stored_values():
    existing = {
        "transport": "http",
        "url": "https://host/mcp?api_key=real-key-abcd",
        "extra_headers": {"x-api-key": "header-secret-9999"},
    }
    entry = {
        "transport": "http",
        "url": manager._url_hint(existing["url"]),
        "headers": {"x-api-key": manager._mask_secret("header-secret-9999")},
    }
    out = manager._keep_stored_where_unchanged(entry, existing)
    assert out["url"] == existing["url"]
    assert out["headers"] == {"x-api-key": "header-secret-9999"}
