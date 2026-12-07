"""The tray creates the shell/consent keys once and passes them to the watchdog.

In the tray/`launch-installed.ps1` track the tray, not Electron, starts the backend. Without keys from the tray, every
backend on that path runs with no consent channel: a server that cannot run in the sandbox reports "needs your
approval" and can never be approved. The keys are created once, encrypted at rest, and unchanged across launches so a
stored approval keeps verifying.
"""
import importlib.util
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent


def load_tray():
    spec = importlib.util.spec_from_file_location("_tray_under_test", ROOT / "tray" / "aigator_tray.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_channel_keys_are_created_once_and_reused(monkeypatch):
    tray = load_tray()
    store = {}
    fake = mock.Mock()
    fake.get.side_effect = lambda name: store.get(name)
    fake.set.side_effect = lambda name, value: store.__setitem__(name, value)
    monkeypatch.setattr(tray, "_secure_store", lambda: fake)
    monkeypatch.setattr(tray, "_electron_consent_key_file", lambda: Path(os.environ["TEMP"]) / "does-not-exist.bin")
    first = tray._ensure_channel_keys()
    second = tray._ensure_channel_keys()
    assert first == second
    assert set(store) == {"tray/shell-key", "tray/consent-key"}
    shell_key, consent_key = first
    assert len(shell_key) == 64 and len(consent_key) == 64


def test_channel_keys_never_raise_when_the_store_fails(monkeypatch):
    tray = load_tray()
    fake = mock.Mock()
    fake.get.side_effect = RuntimeError("vault unavailable")
    monkeypatch.setattr(tray, "_secure_store", lambda: fake)
    shell_key, consent_key = tray._ensure_channel_keys()
    assert shell_key and consent_key


def test_start_watchdog_passes_both_keys(monkeypatch):
    tray = load_tray()
    monkeypatch.setattr(tray, "_ensure_channel_keys", lambda: ("aigator-fake-api-key", "aigator-fake-api-key"))
    monkeypatch.setattr(tray, "_evict_old_watchdog", lambda: None)
    captured = {}

    class _FakePopen:
        pid = os.getpid()

        def __init__(self, args, **kwargs):
            captured["env"] = kwargs.get("env")

    monkeypatch.setattr(tray.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(tray, "PID_FILE", Path(os.environ["TEMP"]) / "aigator-test-watchdog.pid")
    monkeypatch.setattr(tray, "LOG_DIR", Path(os.environ["TEMP"]))
    tray._start_watchdog()
    assert captured["env"]["AIGATOR_SHELL_KEY"] == "aigator-fake-api-key"
    assert captured["env"]["AIGATOR_CONSENT_KEY"] == "aigator-fake-api-key"


def test_spawn_electron_passes_the_channel_keys(monkeypatch):
    # The attached shell can only draw the consent dialog and send the shell key if its launcher hands them over.
    tray = load_tray()
    monkeypatch.setattr(tray, "_electron_available", lambda: True)
    monkeypatch.setattr(tray, "_channel_env", lambda: {
        "AIGATOR_SHELL_KEY": "aigator-fake-api-key",
        "AIGATOR_CONSENT_KEY": "aigator-fake-api-key",
    })
    monkeypatch.setattr(tray, "_electron_proc", None)
    captured = {}

    class _FakePopen:
        def __init__(self, args, **kwargs):
            captured["env"] = kwargs.get("env")

    monkeypatch.setattr(tray.subprocess, "Popen", _FakePopen)
    tray._spawn_electron()
    assert captured["env"]["GATOR_URL"] == "http://localhost:8000"
    assert captured["env"]["AIGATOR_SHELL_KEY"] == "aigator-fake-api-key"
    assert captured["env"]["AIGATOR_CONSENT_KEY"] == "aigator-fake-api-key"


def test_electron_key_is_found_in_the_port_scoped_profile(monkeypatch, tmp_path):
    # shell/main.js scopes userData by port (gator-shell-8000, gator-shell-8002, ...), so a fixed "gator" path can
    # never match. The stable profile (8000) is preferred over a dev one.
    tray = load_tray()
    monkeypatch.setenv("APPDATA", str(tmp_path))
    dev = tmp_path / "gator-shell-8002" / "mcp-consent"
    dev.mkdir(parents=True)
    (dev / "mcp-host-consent-key.bin").write_bytes(b"dev")
    stable = tmp_path / "gator-shell-8000" / "mcp-consent"
    stable.mkdir(parents=True)
    (stable / "mcp-host-consent-key.bin").write_bytes(b"stable")
    assert tray._electron_consent_key_file() == stable / "mcp-host-consent-key.bin"


def test_electron_key_is_none_when_no_profile_has_one(monkeypatch, tmp_path):
    tray = load_tray()
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert tray._electron_consent_key_file() is None


def test_first_run_adopts_the_electron_key(monkeypatch, tmp_path):
    tray = load_tray()
    store = {}
    fake = mock.Mock()
    fake.get.side_effect = lambda name: store.get(name)
    fake.set.side_effect = lambda name, value: store.__setitem__(name, value)

    def _adopt(name, value, source):
        store[name] = "adopted-" + str(source.name)
        return True

    fake.store_at.side_effect = _adopt
    src = tmp_path / "mcp-host-consent-key.bin"
    src.write_bytes(b"x")
    monkeypatch.setattr(tray, "_secure_store", lambda: fake)
    monkeypatch.setattr(tray, "_electron_consent_key_file", lambda: src)
    _shell, consent = tray._ensure_channel_keys()
    assert consent == "adopted-mcp-host-consent-key.bin"
