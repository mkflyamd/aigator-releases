import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx
import pytest

from llm.subscriptions import make_subscription_provider, manager, outcomes, turn_tools
from llm.subscriptions.copilot import acp, bridge, install, signin
from llm.subscriptions.copilot import provider as copilot_provider
from llm.subscriptions.copilot.provider import CopilotError, CopilotProvider

FAKE = os.path.join(os.path.dirname(__file__), "fake_copilot_acp.py")
SYSTEM = "You are a careful assistant. SYSTEM_MARK"
HISTORY = [{"role": "user", "content": "USER_MARK please"}]


TOOLS = [{"name": "read_note", "description": "Read a note",
          "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}}}]
BRIDGE_URL = "http://127.0.0.1:9/copilot-mcp"


def _provider(tmp_path, approve=None, argv=None, bridge_url=None):
    return CopilotProvider({"provider": "copilot"}, argv=argv or [sys.executable, FAKE],
                           approve=approve, cwd=str(tmp_path), bridge_url=bridge_url)


async def _collect(provider, messages, system="", tools=()):
    events = []
    async for event in provider.stream_turn("", system, messages, list(tools)):
        events.append(event)
    return events


def _done(events):
    return [event for event in events if event["type"] == "done"][-1]


def _alive(pid: int) -> bool:
    if os.name == "nt":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True, check=False).stdout
        return str(pid) in listing
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_text_streams_as_deltas_then_a_done_event(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), HISTORY))

    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["Hello", " world"]
    done = _done(events)
    assert done["text"] == "Hello world"
    assert done["stop_reason"] == "end_turn"
    assert done["tool_calls"] == []
    assert done["raw_content"] == [{"type": "text", "text": "Hello world"}]


def test_the_system_text_and_history_go_into_the_prompt(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), HISTORY + [{"role": "user", "content": "ECHO me"}],
                                  system=SYSTEM))

    text = _done(events)["text"]
    assert "SYSTEM_MARK" in text
    assert "USER_MARK please" in text
    assert "ECHO me" in text


def test_an_approved_permission_request_selects_allow_once(tmp_path):
    seen = []

    async def approve(tool_call):
        seen.append(tool_call["toolCallId"])
        return True

    events = asyncio.run(_collect(_provider(tmp_path, approve=approve),
                                  [{"role": "user", "content": "PERMISSION"}]))

    assert seen == ["t-1"]
    assert _done(events)["text"] == 'outcome {"outcome": "selected", "optionId": "a1"}'


def test_a_permission_request_is_rejected_when_no_approval_is_given(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "PERMISSION"}]))

    assert _done(events)["text"] == 'outcome {"outcome": "selected", "optionId": "r1"}'


def test_stdout_noise_from_the_cli_is_ignored(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "NOISE"}]))

    assert _done(events)["text"] == "Hello world"


def test_github_tokens_never_reach_the_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "aigator-fake-api-key")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "aigator-fake-api-key")

    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "ENV"}]))

    assert "TOKEN" not in _done(events)["text"]


def test_a_cli_error_is_reported_without_its_text(tmp_path):
    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "FAIL"}]))

    assert caught.value.kind == "failed"
    assert "model unavailable" not in str(caught.value)


def test_closing_the_stream_early_stops_the_cli(tmp_path):
    async def run():
        stream = _provider(tmp_path).stream_turn("", "", [{"role": "user", "content": "PARTIAL"}], [])
        first = await stream.__anext__()
        await asyncio.wait_for(stream.aclose(), timeout=20)
        return first

    first = asyncio.run(run())

    pid = int(first["text"].split()[1])
    deadline = time.monotonic() + 15
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


def test_a_missing_cli_is_reported_as_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "find_binary", lambda: None)
    provider = CopilotProvider({"provider": "copilot"}, cwd=str(tmp_path))

    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(provider, HISTORY))

    assert caught.value.kind == "not_installed"


def test_simple_complete_returns_the_reply_text(tmp_path):
    assert _provider(tmp_path).simple_complete("hi") == "Hello world"


def _served_bridge_servers(events):
    text = _done(events)["text"]
    return json.loads(text[len("mcp "):])


def test_the_cli_is_handed_the_bridge_with_a_token_for_this_turn(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path, bridge_url=BRIDGE_URL),
                                  [{"role": "user", "content": "MCP"}], tools=TOOLS))

    servers = _served_bridge_servers(events)
    assert [server["url"] for server in servers] == [BRIDGE_URL]
    header = servers[0]["headers"][0]
    assert header["name"] == "Authorization"
    token = header["value"][len("Bearer "):]
    assert len(token) >= 40
    assert _bridge_refuses(token)


def test_the_bridge_token_is_revoked_when_the_turn_ends(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path, bridge_url=BRIDGE_URL),
                                  [{"role": "user", "content": "MCP"}], tools=TOOLS))

    token = _served_bridge_servers(events)[0]["headers"][0]["value"][len("Bearer "):]
    assert _bridge_refuses(token)


def test_a_turn_without_tools_gets_no_bridge(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path, bridge_url=BRIDGE_URL),
                                  [{"role": "user", "content": "MCP"}]))

    assert _served_bridge_servers(events) == []


def test_a_cli_without_http_mcp_support_gets_no_bridge(tmp_path):
    provider = _provider(tmp_path, argv=[sys.executable, FAKE, "--no-http"], bridge_url=BRIDGE_URL)

    events = asyncio.run(_collect(provider, [{"role": "user", "content": "MCP"}], tools=TOOLS))

    assert _served_bridge_servers(events) == []


def _bridge_refuses(token: str) -> bool:
    async def ask():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app),
                                     base_url="http://127.0.0.1") as client:
            response = await client.post(bridge.MOUNT_PATH, json={"jsonrpc": "2.0", "id": 1,
                                                                  "method": "tools/list"},
                                         headers={"Authorization": f"Bearer {token}"})
            return response.status_code == 401

    return asyncio.run(ask())


def test_the_subscription_registry_builds_the_copilot_provider():
    provider = make_subscription_provider({"provider": "copilot"})

    assert isinstance(provider, CopilotProvider)
    assert provider.supports_vision is False


def test_side_events_from_the_turn_reach_the_stream(tmp_path):
    from llm.subscriptions import turn_tools

    async def run():
        events = asyncio.Queue()
        await events.put({"kind": "status", "status": "Checking mail"})
        token = turn_tools.current.set(turn_tools.TurnTools(run=None, events=events))
        try:
            return await _collect(_provider(tmp_path), [{"role": "user", "content": "HI"}])
        finally:
            turn_tools.current.reset(token)

    stream = asyncio.run(run())

    assert {"type": "side", "event": {"kind": "status", "status": "Checking mail"}} in stream
    assert _done(stream)["text"]


def test_a_sign_in_error_from_the_cli_asks_the_user_to_sign_in_again(tmp_path):
    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "SIGNIN"}]))

    assert caught.value.kind == "sign_in_required"
    assert "sign in" in str(caught.value).lower()
    assert "Authentication required" not in str(caught.value)


def test_a_signed_out_cli_shows_signed_out_until_a_turn_works(tmp_path, monkeypatch):
    outcomes.reset()
    monkeypatch.setattr(install, "find_binary", lambda: "copilot")
    signin.record()

    with pytest.raises(CopilotError):
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "SIGNIN"}]))
    assert manager.copilot_state()["state"] == manager.SIGNED_OUT

    asyncio.run(_collect(_provider(tmp_path), HISTORY))
    assert manager.copilot_state()["state"] == manager.READY
    outcomes.reset()


def test_a_failed_cli_turn_logs_its_stderr_with_secrets_removed(tmp_path, caplog):
    caplog.set_level(logging.WARNING)

    with pytest.raises(CopilotError):
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "STDERR FAIL"}]))

    assert "startup note" in caplog.text
    assert "aigator-fake-api-key" not in caplog.text
    assert "Bearer [redacted]" in caplog.text


def test_a_cli_that_never_answers_the_handshake_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_provider, "_HANDSHAKE_SECONDS", 0.5)
    silent = [sys.executable, "-c", "import time; time.sleep(60)"]

    started = time.monotonic()
    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(_provider(tmp_path, argv=silent), HISTORY))

    assert caught.value.kind == "failed"
    assert time.monotonic() - started < 20


def test_a_cli_that_goes_silent_mid_turn_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_provider, "_IDLE_SECONDS", 0.5)

    started = time.monotonic()
    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "HANG"}]))

    assert caught.value.kind == "failed"
    assert time.monotonic() - started < 20


def test_a_permission_request_for_a_granted_bridge_tool_is_approved(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "BRIDGE_PERMISSION"}],
                                  tools=TOOLS))

    assert _done(events)["text"] == 'outcome {"outcome": "selected", "optionId": "a1"}'


def test_a_permission_request_for_a_built_in_tool_is_rejected_even_with_bridge_tools(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "PERMISSION"}], tools=TOOLS))

    assert _done(events)["text"] == 'outcome {"outcome": "selected", "optionId": "r1"}'


def test_a_shell_command_that_names_a_granted_tool_is_rejected(tmp_path):
    events = asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "PERMISSION_SHELL"}],
                                  tools=TOOLS))

    assert _done(events)["text"] == 'outcome {"outcome": "selected", "optionId": "r1"}'


@pytest.mark.parametrize("title, kind", [
    ("Set-Content -Path read_note.txt -Value 1", "execute"),
    ("read_note", "execute"),
    ("Run the read_note helper", "other"),
    ("Create file", "edit"),
])
def test_only_the_exact_name_of_a_granted_tool_is_approved(title, kind):
    approve = copilot_provider._approve_granted(["read_note"])

    assert asyncio.run(approve({"title": title, "kind": kind})) is False
    assert asyncio.run(approve({"title": "read_note", "kind": "other"})) is True


def test_a_tool_that_outlasts_the_idle_limit_does_not_end_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_provider, "_IDLE_SECONDS", 1.0)

    async def run(name, inputs):
        await asyncio.sleep(2.0)
        return {"note": "slow"}

    async def go():
        turn = turn_tools.TurnTools(run=run, events=asyncio.Queue())
        marker = turn_tools.current.set(turn)
        call = None
        events = []
        try:
            async for event in _provider(tmp_path, bridge_url=BRIDGE_URL).stream_turn(
                    "", "", [{"role": "user", "content": "QUIET"}], TOOLS):
                events.append(event)
                if call is None and event["type"] == "text_delta":
                    token = json.loads(event["text"][len("mcp "):])[0]["headers"][0]["value"][len("Bearer "):]
                    call = asyncio.ensure_future(_call_bridge(token, "read_note", {}))
            return events, await call
        finally:
            turn_tools.current.reset(marker)

    events, reply = asyncio.run(go())

    assert _done(events)["text"].endswith("after the tool")
    assert json.loads(reply["result"]["content"][0]["text"]) == {"note": "slow"}


def test_a_tool_that_finishes_as_the_idle_window_closes_does_not_end_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot_provider, "_IDLE_SECONDS", 1.5)
    real_wait_for = asyncio.wait_for

    async def go():
        window_closed = asyncio.Event()

        async def wait_for(awaitable, timeout):
            try:
                return await real_wait_for(awaitable, timeout)
            except asyncio.TimeoutError:
                if timeout == 1.5 and not window_closed.is_set():
                    window_closed.set()
                    await asyncio.sleep(0.2)  # the tool finishes before the provider looks
                raise

        async def run(name, inputs):
            await window_closed.wait()
            return {"note": "slow"}

        monkeypatch.setattr(copilot_provider.asyncio, "wait_for", wait_for)
        marker = turn_tools.current.set(turn_tools.TurnTools(run=run, events=asyncio.Queue()))
        call = None
        events = []
        try:
            async for event in _provider(tmp_path, bridge_url=BRIDGE_URL).stream_turn(
                    "", "", [{"role": "user", "content": "QUIET"}], TOOLS):
                events.append(event)
                if call is None and event["type"] == "text_delta":
                    token = json.loads(event["text"][len("mcp "):])[0]["headers"][0]["value"][len("Bearer "):]
                    call = asyncio.ensure_future(_call_bridge(token, "read_note", {}))
            await call
            return events
        finally:
            turn_tools.current.reset(marker)

    assert _done(asyncio.run(go()))["text"].endswith("after the tool")


async def _call_bridge(token: str, name: str, arguments: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bridge.app), base_url="http://127.0.0.1") as client:
        response = await client.post(bridge.MOUNT_PATH, json=body, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return response.json()


def test_a_bridge_tool_call_during_the_turn_runs_the_turn_tools_runner(tmp_path):
    calls = []

    async def run(name, inputs):
        calls.append((name, inputs))
        return {"note": "text of " + inputs["id"]}

    async def go():
        turn = turn_tools.TurnTools(run=run, events=asyncio.Queue())
        marker = turn_tools.current.set(turn)
        seen = {}
        try:
            async for event in _provider(tmp_path, bridge_url=BRIDGE_URL).stream_turn(
                    "", "", [{"role": "user", "content": "MCP"}], TOOLS):
                if "token" not in seen and event["type"] == "text_delta" and event["text"].startswith("mcp "):
                    seen["token"] = json.loads(event["text"][len("mcp "):])[0]["headers"][0]["value"][len("Bearer "):]
                    seen["reply"] = await _call_bridge(seen["token"], "read_note", {"id": "n1"})
        finally:
            turn_tools.current.reset(marker)
        return seen

    seen = asyncio.run(go())

    assert calls == [("read_note", {"id": "n1"})]
    assert json.loads(seen["reply"]["result"]["content"][0]["text"]) == {"note": "text of n1"}
    assert _bridge_refuses(seen["token"])


def test_a_cli_that_has_already_exited_is_not_signalled_again(tmp_path, monkeypatch):
    signalled = []
    monkeypatch.setattr(copilot_provider.launch, "kill_tree", lambda pid: signalled.append(pid))

    asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "Hello"}]))

    assert signalled == []


def test_a_fine_grained_github_token_is_redacted_from_the_logged_cli_output():
    line = "auth failed for github_pat_aigator-fake-api-key"

    assert "aigator" not in copilot_provider._redacted(line)
    assert "[redacted]" in copilot_provider._redacted(line)


def test_a_github_policy_refusal_is_reported_as_blocked_not_as_signed_out(tmp_path, monkeypatch):
    outcomes.reset()
    monkeypatch.setattr(install, "find_binary", lambda: "copilot")
    signin.record()

    with pytest.raises(CopilotError) as caught:
        asyncio.run(_collect(_provider(tmp_path), [{"role": "user", "content": "BLOCKED"}]))

    assert caught.value.kind == "blocked"
    assert "blocking" in str(caught.value)
    assert manager.copilot_state()["state"] == manager.BLOCKED
    outcomes.reset()


def test_a_refused_model_list_marks_copilot_blocked_until_a_list_works(tmp_path, monkeypatch):
    outcomes.reset()
    monkeypatch.setattr(install, "find_binary", lambda: "copilot")
    signin.record()
    real = copilot_provider.list_models
    argv = [sys.executable, FAKE, "--blocked"]
    monkeypatch.setattr(copilot_provider, "list_models", lambda: real(argv, str(tmp_path)))

    assert manager.copilot_models() == []
    assert manager.copilot_state()["state"] == manager.BLOCKED

    argv[-1] = "--offer-models"
    assert manager.copilot_models()
    assert manager.copilot_state()["state"] == manager.READY
    outcomes.reset()


def _on_selector_loop(coroutine):
    # uvicorn --reload gives Windows this loop, which cannot start asyncio subprocesses.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(coroutine)


def test_a_turn_works_on_the_loop_a_reloading_server_uses(tmp_path):
    events = _on_selector_loop(_collect(_provider(tmp_path), HISTORY))

    assert _done(events)["text"] == "Hello world"


def test_models_can_be_listed_on_the_loop_a_reloading_server_uses(tmp_path):
    listed = _on_selector_loop(copilot_provider.list_models([sys.executable, FAKE, "--offer-models"], str(tmp_path)))

    assert [model["id"] for model in listed] == ["gpt-6-luna", "claude-sonnet-5.5"]
