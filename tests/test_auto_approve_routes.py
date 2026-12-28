import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

import app as app_module
import secure_store
from permissions import auto_approve
from sandbox.policy import Policy
from security import get_csrf_token

HOST = "127.0.0.1:8000"


@pytest.fixture(autouse=True)
def _fresh():
    auto_approve._reset()
    yield
    auto_approve._reset()


@pytest.fixture
def api():
    with TestClient(app_module.app, base_url=f"http://{HOST}") as client:
        client.headers.update({"X-CSRF-Token": get_csrf_token(HOST)})
        yield client


def _policy(monkeypatch, **fields):
    monkeypatch.setattr(auto_approve, "load_policy", lambda: Policy(**fields))


def _state(api, context_id="tab-a"):
    return api.get("/api/auto-approve", params={"context_id": context_id}).json()


def _kind(state, kind_id):
    return next(k for k in state["kinds"] if k["id"] == kind_id)


def test_the_state_lists_every_entry_in_order(api):
    state = _state(api)
    assert [k["id"] for k in state["kinds"]] == [k.id for k in auto_approve.KINDS]
    assert state["on"] is False and state["available"] is True and state["editable"] is True
    assert _kind(state, "read") == {"id": "read", "label": "Look things up in your apps", "setting": "allow",
                                    "default": "allow", "locked": False,
                                    "description": "Search and read mail, files, tickets and pages."}
    assert all(k["description"] for k in state["kinds"] if not k["locked"])
    assert [k["label"] for k in state["kinds"] if k["locked"]] == [
        "Sending messages and invites", "Jira changes", "Connected tools that may send", "Controlling the browser",
        "Running outside the sandbox", "Connecting servers and extensions"]
    assert _kind(state, "messages")["locked"] is True and _kind(state, "messages")["setting"] == "ask"


def test_the_switch_is_per_chat(api):
    assert api.post("/api/auto-approve/session", json={"context_id": "tab-a", "on": True}).json() == {"on": True}
    assert _state(api, "tab-a")["on"] is True and _state(api, "tab-b")["on"] is False
    assert api.post("/api/auto-approve/session", json={"context_id": "tab-a", "on": False}).json() == {"on": False}
    assert _state(api, "tab-a")["on"] is False


def test_the_state_names_every_chat_that_has_it_on(api, monkeypatch):
    api.post("/api/auto-approve/session", json={"context_id": "tab-b", "on": True})
    api.post("/api/auto-approve/session", json={"context_id": "tab-a", "on": True})
    assert _state(api, "tab-c")["on_chats"] == ["tab-a", "tab-b"]
    _policy(monkeypatch, auto_approve="deny")
    assert _state(api)["on_chats"] == []


def test_the_switch_needs_a_chat(api):
    assert api.post("/api/auto-approve/session", json={"context_id": "", "on": True}).status_code == 422
    assert auto_approve.is_on("") is False


def test_an_admin_can_forbid_the_switch(api, monkeypatch):
    _policy(monkeypatch, auto_approve="deny")
    assert api.post("/api/auto-approve/session", json={"context_id": "tab-a", "on": True}).status_code == 409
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
    ("GET", "/api/auto-approve?context_id=tab-a", None),
    ("POST", "/api/auto-approve/session", {"context_id": "tab-a", "on": True}),
    ("POST", "/api/auto-approve/kinds", {"id": "shared", "setting": "allow"}),
    ("DELETE", "/api/auto-approve/kinds", None),
])
def test_the_routes_need_the_csrf_token(api, method, path, body):
    assert api.request(method, path, json=body, headers={"X-CSRF-Token": ""}).status_code == 403
    assert not auto_approve.is_on("tab-a") and auto_approve.setting("shared") == "ask"
