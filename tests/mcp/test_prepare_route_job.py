import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest
from fastapi.testclient import TestClient
from fastapi import FastAPI

from security import get_csrf_token
from routes import mcp_routes


@pytest.fixture
def client(monkeypatch):
    from marketplace import mcp_service

    monkeypatch.setattr(mcp_routes, "_stdio_connection", lambda cid: {"id": cid, "transport": "stdio"})
    monkeypatch.setattr(mcp_service, "start_prepare_job", lambda conn, on_success=None: "job1")
    monkeypatch.setattr(mcp_service, "prepare_job",
                        lambda jid: {"id": jid, "connection_id": "c1", "state": "done", "error": ""})
    app = FastAPI()
    app.include_router(mcp_routes.router)
    return TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})


def test_starting_a_prepare_returns_a_job_id(client):
    resp = client.post("/api/config/mcp/c1/sandbox/prepare", json={})
    assert resp.status_code == 200 and resp.json()["job"] == "job1"


def test_reading_a_job_reports_its_state(client):
    resp = client.get("/api/config/mcp/c1/sandbox/prepare/job1")
    assert resp.json() == {"ok": True, "state": "done", "error": ""}


def test_reading_another_connections_job_is_not_found(client, monkeypatch):
    from marketplace import mcp_service

    monkeypatch.setattr(mcp_service, "prepare_job",
                        lambda jid: {"id": jid, "connection_id": "other", "state": "done", "error": ""})
    resp = client.get("/api/config/mcp/c1/sandbox/prepare/job1")
    assert resp.status_code == 404
