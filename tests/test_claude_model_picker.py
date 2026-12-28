import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import claude_model_picker
import generic_agent
from routes import generic_agent_routes
from security import verify_csrf

MODELS = ["Claude-Sonnet-4.6", "gpt-5.5", "DeepSeek-V4-Pro"]
ROWS = [
    {"model": "Claude-Sonnet-4.6", "label": "Claude-Sonnet-4.6", "description": "via gateway"},
    {"model": "gpt-5.5", "label": "gpt-5.5", "description": "via gateway"},
    {"model": "DeepSeek-V4-Pro", "label": "DeepSeek-V4-Pro", "description": "via gateway"},
]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr("llm.registry.available_models", lambda: list(MODELS))
    monkeypatch.setattr("llm.registry.get_active_profile", lambda: {"type": "gateway"})
    monkeypatch.setattr(claude_model_picker, "_configured_profiles", lambda: [])
    monkeypatch.setattr(claude_model_picker, "SETTINGS_PATH", tmp_path / ".claude" / "settings.json")


def _settings():
    return claude_model_picker.SETTINGS_PATH


def _write(data, indent=2):
    _settings().parent.mkdir(parents=True, exist_ok=True)
    _settings().write_text(json.dumps(data, indent=indent) + "\n", encoding="utf-8")


def _read():
    return json.loads(_settings().read_text(encoding="utf-8"))


def test_build_rows_lists_claude_models_too():
    assert claude_model_picker.build_rows(MODELS) == ROWS


def test_build_rows_skips_models_the_picker_already_lists():
    rows = claude_model_picker.build_rows(["Claude-Sonnet-5-5", "Claude-Sonnet-5-6"], ("claude-sonnet-5-5",))
    assert [r["model"] for r in rows] == ["Claude-Sonnet-5-6"]


def test_sync_skips_a_model_pinned_in_a_default_slot():
    _write({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-4-6"}})
    claude_model_picker.sync_model_picker()
    assert [r["model"] for r in _read()["modelPicker"]["options"]] == ["gpt-5.5", "DeepSeek-V4-Pro"]


def test_sync_preserves_other_keys_and_order():
    original = {
        "env": {"ANTHROPIC_API_KEY": "aigator-fake-api-key", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"},
        "model": "opus[1m]",
        "hooks": {"x": []},
    }
    _write(original)
    assert claude_model_picker.sync_model_picker() is True
    result = _read()
    assert list(result) == ["env", "model", "hooks", "modelPicker"]
    assert {k: v for k, v in result.items() if k != "modelPicker"} == original
    assert result["modelPicker"] == {"options": ROWS}


def test_sync_keeps_user_replace_flag_and_user_rows():
    user_row = {"model": "my-local-model", "label": "Mine"}
    _write({"modelPicker": {"replaceBuiltInOptions": False, "options": [user_row]}})
    claude_model_picker.sync_model_picker()
    assert _read()["modelPicker"] == {
        "replaceBuiltInOptions": False,
        "options": [user_row, *ROWS],
    }


def test_sync_replaces_only_gators_own_rows_in_place():
    user_before = {"model": "first", "label": "First"}
    user_after = {"model": "last", "label": "Last"}
    old_gateway = {"model": "gone", "label": "gone", "description": "via gateway"}
    _write({"modelPicker": {"options": [user_before, old_gateway, user_after]}})
    claude_model_picker.sync_model_picker()
    assert _read()["modelPicker"]["options"] == [user_before, *ROWS, user_after]


def test_second_sync_with_user_rows_is_a_no_op():
    _write({"modelPicker": {"options": [{"model": "mine", "label": "Mine"}]}})
    assert claude_model_picker.sync_model_picker() is True
    assert claude_model_picker.sync_model_picker() is False
    assert [r["model"] for r in _read()["modelPicker"]["options"]] == [
        "mine",
        "Claude-Sonnet-4.6",
        "gpt-5.5",
        "DeepSeek-V4-Pro",
    ]


def test_sync_keeps_indentation():
    _write({"model": "opus"}, indent=4)
    claude_model_picker.sync_model_picker()
    assert '\n    "model"' in _settings().read_text(encoding="utf-8")


def test_backup_is_created_once():
    _write({"model": "opus"})
    claude_model_picker.sync_model_picker()
    backup = _settings().with_name("settings.json.gator-bak")
    assert json.loads(backup.read_text(encoding="utf-8")) == {"model": "opus"}
    _write({"model": "sonnet"})
    claude_model_picker.sync_model_picker()
    assert json.loads(backup.read_text(encoding="utf-8")) == {"model": "opus"}


def test_unchanged_list_writes_nothing():
    _write({"modelPicker": {"options": ROWS}})
    before = _settings().read_text(encoding="utf-8")
    assert claude_model_picker.sync_model_picker() is False
    assert _settings().read_text(encoding="utf-8") == before
    assert not _settings().with_name("settings.json.gator-bak").exists()


def test_invalid_json_is_left_untouched():
    _settings().parent.mkdir(parents=True)
    _settings().write_text("{ not json", encoding="utf-8")
    assert claude_model_picker.sync_model_picker() is False
    assert _settings().read_text(encoding="utf-8") == "{ not json"


def test_missing_file_is_created():
    assert claude_model_picker.sync_model_picker() is True
    assert _read() == {"modelPicker": {"options": ROWS}}


@pytest.mark.parametrize("provider, models", [
    ("copilot", ["GitHub Copilot (default)"]),
    ("chatgpt", ["gpt-5.5"]),
])
def test_a_subscription_plan_leaves_the_gateway_rows_in_claude(monkeypatch, provider, models):
    monkeypatch.setattr("llm.registry.available_models", lambda: list(models))
    monkeypatch.setattr(
        "llm.registry.get_active_profile", lambda: {"type": "subscription", "provider": provider}
    )
    gateway_profile = {"type": "gateway", "base_url": "https://gw.example.com/Unified", "models": MODELS}
    monkeypatch.setattr(claude_model_picker, "_configured_profiles", lambda: [gateway_profile])
    original = {
        "env": {"ANTHROPIC_BASE_URL": "https://gw.example.com/Anthropic"},
        "modelPicker": {"options": ROWS},
    }
    _write(original)

    assert claude_model_picker.sync_model_picker() is False
    assert _read() == original


def test_no_rows_leaves_file_alone(monkeypatch):
    monkeypatch.setattr("llm.registry.available_models", list)
    _write({"model": "opus"})
    assert claude_model_picker.sync_model_picker() is False
    assert _read() == {"model": "opus"}


# ---- spawn route ----------------------------------------------------------

@pytest.fixture
def spawn(monkeypatch):
    import routes.terminal as term

    monkeypatch.setattr(term, "create_pty_session", lambda sid, **kw: None)
    monkeypatch.setattr(term, "get_pty_session", lambda sid: {"done": False})
    monkeypatch.setattr(term, "close_pty_session", lambda sid: None)
    monkeypatch.setattr(generic_agent.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    generic_agent._active_sessions.clear()
    calls = []
    spawns = []
    monkeypatch.setattr(claude_model_picker, "sync_model_picker", lambda: calls.append(1))
    monkeypatch.setattr(
        term, "create_pty_session", lambda sid, **kw: spawns.append(kw["command"])
    )
    app = FastAPI()
    app.include_router(generic_agent_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    client = TestClient(app)

    def _post(agent):
        return client.post(
            "/api/generic-agent/terminal",
            json={"agent": agent, "project_id": "p1", "repo_path": "C:/repo", "force_new": True},
        )

    _post.calls = calls
    _post.spawns = spawns
    return _post


def test_spawning_claude_syncs_the_picker(spawn):
    assert spawn("claude").status_code == 200
    assert spawn.calls == [1]


def test_spawning_codex_does_not_sync(spawn):
    assert spawn("codex").status_code == 200
    assert spawn.calls == []


# ---- env pin hint ---------------------------------------------------------

def test_pinned_model_reads_env_pin(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_model_picker, "SETTINGS_PATH", tmp_path / "s.json")
    assert claude_model_picker.pinned_model() is None
    tmp_path.joinpath("s.json").write_text(
        json.dumps({"env": {"ANTHROPIC_MODEL": "claude-sonnet-5-5"}}), encoding="utf-8"
    )
    assert claude_model_picker.pinned_model() == "claude-sonnet-5-5"
    tmp_path.joinpath("s.json").write_text("not json", encoding="utf-8")
    assert claude_model_picker.pinned_model() is None


def test_spawn_reports_env_pin_as_pinned_model(monkeypatch, spawn):
    monkeypatch.setattr(
        claude_model_picker, "pinned_model", lambda: "claude-sonnet-5-5"
    )
    body = spawn("claude").json()
    assert body["pinned_model"] == "claude-sonnet-5-5"
    assert "saved_model" not in body
    assert "model_hint" not in body
    body = spawn("codex").json()
    assert "pinned_model" not in body


def test_spawn_without_pin_has_no_pinned_model(spawn):
    body = spawn("claude").json()
    assert "pinned_model" not in body
    assert "saved_model" not in body
    assert "model_hint" not in body


# ---- saved /model default applied at spawn -------------------------------

def test_saved_model_reads_top_level_model(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_model_picker, "SETTINGS_PATH", tmp_path / "s.json")
    assert claude_model_picker.saved_model() is None
    tmp_path.joinpath("s.json").write_text(
        json.dumps({"model": "DeepSeek-V4.1-Flash", "env": {}}), encoding="utf-8"
    )
    assert claude_model_picker.saved_model() == "DeepSeek-V4.1-Flash"
    tmp_path.joinpath("s.json").write_text("not json", encoding="utf-8")
    assert claude_model_picker.saved_model() is None


def test_spawn_passes_saved_model_as_argv(monkeypatch, spawn):
    monkeypatch.setattr(
        claude_model_picker, "saved_model", lambda: "DeepSeek-V4.1-Flash"
    )
    spawn("claude")
    cmd = spawn.spawns[-1]
    # The session pin (--session-id) may follow; --model must outrank the pin.
    assert ["--model", "DeepSeek-V4.1-Flash"] == cmd[1:3]


def test_spawn_reports_saved_model_for_the_note(monkeypatch, spawn):
    monkeypatch.setattr(
        claude_model_picker, "saved_model", lambda: "DeepSeek-V4.1-Flash"
    )
    monkeypatch.setattr(
        claude_model_picker, "pinned_model", lambda: "claude-sonnet-5-5"
    )
    body = spawn("claude").json()
    assert body["saved_model"] == "DeepSeek-V4.1-Flash"
    # --model outranks the pin, so the pin is not why this tab came up as it did.
    assert "pinned_model" not in body


def test_spawn_without_saved_model_keeps_bare_argv(spawn):
    spawn("claude")
    cmd = spawn.spawns[-1]
    assert cmd[0] == "C:/bin/claude.exe"
    assert "--model" not in cmd


def test_saved_model_does_not_affect_other_agents(monkeypatch, spawn):
    monkeypatch.setattr(
        claude_model_picker, "saved_model", lambda: "DeepSeek-V4.1-Flash"
    )
    spawn("codex")
    assert spawn.spawns[-1] == ["C:/bin/codex.exe"]
