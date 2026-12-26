"""The approval cards a subscription turn raises reach the chat as SSE, and the turn's tool runner is only set while a step runs."""

import asyncio
import json

import agent_loop
from llm.base import ToolCall
from llm.subscriptions import turn_tools


def _payload(sse: str) -> dict:
    assert sse.startswith("data: ") and sse.endswith("\n\n")
    return json.loads(sse[len("data: "):-2])


def test_the_turn_tools_are_visible_inside_each_step_and_cleared_after():
    seen = []

    async def run_tool_block(call, events):
        return {"ok": call.name}

    async def stream():
        seen.append(turn_tools.current.get())
        yield {"type": "text_delta", "text": "a"}
        seen.append(turn_tools.current.get())
        yield {"type": "text_delta", "text": "b"}

    async def collect():
        return [event async for event in agent_loop._stream_with_turn_tools(stream(), run_tool_block)]

    events = asyncio.run(collect())

    assert [event["text"] for event in events] == ["a", "b"]
    assert all(isinstance(turn, turn_tools.TurnTools) for turn in seen)
    assert turn_tools.current.get() is None


def test_a_subscription_tool_call_goes_through_the_loop_tool_runner():
    calls = []

    async def run_tool_block(call: ToolCall, events):
        calls.append((call.name, call.inputs))
        return {"ok": True}

    turn = agent_loop.subscription_turn_tools(run_tool_block)

    assert asyncio.run(turn.run("read_note", {"id": "n1"})) == {"ok": True}
    assert calls == [("read_note", {"id": "n1"})]


def test_loop_only_tools_are_refused_before_the_runner_sees_them():
    calls = []

    async def run_tool_block(call, events):
        calls.append(call.name)
        return {"ok": True}

    turn = agent_loop.subscription_turn_tools(run_tool_block)

    assert asyncio.run(turn.run("ask_user", {})) == {"error": "tool_unavailable", "tool": "ask_user"}
    assert calls == []


def test_a_status_side_event_becomes_a_status_sse_with_its_start_time():
    payload = _payload(agent_loop._side_event_sse({"kind": "status", "status": "Reading", "started_at": 12.5}))

    assert payload == {"status": "Reading", "started_at": 12.5}


def test_a_tool_result_side_event_keeps_its_call_id_status_and_summary():
    payload = _payload(agent_loop._side_event_sse(
        {"kind": "tool_result", "call_id": "c-1", "status": "done", "summary": "3 notes"}))

    assert payload == {"tool_result": {"call_id": "c-1", "status": "done", "summary": "3 notes"}}


def test_a_browser_confirm_side_event_keeps_only_the_card_fields():
    payload = _payload(agent_loop._side_event_sse({
        "kind": "browser_confirm", "confirm_id": "bc-1", "action": "send", "title": "Send?",
        "allow_label": "Yes", "deny_label": "No", "diagram": "d", "category": "mail", "card": {"x": 1},
        "internal": "dropped",
    }))

    assert set(payload["browser_confirm"]) == {
        "confirm_id", "action", "title", "allow_label", "deny_label", "diagram", "category", "card"}


def test_a_browser_confirm_expiry_side_event_names_the_confirm_id():
    payload = _payload(agent_loop._side_event_sse({"kind": "browser_confirm_expired", "confirm_id": "bc-1"}))

    assert payload == {"browser_confirm_expired": "bc-1"}


def test_an_unknown_side_event_is_not_sent_to_the_chat():
    assert agent_loop._side_event_sse({"kind": "something_else"}) is None
