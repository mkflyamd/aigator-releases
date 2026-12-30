"""MCP connection management routes."""
import copy
import dataclasses
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from typing import Literal
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, Depends
from security import require_shell_key, verify_csrf
from pydantic import BaseModel

logger = logging.getLogger(__name__)

from mcp.manager import remove, health_check, list_with_status, complete_pending_secrets, _load_connections, _CONNECT_STATUS_CONNECTING
from mcp.service import MCPConnectionRequest, MCPSaveError, save_connection
from mcp.normalizer import normalize, NormalizeResult
from mcp.url_fetcher import url_fetcher as _real_fetcher
from mcp.auth_probe import detect_auth_type, extract_auth_from_headers, infer_auth_type_from_headers

from oauth import discover_and_register, register_byoc_provider, start_flow, poll as oauth_poll, forget as oauth_forget, handle_callback, CALLBACK_URI

router = APIRouter()


@router.get("/api/config/mcp")
def list_connections():
    from routes.inline_images import inline_image_hosts

    return {"connections": list_with_status(), "inline_image_hosts": sorted(inline_image_hosts())}


@router.post("/api/config/mcp", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def add_connection(req: MCPConnectionRequest):
    try:
        return save_connection(req)
    except MCPSaveError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)


@router.delete("/api/config/mcp/{connection_id}", dependencies=[Depends(verify_csrf)])
def delete_connection(connection_id: str):
    result = remove(connection_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("error", "Not found"))
    return result


class SandboxApprovalRequest(BaseModel):
    declaration: dict | None = None


def _stdio_connection(connection_id: str) -> dict:
    if connection_id.startswith("preset:"):
        preset = _preset_connection(connection_id)
        if preset is None:
            raise HTTPException(status_code=404, detail="Connection not found")
        return preset
    conn = next((c for c in _load_connections() if c.get("id") == connection_id), None)
    if conn is None or conn.get("transport") != "stdio":
        raise HTTPException(status_code=404, detail="Connection not found")
    return conn


@router.get("/api/config/mcp/{connection_id}/sandbox")
def sandbox_preview(connection_id: str):
    """What the user is asked to approve for this server, in plain words, bound to the digests the approval will carry."""
    from marketplace import mcp_service

    return mcp_service.preview(_stdio_connection(connection_id))


@router.post("/api/config/mcp/{connection_id}/sandbox/approve", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def sandbox_approve(connection_id: str, req: SandboxApprovalRequest):
    from marketplace import mcp_service

    _stdio_connection(connection_id)
    result = mcp_service.approve(connection_id, req.declaration)
    if not result.ok:
        raise HTTPException(status_code=409 if result.needs_host_consent else 400, detail=result.as_dict())
    return result.as_dict()


@router.post("/api/config/mcp/{connection_id}/sandbox/prepare", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def sandbox_prepare(connection_id: str):
    """Build the server's packages in the preparation sandbox as a background job, so the dialog can poll real
    progress instead of waiting on one long request. Needs a current approval. When the build succeeds the job starts
    the server and registers its tools (the same connect the Edit form does); failures land on the record as a normal
    connect failure. Returns at once with the job id."""
    from marketplace import mcp_service

    conn = _stdio_connection(connection_id)
    job = mcp_service.start_prepare_job(conn, on_success=_connect_after_preparation)
    logger.info("mcp: preparation job %s started for %s", job, connection_id)
    return {"ok": True, "job": job}


@router.get("/api/config/mcp/{connection_id}/sandbox/prepare/{job_id}")
def sandbox_prepare_status(connection_id: str, job_id: str):
    """The state of a preparation job: "running", "done" or "failed" (with its reason). Scoped to the connection so a
    job id from one server never reads another's progress."""
    from marketplace import mcp_service

    job = mcp_service.prepare_job(job_id)
    if job is None or job["connection_id"] != connection_id:
        raise HTTPException(status_code=404, detail="No such preparation job.")
    state = job["state"]
    resp = {"ok": True, "state": state, "error": job["error"]}
    if isinstance(job.get("progress"), dict):
        resp["progress"] = job["progress"]
    return resp


@router.post("/api/config/mcp/{connection_id}/sandbox/prepare/{job_id}/cancel", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def sandbox_prepare_cancel(connection_id: str, job_id: str):
    """Cancel a running preparation job so the dialog can stop polling and the user can retry later."""
    from marketplace import mcp_service

    cancelled = mcp_service.cancel_prepare_job(job_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="No such preparation job, or it is already done.")
    return {"ok": True, "state": "cancelled"}


def _connect_after_preparation(connection_id: str) -> None:
    """Background start of a just-prepared server; any refusal is already recorded on the connection by the
    manager's own connect path, so this never raises into the daemon thread."""
    from mcp import manager

    try:
        manager.connect_after_preparation(connection_id)
    except Exception as exc:  # a broken connect must not kill the thread silently
        logger.warning("[mcp] connect after preparation failed for %s: %s", connection_id, exc)


class HostConsentRequest(BaseModel):
    digest: str = ""
    signature: str = ""


def host_consent_preview(connection_id: str) -> dict:
    """What the main process shows in the native dialog. Read from the stored connection only: the renderer supplies
    no digest and no text."""
    from mcp import consent
    from marketplace import mcp_service

    conn = _stdio_connection(connection_id)
    launch = mcp_service.launch_state(conn)
    reason = consent.needs_consent(conn)
    binary = None
    digest = None
    problem = ""
    # Machine-readable companion to `problem`: the renderer and the one launch-state model can tell "not a host
    # server" from a real error without matching an English sentence.
    code = ""
    if not reason:
        code = "containable"
        problem = "This server can run in the sandbox, so it does not need approval to run on this computer."
    else:
        try:
            binary = consent.resolve_binary(conn.get("command", ""))
            digest = consent.host_approval(conn, binary)
        except Exception as exc:  # a missing command or unreadable files
            problem = str(exc)
    if launch["state"] == "blocked":
        problem = launch["reason"]
        code = "blocked"
    pv = mcp_service.preview(conn)
    return {
        "connection_id": connection_id,
        "launch": pv.get("launch") or launch,
        "name": conn.get("name") or conn.get("command", ""),
        "runs_on_host": bool(reason),
        "reason": reason or "",
        "lines": pv.get("lines", []),
        "catalog": _catalog_label(conn),
        "digest": digest,
        "binary": str(binary) if binary else "",
        "problem": problem,
        "problem_code": code,
        "asks": consent.have_key(),
    }


@router.get("/api/config/mcp/{connection_id}/host-consent/preview")
def host_consent_preview_route(connection_id: str):
    """The preview the Electron main process reads before it draws the native dialog. Not guarded by the renderer's
    CSRF token: the shell key keeps it to the app window, and it only reads the stored record."""
    return host_consent_preview(connection_id)


@router.post("/api/config/mcp/{connection_id}/host-consent",
             dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def host_consent_store(connection_id: str, req: HostConsentRequest):
    """Store the native dialog's answer. The digest is recomputed here from the stored connection; the caller's
    digest is only compared, never trusted, and the signature must be this backend key's over that same digest."""
    from mcp import consent

    conn = _stdio_connection(connection_id)
    try:
        binary = consent.resolve_binary(conn.get("command", ""))
        current = consent.host_approval(conn, binary)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if req.digest != current:
        raise HTTPException(status_code=409, detail="The server changed since the dialog opened. Review it again.")
    if not consent.verify(connection_id, current, req.signature):
        raise HTTPException(status_code=403, detail="The approval signature is not valid.")

    stored_record = {"digest": current, "signature": req.signature, "binary": {"path": str(binary)}, "at": _now_iso()}
    if connection_id.startswith("preset:"):
        # A preset's local server has no stored connection; its consent lives with its spawn spec, and the wizard
        # that asked spawns it again itself.
        if not _store_preset_consent(connection_id, stored_record):
            raise HTTPException(status_code=404, detail="Connection not found")
        return {"ok": True, "digest": current}

    def store(target: dict) -> None:
        sandbox = dict(target.get("sandbox") or {})
        sandbox["host_consent"] = stored_record
        target["sandbox"] = sandbox
        # The refused sandbox start left a failure on the row; allowing the server answers it, so the row must not
        # keep reading as failed while the background connect below is starting.
        target.pop("connect_error", None)
        if target.get("connect_status") == "failed":
            target.pop("connect_status")

    from marketplace import mcp_service
    if not mcp_service.update_connection(connection_id, store):
        raise HTTPException(status_code=404, detail="Connection not found")
    # Approving in the native dialog is the user asking for the server to run; a refusal is recorded on the row.
    threading.Thread(
        target=_connect_after_preparation, args=(connection_id,), daemon=True, name=f"mcp-connect-{connection_id}"
    ).start()
    return {"ok": True, "digest": current}


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _catalog_label(conn: dict) -> str | None:
    """The catalog line for the dialog: a naming aid only, never a trust grant."""
    from mcp import catalog

    return catalog.label_for(conn.get("command", ""), conn.get("args", []))


@router.post("/api/config/mcp/{connection_id}/connect", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def connection_connect(connection_id: str):
    """Start a stored stdio server and register its tools: the setup dialog's Start for a server that is not on (a
    failed connect, a backend that was killed mid-start). The same background connect preparing and allowing run;
    a health check would only ping and never turn the server on. Returns at once; the row says "connecting"."""
    from mcp import manager

    result = manager.connect_after_preparation(connection_id)
    if result.get("ok") is False:
        return {"ok": False, "error": result.get("error") or "The server did not start."}
    return result


@router.post("/api/config/mcp/{connection_id}/health", dependencies=[Depends(verify_csrf)])
def connection_health(connection_id: str):
    return health_check(connection_id)


class CompleteSecretsRequest(BaseModel):
    values: dict[str, str] = {}


@router.post("/api/config/mcp/{connection_id}/complete-secrets", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def complete_connection_secrets(connection_id: str, req: CompleteSecretsRequest):
    """Fill in a pending plugin MCP connection's missing secret values and
    really connect it (Increment 4b, decision #5 — reuses the exact same
    add-modal placeholder-fill mechanism a manually-added connection uses;
    see mcp.manager.complete_pending_secrets for the substitution rules).

    Returns 200 with {ok:false, error} on a bad credential / connect failure
    — mirrors add_connection's own auth_probe_failed convention — so the
    frontend can re-render the form with the error inline rather than
    treating this like a generic 4xx/5xx. The connection stays disabled
    (with plugin_id preserved) until a later successful attempt.
    """
    conn = next((c for c in _load_connections() if c.get("id") == connection_id), None)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if conn.get("enabled", True):
        raise HTTPException(status_code=400, detail="Connection is already enabled")
    return complete_pending_secrets(connection_id, req.values)


# ── Dependency helpers (injectable for tests) ─────────────────────────────────

def _get_fetcher():
    """Return the production URL fetcher. Tests monkeypatch this."""
    from mcp.normalizer import GITHUB_FETCH_ENABLED
    return _real_fetcher if GITHUB_FETCH_ENABLED else None


def _get_llm():
    """Return a lazy wrapper that builds the gateway LLM callable only when invoked."""
    from mcp.normalizer import LLM_FALLBACK_ENABLED
    if not LLM_FALLBACK_ENABLED:
        return None

    def _lazy_llm(prompt: str) -> str:
        from mcp.normalizer import _make_gateway_llm
        return _make_gateway_llm()(prompt)

    return _lazy_llm


# ── Analyze endpoint ──────────────────────────────────────────────────────────

class _AnalyzeRequest(BaseModel):
    raw_input: str


@router.post("/api/config/mcp/analyze")
def analyze_mcp(req: _AnalyzeRequest):
    """Analyze raw input and return a NormalizeResult. Read-only — no side effects."""
    result = normalize(
        req.raw_input,
        fetcher=_get_fetcher(),
        llm=_get_llm(),
    )
    # Auto-detect auth so the user doesn't have to pick from a dropdown.
    # Step 1: lift any real auth header out of `headers` into auth_type/auth_value.
    # Step 2: if still 'none' and we have a URL, probe the server (OAuth metadata
    #         first, then WWW-Authenticate). Either step is best-effort and
    #         silently falls back to 'none' on any error.
    if result.ok and result.transport == "http":
        try:
            if result.headers and result.auth_type in ("", "none"):
                a_type, a_val, remaining = extract_auth_from_headers(result.headers)
                if a_type != "none":
                    result.auth_type = a_type
                    result.auth_value = a_val
                    result.headers = remaining
                    logger.info("auth-probe lifted %s from headers", a_type)
            # User-intent guard: if the pasted config has credential-shaped
            # headers (even with {placeholders}), respect that and DON'T let
            # URL probing override the choice. The user already told us how
            # they want to auth; OAuth discovery shouldn't hijack their JSON.
            inferred_from_user_headers = "none"
            if result.headers and result.auth_type in ("", "none"):
                inferred_from_user_headers = infer_auth_type_from_headers(result.headers)
                if inferred_from_user_headers != "none":
                    result.auth_type = inferred_from_user_headers
                    logger.info("auth-probe inferred %s from header shape (templated, kept in headers)",
                                inferred_from_user_headers)
            if result.url and result.auth_type in ("", "none"):
                detected = detect_auth_type(result.url)
                if detected != "none":
                    result.auth_type = detected
                    logger.info("auth-probe detected %s for %s", detected, result.url)
        except Exception as e:
            logger.debug("auth-probe failed (non-fatal): %s", e)
    # Build dict manually to handle all_results (which may contain NormalizeResult instances)
    # For nested results in all_results, don't include their all_results to avoid cycles
    def normalize_result_to_dict(nr: NormalizeResult, include_nested: bool = True) -> dict:
        return {
            "ok": nr.ok,
            "transport": nr.transport,
            "name": nr.name,
            "url": nr.url,
            "auth_type": nr.auth_type,
            "auth_value": nr.auth_value,
            "headers": nr.headers,
            "command": nr.command,
            "args": nr.args,
            "env": nr.env,
            "source": nr.source,
            "confidence": nr.confidence,
            "all_results": [normalize_result_to_dict(r, include_nested=False) for r in nr.all_results] if include_nested else [],
            "prerequisite_warning": nr.prerequisite_warning,
            "error": nr.error,
        }
    d = normalize_result_to_dict(result)
    # If the server requires OAuth and we already have a stored provider for this
    # URL, return the provider_id so the modal pre-populates "Signed in" and
    # Connect can send the right token without forcing the user to re-authorize.
    if d.get("auth_type") == "oauth2" and d.get("url"):
        try:
            from oauth.dcr import _provider_id_for
            from oauth import storage as _oauth_storage
            pid = _provider_id_for(d["url"])
            stored = _oauth_storage.load(pid)
            if stored and stored.get("token", {}).get("access_token"):
                d["oauth_provider_id"] = pid
                logger.info("analyze: found existing OAuth provider %r for %s", pid, d["url"])
        except Exception:
            pass
    logger.info("analyze ok=%s transport=%s source=%s name=%r url=%r command=%r",
                d["ok"], d["transport"], d["source"], d["name"], d["url"], d["command"])
    return d


# ── Google Workspace preset ───────────────────────────────────────────────────
# Single source of truth for the "Connect Google" wizard. The frontend reads
# this to render the wizard and to know which servers to register + which scopes
# to request. The MCP URLs here MUST match the entries in
# mcp/url_fetcher.py:_KNOWN_DOC_URLS so a user who later pastes a
# developers.google.com doc URL lands on the same connection record.

_GOOGLE_PRESET = {
    "id": "google-workspace",
    "label": "Google Workspace",
    "preview": True,  # Google's MCP servers are in Developer Preview
    "preview_note": (
        "Connects via the GA Google REST API — no Preview enrollment needed."
    ),
    "redirect_uri": CALLBACK_URI,
    "console_url": "https://console.cloud.google.com/auth/clients",
    "scopes_url": "https://console.cloud.google.com/auth/scopes",
    # Each Google Workspace MCP server requires TWO APIs enabled in the Google
    # Cloud project: the underlying REST API AND a separate "*mcp*" API. The
    # wizard shows these as explicit enable links because skipping the MCP API
    # is the #1 cause of 403 on tools/list — the OAuth flow succeeds but the
    # MCP server rejects the token because its own API isn't enabled.
    "apis": {
        "Gmail": [
            {"name": "Gmail API", "url": "https://console.cloud.google.com/flows/enableapi?apiid=gmail.googleapis.com"},
            {"name": "Gmail MCP API", "url": "https://console.cloud.google.com/flows/enableapi?apiid=gmailmcp.googleapis.com"},
        ],
        "Google Calendar": [
            {"name": "Calendar API", "url": "https://console.cloud.google.com/flows/enableapi?apiid=calendar-json.googleapis.com"},
            {"name": "Calendar MCP API", "url": "https://console.cloud.google.com/flows/enableapi?apiid=calendarmcp.googleapis.com"},
        ],
    },
    # The OAuth consent screen's Data Access section MUST list every scope
    # below. If a scope isn't registered there, Google silently drops it from
    # the issued token — the OAuth flow succeeds, tools/list works (the MCP
    # server accepts any valid token), but the first real API call (e.g.
    # search_threads) fails with 403 "The caller does not have permission".
    # This is the #1 cause of that error and is separate from API enablement.
    "consent_scopes": {
        "Gmail": [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
        ],
        "Google Calendar": [
            "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
            "https://www.googleapis.com/auth/calendar.events.freebusy",
            "https://www.googleapis.com/auth/calendar.events.readonly",
        ],
    },
    # HTTP mode — the server runs as a persistent streamable-http process
    # on port 8080 and handles OAuth internally. Connecting via HTTP
    # avoids the stdio block-on-OAuth issue that prevents tool discovery.
    # The server must be running before the connection is created.
    "servers": [
        {
            "name": "Google Workspace",
            "transport": "http",
            "command": "uvx",
            "args": ["workspace-mcp", "--transport", "streamable-http", "--tool-tier", "complete"],
            "url": "http://127.0.0.1:8080/mcp",
            "scopes_note": (
                "All Google Workspace services (Gmail, Drive, Calendar, Docs, "
                "Sheets, Slides, Forms, Tasks, Contacts, Chat, Search, Apps Script). "
                "Uses the GA Google REST API — no Preview enrollment needed."
            ),
            # Generic env-var injection: the key is the env var name the server
            # expects; the value is the config key to read from. The wizard
            # resolves these before saving the connection. This mechanism works
            # for any preset — not just Google.
            "env_mapping": {
                "GOOGLE_OAUTH_CLIENT_ID": "google_oauth_client_id",
                "GOOGLE_OAUTH_CLIENT_SECRET": "google_oauth_client_secret",
            },
            # Default env vars that don't come from config — hardcoded values
            # the server needs. These are merged with the resolved env_mapping
            # values at connect time.
            "env_defaults": {
                "WORKSPACE_MCP_PORT": "8080",
                "GOOGLE_OAUTH_REDIRECT_URI": "http://localhost:8080/oauth2callback",
                "OAUTHLIB_INSECURE_TRANSPORT": "1",
                "UV_SYSTEM_CERTS": "true",
            },
        },
    ],
}


class _PresetResolveRequest(BaseModel):
    """Request body for preset env-var resolution."""
    transport: Literal["http", "stdio"] = "stdio"
    command: str = ""
    args: list[str] = []
    url: str = ""
    name: str = ""
    env_mapping: dict[str, str] = {}
    env_defaults: dict[str, str] = {}


@router.post("/api/config/mcp/presets/resolve")
def resolve_preset(req: _PresetResolveRequest):
    """Resolve a preset server definition into a complete MCPConnectionRequest.

    Two layers of env vars:
    1. env_defaults — hardcoded values the server needs (e.g. WORKSPACE_MCP_PORT).
       These are always included.
    2. env_mapping — config-key lookups (e.g. GOOGLE_OAUTH_CLIENT_ID → reads from
       config.json). Missing values cause a 400 error so the user knows what to
       configure.
    """
    from config import load_config
    cfg = load_config()

    # Start with defaults (always present)
    env: dict[str, str] = dict(req.env_defaults)

    # Resolve mapped env vars from config
    missing: list[str] = []
    for env_var, config_key in req.env_mapping.items():
        if env_var in env:
            continue
        value = os.environ.get(env_var) or cfg.get(config_key, "") or ""
        if value:
            env[env_var] = value
        else:
            missing.append(env_var)

    if missing:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Missing required config values for: {', '.join(missing)}. "
                "Set them in config.json or as environment variables."
            ),
        )

    return {
        "transport": req.transport,
        "command": req.command,
        "args": req.args,
        "url": req.url,
        "name": req.name,
        "auth_type": "none",
        "env": env,
    }


# Track spawned preset servers so we don't double-spawn
_spawned_pids: dict[str, int] = {}


def _port_from_url(url: str) -> int | None:
    """Extract the TCP port from a URL string. Returns None if not parseable."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        if parsed.port:
            return parsed.port
    except Exception:
        pass
    return None


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """True if a TCP connection to (host, port) succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _kill_process_tree(pid: int, timeout: float = 5.0) -> None:
    """Terminate a process and its children (uvx starts the real server as a child), killing what stays."""
    import psutil

    try:
        root = psutil.Process(pid)
        procs = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        return
    for proc in procs:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=timeout)
    for proc in alive:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=timeout)


def _wait_port_free(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if not _port_open("127.0.0.1", port, timeout=0.3):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _listener_pids(port: int) -> list[int]:
    import psutil

    try:
        conns = psutil.net_connections(kind="tcp")
    except (psutil.Error, OSError):
        return []
    return sorted({c.pid for c in conns if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid})


def _is_workspace_mcp(pid: int) -> bool:
    import psutil

    try:
        return "workspace-mcp" in " ".join(psutil.Process(pid).cmdline()).lower().replace("_", "-")
    except psutil.Error:
        return False


def _release_port(port: int) -> str | None:
    """Make the server's port free. A leftover workspace-mcp from an earlier session is stopped; anything else is
    left alone and reported. Returns an error message, or None when the port is free."""
    if _wait_port_free(port, 3.0):
        return None
    for pid in _listener_pids(port):
        if not _is_workspace_mcp(pid):
            return f"Port {port} is in use by another program, so the Google Workspace server cannot start. Close that program and try again."
        _kill_process_tree(pid)
    if _wait_port_free(port, 5.0):
        return None
    return f"Port {port} is still in use after stopping the old Google Workspace server. Try again in a moment."


@router.post("/api/config/mcp/presets/spawn", dependencies=[Depends(verify_csrf), Depends(require_shell_key)])
def spawn_preset_server(req: _PresetResolveRequest):
    """Spawn a preset's MCP server as a detached background process.

    Used for HTTP-mode presets like Google Workspace where the server runs
    persistently on a known port and handles OAuth internally. The frontend
    calls this before POST /api/config/mcp to ensure the server is running.

    Waits for the server to bind its port before returning (up to 30s) so the
    subsequent connect-on-save doesn't race a still-booting server. uvx may
    need to fetch the package on first run, so the timeout is generous.

    Returns {ok, pid, url} or {ok: False, error}.
    """
    from config import load_config
    cfg = load_config()

    env: dict[str, str] = dict(req.env_defaults)
    for env_var, config_key in req.env_mapping.items():
        if env_var in env:
            continue
        value = os.environ.get(env_var) or cfg.get(config_key, "") or ""
        if value:
            env[env_var] = value

    command = (req.command or "").strip()
    if not command:
        raise HTTPException(status_code=400, detail="command is required")
    args = req.args or []
    if not args:
        raise HTTPException(status_code=400, detail="args are required")

    # Persist the spawn spec so the supervisor and startup respawn can restart the server without user intervention,
    # and so the consent dialog can resolve this preset before it has ever started. Keyed by command+args. A saved
    # spec is not an approval: every start still has to pass the host consent check.
    _save_spawn_spec(command, args, env, req.url)
    return _spawn_server_process(command, args, env, req.url)


def _host_connection(command: str, args: list[str], env: dict[str, str], url: str) -> dict:
    """The stored-connection shape the host start needs for a preset. Its id is derived from the launch, so a saved
    spawn spec and the supervisor's respawn resolve to the same consent record."""
    import hashlib

    seed = chr(0).join([command, *[str(a) for a in args]])
    conn = {
        "id": "preset:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20],
        "transport": "stdio",
        "command": command,
        "args": list(args),
        "env": dict(env),
        "name": command,
        "preset": True,
    }
    stored = _preset_spec(command, args).get("host_consent")
    if stored:
        conn["sandbox"] = {"host_consent": stored}
    return conn


def saved_preset_ids() -> list[str]:
    return [_host_connection(s.get("command", ""), s.get("args") or [], s.get("env") or {}, s.get("url", ""))["id"]
            for s in _load_spawn_specs()]


def _spec_key(command: str, args: list[str]) -> str:
    return f"{command}:{' '.join(args)}"


def _preset_spec(command: str, args: list[str]) -> dict:
    from config import load_config

    return dict((load_config().get("mcp_spawn_specs") or {}).get(_spec_key(command, args)) or {})


def _preset_connection(connection_id: str) -> dict | None:
    """The host connection of a saved preset spawn spec, found by its derived id."""
    for spec in _load_spawn_specs():
        conn = _host_connection(spec.get("command", ""), spec.get("args") or [], spec.get("env") or {}, spec.get("url", ""))
        if conn["id"] == connection_id:
            return conn
    return None


def _store_preset_consent(connection_id: str, record: dict) -> bool:
    from config import update_config

    found = {"ok": False}

    def _mutate(cfg: dict):
        specs = dict(cfg.get("mcp_spawn_specs", {}))
        for key, spec in specs.items():
            conn = _host_connection(spec.get("command", ""), spec.get("args") or [], spec.get("env") or {}, spec.get("url", ""))
            if conn["id"] == connection_id:
                specs[key] = {**spec, "host_consent": record}
                found["ok"] = True
        cfg["mcp_spawn_specs"] = specs
        return cfg

    update_config(_mutate)
    return found["ok"]


# A first start fetches and builds the server's packages (uvx), which on a busy machine takes well over 30s. The wait
# ends early if the process exits, so a longer ceiling only helps a server that is still coming up.
_PRESET_READY_SECONDS = 120.0


def _spawn_server_process(
    command: str, args: list[str], env: dict[str, str], url: str,
    wait_for_port: bool = True,
) -> dict:
    """Start a preset's local process through the one host start, behind the native-dialog consent.

    A saved spawn spec is not an approval: this starts only when a verifying consent record for the launch exists,
    and otherwise returns the reason so the caller can ask through the native dialog. Reused by the supervisor and
    startup respawn, which pass wait_for_port=False.
    """
    from marketplace import mcp_service

    key = f"{command}:{' '.join(args)}"
    # Always replace the old server, and wait until it is gone and its port is free.
    # Otherwise the new process fails to bind while the readiness check below sees
    # the old listener and reports a server that is about to disappear as ready.
    old = _spawned_pids.pop(key, None)
    if old:
        _kill_process_tree(old)
    port = _port_from_url(url)
    if port:
        blocked = _release_port(port)
        if blocked:
            return {"ok": False, "error": blocked}
    conn = _host_connection(command, args, env, url)
    try:
        proc = mcp_service.host_start(conn)
    except mcp_service.StartRefused as exc:
        return {"ok": False, "error": str(exc), "needs_host_consent": exc.needs_host_consent,
                "connection_id": conn["id"], "launch": mcp_service.launch_state(conn)}
    except Exception as e:
        return {"ok": False, "error": f"Failed to start server: {e}", "connection_id": conn["id"],
                "launch": mcp_service.launch_state(conn)}

    _spawned_pids[key] = proc.pid
    logger.info("preset host start ok: %s %s (pid=%d)", command, ' '.join(args), proc.pid)

    ready = False
    if wait_for_port:
        port = _port_from_url(url)
        if port:
            deadline = time.monotonic() + _PRESET_READY_SECONDS
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return {"ok": False, "error": "Server process exited during startup"}
                if _port_open("127.0.0.1", port):
                    ready = True
                    logger.info("preset spawn port ready: %d (pid=%d)", port, proc.pid)
                    break
                time.sleep(0.5)
            if not ready:
                logger.warning(
                    "preset spawn port %d not ready after %.0fs (pid=%d) — "
                    "returning anyway; connect may fail",
                    port,
                    _PRESET_READY_SECONDS,
                    proc.pid,
                )
    result = {"ok": True, "pid": proc.pid, "url": url, "ready": ready,
              "launch": mcp_service.launch_state(conn)}
    if wait_for_port and not ready:
        result["ok"] = False
        result["error"] = "Server did not become ready in time — try again"
        result["launch"] = {"state": "failed", "reason": result["error"], "host_consent_available": False}
    return result


def _save_spawn_spec(command: str, args: list[str], env: dict[str, str], url: str) -> None:
    """Persist a spawn spec so the supervisor and startup respawn can
    restart the server. Stored in config.json under mcp_spawn_specs,
    keyed by command+args.
    """
    from config import update_config
    key = f"{command}:{' '.join(args)}"
    def _mutate(cfg: dict):
        specs = dict(cfg.get("mcp_spawn_specs", {}))
        kept = {"host_consent": specs[key]["host_consent"]} if (specs.get(key) or {}).get("host_consent") else {}
        specs[key] = {"command": command, "args": args, "env": env, "url": url, **kept}
        cfg["mcp_spawn_specs"] = specs
        return cfg
    update_config(_mutate)


def _load_spawn_specs() -> list[dict]:
    """Return all persisted spawn specs as a list."""
    from config import load_config
    cfg = load_config()
    return list(cfg.get("mcp_spawn_specs", {}).values())


def _remove_spawn_spec(command: str, args: list[str]) -> None:
    """Remove a spawn spec when the user disconnects."""
    from config import update_config
    key = f"{command}:{' '.join(args)}"
    def _mutate(cfg: dict):
        specs = dict(cfg.get("mcp_spawn_specs", {}))
        specs.pop(key, None)
        cfg["mcp_spawn_specs"] = specs
        return cfg
    update_config(_mutate)


class _SpawnStopRequest(BaseModel):
    command: str = ""
    args: list[str] = []


@router.post("/api/config/mcp/presets/spawn/stop", dependencies=[Depends(verify_csrf)])
def stop_spawned_server(req: _SpawnStopRequest):
    """Kill a previously spawned preset server by its command+args key.
    Also removes the persisted spawn spec so the supervisor won't
    respawn it after the user intentionally disconnected.
    """
    key = f"{req.command}:{' '.join(req.args)}"
    pid = _spawned_pids.pop(key, None)
    if pid:
        _kill_process_tree(pid)
        logger.info("preset spawn stopped: %s (pid=%d)", key, pid)
    _remove_spawn_spec(req.command, req.args)
    return {"ok": True}


@router.get("/api/config/mcp/presets/google")
def get_google_preset():
    """Return the Google Workspace MCP preset definition.

    Used by the Connect-Google wizard in the modal to know which servers to
    register, which OAuth scopes to request, and the redirect URI the user
    must register in their Google Cloud Console. Read-only.

    If shared Google OAuth credentials are configured (via env vars or config
    keys), the preset includes them as `shared_client_id` / `shared_client_secret`.
    When present, the wizard skips the Google Cloud Console steps entirely —
    the user just clicks Connect and signs in with Google. This is the zero-
    console experience: one person creates the OAuth client once, every user
    benefits. Google's MCP setup docs require a Web application client (not
    Desktop app), so both client_id AND client_secret are needed.
    """
    from config import load_config
    cfg = load_config()
    shared_id = (
        os.environ.get("GATOR_GOOGLE_CLIENT_ID")
        or cfg.get("google_oauth_client_id")
        or ""
    )
    shared_secret = (
        os.environ.get("GATOR_GOOGLE_CLIENT_SECRET")
        or cfg.get("google_oauth_client_secret")
        or ""
    )
    from google_accounts import configured_accounts
    out = copy.deepcopy(_GOOGLE_PRESET)
    accounts = configured_accounts(cfg)
    if accounts:
        # The default account becomes login_hint in workspace-mcp's sign-in link.
        out["servers"][0]["env_defaults"]["USER_GOOGLE_EMAIL"] = accounts[0]
    if shared_id:
        out["shared_client_id"] = shared_id
    if shared_secret:
        out["shared_client_secret"] = shared_secret
    return out


@router.get("/api/config/mcp/presets/google/status")
def google_workspace_status():
    """Check if the Google Workspace MCP connection exists and is reachable.

    Returns {connected: bool, connection_id: str|null, name: str|null,
             connect_status: str|null, connect_error: str|null}.
    connect_status is "connecting" while the async connect worker is in
    progress, "failed" if the last connect attempt failed, or null
    when the connection is in a stable state.
    Used by the Settings > Apps > Google Workspace section to show
    Connect vs Disconnect vs Connecting.

    `connected` reflects a LIVE health ping, not the persisted `enabled`
    flag. This keeps the Apps status dot consistent with the MCP
    Connections dot (which also pings live) — both go red when the
    server is down, even if the record still says enabled=True.
    """
    try:
        for conn in list_with_status():
            cid = conn.get("id", "")
            name = conn.get("name", "")
            if cid == "mcp-google-workspace" or "google workspace" in name.lower():
                status = conn.get("connect_status")
                # During initial async connect, report connecting without
                # pinging — the server may not be up yet.
                if status == _CONNECT_STATUS_CONNECTING:
                    return {
                        "connected": False,
                        "connection_id": cid,
                        "name": name,
                        "connect_status": status,
                        "connect_error": None,
                    }
                # Live ping — if the server is down, don't claim connected.
                if conn.get("enabled", True):
                    ping = health_check(cid)
                    return {
                        "connected": ping.get("ok", False),
                        "connection_id": cid,
                        "name": name,
                        "connect_status": status,
                        "connect_error": None if ping.get("ok") else ping.get("error"),
                    }
                return {
                    "connected": False,
                    "connection_id": cid,
                    "name": name,
                    "connect_status": status,
                    "connect_error": conn.get("connect_error"),
                }
    except Exception:
        pass
    return {"connected": False, "connection_id": None, "name": None, "connect_status": None, "connect_error": None}


# ── OAuth endpoints ───────────────────────────────────────────────────────────

class _OAuthStartRequest(BaseModel):
    url: str
    label: str = ""
    connection_id: str = ""   # empty for a new connection; set when re-auth on an existing one
    client_id: str = ""       # bring-your-own OAuth client (skip DCR when supplied)
    client_secret: str = ""   # bring-your-own OAuth client secret
    scopes: list[str] = []    # OAuth scopes; auto-detected from server when empty


@router.post("/api/config/mcp/oauth/start", dependencies=[Depends(verify_csrf)])
def oauth_start(req: _OAuthStartRequest, request: Request):
    """Discover OAuth metadata, run DCR if needed, then start the auth flow.

    When client_id is supplied, skips DCR and uses the provided credentials
    directly (bring-your-own-client mode, required for Google OAuth, etc.).

    Returns: {authorize_url, state, provider_id} — frontend opens authorize_url
    in a popup and listens for window.postMessage('oauth-ok').
    """
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="A valid https:// URL is required")
    account_key = req.label.strip() if req.label.strip() and req.label.strip() != url else ""
    # Origin of the request that actually hit THIS Gator instance (e.g.
    # http://localhost:8000 primary, http://localhost:8002 dev-workbench).
    app_origin = f"{request.base_url.scheme}://{request.base_url.netloc}".rstrip("/")

    # Bring-your-own-client path — skip DCR, use supplied credentials directly
    if req.client_id.strip():
        # BYOC providers (e.g. Google) require ONE manually pre-registered
        # redirect_uri in their own developer console — it can't self-update
        # per port like DCR does, so always use the fixed/documented
        # CALLBACK_URI here regardless of which port served this request.
        # (Override via GATOR_OAUTH_CALLBACK_URI if that fixed URI needs to
        # point somewhere other than the default :8000.)
        try:
            provider = register_byoc_provider(
                url,
                client_id=req.client_id.strip(),
                client_secret=req.client_secret.strip(),
                redirect_uris=[CALLBACK_URI],
                label=req.label or url,
                account_key=account_key,
                scopes=req.scopes or None,
            )
            logger.info("oauth BYOC ok provider_id=%r authorize_url=%r",
                        provider.id, provider.authorize_url)
        except RuntimeError as e:
            raise HTTPException(status_code=400, detail=str(e))
        flow_app_origin = ""  # start_flow() falls back to CALLBACK_URI
    else:
        # DCR path — auto-register with the OAuth server. Unlike BYOC, DCR
        # providers (e.g. Atlassian) self-register whatever redirect_uri
        # we ask for (see oauth/dcr.py), so it's safe — and necessary — to use
        # THIS request's actual origin instead of a fixed port. This is what
        # makes OAuth work correctly from any Gator instance/port (primary,
        # dev-workbench, etc.) instead of only the one hardcoded port.
        redirects = [f"{app_origin}/oauth/callback"]
        from oauth import storage as _oauth_storage
        from mcp.manager import _load_connections
        import uuid as _uuid
        from oauth.dcr import _provider_id_for as _pid_for
        if not req.connection_id.strip():
            proposed_pid = _pid_for(url, account_key=account_key)
            already_used = any(c.get("oauth_provider_id") == proposed_pid
                                for c in _load_connections())
            if already_used and (_oauth_storage.load(proposed_pid) or {}).get("token"):
                suffix = _uuid.uuid4().hex[:6]
                account_key = f"{account_key}-{suffix}" if account_key else suffix
                logger.info("oauth_start: provider %r already claimed; scoping new connection to account_key=%r",
                            proposed_pid, account_key)
        try:
            provider = discover_and_register(url, redirect_uris=redirects,
                                              label=req.label or url,
                                              account_key=account_key)
            logger.info("oauth DCR ok provider_id=%r client_id=%r authorize_url=%r",
                        provider.id, provider.client_id, provider.authorize_url)
        except RuntimeError as e:
            raise HTTPException(status_code=400, detail=str(e))
        flow_app_origin = app_origin

    try:
        flow = start_flow(provider, app_origin=flow_app_origin)
        logger.info("oauth flow started state=%r redirect_uri=%r authorize_url=%.120s",
                    flow.get("state"), flow.get("redirect_uri"), flow.get("authorize_url"))
    except Exception as e:
        logger.exception("oauth start_flow failed")
        raise HTTPException(status_code=500, detail=f"Could not start OAuth flow: {e}")
    return flow


@router.get("/api/config/mcp/oauth/poll")
def oauth_poll_status(state: str):
    """Frontend polls this after opening the popup. Returns {status, ok?, error?}."""
    result = oauth_poll(state)
    if result.get("status") != "pending":
        logger.info("oauth poll resolved state=%r result=%s", state, result)
    return result


@router.post("/api/config/mcp/oauth/forget", dependencies=[Depends(verify_csrf)])
def oauth_forget_provider(provider_id: str):
    """Wipe stored OAuth credentials for a provider (after user disconnects)."""
    oauth_forget(provider_id)
    return {"ok": True}


@router.get("/oauth/callback")
def oauth_callback(request: Request):
    """Fixed OAuth redirect URI — registered once in the OAuth app as http://localhost:8000/oauth/callback."""
    from fastapi.responses import HTMLResponse
    params = dict(request.query_params)
    ok, msg = handle_callback(params)

    # Determine the app origin for postMessage — prefer the Referer, fall back to our own origin.
    app_origin = f"{request.base_url.scheme}://{request.base_url.netloc}".rstrip("/")

    from oauth.callback_server import _js_string_literal
    event_type = "oauth-ok" if ok else "oauth-fail"
    origin_lit = _js_string_literal(app_origin)
    html = (
        "<html><body style='font-family:system-ui;padding:2em;text-align:center'>"
        "<script>"
        f"window.opener && window.opener.postMessage({{type:'{event_type}'}},'{origin_lit}');"
        "setTimeout(function(){{window.close()}},1500);"
        "</script>"
        f"<h2>{'Connected!' if ok else 'Sign-in failed'}</h2>"
        f"<p>{msg}</p><p>You can close this window.</p>"
        "</body></html>"
    )
    return HTMLResponse(content=html)


# ── Custom Apps (generic web app panes) ───────────────────────────────────────
# Users can add any web app by URL. The shell opens it in a WebContentsView
# alongside the existing hardcoded panes (Outlook, Teams, Slack, etc.).
# Stored in config.json under "custom_apps": [{ id, name, url, icon }].


class CustomAppRequest(BaseModel):
    name: str
    url: str
    icon: str = ""  # emoji or image URL; empty = generic globe


@router.get("/api/config/custom-apps")
def list_custom_apps():
    from config import load_config
    cfg = load_config()
    return {"apps": cfg.get("custom_apps", [])}


@router.post("/api/config/custom-apps")
def add_custom_app(req: CustomAppRequest):
    from config import update_config
    import re
    holder: dict[str, dict] = {}
    # Generate a stable id from the name
    app_id = "custom-" + re.sub(r'[^a-z0-9]+', '-', req.name.lower()).strip('-')
    # Deduplicate id
    def _mutate(cfg: dict):
        apps = list(cfg.get("custom_apps", []))
        candidate = app_id
        existing_ids = {a.get("id", "") for a in apps if isinstance(a, dict)}
        suffix = 2
        while candidate in existing_ids:
            candidate = f"{app_id}-{suffix}"
            suffix += 1
        app = {"id": candidate, "name": req.name.strip(), "url": req.url.strip(),
               "icon": req.icon.strip() or "\U0001F310"}
        apps.append(app)
        cfg["custom_apps"] = apps
        holder["app"] = app
        return cfg
    update_config(_mutate)
    app = holder["app"]
    logger.info("custom-app added: id=%s name=%s url=%s", app_id, app["name"], app["url"])
    return {"ok": True, "app": app}


@router.delete("/api/config/custom-apps/{app_id}", dependencies=[Depends(verify_csrf)])
def remove_custom_app(app_id: str):
    from config import load_config, update_config
    from skills.context import state
    if not any(a.get("id") == app_id for a in load_config().get("custom_apps", [])):
        raise HTTPException(status_code=404, detail="Custom app not found")
    # Pins first and snapshots last: the app is only gone once its pin state is saved, and a snapshot is only
    # deleted once nothing can bring its pin back.
    detached = state.detach_web_pins_for_app(app_id)
    if detached.get("error"):
        raise HTTPException(status_code=500, detail="Could not save your pins, so the app was not removed. Try again.")
    removed = [False]
    def _mutate(cfg: dict):
        apps = list(cfg.get("custom_apps", []))
        updated = [a for a in apps if a.get("id") != app_id]
        removed[0] = len(updated) != len(apps)
        cfg["custom_apps"] = updated
        return cfg
    try:
        update_config(_mutate)
    except Exception:
        state.restore_web_pins(detached["removed"])
        logger.exception("custom-app remove failed: id=%s", app_id)
        raise HTTPException(status_code=500, detail="Could not remove the app. Your pins were kept. Try again.")
    if not removed[0]:
        state.restore_web_pins(detached["removed"])
        raise HTTPException(status_code=404, detail="Custom app not found")
    state.cleanup_web_pins(detached["ids"])
    return {"ok": True}


class CustomAppRename(BaseModel):
    name: str


@router.patch("/api/config/custom-apps/{app_id}", dependencies=[Depends(verify_csrf)])
def rename_custom_app(app_id: str, req: CustomAppRename):
    from config import update_config
    name = req.name.strip()[:40]
    if not name:
        raise HTTPException(status_code=422, detail="Name is required")
    holder: dict[str, dict] = {}
    def _mutate(cfg: dict):
        apps = list(cfg.get("custom_apps", []))
        for a in apps:
            if a.get("id") == app_id:
                a["name"] = name
                holder["app"] = a
        cfg["custom_apps"] = apps
        return cfg
    update_config(_mutate)
    if "app" not in holder:
        raise HTTPException(status_code=404, detail="Custom app not found")
    return {"ok": True, "app": holder["app"]}
