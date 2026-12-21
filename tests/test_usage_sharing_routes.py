"""Usage-sharing routes: status, notice acknowledgement and the Settings opt-out."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import security
import shared
import usage_report
from routes.usage_sharing import router

HOST = "127.0.0.1:8000"
CFG = {"usage_list_site_id": "aigator-fake-site", "usage_list_id": "aigator-fake-list"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_report, "STATE_FILE", tmp_path / "usage_report.json")
    monkeypatch.setattr(shared, "cfg", dict(CFG))
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_status_starts_waiting_when_reporting_is_available(client):
    body = client.get("/api/usage-sharing").json()
    assert body == {
        "available": True,
        "status": "waiting",
        "acknowledged": False,
        "enabled": True,
        "last_attempt_at": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_sent_at": None,
    }


def test_status_is_unavailable_without_admin_config(client, monkeypatch):
    monkeypatch.setattr(shared, "cfg", {})
    assert client.get("/api/usage-sharing").json()["available"] is False


def _headers():
    return {"X-CSRF-Token": security.get_csrf_token(HOST), "Host": HOST}


def test_acknowledge_records_the_notice_and_survives_a_restart(client):
    assert client.post("/api/usage-sharing/acknowledge", headers=_headers()).json()["acknowledged"] is True
    assert client.get("/api/usage-sharing").json()["acknowledged"] is True
    assert usage_report._consent_given() is True


def test_opt_out_pauses_reporting_and_opt_in_resumes_it(client):
    client.post("/api/usage-sharing/acknowledge", headers=_headers())
    body = client.put("/api/usage-sharing/enabled", json={"enabled": False}, headers=_headers()).json()
    assert body["enabled"] is False
    assert body["status"] == "paused"
    assert usage_report._consent_given() is False
    body = client.put("/api/usage-sharing/enabled", json={"enabled": True}, headers=_headers()).json()
    assert body["enabled"] is True
    assert body["status"] == "waiting"
    assert usage_report._consent_given() is True


def test_opt_out_before_the_notice_is_acknowledged_keeps_it_off(client):
    client.put("/api/usage-sharing/enabled", json={"enabled": True}, headers=_headers())
    assert usage_report._consent_given() is False


def test_mutating_routes_reject_a_request_without_the_csrf_token(client):
    assert client.post("/api/usage-sharing/acknowledge", headers={"Host": HOST}).status_code == 403
    response = client.put("/api/usage-sharing/enabled", json={"enabled": False}, headers={"Host": HOST})
    assert response.status_code == 403
    assert usage_report._consent_given() is False


def test_enabled_route_requires_a_boolean(client):
    response = client.put("/api/usage-sharing/enabled", json={}, headers=_headers())
    assert response.status_code == 422
