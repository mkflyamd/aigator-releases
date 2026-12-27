import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from llm.subscriptions.copilot import launch

PARENT_CODE = (
    "import subprocess, sys, time\n"
    "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(grandchild.pid, flush=True)\n"
    "time.sleep(120)\n"
)


def _alive(pid: int) -> bool:
    if os.name == "nt":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True, check=False).stdout
        return str(pid) in listing
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _force_kill(pid: int) -> None:
    if _alive(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        else:
            os.kill(pid, signal.SIGKILL)


def test_command_starts_the_found_binary_in_acp_mode_with_only_gator_tools():
    assert launch.command(r"C:\bin\copilot.exe") == [r"C:\bin\copilot.exe", "--acp", "--available-tools=gator"]


def test_kill_tree_stops_the_process_and_its_grandchild():
    parent = subprocess.Popen([sys.executable, "-c", PARENT_CODE], stdout=subprocess.PIPE, text=True,
                              **launch.popen_kwargs())
    grandchild = int(parent.stdout.readline())
    try:
        assert _alive(grandchild)

        launch.kill_tree(parent.pid)

        parent.wait(timeout=15)
        deadline = time.monotonic() + 15
        while _alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(grandchild)
    finally:
        _force_kill(grandchild)
        if parent.poll() is None:
            parent.kill()
