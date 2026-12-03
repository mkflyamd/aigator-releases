"""An MCP tool call runs under the Run Supervisor: bounded, stoppable, and honest about what it left behind."""
import asyncio
import io
import json
import os
import queue
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "web"))

import shared  # noqa: E402
import timeouts  # noqa: E402
import turn_telemetry  # noqa: E402
from mcp import manager  # noqa: E402
from mcp import stdio_client  # noqa: E402
from mcp.stdio_client import StdioMCPClient  # noqa: E402
from runs.records import RunStore  # noqa: E402
from runs.supervisor import McpAbandoned, McpDispatchRefused, RunSupervisor, reset_supervisor  # noqa: E402
from runs.turn import current_turn  # noqa: E402

SCHEMA = {"type": "object", "properties": {}}


@pytest.fixture
def sup(tmp_path):
    supervisor = RunSupervisor(RunStore(tmp_path / "runs.db"), max_abandoned_per_server=2)
    reset_supervisor(supervisor)
    yield supervisor
    reset_supervisor(None)


@pytest.fixture
def hermetic_start_seam(monkeypatch):
    """Lift the host-consent gate off the two real-server tests, the way tests/mcp/test_manager.py does.

    `mcp_service.start_client` refuses a stdio start until the sandbox review or the host consent is stored
    (approval_is_current / has_host_consent / a verifying consent record). That gate post-dates the record
    machinery these tests pin, and a unit test cannot store a native-dialog consent. The seam is exactly the
    three checks the convention patches — everything after them is real: the service spawns the server as a host
    process, and the client, the pool, and the per-request mailboxes under test run unmocked.
    """
    from marketplace import mcp_service

    def _approved(conn: dict) -> dict:
        return {**conn, "sandbox": {"approval": {"digest": "test-approval"}}}

    monkeypatch.setattr(mcp_service, "approval_is_current", lambda conn: True)
    monkeypatch.setattr(mcp_service, "has_host_consent", lambda conn: True)
    real_service_cfg = mcp_service.service_cfg
    monkeypatch.setattr(mcp_service, "service_cfg", lambda conn: real_service_cfg(_approved(conn)))
    # Force the host branch of the start decision and replace only the spawn itself: the server really runs as a
    # host process with a real StdioMCPClient, pool entry, reader thread and mailboxes; just none of the
    # sandbox-owned state (consent record, admin exception, host-procs file, state dir) is consulted or written.
    from mcp.containment import Containment
    monkeypatch.setattr(mcp_service, "effective", lambda conn, server_dir=None: Containment(False, "test host"))

    def fake_host_start(conn):
        import subprocess
        import sys
        env = {**os.environ, **{str(k): str(v) for k, v in (conn.get("env") or {}).items()}}
        # Like the product's host spawn: its own session on POSIX, because HostProcess.kill_tree ends the tree
        # with killpg — without a group of its own the SIGKILL misses, and close() burns the full wait(5) before
        # the fallback kill.
        extra = {"start_new_session": True} if sys.platform != "win32" else {}
        proc = subprocess.Popen([conn["command"], *[str(a) for a in conn.get("args", [])]],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, bufsize=0, **extra)
        from mcp.stdio_client import HostProcess
        return HostProcess(proc)

    monkeypatch.setattr(mcp_service, "host_start", fake_host_start)


def _register(monkeypatch, transport="http", conn_id="mcp-demo", tools=("lookup",), **overrides):
    monkeypatch.setattr(shared, "TOOL_DISPATCH", {})
    monkeypatch.setattr(shared, "TOOLS", [])
    monkeypatch.setattr(shared, "TOOL_STATUS", {})
    monkeypatch.setattr(shared, "SKILL_TOOLS_MAP", {})
    conn = {
        "id": conn_id, "name": "Demo", "transport": transport, "url": "https://demo.example.com/mcp",
        "command": "demo-mcp", "args": [], "env": {},
        "cached_tools": [{"name": t, "description": "d", "input_schema": SCHEMA} for t in tools],
        **overrides,
    }
    manager._register(conn)
    handlers = {t: shared.TOOL_DISPATCH[next(a for a in shared.TOOL_DISPATCH if t in a)] for t in tools}
    return handlers[tools[0]] if len(tools) == 1 else handlers


class Hang:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, tool, arguments):
        self.entered.set()
        self.release.wait(10)
        return "late"


def _client(call):
    client = MagicMock()
    client.call.side_effect = call
    client.in_flight.return_value = 0
    return client


def test_a_call_leaves_a_thin_record_for_its_tab(monkeypatch, sup):
    handler = _register(monkeypatch)
    with patch("mcp.manager._client_for", return_value=_client(lambda t, a: "the secret answer")), \
            patch("mcp.manager._mark_health_result"):
        result = handler(_context_id="tab-1", query="the secret question")
    assert result == {"result": "the secret answer"}
    (record,) = sup.list("tab-1")
    assert record["kind"] == "mcp_call" and record["state"] == "finished"
    assert record["facts"]["server"] == "Demo" and record["facts"]["tool"] == "lookup"
    assert "secret" not in json.dumps(record)


def test_a_tool_error_still_reaches_the_model_as_before(monkeypatch, sup):
    handler = _register(monkeypatch)

    def refuse(tool, arguments):
        raise RuntimeError("auth_error:Demo:token expired")

    with patch("mcp.manager._client_for", return_value=_client(refuse)):
        result = handler(_context_id="tab-1")
    assert result["_mcp_auth_error"] is True and "token expired" in result["error"]


def test_a_call_past_its_budget_tells_the_model_what_is_known(monkeypatch, sup):
    handler = _register(monkeypatch)
    hang = Hang()
    with timeouts.override("mcp", run_ms=150), patch("mcp.manager._client_for", return_value=_client(hang)), \
            patch("mcp.manager._mark_health_result"):
        result = handler(_context_id="tab-1")
    hang.release.set()
    assert "still running" in result["error"] and "may still complete" in result["error"]
    assert result["_mcp_call"]["state"] == "abandoned"
    assert sup.list("tab-1")[0]["state"] == "abandoned"


def test_a_stopped_turn_walks_away_cancels_its_own_request_and_releases_the_process(monkeypatch, sup):
    handler = _register(monkeypatch, transport="stdio")
    hang = Hang()
    client = MagicMock(spec=StdioMCPClient)
    client.in_flight.return_value = 0

    def call(tool, arguments, on_request=None, timeout=None):
        on_request(41)
        return hang(tool, arguments)

    client.call.side_effect = call
    out = {}

    def run():
        token = current_turn.set("turn-1")
        try:
            with patch("mcp.manager._client_for", return_value=client), patch("mcp.manager._mark_health_result"),                     patch("mcp.manager.release_from_pool") as release:
                out["result"] = handler(_context_id="tab-1")
                out["release"] = release
        finally:
            current_turn.reset(token)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert hang.entered.wait(5)
    started = time.monotonic()
    assert len(sup.cancel_turn("turn-1")) == 1
    thread.join(5)
    hang.release.set()
    assert time.monotonic() - started < 2
    assert "stopped" in out["result"]["error"]
    client.cancel_request.assert_called_once_with(41, "stopped")
    out["release"].assert_called_once()
    assert out["release"].call_args.args[1] is client


def test_a_timed_out_stdio_server_is_released_so_the_next_call_starts_fresh(monkeypatch, sup):
    handler = _register(monkeypatch, transport="stdio")
    hang = Hang()
    with timeouts.override("mcp", run_ms=150), patch("mcp.manager._client_for", return_value=_client(hang)), \
            patch("mcp.manager.release_from_pool") as release, patch("mcp.manager._mark_health_result"):
        handler(_context_id="tab-1")
    hang.release.set()
    release.assert_called_once()


def test_a_stdio_server_that_times_out_on_its_own_says_the_call_may_still_have_happened(monkeypatch, sup):
    handler = _register(monkeypatch, transport="stdio")

    def stalled(tool, arguments):
        raise TimeoutError("MCP server did not respond within 30.0s")

    with patch("mcp.manager._client_for", return_value=_client(stalled)), patch("mcp.manager.release_from_pool"):
        result = handler(_context_id="tab-1")
    assert "check before running it again" in result["error"]


def test_audit_suppression_holds_inside_the_worker_so_a_call_is_counted_once(monkeypatch, sup):
    handler = _register(monkeypatch)
    token = turn_telemetry.mcp_audit_suppressed.set(True)
    try:
        with patch("mcp.manager._client_for",
                   return_value=_client(lambda t, a: str(turn_telemetry.mcp_audit_suppressed.get()))):
            assert handler(_context_id="tab-1") == {"result": "True"}
    finally:
        turn_telemetry.mcp_audit_suppressed.reset(token)


def test_the_turn_id_reaches_the_record_when_the_tool_runs_through_to_thread(monkeypatch, sup):
    handler = _register(monkeypatch)

    async def run():
        token = current_turn.set("turn-9")
        try:
            return await asyncio.to_thread(handler, _context_id="tab-1")
        finally:
            current_turn.reset(token)

    with patch("mcp.manager._client_for", return_value=_client(lambda t, a: "ok")):
        assert asyncio.run(run()) == {"result": "ok"}
    assert sup.list("tab-1")[0]["turn_id"] == "turn-9"


def test_a_server_at_its_abandoned_limit_is_marked_unhealthy_and_gets_no_more_calls(monkeypatch, sup):
    handler = _register(monkeypatch)
    hangs = [Hang(), Hang()]
    with timeouts.override("mcp", run_ms=100), patch("mcp.manager._mark_health_result") as mark:
        for hang in hangs:
            with patch("mcp.manager._client_for", return_value=_client(hang)):
                handler(_context_id="tab-1")
        mark.assert_called_once()
        assert mark.call_args.args[0] == "mcp-demo" and mark.call_args.kwargs["ok"] is False

        untouched = _client(lambda t, a: "never sent")
        with patch("mcp.manager._client_for", return_value=untouched):
            refused = handler(_context_id="tab-1")
        untouched.call.assert_not_called()
        assert "no new call was sent" in refused["error"]

        for hang in hangs:
            hang.release.set()
        deadline = time.monotonic() + 5
        while sup.abandoned_count("mcp-demo") and time.monotonic() < deadline:
            time.sleep(0.01)
        with patch("mcp.manager._client_for", return_value=_client(lambda t, a: "ok")):
            assert handler(_context_id="tab-1") == {"result": "ok"}


# ── the stdio cancel notice ─────────────────────────────────────────────────

class _Stdin(io.BytesIO):
    """Fake stdin with main's byte contract: `_write` sends a memoryview of the encoded line, not a str."""


def _stdio_client():
    client = object.__new__(StdioMCPClient)
    client._name = "demo"
    client._cfg = {"name": "demo"}
    client._timeout = 5
    client._next_id = 7
    client._id_lock = threading.Lock()
    client._pending = {}
    client._cancelled = set()
    client._eof = False
    client._queued = 0
    client._queued_lock = threading.Lock()
    client._limit_error = None
    client._stderr_lines = []
    client._stderr_reader = None
    client._proc = MagicMock()
    client._proc.poll.return_value = None
    client._proc.stdin = _Stdin()
    return client


def test_stdio_cancel_names_only_the_request_it_was_given():
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, _, threads = _start_calls(client, 2)
        assert ids == [[7], [8]]
        client.cancel_request(ids[1][0], "stopped")
        client._route(_reply(7, "for a"))
        for thread in threads:
            thread.join(5)
    notices = [json.loads(line) for line in client._proc.stdin.getvalue().decode("utf-8").splitlines()
               if "notifications/cancelled" in line]
    assert notices == [{"jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": 8, "reason": "stopped"}}]


def _reply(request_id, text):
    # bytes: at head the reader pipeline (main's) hands _route raw bytes, not decoded str
    return (json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}]}}) + "\n").encode("utf-8")


def _start_calls(client, count):
    ids = [[] for _ in range(count)]
    outcomes = [{} for _ in range(count)]
    threads = []

    def run(slot):
        try:
            outcomes[slot]["value"] = client.call("lookup", {}, on_request=ids[slot].append)
        except Exception as exc:  # noqa: BLE001 - the test reads what each call ended with
            outcomes[slot]["error"] = exc

    for slot in range(count):
        thread = threading.Thread(target=run, args=(slot,), daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not ids[slot] and time.monotonic() < deadline:
            time.sleep(0.005)
        threads.append(thread)
    return ids, outcomes, threads


def test_each_call_on_a_shared_stdio_process_gets_only_the_reply_with_its_own_id():
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, outcomes, threads = _start_calls(client, 2)
        client._route(_reply(ids[1][0], "for second"))
        client._route(_reply(ids[0][0], "for first"))
        for thread in threads:
            thread.join(5)
    assert [o.get("value") for o in outcomes] == ["for first", "for second"]


def test_abandoning_one_call_leaves_the_other_calls_on_the_same_stdio_process_waiting_for_their_replies():
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, outcomes, threads = _start_calls(client, 2)
        client.cancel_request(ids[0][0], "stopped")
        threads[0].join(5)
        assert not threads[0].is_alive() and "error" in outcomes[0]
        assert threads[1].is_alive() and client.in_flight() == 1
        client._proc.terminate.assert_not_called()
        client._route(_reply(ids[0][0], "too late, nobody is waiting"))
        client._route(_reply(ids[1][0], "still wanted"))
        threads[1].join(5)
    assert outcomes[1] == {"value": "still wanted"}


def test_a_non_json_line_fails_one_waiting_call_and_leaves_the_other_replies_due():
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, outcomes, threads = _start_calls(client, 2)
        client._route(b"not json\n")
        client._route(_reply(ids[1][0], "for second"))
        for thread in threads:
            thread.join(5)
    assert "invalid JSON" in str(outcomes[0]["error"])
    assert outcomes[1] == {"value": "for second"}


def test_an_abandoned_call_does_not_poison_its_sibling_and_a_byte_breach_still_ends_the_session():
    """The two properties of the ported broker together, over per-request mailboxes: an abandoned call shares
    nothing with its sibling, and main's queue cap stays reader-global — bytes nobody reads end the session."""
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, outcomes, threads = _start_calls(client, 2)
        client.cancel_request(ids[0][0], "stopped")
        threads[0].join(5)
        assert "error" in outcomes[0] and threads[1].is_alive()  # sibling unharmed by the abandon
        # The abandoned request's late reply has no mailbox left to wait on it: a shared queue would bury the
        # sibling's answer behind it, mailboxes must not — and its bytes are still unread output.
        pipe = io.BytesIO(_reply(ids[0][0], "z" * (3 * 1024 * 1024)))
        with patch("mcp.stdio_client.MAX_QUEUED_BYTES", 2 * 1024 * 1024):
            client._reader_loop(pipe)
        assert client._limit_error and "2 MiB queue limit" in client._limit_error  # the breach ends the session
        threads[1].join(5)  # every waiter wakes; none is poisoned silently
    # main's order: the limit error is what every waiter reports, not a bare EOF.
    assert "2 MiB queue limit" in str(outcomes[1]["error"])


def test_a_stdio_call_may_run_to_the_mcp_budget_not_the_clients_own_default(sup):
    client = _stdio_client()
    client._timeout = 0.2
    out = {}

    def run():
        with patch("mcp.audit.schedule_mcp_call"):
            out["value"] = manager._supervised_call({"id": "srv", "name": "Demo"}, client, "slow", {}, "tab-1")

    with timeouts.override("mcp", run_ms=3000, teardown_ms=500):
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        assert _wait_for(lambda: client.in_flight() == 1)
        time.sleep(0.6)
        client._route(_reply(7, "answered after 0.6s"))
        thread.join(5)
    assert out == {"value": "answered after 0.6s"}


def test_stopped_stdio_calls_count_against_the_server_until_it_answers_or_the_process_is_replaced(sup):
    client = _stdio_client()
    cfg = {"id": "srv", "name": "Demo"}
    with patch("mcp.audit.schedule_mcp_call"), timeouts.override("mcp", run_ms=100):
        for _ in range(2):
            with pytest.raises(McpAbandoned):
                manager._supervised_call(cfg, client, "hang", {}, "tab-1")
        assert sup.abandoned_count("srv") == 2
        sent = client._proc.stdin.getvalue()
        with pytest.raises(McpDispatchRefused):
            manager._supervised_call(cfg, client, "hang", {}, "tab-1")
        assert client._proc.stdin.getvalue() == sent

        client._route(_reply(7, "late"))
        assert sup.abandoned_count("srv") == 1
        client._wake_waiters(stdio_client._EOF)
        assert sup.abandoned_count("srv") == 0


def test_a_dying_stdio_process_still_wakes_every_call_waiting_on_it():
    client = _stdio_client()
    with patch("mcp.audit.schedule_mcp_call"):
        ids, outcomes, threads = _start_calls(client, 2)
        client._wake_waiters(stdio_client._EOF)
        for thread in threads:
            thread.join(5)
    assert all("subprocess closed stdout" in str(o["error"]) for o in outcomes)


def test_releasing_an_old_process_does_not_evict_the_fresh_one_that_replaced_it():
    cfg = {"command": "demo-mcp", "args": [], "env": {}, "name": "demo"}
    old, fresh = MagicMock(), MagicMock()
    with patch.dict(stdio_client._pool, {stdio_client._pool_key(cfg): fresh}, clear=True):
        stdio_client.release_from_pool(cfg, old)
        assert stdio_client._pool[stdio_client._pool_key(cfg)] is fresh
        stdio_client.release_from_pool(cfg, fresh)
        assert stdio_client._pool == {}
    old.close.assert_called_once()
    fresh.close.assert_called_once()


# ── a real stdio server, no mocks ───────────────────────────────────────────

FAKE_SERVER = os.path.join(os.path.dirname(__file__), "mcp", "fixtures", "fake_mcp_server.py")


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_a_real_stdio_server_that_outlives_its_budget_gets_its_own_cancel_and_a_fresh_process(
        monkeypatch, sup, tmp_path, hermetic_start_seam):
    log = tmp_path / "fake-mcp.log"
    cfg = {"command": sys.executable, "args": [FAKE_SERVER], "env": {"FAKE_MCP_LOG": str(log)}, "name": "Demo"}
    handlers = _register(monkeypatch, transport="stdio", tools=("slow", "pid"), **cfg)
    try:
        first_pid = handlers["pid"](_context_id="tab-1")["result"]

        with timeouts.override("mcp", run_ms=400), patch("mcp.manager._mark_health_result"):
            started = time.monotonic()
            result = handlers["slow"](_context_id="tab-1")
        assert time.monotonic() - started < 5
        assert "still running" in result["error"] and "may still complete" in result["error"]
        assert result["_mcp_call"]["state"] == "abandoned"

        calls = [line.split()[1] for line in log.read_text().splitlines() if line.startswith("call ")]
        assert len(calls) == 1
        assert _wait_for(lambda: f"cancelled {calls[0]}" in log.read_text().splitlines())

        second_pid = handlers["pid"](_context_id="tab-1")["result"]
        assert second_pid != first_pid
    finally:
        stdio_client.release_all_for("mcp-demo")  # the service pool key carries the id, the digest and the host flag


def test_stopping_one_call_on_a_real_stdio_server_does_not_fail_another_call_on_the_same_process(
        monkeypatch, sup, tmp_path, hermetic_start_seam):
    log = tmp_path / "fake-mcp.log"
    cfg = {"command": sys.executable, "args": [FAKE_SERVER], "env": {"FAKE_MCP_LOG": str(log)}, "name": "Demo"}
    handlers = _register(monkeypatch, transport="stdio", tools=("slow", "later", "pid"), **cfg)
    out = {}

    def run(slot, turn):
        token = current_turn.set(turn)
        try:
            out[slot] = handlers[slot](_context_id="tab-1")
        finally:
            current_turn.reset(token)

    try:
        first_pid = handlers["pid"](_context_id="tab-1")["result"]
        with patch("mcp.manager._mark_health_result"):
            slow = threading.Thread(target=run, args=("slow", "turn-slow"), daemon=True)
            later = threading.Thread(target=run, args=("later", "turn-later"), daemon=True)
            slow.start()
            assert _wait_for(lambda: log.exists() and "slow" in log.read_text())
            later.start()
            assert _wait_for(lambda: "later" in log.read_text())
            assert len(sup.cancel_turn("turn-slow")) == 1
            slow.join(5)
            later.join(10)
        assert "stopped" in out["slow"]["error"]
        assert out["later"] == {"result": "answered"}
        assert handlers["pid"](_context_id="tab-1")["result"] == first_pid
    finally:
        stdio_client.release_from_pool(cfg)


def test_stopping_a_stdio_call_does_not_release_the_process_while_another_call_is_in_flight(monkeypatch, sup):
    handler = _register(monkeypatch, transport="stdio")
    hang = Hang()
    client = MagicMock(spec=StdioMCPClient)
    client.in_flight.return_value = 1

    def call(tool, arguments, on_request=None, timeout=None):
        on_request(41)
        return hang(tool, arguments)

    client.call.side_effect = call
    out = {}

    def run():
        token = current_turn.set("turn-1")
        try:
            with patch("mcp.manager._client_for", return_value=client), patch("mcp.manager._mark_health_result"), \
                    patch("mcp.manager.release_from_pool") as release:
                out["result"] = handler(_context_id="tab-1")
                out["release"] = release
        finally:
            current_turn.reset(token)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert hang.entered.wait(5)
    assert len(sup.cancel_turn("turn-1")) == 1
    thread.join(5)
    hang.release.set()
    client.cancel_request.assert_called_once_with(41, "stopped")
    out["release"].assert_not_called()
