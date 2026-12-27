"""Find GitHub's Copilot CLI and say how to install it, in plain English per OS."""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass

BINARY = "copilot"


@dataclass(frozen=True)
class InstallStep:
    text: str
    command: str | None = None


_NPM_NOTE = "If you already have Node.js 22 or newer, you can also use npm."

_STEPS: dict[str, tuple[InstallStep, ...]] = {
    "win32": (
        InstallStep("Open PowerShell and run this command.", "winget install GitHub.Copilot"),
        InstallStep(_NPM_NOTE, "npm install -g @github/copilot"),
    ),
    "darwin": (
        InstallStep("Open Terminal and run this command.", "brew install --cask copilot-cli"),
        InstallStep("Or run GitHub's install script.", "curl -fsSL https://gh.io/copilot-install | bash"),
    ),
    "linux": (
        InstallStep("Open a terminal and run GitHub's install script.",
                    "curl -fsSL https://gh.io/copilot-install | bash"),
        InstallStep(_NPM_NOTE, "npm install -g @github/copilot"),
    ),
}


def find_binary(which: Callable[[str], str | None] | None = None) -> str | None:
    if which is None:
        # Also reads the current Windows PATH, so an install made since Gator started is found.
        from generic_agent import _which as which
    return which(BINARY)


def install_steps(platform: str = sys.platform) -> tuple[InstallStep, ...]:
    return _STEPS.get(platform, _STEPS["linux"])
