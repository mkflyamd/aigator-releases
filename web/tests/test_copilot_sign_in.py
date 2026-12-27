"""Copilot sign-in through Gator, and the models the signed-in account offers."""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi.testclient import TestClient

import secure_store
from app import app
from llm.subscriptions import manager, outcomes
from llm.subscriptions.copilot import install, launch, provider as copilot_provider, signin
from llm.subscriptions.copilot.provider import CopilotError, CopilotProvider
from routes import subscription_routes as routes
from security import get_csrf_token

HERE = os.path.dirname(__file__)
FAKE_CLI = os.path.join(HERE, "fake_copilot_acp.py")
FAKE_LOGIN = os.path.join(HERE, "fake_copilot_login.py")
HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"
SIGN_IN = f"{SUBS}/copilot/sign-in"
LISTED = [{"id": "claude-sonnet-5.5", "label": "Claude Sonnet 5.5"}, {"id": "gpt-6-luna", "label": "GPT-6 Luna"}]


@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot")


@pytest.fixture
def cfg(monkeypatch):
    config = {"llm_profiles": [], "subscription_profiles": [], "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: config)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(config) or config)
    monkeypatch.setattr(manager, "copilot_models", lambda: list(LISTED))
    outcomes.reset()
    return config


@pytest.fixture
def client():
    return TestClient(app)


def _login(*argv):
    return [sys.executable, FAKE_LOGIN, *argv]


def _attempts(*argv, on_success=None):
    return signin.SignInAttempts(lambda: _login(*argv), on_success=on_success)


def _until(poll, *states):
    deadline = time.monotonic() + 15
    while True:
        body = poll()
        if body["state"] in states or time.monotonic() > deadline:
            return body
        time.sleep(0.02)


def test_an_installed_cli_is_not_ready_until_the_user_signs_in_through_gator(installed):
    assert manager.copilot_state()["state"] == manager.SIGN_IN_REQUIRED

    signin.record()

    assert manager.copilot_state()["state"] == manager.READY


def test_the_provider_will_not_start_the_cli_before_that_sign_in(installed, tmp_path):
    provider = CopilotProvider({"provider": "copilot"}, cwd=str(tmp_path))

    with pytest.raises(CopilotError) as caught:
        provider.simple_complete("hi")

    assert caught.value.kind == "sign_in_required"


def test_the_cli_is_given_the_folder_gator_owns(tmp_path, monkeypatch, copilot_home):
    monkeypatch.setenv("COPILOT_HOME", "somewhere-else")
    provider = CopilotProvider({"provider": "copilot"}, argv=[sys.executable, FAKE_CLI], cwd=str(tmp_path))

    assert provider.simple_complete("WHICHHOME") == f"home {copilot_home}"


def test_the_code_and_address_are_shown_while_the_sign_in_waits(tmp_path):
    attempts = _attempts("wait")
    attempt_id = attempts.start()

    body = _until(lambda: attempts.poll(attempt_id) if attempts.poll(attempt_id)["code"] else {"state": ""},
                  "waiting")

    assert body == {"state": "waiting", "url": "https://github.com/login/device", "code": "ABCD-1234"}
    assert not signin.signed_in()
    attempts.cancel(attempt_id)


def test_approving_on_github_signs_in_and_keeps_the_account_name(tmp_path):
    seen = []
    attempts = _attempts("ok", on_success=lambda: seen.append(signin.signed_in()))
    attempt_id = attempts.start()

    assert _until(lambda: attempts.poll(attempt_id), "signed_in")["state"] == "signed_in"
    assert seen == [True]
    assert signin.login_name() == "octo-user"


@pytest.mark.parametrize("mode", ["fail", "silent-fail"])
def test_a_login_that_exits_with_an_error_leaves_the_user_signed_out(mode):
    attempts = _attempts(mode)
    attempt_id = attempts.start()

    assert _until(lambda: attempts.poll(attempt_id), "failed")["state"] == "failed"
    assert not signin.signed_in()


def test_an_address_that_is_not_github_is_never_handed_to_the_page():
    attempts = _attempts("evil-url")
    attempt_id = attempts.start()
    time.sleep(1)

    body = attempts.poll(attempt_id)

    assert body["url"] is None and body["code"] is None
    attempts.cancel(attempt_id)


def test_cancelling_stops_the_login(tmp_path):
    attempts = _attempts("approve-later", str(tmp_path / "gate"))
    attempt_id = attempts.start()

    assert attempts.cancel(attempt_id) is True
    (tmp_path / "gate").write_text("go")
    time.sleep(1)

    assert attempts.poll(attempt_id)["state"] == "cancelled"
    assert not signin.signed_in()
    assert attempts.cancel("unknown") is False


@pytest.mark.parametrize("flag", ["--offer-models", "--offer-model-options"])
def test_the_account_models_are_read_with_the_current_one_first(flag):
    listed = asyncio.run(copilot_provider.list_models(argv=[sys.executable, FAKE_CLI, flag]))

    assert listed == [{"id": "gpt-6-luna", "label": "GPT-6 Luna"},
                      {"id": "claude-sonnet-5.5", "label": "Claude Sonnet 5.5"}]


def test_a_cli_that_names_no_models_gives_an_empty_list():
    assert asyncio.run(copilot_provider.list_models(argv=[sys.executable, FAKE_CLI])) == []


def _reply(profile, model, tmp_path):
    provider = CopilotProvider(profile, argv=[sys.executable, FAKE_CLI], cwd=str(tmp_path))

    async def run():
        async for event in provider.stream_turn(model, "", [{"role": "user", "content": "ARGV"}], []):
            if event["type"] == "done":
                return event["text"]

    return asyncio.run(run())


def test_the_chosen_model_is_passed_to_the_cli(tmp_path):
    profile = {"models": ["claude-sonnet-5.5", "gpt-6-luna"], "active_model": "gpt-6-luna"}

    assert _reply(profile, "claude-sonnet-5.5", tmp_path) == "argv --model claude-sonnet-5.5"
    assert _reply(profile, "", tmp_path) == "argv --model gpt-6-luna"
    assert _reply(profile, "Another-Providers-Model", tmp_path) == "argv --model gpt-6-luna"


def test_the_default_entry_passes_no_model(tmp_path):
    profile = {"models": [launch.DEFAULT_MODEL], "active_model": launch.DEFAULT_MODEL}

    assert _reply(profile, launch.DEFAULT_MODEL, tmp_path) == "argv "


def test_a_model_the_account_cannot_use_is_named_as_such(tmp_path):
    profile = {"models": ["nope-model"], "active_model": "nope-model"}

    with pytest.raises(CopilotError) as caught:
        _reply(profile, "nope-model", tmp_path)

    assert caught.value.kind == "model_unavailable"


@pytest.mark.parametrize("path", [SIGN_IN, f"{SIGN_IN}/a1/cancel"])
def test_sign_in_writes_need_the_csrf_token(client, cfg, installed, path):
    assert client.post(path).status_code == 403


def test_signing_in_updates_the_models_of_a_saved_plan(client, cfg, installed, monkeypatch):
    cfg["subscription_profiles"] = [{"id": "p1", "name": "GitHub Copilot", "type": "subscription",
                                     "provider": "copilot", "models": [launch.DEFAULT_MODEL],
                                     "active_model": launch.DEFAULT_MODEL}]
    monkeypatch.setattr(routes, "_copilot_attempts",
                        signin.SignInAttempts(lambda: _login("ok"), on_success=routes._after_copilot_sign_in))

    attempt_id = client.post(SIGN_IN, headers=HEADERS).json()["attempt_id"]
    body = _until(lambda: client.get(f"{SIGN_IN}/{attempt_id}").json(), "signed_in")

    assert body["state"] == "signed_in"
    plan = cfg["subscription_profiles"][0]
    assert plan["models"] == ["claude-sonnet-5.5", "gpt-6-luna"]
    assert plan["model_labels"]["gpt-6-luna"] == "GPT-6 Luna"
    assert plan["active_model"] == "claude-sonnet-5.5"
    listed = client.get(SUBS).json()["profiles"][0]
    assert (listed["state"], listed["email"]) == ("ready", "octo-user")


def test_listing_plans_in_a_test_never_reaches_the_os_vault(client, cfg, installed, monkeypatch):
    monkeypatch.setattr(secure_store, "_use_dpapi", lambda: False)
    monkeypatch.setattr(secure_store, "_vault_call", lambda *args: pytest.fail("reached the OS vault"))

    assert client.get(SUBS).status_code == 200


def test_adding_copilot_before_signing_in_is_refused(client, cfg, installed):
    response = client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["detail"] == "Sign in to GitHub Copilot first."


def test_an_added_plan_offers_the_account_models(client, cfg, installed):
    signin.record()

    profile = client.post(SUBS, json={"provider": "copilot"}, headers=HEADERS).json()

    assert profile["models"] == ["claude-sonnet-5.5", "gpt-6-luna"]
    assert profile["active_model"] == "claude-sonnet-5.5"


def test_removing_the_plan_forgets_the_sign_in(client, cfg, installed):
    signin.record()
    cfg["subscription_profiles"] = [{"id": "p1", "type": "subscription", "provider": "copilot"}]

    assert client.delete(f"{SUBS}/p1", headers=HEADERS).status_code == 200
    assert not signin.signed_in()


def test_an_install_is_refused_when_the_cli_is_present_but_signed_out(client, cfg, installed, monkeypatch):
    monkeypatch.setattr(routes.installer, "supported", lambda platform: True)

    assert client.post(f"{SUBS}/copilot/install", headers=HEADERS).status_code == 409
