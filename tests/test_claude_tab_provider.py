"""A Claude tab runs on the active provider when that provider accepts Claude-format requests."""

import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_state
import claude_model_picker
import generic_agent
from llm import gateway, registry
from routes import agent_session_routes, generic_agent_routes
from security import verify_csrf

FAKE = "aigator-fake-api-key"
CLOUD = {
    "id": "cloud",
    "type": "openai-compatible",
    "api_key": FAKE,  # pragma: allowlist secret
    "base_url": "https://cloud.example.com/api/v1",
    "active_model": "Qwen4",
    "models": ["GLM-5", "Qwen4"],
}
GATEWAY = {
    "id": "gw",
    "type": "gateway",
    "api_key": FAKE,  # pragma: allowlist secret
    "base_url": "https://gw.example.com/Unified",
    "anthropic_url": "https://gw.example.com/Anthropic",
    "models": ["Claude-Sonnet-5", "gpt-5.5"],
}
OWN_ENV = {
    "ANTHROPIC_BASE_URL": "https://gw.example.com/Unified",
    "ANTHROPIC_API_KEY": FAKE,  # pragma: allowlist secret
    "ANTHROPIC_CUSTOM_HEADERS": f"Ocp-Apim-Subscription-Key: {FAKE}",
    "ANTHROPIC_MODEL": "claude-sonnet-5-5",
}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_model_picker, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude_model_picker, "_configured_profiles", lambda: [GATEWAY, CLOUD])
    monkeypatch.setattr(agent_state, "HOOKS_DIR", tmp_path / "hooks")
    monkeypatch.setattr(registry, "get_active_profile", lambda: dict(CLOUD))
    monkeypatch.setattr(registry, "available_models", lambda: list(CLOUD["models"]))
    gateway._claude_format_yes.clear()
    gateway._claude_format_no_until.clear()


def _own_settings(model=None, env=OWN_ENV, **extra):
    data = {"env": dict(env), **extra}
    if model:
        data["model"] = model
    claude_model_picker.SETTINGS_PATH.write_text(json.dumps(data), encoding="utf-8")


def _server(monkeypatch, status=200, body=None, error=None):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if error:
            raise error
        return httpx.Response(status, json=body if body is not None else {"type": "message"})

    monkeypatch.setattr(gateway.httpx, "post", post)
    return calls


# ---- does the provider speak Claude's format? -----------------------------

def test_the_check_asks_the_providers_messages_address_once(monkeypatch):
    calls = _server(monkeypatch)

    assert gateway.check_claude_format(CLOUD) is True
    assert gateway.check_claude_format(CLOUD) is True
    assert gateway.speaks_claude_format(CLOUD) is True
    url, kwargs = calls[0]
    assert len(calls) == 1
    assert url == "https://cloud.example.com/api/v1/messages"
    assert kwargs["headers"]["x-api-key"] == FAKE
    assert kwargs["json"]["model"] == "Qwen4"


@pytest.mark.parametrize("reply", [
    {"status": 404, "body": {}},
    {"status": 200, "body": {"choices": []}},
    {"error": httpx.ReadTimeout("slow")},
])
def test_a_provider_without_claude_format_is_not_used(monkeypatch, reply):
    calls = _server(monkeypatch, **reply)

    assert gateway.check_claude_format(CLOUD) is False
    assert gateway.check_claude_format(CLOUD) is False
    assert gateway.speaks_claude_format(CLOUD) is False
    assert len(calls) == 1  # a slow server must not delay every new tab


@pytest.mark.parametrize("change", [
    {"type": "subscription"},
    {"type": "gateway"},
    {"anthropic_url": "https://cloud.example.com/Anthropic"},
    {"api_key": ""},
])
def test_the_check_is_skipped_when_there_is_nothing_to_find_out(monkeypatch, change):
    calls = _server(monkeypatch)

    assert gateway.check_claude_format({**CLOUD, **change}) is False
    assert calls == []


# ---- what the tab is given -------------------------------------------------

def test_a_checked_provider_serves_every_model_slot_with_its_active_model(monkeypatch):
    _server(monkeypatch)
    gateway.check_claude_format(CLOUD)

    env = generic_agent._claude_env_from_profile(CLOUD, CLOUD["models"])

    assert env["ANTHROPIC_BASE_URL"] == "https://cloud.example.com/api"
    assert env["ANTHROPIC_API_KEY"] == FAKE
    for name in ("MODEL", "DEFAULT_OPUS_MODEL", "DEFAULT_SONNET_MODEL", "DEFAULT_HAIKU_MODEL", "SMALL_FAST_MODEL"):
        assert env[f"ANTHROPIC_{name}"] == "Qwen4"


def test_a_checked_claude_provider_keeps_each_model_slot_in_its_family(monkeypatch):
    models = ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]
    claude = {**CLOUD, "active_model": "claude-sonnet-5", "models": models}
    _server(monkeypatch)
    gateway.check_claude_format(claude)

    env = generic_agent._claude_env_from_profile(claude, models)

    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-5"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-5"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-haiku-4-5"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "claude-haiku-4-5"


def test_asking_where_claude_runs_checks_the_provider_first(monkeypatch):
    calls = _server(monkeypatch)

    assert generic_agent.is_gateway_routed("claude") is True
    assert len(calls) == 1


def test_an_unchecked_provider_bridges_the_tab():
    # An OpenAI-format provider that was never probed still serves the tab —
    # through the local Anthropic-format bridge.
    env = generic_agent._claude_env_from_profile(CLOUD, CLOUD["models"])
    assert env["ANTHROPIC_BASE_URL"].endswith("/agent-llm")
    assert env["ANTHROPIC_API_KEY"]


def test_a_local_server_needs_no_key(monkeypatch):
    local = {**CLOUD, "type": "local", "api_key": "", "base_url": "http://localhost:1234"}
    _server(monkeypatch)

    assert gateway.check_claude_format(local) is True
    assert generic_agent._claude_env_from_profile(local, local["models"])["ANTHROPIC_API_KEY"] == "local"  # pragma: allowlist secret


# ---- the user's own Claude settings ---------------------------------------

def _tab_env():
    return {"ANTHROPIC_BASE_URL": "https://cloud.example.com/api", "ANTHROPIC_API_KEY": FAKE, "ANTHROPIC_MODEL": "Qwen4"}


def test_another_server_outranks_the_users_settings_and_blanks_the_rest():
    _own_settings()

    override = claude_model_picker.settings_override(_tab_env())

    assert override["ANTHROPIC_BASE_URL"] == "https://cloud.example.com/api"
    # The user's gateway headers hold the gateway key; they must not travel to another server.
    assert override["ANTHROPIC_CUSTOM_HEADERS"] == ""
    assert override["ANTHROPIC_MODEL"] == "Qwen4"
    # Names the user's own settings never defined are omitted, not blanked:
    # a present-but-empty ANTHROPIC_AUTH_TOKEN reads as "Bearer auth" to Claude
    # Code and drops the tab into its login flow.
    assert "ANTHROPIC_AUTH_TOKEN" not in override
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in override


def test_a_user_defined_auth_token_is_blanked_so_it_stays_home():
    _own_settings(env={**OWN_ENV, "ANTHROPIC_AUTH_TOKEN": "user-token"})  # pragma: allowlist secret

    override = claude_model_picker.settings_override(_tab_env())

    assert override["ANTHROPIC_AUTH_TOKEN"] == ""


# ---- onboarding gate -------------------------------------------------------

def test_onboarding_is_marked_for_a_bound_key(monkeypatch, tmp_path):
    claude_json = tmp_path / "claude.json"
    claude_json.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(claude_model_picker, "CLAUDE_JSON_PATH", claude_json)

    claude_model_picker.ensure_onboarded("bridge-token-1234567890abcdef")

    data = json.loads(claude_json.read_text(encoding="utf-8"))
    assert data["hasCompletedOnboarding"] is True and data["theme"]
    assert data["customApiKeyResponses"]["approved"] == ["bridge-token-1234567890abcdef"[-20:]]
    assert data["customApiKeyResponses"]["rejected"] == []


def test_onboarding_leaves_a_completed_setup_untouched(monkeypatch, tmp_path):
    claude_json = tmp_path / "claude.json"
    before = {"hasCompletedOnboarding": True, "theme": "light",
              "customApiKeyResponses": {"approved": ["bridge-token-1234567890abcdef"[-20:]], "rejected": []}}
    claude_json.write_text(json.dumps(before), encoding="utf-8")
    monkeypatch.setattr(claude_model_picker, "CLAUDE_JSON_PATH", claude_json)

    claude_model_picker.ensure_onboarded("bridge-token-1234567890abcdef")

    assert json.loads(claude_json.read_text(encoding="utf-8")) == before


def test_a_bound_spawn_marks_onboarding_with_the_tab_key(monkeypatch, spawn, tmp_path):
    calls = []
    monkeypatch.setattr(claude_model_picker, "ensure_onboarded", lambda key: calls.append(key))

    _own_settings()
    _server(monkeypatch)
    gateway.check_claude_format(CLOUD)
    spawn()

    assert calls == [FAKE]


def test_the_same_server_leaves_the_users_settings_in_charge():
    _own_settings()

    env = {"ANTHROPIC_BASE_URL": "https://gw.example.com/Anthropic", "ANTHROPIC_API_KEY": FAKE}
    assert claude_model_picker.settings_override(env) is None


def test_settings_that_name_no_server_still_get_the_provider():
    _own_settings(env={"ENABLE_TOOL_SEARCH": "1"})

    override = claude_model_picker.settings_override(_tab_env())

    assert override["ANTHROPIC_BASE_URL"] == "https://cloud.example.com/api"


# ---- which model, which list ----------------------------------------------

def test_a_saved_model_from_another_provider_is_not_forced_on_the_tab():
    _own_settings(model="Claude-Sonnet-5")

    assert claude_model_picker.launch_model({"ANTHROPIC_MODEL": "Qwen4"}) == "Qwen4"


def test_a_saved_model_the_provider_has_is_kept():
    _own_settings(model="GLM-5")

    assert claude_model_picker.launch_model({"ANTHROPIC_MODEL": "Qwen4"}) == "GLM-5"


@pytest.mark.parametrize("alias", ["opus[1m]", "sonnet", "haiku"])
def test_a_saved_claude_alias_is_kept_because_the_model_slots_resolve_it(alias):
    _own_settings(model=alias)

    assert claude_model_picker.launch_model({"ANTHROPIC_MODEL": "Qwen4"}) == alias


def test_a_saved_model_of_a_third_party_provider_is_dropped_on_the_gateway(monkeypatch):
    monkeypatch.setattr(registry, "available_models", lambda: list(GATEWAY["models"]))

    _own_settings(model="Qwen4")
    assert claude_model_picker.launch_model(None) is None
    _own_settings(model="opus[1m]")
    assert claude_model_picker.launch_model(None) == "opus[1m]"


def test_an_unusable_provider_lists_the_models_of_the_users_own_server(monkeypatch):
    _own_settings()
    # A profile with nothing to serve leaves the tab on the user's own setup.
    monkeypatch.setattr(registry, "get_active_profile", lambda: {**CLOUD, "api_key": ""})

    assert claude_model_picker.tab_models() == GATEWAY["models"]
    monkeypatch.setattr(claude_model_picker, "_configured_profiles", lambda: [CLOUD])
    assert claude_model_picker.tab_models() == []


def test_the_picker_drops_gators_rows_when_nothing_is_usable(monkeypatch):
    mine = {"model": "mine", "label": "Mine"}
    stale = {"model": "old", "label": "old", "description": "via gateway"}
    _own_settings(modelPicker={"options": [mine, stale]})
    monkeypatch.setattr(claude_model_picker, "_configured_profiles", lambda: [])

    assert claude_model_picker.sync_model_picker() is True
    data = json.loads(claude_model_picker.SETTINGS_PATH.read_text(encoding="utf-8"))
    assert data["modelPicker"]["options"] == [mine]


def test_the_ribbon_reports_the_model_the_provider_will_use(monkeypatch):
    _own_settings()
    _server(monkeypatch)
    gateway.check_claude_format(CLOUD)
    app = FastAPI()
    app.include_router(agent_session_routes.router)

    body = TestClient(app).get("/api/agent-model-choices", params={"agent": "claude"}).json()

    assert body == {"models": CLOUD["models"], "current": "Qwen4", "pinned": False, "saved": False}


# ---- spawning --------------------------------------------------------------

@pytest.fixture
def spawn(monkeypatch):
    import routes.terminal as term

    spawns = []
    monkeypatch.setattr(term, "create_pty_session", lambda sid, **kw: spawns.append(kw["command"]))
    monkeypatch.setattr(term, "get_pty_session", lambda sid: {"done": False})
    monkeypatch.setattr(term, "close_pty_session", lambda sid: None)
    monkeypatch.setattr(generic_agent.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    monkeypatch.setattr(claude_model_picker, "sync_model_picker", lambda: False)
    generic_agent._active_sessions.clear()
    app = FastAPI()
    app.include_router(generic_agent_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    client = TestClient(app)

    def _post():
        response = client.post(
            "/api/generic-agent/terminal",
            json={"agent": "claude", "project_id": "p1", "repo_path": "C:/repo", "force_new": True},
        )
        assert response.status_code == 200
        return response.json()

    _post.spawns = spawns
    return _post


def _value_after(command, flag):
    return command[command.index(flag) + 1]


def test_a_new_tab_is_pointed_at_the_provider_through_its_settings_file(monkeypatch, spawn):
    _own_settings()
    _server(monkeypatch)

    body = spawn()

    command = spawn.spawns[-1]
    with open(_value_after(command, "--settings"), encoding="utf-8") as handle:
        settings = json.load(handle)
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://cloud.example.com/api"
    assert "Ocp-Apim-Subscription-Key" not in settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert "hooks" in settings
    assert _value_after(command, "--model") == "Qwen4"
    assert body["provider_model"] == "Qwen4"
    assert "pinned_model" not in body


def test_a_provider_without_claude_format_is_bridged(monkeypatch, spawn):
    _own_settings()
    _server(monkeypatch, status=404)

    body = spawn()

    command = spawn.spawns[-1]
    with open(_value_after(command, "--settings"), encoding="utf-8") as handle:
        settings = json.load(handle)
    assert settings["env"]["ANTHROPIC_BASE_URL"].endswith("/agent-llm")
    assert _value_after(command, "--model") == "Qwen4"
    assert body["provider_model"] == "Qwen4"
