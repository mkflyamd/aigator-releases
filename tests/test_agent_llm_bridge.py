"""The local Anthropic-format bridge: auth, translation, and stream shape."""

import json

import pytest
from fastapi.testclient import TestClient

import agent_llm_bridge


class FakeProvider:
    """Scripted stream_turn that records what the bridge asked it to do."""

    def __init__(self, events=None, done=None, error=None):
        self.events = events or []
        self.done = done or {
            "type": "done", "stop_reason": "end_turn", "text": "", "thinking": "",
            "usage": {"input_tokens": 3, "output_tokens": 5},
            "raw_content": {}, "tool_calls": [],
        }
        self.error = error
        self.calls = []

    def normalize_tool_schema(self, tool: dict) -> dict:
        return {"type": "function", "function": {"name": tool["name"], "parameters": tool.get("input_schema", {})}}

    async def stream_turn(self, model, system, messages, tools, max_tokens=8192):
        self.calls.append({
            "model": model, "system": system, "messages": messages,
            "tools": tools, "max_tokens": max_tokens,
        })
        if self.error is not None:
            raise self.error
        for event in self.events:
            yield event
        yield self.done


@pytest.fixture
def harness(monkeypatch):
    import llm.registry

    monkeypatch.setattr(llm.registry, "available_models", lambda: ["m1"])
    state = {"provider": FakeProvider()}
    monkeypatch.setattr(llm.registry, "get_provider", lambda model=None: state["provider"])
    client = TestClient(agent_llm_bridge.app)
    headers = {"x-api-key": agent_llm_bridge.bridge_token()}
    return client, headers, state


def _post(client, headers, body):
    return client.post("/v1/messages", json=body, headers=headers)


def test_rejects_requests_without_the_bridge_token(harness):
    client, _, _ = harness
    r = client.post("/v1/messages", json={"model": "m1", "max_tokens": 8})
    assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"
    r = client.post("/v1/messages", json={"model": "m1"}, headers={"x-api-key": "wrong"})
    assert r.status_code == 401


def test_unknown_model_is_a_not_found_error(harness):
    client, headers, _ = harness
    r = _post(client, headers, {"model": "nope", "max_tokens": 8})
    assert r.status_code == 404 and r.json()["error"]["type"] == "not_found_error"


def test_non_streaming_message_maps_text_usage_and_stop_reason(harness):
    client, headers, state = harness
    state["provider"] = FakeProvider(
        events=[{"type": "text_delta", "text": "Hello"}],
        done={"type": "done", "stop_reason": "max_tokens", "text": "Hello", "thinking": "",
              "usage": {"input_tokens": 7, "output_tokens": 2}, "raw_content": {}, "tool_calls": []},
    )
    r = _post(client, headers, {"model": "m1", "max_tokens": 8, "stream": False,
                                "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    msg = r.json()
    assert msg["type"] == "message" and msg["role"] == "assistant"
    assert msg["content"] == [{"type": "text", "text": "Hello"}]
    assert msg["stop_reason"] == "max_tokens"
    assert msg["usage"] == {"input_tokens": 7, "output_tokens": 2}


def test_streaming_sse_carries_blocks_tool_use_and_done(harness):
    client, headers, state = harness
    state["provider"] = FakeProvider(
        events=[
            {"type": "thinking_delta", "text": "hmm"},
            {"type": "text_delta", "text": "He"},
            {"type": "text_delta", "text": "y"},
            {"type": "tool_call", "id": "tc1", "name": "read_file", "inputs": {"path": "a.py"}},
        ],
        done={"type": "done", "stop_reason": "tool_use", "text": "Hey", "thinking": "hmm",
              "usage": {"input_tokens": 3, "output_tokens": 9}, "raw_content": {}, "tool_calls": []},
    )
    r = _post(client, headers, {"model": "m1", "max_tokens": 8, "stream": True,
                                "system": [{"type": "text", "text": "Be brief"}],
                                "tools": [{"name": "read_file", "description": "d",
                                           "input_schema": {"type": "object"}}],
                                "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    kinds = [json.loads(line[6:])["type"] for line in r.text.splitlines() if line.startswith("data: ")]
    assert kinds[0] == "message_start"
    assert kinds[1] == "content_block_start" and kinds[2] == "content_block_delta"
    assert kinds.count("message_stop") == 1 and kinds[-1] == "message_stop"
    assert kinds.count("content_block_start") == 3  # thinking, text, tool_use
    data_lines = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    tool_start = [d for d in data_lines if d.get("type") == "content_block_start"
                  and d["content_block"]["type"] == "tool_use"][0]
    assert tool_start["content_block"]["name"] == "read_file"
    json_delta = [d for d in data_lines if d.get("type") == "content_block_delta"
                  and d["delta"]["type"] == "input_json_delta"][0]
    assert json.loads(json_delta["delta"]["partial_json"]) == {"path": "a.py"}
    final_delta = [d for d in data_lines if d.get("type") == "message_delta"][0]
    assert final_delta["delta"]["stop_reason"] == "tool_use"
    call = state["provider"].calls[0]
    assert call["system"] == "Be brief"
    assert call["tools"] == [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
    assert call["max_tokens"] == 8


def test_provider_error_surfaces_as_an_sse_error_event(harness):
    client, headers, state = harness
    state["provider"] = FakeProvider(error=RuntimeError("gateway stalled"))
    r = _post(client, headers, {"model": "m1", "max_tokens": 8, "stream": True, "messages": []})
    assert r.status_code == 200
    assert '"type": "error"' in r.text or '"type":"error"' in r.text
    assert "gateway stalled" in r.text


def test_count_tokens_returns_an_estimate(harness):
    client, headers, _ = harness
    r = client.post("/v1/messages/count_tokens", headers=headers,
                    json={"messages": [{"role": "user", "content": "12345678"}]})
    assert r.status_code == 200 and r.json()["input_tokens"] >= 1
