"""Server layout, contained environment, the not-containable markers and the Node runtime gate."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import containment as ct
from mcp.containment import ServerLayout, classify, contained_env, containable_node, layout_for


@pytest.fixture
def layout(tmp_path):
    return layout_for("conn-1", tmp_path / "srv", tmp_path / "deps", root=tmp_path / "mcp")


def test_the_layout_creates_only_state(tmp_path):
    lay = layout_for("conn-1", tmp_path / "srv", None, root=tmp_path / "mcp")
    assert lay.state.is_dir() and lay.state.name == "state"
    assert not (tmp_path / "srv").exists()
    assert lay.deps is None


def test_two_connections_never_share_a_state_folder(tmp_path):
    a = layout_for("conn-1", tmp_path / "s", root=tmp_path / "mcp")
    b = layout_for("conn-2", tmp_path / "s", root=tmp_path / "mcp")
    assert a.state != b.state
    assert layout_for("conn-1", tmp_path / "s", root=tmp_path / "mcp").state == a.state


def test_the_environment_is_the_allow_list_with_home_in_state(layout):
    parent = {"PATH": "/bin", "LANG": "C", "GITHUB_TOKEN": "aigator-fake-api-key", "AIGATOR_SHELL_KEY": "aigator-fake-api-key"}
    env = contained_env(layout, parent=parent, platform="linux")
    assert env["HOME"] == str(layout.state) and env["TMPDIR"] == str(layout.state)
    assert env["XDG_CACHE_HOME"].startswith(str(layout.state))
    assert "GITHUB_TOKEN" not in env and "AIGATOR_SHELL_KEY" not in env


def test_on_windows_the_profile_variables_point_into_state(layout):
    env = contained_env(layout, parent={"PATH": "C:\\x", "APPDATA": "C:\\Users\\me\\AppData", "TOKEN": "aigator-fake-api-key"}, platform="win32")
    for name in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        assert env[name] == str(layout.state)
    assert "TOKEN" not in env and "XDG_CACHE_HOME" not in env


def test_declared_names_are_passed_and_reserved_names_are_refused(layout):
    env = contained_env(layout, {"API_KEY": "aigator-fake-api-key"}, parent={}, platform="linux")
    assert env["API_KEY"] == "aigator-fake-api-key"  # pragma: allowlist secret
    for name in ("AIGATOR_SHELL_KEY", "AIGATOR_CONSENT_KEY", "aigator_anything"):
        with pytest.raises(ValueError, match="reserved"):
            contained_env(layout, {name: "x"}, parent={}, platform="linux")


@pytest.mark.parametrize("cfg", [
    {"command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"]},
    {"command": "npx", "args": ["@playwright/mcp@0.0.86"]},
    {"command": "uvx", "args": ["playwright-mcp"]},
    {"command": "NPX", "args": ["-y", "Chrome-DevTools-MCP@1.14.0"]},
])
def test_browser_servers_are_not_containable(cfg):
    result = classify(cfg)
    assert not result.contained and "browser" in result.reason


def test_other_servers_are_containable():
    assert classify({"command": "python", "args": ["server.py"]}).contained


@pytest.mark.parametrize("conn", [
    # Google Workspace: a preset whose local process serves streamable-http on a port.
    {"transport": "stdio", "preset": True, "command": "uvx",
     "args": ["workspace-mcp", "--transport", "streamable-http", "--tool-tier", "complete"],
     "url": "http://127.0.0.1:8080/mcp"},
    # A saved spawn spec / preset shape with a listener but no explicit preset flag.
    {"transport": "stdio", "command": "uvx", "args": ["some-mcp", "--http"], "url": "http://127.0.0.1:9000/mcp"},
])
def test_a_server_that_serves_a_local_port_is_never_containable(conn):
    result = classify(conn)
    assert not result.contained and "port" in result.reason


def test_a_plain_stdio_server_with_no_listener_stays_containable():
    assert classify({"transport": "stdio", "command": "python", "args": ["server.py"]}).contained


# ── Node runtime gate ─────────────────────────────────────────────────────────────

@pytest.fixture
def windows(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ct, "runtimes_root", lambda: tmp_path / "runtimes")
    monkeypatch.setattr(ct, "protects_app", lambda p: False)
    ct._probe_cache.clear()
    yield
    ct._probe_cache.clear()


def _fake_node(tmp_path, name="node-src"):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "node.exe").write_text("exe")
    (folder / "extra.txt").write_text("x")
    return folder / "node.exe"


def test_outside_windows_the_runtime_is_used_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda exe: pytest.fail("no probe off Windows"))
    exe = tmp_path / "bin" / "node"
    assert containable_node(exe) == ct.NodeRuntime(exe.parent, exe, managed=False)


def test_a_readable_node_is_used_as_it_is_and_probed_once(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    calls = []
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: calls.append(e) or True)
    first = containable_node(exe)
    assert first == ct.NodeRuntime(exe.parent, exe, managed=False)
    assert containable_node(exe) == first
    assert len(calls) == 1


def test_an_unreadable_node_gets_a_managed_copy_that_is_probed(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    probed = []
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: probed.append(e) or e != exe)
    monkeypatch.setattr(ct, "_node_version", lambda e: "24.1.0")
    seen = []
    result = containable_node(exe, progress=lambda done, total: seen.append((done, total)))
    managed = tmp_path / "runtimes" / "node-24.1.0"
    assert result == ct.NodeRuntime(managed, managed / "node.exe", managed=True)
    assert (managed / "extra.txt").read_text() == "x"
    assert seen[-1] == (2, 2)
    assert probed == [exe, managed / "node.exe"]
    assert not (tmp_path / "runtimes" / "node-24.1.0.partial").exists()


def test_an_existing_managed_copy_is_reused_not_copied_again(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    managed = tmp_path / "runtimes" / "node-24.1.0"
    managed.mkdir(parents=True)
    (managed / "node.exe").write_text("kept")
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: e != exe)
    monkeypatch.setattr(ct, "_node_version", lambda e: "24.1.0")
    monkeypatch.setattr(ct, "_copy_tree", lambda *a: pytest.fail("copied again"))
    assert containable_node(exe).managed
    assert (managed / "node.exe").read_text() == "kept"


def test_when_the_copy_cannot_be_read_either_node_is_not_containable(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: False)
    monkeypatch.setattr(ct, "_node_version", lambda e: "24.1.0")
    assert containable_node(exe) is None
    assert containable_node(exe) is None  # a failure is not cached; it is tried again


def test_a_failed_copy_means_not_containable(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: False)
    monkeypatch.setattr(ct, "_node_version", lambda e: "24.1.0")

    def boom(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ct, "_copy_tree", boom)
    assert containable_node(exe) is None


def test_the_app_bundled_node_is_never_probed_or_granted(windows, monkeypatch, tmp_path):
    exe = _fake_node(tmp_path)
    monkeypatch.setattr(ct, "protects_app", lambda p: True)
    probed = []
    monkeypatch.setattr(ct, "_contained_node_can_start_node", lambda e: probed.append(e) or True)
    monkeypatch.setattr(ct, "_node_version", lambda e: "24.1.0")
    result = containable_node(exe)
    assert result.managed and probed == [tmp_path / "runtimes" / "node-24.1.0" / "node.exe"]


def test_a_missing_node_is_not_containable(windows, tmp_path):
    assert containable_node(tmp_path / "nope" / "node.exe") is None


# ── The probe script, run for real under the shipped Node shim ───────────────────
# node_shim.js fails any child with piped stdio fast (EPERM), so a probe that runs node with the default
# piped stdio always fails inside the AppContainer. That made every npx/npm server "need host consent".

def _node_shim():
    return Path(__file__).parent.parent.parent / "web" / "sandbox" / "node_shim.js"


def _run_probe_under_shim(tmp_path, script):
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        pytest.skip("no node on PATH")
    shim = tmp_path / "node-shim.js"
    shim.write_text(_node_shim().read_text(encoding="utf-8"), encoding="utf-8")
    env = dict(os.environ, NODE_OPTIONS=f'--require="{shim.as_posix()}"')
    return subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60, env=env)


def test_the_probe_uses_stdio_ignore_so_the_shim_does_not_block_it(tmp_path):
    assert "stdio:'ignore'" in ct._PROBE_SCRIPT.replace('"', "'") or \
           "stdio: 'ignore'" in ct._PROBE_SCRIPT.replace('"', "'")


def test_the_shipped_probe_starts_a_second_node_under_the_shim(tmp_path):
    out = _run_probe_under_shim(tmp_path, ct._PROBE_SCRIPT)
    assert out.returncode == 0, out.stderr


def test_a_piped_probe_would_fail_under_the_shim(tmp_path):
    # The premise the fix rests on: this is the probe this test replaces. If the shim ever allowed piped
    # stdio, this fails and the fix's reason is gone.
    piped = "require('child_process').execFileSync(process.execPath,['--version'])"
    assert _run_probe_under_shim(tmp_path, piped).returncode != 0
