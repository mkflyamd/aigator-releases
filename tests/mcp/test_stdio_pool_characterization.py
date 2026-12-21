"""Pins the stdio process pool's keying and eviction for servers configured without a cwd.

Adding an optional cwd to the launch config must not change any of this.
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
    cfg = {"name": "srv", "command": "python", "args": ["a.py"], "env": {"K": "v"}}
    cfg.update(over)
    return cfg


def test_pool_key_is_command_args_and_env_only():
    key = sc._pool_key(_cfg())
    assert key == ("python", ("a.py",), frozenset({("K", "v")}))


def test_pool_key_ignores_the_connection_name():
    assert sc._pool_key(_cfg(name="one")) == sc._pool_key(_cfg(name="two"))


def test_same_config_shares_one_process_and_release_evicts_it(monkeypatch):
    monkeypatch.setattr(sc, "StdioMCPClient", _Fake)

    first = sc.acquire_pooled(_cfg())
    assert sc.acquire_pooled(_cfg()) is first

    sc.release_from_pool({"command": "python", "args": ["a.py"], "env": {"K": "v"}, "name": "srv"})

    assert first.closed is True
    assert sc.acquire_pooled(_cfg()) is not first


def test_release_with_a_different_config_leaves_the_process_running(monkeypatch):
    monkeypatch.setattr(sc, "StdioMCPClient", _Fake)
    first = sc.acquire_pooled(_cfg())

    sc.release_from_pool(_cfg(args=["other.py"]))

    assert first.closed is False


def test_a_slow_connect_does_not_block_other_servers_or_their_removal(monkeypatch):
    """A server that signs in through a browser holds `initialize` open for minutes. That wait must not hold the pool
    lock, or removing or health-checking any other server stalls behind it."""
    import threading

    started, release = threading.Event(), threading.Event()

    class _Slow(_Fake):
        def __init__(self, cfg, timeout=30.0):
            super().__init__(cfg, timeout)
            if cfg.get("name") == "slow":
                started.set()
                release.wait(10)

    monkeypatch.setattr(sc, "StdioMCPClient", _Slow)
    other = sc.acquire_pooled(_cfg(name="other"))

    slow = threading.Thread(target=lambda: sc.acquire_pooled(_cfg(name="slow", args=["slow.py"])), daemon=True)
    slow.start()
    assert started.wait(5)

    done = threading.Event()

    def _other_work():
        assert sc.acquire_pooled(_cfg(name="other")) is other
        sc.release_from_pool(_cfg(name="other"))
        done.set()

    worker = threading.Thread(target=_other_work, daemon=True)
    worker.start()
    try:
        assert done.wait(2), "another server's pool call waited behind a slow connect"
    finally:
        release.set()
        slow.join(5)


def test_two_callers_for_one_server_share_one_process(monkeypatch):
    import threading
    import time

    built = []

    class _Counting(_Fake):
        def __init__(self, cfg, timeout=30.0):
            super().__init__(cfg, timeout)
            built.append(self)
            time.sleep(0.2)

    monkeypatch.setattr(sc, "StdioMCPClient", _Counting)
    got = []
    threads = [threading.Thread(target=lambda: got.append(sc.acquire_pooled(_cfg()))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert len(built) == 1
    assert got[0] is got[1]
