import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx
import pytest

from llm.subscriptions.copilot import bridge

TOOLS = [
    {"name": "read_note", "description": "Read a note",
     "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}}},
]


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app), base_url="http://127.0.0.1")


def _post(client, body, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(bridge.MOUNT_PATH, json=body, headers=headers)


def _rpc(method, params=None, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


@pytest.fixture
def calls():
    return []


@pytest.fixture
def token(calls):
    async def run(name, inputs):
        calls.append((name, inputs))
        return {"note": "text of " + inputs.get("id", "")}

    issued = bridge.issue(TOOLS, run)
    yield issued
    bridge.revoke(issued)


def test_a_request_without_a_token_is_refused(token):
    async def run():
        async with _client() as client:
            return await _post(client, _rpc("tools/list"))

    assert asyncio.run(run()).status_code == 401


def test_a_token_that_was_never_issued_is_refused():
    async def run():
        async with _client() as client:
            return await _post(client, _rpc("tools/list"), token="never-issued")

    assert asyncio.run(run()).status_code == 401


def test_tools_list_offers_only_the_tools_of_this_turn(token):
    async def run():
        async with _client() as client:
            return (await _post(client, _rpc("tools/list"), token=token)).json()

    names = [tool["name"] for tool in asyncio.run(run())["result"]["tools"]]
    assert names == ["read_note"]


def test_a_tool_call_runs_the_named_tool_with_its_inputs(token, calls):
    async def run():
        async with _client() as client:
            return (await _post(client, _rpc("tools/call", {"name": "read_note", "arguments": {"id": "n1"}}),
                                token=token)).json()

    result = asyncio.run(run())["result"]
    assert result["isError"] is False
    assert "text of n1" in result["content"][0]["text"]
    assert calls == [("read_note", {"id": "n1"})]


def test_a_tool_outside_this_turn_never_runs(token, calls):
    async def run():
        async with _client() as client:
            return (await _post(client, _rpc("tools/call", {"name": "delete_all", "arguments": {}}),
                                token=token)).json()

    assert asyncio.run(run())["error"]["code"] == -32602
    assert calls == []


def test_a_revoked_token_is_refused(token):
    bridge.revoke(token)

    async def run():
        async with _client() as client:
            return await _post(client, _rpc("tools/list"), token=token)

    assert asyncio.run(run()).status_code == 401


def test_a_tool_error_is_reported_as_an_error_result():
    async def run_tool(name, inputs):
        return {"error": "tool_not_offered"}

    issued = bridge.issue(TOOLS, run_tool)
    try:
        async def run():
            async with _client() as client:
                return (await _post(client, _rpc("tools/call", {"name": "read_note", "arguments": {}}),
                                    token=issued)).json()

        assert asyncio.run(run())["result"]["isError"] is True
    finally:
        bridge.revoke(issued)


def test_a_crashing_tool_does_not_show_its_own_message():
    async def run_tool(name, inputs):
        raise RuntimeError("C:/private/location")

    issued = bridge.issue(TOOLS, run_tool)
    try:
        async def run():
            async with _client() as client:
                return (await _post(client, _rpc("tools/call", {"name": "read_note", "arguments": {}}),
                                    token=issued)).json()

        result = asyncio.run(run())["result"]
        assert result["isError"] is True
        assert "private" not in result["content"][0]["text"]
    finally:
        bridge.revoke(issued)


def test_initialize_answers_with_the_tools_capability(token):
    async def run():
        async with _client() as client:
            return (await _post(client, _rpc("initialize", {"protocolVersion": "2025-06-18"}),
                                token=token)).json()

    result = asyncio.run(run())["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert "tools" in result["capabilities"]


def test_a_notification_gets_no_body(token):
    async def run():
        async with _client() as client:
            return await _post(client, {"jsonrpc": "2.0", "method": "notifications/initialized"}, token=token)

    assert asyncio.run(run()).status_code == 202


def test_each_turn_gets_its_own_token():
    first = bridge.issue(TOOLS, bridge.no_tools)
    second = bridge.issue(TOOLS, bridge.no_tools)
    try:
        assert first != second
        assert len(first) >= 40
    finally:
        bridge.revoke(first)
        bridge.revoke(second)


def test_the_server_entry_carries_the_token_as_a_bearer_header():
    assert bridge.server_entry("http://127.0.0.1:8000/copilot-mcp", "t0ken") == {
        "type": "http",
        "name": "gator",
        "url": "http://127.0.0.1:8000/copilot-mcp",
        "headers": [{"name": "Authorization", "value": "Bearer t0ken"}],
    }


def test_revoking_a_token_cancels_a_tool_call_still_running():
    started = asyncio.Event()
    finished = []

    async def slow(name, inputs):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            finished.append("cancelled")
            raise
        return {"note": "too late"}

    async def run():
        issued = bridge.issue(TOOLS, slow)
        async with _client() as client:
            pending = asyncio.ensure_future(_post(client, _rpc("tools/call", {"name": "read_note", "arguments": {}}),
                                                  token=issued))
            await asyncio.wait_for(started.wait(), timeout=5)
            bridge.revoke(issued)
            return await asyncio.wait_for(pending, timeout=5)

    response = asyncio.run(run())

    assert response.json()["result"]["isError"] is True
    assert finished == ["cancelled"]


def test_the_real_app_serves_the_bridge_at_both_mount_paths():
    from fastapi.testclient import TestClient

    from app import app as real_app

    async def run(name, inputs):
        return {"note": "text of " + inputs.get("id", "")}

    issued = bridge.issue(TOOLS, run)
    try:
        client = TestClient(real_app, follow_redirects=False)
        headers = {"Authorization": f"Bearer {issued}"}

        unslashed = client.post(bridge.MOUNT_PATH, json=_rpc("tools/list"), headers=headers)
        assert unslashed.status_code == 307
        assert unslashed.headers["location"].endswith(bridge.MOUNT_PATH + "/")

        slashed = client.post(bridge.MOUNT_PATH + "/", json=_rpc("tools/list"), headers=headers)
        assert slashed.status_code == 200
        assert [tool["name"] for tool in slashed.json()["result"]["tools"]] == ["read_note"]
    finally:
        bridge.revoke(issued)


def test_the_advertised_bridge_url_answers_without_a_redirect():
    from urllib.parse import urlparse

    from fastapi.testclient import TestClient

    from app import app as real_app

    path = urlparse(bridge.endpoint()).path
    assert path == bridge.MOUNT_PATH + "/"

    async def run(name, inputs):
        return {}

    client = TestClient(real_app, follow_redirects=False)
    unauthorized = client.post(path, json=_rpc("tools/list"))
    assert unauthorized.status_code == 401

    issued = bridge.issue(TOOLS, run)
    try:
        authorized = client.post(path, json=_rpc("tools/list"), headers={"Authorization": f"Bearer {issued}"})
        assert authorized.status_code == 200
        assert [tool["name"] for tool in authorized.json()["result"]["tools"]] == ["read_note"]
    finally:
        bridge.revoke(issued)


def test_identical_calls_in_flight_share_one_run():
    async def go():
        started, release, runs = asyncio.Event(), asyncio.Event(), []

        async def run(name, inputs):
            runs.append(name)
            started.set()
            await release.wait()
            return {"note": "one"}

        token = bridge.issue(TOOLS, run)
        body = _rpc("tools/call", {"name": "read_note", "arguments": {"id": "n1"}})
        try:
            async with _client() as client:
                first = asyncio.ensure_future(_post(client, body, token=token))
                await started.wait()
                second = asyncio.ensure_future(_post(client, body, token=token))
                await asyncio.sleep(0.05)
                release.set()
                return runs, (await first).json(), (await second).json()
        finally:
            bridge.revoke(token)

    runs, first, second = asyncio.run(go())

    assert runs == ["read_note"]
    assert first["result"] == second["result"]
    assert "one" in first["result"]["content"][0]["text"]
