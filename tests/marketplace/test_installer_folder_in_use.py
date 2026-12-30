"""A skill folder something still holds open: nothing is half-removed, and the message says what to do.

Windows refuses to rename or delete a folder a process runs in. Uninstall answered 500 with the raw PermissionError,
and reinstall failed the same way while moving the old folder aside.
"""
import base64
import importlib
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest
from fastapi import HTTPException

SKILL_MD = "---\nname: held\n---\nfirst version"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="only Windows locks a folder a process runs in")


@pytest.fixture
def installer(tmp_path, monkeypatch):
    monkeypatch.setattr("marketplace.installer.INSTALLED_SKILLS_DIR", tmp_path / "skills")
    import marketplace.installer as m

    importlib.reload(m)
    monkeypatch.setattr(m, "INSTALLED_SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(m, "PLUGINS_DIR", tmp_path / "plugins")
    assert m.install_skill_md("held", SKILL_MD, "1.0", "Community")["ok"] is True
    (tmp_path / "skills" / "held" / "extra.txt").write_text("kept")
    return m


@pytest.fixture
def holder(installer):
    """A process whose working directory is the installed skill folder."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()"],
        cwd=installer.INSTALLED_SKILLS_DIR / "held", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    proc.stdout.readline()
    yield proc
    proc.kill()
    proc.wait()


def _files(installer) -> list[str]:
    return sorted(p.name for p in (installer.INSTALLED_SKILLS_DIR / "held").iterdir())


@windows_only
def test_uninstall_of_a_held_folder_removes_nothing_and_says_what_to_do(installer, holder):
    result = installer.uninstall_skill("held")

    assert result["ok"] is False and result["busy"] is True
    assert "restart AI Gator" in result["error"] and "held" in result["error"]
    assert "WinError" not in result["error"]
    assert _files(installer) == ["SKILL.md", "extra.txt"]
    assert [e["id"] for e in installer.load_installed()] == ["held"]


@windows_only
def test_uninstall_works_once_the_folder_is_free(installer, holder):
    installer.uninstall_skill("held")
    holder.kill()
    holder.wait()

    assert installer.uninstall_skill("held")["ok"] is True
    assert not (installer.INSTALLED_SKILLS_DIR / "held").exists()


@windows_only
def test_reinstall_over_a_held_folder_keeps_the_old_one_and_says_what_to_do(installer, holder):
    result = installer.install_skill_md("held", "---\nname: held\n---\nsecond version", "2.0", "Community")

    assert result["ok"] is False
    assert "restart AI Gator" in result["error"] and "WinError" not in result["error"]
    assert "first version" in (installer.INSTALLED_SKILLS_DIR / "held" / "SKILL.md").read_text()


@windows_only
@pytest.mark.parametrize("held", ["SKILL.md", "extra.txt"], ids=["a-replaced-file", "a-removed-file"])
def test_a_url_reinstall_with_a_file_held_open_changes_nothing_and_answers_409(installer, held):
    from routes.marketplace import _install_failure

    skill = installer.INSTALLED_SKILLS_DIR / "held"
    with open(skill / held):
        result = installer._install_github_folder("https://github.com/owner/repo/tree/main/held", "held",
                                                  orphan_resolution="delete", _files={"SKILL.md": b"second version"})

    assert _install_failure(result).status_code == 409
    assert "restart AI Gator" in result["error"] and "WinError" not in result["error"]
    assert "first version" in (skill / "SKILL.md").read_text()
    assert _files(installer) == ["SKILL.md", "extra.txt"]


@windows_only
def test_reimporting_a_local_zip_over_a_held_folder_answers_409(installer, holder, monkeypatch):
    from routes import marketplace as route

    monkeypatch.setattr(route, "_enforce_tier", lambda *_: None)
    monkeypatch.setattr(route, "_require_digest", lambda _: None)
    monkeypatch.setattr(route, "install_skill_md",
                        lambda **_: installer.install_skill_md("held", SKILL_MD, "2.0", "Community"))
    zipped = base64.b64encode(b"PK\x03\x04").decode()

    with pytest.raises(HTTPException) as refused:
        route.install_local(route.LocalInstallRequest(kind="zip", name="held", b64=zipped, consent=True, digest="d"))

    assert refused.value.status_code == 409


def test_the_uninstall_route_answers_409_for_a_held_folder():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes.marketplace import router
    from security import verify_csrf

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_csrf] = lambda: None
    busy = {"ok": False, "busy": True, "error": "Something is still using the files of 'held'."}

    with patch("routes.marketplace.uninstall_skill", return_value=busy):
        response = TestClient(app).delete("/api/marketplace/uninstall/held")

    assert response.status_code == 409
    assert response.json()["detail"] == busy["error"]


ANSWERS_INITIALIZE = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2024-11-05",
              "capabilities": {}, "serverInfo": {"name": "fixture", "version": "1"}}}), flush=True)
"""


@pytest.fixture
def own_server(installer, monkeypatch):
    """A server Gator started that runs in the skill folder and that no connection record points at any more."""
    from mcp import stdio_client as sc

    monkeypatch.setattr(sc, "_pool", {})
    monkeypatch.setattr(sc, "_run_preflight", lambda cfg: None)
    client = sc.acquire_pooled({"name": "leftover", "command": sys.executable, "args": ["-c", ANSWERS_INITIALIZE],
                                "env": {}, "cwd": str(installer.INSTALLED_SKILLS_DIR / "held")})
    proc = client._proc
    yield proc
    client.close()


@pytest.mark.parametrize("act", [
    lambda m: m.uninstall_skill("held"),
    lambda m: m.install_skill_md("held", "---\nname: held\n---\nsecond version", "2.0", "Community"),
], ids=["uninstall", "reinstall"])
def test_gators_own_server_in_the_folder_is_stopped_first(installer, own_server, act):
    assert act(installer)["ok"] is True
    assert own_server.poll() is not None


def test_a_server_in_a_neighbouring_folder_keeps_running(installer, own_server):
    from mcp import stdio_client as sc

    assert sc.release_under(installer.INSTALLED_SKILLS_DIR / "hel") == 0
    assert own_server.poll() is None


def test_the_install_route_answers_409_for_a_held_folder(installer, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routes.marketplace import _install_failure

    def refuse(*_args, **_kwargs):
        raise installer.FolderInUse("still using the files of 'held'")

    monkeypatch.setattr(installer, "_swap_skill_directory", refuse)
    result = installer.install_skill_md("held", SKILL_MD, "2.0", "Community")

    assert _install_failure(result).status_code == 409


@pytest.fixture
def plugin(installer, monkeypatch):
    """An installed plugin bundle with a command and an MCP connection, in its skill folder and cache folder."""
    from marketplace import commands
    from mcp import manager

    cache = installer.PLUGINS_DIR / "cache" / "market" / "held"
    cache.mkdir(parents=True)
    (cache / "plugin.txt").write_text("cached")
    installer.save_installed([{"id": "held", "source": "market", "skill_ids": ["held"], "command_ids": ["held-cmd"]}])
    rows = [{"id": "plugin:held:server", "plugin_id": "held", "transport": "stdio", "command": "x", "args": []}]
    monkeypatch.setattr(manager, "_load_connections", lambda: list(rows))
    monkeypatch.setattr(manager, "_save_connections", lambda conns: rows.__setitem__(slice(None), conns))
    monkeypatch.setitem(commands.COMMAND_REGISTRY, "held-cmd", object())
    return SimpleNamespace(cache=cache, rows=rows, commands=commands.COMMAND_REGISTRY)


@windows_only
def test_a_refused_plugin_uninstall_keeps_its_folders_connections_and_commands(installer, plugin):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()"],
        cwd=plugin.cache, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    proc.stdout.readline()
    try:
        result = installer.uninstall_skill("held")
    finally:
        proc.kill()
        proc.wait()

    assert result["busy"] is True
    assert [row["id"] for row in plugin.rows] == ["plugin:held:server"]
    assert "held-cmd" in plugin.commands
    assert _files(installer) == ["SKILL.md", "extra.txt"]
    assert (plugin.cache / "plugin.txt").exists()


def test_a_plugin_server_is_stopped_even_when_it_runs_outside_the_folder(installer, plugin, monkeypatch):
    """Its program or open files can be in the folder while its working directory is elsewhere."""
    from mcp import manager

    released = []
    monkeypatch.setattr(manager, "release_all_for", lambda cid, **kw: released.append((cid, plugin.cache.exists())) or 1)

    assert installer.uninstall_skill("held")["ok"] is True
    assert released[0] == ("plugin:held:server", True)


def test_uninstall_deletes_read_only_files(installer):
    locked = installer.INSTALLED_SKILLS_DIR / "held" / "extra.txt"
    locked.chmod(stat.S_IREAD)

    assert installer.uninstall_skill("held")["ok"] is True
    assert list((installer.INSTALLED_SKILLS_DIR.parent / ".skill-backups").iterdir()) == []


def _reinstall_bundle(installer) -> dict:
    return installer.install_github_url_plugin("https://github.com/owner/repo/tree/main/held", "held", True,
                                               _files={"SKILL.md": SKILL_MD.encode()})


def _bundle_folder(installer) -> Path:
    folder = installer.PLUGINS_DIR / "cache" / "url" / "held" / "1.0"
    folder.mkdir(parents=True)
    (folder / "old.txt").write_text("old")
    return folder


@windows_only
def test_a_plugin_reinstall_over_a_held_folder_keeps_it_and_answers_409(installer):
    from routes.marketplace import _install_failure

    folder = _bundle_folder(installer)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()"],
        cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    proc.stdout.readline()
    try:
        result = _reinstall_bundle(installer)
    finally:
        proc.kill()
        proc.wait()

    assert _install_failure(result).status_code == 409
    assert (folder / "old.txt").exists()


def test_a_plugin_reinstall_stops_its_own_server_before_replacing_the_folder(installer, plugin, monkeypatch):
    from mcp import manager

    folder = _bundle_folder(installer)
    released = []
    monkeypatch.setattr(manager, "release_all_for",
                        lambda cid, **kw: released.append((cid, (folder / "old.txt").exists())) or 1)

    assert _reinstall_bundle(installer)["ok"] is True
    assert released[0] == ("plugin:held:server", True)


@windows_only
def test_a_refused_uninstall_of_an_imported_skill_keeps_its_server(installer, holder):
    installer.save_installed([{"id": "held", "inferred_mcp": {"kind": "pypi"},
                               "mcp_connection_ids": ["plugin:held:server"]}])

    with patch.object(installer, "_teardown_plugin_mcp") as teardown:
        assert installer.uninstall_skill("held")["busy"] is True

    teardown.assert_not_called()
