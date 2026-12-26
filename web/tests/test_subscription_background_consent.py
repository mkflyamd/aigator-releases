"""A plan runs unattended work only after its owner allows background use."""

import pytest

import config
import scheduler
from app import app
from fastapi.testclient import TestClient
from llm import registry
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"


def _active(monkeypatch, profile):
    monkeypatch.setattr(registry, "get_active_profile", lambda: profile)


def test_a_plan_without_background_consent_refuses_scheduled_runs(monkeypatch):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt"})

    assert scheduler._background_refusal() is not None


def test_a_plan_with_background_consent_runs_scheduled_work(monkeypatch):
    _active(monkeypatch, {"id": "p1", "type": "subscription", "provider": "chatgpt", "background_consent": True})

    assert scheduler._background_refusal() is None


def test_an_api_key_model_is_not_held_by_plan_consent(monkeypatch):
    _active(monkeypatch, {"id": "k1", "type": "openai", "api_key": "aigator-fake-api-key"})

    assert scheduler._background_refusal() is None


def test_the_owner_can_allow_background_use_for_a_plan(monkeypatch):
    cfg = {"llm_profiles": [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": "acct-1"}],
           "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: cfg)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(cfg) or cfg)
    monkeypatch.setattr(routes, "load_profile", lambda profile: None)

    response = TestClient(app).post(f"{SUBS}/p1/background-consent", json={"allowed": True}, headers=HEADERS)

    assert response.status_code == 200
    assert cfg["llm_profiles"][0]["background_consent"] is True
