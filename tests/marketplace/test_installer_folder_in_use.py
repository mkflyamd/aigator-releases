"""A skill folder something still holds open: nothing is half-removed, and the message says what to do.

Windows refuses to rename or delete a folder a process runs in. Uninstall answered 500 with the raw PermissionError,
and reinstall failed the same way while moving the old folder aside.
"""
import importlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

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
