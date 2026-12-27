"""Run the Copilot CLI install on an explicit click: a fixed command, no shell, output captured."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping

from llm.subscriptions import process
from llm.subscriptions.copilot import install

INSTALL_COMMANDS: dict[str, tuple[str, ...]] = {
    "win32": ("winget", "install", "GitHub.Copilot"),
    "darwin": ("brew", "install", "--cask", "copilot-cli"),
}
INSTALLING = "installing"
INSTALLED = "installed"
NEEDS_RESTART = "needs_restart"
FAILED = "failed"
OUTPUT_LIMIT = 1200
_TIMEOUT_SECONDS = 900

Runner = Callable[[tuple[str, ...], Mapping[str, str]], tuple[int, str]]


class NotSupported(Exception):
    pass


class AlreadyInstalling(Exception):
    pass


def supported(platform: str) -> bool:
    command = INSTALL_COMMANDS.get(platform)
    return command is not None and shutil.which(command[0]) is not None


def run_captured(argv: tuple[str, ...], env: Mapping[str, str]) -> tuple[int, str]:
    try:
        done = subprocess.run(
            list(argv),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=False,
            text=True,
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, str(error)
    return done.returncode, done.stdout


class InstallAttempts:
    def __init__(self, runner: Runner = run_captured, find: Callable[[], str | None] = install.find_binary):
        self._runner = runner
        self._find = find
        self._lock = threading.Lock()
        self._attempts: dict[str, dict] = {}
        self._active: str | None = None

    def start(self, platform: str) -> str:
        argv = INSTALL_COMMANDS.get(platform)
        if argv is None:
            raise NotSupported(platform)
        with self._lock:
            if self._active is not None:
                raise AlreadyInstalling()
            attempt_id = uuid.uuid4().hex
            self._attempts[attempt_id] = {"state": INSTALLING}
            self._active = attempt_id
        threading.Thread(target=self._run, args=(attempt_id, argv), daemon=True).start()
        return attempt_id

    def poll(self, attempt_id: str) -> dict | None:
        with self._lock:
            attempt = self._attempts.get(attempt_id)
        return dict(attempt) if attempt is not None else None

    def _run(self, attempt_id: str, argv: tuple[str, ...]) -> None:
        result = {"state": FAILED, "detail": ""}
        try:
            code, output = self._runner(argv, process.child_environment(os.environ))
            # winget exits non-zero when the helper is already there, so look before reading the code.
            if self._find():
                result = {"state": INSTALLED}
            elif code == 0:
                result = {"state": NEEDS_RESTART}
            else:
                result = {"state": FAILED, "detail": output[-OUTPUT_LIMIT:].strip()}
        finally:
            with self._lock:
                self._attempts[attempt_id] = result
                self._active = None
