"""Child-process helpers for vendor command-line tools."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import threading
from collections.abc import Mapping

# Only what a vendor tool needs to start, find its own login and reach the network.
# Anything not listed is dropped, so a new secret in the parent can never leak by default.
_ALLOWED = frozenset(
    name.lower()
    for name in (
        "PATH", "PATHEXT", "SystemRoot", "SystemDrive", "ComSpec", "windir",
        "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
        "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "TEMP", "TMP",
        "USERNAME", "COMPUTERNAME", "OS", "LANG", "LC_ALL", "TERM",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
    )
)


def child_environment(
    parent: Mapping[str, str], overrides: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Environment for a vendor tool: an allowlist of the parent's, names matched case-insensitively.

    The tool's own config location is never inherited: the user's own config can carry a gateway key
    that wins over a subscription login. Callers pass the directory AI Gator owns in `overrides`.
    """
    env = {name: value for name, value in parent.items() if name.lower() in _ALLOWED}
    for name, value in (overrides or {}).items():
        for existing in [n for n in env if n.lower() == name.lower()]:
            del env[existing]
        env[name] = value
    return env


def _reader(pipe, limit: int) -> asyncio.StreamReader:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=limit)

    def forward() -> None:
        # RuntimeError: the loop closed while the pipe was still open.
        with pipe, contextlib.suppress(OSError, RuntimeError):
            try:
                while data := pipe.read1(65536):
                    loop.call_soon_threadsafe(reader.feed_data, data)
            finally:
                loop.call_soon_threadsafe(reader.feed_eof)

    threading.Thread(target=forward, daemon=True).start()
    return reader


class Process:
    """A child process with async pipes that works on any event loop.

    asyncio's own subprocesses need a loop that uvicorn --reload doesn't use on Windows.
    """

    def __init__(self, argv: list[str], *, limit: int, **popen_kwargs) -> None:
        self._popen = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **popen_kwargs)
        self.pid = self._popen.pid
        self.stdout = _reader(self._popen.stdout, limit)
        self.stderr = _reader(self._popen.stderr, limit) if self._popen.stderr else None

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    def _write(self, data: bytes) -> None:
        self._popen.stdin.write(data)
        self._popen.stdin.flush()

    async def send(self, data: bytes) -> None:
        await asyncio.to_thread(self._write, data)

    def close_stdin(self) -> None:
        with contextlib.suppress(OSError):
            self._popen.stdin.close()

    async def wait(self) -> int:
        return await asyncio.to_thread(self._popen.wait)
