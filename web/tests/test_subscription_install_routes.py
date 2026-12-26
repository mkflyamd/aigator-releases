"""Copilot CLI install route: click-only on Windows and macOS, one attempt at a time, CSRF on the start."""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi.testclient import TestClient

from app import app
from llm.subscriptions.chatgpt import tokens
from llm.subscriptions.copilot import install, installer
from routes import subscription_routes as routes
from security import get_csrf_token

HEADERS = {"X-CSRF-Token": get_csrf_token("testserver")}
SUBS = "/api/config/subscriptions"
INSTALL = f"{SUBS}/copilot/install"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def copilot_missing(monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: None)


@pytest.fixture
def copilot_installed(monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot")


@pytest.fixture
def tool_on_path(monkeypatch):
    monkeypatch.setattr(installer.shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture
def windows(monkeypatch, tool_on_path):
    monkeypatch.setattr(routes, "_PLATFORM", "win32")


@pytest.fixture
def spy(monkeypatch):
    calls = []

    def runner(argv, env):
        calls.append(argv)
        return 0, ""

    monkeypatch.setattr(routes, "_installs", installer.InstallAttempts(runner=runner, find=install.find_binary))
    return calls


@pytest.fixture
def runs(monkeypatch):
    state = {"found": False, "calls": []}

    def runner(argv, env):
        state["calls"].append(argv)
        state["found"] = True
        return 0, ""

    monkeypatch.setattr(install, "find_binary", lambda: "/opt/copilot" if state["found"] else None)
    monkeypatch.setattr(routes, "_installs", installer.InstallAttempts(runner=runner, find=install.find_binary))
    return state


def _wait_for_install(client, attempt_id):
    for _ in range(300):
        body = client.get(f"{INSTALL}/{attempt_id}").json()
        if body["state"] != installer.INSTALLING:
            return body
        time.sleep(0.01)
    raise AssertionError("install did not finish")


def test_windows_install_runs_winget_and_reports_installed(client, copilot_missing, windows, runs):
    response = client.post(INSTALL, headers=HEADERS)

    assert response.status_code == 200
    assert _wait_for_install(client, response.json()["attempt_id"]) == {"state": "installed"}
    assert runs["calls"] == [("winget", "install", "GitHub.Copilot")]


def test_macos_install_runs_brew(client, copilot_missing, monkeypatch, tool_on_path, runs):
    monkeypatch.setattr(routes, "_PLATFORM", "darwin")

    response = client.post(INSTALL, headers=HEADERS)

    assert _wait_for_install(client, response.json()["attempt_id"]) == {"state": "installed"}
    assert runs["calls"] == [("brew", "install", "--cask", "copilot-cli")]


def test_linux_install_is_refused_and_runs_nothing(client, copilot_missing, monkeypatch, runs):
    monkeypatch.setattr(routes, "_PLATFORM", "linux")

    response = client.post(INSTALL, headers=HEADERS)

    assert response.status_code == 409
    assert runs["calls"] == []


def test_install_without_the_csrf_token_is_refused(client, copilot_missing, windows, runs):
    response = client.post(INSTALL)

    assert response.status_code == 403
    assert runs["calls"] == []


def test_install_is_refused_when_copilot_is_already_installed(client, copilot_installed, windows, spy):
    response = client.post(INSTALL, headers=HEADERS)

    assert response.status_code == 409
    assert spy == []


def test_a_second_install_while_one_runs_is_refused(client, copilot_missing, windows, monkeypatch):
    release = threading.Event()

    def slow(argv, env):
        release.wait(3)
        return 0, ""

    monkeypatch.setattr(routes, "_installs", installer.InstallAttempts(runner=slow, find=lambda: None))

    first = client.post(INSTALL, headers=HEADERS)
    second = client.post(INSTALL, headers=HEADERS)
    release.set()

    assert first.status_code == 200
    assert second.status_code == 409


def test_an_unknown_install_attempt_is_not_found(client):
    assert client.get(f"{INSTALL}/does-not-exist").status_code == 404


def test_the_plan_list_offers_the_install_button_where_it_runs(client, cfg_empty, vault, copilot_missing, windows):
    assert client.get(SUBS).json()["copilot"]["can_install"] is True


def test_the_plan_list_offers_no_install_button_on_linux(client, cfg_empty, vault, copilot_missing, monkeypatch):
    monkeypatch.setattr(routes, "_PLATFORM", "linux")

    assert client.get(SUBS).json()["copilot"]["can_install"] is False


@pytest.fixture
def cfg_empty(monkeypatch):
    config = {"llm_profiles": [], "llm_active_profile": None}
    monkeypatch.setattr(routes, "load_config", lambda: config)
    monkeypatch.setattr(routes, "update_config", lambda mutator: mutator(config) or config)
    return config


class _Vault:
    def protection_level(self):
        return "os-vault"

    def get_json(self, name):
        return None


@pytest.fixture
def vault(monkeypatch):
    monkeypatch.setattr(routes, "_store", lambda: tokens.TokenStore(_Vault()))
