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
    monkeypatch.setattr(mcp_routes, "add_or_update", lambda body: seen.append(("add", body)) or {"ok": True, "name": "x"})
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
