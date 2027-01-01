"""Chat route — POST /api/chat streaming endpoint with skill detection and context injection."""

import asyncio
import json
import logging
import os
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from config import load_config as _load_config
from conversation_store import index_of_message
from permissions import auto_approve
from resume_note import resume_note
import shared
from security import verify_csrf
from skill_pin import pin_context_block as _pin_context_block, resolve_pin as _resolve_pin
from tool_pipeline import GOOGLE_UMBRELLA_ID, expand_google_umbrella

import re as _re

_log = logging.getLogger(__name__)


def parse_slash_command(message: str) -> dict | None:
    """Parse /plugin:capability [message] syntax.

    Returns {"plugin": str, "capability": str, "message": str} or None.

    Matches only if the message starts with /word:word (colon required) AND
    the capability is followed by whitespace or end-of-string. Malformed
    forms like `/a:b:c diagnose` (three+ colons) return None and fall through
    to plain LLM input — better than silently leaking `:c diagnose` into the
    rewritten message.
    """
    message = message.strip()
    match = _re.match(r"^/([\w-]+):([\w-]+)(?:\s+(.*))?$", message, _re.DOTALL)
    if not match:
        return None
    trailing = match.group(3) or ""
    return {
        "plugin": match.group(1),
        "capability": match.group(2),
        "message": trailing.strip(),
    }


router = APIRouter()


async def _pause_queue(context_id: str | None, reason: str) -> None:
    """A stopped or failed turn holds back what the user queued behind it until they resume."""
    if context_id:
        from chat_queue import get_queue
        try:
            await asyncio.to_thread(get_queue().pause_if_queued, context_id, reason)
        except Exception:
            logging.getLogger(__name__).warning("could not pause the message queue", exc_info=True)


# ── Pydantic models ───────────────────────────────────────────────────────────

_GATED_DEP_SKILLS: frozenset[str] = frozenset({"shell_runner", "code_runner"})


def _gated_runner_id(skill_id: str) -> str | None:
    """The gated runner a skill id names, resolving aliases (`code-runner` registers the same tools)."""
    if skill_id in _GATED_DEP_SKILLS:
        return skill_id
    tools = shared.SKILL_TOOLS_MAP.get(skill_id)
    if not tools:
        return None
    return next((g for g in sorted(_GATED_DEP_SKILLS) if tools == shared.SKILL_TOOLS_MAP.get(g)), None)


def _is_gated_runner(skill_id: str) -> bool:
    """A gated runner or one of its aliases.

    An alias hands out the same powerful tools, so it must never be self-granted by the model
    or carried forward as an ordinary skill.
    """
    return _gated_runner_id(skill_id) is not None


_TOOL_NAME_IN_TEXT = _re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_SKILL_SLASH_IN_TEXT = _re.compile(r"(?<![\w/.:])/([a-z][a-z0-9_-]*[a-z0-9])\b")
_BUNDLE_SKILLS = frozenset({"gator", "aigator"})  # home skills that bundle other skills' tools


def _skills_that_provide(tools: set[str]) -> list[str]:
    """Few loadable skills that between them offer these tools, the one covering most first.
    Aliases and bundles lose to the specific skill; runners and live MCP connections are never chosen."""
    skills_dir = shared._WEB_DIR / "skills"
    offered = {
        s: names & tools for s, names in shared.SKILL_TOOLS_MAP.items()
        if s in shared.SKILL_PROMPTS and s not in _BUNDLE_SKILLS and not _is_gated_runner(s)
    }
    left, out = set(tools), []
    while left:
        covering = [s for s, names in offered.items() if names & left]
        if not covering:
            break
        best = min(covering, key=lambda s: (-len(offered[s] & left), s not in shared.SKILL_DESCRIPTIONS,
                                            len(shared.SKILL_TOOLS_MAP[s]), not (skills_dir / s).is_dir(), s))
        out.append(best)
        left -= offered[best]
    return out


def _skill_requires(skill_id: str) -> list[str]:
    """Skills this one needs loaded with it: its declared `requires:`, plus, for an instruction-only
    skill, whichever skills own the tools its steps name. A skill's steps are only followable with
    those tools in hand, and nobody writing a skill should have to know to declare them.
    A runner is never added here; only the user grants one."""
    needed = list(shared.SKILL_REQUIRES.get(skill_id, []))
    if skill_id in shared._BUILTIN_SKILL_IDS:
        return needed
    body = shared.SKILL_PROMPTS.get(skill_id, "")
    named = set(_TOOL_NAME_IN_TEXT.findall(body))
    named -= shared._ALWAYS_ON_TOOLS | shared.SKILL_TOOLS_MAP.get(skill_id, set())
    slashed = [s for s in _SKILL_SLASH_IN_TEXT.findall(body) if s in shared.SKILL_PROMPTS and not _is_gated_runner(s)]
    wanted = dict.fromkeys([*slashed, *_skills_that_provide(named)])
    return needed + [s for s in wanted if s != skill_id and s not in needed]

# Detects phrases like "add the @outlook skill", "activate /teams skill",
# "load the confluence skill" — used to auto-activate the requested skill
# mid-conversation and retry the LLM call with the expanded toolset.
_SKILL_REQUEST_RE = _re.compile(
    # Bare token: /jira or /outlook alone on a line (what the model now emits)
    r"^/([a-z0-9][a-z0-9_-]*)$"
    # Legacy verbose form: "activate the jira skill"
    r"|(?:add|activate|enable|load|use)\s+(?:the\s+)?[`'\"]?[@/]?([a-z0-9][a-z0-9_-]*)[`'\"]?\s+skill",
    _re.IGNORECASE | _re.MULTILINE,
)

# A run of bare tokens that ends the turn, however the model laid it out:
# "...to see what it asks for./slack /sharepoint /file_ops". The model is told
# to emit each token alone on a line, but it often glues them to a sentence or
# puts several on one line; the line-anchored form above misses those and the
# turn then ends silently. Anchored to the END of the turn so a path mentioned
# mid-sentence never counts, and each name is still checked against the skill
# registry by _detect_requested_skills.
_SKILL_TOKEN = r"/[a-z0-9][a-z0-9_-]*(?=$|[\s/])"
_TRAILING_SKILL_RUN_RE = _re.compile(
    rf"(?:^|(?<=[\s.!?:;,)]))((?:{_SKILL_TOKEN}\s*)+)$",
    _re.IGNORECASE,
)
_SKILL_TOKEN_RE = _re.compile(r"/([a-z0-9][a-z0-9_-]*)", _re.IGNORECASE)

# Map user-facing skill names to internal IDs for the auto-activate fallback.
# Keep this minimal — the only cases where UI label diverges from skill ID.
_SKILL_NAME_ALIASES = {
    "outlook": "email",
    "m365-calendar": "calendar",
}


def _resolve_skill_id(name: str) -> str:
    """Normalize a user-facing skill name to its internal skill id.

    Lowercases and applies _SKILL_NAME_ALIASES. Used by BOTH the explicit
    /plugin:capability slash-command path and the auto-activate fallback so a
    name like 'outlook' resolves to 'email' in both — otherwise the slash path
    yields an id absent from SKILL_PROMPTS/SKILL_TOOLS_MAP and exposes no tools (#40).
    """
    key = (name or "").lower()
    return _SKILL_NAME_ALIASES.get(key, key)


def _detect_requested_skills(turn_text: str, already_active) -> list[str]:
    """Collect every valid, not-yet-active skill id named in a model turn.

    A single turn can name several skills it needs (the #70 repro needs both
    /jira and /outlook). Returns them in first-seen order, resolved to internal
    ids, de-duplicated, and filtered to known (in SKILL_PROMPTS) and inactive —
    so the retry loop can activate them all at once instead of only the first
    `.search()` match.

    Gated skills (shell_runner/code_runner) are NEVER auto-activated here: they
    expose powerful tools and must go through the explicit user-approval gate, so
    a model that merely names `/code_runner` mid-turn cannot self-grant them.
    """
    active = set(already_active or [])
    found: list[str] = []
    text = turn_text or ""
    names = [m.group(1) or m.group(2) or "" for m in _SKILL_REQUEST_RE.finditer(text)]
    tail = _TRAILING_SKILL_RUN_RE.search(text.rstrip())
    if tail:
        names += _SKILL_TOKEN_RE.findall(tail.group(1))
    for name in names:
        sid = _resolve_skill_id(name)
        # Accept a skill if it has a prompt (built-in / installed) OR has tools
        # registered (MCP connections have tools in SKILL_TOOLS_MAP but no
        # SKILL.md prompt). Gated skills still excluded — they require the
        # explicit user-approval gate and can't be self-granted by the model.
        _known = sid in shared.SKILL_PROMPTS or sid in shared.SKILL_TOOLS_MAP
        if (_known and not _is_gated_runner(sid)
                and sid not in active and sid not in found):
            found.append(sid)
    return found


_BARE_SKILL_TURN_RE = _re.compile(r"^(?:/[a-z0-9][a-z0-9_-]*\s*)+$", _re.IGNORECASE)


def _already_active_skill_requests(turn_text: str, active) -> list[str]:
    """Already-active skills a model turn asked for on lines that hold only skill tokens.
    Without this the turn ends without a tool call: the model thinks the skill is off."""
    bare_lines = [
        line.strip()
        for line in (turn_text or "").splitlines()
        if _BARE_SKILL_TURN_RE.match(line.strip())
    ]
    text = "\n".join(bare_lines)
    active = set(active or [])
    found: list[str] = []
    for name in _SKILL_TOKEN_RE.findall(text):
        sid = _resolve_skill_id(name)
        if sid in active and sid not in found:
            found.append(sid)
    return found


def _with_follow_up(msgs, assistant_text: str, user_note: str) -> list:
    """The agent loop appends its own assistant turn to msgs in place; only add one if it has not."""
    out = list(msgs)
    if not out or out[-1].get("role") != "assistant":
        out.append({"role": "assistant", "content": assistant_text})
    out.append({"role": "user", "content": user_note})
    return out


def _already_active_note(skill_ids: list[str], offered_tool_names) -> str:
    offered = set(offered_tool_names or ())
    parts = []
    for sid in skill_ids:
        tools = sorted(set(shared.SKILL_TOOLS_MAP.get(sid, ())) & offered)
        if tools:
            parts.append(f"/{sid} is already active; its tools are available right now: {', '.join(tools)}")
        else:
            parts.append(f"/{sid} is already active but none of its tools can be used in this turn")
    return (
        "[System: " + "; ".join(parts) + ". Do not name the skill again. "
        "Continue the user's original request by calling those tools directly; if a tool is "
        "unavailable, tell the user plainly what is missing instead of replying with only a skill name.]"
    )


def _silent_turn_fallback() -> str:
    """User-visible explanation when an otherwise successful stream is empty."""
    return (
        "I could not produce a response for this request. Please retry; "
        "the connection may need to be refreshed."
    )


class ChatRequest(BaseModel):
    message: str | list
    history: list = []
    active_skill: str = ""
    active_skills: list[str] | None = None
    has_images: bool = False
    image_names: list[str] | None = None   # filenames of uploaded images (issue #12)
    image_paths: list[str] | None = None   # saved paths on disk for uploaded images (issue #12)
    # Opaque snapshots created by the Jira staging endpoint.  These are safe
    # to offer to Jira attachment tools; a local filesystem path is not.
    jira_attachment_uploads: list[dict] | None = None
    active_channels: list[dict] | None = None  # [{team_id, channel_id, channel_name, team_name}]
    active_people: list[dict] | None = None  # typed Teams/Slack person chips
    context_id: str = "default"  # tab-scoped context for pins
    model: str = ""  # model selected in prompt bar; sent explicitly so server never relies on global state
    system_prompt_suffix: str | None = None   # extra rules appended to system prompt (e.g. wizard scope)
    editing_schedule: str | None = None       # job_id of an "Edit in chat" tab
    scoped_skill: str | None = None           # skill ID injected into active_skills for this request
    pinned_skill: str | None = None           # per-tab skill pin (client); activates and locks skill selection
    pinned_project_id: str | None = None      # project the pinned skill is working on
    queued_id: str | None = None              # a queued message being sent now; removed from the queue when the turn is accepted


# ── Tool filtering ────────────────────────────────────────────────────────────

# Any MCP connection whose full tool set exceeds this threshold gets
# replaced by a capability-group subset when groups are registered.
# 40 is generous enough for most single-purpose MCPs while well below 128.
_MCP_CAPABILITY_GROUP_THRESHOLD = 40

_WRITE_INTENT_WORDS = frozenset({
    "create", "update", "edit", "add", "remove", "delete", "attach",
    "upload", "watch", "comment", "transition", "assign", "write",
    "post", "send", "move", "rename", "replace", "insert",
})

_CONFLUENCE_WORDS = frozenset({
    "confluence", "page", "pages", "wiki", "space", "spaces",
})


def _best_capability_group(conn_id: str, message: str) -> str | None:
    """Return the most appropriate capability-group key for a connection, or None.

    Groups are registered by mcp_capability_groups() at connection time
    under keys like ``mcp-{conn_id}-{service}-{read|write|advanced}``.
    This is the general path — it works for any MCP, not just Atlassian.
    """
    text = (message or "").lower()
    is_confluence = any(w in text for w in _CONFLUENCE_WORDS)
    is_write = any(w in text for w in _WRITE_INTENT_WORDS)
    service = "confluence" if is_confluence else "jira"
    tier = "write" if is_write else "read"
    # Prefer the exact match; fall back to read if write group absent.
    preferred = f"mcp-{conn_id}-{service}-{tier}"
    fallback = f"mcp-{conn_id}-{service}-read"
    if preferred in shared.SKILL_TOOLS_MAP:
        return preferred
    if fallback in shared.SKILL_TOOLS_MAP:
        return fallback
    # If no service-specific groups exist, look for any group for this conn.
    any_group = next(
        (k for k in shared.SKILL_TOOLS_MAP
         if k.startswith(f"mcp-{conn_id}-") and k != conn_id),
        None,
    )
    return any_group


def _granted_runners(context_id: str | None) -> list[str]:
    """Runners approved in this tab, or saved with "Always allow"."""
    import data_sources
    import permissions
    granted = {s for s in data_sources.allowed_with_prefix(context_id or "default", "capability:") if s in _GATED_DEP_SKILLS}
    granted.update(g for g in _GATED_DEP_SKILLS if permissions.decision(context_id, f"capability:{g}") == "allow")
    return sorted(granted)


def _ungranted_gated_deps(req) -> list[str]:
    """Gated dependency skills the user has not approved in this tab (server-side grants only)."""
    return sorted(_GATED_DEP_SKILLS - set(_granted_runners(getattr(req, "context_id", None))))


_PENDING_DEP_APPROVALS: dict[str, tuple[str, list[str], float]] = {}
_PENDING_DEP_APPROVAL_TTL = 600.0


def _register_dep_approval(context_id: str, dep_ids: list[str]) -> str:
    """Remember what a permission card asked for, so only that card's approval can grant it."""
    import secrets
    import time
    now = time.monotonic()
    for stale in [k for k, (_, _, t) in _PENDING_DEP_APPROVALS.items() if now - t > _PENDING_DEP_APPROVAL_TTL]:
        _PENDING_DEP_APPROVALS.pop(stale, None)
    approval_id = secrets.token_urlsafe(24)
    _PENDING_DEP_APPROVALS[approval_id] = (context_id or "default", [d for d in dep_ids if d in _GATED_DEP_SKILLS], now)
    return approval_id


class ApproveDepsRequest(BaseModel):
    approval_id: str
    scope: Literal["always", "tab"] | None = None
    countdown: bool = False  # the card pressed Allow itself


@router.post("/api/chat/approve-deps", dependencies=[Depends(verify_csrf)])
async def approve_deps(body: ApproveDepsRequest):
    """The user clicked Allow on a permission card: grant exactly what that card asked for, for its tab."""
    import time
    import data_sources
    import permissions
    from fastapi import HTTPException
    entry = _PENDING_DEP_APPROVALS.pop(body.approval_id, None)
    if entry is None or time.monotonic() - entry[2] > _PENDING_DEP_APPROVAL_TTL:
        raise HTTPException(status_code=404, detail="This permission request has expired. Send the message again.")
    context_id, dep_ids, _ = entry
    applied = "tab"
    for dep in dep_ids:
        key = f"capability:{dep}"
        applied = permissions.apply_scope(context_id, key, "", body.scope, by_countdown=body.countdown)
        if applied == "once":
            data_sources.allow(context_id, key, by_countdown=body.countdown)
            applied = "tab"
    _log.info("runner approval scope=%s countdown=%s", applied, body.countdown)
    return {"approved": dep_ids, "scope": applied}


_RUNNER_REASONS = {
    "code_runner": "Run Python code on your computer.",
    "shell_runner": "Run shell commands on your computer.",
}


def _blocked_gated_deps(skill_ids: list[str], req) -> list[tuple[str, dict]]:
    """(skill, dep) pairs where an active skill is, or needs, a gated runner nobody approved."""
    ungranted = set(_ungranted_gated_deps(req))
    blocked: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for sid in skill_ids:
        for dep in shared.SKILL_DEPENDENCIES_MAP.get(sid, []):
            if dep["id"] in ungranted and dep["id"] not in seen:
                seen.add(dep["id"])
                blocked.append((sid, dep))
    for sid in skill_ids:
        runner = _gated_runner_id(sid)
        if runner in ungranted and runner not in seen:
            seen.add(runner)
            blocked.append((sid, {"id": runner, "reason": _RUNNER_REASONS.get(runner, "Run code on your computer.")}))
    return blocked


async def _take_queued_for_gate(queued_id: str, context_id: str):
    """Remove a queued message that the permission card is answering; the refusal response, or None when taken."""
    from chat_queue import QueueError, get_queue
    from fastapi.responses import JSONResponse

    try:
        taken = await asyncio.to_thread(get_queue().take, context_id or "default", queued_id)
    except QueueError as exc:
        return JSONResponse({"error": exc.code, "detail": exc.message}, status_code=exc.status)
    if not taken:
        return JSONResponse(
            {"error": "queue_item_gone", "detail": "That queued message was already sent or removed."},
            status_code=409,
        )
    return None


def _dep_countdown(context_id: str, dep_ids: list[str]) -> dict:
    """The runner card counts down only when every runner it asks for may."""
    kinds = [auto_approve.kind_for_category(f"capability:{d}") for d in dep_ids]
    note = next((n for n in (auto_approve.still_asking(context_id, k) for k in kinds) if n), "")
    timers = [auto_approve.countdown(context_id, k) for k in kinds]
    label = ", ".join(auto_approve.RUNNER_LABELS.get(d, d) for d in dep_ids)
    return auto_approve.card_fields(context_id, None, label, timers[0] if all(timers) else None, note)


def _permission_gate_response(blocked: list[tuple[str, dict]], context_id: str):
    """Answer the chat POST with a permission_required event instead of running the turn."""
    import asyncio as _asyncio
    import uuid as _uuid
    import permissions
    from fastapi.responses import JSONResponse

    def _dep_label(dep_id: str) -> str:
        for line in shared.SKILL_PROMPTS.get(dep_id, "").splitlines():
            if line.startswith("# "):
                return line[2:].strip()
        return dep_id.replace("-", " ").title()

    cards = [c for c in (permissions.card_options(f"capability:{dep['id']}") for _, dep in blocked) if c]
    card = None
    if cards:
        scopes = [sc for sc in cards[0]["scopes"] if all(sc in c["scopes"] for c in cards)]
        primary = "tab" if any(c["primary"] == "tab" for c in cards) else cards[0]["primary"]
        card = {"scopes": scopes, "primary": primary if primary in scopes else scopes[0]}
    payload = {
        "type": "permission_required",
        "approval_id": _register_dep_approval(context_id, [dep["id"] for _, dep in blocked]),
        "skill": blocked[0][0],
        "deps": [
            {"id": dep["id"], "label": _dep_label(dep["id"]), "reason": dep["reason"]}
            for _, dep in blocked
        ],
    }
    if card:
        payload["card"] = card
    payload.update(_dep_countdown(context_id, [dep["id"] for _, dep in blocked]))
    chunk = f"data: {json.dumps(payload)}\n\n"
    task_id = str(_uuid.uuid4())
    shared.chat_task_store.create_task(task_id, context_id or "default")

    async def _run_permission_gate():
        try:
            shared.chat_task_store.append_chunk(task_id, chunk)
            shared.chat_task_store.append_chunk(task_id, "data: [DONE]\n\n")
        finally:
            shared.chat_task_store.mark_done(task_id)

    shared.chat_task_store.track_task(task_id, _asyncio.create_task(_run_permission_gate()))
    return JSONResponse({"task_id": task_id})


def _filter_tools(active_skill: str, has_images: bool, active_skills: list[str] | None = None,
                  unapproved_deps: list[str] | None = None, message: str = "") -> list:
    """Return the shared.TOOLS subset for the active skill(s).

    For any MCP connection whose full tool set exceeds _MCP_CAPABILITY_GROUP_THRESHOLD
    and for which capability groups were registered at connection time, substitutes
    the most intent-appropriate group instead of the entire tool inventory.
    This prevents any oversized MCP — Atlassian, GitHub, custom — from
    blowing the model's tool budget on a single request.
    """
    # Prompt-only skills (SKILL.md, no tools.py) have no SKILL_TOOLS_MAP entry but
    # still pull in their dependency skills' tools (e.g. skill-creator -> file_ops).
    def _is_routable(sid: str) -> bool:
        return sid in shared.SKILL_TOOLS_MAP or sid in shared.SKILL_DEPENDENCIES_MAP

    primary_ids = set()
    if active_skill and _is_routable(active_skill):
        primary_ids.add(active_skill)
    for sid in (active_skills or []):
        if _is_routable(sid):
            primary_ids.add(sid)
    primary_ids = set(expand_google_umbrella(sorted(primary_ids), message, shared.SKILL_TOOLS_MAP))
    _unapproved = set(unapproved_deps or [])
    # A runner chosen directly is gated like one pulled in as a dependency.
    skill_ids = {
        sid for sid in primary_ids
        if sid in shared.SKILL_TOOLS_MAP and _gated_runner_id(sid) not in _unapproved
    }
    # Auto-include approved dependency skills; skip gated deps that are still unapproved.
    for primary_sid in list(primary_ids):
        for dep in shared.SKILL_DEPENDENCIES_MAP.get(primary_sid, []):
            dep_id = dep["id"]
            if dep_id in shared.SKILL_TOOLS_MAP:
                if dep_id not in _GATED_DEP_SKILLS or dep_id not in _unapproved:
                    skill_ids.add(dep_id)

    allowed = set(shared._ALWAYS_ON_TOOLS)
    for sid in skill_ids:
        full_tools = shared.SKILL_TOOLS_MAP[sid]
        _is_raw_conn = not (
            sid.endswith("-read") or sid.endswith("-write") or sid.endswith("-advanced")
        )
        if _is_raw_conn and len(full_tools) > _MCP_CAPABILITY_GROUP_THRESHOLD:
            group = _best_capability_group(sid, message)
            if group and group in shared.SKILL_TOOLS_MAP:
                allowed |= shared.SKILL_TOOLS_MAP[group]
                continue
        allowed |= full_tools

    return [t for t in shared.TOOLS if t["name"] in allowed]


def _required_tool_names(
    required_skill_ids: set[str], auto_activated_skill_ids: set[str] | None = None,
) -> set[str]:
    """Return tool names that may not be dropped to satisfy a request budget."""
    names = set(shared._ALWAYS_ON_TOOLS)
    for skill_id in required_skill_ids | (auto_activated_skill_ids or set()):
        names.update(shared.SKILL_TOOLS_MAP.get(skill_id, set()))
    return names


def _append_jira_instance_context(system: str, active_skill_ids: list[str], cfg: dict) -> str:
    """Inject Jira multi-instance routing rules whenever any Jira-capable tool is active.

    Fires regardless of whether the native Jira skill is selected — so the
    model gets the routing rule even when only an Atlassian MCP is active.
    """
    import os as _os
    if "JIRA INSTANCE ROUTING:" in system:
        return system
    has_jira = any(
        "jira" in sid.lower() or "atlassian" in sid.lower() or sid == "jira"
        for sid in active_skill_ids
    )
    if not has_jira:
        return system
    direct_url = cfg.get("jira_base_url") or _os.environ.get("JIRA_BASE_URL", "")
    import shared as _shared
    native_jira_available = bool(_shared.SKILL_TOOLS_MAP.get("jira"))
    if not native_jira_available and not direct_url:
        return system
    try:
        from skills.jira.mutations import configured_extra_urls
        extra_urls = configured_extra_urls() if direct_url else []
    except Exception:
        extra_urls = []
    direct_sites = ", ".join([direct_url, *extra_urls])
    direct_line = (
        (
            f"The native jira_* tools use direct credentials for {direct_sites} "
            "and find the right site from the issue key or URL. "
            if extra_urls else
            f"The native jira_* tools use direct credentials for {direct_url}. "
        )
        if direct_url else
        "Native jira_* tools are available and handle all connected Jira sites including Atlassian MCP-connected ones via HITL approval. "
    )
    return system + (
        f"\n\nJIRA INSTANCE ROUTING: Multiple Jira instances may be connected. "
        + direct_line +
        f"Atlassian MCP tools cover other instances for reads. "
        f"CONNECTOR PRIORITY (invariant, reads and writes): 1) the direct Atlassian API through the native jira_* tools; "
        f"2) the official Atlassian MCP; 3) any other connector or tool, only as a final fallback after both cannot do it. "
        f"ROUTING RULES (these override general MCP guidance for Jira): "
        f"(1) READ (any URL or bare key) → always call jira_get_issue first; it handles all connected sites automatically. Call Atlassian MCP Jira tools ONLY if jira_get_issue reports the issue was not found or the site is not connected; never call them in parallel with it when the URL matches the native site. "
        f"(2) WRITE (comment, update, create, transition, watcher, link) → use the native jira_* tools whenever one covers the change. If none does, a raw Jira MCP write tool is allowed: it is held as an approval card and nothing is applied until the user clicks approve. Each write is a draft the user approves. If direct credentials are rejected by Jira for a field change (labels, components, custom fields), Gator retries the same approved change through the official Atlassian MCP on the same site, tells the user it did, and does not need a second approval, so do not ask the user to approve again or call Atlassian MCP write tools yourself. Pass the full URL if you have it; bare keys are resolved automatically. "
        f"(3) If jira_get_issue returns a 'multiple sites' error → ask the user for the full issue URL. "
        f"(4) Only tell the user the issue was not found after ALL available Jira tools have returned 404/error."
    )


def _tool_budget_overflow_message(required_count: int, max_tools: int, active_count: int) -> str:
    return (
        f"⚠️ Tool budget overflow: this request needs {required_count} required tools "
        f"but the active model accepts at most {max_tools}. "
        f"Total active tools: {active_count}. "
        f"To resolve: disable optional skills in Settings → Tools, or deselect skills "
        f"not needed for this request."
    )


def _append_google_account_context(system: str, active_skill_ids: list[str], accounts: list[str]) -> str:
    """Add Workspace account guidance for backend-defined Google service IDs."""
    from tool_pipeline import is_google_workspace_service

    has_workspace = any(
        skill_id == "mcp-google-workspace"
        or "workspace" in skill_id.lower()
        or is_google_workspace_service(skill_id)
        for skill_id in active_skill_ids
    )
    if not has_workspace or not accounts or "GOOGLE ACCOUNT:" in system:
        return system
    if len(accounts) == 1:
        return system + (
            f"\n\nGOOGLE ACCOUNT: The user's Google email is {accounts[0]}. "
            f"Pass this as the user_google_email parameter to all Google Workspace tools. "
            f"Do NOT ask the user for their email address."
        )
    return system + (
        f"\n\nGOOGLE ACCOUNT: The user has these Google accounts: {', '.join(accounts)}. "
        f"The default is {accounts[0]}. Pass the account the user names as the user_google_email "
        f"parameter to Google Workspace tools; use the default when they do not name one. "
        f"Do NOT ask the user for their email address."
    )


# ── Auto-skill detection from user message keywords ──────────────────────────

_SKILL_KEYWORDS = {
    "docx": ["word doc", "word document", ".docx", "write a doc", "create a doc",
             "open word", "in word", "to word", "into word",
             "fill out", "fill in", "fill this", "skills chart", "perm chart"],
    "excel": ["excel", "spreadsheet", ".xlsx", "workbook", "worksheet",
              "open excel", "in excel", "to excel", "into excel"],
    "ppt": ["powerpoint", "presentation", ".pptx", "slide deck",
            "open powerpoint", "in powerpoint", "to powerpoint", "into powerpoint", "into ppt"],
    "email": ["forward", "send him", "send her", "send them", "email him", "email her",
              "email them", "email me", "email us", "send me", "send an email",
              "invite him", "invite her", "invite them",
              "inbox", "unread", "check my email", "check email", "read my email",
              "my emails", "new emails", "latest email", "recent email",
              "mail from", "email from", "reply to",
              "compose", "recompose", "draft an email", "draft email", "write an email"],
    "calendar": ["calendar", "my schedule", "my meetings", "free time", "availability",
                 "what meetings", "meeting today", "meeting tomorrow", "meeting this week",
                 "schedule a meeting", "book a meeting", "cancel meeting", "reschedule",
                 "next meeting", "upcoming meeting", "am i free", "when am i free",
                 "invite on my outlook", "invite on outlook",
                 "what is the meeting", "what's the meeting", "what is the invite", "what's the invite",
                 "am invite", "pm invite", "morning invite", "afternoon invite",
                 "what is my next", "what is my day", "what's on my", "on my calendar", "on my outlook",
                 "my invite", "the invite", "the meeting invite", "calendar invite",
                 "meeting invite", "on my schedule", "today's meetings", "today's invite"],
    "teams": ["teams message", "teams chat", "in teams", "on teams", "teams channel",
              "post in teams", "send in teams", "teams conversation",
              "send a message", "send message", "message to",
              "dm him", "dm her", "dm them", "dm to",
              "message him", "message her", "message them",
              "send a dm", "send dm", "chat with", "ping ",
              "transcript", ".vtt"],
    "skill_manager": ["create a skill", "create skill", "create me a skill", "make a skill", "make me a skill",
                      "build a skill", "build me a skill", "write a skill", "add a skill", "new skill",
                      "update the skill", "update my skill", "edit the skill", "edit my skill",
                      "change the skill", "change my skill", "skill.md"],
    "slack": ["slack message", "in slack", "on slack", "slack channel",
              "post in slack", "send in slack", "slack conversation"],
    "github": ["github", "pull request", "review request", "gh pr", "gh issue"],
    "jira": ["jira", "ticket", "create a ticket", "open a ticket", "jira issue",
             "bug report", "story point", "sprint", "backlog"],
    "confluence": ["confluence", "wiki page", "confluence page", "knowledge base",
                   "write a page", "create a page", "documentation page"],
    "browser": ["@browse", "/browse", "browse to", "open website", "go to website", "visit website",
                "search on google", "open the site", "go to the site",
                "web search", "look up online", "find online",
                "on priceline", "on amazon", "on expedia", "on airbnb",
                "on walmart", "on target", "on ebay", "on etsy", "on bestbuy",
                "on linkedin", "on youtube", "on reddit", "on twitter", "on x.com",
                "on the web", "on google", "on bing",
                "research online", "check the site", "check their site",
                "go to http", "go to https", "go to www",
                "look up http", "look up https", "look up www",
                ".com", ".org", ".net", ".io", ".gov",
                "find on ", "search on ", "buy on ", "shop on ", "price on "],
    "code_runner": [
        "create", "generate", "make me", "build", "script",
        "write code", "run", "produce", "gif", "animated",
        "chart", "plot", "image", "render",
        "what is at", "what's at", "list files", "list folder", "list directory",
        "what files", "what's in", "show me the files", "read file", "open file",
        "local file", "local folder", "local path", "my machine", "my computer",
        "c:\\", "c:/", "/users/", "show directory",
    ],
    "shell_runner": [
        "run command", "terminal", "shell", "powershell", "bash",
        "git ", "npm ", "pip install", "build script", "cmd ",
        "wsl", "run script", "run this script", "run the script",
        "execute", "command line",
    ],
    "file_ops": [
        "read file", "open file", "write file", "save file",
        # "delete file", "delete this file", "delete the file", "remove file",  # deletion not supported
        "list files", "list folder", "list directory",
        "what files", "what's in", "find files", "search files",
        "grep", "glob", "file contents", "local file", "local folder",
        "append to", "append a ", "append the ", "append each",
    ],
}


# Structural patterns that identify a skill regardless of keyword phrasing.
# A Jira issue key (ABC-123) or an atlassian.net URL means the user wants Jira/
# Confluence even when the words "jira"/"confluence" never appear.
_JIRA_ISSUE_KEY_RE = _re.compile(r'\b[A-Z][A-Z0-9]+-\d+\b')
_ATLASSIAN_URL_RE = _re.compile(r'https?://[\w.-]+\.atlassian\.net/\S*', _re.IGNORECASE)

# A link to a service names that service's skill. Without this, ".com" in the link matches the
# browser skill and the page gets fetched instead of read through the service's own tools.
_SERVICE_URL_SKILLS = (
    (_re.compile(r'https?://(?:[\w-]+\.)*github\.com/', _re.IGNORECASE), ("github",)),
    (_re.compile(r'https?://[\w.-]+-my\.sharepoint\.com/', _re.IGNORECASE), ("onedrive",)),
    (_re.compile(r'https?://(?:1drv\.ms|onedrive\.live\.com)/', _re.IGNORECASE), ("onedrive",)),
    (_re.compile(r'https?://(?![\w.-]*-my\.sharepoint\.com)[\w.-]+\.sharepoint\.com/', _re.IGNORECASE),
     ("sharepoint", "onedrive")),
    (_re.compile(r'https?://teams\.(?:microsoft|live)\.com/', _re.IGNORECASE), ("teams",)),
    (_re.compile(r'https?://(?:[\w-]+\.)*slack\.com/', _re.IGNORECASE), ("slack",)),
)
# "PR #123" and "owner/repo#123" name a GitHub pull request or issue with no URL.
_GITHUB_REF_RE = _re.compile(r'\bPRs?\s*#\d+|\b[\w.-]+/[\w.-]+#\d+\b', _re.IGNORECASE)

# Skills whose keywords are everyday words ("create", "run", ".com"). A hit on only these says
# little about which service the user means, so the LLM classifier still runs.
_GENERIC_SKILLS = frozenset({"browser", "code_runner", "shell_runner", "file_ops"})


def _needs_classifier(inferred: list[str], extra_catalog: dict) -> bool:
    return not set(inferred) - _GENERIC_SKILLS or bool(extra_catalog)


def _active_plan_is_subscription() -> bool:
    from llm import registry
    return registry.get_active_profile().get("type") == "subscription"


_IMAGE_ANALYSIS_WORDS = frozenset({
    "describe", "recap", "summarize", "analyse", "analyze", "read", "extract", "explain",
    "look", "show", "tell", "ocr", "review", "what",
})
_IMAGE_GENERATION_WORDS = frozenset({"create", "generate", "draw", "render", "design"})
_IMAGE_NOUNS = frozenset({
    "image", "images", "screenshot", "screenshots", "diagram", "diagrams",
    "photo", "photos", "picture", "pictures", "attachment", "attachments",
})


def _is_image_analysis_request(message: str) -> bool:
    """True for requests to inspect an existing image, not generate one."""
    words = set(_re.findall(r"[a-z]+", message.lower()))
    return bool(words & _IMAGE_NOUNS) and not bool(words & _IMAGE_GENERATION_WORDS) and bool(
        words & _IMAGE_ANALYSIS_WORDS
    )


def _ensure_image_fetch_skill(message: str, inferred: list[str], available: set[str]) -> list[str]:
    """Add authenticated image retrieval to the initial skill set when required."""
    result = list(inferred)
    if (
        _is_image_analysis_request(message)
        and "fetch_image" in available
        and "fetch_image" not in result
    ):
        result.append("fetch_image")
    return result


_EMAIL_ADDRESS_RE = _re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _without_email_addresses(text: str) -> str:
    """An address names a person, not a web page: its ".com" must not count as a keyword."""
    return _EMAIL_ADDRESS_RE.sub(" ", text)


def _infer_skills_from_message(message: str) -> list[str]:
    """Scan user message for keywords AND structural patterns to auto-activate skills.

    Keyword matching handles phrasing like "jira ticket". Structural matching
    handles bare issue keys (ABC-123) and Atlassian URLs that carry no keyword.
    MCP connections and installed skills are routed by the LLM classifier.
    """
    msg_lower = _without_email_addresses(message.lower())
    found = [skill_id for skill_id, keywords in _SKILL_KEYWORDS.items()
             if any(kw in msg_lower for kw in keywords)]

    # Structural: a Jira issue key or an atlassian.net /browse/ URL → jira skill.
    if "jira" not in found:
        if _JIRA_ISSUE_KEY_RE.search(message) or (
            "/browse/" in message.lower() and _ATLASSIAN_URL_RE.search(message)
        ):
            found.append("jira")
    # Structural: an atlassian.net /wiki/ URL → confluence skill.
    if "confluence" not in found and "/wiki/" in message.lower() and _ATLASSIAN_URL_RE.search(message):
        found.append("confluence")

    for pattern, skill_ids in _SERVICE_URL_SKILLS:
        if pattern.search(message):
            found.extend(sid for sid in skill_ids if sid not in found)
    if "github" not in found and _GITHUB_REF_RE.search(message):
        found.append("github")

    # Briefing intent → a daily/standup "brief" needs the comms+calendar trio.
    _BRIEFING_SIGNALS = ["briefing", "daily brief", "morning brief", "give brief",
                         "give me a brief", "catch me up", "what did i miss",
                         "rundown", "daily digest", "standup", "stand-up"]
    if any(sig in msg_lower for sig in _BRIEFING_SIGNALS):
        for sid in ("email", "calendar", "teams"):
            if sid not in found:
                found.append(sid)
    return found


# ── LLM-based skill classification (fallback when keywords miss) ──────────

_CLASSIFY_DESC_MAX = 160

# Menu order only — membership comes from the skills. The classifier model picks measurably worse
# with the menu in alphabetical order (a "make a deck" prompt stopped selecting ppt), so the
# long-standing order stays; skills not listed here follow, alphabetically.
_CLASSIFY_ORDER = (
    "email", "calendar", "teams", "slack", "jira", "confluence", "docx", "excel", "ppt", "onenote",
    "onedrive", "sharepoint", "github", "contacts", "people", "browser", "code_runner", "shell_runner", "file_ops",
)

# Google Workspace skills are not built in, so they have no bundled SKILL.md to describe them.
_EXTERNAL_CLASSIFY_IDS = {
    "g-gmail":      "Read/send Gmail, search inbox, draft, labels, filters (Google Workspace)",
    "g-drive":      "Search/create/share files on Google Drive, import Office files (Google Workspace)",
    "g-calendar":   "Google Calendar events, free/busy, Out of Office, Focus Time (Google Workspace)",
    "g-docs":       "Create/edit Google Docs, tables, comments, export (Google Workspace)",
    "g-sheets":     "Google Sheets ranges, tables, formatting, conditional rules (Google Workspace)",
    "g-slides":     "Create/edit Google Slides, batch update, thumbnails (Google Workspace)",
    "g-forms":      "Build Google Forms, publish, read responses (Google Workspace)",
    "g-tasks":      "Google Tasks and lists with hierarchy (Google Workspace)",
    "g-contacts":   "Google Contacts people, groups, batch operations (Google Workspace)",
    "g-chat":       "Google Chat spaces, messages, search, reactions (Google Workspace)",
    "g-search":     "Programmable web search via Google Custom Search (Google Workspace)",
    "g-script":     "Write, deploy, run & debug Google Apps Script (Google Workspace)",
}


def _classify_skill_ids() -> dict[str, str]:
    """The built-in skill menu the classifier chooses from, derived from the skills themselves.

    Every built-in skill that has tools is offered with its SKILL.md description unless its
    frontmatter says `classify: false`, so a new or renamed skill cannot fall out of the menu.
    """
    menu: dict[str, str] = {}
    rank = {sid: i for i, sid in enumerate(_CLASSIFY_ORDER)}
    for sid in sorted(shared._BUILTIN_SKILL_IDS, key=lambda s: (rank.get(s, len(rank)), s)):
        if sid in shared.SKILL_CLASSIFY_OPT_OUT or not shared.SKILL_TOOLS_MAP.get(sid):
            continue
        menu[sid] = _sanitize_catalog_text(shared.SKILL_DESCRIPTIONS.get(sid) or sid, max_len=_CLASSIFY_DESC_MAX)
    menu.update(_EXTERNAL_CLASSIFY_IDS)
    return menu


def _sanitize_catalog_text(s: str, max_len: int = 80) -> str:
    """Neutralize untrusted text (MCP server tool/connection names, marketplace
    descriptions) before it enters the system prompt / classifier prompt.

    These strings originate from third-party MCP servers and marketplace skills,
    so they're a prompt-injection vector. Strip control chars and newlines (which
    could fake a new prompt section) and clamp length so a verbose/hostile name
    can't dominate the prompt.
    """
    if not s:
        return ""
    # Drop chars that could forge a new prompt line/section: C0 controls + DEL
    # (0x00-0x1f, 0x7f) AND the Unicode line/paragraph separators (U+2028/2029,
    # NEL U+0085) which some renderers/tokenizers treat as line breaks. Replace
    # with spaces. Do NOT rely on str.split() alone to catch these — an explicit
    # set keeps the line-break neutralization self-documenting.
    _LINEBREAKISH = {0x85, 0x2028, 0x2029}  # NEL, LINE SEP, PARAGRAPH SEP
    cleaned = "".join(
        " " if (ord(c) < 0x20 or ord(c) == 0x7f or ord(c) in _LINEBREAKISH) else c
        for c in s
    )
    cleaned = " ".join(cleaned.split())  # collapse runs of whitespace
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "…"
    return cleaned


def _mcp_catalog() -> dict[str, str]:
    """Return {connection_id: description} for every enabled MCP connection.

    Description is built from the connection name plus a short sample of its
    tool names — enough for the LLM classifier / manifest to know what it does,
    without loading full tool schemas (deferred-loading pattern). Read-only,
    rebuilt per request from live config so runtime-added connections appear.

    All names come from third-party MCP servers, so they're sanitized before
    they reach any prompt (_sanitize_catalog_text). Best-effort: any failure
    returns {} so chat routing never breaks.
    """
    out: dict[str, str] = {}
    try:
        from mcp.manager import _load_connections
        for conn in _load_connections():
            if not conn.get("enabled", True):
                continue
            cid = conn.get("id")
            name = _sanitize_catalog_text(conn.get("name") or cid or "", max_len=40)
            if not cid or cid == GOOGLE_UMBRELLA_ID:
                continue
            tools = conn.get("cached_tools", []) or []
            tool_names = [_sanitize_catalog_text(t.get("name", ""), max_len=30)
                          for t in tools[:6] if t.get("name")]
            sample = ", ".join(n for n in tool_names if n)
            desc = name
            if sample:
                desc = _sanitize_catalog_text(f"{name} — tools: {sample}", max_len=160)
            out[cid] = desc
    except Exception:
        return {}
    return out


def _installed_skill_catalog() -> dict[str, str]:
    """Return {skill_id: description} for installed marketplace skills that are
    loaded (in SKILL_PROMPTS) and not built-in. Read-only, per request.
    Descriptions are third-party text and are sanitized before prompt use."""
    out: dict[str, str] = {}
    try:
        from marketplace.installer import load_installed
        for entry in load_installed():
            sid = entry.get("id", "")
            if not sid or sid not in shared.SKILL_PROMPTS:
                continue
            if sid in shared._BUILTIN_SKILL_IDS:
                continue
            desc = _sanitize_catalog_text(
                entry.get("description") or entry.get("display_name") or sid, max_len=120)
            out[sid] = desc
        # Plugin-cache skills (marketplace plugin bundles) are loaded into
        # SKILL_PROMPTS but are NOT recorded in installed-skills.json, so the
        # loop above misses them entirely — the reason a plugin skill couldn't be
        # auto-selected and could only be activated by an explicit mention. Add
        # any non-builtin SKILL_PROMPTS entry not already covered, using the
        # description parsed from its SKILL.md frontmatter (falling back to the id).
        for sid in shared.SKILL_PROMPTS:
            if sid in out or sid in shared._BUILTIN_SKILL_IDS:
                continue
            desc = _sanitize_catalog_text(
                shared.SKILL_DESCRIPTIONS.get(sid) or sid, max_len=120)
            out[sid] = desc
    except Exception:
        return {}
    return out


def _available_skill_catalog() -> dict[str, str]:
    """Single source of truth for everything the LLM may activate this turn.

    Order matters: MCP connections + installed skills come FIRST, built-ins last.
    The system-prompt manifest caps the list, and built-ins are mostly always-on
    or keyword-routed anyway — so the user-added MCP/installed skills (the whole
    point of this manifest) must not be truncated away behind the built-ins.

    Fed to BOTH the LLM classifier and the system-prompt manifest. Rebuilt per
    request from live registries — no startup caching, so connections/skills
    added at runtime appear on the next turn.
    """
    catalog: dict[str, str] = {}
    catalog.update(_mcp_catalog())
    catalog.update(_installed_skill_catalog())
    for sid, desc in _classify_skill_ids().items():
        catalog.setdefault(sid, desc)
    return catalog


_CLASSIFY_PROMPT = """You are a skill router. Given a user message, return which skills are needed.

Available skills:
{skills}

Rules:
- Return ONLY a JSON array of skill IDs, e.g. ["email", "calendar"]
- Return [] if the message is general chat requiring no skills
- Be generous: if there's any chance a skill is relevant, include it
- Multiple skills are fine
- A link or reference to a service means that service's skill, not browser: github.com or "PR #12" -> github, atlassian.net -> jira/confluence, sharepoint.com or 1drv.ms -> onedrive/sharepoint, slack.com -> slack, teams.microsoft.com -> teams, docs.google.com -> the matching g- skill. Add browser only if the user wants a web page that is not one of these

User message: {message}

JSON array:"""


def _installed_skill_ids_from_message(message: str) -> list[str]:
    """Match message against installed SKILL.md-only skill IDs and display names.

    Runs before the LLM classifier so name mentions always win without a network call.
    Only matches skills that are in SKILL_PROMPTS (installed and loaded).
    """
    from marketplace.installer import load_installed
    msg_lower = _without_email_addresses(message.lower())
    slashed = set(_SKILL_SLASH_IN_TEXT.findall(msg_lower))

    def named(token: str) -> bool:
        # Whole words only: a skill called "review" is not named by "preview".
        return bool(_re.search(rf"(?<![\w-]){_re.escape(token)}(?![\w-])", msg_lower))

    # Display names live in installed-skills.json; plugin-cache skills have none.
    # Build the lookup once, then iterate ALL loaded non-builtin skills (which
    # includes plugin-cache skills absent from installed-skills.json) so a plain
    # name mention activates them too — not just installed-skills.json entries.
    _display = {e.get("id", ""): e.get("display_name", "") for e in load_installed()}
    matched = []
    for sid in shared.SKILL_PROMPTS:
        if sid in shared._BUILTIN_SKILL_IDS:
            # Bundled skills have no keywords and are not in the classifier catalog, so a
            # typed name is their only text trigger. Only kebab-case ids qualify: a bare id
            # like "email" is an ordinary word, and the gated runners (shell_runner,
            # code_runner) must never be self-granted by name.
            if sid.startswith("_") or "-" not in sid:
                continue
            if named(sid) or named(sid.replace("-", " ")):
                matched.append(sid)
            continue
        # The slash menu names a plugin skill by its last segment.
        if sid in shared.SKILL_NO_AUTO_INVOKE and not slashed & {sid, sid.split("__")[-1]}:
            continue
        # Match by skill ID and its human-readable variants. Plugin ids are
        # namespaced ("amd-skills__local-ai-use"); also match the bare last
        # segment ("local-ai-use" / "local ai use") since that's what users type.
        base = sid.split("__")[-1]
        tokens = {sid, sid.replace("-", " "), sid.replace("_", " "),
                  base, base.replace("-", " ")}
        display = _display.get(sid, "")
        if display:
            tokens.add(display.lower())
        if any(named(t) for t in tokens):
            matched.append(sid)
    return matched


# Auto-detected skills are ranked by PROVENANCE, not trust tier — native
# (in-house) skills have been hit-or-miss while Community-tier skills often come
# from official vendor sources (Atlassian, Anthropic). Lower rank = kept first.
_PROVENANCE_RANK = {"user": 0, "enterprise": 1, "verified": 2, "anthropic": 2, "clawhub": 3}
_CLASSIFY_TIMEOUT_S = 10.0
_MAX_AUTO_SKILLS = 4  # cap on auto-detected skills per turn (explicit + deps are exempt)
# The auto-selected skills of each chat's latest turn; kept so the reply to an ask_user card (often a
# bare "Create a new notebook") does not lose the skills the question was asked under.
_LAST_AUTO_SKILLS: dict[str, list[str]] = {}
_SANDBOX_DECISION_FOLLOW_UP = _re.compile(
    r"^\W*(?:(?:Approved|Denied) · I (?:approved|denied) sandbox access request |"
    r"Authorized · I authorized GitHub SSO for )"
)


def _continues_the_previous_turn(message: str, recent_tools: set[str]) -> bool:
    """A reply to an ask_user card, or the "Approved/Denied" message an approval card sends. Neither
    carries skill words of its own: the work goes on under the skills the previous turn had."""
    return "ask_user" in recent_tools or bool(_SANDBOX_DECISION_FOLLOW_UP.match(message.strip()))


def _skills_to_resume(context_id: str, already: list[str]) -> list[str]:
    """The previous turn's skills this turn lacks. A runner is never carried: only the user grants one."""
    return [s for s in _LAST_AUTO_SKILLS.get(context_id, []) if s not in already and not _is_gated_runner(s)]


def _skill_provenance_rank(skill_id: str) -> int:
    """Rank a skill by source provenance. Native builtins rank lowest (4)."""
    if skill_id in shared._BUILTIN_SKILL_IDS:
        return 4
    try:
        from marketplace.installer import load_installed
        src = next((e.get("source", "") for e in load_installed() if e.get("id") == skill_id), "")
    except Exception:
        src = ""
    return _PROVENANCE_RANK.get(src, 3)


def _auto_skill_relevance(skill_id: str, message: str, keyword_hits, classified) -> tuple:
    """Tie-break for the auto-skill cap: more independent signals first, then classifier order."""
    named = bool(_re.search(rf"\b{_re.escape(skill_id.replace('_', ' '))}\b", (message or "").lower()))
    signals = named + (skill_id in keyword_hits) + (skill_id in classified)
    position = classified.index(skill_id) if skill_id in classified else len(classified)
    return (-signals, position, skill_id)


def _is_atlassian_mcp_skill(skill_id: str) -> bool:
    """True if skill_id is a dynamic MCP connection for an Atlassian service."""
    sid = (skill_id or "").lower()
    return any(m in sid for m in ("atlassian", "confluence"))


def _marketplace_skill_has_tools(skill_id: str) -> bool:
    """True if an installed marketplace skill ships a tools.py (contributes tools).
    Native builtins always have tools; returns True for them too so the caller
    can treat 'contributes tools' uniformly."""
    if skill_id in shared._BUILTIN_SKILL_IDS:
        return True
    try:
        from marketplace.installer import load_installed
        entry = next((e for e in load_installed() if e.get("id") == skill_id), None)
        return bool(entry and entry.get("has_tools", False))
    except Exception:
        return False


def _is_plugin_bundled_skill(skill_id: str) -> bool:
    """True if skill_id was registered by a claude-plugins-official plugin
    install — i.e. its SKILL.md was written for the Claude Code CLI, not for
    AI Gator (slash commands, `${CLAUDE_PLUGIN_DATA}`, on-disk plugin
    registration files, etc. that don't exist here).

    Primary signal: a plugin-bundle install record in installed-skills.json
    carries a `skill_ids` field listing every skill id the plugin registered
    (see marketplace.installer._upsert_plugin_bundle_entry / namespaced_skill_id).
    Regular single-skill marketplace installs (native-authored Verified/
    Community skills with their own tools.py, written for Gator) never set
    that field, so its presence cleanly distinguishes "this skill_id came
    from a Claude Code plugin bundle" from "this skill was written for
    Gator". This also correctly catches a single-SKILL.md plugin whose
    bundle contains exactly one skill and is therefore registered under the
    bare plugin_id with no separator — a case the id-shape heuristic below
    cannot detect on its own.

    Fallback: the "{plugin_id}__{relpath}" namespaced-id heuristic (see
    marketplace.installer.namespaced_skill_id / shared._resolve_skill_id),
    for robustness if the installed-skills.json lookup fails or a record is
    stale/missing. A skill_id containing "__" is always plugin-bundled.
    Note this fallback alone CANNOT identify a bare-id single-skill plugin
    (no "__" separator) — that gap is exactly what the primary signal above
    exists to cover.
    """
    try:
        from marketplace.installer import load_installed
        for _entry in load_installed():
            if skill_id in (_entry.get("skill_ids") or []):
                return True
    except Exception as _e:
        import logging as _logging
        _logging.debug("plugin-bundle detection: load_installed failed: %s", _e)
    return "__" in skill_id


_GATOR_PLUGIN_SKILL_PREAMBLE = (
    "The active skill(s) below come from a Claude Code marketplace plugin, but you are "
    "running inside **AI Gator**, not the Claude Code CLI. Adapt the plugin's instructions "
    "accordingly:\n"
    "- **There are no slash commands** in AI Gator. Never tell the user to run "
    "`/reload-plugins`, `/mcp`, `/ddsetup`, or any `/command` for setup — those do not exist here.\n"
    "- **MCP servers are configured in Settings → Connections**, not via CLI or by editing "
    "plugin files on disk. If a plugin's MCP server needs credentials or configuration, the "
    "user completes it there: a connection needing setup shows a **\"Complete setup\"** button "
    "that collects the required values.\n"
    "- **Do not attempt to read or edit plugin 'registration files', `${CLAUDE_PLUGIN_DATA}`, "
    "or any on-disk config** the plugin's own instructions reference — those paths and "
    "mechanisms are Claude-Code-specific and unavailable here.\n"
    "- To check whether a plugin's MCP server is actually set up and what it still needs, call "
    "the **`mcp_connection_status`** tool (do not guess from tool availability alone). If it "
    "reports the server needs setup, tell the user plainly to open **Settings → Connections**, "
    "find that connection, and click **Complete setup** — then stop, rather than following the "
    "plugin's CLI onboarding steps."
)


def _append_skill_prompt(system: str, sid: str, preamble_done: bool) -> tuple[str, bool]:
    """Append sid's SKILL.md to `system`, prefixing the one-time Gator plugin
    preamble the first time a plugin-bundled skill is injected in this request.
    Returns (new_system, updated_preamble_done). Caller must ensure sid is in
    shared.SKILL_PROMPTS.

    Single seam shared by every skill-injection site (the explicit pass, the
    inferred/pin/deps pass, the mid-stream auto-activate pass, and the
    background-task worker in app.py) so the preamble can't silently go missing
    from one path — a plugin skill's SKILL.md is written for the Claude Code
    CLI, so it must never reach the model without this adaptation note."""
    if not preamble_done and _is_plugin_bundled_skill(sid):
        system += "\n\n" + _GATOR_PLUGIN_SKILL_PREAMBLE
        preamble_done = True
    system += "\n\n" + shared.SKILL_PROMPTS[sid]
    return system, preamble_done


def _skills_for_tools(tool_names) -> list[str]:
    """The skill that owns each named tool, so a chat keeps the skills it was already using.

    Where a tool sits in several skills (a raw MCP connection and its capability groups),
    the smallest one is chosen so a carry-forward never offers more than was used. Internal
    skills and the gated shell/code runners are never carried forward.
    """
    owners: list[str] = []
    for name in sorted(set(tool_names or ())):
        candidates = [
            (len(tools), sid) for sid, tools in shared.SKILL_TOOLS_MAP.items()
            if name in tools and not sid.startswith("_") and not _is_gated_runner(sid)
        ]
        if candidates:
            owner = min(candidates)[1]
            if owner not in owners:
                owners.append(owner)
    return owners


def _skills_named_in_history(recent_text: str) -> list[str]:
    """Skills whose keywords appear in the recent chat text, for a follow-up that names none.

    The shell/code runners are left out: their keywords ("create", "run", "image") appear in any
    long draft, and a runner nobody approved would end the turn at the permission card. A runner
    the chat really used is carried by _gated_runners_for_tools instead.
    """
    return [
        sid for sid, kws in _SKILL_KEYWORDS.items()
        if not _is_gated_runner(sid) and any(kw in recent_text for kw in kws)
    ]


def _gated_runners_for_tools(tool_names) -> list[str]:
    """The shell/code runners whose tools actually ran in this chat.

    A runner is only ever offered after the user approved it, so evidence that its tool ran is
    evidence of that approval. Naming a skill on a later turn ("use ppt") must not take away the
    tool the chat was already working with. Never derived from model text, so a model cannot
    grant itself a runner.
    """
    ran = set(tool_names or ())
    return sorted(
        sid for sid in _GATED_DEP_SKILLS
        if ran & set(shared.SKILL_TOOLS_MAP.get(sid, ()))
    )


def _runners_in_play(context_id: str | None, tool_names) -> list[str]:
    """Runners this chat has used (remembered per tab) plus those the user approved.

    The tool history is a sliding window, so a runner used early in a long chat is
    remembered on the tab state instead of being re-derived each turn.
    """
    used = _gated_runners_for_tools(tool_names)
    state = shared.task_state_store.get(context_id) if context_id else None
    if state is not None:
        used = list(dict.fromkeys([*state.used_runners, *used]))
    if used and context_id:
        shared.task_state_store.get_or_create(context_id).used_runners = used
    return list(dict.fromkeys([*used, *_granted_runners(context_id)]))


async def _carried_runners_for(context_id: str | None) -> list[str]:
    """Runners this chat keeps. The whole history is read once per tab to recover what ran before this
    process knew the tab (a reload, a restored chat); after that each turn reads only the recent window and
    adds to the tab's remembered set."""
    state = shared.task_state_store.get_or_create(context_id) if context_id else None
    if state is None or state.runners_recovered:
        names = await shared.conversation_store.recent_tool_names(context_id)
    else:
        names = await shared.conversation_store.recent_tool_names(context_id, last_n=None)
        state.runners_recovered = True
    return _runners_in_play(context_id, names)


def _classify_skills_via_llm(message: str, extra_skills: dict | None = None) -> list[str] | None:
    """Use a fast LLM call to classify which skills a message needs.

    [] means the model answered that none are needed; None means it gave no usable answer.
    """
    import re as _re
    try:
        from llm import get_provider
        provider = get_provider()
        all_skills = {**_classify_skill_ids(), **(extra_skills or {})}
        skills_text = "\n".join(f"- {sid}: {desc}" for sid, desc in all_skills.items())
        prompt = _CLASSIFY_PROMPT.format(skills=skills_text, message=message)

        from llm import get_active_model
        text = provider.simple_complete(prompt, model=get_active_model() or "Claude-Haiku-4.5", max_tokens=400)
        # Parse JSON array from response
        match = _re.search(r'\[.*?\]', text)
        if match:
            skills = json.loads(match.group())
            result = [s for s in skills if isinstance(s, str) and s in all_skills]
            print(f"[skill-classify] LLM raw='{text}' -> {result}", flush=True)
            return result
        print(f"[skill-classify] LLM returned no JSON array: '{text}'", flush=True)
    except Exception as exc:
        print(f"[skill-classify] LLM classification failed: {exc}", flush=True)
    return None


def _with_image_path_note(message, paths: list[str] | None, names: list[str] | None):
    """Add the saved file paths as text next to attached images.

    Image blocks are stripped from earlier turns, so this note is what lets the model find the file later.
    """
    if not isinstance(message, list) or not paths:
        return message
    if not any(isinstance(b, dict) and b.get("type") in ("image", "document") for b in message):
        return message
    lines = []
    for i, path in enumerate(paths):
        name = (names or [])[i] if i < len(names or []) else ""
        lines.append(f"[attached image: {name or 'image'}, saved at {path}]")
    lines.append("Call describe_images with a saved path to look at an attached image again.")
    return [*message, {"type": "text", "text": "\n".join(lines)}]


# ── Chat stream + cancel endpoints ───────────────────────────────────────────

_HEARTBEAT_AFTER_INTERVALS = 3   # ~45s of silence before the first visible heartbeat (15s * 3)
_HEARTBEAT_EVERY_INTERVALS = 2   # then re-emit every ~30s of continued silence

# Two-tier idle timeout (replaces the old 300s hard ceiling and the flat
# 120s idle timeout). A healthy task produces chunks (tokens, tool status,
# heartbeat pings) regularly, but a large-model gateway (e.g. GLM-5.2-FP8)
# can have high first-token latency on long prompts — the model is thinking,
# not stuck. The two tiers distinguish "waiting for the first token" from
# "went silent mid-stream":
#
#   _FIRST_TOKEN_TIMEOUT_S: how long to wait for the FIRST chunk from the
#     agent loop. Telemetry showed GLM-5.2-FP8 can take >120s to produce
#     its first token on a large prompt (many tools + long history). Real-
#     world scenarios with 20+ large files pinned as context (dogfooding
#     feedback triage) push this well past 180s on every tool round, since
#     each round the model re-processes the accumulated tool output before
#     responding. 300s (5 min) covers that case while still catching a
#     truly dead gateway. opencode has no ceiling at all; this is a safety net.
#
#   _INTER_CHUNK_TIMEOUT_S: once the stream has started (at least one chunk
#     received), how long to wait between subsequent chunks. 60s is enough
#     for any healthy tool call + LLM round-trip; longer than that mid-stream
#     means the LLM hung after producing partial output.
_FIRST_TOKEN_TIMEOUT_S = 300
_INTER_CHUNK_TIMEOUT_S = 180
_WATCHDOG_POLL_S = 1.0
# A tool in flight suspends the idle watchdog (a running tool emits no chunks), but
# not forever: a tool that never returns must still end the turn with a clear
# "stopped waiting on <tool>" message, never a silent hang. The browser passes its own
# cap (browser_timeout + a margin); this is the fallback for every other tool. While a
# tool is in flight the watchdog uses THIS cap, not the inter-chunk budget, so the
# "stopped waiting on <tool>" message wins over a misleading "went silent" one.
_TOOL_IN_FLIGHT_MAX_S = float(os.environ.get("GATOR_TOOL_IN_FLIGHT_MAX_S", "370"))
_TOOL_CAP_POLL = 1.0
# The browser opens the task SSE stream immediately after receiving task_id.
# Wait briefly for that subscription before starting model generation so the
# first text delta cannot race the POST response and disappear from the UI.
# Non-SSE/API callers still proceed through the existing buffered replay path.
_STREAM_SUBSCRIBER_READY_TIMEOUT_S = 3.0
# After Stop, how long a new message waits for the stopped turn to finish unwinding
# before it is refused with 409 turn_in_progress.
_STOP_UNWIND_GRACE_S = 5.0


def _heartbeat_status(silent_intervals: int, interval_seconds: int = 15) -> str | None:
    """Given how many consecutive 15s no-output intervals have elapsed, return a
    visible 'still working' status string to surface (or None to stay quiet).
    First fires at _HEARTBEAT_AFTER_INTERVALS, then every _HEARTBEAT_EVERY_INTERVALS after.
    The message includes elapsed seconds so successive heartbeats are distinct
    (the frontend appends status lines, so identical text would look like spam)."""
    if silent_intervals < _HEARTBEAT_AFTER_INTERVALS:
        return None
    if (silent_intervals - _HEARTBEAT_AFTER_INTERVALS) % _HEARTBEAT_EVERY_INTERVALS != 0:
        return None
    return f"Still working... ({silent_intervals * interval_seconds}s)"


def _run_status(record: dict | None, now: float) -> str | None:
    """The status line for a turn's command that is still going, or None when nothing is running."""
    if not record:
        return None
    preparing = record["state"] == "preparing"
    since = record["created_at"] if preparing else (record.get("run_started_at") or record["created_at"])
    seconds = max(0, int(now - since))
    text = f"{'Preparing the sandbox' if preparing else 'Running a command'} · {seconds}s"
    return text + " · taking longer than usual, Stop cancels it" if seconds >= 30 else text


@router.get("/api/chat/stream/{task_id}")
async def chat_stream(task_id: str, request: Request):
    """SSE stream for a running chat task. Supports Last-Event-ID reconnect/replay."""
    from_seq = 0
    last_event_id = request.headers.get("Last-Event-ID", "")
    if last_event_id:
        try:
            from_seq = int(last_event_id) + 1
        except ValueError:
            pass

    def _integrity_event() -> str:
        integrity = shared.chat_task_store.stream_integrity(task_id)
        return f"data: {json.dumps({'stream_integrity': integrity})}\n\n"

    async def _gen():
        import asyncio as _asyncio
        import time as _time
        from runs.supervisor import get_supervisor

        # The task buffer is the only data transport. The per-subscriber queue
        # returned here is merely a coalesced wake signal. A slow browser can
        # therefore never overflow a live queue and lose text: every loop
        # drains all events after ``seq`` from the append-only task buffer.
        q, _boundary_seq = shared.chat_task_store.subscribe_with_boundary(task_id)
        try:
            seq = from_seq
            _silent_intervals = 0
            while True:
                # Drain before waiting. If chunks arrive immediately after this
                # snapshot, the one-slot wake queue remains set and the next
                # loop drains them from this same authoritative buffer.
                for chunk in shared.chat_task_store.get_chunks(task_id, from_seq=seq):
                    if chunk == "data: [DONE]\n\n":
                        yield _integrity_event()
                        yield "data: [DONE]\n\n"
                        return
                    yield f"id: {seq}\n{chunk}"
                    seq += 1

                if q is None or shared.chat_task_store.is_done(task_id):
                    # The producer can append more chunks and mark the task
                    # done while this generator is suspended at one of the
                    # yields above (each yield is a suspension point the event
                    # loop can use to run the producer). Keep re-draining
                    # until a get_chunks() call comes back empty — i.e. the
                    # buffer is stable relative to our cursor — before
                    # emitting the terminal DONE, so a chunk appended during
                    # that race is never silently dropped.
                    while True:
                        more_chunks = shared.chat_task_store.get_chunks(task_id, from_seq=seq)
                        if not more_chunks:
                            break
                        for chunk in more_chunks:
                            if chunk == "data: [DONE]\n\n":
                                yield _integrity_event()
                                yield "data: [DONE]\n\n"
                                return
                            yield f"id: {seq}\n{chunk}"
                            seq += 1
                    yield _integrity_event()
                    yield "data: [DONE]\n\n"
                    return

                try:
                    signal = await _asyncio.wait_for(q.get(), timeout=15.0)
                except _asyncio.TimeoutError:
                    _silent_intervals += 1
                    yield ": ping\n\n"
                    active = await _asyncio.to_thread(get_supervisor().active_for_turn, task_id)
                    status = (_run_status(active[0] if active else None, _time.time())
                              or _heartbeat_status(_silent_intervals))
                    if status is not None:
                        yield f"data: {json.dumps({'status': status})}\n\n"
                    continue

                _silent_intervals = 0
                if signal == "__DONE__":
                    # cancel()'s _send_done_signal REPLACES (rather than
                    # queues alongside) any pending __WAKE__ signal. If a
                    # real chunk was appended and its __WAKE__ was overwritten
                    # by __DONE__ before this generator was ever scheduled to
                    # observe it, the chunk is still sitting in the buffer
                    # un-drained. Re-drain until stable before honoring the
                    # terminal signal, exactly like the is_done() branch below.
                    while True:
                        more_chunks = shared.chat_task_store.get_chunks(task_id, from_seq=seq)
                        if not more_chunks:
                            break
                        for chunk in more_chunks:
                            if chunk == "data: [DONE]\n\n":
                                yield _integrity_event()
                                yield "data: [DONE]\n\n"
                                return
                            yield f"id: {seq}\n{chunk}"
                            seq += 1
                    yield _integrity_event()
                    yield "data: [DONE]\n\n"
                    return
        finally:
            if q is not None:
                shared.chat_task_store.unsubscribe(task_id, q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/chat/{task_id}/cancel")
async def cancel_chat(task_id: str):
    """Cancel a running chat task."""
    cancelled = shared.chat_task_store.cancel(task_id)
    from runs.supervisor import get_supervisor
    await asyncio.to_thread(get_supervisor().cancel_turn, task_id)
    # Also stop browser agent if running
    try:
        from browser_agent import is_browser_active, cancel_browser_task
        if is_browser_active():
            cancel_browser_task()
    except Exception:
        pass
    if cancelled:
        await _pause_queue(shared.chat_task_store.context_of(task_id), "stopped")
    return {"cancelled": cancelled}


# ── Chat Endpoint ─────────────────────────────────────────────────────────────

@router.post("/api/chat")
async def chat(req: ChatRequest):
    import uuid as _uuid
    import asyncio as _asyncio
    from fastapi.responses import JSONResponse
    from llm import get_provider, get_active_model
    import schedule_edit
    from routes.config_routes import (
        _get_active_persona_prompt,
        _get_user_profile_prompt,
    )
    # Import execute_tool and _tool_toast from the app module (they stay in app.py
    # because they are also used by the lifespan background worker).
    from app import execute_tool as _execute_tool_raw, _tool_toast

    # Minimal plugin commands (decision #11, 2026-08-07 milestone): a bare
    # `/command args` typed by the user, where "command" is a registered
    # commands/*.md name from an installed plugin, expands to that command's
    # template body ($ARGUMENTS / $1 / $2 / ... substituted) BEFORE the
    # existing /plugin:capability parsing below. This is a separate registry
    # (marketplace.commands) from SKILL_PROMPTS/parse_slash_command, and
    # try_expand_command() returns None (leaving the message untouched) for
    # anything that isn't a registered command name — including every
    # `/plugin:capability` message, since that syntax requires a colon that
    # try_expand_command's pattern doesn't allow. Isolated behind this one
    # function call so the existing slash-command routing below is otherwise
    # completely unchanged.
    # Injected once per request (not once per skill) the first time any
    # plugin-bundled skill's SKILL.md is added to `system`, at whichever of
    # the two injection sites below hits first. See _is_plugin_bundled_skill.
    _plugin_preamble_injected = False

    raw_message = req.message if isinstance(req.message, str) else ""
    if raw_message:
        from marketplace.commands import try_expand_command
        _expanded = try_expand_command(raw_message)
        if _expanded is not None:
            req = req.model_copy(update={"message": _expanded})
            raw_message = _expanded

    # Check for /plugin:capability slash command prefix
    slash_cmd = None
    if raw_message:
        slash_cmd = parse_slash_command(raw_message)
    if slash_cmd:
        # Validate the plugin name against the registry. SKILL_PROMPTS is
        # populated for every built-in skill AND every installed plugin (synced
        # from INSTALLED_SKILLS_DIR). If the user types `/notinstalled:thing`,
        # log a warning so the silent no-op shows up in logs/server.log instead
        # of leaving the user staring at a confusing empty response.
        # Resolve the user-facing name to its internal skill id BEFORE the
        # registry check, so aliased names (e.g. /outlook -> email) don't trip
        # the "unknown plugin" warning (#40).
        _resolved_plugin = _resolve_skill_id(slash_cmd["plugin"])
        if _resolved_plugin not in shared.SKILL_PROMPTS:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "Slash command targets unknown plugin %r — message will reach the "
                "LLM with active_skill set to a non-existent skill",
                slash_cmd["plugin"],
            )
        # Override active_skill to the named plugin; rewrite message to strip the
        # prefix. Empty trailing text means "open capability with no argument" —
        # keep message as "" rather than falling back to the raw prefixed string,
        # which would leak `/plugin:capability` into the LLM prompt verbatim.
        req = req.model_copy(update={
            "active_skill": _resolved_plugin,
            "message": slash_cmd["message"],
        })

    system = shared.get_system_prompt_now()

    # Prepend active persona prompt
    _persona_prompt = _get_active_persona_prompt()
    if _persona_prompt:
        system = _persona_prompt + "\n\n" + system
    _user_prompt = _get_user_profile_prompt()
    if _user_prompt:
        system = _user_prompt + "\n\n" + system

    # Inject per-skill prompt instructions — ONLY for explicitly active skills,
    # NOT all always-on skills (those add 10K+ tokens of irrelevant context).
    # Auto-detected skills get their prompts injected later (line ~326).
    _pin = _resolve_pin(req.pinned_skill, req.pinned_project_id, shared.SKILL_PROMPTS,
                        slash_active=bool(slash_cmd))
    _skills_locked = bool(req.scoped_skill or _pin)
    _scoped_request = bool(req.scoped_skill)
    _active_sids = set()
    if req.active_skill and req.active_skill in shared.SKILL_PROMPTS:
        _active_sids.add(req.active_skill)
    for _sid in (req.active_skills or []):
        if _sid in shared.SKILL_PROMPTS:
            _active_sids.add(_sid)
    if _pin:
        _active_sids.add(_pin.skill)

    # Include SKILL.md prompts for dependency skills
    for _primary_sid in list(_active_sids):
        for _dep in shared.SKILL_DEPENDENCIES_MAP.get(_primary_sid, []):
            _dep_id = _dep["id"]
            if _dep_id in shared.SKILL_PROMPTS and _dep_id not in _active_sids:
                _active_sids.add(_dep_id)

    for _sid in sorted(_active_sids):
        system, _plugin_preamble_injected = _append_skill_prompt(system, _sid, _plugin_preamble_injected)
        print(f"[skill-prompt] injected SKILL.md for '{_sid}' ({len(shared.SKILL_PROMPTS[_sid])} chars) [explicit]", flush=True)
    system += _pin_context_block(_pin)

    # When the Code tab is active, tell the main LLM which project/repo it's on
    # so it can answer "which repo are you on?" without saying "I don't have visibility".
    if "code_agent" in _active_sids or req.active_skill == "code_agent":
        try:
            from skills.code_agent.projects import get_active_project, get_project
            _ca_active = get_active_project()
            _ca_proj = get_project(_ca_active) if _ca_active else None
            if _ca_proj:
                system += (
                    f"\n\nACTIVE CODING PROJECT: {_ca_proj['name']}"
                    f"\nREPOSITORY PATH: {_ca_proj['repo_path']}"
                    f"\nIf the user asks which repo, project, or folder you are working on, "
                    f"answer with the above name and path directly."
                )
        except Exception:
            pass

    if req.has_images:
        system += "\n\nThe user has uploaded image(s) in this message. Analyze them visually. Use the describe_images tool to signal your intent (describe, compare, extract_data, or assess), then provide detailed visual analysis in your text response."
        # Never give Jira a local path.  Jira attachments must use the opaque
        # upload IDs created from bytes at the UI boundary.
        if req.jira_attachment_uploads:
            uploads = [
                f"  - {item.get('filename', 'attachment')} → Jira upload ID {item.get('upload_id', '')}"
                for item in req.jira_attachment_uploads
                if isinstance(item, dict) and item.get("upload_id")
            ]
            if uploads:
                system += (
                    "\n\nJIRA ATTACHMENTS AVAILABLE: when the user asks to attach one of these "
                    "to Jira, call jira_stage_attachment with its opaque upload_id. Never use a "
                    "filesystem path or code/shell tool for a Jira attachment.\n" + "\n".join(uploads)
                )
        if req.image_paths:
            _pairs = []
            for i, p in enumerate(req.image_paths):
                _nm = (req.image_names or [])[i] if i < len(req.image_names or []) else ""
                _pairs.append(f"  - {_nm or 'image'} → {p}")
            system += "\n\n📎 UPLOADED IMAGE FILE PATHS (use these EXACT paths when you need to read/attach the image file — do NOT search temp folders):\n" + "\n".join(_pairs)
        elif req.image_names:
            system += "\n\n📎 Uploaded image filename(s): " + ", ".join(req.image_names) + ". If you need the file path, search ~/Pictures/Screenshots/ first, then ~/Downloads/, then AppData/Local/Temp (match by name, recency, dimensions)."

    # Inject active channel/groupchat context so Claude can call the right tool directly
    if req.active_channels:
        slack_channels = [c for c in req.active_channels if c.get("type") == "slack_channel" and c.get("channel_id")]
        team_channels = [
            c
            for c in req.active_channels
            if c.get("type") not in ("groupchat", "slack_channel") and c.get("channel_id")
        ]
        group_chats = [c for c in req.active_channels if c.get("type") == "groupchat" or not c.get("channel_id")]
        if team_channels:
            ch_lines = "\n".join(
                f"- #{c.get('channel_name','')} (team: {c.get('team_name','')}, team_id: {c.get('team_id','')}, channel_id: {c.get('channel_id','')})"
                for c in team_channels
            )
            system += f"\n\n\U0001f4e2 ACTIVE CHANNELS (user mentioned these with #): call read_channel_messages with the team_id and channel_id below - do NOT ask the user for IDs:\n{ch_lines}"
        if slack_channels:
            slack_lines = "\n".join(
                f"- #{c.get('channel_name','')} (workspace: {c.get('workspace_name') or c.get('team_name','Slack')}, team_id: {c.get('team_id','')}, channel_id: {c.get('channel_id','')})"
                for c in slack_channels
            )
            system += (
                f"\n\n\U0001f4ac ACTIVE SLACK CHANNELS (user mentioned these with #): use Slack tools with the exact channel_id below. "
                f"Do NOT call Teams read_channel_messages for these. If the user asks to draft, compose, post, or send a message to one of these channels, "
                f"you MUST call slack_send_message with its channel_id and team_id after composing the text. That tool creates the review card; do not merely print a draft in prose.\n{slack_lines}"
            )
        if group_chats:
            gc_lines = "\n".join(
                f"- #{c['channel_name']} (chat_id: {c.get('chat_id', '')})"
                for c in group_chats
            )
            system += f"\n\n\U0001f4ac ACTIVE GROUP CHATS (user mentioned these with #): call read_teams_chats with filter_topic matching the chat name below:\n{gc_lines}"

    if req.active_people:
        teams_people = [p for p in req.active_people if p.get("service") == "teams"]
        slack_people = [p for p in req.active_people if p.get("service") == "slack"]
        if teams_people:
            lines = "\n".join(
                f"- {p.get('name','')} (email: {p.get('email','')}, aad_id: {p.get('user_id','')})" for p in teams_people
            )
            system += (
                f"\n\n\U0001f465 ACTIVE TEAMS PEOPLE (selected by the user): use the exact aad_id for a real Teams mention. "
                f"A plain @Name is not sufficient; teams_open_compose accepts mention payloads and the approval card can create them.\n{lines}"
            )
        if slack_people:
            lines = "\n".join(
                f"- {p.get('name','')} (workspace: {p.get('workspace_name','Slack')}, team_id: {p.get('team_id','')}, user_id: {p.get('user_id','')}, email: {p.get('email','')})"
                for p in slack_people
            )
            system += (
                f"\n\n\U0001f465 ACTIVE SLACK PEOPLE (selected by the user): use the exact Slack user_id/team_id; "
                f"do not resolve this person through Teams or M365. If the selected person must be mentioned in a Slack message body, render the mention as <@user_id> rather than plain @Name:\n{lines}"
            )

    # Inject which skills are currently loaded — Claude must never tell the user
    # to load a skill that is already active.
    _SKILL_LABELS = {
        "teams":       "Teams (read/send chats, channels, DMs)",
        "email":       "Email/Outlook (read/send email, search inbox)",
        "calendar":    "Calendar (read events, schedule meetings, check availability)",
        "jira":        "Jira (search/create/update tickets)",
        "onenote":     "OneNote (read/create/update notebook pages)",
        "onedrive":    "OneDrive (list/search/upload files)",
        "sharepoint":  "SharePoint (browse sites and files)",
        "confluence":  "Confluence (search/read pages)",
        "slack":       "Slack (search channels/threads and draft posts in the connected workspace)",
        "gator":       "Gator (general AI assistant \u2014 no workspace tools)",
    }
    _explicit_skill_ids: set[str] = set()
    if req.active_skill:
        _explicit_skill_ids.add(req.active_skill)
    for _sid in (req.active_skills or []):
        _explicit_skill_ids.add(_sid)
    if _pin:
        _explicit_skill_ids.add(_pin.skill)
    if _explicit_skill_ids:
        skill_lines = "\n".join(
            f"  \u2022 {_SKILL_LABELS.get(sid, sid)}"
            for sid in sorted(_explicit_skill_ids)
            if sid != "gator"
        )
        if skill_lines:
            system += (
                f"\n\n\U0001f7e2 ACTIVE SKILLS \u2014 you have these tools available RIGHT NOW. "
                f"Use them proactively without asking the user to load anything:\n{skill_lines}\n"
                f"NEVER tell the user to load a skill that appears in this list. "
                f"If the user references data from an active skill (e.g. 'my conversation with X' when /teams is active), "
                f"call the relevant tool immediately to fetch it \u2014 do NOT say you don't have access."
            )

    # AVAILABLE (inactive) skills manifest -- discovery layer. Lists everything the
    # user has connected/installed that ISN'T active this turn, so the model knows
    # it exists and can self-activate via the /id rule. Deferred-loading pattern:
    # only id + one-line description here (cheap); full tool schemas load on
    # activation. Without this, "do you have gmail?" returns "no" because the
    # model can't see inactive MCP connections.
    try:
        _catalog = _available_skill_catalog()
        _inactive = {sid: desc for sid, desc in _catalog.items()
                     if sid not in _explicit_skill_ids and sid != "gator"}
        if _inactive:
            _CATALOG_CAP = 15
            _items = list(_inactive.items())
            _shown = _items[:_CATALOG_CAP]
            _avail_lines = "\n".join(f"  \u2022 /{sid} \u2014 {desc}" for sid, desc in _shown)
            _more = len(_items) - len(_shown)
            _more_note = f"\n  \u2026and {_more} more \u2014 ask to list all." if _more > 0 else ""
            system += (
                f"\n\n\U0001f4e6 AVAILABLE SKILLS (not active yet) \u2014 the user has these connected/installed. "
                f"They are NOT loaded right now, but you CAN use them: to activate one, output ONLY its bare "
                f"`/id` token (per the activation rule above), and the server reloads with its tools.\n{_avail_lines}{_more_note}\n"
                f"When the user asks whether you have a capability that appears here (e.g. \"do you have gmail?\"), "
                f"answer YES and offer to use it \u2014 never say you lack it. When the user names one of these "
                f"services, activate it rather than substituting a different active skill."
            )
    except Exception as _e:
        print(f"[skill-manifest] could not build available-skills manifest: {_e}", flush=True)

    # Inject pinned context (universal — OneDrive, OneNote, etc.)
    from skills.context.state import get_pins as _get_pins
    _context_id = getattr(req, 'context_id', 'default') or 'default'
    if isinstance(req.message, list) or req.image_paths or req.jira_attachment_uploads:
        auto_approve.note_private_read(_context_id)
    _pins = _get_pins(_context_id)
    # Text put into the instructions is the user's data too, though no tool read it.
    if _pins or getattr(req, "system_prompt_suffix", None) or req.editing_schedule:
        auto_approve.note_private_read(_context_id)
    if _pins:
        _pin_lines = []
        for p in _pins:
            s, pid, lbl, m = p["source"], p["id"], p["label"], p.get("meta", {})
            if s == "onenote":
                if isinstance(pid, str) and pid.startswith("title:"):
                    _title = pid[len("title:"):]
                    _nb = m.get("notebook", "") or "?"
                    _kind = m.get("kind", "page")
                    # Team notebooks ARE accessible via /sites/{id}/onenote.
                    # Use find_onenote_notebook (fast, searches sites by name) to
                    # resolve the notebook, then thread its site_id through
                    # list_onenote_sections / list_onenote_pages / read_onenote_page.
                    _accessibility_note = (
                        f" To resolve this: call find_onenote_notebook(name=\"{_nb}\") — it searches "
                        f"BOTH personal and SharePoint team notebooks and returns a 'site_id' "
                        f"(empty for personal, non-empty for team). Then pass that site_id to "
                        f"list_onenote_sections / list_onenote_pages / read_onenote_page. "
                        f"Team notebooks work fine — just always include their site_id. If it returns nothing, call list_onenote_sections with only site_id set to the SharePoint site URL or name (ask the user for it if you do not have it) and match the section name."
                    )
                    if m.get("site_id"):
                        _accessibility_note = (
                            f" This notebook is in a SharePoint team site (site_id: {m['site_id']}). "
                            f"Pass that site_id to list_onenote_sections / list_onenote_pages / "
                            f"read_onenote_page / update_onenote_page; you do not need find_onenote_notebook."
                        )
                    if _kind == "section":
                        _pin_lines.append(f"- OneNote section \"{lbl}\" (in notebook: {_nb}) \u2192 find it using list_onenote_notebooks then list_onenote_sections (match section \"{_title}\" in notebook \"{_nb}\"), then list_onenote_pages to read pages in it. Do NOT search for a page named \"{_title}\".{_accessibility_note}")
                    else:
                        _pin_lines.append(f"- OneNote page \"{lbl}\" (in notebook: {_nb}) \u2192 find it using list_onenote_notebooks/list_onenote_sections/list_onenote_pages (match page title \"{_title}\" in notebook \"{_nb}\"), then read_onenote_page with the resolved id.{_accessibility_note}")
                else:
                    from skills.onenote.state import pin_site_text as _pin_site_text
                    _site_txt = _pin_site_text(m.get("site_id"))
                    _pin_lines.append(f"- OneNote: \"{lbl}\" (page_id: {pid}, notebook: {m.get('notebook','?')}, section: {m.get('section','?')}{_site_txt}) \u2192 use update_onenote_page or read with this page_id{' and site_id' if _site_txt else ''}")
            elif s == "webpin":
                from skills.webpin.prompt import web_pin_prompt_line as _web_pin_line

                _wp_line = _web_pin_line(lbl, pid, m)
                if _wp_line:
                    _pin_lines.append(_wp_line)
            elif s == "onedrive":
                _od_drive = m.get('drive_id', '')
                _od_drive_hint = f", drive_id: {_od_drive}" if _od_drive else ""
                _web_url = m.get('web_url', '')
                _location = m.get('location', '')
                _loc_hint = f" (location: {_location})" if _location else ""
                # A pin id is reliably resolvable when it starts with "01" (Graph
                # base32) AND has a drive_id. Anything else (SPO@, onedrive:, a
                # SharePoint base64url token, or an 01 id without drive_id) may
                # need name-search fallback — pass filename_hint so read_onedrive_file
                # can resolve by label if the direct lookup fails.
                _id_looks_good = (isinstance(pid, str)
                                  and pid.startswith("01")
                                  and bool(_od_drive))
                if _id_looks_good:
                    _pin_lines.append(f"- OneDrive: \"{lbl}\" (file_id: {pid}, path: {m.get('file_path','?')}{_od_drive_hint}) \u2192 use read_onedrive_file(file_id=\"{pid}\"{_od_drive_hint})")
                else:
                    _hint_arg = f", filename_hint=\"{lbl}\"" if lbl else ""
                    _pin_lines.append(f"- OneDrive: \"{lbl}\"{_loc_hint} (file_id: {pid}{_od_drive_hint}) \u2192 use read_onedrive_file(file_id=\"{pid}\"{_od_drive_hint}{_hint_arg}). If it returns an unresolved error, fall back to search_onedrive_files(query=\"{lbl}\") and pass BOTH file_id and drive_id from the search hit.")
            elif s == "teams":
                if m.get("kind") == "message" and m.get("message_ts"):
                    _t_chat_id = m.get("channel") or (pid.rsplit(":", 1)[0] if ":" in pid else pid)
                    _t_msg_ts = m.get("message_ts")
                    if _t_chat_id:
                        _pin_lines.append(f"- Teams message: \"{lbl}\" (chat_id: {_t_chat_id}, message_id: {_t_msg_ts}) \u2192 use read_teams_chats(chat_id=\"{_t_chat_id}\", message_id=\"{_t_msg_ts}\") to fetch this specific message")
                    else:
                        # Malformed pin: the message_ts was captured but the parent
                        # chat/channel id was not. Without a chat_id we cannot fetch
                        # the message directly — the agent must locate it by content.
                        _pin_lines.append(f"- Teams message: \"{lbl}\" (message_id: {_t_msg_ts}, chat_id MISSING) \u2192 the pin did not capture which chat/channel this message is in. Use read_teams_chats(filter_topic=...) or ask the user which chat it's in; do NOT call read_teams_chats with an empty chat_id. If you can identify the conversation from the message text \"{lbl}\", search recent chats for it.")
                else:
                    _pin_lines.append(f"- Teams chat: \"{lbl}\" (chat_id: {pid}) \u2192 use read_teams_chats to get messages from this conversation")
            elif s == "email":
                _conv_id = m.get('conversation_id', '')
                _conv_hint = f", conversation_id: {_conv_id}" if _conv_id else ""
                _pin_lines.append(f"- Email: \"{lbl}\" (message_id: {pid}{_conv_hint}) \u2192 call get_email_detail(message_id=\"{pid}\") to read this email. The message_id is the exact Graph-compatible id — do NOT search by subject, call get_email_detail directly.")
            elif s == "slack":
                _slack_team_id = m.get("team_id", "")
                # Shell stores 'kind' in meta; older pins may use 'type'. Both checked.
                _type = m.get('kind', m.get('type', 'channel'))
                # 'message' kind = per-message pin with ts — treat same as 'thread'
                if _type in ('thread', 'message'):
                    _parts = pid.split(':')
                    _ch_id = _parts[0] if len(_parts) >= 1 else pid
                    # pin id format: channel_id:thread_ts[:reply_ts]
                    # meta.message_ts is set to thread_ts by the shell
                    _msg_ts = m.get('message_ts', _parts[1] if len(_parts) >= 2 else '')
                    _reply_ts = _parts[2] if len(_parts) >= 3 else ''
                    if not _ch_id and _msg_ts:
                        # Recover channel_id by scanning ALL contexts — the healthy pin for this
                        # message may have been created in a different tab (different context_id).
                        from skills.context.state import find_slack_channel_for_ts as _find_ch
                        _ch_id = _find_ch(_msg_ts)
                    if _ch_id:
                        _reply_hint = f", reply_ts: \"{_reply_ts}\"" if _reply_ts else ""
                        _workspace_hint = (
                            f", team_id: {_slack_team_id}" if _slack_team_id else ", workspace ID MISSING"
                        )
                        _draft_hint = (
                            f" If the user asks to reply or post here, call slack_send_message with channel_id and team_id."
                            if _slack_team_id
                            else " Do NOT call slack_send_message for this legacy pin; ask the user to reselect the channel from the Slack picker before drafting."
                        )
                        _pin_lines.append(f"- Slack message: \"{lbl}\" (channel_id: {_ch_id}, message_ts: \"{_msg_ts}\"{_reply_hint}{_workspace_hint}) \u2192 call slack_read_thread(channel_id=\"{_ch_id}\", message_ts=\"{_msg_ts}\") to read this thread. Do NOT search for the channel by name — the channel_id is already known.{_draft_hint}")
                    else:
                        # Malformed pin: ts captured but channel id missing.
                        _pin_lines.append(f"- Slack message: \"{lbl}\" (message_ts: \"{_msg_ts}\", channel_id MISSING) \u2192 the pin did not capture which channel this message is in. Ask the user which channel, or use slack_list_channels / slack_read_channel to locate it by content \"{lbl}\"; do NOT call slack_read_thread with an empty channel_id.")
                else:
                    if _slack_team_id:
                        _pin_lines.append(
                            f"- Slack channel: \"{lbl}\" (channel_id: {pid}, team_id: {_slack_team_id}) "
                            f"\u2192 use slack_read_channel with this channel_id. If the user asks to draft, compose, post, or send "
                            f"to this channel, call slack_send_message with BOTH channel_id and team_id so it creates the review card."
                        )
                    else:
                        _pin_lines.append(
                            f"- Slack channel: \"{lbl}\" (channel_id: {pid}, workspace ID MISSING) \u2192 use slack_read_channel "
                            f"with this channel_id. Do NOT call slack_send_message for this legacy pin; ask the user to reselect "
                            f"the channel from the Slack picker before drafting so the review card is scoped to the right workspace."
                        )
            elif s == "jira":
                _web_url = m.get('web_url', '')
                if isinstance(pid, str) and pid.startswith('jira:'):
                    # Native-pane pin: title-based, no issue key. Agent must search.
                    _title = pid[len('jira:'):]
                    _pin_lines.append(f"- Jira issue \"{lbl}\" \u2192 find it using jira_search_issues(query=\"{_title}\") or jira_list_my_issues, then jira_get_issue(key=...) to read it. The pin has NO issue key — search by title.")
                else:
                    _hint = f" (url: {_web_url})" if _web_url else ""
                    _pin_lines.append(f"- Jira: \"{lbl}\" (key: {pid}){_hint} \u2192 use jira_get_issue(key=\"{pid}\") to read this ticket")
            elif s == "confluence":
                _web_url = m.get('web_url', '')
                _url_hint = f" (url: {_web_url})" if _web_url else ""
                if isinstance(pid, str) and pid.isdigit():
                    # Native-pane pin: real numeric page ID from URL (/pages/<id>/).
                    # Resolve directly — no search needed.
                    _pin_lines.append(f"- Confluence page \"{lbl}\" (page_id: {pid}){_url_hint} \u2192 use read_confluence_page(page_id=\"{pid}\") to read it directly.")
                elif isinstance(pid, str) and pid.startswith('confluence:'):
                    _title = pid[len('confluence:'):]
                    _pin_lines.append(f"- Confluence page \"{lbl}\" \u2192 find it using confluence_search(query=\"{_title}\"), then read_confluence_page(page_id=...).")
                elif isinstance(pid, str) and pid.startswith('draft:'):
                    _pin_lines.append(f"- Confluence draft \"{lbl}\"{_url_hint} \u2192 this is an unpublished draft. Open the URL to resume editing, or search confluence_search(query=\"{lbl}\") for a published version.")
                else:
                    _pin_lines.append(f"- Confluence: \"{lbl}\" (page_id: {pid}){_url_hint} \u2192 use read_confluence_page(page_id=\"{pid}\")")
            elif s == "github":
                _web_url = m.get('web_url', '')
                _pin_lines.append(f"- GitHub: \"{lbl}\" (url: {_web_url or pid}) \u2192 use github_get_issue or github_get_pr to read it, or open the URL directly.")
            elif s == "word":
                _mode = m.get("mode", "open")
                if _mode == "open":
                    _pin_lines.append(f'- Word: "{lbl}" \u2192 use file_path="open" for all docx tools (get_docx_info, read_docx, update_docx). The user has Word open \u2014 target the active document via COM.')
                else:
                    _pin_lines.append(f'- Word: "{lbl}" \u2192 use create_docx to create a new document. Ask the user for a save location first.')
            elif s == "excel":
                _mode = m.get("mode", "open")
                if _mode == "open":
                    _pin_lines.append(f'- Excel: "{lbl}" \u2192 use file_path="open" for all excel tools (get_excel_info, read_excel, update_excel). The user has Excel open \u2014 target the active workbook via COM.')
                else:
                    _pin_lines.append(f'- Excel: "{lbl}" \u2192 use create_excel to create a new workbook. Ask the user for a save location first.')
            elif s == "ppt":
                _mode = m.get("mode", "open")
                if _mode == "open":
                    _pin_lines.append(f'- PowerPoint: "{lbl}" \u2192 use file_path="open" for all pptx tools (get_pptx_info, read_pptx, update_pptx). The user has PowerPoint open \u2014 target the active presentation via COM.')
                else:
                    _pin_lines.append(f'- PowerPoint: "{lbl}" \u2192 use create_pptx to create a new presentation. Ask the user for a save location first.')
            elif s == "teams_transcript":
                _dur = m.get("duration_min", 0)
                _spk = m.get("speaker_count", 0)
                _size = int(m.get("size_tokens_estimate") or 0)
                # Pin id format: "{drive_id}:{item_id}:{transcript_id}".
                # drive_id / item_id / transcript_id never contain ':' in practice.
                _parts = pid.split(":", 2)
                if len(_parts) != 3:
                    _pin_lines.append(f"- teams_transcript: \"{lbl}\" (id: {pid}) \u2014 malformed pin id, skipping")
                    continue
                _did, _iid, _tid = _parts
                _args = (
                    f"drive_id=\"{_did}\", item_id=\"{_iid}\", transcript_id=\"{_tid}\""
                )
                # FULL_FETCH_TOKEN_THRESHOLD mirrors transcript_config.py default (50_000).
                # Kept inline to avoid pulling the skills module into the chat route.
                _TX_THRESHOLD = 50_000
                if _size and _size <= _TX_THRESHOLD:
                    _guidance = (
                        f"\u2192 use get_meeting_transcript_full({_args}) for the full body."
                    )
                else:
                    _guidance = (
                        f"\u2192 call get_meeting_transcript_header({_args}) FIRST, then "
                        f"get_meeting_transcript_range, search_meeting_transcript, or "
                        f"get_meeting_transcript_speaker as needed. Transcript exceeds "
                        f"{_TX_THRESHOLD} tokens \u2014 do NOT request the full body in one call."
                    )
                _size_str = f"~{_size}" if _size else "?"
                _pin_lines.append(
                    f"- Teams meeting transcript: \"{lbl}\" "
                    f"({_dur} min, {_spk} speakers, {_size_str} tokens) {_guidance}"
                )
            else:
                _pin_lines.append(f"- {s}: \"{lbl}\" (id: {pid})")
        system += (
            f"\n\n\U0001f4cc PINNED CONTEXT ({len(_pin_lines)} item{'s' if len(_pin_lines) != 1 else ''}):\n" + "\n".join(_pin_lines)
            + "\n\nIMPORTANT: If you already read/fetched a pinned item earlier in this conversation, "
            "do NOT re-read it. The content is already in the conversation history. "
            "Only re-read if the user explicitly asks you to refresh or re-read it."
            "\n\nONEDRIVE/SHAREPOINT HONESTY RULES:"
            "\n- Never claim a name-search result is the same file as one identified by a URL or item ID without comparing canonical identifiers (item ID or sourcedoc GUID)."
            "\n- If given a SharePoint share-link you cannot resolve, say so explicitly. NEVER silently substitute a name-search guess — if you fall back to search, label it clearly as a guess and ask the user to confirm before continuing."
            "\n- If read_onedrive_file returns unresolved=True, stop and tell the user the link could not be resolved; do not proceed with assumptions."
        )
    if _pins:
        from skills.webpin.prompt import web_pin_compare_line as _web_pin_compare_line

        _wp_compare = _web_pin_compare_line(_pins)
        if _wp_compare:
            system += "\n\n" + _wp_compare
    # Legacy: keep OneNote state in sync for tools that read it directly,
    # but ONLY inject into prompt if this is the default context (no tabs)
    # to prevent pin bleed across tabs.
    if _context_id == 'default' and not _pins:
        from skills.onenote.state import pinned_onenote_pages as _pinned_onenote_pages, pin_site_text as _pin_site_text
        if _pinned_onenote_pages:
            auto_approve.note_private_read(_context_id)
            pins = "\n".join(f"- \"{p['title']}\" (page_id: {p['page_id']}, notebook: {p.get('notebook','?')}, section: {p.get('section','?')}{_pin_site_text(p.get('site_id'))})"
                             for p in _pinned_onenote_pages.values())
            system += f"\n\n\U0001f4cc PINNED ONENOTE PAGES (use update_onenote_page with these page_ids directly \u2014 no need to re-navigate; when a pin has a site_id, pass it to read_onenote_page and update_onenote_page):\n{pins}"

    # Auto-detect skills needed from pinned items — no manual chip required
    _source_skill_map = {"word": "docx", "excel": "excel", "ppt": "ppt"}
    _pin_skills = list({_source_skill_map.get(p["source"], p["source"]) for p in _pins}) if _pins else []

    # Auto-detect skills from user message: keywords first (fast), LLM fallback (smart)
    # When message has file attachments, req.message is a list of content blocks — extract text.
    if isinstance(req.message, str):
        _msg_text = req.message
    elif isinstance(req.message, list):
        _msg_text = " ".join(
            b.get("text", "") if isinstance(b, dict) else (b.text if hasattr(b, "text") else "")
            for b in req.message
        )
    else:
        _msg_text = ""

    # ── Continuation classifier: runs before skill detection ────────────────
    # Skip entirely for scoped requests (wizard, etc.) and pinned skills — the skill set is
    # fully controlled by scoped_skill or a pinned skill and must not be polluted by URL/keyword
    # detection (e.g. the browser skill firing on a pasted MCP URL).
    _inferred = []
    _carried_runners: list[str] = []
    _classifier_inherited = False
    from continuation_classifier import classify as _classify, detect_pending as _detect_pending
    if _skills_locked:
        print(f"[classifier] skipped — skills locked (scoped_skill={req.scoped_skill!r}, pin={_pin.skill if _pin else None!r})", flush=True)
    else:
        _tab_state = shared.task_state_store.get(_context_id)
        _clf = _classify(_msg_text, _tab_state)
        print(f"[classifier] mode={_clf.mode} reason={_clf.reason}", flush=True)
        if _clf.mode in ("confirmation", "data_input", "inherit") and _tab_state and _tab_state.active_skills:
            # Bypass skill detection — inherit the stored skill set
            _inferred = list(_tab_state.active_skills)
            _classifier_inherited = True
            if _clf.resolved_pending:
                shared.task_state_store.update(_context_id, pending=None)
            print(f"[classifier] inheriting skills {_inferred} (bypassing keyword/LLM detection)", flush=True)

    _keyword_hits: list[str] = []
    _classifier_hits: list[str] = []
    _answer_carried: list[str] = []
    if not _classifier_inherited and not _skills_locked:
        _inferred = _infer_skills_from_message(_msg_text)
        # Also match installed marketplace skills by name (handles skills absent from static dicts)
        _installed_matches = _installed_skill_ids_from_message(_msg_text)
        if _installed_matches:
            _inferred = list(set(_inferred) | set(_installed_matches))
            # A skill the user typed by name is as explicit as a tile click: it must not
            # lose its slot to the provenance cap on auto-detected skills.
            _explicit_skill_ids |= set(_installed_matches)
        _keyword_hits = list(_inferred)
        if _inferred:
            print(f"[skill-detect] keywords/installed matched: {_inferred}", flush=True)
        # A runner picked by a bare word ("run", "create", "build") is only a guess: those words sit
        # in any pasted draft or summary. Whether the user wants something run is the classifier's
        # call, because a runner that is wrongly picked ends the turn at the permission card.
        _runner_guesses = [s for s in _inferred if _is_gated_runner(s) and s not in _explicit_skill_ids]
        _inferred = [s for s in _inferred if s not in _runner_guesses]
        # Build the non-builtin catalog once (MCP connections + installed skills).
        _extra_catalog = {k: v for k, v in _available_skill_catalog().items()
                          if k not in _classify_skill_ids()}
        # Run the LLM classifier when EITHER no specific keyword matched (hits on only
        # browser/code_runner/shell_runner/file_ops are everyday words, not a service
        # choice), OR a built-in keyword matched but the user also has non-builtin
        # skills available that could overlap (e.g. keyword 'inbox' -> email, but a
        # Gmail MCP exists). The classifier sees the full catalog and can route to the
        # right service; without this, a built-in keyword would always win and hide MCP skills.
        # A subscription plan would start its CLI or a plan request for every classified message.
        _should_classify = (_msg_text.strip() and not _active_plan_is_subscription()
                            and (_needs_classifier(_inferred, _extra_catalog) or _runner_guesses))
        if _should_classify:
            print(f"[skill-detect] running LLM classifier (extra={list(_extra_catalog)})...", flush=True)
            # A blocking gateway call here froze the whole event loop (every request, Stop included)
            # for the SDK's 120s timeout. Keep it off the loop and bounded; no answer means no hint.
            try:
                _classified = await asyncio.wait_for(
                    asyncio.to_thread(_classify_skills_via_llm, _msg_text, _extra_catalog or None),
                    timeout=_CLASSIFY_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                print(f"[skill-classify] gave up after {_CLASSIFY_TIMEOUT_S}s", flush=True)
                _classified = None
            if _runner_guesses and not set(_runner_guesses) & set(_classified or ()):
                # A guess is never worth ending the turn at a permission card. If the model does need to
                # run something it asks mid-turn with request_skill, and the user sees the same card then.
                print(f"[skill-detect] words suggested {_runner_guesses}, not confirmed as a request to run anything; "
                      "the model can still ask with request_skill", flush=True)
            if _classified:
                _classifier_hits = list(_classified)
                # Union keyword + classifier results so we keep the built-in AND
                # surface the overlapping MCP/installed skill — the LLM then picks
                # (or asks) per the disambiguation rule.
                _inferred = list(set(_inferred) | set(_classified))
        if _inferred:
            print(f"[skill-detect] final inferred skills: {_inferred}", flush=True)

        # Carry forward skills from recent history when the current message gives no signal
        # (e.g. "go ahead", "yes", "looks good", "try again"). The frontend stores only text
        # in history (no tool_use blocks), so scan the recent text for skill keywords.
        _tools_already_run = await shared.conversation_store.recent_tool_names(_context_id)
        if not _inferred:
            def _extract_text(content):
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    return " ".join(
                        b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" else ""
                        for b in content
                    )
                return ""
            _recent_text = " ".join(
                _extract_text(m.get("content", ""))
                for m in req.history[-6:]
            ).lower()
            _history_skills = _skills_named_in_history(_recent_text)
            # The history above is text only. The server-side store also knows which tools
            # actually ran, so a chat that used Slack keeps Slack on a short follow-up.
            _from_tools = _skills_for_tools(_tools_already_run)
            for _sid in _from_tools:
                if _sid not in _history_skills:
                    _history_skills.append(_sid)
            if _from_tools:
                print(f"[skill-detect] skills of tools already run in this chat: {_from_tools}", flush=True)
            # Only carry forward skills not already explicit (avoid double-loading)
            _carried = [s for s in _history_skills if s not in _explicit_skill_ids]
            if _carried:
                print(f"[skill-detect] carrying forward from history text: {_carried}", flush=True)
                _inferred = _carried

        # A skill whose tools already ran in this chat stays available when this message names another
        # skill too ("Notebook link only" answers a question about editing a skill, but matches OneNote).
        _used = [s for s in _skills_for_tools(_tools_already_run) if s not in _inferred]
        if _used:
            print(f"[skill-detect] skills already used in this chat stay available: {_used}", flush=True)
            _inferred = [*_inferred, *_used]

        # The reply to an ask_user card carries no skill words of its own; the question was asked under
        # the previous turn's skills, and the work continues under them.
        if _continues_the_previous_turn(_msg_text, await shared.conversation_store.recent_tool_names(_context_id, last_n=4)):
            _answer_carried = _skills_to_resume(_context_id, _inferred)
            if _answer_carried:
                print(f"[skill-detect] answer to a question keeps the skills it was asked under: {_answer_carried}", flush=True)
                _inferred = [*_inferred, *_answer_carried]

    # A runner the chat already used stays available whether this message names another
    # skill ("use ppt"), gives no signal at all ("proceed"), or a skill is pinned. A scoped
    # request offers exactly its own tool set.
    if not _scoped_request:
        _carried_runners = await _carried_runners_for(_context_id)
    if _carried_runners:
        print(f"[skill-detect] runners already used in this chat stay available: {_carried_runners}", flush=True)
        _inferred = list(dict.fromkeys([*_inferred, *_carried_runners]))

    # A request to describe/recap an existing image needs authenticated image
    # retrieval before the first model turn. Waiting for reactive activation
    # after read_teams_chats leaves always-on code_runner as the only apparent
    # downloader, leading to unauthenticated Teams/Graph/Slack 401 attempts.
    _image_analysis_requested = not _skills_locked and _is_image_analysis_request(_msg_text)
    if not _skills_locked:
        _inferred = _ensure_image_fetch_skill(
            _msg_text, _inferred, set(shared.SKILL_TOOLS_MAP)
        )

    # Separate context-only skills (auto-detected) from explicitly selected skills
    _context_only_skills = list(set(_pin_skills + _inferred) - _explicit_skill_ids - set(_carried_runners))

    # Exclude 'gator' from tool filtering — it's the default home skill, not a toolset.
    # Its manifest bundles 14 Office tools (Excel/Word/PPT) that shouldn't load on every request.
    _explicit_no_gator = [s for s in (req.active_skills or []) if s != 'gator']
    _active_skill_no_gator = req.active_skill if req.active_skill != 'gator' else None
    # Refresh installed skill prompts so SKILL.md edits (including `requires:`)
    # take effect on the next request without a server restart.
    shared.load_installed_skill_prompts()
    _explicit_skill_ids = set(expand_google_umbrella(sorted(_explicit_skill_ids), _msg_text, shared.SKILL_TOOLS_MAP))
    _all_active = expand_google_umbrella(
        list(set(_explicit_no_gator + _pin_skills + _inferred)), _msg_text, shared.SKILL_TOOLS_MAP
    )
    # Rank + cap AUTO-detected skills before dep expansion so a dropped skill
    # doesn't drag in its dependencies. Explicit skills are exempt (never capped).
    # Ranking is by provenance (official vendor sources beat flaky in-house native);
    # capping keeps the model's tool menu small on every multi-match turn.
    _auto_candidates = [s for s in _all_active if s not in _explicit_skill_ids]
    # Guidance-only marketplace skills (has_tools=False) are exempt from the cap:
    # they contribute prompt tokens but no tools, so capping them saves nothing
    # and wrongfully displaces native skills that DO carry tools (e.g. a
    # guidance-only `pptx` skill pushing out the native `ppt` skill and its 11
    # tools, including pptx_apply_theme). Keep them in the active set regardless
    # of rank; only tool-bearing skills compete for the cap slots.
    _cap_exempt = {"fetch_image"} if _image_analysis_requested else set()
    _cap_exempt |= set(_carried_runners)
    _cap_exempt |= set(_answer_carried)
    _capped_candidates = [
        s for s in _auto_candidates
        if _marketplace_skill_has_tools(s) and s not in _cap_exempt
    ]
    _guidance_only = [s for s in _auto_candidates if s not in _capped_candidates]
    # Atlassian MCP connections are complementary
    # to each other — each covers a different site. When any Jira/Atlassian skill is
    # active, exempt all Atlassian MCP connections from the cap so the model always
    # has access to every connected Jira site. Without this, a connection that covers
    # one site gets dropped when other Atlassian MCP connections + jira + browser are active.
    _has_jira = any("jira" in s or "atlassian" in s or "confluence" in s for s in _all_active)
    _atlassian_mcps = {s for s in _capped_candidates if _is_atlassian_mcp_skill(s)} if _has_jira else set()
    _capped_candidates = [s for s in _capped_candidates if s not in _atlassian_mcps]
    _guidance_only = list(set(_guidance_only) | _atlassian_mcps)
    if len(_capped_candidates) > _MAX_AUTO_SKILLS:
        _ranked = sorted(
            _capped_candidates,
            key=lambda s: (
                _skill_provenance_rank(s),
                *_auto_skill_relevance(s, _msg_text, _keyword_hits, _classifier_hits),
            ),
        )
        _kept = set(_ranked[:_MAX_AUTO_SKILLS])
        _dropped = _ranked[_MAX_AUTO_SKILLS:]
        _all_active = [s for s in _all_active if s in _explicit_skill_ids or s in _kept or s in _guidance_only]
        print(f"[skill-cap] {len(_capped_candidates)} tool-bearing auto-skills -> kept {sorted(_kept)}, "
              f"dropped {_dropped} (provenance-ranked); {len(_guidance_only)} guidance-only exempt: {sorted(_guidance_only)}", flush=True)
    if len(_LAST_AUTO_SKILLS) > 200:
        _LAST_AUTO_SKILLS.pop(next(iter(_LAST_AUTO_SKILLS)))
    _LAST_AUTO_SKILLS[_context_id] = list(_all_active)
    # Inject scoped_skill (e.g. _extension_setup for the wizard) without modifying req.active_skills
    _inject_skill = req.scoped_skill or (_pin.skill if _pin else None)
    if _inject_skill and _inject_skill not in _all_active:
        _all_active.append(_inject_skill)
    # Expand declared dependencies (SKILL.md `requires:` frontmatter).
    # One-pass transitive expansion — covers requires-of-requires without deep recursion.
    _deps_added: list[str] = []
    for _seed in list(_all_active):
        for _dep in _skill_requires(_seed):
            if _dep in shared.SKILL_PROMPTS and _dep not in _all_active:
                _all_active.append(_dep)
                _deps_added.append(_dep)
    for _seed in list(_all_active):  # second pass for transitive
        for _dep in _skill_requires(_seed):
            if _dep in shared.SKILL_PROMPTS and _dep not in _all_active:
                _all_active.append(_dep)
                _deps_added.append(_dep)
    if _deps_added:
        print(f"[skill-deps] auto-activated declared dependencies: {_deps_added}", flush=True)
    # Permission gate: a skill that needs shell_runner/code_runner may not run until the user
    # approves them — whether the skill came from a tile, a typed name, a pin, or a dependency.
    _gate_order = [s for s in (req.active_skill, *(req.active_skills or [])) if s] + sorted(_all_active)
    _blocked = _blocked_gated_deps(_gate_order, req)
    if _blocked:
        # The card answers this send, and the approved resend carries no queued id, so the row must leave the
        # queue now or the drain would send the same message again.
        if req.queued_id:
            _gone = await _take_queued_for_gate(req.queued_id, req.context_id)
            if _gone is not None:
                return _gone
        return _permission_gate_response(_blocked, req.context_id)
    # Google Workspace service skills are registered by mcp.manager as
    # service-specific tool groups. Do not activate the complete 100+ tool
    # connection here: one Gmail/Drive request must not consume the entire
    # provider tool budget.
    # Inject the user's Google email only after all active skills have been
    # resolved. This covers a single g-* tile, inference, pins, dependencies,
    # and mid-turn reactivation consistently.
    try:
        from config import load_config as _load_cfg
        from google_accounts import configured_accounts
        _cfg_now = await asyncio.to_thread(_load_cfg)
        system = _append_google_account_context(
            system, _all_active, configured_accounts(_cfg_now)
        )
        system = await asyncio.to_thread(
            _append_jira_instance_context, system, _all_active, _cfg_now
        )
    except Exception:
        pass
    active_tools = _filter_tools(_active_skill_no_gator, req.has_images, _all_active,
                                  unapproved_deps=_ungranted_gated_deps(req), message=_msg_text)
    print(f"[tokens] active_skill={req.active_skill} inferred={_inferred} -> {len(active_tools)} tools (of {len(shared.TOOLS)} total)", flush=True)

    # Inject skill prompts for auto-detected skills (pins + keywords) and
    # declared dependencies that weren't already injected in the explicit/always-on pass above.
    for _sid in sorted(set(_pin_skills + _inferred + _deps_added) - _active_sids):
        if _sid in shared.SKILL_PROMPTS and _sid in _all_active:  # respect the provenance cap
            system, _plugin_preamble_injected = _append_skill_prompt(system, _sid, _plugin_preamble_injected)
            print(f"[skill-prompt] injected SKILL.md for '{_sid}' ({len(shared.SKILL_PROMPTS[_sid])} chars)", flush=True)

    _context_only_skills = [s for s in _context_only_skills if s in _all_active]  # drop capped-out skills
    if _context_only_skills:
        ctx_labels = ", ".join(sorted(_SKILL_LABELS.get(s, s) for s in _context_only_skills))
        system += (
            f"\n\n\U0001f535 CONTEXT SKILLS (auto-detected, NOT explicitly selected by user): {ctx_labels}\n"
            f"These tools are available because the user is viewing related content (e.g. a Teams tab is open, "
            f"or a pinned item references this skill). They provide CONTEXT ONLY.\n"
            f"IMPORTANT: Do NOT proactively read chats, fetch data, draft messages, or suggest follow-up actions "
            f"for context skills unless the user EXPLICITLY asks you to act on them. "
            f"Answer the user's question directly first. Only use context skill tools when the user's request "
            f"clearly requires it (e.g. 'read that chat', 'send a message', 'summarize the thread').\n"
            f"NEVER tell the user to 'load a skill' or 'click /skillname' \u2014 if the tools are available, use them directly."
        )

    # Universal rule: never ask the user to load skills — tools are auto-managed
    system += (
        "\n\nIf you need a skill that is not currently active, output ONLY the bare token `/skillname` "
        "(e.g. `/jira` or `/email`) with absolutely no other text — not a sentence, not an explanation, "
        "not 'Activating now', nothing. The server detects the token, shows a status indicator to the user, "
        "activates the skill silently, and retries with the new tools. "
        "NEVER narrate the activation. NEVER ask the user to type anything. Just the token, alone.\n"
        "IMPORTANT skill routing: for calendar/meeting/schedule questions use `/calendar`; "
        "for email/inbox questions use `/email`. Do NOT use `/outlook` — it only activates email, not calendar."
    )

    if "confluence" in _all_active:
        system += (
            "\n\n## Confluence editing safety\n"
            "For any request to create, update, insert, replace, or patch Confluence content, first call "
            "get_confluence_edit_context. Pass the user's full URL unchanged so its #section fragment is "
            "preserved; otherwise pass the page ID/URL plus the named section and target text. If that tool "
            "returns needs_user_choice, STOP and ask the user the one focused question it identifies. Do not "
            "guess a section or row, scrape a large page through malformed patch requests, or use partial HTML "
            "such as '<tr' or '<td' as a patch anchor. When a row_local_id is returned, use it with a dry_run "
            "patch before offering the human-reviewed edit form."
        )

    # MCP guidance — appended when any MCP connection's tools are in scope.
    # MCP responses come from arbitrary third-party servers and can be very large
    # (Atlassian, Confluence, etc. routinely return hundreds of KB). Nudge the
    # model toward narrow queries and serial dispatch so it doesn't poison its
    # own context. Server-side limit injection (mcp/manager.py) and response
    # capping (context_utils.py) are the safety nets if this prompt fails.
    if any(s.startswith("mcp-") for s in _all_active):
        system += (
            "\n\n## MCP tool guidance\n"
            "MCP tool responses can be very large (hundreds of KB of JSON). Follow these rules:\n"
            "1. **Narrow your queries first.** Always pass `limit`/`maxResults`/`pageSize` "
            "if the tool accepts them — start with 5–10, expand only if needed. Use date "
            "ranges, project keys, space keys, and other filters whenever possible.\n"
            "2. **Serial, not parallel, for expensive calls.** When calling MCP tools that "
            "might return large data (search, list, get-all), call ONE at a time. Inspect "
            "the result before dispatching the next.\n"
            "3. **Pick one server per question.** If multiple MCP servers cover the same "
            "domain (e.g. two Atlassian connections), pick the one most likely to have the "
            "answer based on the user's intent — do NOT call both in parallel.\n"
            "4. **Lookup-then-fetch.** For \"find X and read its body\" patterns, first run "
            "a lightweight search to get IDs/keys, then fetch only the specific items you "
            "need rather than asking for full bodies in the search response.\n"
            "5. **If a response was truncated** (marked `_truncation_note`), re-run with a "
            "narrower query — do NOT ask the user to re-paste anything."
        )

    # Disambiguation — general rule for overlapping tools/services.
    # Users bring their own MCP servers, so multiple tools can cover the same
    # domain (Outlook + Gmail for email, two Jira instances, several browsers,
    # etc.). Without guidance the model silently picks one — usually the built-in
    # — which surprises the user. Tell it to honor explicit signals and ASK when
    # genuinely ambiguous, rather than guessing.
    system += (
        "\n\n## Choosing between overlapping tools\n"
        "Multiple tools or connected services may cover the same task (e.g. two "
        "email providers, two issue trackers, several browsers). When more than "
        "one could satisfy the request:\n"
        "1. **Honor explicit signals.** If the user names a service or provider "
        "(e.g. \"gmail\", \"outlook\", a specific connection name), use that one "
        "— even if its capability lives in an MCP tool rather than a built-in skill.\n"
        "2. **Honor the active skill/pill.** If exactly one matching skill is "
        "active for this turn, prefer its tools.\n"
        "3. **When genuinely ambiguous, ASK.** If the request is generic (e.g. "
        "\"check my inbox\") and two or more connected services could handle it, "
        "ask the user which one in one short sentence — list the options — instead "
        "of guessing. Do NOT default to the built-in just because it was there first.\n"
        "4. **Don't call all of them.** Never fan out to every matching tool to "
        "cover your bases — pick one, or ask."
    )

    # Append wizard/scoped suffix (e.g. extra rules injected by setup wizard)
    if getattr(req, "system_prompt_suffix", None):
        system = system + "\n\n---\n\n" + req.system_prompt_suffix
    if req.editing_schedule:
        system = system + "\n\n" + await schedule_edit.chat_context(req.editing_schedule)

    context_id = getattr(req, "context_id", None) or "default"
    # Bind context_id into execute_tool so handlers that opt-in by accepting
    # a _context_id kwarg (e.g. get_tab_pins) know the current tab without
    # the LLM having to pass it explicitly.
    async def execute_tool(tool_name: str, tool_inputs: dict):
        """Bind selected main-composer people to outbound mention-capable tools.

        This is a delivery-boundary contract: a typed @ chip is carried as an
        immutable provider ID, not left as plain text for the model to guess.
        """
        inputs = dict(tool_inputs or {})
        if tool_name == "slack_send_message":
            mentions = [
                {"user_id": p.get("user_id", ""), "name": p.get("name", "")}
                for p in (req.active_people or [])
                if p.get("service") == "slack" and p.get("user_id")
            ]
            if mentions:
                # A selected chip is the authority. Do not allow a model-supplied
                # mention list to nominate a different Slack identity.
                inputs["mentions"] = mentions
        elif tool_name in {"teams_open_compose", "send_teams_message"}:
            mentions = [
                {
                    "id": idx,
                    "mentionText": p.get("name", ""),
                    "mentioned": {
                        "user": {
                            "id": p.get("user_id", ""),
                            "displayName": p.get("name", ""),
                            "userIdentityType": "aadUser",
                        }
                    },
                }
                for idx, p in enumerate(req.active_people or [])
                if p.get("service") == "teams" and p.get("user_id")
            ]
            if mentions:
                # Same immutable-binding rule for AAD identities.
                inputs["mentions"] = mentions
        return await _execute_tool_raw(
            tool_name, inputs, context_id=context_id, task_id=task_id
        )

    # Shared mutable flag so stream()'s finally and _run_and_buffer's exception
    # handler can coordinate: if stream() already yielded [DONE], _run_and_buffer
    # must not append a second one. Use a list so both closures share the same ref.
    _done_emitted_flag: list[bool] = [False]

    async def stream():
        import json as _json
        from agent_loop import _single_agent_loop, run_three_agent_loop
        from task_queue import log_usage
        from skill_router import match_intent, execute_direct
        from tool_pipeline import select_tools_with_budget
        model = req.model or get_active_model()
        provider = get_provider(model)
        print(f"[chat] req.model={req.model!r} resolved={model!r} provider={type(provider).__name__} history_turns={len(req.history)}", flush=True)
        cfg = _load_config()
        _msg_text_raw = req.message if isinstance(req.message, str) else ""
        # Seed store from browser history on first message (backward compat)
        if req.history and not shared.conversation_store.has(context_id):
            # Restored, forked or added context holds replies; a new chat holds only what the user typed.
            if any(entry.get("role") != "user" for entry in req.history):
                auto_approve.note_private_read(context_id)
            await shared.conversation_store.seed(context_id, req.history)
        history_window = await shared.conversation_store.get_window(context_id, model)
        _turn_user_msg = {"role": "user", "content": _with_image_path_note(req.message, req.image_paths, req.image_names)}
        msgs = history_window + [_turn_user_msg]
        token_budget = int(cfg.get("token_budget_per_task", 0) or 0)
        use_three_agent = cfg.get("three_agent_mode", False)
        _in_tok, _out_tok = 0, 0

        # Tool limits are provider capabilities, not an arbitrary list slice.
        # Always-on and explicit selections are required; current inferred,
        # pin, and dependency tools are added in that order until the budget.
        # Oversized MCP connections are already projected to a capability group
        # inside _filter_tools, so requiring the raw connector here is safe —
        # it contributes the group's tool count, not the full inventory.
        _required_skill_ids = set(_explicit_skill_ids) & set(_all_active)
        if any(sid.startswith("mcp-") for sid in _explicit_skill_ids):
            _required_skill_ids.update(
                sid for sid in _all_active if sid.startswith("mcp-") and sid.endswith(("-read", "-write"))
            )
        for _sid in expand_google_umbrella(
            [req.active_skill] if req.active_skill else [], _msg_text, shared.SKILL_TOOLS_MAP
        ):
            if _sid in shared.SKILL_TOOLS_MAP:
                _required_skill_ids.add(_sid)
        if _image_analysis_requested and "fetch_image" in _all_active:
            _required_skill_ids.add("fetch_image")
        _required_names = _required_tool_names(_required_skill_ids)
        # When the message contains a Jira issue key or Atlassian URL, always
        # protect core Jira tools from budget cuts — they are the primary tools
        # for any Jira operation regardless of how the skill was activated.
        if "jira" in _all_active and (_JIRA_ISSUE_KEY_RE.search(_msg_text) or _ATLASSIAN_URL_RE.search(_msg_text)):
            _required_names.add("jira_get_issue")
            # Also protect write tools when write intent is present
            if any(w in _msg_text.lower() for w in _WRITE_INTENT_WORDS):
                _required_names.update({
                    "jira_add_comment", "jira_update_issue", "jira_add_watcher",
                    "jira_transition", "jira_link_issues", "jira_open_create_form",
                })
        _optional_groups = [
            set(shared.SKILL_TOOLS_MAP.get(_sid, set()))
            for _sid in (_inferred + _pin_skills + _deps_added)
            if _sid not in _required_skill_ids
        ]
        _selected_active_tools = active_tools
        _selection = select_tools_with_budget(
            active_tools,
            max_tools=int(getattr(provider, "max_tools", 128)),
            required_names=_required_names,
            priority_groups=_optional_groups,
        )
        if not _selection.required_overflow:
            _selected_active_tools = _selection.tools
            if _selection.omitted_names:
                yield f"data: {_json.dumps({'status': f'⚠️ {len(_selection.omitted_names)} lower-priority tools omitted to fit the model limit.'})}\n\n"
        else:
            _max = int(getattr(provider, "max_tools", 128))
            _required_count = len(_required_names)
            _active_count = len(active_tools)
            _overflow_msg = _tool_budget_overflow_message(_required_count, _max, _active_count)
            yield f"data: {_json.dumps({'status': _overflow_msg})}\n\n"
            yield f"data: {_json.dumps({'text': _overflow_msg})}\n\n"
            shared.chat_task_store.mark_error(task_id)
            yield "data: [DONE]\n\n"
            return

        # ── HITL course-correction: if browser is paused, forward message as guidance ──
        from browser_agent import is_browser_active, is_browser_paused, send_hitl_guidance
        if is_browser_active() and is_browser_paused() and _msg_text_raw.strip():
            accepted = send_hitl_guidance(_msg_text_raw)
            if accepted:
                yield f"data: {_json.dumps({'status': 'Sending correction to browser agent...'})}\n\n"
                yield f"data: {_json.dumps({'text': f'Got it — adjusting the search: *{_msg_text_raw}*'})}\n\n"
                yield "data: [DONE]\n\n"
                return

        # ── Skill Router: try direct dispatch first ──────────────
        # The direct router is a token-saving shortcut for UNAMBIGUOUS built-in
        # intents only. If a non-builtin skill (MCP connection / installed skill)
        # is active or was inferred for this turn, skip it — those can overlap a
        # built-in (e.g. Gmail MCP vs Outlook's read_email) and only the LLM,
        # which sees all tools + the disambiguation rule, can route correctly.
        _nonbuiltin_in_play = any(
            s not in shared._BUILTIN_SKILL_IDS
            for s in (_all_active or [])
            if s and s != "gator"
        )
        intent = None if _nonbuiltin_in_play else match_intent(_msg_text_raw)
        if intent:
            is_browser = intent.get("tool", "").startswith("browser")
            yield f"data: {_json.dumps({'status': '⚡ ' + intent['tool'] + '...'})}\n\n"

            if is_browser:
                # Browser tasks: run in background, browser pane streams screenshots via /api/browser/stream
                import asyncio as _aio
                from browser_agent import get_step_updates
                _browser_task = _aio.ensure_future(
                    execute_direct(intent, execute_tool, user_message=_msg_text_raw)
                )
                yield f"data: {_json.dumps({'browser_hitl': 'active'})}\n\n"
                # Wait for completion, but don't leave the chat status line frozen on
                # "⚡ browser_task..." for the whole multi-minute run — poll the same
                # step feed /api/browser/stream already reads (get_step_updates is a
                # non-destructive cursor read, so this is just a second independent
                # reader, not a competing consumer) and forward each step's status
                # into the chat SSE stream too.
                _step_cursor = 0
                while not _browser_task.done():
                    try:
                        await _aio.wait_for(_aio.shield(_browser_task), timeout=1.5)
                    except _aio.TimeoutError:
                        pass  # Keep waiting — browser pane handles live screenshots
                    updates, _step_cursor = get_step_updates(_step_cursor)
                    for u in updates:
                        if u.get("status"):
                            yield f"data: {_json.dumps({'status': u['status']})}\n\n"
                # Drain any steps emitted in the window between the last poll and
                # the task actually finishing.
                updates, _step_cursor = get_step_updates(_step_cursor)
                for u in updates:
                    if u.get("status"):
                        yield f"data: {_json.dumps({'status': u['status']})}\n\n"
                direct = _browser_task.result()
                yield f"data: {_json.dumps({'browser_hitl': 'done'})}\n\n"
            else:
                # Non-browser direct intents: run normally (fast, no streaming needed)
                direct = await execute_direct(intent, execute_tool, user_message=_msg_text_raw)

            if direct.get("ok"):
                # ONE LLM call with pre-fetched data, NO tools
                import data_sources
                auto_approve.note_tool_result(context_id, intent["tool"])
                data_summary = _json.dumps(data_sources.mark_direct_data(intent["tool"], direct["data"]), default=str)
                if len(data_summary) > 8000:
                    data_summary = data_summary[:8000] + "\n... (truncated)"
                routed_system = system + "\n\nYou have the data below. Summarize it directly for the user. Do NOT call any tools — the data is already fetched."
                routed_msgs = [{"role": "user", "content": f"{_msg_text_raw}\n\n[Data from {intent['tool']}]:\n{data_summary}"}]
                print(f"[skill-router] DIRECT PATH: {intent['tool']} -> 1 LLM call, 0 tools", flush=True)
                loop = _single_agent_loop(
                    provider=provider, model=model, system=routed_system,
                    msgs=routed_msgs, normalized_tools=[],
                    execute_tool=execute_tool, COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS,
                    TOOL_STATUS=shared.TOOL_STATUS, _tool_toast=_tool_toast,
                    _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
                    context_id=context_id, task_id=task_id,
                )
                async for chunk in loop:
                    if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
                        try:
                            _m = _json.loads(chunk[6:])
                            if "usage" in _m:
                                _in_tok = _m["usage"].get("input_tokens", 0)
                                _out_tok = _m["usage"].get("output_tokens", 0)
                        except Exception:
                            pass
                    yield chunk
                if _in_tok or _out_tok:
                    try:
                        await log_usage("chat-direct", _msg_text_raw[:100], _in_tok, _out_tok)
                    except Exception:
                        pass
                return

        # ── Standard path: LLM picks tools ───────────────────────
        # Tell the client which skills were auto-selected server-side (pins,
        # classifier, keyword inference, declared deps — minus the provenance
        # cap, minus gator, minus anything the user explicitly added). These
        # never become chips in the skill bar, so the UI surfaces them inline.
        _auto_selected = [s for s in _all_active if s not in _explicit_skill_ids and s != 'gator']
        if _auto_selected:
            _auto_payload = [{"id": s, "label": _SKILL_LABELS.get(s, s)} for s in sorted(_auto_selected)]
            yield f"data: {_json.dumps({'skills_auto': _auto_payload})}\n\n"

        def _build_loop(tools_list, sys_text, message_list, required_names, swarm_depth: int = 0):
            if use_three_agent:
                return run_three_agent_loop(
                    provider=provider, model=model, system=sys_text, msgs=message_list,
                    normalized_tools=tools_list, execute_tool=execute_tool,
                    COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS, TOOL_STATUS=shared.TOOL_STATUS,
                    _tool_toast=_tool_toast, _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
                    token_budget=token_budget,
                    context_id=context_id,
                    task_id=task_id,
                    active_skills=_all_active,
                    required_tool_names=required_names,
                    swarm_depth=swarm_depth,
                    turn_user_msg=_turn_user_msg,
                )
            return _single_agent_loop(
                provider=provider, model=model, system=sys_text, msgs=message_list,
                normalized_tools=tools_list, execute_tool=execute_tool,
                COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS, TOOL_STATUS=shared.TOOL_STATUS,
                _tool_toast=_tool_toast, _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
                context_id=context_id,
                task_id=task_id,
                active_skills=_all_active,
                required_tool_names=required_names,
                turn_user_msg=_turn_user_msg,
            )

        _turn_system = system + resume_note(history_window)
        _current_loop = _build_loop(_selected_active_tools, _turn_system, msgs, _required_names)
        _loop_tools = _selected_active_tools
        _loop_required = _required_names
        _current_system = _turn_system
        _current_msgs = msgs
        _assistant_text_parts: list[str] = []
        _retry_count = 0
        # Once a skill is activated mid-turn, its tools stay required for every
        # later retry. A chained activation must not evict an earlier skill
        # merely because a newer one was requested under a tight tool budget.
        _auto_activated_skill_ids: set[str] = set()
        # Allow several passes so a skill that pulls in deps which themselves
        # name further skills can fully chain (#70).
        _MAX_AUTO_ACTIVATE_RETRIES = 3
        _stream_emitted_done = False  # track whether agent loop already sent [DONE]

        try:
            while True:
                _turn_text_parts: list[str] = []
                _after_last_tool_parts: list[str] = []
                _done_chunk = None
                _held_stall = None
                async for chunk in _current_loop:
                    # Capture usage for logging
                    if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
                        try:
                            _m = _json.loads(chunk[6:])
                            if "usage" in _m:
                                _in_tok = _m["usage"].get("input_tokens", 0)
                                _out_tok = _m["usage"].get("output_tokens", 0)
                            elif "token" in _m:
                                _turn_text_parts.append(_m["token"])
                                _after_last_tool_parts.append(_m["token"])
                                _assistant_text_parts.append(_m["token"])
                            elif "tool_result" in _m:
                                _after_last_tool_parts.clear()
                        except Exception:
                            pass
                    if chunk.startswith("data: [DONE]"):
                        _done_chunk = chunk
                        break
                    if chunk.startswith('data: {"stalled"'):
                        _held_stall = chunk
                        continue
                    yield chunk

                # Detect "please activate /skillname" mentions in the just-completed
                # turn and auto-retry. A turn can name several skills at once (#70),
                # so collect ALL of them, not just the first match.
                _new_skills: list[str] = []
                if _retry_count < _MAX_AUTO_ACTIVATE_RETRIES and not use_three_agent:
                    _turn_text = "".join(_turn_text_parts)
                    _new_skills = [
                        s for s in expand_google_umbrella(
                            _detect_requested_skills(_turn_text, _all_active), _msg_text, shared.SKILL_TOOLS_MAP
                        )
                        if s not in _all_active
                    ]

                if not _new_skills and _retry_count < _MAX_AUTO_ACTIVATE_RETRIES and not use_three_agent:
                    _already = _already_active_skill_requests("".join(_after_last_tool_parts), _all_active)
                    if _already:
                        _note = _already_active_note(_already, {t["name"] for t in _loop_tools})
                        print(f"[skill-already-active] model asked for {_already}; telling it so and retrying", flush=True)
                        _current_msgs = _with_follow_up(
                            _current_msgs, "".join(_turn_text_parts).strip(), _note)
                        _current_loop = _build_loop(_loop_tools, _current_system, _current_msgs, _loop_required)
                        _retry_count += 1
                        continue

                if not _new_skills:
                    if _held_stall:
                        yield _held_stall
                    if _done_chunk:
                        _stream_emitted_done = True
                        _done_emitted_flag[0] = True
                        yield _done_chunk
                    break

                # Auto-activate ALL requested skills and re-run the loop with expanded tools
                _all_active.extend(_new_skills)
                _auto_activated_skill_ids.update(_new_skills)
                _new_tools = _filter_tools(_active_skill_no_gator, req.has_images, _all_active,
                                           unapproved_deps=_ungranted_gated_deps(req), message=_msg_text)
                _mid_required = _required_tool_names(
                    _required_skill_ids, _auto_activated_skill_ids
                )
                _mid_selection = select_tools_with_budget(
                    _new_tools,
                    max_tools=int(getattr(provider, "max_tools", 128)),
                    required_names=_mid_required,
                    priority_groups=[set(shared.SKILL_TOOLS_MAP.get(s, set())) for s in _new_skills],
                )
                if _mid_selection.required_overflow:
                    _mid_msg = _tool_budget_overflow_message(
                        len(_mid_required), int(getattr(provider, "max_tools", 128)), len(_new_tools)
                    )
                    yield f"data: {_json.dumps({'status': _mid_msg})}\n\n"
                    yield f"data: {_json.dumps({'text': _mid_msg})}\n\n"
                    _stream_emitted_done = True
                    _done_emitted_flag[0] = True
                    yield "data: [DONE]\n\n"
                    return
                _new_tools = _mid_selection.tools
                # MCP skills have tools but no SKILL.md prompt — skip those that
                # aren't in SKILL_PROMPTS; their tools alone are enough for the
                # model to use. Route through _append_skill_prompt so a plugin
                # skill auto-activated mid-stream still gets the Gator preamble.
                # Seed the flag from whether _current_system already carries the
                # preamble (injected earlier this request) to avoid duplicating it.
                _new_system = _current_system
                _mid_preamble_done = _GATOR_PLUGIN_SKILL_PREAMBLE in _current_system
                for s in _new_skills:
                    if s in shared.SKILL_PROMPTS:
                        _new_system, _mid_preamble_done = _append_skill_prompt(
                            _new_system, s, _mid_preamble_done)
                try:
                    from config import load_config as _load_cfg
                    from google_accounts import configured_accounts
                    _new_system = _append_google_account_context(
                        _new_system, _new_skills, configured_accounts(_load_cfg())
                    )
                except Exception:
                    pass
                _labels = ", ".join(f"/{s}" for s in _new_skills)
                _prior_turn = "".join(_turn_text_parts).strip()
                _activation_only = not _prior_turn or _prior_turn.lower() in {
                    f"/{s}" for s in _new_skills
                } | {f"use {s}" for s in _new_skills} | {f"activate {s}" for s in _new_skills}
                _system_follow_up = (
                    f"[System: Skill(s) {_labels} have just been auto-activated and their tools are now available. "
                    + (
                        "The user just activated the skill with no specific task — greet them briefly and ask what they'd like to do."
                        if _activation_only else
                        "Continue the user's original request using these new tools — do NOT ask them to activate anything."
                    )
                )
                _new_msgs = _with_follow_up(_current_msgs, _prior_turn or "[continuing]", _system_follow_up)
                for _s in _new_skills:
                    shared.notify_all({"type": "skill_auto_activated", "skill_id": _s})
                yield f"data: {_json.dumps({'status': f'⚡ Activating {_labels}...'})}\n\n"
                print(f"[skill-auto-activate] {_labels} added mid-stream, retrying with {len(_new_tools)} tools", flush=True)
                _current_loop = _build_loop(_new_tools, _new_system, _new_msgs, _mid_required)
                _loop_tools = _new_tools
                _loop_required = _mid_required
                _current_system = _new_system
                _current_msgs = _new_msgs
                _retry_count += 1

        finally:
            # Guaranteed [DONE]: if the agent loop exited without emitting [DONE]
            # (e.g. generator break without _done_chunk), emit it now so the UI
            # always unblocks the prompt bar.
            # Guard with try/except GeneratorExit: yielding inside a finally during
            # GeneratorExit (client disconnect / cancel) raises RuntimeError in async
            # generators. On cancellation, _run_and_buffer's exception handler appends
            # [DONE] itself, so the client is still unblocked.
            if not _stream_emitted_done:
                try:
                    yield "data: [DONE]\n\n"
                    _done_emitted_flag[0] = True
                except GeneratorExit:
                    pass

            # Persist new turns to conversation store even on error/cancel —
            # without this, tool results that ran before the error are lost and
            # "Continue" repeats everything from scratch. _current_msgs holds
            # the full message list including assistant turns and tool results
            # that the agent loop appended before failing.
            try:
                _final_msgs = _current_msgs
                new_turns = _final_msgs[index_of_message(_final_msgs, _turn_user_msg, len(history_window)):]
                if new_turns:
                    await shared.conversation_store.append(context_id, new_turns)
            except Exception:
                pass  # best-effort — don't block the error path

        # Post-turn: update task state with active skills + detect new pending state.
        # Always decay pending on stream completion — prevents frozen "Continue where
        # you left off" bar after errors or circuit-breaker aborts on on-prem models.
        _all_active_skills = list(set(_explicit_skill_ids) | set(_inferred))
        if _all_active_skills:
            _turn_index = len(msgs)
            _assistant_text = "".join(_assistant_text_parts)
            _new_pending = _detect_pending(_assistant_text, _turn_index) if _assistant_text else None
            # Compute confidence: explicit > inferred, more skills = lower per-skill confidence
            _confidence = 0.90 if _explicit_skill_ids else (0.80 if _inferred else 0.0)
            shared.task_state_store.update(
                context_id,
                active_skills=_all_active_skills,
                pending=_new_pending,
                confidence=_confidence,
            )
            print(f"[classifier] state updated: skills={_all_active_skills} pending={_new_pending} conf={_confidence}", flush=True)
        else:
            shared.task_state_store.decay(context_id)

        # Log usage after stream completes
        if _in_tok or _out_tok:
            _prompt = req.message if isinstance(req.message, str) else ""
            try:
                await log_usage("chat", _prompt[:100], _in_tok, _out_tok)
            except Exception:
                pass

    # One live turn per conversation. The check and the registration below have no await
    # between them, so two requests cannot both pass (a queued send re-checks after taking its message). A stopped turn may still be unwinding
    # (and holding the turn lock): give it a moment instead of refusing a quick resend.
    def _turn_busy(live_id):
        return JSONResponse(
            {
                "error": "turn_in_progress",
                "detail": "A reply is still running in this conversation. Stop it or wait for it to finish.",
                "task_id": live_id,
            },
            status_code=409,
        )

    _live = shared.chat_task_store.active_task_for(context_id)
    if _live and shared.chat_task_store.is_cancelled(_live):
        await shared.chat_task_store.wait_for_task_end(_live, _STOP_UNWIND_GRACE_S)
        _live = shared.chat_task_store.active_task_for(context_id)
    if _live:
        return _turn_busy(_live)
    if req.queued_id:
        from chat_queue import QueueError, get_queue
        try:
            taken = await asyncio.to_thread(get_queue().take, context_id, req.queued_id)
        except QueueError as exc:
            return JSONResponse({"error": exc.code, "detail": exc.message}, status_code=exc.status)
        if not taken:
            return JSONResponse(
                {"error": "queue_item_gone", "detail": "That queued message was already sent or removed."},
                status_code=409,
            )
        # The take awaited, so a typed send or another window may have registered a turn in the meantime.
        # Put the message back where it was and refuse; nothing else may start a second live turn.
        _live = shared.chat_task_store.active_task_for(context_id)
        if _live:
            try:
                await asyncio.to_thread(get_queue().restore, context_id, taken)
            except QueueError:
                _log.warning("[chat] queued message %s could not be put back", req.queued_id)
                return JSONResponse(
                    {"error": "queue_restore_failed",
                     "detail": "Your queued message could not be queued back. Please send it again."},
                    status_code=503,
                )
            return _turn_busy(_live)
    task_id = str(_uuid.uuid4())
    shared.chat_task_store.create_task(task_id, context_id)

    async def _run_and_buffer():
        # Serialize per context_id: two concurrent requests on the same context
        # (e.g. two browser tabs sharing localStorage's active-tab id) must not
        # interleave their tool_use/tool_result turns into the shared history.
        try:
            subscriber_ready = await shared.chat_task_store.wait_for_subscriber(
                task_id, _STREAM_SUBSCRIBER_READY_TIMEOUT_S
            )
            if not subscriber_ready:
                _log.warning(
                    "[chat] task %s started without an SSE subscriber after %.1fs; using replay fallback",
                    task_id,
                    _STREAM_SUBSCRIBER_READY_TIMEOUT_S,
                )
            async with shared.conversation_store.lock_for(context_id):
                  # Drive the generator explicitly (instead of `async for chunk
                  # in stream()`) so WE control its teardown. If this task gets
                  # cancelled (see chat_task_store.cancel()) while suspended at
                  # an await inside stream(), the `async for` form would leave
                  # the abandoned async generator to be closed later by
                  # asyncio's async-generator GC finalizer hook — as a brand
                  # new, un-awaited task. That's precisely what produced
                  # "RuntimeError: async generator ignored GeneratorExit" +
                  # "Task exception was never retrieved" in the field: the
                  # finalizer's fire-and-forget aclose() hit stream()'s own
                  # finally block (which yields a final [DONE] chunk), yielding
                  # in response to GeneratorExit is illegal, and nothing was
                  # around to retrieve the resulting RuntimeError. By closing
                  # the generator ourselves, in our own finally below, that
                  # teardown happens synchronously in a place we control and
                  # can safely swallow.
                  #
                  # Two-tier idle timeout: 180s for the first token (large
                  # models can have high first-token latency on big prompts),
                  # then 60s between subsequent chunks (mid-stream silence =
                  # stuck). The timer starts at the first-tier value and is
                  # reset to the second-tier value on every chunk received.
                  _idle_task: _asyncio.Task | None = None
                  _idle_triggered = False
                  _idle_wake = _asyncio.Event()  # set when a tool starts/ends so the watchdog re-evaluates at once
                  _idle_timeout_s = _FIRST_TOKEN_TIMEOUT_S
                  _idle_phase = "first token"  # tracked independently of timeout value to avoid Bug 4
                  _visible_text_emitted = False
                  _tool_activity_emitted = False
                  async def _idle_watchdog():
                      nonlocal _idle_timeout_s, _idle_phase, _idle_triggered
                      from agent_loop import is_awaiting_human, is_tool_in_flight, tool_in_flight_max_seconds
                      # Count only silence while the turn is genuinely idle. Waiting on
                      # the user's allow/deny, or on a tool that is still running, is not
                      # the model going silent — pause the clock and give a fresh budget
                      # once it resolves (and never let a tool suspend it forever: the
                      # tool is bounded by its own timeout, e.g. browser_timeout).
                      _tool_wait = 0.0
                      while True:
                          _idle_wake.clear()
                          if is_tool_in_flight(context_id):
                              _idle_phase = "tool"
                              _tool_wait += _TOOL_CAP_POLL
                              _cap = tool_in_flight_max_seconds(context_id) or _TOOL_IN_FLIGHT_MAX_S
                              if _tool_wait >= _cap:
                                  _idle_triggered = True
                                  return
                              try:
                                  await _asyncio.wait_for(_idle_wake.wait(), timeout=_TOOL_CAP_POLL)
                                  _tool_wait = 0.0
                              except _asyncio.TimeoutError:
                                  pass
                              continue
                          _tool_wait = 0.0
                          if is_awaiting_human(context_id):
                              await _idle_wake.wait()
                              continue
                          try:
                              await _asyncio.wait_for(_idle_wake.wait(), timeout=_idle_timeout_s)
                              continue  # a tool/confirm resolved — restart the budget
                          except _asyncio.TimeoutError:
                              _idle_triggered = True
                              return
                  _got_real_llm_output = False  # any LLM-originated chunk (token/thinking/tool_call)
                  def _reset_idle_timer(is_first_token: bool = False):
                      nonlocal _idle_task, _idle_timeout_s, _idle_phase, _idle_triggered
                      if _idle_task is not None and not _idle_task.done():
                          _idle_task.cancel()
                      _idle_triggered = False  # a real chunk beat the fired watchdog — never break on a stale flag
                      if is_first_token:
                          _idle_timeout_s = _FIRST_TOKEN_TIMEOUT_S
                          _idle_phase = "first token"
                      else:
                          _idle_timeout_s = _INTER_CHUNK_TIMEOUT_S
                          _idle_phase = "mid-stream"
                      _idle_task = _asyncio.create_task(_idle_watchdog())
                  _reset_idle_timer(is_first_token=True)
                  # Let a tool starting/finishing wake the watchdog immediately so it can
                  # pause during the tool and restart its budget the moment the tool ends.
                  from agent_loop import register_tool_in_flight_wake
                  register_tool_in_flight_wake(context_id, _idle_wake.set)
                  _stream_gen = stream()
                  # Pull chunks from the generator in a dedicated producer task and
                  # hand them over a queue. The consumer waits on the queue with a
                  # timeout, so a stalled turn can be interrupted WITHOUT cancelling
                  # the generator mid-step (cancelling __anext__ would unwind the
                  # agent loop's try/finally and end the turn).
                  _chunk_q: _asyncio.Queue = _asyncio.Queue()
                  _PROD_END = object()  # producer finished the generator cleanly
                  _PROD_ERR = object()  # producer raised; real exception in _prod_err[0]
                  _prod_err: list = []
                  async def _pump():
                      try:
                          async for _c in _stream_gen:
                              await _chunk_q.put(_c)
                      except _asyncio.CancelledError:
                          raise
                      except BaseException as _pe:  # noqa: BLE001 — surface on the consumer side
                          _prod_err.append(_pe)
                          await _chunk_q.put(_PROD_ERR)
                          return
                      await _chunk_q.put(_PROD_END)
                  _pump_task = None
                  try:
                    _pump_task = _asyncio.create_task(_pump())
                    try:
                        while True:
                            # Check if the idle watchdog fired — if so, the
                            # LLM stream is stuck (no chunks for 120s). Emit a
                            # stalled event (not plain text) so the frontend
                            # surfaces a "Continue" affordance rather than a
                            # generic banner. Include the last known tool error
                            # as context when available (e.g. missing_required_params).
                            if _idle_triggered:
                                _which = _idle_phase
                                if _which == "tool":
                                    # The tool itself overran its own timeout: name it,
                                    # so this is never confused with a silent model.
                                    from agent_loop import tool_in_flight_name
                                    _tname = tool_in_flight_name(context_id) or "the tool"
                                    _msg = (f"Gator stopped waiting on {_tname} — it didn't return within its time limit. "
                                            "Click Continue to pick up where it left off.")
                                elif _which == "first token":
                                    _msg = ("Gator stopped — the model didn't start responding in time. "
                                            "Click Continue to pick up where it left off.")
                                else:
                                    # Mid-stream silence: the model stopped emitting. Do NOT
                                    # quote a prior tool error here — a tool that hung is its
                                    # own phase ("tool") above; silence after a tool returned is
                                    # the model, not the tool.
                                    _msg = ("Gator stopped — the model went quiet mid-response. "
                                            "Click Continue to pick up where it left off.")
                                shared.chat_task_store.mark_error(task_id)
                                shared.chat_task_store.append_chunk(task_id, f"data: {json.dumps({'stalled': True, 'message': _msg})}\n\n")
                                # Deliver [DONE] here rather than relying on the finally:
                                # when the turn is stalled the generator is stuck inside
                                # the tool, so the finally's aclose() sets the
                                # done-emitted flag from inside stream()'s own finally
                                # while its yield[DONE] lands nowhere (the pump is already
                                # cancelled) — the client would then never get [DONE] and
                                # the prompt bar stays blocked. Appending it explicitly,
                                # and marking the flag, guarantees exactly one [DONE].
                                if not _done_emitted_flag[0]:
                                    shared.chat_task_store.append_chunk(task_id, "data: [DONE]\n\n")
                                    _done_emitted_flag[0] = True
                                break
                            # Poll for the next chunk on a short interval: the idle
                            # watchdog is the SOLE timeout authority. This wait only
                            # exists to notice _idle_triggered within a poll interval.
                            # It must NOT reset the idle timer — doing so would restart
                            # the watchdog's budget on every poll, so a genuinely stuck
                            # tool/model would never be declared stalled. An empty-queue
                            # poll that we loop on consumes no chunk, so none is lost.
                            try:
                                chunk = await _asyncio.wait_for(_chunk_q.get(), timeout=_WATCHDOG_POLL_S)
                            except _asyncio.TimeoutError:
                                continue
                            if chunk is _PROD_END:
                                break
                            if chunk is _PROD_ERR:
                                _pe = _prod_err[0] if _prod_err else RuntimeError("stream producer failed")
                                if isinstance(_pe, (StopAsyncIteration, GeneratorExit)):
                                    break
                                raise _pe
                            if shared.chat_task_store.is_cancelled(task_id):
                                break
                            # Reset the idle timer on every chunk — the task
                            # is making progress. BUT only step down from the
                            # first-token budget (180s) to the inter-chunk
                            # budget (60s) when the chunk is actual LLM output
                            # (token / thinking / tool_call). Bookkeeping chunks
                            # (skills_auto, status, phase, usage, pane, draft)
                            # are emitted before the LLM produces anything; if
                            # they cut the budget to 60s, a legitimately slow
                            # first token (GLM-5.2-FP8 can take >120s on a large
                            # prompt) trips a false "mid-stream" timeout and
                            # cancels the turn. Keep the 180s first-token budget
                            # until real LLM output arrives.
                            _is_llm_chunk = (
                                chunk.startswith("data: ")
                                and ('"token"' in chunk or '"thinking"' in chunk
                                     or '"tool_call_start"' in chunk or '"tool_call_progress"' in chunk
                                     or '"tool_call_complete"' in chunk or '"tool_result"' in chunk)
                            )
                            if _is_llm_chunk:
                                _got_real_llm_output = True
                            if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
                                try:
                                    _stream_payload = json.loads(chunk[6:])
                                    if str(_stream_payload.get("token", "")).strip():
                                        _visible_text_emitted = True
                                    if any(
                                        key in _stream_payload
                                        for key in (
                                            "tool_call_start",
                                            "tool_call_progress",
                                            "tool_call_complete",
                                            "tool_result",
                                        )
                                    ):
                                        _tool_activity_emitted = True
                                except Exception:
                                    pass
                            # A tool_result chunk signals the END of a tool round:
                            # the next chunk will be the model's first token of a
                            # NEW LLM turn, which must re-process all accumulated
                            # tool output (potentially 20+ large files) before
                            # responding. That is another first-token wait on a
                            # large context — give it the full 180s budget, not
                            # the 60s inter-chunk budget. Without this, a
                            # multi-round tool flow on large context gets false
                            # "mid-stream" timeouts on every round after the first.
                            _is_tool_result = (
                                chunk.startswith("data: ")
                                and '"tool_result"' in chunk
                            )
                            if _is_tool_result:
                                _got_real_llm_output = False
                            _reset_idle_timer(is_first_token=not _got_real_llm_output)
                            if (
                                chunk.startswith("data: [DONE]")
                                and not _visible_text_emitted
                                and not _tool_activity_emitted
                                and not shared.chat_task_store.is_cancelled(task_id)
                            ):
                                _fallback = _silent_turn_fallback()
                                print(
                                    "[stream] empty completed turn "
                                    f"context={context_id} skills={_all_active}",
                                    flush=True,
                                )
                                shared.chat_task_store.append_chunk(
                                    task_id,
                                    f"data: {json.dumps({'text': _fallback, 'silent_fallback': True})}\n\n",
                                )
                            shared.chat_task_store.append_chunk(task_id, chunk)
                            # Backup delivery: forward pane/draft signals via notification
                            # stream so they arrive even if the chat SSE connection drops.
                            # Frontend dedup prevents double-processing.
                            if chunk.startswith("data: ") and ('"pane"' in chunk or '"draft"' in chunk):
                                try:
                                    _sig = json.loads(chunk[6:])
                                    if "pane" in _sig:
                                        shared.notify_all({"type": "pane_signal", "pane": _sig["pane"], "paneData": _sig.get("paneData", {})})
                                    elif "draft" in _sig:
                                        shared.notify_all({
                                            "type": "draft_signal",
                                            "context_id": context_id,
                                            "draft": _sig["draft"],
                                            "draftData": _sig.get("draftData", {}),
                                        })
                                except Exception:
                                    pass
                    except Exception as _exc:
                        # Note: asyncio.CancelledError is a BaseException, NOT an
                        # Exception, so a user cancel (chat_task_store.cancel())
                        # never lands here — it skips straight to `finally` below
                        # and then propagates out, ending this task as cancelled
                        # rather than errored. Only genuine turn failures do.
                        import traceback as _tb
                        import logging as _logging
                        _logging.getLogger(__name__).exception(
                            "[stream] unhandled error in background task: %s", _exc
                        )
                        print(f"[stream] unhandled error in background task: {_exc}", flush=True)
                        _tb.print_exc()
                        shared.chat_task_store.mark_error(task_id)
                        shared.chat_task_store.append_chunk(task_id, f"data: {json.dumps({'text': 'An unexpected error occurred. Please try again.'})}\n\n")
                        # Turn telemetry: log the unhandled error
                        try:
                            import turn_telemetry as _tt
                            await _tt.log_turn_end(
                                turn_id=_tt.new_turn_id(), context_id=context_id, task_id=task_id,
                                turn_index=0, agent="single", model="", provider="",
                                outcome="llm_error", stop_reason=None,
                                tool_calls=[], tool_error=None, llm_error=str(_exc)[:500],
                                input_tokens=0, output_tokens=0,
                                overflow_prunes=0, retry_count=0,
                                failover_used=False, bad_tool_streak=0, duration_ms=0,
                            )
                        except Exception:
                            pass
                        # stream()'s finally may have already yielded [DONE] before the
                        # exception propagated — only append a second one if it didn't,
                        # so the client never receives two [DONE] frames.
                        if not _done_emitted_flag[0]:
                            shared.chat_task_store.append_chunk(task_id, "data: [DONE]\n\n")
                  finally:
                    # Before mark_done, so a client that reacts to the end of the turn already sees the pause.
                    if shared.chat_task_store.had_error(task_id):
                        await _pause_queue(context_id, "error")
                    shared.chat_task_store.mark_done(task_id)
                    # Stop the chunk producer: on the happy path it has already put
                    # the end sentinel and exited; otherwise cancel it so it can't
                    # keep pulling the generator after the turn ended.
                    if _pump_task is not None and not _pump_task.done():
                        _pump_task.cancel()
                        # gather(return_exceptions=True) swallows the producer's own
                        # CancelledError but still lets a cancellation of THIS turn
                        # propagate (swallowing that would defeat the cancel).
                        await _asyncio.gather(_pump_task, return_exceptions=True)
                    # Emit in finally (not at the end of stream()) so a hung,
                    # errored, or cancelled request still notifies other tabs.
                    # Otherwise the cross-tab alert and the in-progress tab
                    # indicator would only clear on the happy path, leaving a
                    # stalled chat silently stuck.
                    shared.notify_all({"type": "chat_done", "context_id": context_id, "task_id": task_id})
                    # Close the generator ourselves (see comment above). On the
                    # happy path stream() is already exhausted and this is a
                    # cheap no-op; on cancel/error it drives stream()'s own
                    # finally (which may try to yield a final [DONE] chunk in
                    # response to GeneratorExit — invalid, and would otherwise
                    # surface as an unretrieved RuntimeError) right here, where
                    # we can swallow it deliberately instead of leaking it to
                    # asyncio's default (log-to-stderr) exception handler.
                    try:
                        await _stream_gen.aclose()
                    except (GeneratorExit, RuntimeError, _asyncio.CancelledError):
                        pass
                    # Cancel the idle watchdog if it's still running
                    if _idle_task is not None and not _idle_task.done():
                        _idle_task.cancel()
                    # If the idle watchdog triggered the break, log it as a
                    # cancelled turn.
                    if _idle_triggered:
                        _which = _idle_phase
                        try:
                            import turn_telemetry as _tt
                            await _tt.log_turn_end(
                                turn_id=_tt.new_turn_id(), context_id=context_id, task_id=task_id,
                                turn_index=0, agent="single", model="", provider="",
                                outcome="cancelled", stop_reason=None,
                                tool_calls=[], tool_error=None,
                                llm_error=f"Idle timeout ({_which}) — no output for {_idle_timeout_s}s",
                                input_tokens=0, output_tokens=0,
                                overflow_prunes=0, retry_count=0,
                                failover_used=False, bad_tool_streak=0,
                                duration_ms=_idle_timeout_s * 1000,
                            )
                        except Exception:
                            pass
                        if not _done_emitted_flag[0]:
                            shared.chat_task_store.append_chunk(task_id, "data: [DONE]\n\n")
        except Exception as _outer_exc:
            # Catch-all for errors outside the stream (lock acquisition, etc.)
            import logging as _logging
            _logging.getLogger(__name__).exception(
                "[run_and_buffer] unhandled error: %s", _outer_exc
            )
            shared.chat_task_store.mark_error(task_id)
            await _pause_queue(context_id, "error")
            shared.chat_task_store.append_chunk(task_id, f"data: {json.dumps({'text': 'An unexpected error occurred. Please try again.'})}\n\n")
            if not shared.chat_task_store.is_done(task_id):
                shared.chat_task_store.mark_done(task_id)
                shared.chat_task_store.append_chunk(task_id, "data: [DONE]\n\n")

    _bg_task = _asyncio.create_task(_run_and_buffer())
    shared.chat_task_store.track_task(task_id, _bg_task)  # prevent GC from cancelling the task; lets cancel() reach it
    return JSONResponse({"task_id": task_id})
