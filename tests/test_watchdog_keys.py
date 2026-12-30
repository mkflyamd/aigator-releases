"""The watchdog is the only thing that starts uvicorn in the tray track. It must pass the keys it was given on every
start (`/start`, `/restart`, the first start), or the channel dies with the first restart.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def load_watchdog():
    spec = importlib.util.spec_from_file_location("_watchdog_under_test", ROOT / "web" / "watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_start_passes_the_keys_it_was_given(monkeypatch):
    wd = load_watchdog()
    monkeypatch.setenv("AIGATOR_SHELL_KEY", "aigator-fake-api-key")
    monkeypatch.setenv("AIGATOR_CONSENT_KEY", "aigator-fake-api-key")
    monkeypatch.setattr(wd, "_running", lambda: False)
    monkeypatch.setattr(wd, "_preflight", lambda: (True, ""))
    captured = {}

    class _FakePopen:
        def __init__(self, args, **kwargs):
            captured["env"] = kwargs.get("env")

    monkeypatch.setattr(wd.subprocess, "Popen", _FakePopen)
    wd._start()
    assert captured["env"]["AIGATOR_SHELL_KEY"] == "aigator-fake-api-key"
    assert captured["env"]["AIGATOR_CONSENT_KEY"] == "aigator-fake-api-key"
    assert captured["env"]["AIGATOR_MANAGED_LOGGING"] == "1"


def test_start_adds_no_keys_when_it_has_none(monkeypatch):
    wd = load_watchdog()
    monkeypatch.delenv("AIGATOR_SHELL_KEY", raising=False)
    monkeypatch.delenv("AIGATOR_CONSENT_KEY", raising=False)
    monkeypatch.setattr(wd, "_running", lambda: False)
    monkeypatch.setattr(wd, "_preflight", lambda: (True, ""))
    captured = {}

    class _FakePopen:
        def __init__(self, args, **kwargs):
            captured["env"] = kwargs.get("env")

    monkeypatch.setattr(wd.subprocess, "Popen", _FakePopen)
    wd._start()
    assert "AIGATOR_SHELL_KEY" not in captured["env"]
    assert "AIGATOR_CONSENT_KEY" not in captured["env"]
