"""Host consent: the signed record that lets a server run outside the sandbox (spec section 7).

The record is bound to the host approval digest and signed with a key the backend only ever verifies. The Electron
main process generates the key, keeps it encrypted with the OS credential store, passes it in `AIGATOR_CONSENT_KEY`
and signs in the `mcp-host-consent` handler after the user answers a native dialog the renderer cannot draw. A record
that does not verify, or whose digest no longer matches the connection, counts as no consent.

The key lives in this module's `_KEY` for the process lifetime and is removed from `os.environ` at import, the same
way `security.py` treats `AIGATOR_SHELL_KEY`, so child processes never inherit it. The residual is stated in the
spec: code running as the same user can reach the key. This stops an agent, a page, a skill or a stray file write,
not an unsandboxed program already running as the user.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from mcp import digests
from mcp.containment import mcp_root, server_home
from mcp.stdio_client import HostProcess

_log = logging.getLogger(__name__)

_KEY: str | None = os.environ.pop("AIGATOR_CONSENT_KEY", "") or None


class ConsentRefused(RuntimeError):
    """A host start with no valid consent, carrying whether the user can be asked now."""


def have_key() -> bool:
    """False when no consent key was supplied (attach mode, tray watchdog, /api/server/restart): nothing verifies."""
    return bool(_KEY)


_SIGNING_DOMAIN = b"aigator-mcp-host-consent-v1"
_NUL = b"\x00"


def _signature(connection_id: str, digest: str) -> str:
    """HMAC-SHA256(consent_key, domain 0x00 connection_id 0x00 host_approval_digest), spec section 7. The separators
    are NUL so no connection id can be read as part of a digest or the other way round."""
    message = _NUL.join([_SIGNING_DOMAIN, connection_id.encode("utf-8"), digest.encode("utf-8")])
    return "sha256:" + hmac.new(_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify(connection_id: str, digest: str, signature: str) -> bool:
    """True only for a signature this key made over this connection id and this digest."""
    if not _KEY or not signature or not digest or not connection_id:
        return False
    try:
        expected = _signature(connection_id, digest)
    except (UnicodeError, ValueError):
        return False
    return hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8"))


# ── Resolving the binary once ───────────────────────────────────────────────────────────────────────

def resolve_binary(command: str) -> Path:
    """The absolute path of the program, resolved once. The same path is hashed and then handed to Popen."""
    from proc_utils import ensure_bundled_node_on_path

    ensure_bundled_node_on_path()
    found = shutil.which(command)
    if not found:
        raise ConsentRefused(
            f"The command '{command}' for this MCP server wasn't found on PATH. Install it and restart AI Gator.")
    return Path(found)


# ── The record and the digest it binds ──────────────────────────────────────────────────────────────

def record(conn: dict) -> dict | None:
    return (conn.get("sandbox") or {}).get("host_consent")


def host_approval(conn: dict, binary_path: Path) -> str:
    """The digest a consent record is bound to: the approval digest plus the resolved binary's path and hash."""
    from marketplace import mcp_service

    approval = mcp_service.current_approval_digest(conn)
    if not approval:
        raise ConsentRefused("This server has no valid approval to bind a host consent to.")
    return digests.host_approval_digest(approval, binary_path, digests.binary_sha256(binary_path))


def consent_is_current(conn: dict, binary_path: Path) -> bool:
    """The stored record verifies and is bound to this connection as it is now."""
    stored = record(conn)
    if not isinstance(stored, dict) or not stored.get("signature") or not stored.get("digest"):
        return False
    try:
        current = host_approval(conn, binary_path)
    except (ConsentRefused, OSError, digests.UndigestableFolder):
        return False
    return stored["digest"] == current and verify(conn.get("id", ""), current, stored["signature"])


def needs_consent(conn: dict) -> str:
    """Why this connection cannot start contained, or "" when it can. The host path is for these only.

    `effective`, not `classify`: a server the sandbox was tried on and could not run (a stored runtime finding) is a
    host server now, exactly like a browser launcher or a listener. Judging by the kind alone would refuse the host
    start for a server the sandbox provably cannot run, leaving it with no way to start at all."""
    from mcp.containment import effective
    from marketplace import mcp_service

    if mcp_service.policy_error(conn):
        return ""  # a policy block is not something consent can lift
    # The stored folder is part of what a runtime finding is bound to, so the same resolved name every start uses
    # has to be passed here too; otherwise a script server's finding would look stale to this check alone.
    contained = effective(conn, mcp_service.server_dir_name(conn))
    return "" if contained.contained else (contained.reason or "It cannot run inside the sandbox.")


# ── Starting on the host ────────────────────────────────────────────────────────────────────────────

def administrator_override_error(conn: dict, binary: Path) -> str:
    """When the policy sets host_mcp_user_consent=false, a host start also needs a matching administrator exception.
    Returns "" when the start may proceed, or the reason it may not. The exception binds the launch digest, the
    `server/` and `deps/` content digest, and the resolved binary's path and SHA-256 (spec section 7)."""
    from sandbox.policy import load_policy

    policy = load_policy()
    if policy.host_mcp_user_consent:
        return ""
    if not host_mcp_exceptions_available(policy):
        return ("Administrator exceptions are unavailable: the policy folder is not locked. "
                "This server cannot run on this computer.")
    from marketplace import mcp_service

    current = mcp_service.current_digests(conn)
    launch = current.launch if current else None
    folder = mcp_service.server_dir_for(conn)
    content = None
    if folder is not None:
        try:
            content = digests.content_digest(folder, mcp_service.preparation.deps_dir(conn["id"]) if conn.get("launch_deps") else None)
        except digests.UndigestableFolder:
            content = None
    try:
        binary_hash = digests.binary_sha256(binary)
    except OSError:
        binary_hash = None
    for entry in policy.host_mcp_exceptions:
        if entry.get("launch") != launch:
            continue
        if folder is not None and entry.get("content") != content:
            continue
        b = entry.get("binary") or {}
        if b.get("path") != str(binary) or b.get("sha256") != binary_hash:
            continue
        return ""
    return ("This server needs an administrator's approval to run on this computer. Give your administrator these "
            f"values: launch {launch}, content {content or 'none'}, binary {binary} {binary_hash}.")


def host_mcp_exceptions_available(policy) -> bool:
    """Windows: the policy file and its folder must be owned by SYSTEM/Administrators/TrustedInstaller and grant no
    write right to anyone else, with no reparse point. POSIX uses the existing root-owned check. When the check fails,
    the exceptions are withheld (treated as empty); host_mcp_user_consent:false is still honoured, because refusing
    more is always safe."""
    if os.name != "nt":
        return True  # load_policy already applies the root-owned, non-world-writable check to the POSIX file
    return _windows_policy_locked()


def _windows_policy_locked() -> bool:
    """Best-effort read of the policy folder and file DACL/owner. Unavailable security APIs fail closed."""
    try:
        import ctypes
        from ctypes import wintypes
        from sandbox.policy import policy_path

        path = policy_path()
        parent = path.parent
        for target in (parent, path):
            if not _windows_entry_locked(ctypes, wintypes, str(target)):
                return False
        return True
    except Exception:  # a missing folder, a reparse point, or an unreadable descriptor is not locked
        return False


def _windows_entry_locked(ctypes, wintypes, target: str) -> bool:
    SE_FILE_OBJECT = 1
    OWNER_SECURITY_INFORMATION = 0x00000001
    DACL_SECURITY_INFORMATION = 0x00000004
    FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    TRUSTED = {"S-1-5-18", "S-1-5-32-544", "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"}
    attrs = ctypes.windll.kernel32.GetFileAttributesW(target)
    if attrs == 0xFFFFFFFF or (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    rc = ctypes.windll.advapi32.GetNamedSecurityInfoW(
        target, SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if rc != 0:
        return False
    try:
        if _sid_string(ctypes, owner) not in TRUSTED:
            return False
        return _dacl_grants_no_write(ctypes, wintypes, dacl)
    finally:
        if sd:
            ctypes.windll.kernel32.LocalFree(sd)


def _sid_string(ctypes, sid_ptr) -> str:
    if not sid_ptr:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    if not ctypes.windll.advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(buf)):
        return ""
    return buf.value


_WRITE_MASK = 0x00000002 | 0x00000004 | 0x00000010 | 0x00010000 | 0x00040000 | 0x00080000 | 0x40000000 | 0x10000000


def _dacl_grants_no_write(ctypes, wintypes, dacl) -> bool:
    if not dacl:
        return False  # a null DACL grants everyone everything
    class ACL(ctypes.Structure):
        _fields_ = [("AclRevision", ctypes.c_ubyte), ("Sbz1", ctypes.c_ubyte),
                    ("AclSize", ctypes.c_ushort), ("AceCount", ctypes.c_ushort), ("Sbz2", ctypes.c_ushort)]
    class ACE_HEADER(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", ctypes.c_ushort)]
    class ACCESS_ALLOWED_ACE(ctypes.Structure):
        _fields_ = [("Header", ACE_HEADER), ("Mask", ctypes.c_ulong), ("SidStart", ctypes.c_ulong)]
    acl = ctypes.cast(dacl, ctypes.POINTER(ACL)).contents
    addr = ctypes.cast(dacl, ctypes.c_void_p).value
    offset = ctypes.sizeof(ACL)
    for _ in range(acl.AceCount):
        ace = ctypes.cast(addr + offset, ctypes.POINTER(ACCESS_ALLOWED_ACE)).contents
        if ace.Header.AceType in (0, 1) and (ace.Mask & _WRITE_MASK):  # ACCESS_ALLOWED / ACCESS_DENIED
            return False
        offset += ace.Header.AceSize
    return True


_HOST_NETWORK_ENV = frozenset({
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
})


def _windows_start_time(pid: int) -> str | None:
    import psutil

    try:
        return str(psutil.Process(pid).create_time())
    except psutil.Error:
        return None


def _windows_kill_tree(pid: int, _sig: int) -> None:
    import psutil

    try:
        root = psutil.Process(pid)
        victims = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        raise ProcessLookupError(pid)
    for victim in victims:
        try:
            victim.kill()
        except psutil.Error:
            pass


_host_records = None


def host_records():
    """`~/.gator/mcp/host-procs.json`: the servers this or an earlier backend started outside the sandbox, so a leftover
    can be ended at the next backend start or before the same server starts again."""
    global _host_records
    if _host_records is None:
        from sandbox.spawned import ProcessRecords

        path = mcp_root() / "host-procs.json"
        if sys.platform == "win32":
            _host_records = ProcessRecords(path, start_time=_windows_start_time, killpg=_windows_kill_tree)
        else:
            _host_records = ProcessRecords(path)
    return _host_records


def spawn_host(conn: dict, binary: Path, argv: list[str] | None = None) -> HostProcess:
    """Start a server outside the sandbox with the minimal environment and the same process limits as a contained
    start. Only called by the service, only after a verifying consent record was found under the start lock."""
    import google_accounts
    from proc_utils import no_window_kwargs
    from sandbox import build_env

    state = server_home(conn["id"]) / "state"
    state.mkdir(parents=True, exist_ok=True)
    env = build_env(os.environ, state, None)  # the allow-list only: no host variables, no AI Gator keys
    env.pop("NODE_OPTIONS", None)  # the sandbox's node shim is installed only inside a sandbox run; --require of it kills Node
    for name, value in os.environ.items():  # the machine's TLS trust and proxy: without them a package download never completes
        if name.upper() in _HOST_NETWORK_ENV:
            env[name] = value
    env["UV_NATIVE_TLS"] = "1"  # same as preparation: behind TLS inspection the issuing root is only in the OS store
    env["UV_SYSTEM_CERTS"] = "true"
    env.update(google_accounts.host_start_env(conn.get("args", []), state))
    declared = conn.get("env") or {}
    for name, value in declared.items():
        if not str(name).upper().startswith("AIGATOR_"):
            env[name] = str(value)
    extra: dict = {"start_new_session": True} if sys.platform != "win32" else no_window_kwargs()
    records = host_records()
    if records.reclaim(conn["id"]):
        _log.info("mcp: ended a leftover host process of connection %s", conn.get("id", ""))
    proc = subprocess.Popen(
        argv or [str(binary), *[str(a) for a in conn.get("args", [])]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        bufsize=0,
        **({"cwd": conn["cwd"]} if conn.get("cwd") else {}),
        **extra,
    )
    records.record(conn["id"], proc.pid)
    _log.info("mcp: host start of connection %s", conn.get("id", ""))
    return HostProcess(proc, on_release=lambda: records.forget(conn["id"]))
