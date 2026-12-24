import asyncio

import pytest

from remote import commands
from remote.channel import ChannelRefused, InboundMessage
from remote.guard import Guard
from remote.master import Master
from remote.runner import RemoteRunner
from remote.service import PROMPT_GRACE_SECONDS, RemoteService
from remote.session_host import OPEN_ELSEWHERE_MESSAGE, Declined, HostError, HostSession, OpenElsewhere, Project, StalePrompt
from remote.state import State


class ProcessExit(BaseException):
    """What a process exit looks like to the runner: it is not an Exception."""


class FakeHost:
    restore_fails = False

    def __init__(self):
        self.n = 0
        self.restorable = []
        self.spawn_labels = []
        self.alive_ids = set()
        self.states = {}
        self.last = {}
        self.prompts = {}
        self.typed = []
        self.delivered = []
        self.killed = []
        self.crash_on_deliver = False
        self.exit_on_deliver = False
        self.fail_kill = set()
        self.sleeping_ids = set()
        self.woken = []
        self.wake_error = None
        self.wake_gate = None
        self.saved_ids = set()
        self.woke_with = []
        self.unreachable = False
        self.suspend_on_deliver = False
        self.elsewhere = {}

    async def spawn(self, project, labels=None):
        self.spawn_labels.append(labels)
        self.n += 1
        pty = f"pty-{self.n}"
        self.alive_ids.add(pty)
        return HostSession(pty_id=pty, vendor_session_id=f"vendor-{self.n}")

    async def restore(self, channel):
        if self.restore_fails:
            raise HostError("The terminal host did not answer.")
        return list(self.restorable)

    async def deliver(self, pty_id, text, proceed=None):
        if proceed is not None and not proceed():
            raise Declined("Remote control turned off before the message was typed.")
        if self.exit_on_deliver:
            raise ProcessExit()
        if self.crash_on_deliver:
            raise RuntimeError("boom")
        if self.suspend_on_deliver:
            self.suspend(pty_id)
            raise HostError("The session exited before it was ready.")
        self.delivered.append((pty_id, text))

    async def alive(self, pty_id):
        if self.unreachable:
            raise HostError("The terminal host did not answer.")
        return pty_id in self.alive_ids

    async def kill(self, pty_id):
        if pty_id in self.fail_kill:
            raise HostError("The terminal could not be closed.")
        self.killed.append(pty_id)
        self.alive_ids.discard(pty_id)
        self.sleeping_ids.discard(pty_id)

    async def sleeping(self, pty_id):
        return pty_id in self.sleeping_ids

    async def saved(self, project, vendor_session_id):
        return vendor_session_id in self.saved_ids

    async def open_elsewhere(self, pty_id, project, vendor_session_id):
        if self.unreachable:
            raise HostError("The terminal host did not answer.")
        return self.elsewhere.get(pty_id)

    async def wake(self, pty_id, project, labels, vendor_session_id=None, cancelled=lambda: False):
        self.woken.append((pty_id, project.id, labels))
        self.woke_with.append((vendor_session_id, cancelled))
        if self.wake_gate is not None:
            await self.wake_gate.wait()
        if pty_id in self.elsewhere:
            raise OpenElsewhere(OPEN_ELSEWHERE_MESSAGE)
        if self.wake_error is not None:
            raise self.wake_error
        self.sleeping_ids.discard(pty_id)
        self.alive_ids.add(pty_id)

    def suspend(self, pty_id):
        self.alive_ids.discard(pty_id)
        self.sleeping_ids.add(pty_id)

    async def state(self, pty_id):
        return self.states.get(pty_id)

    async def last_message(self, pty_id):
        return self.last.get(pty_id, "")

    async def last_step(self, pty_id):
        return getattr(self, "steps", {}).get(pty_id, "")

    async def output(self, pty_id, since):
        return ("", since)

    async def prompt(self, pty_id):
        return self.prompts.get(pty_id)

    async def answer(self, pty_id, prompt_id, keys, ends_turn=False):
        shown, state = self.prompts.get(pty_id), self.states.get(pty_id)
        if shown is None or shown.id != prompt_id or not state or state["state"] != "asking":
            raise StalePrompt("That prompt is no longer showing.")
        self.typed.append((pty_id, keys))
        del self.prompts[pty_id]
        if ends_turn:
            self.states[pty_id] = {"state": "idle", "at": state["at"] + 1}


class FakeChannel:
    name = "teams"

    def __init__(self, state):
        self.state = state
        self.posted = []
        self.own = True

    def post(self, text, reply_to=None):
        if not self.own:
            raise ChannelRefused("not the own self-chat")
        message_id = str(9000 + len(self.posted))
        self.posted.append(text)
        self.state.record_post(self.name, message_id)
        return message_id


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


BUDGET = Project(id="budget", name="Budget", repo_path="C:/repo/budget")
OTHER = Project(id="other", name="Other", repo_path="C:/repo/other")
THIRD = Project(id="third", name="Third", repo_path="C:/repo/third")


async def settled(runner):
    """Waits for every background task the runner started (queued sends, reply parts, wakes), so a test reads
    what was typed or posted only after the drains have run."""
    while runner._wakes:
        await asyncio.gather(*list(runner._wakes), return_exceptions=True)
        await asyncio.sleep(0)  # gather over finished tasks never yields, so their discard callbacks would not run


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.clock = Clock()
        self.host = FakeHost()
        self.state = State(tmp_path / "state.json")
        Master(self.state, self.clock).arm()
        self.hint = ""
        self.branch = "main"
        self.terminals = None
        self.build()

    def build(self):
        self.guard = Guard(clock=self.clock)
        self.service = RemoteService(self.host, default_project=lambda: BUDGET, clock=self.clock, channel="teams", state=self.state)
        self.channel = FakeChannel(self.state)
        self.runner = RemoteRunner(
            self.channel,
            self.service,
            self.guard,
            self.state,
            clock=self.clock,
            stale_seconds=900,
            first_prompt_hint=self.hint,
            branch_of=lambda path: self.branch,
            terminals=self.terminals,
        )
        self.runner.sync_enabled(True)

    def restart(self):
        self.state = State(self.tmp / "state.json")
        self.build()

    def msg(self, mid, text, age=0.0):
        return InboundMessage(id=str(mid), text=text, created_at=self.clock.now - age)

    async def feed(self, *msgs):
        await self.runner.process(list(reversed(msgs)))  # the channel returns newest first

    async def settle(self):
        await settled(self.runner)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


async def baselined(w):
    await w.feed(w.msg(100, "old note"))
    return w


async def test_first_run_baselines_without_running_anything(w):
    await w.feed(w.msg(100, "@gator do something"))
    assert w.host.delivered == []
    assert w.channel.posted == []


async def test_first_command_in_a_previously_empty_chat_is_not_swallowed_as_the_baseline(w):
    await w.feed()
    await w.feed(w.msg(101, "@gator first ever"))
    assert w.host.delivered == [("pty-1", "first ever")]


async def test_command_starts_the_default_session_and_says_nothing_until_it_is_slow(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator what is open?"))
    assert w.host.delivered == [("pty-1", "what is open?")]
    assert w.channel.posted == []


async def test_ordinary_notes_are_ignored(w):
    await baselined(w)
    await w.feed(w.msg(101, "buy milk"))
    assert w.host.delivered == []
    assert w.channel.posted == []


async def test_a_message_with_the_gator_prefix_never_triggers_a_command(w):
    await baselined(w)
    await w.feed(w.msg(101, "[\U0001F40A Claude · remote-1] @gator@stopall"))
    await w.feed(w.msg(102, "  [\U0001F40A Gator] @gator do it"))
    assert w.host.delivered == []
    assert w.channel.posted == []
    assert w.guard.armed is True


async def test_a_message_whose_id_gator_recorded_never_triggers_a_command(w):
    await baselined(w)
    w.state.record_post("teams", "101")
    await w.feed(w.msg(101, "@gator do it"))
    assert w.host.delivered == []


async def test_restart_does_not_replay_processed_messages(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator first"))
    assert len(w.host.delivered) == 1
    w.restart()
    await w.feed(w.msg(101, "@gator first"))
    assert len(w.host.delivered) == 1


async def test_a_crash_mid_command_is_not_retried_after_restart(w):
    await baselined(w)
    w.host.crash_on_deliver = True
    await w.feed(w.msg(101, "@gator first"))
    assert any(p.startswith("[\U0001F40A Gator]") for p in w.channel.posted)
    w.host.crash_on_deliver = False
    w.restart()
    await w.feed(w.msg(101, "@gator first"))
    assert w.host.delivered == []


async def test_messages_sent_while_offline_run_once_when_fresh_and_are_skipped_when_stale(w):
    await baselined(w)
    w.restart()
    await w.feed(
        w.msg(101, "@gator stale one", age=16 * 60),
        w.msg(102, "@gator stale two", age=3600),
        w.msg(103, "@gator fresh", age=14 * 60),
    )
    assert w.host.delivered == [("pty-1", "fresh")]
    notice = [p for p in w.channel.posted if "Not sent" in p]
    assert notice == [commands.stale_skipped(2, 900)]


async def test_more_than_20_commands_in_10_minutes_are_rate_limited(w):
    await baselined(w)
    for i in range(21):
        await w.feed(w.msg(101 + i, f"@gator msg {i}"))
    await w.settle()
    assert len(w.host.delivered) == 20
    assert sum("Not sent: too many" in p for p in w.channel.posted) == 21 - 20


async def test_stop_all_still_works_after_the_rate_limit_is_hit(w):
    await baselined(w)
    for i in range(22):
        await w.feed(w.msg(101 + i, f"@gator msg {i}"))
    await w.feed(w.msg(200, "@gator@stopall"))
    assert w.host.killed == ["pty-1"]
    assert w.guard.armed is False


async def test_a_process_exit_right_after_delivery_is_not_replayed_after_restart(w):
    await baselined(w)
    w.host.exit_on_deliver = True
    with pytest.raises(ProcessExit):
        await w.feed(w.msg(101, "@gator first"))
    w.host.exit_on_deliver = False
    w.restart()
    await w.feed(w.msg(101, "@gator first"))
    assert w.host.delivered == []


async def test_a_message_is_stale_only_after_exactly_15_minutes(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator on the limit", age=900))
    assert w.host.delivered == [("pty-1", "on the limit")]
    await w.feed(w.msg(102, "@gator one second over", age=901))
    assert w.host.delivered == [("pty-1", "on the limit")]
    assert commands.stale_skipped(1, 900) in w.channel.posted


async def test_stop_all_stops_sessions_and_disarms(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator one"))
    await w.feed(w.msg(102, "@gator@stopall"))
    assert w.host.killed == ["pty-1"]
    assert w.guard.armed is False
    delivered = len(w.host.delivered)
    await w.feed(w.msg(103, "@gator again"))
    assert len(w.host.delivered) == delivered


async def test_stop_all_survives_a_backend_restart(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator@stopall"))
    w.restart()
    assert w.guard.armed is False
    await w.feed(w.msg(102, "@gator again"))
    assert w.host.delivered == []


async def test_toggling_the_switch_after_a_restart_rearms(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator@stopall"))
    w.restart()
    w.runner.sync_enabled(False)
    w.runner.sync_enabled(True)
    assert w.guard.armed is True


async def test_a_failed_stop_is_reported_by_name_and_keeps_remote_control_armed(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.service.start(OTHER, "b")
    w.host.fail_kill = {"pty-2"}
    await w.feed(w.msg(101, "@gator@stopall"))
    reply = w.channel.posted[-1]
    assert "remote-2" in reply and "still running" in reply
    assert "Stopped every" not in reply
    assert w.guard.armed is True
    w.restart()
    assert w.guard.armed is True


async def test_stop_all_says_how_many_sessions_it_stopped(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.feed(w.msg(101, "@gator@stopall"))
    assert w.channel.posted[-1] == commands.stopped(1)


async def test_rearming_after_stop_all_needs_the_switch_toggled(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator@stopall"))
    w.runner.sync_enabled(True)
    assert w.guard.armed is False
    w.runner.sync_enabled(False)
    w.runner.sync_enabled(True)
    assert w.guard.armed is True


async def test_announce_online(w):
    await w.runner.announce_online()
    assert w.channel.posted == [commands.online()]


async def test_a_post_refused_by_the_channel_does_not_crash_the_runner(w):
    await baselined(w)
    w.channel.own = False
    await w.feed(w.msg(101, "@gator say ok"))
    assert w.channel.posted == []


async def test_named_send_goes_to_that_session(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator first"))
    await w.service.start(OTHER, "second")
    await w.feed(w.msg(102, "@gator remote-2 hello there"))
    await w.settle()
    assert w.host.delivered[-1] == ("pty-2", "hello there")


async def test_default_with_several_live_sessions_is_refused_with_the_list(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.service.start(OTHER, "b")
    await w.feed(w.msg(101, "@gator which one?"))
    assert len(w.host.delivered) == 2
    assert "remote-2" in w.channel.posted[-1]
    assert w.channel.posted[-1].startswith("[🐊 Gator]")


async def test_text_after_a_reserved_word_is_never_a_session_name(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator list"))
    assert w.host.delivered == []
    assert "No remote sessions" in w.channel.posted[-1]


async def test_list_shows_the_count_name_project_and_state_in_words(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator first"))
    await w.feed(w.msg(102, "@gator list"))
    line = w.channel.posted[-1]
    assert line == commands.session_list([("remote-1", "Budget", commands.WORKING, 0.0, "")])
    assert line.startswith("[\U0001F40A Gator] 1 session running:\nWorking:\n1. remote-1 \u00b7 ")
    assert "Next:" not in line


async def test_status_of_an_unknown_name_is_refused(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator status nope"))
    assert "nope" in w.channel.posted[-1]


async def test_stop_by_name(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator first"))
    await w.feed(w.msg(102, "@gator stop remote-1"))
    assert w.host.killed == ["pty-1"]
    assert w.guard.armed is True


async def test_help_replies_with_the_tips_under_a_fresh_prefix(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator help"))
    assert w.channel.posted[-1] == commands.help_text(False, False)
    assert not w.channel.posted[-1].lower().startswith("@gator")


async def test_completed_turn_posts_the_agent_reply(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator what is open?"))
    w.host.states["pty-1"] = {"state": "idle", "at": w.clock.now + 5}
    w.host.last["pty-1"] = "Two files are open."
    await w.runner.tick()
    assert w.channel.posted == ["[\U0001F40A Claude · Budget] Two files are open."]


async def _finish(w, text, state="idle"):
    w.host.states["pty-1"] = {"state": state, "at": w.clock.now + 1}
    w.host.last["pty-1"] = text
    await w.runner.tick()


async def test_a_slow_turn_gets_one_working_message_with_the_branch(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.clock.now += commands.ACK_DELAY_SECONDS - 1
    await w.runner.tick()
    assert w.channel.posted == []
    w.clock.now += 2
    await w.runner.tick()
    await w.runner.tick()
    assert w.channel.posted == [commands.working("remote-1", "main", False, project="Budget")]
    assert "Branch: main" in w.channel.posted[0]


async def test_working_leaves_the_branch_out_when_there_is_none(w):
    w.branch = None
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.clock.now += 20
    await w.runner.tick()
    assert "Branch" not in w.channel.posted[0]


async def test_still_working_is_posted_every_five_minutes_and_names_the_last_step(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.host.steps = {"pty-1": "running tests"}
    for step in (20, 150, 150, 150, 150):
        w.clock.now += step
        await w.runner.tick()
    assert w.channel.posted == [
        commands.working("remote-1", "main", False, project="Budget"),
        commands.progress("remote-1", 320, "running tests", project="Budget"),
        commands.progress("remote-1", 620, "running tests", project="Budget"),
    ]
    assert "Last step: running tests." in w.channel.posted[1]


async def test_done_between_fifteen_seconds_and_a_minute_is_plain_done(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.clock.now += 30
    await w.runner.tick()
    await _finish(w, "All good.")
    assert w.channel.posted[-1] == "[\U0001F40A Claude · Budget] Done.\nAll good."


async def test_done_past_a_minute_says_how_long_it_took(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.clock.now += 20
    await w.runner.tick()
    w.clock.now += 5 * 60
    await _finish(w, "All good.")
    assert w.channel.posted[-1].startswith("[\U0001F40A Claude · Budget] Done in 5 min.\nAll good.")


async def test_a_turn_that_finished_first_never_gets_a_late_working_message(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    await _finish(w, "Quick.")
    w.clock.now += 60
    await w.runner.tick()
    assert w.channel.posted == ["[\U0001F40A Claude · Budget] Quick."]


async def test_a_turn_that_finished_while_not_live_gets_no_still_working_later(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.runner.sync_enabled(False)
    await _finish(w, "Done quietly.")
    w.runner.sync_enabled(True)
    w.clock.now += 400
    await w.runner.tick()
    assert w.channel.posted == []


async def test_a_trailing_question_is_sent_as_waiting_with_the_answers_as_options(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    await _finish(w, "Which one?\n1. Alpha\n2. Beta")
    assert w.channel.posted == [
        "[\U0001F40A Claude · Budget] Waiting for your answer.\nWhich one?\n1. Alpha\n2. Beta\n\nNext:\n• `Alpha`\n• `Beta`"
    ]
    assert w.service.list()[0].waiting is True


async def test_the_first_prompt_of_a_new_session_carries_the_brevity_hint_and_later_ones_do_not(w):
    w.hint = commands.BREVITY_HINT
    w.build()
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    await w.feed(w.msg(102, "@gator again"))
    await w.settle()
    assert w.host.delivered == [("pty-1", f"go\n\n{commands.BREVITY_HINT}"), ("pty-1", "again")]


async def test_a_leading_name_that_is_a_session_routes_to_it(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    await w.feed(w.msg(102, "@remote-1 run the tests"))
    await w.feed(w.msg(103, "@gator @remote-1: and lint"))
    await w.settle()
    assert w.host.delivered == [("pty-1", "go"), ("pty-1", "and lint")]


async def test_a_leading_name_that_is_not_a_session_gets_one_reply_and_is_not_sent(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    await w.feed(w.msg(102, "@gator @ghost hello there"))
    assert w.host.delivered == [("pty-1", "go")]
    assert w.channel.posted == [commands.unknown_mention("ghost", ["remote-1"])]


async def test_a_leading_gator_or_agent_name_is_just_the_request(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator @gator go"))
    await w.feed(w.msg(102, "@gator @claude again"))
    await w.settle()
    assert w.host.delivered == [("pty-1", "go"), ("pty-1", "again")]


async def test_an_email_address_is_not_a_leading_name(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator @ann@example.com hello"))
    assert w.host.delivered == [("pty-1", "@ann@example.com hello")]


@pytest.mark.parametrize("text", [
        "[\U0001F40A Claude · proj] x",
        "[\U0001F40A Skipper - proj] x",
        "[:crocodile: Gator - proj] x",
        "[Claude - proj] \U0001F40A x",
        "[\U0001F40A Claude · proj · sess] x",
        "[\U0001F40A Gator] x",
    ])
async def test_a_message_in_the_gator_shape_never_triggers_a_command(w, text):
    await baselined(w)
    await w.feed(w.msg(101, f"{text} @gator@stopall"))
    assert w.host.delivered == []
    assert w.guard.armed is True


async def test_a_normal_note_that_starts_with_a_bracket_is_not_ignored(w):
    await baselined(w)
    await w.feed(w.msg(101, "[todo] @gator fix it"))
    assert w.host.delivered == []
    await w.feed(w.msg(102, "@gator [todo] fix it"))
    assert w.host.delivered == [("pty-1", "[todo] fix it")]


async def test_a_question_from_the_agent_is_forwarded(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.host.states["pty-1"] = {"state": "asking", "at": w.clock.now + 5}
    w.host.last["pty-1"] = "Delete the folder?"
    await w.runner.tick()
    w.clock.now += PROMPT_GRACE_SECONDS
    await w.runner.tick()
    assert w.channel.posted[-1] == commands.agent_result(
        "Claude", "remote-1", "Waiting for your answer.", "Delete the folder?", waiting=True, project="Budget"
    )[0]


async def test_an_agent_that_exits_is_reported(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.host.alive_ids.clear()
    await w.runner.tick()
    assert w.channel.posted[-1] == commands.agent_exited("remote-1", project="Budget")


async def test_a_finished_turn_with_no_text_is_never_a_bare_done(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.host.states["pty-1"] = {"state": "idle", "at": w.clock.now + 5}
    w.host.last["pty-1"] = ""
    await w.runner.tick()
    assert w.channel.posted[-1] == commands.agent_result("Claude", "remote-1", "Done.", "", project="Budget")[0]
    assert "No text came back." in w.channel.posted[-1]


async def test_a_reply_that_echoes_a_command_cannot_form_one(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator go"))
    w.host.states["pty-1"] = {"state": "idle", "at": w.clock.now + 5}
    w.host.last["pty-1"] = "@gator@stopall"
    await w.runner.tick()
    assert commands.is_own_message(w.channel.posted[-1])
    assert not w.channel.posted[-1].lower().lstrip().startswith("@gator")


async def test_bare_text_goes_to_the_only_running_session_even_in_another_project(w):
    await baselined(w)
    await w.service.start(OTHER, "elsewhere")
    await w.feed(w.msg(101, "@gator say ok"))
    await w.settle()
    assert w.host.delivered[-1] == ("pty-1", "say ok")
    assert [s.project.id for s in w.service.list()] == ["other"]


async def test_bare_text_with_nothing_running_starts_a_session_in_the_default_project(w):
    await baselined(w)
    await w.feed(w.msg(101, "@gator say ok"))
    assert [s.project.id for s in w.service.list()] == ["budget"]


async def test_bare_text_goes_to_the_one_waiting_session_among_several(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.service.start(OTHER, "b")
    w.service.list()[1].waiting = True
    await w.feed(w.msg(101, "@gator say ok"))
    await w.settle()
    assert w.host.delivered[-1] == ("pty-2", "say ok")


async def test_bare_text_with_several_running_and_none_waiting_asks_which_session(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.service.start(OTHER, "b")
    await w.service.start(THIRD, "c")
    await w.feed(w.msg(101, "@gator say ok"))
    assert w.host.delivered == [("pty-1", "a"), ("pty-2", "b"), ("pty-3", "c")]
    assert w.channel.posted[-1] == commands.which_session(["remote-1", "remote-2", "third"])
    assert "`remote-1: your message`" in w.channel.posted[-1]


async def test_bare_text_with_several_waiting_asks_which_session(w):
    await baselined(w)
    await w.service.start(BUDGET, "a")
    await w.service.start(OTHER, "b")
    for session in w.service.list():
        session.waiting = True
    await w.feed(w.msg(101, "@gator say ok"))
    assert w.host.delivered == [("pty-1", "a"), ("pty-2", "b")]
    assert w.channel.posted[-1].startswith("[\U0001F40A Gator] Which session?")


async def test_a_name_with_a_colon_picks_the_session(w):
    await baselined(w)
    await w.service.start(OTHER, "b")
    await w.service.start(BUDGET, "a")
    await w.feed(w.msg(101, "@gator remote-1: say ok"))
    await w.settle()
    assert w.host.delivered[-1] == ("pty-1", "say ok")


async def test_a_named_send_reaches_a_session_in_another_project(w):
    await baselined(w)
    await w.service.start(OTHER, "b")
    await w.feed(w.msg(101, "@gator remote-1 say ok"))
    await w.settle()
    assert w.host.delivered[-1] == ("pty-1", "say ok")


@pytest.fixture
def refusing(tmp_path, monkeypatch):
    """The real Teams adapter pointed at a chat that is not the user's own self-chat."""
    from remote import teams_channel

    sent = []
    monkeypatch.setattr(teams_channel, "send_message", lambda chat_id, content: sent.append((chat_id, content)) or "1")
    world = World(tmp_path)
    world.channel = teams_channel.TeamsSelfChat(chat_id="19:someone@thread.v2", state=world.state)
    world.runner = RemoteRunner(
        world.channel, world.service, world.guard, world.state, clock=world.clock, stale_seconds=900
    )
    world.runner.sync_enabled(True)
    world.sent = sent
    return world


async def test_online_notice_is_never_posted_to_another_chat(refusing):
    await refusing.runner.announce_online()
    assert refusing.sent == []


async def test_command_acknowledgement_is_never_posted_to_another_chat(refusing):
    await baselined(refusing)
    await refusing.feed(refusing.msg(101, "@gator say ok"))
    assert refusing.host.delivered == [("pty-1", "say ok")]
    assert refusing.sent == []


async def test_command_reply_and_refusal_are_never_posted_to_another_chat(refusing):
    await baselined(refusing)
    await refusing.feed(refusing.msg(101, "@gator help"))
    await refusing.feed(refusing.msg(102, "@gator status nope"))
    assert refusing.sent == []


async def test_agent_event_posts_are_never_sent_to_another_chat(refusing):
    await baselined(refusing)
    await refusing.feed(refusing.msg(101, "@gator say ok"))
    refusing.host.states["pty-1"] = {"state": "idle", "at": refusing.clock.now + 5}
    refusing.host.last["pty-1"] = "Done."
    await refusing.runner.tick()
    assert refusing.sent == []


async def test_stop_all_notice_is_never_posted_to_another_chat(refusing):
    await baselined(refusing)
    await refusing.feed(refusing.msg(101, "@gator@stopall"))
    assert refusing.sent == []


async def test_timeout_notice_is_never_posted_to_another_chat(refusing):
    refusing.clock.now += 12 * 3600 + 1
    await refusing.runner.tick()
    assert refusing.sent == []


async def test_skipped_notice_is_never_posted_to_another_chat(refusing):
    await baselined(refusing)
    await refusing.feed(refusing.msg(101, "@gator old", age=3600))
    assert refusing.sent == []


async def test_a_command_with_no_window_ever_opened_gets_one_not_turned_on_reply_and_runs_nothing(tmp_path):
    w = World(tmp_path)
    Master(w.state, w.clock).disarm()
    w.build()
    await w.feed(w.msg(1, "@gator hi"))
    await w.feed(w.msg(2, "@gator list"), w.msg(3, "@gator hi"))
    assert w.channel.posted == [commands.not_armed()]
    assert w.host.spawn_labels == []


async def test_not_turned_on_is_said_again_for_the_next_window_and_not_after_one_ran_out(tmp_path):
    w = World(tmp_path)
    Master(w.state, w.clock).disarm()
    w.build()
    await w.feed(w.msg(1, "@gator hi"))
    await w.feed(w.msg(2, "@gator hi"))
    assert w.channel.posted == [commands.not_armed()]
    Master(w.state, w.clock).arm()
    await w.runner.tick()
    Master(w.state, w.clock).disarm()
    await w.runner.tick()
    await w.feed(w.msg(3, "@gator hi"))
    assert w.channel.posted.count(commands.not_armed()) == 2


async def test_nothing_is_said_after_the_window_ran_out_or_for_a_stale_command(tmp_path):
    w = World(tmp_path)
    w.clock.now += 12 * 3600 + 1
    await w.feed(w.msg(1, "@gator hi"))
    assert commands.not_armed() not in w.channel.posted
    fresh = World(tmp_path / "b")
    Master(fresh.state, fresh.clock).disarm()
    fresh.build()
    await fresh.feed(fresh.msg(1, "@gator hi", age=3600))
    assert fresh.channel.posted == []


async def test_a_command_after_the_12_hour_window_ran_out_is_told_it_timed_out_once(tmp_path):
    w = World(tmp_path)
    w.clock.now += 12 * 3600 + 1
    await w.runner.tick()
    posted = len(w.channel.posted)
    await w.feed(w.msg(1, "@gator hi"))
    await w.feed(w.msg(2, "@gator hi"))
    assert w.channel.posted[posted:] == [commands.timed_out_reply(12 * 3600)]
    assert "Remote control timed out after 12 hours." in commands.timed_out_reply(12 * 3600)
    assert commands.not_armed() not in w.channel.posted
    assert w.host.spawn_labels == []
