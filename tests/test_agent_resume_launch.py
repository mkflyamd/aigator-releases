import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_mcp
import agent_sessions as ags
import agent_state
import claude_model_picker
import generic_agent
from routes import generic_agent_routes
from security import verify_csrf

REAL_BUILD_RESUME = generic_agent.build_resume_command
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
        lambda repo, agent, sid, **kw: {"id": sid, "agent": agent, "source": "windows", "cwd": repo, "title": "Fix the login bug"} if sid == "abc-1" else None,
    )

    def fake_resume(agent, repo_path, session_id, source="windows", extra_args=(), title=""):
        calls["resume"].append(
            {"agent": agent, "repo_path": repo_path, "id": session_id, "source": source, "extra": extra_args, "title": title}
        )
        return [f"C:\\bin\\{agent}.exe", "--resume", session_id]

    monkeypatch.setattr(generic_agent, "build_resume_command", fake_resume)
    return calls


def test_resume_spawns_the_resume_command_and_pins_the_session(env):
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 200 and r.json()["created"] is True
    assert env["resume"] == [
        {"agent": "claude", "repo_path": "C:\\work\\app", "id": "abc-1", "source": "windows", "extra": ("-c", "x=1"), "title": "Fix the login bug"}
    ]
    spawn = env["spawn"][-1]
    assert spawn["command"] == [
        "C:\\bin\\claude.exe",
        "--resume",
        "abc-1",
        "--settings",
        agent_state.claude_settings_path(),
        "--mcp-config",
        agent_mcp.mcp_config_path(),
    ]
    assert spawn["cwd"] == "C:\\work\\app"
    token = spawn["env"].pop(agent_mcp.TOKEN_ENV)
    assert agent_mcp.caller_for(token)["pty_id"] == r.json()["pty_session_id"]
    assert spawn["env"] == {"K": "v", **agent_state.launch_env(r.json()["pty_session_id"])}
    assert generic_agent.pinned_session_id(r.json()["pty_session_id"]) == "abc-1"


def test_a_codex_cold_start_on_a_subscription_profile_uses_its_own_config(monkeypatch, env):
    import llm.registry
    from routes import terminal as terminal_routes

    monkeypatch.setattr(
        llm.registry, "get_active_profile",
        lambda: {"id": "s", "name": "ChatGPT", "type": "subscription", "provider": "chatgpt"},
    )
    monkeypatch.setattr(terminal_routes, "_list_host_sessions", lambda strict=False: [])
    monkeypatch.setattr(generic_agent, "effective_binding", lambda agent: None)
    monkeypatch.setattr(generic_agent, "build_command", lambda agent, repo, extra=(): [agent, repo])
    r = client().post(
        "/api/generic-agent/terminal",
        json={"agent": "codex", "project_id": "demo", "repo_path": "C:\\work\\app"},
    )
    assert r.status_code == 200 and r.json()["created"] is True
    spawn = env["spawn"][-1]
    assert spawn["command"][:1] == ["codex"]
    assert not any(
        k.startswith("ANTHROPIC_") or k in ("OPENCODE_CONFIG_CONTENT", "GATOR_OPENCODE_KEY")
        for k in spawn["env"]
    )


def test_a_saved_model_does_not_turn_a_resume_into_a_new_session(env, monkeypatch):
    monkeypatch.setattr(claude_model_picker, "sync_model_picker", lambda: False)
    monkeypatch.setattr(claude_model_picker, "launch_model", lambda override: "GLM-5", raising=False)
    monkeypatch.setattr(claude_model_picker, "saved_model", lambda: "GLM-5")
    client().post("/api/generic-agent/terminal", json=BODY)
    command = env["spawn"][-1]["command"]
    assert command[1:3] == ["--resume", "abc-1"]
    assert command[command.index("--model") + 1] == "GLM-5"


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


def test_a_start_in_another_worktree_does_not_reattach_the_main_folders_agent(env, monkeypatch, tmp_path):
    # A live agent is recorded for the project in the main folder. The user
    # selects a different worktree and presses Start (no resume): that is a new
    # terminal in that worktree, so the main-folder agent must not be reattached.
    import routes.terminal as terminal
    from types import SimpleNamespace

    main_folder = str(tmp_path / "main")
    worktree = str(tmp_path / "wt")
    (tmp_path / "main").mkdir()
    (tmp_path / "wt").mkdir()
    monkeypatch.setattr(generic_agent, "_pty_cwd", {})
    monkeypatch.setattr(generic_agent, "_active_sessions", {("demo", "claude"): "main-pty"})
    generic_agent.remember_session_cwd("main-pty", main_folder)
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False))
    # A fresh spawn needs a command; the point here is which folder it uses.
    monkeypatch.setattr(generic_agent, "build_command", lambda *a, **kw: ["claude"])
    body = {"agent": "claude", "project_id": "demo", "repo_path": main_folder, "cwd": worktree}
    r = client().post("/api/generic-agent/terminal", json=body).json()
    assert r["created"] is True and r["pty_session_id"] != "main-pty"
    assert env["spawn"][-1]["cwd"] == worktree


def test_a_start_in_the_same_folder_reattaches_its_agent_and_reports_the_cwd(env, monkeypatch, tmp_path):
    # The folder matches the recorded terminal, so Start reconnects to it and
    # answers with the authoritative cwd (adopted as the label's folder).
    import routes.terminal as terminal
    from types import SimpleNamespace

    folder = str(tmp_path / "main")
    (tmp_path / "main").mkdir()
    monkeypatch.setattr(generic_agent, "_pty_cwd", {})
    monkeypatch.setattr(generic_agent, "_active_sessions", {("demo", "claude"): "live-pty"})
    generic_agent.remember_session_cwd("live-pty", folder)
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False))
    body = {"agent": "claude", "project_id": "demo", "repo_path": folder, "cwd": folder}
    r = client().post("/api/generic-agent/terminal", json=body).json()
    assert r["created"] is False and r["pty_session_id"] == "live-pty"
    assert generic_agent.normalize_cwd(r["cwd"]) == generic_agent.normalize_cwd(folder)
    assert env["spawn"] == []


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
    assert second["pty_session_id"] == first["pty_session_id"]
    assert second["created"] is False
    # Same folder; both report its normalized path.
    assert second["cwd"] == first["cwd"]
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
    monkeypatch.setattr(agent_state, "crush_supports_hooks", lambda exe: True)
    monkeypatch.setattr(generic_agent, "find_agent_binary", lambda agent: f"C:\\bin\\{agent}.exe")
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "crush"})
    assert r.status_code == 200
    assert env["resume"][-1]["agent"] == "crush" and env["resume"][-1]["id"] == "abc-1"
    spawn = env["spawn"][-1]
    assert spawn["command"] == ["C:\\bin\\crush.exe", "--resume", "abc-1"]
    pty = r.json()["pty_session_id"]
    token = spawn["env"].pop(agent_mcp.TOKEN_ENV)
    assert agent_mcp.caller_for(token) == {"pty_id": pty, "project_id": "demo", "agent": "crush"}
    assert spawn["env"] == {"CRUSH_GLOBAL_CONFIG": "cfg", **agent_state.launch_env(pty)}
    assert generic_agent.linked_session_id(pty) == "abc-1"


def test_a_crush_terminal_gets_no_token_when_its_hooks_cannot_be_confirmed(env, monkeypatch):
    monkeypatch.setattr(generic_agent, "build_crush_env", lambda: {"CRUSH_GLOBAL_CONFIG": "cfg"})
    monkeypatch.setattr(agent_state, "crush_supports_hooks", lambda exe: False)
    monkeypatch.setattr(generic_agent, "find_agent_binary", lambda agent: f"C:\\bin\\{agent}.exe")
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "crush"})
    assert r.status_code == 200
    assert agent_mcp.TOKEN_ENV not in env["spawn"][-1]["env"]
    assert not agent_mcp.holds_token(r.json()["pty_session_id"])


def test_a_resumed_opencode_terminal_passes_the_session_to_the_bare_command(env, monkeypatch):
    seen = []

    def fake_bare(repo_path, session_id=None):
        seen.append((repo_path, session_id))
        return ["C:\\bin\\opencode.exe", "--session", session_id, repo_path]

    monkeypatch.setattr(generic_agent, "build_opencode_bare_command", fake_bare)
    monkeypatch.setattr(generic_agent, "build_opencode_bare_env", lambda: {"OPENCODE_CONFIG_CONTENT": "{}"})
    monkeypatch.setattr(agent_state, "opencode_supports_plugin", lambda exe: True)
    monkeypatch.setattr(generic_agent, "find_agent_binary", lambda agent: f"C:\\bin\\{agent}.exe")
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "opencode-bare"})
    assert r.status_code == 200
    assert seen == [("C:\\work\\app", "abc-1")]
    pty = r.json()["pty_session_id"]
    spawn_env = dict(env["spawn"][-1]["env"])
    token = spawn_env.pop(agent_mcp.TOKEN_ENV)
    assert agent_mcp.caller_for(token) == {"pty_id": pty, "project_id": "demo", "agent": "opencode-bare"}
    assert spawn_env == {"OPENCODE_CONFIG_CONTENT": "{}", **agent_state.launch_env(pty)}
    assert generic_agent.linked_session_id(pty) == "abc-1"


def test_an_opencode_terminal_gets_no_token_when_plugins_cannot_be_confirmed(env, monkeypatch):
    monkeypatch.setattr(generic_agent, "build_opencode_bare_command", lambda repo, sid=None: ["C:\\bin\\opencode.exe", repo])
    monkeypatch.setattr(generic_agent, "build_opencode_bare_env", lambda: {"OPENCODE_CONFIG_CONTENT": "{}"})
    monkeypatch.setattr(agent_state, "opencode_supports_plugin", lambda exe: False)
    monkeypatch.setattr(generic_agent, "find_agent_binary", lambda agent: f"C:\\bin\\{agent}.exe")
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "opencode-bare"})
    assert r.status_code == 200
    assert agent_mcp.TOKEN_ENV not in env["spawn"][-1]["env"]
    assert not agent_mcp.holds_token(r.json()["pty_session_id"])


def test_a_resumed_codex_terminal_is_linked_to_its_session(env, monkeypatch):
    monkeypatch.setattr(
        ags, "find_session",
        lambda repo, agent, sid, **kw: {"id": sid, "agent": agent, "source": "windows", "cwd": repo},
    )
    r = client().post("/api/generic-agent/terminal", json={**BODY, "agent": "codex", "resume_id": "x1"})
    pty = r.json()["pty_session_id"]
    assert generic_agent.linked_session_id(pty) == "x1"
    assert generic_agent.pinned_session_id(pty) is None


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


async def test_a_wake_resumes_under_the_old_terminal_id_and_marks_who_woke_it(env, monkeypatch):
    cleared = []
    monkeypatch.setattr(agent_state, "clear", cleared.append)
    req = generic_agent_routes.GenericAgentTerminalRequest(**BODY)
    old = "11111111-2222-3333-4444-555555555555"
    result = await generic_agent_routes.resume_suspended(req, old, "Turn issues", "please look")
    assert (result["pty_session_id"], result["created"]) == (old, True)
    spawn = env["spawn"][-1]
    assert spawn["sid"] == old
    assert spawn["meta"]["woken_by"] == "Turn issues" and spawn["meta"]["woken_preview"] == "please look"
    assert spawn["meta"]["woken_at"].isdigit()
    assert spawn["meta"]["project_id"] == "demo" and spawn["meta"]["agent"] == "claude"
    assert cleared == [old]
    assert generic_agent.pinned_session_id(old) == "abc-1"
    assert agent_mcp.caller_for(spawn["env"][agent_mcp.TOKEN_ENV])["pty_id"] == old


def test_an_ordinary_resume_takes_a_new_terminal_id_and_is_not_marked_as_woken(env):
    r = client().post("/api/generic-agent/terminal", json=BODY)
    spawn = env["spawn"][-1]
    assert spawn["sid"] == r.json()["pty_session_id"]
    assert "woken_by" not in spawn["meta"]


async def test_a_wake_of_a_session_that_is_already_running_returns_that_terminal(env, monkeypatch):
    import routes.terminal as terminal
    from types import SimpleNamespace

    monkeypatch.setattr(generic_agent, "ptys_for_session", lambda agent, sid: ["live-1"])
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: SimpleNamespace(done=False))
    req = generic_agent_routes.GenericAgentTerminalRequest(**BODY)
    result = await generic_agent_routes.resume_suspended(req, "old-pty", "Turn issues")
    assert (result["pty_session_id"], result["created"]) == ("live-1", False)
    assert env["spawn"] == []


OLD_PTY = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def real_command(env, monkeypatch):
    monkeypatch.setattr(generic_agent, "build_resume_command", REAL_BUILD_RESUME)
    monkeypatch.setattr(generic_agent, "find_agent_binary", lambda agent: f"C:/bin/{agent}.exe")
    recorded = []
    monkeypatch.setattr(agent_state, "record_launch_mode", lambda pty, mode: recorded.append((pty, mode)))
    return recorded


@pytest.mark.parametrize("saved, flag", [("default", "manual"), ("plan", "plan"), ("auto", "auto")])
async def test_a_wake_resumes_in_the_saved_mode_with_the_flag_before_the_resume_verb(real_command, env, saved, flag):
    req = generic_agent_routes.GenericAgentTerminalRequest(**BODY)
    await generic_agent_routes.resume_suspended(req, OLD_PTY, "Teams chat", permission_mode=saved)
    command = env["spawn"][-1]["command"]
    assert command[command.index("--permission-mode") + 1] == flag
    assert command.index("--permission-mode") < command.index("--resume")
    assert command[command.index("--resume") + 1] == "abc-1"
    assert real_command == [(OLD_PTY, saved)]


@pytest.mark.parametrize("saved", ["bypassPermissions", "acceptEdits", "dontAsk", "nonsense", None])
async def test_a_wake_never_passes_a_mode_it_has_not_vetted(real_command, env, saved):
    req = generic_agent_routes.GenericAgentTerminalRequest(**BODY)
    await generic_agent_routes.resume_suspended(req, OLD_PTY, "Teams chat", permission_mode=saved)
    assert "--permission-mode" not in env["spawn"][-1]["command"]
    assert real_command == []


def test_a_resume_from_the_desk_takes_no_mode_flag(real_command, env):
    client().post("/api/generic-agent/terminal", json=BODY)
    assert "--permission-mode" not in env["spawn"][-1]["command"]
    assert real_command == []


@pytest.fixture
def remote_list(monkeypatch, tmp_path):
    from remote import state as remote_state
    from remote.master import Master

    stored = remote_state.State(tmp_path / "remote.json")
    monkeypatch.setattr(remote_state, "_shared", stored)

    def put(mode, session_id="abc-1", on=True):
        entry = {"session_id": session_id, "mode": mode}
        stored.update_away(lambda _: {"set_at": 1.0, "seen": [], "sessions": [entry]})
        Master(stored).arm() if on else Master(stored).disarm()

    return put


@pytest.mark.parametrize("saved, flag", [("default", "manual"), ("plan", "plan"), ("auto", "auto")])
def test_a_session_on_the_remote_list_is_reopened_in_its_saved_mode(real_command, env, remote_list, saved, flag):
    remote_list(saved)
    pty_id = client().post("/api/generic-agent/terminal", json=BODY).json()["pty_session_id"]
    command = env["spawn"][-1]["command"]
    assert command[command.index("--permission-mode") + 1] == flag
    assert real_command == [(pty_id, saved)]


@pytest.mark.parametrize(
    "listed",
    [
        {"mode": "bypassPermissions"},
        {"mode": None},
        {"mode": "default", "on": False},
        {"mode": "default", "session_id": "someone-else"},
    ],
)
def test_other_reopened_sessions_take_no_mode_flag(real_command, env, remote_list, listed):
    remote_list(**listed)
    client().post("/api/generic-agent/terminal", json=BODY)
    assert "--permission-mode" not in env["spawn"][-1]["command"]
    assert real_command == []


async def test_the_mode_a_wake_saved_wins_over_the_remote_list(real_command, env, remote_list):
    remote_list("auto")
    req = generic_agent_routes.GenericAgentTerminalRequest(**BODY)
    await generic_agent_routes.resume_suspended(req, OLD_PTY, "Teams chat", permission_mode="plan")
    assert real_command == [(OLD_PTY, "plan")]


LIVE_PROC = {
    "pid": 4242, "session_id": "abc-1", "name": "work", "started_at": 1.0, "created": 99.5,
    "source": "claude-registry",
}


def test_resume_of_a_session_open_in_another_window_is_a_409_with_the_process(env, monkeypatch):
    import agent_liveness

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "session_live" and detail["processes"] == [LIVE_PROC]
    assert env["spawn"] == []


def test_a_duplicate_of_a_session_open_elsewhere_cannot_be_forced(env, monkeypatch):
    import agent_liveness

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    r = client().post("/api/generic-agent/terminal", json={**BODY, "allow_duplicate": True})
    assert r.status_code == 409
    assert env["spawn"] == []


def test_the_409_names_where_the_session_is_open(env, monkeypatch):
    import agent_liveness

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    monkeypatch.setattr(agent_liveness, "location_label", lambda pid: "Orca")
    monkeypatch.setattr(agent_liveness, "closable", lambda agent, pid: (True, None))
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.json()["detail"]["where"] == {
        "app": "Orca", "pid": 4242, "created": 99.5, "session_id": "abc-1", "can_close": True, "reason": None,
    }


def test_resume_of_a_session_a_gator_terminal_runs_reattaches_instead_of_duplicating(env, monkeypatch):
    import agent_liveness
    import routes.terminal as terminal

    class _Live:
        done = False

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    monkeypatch.setattr(terminal, "pty_pid_map", lambda strict=False: {1: "p-owner"})
    monkeypatch.setattr(agent_liveness, "owning_pty", lambda pid, owners: "p-owner" if pid == 4242 else None)
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: _Live() if sid == "p-owner" else None)
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 200
    assert r.json() == {"pty_session_id": "p-owner", "created": False}
    assert env["spawn"] == []


def test_resume_still_409s_when_the_owning_terminal_is_gone(env, monkeypatch):
    import agent_liveness
    import routes.terminal as terminal

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    monkeypatch.setattr(terminal, "pty_pid_map", lambda strict=False: {1: "p-owner"})
    monkeypatch.setattr(agent_liveness, "owning_pty", lambda pid, owners: "p-owner")
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: None)
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "session_live"


def test_pty_pid_map_keeps_local_owners_and_logs_when_the_host_list_fails(monkeypatch, caplog):
    import routes.terminal as terminal
    from types import SimpleNamespace

    local = SimpleNamespace(pid=77, done=False)
    monkeypatch.setattr(terminal, "_pty_sessions", {"p-local": local})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: {"port": 1})
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")

    def boom(info, msg):
        raise terminal.pty_client.HostError("down")

    monkeypatch.setattr(terminal.pty_client, "host_request", boom)
    with caplog.at_level("WARNING"):
        assert terminal.pty_pid_map() == {77: "p-local"}
    assert "PTY host list failed" in caplog.text


def test_resume_refuses_to_spawn_when_the_owner_lookup_fails(env, monkeypatch):
    import agent_liveness
    import routes.terminal as terminal

    def boom(info, msg):
        raise terminal.pty_client.HostError("down")

    monkeypatch.setattr(agent_liveness, "live_processes", lambda agent, sid=None: [LIVE_PROC])
    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: {"port": 1})
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")
    monkeypatch.setattr(terminal.pty_client, "host_request", boom)
    r = client().post("/api/generic-agent/terminal", json=BODY)
    assert r.status_code == 503
    assert env["spawn"] == []


def test_pty_pid_map_strict_raises_when_the_host_list_fails(monkeypatch):
    import routes.terminal as terminal

    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: {"port": 1})
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")

    def boom(info, msg):
        raise terminal.pty_client.HostError("down")

    monkeypatch.setattr(terminal.pty_client, "host_request", boom)
    with pytest.raises(terminal.pty_client.HostError):
        terminal.pty_pid_map(strict=True)


TAKEOVER = {"agent": "claude", "repo_path": "C:\work\app", "resume_id": "abc-1", "pid": 4242, "created": 99.5}


@pytest.fixture
def takeover_env(env, monkeypatch):
    import agent_liveness
    import routes.terminal as terminal

    calls = []
    monkeypatch.setattr(terminal, "pty_pid_map", lambda strict=False: {1: "p-owner"})

    def fake_takeover(agent, session_id, owners, pid, created):
        calls.append((agent, session_id, owners, pid, created))
        return [4242]

    monkeypatch.setattr(agent_liveness, "takeover", fake_takeover)
    return calls


def test_takeover_ends_the_outside_process_and_does_not_spawn(takeover_env, env):
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 200 and r.json() == {"terminated": [4242]}
    assert takeover_env == [("claude", "abc-1", {1: "p-owner"}, 4242, 99.5)]
    assert env["spawn"] == []


def test_takeover_rejects_an_unknown_session_without_ending_anything(takeover_env):
    r = client().post("/api/generic-agent/takeover", json={**TAKEOVER, "resume_id": "nope"})
    assert r.status_code == 404
    assert takeover_env == []


def test_takeover_rejects_a_malformed_id_and_an_unsupported_agent(takeover_env):
    assert client().post("/api/generic-agent/takeover", json={**TAKEOVER, "resume_id": "../x"}).status_code == 400
    assert client().post("/api/generic-agent/takeover", json={**TAKEOVER, "agent": "bogus"}).status_code == 400
    assert takeover_env == []


def test_takeover_that_cannot_end_the_process_is_a_409_and_never_duplicates(takeover_env, env, monkeypatch):
    import agent_liveness

    def refuse(agent, session_id, owners, pid, created):
        raise agent_liveness.TakeoverError("Gator could not close it (access denied).")

    monkeypatch.setattr(agent_liveness, "takeover", refuse)
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "takeover_failed", "message": "Gator could not close it (access denied)."}
    assert env["spawn"] == []


def test_takeover_of_a_process_that_changed_since_the_dialog_is_a_409_with_its_own_code(takeover_env, env, monkeypatch):
    import agent_liveness

    def changed(agent, session_id, owners, pid, created):
        raise agent_liveness.TakeoverError("no longer the same", code="process_changed")

    monkeypatch.setattr(agent_liveness, "takeover", changed)
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "process_changed"
    assert env["spawn"] == []


@pytest.mark.parametrize("missing", ["pid", "created"])
def test_takeover_without_the_confirmed_process_identity_is_rejected(takeover_env, missing):
    body = {k: v for k, v in TAKEOVER.items() if k != missing}
    assert client().post("/api/generic-agent/takeover", json=body).status_code == 422
    assert takeover_env == []


def test_takeover_refuses_when_the_owner_lookup_fails(takeover_env, monkeypatch):
    import routes.terminal as terminal

    def boom(strict=False):
        raise terminal.pty_client.HostError("down")

    monkeypatch.setattr(terminal, "pty_pid_map", boom)
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 503
    assert takeover_env == []


def _host_file_with(tmp_path, monkeypatch, content):
    import pty_client

    path = tmp_path / "host.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(pty_client, "host_file", lambda key: path)
    return pty_client


def test_a_live_host_process_that_does_not_answer_counts_as_unreachable(tmp_path, monkeypatch):
    import os

    pty_client = _host_file_with(tmp_path, monkeypatch, '{"pid": %d, "port": 1}' % os.getpid())
    assert pty_client.host_alive_but_unreachable("k") is True


@pytest.mark.parametrize("content", [None, "not json", "{}", '{"pid": 2147480000}'])
def test_no_host_a_garbled_host_file_or_a_dead_host_is_not_unreachable(tmp_path, monkeypatch, content):
    pty_client = _host_file_with(tmp_path, monkeypatch, content)
    assert pty_client.host_alive_but_unreachable("k") is False


def test_pty_pid_map_strict_raises_when_a_live_host_does_not_answer(monkeypatch):
    import routes.terminal as terminal

    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: None)
    monkeypatch.setattr(terminal.pty_client, "host_alive_but_unreachable", lambda key: True)
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")
    with pytest.raises(terminal.pty_client.HostError):
        terminal.pty_pid_map(strict=True)
    assert terminal.pty_pid_map() == {}


def test_pty_pid_map_strict_allows_no_host_at_all(monkeypatch):
    import routes.terminal as terminal

    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: None)
    monkeypatch.setattr(terminal.pty_client, "host_alive_but_unreachable", lambda key: False)
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")
    assert terminal.pty_pid_map(strict=True) == {}


def test_takeover_ends_nothing_when_the_pty_host_is_alive_but_silent(env, monkeypatch):
    import agent_liveness
    import routes.terminal as terminal

    ended = []
    monkeypatch.setattr(agent_liveness, "takeover", lambda *a: ended.append(a) or [1])
    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: None)
    monkeypatch.setattr(terminal.pty_client, "host_alive_but_unreachable", lambda key: True)
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 503
    assert ended == []


def _old_host_without_pids(monkeypatch):
    import routes.terminal as terminal

    monkeypatch.setattr(terminal, "_pty_sessions", {})
    monkeypatch.setattr(terminal.pty_client, "host_enabled", lambda: True)
    monkeypatch.setattr(terminal.pty_client, "find_host", lambda key: {"port": 1})
    monkeypatch.setattr(terminal.pty_client, "instance_key", lambda: "k")
    monkeypatch.setattr(
        terminal.pty_client, "host_request", lambda info, msg: {"ok": True, "sessions": [{"id": "s1", "done": False}]}
    )
    return terminal


def test_pty_pid_map_strict_fails_closed_when_the_host_list_has_no_pids(monkeypatch):
    terminal = _old_host_without_pids(monkeypatch)
    with pytest.raises(terminal.pty_client.HostError):
        terminal.pty_pid_map(strict=True)
    assert terminal.pty_pid_map() == {}


def test_takeover_ends_nothing_when_an_older_pty_host_does_not_report_pids(env, monkeypatch):
    import agent_liveness

    ended = []
    monkeypatch.setattr(agent_liveness, "takeover", lambda *a: ended.append(a) or [1])
    _old_host_without_pids(monkeypatch)
    r = client().post("/api/generic-agent/takeover", json=TAKEOVER)
    assert r.status_code == 503
    assert ended == []
