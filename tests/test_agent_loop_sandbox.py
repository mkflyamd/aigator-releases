import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import agent_loop
from agent_loop import _summarize_tool_calls, _tool_event_sse


def test_sandbox_telemetry_is_attached_to_the_tool_call_entry():
    rec = {"run_id": "r1", "skill_id": "", "level": "enforced", "network": False,
           "extra_read": 0, "extra_write": 0, "approval": None}
    tc = SimpleNamespace(name="run_python")
    (entry,) = _summarize_tool_calls([tc], [{"error": None, "stdout": "secret output", "_sandbox_telemetry": rec}])
    assert entry == {"name": "run_python", "success": True, "sandbox": rec}
    (failed,) = _summarize_tool_calls([tc], [{"error": "boom", "_sandbox_telemetry": rec}])
    assert failed["sandbox"] == rec and failed["success"] is False


def test_other_tools_unchanged():
    (entry,) = _summarize_tool_calls([SimpleNamespace(name="x")], [{"result": "ok"}])
    assert entry == {"name": "x", "success": True}


import asyncio

from agent_loop import _make_tool_runner


def _run_python_needing_approval(context_id):
    card = {"request_id": "abc", "read_paths": ["C:/data"], "write_paths": [], "network_hosts": [], "context_id": "tab-1"}

    async def fake_execute(name, inputs, **kw):
        return {"approval_required": True, "request_id": "abc", "_sandbox_approval": card}

    run_tool_block, _, _ = _make_tool_runner(
        fake_execute, set(), {}, lambda n, r: None, "__slack_safe__", context_id=context_id)

    async def go():
        q = asyncio.Queue()
        await run_tool_block(SimpleNamespace(name="run_python", inputs={"code": "1"}, id="c1"), q)
        return [q.get_nowait() for _ in range(q.qsize())]

    loop = asyncio.new_event_loop()
    try:
        return card, loop.run_until_complete(go())
    finally:
        loop.close()
        asyncio.set_event_loop(asyncio.new_event_loop())


def test_runner_emits_sandbox_approval_event():
    card, events = _run_python_needing_approval("tab-1")
    assert {"kind": "sandbox_approval", "data": card} in events


def test_a_run_with_no_chat_shows_no_sandbox_approval_card():
    _, events = _run_python_needing_approval(None)
    assert not [e for e in events if e.get("kind") == "sandbox_approval"]


def test_a_sandbox_approval_card_reaches_the_chat_as_its_own_frame():
    card = {"id": "s-1"}
    frame = _tool_event_sse({"kind": "sandbox_approval", "data": card})
    assert frame == f"data: {json.dumps({'sandbox_approval': card})}\n\n"


class _ToolThenEndProvider:
    context_window = 200_000

    def __init__(self):
        self.called = False

    async def stream_turn(self, model, system, msgs, tools):
        tool_calls = []
        stop = "end_turn"
        if tools and not self.called:
            self.called = True
            tool_calls = [SimpleNamespace(id="c1", name="run_python", inputs={"code": "1"})]
            stop = "tool_use"
        yield {"type": "done", "stop_reason": stop, "text": "", "thinking": "", "usage": {},
               "raw_content": [], "tool_calls": tool_calls}

    def normalize_tool_schema(self, tool):
        return tool

    def build_assistant_message(self, raw_content):
        return {"role": "assistant", "content": raw_content}

    def build_tool_result_message(self, tool_calls, results):
        return {"role": "user", "content": []}


@pytest.mark.parametrize("loop", [agent_loop._single_agent_loop, agent_loop.run_three_agent_loop],
                         ids=["single-agent", "three-agent"])
async def test_a_sandbox_approval_card_reaches_the_chat_through_the_loop(loop):
    card = {"request_id": "abc", "read_paths": ["C:/data"], "write_paths": [], "network_hosts": [], "context_id": "tab-1"}

    async def fake_execute(name, inputs, **kw):
        return {"approval_required": True, "request_id": "abc", "_sandbox_approval": card}

    tools = [{"name": "run_python", "description": "", "input_schema": {"type": "object", "properties": {}}}]
    frames = [f async for f in loop(_ToolThenEndProvider(), "m", "s", [{"role": "user", "content": "hi"}], tools,
                                    fake_execute, set(), {}, lambda *a, **k: None, "safe",
                                    context_id="tab-1")]
    assert f"data: {json.dumps({'sandbox_approval': card})}\n\n" in frames


def _capture_run_python(monkeypatch):
    import shared

    seen = {}

    def fake_run_python(code: str = "", _context_id: str = ""):
        seen["inputs"] = {"code": code, "_context_id": _context_id}
        return {"ok": True}

    monkeypatch.setitem(shared.TOOL_DISPATCH, "run_python", fake_run_python)
    return seen


def test_model_supplied_context_id_never_reaches_tool_without_server_value(monkeypatch):
    import app

    seen = _capture_run_python(monkeypatch)
    asyncio.run(app.execute_tool("run_python", {"code": "1", "_context_id": "victim-tab"}))
    assert seen["inputs"]["_context_id"] == ""


def test_model_supplied_context_id_is_stripped_for_var_keyword_tool_without_server_value(monkeypatch):
    import app
    import shared

    seen = {}

    def tool(**kwargs):
        seen["kwargs"] = kwargs
        return {"ok": True}

    monkeypatch.setitem(shared.TOOL_DISPATCH, "kw_tool", tool)
    asyncio.run(app.execute_tool("kw_tool", {"x": 1, "_context_id": "victim-tab"}))
    assert seen["kwargs"] == {"x": 1}


def test_server_context_id_overwrites_model_supplied_one(monkeypatch):
    import app

    seen = _capture_run_python(monkeypatch)
    asyncio.run(app.execute_tool("run_python", {"code": "1", "_context_id": "victim-tab"}, context_id="tab-1"))
    assert seen["inputs"]["_context_id"] == "tab-1"


class _SideEventProvider(_ToolThenEndProvider):
    def __init__(self, event):
        super().__init__()
        self._event = event

    async def stream_turn(self, model, system, msgs, tools):
        yield {"type": "side", "event": self._event}
        async for event in super().stream_turn(model, system, msgs, tools):
            yield event


@pytest.mark.parametrize("loop", [agent_loop._single_agent_loop, agent_loop.run_three_agent_loop],
                         ids=["single-agent", "three-agent"])
async def test_a_provider_side_approval_card_reaches_the_chat_through_the_loop(loop):
    side = {"kind": "browser_confirm", "confirm_id": "c-9", "action": "Read your mail"}
    expected = _tool_event_sse(side)
    assert expected and "browser_confirm" in expected

    async def fake_execute(name, inputs, **kw):
        return {"ok": True}

    tools = [{"name": "run_python", "description": "", "input_schema": {"type": "object", "properties": {}}}]
    frames = [f async for f in loop(_SideEventProvider(side), "m", "s", [{"role": "user", "content": "hi"}], tools,
                                    fake_execute, set(), {}, lambda *a, **k: None, "safe",
                                    context_id="tab-1")]
    assert expected in frames
