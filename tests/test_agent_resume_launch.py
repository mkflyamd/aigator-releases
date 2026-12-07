import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_sessions as ags
import generic_agent
from routes import generic_agent_routes
from security import verify_csrf

BODY = {"agent": "claude", "project_id": "demo", "repo_path": "C:\\work\\app", "resume_id": "abc-1"}


def client():
    app = FastAPI()
    app.include_router(generic_agent_routes.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    return TestClient(app)


@pytest.fixture
def env(monkeypatch):
    calls = {"spawn": [], "resume": []}

    import routes.terminal as terminal

    monkeypatch.setattr(terminal, "create_pty_session", lambda sid, **kw: calls["spawn"].append({"sid": sid, **kw}))
    monkeypatch.setattr(generic_agent, "wsl_agents", lambda: (None, {}))
    monkeypatch.setattr(generic_agent, "effective_binding", lambda agent: (("-c", "x=1"), {"K": "v"}))
    monkeypatch.setattr(generic_agent, "_pinned_sessions", {})
    monkeypatch.setattr(generic_agent, "_linked_sessions", {})
    monkeypatch.setattr(generic_agent, "_active_sessions", {})
    monkeypatch.setattr(
        ags, "find_session",
        lambda repo, agent, sid, **kw: {"id": sid, "agent": agent, "source": "windows", "cwd": repo} if sid == "abc-1" else None,
    )

    def fake_resume(agent, repo_path, session_id, source="windows", extra_args=()):
        calls["resume"].append({"agent": agent, "repo_path": repo_path, "id": session_id, "source": source, "extra": extra_args})
        return [f"C:\\bin\\{agent}.exe", "--resume", session_id]

    monkeypatch.setattr(generic_agent, "build_resume_command", fake_resume)
    return calls


def test_resume_spawns_the_resume_command_and_pins_the_session(env):
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 200 and r.json()["created"] is True
    assert env["resume"] == [
        {"agent": "claude", "repo_path": "C:\\work\\app", "id": "abc-1", "source": "windows", "extra": ("-c", "x=1")}
    ]
    spawn = env["spawn"][-1]
    assert spawn["command"] == ["C:\\bin\\claude.exe", "--resume", "abc-1"]
    assert spawn["cwd"] == "C:\\work\\app"
    assert spawn["env"] == {"K": "v"}
    assert generic_agent.pinned_session_id(r.json()["pty_session_id"]) == "abc-1"


def test_resume_of_a_worktree_session_spawns_in_that_worktree(env, monkeypatch, tmp_path):
    rec = {"id": "abc-1", "agent": "claude", "source": "windows", "cwd": str(tmp_path)}
    monkeypatch.setattr(ags, "find_session", lambda repo, agent, sid, **kw: rec)
    client().post("/api/generic-agent/terminal", json=BODY)
    assert env["spawn"][-1]["cwd"] == str(tmp_path)


def test_resume_always_spawns_even_when_a_live_session_exists(env, monkeypatch):
    import routes.terminal as terminal
    from types import SimpleNamespace

    monkeypatch.setattr(generic_agent, "_active_sessions", {("demo", "claude"): "existing"})
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False))
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.json()["created"] is True and r.json()["pty_session_id"] != "existing"
    assert len(env["spawn"]) == 1


def test_resume_of_a_wsl_session_runs_in_its_distro_with_the_linux_path(env, monkeypatch):
    wsl = {"id": "abc-1", "agent": "claude", "source": "wsl:Ubuntu", "cwd": "/mnt/c/work/app"}
    monkeypatch.setattr(ags, "find_session", lambda repo, agent, sid, **kw: wsl)
    client().post("/api/generic-agent/terminal", json=BODY)
    assert env["resume"][-1]["repo_path"] == "/mnt/c/work/app"
    assert env["resume"][-1]["source"] == "wsl:Ubuntu"
    assert env["spawn"][-1]["cwd"] == "C:\\work\\app"


def test_resume_rejects_bad_requests(env):
    c = client()
    assert c.post("/api/generic-agent/terminal", json={**BODY, "agent": "aider"}).status_code == 400
    assert c.post("/api/generic-agent/terminal", json={**BODY, "resume_id": "bad id"}).status_code == 400
    assert c.post("/api/generic-agent/terminal", json={**BODY, "handoff_id": "f" * 32}).status_code == 400
    assert c.post("/api/generic-agent/terminal", json={**BODY, "resume_id": "missing"}).status_code == 404
    assert env["spawn"] == []


def test_resume_that_cannot_run_here_is_409(env, monkeypatch):
    monkeypatch.setattr(generic_agent, "build_resume_command", lambda *a, **kw: None)
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 409
    assert env["spawn"] == []


def test_resuming_a_session_that_is_already_live_reuses_its_terminal(env, monkeypatch):
    import routes.terminal as terminal
    from types import SimpleNamespace

    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False))
    c = client()
    first = c.post("/api/generic-agent/terminal", json=BODY).json()
    second = c.post("/api/generic-agent/terminal", json=BODY).json()
    assert first["created"] is True
    assert second == {"pty_session_id": first["pty_session_id"], "created": False}
    assert len(env["spawn"]) == 1


def test_resuming_after_the_terminal_exited_spawns_again(env, monkeypatch):
    import routes.terminal as terminal
    from types import SimpleNamespace

    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=True))
    c = client()
    c.post("/api/generic-agent/terminal", json=BODY)
    assert c.post("/api/generic-agent/terminal", json=BODY).json()["created"] is True
    assert len(env["spawn"]) == 2


def test_a_resumed_crush_terminal_keeps_the_gateway_env_and_links_its_session(env, monkeypatch):
    monkeypatch.setattr(generic_agent, "build_crush_env", lambda: {"CRUSH_GLOBAL_CONFIG": "cfg"})
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "crush"})
    assert r.status_code == 200
    assert env["resume"][-1]["agent"] == "crush" and env["resume"][-1]["id"] == "abc-1"
    spawn = env["spawn"][-1]
    assert spawn["command"] == ["C:\\bin\\crush.exe", "--resume", "abc-1"]
    assert spawn["env"] == {"CRUSH_GLOBAL_CONFIG": "cfg"}
    assert generic_agent.linked_session_id(r.json()["pty_session_id"]) == "abc-1"


def test_a_resumed_opencode_terminal_passes_the_session_to_the_bare_command(env, monkeypatch):
    seen = []

    def fake_bare(repo_path, session_id=None):
        seen.append((repo_path, session_id))
        return ["C:\\bin\\opencode.exe", "--session", session_id, repo_path]

    monkeypatch.setattr(generic_agent, "build_opencode_bare_command", fake_bare)
    monkeypatch.setattr(generic_agent, "build_opencode_bare_env", lambda: {"OPENCODE_CONFIG_CONTENT": "{}"})
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "opencode-bare"})
    assert r.status_code == 200
    assert seen == [("C:\\work\\app", "abc-1")]
    assert env["spawn"][-1]["env"] == {"OPENCODE_CONFIG_CONTENT": "{}"}
    assert generic_agent.linked_session_id(r.json()["pty_session_id"]) == "abc-1"


def test_a_resumed_codex_terminal_is_linked_to_its_session(env, monkeypatch):
    monkeypatch.setattr(
        ags, "find_session",
        lambda repo, agent, sid, **kw: {"id": sid, "agent": agent, "source": "windows", "cwd": repo},
    )
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "codex", "resume_id": "x1"})
    pty = r.json()["pty_session_id"]
    assert generic_agent.linked_session_id(pty) == "x1"
    assert generic_agent.pinned_session_id(pty) is None


LIVE_PROC = {"pid": 4242, "session_id": "abc-1", "name": "work", "started_at": 1.0, "source": "claude-registry"}


def test_resume_of_a_session_open_in_another_window_is_a_409_with_the_process(env, monkeypatch):
    import agent_liveness

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "session_live" and detail["processes"] == [LIVE_PROC]
    assert env["spawn"] == []


def test_allow_duplicate_resumes_despite_a_live_process(env, monkeypatch):
    import agent_liveness

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    r = client().post("/api/generic-agent/terminal", json={**BODY, "allow_duplicate": True})
    assert r.status_code == 200 and r.json()["created"] is True
    assert len(env["spawn"]) == 1


def test_resuming_after_a_backend_restart_reattaches_the_host_session(env, monkeypatch):
    # A restart empties the in-memory link table but the PTY host still holds the
    # session, labelled with the same stored session_id. Resume must find it there
    # and reattach, not start a second process on one transcript.
    import routes.terminal as terminal
    from types import SimpleNamespace

    monkeypatch.setattr(generic_agent, "_linked_sessions", {})
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False) if sid == "host-1" else None)
    # The host has the session; the old in-memory linker does not.
    monkeypatch.setattr(
        terminal, "find_host_session",
        lambda owner: "host-1" if owner.get("session_id") == "abc-1" else None,
    )
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 200
    assert r.json() == {"pty_session_id": "host-1", "created": False}
    assert env["spawn"] == []  # reattached, nothing new spawned
    # The link is repaired so the next lookup is in-memory again.
    assert generic_agent.linked_session_id("host-1") == "abc-1"


def test_resume_opens_opencode_in_the_stored_worktree_not_the_main_checkout(env, monkeypatch, tmp_path):
    # A stored worktree session must reopen in its own worktree; the POSIX branch
    # passes req.repo_path, so this regressed to the main checkout before.
    seen = []
    monkeypatch.setattr(
        ags, "find_session",
        lambda repo, agent, sid, **kw: {"id": sid, "agent": agent, "source": "windows", "cwd": str(tmp_path)},
    )

    def fake_bare(repo_path, session_id=None):
        seen.append((repo_path, session_id))
        return ["C:\\bin\\opencode.exe", "--session", session_id, repo_path]

    monkeypatch.setattr(generic_agent, "build_opencode_bare_command", fake_bare)
    monkeypatch.setattr(generic_agent, "build_opencode_bare_env", lambda: {"OPENCODE_CONFIG_CONTENT": "{}"})
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "opencode-bare"})
    assert r.status_code == 200
    assert seen == [(str(tmp_path), "abc-1")]
    assert env["spawn"][-1]["cwd"] == str(tmp_path)
