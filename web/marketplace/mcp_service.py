"""The one place that prepares, starts, stops and removes stdio MCP servers, whatever their origin.

Part A: what a server is allowed (the declaration), the digests an approval is bound to, the preview the user sees,
and the stored approval. Part B (below) plans a start and spawns the process.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from mcp import digests
from mcp.containment import classify
from sandbox.paths import PathNotGrantable, normalize_grant_paths

_log = logging.getLogger(__name__)

PACKAGE_LAUNCHERS = ("npx", "uvx", "uv", "pipx")
RESERVED_ENV_PREFIX = "AIGATOR_"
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
                 needs_host_consent: bool = False):
        super().__init__(message)
        self.policy_blocked = policy_blocked
        self.needs_approval = needs_approval
        self.needs_host_consent = needs_host_consent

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
        network=is_package_launcher(conn.get("command", "")),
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


def validate_declaration(decl: Declaration) -> Declaration:
    """Refuse anything the sandbox could never be given or that would carry an AI Gator secret. Returns the declaration
    with its paths resolved."""
    for name in decl.env_names:
        if not _ENV_NAME.match(name):
            raise DeclarationError(f"{name!r} is not a valid environment variable name.")
        if name.upper().startswith(RESERVED_ENV_PREFIX):
            raise DeclarationError(f"{name} is reserved for AI Gator and cannot be passed to a server.")
    try:
        fs_read = [str(p) for p in normalize_grant_paths(list(decl.fs_read))]
        fs_write = [str(p) for p in normalize_grant_paths(list(decl.fs_write))]
        server = normalize_grant_paths([decl.server_dir]) if decl.server_dir and not _inside_gator(decl.server_dir) else []
    except PathNotGrantable as exc:
        raise DeclarationError(str(exc)) from exc
    return Declaration(tuple(fs_read), tuple(fs_write), decl.network, tuple(sorted(set(decl.env_names))),
                       str(server[0]) if server else decl.server_dir)


def _inside_gator(path: str) -> bool:
    """Installed skill and plugin folders live under ~/.gator, which can never be granted by path rules. They are
    granted as the server's own `server/` instead."""
    gator = Path.home() / ".gator"
    try:
        Path(path).resolve().relative_to(gator.resolve())
        return True
    except (ValueError, OSError):
        return False


# ── Digests ──────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ServerDigests:
    launch: str
    folder: str | None
    approval: str


def compute_digests(conn: dict, decl: Declaration) -> ServerDigests:
    """Recomputed from the connection and the files on disk every time; nothing stored is trusted."""
    folder = server_dir_for(conn)
    launch = digests.launch_digest(conn.get("command", ""), conn.get("args", []), decl.env_names,
                                   cwd=conn.get("cwd"), server_dir=folder)
    folder_hash = digests.folder_digest(folder) if folder else None
    reads = list(decl.fs_read) + ([str(folder)] if folder else [])
    approval = digests.approval_digest(launch, folder_hash, reads, decl.fs_write, decl.network, decl.env_names)
    return ServerDigests(launch, folder_hash, approval)


# ── Preview ──────────────────────────────────────────────────────────────────────────────────────────────

def _lines(conn: dict, decl: Declaration, folder: Path | None, contained, prepared: bool) -> list[str]:
    command = " ".join([str(conn.get("command", "")), *[str(a) for a in conn.get("args", [])]]).strip()
    lines = [f"Command: {command}"]
    if not contained.contained:
        return lines + ["Runs on this computer with your full user access.", f"Why it is not sandboxed: {contained.reason}"]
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
        decl = validate_declaration(decl)
    except DeclarationError as exc:
        problems.append(str(exc))
    folder = server_dir_for(conn)
    folder_dir = Path(decl.server_dir) if decl.server_dir else folder
    contained = classify({"command": conn.get("command", ""), "args": conn.get("args", [])})
    computed = None
    try:
        computed = compute_digests({**conn, "server_dir": str(folder_dir) if folder_dir else None}, decl)
    except digests.UndigestableFolder as exc:
        problems.append(f"The server's folder cannot be fingerprinted: {exc}")
    stored = (conn.get("sandbox") or {}).get("approval") or {}
    return {
        "connection_id": conn.get("id", ""),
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
    """Apply `change` to one stored connection under the manager's mutation lock. False if it no longer exists."""
    from mcp import manager
    with manager._MUTATION_LOCK:
        connections = manager._load_connections()
        target = next((c for c in connections if c.get("id") == connection_id), None)
        if target is None:
            return False
        change(target)
        manager._save_connections(connections)
        return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def approve(connection_id: str, declaration: dict | None = None) -> Result:
    """Store the user's approval of a declaration for this connection, bound to the digests computed now from the
    stored connection and the files on disk. A digest the caller supplies is never taken."""
    conn = _find(connection_id)
    if conn is None or conn.get("transport") != "stdio":
        return Result(False, error="Connection not found")
    try:
        decl = validate_declaration(Declaration.from_dict(declaration) if declaration is not None
                                    else (stored_declaration(conn) or proposed_declaration(conn)))
        computed = compute_digests({**conn, "server_dir": decl.server_dir or conn.get("server_dir")}, decl)
    except (DeclarationError, digests.UndigestableFolder) as exc:
        return Result(False, (connection_id,), str(exc))
    contained = classify({"command": conn.get("command", ""), "args": conn.get("args", [])})
    if not contained.contained:
        return Result(False, (connection_id,), "Needs your approval to run on this computer: " + (contained.reason or ""),
                      needs_host_consent=True)

    def store(target: dict) -> None:
        sandbox = dict(target.get("sandbox") or {})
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
