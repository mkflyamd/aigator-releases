"""Generic terminal-based coding agent routes (Claude Code CLI, Codex CLI,
Crush, ...) — see web/generic_agent.py for the design rationale.

One endpoint, mirroring the shape of /api/opencode/terminal but far simpler:
no server lifecycle, no health check, no config injection (except the
opencode-bare agent — see generic_agent.py's docstring). Reuses the exact
same /api/terminal/agent WebSocket the OpenCode terminal and the manual
terminal panel already use — it just pumps whatever the PTY wraps, and has
never needed to know which of those callers it's serving.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import claude_model_picker
import generic_agent
from security import verify_csrf

router = APIRouter()


class GenericAgentTerminalRequest(BaseModel):
    agent: str
    project_id: str
    repo_path: str
    force_new: bool = False  # "+" opens another independent process, never reattach
    cols: int = 0  # initial terminal dimensions — sent by the frontend so the
    rows: int = 0  # PTY spawns at the right size before the TUI app paints


class GenericAgentTerminalCloseRequest(BaseModel):
    agent: str
    project_id: str
    pty_session_id: str


@router.delete("/api/generic-agent/terminal", dependencies=[Depends(verify_csrf)])
async def close_generic_agent_terminal(req: GenericAgentTerminalCloseRequest):
    """Terminate a terminal session explicitly closed by the user.

    Detaching a browser tab is deliberately non-destructive when changing
    projects, but the per-session close button means the user is done with
    this PTY. Remove it from both registries so it cannot reappear on a later
    pane mount.
    """
    from routes.terminal import close_pty_session

    close_pty_session(req.pty_session_id)
    if generic_agent.get_active_session(req.project_id, req.agent) == req.pty_session_id:
        generic_agent.clear_active_session(req.project_id, req.agent)
    return {"ok": True}


@router.post("/api/generic-agent/terminal", dependencies=[Depends(verify_csrf)])
async def generic_agent_terminal(req: GenericAgentTerminalRequest):
    """Reattach this project's live session if one exists, else spawn fresh.

    Unlike OpenCode's ensure_instance()+attach split, there's no separate
    server to check readiness on - "does a live PTY already exist for this
    project" is the whole liveness question.

    force_new bypasses reattach entirely (the "+" new-terminal button): each
    generic-agent tab is its own independent process, so a second tab must
    always spawn rather than adopt the first tab's PTY. The last one spawned
    becomes the project's tracked session (what a cold reopen reattaches to).
    """
    from routes.terminal import create_pty_session, get_pty_session, close_pty_session

    if not generic_agent.is_supported(req.agent):
        raise HTTPException(status_code=400, detail=f"Unknown agent: {req.agent!r}")

    if not req.force_new:
        existing = generic_agent.get_active_session(req.project_id, req.agent)
        if existing:
            entry = get_pty_session(existing)
            if entry and not entry["done"]:
                return {"pty_session_id": existing, "created": False}
            # Stale record (process exited, or the in-memory session dict was
            # cleared by a restart) - drop it and fall through to a fresh spawn.
            # close_pty_session is idempotent even if the process already
            # exited on its own (matches _spawn_attach_pty's cleanup pattern).
            close_pty_session(existing)
            generic_agent.clear_active_session(req.project_id, req.agent)

    env = None
    saved_model = None
    if generic_agent.is_bare_terminal(req.agent):
        command = None  # deliberate - _spawn_pty's bare-shell path, not an error
    elif generic_agent.is_opencode_bare(req.agent):
        command = generic_agent.build_opencode_bare_command(req.repo_path)
        if not command:
            raise HTTPException(
                status_code=500,
                detail=(
                    "'opencode' was not found on PATH. Install it "
                    "(npm install -g opencode-ai) and restart AI Gator."
                ),
            )
        try:
            env = generic_agent.build_opencode_bare_env()
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
    elif req.agent == "crush":
        # Crush is PATH-resolved like Claude/Codex, but needs Gator's gateway
        # config injected via a generated crushrc (CRUSH_GLOBAL_CONFIG env) —
        # see generic_agent.build_crush_env. No bundled binary; install via
        # `winget install charmbracelet.crush`.
        command = generic_agent.build_command(req.agent)
        if not command:
            raise HTTPException(
                status_code=500,
                detail="'crush' was not found on PATH. Install it (winget install charmbracelet.crush) and restart AI Gator.",
            )
        try:
            env = generic_agent.build_crush_env()
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
    else:
        command = generic_agent.build_command(req.agent)
        if not command:
            _install_hint = {
                "codex": "npm install -g @openai/codex",
                "claude": "npm install -g @anthropic-ai/claude-code",
            }.get(req.agent)
            hint = f" ({_install_hint})" if _install_hint else ""
            raise HTTPException(
                status_code=500,
                detail=(
                    f"'{req.agent}' was not found on PATH. Install it{hint} "
                    "and restart AI Gator."
                ),
            )
        if req.agent == "claude":
            # Claude reads settings at start, so refresh its /model list now.
            claude_model_picker.sync_model_picker()
            # Apply the model saved by /model as argv --model. The env pin in
            # settings/env would otherwise win, so a restarted tab would come
            # back on a different model than the user picked.
            saved_model = claude_model_picker.saved_model()
            command = (
                generic_agent.build_command(req.agent, saved_model) or command
            )

    pty_session_id = generic_agent.new_session_id()
    # Use the frontend's measured dimensions if provided (non-zero), so TUI
    # apps (Crush, Claude Code) spawn at the correct size and don't garble on
    # the late resize. Fall back to create_pty_session's defaults otherwise.
    if req.cols > 0 and req.rows > 0:
        create_pty_session(pty_session_id, cols=req.cols, rows=req.rows,
                           command=command, env=env, cwd=req.repo_path)
    else:
        create_pty_session(pty_session_id, command=command, env=env, cwd=req.repo_path)
    generic_agent.set_active_session(req.project_id, req.agent, pty_session_id)
    resp = {"pty_session_id": pty_session_id, "created": True}
    if req.agent == "claude":
        # Say which model this session came up on and why. Send raw ids and let
        # the terminal pane format its own note — the note belongs beside the
        # process it describes, not in Gator chat.
        if saved_model:
            resp["saved_model"] = saved_model
        else:
            # Nothing saved in /model yet, so the env pin decided. (With a saved
            # choice, --model outranks the pin, so the pin is not the reason.)
            pinned = claude_model_picker.pinned_model()
            if pinned:
                resp["pinned_model"] = pinned
    return resp
