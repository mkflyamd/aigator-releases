import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

from marketplace import mcp_service


def _conn(**extra):
    conn = {
        "id": "c1", "name": "srv", "transport": "stdio", "enabled": False,
        "command": "npx", "args": ["-y", "x"], "env": {}, "server_dir": "/tmp/s",
        "cached_tools": [],
    }
    conn.update(extra)
    return conn


def test_a_plugin_server_waiting_for_secrets_lists_secrets_as_the_current_step():
    conn = _conn(missing_secrets=["API_KEY"])
    steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["review", "secrets", "start"]
    assert [s["state"] for s in steps] == ["pending", "current", "pending"]


def test_a_prepared_server_needing_review_lists_review_then_prepare():
    conn = _conn(launch_deps={"dependencies": ["fastmcp"], "python": ">=3.11,<3.13"})
    steps = mcp_service.setup_steps(conn)
    assert [s["key"] for s in steps] == ["review", "prepare", "start"]
    assert [s["state"] for s in steps] == ["current", "pending", "pending"]


def test_a_connected_server_lists_every_step_done():
    conn = _conn(enabled=True, cached_tools=[{"name": "t"}],
                 sandbox={"approval": {"digest": "sha256:x"}, "baseline": {"content": "sha256:y"}})
    steps = mcp_service.setup_steps(conn)
    assert {s["state"] for s in steps} == {"done"}
    assert steps[-1]["key"] == "start"
