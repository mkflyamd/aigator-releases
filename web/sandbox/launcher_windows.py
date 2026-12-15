"""Windows AppContainer launcher: ctypes only, no admin, no new dependency.

Ported from the 2026-10-05 spike (.superpowers/spike-appcontainer/ac.py).

Grant model (plan Task 4): one per-user AppContainer profile (PROFILE_NAME) is
reused. Runtime directories get a persistent inheritable read+execute ACE for
its SID, granted once and recorded in the ledger (re-granting ~30k files costs
~8.5 s each way). The run folder and user-approved extras are granted for one
run and revoked in `finally`; runs are serialized so one run's grants are
never visible to another. Every per-run grant is written to the ledger before
icacls runs; sweep_stale_grants() (server startup) revokes leftovers of a
crashed run. icacls works without admin because the user owns these paths
(per-user install). System32 is covered by ALL APPLICATION PACKAGES.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Mapping

from .paths import APP_FOLDER_REFUSAL, protects_app
from .spawned import SandboxProcess, SpawnRequest
from . import (
    MAX_RUN_SECONDS,
    RawArg,
    SandboxCancelled,
    SandboxPathNotGrantable,
    SandboxRequest,
    SandboxResult,
    SandboxRunError,
    SandboxUnavailable,
    install_node_shim,
)

_log = logging.getLogger(__name__)

PROFILE_NAME = "AIGator.CodeRunner"
MCP_PROFILE_PREFIX = "AIGator.Mcp."  # one AppContainer profile per MCP server, so two servers share no ACE
SHELL_PROFILE_SUFFIX = ".Shell"  # run_shell's profile, so a persistent grant on the scratch folder is not shared with run_python
INTERNET_CLIENT_SID = "S-1-15-3-1"

PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
EXTENDED_STARTUPINFO_PRESENT = 0x80000
CREATE_UNICODE_ENVIRONMENT = 0x400
CREATE_SUSPENDED = 0x4
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x100
HANDLE_FLAG_INHERIT = 0x1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
SE_GROUP_ENABLED = 0x4
GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x3
OPEN_EXISTING = 3
HRESULT_ALREADY_EXISTS = ctypes.c_long(0x800700B7).value

_RUN_LOCK = threading.Lock()
_LEDGER_LOCK = threading.Lock()
_RUN_LOCK_WAIT = float(MAX_RUN_SECONDS + 120)
_LEDGER_LOCK_WAIT = 120.0

# icacls applies a grant or revoke to every file under a folder, so on a huge folder it can run for an hour.
# Every call is bounded; what a bounded call could not finish is recorded and finished in the background.
ICACLS_TIMED_OUT = -9
QUERY_SECONDS = 30.0      # reading one folder's DACL
GRANT_SECONDS = 120.0     # one per-run grant or revoke inside a turn
REINHERIT_SECONDS = 300.0
REPAIR_SECONDS = 3600.0   # one revoke in the background repair, which no turn waits for
_STOP_POLL_MS = 100
SETUP_SECONDS = 180.0     # all grants of one launch
TEARDOWN_SECONDS = 180.0  # all revokes of one launch
SWEEP_SECONDS = 120.0     # all stale-entry revokes before a launch or at startup

_REPAIRING: set[tuple[str, str]] = set()  # (sid, path) entries the repair thread is working on
_REPAIR_GUARD = threading.Lock()
_REPAIR_THREAD: threading.Thread | None = None
_API: SimpleNamespace | None = None
_LEDGER_VERSION = 2


def ledger_path() -> Path:
    return Path.home() / ".gator" / "sandbox" / "grants.json"


@contextmanager
def _file_lock(name: str, wait: float):
    """Exclusive OS lock shared by every AI Gator process of this user (the OS drops it if the holder dies)."""
    try:
        import msvcrt
    except ImportError:
        yield
        return
    path = ledger_path().parent / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise SandboxUnavailable(
                        "Another AI Gator window is using the sandbox and did not finish in time. Try again."
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


@contextmanager
def _run_lock():
    """One sandbox launch or sweep at a time across all processes: a sweep must not revoke a live run's grants."""
    with _RUN_LOCK, _file_lock("run.lock", _RUN_LOCK_WAIT):
        yield


@contextmanager
def _ledger_txn():
    """Ledger read-modify-write that no other thread or process can interleave with."""
    with _LEDGER_LOCK, _file_lock("ledger.lock", _LEDGER_LOCK_WAIT):
        yield


# ── Pure helpers (unit-tested on every OS) ──────────────────────────────────

def ace_spec(sid: str, perm: str, is_dir: bool) -> str:
    return f"*{sid}:(OI)(CI){perm}" if is_dir else f"*{sid}:{perm}"


def acl_grants(req: SandboxRequest) -> tuple[list[tuple[Path, str]], list[tuple[Path, str]]]:
    """(persistent runtime grants, per-run grants)."""
    runtime = [(Path(p), "RX") for p in req.runtime_paths]
    per_run = (
        [(Path(p), "RX") for p in req.read_paths]
        + [(Path(p), "M") for p in req.write_paths]
        + [(Path(req.cwd), "M")]
    )
    return runtime, per_run


def _env_block(env: dict[str, str]) -> str:
    """CreateProcessW environment block: KEY=VALUE NUL, sorted case-insensitively, double-NUL terminated."""
    body = "".join(f"{k}={v}\0" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper()))
    return (body or "\0") + "\0"


def _cmdline(argv: list[str]) -> str:
    return " ".join(str(a) if isinstance(a, RawArg) else subprocess.list2cmdline([a]) for a in argv)


def _icacls_exe() -> str:
    root = os.environ.get("SystemRoot")
    return os.path.join(root, "System32", "icacls.exe") if root else "icacls"


def _check_icacls_path(path: str) -> None:
    """icacls expands * and ? in its path argument; refuse them (the extended-length prefix is not a wildcard)."""
    bare = path[4:] if path.startswith("\\\\?\\") else path
    if "*" in bare or "?" in bare:
        raise ValueError(f"wildcard characters are not allowed in a sandbox path: {path!r}")


def _covered_by(path: Path, dirs: list[str]) -> bool:
    """True when path is one of dirs or inside one (already persistently readable)."""
    target = os.path.normcase(os.path.abspath(str(path)))
    for d in dirs:
        base = os.path.normcase(os.path.abspath(d)).rstrip("\\/")
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def _is_link(path: Path) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return path.is_symlink() or bool(isjunction and isjunction(str(path)))


def _remove_entry(path: Path) -> None:
    """Delete one file or link without following it (read-only files are made writable first)."""
    try:
        os.unlink(path)
    except PermissionError:
        if not _is_link(path):  # never chmod through a link
            try:
                os.chmod(path, stat.S_IWRITE)
                os.unlink(path)
                return
            except OSError:
                pass
        os.rmdir(path)  # a directory link (junction) is removed itself, never its target
    except OSError:
        os.rmdir(path)


def _empty_dir(directory: Path) -> int:
    removed = 0
    try:
        children = list(directory.iterdir())
    except OSError:
        return 0
    for child in children:
        try:
            if _is_link(child) or not child.is_dir():
                _remove_entry(child)
            else:
                removed += _empty_dir(child)
                child.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


def clear_container_storage(folder: Path) -> int:
    """Empty the AppContainer storage folder (Packages/<profile>/AC under LOCALAPPDATA), keeping the folder itself.

    Without this the shared profile's storage is a channel between runs (run A copies
    approved data there, run B with network approved sends it out). Best effort: links
    are removed, never followed; errors are ignored. Residual: the profile's registry
    storage key is not cleared. Returns the number of entries removed.
    """
    return _empty_dir(Path(folder))


# ── Win32 API (loaded lazily so this module imports on every OS) ────────────

def _api() -> SimpleNamespace:
    global _API
    if _API is not None:
        return _API
    import ctypes.wintypes as wt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    HANDLE, PVOID = wt.HANDLE, ctypes.c_void_p

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", PVOID), ("Attributes", wt.DWORD)]

    class SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [("AppContainerSid", PVOID), ("Capabilities", PVOID),
                    ("CapabilityCount", wt.DWORD), ("Reserved", wt.DWORD)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                    ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                    ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                    ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
                    ("lpReserved2", PVOID), ("hStdInput", HANDLE), ("hStdOutput", HANDLE), ("hStdError", HANDLE)]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", PVOID)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [("hProcess", HANDLE), ("hThread", HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", PVOID), ("bInheritHandle", wt.BOOL)]

    class BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

    class EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [("Basic", BASIC_LIMIT), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32.CreateProcessW.argtypes = [wt.LPCWSTR, wt.LPWSTR, PVOID, PVOID, wt.BOOL, wt.DWORD, PVOID, wt.LPCWSTR, PVOID, PVOID]
    k32.CreateProcessW.restype = wt.BOOL
    k32.CreatePipe.argtypes = [ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), PVOID, wt.DWORD]
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, PVOID, wt.DWORD, wt.DWORD, HANDLE]
    k32.CreateFileW.restype = HANDLE
    k32.ReadFile.argtypes = [HANDLE, PVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), PVOID]
    k32.CloseHandle.argtypes = [HANDLE]
    k32.WaitForSingleObject.argtypes = [HANDLE, wt.DWORD]
    k32.WaitForSingleObject.restype = wt.DWORD
    k32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.ResumeThread.argtypes = [HANDLE]
    k32.ResumeThread.restype = wt.DWORD
    k32.TerminateProcess.argtypes = [HANDLE, wt.UINT]
    k32.SetHandleInformation.argtypes = [HANDLE, wt.DWORD, wt.DWORD]
    k32.CreateJobObjectW.argtypes = [PVOID, wt.LPCWSTR]
    k32.CreateJobObjectW.restype = HANDLE
    k32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, PVOID, wt.DWORD]
    k32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    k32.TerminateJobObject.argtypes = [HANDLE, wt.UINT]
    k32.InitializeProcThreadAttributeList.argtypes = [PVOID, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k32.UpdateProcThreadAttribute.argtypes = [PVOID, wt.DWORD, ctypes.c_size_t, PVOID, ctypes.c_size_t, PVOID, PVOID]
    k32.DeleteProcThreadAttributeList.argtypes = [PVOID]
    k32.LocalFree.argtypes = [PVOID]
    userenv.CreateAppContainerProfile.argtypes = [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, PVOID, wt.DWORD, ctypes.POINTER(PVOID)]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [wt.LPCWSTR, ctypes.POINTER(PVOID)]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [wt.LPCWSTR]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long
    userenv.GetAppContainerFolderPath.argtypes = [wt.LPCWSTR, ctypes.POINTER(PVOID)]
    userenv.GetAppContainerFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [PVOID]
    ole32.CoTaskMemFree.restype = None
    adv.ConvertSidToStringSidW.argtypes = [PVOID, ctypes.POINTER(wt.LPWSTR)]
    adv.ConvertStringSidToSidW.argtypes = [wt.LPCWSTR, ctypes.POINTER(PVOID)]
    adv.FreeSid.argtypes = [PVOID]

    _API = SimpleNamespace(
        wt=wt, k32=k32, adv=adv, userenv=userenv, ole32=ole32, HANDLE=HANDLE, PVOID=PVOID,
        SID_AND_ATTRIBUTES=SID_AND_ATTRIBUTES, SECURITY_CAPABILITIES=SECURITY_CAPABILITIES,
        STARTUPINFOEXW=STARTUPINFOEXW, PROCESS_INFORMATION=PROCESS_INFORMATION,
        SECURITY_ATTRIBUTES=SECURITY_ATTRIBUTES, EXTENDED_LIMIT=EXTENDED_LIMIT,
    )
    return _API


def _sid_str(psid) -> str:
    a = _api()
    s = a.wt.LPWSTR()
    if not a.adv.ConvertSidToStringSidW(psid, ctypes.byref(s)):
        raise ctypes.WinError(ctypes.get_last_error())
    value = s.value
    a.k32.LocalFree(s)
    return value


def ensure_profile(name: str):
    """Create (or reuse) the AppContainer profile; returns (psid, sid_string). Free psid with FreeSid."""
    a = _api()
    psid = a.PVOID()
    hr = a.userenv.CreateAppContainerProfile(name, name, "AI Gator code sandbox", None, 0, ctypes.byref(psid))
    if hr == HRESULT_ALREADY_EXISTS:
        hr = a.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(psid))
    if hr != 0:
        raise OSError(f"AppContainer profile failed hr=0x{hr & 0xFFFFFFFF:08X}")
    return psid, _sid_str(psid)


def delete_profile(name: str) -> int:
    return _api().userenv.DeleteAppContainerProfile(name) & 0xFFFFFFFF


def _container_folder(sid: str) -> Path | None:
    """The AppContainer storage folder the API returns (%LOCALAPPDATA%\\Packages\\<profile>\\AC), or None."""
    a = _api()
    ptr = a.PVOID()
    try:
        hr = a.userenv.GetAppContainerFolderPath(sid, ctypes.byref(ptr))
        if hr != 0 or not ptr.value:
            _log.warning("sandbox: AppContainer folder lookup failed hr=0x%08X", hr & 0xFFFFFFFF)
            return None
        return Path(ctypes.wstring_at(ptr.value))
    except Exception as exc:
        _log.warning("sandbox: AppContainer folder lookup failed (%s)", type(exc).__name__)
        return None
    finally:
        if ptr.value:
            a.ole32.CoTaskMemFree(ptr)


def _container_dir_ok(folder: Path) -> bool:
    """Only Packages/<this profile>/AC, with neither it nor its parent a link, may be emptied."""
    return (
        folder.name.lower() == "ac"
        and (folder.parent.name.lower() in (PROFILE_NAME.lower(), (PROFILE_NAME + SHELL_PROFILE_SUFFIX).lower())
             or folder.parent.name.lower().startswith(MCP_PROFILE_PREFIX.lower()))
        and folder.parent.parent.name.lower() == "packages"
        and not _is_link(folder)
        and not _is_link(folder.parent)
    )


def prepare_known_folders(profile: str, env: Mapping[str, str]) -> None:
    """Create the folders this profile's redirected known folders and temp path resolve to, under the run folder
    (the sandbox sets `LOCALAPPDATA`, `APPDATA` and `USERPROFILE` all to it).

    An AppContainer process cannot read the user's real profile, so Windows redirects those locations under the
    values in the child environment. A redirected known-folder lookup (SHGetKnownFolderPath, or the older API
    that reads it) only succeeds when the target already exists; otherwise it fails with "path not found" and
    any library that needs its config dir at import refuses to start. The container engine also rewrites TEMP to
    `<run>\\Packages\\<profile>\\AC\\Temp`, which must exist for any process that calls GetTempPath. Creating these
    before the process starts makes such a library work without knowing it is sandboxed. Best effort: never
    raises."""
    base = env.get("USERPROFILE") or env.get("LOCALAPPDATA")
    if not base:
        return
    base = Path(base)
    try:
        (base / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
        (base / "AppData" / "Local" / "Packages" / profile / "AC").mkdir(parents=True, exist_ok=True)
        (base / "Packages" / profile / "AC" / "Temp").mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _log.warning("sandbox: could not prepare the profile's redirected folders (%s)", type(exc).__name__)


def _scrub_container(sid: str) -> None:
    """Best effort: clear the shared profile's persistent storage between runs. Never raises."""
    try:
        folder = _container_folder(sid)
        if folder is None:
            return
        if not _container_dir_ok(folder):  # never delete from an unexpected location
            _log.warning("sandbox: unexpected AppContainer folder layout or link; storage not cleared")
            return
        clear_container_storage(folder)
    except Exception as exc:
        _log.warning("sandbox: could not clear AppContainer storage (%s)", type(exc).__name__)


# ── icacls and the grant ledger ─────────────────────────────────────────────

def _icacls(path: Path, *args: str, timeout: float = QUERY_SECONDS) -> tuple[int, str]:
    """(returncode, output); ICACLS_TIMED_OUT when icacls was killed for outlasting its timeout."""
    _check_icacls_path(str(path))
    try:
        r = subprocess.run(
            [_icacls_exe(), str(path), *args], capture_output=True, text=True, errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ICACLS_TIMED_OUT, f"icacls timed out after {timeout:g}s"
    return r.returncode, (r.stdout + r.stderr).strip()


def _grant(path: Path, sid: str, perm: str, timeout: float = GRANT_SECONDS) -> tuple[int, str]:
    return _icacls(path, "/grant", ace_spec(sid, perm, Path(path).is_dir()), "/Q", timeout=timeout)


def _revoke(path: Path, sid: str, timeout: float = GRANT_SECONDS) -> tuple[int, str]:
    return _icacls(path, "/remove:g", f"*{sid}", "/Q", timeout=timeout)


# ── Reading a DACL without side effects ─────────────────────────────────────
# `icacls <path> /save <file>` writes the DACL as locale-independent SDDL, so the decision to grant
# or revoke never depends on parsing translated icacls output.

ALL_APPLICATION_PACKAGES = ("AC", "S-1-15-2-1")
_FILE_GENERIC_READ_EXECUTE = 0x1200A9
_WRITE_DAC = 0x00040000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_SDDL_RIGHTS = {"GA": 0x10000000, "GR": 0x80000000, "GX": 0x20000000, "FA": 0x1F01FF, "FR": 0x120089, "FX": 0x1200A0}


def _parse_sddl_aces(sddl: str) -> list[tuple[str, frozenset[str], int, str]]:
    """(type, flags, rights mask, trustee) for each ACE in the DACL part of an SDDL string."""
    start = sddl.find("D:")
    if start < 0:
        return []
    dacl = sddl[start + 2:]
    end = dacl.find("S:")
    if end >= 0:
        dacl = dacl[:end]
    aces = []
    for body in re.findall(r"\(([^)]*)\)", dacl):
        parts = body.split(";")
        if len(parts) < 6:
            continue
        kind, flags, rights, trustee = parts[0], parts[1], parts[2], parts[5]
        if rights.lower().startswith("0x"):
            try:
                mask = int(rights, 16)
            except ValueError:
                continue
        else:
            mask = 0
            for i in range(0, len(rights) - 1, 2):
                mask |= _SDDL_RIGHTS.get(rights[i:i + 2], 0)
        aces.append((kind, frozenset(flags[i:i + 2] for i in range(0, len(flags), 2)), mask, trustee.upper()))
    return aces


def _dacl_aces(path: Path) -> list[tuple[str, frozenset[str], int, str]] | None:
    """The DACL of path as parsed ACEs, or None when it could not be read."""
    fd, tmp = tempfile.mkstemp(suffix=".acl")
    os.close(fd)
    try:
        rc, _out = _icacls(path, "/save", tmp, "/Q")
        if rc != 0:
            return None
        raw = Path(tmp).read_bytes()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-16-le", "replace")
        lines = [line for line in text.splitlines() if line.strip()]
        return _parse_sddl_aces(lines[-1]) if len(lines) >= 2 else None
    except (OSError, ValueError):
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _ace_present(path: Path, sid: str) -> bool | None:
    """True when path carries an explicit (not inherited) allow ACE for sid; None when unknown.

    Explicit only: `icacls /remove:g` cannot remove an inherited ACE, so one is never ours to revoke."""
    aces = _dacl_aces(path)
    if aces is None:
        return None
    return any(kind == "A" and "ID" not in flags and trustee == sid.upper() for kind, flags, _m, trustee in aces)


def _grants_read_execute(mask: int) -> bool:
    if mask & _FILE_GENERIC_READ_EXECUTE == _FILE_GENERIC_READ_EXECUTE:
        return True
    return bool(mask & _SDDL_RIGHTS["GA"]) or (
        bool(mask & (_SDDL_RIGHTS["GR"] | _SDDL_RIGHTS["FR"])) and bool(mask & (_SDDL_RIGHTS["GX"] | _SDDL_RIGHTS["FX"]))
    )


def _container_can_read(path: Path, sid: str | None = None) -> bool:
    """True when an AppContainer can already read (and run) path without any grant.

    Program Files, Windows and similar folders carry an ALL APPLICATION PACKAGES read ACE. A deny ACE for
    the same trustees, or any doubt reading the DACL, answers False so the caller keeps the grant path."""
    aces = _dacl_aces(path)
    if not aces:
        return False
    trustees = {t.upper() for t in ALL_APPLICATION_PACKAGES} | ({sid.upper()} if sid else set())
    mine = [(kind, flags, mask) for kind, flags, mask, trustee in aces if trustee in trustees]
    if any(kind == "D" for kind, _f, _m in mine):
        return False
    allows = [(flags, mask) for kind, flags, mask in mine if kind == "A" and _grants_read_execute(mask)]
    self_ok = any("IO" not in flags for flags, _m in allows)
    if not Path(path).is_dir():
        return self_ok
    kids_ok = any("OI" in flags and "CI" in flags for flags, _m in allows)
    return self_ok and kids_ok


def _can_change_acl(path: Path) -> bool:
    """True when the current user may rewrite path's DACL (opens it for WRITE_DAC; changes nothing)."""
    k32 = _api().k32
    handle = k32.CreateFileW(str(path), _WRITE_DAC, 7, None, OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        return False
    k32.CloseHandle(handle)
    return True


def ungrantable_paths(read_paths: list[Path], write_paths: list[Path]) -> list[Path]:
    """Requested paths the sandbox could never be given access to, so no approval should be asked for them.

    A read path is fine when AppContainers can already read it or the user can change its ACL; a write path
    needs the user to be able to change its ACL. Paths that do not exist yet are left to the launcher."""
    bad: list[Path] = []
    for path, writable in [(Path(p), False) for p in read_paths] + [(Path(p), True) for p in write_paths]:
        try:
            if not path.exists():
                continue
            if not writable and _container_can_read(path):
                continue
            if not _can_change_acl(path):
                bad.append(path)
        except Exception as exc:  # an unreadable answer must not block a request the launcher can still judge
            _log.warning("sandbox: could not check a requested path (%s)", type(exc).__name__)
    return bad


def _ledger_load() -> dict:
    try:
        data = json.loads(ledger_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        _log.warning("sandbox grant ledger unreadable; starting a new one")
        data = {}
    if not isinstance(data, dict):
        data = {}
    runtime = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
    per_run = data.get("per_run") if isinstance(data.get("per_run"), list) else []
    scratch = data.get("scratch") if isinstance(data.get("scratch"), dict) else {}
    born = data.get("runtime_born") if isinstance(data.get("runtime_born"), dict) else {}
    packages = data.get("package_children") if isinstance(data.get("package_children"), dict) else {}
    needs_repair = data.get("needs_repair") if isinstance(data.get("needs_repair"), list) else []
    mcp = data.get("mcp") if isinstance(data.get("mcp"), dict) else {}
    if data.get("v") != _LEDGER_VERSION:
        # Grants recorded before creation times were kept cannot be told from stale ones: grant them again.
        runtime, born = {}, {}
    return {"runtime": runtime, "per_run": per_run, "scratch": scratch, "runtime_born": born,
            "package_children": packages, "needs_repair": needs_repair, "mcp": mcp}


def _ledger_save(data: dict) -> None:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({**data, "v": _LEDGER_VERSION}), encoding="utf-8")
    os.replace(tmp, path)


def _ledger_add_per_run(sid: str, path: Path) -> None:
    with _ledger_txn():
        data = _ledger_load()
        entry = [sid, str(path)]
        if entry not in data["per_run"]:
            data["per_run"].append(entry)
            _ledger_save(data)


def _ledger_remove_per_run(sid: str, path: Path) -> None:
    with _ledger_txn():
        data = _ledger_load()
        entry = [sid, str(path)]
        changed = False
        for key in ("per_run", "needs_repair"):
            if entry in data[key]:
                data[key].remove(entry)
                changed = True
        if changed:
            _ledger_save(data)


def _ledger_mark_needs_repair(sid: str, path: Path) -> None:
    """Record that a grant or revoke on path was cut short, so ACEs may remain below the root.

    Such an entry is only cleared by a revoke that completes: a root whose DACL looks clean proves nothing
    about the files under it."""
    with _ledger_txn():
        data = _ledger_load()
        entry = [sid, str(path)]
        if entry not in data["needs_repair"]:
            data["needs_repair"].append(entry)
            _ledger_save(data)


def _needs_repair(sid: str, path: Path) -> bool:
    return [sid, str(path)] in _ledger_load()["needs_repair"]


def _born(path: Path) -> int | None:
    try:
        return Path(path).stat().st_ctime_ns
    except OSError:
        return None


def _ensure_runtime_grants(sid: str, paths: list[Path]) -> None:
    """Persistent read/execute grants. A folder's creation time is recorded with its grant, so a folder
    that was deleted and recreated (a reinstalled skill) is granted again instead of trusted as done.
    """
    with _ledger_txn():
        data = _ledger_load()
        done = set(data["runtime"].get(sid, []))
        born = dict(data["runtime_born"].get(sid, {}))
        changed = False
        for path in paths:
            key = os.path.normcase(str(path))
            now = _born(path)
            if key in done and (now is None or born.get(key) == now):
                continue
            rc, out = _grant(path, sid, "RX")
            if rc == 0:
                done.add(key)
                if now is not None:
                    born[key] = now
                changed = True
            else:
                # Not owned by the user (for example C:\Program Files\nodejs): rely on
                # the default ALL APPLICATION PACKAGES access. A missing grant can only
                # reduce access, never widen it.
                _log.info("sandbox: runtime path not granted (%s); relying on existing access", path)
        if changed:
            data["runtime"][sid] = sorted(done)
            data["runtime_born"][sid] = born
            _ledger_save(data)


def _package_snapshot(directory: Path) -> dict[str, int] | None:
    """Name -> modified time of each entry directly inside directory (None when it cannot be listed)."""
    snap: dict[str, int] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == "__pycache__":
                    continue
                try:
                    snap[entry.name] = entry.stat(follow_symlinks=False).st_mtime_ns
                except OSError:
                    continue
    except OSError:
        return None
    return snap


def _reinherit(path: Path) -> tuple[int, str]:
    """Re-apply the parent's inheritable ACEs to path and everything under it, as inherited ACEs.

    A file that was moved into place (pip unpacks a wheel in a temp folder and moves it) keeps the
    temp folder's ACL, so it never receives the sandbox ACE the destination folder carries. Inherited
    ACEs are removed with the parent's, so a later revoke of the runtime grant still cleans these up."""
    return _icacls(path, "/inheritance:e", "/T", "/C", "/Q", timeout=REINHERIT_SECONDS)


def _site_package_dirs() -> list[Path]:
    import site

    dirs: list[str] = []
    try:
        dirs += site.getsitepackages()
    except AttributeError:
        pass
    if site.ENABLE_USER_SITE:
        dirs.append(site.getusersitepackages())
    return [Path(d) for d in dict.fromkeys(dirs) if os.path.isdir(d)]


def _ensure_package_inheritance(sid: str, directories, granted: list[str]) -> None:
    """Make packages installed after the runtime grant readable by the sandbox.

    The runtime grant is recorded once per folder, so a package installed later (by pip or by hand)
    would never be seen. The first look at a folder re-applies inheritance to the whole folder; after
    that, only entries that are new or changed since the last run."""
    with _ledger_txn():
        data = _ledger_load()
        stored = data["package_children"].setdefault(sid, {})
        changed = False
        for directory in directories:
            directory = Path(directory)
            key = os.path.normcase(str(directory))
            if not _covered_by(directory, granted):
                continue
            now = _package_snapshot(directory)
            if now is None:
                continue
            before = stored.get(key)
            if before is None:
                targets = [directory]
            else:
                targets = [directory / name for name, mtime in now.items() if before.get(name) != mtime]
            for target in targets:
                rc, out = _reinherit(target)
                if rc != 0:
                    _log.warning("sandbox: could not refresh access under %s (icacls rc=%s)", target, rc)
            if before != now:
                stored[key] = now
                changed = True
        if changed:
            _ledger_save(data)


def _ensure_scratch_grant(sid: str, path: Path) -> bool:
    """Persistent modify grant on the app-owned scratch folder; True when the SID has it.

    A per-run grant would rewrite every file under it (tens of seconds once node_modules is there). The key
    includes the folder's creation time so a deleted and recreated folder is granted again."""
    try:
        key = f"{os.path.normcase(str(path))}|{Path(path).stat().st_ctime_ns}"
    except OSError:
        return False
    with _ledger_txn():
        data = _ledger_load()
        if key in data["scratch"].get(sid, []):
            return True
        rc, _out = _grant(path, sid, "M")
        if rc != 0:
            return False
        data["scratch"][sid] = [key]
        _ledger_save(data)
        return True


def _revoke_ok(sid: str, path: Path, timeout: float | None = None) -> bool:
    """Revoke the SID's ACE on path; True when it is gone (or the path no longer exists).

    The DACL decides, not icacls's exit code: a ledger entry whose ACE was never written (the write-ahead
    entry of a grant that failed) or is already gone counts as revoked, and a revoke that errors but leaves no
    ACE behind counts as done. Only an ACE that is still there keeps the entry.

    An entry flagged as cut short (a timed-out grant or revoke) is the exception: its root can look clean while
    files below still carry the ACE, so only a revoke that completes clears it. A revoke that times out here
    flags the entry."""
    options = {} if timeout is None else {"timeout": timeout}
    try:
        if not Path(path).exists():
            return True
        cut_short = _needs_repair(sid, path)
        if not cut_short and _ace_present(path, sid) is False:
            return True
        rc, _out = _revoke(path, sid, **options)
        if rc == 0:
            return True
        if rc == ICACLS_TIMED_OUT:
            _ledger_mark_needs_repair(sid, path)
        elif not cut_short and _ace_present(path, sid) is False:
            return True
    except Exception as exc:
        _log.warning("sandbox: revoke failed for a per-run grant (%s); entry kept for the next sweep", type(exc).__name__)
        return False
    _log.warning("sandbox: revoke failed for a per-run grant (icacls rc=%s); entry kept for the next sweep", rc)
    return False


def _sweep_locked(budget: float | None = None) -> tuple[int, int]:
    """(cleared, remaining) per-run ledger entries. The caller holds _RUN_LOCK (not reentrant).

    Stops starting revokes once the budget is spent. Entries already cut short, or being repaired in the
    background, are left alone: retrying them here would spend the turn on the same stall."""
    try:
        with _file_lock("repair.lock", 0.0):
            pass
    except SandboxUnavailable:
        # Another process's repair is mid-revoke: clearing its entries now would let this launch grant a path
        # whose revoke is still running.
        return 0, len(_ledger_load()["per_run"])
    deadline = time.monotonic() + (SWEEP_SECONDS if budget is None else budget)
    data = _ledger_load()
    cut_short = {tuple(entry) for entry in data["needs_repair"]}
    cleared = 0
    for sid, path in [tuple(entry) for entry in data["per_run"]]:
        if (sid, path) in cut_short or (sid, path) in _REPAIRING:
            continue
        if time.monotonic() >= deadline:
            break
        if _revoke_ok(sid, Path(path)):
            _ledger_remove_per_run(sid, Path(path))
            cleared += 1
    return cleared, len(_ledger_load()["per_run"])


def _repair_stale_grants() -> None:
    """Finish the revokes a turn could not: one at a time, each with a long timeout, no lock held meanwhile.

    The entries are claimed under the run lock, so no run is live. A launch that arrives meanwhile sees the
    claimed entries and is refused at once; the repair ends when each is revoked or has failed again. The
    cross-process repair lock is taken under the run lock and held to the end, so only one process repairs and
    no other process's sweep clears an entry whose revoke is still running."""
    with ExitStack() as repair:
        with _run_lock():
            try:
                repair.enter_context(_file_lock("repair.lock", 0.0))
            except SandboxUnavailable:
                return
            claimed = [(sid, path) for sid, path in (tuple(e) for e in _ledger_load()["per_run"])]
            _REPAIRING.update(claimed)
        try:
            for sid, path in claimed:
                try:
                    if _revoke_ok(sid, Path(path), timeout=REPAIR_SECONDS):
                        _ledger_remove_per_run(sid, Path(path))
                except Exception as exc:  # one stuck entry must not stop the others
                    _log.warning("sandbox: background repair of a grant failed (%s)", type(exc).__name__)
        finally:
            _REPAIRING.difference_update(claimed)


def _repair_main() -> None:
    try:
        _repair_stale_grants()
    except Exception as exc:
        _log.warning("sandbox: background grant repair stopped (%s)", type(exc).__name__)


def _start_repair() -> None:
    """Run the background repair unless one is already running."""
    global _REPAIR_THREAD
    with _REPAIR_GUARD:
        if _REPAIR_THREAD is not None and _REPAIR_THREAD.is_alive():
            return
        _REPAIR_THREAD = threading.Thread(target=_repair_main, name="sandbox-grant-repair", daemon=True)
        _REPAIR_THREAD.start()


def sweep_stale_grants() -> int:
    """Revoke per-run grants left by a crashed run. Returns the number of entries cleared.

    An entry whose revoke failed or timed out stays in the ledger and is handed to the background repair."""
    with _run_lock():
        cleared, remaining = _sweep_locked()
    if remaining:
        _start_repair()
    return cleared


def revoke_runtime_grants() -> int:
    """Remove the persistent runtime ACEs (tests and manual cleanup)."""
    with _run_lock(), _ledger_txn():
        data = _ledger_load()
        count = 0
        for sid, paths in data["runtime"].items():
            for path in paths:
                if Path(path).exists():
                    _revoke(Path(path), sid)
                    count += 1
        data["runtime"] = {}
        data["package_children"] = {}
        for sid, keys in data["scratch"].items():
            for key in keys:
                path = key.rsplit("|", 1)[0]
                if Path(path).exists():
                    _revoke(Path(path), sid)
                    count += 1
        data["scratch"] = {}
        _ledger_save(data)
        return count


# ── Process launch ──────────────────────────────────────────────────────────

def _run_error(started: bool, message: str) -> RuntimeError:
    """SandboxUnavailable while nothing has run; SandboxRunError once the process may have executed."""
    return SandboxRunError(message) if started else SandboxUnavailable(message)


def _valid(handle) -> bool:
    return handle.value not in (None, 0, INVALID_HANDLE_VALUE)


def _create_suspended(a, argv: list[str], cwd: Path, env: dict[str, str], psid, network: bool, handles3):
    """CreateProcessW in the AppContainer with exactly three inherited handles (stdin, stdout, stderr), suspended.

    Returns the PROCESS_INFORMATION. SandboxUnavailable when the process could not be created."""
    k32, HANDLE = a.k32, a.HANDLE
    cap_sid = a.PVOID()
    attr_buf = None
    attr_ready = False
    try:
        caps = None
        if network:
            if not a.adv.ConvertStringSidToSidW(INTERNET_CLIENT_SID, ctypes.byref(cap_sid)):
                raise ctypes.WinError(ctypes.get_last_error())
            caps = (a.SID_AND_ATTRIBUTES * 1)(a.SID_AND_ATTRIBUTES(cap_sid, SE_GROUP_ENABLED))
        sc = a.SECURITY_CAPABILITIES(psid, ctypes.cast(caps, a.PVOID) if caps else None, 1 if caps else 0, 0)
        hin, out_wr, err_wr = handles3
        handles = (HANDLE * 3)(hin, out_wr, err_wr)

        size = ctypes.c_size_t()
        k32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        attr_buf = ctypes.create_string_buffer(size.value)
        if not k32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        attr_ready = True
        if not k32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                             ctypes.byref(sc), ctypes.sizeof(sc), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        if not k32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                             ctypes.byref(handles), ctypes.sizeof(handles), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        si = a.STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(si)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = hin, out_wr, err_wr
        si.lpAttributeList = ctypes.cast(attr_buf, a.PVOID)
        block = _env_block(env)
        envbuf = ctypes.create_unicode_buffer(block, len(block))
        cmdline = ctypes.create_unicode_buffer(_cmdline(argv))
        pi = a.PROCESS_INFORMATION()
        flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED | CREATE_NO_WINDOW
        ok = k32.CreateProcessW(None, cmdline, None, None, True, flags, envbuf, str(cwd), ctypes.byref(si), ctypes.byref(pi))
        err = ctypes.get_last_error()
        if not ok:
            raise SandboxUnavailable(f"The sandboxed process could not start (winerror {err}: {ctypes.FormatError(err).strip()}).")
        return pi
    finally:
        if attr_ready:
            k32.DeleteProcThreadAttributeList(attr_buf)
        if cap_sid.value:
            k32.LocalFree(cap_sid)


def _kill_job_for(a, proc) -> int:
    """A job that ends every process in it when its last handle closes, with `proc` (still suspended) assigned.

    Returns the job handle value; closes the job itself on failure."""
    k32 = a.k32
    job = k32.CreateJobObjectW(None, None)
    if job in (None, 0, INVALID_HANDLE_VALUE):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ext = a.EXTENDED_LIMIT()
        ext.Basic.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(ext), ctypes.sizeof(ext)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not k32.AssignProcessToJobObject(job, proc):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        k32.CloseHandle(job)
        raise
    return job


def _run_contained(argv: list[str], cwd: Path, env: dict[str, str], psid, timeout: int, network: bool,
                   cancel=None, on_start=None) -> SandboxResult:
    a = _api()
    k32, wt, HANDLE = a.k32, a.wt, a.HANDLE
    sa = a.SECURITY_ATTRIBUTES(ctypes.sizeof(a.SECURITY_ATTRIBUTES), None, True)

    owned: list = []   # every handle this function opens; closed exactly once in `finally`
    stuck: list = []   # read ends whose pump thread did not finish: leaked on purpose, never closed under it
    pumps: list = []   # (thread, read handle)
    finished = False
    resumed = False  # True once the child may have executed code

    def own(handle):
        owned.append(handle)
        return handle

    def close(handle) -> None:
        if _valid(handle):
            k32.CloseHandle(handle)
        handle.value = None

    def pipe():
        rd, wr = own(HANDLE()), own(HANDLE())
        if not k32.CreatePipe(ctypes.byref(rd), ctypes.byref(wr), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        k32.SetHandleInformation(rd, HANDLE_FLAG_INHERIT, 0)
        return rd, wr

    proc, thread, job = own(HANDLE()), own(HANDLE()), own(HANDLE())

    def reap() -> None:
        """Close the job (KILL_ON_JOB_CLOSE ends lingering grandchildren, which closes the pipes), then join the pumps."""
        close(job)
        for t, handle in pumps:
            t.join(5)
            if t.is_alive():
                stuck.append(handle)
            else:
                close(handle)

    try:
        out_rd, out_wr = pipe()
        err_rd, err_wr = pipe()
        hin = own(HANDLE(k32.CreateFileW("NUL", GENERIC_READ, FILE_SHARE_READ_WRITE, ctypes.byref(sa),
                                         OPEN_EXISTING, 0, None)))
        if not _valid(hin):
            raise ctypes.WinError(ctypes.get_last_error())

        pi = _create_suspended(a, argv, cwd, env, psid, network, (hin, out_wr, err_wr))
        proc.value, thread.value = pi.hProcess, pi.hThread
        # The child owns its copies now; closing ours lets the pipes reach EOF when it exits.
        for handle in (out_wr, err_wr, hin):
            close(handle)

        # The process is still suspended: contain it before it runs a single instruction.
        job.value = _kill_job_for(a, proc)
        if k32.ResumeThread(thread) == WAIT_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
        resumed = True
        if on_start is not None:
            try:
                on_start(int(pi.dwProcessId))
            except Exception:
                _log.warning("sandbox: the run-start hook failed")

        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        def pump(handle, sink):
            chunk = ctypes.create_string_buffer(4096)
            n = wt.DWORD()
            while k32.ReadFile(handle, chunk, 4096, ctypes.byref(n), None) and n.value:
                sink.append(chunk.raw[: n.value])

        for handle, sink in ((out_rd, out_chunks), (err_rd, err_chunks)):
            t = threading.Thread(target=pump, args=(handle, sink), daemon=True)
            try:
                t.start()
            except RuntimeError as exc:
                raise SandboxRunError(f"The sandboxed process started but its output could not be read ({exc}).") from exc
            pumps.append((t, handle))
        deadline = time.monotonic() + timeout
        timed_out = cancelled = False
        while True:
            remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            waited = k32.WaitForSingleObject(proc, min(_STOP_POLL_MS, remaining_ms))
            if waited == WAIT_OBJECT_0:
                break
            if waited != WAIT_TIMEOUT:
                raise _run_error(resumed, f"Waiting for the sandboxed process failed (winerror {ctypes.get_last_error()}).")
            cancelled = cancel is not None and cancel.is_set()
            timed_out = not cancelled and time.monotonic() >= deadline
            if cancelled or timed_out:
                break
        if cancelled or timed_out:
            k32.TerminateJobObject(job, 1)
            k32.WaitForSingleObject(proc, 5000)
        code = wt.DWORD()
        k32.GetExitCodeProcess(proc, ctypes.byref(code))
        reap()
        finished = True
        return SandboxResult(
            returncode=-1 if (timed_out or cancelled) else int(code.value),
            stdout=b"".join(out_chunks).decode("utf-8", "replace"),
            stderr=b"".join(err_chunks).decode("utf-8", "replace"),
            timed_out=timed_out,
            cancelled=cancelled,
        )
    except OSError as exc:
        raise _run_error(resumed, f"The sandbox could not start the process ({exc}).") from exc
    finally:
        if not finished:
            if _valid(proc):
                k32.TerminateProcess(proc, 1)
            if _valid(job):
                k32.TerminateJobObject(job, 1)
            reap()
        for handle in owned:
            if not any(handle is s for s in stuck):
                close(handle)


def probe() -> str | None:
    try:
        psid, _sid = ensure_profile(PROFILE_NAME)
    except OSError as exc:
        return f"Windows could not create the AppContainer sandbox profile ({exc})."
    _api().adv.FreeSid(psid)
    return None


def _same_path(a: Path, b: str) -> bool:
    return _covered_by(a, [b]) and _covered_by(Path(b), [str(a)])


def _check_not_cancelled(req: SandboxRequest) -> None:
    if req.cancel is not None and req.cancel.is_set():
        raise SandboxCancelled()


def launch(req: SandboxRequest) -> SandboxResult:
    with _run_lock():
        _check_not_cancelled(req)
        runtime, per_run = acl_grants(req)
        shielded = [p for p, _perm in per_run if protects_app(p)]
        if shielded:
            raise SandboxPathNotGrantable(shielded, reason=APP_FOLDER_REFUSAL)
        runtime_dirs = [str(path) for path, _perm in runtime]
        for path, perm in runtime + per_run + ([(Path(req.scratch_path), "M")] if req.scratch_path else []):
            try:
                _check_icacls_path(str(path))
            except ValueError as exc:
                raise SandboxUnavailable(str(exc)) from exc
        for path, perm in per_run:
            if perm != "RX" and any(_same_path(path, d) for d in runtime_dirs):
                # Revoking the per-run ACE would also delete the persistent runtime ACE on the same directory.
                raise SandboxUnavailable(f"{path} is a runtime directory and cannot also be a writable path.")
        # A failed revoke leaves a live ACE for the shared SID that every later run would inherit.
        _cleared, remaining = _sweep_locked()
        if remaining:
            _start_repair()
            stuck = ", ".join(sorted({path for _sid, path in _ledger_load()["per_run"]}))
            raise SandboxUnavailable(
                "Access granted to an earlier sandboxed run could not be removed from "
                f"{stuck} yet, so the sandbox is paused. AI Gator keeps retrying in the background; try again "
                "in a few minutes. If it keeps failing, restart AI Gator and fix the permissions on that folder "
                "(the sandbox's access entry must be removable by your account)."
            )
        profile = PROFILE_NAME + SHELL_PROFILE_SUFFIX if req.scratch_path else PROFILE_NAME
        try:
            psid, sid = ensure_profile(profile)
        except OSError as exc:
            raise SandboxUnavailable(f"Windows could not create the AppContainer sandbox profile ({exc}).") from exc
        try:
            _ensure_runtime_grants(sid, [path for path, _perm in runtime])
            # Read access inside a persistently granted runtime directory already exists; granting and
            # then revoking it per run would remove the persistent ACE.
            granted = _ledger_load()["runtime"].get(sid, [])
            try:
                _ensure_package_inheritance(sid, _site_package_dirs(), granted)
            except Exception as exc:  # a stale package ACL must not stop a run that may not need it
                _log.warning("sandbox: could not refresh package access (%s)", type(exc).__name__)
            per_run =[(p, perm) for p, perm in per_run if not (perm == "RX" and _covered_by(p, granted))]
            if req.scratch_path is not None and _ensure_scratch_grant(sid, Path(req.scratch_path)):
                per_run = [(p, perm) for p, perm in per_run if not _covered_by(p, [str(req.scratch_path)])]
            # Decide what needs a grant before anything is written to the ledger: a folder every AppContainer
            # can already read (Program Files) needs none, and one whose ACL the user cannot change can never
            # be granted, so it is refused up front instead of leaving a ledger entry nobody can clear.
            per_run = [(p, perm) for p, perm in per_run if not (perm == "RX" and _container_can_read(p, sid))]
            blocked = [p for p, _perm in per_run if not _can_change_acl(p)]
            if blocked:
                raise SandboxPathNotGrantable(blocked)
            _scrub_container(sid)
            prepare_known_folders(profile, req.env)
            attempted: list[Path] = []
            setup_deadline = time.monotonic() + (req.setup_seconds if req.setup_seconds is not None else SETUP_SECONDS)
            result = None
            try:
                for path, perm in per_run:
                    _check_not_cancelled(req)
                    if time.monotonic() >= setup_deadline:
                        raise SandboxUnavailable(
                            "Setting up access for the command took too long, so it did not run. "
                            "Ask again with a smaller folder."
                        )
                    _ledger_add_per_run(sid, path)
                    attempted.append(path)
                    rc, out = _grant(path, sid, perm)
                    if rc == ICACLS_TIMED_OUT:
                        _ledger_mark_needs_repair(sid, path)
                        raise SandboxUnavailable(
                            f"Setting up access to {path} timed out, so the command did not run. Some permissions "
                            "on that folder may have changed. Ask again with a smaller folder."
                        )
                    if rc != 0:
                        raise SandboxUnavailable(f"The sandbox could not be given access to {path} ({out}).")
                try:
                    install_node_shim(req.env)
                except OSError as exc:
                    raise SandboxUnavailable(f"The sandbox could not prepare its Node preload ({exc}).") from exc
                _check_not_cancelled(req)
                result = _run_contained(req.argv, req.cwd, req.env, psid, req.timeout, req.network,
                                        req.cancel, req.on_start)
                return result
            finally:
                failure = sys.exc_info()[1]
                teardown_deadline = time.monotonic() + (
                    req.teardown_seconds if req.teardown_seconds is not None else TEARDOWN_SECONDS)
                for path in attempted:
                    remaining = teardown_deadline - time.monotonic()
                    if remaining <= 0:
                        break  # the rest keep their ledger entries and go to the background repair
                    # A failed revoke keeps its ledger entry so the repair retries it.
                    try:
                        if _revoke_ok(sid, path, timeout=remaining):
                            _ledger_remove_per_run(sid, path)
                    except Exception as exc:  # one failure must not skip the other revokes or the scrub
                        _log.warning("sandbox: could not update the grant ledger (%s)", type(exc).__name__)
                _scrub_container(sid)
                if _ledger_load()["per_run"]:
                    if result is not None:
                        result.teardown_failed = True
                    elif failure is not None:
                        failure.teardown_failed = True
                    _start_repair()
        finally:
            _api().adv.FreeSid(psid)


# ── Long-lived MCP servers ──────────────────────────────────────────────────
# Each server gets its own AppContainer profile and persistent grants, recorded in ledger["mcp"][container] as
# {"profile": name, "grants": [[path, perm, born]]}. The entry is written before the profile is created and
# every grant is written before icacls runs, so a crash leaves something the next sweep can undo. Nothing here
# takes _run_lock: one-shot runs go on while a server is alive. The job object ends the server with the backend.

def mcp_profile_name(container: str) -> str:
    return MCP_PROFILE_PREFIX + hashlib.sha256(container.encode("utf-8")).hexdigest()[:20]


def _mcp_wanted(req: SpawnRequest) -> dict[str, tuple[Path, str]]:
    """normcase path -> (path, perm). A path asked for both ways gets the wider (modify) grant."""
    wanted: dict[str, tuple[Path, str]] = {}
    for paths, perm in ((req.runtime_paths, "RX"), (req.read_paths, "RX"), (req.write_paths, "M"), ([req.cwd], "M")):
        for path in paths:
            key = os.path.normcase(os.path.abspath(str(path)))
            if perm == "M" or key not in wanted:
                wanted[key] = (Path(path), perm)
    return wanted


def _ensure_mcp_grants(container: str, profile: str, sid: str, wanted: dict[str, tuple[Path, str]]) -> None:
    """Make the container's ACEs equal `wanted`: add the missing, replace a changed permission, revoke the rest."""
    with _ledger_txn():
        data = _ledger_load()
        entry = data["mcp"].setdefault(container, {"profile": profile, "grants": []})
        entry["profile"] = profile
        grants = {os.path.normcase(os.path.abspath(g[0])): g for g in entry["grants"]}

        for key in [k for k in grants if k not in wanted]:
            if _revoke_ok(sid, Path(grants[key][0])):
                del grants[key]
        entry["grants"] = list(grants.values())
        _ledger_save(data)

        for key, (path, perm) in wanted.items():
            now = _born(path)
            have = grants.get(key)
            if have and have[1] == perm and have[2] is not None and (now is None or have[2] == now):
                continue
            if have and have[1] != perm:
                _revoke_ok(sid, path)
            record = [str(path), perm, None]  # write-ahead: the ACE may exist from here on
            grants[key] = record
            entry["grants"] = list(grants.values())
            _ledger_save(data)
            rc, out = _grant(path, sid, perm)
            if rc != 0:
                raise SandboxUnavailable(f"The sandbox could not be given access to {path} ({out}).")
            record[2] = now
            _ledger_save(data)


def _mcp_remove_locked(container: str, data: dict) -> bool:
    """Revoke a container's ACEs and delete its profile; True when nothing is left. Caller holds _ledger_txn."""
    entry = data["mcp"].get(container)
    if not entry:
        return True
    profile = entry.get("profile") or mcp_profile_name(container)
    if not profile.startswith(MCP_PROFILE_PREFIX):
        profile = mcp_profile_name(container)
    sid = None
    try:
        psid, sid = ensure_profile(profile)
        _api().adv.FreeSid(psid)
    except OSError as exc:
        _log.warning("sandbox: could not open a server's profile to remove it (%s)", type(exc).__name__)
    clean = sid is not None  # without the profile SID the grants cannot be revoked; keep the entry for the sweep
    if sid is not None:
        kept = [g for g in entry.get("grants", []) if not _revoke_ok(sid, Path(g[0]))]
        entry["grants"] = kept
        clean = not kept
        if clean:
            _scrub_container(sid)
            clean = delete_profile(profile) in (0, 0x80070490)  # S_OK, or ELEMENT_NOT_FOUND (already gone)
    if clean:
        del data["mcp"][container]
    return clean


def remove_container(container: str) -> None:
    """The server was removed: revoke its ACEs and delete its profile. A failure keeps the entry for the sweep."""
    with _ledger_txn():
        data = _ledger_load()
        _mcp_remove_locked(container, data)
        _ledger_save(data)


def sweep_containers(live: set[str]) -> int:
    """Remove every recorded server container whose server no longer exists. Returns the number removed."""
    with _ledger_txn():
        data = _ledger_load()
        gone = [c for c in data["mcp"] if c not in live]
        removed = sum(1 for c in gone if _mcp_remove_locked(c, data))
        if gone:
            _ledger_save(data)
        return removed


class _WindowsProcess(SandboxProcess):
    def __init__(self, a, proc, job, pid: int, stdin, stdout, stderr):
        self._a, self._proc, self._job = a, proc, job
        super().__init__(pid, stdin, stdout, stderr)

    def poll(self) -> int | None:
        k32 = self._a.k32
        if k32.WaitForSingleObject(self._proc, 0) == WAIT_TIMEOUT:
            return None
        code = self._a.wt.DWORD()
        k32.GetExitCodeProcess(self._proc, ctypes.byref(code))
        return int(code.value)

    def wait(self, timeout: float | None = None) -> int:
        ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if self._a.k32.WaitForSingleObject(self._proc, ms) == WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired("sandboxed server", timeout)
        return self.poll()

    def kill_tree(self) -> None:
        self._a.k32.TerminateJobObject(self._job, 1)
        self._a.k32.WaitForSingleObject(self._proc, 5000)

    def _release(self) -> None:
        for handle in (self._job, self._proc):
            self._a.k32.CloseHandle(handle)


def _wrap_handle(handle, flags: int, mode: str):
    """A Python binary file object that owns a Win32 pipe handle (the handle is detached from the caller's)."""
    import msvcrt

    fd = msvcrt.open_osfhandle(handle.value, flags | os.O_BINARY)
    handle.value = None
    return os.fdopen(fd, mode, buffering=0)


def _spawn_contained(a, req: SpawnRequest, psid) -> SandboxProcess:
    k32, HANDLE = a.k32, a.HANDLE
    sa = a.SECURITY_ATTRIBUTES(ctypes.sizeof(a.SECURITY_ATTRIBUTES), None, True)
    owned: list = []
    files: list = []
    handed_over = False
    proc, thread, job = HANDLE(), HANDLE(), HANDLE()
    started = False

    def own(handle):
        owned.append(handle)
        return handle

    def close(handle) -> None:
        if _valid(handle):
            k32.CloseHandle(handle)
        handle.value = None

    def pipe(child_reads: bool):
        rd, wr = own(HANDLE()), own(HANDLE())
        if not k32.CreatePipe(ctypes.byref(rd), ctypes.byref(wr), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        k32.SetHandleInformation(wr if child_reads else rd, HANDLE_FLAG_INHERIT, 0)
        return rd, wr

    try:
        in_rd, in_wr = pipe(child_reads=True)
        out_rd, out_wr = pipe(child_reads=False)
        err_rd, err_wr = pipe(child_reads=False)
        pi = _create_suspended(a, req.argv, req.cwd, req.env, psid, req.network, (in_rd, out_wr, err_wr))
        proc.value, thread.value = pi.hProcess, pi.hThread
        for handle in (in_rd, out_wr, err_wr):
            close(handle)
        job.value = _kill_job_for(a, proc)
        if k32.ResumeThread(thread) == WAIT_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
        started = True
        files = [_wrap_handle(in_wr, os.O_WRONLY, "wb"), _wrap_handle(out_rd, os.O_RDONLY, "rb"),
                 _wrap_handle(err_rd, os.O_RDONLY, "rb")]
        result = _WindowsProcess(a, proc, job, pi.dwProcessId, *files)
        handed_over = True
        return result
    except OSError as exc:
        raise _run_error(started, f"The sandbox could not start the server ({exc}).") from exc
    finally:
        if not handed_over:
            if _valid(job):
                k32.TerminateJobObject(job, 1)
            elif _valid(proc):
                k32.TerminateProcess(proc, 1)
            for f in files:
                try:
                    f.close()
                except OSError:
                    pass
            for handle in owned + [proc, thread, job]:
                close(handle)
        else:
            close(thread)
            for handle in owned:
                close(handle)


def spawn(req: SpawnRequest) -> SandboxProcess:
    wanted = _mcp_wanted(req)
    shielded = [path for path, perm in wanted.values() if perm == "M"]
    shielded += [Path(p) for p in req.read_paths]
    shielded = [p for p in shielded if protects_app(p)]
    if shielded:
        raise SandboxPathNotGrantable(shielded, reason=APP_FOLDER_REFUSAL)
    for path, _perm in wanted.values():
        try:
            _check_icacls_path(str(path))
        except ValueError as exc:
            raise SandboxUnavailable(str(exc)) from exc
    profile = mcp_profile_name(req.container)
    with _ledger_txn():  # the entry exists before the profile does, so a crash here is swept, not leaked
        data = _ledger_load()
        if req.container not in data["mcp"]:
            data["mcp"][req.container] = {"profile": profile, "grants": []}
            _ledger_save(data)
    try:
        psid, sid = ensure_profile(profile)
    except OSError as exc:
        raise SandboxUnavailable(f"Windows could not create the AppContainer sandbox profile ({exc}).") from exc
    try:
        # A folder every AppContainer can already read (Program Files) needs no grant of ours.
        needs = {k: (p, perm) for k, (p, perm) in wanted.items() if not (perm == "RX" and _container_can_read(p))}
        blocked = [p for p, _perm in needs.values() if Path(p).exists() and not _can_change_acl(p)]
        if blocked:
            raise SandboxPathNotGrantable(blocked)
        _ensure_mcp_grants(req.container, profile, sid, needs)
        _scrub_container(sid)
        prepare_known_folders(profile, req.env)
        try:
            install_node_shim(req.env)
        except OSError as exc:
            raise SandboxUnavailable(f"The sandbox could not prepare its Node preload ({exc}).") from exc
        return _spawn_contained(_api(), req, psid)
    finally:
        _api().adv.FreeSid(psid)
