"""MCP routes that start code or change connections must require CSRF, and the code-starting ones the shell key."""
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent.parent / "web"))

import security
from app import app
from security import get_csrf_token

SHELL_KEY = "aigator-fake-api-key"
CSRF = {"X-CSRF-Token": get_csrf_token("testserver")}
KEY = {"X-AIGator-Shell-Key": SHELL_KEY}
STDIO_BODY = {"transport": "stdio", "command": "python", "args": ["-V"]}
PRESET_BODY = {"command": "uvx", "args": ["pkg==1.0.0"], "url": "http://127.0.0.1:9/mcp"}

STARTS_CODE = [
    ("/api/config/mcp", STDIO_BODY),
    ("/api/config/mcp/mcp-x/complete-secrets", {"values": {}}),
    ("/api/config/mcp/presets/spawn", PRESET_BODY),
]
CSRF_ONLY = [
    ("/api/config/mcp/mcp-x/health", None),
    ("/api/config/mcp/presets/spawn/stop", {"command": "uvx", "args": []}),
    ("/api/config/mcp/oauth/start", {"url": "https://example.invalid/mcp"}),
    ("/api/config/mcp/oauth/forget?provider_id=p", None),
]


@pytest.fixture
def calls(monkeypatch):
    seen = []
    from routes import mcp_routes
    monkeypatch.setattr(mcp_routes, "save_connection", lambda req: seen.append(("add", req)) or {"ok": True, "name": "x"})
    monkeypatch.setattr(mcp_routes, "_spawn_server_process", lambda *a, **k: seen.append(("spawn", a)) or {"ok": True})
    monkeypatch.setattr(mcp_routes, "complete_pending_secrets", lambda *a: seen.append(("complete", a)) or {"ok": True})
    monkeypatch.setattr(mcp_routes, "_load_connections", lambda: [{"id": "mcp-x", "enabled": False}])
    return seen


@pytest.fixture
def shell_key(monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", SHELL_KEY)


@pytest.mark.parametrize("path,body", STARTS_CODE + CSRF_ONLY)
def test_refused_without_csrf(calls, shell_key, path, body):
    r = TestClient(app, headers=KEY).post(path, json=body)
    assert r.status_code == 403
    assert calls == []


@pytest.mark.parametrize("path,body", STARTS_CODE)
def test_code_starting_routes_refused_without_shell_key(calls, shell_key, path, body):
    r = TestClient(app, headers=CSRF).post(path, json=body)
    assert r.status_code == 403
    assert "Shell key" in r.json()["detail"]
    assert calls == []


@pytest.mark.parametrize("path,body", STARTS_CODE)
def test_code_starting_routes_refused_with_wrong_shell_key(calls, shell_key, path, body):
    r = TestClient(app, headers={**CSRF, "X-AIGator-Shell-Key": "wrong"}).post(path, json=body)
    assert r.status_code == 403
    assert calls == []


def test_add_connection_accepted_with_csrf_and_shell_key(calls, shell_key):
    r = TestClient(app, headers={**CSRF, **KEY}).post("/api/config/mcp", json=STDIO_BODY)
    assert r.status_code == 200
    assert [c[0] for c in calls] == ["add"]


def test_no_shell_key_configured_keeps_hand_started_backend_usable(calls, monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", None)
    r = TestClient(app, headers=CSRF).post("/api/config/mcp", json=STDIO_BODY)
    assert r.status_code == 200


SANDBOX_ROUTES = ["/api/config/mcp/mcp-x/sandbox/approve", "/api/config/mcp/mcp-x/sandbox/prepare"]


@pytest.fixture
def sandbox_service(monkeypatch):
    from marketplace import mcp_service
    from routes import mcp_routes

    seen = []
    conn = {"id": "mcp-x", "transport": "stdio", "command": "python", "args": []}
    monkeypatch.setattr(mcp_routes, "_load_connections", lambda: [conn])
    monkeypatch.setattr(mcp_service, "approve", lambda cid, decl=None: seen.append(("approve", cid, decl)) or mcp_service.Result(True, (cid,)))
    monkeypatch.setattr(mcp_service, "prepare", lambda c, progress=None: seen.append(("prepare", c["id"])) or mcp_service.Result(True, (c["id"],)))
    monkeypatch.setattr(mcp_service, "preview", lambda c: {"connection_id": c["id"], "lines": []})
    return seen


@pytest.mark.parametrize("path", SANDBOX_ROUTES)
def test_sandbox_routes_refused_without_csrf_or_shell_key(sandbox_service, shell_key, path):
    assert TestClient(app, headers=KEY).post(path, json={}).status_code == 403
    assert TestClient(app, headers=CSRF).post(path, json={}).status_code == 403
    assert sandbox_service == []


def test_sandbox_approval_is_stored_for_the_connection_with_guards_met(sandbox_service, shell_key):
    client = TestClient(app, headers={**CSRF, **KEY})
    r = client.post("/api/config/mcp/mcp-x/sandbox/approve", json={"declaration": {"network": True}})
    assert r.status_code == 200 and sandbox_service == [("approve", "mcp-x", {"network": True})]
    assert client.post("/api/config/mcp/mcp-x/sandbox/prepare").status_code == 200
    assert client.get("/api/config/mcp/mcp-x/sandbox").json()["connection_id"] == "mcp-x"


def test_saving_a_review_starts_a_server_that_has_no_packages_to_build(sandbox_service, shell_key, monkeypatch):
    """Approval drops the old runtime finding so the next start can answer with fresh evidence. If Save does not start
    the server, nothing ever answers: the row stays failed, approved, and without the host step."""
    import threading

    from routes import mcp_routes

    started = threading.Event()
    monkeypatch.setattr(mcp_routes, "_connect_after_preparation", lambda cid: (sandbox_service.append(("connect", cid)), started.set()))
    r = TestClient(app, headers={**CSRF, **KEY}).post("/api/config/mcp/mcp-x/sandbox/prepare")
    assert r.status_code == 200
    assert started.wait(2), "an approved server with no packages to build was not started"
    assert ("connect", "mcp-x") in sandbox_service


def test_sandbox_routes_404_for_an_unknown_connection(sandbox_service, shell_key):
    client = TestClient(app, headers={**CSRF, **KEY})
    assert client.post("/api/config/mcp/nope/sandbox/approve", json={}).status_code == 404
    assert client.get("/api/config/mcp/nope/sandbox").status_code == 404


def test_sandbox_preview_returns_the_canonical_launch_contract(sandbox_service, shell_key):
    from marketplace import mcp_service

    monkeypatch_launch = {"state": "needs_review", "reason": "Review it", "host_consent_available": False}
    # Keep this route-boundary assertion independent of filesystem/digest setup.
    from unittest.mock import patch
    with patch.object(mcp_service, "preview", return_value={"connection_id": "mcp-x", "launch": monkeypatch_launch}):
        r = TestClient(app, headers={**CSRF, **KEY}).get("/api/config/mcp/mcp-x/sandbox")
    assert r.status_code == 200
    assert r.json()["launch"] == monkeypatch_launch


def test_a_refused_approval_tells_the_user_why(sandbox_service, shell_key, monkeypatch):
    from marketplace import mcp_service

    monkeypatch.setattr(mcp_service, "approve", lambda cid, decl=None: mcp_service.Result(False, (cid,), "no", needs_host_consent=True))
    r = TestClient(app, headers={**CSRF, **KEY}).post("/api/config/mcp/mcp-x/sandbox/approve", json={})
    assert r.status_code == 409 and r.json()["detail"]["needs_host_consent"] is True
