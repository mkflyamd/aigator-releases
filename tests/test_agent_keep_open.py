import json
import uuid

import agent_state
import agent_suspend
import claude_model_picker
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routes import agent_session_routes
from security import verify_csrf

NOW = 1_000_000.0
IDLE = agent_suspend.IDLE_SUSPEND_SECONDS
MAX_LIVE = agent_suspend.MAX_LIVE_AGENT_TERMINALS
CAP_IDLE = agent_suspend.CAP_MIN_IDLE_SECONDS


def pty_id():
    return str(uuid.uuid4())


def labels(session):
    return {"project_id": "demo", "agent": "claude", "session_id": session}


def idle_for(seconds):
    return {"state": "idle", "at": NOW - seconds}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    return tmp_path / "keep-open.json"


@pytest.fixture(autouse=True)
def no_live_terminals(monkeypatch):
    from routes import terminal

    monkeypatch.setattr(terminal, "live_pty_labels", lambda strict=False: {})


def test_post_keep_open_uses_the_live_terminals_session(monkeypatch, store):
    from routes import terminal

    pty = pty_id()
    monkeypatch.setattr(terminal, "live_pty_labels", lambda strict=False: {pty: labels("claude-sess-7")})
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    r = TestClient(app).post("/api/agent-keep-open", json={"pty_session_id": pty, "keep": True})
    assert r.status_code == 200
    assert agent_suspend.is_kept("claude-sess-7")


def test_post_keep_open_uses_the_suspended_record_for_a_suspended_tab(monkeypatch, store):
    pty = pty_id()
    monkeypatch.setattr(agent_suspend, "suspended_record", lambda p: {"session_id": "claude-sess-8"} if p == pty else None)
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    r = TestClient(app).post("/api/agent-keep-open", json={"pty_session_id": pty, "keep": True})
    assert r.status_code == 200
    assert agent_suspend.is_kept("claude-sess-8")


def test_a_timed_out_kept_session_is_never_chosen():
    kept_pty, free_pty = pty_id(), pty_id()
    live = {kept_pty: labels("kept"), free_pty: labels("free")}
    states = {kept_pty: idle_for(IDLE + 60), free_pty: idle_for(IDLE + 60)}
    since = {p: NOW - IDLE - 60 for p in live}
    assert agent_suspend.choose(live, states, set(), since, NOW, {"kept"}) == [free_pty]


def test_over_the_cap_a_kept_session_is_skipped_and_the_next_one_goes():
    ids = [pty_id() for _ in range(MAX_LIVE + 2)]
    live = {p: labels(f"s{i}") for i, p in enumerate(ids)}
    states = {p: idle_for(CAP_IDLE + 60 * (i + 1)) for i, p in enumerate(ids)}
    kept = {"s5", "s4"}
    assert agent_suspend.choose(live, states, set(), {p: NOW for p in ids}, NOW, kept) == [ids[-3], ids[-4]]


def test_without_keep_open_the_timed_out_session_still_suspends():
    p = pty_id()
    live = {p: labels("plain")}
    states = {p: idle_for(IDLE + 60)}
    assert agent_suspend.choose(live, states, set(), {p: NOW - IDLE - 60}, NOW) == [p]


def test_keep_open_round_trips_through_the_store(store):
    assert agent_suspend.keep_open_sessions() == set()
    agent_suspend.set_keep_open("sess-1", True)
    agent_suspend.set_keep_open("sess-2", True)
    assert agent_suspend.keep_open_sessions() == {"sess-1", "sess-2"}
    assert agent_suspend.is_kept("sess-1")
    agent_suspend.set_keep_open("sess-1", False)
    assert agent_suspend.keep_open_sessions() == {"sess-2"}
    assert not agent_suspend.is_kept("sess-1")
    assert json.loads(store.read_text(encoding="utf-8")) == {"sess-2": True}


def test_a_corrupt_keep_open_file_reads_as_empty(store):
    store.write_text("{not json", encoding="utf-8")
    assert agent_suspend.keep_open_sessions() == set()
    assert not agent_suspend.is_kept("sess-1")
    agent_suspend.set_keep_open("sess-1", True)
    assert agent_suspend.keep_open_sessions() == {"sess-1"}


def test_a_non_object_keep_open_file_reads_as_empty(store):
    store.write_text("[1, 2]", encoding="utf-8")
    assert agent_suspend.keep_open_sessions() == set()


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    return TestClient(app)


def test_post_keep_open_without_a_csrf_token_is_refused(client):
    r = client.post(
        "/api/agent-keep-open",
        json={"pty_session_id": pty_id(), "keep": True},
    )
    assert r.status_code == 403


def test_post_keep_open_rejects_a_pty_id_that_is_not_a_uuid(client):
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    r = TestClient(app).post("/api/agent-keep-open", json={"pty_session_id": "nope", "keep": True})
    assert r.status_code == 400


def test_post_keep_open_for_an_unknown_session_is_a_409(monkeypatch, store):
    monkeypatch.setattr(agent_state, "read_session", lambda pty, taken=frozenset(): None)
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    r = TestClient(app).post("/api/agent-keep-open", json={"pty_session_id": pty_id(), "keep": True})
    assert r.status_code == 409
    assert r.json()["detail"] == "Keep open is available once the agent has replied."
    assert agent_suspend.keep_open_sessions() == set()


def test_post_keep_open_stores_the_session_and_returns_the_state(monkeypatch, store):
    monkeypatch.setattr(agent_state, "read_session", lambda pty, taken=frozenset(): "sess-1")
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    client = TestClient(app)
    r = client.post("/api/agent-keep-open", json={"pty_session_id": pty_id(), "keep": True})
    assert r.status_code == 200
    assert r.json() == {"keep_open": True}
    assert agent_suspend.is_kept("sess-1")


def test_get_keep_open_counts_only_kept_sessions_with_an_open_terminal(monkeypatch, store):
    from routes import terminal

    agent_suspend.set_keep_open("sess-1", True)
    agent_suspend.set_keep_open("sess-2", True)
    agent_suspend.set_keep_open("closed-tab", True)
    live = {pty_id(): labels("sess-1"), pty_id(): labels("sess-2"), pty_id(): labels("not-kept")}
    monkeypatch.setattr(terminal, "live_pty_labels", lambda strict=False: live)
    monkeypatch.setattr(agent_state, "read_session", lambda pty, taken=frozenset(): "sess-1")
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    r = TestClient(app).get("/api/agent-keep-open", params={"pty": pty_id()})
    assert r.json() == {"keep_open": True, "session_known": True, "kept_tabs": 2}


def test_get_keep_open_reports_state_and_kept_tab_count(monkeypatch, store):
    from routes import terminal

    agent_suspend.set_keep_open("sess-1", True)
    agent_suspend.set_keep_open("sess-2", True)
    live = {pty_id(): labels("sess-1"), pty_id(): labels("sess-2")}
    monkeypatch.setattr(terminal, "live_pty_labels", lambda strict=False: live)
    monkeypatch.setattr(agent_state, "read_session", lambda pty, taken=frozenset(): "sess-1")
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    r = TestClient(app).get("/api/agent-keep-open", params={"pty": pty_id()})
    assert r.json() == {"keep_open": True, "session_known": True, "kept_tabs": 2}


def test_get_keep_open_for_an_unknown_session(monkeypatch, store):
    monkeypatch.setattr(agent_state, "read_session", lambda pty, taken=frozenset(): None)
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    r = TestClient(app).get("/api/agent-keep-open", params={"pty": pty_id()})
    assert r.json() == {"keep_open": False, "session_known": False, "kept_tabs": 0}


def test_model_choices_for_claude_report_the_list_and_the_current_choice(monkeypatch):
    import llm.registry

    monkeypatch.setattr(llm.registry, "available_models", lambda: ["claude-opus-5-5", "DeepSeek-V4.1-Flash"])
    monkeypatch.setattr(llm.registry, "get_active_profile", lambda: {"type": "gateway"})
    monkeypatch.setattr(claude_model_picker, "tab_models", lambda: llm.registry.available_models())
    monkeypatch.setattr(claude_model_picker, "saved_model", lambda: "DeepSeek-V4.1-Flash")
    monkeypatch.setattr(claude_model_picker, "pinned_model", lambda: "claude-sonnet-5-5")
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    r = TestClient(app).get("/api/agent-model-choices", params={"agent": "claude"})
    assert r.json() == {
        "models": ["claude-opus-5-5", "DeepSeek-V4.1-Flash"],
        "current": "DeepSeek-V4.1-Flash",
        "pinned": True,
        "saved": True,
    }


def test_model_choices_for_another_agent_are_empty(monkeypatch):
    import generic_agent

    monkeypatch.setattr(generic_agent, "codex_config_routes_to_gateway", lambda profile: True)
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    r = TestClient(app).get("/api/agent-model-choices", params={"agent": "codex"})
    assert r.json() == {"models": [], "current": None, "pinned": False, "saved": False, "signin_hint": None}


def test_model_choices_carry_a_signin_hint_for_unmanaged_agents(monkeypatch):
    import generic_agent
    import llm.registry

    monkeypatch.setattr(
        llm.registry, "get_active_profile", lambda: {"type": "subscription", "provider": "chatgpt"}
    )
    app = FastAPI()
    app.include_router(agent_session_routes.router)
    client = TestClient(app)

    hint = client.get("/api/agent-model-choices", params={"agent": "opencode-bare"}).json()["signin_hint"]
    assert "/connect" in hint
    hint = client.get("/api/agent-model-choices", params={"agent": "crush"}).json()["signin_hint"]
    assert "crush login" in hint
    # A plain terminal has no LLM auth screen, so it never gets a hint.
    assert client.get("/api/agent-model-choices", params={"agent": "terminal"}).json()["signin_hint"] is None
