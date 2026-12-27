"""Subscription plans live under their own config key, so a rolled-back build never reads one as an OpenAI profile."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import config
import llm.registry as registry
import pytest
from fastapi.testclient import TestClient

from app import app
from config import llm_profiles_with_plans
from llm.subscriptions import manager
from llm.subscriptions.copilot import install, signin
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"
PLAN = {"id": "p1", "type": "subscription", "provider": "copilot", "name": "Copilot",
        "models": ["GitHub Copilot (default)"], "active_model": "GitHub Copilot (default)"}
API = {"id": "a1", "type": "openai", "name": "Gateway", "api_key": "aigator-fake-api-key",  # pragma: allowlist secret
       "models": ["gpt-x"], "active_model": "gpt-x"}


def test_the_manager_reads_plans_from_their_own_key_only():
    cfg = {"llm_profiles": [API], "subscription_profiles": [PLAN]}

    assert manager.subscription_profiles(cfg) == [PLAN]


def test_the_shared_lookup_sees_api_profiles_and_plans():
    cfg = {"llm_profiles": [API], "subscription_profiles": [PLAN]}

    assert [p["id"] for p in llm_profiles_with_plans(cfg)] == ["a1", "p1"]


def test_startup_resolves_an_active_plan_from_its_own_key(monkeypatch):
    loaded = []
    monkeypatch.setattr(registry, "load_profile", loaded.append)
    cfg = {"llm_profiles": [API], "subscription_profiles": [PLAN], "llm_active_profile": "p1"}

    config.sync_active_llm_profile(cfg)

    assert loaded[-1]["id"] == "p1"


@pytest.mark.parametrize("profiles", [[], [API]])
def test_startup_never_loads_a_plan_the_user_did_not_make_active(monkeypatch, profiles):
    loaded = []
    monkeypatch.setattr(registry, "load_profile", loaded.append)
    cfg = {"llm_profiles": list(profiles), "subscription_profiles": [PLAN], "llm_active_profile": None}

    config.sync_active_llm_profile(cfg)

    assert [p["id"] for p in loaded] == [p["id"] for p in profiles]


def _add_copilot(monkeypatch, cfg):
    loaded = []
    monkeypatch.setattr(routes, "load_config", lambda: cfg)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(cfg) or cfg)
    monkeypatch.setattr(routes, "load_profile", loaded.append)
    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot")
    monkeypatch.setattr(manager, "copilot_models", lambda: [])
    signin.record()
    response = TestClient(app).post(SUBS, json={"provider": "copilot"}, headers=HEADERS)
    assert response.status_code == 200
    return response.json(), loaded


def test_the_first_provider_ever_added_becomes_active_when_it_is_a_plan(monkeypatch):
    cfg = {"llm_profiles": [], "subscription_profiles": [], "llm_active_profile": None}

    added, loaded = _add_copilot(monkeypatch, cfg)

    assert cfg["llm_active_profile"] == added["id"]
    assert [p["id"] for p in loaded] == [added["id"]]


@pytest.mark.parametrize("active", ["a1", None])
def test_adding_a_plan_next_to_another_provider_does_not_switch_to_it(monkeypatch, active):
    cfg = {"llm_profiles": [API], "subscription_profiles": [], "llm_active_profile": active}

    _, loaded = _add_copilot(monkeypatch, cfg)

    assert cfg["llm_active_profile"] == active
    assert loaded == []


def test_adding_a_plan_leaves_the_old_profile_list_untouched(monkeypatch):
    cfg = {"llm_profiles": [API], "subscription_profiles": [], "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: cfg)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(cfg) or cfg)
    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot")
    monkeypatch.setattr(manager, "copilot_models", lambda: [])
    signin.record()

    response = TestClient(app).post(SUBS, json={"provider": "copilot"}, headers=HEADERS)

    assert response.status_code == 200
    assert [p["provider"] for p in cfg["subscription_profiles"]] == ["copilot"]
    assert cfg["llm_profiles"] == [API]


def test_the_profile_list_shows_plans_next_to_api_profiles(monkeypatch):
    cfg = {"llm_profiles": [API], "subscription_profiles": [PLAN], "llm_active_profile": "a1"}
    monkeypatch.setattr(routes, "load_config", lambda: cfg)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(cfg) or cfg)
    import routes.config_routes as cr
    monkeypatch.setattr(cr, "_load_config", lambda: cfg)

    body = TestClient(app).get("/api/config/llm/profiles").json()

    assert [p["id"] for p in body["profiles"]] == ["a1", "p1"]
