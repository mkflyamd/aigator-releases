"""The generic LLM profile delete refuses subscription plans, which are removed from the Subscriptions list."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi.testclient import TestClient

import routes.config_routes as cr
from app import app
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}


@pytest.fixture
def cfg(monkeypatch):
    config = {"llm_profiles": [], "llm_active_profile": None}
    monkeypatch.setattr(cr, "_load_config", lambda: config)
    monkeypatch.setattr(cr, "_save_config", lambda c: None)
    return config


def test_a_subscription_plan_is_not_deleted_through_the_generic_profile_route(cfg):
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "copilot"}]

    response = TestClient(app).delete("/api/config/llm/profiles/p1", headers=HEADERS)

    assert response.status_code == 409
    assert "Subscriptions" in response.json()["detail"]
    assert [p["id"] for p in cfg["subscription_profiles"]] == ["p1"]


def test_the_active_subscription_plan_is_refused_with_the_same_pointer(cfg):
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "copilot"}]
    cfg["llm_active_profile"] = "p1"

    response = TestClient(app).delete("/api/config/llm/profiles/p1", headers=HEADERS)

    assert response.status_code == 409
    assert [p["id"] for p in cfg["subscription_profiles"]] == ["p1"]


def test_an_api_key_profile_is_still_deleted(cfg):
    cfg["llm_profiles"] = [{"id": "p1", "type": "api_key", "api_key": "aigator-fake-api-key"}]

    response = TestClient(app).delete("/api/config/llm/profiles/p1", headers=HEADERS)

    assert response.status_code == 200
    assert cfg["llm_profiles"] == []
