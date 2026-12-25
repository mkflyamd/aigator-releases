import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient
from security import get_csrf_token
from fastapi import FastAPI
from routes.mcp_routes import router

app = FastAPI()
app.include_router(router)
client = TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})


def test_list_connections_empty():
    with patch("routes.mcp_routes.list_with_status", return_value=[]):
        r = client.get("/api/config/mcp")
    assert r.status_code == 200
    assert r.json() == {"connections": [], "inline_image_hosts": []}


def test_add_connection_missing_url():
    r = client.post(
        "/api/config/mcp", json={"url": "", "auth_type": "none", "auth_value": ""}
    )
    assert r.status_code == 400


def test_add_connection_success():
    with patch(
        "mcp.service.add_or_update",
        return_value={"ok": True, "id": "mcp-crm", "name": "CRM", "tool_count": 3},
    ):
        r = client.post(
            "/api/config/mcp",
            json={"url": "http://host/mcp", "auth_type": "none", "auth_value": ""},
        )
    assert r.status_code == 200
    assert r.json()["name"] == "CRM"


def test_delete_connection():
    with patch("routes.mcp_routes.remove", return_value={"ok": True}):
        r = client.delete("/api/config/mcp/mcp-crm")
    assert r.status_code == 200


def test_delete_connection_not_found():
    with patch(
        "routes.mcp_routes.remove",
        return_value={"ok": False, "error": "Connection not found"},
    ):
        r = client.delete("/api/config/mcp/mcp-missing")
    assert r.status_code == 404


def test_health_check():
    with patch(
        "routes.mcp_routes.health_check", return_value={"ok": True, "latency_ms": 42}
    ):
        r = client.post("/api/config/mcp/mcp-crm/health")
    assert r.status_code == 200
    assert r.json()["latency_ms"] == 42


def test_preset_spawn_host_consent_refusal_includes_canonical_launch(monkeypatch):
    from marketplace import mcp_service
    from routes import mcp_routes

    refused = mcp_service.StartRefused(
        "This server needs consent", needs_host_consent=True
    )
    launch = {"state": "needs_host", "reason": "It needs host access", "host_consent_available": True}
    monkeypatch.setattr(mcp_service, "host_start", lambda _conn: (_ for _ in ()).throw(refused))
    monkeypatch.setattr(mcp_service, "launch_state", lambda _conn: launch)
    monkeypatch.setattr(mcp_routes, "_release_port", lambda _port: "")
    result = mcp_routes._spawn_server_process("uvx", ["example"], {}, "")
    assert result["ok"] is False
    assert result["needs_host_consent"] is True
    assert result["connection_id"].startswith("preset:")
    assert result["launch"] == launch


def test_preset_spawn_success_includes_launch_state(monkeypatch):
    from marketplace import mcp_service
    from routes import mcp_routes

    class Proc:
        pid = 54321

    launch = {"state": "needs_host", "reason": "Host step", "host_consent_available": True}
    monkeypatch.setattr(mcp_service, "host_start", lambda _conn: Proc())
    monkeypatch.setattr(mcp_service, "launch_state", lambda _conn: launch)
    monkeypatch.setattr(mcp_routes, "_release_port", lambda _port: "")
    result = mcp_routes._spawn_server_process("uvx", ["example"], {}, "", wait_for_port=False)
    assert result["ok"] is True
    assert result["launch"] == launch
    mcp_routes._spawned_pids.pop("uvx:example", None)


def test_add_connection_stdio_success():
    with patch(
        "mcp.service.add_or_update",
        return_value={
            "ok": True,
            "id": "mcp-playwright",
            "name": "playwright",
            "tool_count": 23,
        },
    ):
        r = client.post(
            "/api/config/mcp",
            json={
                "transport": "stdio",
                "command": "npx",
                "args": ["@playwright/mcp@latest"],
                "env": {},
            },
        )
    assert r.status_code == 200
    assert r.json()["name"] == "playwright"


def test_add_connection_stdio_missing_command():
    r = client.post(
        "/api/config/mcp",
        json={
            "transport": "stdio",
            "command": "",
            "args": [],
        },
    )
    assert r.status_code == 400


def test_add_connection_http_explicit_transport():
    """Sending transport=http explicitly works (backwards compat with no field also works)."""
    with patch(
        "mcp.service.add_or_update",
        return_value={"ok": True, "id": "mcp-crm", "name": "CRM", "tool_count": 1},
    ):
        r = client.post(
            "/api/config/mcp",
            json={
                "transport": "http",
                "url": "http://host/mcp",
                "auth_type": "none",
                "auth_value": "",
            },
        )
    assert r.status_code == 200


# ── Complete-secrets endpoint for a pending plugin connection (Increment
# 4b, 2026-08-07 milestone). ──────────────────────────────────────────────


def _pending_conn(**overrides):
    conn = {
        "id": "plugin:dd-plugin:datadog",
        "name": "datadog",
        "transport": "stdio",
        "enabled": False,
        "missing_secrets": ["DATADOG_API_KEY"],
        "plugin_id": "dd-plugin",
    }
    conn.update(overrides)
    return conn


def test_complete_secrets_not_found():
    with patch("routes.mcp_routes._load_connections", return_value=[]):
        r = client.post(
            "/api/config/mcp/plugin:ghost:server/complete-secrets", json={"values": {}}
        )
    assert r.status_code == 404


def test_complete_secrets_rejects_already_enabled_connection():
    enabled_conn = _pending_conn(enabled=True)
    with patch("routes.mcp_routes._load_connections", return_value=[enabled_conn]):
        r = client.post(
            "/api/config/mcp/plugin:dd-plugin:datadog/complete-secrets",
            json={"values": {}},
        )
    assert r.status_code == 400


def test_complete_secrets_success():
    pending = _pending_conn()
    with (
        patch("routes.mcp_routes._load_connections", return_value=[pending]),
        patch(
            "routes.mcp_routes.complete_pending_secrets",
            return_value={
                "ok": True,
                "id": "plugin:dd-plugin:datadog",
                "tool_count": 2,
            },
        ) as mock_complete,
    ):
        r = client.post(
            "/api/config/mcp/plugin:dd-plugin:datadog/complete-secrets",
            json={"values": {"DATADOG_API_KEY": "aigator-fake-api-key"}},
        )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    mock_complete.assert_called_once_with(
        "plugin:dd-plugin:datadog", {"DATADOG_API_KEY": "aigator-fake-api-key"}
    )


def test_complete_secrets_failure_returns_200_ok_false():
    """A bad credential / connect failure is a 200 ok:false (mirrors
    add_connection's own auth_probe_failed convention) — not a 4xx/5xx —
    so the frontend can re-render the form inline with the error."""
    pending = _pending_conn()
    with (
        patch("routes.mcp_routes._load_connections", return_value=[pending]),
        patch(
            "routes.mcp_routes.complete_pending_secrets",
            return_value={"ok": False, "error": "connect failed"},
        ),
    ):
        r = client.post(
            "/api/config/mcp/plugin:dd-plugin:datadog/complete-secrets",
            json={"values": {"DATADOG_API_KEY": "aigator-fake-api-key"}},
        )
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "connect failed"}


def test_preset_spawn_keeps_waiting_while_a_slow_first_start_is_still_alive(monkeypatch):
    from marketplace import mcp_service
    from routes import mcp_routes

    class Proc:
        pid = 54322

        def poll(self):
            return None

    clock = {"now": 0.0}
    monkeypatch.setattr(mcp_routes.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(mcp_routes.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    monkeypatch.setattr(mcp_routes, "_port_open", lambda host, port: clock["now"] >= 45)
    monkeypatch.setattr(mcp_service, "host_start", lambda _conn: Proc())
    monkeypatch.setattr(mcp_service, "launch_state", lambda _conn: {"state": "connected", "reason": ""})
    monkeypatch.setattr(mcp_routes, "_release_port", lambda _port: "")
    result = mcp_routes._spawn_server_process("uvx", ["slow"], {}, "http://127.0.0.1:8080/mcp")
    mcp_routes._spawned_pids.pop("uvx:slow", None)
    assert result["ok"] is True and result["ready"] is True


def test_connect_starts_the_same_background_connect_prepare_and_allow_use():
    # A failed server (a killed backend, a refused start) is turned back on by connecting it again, which registers its
    # tools. A health check only pings: it never enables the server, so Start could never finish.
    with patch("mcp.manager.connect_after_preparation",
               return_value={"ok": True, "id": "c1", "status": "connecting"}) as connect:
        r = client.post("/api/config/mcp/c1/connect")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    connect.assert_called_once_with("c1")


def test_connect_reports_a_refusal_as_a_plain_reason():
    with patch("mcp.manager.connect_after_preparation",
               return_value={"ok": False, "error": "This server needs your approval before it can start."}):
        r = client.post("/api/config/mcp/c1/connect")
    assert r.status_code == 200
    assert r.json() == {"ok": False, "error": "This server needs your approval before it can start."}
