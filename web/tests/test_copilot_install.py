import os
import re
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

import generic_agent
from llm.subscriptions import process
from llm.subscriptions.copilot import install

COPILOT_DIR = os.path.join(os.path.dirname(__file__), '..', 'llm', 'subscriptions', 'copilot')
PLATFORMS = ("win32", "darwin", "linux")
FAKE_SECRET = "aigator-fake-api-key"  # pragma: allowlist secret


def test_finds_the_copilot_binary_on_path():
    found = install.find_binary(which=lambda name: r"C:\bin\copilot.exe" if name == "copilot" else None)

    assert found == r"C:\bin\copilot.exe"


def test_reports_missing_when_copilot_is_not_on_path():
    assert install.find_binary(which=lambda name: None) is None


def test_finds_a_copilot_installed_after_gator_started(monkeypatch):
    monkeypatch.setattr(generic_agent, "_windows_registry_path", lambda: "installed-later")
    monkeypatch.setattr(
        shutil, "which", lambda name, path=None: "found-copilot" if path == "installed-later" else None
    )

    assert install.find_binary() == "found-copilot"


def test_only_looks_for_the_copilot_binary():
    asked = []

    install.find_binary(which=lambda name: asked.append(name))

    assert asked == ["copilot"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_each_platform_has_plain_english_steps_with_a_command(platform):
    steps = install.install_steps(platform)

    assert steps
    assert all(step.text for step in steps)
    assert any(step.command for step in steps)


def test_windows_offers_winget_and_npm():
    commands = [step.command for step in install.install_steps("win32")]

    assert "winget install GitHub.Copilot" in commands
    assert "npm install -g @github/copilot" in commands


def test_macos_offers_homebrew_and_the_install_script():
    commands = [step.command for step in install.install_steps("darwin")]

    assert "brew install --cask copilot-cli" in commands
    assert "curl -fsSL https://gh.io/copilot-install | bash" in commands


def test_linux_offers_the_install_script_and_npm():
    commands = [step.command for step in install.install_steps("linux")]

    assert "curl -fsSL https://gh.io/copilot-install | bash" in commands
    assert "npm install -g @github/copilot" in commands


@pytest.mark.parametrize("platform, other_os_command", [
    ("win32", "brew"),
    ("win32", "curl"),
    ("darwin", "winget"),
    ("linux", "winget"),
    ("linux", "brew"),
])
def test_steps_show_only_the_current_os_installer(platform, other_os_command):
    commands = [step.command or "" for step in install.install_steps(platform)]

    assert not any(command.startswith(other_os_command) for command in commands)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_install_steps_never_mention_a_token_or_the_gh_tool(platform):
    for step in install.install_steps(platform):
        words = f"{step.text} {step.command or ''}".lower()
        assert "token" not in words
        assert "gh auth" not in words


def test_child_environment_drops_every_copilot_and_gh_token():
    parent = {
        "PATH": "/usr/bin",
        "COPILOT_GITHUB_TOKEN": FAKE_SECRET,
        "GH_TOKEN": FAKE_SECRET,
        "GITHUB_TOKEN": FAKE_SECRET,
        "gh_token": FAKE_SECRET,
        "OPENAI_API_KEY": FAKE_SECRET,
    }

    env = process.child_environment(parent)

    assert env == {"PATH": "/usr/bin"}


def test_copilot_package_never_reads_or_passes_a_gh_or_copilot_token():
    banned = re.compile(
        r"(?<![./\w])gh(?![./\w])|auth token|keyring|GITHUB_TOKEN|GH_TOKEN|hosts\.yml|\.config[/\\]gh",
        re.IGNORECASE,
    )
    offenders = []
    for root, _, files in os.walk(COPILOT_DIR):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            with open(path, encoding="utf-8") as handle:
                for number, line in enumerate(handle, start=1):
                    if banned.search(line):
                        offenders.append(f"{name}:{number}")

    assert offenders == []
