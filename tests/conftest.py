"""pytest configuration — adds web/ to sys.path so bare imports like
'import shared' resolve correctly when testing web.routes modules.

Also snapshots and restores shared module state (TOOLS, SKILL_TOOLS_MAP,
TOOL_DISPATCH) and config paths (WORK_DIR, TASKS_DB) around each test so
tests that monkeypatch these can't leak into siblings — the root cause of
order-dependent failures in test_skill_cap_always_on, test_skill_slash_alias,
test_turn_telemetry, and shell_runner tests.
"""
import asyncio
import atexit
import copy
import inspect
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

# Redirect the home directory before any web module is imported. Modules such
# as shared.py call load_config() at import time and config.py binds
# ~/.gator at import time, so per-test fixtures are too late to keep the suite
# away from a developer's real config, secrets and token files.
_SESSION_HOME = tempfile.mkdtemp(prefix="aigator-test-home-")
for _var in ("HOME", "USERPROFILE"):
    os.environ[_var] = _SESSION_HOME
atexit.register(shutil.rmtree, _SESSION_HOME, ignore_errors=True)

for _var in ("WORKSPACE_MCP_CREDENTIALS_DIR", "GOOGLE_MCP_CREDENTIALS_DIR"):
    os.environ.pop(_var, None)

sys.path.insert(0, str(Path(__file__).parent.parent / "web"))

import pytest

from .stall_dump import StallWatch

_JIRA_TEST_URL = "https://ci-default.atlassian.net"

# Below CI's faulthandler_timeout, so the task report comes first.
_STALL_SECONDS = 90
_STALL_OUT = pytest.StashKey()


def pytest_configure(config):
    # A duplicate of the real stderr: pytest captures fd 2 while a test runs, and a killed run loses the capture.
    config.stash[_STALL_OUT] = os.fdopen(os.dup(sys.__stderr__.fileno()), "w", encoding="utf-8", errors="replace")


def pytest_unconfigure(config):
    config.stash[_STALL_OUT].close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item):
    with StallWatch(item.nodeid, item.config.stash[_STALL_OUT], _STALL_SECONDS):
        yield


@pytest.fixture(autouse=True)
def _isolated_secure_store(tmp_path, monkeypatch):
    """Fake reversible backend + temp home so tests never touch real DPAPI or
    a developer's real ~/.config token files."""
    import secure_store

    monkeypatch.setattr(secure_store, "_home", lambda: tmp_path / "home")
    monkeypatch.setattr(secure_store, "_protect", lambda b: b"FAKE:" + b[::-1])
    monkeypatch.setattr(
        secure_store, "_unprotect", lambda b: b[len(b"FAKE:"):][::-1]
    )
    yield


@pytest.fixture
def autosend_gate(monkeypatch):
    """The self-chat auto-send gate, set on purpose. Starts on; a test turns it off with
    `autosend_gate["on"] = False`."""
    from relay import settings

    gate = {"on": True}
    monkeypatch.setattr(settings, "self_chat_autosend_allowed", lambda: gate["on"])
    return gate


@pytest.fixture(autouse=True)
def _hermetic_remote_state(tmp_path, monkeypatch):
    """The remote-control window is stored in ~/.gator; tests must never write there."""
    from remote import state

    monkeypatch.setattr(state, "_shared", state.State(tmp_path / "remote-state.json"))
    yield


@pytest.fixture
async def _remote_tasks_end_with_the_test(monkeypatch):
    """Queued sends, reply parts and wakes are tasks of the test's loop: none may outlive it."""
    from remote.runner import RemoteRunner

    runners = []
    init = RemoteRunner.__init__

    def record(self, *args, **kwargs):
        init(self, *args, **kwargs)
        runners.append(self)

    monkeypatch.setattr(RemoteRunner, "__init__", record)
    yield
    tasks = [task for runner in runners for task in runner._wakes]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.name.startswith("test_remote_") and inspect.iscoroutinefunction(getattr(item, "obj", None)):
            item.add_marker(pytest.mark.usefixtures("_remote_tasks_end_with_the_test"))


@pytest.fixture(autouse=True)
def _no_pause_between_reply_parts(monkeypatch):
    from remote import runner

    monkeypatch.setattr(runner, "PART_PAUSE_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _jira_browse_url_default(monkeypatch):
    """Make jira_browse_url() independent of the host's JIRA_BASE_URL.

    Uses a URL that differs from every test target URL so the synthesized
    builtin target never deduplicates away a atlassian-mcp target that shares
    its base_url (e.g. https://jira.example.com used by Atlassian MCP test targets).
    """
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    with patch("skills.jira.api.jira_browse_url", return_value=_JIRA_TEST_URL), \
         patch("skills.jira.api.jira_is_cloud", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _restore_shared_state():
    """Snapshot shared.* registries and config paths before each test, restore after.

    Several test files monkeypatch shared.TOOLS / shared.SKILL_TOOLS_MAP /
    shared.TOOL_DISPATCH (or import app, which mutates them as a side effect).
    Others change config.WORK_DIR or config.TASKS_DB. Without restoration, a
    test that runs later and reads these values sees the mutated state and fails
    — but only when the mutating test ran first, making the failures
    order-dependent and flaky.

    Lazy-imports inside the fixture so conftest doesn't force the import before
    app.py has a chance to populate it.
    """
    snapshots = {}
    try:
        import shared
        snapshots["shared"] = {
            "TOOLS": copy.deepcopy(shared.TOOLS),
            "SKILL_TOOLS_MAP": copy.deepcopy(shared.SKILL_TOOLS_MAP),
            "TOOL_DISPATCH": copy.deepcopy(shared.TOOL_DISPATCH),
            "MCP_TOOL_DIAGNOSTICS": copy.deepcopy(shared.MCP_TOOL_DIAGNOSTICS),
            "_ALWAYS_ON_TOOLS": set(shared._ALWAYS_ON_TOOLS),
            "_ALWAYS_ON_SKILLS": set(shared._ALWAYS_ON_SKILLS),
        }
    except ModuleNotFoundError:
        pass
    try:
        import config
        snapshots["config"] = {
            "WORK_DIR": getattr(config, "WORK_DIR", None),
            "TASKS_DB": getattr(config, "TASKS_DB", None),
        }
    except ModuleNotFoundError:
        pass
    yield
    if "shared" in snapshots:
        import shared
        shared.TOOLS = snapshots["shared"]["TOOLS"]
        shared.SKILL_TOOLS_MAP = snapshots["shared"]["SKILL_TOOLS_MAP"]
        shared.TOOL_DISPATCH = snapshots["shared"]["TOOL_DISPATCH"]
        shared.MCP_TOOL_DIAGNOSTICS = snapshots["shared"]["MCP_TOOL_DIAGNOSTICS"]
        # Restored in place: _load_skill_modules() adds to these sets, and callers hold the same objects.
        for name in ("_ALWAYS_ON_TOOLS", "_ALWAYS_ON_SKILLS"):
            getattr(shared, name).clear()
            getattr(shared, name).update(snapshots["shared"][name])
    if "config" in snapshots:
        import config
        if snapshots["config"]["WORK_DIR"] is not None:
            config.WORK_DIR = snapshots["config"]["WORK_DIR"]
        if snapshots["config"]["TASKS_DB"] is not None:
            config.TASKS_DB = snapshots["config"]["TASKS_DB"]


@pytest.fixture(autouse=True)
def _fresh_run_supervisor(tmp_path):
    """A new Run Supervisor over a temp store per test, so runs never leak between tests."""
    from runs.records import RunStore
    from runs.supervisor import RunSupervisor, reset_supervisor

    supervisor = RunSupervisor(RunStore(tmp_path / "runs.db"))
    reset_supervisor(supervisor)
    yield supervisor
    supervisor.stop_all()
    reset_supervisor(None)


@pytest.fixture(autouse=True)
def _hermetic_sandbox_policy(tmp_path, monkeypatch):
    """Never read the machine-wide sandbox policy (ProgramData, /Library, /etc) in tests."""
    from sandbox import policy

    monkeypatch.setattr(policy, "policy_path", lambda: tmp_path / "sandbox-policy.json")
    monkeypatch.setattr(policy, "_is_posix", lambda: False)
    policy._reset_cache()
    yield
    policy._reset_cache()


_MINI_PYTHON_SKIP = ("site-packages", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip",
                     "lib2to3", "__pycache__", "*.pyc")
_TEST_PROFILE_MARKERS = Path(tempfile.gettempdir()) / "aigator-test-profiles"


def _pid_alive(pid: int) -> bool:
    import ctypes

    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _sweep_dead_test_profiles(lw):
    """Delete AppContainer test profiles whose pytest run died before its teardown (Ctrl+C, kill, crash)."""
    if not _TEST_PROFILE_MARKERS.is_dir():
        return
    for marker in _TEST_PROFILE_MARKERS.iterdir():
        try:
            pid = int(marker.read_text())
        except (OSError, ValueError):
            continue
        if _pid_alive(pid):
            continue
        lw.delete_profile(marker.name)
        lw.delete_profile(marker.name + lw.SHELL_PROFILE_SUFFIX)
        marker.unlink(missing_ok=True)


@pytest.fixture(scope="session")
def _windows_container_session(tmp_path_factory):
    """Real AppContainer launcher bound to a temporary profile and ledger.

    Creates AppContainer profile AIGator.Test.<hex> (HKCU) and deletes it at the end, revoking every ACE it
    added. A run that dies before its teardown leaves the profile behind; the next run deletes it."""
    if sys.platform != "win32":
        pytest.skip("AppContainer is Windows only")
    import uuid

    from sandbox import launcher_windows as lw

    _sweep_dead_test_profiles(lw)
    name = f"AIGator.Test.{uuid.uuid4().hex[:8]}"
    _TEST_PROFILE_MARKERS.mkdir(exist_ok=True)
    marker = _TEST_PROFILE_MARKERS / name
    marker.write_text(str(os.getpid()))
    ledger = tmp_path_factory.mktemp("sandbox-ledger") / "grants.json"
    mp = pytest.MonkeyPatch()
    mp.setattr(lw, "PROFILE_NAME", name)
    mp.setattr(lw, "ledger_path", lambda: ledger)
    try:
        yield lw
    finally:
        lw.sweep_containers(set())
        lw.sweep_stale_grants()
        lw.revoke_runtime_grants()
        lw.delete_profile(name)
        lw.delete_profile(name + lw.SHELL_PROFILE_SUFFIX)
        mp.undo()
        marker.unlink(missing_ok=True)


@pytest.fixture(scope="session")
def _mini_python(tmp_path_factory):
    """A copy of the base interpreter (exe, DLLs, stdlib) a few hundred files large.

    The sandbox grants read access to the interpreter's whole folder with a recursive icacls, and re-applies
    inheritance over its site-packages; on the real install that is tens of thousands of files per grant."""
    if sys.platform != "win32":
        pytest.skip("AppContainer is Windows only")
    base = Path(sys.base_prefix)
    root = tmp_path_factory.mktemp("mini-python")
    for entry in base.iterdir():
        if entry.is_file() and entry.suffix.lower() in (".exe", ".dll"):
            shutil.copy2(entry, root / entry.name)
    for sub in ("Lib", "DLLs"):
        shutil.copytree(base / sub, root / sub, ignore=shutil.ignore_patterns(*_MINI_PYTHON_SKIP))
    (root / "Lib" / "site-packages").mkdir(exist_ok=True)
    return root


@pytest.fixture
def windows_container(_windows_container_session, _mini_python, monkeypatch):
    """The real AppContainer launcher, with this test's interpreter swapped for the small copy.

    sys.executable, sys.prefix, sys.base_prefix and the site-packages lookups all point at the copy while the
    test runs, so the sandbox grants and runs that folder instead of the developer's Python install."""
    import site

    site_packages = [str(_mini_python / "Lib" / "site-packages")]
    monkeypatch.setattr(sys, "executable", str(_mini_python / "python.exe"))
    monkeypatch.setattr(sys, "prefix", str(_mini_python))
    monkeypatch.setattr(sys, "base_prefix", str(_mini_python))
    monkeypatch.setattr(site, "getsitepackages", lambda *a, **k: list(site_packages))
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    return _windows_container_session


@pytest.fixture
def windows_container_real_python(_windows_container_session):
    """The same launcher against the developer's real interpreter: slow, for the opt-in real-install test."""
    return _windows_container_session


class _FakeSandbox:
    """Stands in for sandbox.launch_sandboxed. Records every request."""

    def __init__(self):
        import sandbox

        self.requests = []
        self.result = sandbox.SandboxResult(returncode=0, stdout="", stderr="", timed_out=False)
        self.raises = None
        self.handler = None

    def __call__(self, request):
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        if self.handler is not None:
            return self.handler(request)
        return self.result


@pytest.fixture
def fake_sandbox(monkeypatch):
    import sandbox

    fake = _FakeSandbox()
    monkeypatch.setattr(sandbox, "launch_sandboxed", fake)
    return fake


@pytest.fixture
def make_skill_dir(tmp_path):
    def make(files, name="demo"):
        root = tmp_path / "skills-under-test" / name
        for rel, content in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return root

    return make


@pytest.fixture
def passthrough_sandbox(fake_sandbox):
    """fake_sandbox that really runs the command, unconfined. Tests only: it checks the runner and wrapper logic, not confinement."""
    import os
    import subprocess

    import sandbox

    def run(request):
        env = {**os.environ, **request.env}
        env.pop("PYTHONPATH", None)
        try:
            proc = subprocess.run(
                list(request.argv), cwd=str(request.cwd), env=env, capture_output=True,
                text=True, encoding="utf-8", timeout=request.timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return sandbox.SandboxResult(returncode=-1, stdout="", stderr="", timed_out=True)
        return sandbox.SandboxResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr, timed_out=False)

    fake_sandbox.handler = run
    return fake_sandbox
