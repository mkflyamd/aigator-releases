import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

import app as app_module
import data_sources
import secure_store
from permissions import auto_approve
from sandbox.policy import Policy
from security import get_csrf_token

HOST = "127.0.0.1:8000"


@pytest.fixture(autouse=True)
def _fresh():
    auto_approve._reset()
    data_sources._reset()
    yield
    auto_approve._reset()
    data_sources._reset()


@pytest.fixture
def api():
    with TestClient(app_module.app, base_url=f"http://{HOST}") as client:
        client.headers.update({"X-CSRF-Token": get_csrf_token(HOST)})
        yield client


def _policy(monkeypatch, **fields):
    monkeypatch.setattr(auto_approve, "load_policy", lambda: Policy(**fields))


def _state(api):
    return api.get("/api/auto-approve").json()


def _kind(state, kind_id):
    return next(k for k in state["kinds"] if k["id"] == kind_id)


def test_the_state_lists_every_entry_in_order(api):
    state = _state(api)
    assert [k["id"] for k in state["kinds"]] == [k.id for k in auto_approve.KINDS]
    assert set(state) == {"available", "editable", "kinds"}
    assert state["available"] is True and state["editable"] is True
    assert _kind(state, "read") == {"id": "read", "label": "Look things up in your apps", "setting": "allow",
                                    "default": "allow", "locked": False,
                                    "description": "Search and read mail, files, tickets and pages."}
    assert all(k["description"] for k in state["kinds"] if not k["locked"])
    assert [k["label"] for k in state["kinds"] if k["locked"]] == [
        "Sending messages and invites", "Jira changes", "GitHub and Confluence changes", "Connected tools that may send", "Controlling the browser",
        "Running outside the sandbox", "Connecting servers and extensions"]
    assert _kind(state, "messages")["locked"] is True and _kind(state, "messages")["setting"] == "ask"


def test_the_mode_is_not_kept_on_the_server(api):
    res = api.post("/api/auto-approve/session", json={"context_id": "tab-a", "on": True})
    assert res.status_code in (404, 405)


def test_an_admin_can_forbid_the_mode(api, monkeypatch):
    _policy(monkeypatch, auto_approve="deny")
    assert _state(api)["available"] is False


def test_an_entry_can_be_changed_and_reset(api):
    assert api.post("/api/auto-approve/kinds", json={"id": "shared", "setting": "allow"}).status_code == 200
    assert api.post("/api/auto-approve/kinds", json={"id": "read", "setting": "ask"}).status_code == 200
    assert _kind(_state(api), "shared")["setting"] == "allow"
    assert api.delete("/api/auto-approve/kinds").status_code == 200
    state = _state(api)
    assert _kind(state, "shared")["setting"] == "ask" and _kind(state, "read")["setting"] == "allow"


@pytest.mark.parametrize("kind_id", ["messages", "host", "nothing"])
def test_locked_and_unknown_entries_cannot_be_changed(api, kind_id):
    assert api.post("/api/auto-approve/kinds", json={"id": kind_id, "setting": "allow"}).status_code == 404


def test_an_admin_can_lock_the_list(api, monkeypatch):
    api.post("/api/auto-approve/kinds", json={"id": "read", "setting": "ask"})
    _policy(monkeypatch, persistent_permissions="deny")
    assert _state(api)["editable"] is False
    assert api.post("/api/auto-approve/kinds", json={"id": "shared", "setting": "allow"}).status_code == 409
    assert api.delete("/api/auto-approve/kinds").status_code == 409
    assert _kind(_state(api), "read")["setting"] == "ask"


def test_reset_recovers_an_unreadable_list(api):
    secure_store.set_json("permissions/auto-approve", {"version": 99})
    assert _kind(_state(api), "read")["setting"] == "ask"
    assert api.delete("/api/auto-approve/kinds").status_code == 200
    assert _kind(_state(api), "read")["setting"] == "allow"


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/auto-approve", None),
    ("POST", "/api/auto-approve/kinds", {"id": "shared", "setting": "allow"}),
    ("DELETE", "/api/auto-approve/kinds", None),
    ("POST", "/api/auto-approve/ask-first", {"context_id": "tab-a"}),
])
def test_the_routes_need_the_csrf_token(api, method, path, body):
    assert api.request(method, path, json=body, headers={"X-CSRF-Token": ""}).status_code == 403
    assert auto_approve.setting("shared") == "ask"


def test_ask_first_takes_back_the_countdown_approvals_of_that_chat(api):
    data_sources.allow("tab-a", "data:x:read", by_countdown=True)
    data_sources.allow("tab-a", "data:y:read")
    assert api.post("/api/auto-approve/ask-first", json={"context_id": "tab-a"}).status_code == 200
    assert not data_sources.is_allowed("tab-a", "data:x:read")
    assert data_sources.is_allowed("tab-a", "data:y:read")


@pytest.mark.parametrize("path,target", [
    ("/api/browser/confirm/c1", "browser_agent.resolve_browser_confirm"),
    ("/api/failover/confirm/c1", "agent_loop.resolve_failover_consent"),
])
@pytest.mark.parametrize("countdown", [True, False])
def test_an_answered_card_says_whether_the_countdown_pressed_it(api, monkeypatch, path, target, countdown):
    seen = []
    monkeypatch.setattr(target, lambda *a, **kw: seen.append(kw["countdown"]) or True)
    body = {"scope": "tab", **({"countdown": True} if countdown else {})}
    assert api.post(path, json=body).json() == {"ok": True}
    assert seen == [countdown]


@pytest.mark.parametrize("countdown", [True, False])
def test_a_runner_approval_is_logged_with_who_pressed_it(api, caplog, countdown):
    from routes.chat import _register_dep_approval

    caplog.set_level("INFO")
    body = {"approval_id": _register_dep_approval("tab-a", ["code_runner"]), "scope": "tab"}
    body.update({"countdown": True} if countdown else {})
    assert api.post("/api/chat/approve-deps", json=body).status_code == 200
    assert f"runner approval scope=tab countdown={countdown}" in caplog.text


@pytest.mark.parametrize("countdown", [True, False])
def test_a_runner_card_says_whether_the_countdown_pressed_it(api, countdown):
    from routes.chat import _register_dep_approval

    body = {"approval_id": _register_dep_approval("tab-a", ["code_runner"]), "scope": "tab"}
    body.update({"countdown": True} if countdown else {})
    assert api.post("/api/chat/approve-deps", json=body).status_code == 200
    data_sources.revoke_countdown_grants("tab-a")
    assert data_sources.is_allowed("tab-a", "capability:code_runner") is not countdown


def test_ask_first_drops_sandbox_approvals_a_countdown_made_and_nothing_ran_yet(api):
    from sandbox import approvals

    approvals._reset()
    made = [approvals.create("tab-a", [], [], [host]) for host in ("a.com", "b.com")]
    approvals.decide(made[0].id, "tab-a", True, countdown=True)
    approvals.decide(made[1].id, "tab-a", True)
    assert api.post("/api/auto-approve/ask-first", json={"context_id": "tab-a"}).status_code == 200
    assert approvals.lookup("tab-a", [], [], ["a.com"])[0] == "none"
    assert approvals.lookup("tab-a", [], [], ["b.com"])[0] == "approved"
    approvals._reset()


def test_the_changing_routes_are_listed_as_sensitive():
    from security import SENSITIVE_ROUTES

    assert {"POST /api/auto-approve/kinds", "DELETE /api/auto-approve/kinds",
            "POST /api/auto-approve/ask-first"} <= SENSITIVE_ROUTES
