import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from llm.subscriptions.copilot import acp

OPTIONS = [
    {"optionId": "opt-allow-once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "opt-allow-always", "name": "Always allow", "kind": "allow_always"},
    {"optionId": "opt-reject-once", "name": "Reject once", "kind": "reject_once"},
    {"optionId": "opt-reject-always", "name": "Always reject", "kind": "reject_always"},
]
TOOL_CALL = {"toolCallId": "call-1", "title": "Run a command", "status": "pending"}


class Wire:
    def __init__(self):
        self.sent = []

    async def __call__(self, message):
        self.sent.append(message)


def _connection(approve=None, handle_notification=None):
    wire = Wire()

    async def never(tool_call):
        raise AssertionError("approval not expected")

    conn = acp.Connection(
        send=wire,
        approve=approve or never,
        on_notification=handle_notification or (lambda method, params: None),
    )
    return conn, wire


def test_request_resolves_with_the_matching_result():
    async def run():
        conn, wire = _connection()
        pending = asyncio.ensure_future(conn.request("initialize", {"protocolVersion": 1}))
        await asyncio.sleep(0)
        request_id = wire.sent[0]["id"]

        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}}).encode())

        assert wire.sent[0]["method"] == "initialize"
        assert await pending == {"ok": True}

    asyncio.run(run())


def test_error_response_raises_an_acp_error():
    async def run():
        conn, wire = _connection()
        pending = asyncio.ensure_future(conn.request("session/new", {}))
        await asyncio.sleep(0)

        await conn.receive(json.dumps({"id": wire.sent[0]["id"], "error": {"code": -32000, "message": "nope"}}).encode())

        with pytest.raises(acp.AcpError) as caught:
            await pending
        assert caught.value.code == -32000

    asyncio.run(run())


def test_notifications_reach_the_handler():
    async def run():
        seen = []
        conn, _ = _connection(handle_notification=lambda method, params: seen.append((method, params)))

        await conn.receive(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                                       "params": {"sessionUpdate": "agent_message_chunk"}}).encode())

        assert seen == [("session/update", {"sessionUpdate": "agent_message_chunk"})]

    asyncio.run(run())


def test_malformed_lines_are_ignored():
    async def run():
        conn, wire = _connection()

        await conn.receive(b"not json at all")
        await conn.receive(b"")

        assert wire.sent == []

    asyncio.run(run())


def test_approved_permission_selects_the_allow_once_option():
    async def run():
        async def approve(tool_call):
            assert tool_call == TOOL_CALL
            return True

        conn, wire = _connection(approve=approve)
        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": "p1", "method": "session/request_permission",
                                       "params": {"sessionId": "s1", "toolCall": TOOL_CALL,
                                                  "options": OPTIONS}}).encode())
        await asyncio.sleep(0.01)

        assert wire.sent[-1] == {"jsonrpc": "2.0", "id": "p1", "result": {
            "outcome": {"outcome": "selected", "optionId": "opt-allow-once"}}}

    asyncio.run(run())


def test_denied_permission_selects_the_reject_once_option():
    async def run():
        async def approve(tool_call):
            return False

        conn, wire = _connection(approve=approve)
        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": "p2", "method": "session/request_permission",
                                       "params": {"sessionId": "s1", "toolCall": TOOL_CALL,
                                                  "options": OPTIONS}}).encode())
        await asyncio.sleep(0.01)

        assert wire.sent[-1]["result"] == {"outcome": {"outcome": "selected", "optionId": "opt-reject-once"}}

    asyncio.run(run())


def test_the_always_options_are_never_chosen():
    always_only = [
        {"optionId": "opt-allow-always", "name": "Always allow", "kind": "allow_always"},
        {"optionId": "opt-reject-always", "name": "Always reject", "kind": "reject_always"},
    ]
    assert acp.permission_outcome(always_only, approved=True) == {"outcome": {"outcome": "cancelled"}}
    assert acp.permission_outcome(always_only, approved=False) == {"outcome": {"outcome": "cancelled"}}


def test_an_approval_error_fails_closed_to_reject():
    async def run():
        async def approve(tool_call):
            raise RuntimeError("card closed")

        conn, wire = _connection(approve=approve)
        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": "p3", "method": "session/request_permission",
                                       "params": {"sessionId": "s1", "toolCall": TOOL_CALL,
                                                  "options": OPTIONS}}).encode())
        await asyncio.sleep(0.01)

        assert wire.sent[-1]["result"] == {"outcome": {"outcome": "selected", "optionId": "opt-reject-once"}}

    asyncio.run(run())


def test_a_permission_with_no_options_is_cancelled():
    assert acp.permission_outcome([], approved=True) == {"outcome": {"outcome": "cancelled"}}


def test_file_and_terminal_requests_from_the_agent_are_refused():
    async def run():
        conn, wire = _connection()
        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": "f1", "method": "fs/read_text_file",
                                       "params": {"path": "C:/secret.txt"}}).encode())
        await asyncio.sleep(0.01)

        assert wire.sent[-1]["id"] == "f1"
        assert wire.sent[-1]["error"]["code"] == -32601

    asyncio.run(run())


def test_cancel_answers_every_pending_permission_as_cancelled():
    async def run():
        async def approve(tool_call):
            await asyncio.sleep(10)
            return True

        conn, wire = _connection(approve=approve)
        await conn.receive(json.dumps({"jsonrpc": "2.0", "id": "p4", "method": "session/request_permission",
                                       "params": {"sessionId": "s1", "toolCall": TOOL_CALL,
                                                  "options": OPTIONS}}).encode())
        await asyncio.sleep(0.01)

        await conn.cancel_pending()

        assert wire.sent[-1] == {"jsonrpc": "2.0", "id": "p4", "result": {"outcome": {"outcome": "cancelled"}}}

    asyncio.run(run())


def test_closing_the_connection_fails_requests_still_waiting():
    async def run():
        conn, _ = _connection()
        pending = asyncio.ensure_future(conn.request("session/prompt", {}))
        await asyncio.sleep(0)

        conn.close()

        with pytest.raises(acp.AcpError):
            await pending

    asyncio.run(run())


def test_a_request_on_a_closed_connection_fails_at_once():
    async def run():
        conn, _ = _connection()
        conn.close()

        with pytest.raises(acp.AcpError):
            await asyncio.wait_for(conn.request("initialize", {}), timeout=1)

    asyncio.run(run())
