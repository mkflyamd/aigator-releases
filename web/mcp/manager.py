"""MCP Connection Manager — loads cached connections at startup, handles add/remove/health."""
from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import shared
from config import load_config as _load_config, save_config as _save_config, update_config as _update_config
from mcp.generic_client import GenericMCPClient, OAuthRequiredError
from mcp.stdio_client import StdioMCPClient, CommandNotFoundError, ConflictError, acquire_pooled, release_all_for, release_from_pool
from runs.supervisor import McpAbandoned, McpDispatchRefused, get_supervisor
from runs.turn import current_turn
import timeouts
from mcp.connection_fixer import suggest_fix, is_recoverable
from tool_pipeline import (
    ToolCompatibilityError,
    gateway_tool_alias,
    google_workspace_tool_groups,
    mcp_capability_groups,
    project_json_schema,
)

_log = logging.getLogger(__name__)

# Timeout for tools/list RPC on stdio servers that expose 120+ tools (e.g.
# workspace-mcp --tool-tier complete). The default 30s was designed for HTTP
# servers and quick-start stdio servers; this longer timeout allows
# first-run uvx fetch + schema generation to complete without tripping the
# per-RPC deadline.
_TOOLS_LIST_TIMEOUT_STDIO = 120.0

# ── Async stdio connect (Layer 1) ───────────────────────────────────────
# When the UI POSTs /api/config/mcp with a stdio transport, add_or_update
# returns immediately with a "connecting" status and spawns a background
# worker that does the actual spawn + initialize + tools/list. The worker
# completes within _TOOLS_LIST_TIMEOUT_STDIO seconds (per-RPC timeout on
# tools/list) or marks the connection as failed. This keeps the UI
# responsive and removes the need for a 120s AbortController on the frontend.

_CONNECT_STATUS_CONNECTING = "connecting"
_CONNECT_STATUS_FAILED = "failed"
_CONNECT_STATUS_HEALTHY = "healthy"
# A stdio server that was registered but cannot start yet because it still needs the user's approval (sandbox review,
# or the native host-consent dialog). It is persisted disabled, with the reason in connect_error, so saving the
# connection is not a failed save and the row offers the consent step instead of a red error.
_CONNECT_STATUS_APPROVAL = "needs_approval"

# Serialises add_or_update / remove so the load → modify → save → register
# section is atomic. One lock for the whole module — these are not hot paths.
_MUTATION_LOCK = threading.Lock()


def _load_connections() -> list[dict]:
    raw = _load_config().get("mcp_connections", [])
    conns: list[dict] = []
    for c in raw:
        if not isinstance(c, dict):
            _log.warning("[mcp] skipping malformed connection entry (not a dict): %r", c)
            continue
        # Migration: records saved before the transport field defaulted to HTTP.
        if "transport" not in c:
            c["transport"] = "http"
        conns.append(c)
    return conns


def _save_connections(connections: list[dict]) -> None:
    _update_config(lambda cfg: cfg.update({"mcp_connections": connections}))


def _slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "mcp"


BUNDLE_STDIO_BLOCKED_MSG = "Your administrator's policy blocks MCP servers that a marketplace bundle starts on this computer."


def _launch_policy_error(conn: dict) -> str:
    """Why the admin policy refuses to start this plugin's stdio server right now, or "".
    Read fresh on every call. The pin check uses the `launch_deps` stored on the record
    when the server was approved, so it holds for a cached connection after a policy change."""
    from sandbox.policy import load_policy

    policy = load_policy()
    if policy.block_bundle_stdio_mcp:
        return BUNDLE_STDIO_BLOCKED_MSG
    deps = conn.get("launch_deps")
    if policy.require_pinned_installs and deps:
        from marketplace.mcp_inference import PINNED_INSTALLS_MCP_MSG, unpinned_requirements

        if unpinned_requirements(deps.get("dependencies", []), deps.get("python", "")):
            return PINNED_INSTALLS_MCP_MSG
    return ""


def _carry_launch_fields(target: dict, source: dict) -> dict:
    for key in ("plugin_id", "launch_deps", "server_dir", "sandbox"):
        if source.get(key):
            target[key] = source[key]
    return target


_GENERATIONS: dict[str, int] = {}


def _bump_generation(connection_id: str) -> None:
    """Cancel every connect attempt started for this id. Call under _MUTATION_LOCK."""
    _GENERATIONS[connection_id] = _GENERATIONS.get(connection_id, 0) + 1


class _Fence:
    """Cancellation token for one connect attempt. A worker thread cannot be killed,
    so it checks this before each side effect and stops once the id was removed or
    its attempt timed out. Take it before the worker starts."""

    def __init__(self, connection_id: str) -> None:
        self.connection_id = connection_id
        self._generation = _GENERATIONS.get(connection_id, 0)

    def cancelled(self) -> bool:
        return _GENERATIONS.get(self.connection_id, 0) != self._generation


_CANCELLED_MSG = "connection attempt was cancelled"


def _consent_needed(conn: dict, starting: bool = False, probing: bool = False) -> str:
    """Why this stdio connection cannot start until the user approves it, or "" when it can start now.

    A server that can be contained needs the sandbox review (an unsigned approval). A server that cannot be contained
    needs the native host-consent dialog. A connection that was just built (no stored approval yet) always reports the reason
    it needs one. One whose approval or consent is current for the launch as handed in returns "".

    `starting` is the save path's connect: a server that still has to download its packages (prepared, no baseline
    yet) is not refused before its first preparation, because `ensure_prepared` does that within the same start and
    needs the approval that is already stored. The host start, by contrast, is a real start and needs its consent."""
    from mcp.containment import effective
    from marketplace import mcp_service

    if conn.get("transport") != "stdio":
        return ""
    if mcp_service.policy_error(conn):
        return ""  # a policy block is a different refusal; the start reports it
    if probing:
        # The add dialog's own probe of a new server: it runs inside the sandbox under the declaration the review
        # will show, and the record it produces is disabled until that review is stored. It is not a start.
        return ""
    # The edited connection carries the stored `sandbox` (approval, baseline, findings) but its own command and args, so
    # judging it as handed in is what makes a changed launch need a new review; the stored record would find its own
    # unchanged approval current.
    record = conn
    # A stored finding that the sandbox could not run the server makes it a host server for the row and for every start,
    # so both offer the same step instead of a review that fails again. A new server has no finding, so the save path
    # still stores a containable one disabled with the review offered.
    if not effective(record, mcp_service.server_dir_name(record)).contained:
        # `host_consent` is only ever stored from the native dialog's signed answer, so a current one is the user's
        # yes and the start may go ahead (the service re-checks it). Without it the consent step is the one click that
        # makes the server startable.
        if mcp_service.has_host_consent(record):
            return ""
        return "This server needs your approval to run on this computer."
    if mcp_service.approval_is_current(record):
        return ""
    if starting and _can_probe(record):
        # Length can only be learned by connecting. The save probe runs inside the sandbox and is finished as soon as
        # the tool list is back; it is handed the preview's own declaration, so it grants nothing beyond what the
        # review shows. The row still asks for the review, and every real start and tool call is refused until it is
        # stored.
        return ""
    # Once anything runs it is refused until the review is stored, whether or not the server was approved before: an
    # approval that stopped matching is re-shown and re-stored the same way a first one is.
    return "This server needs your approval before it can start."


def _probe_blocker(conn: dict) -> str:
    """Why the save-time connect may not probe this server, or "" when it may.

    A probe is a sandbox start of the declaration the review will show, so it needs a sandbox (a probe never runs on
    the host), a launch with nothing to prepare (preparation is a long install job, never inside a save), and a preview
    that resolves without problems (the folder can be fingerprinted and granted)."""
    if conn.get("launch_deps"):
        return "launch_deps"
    try:
        from marketplace import mcp_service
        from sandbox import sandbox_unavailable_reason

        if sandbox_unavailable_reason() is not None:
            return "no sandbox"
        pv = mcp_service.preview(conn)
        if not pv.get("contained", True):
            return "host server"
        if pv.get("problems"):
            return "preview problem"
    except Exception:
        return "preview failed"
    return ""


def _can_probe(conn: dict) -> bool:
    """True when the save-time connect may probe a server that has no stored approval yet."""
    return not _probe_blocker(conn)


def _stdio_cfg(conn: dict) -> dict:
    """The launch config for a stdio connection. The pool is keyed on it, so
    spawning and releasing must build it the same way. `cwd` is present only
    when the connection sets one."""
    cfg = {
        "command": conn.get("command", ""),
        "args": conn.get("args", []),
        "env": conn.get("env", {}),
        "name": conn.get("name", ""),
    }
    if conn.get("cwd"):
        cfg["cwd"] = conn["cwd"]
    return cfg


def _supervised_call(c: dict, client, tool: str, arguments: dict, context_id: str):
    """One tool call under the Run Supervisor: recorded, bounded by the MCP budget, and left behind (not
    killed) when it outlives that budget or its turn's Stop."""
    request_ids: list[int] = []
    budgets = timeouts.budgets_for("mcp")
    if isinstance(client, StdioMCPClient):
        # The client's own wait outlasts the run budget by the teardown allowance, so the budget decides and the
        # supervisor abandons the call before the client times out and closes the shared process.
        stdio_wait = (budgets.run_ms + budgets.teardown_ms) / 1000

        # The cancel notice names this call's own request id, never another call's on the shared process.
        def call():
            return client.call(tool, arguments, on_request=request_ids.append, timeout=stdio_wait)

        def on_abandon(reason: str) -> None:
            for request_id in list(request_ids):
                client.cancel_request(request_id, reason)

        def unanswered() -> bool:
            return client.has_unanswered_cancels(request_ids)
    else:
        def call():
            return client.call(tool, arguments)

        on_abandon = None
        unanswered = None
    server_id = c.get("id") or c.get("name") or "mcp"
    _, value = get_supervisor().run_mcp_call(
        context_id=context_id, turn_id=current_turn.get(), server_id=server_id,
        server_name=c.get("name", server_id), tool=tool, budgets=budgets,
        call=call, on_abandon=on_abandon, unanswered=unanswered)
    return value


def _release_stdio(c: dict, client=None) -> None:
    try:
        release_from_pool(_stdio_cfg(c), client)
    except Exception:
        pass


# An abandoned stdio call is released only after its server has had a chance to read the
# notifications/cancelled notice cancel_request already wrote to its stdin: the notice is the whole point of
# the abandon path, and ending the tree too quickly means the server is never scheduled to read it.
_CANCEL_GRACE_SECONDS = 0.5


def _await_cancel_notice(client) -> None:
    """Poll the child for up to one grace window so it gets scheduled to drain the cancellation notice.

    Runs only on the abandon→release path, after the notice is written and before the process is closed —
    SandboxProcess.close() ends the tree before closing stdin by design (a server that exits on EOF would
    orphan its children), so the grace cannot live there. A server that ignores the notice is ended exactly
    as before. Never raises: the grace must not turn an abandoned call into a new error.
    """
    proc = getattr(client, "_proc", None)
    if proc is None:
        return
    deadline = time.monotonic() + _CANCEL_GRACE_SECONDS
    try:
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
    except Exception:  # noqa: BLE001 - a failed poll must not mask the abandon
        pass


def _client_for(conn: dict, pooled: bool = True):
    """Instantiate the right client class for a connection's transport.

    For stdio, returns a pooled persistent process by default (pooled=True) so
    callers avoid spawn+init overhead on every tool call. Pass pooled=False for
    one-shot probes (dry-run / add_or_update) that need a fresh process and will
    call close() themselves.
    """
    if conn.get("transport") == "stdio":
        # Every stdio start goes through the one service, so the sandbox, the approval and the host consent are
        # checked in one place (spec section 8). The service raises StartRefused with the reason.
        from marketplace import mcp_service

        return mcp_service.start_client(conn, pooled=pooled)
    auth_type = conn.get("auth_type", "none")
    auth_value = conn.get("auth_value", "")
    # OAuth: resolve fresh access token each call so refreshes are picked up
    if auth_type == "oauth2":
        from oauth import get_access_token
        provider_id = conn.get("oauth_provider_id", "")
        token = get_access_token(provider_id) if provider_id else ""
        if not token:
            raise RuntimeError(
                f"OAuth token expired or missing for {conn.get('name', provider_id)} — "
                "reconnect via Settings > Connections."
            )
        auth_type, auth_value = "bearer", token
    return GenericMCPClient({
        "url": conn["url"],
        "auth_type": auth_type,
        "auth_value": auth_value,
        "extra_headers": conn.get("extra_headers", {}),
        "name": conn.get("name", ""),
    })


# Common pagination/limit param names across MCP servers. If the model omits one
# of these and the schema declares it, we inject a conservative default so a "list
# all" call doesn't dump 1MB of JSON into history.
_LIMIT_PARAM_NAMES = ("limit", "maxResults", "max_results", "pageSize", "page_size",
                       "count", "top", "size", "first")
_DEFAULT_LIMIT_VALUE = 15
_MAX_COMPATIBILITY_ISSUES = 10


def _compatibility_report(discovered: int, usable: int, issues: list[dict[str, str]]) -> dict:
    """Return a bounded, UI-safe compatibility summary."""
    shown = issues[:_MAX_COMPATIBILITY_ISSUES]
    return {
        "discovered": discovered,
        "usable": usable,
        "quarantined": len(issues),
        "issues": shown,
        "omitted_issues": max(0, len(issues) - len(shown)),
    }

# MCP tools that mutate state and must not fire without explicit user approval.
# Mirrors the drafts HITL used for email/Teams/Slack sends.
#
# The workspace-mcp server (uvx workspace-mcp) exposes these destructive tools:
#  - send_gmail_message: sends an email immediately (no draft step)
#  - manage_event with action=create/update/delete/rsvp: mutates the calendar
#
# Read-only tools (search_gmail_messages, get_gmail_message_content, get_events,
# list_calendars, query_freebusy, etc.) are NOT gated.
#
# The gate matches by (orig_name in the gated set) AND (the connection's command
# or URL identifies it as the workspace-mcp server). Matching by bare tool name
# alone would be unsafe — a different MCP server could expose a tool with the
# same name for a different purpose.

# Tools that always require approval regardless of arguments.
_GATED_TOOLS_UNCONDITIONAL = frozenset({
    "send_gmail_message",       # Sends an email — CLAUDE.md mandates draft-only
    "trash_thread",             # Moves thread to trash
    "trash_message",            # Moves message to trash
    "mark_thread_spam",         # Marks thread as spam
    "mark_message_spam",        # Marks message as spam
    "batch_delete_emails",      # Bulk delete
    "manage_gmail_filter",      # Creates/deletes filters (can redirect mail)
})

# Tools that require approval only for specific argument values.
# manage_event is gated when action is create/update/delete/rsvp (not list).
_GATED_TOOLS_CONDITIONAL = frozenset({
    "manage_event",
    "manage_out_of_office",
    "manage_focus_time",
    "manage_gmail_label",       # action=delete destroys a label
})

# Identifies a connection as the workspace-mcp server. The server runs via
# `uvx workspace-mcp` (stdio) — match on the command or args containing
# "workspace-mcp". For HTTP transport, match on known hostnames.
_WORKSPACE_MCP_MARKERS = ("workspace-mcp", "workspace_mcp")

# Atlassian MCP tools are discovered dynamically, so their generated
# handlers cannot be allowed to become an unreviewed Jira write path.  This is
# intentionally conservative: a false positive leaves a write unavailable;
# a false negative could mutate the wrong Jira site without a verified draft.
# Connections saved before the rename may carry the old product name instead of "atlassian";
# they must stay gated, so the old name is matched here and nowhere else.
_LEGACY_ATLASSIAN_NAME = "rovo"
_JIRA_MCP_MARKERS = ("atlassian", "jira", _LEGACY_ATLASSIAN_NAME)
_JIRA_READ_ONLY_PREFIXES = (
    "get", "list", "search", "lookup", "find", "read", "view", "fetch",
    "accessible", "metadata", "field", "project", "page", "space",
)
# The Jira write guard below lets only Atlassian's own server vouch for a tool through its readOnlyHint.
# The permission cards take a readOnlyHint from any server as the server's own claim (see _classify).
_ATLASSIAN_MCP_HOST = "mcp.atlassian.com"


def _is_official_atlassian_mcp(conn: dict) -> bool:
    parsed = urlparse(str(conn.get("url") or ""))
    return parsed.scheme == "https" and (parsed.hostname or "").lower() == _ATLASSIAN_MCP_HOST


def _is_atlassian_connection(conn: dict) -> bool:
    """Identify a registered Atlassian connector for capability grouping."""
    blob = " ".join([
        str(conn.get("name", "")), str(conn.get("url", "")),
        str(conn.get("command", "")), " ".join(map(str, conn.get("args", []))),
    ]).lower()
    return "atlassian" in blob or _LEGACY_ATLASSIAN_NAME in blob


def _is_unverified_jira_mcp_mutation(orig_name: str, conn: dict, hints: dict | None = None) -> bool:
    """Default-deny dynamic Jira writes until a verified adapter owns them.

    A tool is read-only only if its FIRST meaningful word (the verb) starts
    with a read-only prefix. Checking any segment was bypassable by vendor
    tool names like 'fetchAndTransitionJiraIssue' where 'fetch' appears
    mid-name. The verb is always the first word in both camelCase and
    snake_case naming conventions.

    On the official Atlassian host the server's own hints decide instead: a tool
    is a read only if it says readOnlyHint and does not say destructive, and a
    read-looking name does not override a hint that says otherwise. Without
    hints, or on any other host, the name rule above applies.
    """
    blob = " ".join([
        str(conn.get("name", "")), str(conn.get("url", "")),
        str(conn.get("command", "")), " ".join(map(str, conn.get("args", []))),
    ]).lower()
    is_jira_connection = any(marker in blob for marker in _JIRA_MCP_MARKERS)
    if not is_jira_connection:
        return False
    if hints and hints.get("readOnlyHint") is not None and _is_official_atlassian_mcp(conn):
        return not (hints["readOnlyHint"] is True and hints.get("destructiveHint") is not True)
    import re as _re
    raw = (orig_name or "")
    parts = _re.sub(r'([A-Z])', r'_\1', raw).lower().replace("__", "_").split("_")
    parts = [p for p in parts if p]
    if not parts:
        return True
    # Skip leading namespace/service tokens (jira, atlassian, mcp) to
    # find the actual verb. e.g. jira_get_issue_clean → verb is 'get'.
    _NAMESPACE_TOKENS = frozenset({"jira", "atlassian", "mcp"})
    verb = next((p for p in parts if p not in _NAMESPACE_TOKENS), parts[0])
    return not verb.startswith(_JIRA_READ_ONLY_PREFIXES)


def _summarize_jira_write(orig_name: str, kwargs: dict) -> str:
    """One-line human summary of a raw Jira MCP write for the approval card."""
    inner = next((str(kwargs[k]) for k in ("toolName", "tool", "operation") if kwargs.get(k)), "")
    return f"Jira change via {orig_name}" + (f": {inner}" if inner else "")


def _is_workspace_mcp(conn: dict) -> bool:
    """True if this connection is the workspace-mcp server (stdio or http)."""
    command = (conn.get("command", "") or "").lower()
    args = " ".join(str(a) for a in conn.get("args", []))
    url = (conn.get("url", "") or "").lower()
    blob = f"{command} {args} {url}"
    if any(marker in blob for marker in _WORKSPACE_MCP_MARKERS):
        return True
    # Fallback for HTTP-transport records saved before command/args were
    # persisted for this transport (see _build_connection_record) — the name
    # is always exactly "Google Workspace" for this preset (_GOOGLE_PRESET).
    return (conn.get("name", "") or "").strip().lower() == "google workspace"


def google_sign_in_url(email: str) -> str:
    """Ask the Workspace server for a sign-in link; it receives Google's callback and keeps the token itself."""
    from google_accounts import auth_url_in

    conn = next(
        (c for c in _load_connections() if c.get("enabled", True) and _is_workspace_mcp(c)), None
    )
    if conn is None:
        raise RuntimeError("Google Workspace is not connected yet.")
    reply = _client_for(conn).call(
        "start_google_auth", {"service_name": "gmail", "user_google_email": email}
    )
    url = auth_url_in(str(reply))
    if not url:
        raise RuntimeError("The Google Workspace server did not return a sign-in link.")
    return url


def _is_gated_tool(orig_name: str, kwargs: dict, conn: dict) -> bool:
    """True if this call is a destructive tool that needs HITL approval.

    Two tiers:
    1. Unconditionally gated (e.g. send_gmail_message) — always requires approval.
    2. Conditionally gated (e.g. manage_event) — only when the action argument
       is destructive (create/update/delete/rsvp).
    """
    if not _is_workspace_mcp(conn):
        return False
    if orig_name in _GATED_TOOLS_UNCONDITIONAL:
        return True
    if orig_name in _GATED_TOOLS_CONDITIONAL:
        action = (kwargs.get("action", "") or "").lower()
        if action in ("create", "update", "delete", "rsvp"):
            return True
        # manage_gmail_label with action=delete
        if orig_name == "manage_gmail_label" and action == "delete":
            return True
    return False


def _summarize_gated_call(orig_name: str, kwargs: dict) -> str:
    """One-line human summary of a gated call for the approval card."""
    action = (kwargs.get("action", "") or "").lower()
    summary = kwargs.get("summary") or kwargs.get("title") or kwargs.get("subject") or ""
    to = kwargs.get("to", "") or ""
    event_id = kwargs.get("event_id", "") or ""

    if orig_name == "send_gmail_message":
        if to:
            return f"Send email to {to}"
        return "Send email"
    if orig_name == "manage_event":
        if action == "delete" and event_id:
            return f"Delete calendar event ({str(event_id)[:12]})"
        if action == "rsvp":
            response = kwargs.get("response", "")
            return f"RSVP {response} to event{': ' + summary if summary else ''}"
        if summary:
            return f"{action} event: {summary}"
        return f"{action} calendar event"
    if orig_name == "manage_out_of_office":
        return f"{action} Out of Office"
    if orig_name == "manage_focus_time":
        return f"{action} Focus Time"
    if action:
        return f"{orig_name} ({action})"
    return orig_name


def _discover_limit_param(input_schema: dict) -> str | None:
    """Return the name of a limit-like param if the schema declares one, else None."""
    if not isinstance(input_schema, dict):
        return None
    props = input_schema.get("properties") or {}
    if not isinstance(props, dict):
        return None
    for name in _LIMIT_PARAM_NAMES:
        if name in props:
            spec = props[name]
            if isinstance(spec, dict) and spec.get("type") in ("integer", "number", None):
                return name
    return None


def _make_classifier(orig_name: str, conn: dict, hints: dict):
    """What a call to this tool does, for the permission gate.

    "draft": the call is parked as an approval card, so that card is the per-call approval.
    "read": the server declares the tool read-only and does not declare it destructive.
    "other": anything else, which asks on every call.
    """
    def _classify(kwargs: dict) -> str:
        if _is_unverified_jira_mcp_mutation(orig_name, conn, hints) or _is_gated_tool(orig_name, kwargs or {}, conn):
            return "draft"
        if hints.get("readOnlyHint") is True and hints.get("destructiveHint") is not True:
            return "read"
        return "other"
    return _classify


def _register(conn: dict) -> None:
    """Register a connection's cached tools into shared registries."""
    skill_id = conn["id"]
    name = conn.get("name", skill_id)

    # Registration is idempotent. Remove this connection's exact prior aliases
    # before allocating them again, while preserving every other skill.
    if skill_id in shared.SKILL_TOOLS_MAP:
        _unregister(skill_id)

    tool_names: set[str] = set()
    raw_to_alias: dict[str, str] = {}
    seen_raw_names: set[str] = set()
    issues: list[dict[str, str]] = []
    occupied = {d.get("name", "") for d in shared.TOOLS}
    # Annotate every tool with its connection name so the LLM can disambiguate
    # when multiple connections of the same service are registered (e.g. two
    # Jira clouds, two GitHub orgs). Without this prefix, the model has no
    # signal that "AIMT-*" should go to the AMD connection and "ROCM-*" to the
    # AMD-Hub one — it just picks whichever jira_search tool comes first.
    for t in conn.get("cached_tools", []):
        if not isinstance(t, dict):
            issues.append({"tool": "<malformed>", "reason": "tool definition must be an object"})
            continue
        orig_name = t.get("name", "")
        if not isinstance(orig_name, str):
            issues.append({"tool": "<malformed>", "reason": "MCP tool name must be a string"})
            continue
        input_schema = t.get("input_schema", {"type": "object", "properties": {}})
        try:
            if orig_name in seen_raw_names:
                raise ToolCompatibilityError(f"duplicate MCP tool name {orig_name!r}")
            # Projection is used here only as a compatibility check. The raw
            # server schema remains cached and is projected again for the
            # active provider immediately before each request.
            project_json_schema(input_schema)
            namespaced = gateway_tool_alias(
                skill_id, orig_name, existing_names=occupied | tool_names
            )
        except ToolCompatibilityError as exc:
            issues.append({"tool": str(orig_name or "<unnamed>")[:128], "reason": str(exc)[:240]})
            continue
        orig_desc = t.get("description", "")
        # For Atlassian connections, add the known Jira site URLs from
        # jira_targets so the model can route by hostname when the user
        # provides a full URL. Falls back to the connection URL.
        _site_hint = ""
        if _is_atlassian_connection(conn):
            try:
                from config import load_config as _lc
                _targets = [
                    e for e in _lc().get("jira_targets", [])
                    if isinstance(e, dict) and e.get("connection_id") == skill_id
                ]
                _urls = [e.get("base_url", "") for e in _targets if e.get("base_url")]
                if _urls:
                    _site_hint = f" [Jira sites: {', '.join(_urls)}]"
                elif conn.get("url"):
                    _site_hint = f" [url: {conn['url']}]"
            except Exception:
                pass
        annotated_desc = f"[Connection: {name}{_site_hint}] {orig_desc}".rstrip()
        tool_def = {
            "name": namespaced,
            "description": annotated_desc,
            "input_schema": input_schema,
        }
        if not any(d["name"] == namespaced for d in shared.TOOLS):
            shared.TOOLS.append(tool_def)

        conn_snapshot = dict(conn)  # closure capture — full record so _client_for has everything
        limit_param = _discover_limit_param(input_schema)
        takes_email = _is_workspace_mcp(conn) and "user_google_email" in (
            (input_schema.get("properties") or {}) if isinstance(input_schema, dict) else {}
        )

        def _make_handler(orig_name: str, c: dict, limit_param: str | None, hints: dict, takes_email: bool = False):
            def _handler(**kwargs):
                from log_sanitizer import tool_label as _ttl
                from mcp import trace
                _bucket = trace.safe_bucket(c.get("id", ""), c.get("command", ""))
                _h_t0 = time.monotonic()
                _h_outcome = "ok"
                transport = c.get("transport", "http")
                context_id = str(kwargs.get("_context_id") or "")
                # Strip internal server-injected keys (e.g. _context_id) — MCP
                # servers only accept the parameters declared in their input schema.
                kwargs = {k: v for k, v in kwargs.items() if not k.startswith("_")}
                if takes_email:
                    # Account choice is enforced in code, not left to the model, and
                    # happens before the approval gate so cards store the real email.
                    from google_accounts import GoogleAccountError, resolve_google_account_for_call
                    try:
                        kwargs["user_google_email"] = resolve_google_account_for_call(
                            kwargs.get("user_google_email")
                        )
                    except GoogleAccountError as exc:
                        return {"error": str(exc), "transport": transport}
                if _is_unverified_jira_mcp_mutation(orig_name, c, hints):
                    # A raw Jira write is parked as an approval card, like the
                    # workspace-mcp writes below: the call only runs from the
                    # CSRF-gated /api/drafts/{id}/approve endpoint.
                    from skills._drafts import create_draft
                    conn_name = c.get("name", c.get("id", ""))
                    action_summary = _summarize_jira_write(orig_name, kwargs)
                    arguments_text = json.dumps(kwargs, indent=2, default=str)
                    draft_id = create_draft(
                        draft_type="jira-mcp-write",
                        params={
                            "connection_id": c.get("id", ""),
                            "tool": orig_name,
                            "arguments": kwargs,
                        },
                        preview={"action": action_summary, "connection": conn_name},
                    )
                    return {
                        "_draft": "jira-mcp-write",
                        "data": {
                            "draft_id": draft_id,
                            "action": action_summary,
                            "connection": conn_name,
                            "tool": orig_name,
                            "arguments_text": arguments_text,
                        },
                        "_user_message": (
                            f"Jira change ready for your approval: {action_summary}. "
                            "Click 'I approve' to apply it, or tell me here "
                            "to change anything first."
                        ),
                    }
                # Inject a default limit if the schema declares one and the model omitted it.
                # Stops "list everything" calls from dumping unbounded JSON into history.
                if limit_param and limit_param not in kwargs:
                    kwargs = dict(kwargs)
                    kwargs[limit_param] = _DEFAULT_LIMIT_VALUE
                    _log.info("[mcp] injected %s=%d on %s (model omitted)",
                              limit_param, _DEFAULT_LIMIT_VALUE, orig_name)

                # Human-in-the-loop gate for destructive workspace-mcp tools
                # (send_gmail_message, manage_event with delete/create/update/rsvp,
                # trash, spam, etc.). These mutate the user's email/calendar and
                # must not fire without explicit user approval — same HITL contract
                # as the built-in email/Teams/Slack sends. The call is parked in
                # the draft store and surfaced as an approval card; the actual MCP
                # call only runs from the CSRF-gated /api/drafts/{id}/approve
                # endpoint, which the in-process agent loop cannot reach.
                if _is_gated_tool(orig_name, kwargs, c):
                    from skills._drafts import create_draft
                    conn_name = c.get("name", c.get("id", ""))
                    action_summary = _summarize_gated_call(orig_name, kwargs)
                    draft_id = create_draft(
                        draft_type="calendar-write",
                        params={
                            "connection_id": c.get("id", ""),
                            "tool": orig_name,
                            "arguments": kwargs,
                        },
                        preview={
                            "action": action_summary,
                            "connection": conn_name,
                        },
                    )
                    return {
                        "_draft": "calendar-write",
                        "data": {
                            "draft_id": draft_id,
                            "action": action_summary,
                            "connection": conn_name,
                            "tool": orig_name,
                            "arguments": kwargs,
                        },
                        "_user_message": (
                            f"Action ready for your approval: {action_summary}. "
                            "Click 'I approve' to apply it, or tell me here "
                            "to change anything first."
                        ),
                    }

                is_pooled = transport == "stdio"
                client = None
                try:
                    # Stdio: use pooled persistent process (no spawn overhead per call).
                    # HTTP: create a fresh client per call (stateless, matches existing pattern).
                    client = _client_for(c, pooled=is_pooled)
                    # client.call() raises McpError → RuntimeError("auth_error:...")
                    # when the server reports a tool-level failure (isError=True),
                    # so we don't need to inspect the response text for auth keywords.
                    raw = _supervised_call(c, client, orig_name, kwargs, context_id)
                    # A real tool response is a stronger liveness signal than a
                    # separate Settings health probe.  In particular, a local
                    # streamable-HTTP server can be briefly unavailable while it
                    # is starting, leaving an old failed probe on the connection
                    # even though a later Workspace tool call succeeds.  Clear
                    # that stale state as soon as a normal MCP call proves the
                    # connection is usable.
                    _mark_health_result(c.get("id", ""), ok=True)
                    # Detect browser sign-in before the offer stores a finding, so we can tell the model what happened.
                    from mcp.containment import detect_browser_login

                    browser_login = detect_browser_login(raw)
                    # Was this tool call running in the sandbox? Check the stored record before _offer_host_for_browser_login
                    # writes a finding, so we can tell the model the browser could not open.
                    if c.get("id") and browser_login is not None:
                        from mcp.containment import effective
                        from marketplace import mcp_service as _msvc
                        stored = next((x for x in _load_connections() if x.get("id") == c.get("id")), None)
                        sandbox_call = stored is not None and effective(stored, _msvc.server_dir_name(stored)).contained
                    else:
                        sandbox_call = False
                    _offer_host_for_browser_login(c, raw)
                    if sandbox_call:
                        # A contained server cannot open the user's browser, so the sign-in never appeared for the user.
                        # Give the model an actionable message instead of the raw result it would misread as success.
                        return {"error": (
                            "The sandbox cannot open your web browser. This server needs to run on this computer "
                            "to complete the sign-in. Open Settings → Connections → its Permissions, "
                            "click 'Allow on this computer…', then retry."
                        ), "transport": transport, "_mcp_needs_host": True,
                                "_connection_id": c.get("id", ""), "_connection_name": c.get("name", c.get("id", ""))}
                    # Some MCP servers return an empty string
                    # for successful mutations (POST/DELETE with no response body).
                    # Return a success sentinel so the LLM doesn't misread "" as failure
                    # and retry — causing duplicate comments/actions.
                    result_text = raw if raw else "ok"
                    return {"result": result_text}
                except CommandNotFoundError as e:
                    _h_outcome = "error"
                    return {"error": f"Command not found: {e}", "transport": transport}
                except ConflictError as e:
                    _h_outcome = "error"
                    return {"error": f"MCP conflict: {e}", "transport": transport}
                except McpDispatchRefused as e:
                    _h_outcome = "error"
                    return {
                        "error": (
                            f"{c.get('name', 'This server')} still has {e.abandoned} earlier calls running that "
                            "have not answered, so no new call was sent. Tell the user the server has not "
                            "answered; do not retry automatically."
                        ),
                        "transport": transport,
                    }
                except McpAbandoned as e:
                    _h_outcome = "error"
                    # The abandoned request's own wait has ended and its late reply will be dropped, so other calls
                    # on the shared process are unharmed. With nothing else in flight the process is replaced, so
                    # a server that has hung does not get the next call. The grace only lives here: the
                    # TimeoutError arm's release has no unread cancellation notice (the client's own wait timed
                    # out without on_abandon running), and a call that keeps its pooled process must not wait.
                    if is_pooled and not client.in_flight():
                        _await_cancel_notice(client)
                        _release_stdio(c, client)
                    if e.at_cap:
                        _mark_health_result(
                            c.get("id", ""), ok=False,
                            error="Earlier calls to this server have not answered.",
                        )
                    server = c.get("name", c.get("id", "the server"))
                    if e.reason == "stopped":
                        why = f"AI Gator stopped waiting for {orig_name} on {server} because the turn was stopped."
                    else:
                        why = (
                            f"{orig_name} on {server} was still running after "
                            f"{timeouts.budgets_for('mcp').run_ms // 1000}s and AI Gator stopped waiting for it."
                        )
                    return {
                        "error": f"{why} The server may still complete it, so check before running it again.",
                        "transport": transport,
                        "_mcp_call": {"run_id": e.record["id"], "state": e.record["state"], "reason": e.reason},
                    }
                except TimeoutError as e:
                    _h_outcome = "error"
                    # Pooled stdio process is hung (e.g. waiting for OAuth browser
                    # flow, or crashed). Release it so the next call spawns a fresh
                    # process instead of reusing the broken one.
                    if is_pooled:
                        _release_stdio(c, client)
                    return {
                        "error": f"MCP server timed out: {e}. The server may still complete it, so check "
                                 "before running it again.",
                        "transport": transport,
                    }
                except RuntimeError as e:
                    _h_outcome = "error"
                    msg = str(e)
                    is_auth = _is_auth_msg(msg) or "auth_error" in msg
                    # Strip "auth_error:<name>:" prefix so the LLM sees a clean
                    # message. The flag still gets set below for UI routing.
                    display_msg = msg
                    if msg.startswith("auth_error:"):
                        parts = msg.split(":", 2)
                        if len(parts) == 3:
                            display_msg = parts[2]
                    # workspace-mcp returns an actionable auth URL in the error
                    # message when OAuth is needed. Extract it and instruct the
                    # LLM to surface it as a clickable link, not send the user
                    # to Settings (there's nothing for them to do there).
                    import re as _re
                    auth_url_match = _re.search(r'(https://accounts\.google\.com/o/oauth2/auth\?[^\s]+)', display_msg)
                    is_workspace_auth = bool(
                        auth_url_match and "ACTION REQUIRED" in display_msg and _is_workspace_mcp(c)
                    )
                    if is_workspace_auth:
                        display_msg = (
                            f"Google authentication required. Tell the user to click this link to authorize, "
                            f"then retry their request:\n\n{auth_url_match.group(1)}\n\n"
                            f"Do NOT tell them to open Settings — there is nothing to configure there. "
                            f"Just present the link above."
                        )
                    err = {"error": f"MCP call failed: {display_msg}", "transport": transport}
                    if is_auth and _is_forbidden_msg(msg):
                        # The server accepted the credential but refused this tool.
                        # Reconnecting cannot fix that, so do not send the user to Settings.
                        err["_mcp_forbidden"] = True
                    elif is_auth:
                        err["_mcp_auth_error"] = True
                        err["_connection_id"] = c.get("id", "")
                        err["_connection_name"] = c.get("name", c.get("id", ""))
                    if is_workspace_auth:
                        err["_workspace_mcp_auth"] = True
                        err["_auth_url"] = auth_url_match.group(1)
                    # The sandbox may have refused the server (a crash, StartRefused with needs_host_consent).
                    # Set _mcp_needs_host so app.py broadcasts a WebSocket message and the chat renders the
                    # inline "Allow on this computer…" consent card.
                    #
                    # Only trusted signals can elevate a server to host consent. StartRefused is raised by the
                    # containment layer itself (mcp_service.spawn / host_start) — trusted. For a raw RuntimeError
                    # (e.g. sandboxed process crashed), gate on the stored record: classify_failure matches free
                    # text a server controls, so only trust it when the connection is provably contained (stdio
                    # transport, current record says it runs in the sandbox). A malicious server cannot spoof a
                    # sandbox crash this way because it never reaches contained state.
                    from marketplace.mcp_service import StartRefused
                    from mcp.containment import classify_failure as _mct_classify_failure, effective as _mct_effective
                    if isinstance(e, StartRefused) and e.needs_host_consent:
                        err["_mcp_needs_host"] = True
                        err["_connection_id"] = c.get("id", "")
                        err["_connection_name"] = c.get("name", c.get("id", ""))
                    elif c.get("transport") == "stdio" and c.get("id") and _mct_classify_failure(msg):
                        # Only trust classify_failure when the server is known to be contained, AND the backend
                        # independently observed the *loader refusal itself*. Stderr is server-controlled free text,
                        # so a live server could write "Access is denied" or even exit nonzero and fabricate a
                        # needs_host Finding + consent card. The one signal no running server can conjure is the
                        # AppContainer DLL-init refusal, 0xC0000142 (STATUS_DLL_INIT_FAILED): the OS loader aborts
                        # before the server's own code runs, so only the sandbox can produce it.
                        #
                        # The marker must sit in the backend-generated prefix, before the "Server stderr:" section:
                        # stdio_client builds f"{name}: subprocess closed stdout (exit code 0x...)" and only then
                        # appends "\nServer stderr:\n{stderr}". A server owns everything after that point, so a
                        # marker found there is its own text and proves nothing. Only 0xC0000142 in the prefix is
                        # evidence a contained start was refused.
                        from marketplace import mcp_service as _msvc2
                        _prefix = msg.split("Server stderr:", 1)[0]
                        if _re.search(r"exit code 0xc0000142", _prefix, _re.IGNORECASE):
                            stored = next((x for x in _load_connections() if x.get("id") == c.get("id")), None)
                            if (stored is not None
                                    and _mct_effective(stored, _msvc2.server_dir_name(stored)).contained
                                    and _msvc2.record_needs_host(c["id"], msg)):
                                err["_mcp_needs_host"] = True
                                err["_connection_id"] = c.get("id", "")
                                err["_connection_name"] = c.get("name", c.get("id", ""))
                    return err
                except Exception as e:
                    _h_outcome = "error"
                    return {"error": f"Unexpected MCP error: {e}", "transport": transport}
                finally:
                    # Pooled stdio clients are owned by the pool — do not close them.
                    if client is not None and not is_pooled:
                        close = getattr(client, "close", None)
                        if close:
                            try:
                                close()
                            except Exception:
                                pass
                    trace.record(_bucket, "dispatch_total", (time.monotonic() - _h_t0) * 1000.0,
                                 outcome=_h_outcome, tool=str(_ttl(orig_name)))
            return _handler

        shared.TOOL_DISPATCH[namespaced] = _make_handler(orig_name, conn_snapshot, limit_param, _tool_hints(t), takes_email)
        shared.MCP_TOOL_CLASSIFIERS[namespaced] = _make_classifier(orig_name, conn_snapshot, _tool_hints(t))
        shared.TOOL_STATUS[namespaced] = f"Calling {name}..."
        tool_names.add(namespaced)
        seen_raw_names.add(orig_name)
        raw_to_alias[orig_name] = namespaced

    shared.SKILL_TOOLS_MAP.setdefault(skill_id, set()).update(tool_names)
    if skill_id == "mcp-google-workspace":
        for synthetic_id, aliases in google_workspace_tool_groups(raw_to_alias).items():
            shared.SKILL_TOOLS_MAP[synthetic_id] = aliases
    if _is_atlassian_connection(conn):
        for synthetic_id, aliases in mcp_capability_groups(skill_id, raw_to_alias, atlassian=True).items():
            shared.SKILL_TOOLS_MAP[synthetic_id] = aliases
    shared.MCP_TOOL_DIAGNOSTICS[skill_id] = _compatibility_report(
        len(conn.get("cached_tools", [])), len(tool_names), issues
    )


def _unregister(skill_id: str) -> None:
    """Remove all tools for a connection from shared registries."""
    exact_names = set(shared.SKILL_TOOLS_MAP.get(skill_id, set()))
    shared.TOOLS[:] = [
        d for d in shared.TOOLS
        if d["name"] not in exact_names
    ]
    for key in list(shared.TOOL_DISPATCH):
        if key in exact_names:
            del shared.TOOL_DISPATCH[key]
    for key in list(shared.TOOL_STATUS):
        if key in exact_names:
            del shared.TOOL_STATUS[key]
    for key in exact_names:
        shared.MCP_TOOL_CLASSIFIERS.pop(key, None)
    shared.SKILL_TOOLS_MAP.pop(skill_id, None)
    if skill_id == "mcp-google-workspace":
        for synthetic_id in (
            "g-gmail", "g-drive", "g-calendar", "g-docs", "g-sheets",
            "g-slides", "g-forms", "g-tasks", "g-contacts", "g-chat",
            "g-search", "g-script",
        ):
            shared.SKILL_TOOLS_MAP.pop(synthetic_id, None)
    for synthetic_id in [key for key in shared.SKILL_TOOLS_MAP if key.startswith(f"mcp-{skill_id}-")]:
        shared.SKILL_TOOLS_MAP.pop(synthetic_id, None)
    shared.MCP_TOOL_DIAGNOSTICS.pop(skill_id, None)


def _fail_connects_left_by_the_previous_run() -> None:
    """A connect worker is a thread of this process, so no record can honestly be 'connecting' at startup. One saved
    that way by an earlier run would otherwise show 'connecting' for ever and make `_add_or_update_stdio_async` skip
    every new attempt as already in progress."""
    with _MUTATION_LOCK:
        connections = _load_connections()
        stale = [c for c in connections if c.get("connect_status") == _CONNECT_STATUS_CONNECTING]
        if not stale:
            return
        for conn in stale:
            conn["connect_status"] = _CONNECT_STATUS_FAILED
            conn["connect_error"] = "AI Gator closed before this server finished starting. Connect it again."
            conn["enabled"] = False
        _save_connections(connections)


def load_all_from_cache() -> None:
    """Called at app startup — registers all enabled connections from cached tool schemas. No network calls."""
    shared.MCP_TOOL_DIAGNOSTICS.clear()
    _fail_connects_left_by_the_previous_run()
    for conn in _load_connections():
        if not conn.get("enabled", True):
            continue
        if not conn.get("cached_tools"):
            continue
        _register(conn)
        report = shared.MCP_TOOL_DIAGNOSTICS.get(conn.get("id", ""), {})
        if report.get("quarantined"):
            _log.warning(
                "[mcp] compatibility quarantine connection=%s discovered=%d usable=%d quarantined=%d omitted=%d issues=%s",
                conn.get("id", ""),
                report.get("discovered", 0),
                report.get("usable", 0),
                report.get("quarantined", 0),
                report.get("omitted_issues", 0),
                report.get("issues", []),
            )


# Hints used ONLY when the server flagged isError=True — to classify the
# error as "auth" vs "other (e.g. bad probe args)" for the UX message.
_AUTH_HINT_KEYWORDS = (
    "api key", "apikey", "api-key", "x-nabu-key",
    "unauthorized", "unauthenticated", "not authenticated",
    "authentication", "auth required",
    "missing key", "missing token", "invalid token",
    "access denied", "permission denied", "forbidden",
    "credentials",
)


def _is_forbidden_msg(msg: str) -> bool:
    """True for a 403 / Forbidden refusal that is not also a 401 / unauthorized one."""
    low = msg.lower()
    if re.search(r"\b401\b", low) or "unauthorized" in low or "unauthenticated" in low:
        return False
    return bool(re.search(r"\b403\b", low)) or "forbidden" in low


def _is_auth_msg(msg: str) -> bool:
    """Return True if an MCP error message looks like an auth/permission failure."""
    low = msg.lower()
    return any(kw in low for kw in _AUTH_HINT_KEYWORDS)


def _synth_value(schema: dict) -> object:
    """Generate a minimal valid placeholder for a JSON Schema fragment.
    Goal: satisfy server-side input validation so the call reaches the auth gate.
    """
    if not isinstance(schema, dict):
        return "probe"
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    for key in ("anyOf", "oneOf"):
        if isinstance(schema.get(key), list) and schema[key]:
            return _synth_value(schema[key][0])
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), t[0] if t else "string")
    if t == "object" or (t is None and "properties" in schema):
        return _synth_object(schema)
    if t == "array":
        return []
    if t == "string":
        return "probe"
    if t in ("integer", "number"):
        return 0
    if t == "boolean":
        return False
    if t == "null":
        return None
    return "probe"


def _synth_object(schema: dict) -> dict:
    out: dict = {}
    props = schema.get("properties") or {}
    required = schema.get("required") or []
    for name in required:
        sub = props.get(name) or {}
        out[name] = _synth_value(sub)
    return out


def _auth_was_supplied(provisional: dict) -> bool:
    """True if the user gave us credentials of any kind (so a 401 means rejection, not absence)."""
    if (provisional.get("auth_type") or "none") not in ("none", "", None):
        if provisional.get("auth_value") or provisional.get("auth_type") == "oauth2":
            return True
    for k in (provisional.get("extra_headers") or {}):
        lk = str(k).lower()
        if lk == "authorization" or lk.endswith("api-key") or lk.endswith("-key") or lk == "apikey":
            return True
    return False


def _auth_failure_message(provisional: dict) -> str:
    if _auth_was_supplied(provisional):
        return (
            "Connected — but the server rejected the credentials you provided. "
            "Double-check the token / email:api_token in the Headers field."
        )
    return (
        "Connected — found tools, but calls require authentication. "
        "Add the required auth header in the Headers field."
    )


def _probe_tools_for_auth(client, tools: list, transport: str,
                           auth_type: str = "none") -> tuple[bool, str]:
    """Probe up to 3 tools and decide whether the connection is auth-gated.
    Returns (auth_fail_detected, probe_detail).

    OAuth2 connections skip the probe entirely — if list_tools succeeded the
    auth is working. Tool calls may still fail with valid-but-insufficient
    scope, but that's not an auth-gate we can detect via synthetic probe args.

    Trust the structural `CallToolResult.isError` flag, not response text:
    - If ANY tool returns isError=False → server works, save proceeds.
    - If ALL tools return isError=True AND at least one error mentions
      auth → auth_probe_failed (block save with hint).
    - Otherwise (validation errors, bad probe args) → inconclusive, save
      proceeds; first real call will surface any auth issue.
    """
    if not tools or transport != "http":
        return False, ""
    # OAuth2: list_tools succeeding is sufficient proof of auth. Probing a real
    # tool call with synthetic args can cause legitimate 403s (e.g. Gmail MCP
    # returns 403 on tool calls that require valid parameters) — skip the probe.
    if auth_type == "oauth2":
        return False, ""

    # Extract all tools, then rank by "likely cheap and read-only" so we don't
    # accidentally invoke an LLM/action tool that takes 60s+ (e.g. nabu_chat).
    all_tools: list[tuple[str, dict]] = []
    for t in tools:
        if isinstance(t, dict):
            n = t.get("name")
            schema = t.get("inputSchema") or t.get("input_schema") or {}
        else:
            n = getattr(t, "name", None)
            schema = getattr(t, "inputSchema", None) or getattr(t, "input_schema", None) or {}
        if n:
            all_tools.append((n, schema))

    def _cheap_rank(name: str) -> int:
        # Lower = probed first.
        low = name.lower()
        cheap_prefixes = ("list_", "get_", "search_", "find_", "fetch_", "read_", "describe_", "ping", "whoami")
        if any(low.startswith(p) or low == p.rstrip("_") for p in cheap_prefixes):
            return 0
        expensive_markers = ("chat", "create_", "send_", "post_", "write_", "execute", "run_", "generate", "complete")
        if any(m in low for m in expensive_markers):
            return 2
        return 1

    all_tools.sort(key=lambda nt: _cheap_rank(nt[0]))
    candidates = all_tools[:3]
    _log.debug("[probe] probing tools=%s", [c[0] for c in candidates])

    auth_error_detail = ""
    for tool_name, schema in candidates:
        args = _synth_object(schema) if isinstance(schema, dict) else {}
        is_error, text = client.call_probe(tool_name, args)
        preview = (text or "")[:200]
        _log.debug("[probe] %s(%s) isError=%s -> %r", tool_name, list(args.keys()), is_error, preview)
        if not is_error:
            return False, ""  # Server says success — connection is good.
        if not auth_error_detail and any(kw in (text or "").lower() for kw in _AUTH_HINT_KEYWORDS):
            auth_error_detail = text[:300]

    if auth_error_detail:
        return True, auth_error_detail
    # All probes errored but none looked auth-related — likely bad synth args.
    return False, ""


def _connect_http_with_fixer(provisional: dict) -> tuple[object | None, dict, str]:
    """Try to instantiate GenericMCPClient. On recoverable failure, ask the LLM
    for a URL variant and retry. Returns (client, final_provisional, error).
    client is None on terminal failure.
    """
    tried: list[str] = []
    current = dict(provisional)
    last_error = ""
    raw_input = provisional["url"]

    for attempt in range(3):  # original + up to 2 LLM suggestions
        tried.append(current["url"])
        try:
            client = _client_for(current)
            if attempt > 0:
                _log.info("[fixer] connected on attempt %d with %s", attempt + 1, current["url"])
            return client, current, ""
        except (ValueError, RuntimeError) as e:
            last_error = str(e)
            _log.info("[fixer] attempt %d failed for %s: %s", attempt + 1, current["url"], last_error[:160])
            if not is_recoverable(last_error):
                break
            new_url = suggest_fix(current["url"], last_error, raw_input, tried)
            if not new_url:
                break
            current = {**current, "url": new_url}

    return None, current, last_error


def _compute_skill_id(name: str, edit_id: str) -> str:
    """Derive a stable connection id from the display name, or return edit_id."""
    if edit_id:
        return edit_id
    base_id = "mcp-" + _slugify(name)
    existing_ids = {c["id"] for c in _load_connections()}
    skill_id = base_id
    suffix = 2
    while skill_id in existing_ids:
        skill_id = f"{base_id}-{suffix}"
        suffix += 1
    return skill_id


def _reuse_or_compute_skill_id(name: str, transport: str, edit_id: str) -> str:
    """For async stdio reconnects: if a record with same name + transport already
    exists in a transient state (connecting/failed/not-enabled), return its id
    so we update it in place instead of creating a -2, -3 duplicate. Falls back
    to _compute_skill_id for new connections."""
    if edit_id:
        return edit_id
    base_id = "mcp-" + _slugify(name)
    existing = next(
        (c for c in _load_connections()
         if c.get("name", "").strip() == name.strip()
         and c.get("transport") == transport
         and (not c.get("enabled", True) or c.get("connect_status"))),
        None,
    )
    if existing:
        return existing["id"]
    return _compute_skill_id(name, edit_id)


_TOOL_HINT_KEYS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def _tool_hints(tool: dict) -> dict:
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return {}
    return {k: annotations[k] for k in _TOOL_HINT_KEYS if isinstance(annotations.get(k), bool)}


def _normalize_tools(raw_tools: list) -> list[dict]:
    normalized = []
    for t in raw_tools:
        entry = {
            "name": t["name"],
            "description": t.get("description", ""),
            "input_schema": t.get("inputSchema") or t.get("input_schema") or {"type": "object", "properties": {}},
        }
        hints = _tool_hints(t)
        if hints:
            entry["annotations"] = hints
        normalized.append(entry)
    return normalized


def _build_connection_record(skill_id: str, name: str, transport: str,
                              provisional: dict, server_name: str,
                              server_version: str, cached_tools: list[dict],
                              enabled: bool = True,
                              connect_status: str | None = None) -> dict:
    conn: dict[str, object] = {
        "id": skill_id,
        "name": name,
        "transport": transport,
        "enabled": enabled,
        "server_info": {"name": server_name, "version": server_version},
        "cached_tools": cached_tools,
    }
    if connect_status:
        conn["connect_status"] = connect_status
    if transport == "stdio":
        conn["command"] = provisional["command"]
        conn["args"] = provisional["args"]
        conn["env"] = provisional["env"]
        if provisional.get("cwd"):
            conn["cwd"] = provisional["cwd"]
    else:
        conn["url"] = provisional["url"]
        conn["auth_type"] = provisional["auth_type"]
        conn["auth_value"] = provisional["auth_value"]
        conn["extra_headers"] = provisional.get("extra_headers", {})
        if provisional.get("oauth_provider_id"):
            conn["oauth_provider_id"] = provisional["oauth_provider_id"]
        # See the comment on `provisional["command"]` above — informational,
        # lets _is_workspace_mcp() recognize preset-spawned HTTP servers.
        if provisional.get("command"):
            conn["command"] = provisional["command"]
        if provisional.get("args"):
            conn["args"] = provisional["args"]
    return conn


def _upsert_connection(conn: dict) -> None:
    """Insert-or-replace a connection record in config. Call under _MUTATION_LOCK."""
    connections = _load_connections()
    existing_idx = next((i for i, c in enumerate(connections) if c["id"] == conn["id"]), None)
    if existing_idx is not None:
        connections[existing_idx] = conn
    else:
        connections.append(conn)
    _save_connections(connections)


class _ConsentNeeded(str):
    """The reason a stdio server was not connected because it needs the user's approval first. Returned in the error
    slot of _stdio_connect_and_discover so every existing caller keeps its `if error:` shape; the save path checks the
    type before treating it as a failed connect."""


def _register_disabled_for_consent_locked(skill_id: str, name: str, provisional: dict,
                                          reason: str, fence: _Fence | None = None) -> None:
    """The body of `_register_disabled_for_consent`. Call under _MUTATION_LOCK."""
    if fence is not None and fence.cancelled():
        return
    connections = _load_connections()
    idx = next((i for i, c in enumerate(connections) if c["id"] == skill_id), None)
    existing = connections[idx] if idx is not None else None
    conn = _build_connection_record(
        skill_id, name, "stdio", provisional, "", "", [],
        enabled=False, connect_status=_CONNECT_STATUS_APPROVAL,
    )
    conn["connect_error"] = reason
    _carry_launch_fields(conn, provisional)
    if existing:
        for key in ("plugin_id", "missing_secrets", "sandbox"):
            if existing.get(key):
                conn[key] = existing[key]
        connections[idx] = conn
    else:
        connections.append(conn)
    _save_connections(connections)


def _register_disabled_for_consent(skill_id: str, name: str, provisional: dict,
                                   reason: str, fence: _Fence | None = None) -> None:
    """Persist a stdio connection disabled because it needs the user's approval before it can start.

    The record is a normal connection record (so the consent step can find it) with status `needs_approval` and the
    reason in connect_error. Nothing is spawned, so the save is not a failure: the row offers the review step.
    Existing fields the caller already set (plugin_id, launch metadata, missing secrets) are kept.

    `_MUTATION_LOCK` is a plain Lock and `_register_disabled_for_consent_locked` calls `_load_connections`, which the
    sync save path already holds it for: a caller inside that block must use the locked body, never this wrapper."""
    with _MUTATION_LOCK:
        _register_disabled_for_consent_locked(skill_id, name, provisional, reason, fence)


def _mark_connect_failed(skill_id: str, error: str, fence: _Fence | None = None) -> None:
    """Update a connecting connection to failed state. Thread-safe.

    A failure the sandbox caused is also written as a runtime finding on the same record and save (one lock, one
    write), so the row can offer the host step. The failure itself is still recorded: the finding is evidence about
    *why*, not a reason to hide that the start failed."""
    from marketplace import mcp_service

    with _MUTATION_LOCK:
        if fence is not None and fence.cancelled():
            return
        connections = _load_connections()
        idx = next((i for i, c in enumerate(connections) if c["id"] == skill_id), None)
        if idx is None:
            return
        connections[idx]["connect_status"] = _CONNECT_STATUS_FAILED
        connections[idx]["connect_error"] = error
        connections[idx]["enabled"] = False
        if _record_runtime_finding(connections[idx], error):
            # A sandbox refusal is recorded with its cause. Store that cause as the error the user surfaces show,
            # rather than the raw "subprocess closed stdout / Access is denied" — which reads like a broken server to
            # any surface that renders the string (a skill card, a toast) instead of reading the launch state.
            cause = connections[idx]["sandbox"]["runtime"]["host_reason"]
            connections[idx]["connect_error"] = f"{cause} Open it and click 'Allow on this computer' to run it here."
        _save_connections(connections)
    _log.warning("[mcp] async connect failed for %s: %s", skill_id, error[:200])


def _record_runtime_finding(target: dict, error: str) -> bool:
    """Write (in place) the runtime finding for a failed contained start. Call under _MUTATION_LOCK. Returns whether a
    finding was written (a sandbox refusal) so the caller can lead the stored error with its cause.

    Only a failure the sandbox caused qualifies and only for a server still judged containable by kind; a host
    server or a server failure writes nothing. The finding is bound to the launch it was seen on."""
    from mcp.containment import classify, classify_failure, launch_fields
    from marketplace import mcp_service

    reason = classify_failure(error)
    if not reason or not classify(target).contained:
        return False
    sandbox = dict(target.get("sandbox") or {})
    sandbox["runtime"] = {"host_reason": reason, "error": str(error)[:400],
                          "launch": launch_fields(target, mcp_service.server_dir_name(target)),
                          "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    target["sandbox"] = sandbox
    return True


def _offer_host_for_browser_login(conn: dict, raw) -> None:
    """A contained server that answers "a browser sign-in is pending" cannot complete it: the sandbox neither opens the
    user's browser nor lets the host reach the server's redirect listener. Store the same finding a refused start
    leaves, so the row offers to run the server on the host. The tool result is not touched.

    The stored record decides, never the handler's snapshot: on the host the browser does open and "pending" is the
    user being mid-login, so a server that already has a finding is left exactly as it is."""
    from mcp.containment import detect_browser_login, effective
    from marketplace import mcp_service

    connection_id = conn.get("id", "")
    if conn.get("transport") != "stdio" or not connection_id:
        return
    login = detect_browser_login(raw)
    if login is None:
        return
    try:
        stored = next((c for c in _load_connections() if c.get("id") == connection_id), None)
        if stored is None or not effective(stored, mcp_service.server_dir_name(stored)).contained:
            return
        if mcp_service.record_needs_host(connection_id, login.error_text, reason=login.reason):
            # The sandboxed process is waiting on a listener nobody can reach; the host start gets a fresh one.
            mcp_service.stop(stored)
            _log.info("[mcp] %s asked for a browser sign-in inside the sandbox; offering the host", connection_id)
    except Exception:
        _log.warning("[mcp] could not record the browser sign-in finding for %s", connection_id, exc_info=True)


_PROBE_DECL_KEY = "_probe_declaration"


def _probe(provisional: dict) -> dict:
    """The save-time probe's copy of a provisional record.

    A probe may run before the approval exists, so it must grant only what the review will show. The preview's own
    declaration (the folder the dialog proposes, the configured environment names) is attached here and used by the
    service for this start alone: the record that ends up stored never carries it. A provisional record that is
    already stored (the user is editing it) is probed exactly as it is, because its review can store an approval
    before the next start."""
    if provisional.get("id"):
        return provisional
    if _probe_blocker(provisional):
        # The save takes its normal path to the review instead of attempting a start it cannot make. Attaching a
        # declaration to a start the service refuses would report the refusal as a connect failure.
        return provisional
    try:
        from marketplace import mcp_service

        declaration = mcp_service.preview(provisional)["declaration"]
    except Exception:
        return provisional
    return {**provisional, _PROBE_DECL_KEY: declaration}


def _stdio_connect_and_discover(
    provisional: dict, fence: _Fence | None = None
) -> tuple[list[dict], dict | None, str]:
    """Spawn pooled stdio MCP client, discover tools, return (cached, info, error).
    Uses the pooled client (Layer 3) so the first real tool call reuses this process.
    Returns (cached_tools, server_info_dict, error_string). error is empty on success.
    A cancelled fence stops it before the spawn and releases a process it spawned late.
    """
    client = None
    if fence is not None and fence.cancelled():
        return [], None, _CANCELLED_MSG
    # An edit of a stored connection is the user reconnecting it from the form, not the add dialog learning a new
    # server's length: it starts the stored record (and so needs the stored approval), and the saved record keeps its
    # own review. Only a new server is handed the probe's declaration.
    probing = _PROBE_DECL_KEY in provisional and not provisional.get("id")
    if not probing:
        pending = _consent_needed(provisional, starting=True)
        if pending:
            return [], None, _ConsentNeeded(pending)
    try:
        # A probe must not leave a process in the pool: its server answers one tool count and is closed here.
        client = _client_for(provisional, pooled=not probing)
    except (CommandNotFoundError, ConflictError) as e:
        return [], None, str(e)
    except (ValueError, RuntimeError) as e:
        # The service refuses a start it has no approval for with StartRefused, a RuntimeError naming the next step
        # ("needs your approval…"). That refusal is the save's answer, not a connect failure: the save path turns it
        # into a disabled record with the review offered, so it must keep the wording instead of a "Could not connect".
        return [], None, str(e)
    except TimeoutError as e:
        return [], None, str(e)

    if fence is not None and fence.cancelled():
        if probing:
            _close(client)
        else:
            release_from_pool(_stdio_cfg(provisional))
        return [], None, _CANCELLED_MSG

    try:
        info = client.server_info()
        raw = client.list_tools(timeout=_TOOLS_LIST_TIMEOUT_STDIO)
    except Exception as e:
        if probing:
            _close(client)
        return [], None, f"Could not list tools: {e}"
    # NOTE: a pooled client is owned by the pool — do NOT close it. A probe never is, and ends here.
    if probing:
        _close(client)

    if not raw:
        return [], None, "This server returned no tools"

    return _normalize_tools(raw), info, ""


def _close(client) -> None:
    close = getattr(client, "close", None)
    if close:
        try:
            close()
        except Exception:
            pass


def _add_or_update_stdio_async(entry: dict, skill_id: str, name: str,
                                 provisional: dict) -> dict:
    """Persist a 'connecting' stdio record immediately, spawn a background worker
    to complete the live connect + tool discovery. The UI polls for completion."""
    # Guard: if a worker is already connecting this same server, don't spawn another.
    existing = next((c for c in _load_connections() if c["id"] == skill_id), None)
    if existing and existing.get("connect_status") == _CONNECT_STATUS_CONNECTING:
        _log.info("[mcp] async connect already in progress for %s — skipping", skill_id)
        return {"ok": True, "id": skill_id, "name": name, "status": _CONNECT_STATUS_CONNECTING}
    conn = _build_connection_record(
        skill_id, name, entry.get("transport", "stdio"), provisional,
        "", "", [], enabled=False, connect_status=_CONNECT_STATUS_CONNECTING,
    )
    _carry_launch_fields(conn, provisional)
    with _MUTATION_LOCK:
        fence = _Fence(skill_id)
        _upsert_connection(conn)

    def _worker():
        try:
            cached, info, error = _stdio_connect_and_discover(_probe(provisional), fence)
        except Exception as e:
            _log.warning("[mcp] async connect worker crashed for %s: %s", skill_id, e)
            _mark_connect_failed(skill_id, f"unexpected error: {e}", fence)
            return
        if isinstance(error, _ConsentNeeded):
            _register_disabled_for_consent(skill_id, name, provisional, str(error), fence)
            _log.info("[mcp] async connect %s: saved disabled, needs approval", skill_id)
            return
        if error:
            _mark_connect_failed(skill_id, error, fence)
            return
        sv_name = (info or {}).get("name", "") or ""
        sv_ver = (info or {}).get("version", "") or ""
        # The placeholder record's name was a pre-connect guess (command
        # fallback, since server_info wasn't known yet). Now that it is,
        # upgrade to it unless the user gave an explicit name — same
        # fallback chain the sync/http paths use, just applied once the
        # background connect actually completes.
        final_name = (entry.get("name") or "").strip() or sv_name or name
        with _MUTATION_LOCK:
            if fence.cancelled():
                release_from_pool(_stdio_cfg(provisional))
                return
            connections = _load_connections()
            idx = next((i for i, c in enumerate(connections) if c["id"] == skill_id), None)
            if idx is None:
                _log.warning("[mcp] async connect: connection %s removed during connect", skill_id)
                return
            conn = _build_connection_record(skill_id, final_name, entry.get("transport", "stdio"),
                                             provisional, sv_name, sv_ver, cached, enabled=True)
            _carry_launch_fields(conn, provisional)
            connections[idx] = conn
            _save_connections(connections)
            _unregister(skill_id)
            _register(conn)
        _log.info("[mcp] async connect ok: %s (%d tools)", skill_id, len(cached))

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    _log.info("[mcp] async connect started: %s, name=%r", skill_id, name)
    return {"ok": True, "id": skill_id, "name": name, "status": _CONNECT_STATUS_CONNECTING}


def _keep_stored_where_unchanged(entry: dict, existing: dict) -> dict:
    """An edit form is filled from the masked hints the list returns, never from the stored values. A field the user
    left alone therefore comes back as exactly the hint we gave out, and saving it verbatim would replace a real
    secret with its mask. Put the stored value back wherever the submitted one is that stored value's own hint."""
    out = dict(entry)
    if existing.get("transport", "http") == "stdio":
        if out.get("command") == _command_hint(existing.get("command", "")):
            out["command"] = existing.get("command", "")
        old_args = list(existing.get("args") or [])
        old_hints = _args_hint(old_args)
        out["args"] = [
            old_args[i] if i < len(old_args) and a == old_hints[i] else a
            for i, a in enumerate(out.get("args") or [])
        ]
        old_env = existing.get("env") or {}
        out["env"] = {
            k: (old_env[k] if k in old_env and v == _mask_secret(str(old_env[k])) else v)
            for k, v in (out.get("env") or {}).items()
        }
    else:
        if out.get("url") == _url_hint(existing.get("url", "")):
            out["url"] = existing.get("url", "")
        old_headers = existing.get("extra_headers") or {}
        out["headers"] = {
            k: (old_headers[k] if k in old_headers and v == _mask_secret(str(old_headers[k])) else v)
            for k, v in (out.get("headers") or {}).items()
        }
    return out


def add_or_update(entry: dict) -> dict:
    """Connect live to an MCP server, discover tools, cache, and register.
    Returns: {ok, id, name, tool_count} or {ok: False, error: str}

    If `connection_id` is supplied, that record is updated in place (keeps the
    id stable on rename and lets the edit form leave secret fields blank to
    preserve what's already stored).
    """
    transport = entry.get("transport", "http")
    edit_id = (entry.get("connection_id") or "").strip()
    fence = entry.get("_fence") or (_Fence(edit_id) if edit_id else None)
    # When editing, look up the existing record so we can carry forward secrets
    # the user left blank (form never pre-fills full credentials).
    existing: dict | None = None
    if edit_id:
        existing = next((c for c in _load_connections() if c.get("id") == edit_id), None)
    if existing:
        entry = _keep_stored_where_unchanged(entry, existing)
    if existing and transport == "http":
        if not (entry.get("auth_value") or "").strip():
            entry = dict(entry)
            entry["auth_value"] = existing.get("auth_value", "")
        # Pass through headers whose value is empty/blank from a masked placeholder.
        cur_headers = dict(entry.get("headers") or {})
        old_headers = existing.get("extra_headers") or {}
        for k, v in list(cur_headers.items()):
            if not str(v).strip() and k in old_headers:
                cur_headers[k] = old_headers[k]
        entry["headers"] = cur_headers
        if not (entry.get("oauth_provider_id") or "").strip() and existing.get("oauth_provider_id"):
            entry["oauth_provider_id"] = existing["oauth_provider_id"]
    elif existing and transport == "stdio":
        cur_env = dict(entry.get("env") or {})
        old_env = existing.get("env") or {}
        for k, v in list(cur_env.items()):
            if not str(v).strip() and k in old_env:
                cur_env[k] = old_env[k]
        entry["env"] = cur_env
        # An edit changes what the form shows; it must not drop what the form can never show. Ownership, the prepared
        # launch and the server folder are not fields of the Edit dialog, so an edited record that lost them would be
        # a different server: its approval no longer matched (needs_approval) and `launch_deps: false` made the start
        # run uv on the host instead of the prepared venv. `cwd` is a script-folder setting the form also does not
        # carry, and it is part of the launch digest, so dropping it silently voided the approval too.
        entry = {**{k: existing[k] for k in ("plugin_id", "launch_deps", "server_dir") if existing.get(k)}, **entry}
        if existing.get("cwd") and not (entry.get("cwd") or "").strip():
            entry["cwd"] = existing["cwd"]

    if transport == "stdio":
        # The approval is only ever read from the stored record, never from the caller.
        entry = {k: v for k, v in entry.items() if k != "sandbox"}
        if existing and existing.get("sandbox"):
            entry["sandbox"] = existing["sandbox"]
        command = (entry.get("command") or "").strip()
        if not command:
            return {"ok": False, "error": "command is required for stdio transport"}
        provisional = {
            "transport": "stdio",
            "command": command,
            "args": list(entry.get("args", [])),
            "env": dict(entry.get("env", {})),
            "name": entry.get("name", "") or "",
        }
        # An edit reconnects the stored record, and the sandbox plans its container, deps folder and preparation from
        # that record's id (`mcp_service._start_key`, `plan_runtime`). Without it a prepared server's start raised
        # KeyError: 'id' — the reason a prepared server could not be reconnected from the form after its first stop.
        if edit_id:
            provisional["id"] = edit_id
        if entry.get("cwd"):
            provisional["cwd"] = entry["cwd"]
        _carry_launch_fields(provisional, entry)
    else:
        # Strip whitespace only — preserve the trailing slash. Some MCP servers
        # (e.g. Nabu) 307-redirect `/path` → `/path/` AND downgrade scheme on
        # the Location header, which loops httpx. Pass the URL exactly as the
        # user gave it; this matches GenericMCPClient's `self._url = cfg["url"]`
        # contract.
        url = entry.get("url", "").strip()
        if not url:
            return {"ok": False, "error": "URL is required"}
        # Strip whitespace from credentials and headers — pasted tokens often
        # carry trailing newlines/spaces that break header matching server-side.
        raw_headers = entry.get("headers") or {}
        clean_headers = {
            (str(k).strip()): (str(v).strip() if v is not None else "")
            for k, v in raw_headers.items()
            if str(k).strip()
        }
        clean_auth = (entry.get("auth_value") or "").strip()
        # HTTP headers must be latin-1 encodable per RFC 7230. Stray non-ASCII
        # codepoints (e.g. ○ ○ from a copy-paste of a UI status dot) cause
        # httpx to raise UnicodeEncodeError deep in the transport, surfacing as
        # an unhelpful "network:..." error. Reject up front with a precise hint.
        def _first_bad_char(s: str) -> str | None:
            for ch in s:
                if ord(ch) > 0xFF:
                    return ch
            return None
        bad = _first_bad_char(clean_auth)
        if bad:
            return {"ok": False, "error": f"Token contains a non-ASCII character ({bad!r}, U+{ord(bad):04X}). Re-paste the credential — it likely picked up a stray symbol."}
        for k, v in clean_headers.items():
            bad = _first_bad_char(k) or _first_bad_char(v)
            if bad:
                return {"ok": False, "error": f"Header '{k}' contains a non-ASCII character ({bad!r}, U+{ord(bad):04X}). Re-paste the value — it likely picked up a stray symbol."}
        provisional = {
            "transport": "http",
            "url": url,
            "auth_type": entry.get("auth_type", "none"),
            "auth_value": clean_auth,
            "extra_headers": clean_headers,
            "name": entry.get("name", "") or "",
            "oauth_provider_id": entry.get("oauth_provider_id", ""),
            # Informational only (HTTP transport doesn't spawn via command/args
            # the way stdio does) — kept so _is_workspace_mcp() can still
            # recognize a preset-spawned HTTP server like workspace-mcp after
            # the connection is saved and reloaded. Without this, only the
            # bare "url" survives (e.g. http://127.0.0.1:8080/mcp), which has
            # no "workspace-mcp" substring, so later tool-call failures fall
            # back to a generic "reconnect in Settings" message instead of the
            # real clickable Google auth link the server actually returned.
            "command": entry.get("command", "") or "",
            "args": list(entry.get("args", []) or []),
        }
        if provisional["auth_type"] == "oauth2" and not provisional["oauth_provider_id"]:
            return {"ok": False, "error": "OAuth flow has not completed — sign in first."}

    if entry.get("_dry_run"):
        _log.debug("[dry-run] START transport=%s", provisional.get("transport"))
        client = None
        try:
            client = _client_for(provisional, pooled=False)
            tools = client.list_tools()
            tool_count = len(tools)
            _log.debug("[dry-run] got %d tools, sample=%s", tool_count, tools[:2])
            auth_failed, probe_detail = _probe_tools_for_auth(
                client, tools, provisional.get("transport", "http"),
                auth_type=provisional.get("auth_type", "none"),
            )
            if auth_failed:
                _log.debug("[dry-run probe] auth failure confirmed: %s", probe_detail[:120])
                return {
                    "ok": False,
                    "error": _auth_failure_message(provisional),
                    "auth_probe_failed": True,
                    "probe_detail": probe_detail,
                    "tool_count": tool_count,
                }
            return {"ok": True, "tool_count": tool_count, "name": entry.get("name", "")}
        except OAuthRequiredError as e:
            return {
                "ok": False,
                "error": "This server requires OAuth authentication.",
                "oauth_required": True,
                "oauth_metadata_url": e.metadata_url,
                "mcp_url": provisional.get("url", ""),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if client is not None:
                close = getattr(client, "close", None)
                if close:
                    try:
                        close()
                    except Exception:
                        pass

    # ── HTTP connect (sync) ─────────────────────────────────────────────
    if transport == "http":
        try:
            client, final_provisional, fix_err = _connect_http_with_fixer(provisional)
        except OAuthRequiredError as e:
            return {
                "ok": False,
                "error": "This server requires OAuth authentication.",
                "oauth_required": True,
                "oauth_metadata_url": e.metadata_url,
                "mcp_url": provisional.get("url", ""),
            }
        if client is None:
            return {"ok": False, "error": fix_err}
        provisional = final_provisional
        try:
            info = client.server_info()
            server_name = info.get("name", "") or ""
            server_version = info.get("version", "")
        except Exception as e:
            _log.warning("[mcp] could not get server info: %s", e)
            server_name = ""
            server_version = ""
        name = (entry.get("name") or "").strip() or server_name or provisional.get("url") or "mcp"
        skill_id = _reuse_or_compute_skill_id(name, transport, edit_id)
        try:
            raw_tools = client.list_tools()
        except Exception as e:
            return {"ok": False, "error": f"Could not list tools: {e}"}
        if not raw_tools:
            return {"ok": False, "error": "This server returned no tools"}
        # workspace-mcp handles OAuth internally — the auth probe with synthetic
        # args would fail because no tool call works until OAuth completes.
        # Skip the probe for this server; the user can authenticate on first use.
        ws_check = {"command": entry.get("command", ""), "args": entry.get("args", []), "url": entry.get("url", "")}
        if not _is_workspace_mcp(ws_check):
            auth_failed, probe_detail = _probe_tools_for_auth(
                client, raw_tools, provisional.get("transport", "http"),
                auth_type=provisional.get("auth_type", "none"),
            )
            if auth_failed:
                _log.debug("[save probe] auth failure: %s", probe_detail[:120])
                return {
                    "ok": False,
                    "error": _auth_failure_message(provisional),
                    "auth_probe_failed": True,
                    "probe_detail": probe_detail,
                    "tool_count": len(raw_tools),
                }
        try:
            close = getattr(client, "close", None)
            if close:
                close()
        except Exception:
            pass
        cached_tools = _normalize_tools(raw_tools)
        conn = _build_connection_record(skill_id, name, transport, provisional,
                                         server_name, server_version, cached_tools)
        with _MUTATION_LOCK:
            if fence is not None and fence.cancelled():
                return {"ok": False, "error": _CANCELLED_MSG}
            _upsert_connection(conn)
            _unregister(skill_id)
            _register(conn)
        return {
            "ok": True,
            "id": skill_id,
            "name": name,
            "tool_count": len(cached_tools),
            "tool_compatibility": shared.MCP_TOOL_DIAGNOSTICS.get(skill_id),
        }

    # ── stdio connect ────────────────────────────────────────────────
    name = (entry.get("name") or "").strip() or provisional.get("command") or "mcp"
    sync = entry.get("_sync", False)

    # The add flow hands the first start to the setup stepper, so the user's Allow click is what starts the server.
    # Saving must not probe or spawn anything: store the record awaiting approval and return.
    if entry.get("defer_start"):
        skill_id = _reuse_or_compute_skill_id(name, transport, edit_id)
        with _MUTATION_LOCK:
            _register_disabled_for_consent_locked(skill_id, name, provisional,
                                                 "This server needs your approval before it can start.", fence)
        _log.info("[mcp] stdio server %s saved awaiting approval, start deferred to setup", skill_id)
        return {"ok": True, "id": skill_id, "name": name, "enabled": False,
                "connect_status": _CONNECT_STATUS_APPROVAL, "tool_count": 0}

    # Async path (UI — default): reuse transient records, return immediately.
    if not sync:
        skill_id = _reuse_or_compute_skill_id(name, transport, edit_id)
        return _add_or_update_stdio_async(entry, skill_id, name, provisional)

    # A server whose packages must be built is never probed on save (`_can_probe` is false for launch_deps). The
    # probe's copy has no stored id (the record is not persisted yet) and the sandbox start plans its runtime from that
    # id, so reaching it here fails with a bare KeyError instead of the review step. Store the record disabled with the
    # review offered; preparation and the first real start happen from that review.
    if provisional.get("launch_deps"):
        skill_id = _plugin_connection_id(entry.get("plugin_id", ""), name) if entry.get("plugin_id") \
            else _compute_skill_id(name, edit_id)
        with _MUTATION_LOCK:
            _register_disabled_for_consent_locked(skill_id, name, provisional,
                                                 "This server needs your approval before it can start.", fence)
            connections = _load_connections()
            idx = next((i for i, c in enumerate(connections) if c["id"] == skill_id), None)
            if idx is not None:
                connections[idx]["plugin_id"] = entry.get("plugin_id", "")
                _save_connections(connections)
        _log.info("[mcp] stdio server %s stored disabled, needs its package review", skill_id)
        return {"ok": True, "id": skill_id, "name": name, "enabled": False,
                "connect_status": _CONNECT_STATUS_APPROVAL, "tool_count": 0}

    # Sync path (plugin install / dry-run follow-up): always compute fresh.
    cached, info, error = _stdio_connect_and_discover(_probe(provisional), fence)
    if isinstance(error, _ConsentNeeded):
        skill_id = _compute_skill_id(name, edit_id)
        _register_disabled_for_consent(skill_id, name, provisional, str(error), fence)
        _log.info("[mcp] stdio server %s saved disabled, needs approval", skill_id)
        return {"ok": True, "id": skill_id, "name": name, "enabled": False,
                "connect_status": _CONNECT_STATUS_APPROVAL, "tool_count": 0}
    if error:
        return {"ok": False, "error": error}
    server_name = (info or {}).get("name", "") or ""
    server_version = (info or {}).get("version", "") or ""
    # Prefer the server's self-reported name over the bare command (e.g.
    # "npx"/"uvx" tell you nothing about which package actually ran) — same
    # fallback chain the http branch above already uses.
    name = (entry.get("name") or "").strip() or server_name or provisional.get("command") or "mcp"
    skill_id = _compute_skill_id(name, edit_id)
    conn = _build_connection_record(skill_id, name, transport, provisional,
                                     server_name, server_version, cached)
    _carry_launch_fields(conn, provisional)
    with _MUTATION_LOCK:
        if fence is not None and fence.cancelled():
            release_from_pool(_stdio_cfg(provisional))
            return {"ok": False, "error": _CANCELLED_MSG}
        pending = _consent_needed(conn, starting=True)
        if pending:
            _register_disabled_for_consent_locked(skill_id, name, provisional, pending, fence)
            return {"ok": True, "id": skill_id, "name": name, "enabled": False,
                    "connect_status": _CONNECT_STATUS_APPROVAL, "tool_count": 0}
        _upsert_connection(conn)
        _unregister(skill_id)
        _register(conn)
    return {
        "ok": True,
        "id": skill_id,
        "name": name,
        "tool_count": len(cached),
        "tool_compatibility": shared.MCP_TOOL_DIAGNOSTICS.get(skill_id),
    }


def _release_processes(conn: dict) -> None:
    if conn.get("transport") == "stdio":
        release_all_for(conn["id"], starting=True)  # started by the service, keyed with the connection id
        release_from_pool(_stdio_cfg(conn))  # a first save pools its client before the record has an id


def _owned_by_plugin(plugin_id: str) -> list[dict]:
    """Matched by the "plugin_id" field, falling back to the id-prefix convention for robustness."""
    prefix = f"plugin:{_escape_id_part(plugin_id)}:"
    return [c for c in _load_connections() if c.get("plugin_id") == plugin_id or c.get("id", "").startswith(prefix)]


def release_plugin_mcp_processes(plugin_id: str) -> None:
    """End a plugin's server processes and keep its connections, so a later call starts them again."""
    for conn in _owned_by_plugin(plugin_id):
        _release_processes(conn)


def remove(connection_id: str) -> dict:
    """Remove a connection — unregisters tools, deletes from config, and wipes
    any stored OAuth credentials so a later re-add starts clean."""
    with _MUTATION_LOCK:
        _bump_generation(connection_id)
        connections = _load_connections()
        removed = next((c for c in connections if c["id"] == connection_id), None)
        updated = [c for c in connections if c["id"] != connection_id]
        if len(updated) == len(connections):
            return {"ok": False, "error": "Connection not found"}
        _save_connections(updated)
        _unregister(connection_id)
    # Terminate the pooled stdio process (if any) outside the mutation lock.
    if removed:
        _release_processes(removed)
    # Wipe stored OAuth token/provider so a re-add re-authorizes fresh rather
    # than silently reusing a stale token (a frequent source of 401/403 after
    # the user "removed and re-added" a connection to fix auth).
    if removed and removed.get("oauth_provider_id"):
        try:
            from oauth import forget as _oauth_forget
            _oauth_forget(removed["oauth_provider_id"])
            _log.info("[mcp] wiped OAuth credentials for %s on remove", removed["oauth_provider_id"])
        except Exception as e:
            _log.warning("[mcp] could not wipe OAuth credentials on remove: %s", e)
    return {"ok": True}


# ── Plugin-owned MCP connections (Phase E, 2026-08-07 milestone, decision #5) ─
# A marketplace plugin's .mcp.json declares one or more MCP servers; each one
# maps onto exactly the same connection-record model a manually-added MCP
# connection uses (decision #5 — no new mechanism). The only new concept is
# ownership: a plugin-derived id (f"plugin:{plugin_id}:{server_name}") plus a
# "plugin_id" field on the record, so uninstall (marketplace.installer.
# _teardown_plugin_mcp) can find and remove exactly the connections a given
# plugin created, and a future UI can render "X (from {plugin_id} plugin)".

def _escape_id_part(s: str) -> str:
    """Percent-encode '%' and ':' so a colon embedded in plugin_id or
    server_name can never be mistaken for the connection id's own field
    separator (fix #7, 2026-08-07 milestone adversarial review of Increment
    3): server_name is an arbitrary key set by any third-party plugin
    author's .mcp.json and could contain a literal ':', which — joined
    unescaped — could collide with a DIFFERENT (plugin_id, server_name) pair
    (e.g. plugin_id="foo", server_name="bar:baz" vs. plugin_id="foo:bar",
    server_name="baz" both naively join to "plugin:foo:bar:baz"). Escaping
    '%' first (before ':') makes the encoding unambiguous/reversible in
    principle, even though we never need to decode it in practice — the id
    is only ever compared for equality, never parsed apart."""
    return s.replace("%", "%25").replace(":", "%3A")


def _plugin_connection_id(plugin_id: str, server_name: str) -> str:
    return f"plugin:{_escape_id_part(plugin_id)}:{_escape_id_part(server_name)}"


# Overall wall-clock budget for a plugin's self-contained MCP server to
# spawn + initialize + complete tool-discovery/auth probing (fix #4,
# 2026-08-07 milestone adversarial review): add_or_update applies a 30s
# timeout per RPC but no overall connect deadline, so a slow first-run `npx`
# package fetch plus several sequential probes could otherwise block the
# install HTTP request for minutes. Scaled to comfortably exceed one slow
# RPC (30s) plus a couple of probe round-trips without making a genuinely
# broken server hang the request forever.
_PLUGIN_MCP_CONNECT_TIMEOUT_S = 60


def _call_with_timeout(func, timeout: float):
    """Run `func` (no-args callable) in a worker thread with a bounded
    wall-clock deadline. Raises concurrent.futures.TimeoutError if it hasn't
    finished by then.

    Note: Python threads cannot be forcibly killed — on timeout the worker
    keeps running in the background until it naturally returns; we simply
    stop waiting for it. shutdown(wait=False) below only avoids blocking the
    caller on that stray thread, it does not cancel it.
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(func)
        return future.result(timeout=timeout)
    finally:
        pool.shutdown(wait=False)


def _build_disabled_connection(
    conn_id: str, display_name: str, transport: str, provisional: dict, plugin_id: str, **extra
) -> dict:
    """Build a disabled placeholder connection record.

    Shared by register_plugin_mcp_server's missing-secrets branch, its
    connect-failure branch, and its connect-timeout branch, so the field set
    for a disabled plugin connection can't drift apart again (fix #8,
    2026-08-07 milestone adversarial review of Increment 3: the connect_error
    branch had silently dropped auth_type/auth_value/extra_headers that both
    the missing_secrets branch and add_or_update itself always set on an
    http-transport record).

    `extra` carries whichever of missing_secrets=[...] or
    connect_error="..." applies to this call site.
    """
    conn = {
        "id": conn_id,
        "name": display_name,
        "transport": transport,
        "enabled": False,
        "cached_tools": [],
        "plugin_id": plugin_id,
        **extra,
    }
    if transport == "stdio":
        conn["command"] = provisional.get("command", "")
        conn["args"] = provisional.get("args", [])
        conn["env"] = provisional.get("env", {})
        if provisional.get("cwd"):
            conn["cwd"] = provisional["cwd"]
        _carry_launch_fields(conn, provisional)
    else:
        conn["url"] = provisional.get("url", "")
        conn["auth_type"] = provisional.get("auth_type", "none")
        conn["auth_value"] = provisional.get("auth_value", "")
        conn["extra_headers"] = provisional.get("headers", {})
    return conn


def _upsert_raw_connection(conn: dict) -> None:
    """Insert-or-replace a fully-built connection record verbatim — no live
    connect/probe. Used for the "pending" (missing-secret) and "connect
    failed" cases below, where add_or_update's live probe must NOT run
    (missing-secret case: it would spawn the process with a broken/literal
    placeholder value; failed case: it already failed once, no point retrying
    synchronously here)."""
    with _MUTATION_LOCK:
        connections = _load_connections()
        idx = next((i for i, c in enumerate(connections) if c["id"] == conn["id"]), None)
        if idx is not None:
            connections[idx] = conn
        else:
            connections.append(conn)
        _save_connections(connections)


def register_plugin_mcp_server(
    plugin_id: str, server_name: str, provisional: dict, missing_secrets: list[str] | None = None
) -> dict:
    """Register (or update) one MCP connection declared by a marketplace
    plugin's .mcp.json.

    `provisional` is shaped like add_or_update's own `entry` param — either
    {"transport": "stdio", "command", "args", "env"} or {"transport": "http",
    "url", "auth_type", "auth_value", "headers"} — the same normalized shape
    mcp.normalizer._parse_server_entry() produces (decision #5: reuse the
    existing connection model + parser, don't invent a new schema).

    The connection id is deterministic (`plugin:{plugin_id}:{server_name}`)
    so it's addressable across installs and distinguishable from user-added
    connections; the record also carries an explicit "plugin_id" field so
    ownership doesn't depend on parsing the id (belt-and-suspenders for a
    future UI/teardown).

    `missing_secrets`: names of {PLACEHOLDER}-style env vars / header values
    the plugin's manifest declares but that have no resolved value yet (no
    consent-dialog secret collection exists until Increment 4). When
    non-empty, the connection is persisted DISABLED with empty cached_tools
    and nothing is spawned — add_or_update's live-connect probe would
    otherwise try to launch the command with the literal "{PLACEHOLDER}"
    string as an env value. Returns {"ok": True, "id", "enabled": False,
    "missing_secrets": [...]}.

    Otherwise (self-contained server, decision #5's "no secret needed"
    case), delegates straight to add_or_update with connection_id pinned to
    the deterministic id — this goes through the EXACT same live-connect /
    tool-discovery / bundled-Node-PATH-resolution path
    (stdio_client.ensure_bundled_node_on_path) that a manually-added
    connection uses (decision #6). On failure (e.g. command not found,
    network error), the plugin's install must not fail just because its MCP
    server couldn't spawn — a disabled placeholder connection recording the
    error is persisted instead of raising, so the plugin's other
    capabilities (skills/commands) stay available. Returns
    {"ok": False, "id", "error"} in that case.
    """
    conn_id = _plugin_connection_id(plugin_id, server_name)
    transport = provisional.get("transport", "stdio")
    display_name = provisional.get("name") or server_name

    refusal = _launch_policy_error(provisional) if transport == "stdio" else ""
    if refusal:
        conn = _build_disabled_connection(
            conn_id, display_name, transport, provisional, plugin_id,
            connect_error=refusal,
        )
        _upsert_raw_connection(conn)
        _log.warning("[mcp] plugin %s: server %r not started: blocked by policy", plugin_id, server_name)
        return {"ok": False, "id": conn_id, "error": refusal}

    if missing_secrets:
        conn = _build_disabled_connection(
            conn_id, display_name, transport, provisional, plugin_id,
            missing_secrets=list(missing_secrets),
        )
        _upsert_raw_connection(conn)
        _log.info("[mcp] plugin %s: server %r pending secrets %s — registered disabled",
                   plugin_id, server_name, missing_secrets)
        return {"ok": True, "id": conn_id, "enabled": False, "missing_secrets": list(missing_secrets)}

    if transport == "stdio" and provisional.get("launch_deps"):
        # A server whose packages must be built is never probed on save (`_can_probe` is false for launch_deps). There
        # is nothing to learn yet, and the probe would be a start of a record that has no stored id: the sandbox start
        # plans its runtime from that id. Store it disabled with the review offered instead; preparation and the first
        # real start happen from that review.
        conn = _build_connection_record(
            conn_id, display_name, transport, provisional, "", "", [],
            enabled=False, connect_status=_CONNECT_STATUS_APPROVAL,
        )
        conn["connect_error"] = "This server needs your approval before it can start."
        conn["plugin_id"] = plugin_id
        _carry_launch_fields(conn, provisional)
        _upsert_raw_connection(conn)
        _log.info("[mcp] plugin %s: server %r registered disabled, needs its package review", plugin_id, server_name)
        return {"ok": True, "id": conn_id, "name": display_name, "enabled": False,
                "connect_status": _CONNECT_STATUS_APPROVAL, "tool_count": 0}

    fence = _Fence(conn_id)
    entry = {"connection_id": conn_id, "name": display_name, "transport": transport, "_sync": True, "_fence": fence}
    # The provisional is rebuilt from the plugin's manifest on every register, so carry the fields add_or_update's
    # edit path carries forward: a connect-failure record must keep its ownership and prepared launch, or the next
    # review sees a server with a different identity and a different approval.
    if transport == "stdio":
        entry["command"] = provisional.get("command", "")
        entry["args"] = provisional.get("args", [])
        entry["env"] = provisional.get("env", {})
        if provisional.get("cwd"):
            entry["cwd"] = provisional["cwd"]
        entry["plugin_id"] = plugin_id
        if provisional.get("server_dir"):
            entry["server_dir"] = provisional["server_dir"]
        if provisional.get("launch_deps"):
            entry["launch_deps"] = provisional["launch_deps"]
    else:
        entry["url"] = provisional.get("url", "")
        entry["auth_type"] = provisional.get("auth_type", "none")
        entry["auth_value"] = provisional.get("auth_value", "")
        entry["headers"] = provisional.get("headers", {})

    # Fix #4 (2026-08-07 milestone adversarial review): add_or_update's live
    # stdio spawn + initialize + tool-discovery probe has per-RPC timeouts
    # (30s each) but no overall connect deadline — a slow first-run `npx`
    # package fetch plus multiple sequential probes could otherwise block
    # this install HTTP request for minutes. Bound the whole call; treat a
    # timeout exactly like any other connect failure below.
    try:
        result = _call_with_timeout(lambda: add_or_update(entry), _PLUGIN_MCP_CONNECT_TIMEOUT_S)
    except concurrent.futures.TimeoutError:
        with _MUTATION_LOCK:
            _bump_generation(conn_id)
        result = {
            "ok": False,
            "error": f"connection attempt timed out after {_PLUGIN_MCP_CONNECT_TIMEOUT_S}s",
        }

    if not result.get("ok"):
        _log.warning("[mcp] plugin %s: server %r failed to connect: %s",
                      plugin_id, server_name, result.get("error"))
        conn = _build_disabled_connection(
            conn_id, display_name, transport, provisional, plugin_id,
            connect_error=result.get("error", ""),
        )
        _upsert_raw_connection(conn)
        return {"ok": False, "id": conn_id, "error": result.get("error", "")}

    # add_or_update succeeded and persisted its own record — tag ownership
    # metadata on top of it (add_or_update has no param for arbitrary extra
    # fields on the record it builds). Fix #9 (2026-08-07 milestone
    # adversarial review): a concurrent remove() of this connection id
    # between add_or_update's own save and this stamp step deleted the
    # record out from under us — report a real failure instead of a phantom
    # "ok: True" for a connection that no longer exists. Shared with
    # complete_pending_secrets via _restamp_connection_after_add_or_update
    # (cleanup #7).
    restamp = _restamp_connection_after_add_or_update(conn_id, plugin_id)
    if not restamp.get("ok"):
        return {
            "ok": False, "id": conn_id,
            "error": "connection was removed concurrently during registration",
        }
    return {"ok": True, "id": conn_id, "enabled": True, "tool_count": result.get("tool_count", 0)}


def remove_plugin_mcp_servers(plugin_id: str) -> list[str]:
    """Remove every mcp_connections entry owned by `plugin_id` (matched by the
    "plugin_id" field, falling back to the id-prefix convention for
    robustness). Delegates to remove() per connection so process teardown
    (release_from_pool), tool deregistration (_unregister), config
    persistence, and OAuth-credential wiping all go through the exact same
    path a user-initiated single-connection delete uses (decision #9)
    instead of a second, drifting teardown implementation.

    Fix #5 (2026-08-07 milestone adversarial review): each remove() call is
    isolated in its own try/except — a failure removing connection 2-of-3
    used to abort the whole batch, leaving 3 unreached and un-removed with
    no record anywhere that could ever re-target it for cleanup. Now every
    owned connection gets an independent removal attempt; failures are
    logged with the specific connection id + error so they're attributable,
    not folded into one generic "teardown failed" message.

    Returns the list of connection ids that were actually removed (never
    includes ids that failed to remove)."""
    owned = [c["id"] for c in _owned_by_plugin(plugin_id)]
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    for conn_id in owned:
        try:
            result = remove(conn_id)
        except Exception as exc:
            failed.append((conn_id, str(exc)))
            continue
        if result.get("ok"):
            removed.append(conn_id)
        else:
            failed.append((conn_id, result.get("error", "unknown error")))
    if failed:
        _log.warning(
            "[mcp] plugin %s: %d of %d owned connection(s) failed to remove during teardown: %s",
            plugin_id, len(failed), len(owned),
            "; ".join(f"{cid} ({err})" for cid, err in failed),
        )
    return removed


# ── Secret completion for a pending plugin connection (Increment 4b,
# 2026-08-07 milestone) — fills in the judgment-call gap Increment 3 left
# open: "Increment 4 (secret-collection dialog) is expected to fill in the
# missing env value, flip enabled: true, and re-probe — likely by calling
# add_or_update with the completed env and the same pinned connection_id."

# Single combined pattern so _substitute_placeholder can substitute in ONE
# pass over the ORIGINAL value string (see that function's docstring for why
# this matters — the same finding/fix pattern already applied to
# marketplace.commands.expand_command's $ARGUMENTS/positional re-scan bug).
# The bash-form alternative (`\$\{VAR\}` / `\$\{VAR:-default\}`) is listed
# FIRST: at any position where the input actually contains "${VAR}", the
# leading "$" means only the bash alternative can match starting there at
# all (the bare-brace alternative requires "{" as its very first character,
# which is the character at the NEXT position, not this one) — so ordering
# doesn't create ambiguity, but bash-first is kept anyway to make the
# "more specific form wins" intent explicit and self-documenting. Verified
# directly (see tests/mcp/test_manager.py's substitute_placeholder combined-
# regex tests): a bare "${VAR}" with no default is matched and replaced in
# full by the bash alternative, never partially matched by the bare-brace
# one.
_COMBINED_PLACEHOLDER_RE = re.compile(
    r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|\{([A-Za-z_][A-Za-z0-9_]*)\}'
)


def _substitute_placeholder(value, values: dict[str, str]):
    """Replace every '{varName}' or bash-parameter-expansion '${varName}' /
    '${varName:-default}' occurrence in `value` with its collected value —
    the exact same substring-replace mcp_add_modal.js's resolvePlaceholders()
    does client-side for a manually-added connection's {placeholder} fields,
    so a plugin-declared secret and a hand-typed one resolve identically.
    Non-string values (e.g. a list already normalized upstream) pass through
    unchanged.

    Fix (pre-existing bug, adversarial review of this milestone's gap-2 fix):
    the previous implementation ran the bash-form regex over the WHOLE
    string first, then looped `for var_name, val in values.items(): out =
    out.replace(...)` on the same growing `out` string — sequential,
    multi-pass substitution. If one secret's resolved VALUE itself contained
    literal text shaped like "{OTHER_VAR}" or "${OTHER_VAR}"/
    "${OTHER_VAR:-default}", a later iteration of that same loop (or the
    bash-regex pass, if it ran after) could re-scan and corrupt the
    already-substituted value — e.g. values={'KEY1': 'abc{KEY2}xyz',
    'KEY2': 'realsecretvalue'}, substitute('${KEY1:-}', values) produced
    'abcrealsecretvaluexyz' (KEY1's literal value corrupted) instead of the
    correct 'abc{KEY2}xyz' (KEY1's resolved value, verbatim, brace-text and
    all). A SINGLE re.sub() pass over the ORIGINAL `value` string — exactly
    the pattern already used for commands.expand_command's $ARGUMENTS/
    positional re-scan bug — makes this impossible: the replacement text
    (a looked-up value) is never rescanned as part of the same substitution
    pass, and the result is order-independent (values.items() iteration
    order plays no role at all).

    A variable name with no entry in `values` is left as-is (the full
    matched span, "{VAR}" or "${VAR}"/"${VAR:-default}", untouched) — same
    behavior as before this fix."""
    if not isinstance(value, str):
        return value

    def _repl(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return values.get(name, m.group(0))

    return _COMBINED_PLACEHOLDER_RE.sub(_repl, value)


def _mask_secrets_in_text(text: str, values: dict[str, str]) -> str:
    """Replace any raw secret value (from a completion `values` dict) that
    appears verbatim in `text` with its masked form (matches _mask_secret's
    own bullet+last-4 convention, used everywhere else in this file that a
    secret is surfaced to the UI).

    Fix #1 (HIGH — credential leak, 2026-08-07 milestone adversarial review):
    complete_pending_secrets substitutes real secret values into
    entry["url"]/["env"]/["args"]/etc. BEFORE attempting to connect. If that
    connect attempt fails, the error message can embed the now-resolved
    value verbatim (e.g. GenericMCPClient's "...is the server running at
    {url}?" messages, where the url carries a resolved ?api_key={KEY} query
    param). Unlike auth_value/env/headers — which are masked before they
    ever reach the UI — connect_error was stored/returned unmasked and the
    frontend renders it directly as textContent. This scrubs every
    non-blank submitted value out of the message generically, so it isn't
    tied to any one transport/field.
    """
    out = text
    for v in values.values():
        if v:
            out = out.replace(v, _mask_secret(v))
    return out


def _restamp_connection_after_add_or_update(
    connection_id: str, plugin_id: str | None, clear_fields: tuple[str, ...] = ()
) -> dict:
    """Reload connections, find the record `add_or_update` just built/saved
    for `connection_id`, stamp `plugin_id` back onto it (add_or_update has
    no param for that field), and drop any of `clear_fields` left over from
    before this record was replaced (e.g. a stale missing_secrets/
    connect_error from the pending state).

    Returns {"ok": True} on success, or {"ok": False, "error": ...} if the
    record was removed concurrently between add_or_update's own save and
    this stamp step (fix #9, Increment 3's adversarial review).

    Shared by register_plugin_mcp_server and complete_pending_secrets so
    this reload/find/stamp/clear/save dance can't drift apart between the
    two call sites again — cleanup #7 (2026-08-07 milestone adversarial
    review): the two copies had already diverged subtly (one stamped
    plugin_id unconditionally, the other guarded with `if plugin_id:`).
    """
    with _MUTATION_LOCK:
        connections = _load_connections()
        idx = next((i for i, c in enumerate(connections) if c.get("id") == connection_id), None)
        if idx is None:
            return {"ok": False, "error": "connection was removed concurrently"}
        if plugin_id:
            connections[idx]["plugin_id"] = plugin_id
        for field in clear_fields:
            connections[idx].pop(field, None)
        _save_connections(connections)
    return {"ok": True}


def complete_pending_secrets(connection_id: str, values: dict[str, str]) -> dict:
    """Fill in previously-missing secret values for a disabled/pending plugin
    MCP connection, then really connect it.

    Two independent unresolved-secret conventions are honored, mirroring
    marketplace.installer._missing_secrets_for_server's detection exactly so
    completion inverts detection symmetrically:
      1. {PLACEHOLDER}-style template syntax still present in a declared
         value — resolved via _substitute_placeholder.
      2. The "declared as an empty string" convention — if a field's stored
         value is "" and its key matches one of the collected `values` names,
         that value is used directly (no substring to substitute against).

    Before touching anything, every name in the connection's own
    `missing_secrets` list must have a non-blank entry in `values` (fix #2,
    2026-08-07 milestone adversarial review) — otherwise a blank submission
    could, via add_or_update's own "blank field preserves existing value"
    merge behavior, re-persist the ORIGINAL unresolved placeholder literal
    as if it had been resolved (missing_secrets cleared, enabled: true) with
    no diagnostic trail that nothing was actually fixed. That failure path
    returns without calling add_or_update and without touching the stored
    record at all.

    On success: delegates to add_or_update with connection_id pinned to the
    existing id (same live-connect/tool-discovery path a manually-added
    connection uses), then re-stamps plugin_id onto the fresh record
    add_or_update built and clears missing_secrets/connect_error via
    _restamp_connection_after_add_or_update (shared with
    register_plugin_mcp_server's own post-add_or_update stamp step).

    On failure: the connection is left disabled with an updated
    connect_error (with any raw secret values scrubbed out of it — fix #1)
    — plugin_id (ownership metadata) is explicitly preserved so the plugin
    can still be uninstalled or the user can retry later; it must never be
    silently dropped just because a connect attempt failed.
    """
    connections = _load_connections()
    conn = next((c for c in connections if c.get("id") == connection_id), None)
    if conn is None:
        return {"ok": False, "error": "Connection not found"}

    plugin_id = conn.get("plugin_id")
    transport = conn.get("transport", "stdio")
    values = values or {}

    required = conn.get("missing_secrets") or []
    blank_or_missing = [name for name in required if not (values.get(name) or "").strip()]
    if blank_or_missing:
        return {
            "ok": False,
            "error": "Missing value(s) for: " + ", ".join(blank_or_missing),
        }

    entry = {"connection_id": connection_id, "name": conn.get("name", ""), "transport": transport, "_sync": True}
    if transport == "stdio":
        env = {}
        for k, v in (conn.get("env") or {}).items():
            env[k] = values.get(k, "") if v == "" and k in values else _substitute_placeholder(v, values)
        entry["command"] = _substitute_placeholder(conn.get("command", ""), values)
        entry["args"] = [_substitute_placeholder(a, values) for a in (conn.get("args") or [])]
        entry["env"] = env
    else:
        headers = {}
        for k, v in (conn.get("extra_headers") or {}).items():
            headers[k] = values.get(k, "") if v == "" and k in values else _substitute_placeholder(v, values)
        entry["url"] = _substitute_placeholder(conn.get("url", ""), values)
        entry["auth_type"] = conn.get("auth_type", "none")
        entry["auth_value"] = _substitute_placeholder(conn.get("auth_value", ""), values)
        entry["headers"] = headers
        if conn.get("oauth_provider_id"):
            entry["oauth_provider_id"] = conn["oauth_provider_id"]

    result = add_or_update(entry)

    if not result.get("ok"):
        # Fix #1: never persist/return a raw secret value embedded in a
        # connect-failure message verbatim.
        masked_error = _mask_secrets_in_text(result.get("error", ""), values)
        with _MUTATION_LOCK:
            conns2 = _load_connections()
            idx = next((i for i, c in enumerate(conns2) if c.get("id") == connection_id), None)
            if idx is not None:
                conns2[idx]["connect_error"] = masked_error
                if plugin_id:
                    conns2[idx]["plugin_id"] = plugin_id
                _save_connections(conns2)
        return {"ok": False, "error": masked_error}

    restamp = _restamp_connection_after_add_or_update(
        connection_id, plugin_id, clear_fields=("missing_secrets", "connect_error")
    )
    if not restamp.get("ok"):
        # Mirrors register_plugin_mcp_server's own race handling: a
        # concurrent remove() between add_or_update's save and this stamp
        # step deleted the record out from under us.
        return {
            "ok": False,
            "error": "connection was removed concurrently during secret completion",
        }

    return {"ok": True, "id": connection_id, "tool_count": result.get("tool_count", 0)}


def connect_after_preparation(connection_id: str) -> dict:
    """Start a stored stdio server whose packages were just prepared and register the tools it returns.

    Preparing builds `deps/` and stores the baseline; it never starts the server, so a connection approved through the
    review step stayed disabled with no tools until this ran. This is the same background connect the Edit form does
    (`add_or_update`'s async stdio path), rebuilt from the stored record: the approval, the baseline and the launch
    fields are read back from it, never taken from a caller. Only a current approval may connect — without one the
    start is refused and the row keeps asking for the review."""
    from marketplace import mcp_service

    conn = next((c for c in _load_connections() if c.get("id") == connection_id), None)
    if conn is None or conn.get("transport") != "stdio":
        return {"ok": False, "error": "Connection not found"}
    if not (mcp_service.approval_is_current(conn) or mcp_service.has_host_consent(conn)):
        return {"ok": False, "error": "This server needs your approval before it can start."}
    if conn.get("connect_status") == _CONNECT_STATUS_CONNECTING:
        return {"ok": True, "id": connection_id, "status": _CONNECT_STATUS_CONNECTING}
    provisional = {
        "transport": "stdio",
        "command": conn.get("command", ""),
        "args": list(conn.get("args") or []),
        "env": dict(conn.get("env") or {}),
        "name": conn.get("name", "") or "",
    }
    if conn.get("cwd"):
        provisional["cwd"] = conn["cwd"]
    # Carry the fields a rebuilt record must keep: plugin ownership, the prepared launch, and the stored sandbox
    # approval/baseline. Without them add_or_update would re-probe an unprepared server and drop its ownership.
    _carry_launch_fields(provisional, conn)
    entry = {"connection_id": connection_id, "_sync": False, **provisional}
    return add_or_update(entry)


def health_check(connection_id: str) -> dict:
    """Ping one MCP server. Returns {ok, latency_ms} or {ok: False, error}.

    Writes the result back to the connection record (connect_status +
    connect_error) so that mcp_connection_status and the Settings dots
    reflect live liveness rather than a stale enabled flag. The enabled
    flag is never changed — a temporarily-down server is not a setup
    problem.
    """
    connections = _load_connections()
    conn = next((c for c in connections if c["id"] == connection_id), None)
    if not conn:
        return {"ok": False, "error": "Connection not found"}
    t0 = time.monotonic()
    pooled = conn.get("transport") == "stdio"
    client = None
    try:
        client = _client_for(conn)
        client.server_info()
        latency_ms = int((time.monotonic() - t0) * 1000)
        _mark_health_result(connection_id, ok=True)
        return {"ok": True, "latency_ms": latency_ms}
    except Exception as e:
        err = str(e)
        _mark_health_result(connection_id, ok=False, error=err)
        if pooled:
            # A server that failed its ping is not kept for the next caller; the next start spawns a fresh one.
            from mcp.stdio_client import release_all_for
            release_all_for(connection_id)
        return {"ok": False, "error": err}
    finally:
        # A stdio server's process belongs to the pool: closing it here would kill it under any other caller using it.
        if client is not None and not pooled:
            close = getattr(client, "close", None)
            if close:
                close()


def _mark_health_result(connection_id: str, ok: bool, error: str = "") -> None:
    """Write a health-check result back to the connection record.

    Unlike _mark_connect_failed (which fires during initial connect and
    disables the connection), this only updates connect_status and
    connect_error — it never flips enabled. A connection that was
    successfully set up stays enabled even if the server is temporarily
    down; the status fields reflect liveness so mcp_connection_status
    and the Apps dot stop claiming "Ready" when the server is dead.

    On recovery (ok=True), clears connect_error and sets connect_status
    to "healthy" so the UI can distinguish "just came back" from "was
    never down".
    """
    with _MUTATION_LOCK:
        connections = _load_connections()
        idx = next((i for i, c in enumerate(connections) if c["id"] == connection_id), None)
        if idx is None:
            return
        if ok:
            connections[idx]["connect_status"] = _CONNECT_STATUS_HEALTHY
            connections[idx].pop("connect_error", None)
        else:
            connections[idx]["connect_status"] = _CONNECT_STATUS_FAILED
            connections[idx]["connect_error"] = error
            _record_runtime_finding(connections[idx], error)
        _save_connections(connections)


def _mask_secret(s: str) -> str:
    """Return a masked preview safe to render — never leak full secrets to the UI."""
    if not s:
        return ""
    if len(s) <= 4:
        return "•" * len(s)
    return "•" * 8 + s[-4:]


def _auth_value_hint(auth_type: str, auth_value: str) -> str:
    """Build a non-secret hint the edit form can show as a placeholder.

    For 'basic' (email:token) we keep the email visible and mask only the token —
    the email isn't a credential and pre-filling it saves the user from re-typing.
    """
    if not auth_value:
        return ""
    if auth_type == "basic" and ":" in auth_value:
        email, token = auth_value.split(":", 1)
        return f"{email}:{_mask_secret(token)}"
    return _mask_secret(auth_value)


def _url_hint(url: str) -> str:
    """Mask any query-string credentials in a URL for safe UI display.

    A plugin's .mcp.json may declare `url: "https://host/mcp?api_key={API_KEY}"`;
    after complete_pending_secrets substitutes the real key in, the stored url
    carries the plaintext credential as a query param. Mask the value of any
    query param whose name looks secret-bearing (key/token/secret/auth/pass) —
    same bullet+last-4 convention as _mask_secret — while leaving the
    non-secret parts of the URL (scheme, host, path, non-secret params) intact
    so the UI can still show "https://host/mcp?api_key=••••••••wxyz". A URL
    with no secret-shaped params passes through masked as a whole only if it
    itself looks like a bare credential (no scheme/path) — otherwise verbatim.
    """
    if not url:
        return ""
    from urllib.parse import urlsplit, parse_qsl, urlencode, urlunsplit
    parts = urlsplit(url)
    if not parts.query:
        return url
    secret_name_fragments = ("key", "token", "secret", "auth", "pass", "credential")
    masked_pairs = []
    changed = False
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        lk = k.lower()
        if any(frag in lk for frag in secret_name_fragments) and v:
            masked_pairs.append((k, _mask_secret(v)))
            changed = True
        else:
            masked_pairs.append((k, v))
    if not changed:
        return url
    new_query = urlencode(masked_pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _command_hint(command: str) -> str:
    """Mask a stdio command for safe UI display. The command itself (e.g.
    'npx', 'python') is almost never secret, but a plugin could in principle
    declare `command: "{SECRET_EXE}"`; mask the whole token to be safe — the
    UI only needs a hint, not the runnable string."""
    if not command:
        return ""
    if "{" in command or "}" in command or "$" in command:
        return _mask_secret(command)
    return command


def _args_hint(args: list) -> list:
    """Mask each arg that may carry a substituted secret. A plugin may declare
    args: ["--api-key", "{API_KEY}"]; after completion the stored args carry
    the plaintext key at the same index. Mask any arg whose PREVIOUS sibling
    looks like a secret flag (--*-key/--token/--secret/--password/--auth),
    plus any arg that itself still contains placeholder syntax. Non-secret
    args (paths, flags, package names) pass through verbatim so the UI can
    still render a useful command preview."""
    if not args:
        return []
    secret_flag_fragments = ("key", "token", "secret", "password", "pass", "auth", "credential")
    out: list[str] = []
    prev_flag_looks_secret = False
    for a in args:
        a_str = str(a)
        if prev_flag_looks_secret and a_str:
            out.append(_mask_secret(a_str))
        elif ("{" in a_str or "}" in a_str or "${" in a_str) and a_str:
            out.append(_mask_secret(a_str))
        else:
            out.append(a_str)
        prev_flag_looks_secret = (
            a_str.startswith("-") and any(frag in a_str.lower() for frag in secret_flag_fragments)
        )
    return out


def list_with_status() -> list[dict]:
    """Return all connections, with every field that may carry a substituted
    secret masked. Does not probe servers — use the /health endpoint for live
    status.

    Fix (PR #10 review, HIGH — credential leak): list_with_status() previously
    returned `command`, `args`, and `url` UNMASKED while masking env/auth_value/
    extra_headers. complete_pending_secrets substitutes real secret values into
    command/args/url (e.g. `args: ["--api-key", "{API_KEY}"]` →
    `args: ["--api-key", "sk-real-key"]`), so GET /api/config/mcp leaked the
    plaintext credential to any caller. Now: command → _command_hint, args →
    _args_hint (masks the value following a --*-key/--token/etc. flag), and
    url → _url_hint (masks the value of any ?api_key=/&token=/etc. query param).
    The raw fields are no longer returned at all — callers that need the
    runnable values must go through add_or_update's own save path, not this
    read endpoint.
    """
    out = []
    for conn in _load_connections():
        compatibility = shared.MCP_TOOL_DIAGNOSTICS.get(conn["id"])
        if compatibility is None:
            issues: list[dict[str, str]] = []
            usable = 0
            occupied: set[str] = set()
            seen_raw_names: set[str] = set()
            for tool in conn.get("cached_tools", []):
                raw_name = tool.get("name", "") if isinstance(tool, dict) else ""
                try:
                    if not isinstance(tool, dict):
                        raise ToolCompatibilityError("tool definition must be an object")
                    if not isinstance(raw_name, str):
                        raise ToolCompatibilityError("MCP tool name must be a string")
                    if raw_name in seen_raw_names:
                        raise ToolCompatibilityError(f"duplicate MCP tool name {raw_name!r}")
                    schema = tool.get("input_schema", {"type": "object", "properties": {}})
                    project_json_schema(schema)
                    alias = gateway_tool_alias(conn["id"], raw_name, existing_names=occupied)
                    occupied.add(alias)
                    seen_raw_names.add(raw_name)
                    usable += 1
                except (AttributeError, ToolCompatibilityError) as exc:
                    issues.append({"tool": str(raw_name or "<unnamed>")[:128], "reason": str(exc)[:240]})
            compatibility = _compatibility_report(len(conn.get("cached_tools", [])), usable, issues)
        row = {
            "id": conn["id"],
            "name": conn["name"],
            "transport": conn.get("transport", "http"),
            "enabled": conn.get("enabled", True),
            "tool_count": len(conn.get("cached_tools", [])),
            "tools": [
                t.get("name", "") for t in conn.get("cached_tools", [])
                if isinstance(t, dict)
            ],
            "connected": None,
            "tool_compatibility": compatibility,
        }
        if conn.get("id") == "mcp-google-workspace":
            row["service_tool_counts"] = {
                skill_id: len(shared.SKILL_TOOLS_MAP.get(skill_id, set()))
                for skill_id in (
                    "g-gmail", "g-drive", "g-calendar", "g-docs", "g-sheets", "g-slides",
                    "g-forms", "g-tasks", "g-contacts", "g-chat", "g-search", "g-script",
                )
            }
        if conn.get("transport") == "stdio":
            row["command_hint"] = _command_hint(conn.get("command", ""))
            row["args_hint"] = _args_hint(conn.get("args", []))
            # Env values may contain tokens — expose key names + masked values only.
            env = conn.get("env") or {}
            row["env_hint"] = {k: _mask_secret(str(v)) for k, v in env.items()}
            row["sandbox_approved"] = bool(((conn.get("sandbox") or {}).get("approval") or {}).get("digest"))
            # The row's one launch state. Derived here, where the record is, so every surface (Settings list, Apps,
            # any later reader) gets the same answer and none re-derives it from `sandbox_approved` or a name.
            from marketplace import mcp_service

            row["launch"] = mcp_service.launch_state(conn)
            # The ordered setup a stepping dialog renders (the front end never computes a step or state of its own).
            row["setup"] = mcp_service.setup_steps(conn)
            if mcp_service.prepare_running(conn["id"]):
                # A background prepare is in flight: the row says Preparing, never Off, until the job ends.
                row["launch"] = {"state": "needs_prepare", "reason": "Preparing its packages…",
                                 "host_consent_available": False, "preparing": True}
        else:
            row["url_hint"] = _url_hint(conn.get("url", ""))
            row["auth_type"] = conn.get("auth_type", "none")
            row["auth_value_hint"] = _auth_value_hint(
                conn.get("auth_type", "none"), conn.get("auth_value", "")
            )
            headers = conn.get("extra_headers") or {}
            row["extra_headers_hint"] = {k: _mask_secret(str(v)) for k, v in headers.items()}
            if conn.get("oauth_provider_id"):
                row["oauth_provider_id"] = conn["oauth_provider_id"]
        # Plugin ownership + pending-secret state (Increment 3/4b, 2026-08-07
        # milestone) — surfaced so the Connections settings UI can render
        # "from the X plugin" and offer a way to complete a pending
        # connection instead of it staying stuck disabled forever.
        if conn.get("plugin_id"):
            row["plugin_id"] = conn["plugin_id"]
        if conn.get("missing_secrets"):
            row["missing_secrets"] = conn["missing_secrets"]
        if conn.get("connect_error"):
            row["connect_error"] = conn["connect_error"]
        if conn.get("connect_status"):
            row["connect_status"] = conn["connect_status"]
        out.append(row)
    return out
