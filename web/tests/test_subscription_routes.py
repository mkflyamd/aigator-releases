"""Subscription routes: plan state, adding a plan, ChatGPT sign-in attempts, and removal with optional sign-out."""

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx
import pytest

import config
import llm.registry as registry
from fastapi.testclient import TestClient

from app import app
from llm.subscriptions import manager, outcomes
from llm.subscriptions.chatgpt import models, oauth, tokens
from llm.subscriptions.copilot import install, signin
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"
SIGN_IN = f"{SUBS}/chatgpt/sign-in"


class FakeVault:
    def __init__(self, level="os-vault"):
        self.level = level
        self.items = {}

    def protection_level(self):
        return self.level

    def set_json(self, name, data):
        self.items[name] = dict(data)

    def get_json(self, name):
        item = self.items.get(name)
        return dict(item) if item is not None else None

    def delete(self, name):
        self.items.pop(name, None)


@pytest.fixture
def cfg(monkeypatch):
    config = {"llm_profiles": [], "subscription_profiles": [], "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: config)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(config) or config)
    monkeypatch.setattr(routes, "load_profile", lambda profile: None)
    return config


@pytest.fixture
def vault(monkeypatch):
    fake = FakeVault()
    monkeypatch.setattr(routes, "_store", lambda: tokens.TokenStore(fake))
    monkeypatch.setattr(routes, "_reach", manager.Reachability(routes._probe_chatgpt))
    outcomes.reset()
    return fake


@pytest.fixture
def copilot_installed(monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot")
    monkeypatch.setattr(manager, "copilot_models", lambda: [])
    signin.record()


@pytest.fixture
def copilot_missing(monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: None)


@pytest.fixture
def client():
    return TestClient(app)


def _signed_in(vault, account="acct-1", email="person@example.com"):
    tokens.TokenStore(vault).save(account, {
        "email": email, "client_id": "c", "refresh_token": "aigator-fake-api-key", "access_token": "aigator-fake-api-key",
        "access_expires_at": time.time() + 3600,
    })
    return account


def _use_attempts(monkeypatch, run):
    monkeypatch.setattr(routes, "_attempts", manager.SignInAttempts(run))


def _start(client):
    response = client.post(SIGN_IN, headers=HEADERS)
    assert response.status_code == 200
    return response.json()["attempt_id"]


def _wait_for(client, attempt_id, *states):
    deadline = time.monotonic() + 5
    while True:
        body = client.get(f"{SIGN_IN}/{attempt_id}").json()
        if body["state"] in states or time.monotonic() > deadline:
            return body
        time.sleep(0.02)


def _hold_until_cancelled(cancel):
    cancel.wait(5)
    raise oauth.OAuthError("sign_in_cancelled")


def test_the_list_shows_copilot_as_not_installed_with_plain_steps(client, cfg, vault, copilot_missing):
    body = client.get(SUBS).json()

    assert body["copilot"]["state"] == "not_installed"
    assert body["copilot"]["install_steps"]
    assert all(step["text"] for step in body["copilot"]["install_steps"])


def test_adding_copilot_needs_the_cli_installed(client, cfg, vault, copilot_missing):
    response = client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)

    assert response.status_code == 409
    assert cfg["subscription_profiles"] == []


def test_adding_copilot_saves_a_plan_with_no_key_url_or_header(client, cfg, vault, copilot_installed):
    response = client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)

    assert response.status_code == 200
    [profile] = cfg["subscription_profiles"]
    assert profile["type"] == "subscription"
    assert profile["provider"] == "copilot"
    assert set(profile) <= {"id", "name", "type", "provider", "models", "active_model", "background_consent"}
    assert profile["active_model"] == "GitHub Copilot (default)"
    assert profile["models"] == ["GitHub Copilot (default)"]


def test_the_saved_copilot_plan_routes_to_the_copilot_provider(client, cfg, vault, copilot_installed):
    client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)
    [profile] = cfg["subscription_profiles"]

    registry.load_profile(profile)

    assert registry.get_active_model() == "GitHub Copilot (default)"
    assert type(registry.get_provider()).__name__ == "CopilotProvider"


def test_adding_a_plan_without_the_csrf_token_is_refused(client, cfg, vault, copilot_installed):
    response = client.post(SUBS, json={"provider": "copilot"})

    assert response.status_code == 403
    assert cfg["subscription_profiles"] == []


def test_chatgpt_sign_in_is_refused_when_the_vault_is_not_an_os_vault(client, cfg, vault, monkeypatch):
    vault.level = "file"
    started = []
    _use_attempts(monkeypatch, lambda cancel: started.append(True) or "acct-1")

    response = client.post(SIGN_IN, headers=HEADERS)

    assert response.status_code == 409
    assert tokens.REFUSED_MESSAGE in response.json()["detail"]
    assert started == []


LISTED = [{"id": "model-b", "label": "Model B"}, {"id": "model-a", "label": "Model A"}]


@pytest.fixture
def chatgpt_models(monkeypatch):
    answer = {"listed": LISTED, "error": None, "gate": None, "checks": []}

    def fake(store, account, fresh=False):
        if fresh:
            answer["checks"].append(account)
        if answer["gate"] is not None:
            answer["gate"].wait(3)
        if answer["error"] is not None:
            raise answer["error"]
        return answer["listed"]

    monkeypatch.setattr(manager, "chatgpt_models", fake)
    return answer


def _signed_in_chatgpt(client, monkeypatch, vault):
    _use_attempts(monkeypatch, lambda cancel: _signed_in(vault))
    attempt_id = _start(client)
    assert _wait_for(client, attempt_id, "signed_in")["state"] == "signed_in"
    return attempt_id


def test_a_finished_chatgpt_sign_in_adds_the_plan_with_its_account(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)

    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 200
    [profile] = cfg["subscription_profiles"]
    assert profile["provider"] == "chatgpt"
    assert profile["account"] == "acct-1"
    assert set(profile) <= {"id", "name", "type", "provider", "account", "models", "active_model", "model_labels", "background_consent"}
    listed = client.get(SUBS).json()["profiles"]
    assert listed == [{"id": profile["id"], "provider": "chatgpt", "name": profile["name"],
                       "state": "signed_in", "email": "person@example.com", "checking": False,
                       "background_consent": False}]


def test_a_chatgpt_plan_gets_the_models_its_account_lists_in_server_order(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)

    client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    [profile] = cfg["subscription_profiles"]
    assert profile["models"] == ["model-b", "model-a"]
    assert profile["model_labels"] == {"model-b": "Model B", "model-a": "Model A"}
    assert profile["active_model"] == "model-b"


def test_a_chatgpt_plan_is_not_added_when_chatgpt_cannot_be_reached(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)
    chatgpt_models["error"] = models.ModelListUnavailable()

    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 502
    assert response.json()["detail"] == "Couldn't reach ChatGPT; your sign-in is still saved."
    assert cfg["subscription_profiles"] == []
    assert vault.items.get("acct-1") is not None


def test_trying_again_after_chatgpt_was_unreachable_adds_the_plan(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)
    chatgpt_models["error"] = models.ModelListUnavailable()
    client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)
    chatgpt_models["error"] = None

    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 200
    assert len(cfg["subscription_profiles"]) == 1


def test_a_chatgpt_account_that_lists_no_models_is_not_added(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)
    chatgpt_models["listed"] = []

    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 409
    assert cfg["subscription_profiles"] == []


def test_a_chatgpt_plan_is_not_added_before_sign_in_finishes(client, cfg, vault, monkeypatch):
    _use_attempts(monkeypatch, _hold_until_cancelled)
    attempt_id = _start(client)

    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 409
    assert cfg["subscription_profiles"] == []
    client.post(f"{SIGN_IN}/{attempt_id}/cancel", headers=HEADERS)


def test_cancelling_a_sign_in_stops_it_and_says_so(client, cfg, vault, monkeypatch):
    _use_attempts(monkeypatch, _hold_until_cancelled)
    attempt_id = _start(client)

    cancelled = client.post(f"{SIGN_IN}/{attempt_id}/cancel", headers=HEADERS)

    assert cancelled.status_code == 200
    assert _wait_for(client, attempt_id, "cancelled")["state"] == "cancelled"


def test_a_sign_in_that_times_out_is_reported_as_timed_out(client, cfg, vault, monkeypatch):
    def run(cancel):
        raise oauth.OAuthError("sign_in_timed_out")

    _use_attempts(monkeypatch, run)
    attempt_id = _start(client)

    assert _wait_for(client, attempt_id, "timed_out")["state"] == "timed_out"


def test_a_failed_sign_in_reports_a_code_and_no_detail(client, cfg, vault, monkeypatch):
    def run(cancel):
        raise oauth.OAuthError("state_mismatch")

    _use_attempts(monkeypatch, run)
    attempt_id = _start(client)

    body = _wait_for(client, attempt_id, "failed")
    assert body == {"state": "failed", "error": "state_mismatch"}


def test_removing_a_plan_keeps_the_sign_in_when_sign_out_is_not_asked(client, cfg, vault):
    account = _signed_in(vault)
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": account}]

    body = client.delete(f"{SUBS}/p1", headers=HEADERS).json()

    assert body["signed_out"] is None
    assert cfg["subscription_profiles"] == []
    assert vault.items.get(account) is None


def test_a_failed_sign_out_still_removes_the_account_and_says_so(client, cfg, vault, monkeypatch):
    account = _signed_in(vault)
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": account}]

    def unreachable(*args, **kwargs):
        raise ConnectionError("offline")

    monkeypatch.setattr(manager, "_oauth_get", lambda url: {
        "revocation_endpoint": "https://auth.openai.com/oauth/revoke",
        "jwks_uri": "https://auth.openai.com/.well-known/jwks.json",
    })
    monkeypatch.setattr(manager, "_oauth_post", unreachable)

    body = client.delete(f"{SUBS}/p1?sign_out=true", headers=HEADERS).json()

    assert body["signed_out"] is False
    assert cfg["subscription_profiles"] == []
    assert vault.items.get(account) is None


def test_a_discovery_outage_still_removes_the_account_and_says_so(client, cfg, vault, monkeypatch):
    account = _signed_in(vault)
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": account}]

    def unavailable(url, **kwargs):
        return httpx.Response(503, request=httpx.Request("GET", url))

    monkeypatch.setattr(manager.httpx, "get", unavailable)

    response = client.delete(f"{SUBS}/p1?sign_out=true", headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["signed_out"] is False
    assert cfg["subscription_profiles"] == []
    assert vault.items.get(account) is None


def test_a_plan_saved_during_sign_out_survives_the_removal(client, tmp_path, monkeypatch, vault):
    account = _signed_in(vault)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"llm_profiles": [], "subscription_profiles": [
        {"id": "p1", "type": "subscription", "provider": "chatgpt", "account": account},
    ]}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(routes, "load_config", config.load_config)
    monkeypatch.setattr(routes, "update_config", config.update_config)

    def concurrent_save_then_unreachable(url, data):
        config.update_config(lambda c: {**c, "llm_profiles": c["llm_profiles"] + [
            {"id": "api-1", "type": "openai", "api_key": "aigator-fake-api-key"},  # pragma: allowlist secret
        ]})
        raise ConnectionError("offline")

    monkeypatch.setattr(manager, "_oauth_get", lambda url: {
        "revocation_endpoint": "https://auth.openai.com/oauth/revoke",
        "jwks_uri": "https://auth.openai.com/.well-known/jwks.json",
    })
    monkeypatch.setattr(manager, "_oauth_post", concurrent_save_then_unreachable)

    client.delete(f"{SUBS}/p1?sign_out=true", headers=HEADERS)

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert [p["id"] for p in saved["llm_profiles"]] == ["api-1"]
    assert saved["subscription_profiles"] == []


def test_a_plan_saved_during_add_survives_the_addition(client, tmp_path, monkeypatch, copilot_installed):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"llm_profiles": []}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", cfg_path)
    monkeypatch.setattr(routes, "load_config", config.load_config)
    monkeypatch.setattr(routes, "update_config", config.update_config)

    def concurrent_save_then_found(*args, **kwargs):
        config.update_config(lambda c: {**c, "llm_profiles": c["llm_profiles"] + [
            {"id": "api-1", "type": "openai", "api_key": "aigator-fake-api-key"},  # pragma: allowlist secret
        ]})
        return "/opt/copilot"

    monkeypatch.setattr(install, "find_binary", concurrent_save_then_found)

    response = client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)

    assert response.status_code == 200
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert [p["id"] for p in saved["llm_profiles"]] == ["api-1"]
    assert [p["provider"] for p in saved["subscription_profiles"]] == ["copilot"]


def test_removing_the_active_plan_clears_the_active_profile(client, cfg, vault, copilot_installed):
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "copilot"}]
    cfg["llm_active_profile"] = "p1"

    client.delete(f"{SUBS}/p1", headers=HEADERS)

    assert cfg["llm_active_profile"] is None


def test_removing_a_plan_that_does_not_exist_is_not_found(client, cfg, vault):
    response = client.delete(f"{SUBS}/missing", headers=HEADERS)

    assert response.status_code == 404


def test_removing_a_plan_without_the_csrf_token_is_refused(client, cfg, vault):
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "copilot"}]

    response = client.delete(f"{SUBS}/p1")

    assert response.status_code == 403
    assert len(cfg["subscription_profiles"]) == 1


def test_a_poll_returns_only_the_state_and_an_error_code(client, cfg, vault, monkeypatch):
    _use_attempts(monkeypatch, _hold_until_cancelled)
    attempt_id = _start(client)

    body = client.get(f"{SIGN_IN}/{attempt_id}").json()

    assert set(body) == {"state", "error"}
    client.post(f"{SIGN_IN}/{attempt_id}/cancel", headers=HEADERS)


def _saved_chatgpt_plan(cfg, vault):
    vault.set_json("acct-1", {"email": "person@example.com", "client_id": "c", "refresh_token": "aigator-fake-api-key",
                              "access_token": "aigator-fake-api-key", "access_expires_at": time.time() + 3600})
    profile = manager.new_profile("chatgpt", "acct-1", LISTED)
    cfg["subscription_profiles"].append(profile)
    return profile["id"]


def _wait_for_plan_state(client, plan_id, state):
    deadline = time.monotonic() + 5
    while True:
        body = next(p for p in client.get(SUBS).json()["profiles"] if p["id"] == plan_id)
        if body["state"] == state or time.monotonic() > deadline:
            return body
        time.sleep(0.02)


def test_a_saved_chatgpt_plan_that_cannot_be_reached_shows_cannot_reach(client, cfg, vault, chatgpt_models):
    plan_id = _saved_chatgpt_plan(cfg, vault)
    chatgpt_models["error"] = models.ModelListUnavailable()

    assert _wait_for_plan_state(client, plan_id, "cannot_reach")["state"] == "cannot_reach"


def test_a_plan_goes_back_to_signed_in_once_chatgpt_is_reachable_again(client, cfg, vault, chatgpt_models, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(routes, "_reach", manager.Reachability(routes._probe_chatgpt, lambda: now[0]))
    plan_id = _saved_chatgpt_plan(cfg, vault)
    chatgpt_models["error"] = models.ModelListUnavailable()
    _wait_for_plan_state(client, plan_id, "cannot_reach")
    chatgpt_models["error"] = None
    now[0] += manager.RETRY_FIRST_SECONDS

    assert _wait_for_plan_state(client, plan_id, "signed_in")["state"] == "signed_in"


def test_only_one_reachability_check_runs_per_account_at_a_time(client, cfg, vault, chatgpt_models):
    plan_id = _saved_chatgpt_plan(cfg, vault)
    chatgpt_models["gate"] = threading.Event()

    first = next(p for p in client.get(SUBS).json()["profiles"] if p["id"] == plan_id)
    second = next(p for p in client.get(SUBS).json()["profiles"] if p["id"] == plan_id)
    chatgpt_models["gate"].set()

    assert first["checking"] is True and second["checking"] is True
    assert _wait_for_plan_state(client, plan_id, "signed_in")["checking"] is False
    assert chatgpt_models["checks"] == ["acct-1"]


def test_a_plan_added_after_a_successful_model_list_is_not_checked_again(client, cfg, vault, monkeypatch, chatgpt_models):
    attempt_id = _signed_in_chatgpt(client, monkeypatch, vault)
    client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    client.get(SUBS)

    assert chatgpt_models["checks"] == []


def test_a_plan_at_its_usage_limit_shows_usage_limit(client, cfg, vault, chatgpt_models):
    plan_id = _saved_chatgpt_plan(cfg, vault)
    outcomes.record("acct-1", "usage_limit")

    assert _wait_for_plan_state(client, plan_id, "usage_limit")["state"] == "usage_limit"


def test_a_plan_that_is_not_eligible_shows_not_eligible(client, cfg, vault, chatgpt_models):
    plan_id = _saved_chatgpt_plan(cfg, vault)
    outcomes.record("acct-1", "not_eligible")

    assert _wait_for_plan_state(client, plan_id, "not_eligible")["state"] == "not_eligible"


def test_a_sign_in_whose_tokens_cannot_be_kept_ends_refused_and_the_user_stays_signed_out(client, cfg, vault, monkeypatch):
    def finish_on_an_insecure_vault(cancel):
        vault.level = "file"
        return _signed_in(vault)

    _use_attempts(monkeypatch, finish_on_an_insecure_vault)
    attempt_id = _start(client)

    assert _wait_for(client, attempt_id, "refused")["state"] == "refused"
    response = client.post(SUBS, json={"provider": "chatgpt", "attempt_id": attempt_id}, headers=HEADERS)

    assert response.status_code == 409
    assert cfg["subscription_profiles"] == []
    assert vault.items == {}
    body = client.get(SUBS).json()
    assert body["profiles"] == []
    assert body["chatgpt"] == {"can_store": False, "refused": tokens.REFUSED_MESSAGE}


def test_an_abandoned_sign_in_removes_an_account_no_plan_uses(cfg, vault):
    _signed_in(vault, "acct-1")

    routes._discard_if_ownerless("acct-1")

    assert vault.items.get("acct-1") is None


def test_an_abandoned_sign_in_keeps_an_account_a_plan_still_uses(cfg, vault):
    _signed_in(vault, "acct-1")
    cfg["subscription_profiles"].append({"id": "p-1", "type": "subscription", "provider": "chatgpt", "account": "acct-1"})

    routes._discard_if_ownerless("acct-1")

    assert vault.items.get("acct-1") is not None


def test_forgetting_an_account_clears_its_outcome_mark(vault):
    outcomes.record("acct-1", outcomes.USAGE_LIMIT)

    manager.forget_chatgpt_account(routes._store(), "acct-1", sign_out=False)

    assert outcomes.current("acct-1") is None


def _refresh_in_flight(vault, account, post_started, release):
    def slow_refresh(url, data):
        post_started.set()
        release.wait(5)
        return 200, {"access_token": "aigator-fake-api-key", "refresh_token": "aigator-fake-api-key", "expires_in": 3600}

    def refresh():
        try:
            tokens.ensure_fresh_access(tokens.TokenStore(vault), account, slow_refresh, oauth.TOKEN_URL)
        except tokens.SignInRequired:
            pass

    thread = threading.Thread(target=refresh)
    thread.start()
    return thread


def test_removing_an_account_while_its_refresh_is_in_flight_leaves_no_token_behind(client, cfg, vault):
    account = _signed_in(vault)
    vault.items[account]["access_expires_at"] = time.time() - 1
    post_started, release = threading.Event(), threading.Event()
    refresher = _refresh_in_flight(vault, account, post_started, release)
    assert post_started.wait(5)

    remover = threading.Thread(target=manager.forget_chatgpt_account, args=(routes._store(), account),
                               kwargs={"sign_out": False})
    remover.start()
    time.sleep(0.1)
    release.set()
    refresher.join(5)
    remover.join(5)

    assert vault.items.get(account) is None


def test_discarding_an_ownerless_sign_in_while_its_refresh_is_in_flight_leaves_no_token_behind(cfg, vault):
    account = _signed_in(vault)
    vault.items[account]["access_expires_at"] = time.time() - 1
    post_started, release = threading.Event(), threading.Event()
    refresher = _refresh_in_flight(vault, account, post_started, release)
    assert post_started.wait(5)

    discarder = threading.Thread(target=routes._discard_if_ownerless, args=(account,))
    discarder.start()
    time.sleep(0.1)
    release.set()
    refresher.join(5)
    discarder.join(5)

    assert vault.items.get(account) is None


def test_removing_a_plan_clears_its_reachability_and_cached_models(client, cfg, vault):
    account = _signed_in(vault)
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "chatgpt", "account": account}]
    routes._reach.record(account, False)
    models._cache[account] = [{"id": "gpt-x", "label": "GPT X"}]
    try:
        assert client.delete(f"{SUBS}/p1", headers=HEADERS).status_code == 200

        assert account not in models._cache
        assert routes._reach.status(account)["reachable"] is None
    finally:
        models._cache.pop(account, None)


def test_a_blocked_copilot_plan_can_still_be_added_and_is_listed_as_blocked(client, cfg, vault, copilot_installed):
    outcomes.record("copilot", outcomes.BLOCKED)

    assert client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS).status_code == 200
    [plan] = client.get(SUBS).json()["profiles"]
    assert plan["state"] == "blocked"


def test_check_again_asks_github_and_fills_in_the_models(client, cfg, vault, copilot_installed, monkeypatch):
    client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)
    outcomes.record("copilot", outcomes.BLOCKED)
    monkeypatch.setattr(manager, "copilot_models", lambda: [{"id": "gpt-6-luna", "label": "GPT-6 Luna"}])

    response = client.post(SUBS + "/copilot/check", headers=HEADERS)

    assert response.json() == {"state": "ready"}
    assert cfg["subscription_profiles"][0]["models"] == ["gpt-6-luna"]


def test_check_again_without_the_csrf_token_is_refused(client, cfg, vault, copilot_installed):
    assert client.post(SUBS + "/copilot/check").status_code == 403
