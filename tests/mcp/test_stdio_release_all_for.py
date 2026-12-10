"""Preparing a server ends every pooled process it has running, whatever approval it was started under.

The pool key includes the approval digest, so re-approving a server left its earlier process alive under the old key.
Preparing wipes `deps/`, and Windows refuses to delete a folder whose contents that process holds open: the rebuild
then failed with WinError 183 and the server could never be prepared again until the host was restarted.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import stdio_client as sc


@pytest.fixture(autouse=True)
def _clean_pool(monkeypatch):
    monkeypatch.setattr(sc, "_pool", {})
    monkeypatch.setattr(sc, "_run_preflight", lambda cfg: None)


class _Fake:
    def __init__(self, cfg, timeout=30.0):
        self.cfg = cfg
        self._proc = MagicMock()
        self._proc.poll.return_value = None
        self.closed = False

    def close(self):
        self.closed = True


def _cfg(**over):
    cfg = {"name": "srv", "command": "python", "args": ["a.py"], "env": {}, "connection_id": "plugin:snowflake-mcp:x"}
    cfg.update(over)
    return cfg


def test_releases_processes_left_under_an_earlier_approval(monkeypatch):
    monkeypatch.setattr(sc, "StdioMCPClient", _Fake)
    old = sc.acquire_pooled(_cfg(approval_digest="sha256:old"))
    new = sc.acquire_pooled(_cfg(approval_digest="sha256:new"))
    assert old is not new  # a changed digest starts its own process

    assert sc.release_all_for("plugin:snowflake-mcp:x") == 2

    assert old.closed is True
    assert new.closed is True
    assert sc._pool == {}


def test_leaves_other_servers_running(monkeypatch):
    monkeypatch.setattr(sc, "StdioMCPClient", _Fake)
    kept = sc.acquire_pooled(_cfg(connection_id="other"))

    assert sc.release_all_for("plugin:snowflake-mcp:x") == 0
    assert kept.closed is False
    assert len(sc._pool) == 1


def test_an_empty_connection_id_releases_nothing(monkeypatch):
    monkeypatch.setattr(sc, "StdioMCPClient", _Fake)
    kept = sc.acquire_pooled(_cfg())

    assert sc.release_all_for("") == 0
    assert kept.closed is False
