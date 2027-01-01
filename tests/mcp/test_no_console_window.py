"""The backend can run without a console, and Windows then opens a new window for every console child it starts
without CREATE_NO_WINDOW."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

import agent_state
from mcp import containment, preparation

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="console windows are a Windows behavior")


@pytest.fixture
def runs(monkeypatch):
    seen: list[dict] = []

    def fake_run(argv, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="v1.0.0", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def test_relabeling_prepared_packages_opens_no_window(tmp_path, runs):
    (tmp_path / "deps").mkdir()

    preparation.make_host_runnable(tmp_path / "deps")

    assert runs[0]["creationflags"] & subprocess.CREATE_NO_WINDOW


@pytest.mark.parametrize("probe", [containment._node_version, agent_state._run_version], ids=["node", "agent-cli"])
def test_version_probes_open_no_window(runs, probe):
    probe(Path("tool.exe"))

    assert runs[0]["creationflags"] & subprocess.CREATE_NO_WINDOW
