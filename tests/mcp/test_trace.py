"""The latency tracing module: buckets, hop timelines, and the perf/emit surfaces."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import trace


def test_bucket_mapping_for_the_three_use_cases_and_linear():
    # Google Workspace (workspace-mcp) serves all three Google use cases from one process.
    assert trace.safe_bucket("mcp-google-workspace", "uvx") == "google"
    assert trace.safe_bucket("mcp-google-workspace", "") == "google"
    # Linear is the npx mcp-remote browser-SSO server.
    assert trace.safe_bucket("mcp-linear", "npx") == "linear"
    assert trace.safe_bucket("plugin:aigator/linear", "npx") == "linear"
    # Snowflake is the uvx python server.
    assert trace.safe_bucket("plugin:snowflake-mcp:snowflake-mcp", "uvx") == "snowflake"
    # Everything else still lands in a recordable bucket.
    assert trace.safe_bucket("jira-cloud", "npx") == "mcp"


def test_a_call_timeline_breaks_into_elapsed_hops():
    c = trace.Call()
    c.mark("precheck")
    c.mark("plan")       # plan was ~1ms
    c.mark("gate")       # gate was ~1ms
    c.mark("launch")     # launch was ~500ms — 501ms cumulative
    assert len(c) == 4
    hops = c.breakdown()
    # Each hop's own elapsed, and the last one equals the total.
    assert hops[-1]["ms"] == pytest.approx(c.total_ms(), abs=0.2)
    assert set(h["hop"] for h in hops) == {"precheck", "plan", "gate", "launch"}


def test_add_lets_a_caller_attribute_an_external_elapsed():
    c = trace.Call()
    c.add("rpc", 123_000_000)  # 123ms measured elsewhere
    hops = c.breakdown()
    assert hops[0]["ms"] == pytest.approx(123.0, abs=0.1)
    assert c.total_ms() == pytest.approx(123.0, abs=0.1)


def test_record_and_emit_are_fail_open(monkeypatch):
    # perf may or may not be importable in this environment; record must never raise.
    c = trace.Call()
    c.add("hop", 1_000_000)
    trace.record("mcp", "test_hop", 1.5)
    trace.emit("mcp", "test-tool", c)  # must not raise; no assertion on the log line
