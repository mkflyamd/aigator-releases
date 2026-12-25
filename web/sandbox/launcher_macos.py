"""macOS Seatbelt launcher (/usr/bin/sandbox-exec -p <profile>).

Not runnable on the Windows development machine: verified by build_profile
tests on every OS plus real sandboxed runs on the macOS CI runner.
Children inherit the sandbox. Paths are passed through realpath before the
profile is built (/var -> /private/var, /tmp -> /private/tmp).
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
from pathlib import Path, PurePath

from . import SandboxRequest, SandboxResult, SandboxRunError, SandboxUnavailable, run_process_group
from .spawned import PosixProcess, ProcessRecords, SandboxProcess, SpawnRequest, popen_group

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SYSTEM_READ_PATHS = ("/usr", "/System", "/Library", "/bin", "/private/etc")
DATA_VOLUME = "/System/Volumes/Data"
_MACH_SERVICES = ("com.apple.system.opendirectoryd.libinfo", "com.apple.system.logger", "com.apple.logd")
_NETWORK_MACH_SERVICES = ("com.apple.dnssd.service", "com.apple.trustd", "com.apple.SystemConfiguration.configd")


def _quote(path) -> str:
    text = path if isinstance(path, str) else PurePath(path).as_posix()
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    text = text.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return '"' + text + '"'


def _subpaths(paths) -> str:
    return " ".join(f"(subpath {_quote(p)})" for p in paths)


def _global_names(names) -> str:
    return " ".join(f'(global-name "{n}")' for n in names)


def build_profile(req: SandboxRequest) -> str:
    read = [*req.runtime_paths, *req.read_paths]
    write = [req.cwd, *req.write_paths]
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec)",
        "(allow signal (target same-sandbox))",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
        # Every process (even /usr/bin/true) reads the root directory entry itself at start-up and
        # aborts with SIGABRT if that is denied. A literal covers only "/", never what is below it.
        '(allow file-read-data (literal "/"))',
        f"(allow mach-lookup {_global_names(_MACH_SERVICES)})",
        f"(allow file-read* {_subpaths(SYSTEM_READ_PATHS)})",
        # /System includes the firmlinked data volume (/System/Volumes/Data/Users/...): deny it
        # (last match wins). The runtime and granted paths below are realpath'd, so they are
        # never spelled through the data volume and are unaffected.
        f"(deny file-read* (subpath {_quote(DATA_VOLUME)}))",
        *([f"(allow file-read* {_subpaths(read)})"] if read else []),
        f"(allow file-read* file-write* {_subpaths(write)})",
        '(allow file-read* file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (subpath "/dev/fd"))',
        '(allow file-read* (literal "/dev/random") (literal "/dev/urandom"))',
    ]
    if req.network:
        lines += [
            "(allow network-outbound (remote ip))",
            # (remote ip) includes loopback: keep AI Gator's own localhost API unreachable.
            '(deny network-outbound (remote ip "localhost:*"))',
            '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
            "(allow system-socket)",
            f"(allow mach-lookup {_global_names(_NETWORK_MACH_SERVICES)})",
        ]
    return "\n".join(lines) + "\n"


def _real(path) -> Path:
    return Path(os.path.realpath(path))


def probe() -> str | None:
    if not os.path.exists(SANDBOX_EXEC):
        return "macOS sandbox-exec was not found at /usr/bin/sandbox-exec."
    try:
        r = subprocess.run([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                           capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"macOS sandbox-exec could not run ({type(exc).__name__})."
    if r.returncode != 0:
        return "macOS sandbox-exec refused to start a sandbox on this machine."
    return None


def launch(req: SandboxRequest) -> SandboxResult:
    if not os.path.exists(SANDBOX_EXEC):
        raise SandboxUnavailable("macOS sandbox-exec was not found at /usr/bin/sandbox-exec.")
    real = dataclasses.replace(
        req,
        cwd=_real(req.cwd),
        runtime_paths=[_real(p) for p in req.runtime_paths],
        read_paths=[_real(p) for p in req.read_paths],
        write_paths=[_real(p) for p in req.write_paths],
    )
    argv = [SANDBOX_EXEC, "-p", build_profile(real), *req.argv]
    try:
        return run_process_group(argv, real.cwd, req.env, req.timeout, req.cancel, req.on_start)
    except (FileNotFoundError, PermissionError) as exc:
        raise SandboxUnavailable(f"macOS sandbox-exec could not be started ({type(exc).__name__}).") from exc
    except OSError as exc:
        raise SandboxRunError(f"The sandboxed process failed ({type(exc).__name__}).") from exc


def _records() -> ProcessRecords:
    return ProcessRecords(Path.home() / ".gator" / "sandbox" / "mcp-procs.json")


def spawn(req: SpawnRequest) -> SandboxProcess:
    """A long-lived server under sandbox-exec. Seatbelt has no parent-death option, so the process group is
    recorded and the next backend start ends it (sweep_containers)."""
    if not os.path.exists(SANDBOX_EXEC):
        raise SandboxUnavailable("macOS sandbox-exec was not found at /usr/bin/sandbox-exec.")
    real = dataclasses.replace(
        req,
        cwd=_real(req.cwd),
        runtime_paths=[_real(p) for p in req.runtime_paths],
        read_paths=[_real(p) for p in req.read_paths],
        write_paths=[_real(p) for p in req.write_paths],
    )
    argv = [SANDBOX_EXEC, "-p", build_profile(real), *req.argv]
    try:
        proc = popen_group(argv, real.cwd, req.env)
    except (FileNotFoundError, PermissionError) as exc:
        raise SandboxUnavailable(f"macOS sandbox-exec could not be started ({type(exc).__name__}).") from exc
    except OSError as exc:
        raise SandboxRunError(f"The sandboxed process failed ({type(exc).__name__}).") from exc
    records = _records()
    records.record(req.container, proc.pid)
    return PosixProcess(proc, on_release=lambda: records.forget(req.container))


def sweep_containers(live: set[str]) -> int:
    """At backend start: end the servers a dead backend left running. `live` (the servers that still exist)
    does not matter here, because nothing this backend started is running yet."""
    return _records().sweep(set())
