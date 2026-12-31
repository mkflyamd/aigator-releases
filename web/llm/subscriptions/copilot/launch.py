"""Start the Copilot CLI in ACP mode and stop its whole process tree."""

from __future__ import annotations

import os
import signal
import subprocess

from llm.subscriptions.copilot import bridge


DEFAULT_MODEL = "GitHub Copilot (default)"


def command(binary: str) -> list[str]:
    # Hides the CLI's shell, file and web tools, which would run outside Gator's approvals.
    return [binary, "--acp", f"--available-tools={bridge.SERVER_NAME}"]


def model_arguments(model: str) -> list[str]:
    return [] if model in ("", DEFAULT_MODEL) else ["--model", model]


def popen_kwargs() -> dict:
    return {"start_new_session": os.name != "nt"}


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
