"""notify_chat: an agent pushes one update to the user's own chat on purpose. Remote only posts the answer to a
turn that a chat message opened; this is the one door for an agent to say something else, and it goes through
the same gates as every other post."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import agent_handoff
import agent_mcp
import agent_suspend
import agent_wake
from relay import settings as relay_settings
from remote import commands, loop as remote_loop, teams_channel
from remote.channel import AutosendOff, ChannelRefused, InboundMessage, PostUncertain
from remote.guard import Guard, NotifyLimiter
from remote.loop import Notifier
from remote.master import Master
from remote.peers import PeerDirectory
from remote.runner import NotifyOutcome, RemoteRunner
from remote.service import RemoteService
from remote.state import State
from tests.test_agent_mcp import bearer, door, launch, rpc  # noqa: F401  (door is a fixture)
from tests.test_remote_peer_replies import answer
from tests.test_remote_peers import FakeGateway, entry
from tests.test_remote_runner import BUDGET, Clock, FakeChannel, FakeHost

FAKE_KEY = "aigator-fake-api-key"
NAMES = {"budget": "Budget Planner"}  # the id is not the name: a post must show the name
PREFIX = f"[{commands.CROC} MergeBrain · Budget Planner]"


@pytest.fixture(autouse=True)
def audit_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    monkeypatch.setattr(agent_handoff, "_configured_api_keys", lambda: [FAKE_KEY])


class Chat(FakeChannel):
    """A fake channel that can end a post the ways a real adapter does."""

    def __init__(self, state, name="teams"):
        super().__init__(state)
        self.name = name
        self.result = "post"
        self.calls = 0

    def post(self, text, reply_to=None):
        self.calls += 1
        if self.result == "autosend_off":
            raise AutosendOff("posting to your own chat is switched off")
        if self.result == "uncertain":
            raise PostUncertain("no answer")
        if self.result == "refused":
            raise ChannelRefused("not the own self-chat")
        return super().post(text, reply_to)


class Desk:
    """One runner per channel over one host, one state file and one listing of the other agents."""

    def __init__(self, tmp_path, *entries, channels=("teams",)):
        self.clock = Clock()
        self.host = FakeHost()
        self.state = State(tmp_path / "state.json")
        self.master = Master(self.state, self.clock)
        self.master.arm()
        self.gateway = FakeGateway(*entries)
        self.runners = {name: self.runner_for(name) for name in channels}
        self.notifier = Notifier(lambda: list(self.runners.values()), clock=self.clock, project_name=NAMES.get)

    def runner_for(self, name):
        channel = Chat(self.state, name)
        service = RemoteService(self.host, default_project=lambda: BUDGET, clock=self.clock, channel=name, state=self.state)
        runner = RemoteRunner(
            channel,
            service,
            Guard(clock=self.clock),
            self.state,
            clock=self.clock,
            stale_seconds=900,
            branch_of=lambda path: "main",
            peers=PeerDirectory(self.gateway, lambda: 30, self.clock),
        )
        runner.sync_enabled(True)
        return runner

    @property
    def runner(self):
        return self.runners["teams"]

    @property
    def channel(self):
        return self.runner._channel

    def chat(self, name):
        return self.runners[name]._channel

    async def notify(self, text="Done.", who=None, wait=11.0):
        """One call, then the clock moves on so the next is not the 10 second case."""
        result = await self.notifier.notify(who or sender(), text)
        self.clock.now += wait
        return result

    async def baselined(self):
        await self.runner.process([InboundMessage(id="100", text="old note", created_at=self.clock.now)])

    async def say(self, text, reply_to=None, seq=[200]):
        seq[0] += 1
        await self.runner.process(
            [InboundMessage(id=str(seq[0]), text=text, created_at=self.clock.now, reply_to=reply_to)]
        )


def sender(title="MergeBrain", **change):
    e = entry(title)
    return {"name": title, "session_id": e["session_id"], "project_id": "budget", "pty_id": e["pty_id"], **change}


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path, entry("MergeBrain"))


@pytest.fixture
def both(tmp_path):
    return Desk(tmp_path, entry("MergeBrain"), channels=("teams", "slack"))


def audit(limit=50):
    return agent_wake.recent_audit(limit)


# ---------------------------------------------------------------- 1. a live agent posts one message


async def test_a_live_agent_posts_one_message_with_its_name_and_project(desk):
    result = await desk.notify("The build is green.")
    assert result.ok and result.status == "posted"
    assert result.channels == {"teams": "posted"}
    (text,) = desk.channel.posted
    assert text.startswith(f"{PREFIX} The build is green.")
    assert commands.is_own_message(text)


async def test_the_post_ends_with_one_hint_line_that_names_the_agent(desk):
    await desk.notify("Pick A or B.")
    (text,) = desk.channel.posted
    last = text.split("\n")[-1]
    assert last.startswith("`@gator/MergeBrain ")
    assert text.count("@gator/") == 1


async def test_the_post_is_a_single_part_even_at_the_size_limit(desk):
    result = await desk.notify("x" * commands.NOTIFY_MAX_CHARS)
    assert result.ok
    assert len(desk.channel.posted) == 1
    assert len(desk.channel.posted[0]) < commands.REPLY_MAX_CHARS


async def test_the_posted_id_is_remembered_so_the_loop_guard_ignores_it(desk):
    await desk.notify()
    assert desk.state.is_own_post("teams", "9000")


async def test_a_tool_call_through_the_door_posts_as_the_calling_agent(door, desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote_loop, "_running", [SimpleNamespace(runner=r) for r in desk.runners.values()])
    monkeypatch.setattr(remote_loop, "_notifier", desk.notifier)
    e = entry("MergeBrain")
    pty, token = launch(door, e["session_id"], project="budget")
    desk.gateway.listed = [{**e, "pty_id": pty}]
    call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": {"message": "Finished."}})
    result = door["client"].post("/", json=call, headers=bearer(token)).json()["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"status": "posted", "channels": {"teams": "posted"}}
    (text,) = desk.channel.posted
    assert text.startswith(f"[{commands.CROC} name-of-{e['session_id']} · Budget Planner] Finished.")


# ---------------------------------------------------------------- 2. when it is not live


async def test_with_the_remote_switch_off_nothing_is_posted_or_queued(desk):
    desk.runner.sync_enabled(False)
    result = await desk.notify()
    assert not result.ok and result.reason == "Remote control is not on."
    assert result.channels == {"teams": "not_live"}
    desk.runner.sync_enabled(True)
    await desk.runner.tick()
    assert desk.channel.posted == [] and desk.channel.calls == 0


async def test_with_the_master_window_closed_nothing_is_posted(desk):
    desk.master.disarm()
    result = await desk.notify()
    assert not result.ok and result.reason == "Remote control is not on."
    assert desk.channel.calls == 0


async def test_after_stopall_nothing_is_posted(desk):
    desk.runner._guard.stop_all()
    result = await desk.notify()
    assert not result.ok and result.reason == "Remote control is not on."
    assert desk.channel.calls == 0


async def test_with_the_gate_off_nothing_is_posted_and_it_is_said_in_words(desk):
    desk.channel.result = "autosend_off"
    result = await desk.notify()
    assert not result.ok and result.channels == {"teams": "autosend_off"}
    assert "switched off" in result.reason
    assert desk.channel.posted == []
    desk.channel.result = "post"
    await desk.runner.tick()
    assert desk.channel.posted == []


async def test_a_closed_chat_window_does_not_stop_it_and_a_post_does_not_open_it(desk):
    assert not desk.runner._window.is_open()
    assert (await desk.notify()).ok
    assert not desk.runner._window.is_open()
    assert desk.runner._asked is None and desk.runner._menu is None


async def test_an_open_chat_window_is_extended_by_a_notify_post(desk):
    await desk.baselined()
    desk.runner._window.open(desk.clock.now)
    desk.clock.now += 300
    result = await desk.notifier.notify(sender(), "Done.")
    assert result.channels == {"teams": "posted"}
    assert desk.state.window("teams")[1] == pytest.approx(desk.clock.now + 30 * 60)


async def test_the_real_adapter_still_checks_the_gate_and_the_recipient(tmp_path, monkeypatch, autosend_gate):
    sent = []
    monkeypatch.setattr(teams_channel, "send_message", lambda chat, content: sent.append(chat) or "m-1")
    d = Desk(tmp_path, entry("MergeBrain"))
    runner = d.runner
    runner._channel = teams_channel.TeamsSelfChat(state=d.state)
    autosend_gate["on"] = False
    assert (await d.notify()).channels == {"teams": "autosend_off"}
    assert sent == []
    autosend_gate["on"] = True
    assert (await d.notify()).channels == {"teams": "posted"}
    runner._channel = teams_channel.TeamsSelfChat(chat_id="19:someone-else", state=d.state)
    assert (await d.notify()).channels == {"teams": "refused"}
    assert sent == [teams_channel.SELF_CHAT_ID]


# ---------------------------------------------------------------- 3. the token


async def test_an_unknown_token_is_refused_before_the_tool_runs(door, monkeypatch):  # noqa: F811
    called = []

    async def spy(*a):
        called.append(a)

    monkeypatch.setattr(remote_loop, "notify", spy)
    launch(door, "sess-a")
    call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": {"message": "hi"}})
    for header in (bearer(FAKE_KEY), {}):
        assert door["client"].post("/", json=call, headers=header).status_code == 401
    assert called == []
    assert audit()[-1]["outcome"] == "unauthorized"


async def test_a_revoked_token_is_refused(door, monkeypatch):  # noqa: F811
    called = []
    monkeypatch.setattr(remote_loop, "notify", lambda *a: called.append(a))
    pty, token = launch(door, "sess-a")
    agent_mcp.revoke(pty)
    call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": {"message": "hi"}})
    assert door["client"].post("/", json=call, headers=bearer(token)).status_code == 401
    assert called == []


async def test_the_sender_is_the_token_holder_whatever_the_arguments_say(door, monkeypatch):  # noqa: F811
    seen = []

    async def spy(who, text):
        seen.append((who, text))
        return remote_loop.NotifyResult(True, "posted", "", {"teams": "posted"})

    monkeypatch.setattr(remote_loop, "notify", spy)
    pty, token = launch(door, "sess-a", project="demo")
    args = {"message": "hi", "session_id": "sess-victim", "pty_id": "someone-else", "sender": "Design head"}
    call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": args})
    door["client"].post("/", json=call, headers=bearer(token))
    ((who, text),) = seen
    assert (who["pty_id"], who["session_id"], who["project_id"], text) == (pty, "sess-a", "demo", "hi")


def test_tools_list_offers_notify_chat_with_only_a_message(door):  # noqa: F811
    _, token = launch(door, "sess-a")
    tools = door["client"].post("/", json=rpc("tools/list"), headers=bearer(token)).json()["result"]["tools"]
    tool = next(t for t in tools if t["name"] == "notify_chat")
    assert tool["inputSchema"]["required"] == ["message"]
    assert set(tool["inputSchema"]["properties"]) == {"message"}


TURN_RULE = "the turn was not opened by a message sent from chat"
POSTED_FOR_YOU = "the answer to a message sent from chat: that answer is posted for you"


def test_the_instructions_say_when_to_notify_and_when_not_to():
    text = agent_mcp.INSTRUCTIONS
    assert "notify_chat" in text and "message_agent" in text and "~/.gator/wake/targets.json" in text
    assert "asked to be kept posted" in text and "blocked" in text and "finished" in text
    assert TURN_RULE in text and "another agent, a scheduled job, background work" in text
    assert POSTED_FOR_YOU in text
    assert "never use it for routine progress" in text.lower()
    assert "told it was started" not in text


def test_the_tool_description_says_the_same_as_the_instructions():
    text = agent_mcp.NOTIFY_TOOL["description"]
    assert "asked to be kept posted" in text and "blocked" in text and "finished" in text
    assert TURN_RULE in text and "another agent, a scheduled job, background work" in text
    assert POSTED_FOR_YOU in text
    assert "never use it for routine progress" in text.lower()
    assert "a few a terminal an hour" in text and "nothing is queued when Remote control is off" in text
    for clause in (agent_mcp.NOTIFY_WHEN, agent_mcp.NOTIFY_NEVER):
        assert clause in text and clause in agent_mcp.INSTRUCTIONS


def test_the_exclusion_is_about_the_turn_so_it_cannot_silence_a_session_just_because_it_was_told_it_came_from_chat():
    for text in (agent_mcp.INSTRUCTIONS, agent_mcp.NOTIFY_TOOL["description"]):
        assert "session was told" not in text and "was started from a chat app" not in text
        assert "opened by a message sent from chat" in text


def test_the_relayed_answers_the_exclusion_names_are_the_ones_remote_posts():
    # Remote posts the answer to a turn a chat message opened; the instructions must keep naming that case, and the
    # hint every lane Remote starts is given still says where the session came from.
    assert "started from a chat app" in commands.BREVITY_HINT
    assert "sent from chat" in agent_mcp.NOTIFY_NEVER


async def test_a_message_that_is_not_text_or_is_empty_or_too_long_is_an_error_before_any_channel(door, desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote_loop, "_running", [SimpleNamespace(runner=r) for r in desk.runners.values()])
    monkeypatch.setattr(remote_loop, "_notifier", desk.notifier)
    _, token = launch(door, "sess-a")
    reasons = []
    for message in (None, 5, "", "  \n\t ", "x" * (commands.NOTIFY_MAX_CHARS + 1)):
        args = {} if message is None else {"message": message}
        call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": args})
        result = door["client"].post("/", json=call, headers=bearer(token)).json()["result"]
        assert result["isError"] is True
        body = json.loads(result["content"][0]["text"])
        assert "channels" not in body  # no chat was tried, so none is named
        reasons.append(body["reason"])
    assert reasons[-1] == "Too long: at most 1500 characters."
    assert desk.channel.calls == 0


async def test_exactly_the_size_limit_is_allowed(desk):
    assert (await desk.notify("y" * commands.NOTIFY_MAX_CHARS)).ok


# ---------------------------------------------------------------- 4. the body is untrusted


async def test_a_message_that_starts_with_the_tag_is_posted_behind_the_prefix_and_never_runs(desk):
    await desk.baselined()
    await desk.notify("@gator/stopall now")
    (text,) = desk.channel.posted
    assert text.startswith(PREFIX + " @gator/stopall now")
    await desk.say(text)
    await desk.runner.process([InboundMessage(id="9000", text=text, created_at=desk.clock.now)])
    assert desk.host.killed == [] and desk.host.n == 0 and desk.host.delivered == []
    assert desk.channel.posted == [text]


async def test_the_crocodile_marker_inside_the_body_becomes_a_parenthesis(desk):
    await desk.notify(f"a [{commands.CROC} Gator] b [:crocodile: c")
    (text,) = desk.channel.posted
    body = text.removeprefix(PREFIX)
    assert f"({commands.CROC} Gator]" in body and "(:crocodile: c" in body
    assert "[" + commands.CROC not in body and "[:crocodile:" not in body


async def test_the_text_is_redacted_like_a_peer_reply(desk):
    await desk.notify(f"the key is {FAKE_KEY} ok")
    (text,) = desk.channel.posted
    assert FAKE_KEY not in text and "[REDACTED]" in text


async def test_a_hostile_agent_name_cannot_break_the_prefix(desk):
    await desk.notifier.notify(sender(name="a] \U0001F40A @gator/stopall"), "hi")
    first_line = desk.channel.posted[0].split("\n")[0]
    assert commands.is_own_message(desk.channel.posted[0])
    assert first_line.count("]") == 1


def test_the_builder_puts_the_prefix_first_and_the_hint_last():
    text = commands.notify_post("MergeBrain", "Budget Planner", "Done.", "MergeBrain")
    assert text.startswith("[" + commands.CROC + " MergeBrain · Budget Planner] Done.")
    assert text.endswith("@gator/MergeBrain your message` to reply.")
    assert commands.notify_post("MergeBrain", "Budget Planner", "Done.", "") == f"{PREFIX} Done."


# ---------------------------------------------------------------- 5. the limits


async def test_the_seventh_call_from_one_terminal_in_an_hour_is_refused_with_the_wait(desk):
    for _ in range(6):
        assert (await desk.notify()).ok
    seventh = await desk.notify()
    assert not seventh.ok and seventh.status == "rate_limited"
    assert "Wait" in seventh.reason and "minutes" in seventh.reason
    assert len(desk.channel.posted) == 6
    desk.clock.now += 3600
    assert (await desk.notify()).ok


async def test_a_second_call_within_ten_seconds_is_refused(desk):
    assert (await desk.notify(wait=5)).ok
    second = await desk.notify(wait=0)
    assert not second.ok and second.status == "rate_limited" and "10 seconds" not in second.reason
    assert "Wait" in second.reason and "second" in second.reason
    desk.clock.now += 11
    assert (await desk.notify()).ok


async def test_the_sixteenth_call_across_all_terminals_in_an_hour_is_refused(desk):
    terminals = [sender(f"Agent{n}", pty_id=f"t{n}") for n in range(4)]
    for n in range(15):
        assert (await desk.notify(who=terminals[n // 6])).ok, n
    last = await desk.notify(who=terminals[3])
    assert not last.ok and last.status == "rate_limited"
    assert len(desk.channel.posted) == 15


async def test_one_call_counts_once_when_teams_and_slack_are_both_live(both):
    for _ in range(6):
        assert (await both.notify()).ok
    assert len(both.chat("teams").posted) == 6 and len(both.chat("slack").posted) == 6
    assert not (await both.notify()).ok


async def test_the_limits_belong_to_the_terminal_not_the_session_name(desk):
    for _ in range(6):
        await desk.notify()
    renamed = sender(name="Another name")
    assert (await desk.notifier.notify(renamed, "hi")).ok is False


async def test_the_limit_check_does_not_hold_up_another_terminal(desk):
    assert (await desk.notify(wait=0)).ok
    assert (await desk.notify(who=sender("Other agent"), wait=0)).ok


# ---------------------------------------------------------------- 6. per-channel results


async def test_one_channel_posted_and_one_refused_succeeds_with_both_results(both):
    both.chat("slack").result = "autosend_off"
    result = await both.notify()
    assert result.ok and result.status == "posted"
    assert result.channels == {"teams": "posted", "slack": "autosend_off"}
    assert result.body() == {"status": "posted", "channels": {"teams": "posted", "slack": "autosend_off"}}


async def test_a_channel_that_is_not_live_is_skipped_and_the_other_posts(both):
    both.runners["slack"].sync_enabled(False)
    result = await both.notify()
    assert result.ok and result.channels == {"teams": "posted", "slack": "not_live"}
    assert both.chat("slack").calls == 0


async def test_all_channels_refusing_is_an_error_naming_each(both):
    both.chat("teams").result = "refused"
    both.chat("slack").result = "autosend_off"
    result = await both.notify()
    assert not result.ok and result.channels == {"teams": "refused", "slack": "autosend_off"}
    assert "Teams" in result.reason and "Slack" in result.reason


async def test_an_uncertain_result_tells_the_agent_not_to_send_it_again(desk):
    desk.channel.result = "uncertain"
    result = await desk.notify()
    assert not result.ok and result.status == "uncertain"
    assert "It may already be in your chat. Do not send it again." in result.reason


async def test_posted_on_one_channel_and_uncertain_on_the_other_succeeds_and_says_so(both):
    both.chat("slack").result = "uncertain"
    result = await both.notify()
    assert result.ok and result.channels == {"teams": "posted", "slack": "uncertain"}


async def test_an_unexpected_adapter_error_is_taken_as_uncertain(desk):
    def boom(text, reply_to=None):
        raise RuntimeError("socket closed")

    desk.channel.post = boom
    assert (await desk.notify()).channels == {"teams": "uncertain"}


async def test_the_runner_returns_a_typed_outcome_for_each_ending(desk):
    runner = desk.runner
    assert await runner.notify_post(f"{PREFIX} a") is NotifyOutcome.POSTED
    for result, outcome in (
        ("autosend_off", NotifyOutcome.AUTOSEND_OFF),
        ("refused", NotifyOutcome.REFUSED),
        ("uncertain", NotifyOutcome.UNCERTAIN),
    ):
        desk.channel.result = result
        assert await runner.notify_post(f"{PREFIX} a") is outcome
    runner.sync_enabled(False)
    assert await runner.notify_post(f"{PREFIX} a") is NotifyOutcome.NOT_LIVE


# ---------------------------------------------------------------- 7. nothing by itself


async def test_a_turn_a_peer_or_a_cron_started_posts_nothing_by_itself(desk):
    desk.host.alive_ids.add("p-merg")
    answer(desk, "working", "")
    answer(desk, "idle", "cron fired and finished", offset=5)
    await desk.runner.tick()
    assert desk.channel.posted == [] and desk.channel.calls == 0


# ---------------------------------------------------------------- 8. the audit log


async def test_every_call_is_audited_with_the_redacted_text_never_the_raw_text(desk):
    await desk.notify(f"password is {FAKE_KEY}")
    (line,) = audit()
    assert line["outcome"] == "posted" and line["sender"] == "MergeBrain"
    assert line["channels"] == {"teams": "posted"}
    assert "[REDACTED]" in line["message"]
    assert FAKE_KEY not in agent_wake.audit_file().read_text(encoding="utf-8")


async def test_a_refusal_is_audited_with_the_redacted_text(desk):
    desk.channel.result = "refused"
    await desk.notify(f"see {FAKE_KEY}")
    (line,) = audit()
    assert line["outcome"] == "not_posted" and line["channels"] == {"teams": "refused"}
    assert "[REDACTED]" in line["message"]
    assert FAKE_KEY not in agent_wake.audit_file().read_text(encoding="utf-8")


async def test_an_invalid_call_is_audited_without_its_raw_text(desk):
    await desk.notify("   ")
    await desk.notify(FAKE_KEY + " " + "x" * commands.NOTIFY_MAX_CHARS)
    (line,) = audit()  # one refusal in a row, whatever the text, is one line with a count
    assert (line["outcome"], line["count"]) == ("invalid", 2)
    assert FAKE_KEY not in agent_wake.audit_file().read_text(encoding="utf-8")


async def test_a_loop_on_one_refusal_writes_one_line_with_a_count(desk):
    desk.runner.sync_enabled(False)
    for _ in range(5):
        await desk.notify("same text", wait=1)
    (line,) = audit()
    assert line["outcome"] == "not_live" and line["count"] == 5


async def test_a_loop_that_hits_the_rate_limit_is_one_coalesced_line_even_though_the_wait_changes(desk):
    for _ in range(6):
        await desk.notify("again")
    for _ in range(4):
        await desk.notify("again", wait=3)
    lines = audit()
    assert [l["outcome"] for l in lines] == ["posted"] * 6 + ["rate_limited"]
    assert lines[-1]["count"] == 4


async def test_a_different_refusal_or_terminal_is_a_new_line(desk):
    desk.runner.sync_enabled(False)
    await desk.notify("one")
    await desk.notify("one", who=sender("Other agent"))
    desk.runner.sync_enabled(True)
    desk.channel.result = "refused"
    await desk.notify("one")
    assert len(audit()) == 3


async def test_a_loop_of_one_refusal_with_changing_text_is_still_one_line(desk):
    desk.runner.sync_enabled(False)
    for n in range(30):
        await desk.notify(f"attempt {n}", wait=1)
    (line,) = audit()
    assert line["outcome"] == "not_live" and line["count"] == 30


async def test_a_refusal_loop_cannot_push_real_lines_out_of_the_trimmed_file(desk):
    await desk.notify("a real update")
    desk.runner.sync_enabled(False)
    for n in range(agent_wake.AUDIT_KEEP + 20):
        await desk.notify(f"attempt {n}", wait=1)
    assert [l["outcome"] for l in audit(limit=10)] == ["posted", "not_live"]


async def test_posted_lines_are_never_coalesced(desk):
    await desk.notify("same")
    await desk.notify("same")
    assert [l["outcome"] for l in audit()] == ["posted", "posted"]


# ---------------------------------------------------------------- 9. a quote-reply goes back to the agent


async def test_a_quote_reply_to_a_notification_reaches_the_agent_that_sent_it(desk):
    await desk.baselined()
    await desk.notify("Which branch?")
    await desk.say("use main", reply_to="9000")
    assert desk.gateway.sent == [("MergeBrain", "use main", "Teams chat")]


async def test_the_typed_hint_reaches_the_agent_too(desk):
    await desk.baselined()
    await desk.notify("Which branch?")
    await desk.say("@gator/MergeBrain use main")
    assert desk.gateway.sent == [("MergeBrain", "use main", "Teams chat")]


async def test_a_remote_started_lane_gets_no_hint_and_its_quote_reply_is_ignored(desk):
    await desk.baselined()
    await desk.say("@gator what is open?")
    assert desk.host.delivered == [("pty-1", "what is open?")]
    desk.runner._window.close()
    lane = sender("Lane", pty_id="pty-1", session_id="vendor-1")
    assert (await desk.notifier.notify(lane, "Done with the task.")).ok
    (text,) = desk.channel.posted
    assert "@gator/" not in text
    await desk.say("thanks", reply_to="9000")
    assert desk.gateway.sent == [] and desk.host.delivered == [("pty-1", "what is open?")]
    assert desk.channel.posted == [text]


async def test_a_sender_with_no_session_id_gets_no_hint_and_its_quote_reply_is_ignored(desk):
    await desk.baselined()
    await desk.notifier.notify(sender(session_id=""), "Hello.")
    (text,) = desk.channel.posted
    assert "@gator/" not in text
    await desk.say("thanks", reply_to="9000")
    assert desk.gateway.sent == []


@pytest.mark.parametrize("title", ["list", "Stop the build", "gator"])
async def test_a_name_that_is_a_command_word_gets_no_hint_but_a_quote_reply_still_works(tmp_path, title):
    d = Desk(tmp_path, entry(title))
    await d.baselined()
    await d.notifier.notify(sender(title), "Ready.")
    (text,) = d.channel.posted
    assert "@gator/" not in text
    await d.say("go", reply_to="9000")
    assert [s[0] for s in d.gateway.sent] == [title]


async def test_a_name_shared_with_another_agent_gets_no_hint(tmp_path):
    first, second = entry("Memory", session_id="aaaaaaaa-1"), entry("Memory", session_id="bbbbbbbb-2")
    d = Desk(tmp_path, first, second)
    await d.notifier.notify(sender("Memory", pty_id=first["pty_id"], session_id=first["session_id"]), "Ready.")
    assert "@gator/" not in d.channel.posted[0]


async def test_an_agent_outside_the_default_project_gets_no_hint(tmp_path):
    d = Desk(tmp_path, entry("MergeBrain", project="other"))
    await d.notifier.notify(sender(), "Ready.")
    assert "@gator/" not in d.channel.posted[0]


async def test_the_prefix_shows_the_project_name_and_never_the_project_id(desk):
    await desk.notify("Done.")
    (text,) = desk.channel.posted
    assert "· Budget Planner]" in text
    assert "budget" not in text.split("\n")[0].replace("Budget Planner", "")


@pytest.mark.parametrize("project_id", ["", "not-a-project"])
async def test_an_id_that_names_no_project_is_no_project_and_is_not_shown(desk, project_id):
    await desk.notifier.notify(sender(project_id=project_id), "Done.")
    (text,) = desk.channel.posted
    assert text.startswith(f"[{commands.CROC} MergeBrain · no project] Done.")
    assert project_id not in text if project_id else True


async def test_a_failed_project_lookup_is_no_project_and_still_posts(tmp_path):
    def broken(project_id):
        raise OSError("config is unreadable")

    d = Desk(tmp_path, entry("MergeBrain"))
    d.notifier = Notifier(lambda: list(d.runners.values()), clock=d.clock, project_name=broken)
    assert (await d.notifier.notify(sender(), "Done.")).ok
    assert d.channel.posted[0].startswith(f"[{commands.CROC} MergeBrain · no project] Done.")


def test_the_real_lookup_reads_the_name_from_the_projects_config(monkeypatch):
    from skills.code_agent import projects

    monkeypatch.setattr(projects, "get_project", lambda key: {"name": "Budget Planner"} if key == "p-1" else None)
    assert remote_loop.lookup_project_name("p-1") == "Budget Planner"
    assert remote_loop.lookup_project_name("p-2") is None


# ---------------------------------------------------------------- 10. races and loops


async def test_two_simultaneous_calls_from_one_terminal_cannot_both_pass_the_ten_second_check(desk):
    first, second = await asyncio.gather(
        desk.notifier.notify(sender(), "one"), desk.notifier.notify(sender(), "two")
    )
    assert sorted([first.ok, second.ok]) == [False, True]
    assert len(desk.channel.posted) == 1


async def test_a_loop_of_uncertain_results_is_throttled(desk):
    desk.channel.result = "uncertain"
    assert (await desk.notify(wait=2)).status == "uncertain"
    assert (await desk.notify(wait=0)).status == "rate_limited"
    desk.clock.now += 11
    for _ in range(5):
        assert (await desk.notify()).status == "uncertain"
    assert (await desk.notify()).status == "rate_limited"
    assert desk.channel.calls == 6


async def test_refusals_that_posted_nothing_do_not_use_up_the_budget(desk):
    desk.channel.result = "refused"
    for _ in range(8):
        assert (await desk.notify(wait=0)).status == "not_posted"
    desk.channel.result = "post"
    assert (await desk.notify()).ok


# ---------------------------------------------------------------- the limiter on its own


def test_the_limiter_reserves_on_admit_and_gives_the_slot_back_on_refund():
    clock = Clock()
    limiter = NotifyLimiter(clock)
    wait, stamp = limiter.admit("t1")
    assert wait == 0 and stamp is not None
    assert limiter.admit("t1")[0] == pytest.approx(10)
    limiter.refund("t1", stamp)
    assert limiter.admit("t1")[0] == 0


def test_the_limiter_waits_for_the_oldest_hour_stamp():
    clock = Clock()
    limiter = NotifyLimiter(clock)
    for _ in range(6):
        assert limiter.admit("t1")[0] == 0
        clock.now += 11
    wait, stamp = limiter.admit("t1")
    assert stamp is None and wait == pytest.approx(3600 - 66)
    assert limiter.admit("t2")[0] == 0


# ---------------------------------------------------------------- a call that breaks or is cancelled


async def test_an_error_before_any_post_gives_the_slot_back_and_is_audited(desk, monkeypatch):
    async def broken(pty_id, session_id):
        raise RuntimeError("listing failed")

    monkeypatch.setattr(desk.runner, "reach", broken)
    result = await desk.notify(wait=0)
    assert not result.ok and result.status == "failed"
    assert [l["outcome"] for l in audit()] == ["failed"]
    monkeypatch.undo()
    assert (await desk.notify(wait=0)).ok  # neither the ten second gap nor the hour budget was spent


async def test_a_cancelled_call_is_audited_and_keeps_its_slot_because_it_may_have_posted(desk, monkeypatch):
    started = asyncio.Event()

    async def hangs(text, peer_session_id=""):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(desk.runner, "notify_post", hangs)
    task = asyncio.create_task(desk.notifier.notify(sender(), "Done."))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (line,) = audit()
    assert line["outcome"] == "uncertain" and line["message"] == "Done."
    assert (await desk.notifier.notify(sender(), "again")).status == "rate_limited"


# ---------------------------------------------------------------- a sender outside the default project


async def test_an_agent_outside_the_default_project_is_still_remembered_for_a_quote_reply(tmp_path):
    other = entry("MergeBrain", project="other")
    d = Desk(tmp_path, other)
    await d.baselined()
    assert await d.runner.reach(other["pty_id"], other["session_id"]) == ("", other["session_id"])
    assert (await d.notifier.notify(sender(), "Ready.")).ok
    assert d.runner._peer_messages["9000"] == other["session_id"]
    d.channel.posted.clear()
    await d.say("go ahead", reply_to="9000")
    # The reply goes to that session, not to the open window or another agent. Only the default project's
    # agents can be messaged, so it is told the agent is not reachable and nothing is delivered.
    assert d.gateway.sent == [] and d.host.delivered == []
    assert [text for text in d.channel.posted if "not running any more" in text]


# ---------------------------------------------------------------- the prefix names the session by its title


async def test_the_prefix_shows_the_session_title_so_sessions_in_one_project_differ(tmp_path):
    first, second = entry("Cancel and rerun", session_id="aaaaaaaa-1"), entry("Fix the flaky test", session_id="bbbbbbbb-2")
    d = Desk(tmp_path, first, second)
    for e, title in ((first, "Cancel and rerun"), (second, "Fix the flaky test")):
        await d.notifier.notify(sender(title, pty_id=e["pty_id"], session_id=e["session_id"]), "Done.")
        d.clock.now += 11
    heads = [text.split("\n")[0] for text in d.channel.posted]
    assert heads == [
        f"[{commands.CROC} Cancel and rerun · Budget Planner] Done.",
        f"[{commands.CROC} Fix the flaky test · Budget Planner] Done.",
    ]


async def test_a_long_multi_line_title_is_one_short_line_and_its_brackets_are_neutralised(desk):
    title = "Fix [the] build\nand more " + "x" * 80
    await desk.notifier.notify(sender(name=title), "Done.")
    (text,) = desk.channel.posted
    prefix = text.split("] ", 1)[0] + "]"
    assert "\n" not in prefix and prefix.count("[") == 1 and prefix.count("]") == 1
    assert "(the)" in prefix and len(prefix) <= commands.NAME_MAX_CHARS + 40
    assert commands.is_own_message(text)


@pytest.mark.parametrize("title", ["Gator", "gator fix", commands.AGENT_LABEL, "Claude: rerun CI", "G\u200bator"])
async def test_a_title_that_could_pass_for_gator_or_remotes_agent_is_marked_as_an_agent(desk, title):
    await desk.notifier.notify(sender(name=title), "Done.")
    first_line = desk.channel.posted[0].split("\n")[0]
    assert " (agent) · Budget Planner]" in first_line


async def test_a_title_that_only_starts_like_the_agent_label_is_left_alone(desk):
    await desk.notifier.notify(sender(name="Clauden pass"), "Done.")
    assert desk.channel.posted[0].startswith(f"[{commands.CROC} Clauden pass · Budget Planner]")


async def test_with_no_title_the_prefix_falls_back_to_the_session_id_then_to_another_agent(door, desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote_loop, "_running", [SimpleNamespace(runner=r) for r in desk.runners.values()])
    monkeypatch.setattr(remote_loop, "_notifier", desk.notifier)
    monkeypatch.setattr(agent_wake, "title_of", lambda *a: "")
    e = entry("MergeBrain")
    pty, token = launch(door, e["session_id"], project="budget")
    desk.gateway.listed = [{**e, "pty_id": pty}]
    call = rpc("tools/call", {"name": agent_mcp.NOTIFY_TOOL_NAME, "arguments": {"message": "Finished."}})
    assert door["client"].post("/", json=call, headers=bearer(token)).json()["result"]["isError"] is False
    assert desk.channel.posted[0].startswith(f"[{commands.CROC} {e['session_id'][:8]} · Budget Planner] Finished.")
    await desk.notifier.notify(sender(name=""), "Again.")
    assert desk.channel.posted[-1].startswith(f"[{commands.CROC} another agent · Budget Planner] Again.")
