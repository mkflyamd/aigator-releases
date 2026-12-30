"""The respawn supervisor: a server waiting for the user's approval is reported once, not warned about every tick."""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import supervisor


@pytest.fixture
def specs(monkeypatch):
    stored = {"mcp_spawn_specs": {}}
    monkeypatch.setattr(supervisor, "load_config", lambda: stored)
    supervisor._consent_waiting.clear()
    yield stored
    supervisor._consent_waiting.clear()


def _spec(command="uvx", args=("workspace-mcp", "--transport", "streamable-http"), url="http://127.0.0.1:8080/mcp"):
    return {"command": command, "args": list(args), "env": {}, "url": url}


def _patch_spawn(monkeypatch, result, calls):
    from routes import mcp_routes

    def fake(command, args, env, url, wait_for_port=True):
        calls.append((command, tuple(args)))
        return dict(result)

    monkeypatch.setattr(mcp_routes, "_spawn_server_process", fake)


def test_a_consent_waiting_server_is_reported_once_across_ticks(specs, monkeypatch, caplog):
    # A preset listener whose host consent has not been given: host_start refuses it every tick. That is not a fault
    # to warn about each minute — it waits for the user. The warning appears the first tick only.
    specs["mcp_spawn_specs"] = {"uvx:workspace-mcp": _spec()}
    calls = []
    _patch_spawn(monkeypatch, {"ok": False, "error": "Needs your approval to run on this computer.",
                               "needs_host_consent": True}, calls)
    monkeypatch.setattr(supervisor, "_is_server_alive", lambda spec: False)
    monkeypatch.setattr(supervisor, "_SUPERVISOR_INTERVAL", 0)

    with caplog.at_level(logging.INFO, logger="mcp.supervisor"):
        supervisor._check_and_respawn_all()
        supervisor._check_and_respawn_all()

    waiting = [r for r in caplog.records if "waits for the user's approval" in r.getMessage()]
    failed = [r for r in caplog.records if "respawn failed" in r.getMessage()]
    assert len(waiting) == 1  # reported once, not every tick
    assert failed == []       # a consent wait is never warned about as a fault
    assert len(calls) == 2    # it still tries each tick, so approval later takes effect


def test_a_healthy_spec_is_never_respawned(specs, monkeypatch):
    specs["mcp_spawn_specs"] = {"uvx:workspace-mcp": _spec()}
    calls = []
    _patch_spawn(monkeypatch, {"ok": True}, calls)
    monkeypatch.setattr(supervisor, "_is_server_alive", lambda spec: True)

    supervisor._check_and_respawn_all()
    assert calls == []


def test_a_real_failure_still_warns_every_tick(specs, monkeypatch, caplog):
    # A fault that is not "waiting for the user" keeps its warning: silence would hide a broken server.
    specs["mcp_spawn_specs"] = {"uvx:workspace-mcp": _spec()}
    calls = []
    _patch_spawn(monkeypatch, {"ok": False, "error": "port already in use"}, calls)
    monkeypatch.setattr(supervisor, "_is_server_alive", lambda spec: False)

    with caplog.at_level(logging.WARNING, logger="mcp.supervisor"):
        supervisor._check_and_respawn_all()
        supervisor._check_and_respawn_all()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "respawn failed" in r.getMessage()]
    assert len(warnings) == 2


def test_a_dead_spec_whose_start_is_allowed_is_respawned_and_resets_the_report(specs, monkeypatch, caplog):
    specs["mcp_spawn_specs"] = {"uvx:workspace-mcp": _spec()}
    calls = []
    _patch_spawn(monkeypatch, {"ok": True, "pid": 1}, calls)
    monkeypatch.setattr(supervisor, "_is_server_alive", lambda spec: False)

    supervisor._check_and_respawn_all()
    assert len(calls) == 1
    assert not supervisor._consent_waiting
