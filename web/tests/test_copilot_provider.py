import asyncio
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from llm.subscriptions import make_subscription_provider
from llm.subscriptions.copilot import acp, install
from llm.subscriptions.copilot.provider import CopilotError, CopilotProvider

FAKE = os.path.join(os.path.dirname(__file__), "fake_copilot_acp.py")
SYSTEM = "You are a careful assistant. SYSTEM_MARK"
HISTORY = [{"role": "user", "content": "USER_MARK please"}]


def _provider(tmp_path, approve=None):
    return CopilotProvider({"provider": "copilot"}, argv=[sys.executable, FAKE],
                           approve=approve, cwd=str(tmp_path))


async def _collect(provider, messages, system=""):
    events = []
    async for event in provider.stream_turn("", system, messages, []):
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


def test_the_subscription_registry_builds_the_copilot_provider():
    provider = make_subscription_provider({"provider": "copilot"})

    assert isinstance(provider, CopilotProvider)
    assert provider.supports_vision is False
