"""The stdio broker's bounds: line length, queued bytes, stderr, tree kill, and the process factory."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import psutil
import pytest

from mcp import stdio_client as sc
from mcp.stdio_client import MAX_LINE_BYTES, MAX_QUEUED_BYTES, MAX_STDERR_BYTES, HostProcess, StdioMCPClient

SERVER = r"""
import json, os, subprocess, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()

MODE = sys.argv[1] if len(sys.argv) > 1 else ""
if MODE == "child":
    kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(sys.argv[2], "w").write(str(kid.pid))
for raw in sys.stdin:
    req = json.loads(raw)
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        if MODE == "stderr":
            sys.stderr.write("x" * (200 * 1024) + "\nlast-line\n"); sys.stderr.flush()
        send({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "broker"}}})
        if MODE == "flood":
            line = "b" * (1024 * 1024) + "\n"
            for _ in range(80):
                sys.stdout.write(line)
            sys.stdout.flush()
    elif method == "tools/call":
        name = req["params"]["name"]
        if name == "big":
            size = int(req["params"]["arguments"]["bytes"])
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "a" * size}]}})
        elif name == "binary":
            sys.stdout.buffer.write(b"\xff\xfe not json\n"); sys.stdout.flush()
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "ok"}]}})
"""


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "broker_server.py"
    path.write_text(SERVER, encoding="utf-8")
    return path


def _cfg(server, *args, **extra):
    return {"name": "broker", "command": sys.executable, "args": [str(server), *args], "env": {}, **extra}


@pytest.fixture
def client(server):
    made = []

    def make(*args, **extra):
        c = StdioMCPClient(_cfg(server, *args, **extra))
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def test_limits_are_the_documented_ones():
    assert MAX_LINE_BYTES == 16 * 1024 * 1024
    assert MAX_QUEUED_BYTES == 64 * 1024 * 1024
    assert MAX_STDERR_BYTES == 64 * 1024


def test_a_5_mib_line_is_delivered(client):
    c = client()
    assert len(c.call("big", {"bytes": 5 * 1024 * 1024})) == 5 * 1024 * 1024


def test_a_line_over_16_mib_ends_the_session_and_names_the_limit(client):
    c = client()
    proc = c._proc
    with pytest.raises(RuntimeError, match="16 MiB line limit"):
        c.call("big", {"bytes": MAX_LINE_BYTES + 10})
    deadline = time.monotonic() + 10
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert proc.poll() is not None
    with pytest.raises(RuntimeError, match="16 MiB line limit"):
        c.call("anything", {})


def test_unread_output_over_64_mib_ends_the_session_and_names_the_limit(client):
    c = client("flood")
    deadline = time.monotonic() + 30
    while not c._limit_error and time.monotonic() < deadline:
        time.sleep(0.1)
    with pytest.raises(RuntimeError, match="64 MiB queue limit"):
        c.call("anything", {})


def test_bytes_that_are_not_utf8_are_an_error_not_a_crash(client):
    c = client()
    with pytest.raises(RuntimeError, match="invalid JSON"):
        c.call("binary", {})


def test_only_the_last_64_kib_of_stderr_is_kept(client):
    c = client("stderr")
    deadline = time.monotonic() + 10
    while b"last-line" not in c._proc.stderr_tail() and time.monotonic() < deadline:
        time.sleep(0.1)
    tail = c._proc.stderr_tail()
    assert len(tail) <= MAX_STDERR_BYTES
    assert tail.rstrip().endswith(b"last-line")
    assert c._stderr_tail().endswith("last-line")


def test_close_ends_the_servers_children(client, tmp_path):
    pid_file = tmp_path / "kid.pid"
    c = client("child", str(pid_file))
    deadline = time.monotonic() + 10
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    kid = int(pid_file.read_text())
    assert psutil.pid_exists(kid)
    c.close()
    deadline = time.monotonic() + 10
    while psutil.pid_exists(kid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not psutil.pid_exists(kid)


def test_the_client_uses_the_process_factory_instead_of_starting_a_host_process(server):
    started = []

    def factory(cfg):
        import subprocess

        started.append(cfg["name"])
        return HostProcess(subprocess.Popen(
            [sys.executable, str(server)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        ))

    c = StdioMCPClient({"name": "viafactory", "command": "does-not-exist"}, process_factory=factory)
    try:
        assert started == ["viafactory"]
        assert c.server_info() == {"name": "broker"}
    finally:
        c.close()


def test_pool_key_changes_with_the_approval_digest_and_not_without_one():
    base = {"command": "uv", "args": ["a"], "env": {"K": "v"}}
    assert sc._pool_key(base) == ("uv", ("a",), frozenset({("K", "v")}))
    one = sc._pool_key({**base, "approval_digest": "d1"})
    assert one != sc._pool_key({**base, "approval_digest": "d2"})
    assert one != sc._pool_key(base)
