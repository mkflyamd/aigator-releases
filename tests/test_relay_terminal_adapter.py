"""A relay sender never sees the permission prompt text a terminal agent is waiting on."""

import agent_wake
from relay.core import Refused
from relay.model import pty_endpoint
from relay.terminal_adapter import TerminalAdapter

PROMPT_TEXT = "Command: rm -rf build"


async def test_a_refusal_for_a_waiting_terminal_drops_the_prompt_text(monkeypatch):
    entry = {"pty_id": "b", "title": "Beta", "project_id": "demo", "session_id": ""}
    monkeypatch.setattr(agent_wake, "find_by_pty", lambda pty_id: entry)

    async def waiting(who, target, text, spend_slot):
        raise agent_wake.WakeRefused(
            "not_ready",
            "The agent is waiting for the user to answer a prompt in its terminal.",
            state="asking",
            prompt=PROMPT_TEXT,
        )

    monkeypatch.setattr(agent_wake, "deliver_entry", waiting)
    sender = pty_endpoint("a", "Alpha", "demo")
    target = pty_endpoint("b", "Beta", "demo")
    try:
        await TerminalAdapter().deliver(sender, target, "hi", "submit")
    except Refused as exc:
        assert exc.extra == {"state": "asking"}
        assert PROMPT_TEXT not in str(exc.extra)
    else:
        raise AssertionError("delivery should have been refused")
