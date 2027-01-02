"""Agent session history: this project's past and live agent sessions.

Resume goes through POST /api/generic-agent/terminal (resume_id), which already
requires CSRF. The one write here, POST /api/agent-keep-open, is CSRF-protected too.
"""

from __future__ import annotations

import asyncio
import uuid

import agent_handoff
import agent_liveness
import agent_sessions
import agent_state
import agent_suspend
import claude_model_picker
import generic_agent
from fastapi import APIRouter, Depends, HTTPException, Query
from llm import gateway
from pydantic import BaseModel
from security import verify_csrf
from skills.code_agent import projects as code_projects

router = APIRouter()


def _repo_path(project_name: str) -> str:
    repo_path = (code_projects.get_project(project_name) or {}).get("repo_path")
    if not repo_path:
        raise HTTPException(status_code=404, detail="Unknown project.")
    return repo_path


def _live_terminals(pty: list[str]) -> list[dict]:
    live = []
    for item in pty:
        agent, _, pty_id = item.partition(":")
        if agent not in agent_sessions.AGENTS or not pty_id:
            continue
        session_id = generic_agent.linked_session_id(pty_id)
        created_at = agent_handoff._session_started_at(pty_id)
        if session_id is None and created_at is None:
            # A suspended tab has no PTY, but it still owns its stored session.
            suspended = agent_suspend.suspended_record(pty_id)
            if not suspended or suspended.get("agent") != agent:
                continue
            session_id = suspended.get("session_id")
        live.append({"agent": agent, "pty_session_id": pty_id, "session_id": session_id, "created_at": created_at})
    return live


def _join_live_processes(records: list[dict], redact) -> list[dict]:
    """Mark sessions open outside Gator and show the live process's own name for any live session."""
    import pty_client

    from routes import terminal

    newest = {}
    for agent in {r["agent"] for r in records}:
        for proc in sorted(agent_liveness.live_processes(agent), key=lambda p: p["started_at"]):
            newest[(agent, proc["session_id"])] = proc
    owners_known = True
    owners = {}
    if newest:
        try:
            owners = terminal.pty_pid_map(True)
        except pty_client.HostError:
            owners_known = False
            owners = terminal.pty_pid_map()
    out = []
    for rec in records:
        proc = newest.get((rec["agent"], rec["id"]))
        if proc is None:
            out.append(rec)
            continue
        rec = dict(rec)
        if proc["name"]:
            rec["title"] = redact(proc["name"])
        owner = agent_liveness.owning_pty(proc["pid"], owners)
        if owner:
            rec["pty_session_id"] = owner
        # Emit the flag on every live record (not only the true case) so /api/agent-sessions
        # responses are key-consistent: a client can read live_elsewhere without a has-key check.
        rec["live_elsewhere"] = "pty_session_id" not in rec
        if rec["live_elsewhere"]:
            rec["live_elsewhere_in"] = agent_liveness.describe(rec["agent"], proc, owners_known)
        out.append(rec)
    return out


def _list_sessions(repo_path: str, pty: list[str]) -> dict:
    agents = tuple(a for a in agent_sessions.AGENTS if generic_agent.is_installed(a))
    agent_sessions.ensure_fresh(repo_path)
    records = agent_sessions.scan_project(repo_path, agents=agents)
    wsl, pending = agent_sessions.wsl_sessions(repo_path)
    records = sorted([*records, *wsl], key=lambda r: r["last_active_at"], reverse=True)
    records = records[: agent_sessions.MAX_SESSIONS]
    red = agent_handoff.Redactor(agent_handoff._configured_api_keys())
    records = [dict(r, title=red(r["title"])) for r in records]
    joined = _join_live_processes(agent_sessions.join_live(records, _live_terminals(pty)), red)
    return {"sessions": [agent_sessions.public(r) for r in joined], "wsl_pending": pending}


@router.get("/api/agent-sessions")
async def list_agent_sessions(project_name: str, pty: list[str] = Query(default=[])):
    repo_path = _repo_path(project_name)
    return await asyncio.to_thread(_list_sessions, repo_path, pty)


@router.get("/api/agent-state")
async def agent_state_for(pty: list[str] = Query(default=[])):
    return {"states": await asyncio.to_thread(agent_state.read_states, pty)}


def _session_for_pty(pty_id: str) -> str | None:
    try:
        uuid.UUID(pty_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid terminal id.")
    from routes import terminal

    live = terminal.live_pty_labels().get(pty_id) or {}
    if live.get("session_id"):
        return live["session_id"]
    record = agent_suspend.suspended_record(pty_id) or {}
    return record.get("session_id") or agent_state.read_session(pty_id)


def _kept_live_tabs() -> int:
    """Kept sessions with a terminal open now; the store also holds sessions whose tab closed."""
    from routes import terminal

    live = {meta.get("session_id") for meta in terminal.live_pty_labels().values()}
    return len(agent_suspend.keep_open_sessions() & live)


@router.get("/api/agent-keep-open")
async def keep_open_for(pty: str):
    session_id = await asyncio.to_thread(_session_for_pty, pty)
    kept_tabs = await asyncio.to_thread(_kept_live_tabs)
    if session_id is None:
        return {"keep_open": False, "session_known": False, "kept_tabs": kept_tabs}
    keep_open = await asyncio.to_thread(agent_suspend.is_kept, session_id)
    return {"keep_open": keep_open, "session_known": True, "kept_tabs": kept_tabs}


class KeepOpenRequest(BaseModel):
    pty_session_id: str
    keep: bool


@router.post("/api/agent-keep-open", dependencies=[Depends(verify_csrf)])
async def set_keep_open(req: KeepOpenRequest):
    session_id = await asyncio.to_thread(_session_for_pty, req.pty_session_id)
    if session_id is None:
        raise HTTPException(status_code=409, detail="Keep open is available once the agent has replied.")
    await asyncio.to_thread(agent_suspend.set_keep_open, session_id, req.keep)
    return {"keep_open": req.keep}


_SIGNIN_HINTS = {
    "opencode-bare": "Own sign-in — use /connect in this tab",
    "crush": "Own sign-in — run `crush login` in this tab",
}
# Only agents with an LLM auth screen get a ribbon hint; a plain Terminal tab has none.
_HINTED_AGENTS = frozenset({"opencode-bare", "crush", "claude", "codex", "pi"})


def _unmanaged_signin_hint(agent: str) -> str | None:
    """The ribbon hint for an agent the active profile does not manage, or None."""
    if agent not in _HINTED_AGENTS or generic_agent.is_gateway_routed(agent):
        return None
    return _SIGNIN_HINTS.get(agent) or "Runs on its own configuration — sign in inside this tab"


@router.get("/api/agent-model-choices")
async def model_choices_for(agent: str):
    if agent != "claude":
        hint = await asyncio.to_thread(_unmanaged_signin_hint, agent)
        return {"models": [], "current": None, "pinned": False, "saved": False, "signin_hint": hint}

    def load() -> dict:
        from llm.registry import get_active_profile

        gateway.check_claude_format(get_active_profile())
        binding = generic_agent.effective_binding("claude")
        tab = claude_model_picker.settings_override(binding[1]) if binding else None
        current = claude_model_picker.launch_model(tab)
        pinned = None if tab else claude_model_picker.pinned_model()
        return {
            "models": claude_model_picker.tab_models(),
            "current": current or pinned,
            "pinned": bool(pinned),
            "saved": bool(current) and current == claude_model_picker.saved_model(),
        }

    return await asyncio.to_thread(load)


@router.get("/api/agent-sessions/{agent}/{session_id}/preview")
async def preview_agent_session(agent: str, session_id: str, project_name: str):
    if agent not in agent_sessions.AGENTS or not agent_sessions.SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Unknown agent or session id.")
    repo_path = _repo_path(project_name)

    def load():
        rec = agent_sessions.find_session(repo_path, agent, session_id)
        if rec is None:
            return None
        try:
            return agent_sessions.preview(rec)
        except OSError:
            return None

    messages = await asyncio.to_thread(load)
    if messages is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"messages": messages}
