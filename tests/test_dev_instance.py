"""One dev.ps1 per port. Two on the same port killed each other's server until both gave up, and a uvicorn left
without its window kept serving the app.

Everything runs on a random free port, with TEMP pointed at tmp_path.
"""
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
HELPER = ROOT / "tools" / "dev_instance.ps1"
POWERSHELL = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
IDLE = "[Console]::In.ReadLine() | Out-Null"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="dev.ps1 is the Windows launcher")


@pytest.fixture
def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def env(tmp_path):
    return {**os.environ, "TEMP": str(tmp_path), "TMP": str(tmp_path)}


def _ps(command: str, env: dict) -> str:
    done = subprocess.run([*POWERSHELL, "-Command", f". '{HELPER}'; {command}"],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0 and not done.stderr, done.stderr
    return done.stdout.strip()


def _window(command: str, env: dict) -> subprocess.Popen:
    proc = subprocess.Popen([*POWERSHELL, "-Command", f". '{HELPER}'; {command}; 'ready'; {IDLE}"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    assert proc.stdout.readline().strip() == "ready"
    return proc


@pytest.fixture
def first_copy(port, env):
    proc = _window(f"$held = Enter-DevInstance -Port {port} -ProjectDir 'C:\\first copy'", env)
    yield proc
    proc.kill()
    proc.wait()


def _can_start(port: int, env: dict) -> str:
    return _ps(f"[bool](Enter-DevInstance -Port {port} -ProjectDir 'C:\\second')", env)


@windows_only
def test_a_second_copy_is_refused_and_leaves_the_running_server_alone(tmp_path, port, env, first_copy):
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "Scripts").mkdir(parents=True)
    # A real program that just fails, so a script that gets past the guard never raises a Windows error dialog.
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "hostname.exe", repo / ".venv" / "Scripts" / "python.exe")
    shutil.copy(ROOT / "dev.ps1", repo / "dev.ps1")
    if HELPER.exists():
        shutil.copy(HELPER, repo / "tools" / HELPER.name)
    server = subprocess.Popen(
        [sys.executable, "-c", "import socket, sys; s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); "
                               "s.listen(); print(1, flush=True); sys.stdin.read()", str(port)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    server.stdout.readline()

    try:
        done = subprocess.run([*POWERSHELL, "-File", str(repo / "dev.ps1"), "-Port", str(port)],
                              capture_output=True, text=True, env=env, timeout=120)
        assert server.poll() is None
    finally:
        server.kill()
        server.wait()

    assert done.returncode == 1
    for said in ("already has a dev.ps1 running", f"PID {first_copy.pid}", "Close that window", f"-Port {port + 1}"):
        assert said in done.stdout


@windows_only
def test_another_port_is_not_blocked(port, env, first_copy):
    assert _can_start(port + 1, env) == "True"


@windows_only
def test_a_killed_window_does_not_lock_the_next_one_out(port, env, first_copy):
    assert _can_start(port, env) == "False"

    first_copy.kill()
    first_copy.wait()

    assert _can_start(port, env) == "True"


@windows_only
def test_a_restart_can_stop_the_window_already_on_its_port(port, env, first_copy):
    _ps(f"Stop-DevInstance -Port {port}", env)

    assert first_copy.wait(timeout=10) is not None


@windows_only
def test_a_restart_stops_nothing_when_no_window_has_the_port(tmp_path, port, env):
    unrelated = _window("$null", env)
    (tmp_path / f"aigator-dev-{port}.json").write_text(f'{{"pid": {unrelated.pid}}}')

    try:
        _ps(f"Stop-DevInstance -Port {port}", env)
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait()


@windows_only
def test_a_leftover_server_is_named_with_the_command_that_stops_it(env):
    processes = """@(
        [pscustomobject]@{ProcessId=201; Name='python.exe'; CommandLine='python -c "from multiprocessing.spawn import spawn_main; spawn_main(parent_pid=111, pipe_handle=4)"'},
        [pscustomobject]@{ProcessId=202; Name='python.exe'; CommandLine='python -m uvicorn web.app:app --port 8555 --reload'},
        [pscustomobject]@{ProcessId=203; Name='cmd.exe';    CommandLine='cmd /c aigator-uvicorn-8555.cmd'},
        [pscustomobject]@{ProcessId=204; Name='python.exe'; CommandLine='python -m uvicorn web.app:app --port 8556'})"""

    said = _ps(f"Get-PortHolderHint -Port 8555 -OwnerPids 111 -Processes {processes}", env)

    assert "Stop-Process -Id 201,202 -Force" in said
    assert "203" not in said and "204" not in said


@windows_only
def test_a_port_nothing_can_be_matched_to_suggests_another_port(env):
    said = _ps("Get-PortHolderHint -Port 8555 -OwnerPids 111 -Processes @()", env)

    assert "-Port 8556" in said and "Stop-Process" not in said


def test_launch_dev_stops_the_old_window_before_it_clears_the_port():
    # Otherwise the old window restarts its server and the new one is refused.
    text = (ROOT / "launch-dev.ps1").read_text(encoding="utf-8")
    assert 0 < text.find("Stop-DevInstance -Port $Port") < text.find("$stalePids =")
