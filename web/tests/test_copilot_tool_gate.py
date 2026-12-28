"""A tool the Copilot CLI calls through Gator's bridge goes through the same approval gate as any other tool."""

import asyncio
import uuid

import browser_agent
import shared
from agent_loop import _make_tool_runner, subscription_turn_tools

TOOL = "test_read_mail"


def _turn(monkeypatch, executed: list):
    monkeypatch.setitem(shared.SKILL_TOOLS_MAP, "email", {TOOL})

    async def fake_execute(name, inputs, **kw):
        executed.append(name)
        return {"messages": [{"subject": "hello"}]}

    run_tool_block, _, _ = _make_tool_runner(
        fake_execute, set(), {}, lambda n, r: None, "__slack_safe__",
        context_id=f"ctx-{uuid.uuid4().hex}", offered_names=frozenset({TOOL}),
    )
    return subscription_turn_tools(run_tool_block)


def _run(coro_factory):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro_factory())
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


async def _answer_first_card(events: asyncio.Queue, granted: bool) -> None:
    evt = await asyncio.wait_for(events.get(), timeout=5)
    assert evt["kind"] == "browser_confirm"
    event, result = browser_agent._pending_confirms[evt["confirm_id"]]
    result.append(granted)
    event.set()


def test_unapproved_bridge_call_is_refused_and_not_executed(monkeypatch):
    executed = []

    async def go():
        turn = _turn(monkeypatch, executed)
        call = asyncio.ensure_future(turn.run(TOOL, {"query": "hello"}))
        await _answer_first_card(turn.events, granted=False)
        return await call

    result = _run(go)

    assert executed == []
    assert result["error"] == "data_source_denied"


def test_approved_bridge_call_runs_and_returns_its_result(monkeypatch):
    executed = []

    async def go():
        turn = _turn(monkeypatch, executed)
        call = asyncio.ensure_future(turn.run(TOOL, {"query": "hello"}))
        await _answer_first_card(turn.events, granted=True)
        return await call

    result = _run(go)

    assert executed == [TOOL]
    assert result["messages"] == [{"subject": "hello"}]


def test_bridge_refuses_tools_only_the_loop_can_run(monkeypatch):
    executed = []

    async def go():
        turn = _turn(monkeypatch, executed)
        return [await turn.run("ask_user", {"question": "?"}), await turn.run("request_skill", {"skill": "x"})]

    results = _run(go)

    assert executed == []
    assert [r["error"] for r in results] == ["tool_unavailable", "tool_unavailable"]
