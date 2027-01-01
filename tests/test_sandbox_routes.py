import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient

import config
import sandbox
from app import app
from sandbox import approvals
from sandbox.policy import Policy
import routes.sandbox_routes as sandbox_routes


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def csrf():
    from security import get_csrf_token

    return {"X-CSRF-Token": get_csrf_token("testserver")}


@pytest.fixture(autouse=True)
def _fresh():
    approvals._reset()
    yield
    approvals._reset()


@pytest.fixture
def cfg(monkeypatch):
    store = {}

    def update(mutator):
        result = mutator(dict(store))
        store.clear()
        store.update(result if result is not None else {})
        return dict(store)

    monkeypatch.setattr(config, "load_config", lambda: dict(store))
    monkeypatch.setattr(config, "update_config", update)
    return store


def test_approve_requires_csrf(client):
    req = approvals.create("tab-1", ["C:/data"], [], [])
    r = client.post(f"/api/sandbox/requests/{req.id}/approve", json={"context_id": "tab-1"})
    assert r.status_code == 403
    assert approvals._REQUESTS[req.id].status == "pending"


def test_approve_and_deny(client, csrf):
    a = approvals.create("tab-1", ["C:/a"], [], [])
    d = approvals.create("tab-1", ["C:/d"], [], [])
    r = client.post(f"/api/sandbox/requests/{a.id}/approve", json={"context_id": "tab-1"}, headers=csrf)
    assert r.status_code == 200 and r.json() == {"ok": True, "request_id": a.id, "status": "approved", "scope": "once", "saved": False}
    r = client.post(f"/api/sandbox/requests/{d.id}/deny", json={"context_id": "tab-1"}, headers=csrf)
    assert r.json()["status"] == "denied"


def test_wrong_tab_unknown_and_repeat(client, csrf):
    a = approvals.create("tab-1", ["C:/a"], [], [])
    assert client.post(f"/api/sandbox/requests/{a.id}/approve", json={"context_id": "tab-2"}, headers=csrf).status_code == 409
    assert client.post("/api/sandbox/requests/nope/approve", json={"context_id": "tab-1"}, headers=csrf).status_code == 404
    client.post(f"/api/sandbox/requests/{a.id}/approve", json={"context_id": "tab-1"}, headers=csrf)
    assert client.post(f"/api/sandbox/requests/{a.id}/deny", json={"context_id": "tab-1"}, headers=csrf).status_code == 409


def test_expired_is_410(client, csrf):
    a = approvals.create("tab-1", ["C:/a"], [], [])
    a.created_at -= 601
    assert client.post(f"/api/sandbox/requests/{a.id}/approve", json={"context_id": "tab-1"}, headers=csrf).status_code == 410


def test_status(client, cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_level", lambda: "unavailable")
    monkeypatch.setattr(sandbox, "sandbox_unavailable_reason", lambda: "install bubblewrap")
    cfg["code_runner_sandbox"] = "off"
    r = client.get("/api/sandbox/status")
    assert r.status_code == 200
    assert r.json() == {
        "level": "unavailable", "reason": "install bubblewrap", "opted_out": True,
        "policy": {"code_runner": "enabled", "network": "ask", "filesystem": "ask", "require_sandbox": False,
                   "saved_permissions": "allow", "host_shell": "allow", "marketplace_allowed_tiers": ["Native", "Verified", "Community", "Mine"],
                   "require_pinned_installs": False, "approved_digests": None, "blocked_data_flows": [],
                   "block_bundle_stdio_mcp": False, "persistent_permissions": "allow",
                   "host_mcp_user_consent": True, "host_mcp_exceptions": [],
                   "agent_messaging": "allow", "self_chat_autosend": "allow", "auto_approve": "allow"},
    }


def test_opt_out_requires_csrf_and_round_trips(client, csrf, cfg):
    assert client.post("/api/sandbox/opt-out", json={"opted_out": True}).status_code == 403
    assert "code_runner_sandbox" not in cfg
    assert client.post("/api/sandbox/opt-out", json={"opted_out": True}, headers=csrf).json() == {"ok": True, "opted_out": True}
    assert cfg["code_runner_sandbox"] == "off"
    client.post("/api/sandbox/opt-out", json={"opted_out": False}, headers=csrf)
    assert "code_runner_sandbox" not in cfg


def test_opt_out_refused_when_policy_requires_sandbox(client, csrf, cfg, monkeypatch):
    monkeypatch.setattr(sandbox_routes, "load_policy", lambda: Policy(require_sandbox=True))
    r = client.post("/api/sandbox/opt-out", json={"opted_out": True}, headers=csrf)
    assert r.status_code == 409
    assert "code_runner_sandbox" not in cfg


def test_opt_out_is_not_patchable_through_generic_config_route():
    assert "code_runner_sandbox" not in config.PATCHABLE_CONFIG_KEYS


def test_status_opted_out_is_effective_value(client, cfg, monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_level", lambda: "unavailable")
    monkeypatch.setattr(sandbox, "sandbox_unavailable_reason", lambda: "x")
    monkeypatch.setattr(sandbox_routes, "load_policy", lambda: Policy(require_sandbox=True))
    cfg["code_runner_sandbox"] = "off"
    body = client.get("/api/sandbox/status").json()
    assert body["opted_out"] is False
    assert body["policy"]["require_sandbox"] is True


@pytest.mark.parametrize("extra,countdown", [({"countdown": True}, True), ({}, False)])
def test_an_approval_says_whether_a_countdown_made_it(client, csrf, caplog, extra, countdown):
    import logging

    req = approvals.create("tab-a", [], [], ["example.com"])
    with caplog.at_level(logging.INFO):
        res = client.post(f"/api/sandbox/requests/{req.id}/approve", json={"context_id": "tab-a", **extra},
                          headers=csrf)
    assert res.status_code == 200
    assert approvals.lookup("tab-a", [], [], ["example.com"])[1].by_countdown is countdown
    assert f"countdown={countdown}" in caplog.text and "example.com" not in caplog.text
