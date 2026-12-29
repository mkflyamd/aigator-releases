"""One dev.ps1 per port. Two on the same port killed each other's server until both gave up, and a uvicorn left
without its window kept serving the app.

Everything runs on a random free port, with TEMP pointed at tmp_path.
"""
import os
import shutil
import socket
import subprocess
import sys
import time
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
    said = []
    for line in proc.stdout:
        if line.strip() == "ready":
            proc.said = "".join(said)
            return proc
        said.append(line)
    raise AssertionError("".join(said))


@pytest.fixture
def first_copy(port, env):
    proc = _window(f"$held = Enter-DevInstance -Port {port} -ProjectDir 'C:\\first copy'", env)
    yield proc
    proc.kill()
    proc.wait()


def _copy_of_the_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / ".venv" / "Scripts").mkdir(parents=True)
    # A real program that just fails, so a script that gets past the guard never raises a Windows error dialog.
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "hostname.exe", repo / ".venv" / "Scripts" / "python.exe")
    shutil.copy(ROOT / "dev.ps1", repo / "dev.ps1")
    if HELPER.exists():
        shutil.copy(HELPER, repo / "tools" / HELPER.name)
    return repo


def _can_start(port: int, env: dict) -> str:
    return _ps(f"[bool](Enter-DevInstance -Port {port} -ProjectDir 'C:\\second')", env)


@windows_only
def test_a_second_copy_is_refused_and_leaves_the_running_server_alone(tmp_path, port, env, first_copy):
    repo = _copy_of_the_repo(tmp_path)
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


LISTENS = """import socket, sys, time
s = socket.socket()
s.bind(('127.0.0.1', int(sys.argv[-1])))
s.listen(8)
time.sleep(60)
"""


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


@windows_only
def test_a_restart_stops_the_windows_server_and_nothing_else_it_started(tmp_path, port, env):
    """A server left behind keeps the port and serves the old code; a terminal host must outlive the restart."""
    psutil = pytest.importorskip("psutil")
    (tmp_path / "server.py").write_text(LISTENS)
    (tmp_path / "host.py").write_text("import time; time.sleep(60)")

    def start(script: str, args: str) -> str:
        return (f"(Start-Process -PassThru -WindowStyle Hidden '{sys.executable}' "
                f"-ArgumentList '\"{tmp_path / script}\" {args}').Id | Set-Content '{tmp_path / script}.pid'")

    window = _window(f"$held = Enter-DevInstance -Port {port} -ProjectDir 'C:\\first'; "
                     f"{start('server.py', f'uvicorn web.app:app --port {port}')}; "
                     f"{start('host.py', f'--key {port}')}", env)
    pids = [int((tmp_path / f"{name}.pid").read_text()) for name in ("server.py", "host.py")]
    try:
        deadline = time.monotonic() + 15
        while not _listening(port) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _listening(port)

        _ps(f"Stop-DevInstance -Port {port}", env)

        assert window.wait(timeout=10) is not None
        assert not _listening(port)
        assert psutil.pid_exists(pids[1])
    finally:
        window.kill()
        for pid in pids:
            try:
                for proc in [*psutil.Process(pid).children(recursive=True), psutil.Process(pid)]:
                    proc.kill()
            except psutil.NoSuchProcess:
                pass


@windows_only
def test_a_startup_that_ends_early_frees_the_port_in_the_same_terminal(tmp_path, port, env):
    """Ctrl+C or an error during startup leaves the terminal open, and it must not keep the port."""
    script = _copy_of_the_repo(tmp_path) / "dev.ps1"
    terminal = _window("function global:Get-NetTCPConnection { throw 'interrupted' }; "
                       f"try {{ & '{script}' -Port {port} }} catch {{}}", env)
    try:
        assert _can_start(port, env) == "True"
    finally:
        terminal.kill()
        terminal.wait()


@windows_only
def test_a_window_that_fell_back_to_another_port_is_named_by_its_title(tmp_path, port, env):
    """A dead process holds the port, so dev.ps1 serves the next one: the hint and the refusal must still be right."""
    script = _copy_of_the_repo(tmp_path) / "dev.ps1"
    # 999999 is no multiple of 4, so it is never a real Windows PID.
    stubs = (
        "$global:started = $false; "
        "function global:Get-NetTCPConnection { param($LocalPort) "
        f"if ($LocalPort -eq {port} -or $global:started) {{ [pscustomobject]@{{OwningProcess = 999999}} }} }}; "
        "function global:Stop-Process { throw 'this test stops nothing' }; "
        "function global:Start-Process { $global:started = $true; "
        f"Get-DevInstanceMessage -Port {port + 1} | ForEach-Object {{ Write-Host $_ }}; "
        "Write-Host \"TITLE=$($Host.UI.RawUI.WindowTitle)\"; throw 'enough' }"
    )
    terminal = _window(f"{stubs}; try {{ & '{script}' -Port {port} }} catch {{}}", env)
    terminal.kill()
    terminal.wait()

    assert f"TITLE=AI Gator dev :{port}" in terminal.said
    assert f"window 'AI Gator dev :{port}'" in terminal.said
    assert f"Port {port} is held" in terminal.said
    assert f"Port {port + 1} is held" in terminal.said


@windows_only
def test_a_windows_server_is_the_wrapper_and_everything_python_under_it(env):
    processes = """@(
        [pscustomobject]@{ProcessId=11; ParentProcessId=10; Name='cmd.exe';    CommandLine='cmd /c aigator-uvicorn-8555.cmd'},
        [pscustomobject]@{ProcessId=12; ParentProcessId=11; Name='python.exe'; CommandLine='python -u -m uvicorn web.app:app --port 8555'},
        [pscustomobject]@{ProcessId=13; ParentProcessId=12; Name='python.exe'; CommandLine='python -c "spawn_main(parent_pid=12, pipe_handle=4)"'},
        [pscustomobject]@{ProcessId=14; ParentProcessId=13; Name='python.exe'; CommandLine='python pty_host.py --key 8555'},
        [pscustomobject]@{ProcessId=15; ParentProcessId=10; Name='cmd.exe';    CommandLine='cmd /c npm run watch'})"""

    said = _ps(f"(Get-DevServerProcessIds -ParentId 10 -Processes {processes}) -join ','", env)

    assert said == "11,12,13"
