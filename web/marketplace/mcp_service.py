"""The one place that prepares, starts, stops and removes stdio MCP servers, whatever their origin.

Part A: what a server is allowed (the declaration), the digests an approval is bound to, the preview the user sees,
and the stored approval. Part B (below) plans a start and spawns the process.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from mcp import digests, preparation
from mcp.containment import (Containment, classify, classify_failure, containable_node, contained_env, effective,
                             layout_for, launch_fields, mcp_root, NodeRuntime, server_home)
from mcp.stdio_client import StdioMCPClient, acquire_pooled, release_all_for, release_from_pool
from sandbox import SandboxUnavailable, remove_container, spawn_sandboxed, sweep_containers, sweep_stale_grants
from sandbox.paths import PathNotGrantable, normalize_grant_paths
from sandbox.spawned import SandboxProcess, SpawnRequest

_log = logging.getLogger(__name__)

PACKAGE_LAUNCHERS = ("npx", "uvx", "uv", "pipx")
RESERVED_ENV_PREFIX = "AIGATOR_"
_PROBE_ONLY_MSG = "This server needs your approval before it can start."
_REMOVED_MSG = "This server was removed while it was starting."
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCRIPT_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".rb", ".pl", ".ps1"}


@dataclass(frozen=True)
class Result:
    ok: bool
    connection_ids: tuple[str, ...] = ()
    error: str = ""
    policy_blocked: bool = False
    needs_approval: bool = False
    needs_host_consent: bool = False

    def as_dict(self) -> dict:
        return {"ok": self.ok, "connection_ids": list(self.connection_ids), "error": self.error,
                "policy_blocked": self.policy_blocked, "needs_approval": self.needs_approval,
                "needs_host_consent": self.needs_host_consent}


class StartRefused(RuntimeError):
    """A start that did not happen, with the reason in words the user can act on."""

    def __init__(self, message: str, *, policy_blocked: bool = False, needs_approval: bool = False,
                 needs_host_consent: bool = False, probe_only: bool = False):
        super().__init__(message)
        self.policy_blocked = policy_blocked
        self.needs_approval = needs_approval
        self.needs_host_consent = needs_host_consent
        # The refusal means only "no approval yet", not "this cannot run": the save-time probe connects anyway, inside
        # the sandbox, to learn the tool list. Nothing else may treat this as permission to start.
        self.probe_only = probe_only

    def result(self, connection_id: str = "") -> Result:
        return Result(False, (connection_id,) if connection_id else (), str(self), self.policy_blocked,
                      self.needs_approval, self.needs_host_consent)


class DeclarationError(ValueError):
    """A capability the user cannot be asked to approve."""


# ── The declaration ──────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Declaration:
    """What a server may reach beyond its own `server/`, `deps/` and `state/`."""
    fs_read: tuple[str, ...] = ()
    fs_write: tuple[str, ...] = ()
    network: bool = False
    env_names: tuple[str, ...] = ()
    server_dir: str | None = None  # the folder the server's code is in; set by the add dialog for user-added servers

    def to_dict(self) -> dict:
        return {"fs_read": list(self.fs_read), "fs_write": list(self.fs_write), "network": self.network,
                "env_names": list(self.env_names), "server_dir": self.server_dir}

    @classmethod
    def from_dict(cls, raw: dict) -> "Declaration":
        if not isinstance(raw, dict):
            raise DeclarationError("The declaration must be an object.")

        def names(key: str) -> tuple[str, ...]:
            value = raw.get(key, [])
            if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v.strip() for v in value):
                raise DeclarationError(f"{key} must be a list of non-empty strings.")
            return tuple(v.strip() for v in value)

        network = raw.get("network", False)
        if not isinstance(network, bool):
            raise DeclarationError("network must be true or false.")
        server_dir = raw.get("server_dir")
        if server_dir is not None and (not isinstance(server_dir, str) or not server_dir.strip()):
            raise DeclarationError("server_dir must be a folder path.")
        return cls(names("fs_read"), names("fs_write"), network, names("env_names"), server_dir.strip() if server_dir else None)


def command_stem(command: str) -> str:
    name = Path(str(command)).name.lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_package_launcher(command: str) -> bool:
    return command_stem(command) in PACKAGE_LAUNCHERS


def _configured_cwd(conn: dict) -> Path | None:
    return Path(conn["cwd"]) if conn.get("cwd") else None


def _script_folder(conn: dict) -> Path | None:
    """The folder of the first argument that is an existing script file, resolved against the configured cwd."""
    base = _configured_cwd(conn)
    for arg in conn.get("args", []):
        arg = str(arg)
        if arg.startswith("-"):
            continue
        candidate = Path(arg)
        if not candidate.is_absolute() and base is not None:
            candidate = base / candidate
        if candidate.suffix.lower() in _SCRIPT_SUFFIXES and candidate.is_file():
            return candidate.resolve().parent
    return None


def server_dir_for(conn: dict) -> Path | None:
    """`server/` for this connection: the folder its code is in, or None when it has none (`python -m x`, `npx pkg`)."""
    stored = (conn.get("sandbox") or {}).get("approval", {}).get("declaration", {}).get("server_dir")
    for value in (stored, conn.get("server_dir")):
        if value:
            return Path(value)
    if conn.get("plugin_id") and conn.get("cwd"):
        return Path(conn["cwd"])
    return _script_folder(conn)


def proposed_declaration(conn: dict) -> Declaration:
    """What the preview starts from for a connection that was never approved: nothing the connection does not already say."""
    folder = server_dir_for(conn)
    return Declaration(
        fs_read=(), fs_write=(),
        network=True,  # nearly every server reaches an API or a sign-in
        env_names=tuple(sorted((conn.get("env") or {}).keys())),
        server_dir=str(folder) if folder else None,
    )


def stored_declaration(conn: dict) -> Declaration | None:
    record = (conn.get("sandbox") or {}).get("approval")
    if not isinstance(record, dict) or not isinstance(record.get("declaration"), dict) or not record.get("digest"):
        return None
    try:
        return Declaration.from_dict(record["declaration"])
    except DeclarationError:
        return None


def validate_declaration(decl: Declaration, conn: dict | None = None) -> Declaration:
    """Refuse anything the sandbox could never be given or that would carry an AI Gator secret. Returns the declaration
    with its paths resolved. `conn` is the stored connection: a folder inside ~/.gator is accepted only when it is that
    connection's own installed skill or plugin folder."""
    for name in decl.env_names:
        if not _ENV_NAME.match(name):
            raise DeclarationError(f"{name!r} is not a valid environment variable name.")
        if name.upper().startswith(RESERVED_ENV_PREFIX):
            raise DeclarationError(f"{name} is reserved for AI Gator and cannot be passed to a server.")
    try:
        fs_read = [str(p) for p in normalize_grant_paths(list(decl.fs_read))]
        fs_write = [str(p) for p in normalize_grant_paths(list(decl.fs_write))]
        server_dir = check_server_folder(conn or {}, decl.server_dir) if decl.server_dir else None
    except PathNotGrantable as exc:
        raise DeclarationError(str(exc)) from exc
    return Declaration(tuple(fs_read), tuple(fs_write), decl.network, tuple(sorted(set(decl.env_names))), server_dir)


def _install_roots() -> list[Path]:
    from config import INSTALLED_SKILLS_DIR, PLUGINS_DIR

    return [INSTALLED_SKILLS_DIR.resolve(), (PLUGINS_DIR / "cache").resolve()]


def _is_own_installed_folder(conn: dict, path: Path) -> bool:
    """True when `path` is inside an installed skill or plugin folder named for this connection's plugin_id.
    Decided here from the stored record; a path a caller supplies is never enough."""
    plugin_id = conn.get("plugin_id")
    if not plugin_id:
        return False
    for root in _install_roots():
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            continue
        return plugin_id in parts
    return False


def check_server_folder(conn: dict, folder: str) -> str:
    """The folder this server's files are read from, resolved, or PathNotGrantable. ~/.gator holds AI Gator's own
    configuration and tokens, so only the connection's own installed folder inside it is ever allowed."""
    resolved = Path(folder).resolve()
    try:
        resolved.relative_to((Path.home() / ".gator").resolve())
    except ValueError:
        return str(normalize_grant_paths([folder])[0])
    if _is_own_installed_folder(conn, resolved):
        return str(resolved)
    raise PathNotGrantable("AI Gator's own folder cannot be given to a server. Only the folder a skill or plugin was installed into can.")


# ── Digests ──────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ServerDigests:
    launch: str
    folder: str | None
    approval: str


def compute_digests(conn: dict, decl: Declaration) -> ServerDigests:
    """Recomputed from the connection and the files on disk every time; nothing stored is trusted.

    The folder that is fingerprinted is the one `decl` names when it names one, so the digest an approval stores
    always covers the folder that same declaration asks for. The stored approval's declaration is what `decl` holds
    on every start (`stored_declaration`), so a start and a fresh approval compute the same thing."""
    folder = Path(decl.server_dir) if decl.server_dir else server_dir_for(conn)
    launch = digests.launch_digest(conn.get("command", ""), conn.get("args", []), decl.env_names,
                                   cwd=conn.get("cwd"), server_dir=folder)
    folder_hash = digests.folder_digest(folder) if folder else None
    reads = list(decl.fs_read) + ([str(folder)] if folder else [])
    approval = digests.approval_digest(launch, folder_hash, reads, decl.fs_write, decl.network, decl.env_names)
    return ServerDigests(launch, folder_hash, approval)


def current_digests(conn: dict) -> ServerDigests | None:
    """Compute current digests without building a preview or launch state (used by consent checks)."""
    decl = stored_declaration(conn) or proposed_declaration(conn)
    try:
        decl = validate_declaration(decl, conn)
        return compute_digests(conn, decl)
    except (DeclarationError, digests.UndigestableFolder):
        return None


def current_approval_digest(conn: dict) -> str | None:
    computed = current_digests(conn)
    return computed.approval if computed else None


# ── Preview ──────────────────────────────────────────────────────────────────────────────────────────────

def _lines(conn: dict, decl: Declaration, folder: Path | None, contained, prepared: bool) -> list[str]:
    command = " ".join([str(conn.get("command", "")), *[str(a) for a in conn.get("args", [])]]).strip()
    lines = [f"Command: {command}"]
    if not contained.contained:
        return lines + ["Runs on this computer with your full user access.", f"Why it runs here and not in the sandbox: {contained.reason}"]
    reads = ([f"{folder} (the server's own files, read only)"] if folder else []) + list(decl.fs_read)
    lines.append("Files it can read: " + ("; ".join(reads) if reads else "only what it is installed with"))
    lines.append("Files it can change: " + ("; ".join(["its own private folder", *decl.fs_write])))
    lines.append("Network: can reach the internet" if decl.network else "Network: none")
    lines.append("Environment: " + (", ".join(decl.env_names) + " (values from this connection)"
                                    if decl.env_names else "nothing beyond a minimal set"))
    if prepared:
        lines.append("Packages are downloaded and installed in the sandbox before the first start.")
    return lines


def preview(conn: dict, declaration: Declaration | None = None) -> dict:
    """What the user is asked to approve for this connection, bound to the digests that approval will carry."""
    decl = declaration or stored_declaration(conn) or proposed_declaration(conn)
    problems: list[str] = []
    try:
        decl = validate_declaration(decl, conn)
    except DeclarationError as exc:
        problems.append(str(exc))
    folder_dir = Path(decl.server_dir) if decl.server_dir else server_dir_for(conn)
    contained = effective(conn, server_dir_name(conn))
    computed = None
    if not problems:
        try:
            computed = compute_digests(conn, decl)
        except digests.UndigestableFolder as exc:
            problems.append(f"The server's folder cannot be fingerprinted: {exc}")
    stored = (conn.get("sandbox") or {}).get("approval") or {}
    return {
        "connection_id": conn.get("id", ""),
        "launch": launch_state(conn),
        "contained": contained.contained,
        "reason": contained.reason,
        "declaration": decl.to_dict(),
        "lines": _lines(conn, decl, folder_dir, contained, bool(conn.get("launch_deps"))),
        "problems": problems,
        "launch_digest": computed.launch if computed else None,
        "folder_digest": computed.folder if computed else None,
        "approval_digest": computed.approval if computed else None,
        "approved": bool(computed and stored.get("digest") == computed.approval),
    }


# ── Stored approval ──────────────────────────────────────────────────────────────────────────────────────

def _load() -> list[dict]:
    from mcp import manager
    return manager._load_connections()


def _find(connection_id: str) -> dict | None:
    return next((c for c in _load() if c.get("id") == connection_id), None)


def _update(connection_id: str, change: Callable[[dict], None]) -> bool:
    """Apply `change` to one stored connection under the manager's mutation lock. False if it no longer exists.

    A change may raise `_StaleLaunch` to abandon the write (the record moved on since the caller looked), which is
    reported as "not applied" rather than an error: a superseded attempt loses, it does not break."""
    from mcp import manager
    with manager._MUTATION_LOCK:
        connections = manager._load_connections()
        target = next((c for c in connections if c.get("id") == connection_id), None)
        if target is None:
            return False
        try:
            change(target)
        except _StaleLaunch:
            return False
        manager._save_connections(connections)
        return True


class _StaleLaunch(Exception):
    """The record is no longer the launch a caller looked at; its write is dropped."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_connection(connection_id: str, change: Callable[[dict], None]) -> bool:
    """Apply `change` to a stored connection under the manager's mutation lock; False if it no longer exists."""
    return _update(connection_id, change)


def approve(connection_id: str, declaration: dict | None = None) -> Result:
    """Store the user's approval of a declaration for this connection, bound to the digests computed now from the
    stored connection and the files on disk. A digest the caller supplies is never taken."""
    conn = _find(connection_id)
    if conn is None or conn.get("transport") != "stdio":
        return Result(False, error="Connection not found")
    try:
        decl = Declaration.from_dict(declaration) if declaration is not None else (stored_declaration(conn) or proposed_declaration(conn))
        if conn.get("plugin_id"):  # an installed server's folder comes from its record, never from the request
            own = server_dir_for(conn)
            decl = replace(decl, server_dir=str(own) if own else None)
        decl = validate_declaration(decl, conn)
        computed = compute_digests(conn, decl)
    except (DeclarationError, digests.UndigestableFolder) as exc:
        return Result(False, (connection_id,), str(exc))
    contained = classify(conn)
    if not contained.contained:
        return Result(False, (connection_id,), "Needs your approval to run on this computer: " + (contained.reason or ""),
                      needs_host_consent=True)
    # A stored failure is hard evidence the sandbox cannot run this server; re-approving the same declaration cannot
    # clear it — the user has not changed what the server can reach. Route to the host consent path instead.
    if not effective(conn, server_dir_name(conn)).contained:
        return Result(False, (connection_id,),
                      "This server cannot run in the sandbox. Allow it to run on this computer instead.",
                      needs_host_consent=True)

    def store(target: dict) -> None:
        sandbox = dict(target.get("sandbox") or {})
        if (sandbox.get("approval") or {}).get("digest") != computed.approval:
            sandbox.pop("baseline", None)  # the packages are rebuilt for what was just approved
        # A new review is a deliberate try at the sandbox, so any runtime finding from an older launch is dropped:
        # the user chose to run it contained, and the next start answers that with fresh evidence.
        sandbox.pop("runtime", None)
        sandbox["approval"] = {"digest": computed.approval, "declaration": decl.to_dict(), "at": _now()}
        target["sandbox"] = sandbox

    if not _update(connection_id, store):
        return Result(False, error="Connection not found")
    return Result(True, (connection_id,))


def approval_is_current(conn: dict) -> bool:
    """The stored approval matches this connection and its files as they are now."""
    decl = stored_declaration(conn)
    if decl is None:
        return False
    try:
        return compute_digests(conn, decl).approval == conn["sandbox"]["approval"]["digest"]
    except digests.UndigestableFolder:
        return False


# ── Policy ───────────────────────────────────────────────────────────────────────────────────────────────

def _probe_declaration(conn: dict) -> Declaration | None:
    """The declaration the add dialog's save-time probe was handed, or None for every other start. It never reaches a
    stored record: it is attached to the in-memory provisional copy for this one connection."""
    raw = conn.get("_probe_declaration")
    if not isinstance(raw, dict):
        return None
    try:
        return Declaration.from_dict(raw)
    except DeclarationError:
        return None


def has_host_consent(conn: dict) -> bool:
    """A verifying native-dialog consent record is stored for this connection as it is now (the host counterpart of
    `approval_is_current`). A missing command, a binary that moved and a record that no longer signs all count as no
    consent."""
    from mcp import consent

    try:
        binary = consent.resolve_binary(conn.get("command", ""))
    except Exception:
        return False
    try:
        return consent.consent_is_current(conn, binary)
    except Exception:
        return False


# ── Launch state ─────────────────────────────────────────────────────────────────────────────────────────
# One question the UI asks about a server: what is stopping it, or is it running? The answer is derived here from
# the stored record and the checks a start would make — never from `sandbox_approved`, `connect_status` alone, or
# the server's name. `decide` is pure so every combination has one tested answer; `launch_state` only reads.

LAUNCH_BLOCKED = "blocked"
LAUNCH_NEEDS_HOST = "needs_host"
LAUNCH_NEEDS_REVIEW = "needs_review"
LAUNCH_NEEDS_PREPARE = "needs_prepare"
LAUNCH_CONNECTING = "connecting"
LAUNCH_CONNECTED = "connected"
LAUNCH_FAILED = "failed"
LAUNCH_DISABLED = "disabled"

# The order of precedence, strongest refusal first. A state earlier in this list is what the row shows when more
# than one could apply: a policy block hides every other reason, and a server waiting for host approval is not
# "failed" because its last start was refused.
LAUNCH_PRECEDENCE = (LAUNCH_BLOCKED, LAUNCH_NEEDS_HOST, LAUNCH_NEEDS_REVIEW, LAUNCH_NEEDS_PREPARE,
                     LAUNCH_CONNECTING, LAUNCH_CONNECTED, LAUNCH_FAILED, LAUNCH_DISABLED)


@dataclass(frozen=True)
class LaunchInputs:
    """Everything `decide` is allowed to look at, as plain facts. Built by `launch_inputs` from a stored record."""
    transport: str = "stdio"
    policy_blocked: str = ""        # the administrator's refusal, or ""
    host_reason: str = ""           # why it must run on the host, or "" when it can be contained
    host_approved: bool = False     # a current native-dialog consent is stored
    approval_current: bool = False  # a current sandbox review is stored (stdio)
    needs_prepare: bool = False     # its packages are built somewhere other than deps/
    connecting: bool = False        # a connect worker is running
    enabled: bool = True
    error: str = ""                 # the last connect/health failure, in words


@dataclass(frozen=True)
class LaunchState:
    state: str
    reason: str = ""


def _headline(error: str) -> str:
    """The cause line of a failure. The server's own stderr follows it in the stored error (banners, promotions, log
    lines); that is evidence for a log, not something to put in a row as if we had said it."""
    for line in error.splitlines():
        if line.strip():
            return line.strip()
    return ""


def decide(inputs: LaunchInputs) -> LaunchState:
    """The one launch state for these facts. Pure: no I/O, no clock, no stored record beyond what is passed in.

    Precedence: blocked > needs_host > needs_review > needs_prepare > connecting > connected > failed. A state that
    is not reached by that order is not shown, so a row has exactly one next step."""
    if inputs.policy_blocked:
        return LaunchState(LAUNCH_BLOCKED, inputs.policy_blocked)
    if inputs.host_reason and not inputs.host_approved:
        return LaunchState(LAUNCH_NEEDS_HOST, inputs.host_reason)
    if inputs.transport == "stdio" and not inputs.host_reason:
        if not inputs.approval_current:
            return LaunchState(LAUNCH_NEEDS_REVIEW, "This server needs your approval before it can start.")
        if inputs.needs_prepare:
            return LaunchState(LAUNCH_NEEDS_PREPARE, "This server's packages need to be prepared before it can start.")
    if inputs.connecting:
        return LaunchState(LAUNCH_CONNECTING, "")
    if inputs.error:
        return LaunchState(LAUNCH_FAILED, _headline(inputs.error))
    if not inputs.enabled:
        # The user switched it off and nothing failed: the row reads "Off", not a failure it is not.
        return LaunchState(LAUNCH_DISABLED, "")
    return LaunchState(LAUNCH_CONNECTED, "")


def server_dir_name(conn: dict) -> str | None:
    """The resolved server folder as `server_dir_for` has it, or None. Kept as a name so the containment check (a
    lower-level module) never imports this one back."""
    folder = server_dir_for(conn)
    return str(folder) if folder else None


def _needs_prepare(conn: dict) -> bool:
    return bool(conn.get("launch_deps")) and not _baseline(conn)


def _host_policy_error(conn: dict) -> str:
    """Why administrator policy refuses this host MCP launch, or "" when user consent may proceed."""
    from mcp import consent
    from sandbox import policy as policy_store

    policy = policy_store.load_policy()
    if policy.host_mcp_user_consent:
        return ""
    try:
        binary = consent.resolve_binary(conn.get("command", ""))
    except Exception:
        return "This server needs an administrator's approval to run on this computer."
    return consent.administrator_override_error(conn, binary)



def launch_inputs(conn: dict) -> LaunchInputs:
    """Read the facts `decide` needs from a stored record. Read-only: nothing is written and nothing is started."""
    from mcp import consent

    transport = conn.get("transport", "http")
    blocked = policy_error(conn) if transport == "stdio" else ""
    host_reason = consent.needs_consent(conn) if transport == "stdio" and not blocked else ""
    on_host = transport == "stdio" and bool(host_reason)
    if on_host and not blocked:
        blocked = _host_policy_error(conn)
    return LaunchInputs(
        transport=transport,
        policy_blocked=blocked,
        host_reason=host_reason,
        host_approved=has_host_consent(conn) if on_host else True,
        approval_current=True if transport != "stdio" else (True if on_host else approval_is_current(conn)),
        needs_prepare=(not on_host) and transport == "stdio" and _needs_prepare(conn),
        connecting=conn.get("connect_status") == "connecting",
        enabled=conn.get("enabled", True) is not False,
        error=str(conn.get("connect_error") or ""),
    )


def launch_state(conn: dict) -> dict:
    """The row's launch state as data: {"state", "reason", "host_consent_available"}."""
    from mcp import consent

    state = decide(launch_inputs(conn))
    return {
        "state": state.state,
        "reason": state.reason,
        # A host state whose dialog cannot be drawn (backend not launched by the app) must not offer a button that
        # fails; the row says what to do instead.
        "host_consent_available": consent.have_key() if state.state == LAUNCH_NEEDS_HOST else False,
    }


_STEP_REVIEW = "review"
_STEP_HOST = "host"
_STEP_SECRETS = "secrets"  # pragma: allowlist secret
_STEP_PREPARE = "prepare"
_STEP_START = "start"


def _sandbox_approved(conn: dict) -> bool:
    """The connection carries an approval: a sandbox review digest was stored. This is the same fact the row exposes
    as `sandbox_approved`, so the stepper and the Settings row agree on what "reviewed" means."""
    return bool(((conn.get("sandbox") or {}).get("approval") or {}).get("digest"))


def _is_on(conn: dict) -> bool:
    """The user has the server switched on and its last connect did not fail."""
    return bool(conn.get("enabled", True)) and not str(conn.get("connect_error") or "")


def setup_steps(conn: dict) -> list[dict]:
    """The ordered setup steps this connection still needs, as data for a stepping dialog. A step is skipped when the
    server does not need it, so both entry points (a manual connect, a skill install) render from one list. `state` is
    "done" for a cleared step, "current" for the one the user must do next, "pending" after it, and "failed"/"blocked"
    for the launch state's own terminal outcomes.

    Each step is judged by its own evidence (an approval digest, a missing-secret list, a built baseline, the server
    being on), never by re-deriving the launch state. Secrets come first among the not-done steps: a server with
    unfilled keys cannot be used until they are entered, so the dialog points at them even though the review step is
    listed before them."""
    state = launch_state(conn)
    connection_state = state["state"]
    steps: list[dict] = []

    # A host server is one the sandbox cannot run — either by kind (a listener, a browser launcher) or because a
    # stored runtime finding showed it failing there. Judged by `effective`, the same call consent.needs_consent makes,
    # so a server the sandbox was tried on and could not run still gets the Allow step instead of a review that leads
    # nowhere. Its "done" is a stored host consent (which is recorded before the server connects), not "is on yet".
    if conn.get("transport") == "stdio" and effective(conn, server_dir_name(conn)).contained is False:
        steps.append({"key": _STEP_HOST, "state": "done" if has_host_consent(conn) else "pending",
                      "detail": state["reason"] if connection_state == LAUNCH_NEEDS_HOST else ""})
    elif conn.get("transport") == "stdio":
        # Done only while the stored approval still matches the server: a stale digest is the same "needs your
        # approval" the row shows, so Allow stays the step to do instead of a Start that would be refused.
        reviewed = _sandbox_approved(conn) and connection_state != LAUNCH_NEEDS_REVIEW
        steps.append({"key": _STEP_REVIEW, "state": "done" if reviewed else "pending", "detail": ""})

    if conn.get("missing_secrets"):
        steps.append({"key": _STEP_SECRETS, "state": "pending", "detail": ", ".join(conn["missing_secrets"])})

    if conn.get("launch_deps"):
        steps.append({"key": _STEP_PREPARE, "state": "done" if _baseline(conn) else "pending", "detail": ""})

    steps.append({"key": _STEP_START, "state": "done" if _is_on(conn) else "pending", "detail": ""})

    if steps:  # the one step the user must do next: secrets first, else the first not-done step
        current = next((s for s in steps if s["key"] == _STEP_SECRETS and s["state"] == "pending"), None)
        if current is None:
            current = next((s for s in steps if s["state"] == "pending"), None)
        if current is not None:
            current["state"] = "current"
            if current["key"] == _STEP_PREPARE and conn.get("id"):
                # A build that failed while the dialog was closed ("keep going in the background") is shown with its
                # reason when the dialog opens again, instead of a fresh Prepare that hides why the last one stopped.
                failed = last_prepare_error(conn["id"])
                if failed:
                    current.update(state="failed", detail=failed)
    if connection_state in (LAUNCH_FAILED, LAUNCH_BLOCKED) and steps:
        steps[-1]["state"] = connection_state
        steps[-1]["detail"] = state["reason"]
    return steps


def record_needs_host(connection_id: str, error: str, should_record: Callable[[], bool] | None = None,
                      reason: str | None = None) -> bool:
    """Store that a contained start failed in a way the sandbox caused, so the row offers the host instead of the
    same failing start. The reason comes from `classify_failure`; a failure the server itself caused writes nothing.

    A caller that has already recognised the sandbox's doing from something other than an error (a server that
    reports a browser sign-in it cannot open) passes its own `reason`, and `error` is then only the evidence kept.

    `should_record` is checked under the mutation lock (the caller passes its connect fence), so a cancelled or
    superseded attempt never writes. A finding is bound to the launch it was seen on: changing the command, args or
    environment makes it stale and the server is judged afresh by `launch_state`."""
    reason = reason or classify_failure(error)
    if not reason:
        return False

    def change(target: dict) -> None:
        if should_record is not None and not should_record():
            raise _StaleLaunch()
        if not classify(target).contained:
            # Already a host server by kind; the consent flow owns it. Abandon the write so the caller is told the
            # finding did not apply, rather than reading a success that stored nothing.
            raise _StaleLaunch()
        sandbox = dict(target.get("sandbox") or {})
        sandbox["runtime"] = {"host_reason": reason, "error": str(error)[:400],
                              "launch": launch_fields(target, server_dir_for(target)), "at": _now()}
        target["sandbox"] = sandbox

    return _update(connection_id, change)


def clear_needs_host(connection_id: str) -> bool:
    """Forget a runtime finding, so the next attempt tries the sandbox again (the launch is judged by kind as before).
    Called when the user re-approves the server or changes how it starts."""
    def change(target: dict) -> None:
        if isinstance(target.get("sandbox"), dict):
            target["sandbox"].pop("runtime", None)

    return _update(connection_id, change)


def policy_error(conn: dict) -> str:
    """Why the administrator's policy refuses to start this stdio server right now, or "". Read fresh on every call.
    The pin check uses the `launch_deps` stored on the record, so it holds for a cached connection after a policy change."""
    from mcp.manager import BUNDLE_STDIO_BLOCKED_MSG
    from sandbox import policy as policy_store

    if not conn.get("plugin_id"):
        return ""
    # Read through the module so a test that points `policy.policy_path` elsewhere is honoured here too.
    policy = policy_store.load_policy()
    if policy.block_bundle_stdio_mcp:
        return BUNDLE_STDIO_BLOCKED_MSG
    deps = conn.get("launch_deps")
    if policy.require_pinned_installs and deps:
        from marketplace.mcp_inference import PINNED_INSTALLS_MCP_MSG, unpinned_requirements

        if unpinned_requirements(deps.get("dependencies", []), deps.get("python", "")):
            return PINNED_INSTALLS_MCP_MSG
    return ""


# ── Baseline and preparation ─────────────────────────────────────────────────────────────────────────────

_prepare_locks: dict[str, threading.Lock] = {}
_prepare_locks_guard = threading.Lock()


def _prepare_lock(connection_id: str) -> threading.Lock:
    with _prepare_locks_guard:
        return _prepare_locks.setdefault(connection_id, threading.Lock())


def _baseline(conn: dict) -> str | None:
    return ((conn.get("sandbox") or {}).get("baseline") or {}).get("content")


def _current_content(conn: dict) -> str:
    folder = server_dir_for(conn)
    if folder is None:
        raise StartRefused("This server has no folder to prepare.")
    return digests.content_digest(folder, preparation.deps_dir(conn["id"]))


def _drop_baseline(target: dict) -> None:
    if isinstance(target.get("sandbox"), dict):
        target["sandbox"].pop("baseline", None)


def _discard_cancelled(connection_id: str) -> Result:
    """A cancelled build keeps nothing: no `deps/` and no baseline, so the prepare step is still to do."""
    shutil.rmtree(preparation.deps_dir(connection_id), ignore_errors=True)
    _update(connection_id, _drop_baseline)
    return Result(False, (connection_id,), preparation.CANCELLED_MSG)


def prepare(conn: dict, only_if_unbuilt: bool = False, progress: dict | None = None) -> Result:
    """Build this server's packages in the preparation sandbox and record the baseline of what was built. Needs a
    current approval: the user has seen that packages are downloaded and where the network is on.

    `only_if_unbuilt` is for the automatic callers (a start, a health check): they decided to build before they had
    the lock, so a build finished by whoever held it meanwhile is used instead of being wiped and built again."""
    connection_id = conn["id"]
    deps = conn.get("launch_deps")
    if not deps:
        return Result(True, (connection_id,))
    if not approval_is_current(conn):
        return Result(False, (connection_id,), "Needs your approval before its packages are prepared.", needs_approval=True)
    uv = shutil.which("uv")
    if not uv:
        return Result(False, (connection_id,), "This server needs uv, which isn't installed. Install it from https://docs.astral.sh/uv/ and try again.")
    with _prepare_lock(connection_id):
        if only_if_unbuilt:
            stored = _find(connection_id)
            if stored is not None and _baseline(stored):
                return Result(True, (connection_id,))
        # End this server's running processes first. Preparing wipes `deps/`, and a process started under an earlier
        # approval holds files in the old `deps/venv`: Windows then refuses the delete and the rebuild fails. The next
        # start spawns a fresh process under the new approval.
        release_all_for(connection_id)
        # The old baseline describes the `deps/` about to be wiped. Dropped first, so a backend that dies mid-build
        # leaves a server that still needs preparing, never a stale baseline that refuses every start as modified.
        _update(connection_id, _drop_baseline)
        built = preparation.prepare_python(connection_id, deps.get("dependencies", []), deps.get("python", ""), Path(uv),
                                           progress=progress)
        if not built.ok:
            _update(connection_id, _drop_baseline)
            return Result(False, (connection_id,), built.error)
        if preparation.cancelled(progress):
            return _discard_cancelled(connection_id)
        if effective(conn, server_dir_name(conn)).contained is False:
            # A server that runs on this computer needs the sandbox's Low label reset on what was just built. It is a
            # phase of preparing, shown on the progress bar, rather than a silent half-minute inside the start; a
            # failure leaves no baseline, so the prepare step stays to do and Try again builds afresh.
            if progress is not None:
                progress["phase"] = "relabel"
            try:
                preparation.make_host_runnable(preparation.deps_dir(connection_id))
            except RuntimeError as exc:
                _update(connection_id, _drop_baseline)
                return Result(False, (connection_id,), str(exc))
        try:
            content = _current_content(conn)
        except (digests.UndigestableFolder, StartRefused) as exc:
            shutil.rmtree(preparation.deps_dir(connection_id), ignore_errors=True)
            return Result(False, (connection_id,), str(exc))
        if preparation.cancelled(progress):
            return _discard_cancelled(connection_id)

        def store(target: dict) -> None:
            sandbox = dict(target.get("sandbox") or {})
            sandbox["baseline"] = {"content": content, "at": _now()}
            target["sandbox"] = sandbox

        _update(connection_id, store)
    return Result(True, (connection_id,))


# ── Background preparation jobs ──────────────────────────────────────────────────────────────────────────
# The build is the unchanged synchronous `prepare`; a job only records that it is running and how it ended, so a
# dialog can return at once and poll for progress while the packages build in a worker thread.

_PREPARE_JOBS: dict[str, dict] = {}
_PREPARE_JOBS_LOCK = threading.Lock()
_PREPARE_JOB_SEQ = itertools.count()


def _job_for(connection_id: str) -> dict | None:
    with _PREPARE_JOBS_LOCK:
        return next((j for j in _PREPARE_JOBS.values()
                     if j["connection_id"] == connection_id and j["state"] == "running"), None)


def start_prepare_job(conn: dict, on_success: Callable[[str], None] | None = None) -> str:
    """Prepare in a worker thread so the dialog can show progress. The build itself is the unchanged synchronous
    `prepare`; this only records that it is running and how it ended. One job per connection: a second request while
    one runs returns that job's id instead of wiping and rebuilding the folder underneath it.

    `on_success` runs in the worker once the build succeeds, with the connection id. The prepare route passes the
    server's start here, so preparation still ends with the server running exactly as the synchronous route did; a
    start that raises is caught and does not turn a built server into a failed job."""
    running = _job_for(conn["id"])
    if running is not None:
        return running["id"]
    job = {"id": uuid.uuid4().hex, "connection_id": conn["id"], "state": "running", "error": "",
           "progress": {"phase": "starting"}}
    with _PREPARE_JOBS_LOCK:
        job["seq"] = next(_PREPARE_JOB_SEQ)
        _PREPARE_JOBS[job["id"]] = job

    def run():
        try:
            result = prepare(dict(conn), progress=job["progress"])
            job["error"] = "" if result.ok else (result.error or "Preparation failed.")
        except Exception as exc:  # a crash is a failed job, never a lost request
            job["error"] = f"Preparation failed: {exc}"
        # If the user cancelled while we were preparing, keep the cancelled state
        # and skip both the error overwrite and the on_success callback.
        with _PREPARE_JOBS_LOCK:
            if job.get("state") == "cancelled":
                return
            job["state"] = "failed" if job["error"] else "done"
        if job["state"] == "done" and on_success is not None:
            try:
                on_success(conn["id"])
            except Exception as exc:  # the server is built; a refused start is recorded by the manager's own path
                _log.warning("[mcp] start after preparation failed for %s: %s", conn["id"], exc)

    threading.Thread(target=run, daemon=True).start()
    return job["id"]


def cancel_prepare_job(job_id: str) -> bool:
    """Mark a running preparation job as cancelled. The step running now finishes; the build then stops and keeps
    nothing, so the server is left unprepared rather than silently prepared after the user said no.
    Returns False if the job was not found or is already done."""
    with _PREPARE_JOBS_LOCK:
        job = _PREPARE_JOBS.get(job_id)
        if job is None or job["state"] not in ("running",):
            return False
        job["state"] = "cancelled"
        # The worker holds this same dict: the flag is how the build learns of the cancel and discards its result.
        job["progress"]["cancelled"] = True
        job["progress"]["phase"] = "cancelled"
        return True


def prepare_job(job_id: str) -> dict | None:
    with _PREPARE_JOBS_LOCK:
        job = _PREPARE_JOBS.get(job_id)
        return dict(job) if job else None


def last_prepare_error(connection_id: str) -> str:
    """Why this connection's latest preparation failed, or "" when it did not (running, done, cancelled, none yet)."""
    with _PREPARE_JOBS_LOCK:
        jobs = [j for j in _PREPARE_JOBS.values() if j["connection_id"] == connection_id]
    latest = max(jobs, key=lambda j: j["seq"], default=None)
    return latest["error"] if latest is not None and latest["state"] == "failed" else ""


def prepare_running(connection_id: str) -> bool:
    """A background prepare for this connection is in flight right now."""
    job = _job_for(connection_id)
    return job is not None and job["state"] == "running"


def ensure_prepared(conn: dict) -> None:
    """Prepare a server that has no baseline yet (first start, or a connection from before preparation existed).
    A server whose files no longer match its baseline is refused by the start itself, never silently rebuilt.
    A provisional record (one the manager is still connecting, so it has no stored id yet) has nothing to prepare."""
    if not conn.get("launch_deps"):
        return
    if not conn.get("id"):
        return
    stored = _find(conn["id"])
    if _baseline(conn) or (stored is not None and _baseline(stored)):
        return
    result = prepare(conn, only_if_unbuilt=True)
    if not result.ok:
        raise StartRefused(result.error, needs_approval=result.needs_approval)


# ── Runtime plan ─────────────────────────────────────────────────────────────────────────────────────────

NODE_COMMANDS = ("node", "npx", "npm")
_NOT_FOUND = "The command '{command}' for this MCP server wasn't found on PATH. Install it and restart AI Gator."


@dataclass(frozen=True)
class RuntimePlan:
    argv: list[str]
    runtime_paths: list[Path]
    path_prepend: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    read_paths: list[Path] = field(default_factory=list)


def _which(command: str) -> Path:
    from proc_utils import ensure_bundled_node_on_path

    ensure_bundled_node_on_path()
    found = shutil.which(command)
    if not found:
        raise StartRefused(_NOT_FOUND.format(command=command))
    return Path(found)


def _absolute_args(args: Iterable[str], folder: Path | None, cwd: Path | None) -> list[str]:
    """The contained working folder is `state/`, so an argument that names a file in the server's folder is made absolute."""
    bases = [b for b in (cwd, folder) if b]
    out: list[str] = []
    for arg in map(str, args):
        if arg and not arg.startswith("-") and not Path(arg).is_absolute():
            hit = next((str(b / arg) for b in bases if (b / arg).is_file()), None)
            arg = hit or arg
        out.append(arg)
    return out


_UV_OPTIONS_WITH_VALUE = ("-p", "--python", "-w", "--with", "--index", "--extra", "--group",
                          "--env-file", "--cache-dir", "--directory", "--project", "--package")


def _uv_command_args(args: list[str]) -> list[str]:
    """The uv command and everything after it. `uv run [OPTIONS] <command> [args...]`: the server's own script
    arguments follow the command, and uv's options (some of which take a separate value) come before it."""
    i = 1 if args and args[0] == "run" else 0
    while i < len(args):
        token = args[i]
        if not token.startswith("-"):
            return args[i:]
        if token in _UV_OPTIONS_WITH_VALUE:
            i += 1  # the option's own value is not the command
        i += 1
    return []


def _node_ca_env() -> dict[str, str]:
    """The corporate MITM CA, forwarded to a contained npm/npx so its TLS verifies exactly as it does on the host.
    The sandbox's environment allow-list drops every host variable that is not in its whitelist, so `NODE_EXTRA_CA_CERTS`
    never reaches the child on its own; the plan carries it back."""
    value = os.environ.get("NODE_EXTRA_CA_CERTS")
    if not value:
        return {}
    return {"NODE_EXTRA_CA_CERTS": value}


def _node_ca_read() -> list[Path]:
    """The ready-to-read path of that CA file, if it still exists (it may be on the cloud image too)."""
    value = _node_ca_env().get("NODE_EXTRA_CA_CERTS")
    if not value:
        return []
    path = Path(value)
    return [path] if path.is_file() else []


def _windows_shim_entry(stem: str, runtime: NodeRuntime, exe: Path) -> Path | None:
    """The real Node program behind a Windows npm/npx batch shim, or None when no reroute applies.

    A `.cmd`/`.bat` shim cannot be started by CreateProcessW inside an AppContainer (the batch, or the `node` child
    it kicks, exits with STATUS_DLL_INIT_FAILED / "Access is denied"), so a contained node server that uses npx or npm
    must call `node <prefix>/node_modules/npm/bin/<cli>.js` directly instead: the exact command the shim would run."""
    if sys.platform != "win32" or stem not in ("npx", "npm"):
        return None
    if not exe.name.lower().endswith((".cmd", ".bat")):
        return None
    # The runtime's own folder carries its npm/npx JS (the Node installer ships npm there, and the managed copy
    # is a full tree copy), so the reroute works for a system node the container can read too.
    candidate = runtime.folder / "node_modules" / "npm" / "bin" / (("npx" if stem == "npx" else "npm") + "-cli.js")
    return candidate if candidate.exists() else None


def plan_runtime(conn: dict, folder: Path | None) -> RuntimePlan:
    command = str(conn.get("command", ""))
    stem = command_stem(command)
    cwd = _configured_cwd(conn)
    args = _absolute_args(conn.get("args", []), folder, cwd)
    paths: list[Path] = [folder] if folder else []

    if conn.get("launch_deps"):
        if stem != "uv" or not args:
            raise StartRefused("This server's launch command is not one AI Gator can prepare.")
        deps = preparation.deps_dir(conn["id"])
        command_and_args = _uv_command_args(args)
        if not command_and_args:
            raise StartRefused("This server's launch command is not one AI Gator can prepare.")
        return RuntimePlan([str(preparation.venv_python(deps)), *command_and_args], [*paths, deps])

    exe = _which(command)
    if stem in NODE_COMMANDS:
        sibling = shutil.which("node", path=str(exe.parent))
        runtime = containable_node(Path(sibling) if sibling else exe)
        if runtime is None:
            raise StartRefused("Node cannot run inside the sandbox on this computer, so this server needs your approval to run on this computer.",
                               needs_host_consent=True)
        prepend = [str(runtime.folder)] if runtime.managed else []
        paths.append(runtime.folder)
        plan_env: dict[str, str] = {}
        plan_read: list[Path] = []
        cli = _windows_shim_entry(stem, runtime, exe)
        if cli is not None:
            # On Windows npm and npx are batch shims (`npx.CMD`). CreateProcessW cannot start a batch file inside
            # an AppContainer (the batch, or the hand-kicked `node` child, exits with STATUS_DLL_INIT_FAILED /
            # "Access is denied"), so reroute the shim to the real Node program, `node <prefix>/node_modules/npm/bin/<cli>`,
            # exactly the command the shim would run. The node folder goes first on PATH so a child `node` spawned
            # by npx/npm (npx-cli.js spawns `node` by name) resolves to the containable copy, not the system node
            # the container cannot run (spike 2026-12-08).
            argv = [str(runtime.exe), str(cli), *args]
            prepend = [str(runtime.folder)]
        else:
            run_exe = runtime.folder / exe.name if runtime.managed else exe
            argv = [str(run_exe), *args]
        plan_env.update(_node_ca_env())
        plan_read += _node_ca_read()
        return RuntimePlan(argv, paths, prepend, plan_env, plan_read)

    return RuntimePlan([str(exe), *args], [*paths, exe.parent])


# ── Starting ─────────────────────────────────────────────────────────────────────────────────────────────

def service_cfg(conn: dict) -> dict:
    """The launch config the pool is keyed on. A changed approval or a different connection never shares a process."""
    cfg = {
        "command": conn.get("command", ""),
        "args": conn.get("args", []),
        "env": conn.get("env", {}),
        "name": conn.get("name", ""),
        "connection_id": conn.get("id", ""),
    }
    if conn.get("cwd"):
        cfg["cwd"] = conn["cwd"]
    if approval_is_current(conn):
        cfg["approval_digest"] = conn["sandbox"]["approval"]["digest"]
    return cfg


def _gate(conn: dict, host: bool = False) -> Declaration:
    """Everything that must hold for this start. Checked on every process creation, not remembered.

    `host=True` is the host start of a server that cannot run contained: not being contained is why it starts there,
    so that one refusal is skipped; the host consent is checked by `host_start` itself."""
    blocked = policy_error(conn)
    if blocked:
        raise StartRefused(blocked, policy_blocked=True)
    contained = effective(conn, server_dir_name(conn))
    if not host and not contained.contained:
        raise StartRefused("Needs your approval to run on this computer: " + (contained.reason or ""), needs_host_consent=True)
    if not approval_is_current(conn):
        raise StartRefused("Needs your approval before it can start.", needs_approval=True)
    try:
        validate_declaration(stored_declaration(conn), conn)
        folder = server_dir_for(conn)
        if folder:
            check_server_folder(conn, str(folder))
    except (DeclarationError, PathNotGrantable) as exc:
        raise StartRefused(str(exc)) from exc
    if conn.get("launch_deps"):
        baseline = _baseline(conn)
        try:
            unchanged = bool(baseline) and _current_content(conn) == baseline
        except (digests.UndigestableFolder, StartRefused):
            unchanged = False
        if not unchanged:
            raise StartRefused("The server's files changed since its packages were prepared. Prepare it again to continue.")
    return stored_declaration(conn)  # approval_is_current guarantees it exists


def _launcher_caches(conn: dict, state: Path) -> dict[str, str]:
    if not is_package_launcher(conn.get("command", "")):
        return {}
    return {"npm_config_cache": str(state / ".npm"), "UV_CACHE_DIR": str(state / ".uv-cache"),
            "UV_PYTHON_INSTALL_DIR": str(state / ".uv-python")}


_start_locks: dict[str, threading.Lock] = {}
_start_locks_guard = threading.Lock()


def _start_lock(connection_id: str) -> threading.Lock:
    """One start at a time per connection: the digests are checked and the grants made under the same lock, so the
    files cannot change between the check and the grant by another start of the same server."""
    with _start_locks_guard:
        return _start_locks.setdefault(connection_id, threading.Lock())


def _precheck(conn: dict) -> None:
    """The refusals that need no hashing, so a missing approval is reported before a missing command."""
    blocked = policy_error(conn)
    if blocked:
        raise StartRefused(blocked, policy_blocked=True)
    contained = effective(conn, server_dir_name(conn))
    if not contained.contained:
        raise StartRefused("Needs your approval to run on this computer: " + (contained.reason or ""), needs_host_consent=True)


def _start_key(conn: dict) -> str:
    """The stable key a start uses for its sandbox container, its `state/` home and its deps folder.

    A stored connection uses its id. A save-time probe has no stored id yet — the record is not persisted at the
    moment it runs — but the sandbox start still needs a per-server key to plan its container and folders. Derive one
    from the probe's own declaration and command so repeated probes of the same review reuse one throwaway home, and
    `sweep_orphans` (which keeps only live stored ids) deletes it once the backend restarts."""
    connection_id = conn.get("id")
    if connection_id:
        return connection_id
    seed = f"{conn.get('command', '')}\0{json.dumps(conn.get('args') or [], sort_keys=True)}"
    raw = conn.get("_probe_declaration")
    if raw:
        seed += "\0" + json.dumps(raw, sort_keys=True, default=str)
    return "probe:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def spawn(conn: dict) -> SandboxProcess:
    """Start this server in its sandbox. Raises StartRefused with the reason when it cannot be started."""
    from mcp import trace
    _bucket = trace.safe_bucket(conn.get("id", ""), conn.get("command", ""))
    _trace = trace.Call()
    _trace.mark("precheck")
    key = _start_key(conn)
    with _start_lock(key):
        _precheck(conn)
        folder = server_dir_for(conn)
        plan = plan_runtime(conn, folder)
        _trace.mark("plan")
        probe = _probe_declaration(conn)
        if probe is not None:
            # The save probe grants exactly what the review will show, checked against the same rules an approval is.
            try:
                decl = validate_declaration(probe, conn)
            except DeclarationError as exc:
                raise StartRefused(str(exc)) from exc
        else:
            decl = _gate(conn)  # hashes the files now, immediately before anything is granted
        _trace.mark("gate")
        deps = preparation.deps_dir(key) if conn.get("launch_deps") else None
        layout = layout_for(key, folder or server_home(key), deps)
        declared = {name: (conn.get("env") or {})[name] for name in decl.env_names if name in (conn.get("env") or {})}
        try:
            env = contained_env(layout, declared)
        except ValueError as exc:
            raise StartRefused(str(exc)) from exc
        env.update(_launcher_caches(conn, layout.state))
        if plan.path_prepend:
            env["PATH"] = os.pathsep.join([*plan.path_prepend, env.get("PATH", "")])
        env.update(plan.env)
        read_paths = [Path(p) for p in decl.fs_read]
        for extra in plan.read_paths:
            if extra.resolve() not in [p.resolve() for p in read_paths]:
                read_paths.append(extra)
        try:
            proc = spawn_sandboxed(SpawnRequest(
                argv=plan.argv, cwd=layout.state, env=env,
                runtime_paths=plan.runtime_paths, read_paths=read_paths,
                write_paths=[layout.state, *[Path(p) for p in decl.fs_write]],
                network=decl.network, container=key,
            ))
            _trace.mark("launch_sandbox")
            trace.record(_bucket, "spawn_total", _trace.total_ms())
            trace.emit(_bucket, "start", _trace)
            return proc
        except SandboxUnavailable as exc:
            raise StartRefused(str(exc)) from exc


def host_start(conn: dict) -> SandboxProcess:
    """Start a server that cannot run contained, outside the sandbox, behind a verifying native-dialog consent.

    The binary is resolved and hashed once, under the connection's start lock, and that same path is handed to Popen.
    A stored record that no longer verifies or no longer matches the current digest is no consent: the caller gets
    `needs_host_consent` and must ask through the native dialog before calling again. A prepared server also does the
    `deps/` baseline comparison here, because the approval digest covers `server/` only."""
    from mcp import consent

    with _start_lock(conn.get("id") or str(conn.get("command", ""))):
        # A policy block is checked here rather than through `_precheck`: that helper also refuses a server that
        # cannot be contained, which is every server this function exists to start.
        blocked = policy_error(conn)
        if blocked:
            raise StartRefused(blocked, policy_blocked=True)
        if not consent.needs_consent(conn):
            raise StartRefused("This server can run in the sandbox; it is started there.")
        binary = consent.resolve_binary(conn.get("command", ""))
        if not consent.consent_is_current(conn, binary):
            if not consent.have_key():
                raise StartRefused(
                    "This server needs your approval to run on this computer, and this AI Gator was started without "
                    "the consent channel. Relaunch AI Gator from the app to approve it.", needs_host_consent=True)
            raise StartRefused("This server needs your approval to run on this computer.", needs_host_consent=True)
        # The user's native-dialog consent is not enough when the administrator requires a matching exception:
        # `host_mcp_user_consent: false` (also the fail-closed policy) makes this refuse unless one matches.
        override = consent.administrator_override_error(conn, binary)
        if override:
            raise StartRefused(override)
        from mcp import trace
        _bucket = trace.safe_bucket(conn.get("id", ""), conn.get("command", ""))
        _trace = trace.Call()
        argv = None
        if conn.get("launch_deps"):
            _gate(conn, host=True)  # re-runs the deps/ baseline comparison the approval digest does not cover
            # Preparation already installed the packages; the checked deps/ is what runs, not a second download.
            argv = plan_runtime(conn, server_dir_for(conn)).argv
            preparation.make_host_runnable(preparation.deps_dir(conn["id"]))
            _trace.mark("host_prepare")
        proc = consent.spawn_host(conn, binary, argv)
        _trace.mark("host_spawn")
        trace.record(_bucket, "host_start_total", _trace.total_ms())
        trace.emit(_bucket, "host_start", _trace)
        return proc


def start_client(conn: dict, pooled: bool = True) -> StdioMCPClient:
    """The one way a stdio server is started. Refusals raise StartRefused before anything runs; preparation happens
    first and outside the pool lock, because it can take minutes."""
    stored = False
    if conn.get("id"):
        # The approval and the host consent are read from the stored record, never from the caller's copy of it: a tool
        # handler holds the record as it was when the tool was registered, and the user may have stored the review since.
        record = _find(conn["id"])
        stored = record is not None
        conn = record or conn
    blocked = policy_error(conn)
    if blocked:
        raise StartRefused(blocked, policy_blocked=True)
    contained = effective(conn, server_dir_name(conn)).contained
    # Save-time probes (manager `_probe`) are the add dialog asking a new server how many tools it has. They are not
    # the user's consent to run it: the record has no stored approval yet, and every real start and tool call is held
    # until one is stored. A host start is never a probe; it always needs the native-dialog consent.
    probed = _probe_declaration(conn) is not None
    if conn.get("probe_only") and not probed:
        raise StartRefused(_PROBE_ONLY_MSG, needs_approval=True, probe_only=True)
    if conn.get("id") and contained and not probed and not approval_is_current(conn):
        raise StartRefused(_PROBE_ONLY_MSG, needs_approval=True)
    if not contained and conn.get("id") and not probed and not has_host_consent(conn):
        raise StartRefused("This server needs your approval to run on this computer. In Settings → Connections, open "
                           "its Permissions and click 'Allow on this computer…'.", needs_host_consent=True)
    from mcp import trace
    _bucket = trace.safe_bucket(conn.get("id", ""), conn.get("command", ""))
    if not probed:
        _t = trace.now_ns()
        ensure_prepared(conn)
        trace.record(_bucket, "ensure_prepared", (trace.now_ns() - _t) / 1e6)
    if conn.get("id"):
        conn = _find(conn["id"]) or conn  # preparation stores the baseline the start checks
    cfg = service_cfg(conn)

    def removed() -> bool:
        return stored and _find(conn["id"]) is None

    if not contained:
        # A host start is gated by the native-dialog consent (host_start), not the contained approval: the first
        # connect of a host-only server has no contained approval and must not be refused for that.
        cfg["host"] = True  # a host client never shares a pool entry with a contained one

        def host_factory(cfg2: dict) -> SandboxProcess:
            if removed():  # a start queued behind another one launches much later
                raise StartRefused(_REMOVED_MSG)
            # The current record, not the caller's snapshot: a consent stored since the probe must be the one checked.
            return host_start(_find(cfg2.get("connection_id", "")) or conn)

        factory = host_factory
    else:
        def factory(_cfg: dict) -> SandboxProcess:
            if removed():
                raise StartRefused(_REMOVED_MSG)
            try:
                return spawn(_find(conn.get("id", "")) or conn if conn.get("id") else conn)
            except StartRefused as exc:
                # A failure the sandbox caused (not the server's own) is kept as evidence so the row offers the host
                # instead of repeating a start that cannot work. The refusal is still raised, unchanged.
                if conn.get("id") and not probed:
                    record_needs_host(conn["id"], str(exc))
                raise

    if probed:
        # A probe's server is not the user's; it answers one tool count and ends. It never joins the pool, so no tool
        # call and no later start can reuse it, and the pooled key cannot be poisoned by a two-minute-old snapshot.
        return StdioMCPClient(cfg, process_factory=factory)
    if not pooled:
        return StdioMCPClient(cfg, process_factory=factory)
    client = None if removed() else acquire_pooled(cfg, process_factory=factory)
    if removed():
        if client is not None:
            release_from_pool(cfg, client)
        raise StartRefused(_REMOVED_MSG)
    return client


def stop(conn: dict) -> None:
    release_from_pool(service_cfg(conn))


def remove(conn: dict) -> None:
    """The connection was deleted: end its process and delete everything the sandbox kept for it. Its consent
    record is deleted with the record itself (the caller removes the connection), so a re-added id never inherits
    an old approval."""
    stop(conn)
    connection_id = conn.get("id", "")
    if not connection_id:
        return
    remove_container(connection_id)
    shutil.rmtree(server_home(connection_id), ignore_errors=True)
    with _prepare_locks_guard:
        _prepare_locks.pop(connection_id, None)
    with _start_locks_guard:
        _start_locks.pop(connection_id, None)


_HOME_NAME = re.compile(r"^[0-9a-f]{20}$")


def sweep_orphans(live_ids: Iterable[str]) -> dict:
    """At backend start: end the servers a dead backend left running, revoke sandbox grants a crash left behind and
    delete the folders of connections that no longer exist.

    A corrupt config reads as an empty connection list, so `live_ids` would be empty and every server folder would be
    deleted. When the config is present but unparseable this returns without deleting anything: the folders stay until
    a later start can read the config and tell which connections are really gone."""
    from config import config_is_readable
    from mcp import consent

    host = consent.host_records().sweep(set())  # nothing this backend started is running yet
    if not config_is_readable():
        # Folders cannot be judged without a readable config. Still end servers and revoke grants a dead backend left
        # (an empty live set only ends servers no connection owns, which is safe); leave the folders for a later start.
        _log.warning("mcp sweep: config.json is unreadable, keeping every server folder")
        return {"containers": sweep_containers([]), "grants": sweep_stale_grants(), "host": host, "folders": 0,
                "skipped": True}
    live = {i for i in live_ids if i}
    containers = sweep_containers(sorted(live))
    grants = sweep_stale_grants()
    keep = {server_home(i).name for i in live}
    folders = 0
    root = mcp_root()
    if root.is_dir():
        for entry in root.iterdir():
            if entry.is_dir() and _HOME_NAME.match(entry.name) and entry.name not in keep:
                shutil.rmtree(entry, ignore_errors=True)
                folders += 1
    return {"containers": containers, "grants": grants, "host": host, "folders": folders}
