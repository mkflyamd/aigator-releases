"""A tool that is still running is not the model going silent.

A tool (the browser can run for minutes) emits no SSE chunk while it works, so the
stream's inter-chunk idle budget used to trip mid-tool, kill the turn, and DISCARD the
model's follow-up once the tool finally returned. The in-flight marker suspends the
watchdog for the length of the tool — bounded by the tool's own timeout, so a genuinely
stuck tool still ends the turn with a clear "stopped waiting on <tool>" message rather
than hanging forever.
"""

import asyncio
import json

import app  # noqa: F401 — importing populates the skill registries at startup
import shared
from routes import chat as chat_module
from agent_loop import (
    is_tool_in_flight,
    register_tool_in_flight_wake,
    tool_in_flight,
    tool_in_flight_max_seconds,
    tool_in_flight_name,
)


def _run_turn(monkeypatch, context_id, *, tool_seconds, tool_cap=None, tool_name="browser_navigate"):
    """Drive the real chat route with a loop whose tool sleeps `tool_seconds`.

    When tool_cap is set the tool declares its own watchdog cap; otherwise the global
    fallback applies. The tool yields a marker so we can assert it ran under the marker.
    """
    import agent_loop

    async def fake_loop(**kwargs):
        cid = kwargs.get("context_id")
        yield f"data: {json.dumps({'tool_call_start': {'id': 'c1', 'name': tool_name}})}\n\n"
        with tool_in_flight(cid, tool_name, max_seconds=tool_cap):
            await asyncio.sleep(tool_seconds)
        yield f"data: {json.dumps({'tool_result': {'id': 'c1', 'status': 'success'}})}\n\n"
        yield f"data: {json.dumps({'text': 'the browser is open'})}\n\n"

    monkeypatch.setattr(agent_loop, "_single_agent_loop", fake_loop)
    monkeypatch.setattr(chat_module, "_classify_skills_via_llm", lambda *a, **k: [])
    monkeypatch.setattr(chat_module, "_load_config", lambda: {"three_agent_mode": False})
    monkeypatch.setattr(chat_module, "_FIRST_TOKEN_TIMEOUT_S", 0.3)
    monkeypatch.setattr(chat_module, "_INTER_CHUNK_TIMEOUT_S", 0.3)
    monkeypatch.setattr(chat_module, "_WATCHDOG_POLL_S", 0.05)

    async def run():
        resp = await chat_module.chat(chat_module.ChatRequest(message="hello", context_id=context_id))
        task_id = json.loads(resp.body)["task_id"]
        await shared.chat_task_store._store[task_id]["asyncio_task"]
        return "".join(shared.chat_task_store._store[task_id]["chunks"])

    return asyncio.run(run())


def test_a_tool_longer_than_the_idle_budget_does_not_stall_the_turn(monkeypatch):
    # Tool runs 3x the inter-chunk budget; without the marker this stalls and the
    # follow-up text is lost.
    out = _run_turn(monkeypatch, "wd-tool-long", tool_seconds=1.0)
    assert '"stalled"' not in out
    assert "the browser is open" in out


def test_a_stuck_tool_ends_with_the_tool_named_not_a_silent_banner(monkeypatch):
    # The tool declares a cap of 0.2 s but then runs 2 s: the watchdog must fire at the
    # tool's cap and the message must name the tool, not say the model "went silent".
    out = _run_turn(monkeypatch, "wd-tool-stuck", tool_seconds=2.0, tool_cap=0.2)
    assert '"stalled"' in out
    assert "stopped waiting on browser_navigate" in out
    # It is the TOOL that overran, never reported as a silent model.
    assert "went quiet" not in out
    assert "didn't start responding" not in out
    # The prompt bar unblocks: exactly one terminal frame reached the buffer.
    assert out.count("data: [DONE]") == 1


def test_a_silent_model_with_no_tool_still_reports_the_model_as_silent(monkeypatch):
    import agent_loop

    async def fake_loop(**kwargs):
        yield f"data: {json.dumps({'tool_call_start': {'id': 'c1', 'name': 'x'}})}\n\n"
        await asyncio.sleep(1.0)  # silence with NO tool in flight
        yield f"data: {json.dumps({'text': 'late'})}\n\n"

    monkeypatch.setattr(agent_loop, "_single_agent_loop", fake_loop)
    monkeypatch.setattr(chat_module, "_classify_skills_via_llm", lambda *a, **k: [])
    monkeypatch.setattr(chat_module, "_load_config", lambda: {"three_agent_mode": False})
    monkeypatch.setattr(chat_module, "_FIRST_TOKEN_TIMEOUT_S", 0.3)
    monkeypatch.setattr(chat_module, "_INTER_CHUNK_TIMEOUT_S", 0.3)
    monkeypatch.setattr(chat_module, "_WATCHDOG_POLL_S", 0.05)

    async def run():
        resp = await chat_module.chat(chat_module.ChatRequest(message="hello", context_id="wd-tool-none"))
        task_id = json.loads(resp.body)["task_id"]
        await shared.chat_task_store._store[task_id]["asyncio_task"]
        return "".join(shared.chat_task_store._store[task_id]["chunks"])

    out = asyncio.run(run())
    assert '"stalled"' in out
    # It is the MODEL that was silent, and the message must say so plainly.
    assert "didn't start responding in time" in out or "went quiet mid-response" in out
    assert "stopped waiting on" not in out


def test_the_marker_is_scoped_nests_and_reports_its_cap():
    assert not is_tool_in_flight("tool-scope")
    with tool_in_flight("tool-scope", "browser_navigate", max_seconds=42):
        assert is_tool_in_flight("tool-scope")
        assert tool_in_flight_name("tool-scope") == "browser_navigate"
        assert tool_in_flight_max_seconds("tool-scope") == 42.0
        with tool_in_flight("tool-scope", "browser_click"):
            assert is_tool_in_flight("tool-scope")
        # Inner scope ended; outer is still in flight.
        assert is_tool_in_flight("tool-scope")
        assert not is_tool_in_flight("tool-other")
    assert not is_tool_in_flight("tool-scope")
    assert tool_in_flight_name("tool-scope") == ""


def test_the_marker_clears_when_the_tool_raises():
    try:
        with tool_in_flight("tool-raise", "browser_navigate", max_seconds=5):
            raise RuntimeError("tool blew up")
    except RuntimeError:
        pass
    assert not is_tool_in_flight("tool-raise")
    assert tool_in_flight_max_seconds("tool-raise") is None


def test_start_and_end_wake_the_watchdog():
    woke = []

    def wake():
        woke.append(1)

    register_tool_in_flight_wake("tool-wake", wake)
    with tool_in_flight("tool-wake", "browser_navigate", max_seconds=5):
        assert woke == [1]  # start notified
    assert woke == [1, 1]  # end notified too — the watchdog must learn the tool finished
