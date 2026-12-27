import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from llm.subscriptions.copilot import install, installer

FAKE_SECRET = "aigator-fake-api-key"  # pragma: allowlist secret


def _wait_for_result(attempts, attempt_id, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        attempt = attempts.poll(attempt_id)
        if attempt and attempt["state"] != installer.INSTALLING:
            return attempt
        time.sleep(0.01)
    raise AssertionError("install did not finish")


def _runner(code=0, output="", calls=None):
    def run(argv, env):
        if calls is not None:
            calls.append((argv, env))
        return code, output

    return run


def _found(path="/opt/copilot"):
    return lambda: path


def _missing():
    return None


def test_windows_runs_the_winget_command_as_a_fixed_argument_list():
    calls = []
    attempts = installer.InstallAttempts(runner=_runner(calls=calls), find=_found())

    _wait_for_result(attempts, attempts.start("win32"))

    assert calls[0][0] == ("winget", "install", "GitHub.Copilot")


def test_macos_runs_the_homebrew_command_as_a_fixed_argument_list():
    calls = []
    attempts = installer.InstallAttempts(runner=_runner(calls=calls), find=_found())

    _wait_for_result(attempts, attempts.start("darwin"))

    assert calls[0][0] == ("brew", "install", "--cask", "copilot-cli")


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_the_command_that_runs_is_one_of_the_steps_the_user_can_read(platform):
    argv = installer.INSTALL_COMMANDS[platform]

    assert " ".join(argv) in [step.command for step in install.install_steps(platform)]


def test_linux_has_no_click_install_and_refuses_to_start():
    attempts = installer.InstallAttempts(runner=_runner(), find=_missing)

    assert installer.supported("linux") is False
    with pytest.raises(installer.NotSupported):
        attempts.start("linux")


def test_run_captured_passes_a_list_and_never_uses_a_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="done", stderr=None)

    monkeypatch.setattr(installer.subprocess, "run", fake_run)

    code, output = installer.run_captured(("winget", "install", "GitHub.Copilot"), {"PATH": "/bin"})

    assert seen["argv"] == ["winget", "install", "GitHub.Copilot"]
    assert seen["kwargs"].get("shell", False) is False
    assert (code, output) == (0, "done")


def test_a_missing_installer_program_reports_a_failure_not_a_crash(monkeypatch):
    def missing(argv, **kwargs):
        raise FileNotFoundError("winget not found")

    monkeypatch.setattr(installer.subprocess, "run", missing)

    code, output = installer.run_captured(("winget", "install", "GitHub.Copilot"), {})

    assert code != 0
    assert "winget not found" in output


def test_an_install_that_runs_past_its_limit_reports_a_failure_not_a_crash(monkeypatch):
    def hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(installer.subprocess, "run", hangs)

    code, output = installer.run_captured(("winget", "install", "GitHub.Copilot"), {})

    assert code == -1
    assert "winget" in output


def test_the_install_reports_installing_until_the_command_finishes():
    release = threading.Event()

    def slow(argv, env):
        release.wait(3)
        return 0, ""

    attempts = installer.InstallAttempts(runner=slow, find=_found())
    attempt_id = attempts.start("win32")

    assert attempts.poll(attempt_id) == {"state": installer.INSTALLING}
    release.set()
    assert _wait_for_result(attempts, attempt_id) == {"state": installer.INSTALLED}


def test_a_finished_install_that_is_not_on_path_yet_asks_for_a_restart():
    attempts = installer.InstallAttempts(runner=_runner(), find=_missing)

    result = _wait_for_result(attempts, attempts.start("darwin"))

    assert result == {"state": installer.NEEDS_RESTART}


def test_a_failed_install_keeps_only_the_end_of_the_output():
    output = "x" * 5000 + "\nerror: the package could not be installed"
    attempts = installer.InstallAttempts(runner=_runner(code=1, output=output), find=_missing)

    result = _wait_for_result(attempts, attempts.start("win32"))

    assert result["state"] == installer.FAILED
    assert result["detail"].endswith("error: the package could not be installed")
    assert len(result["detail"]) <= installer.OUTPUT_LIMIT


def test_an_already_installed_answer_from_the_package_manager_counts_as_installed():
    runner = _runner(code=0x8A15002B, output="No newer package versions are available.")
    attempts = installer.InstallAttempts(runner=runner, find=_found())

    result = _wait_for_result(attempts, attempts.start("win32"))

    assert result == {"state": installer.INSTALLED}


def test_only_one_install_runs_at_a_time():
    release = threading.Event()

    def slow(argv, env):
        release.wait(3)
        return 0, ""

    attempts = installer.InstallAttempts(runner=slow, find=_found())
    first = attempts.start("win32")

    with pytest.raises(installer.AlreadyInstalling):
        attempts.start("win32")
    release.set()
    _wait_for_result(attempts, first)
    assert attempts.start("win32")


def test_the_install_environment_drops_every_github_and_copilot_token(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", FAKE_SECRET)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", FAKE_SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_SECRET)
    calls = []
    attempts = installer.InstallAttempts(runner=_runner(calls=calls), find=_found())

    _wait_for_result(attempts, attempts.start("win32"))

    env = calls[0][1]
    assert "GH_TOKEN" not in env
    assert "COPILOT_GITHUB_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert FAKE_SECRET not in env.values()


def test_install_is_offered_only_when_the_platform_installer_is_on_the_path(monkeypatch):
    asked = []
    monkeypatch.setattr(installer.shutil, "which", lambda name: asked.append(name))

    assert installer.supported("win32") is False
    assert asked == ["winget"]


def test_install_is_offered_when_homebrew_is_on_the_path(monkeypatch):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/opt/homebrew/bin/brew" if name == "brew" else None)

    assert installer.supported("darwin") is True
