"""Sign in to GitHub Copilot through its CLI's device code flow, in a folder AI Gator owns."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from llm.subscriptions import process
from llm.subscriptions.copilot import install, launch

logger = logging.getLogger(__name__)

_MARKER = "gator-sign-in.json"
_TIMEOUT_SECONDS = 900.0
_PROMPT = re.compile(r"visit\s+(https://\S+)\s+and enter (?:the )?code\s+([A-Z0-9]{4}-[A-Z0-9]{4})")


def home() -> Path:
    from config import GATOR_DIR

    return GATOR_DIR / "copilot"


def environment(parent: Mapping[str, str]) -> dict[str, str]:
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    return process.child_environment(parent, {"COPILOT_HOME": str(folder)})


# Without this marker the CLI would use whatever account the GitHub CLI holds, which the user never chose.
def signed_in() -> bool:
    return (home() / _MARKER).is_file()


def login_name() -> str:
    try:
        return str(json.loads((home() / _MARKER).read_text(encoding="utf-8")).get("login") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def record() -> None:
    home().mkdir(parents=True, exist_ok=True)
    (home() / _MARKER).write_text(json.dumps({"login": _configured_login()}), encoding="utf-8")


def forget() -> None:
    (home() / _MARKER).unlink(missing_ok=True)


def _configured_login() -> str:
    """The account name from the CLI's own config; only that field is read."""
    try:
        text = (home() / "config.json").read_text(encoding="utf-8")
        config = json.loads("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//")))
        user = config.get("lastLoggedInUser") or config.get("last_logged_in_user") or {}
        return str(user.get("login") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _trusted(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == "github.com" or host.endswith(".ghe.com")


def _login_command() -> list[str]:
    binary = install.find_binary()
    if binary is None:
        raise FileNotFoundError("copilot")
    return [binary, "login", "--device-code"]


class SignInAttempts:
    """Runs `copilot login` in a background thread; the route polls it. Only one login runs at a time."""

    def __init__(self, command: Callable[[], list[str]] = _login_command,
                 on_success: Callable[[], None] | None = None) -> None:
        self._command = command
        self._on_success = on_success
        self._lock = threading.Lock()
        self._attempts: dict[str, dict] = {}

    def start(self) -> str:
        with self._lock:
            earlier = list(self._attempts)
        for attempt_id in earlier:
            self.cancel(attempt_id)
        attempt_id = uuid.uuid4().hex
        record_ = {"state": "waiting", "url": None, "code": None, "proc": None}
        with self._lock:
            self._attempts = {attempt_id: record_}
        threading.Thread(target=self._run, args=(record_,), daemon=True).start()
        return attempt_id

    def poll(self, attempt_id: str) -> dict | None:
        with self._lock:
            found = self._attempts.get(attempt_id)
            return None if found is None else {key: found[key] for key in ("state", "url", "code")}

    def cancel(self, attempt_id: str) -> bool:
        with self._lock:
            found = self._attempts.get(attempt_id)
            if found is None:
                return False
            proc = found["proc"]
            if found["state"] == "waiting":
                found["state"] = "cancelled"
        if proc is not None and proc.poll() is None:
            launch.kill_tree(proc.pid)
        return True

    def _run(self, found: dict) -> None:
        state = "failed"
        try:
            if self._log_in(found) == 0:
                with self._lock:
                    wanted = found["state"] == "waiting"
                if wanted:
                    record()
                    if self._on_success is not None:
                        self._on_success()
                    state = "signed_in"
        except Exception:
            logger.exception("GitHub Copilot sign-in failed")
        with self._lock:
            if found["state"] == "waiting":
                found["state"] = state

    def _log_in(self, found: dict) -> int:
        proc = subprocess.Popen(
            self._command(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=environment(os.environ), encoding="utf-8", errors="replace", **launch.popen_kwargs(),
        )
        with self._lock:
            found["proc"] = proc
            cancelled = found["state"] != "waiting"
        if cancelled:
            launch.kill_tree(proc.pid)
        deadline = threading.Timer(_TIMEOUT_SECONDS, launch.kill_tree, args=(proc.pid,))
        deadline.daemon = True
        deadline.start()
        try:
            # The output is only searched for the address and code, never logged.
            for line in proc.stdout:
                prompt = _PROMPT.search(line)
                if prompt and _trusted(prompt.group(1)):
                    with self._lock:
                        found["url"], found["code"] = prompt.group(1), prompt.group(2)
            return proc.wait()
        finally:
            deadline.cancel()
            proc.stdout.close()
