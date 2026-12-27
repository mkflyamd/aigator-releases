"""The approval cards a subscription turn raises reach the chat as SSE, and the turn's tool runner is only set while a step runs."""

import asyncio
import json

import pytest

import agent_loop
import app  # noqa: F401 — populates registries
from llm.base import ToolCall
from llm.subscriptions import turn_tools

ASK_TOOL = {"name": "ask_user", "description": "ask", "input_schema": {"type": "object", "properties": {}}}
CARD_EVENTS = [
    ({"kind": "pane", "pane": "notes", "data": {"id": 1}}, "pane"),
    ({"kind": "draft", "draft": "mail", "data": {"to": "x"}}, "draft"),
    ({"kind": "jira_target_selection", "data": {"keys": []}}, "jira_target_selection"),
    ({"kind": "availability_grid", "data": {"rows": []}}, "availability_grid"),
    ({"kind": "sandbox_approval", "data": {"id": "s"}}, "sandbox_approval"),
    ({"kind": "github_sso", "data": {"url": "u"}}, "github_sso"),
    ({"kind": "ask_user", "data": {"question": "Which?"}}, "ask_user"),
    ({"kind": "toast", "level": "warn", "message": "m"}, "toast"),
    ({"kind": "browser_hitl", "state": {"on": True}}, "browser_hitl"),
    ({"kind": "files", "files": ["a.txt"]}, "files"),
]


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
    payload = _payload(agent_loop._tool_event_sse({"kind": "status", "status": "Reading", "started_at": 12.5}))

    assert payload == {"status": "Reading", "started_at": 12.5}


def test_a_tool_result_side_event_keeps_its_call_id_status_and_summary():
    payload = _payload(agent_loop._tool_event_sse(
        {"kind": "tool_result", "call_id": "c-1", "status": "done", "summary": "3 notes"}))

    assert payload == {"tool_result": {"call_id": "c-1", "status": "done", "summary": "3 notes"}}


def test_a_browser_confirm_side_event_keeps_only_the_card_fields():
    payload = _payload(agent_loop._tool_event_sse({
        "kind": "browser_confirm", "confirm_id": "bc-1", "action": "send", "title": "Send?",
        "allow_label": "Yes", "deny_label": "No", "diagram": "d", "category": "mail", "card": {"x": 1},
        "internal": "dropped",
    }))

    assert set(payload["browser_confirm"]) == {
        "confirm_id", "action", "title", "allow_label", "deny_label", "diagram", "category", "card"}


def test_a_browser_confirm_expiry_side_event_names_the_confirm_id():
    payload = _payload(agent_loop._tool_event_sse({"kind": "browser_confirm_expired", "confirm_id": "bc-1"}))

    assert payload == {"browser_confirm_expired": "bc-1"}


def test_an_unknown_side_event_is_not_sent_to_the_chat():
    assert agent_loop._tool_event_sse({"kind": "something_else"}) is None


@pytest.mark.parametrize("evt, key", CARD_EVENTS)
def test_each_card_a_subscription_step_raises_reaches_the_chat(evt, key):
    assert key in _payload(agent_loop._tool_event_sse(evt))


def test_cards_raised_inside_a_subscription_step_stream_to_the_chat_in_order():
    async def run_tool_block(call, events):
        return {"ok": True}

    async def stream():
        for evt, _ in CARD_EVENTS:
            yield {"type": "side", "event": evt}

    async def collect():
        return [event async for event in agent_loop._stream_with_turn_tools(stream(), run_tool_block)]

    sse = [agent_loop._tool_event_sse(event["event"]) for event in asyncio.run(collect())]

    assert [next(iter(_payload(chunk))) for chunk in sse] == [key for _, key in CARD_EVENTS]


class _PlanAskingProvider:
    is_subscription = True

    def __init__(self):
        self.calls = 0
        self.tools_seen = []

    async def stream_turn(self, model, system, msgs, tools):
        self.calls += 1
        self.tools_seen.append([tool["name"] for tool in tools])
        yield {
            "type": "done",
            "stop_reason": "tool_use",
            "text": "",
            "usage": {"input_tokens": 5, "output_tokens": 5},
            "tool_calls": [ToolCall("t1", "ask_user", {"question": "Which?"})],
            "raw_content": [{"type": "tool_use", "id": "t1", "name": "ask_user", "input": {"question": "Which?"}}],
        }

    def normalize_tool_schema(self, tool):
        return tool

    def build_assistant_message(self, raw_content):
        return {"role": "assistant", "content": raw_content}

    def build_tool_result_message(self, tool_calls, results):
        return {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tc.id, "content": json.dumps(r)}
                        for tc, r in zip(tool_calls, results)],
        }


SKILL_TOOL = {"name": "request_skill", "description": "skill", "input_schema": {"type": "object", "properties": {}}}


class _EndingProvider:
    def __init__(self, is_subscription):
        self.is_subscription = is_subscription
        self.tools_seen = []

    async def stream_turn(self, model, system, msgs, tools):
        self.tools_seen.append([tool["name"] for tool in tools])
        yield {"type": "done", "stop_reason": "end_turn", "text": "ok", "thinking": "", "usage": {},
               "raw_content": [], "tool_calls": []}

    def normalize_tool_schema(self, tool):
        return tool

    def build_assistant_message(self, raw_content):
        return {"role": "assistant", "content": raw_content}

    def build_tool_result_message(self, tool_calls, results):
        return {"role": "user", "content": []}


@pytest.mark.parametrize("loop", [agent_loop._single_agent_loop, agent_loop.run_three_agent_loop],
                         ids=["single-agent", "three-agent"])
@pytest.mark.parametrize("is_subscription", [True, False], ids=["subscription", "api"])
def test_request_skill_is_offered_only_to_api_providers(loop, is_subscription):
    provider = _EndingProvider(is_subscription)
    msgs = [{"role": "user", "content": "hi"}]

    async def go():
        async for _ in loop(provider, "m", "sys", msgs, [SKILL_TOOL],
                            lambda *a, **k: {}, set(), {}, lambda *a, **k: None, "safe",
                            context_id="tab-1"):
            pass

    asyncio.run(go())

    offered = {name for names in provider.tools_seen for name in names}
    assert ("request_skill" in offered) is (not is_subscription)


def test_a_plan_model_is_not_offered_ask_user_and_no_question_card_is_sent():
    provider = _PlanAskingProvider()
    msgs = [{"role": "user", "content": "schedule it"}]

    async def go():
        out = []
        async for chunk in agent_loop._single_agent_loop(
            provider, "gpt-plan", "sys", msgs, [ASK_TOOL],
            lambda *a, **k: {}, set(), {}, lambda *a, **k: None, "safe", context_id="tab-1",
        ):
            if chunk.startswith("data: {"):
                out.append(json.loads(chunk[6:]))
        return out

    events = asyncio.run(go())

    assert not any("ask_user" in event for event in events)
    assert provider.tools_seen[0] == []
    assert "tool_not_offered" in json.dumps(msgs)
