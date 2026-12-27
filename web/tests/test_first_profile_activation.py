"""Adding an API profile only auto-activates it when it is the very first profile, plans included."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi.testclient import TestClient

import llm.registry as registry
import routes.config_routes as cr
from app import app
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
PROFILES = "/api/config/llm/profiles"
API_PROFILE = {"id": "api-1", "type": "anthropic", "api_key": "aigator-fake-api-key",  # pragma: allowlist secret
               "base_url": "https://api.anthropic.com"}
PLAN = {"id": "plan-1", "type": "subscription", "provider": "copilot"}


@pytest.fixture
def cfg(monkeypatch):
    config = {"llm_profiles": [], "subscription_profiles": [], "llm_active_profile": None}
    loaded = []
    monkeypatch.setattr(cr, "_load_config", lambda: config)
    monkeypatch.setattr(cr, "_save_config", lambda c: None)
    monkeypatch.setattr(cr, "_fetch_profile_models", lambda profile: [])
    monkeypatch.setattr(registry, "load_profile", lambda profile: loaded.append(profile["id"]))
    config["loaded"] = loaded
    return config


def _add(profile):
    response = TestClient(app).post(PROFILES, json=profile, headers=HEADERS)
    assert response.status_code == 200
    return response


def test_the_first_profile_ever_becomes_active(cfg):
    _add(API_PROFILE)

    assert cfg["llm_active_profile"] == "api-1"
    assert cfg["loaded"] == ["api-1"]


def test_a_first_api_profile_does_not_replace_an_active_plan(cfg):
    cfg["subscription_profiles"] = [PLAN]
    cfg["llm_active_profile"] = "plan-1"

    _add(API_PROFILE)

    assert cfg["llm_active_profile"] == "plan-1"
    assert cfg["loaded"] == []
    assert [p["id"] for p in cfg["llm_profiles"]] == ["api-1"]
