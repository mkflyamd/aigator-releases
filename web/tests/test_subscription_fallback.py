"""Removing the active plan: fall back to the first API-key model with a key, else no model selected."""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi.testclient import TestClient

from app import app
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"
FAKE_KEY = "aigator-fake-api-key"


def _plan(pid):
    return {"id": pid, "type": "subscription", "provider": "copilot", "name": pid,
            "models": ["GitHub Copilot (default)"], "active_model": "GitHub Copilot (default)"}


def _api(pid, key=FAKE_KEY):
    return {"id": pid, "type": "anthropic", "name": pid, "api_key": key,
            "models": ["model-a"], "active_model": "model-a"}


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def loaded(monkeypatch):
    seen = []
    monkeypatch.setattr(routes, "load_profile", seen.append)
    return seen


def _config(monkeypatch, profiles, active):
    config = {"llm_profiles": [p for p in profiles if p["type"] != "subscription"],
              "subscription_profiles": [p for p in profiles if p["type"] == "subscription"],
              "llm_active_profile": active}
    monkeypatch.setattr(routes, "load_config", lambda: config)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(config) or config)
    return config


def test_removing_the_active_plan_falls_back_to_the_first_api_key_model(client, monkeypatch, loaded):
    config = _config(monkeypatch, [_plan("p1"), _api("a1")], "p1")

    response = client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert response.status_code == 200
    assert config["llm_active_profile"] == "a1"
    assert loaded[-1]["id"] == "a1"


def test_the_fallback_skips_api_key_profiles_with_no_key(client, monkeypatch, loaded):
    config = _config(monkeypatch, [_plan("p1"), _api("a0", key=""), _api("a1")], "p1")

    client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert config["llm_active_profile"] == "a1"


def test_switching_to_a_plan_lists_that_plans_models_in_the_chat_selector(client, monkeypatch):
    from llm import registry
    from routes import config_routes

    previous = registry.get_active_profile()
    plan = _plan("p1")
    monkeypatch.setattr(config_routes, "_load_config", lambda: {})
    monkeypatch.setattr(config_routes, "_save_config", lambda cfg: None)
    monkeypatch.setattr(config_routes, "llm_profiles_with_plans", lambda cfg: [plan])
    monkeypatch.setattr(config_routes, "_model_list_cache", {"models": ["model-a"], "ts": time.time()})
    try:
        client.post("/api/config/llm/profiles/p1/activate", headers=HEADERS)
        status = client.get("/api/config/model/status").json()
    finally:
        registry.load_profile(previous)

    assert status["available"] == ["GitHub Copilot (default)"]


def test_the_fallback_never_picks_another_plan(client, monkeypatch, loaded):
    config = _config(monkeypatch, [_plan("p1"), _plan("p2")], "p1")

    client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert config["llm_active_profile"] is None


def test_with_no_ready_api_key_model_nothing_is_selected(client, monkeypatch, loaded):
    config = _config(monkeypatch, [_plan("p1"), _api("a0", key="")], "p1")

    response = client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert response.status_code == 200
    assert config["llm_active_profile"] is None
    assert loaded[-1] == {}


def test_removing_a_plan_that_is_not_active_keeps_the_active_model(client, monkeypatch, loaded):
    config = _config(monkeypatch, [_plan("p1"), _api("a1")], "a1")

    client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert config["llm_active_profile"] == "a1"
    assert loaded == []
