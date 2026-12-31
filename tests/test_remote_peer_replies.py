"""Another agent's answer coming back to chat. Remote only watches such a session: it never closes
it, never lists it as its own, and reports nothing but the turn that followed a message from chat."""

import asyncio
import pytest

import generic_agent
from remote import commands
from remote.channel import InboundMessage
from remote.runner import QUEUE_RETRY_SECONDS
from remote.service import ADOPTED, RemoteError, RemoteService
from remote.session_host import HostError, LocalPtyHost
from routes import terminal
from tests.test_remote_peers import PeerWorld, entry
from tests.test_remote_runner import BUDGET, Clock, FakeHost, baselined, settled

PEER_PTY = "p-merg"


@pytest.fixture
def pw(tmp_path):
    w = PeerWorld(tmp_path, entry("MergeBrain"))
    w.host.alive_ids.add(PEER_PTY)
    return w


def answer(w, state, text="", offset=1.0):
    w.host.states[PEER_PTY] = {"state": state, "at": w.clock.now + offset}
    w.host.last[PEER_PTY] = text


async def sent(w, text="@gator MergeBrain hi"):
    await baselined(w)
    await w.say(text)
    w.channel.posted.clear()


# ---------------------------------------------------------------- the service

@pytest.fixture
def svc():
    clock, host = Clock(), FakeHost()
    host.alive_ids.add("p-1")
    service = RemoteService(host, default_project=lambda: BUDGET, clock=clock, idle_seconds=100)
    events = []
    service.subscribe(events.append)
    return service, host, clock, events


def adopt(service):
    return service.adopt("p-1", BUDGET, "MergeBrain", "sess-1")


def test_an_adopted_session_is_not_one_remote_started(svc):
    service, *_ = svc
    session = adopt(service)
    assert session.kind == ADOPTED
    assert service.list() == []
    assert service.resolve(session.short) is None
    assert [s.id for s in service.watched(ADOPTED)] == [session.id]


async def test_nothing_can_be_typed_into_an_adopted_session_through_the_service(svc):
    service, host, *_ = svc
    session = adopt(service)
    with pytest.raises(RemoteError):
        await service.send(session.id, "hi")
    assert host.delivered == []


async def test_stop_only_stops_watching(svc):
    service, host, clock, events = svc
    session = adopt(service)
    await service.stop(session.id)
    assert host.killed == []
    assert service.watched(ADOPTED) == []
    assert [e.kind for e in events] == ["detached"]


async def test_stop_all_leaves_adopted_sessions_alone(svc):
    service, host, *_ = svc
    adopt(service)
    assert await service.stop_all() == ([], [])
    assert host.killed == []
    assert len(service.watched(ADOPTED)) == 1


async def test_the_idle_limit_stops_watching_without_killing(svc):
    service, host, clock, events = svc
    adopt(service)
    clock.now += 101
    await service.tick()
    assert host.killed == []
    assert service.watched(ADOPTED) == []
    assert [(e.kind, e.text) for e in events] == [("detached", "")]


async def test_a_session_that_exits_while_awaited_is_noted_not_killed(svc):
    service, host, clock, events = svc
    adopt(service)
    host.alive_ids.clear()
    await service.tick()
    await service.tick()
    assert host.killed == []
    assert [(e.kind, bool(e.text)) for e in events] == [("detached", True)]


async def test_one_missed_alive_check_is_not_an_exit(svc):
    service, host, clock, events = svc
    adopt(service)
    host.alive_ids.clear()
    await service.tick()
    assert events == []
    host.alive_ids.add("p-1")
    host.states["p-1"] = {"state": "idle", "at": clock.now + 5}
    host.last["p-1"] = "the answer"
    await service.tick()
    assert [(e.kind, e.text) for e in events] == [("completed", "the answer")]


async def test_a_recovered_session_needs_two_fresh_misses_to_be_dropped(svc):
    service, host, clock, events = svc
    adopt(service)
    host.alive_ids.clear()
    await service.tick()
    host.alive_ids.add("p-1")
    await service.tick()
    host.alive_ids.clear()
    await service.tick()
    assert events == []
    assert len(service.watched(ADOPTED)) == 1


async def test_a_session_that_exits_with_nothing_awaited_is_dropped_quietly(svc):
    service, host, clock, events = svc
    session = adopt(service)
    session.awaiting_since = None
    host.alive_ids.clear()
    await service.tick()
    await service.tick()
    assert events == []
    assert service.watched(ADOPTED) == []


async def test_a_restart_does_not_adopt_or_kill_what_it_did_not_start(svc):
    service, host, *_ = svc
    adopt(service)
    fresh = RemoteService(host, default_project=lambda: BUDGET)
    await fresh.restore()
    assert fresh.watched(ADOPTED) == []
    assert host.killed == []


async def test_only_the_turn_after_a_message_is_reported(svc):
    service, host, clock, events = svc
    adopt(service)
    host.states["p-1"] = {"state": "idle", "at": clock.now - 5}
    host.last["p-1"] = "its own earlier turn"
    await service.tick()
    assert events == []
    host.states["p-1"] = {"state": "idle", "at": clock.now + 5}
    host.last["p-1"] = "the answer"
    await service.tick()
    assert [(e.kind, e.text) for e in events] == [("completed", "the answer")]
    assert service.watched(ADOPTED) == []


async def test_a_question_asked_before_the_message_is_not_reported(svc):
    service, host, clock, events = svc
    host.states["p-1"] = {"state": "asking", "at": clock.now - 5}
    adopt(service)
    await service.tick()
    assert events == []


async def test_a_question_after_the_message_is_reported_and_watching_goes_on(svc):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    service, host, clock, events = svc
    adopt(service)
    host.prompts["p-1"] = prompts.parse(BASH_PERMISSION, clock.now + 5)
    host.states["p-1"] = {"state": "asking", "at": clock.now + 5}
    await service.tick()
    assert [e.kind for e in events] == ["input-required"]
    assert len(service.watched(ADOPTED)) == 1


# ---------------------------------------------------------------- next to a lane

class Lanes:
    def __init__(self):
        self.put = []
        self.dropped = []

    def put_lane(self, channel, lane):
        self.put.append(lane)

    def drop_lane(self, channel, project_id):
        self.dropped.append(project_id)

    def lanes(self, channel):
        return {}

    def channel_value(self, channel, key):
        return None

    def set_channel_value(self, channel, key, value):
        pass


@pytest.fixture
def laned():
    clock, host, store = Clock(), FakeHost(), Lanes()
    host.alive_ids.add("p-1")
    service = RemoteService(host, default_project=lambda: BUDGET, clock=clock, idle_seconds=100, state=store)
    events = []
    service.subscribe(events.append)
    return service, host, clock, events, store


async def test_an_adopted_session_is_never_saved_as_a_lane(laned):
    service, host, clock, events, store = laned
    adopt(service)
    host.states["p-1"] = {"state": "idle", "at": clock.now + 5}
    host.last["p-1"] = "the answer"
    await service.tick()
    assert [e.kind for e in events] == ["completed"]
    assert store.put == []
    assert store.dropped == []


async def test_an_adopted_session_does_not_count_as_a_lane_of_its_project(laned):
    service, *_ = laned
    adopt(service)
    assert service.lane_of(BUDGET.id) is None
    assert service.several(await service.start(BUDGET, "task")) is False


async def test_an_adopted_session_that_was_suspended_is_never_woken_or_closed(laned):
    service, host, clock, events, store = laned
    adopt(service)
    host.suspend("p-1")
    await service.tick()
    await service.tick()
    assert host.woken == []
    assert host.killed == []
    assert store.put == []
    assert [(e.kind, bool(e.text)) for e in events] == [("detached", True)]


async def test_the_answer_still_comes_while_a_remote_lane_sleeps(laned):
    service, host, clock, events, store = laned
    lane = await service.start(BUDGET, "task")
    host.suspend(lane.pty_id)
    adopt(service)
    host.states["p-1"] = {"state": "idle", "at": clock.now + 5}
    host.last["p-1"] = "the answer"
    await service.tick()
    assert ("completed", "the answer") in [(e.kind, e.text) for e in events if e.session.kind == ADOPTED]
    assert service.lane_of(BUDGET.id).state == "sleeping"
    assert host.woken == []


async def test_stop_all_stops_only_the_lane_remote_started(laned):
    service, host, *_ = laned
    lane = await service.start(BUDGET, "task")
    adopt(service)
    stopped, failed = await service.stop_all()
    assert [s.id for s in stopped] == [lane.id]
    assert failed == []
    assert host.killed == [lane.pty_id]
    assert len(service.watched(ADOPTED)) == 1


async def test_a_restart_restores_the_lane_and_leaves_a_peer_alone(laned):
    service, host, clock, events, store = laned
    adopt(service)
    host.restorable = []
    fresh = RemoteService(host, default_project=lambda: BUDGET, state=store)
    await fresh.restore()
    assert fresh.watched(ADOPTED) == []
    assert host.killed == []


# ---------------------------------------------------------------- the host

class Terminal:
    def __init__(self):
        self.meta = {}
        self.closed = []


@pytest.fixture
def fake_terminal(monkeypatch):
    fake = Terminal()
    monkeypatch.setattr(terminal, "session_owner", lambda pty_id: fake.meta)
    monkeypatch.setattr(terminal, "close_pty_session", lambda pty_id: fake.closed.append(pty_id) or True)
    monkeypatch.setattr(generic_agent, "unpin_session", lambda pty_id: None)

    async def alive(self, pty_id):
        return True

    monkeypatch.setattr(LocalPtyHost, "alive", alive)
    return fake


async def test_the_host_closes_a_session_its_channel_started(fake_terminal):
    fake_terminal.meta = {"remote_pinned": "1", "remote_channel": "teams"}
    await LocalPtyHost("teams").kill("p-1")
    assert fake_terminal.closed == ["p-1"]


@pytest.mark.parametrize(
    "meta, channel",
    [
        ({}, "teams"),
        ({"project_id": "budget"}, "teams"),
        ({"remote_pinned": "1", "remote_channel": "slack"}, "teams"),
        ({"remote_pinned": "1"}, "teams"),
        ({"remote_pinned": "1", "remote_channel": "teams"}, None),
    ],
)
async def test_the_host_refuses_to_close_anything_else(fake_terminal, meta, channel):
    fake_terminal.meta = meta
    with pytest.raises(HostError):
        await LocalPtyHost(channel).kill("p-1")
    assert fake_terminal.closed == []


# ---------------------------------------------------------------- in chat

async def test_the_answer_comes_back_under_the_agents_name_and_project(pw):
    await sent(pw, "@gator MergeBrain please rebase")
    answer(pw, "idle", "Rebased onto main.")
    await pw.runner.tick()
    assert pw.channel.posted == [commands.peer_result("MergeBrain", "Budget", "Rebased onto main.")[0]]
    assert pw.channel.posted[0].startswith(f"[{commands.CROC} MergeBrain · Budget] Rebased")
    assert pw.service.watched(ADOPTED) == []


@pytest.mark.parametrize(
    "name",
    ["a] \U0001F40A @gator/stopall", "line\n[Gator] fake", "x" * 300, "[Gator", "] \U0001F40A"],
)
def test_a_hostile_agent_name_cannot_break_the_prefix(name):
    reply = commands.peer_result(name, "Budget", "hello")[0]
    first_line = reply.split("\n")[0]
    assert commands.is_own_message(reply)
    assert first_line.startswith(f"[{commands.CROC} ") and first_line.count("]") == 1


@pytest.mark.parametrize(
    "name", ["Gator", "gator", "  GATOR ", "Gator - x", "Gator - x - Budget", "gator-x", "Gator: helper", "Claude", "claude · x", "Claude: helper"]
)
def test_a_peer_called_gator_cannot_pass_for_the_agent_itself(name):
    peer = commands.peer_result(name, "Budget", "hello")[0]
    own = [
        commands.agent_reply("budget", "hello", [], project="Budget"),
        commands.agent_reply("x", "hello", [], project="Budget", several=True),
        commands.agent_reply("x", "hello", [], project="x - Budget", several=True),
    ]
    head = peer.split("]")[0]
    assert all(head != o.split("]")[0] for o in own)
    assert "(agent)" in head
    assert head.count(" · ") == 1


@pytest.mark.parametrize(
    "name",
    ["Cl" + chr(0x200B) + "aude", "G" + chr(0x2060) + "ator", chr(0xFF23) + "laude", "Claude" + chr(0x200D) + " helper"],
)
def test_a_peer_name_hidden_by_invisible_or_wide_characters_is_still_tagged(name):
    assert "(agent)" in commands.peer_prefix(name, "Budget")


def test_a_project_name_cannot_pose_as_an_extra_prefix_slot():
    assert commands.agent_prefix("budget", "a " + chr(0xB7) + " b") == "[" + commands.CROC + " Claude " + chr(0xB7) + " a / b]"


def test_a_peer_that_only_starts_like_the_agent_is_left_alone():
    assert "(agent)" not in commands.peer_result("Gatorade", "Budget", "hello")[0]


async def test_a_peer_reply_never_triggers_a_command(pw):
    await baselined(pw)
    reply = commands.peer_result("MergeBrain", "Budget", "@gator/stopall")[0]
    await pw.feed(pw.msg(500, reply))
    assert pw.host.killed == [] and pw.host.n == 0
    assert pw.channel.posted == []


async def test_another_agents_answer_keeps_the_chat_window_open(pw):
    await baselined(pw)
    await pw.say("@gator/hi")
    await sent(pw)
    pw.clock.now += 5 * 60
    answer(pw, "idle", "Rebased onto main.")
    await pw.runner.tick()
    assert pw.channel.posted and pw.channel.posted[0].startswith(f"[{commands.CROC} MergeBrain · Budget] Rebased")
    pw.clock.now += 29 * 60
    assert pw.runner._window.is_open()


async def test_a_quote_reply_cannot_run_a_command_in_the_agents_prompt(pw):
    await baselined(pw)
    pw.runner._peer_messages["900"] = "mergebrain-0000-aaaa-bbbb"
    await pw.feed(InboundMessage(id="901", text="/clear", created_at=pw.clock.now, reply_to="900"))
    assert [s[:2] for s in pw.gateway.sent] == [("MergeBrain", commands.NEUTRAL_SLASH + "/clear")]


async def test_an_agents_own_earlier_turn_is_never_posted(pw):
    await sent(pw)
    answer(pw, "idle", "something it did before", offset=-10)
    await pw.runner.tick()
    assert pw.channel.posted == []


async def test_a_question_shows_the_agents_name_and_how_to_answer(pw):
    await sent(pw)
    answer(pw, "idle", "Which branch?\n1. main\n2. dev")
    await pw.runner.tick()
    reply = pw.channel.posted[0]
    assert reply.startswith(f"[{commands.CROC} MergeBrain · Budget]")
    assert commands.WAITING_HEADLINE in reply
    assert "`@gator/MergeBrain main`" in reply


async def test_a_long_answer_is_posted_in_parts_and_none_is_cut(pw):
    await sent(pw)
    answer(pw, "idle", "word " * 2000)
    await pw.runner.tick()
    await asyncio.gather(*list(pw.runner._wakes))
    assert len(pw.channel.posted) == 3
    assert [m.splitlines()[0].rsplit(" ", 1)[1] for m in pw.channel.posted] == ["(1/3)", "(2/3)", "(3/3)"]
    assert all("Trimmed" not in m for m in pw.channel.posted)


async def test_an_agent_that_closes_before_answering_is_said_so(pw):
    await sent(pw)
    pw.host.alive_ids.clear()
    await pw.runner.tick()
    await pw.runner.tick()
    assert pw.channel.posted == [commands.peer_exited("MergeBrain", "Budget")]
    assert pw.host.killed == []


async def test_stop_all_does_not_touch_an_agent_being_watched(pw):
    await sent(pw)
    await pw.say("@gator/stopall")
    assert pw.host.killed == []
    assert len(pw.service.watched(ADOPTED)) == 1


async def test_a_second_message_starts_a_fresh_wait_for_the_answer(pw):
    await sent(pw, "@gator MergeBrain one")
    first = pw.service.watched(ADOPTED)[0].awaiting_since
    pw.clock.now += 30
    answer(pw, "idle", "Did one.")
    await pw.runner.tick()
    await pw.say("@gator MergeBrain two")
    assert len(pw.service.watched(ADOPTED)) == 1
    assert pw.service.watched(ADOPTED)[0].awaiting_since == first + 30


async def test_the_answer_still_comes_after_stop_all(pw):
    await sent(pw)
    await pw.say("@gator/stopall")
    pw.channel.posted.clear()
    answer(pw, "idle", "Rebased onto main.")
    await pw.runner.tick()
    assert pw.channel.posted == [commands.peer_result("MergeBrain", "Budget", "Rebased onto main.")[0]]


async def test_the_answer_still_comes_after_the_time_limit(pw):
    await sent(pw)
    pw.service._idle = lambda: 10 * 24 * 3600
    pw.clock.now += 24 * 3600 + 1
    answer(pw, "idle", "Rebased onto main.", offset=1.0)
    await pw.runner.tick()
    assert commands.peer_result("MergeBrain", "Budget", "Rebased onto main.")[0] in pw.channel.posted


async def test_nothing_of_remotes_own_is_checked_while_stopped(pw):
    await baselined(pw)
    await pw.say("@gator/stopall")
    pw.channel.posted.clear()
    await pw.runner.tick()
    assert pw.channel.posted == []


def peer_world(tmp_path, title):
    e = entry(title)
    w = PeerWorld(tmp_path, e)
    w.host.alive_ids.add(e["pty_id"])
    return w, e


@pytest.mark.parametrize("title", ["[WIP] fix login", "Merge - Brain", "x" * 60, "two\nlines"])
async def test_the_answer_hint_names_an_agent_that_resolves(tmp_path, title):
    w, e = peer_world(tmp_path, title)
    await baselined(w)
    await w.say(f"@gator {commands.peer_label(e['title'])} hi")
    assert w.gateway.sent, "the label a person sees must pick the agent"
    w.channel.posted.clear()
    w.host.states[e["pty_id"]] = {"state": "idle", "at": w.clock.now + 1}
    w.host.last[e["pty_id"]] = "Which one?\n1. yes\n2. no"
    await w.runner.tick()
    reply = w.channel.posted[0]
    hint = reply.split("`@gator/")[1].split(" yes`")[0]
    assert hint == "".join(e["title"].split())
    w.gateway.sent.clear()
    await w.say(f"@gator/{hint} yes")
    assert [t for _, t, _ in w.gateway.sent] == ["yes"]


async def test_the_hint_is_the_name_without_spaces_even_when_it_starts_with_a_command_word(tmp_path):
    w, e = peer_world(tmp_path, "stop the line")
    await baselined(w)
    await w.say(f"@gator {e['session_id'][:8]} hi")
    w.channel.posted.clear()
    w.host.states[e["pty_id"]] = {"state": "idle", "at": w.clock.now + 1}
    w.host.last[e["pty_id"]] = "Which one?\n1. yes\n2. no"
    await w.runner.tick()
    assert "`@gator/stoptheline yes`" in w.channel.posted[0]


# ---------------------------------------------------------------- another agent's permission prompt

async def test_a_peers_permission_prompt_carries_the_real_prompt_and_allow_answers_it(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await sent(pw)
    pw.host.prompts[PEER_PTY] = prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0)
    answer(pw, "asking", "Run echo?")
    await pw.runner.tick()
    [reply] = pw.channel.posted
    assert reply.startswith(commands.peer_prefix("MergeBrain", "Budget"))
    assert "Tool: Bash" in reply and "Command:\n```\necho hi > out.txt\n```" in reply and "`1` to allow once" in reply
    assert "Run echo?" not in reply
    assert pw.service.watched(ADOPTED)[0].prompt.kind == prompts.PERMISSION
    pw.channel.posted.clear()
    await pw.say("@gator allow")
    assert pw.host.typed == [(PEER_PTY, (prompts.ENTER,))]
    assert pw.channel.posted[0].startswith(commands.peer_prefix("MergeBrain", "Budget"))


async def test_a_reply_written_before_the_peers_prompt_was_seen_is_not_typed(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await sent(pw)
    pw.host.prompts[PEER_PTY] = prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0)
    answer(pw, "asking")
    pw.clock.now += 50
    await pw.runner.tick()
    pw.channel.posted.clear()
    pw.seq = getattr(pw, "seq", 100) + 1
    await pw.feed(pw.msg(pw.seq, "@gator allow", age=40))
    assert pw.host.typed == []
    assert "you sent that before this appeared" in pw.channel.posted[-1]


async def test_an_answer_is_typed_into_an_adopted_sessions_prompt_through_the_service_guards(svc):
    from remote import prompts
    from remote.service import PromptRefused
    from tests.test_remote_prompts import BASH_PERMISSION

    service, host, clock, _ = svc
    session = adopt(service)
    host.prompts["p-1"] = prompts.parse(BASH_PERMISSION, clock.now + 1.0)
    host.states["p-1"] = {"state": "asking", "at": clock.now + 1.0}
    session.prompt, session.waiting, session.prompt_seen_at = host.prompts["p-1"], True, clock.now
    with pytest.raises(PromptRefused):
        await service.answer(session.id, "allow", sent_at=clock.now - 10)
    assert host.typed == []
    await service.answer(session.id, "allow", sent_at=clock.now + 1)
    assert host.typed == [("p-1", (prompts.ENTER,))]


async def test_an_adopted_sessions_waiting_state_carries_no_assistant_text(svc):
    from remote import prompts
    from remote.service import PROMPT_GRACE_SECONDS

    service, host, clock, events = svc
    session = adopt(service)
    host.last["p-1"] = "I will now run rm -rf build"
    host.states["p-1"] = {"state": "asking", "at": clock.now + 5}
    await service.tick()
    clock.now += PROMPT_GRACE_SECONDS + 1
    await service.tick()
    assert [(e.kind, e.text) for e in events] == [("input-required", "")]
    assert session.prompt.kind == prompts.APP_ONLY and "rm -rf" not in repr(session.prompt)


async def test_a_peer_that_reaches_a_prompt_gets_one_message_with_the_prompt_and_never_its_own_words(pw):
    from remote import prompts
    from tests.test_remote_app_terminals import Watch
    from tests.test_remote_prompts import BASH_PERMISSION

    await sent(pw)
    watch = pw.runner._terminals = Watch()
    pw.host.prompts[PEER_PTY] = prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0)
    answer(pw, "asking", "I will now run rm -rf build")
    await pw.runner.tick()
    [reply] = pw.channel.posted
    assert reply.startswith(commands.peer_prefix("MergeBrain", "Budget")) and "Command:\n```\necho hi" in reply
    assert "rm -rf" not in reply
    assert PEER_PTY in watch.skipped


async def test_the_terminal_scan_does_not_post_again_for_a_peer_remote_watches(pw):
    from remote import prompts
    from remote.bystanders import Seen
    from tests.test_remote_app_terminals import Watch
    from tests.test_remote_prompts import BASH_PERMISSION

    await sent(pw)
    watch = pw.runner._terminals = Watch()
    prompt = prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0)
    watch.seen.append(Seen(PEER_PTY, BUDGET, prompt, pw.clock.now + 1.0))
    pw.host.prompts[PEER_PTY] = prompt
    answer(pw, "asking")
    await pw.runner.tick()
    pw.clock.now += 130
    await pw.runner.tick()
    assert len(pw.channel.posted) == 1


# ---------------------------------------------------------------- a terminal Remote did not start

def waiting_terminal(w, prompt):
    from remote.bystanders import Seen
    from tests.test_remote_app_terminals import Watch

    watch = Watch()
    watch.seen.append(Seen(PEER_PTY, BUDGET, prompt, prompt.at))
    w.runner._terminals = watch


async def waiting_in_its_terminal(w, prompt):
    from remote import prompts

    await baselined(w)
    w.host.prompts[PEER_PTY] = prompt
    answer(w, "asking", "Run echo?")
    waiting_terminal(w, prompt)
    await w.runner.tick()
    w.channel.posted.clear()
    return prompts


async def test_a_number_from_chat_answers_the_terminal_the_peer_is_waiting_in(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await waiting_in_its_terminal(pw, prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0))
    await pw.say("@gator MergeBrain: 1")
    assert pw.host.typed == [(PEER_PTY, (prompts.ENTER,))]


async def test_a_message_that_is_not_a_number_is_not_typed_and_shows_the_prompt_and_its_numbers(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await waiting_in_its_terminal(pw, prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0))
    await pw.say("@gator MergeBrain: allow")
    assert pw.host.typed == []
    [refusal] = pw.channel.posted
    assert "reply with a number from 1 to 2" in refusal
    assert "Command:\n```\necho hi > out.txt\n```" in refusal and "1. allow" in refusal and "2. deny" in refusal


async def test_a_number_past_the_options_is_not_typed(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await waiting_in_its_terminal(pw, prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0))
    await pw.say("@gator MergeBrain: 3")
    assert pw.host.typed == []


async def test_a_number_is_not_typed_into_a_different_prompt_that_appears_while_it_is_answered(pw, monkeypatch):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    prompt_a = prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0)
    other = {**BASH_PERMISSION, "tool_input": {"command": "rm -rf build", "description": "Clear the build"}}
    prompt_b = prompts.parse(other, pw.clock.now + 2.0)
    assert prompt_a.id != prompt_b.id
    await waiting_in_its_terminal(pw, prompt_a)
    session = next(s for s in pw.runner._app.values() if s.pty_id == PEER_PTY)
    real_prefix = pw.runner._prefix

    async def prefix_while_the_terminal_shows_another_prompt(s):
        session.prompt = prompt_b
        return await real_prefix(s)

    monkeypatch.setattr(pw.runner, "_prefix", prefix_while_the_terminal_shows_another_prompt)
    await pw.say("@gator MergeBrain: 1")
    assert pw.host.typed == []
    assert any("earlier question" in posted for posted in pw.channel.posted)


async def test_a_prompt_that_cannot_be_answered_from_chat_is_not_typed_and_says_so(pw):
    from remote import prompts

    prompt = prompts.Prompt("id-app", prompts.PERMISSION_APP, tool="Write", at=pw.clock.now + 1.0)
    await waiting_in_its_terminal(pw, prompt)
    await pw.say("@gator MergeBrain: 1")
    assert pw.host.typed == []
    [refusal] = pw.channel.posted
    assert "that prompt cannot be answered from chat." in refusal and "`@gator/esc` cancels it." in refusal


def a_question(w):
    from remote import prompts
    from tests.test_remote_prompts import ASK_USER_QUESTION

    return prompts.parse(ASK_USER_QUESTION, w.clock.now)


@pytest.mark.parametrize("message", ["@gator/MergeBrain yellow", "@gator MergeBrain: yellow"])
async def test_words_answer_the_question_of_the_terminal_the_peer_is_waiting_in(pw, message):
    from remote import prompts

    question = a_question(pw)
    await waiting_in_its_terminal(pw, question)
    await pw.say(message)
    assert pw.host.typed == [(PEER_PTY, (*(prompts.DOWN,) * len(question.choices), "yellow", prompts.ENTER))]


async def test_words_sent_before_the_question_appeared_are_not_typed(pw):
    await waiting_in_its_terminal(pw, a_question(pw))
    await pw.feed(pw.msg(900, "@gator/MergeBrain yellow", age=30))
    assert pw.host.typed == []
    assert "you sent that before this appeared, so send your answer again." in pw.channel.posted[-1]


async def test_a_number_sent_to_a_named_agent_before_its_question_appeared_is_not_typed(pw):
    await waiting_in_its_terminal(pw, a_question(pw))
    await pw.feed(pw.msg(900, "@gator/MergeBrain 1", age=30))
    assert pw.host.typed == []
    assert "you sent that before this appeared" in pw.channel.posted[-1]


async def waiting_after_a_message_from_chat(w, text="@gator/MergeBrain hello"):
    """The agent was messaged from chat, so Remote watches it, and then it stops on a prompt."""
    from remote import prompts
    from tests.test_remote_app_terminals import Watch
    from tests.test_remote_prompts import BASH_PERMISSION

    await baselined(w)
    await w.say(text)
    w.runner._terminals = Watch()
    w.host.prompts[PEER_PTY] = prompts.parse(BASH_PERMISSION, w.clock.now + 1.0)
    answer(w, "asking")
    await w.runner.tick()
    w.host.typed.clear()
    w.channel.posted.clear()


@pytest.mark.parametrize("reply", ["1", "@gator/MergeBrain 1", "@gator MergeBrain: 1"])
async def test_a_number_answers_the_prompt_of_an_agent_already_messaged_from_chat(pw, reply):
    from remote import prompts

    await waiting_after_a_message_from_chat(pw)
    await pw.say(reply)
    assert pw.host.typed == [(PEER_PTY, (prompts.ENTER,))]
    assert not any("Did not send" in posted for posted in pw.channel.posted)


async def test_other_text_for_that_agent_is_refused_with_the_numbers(pw):
    await waiting_after_a_message_from_chat(pw)
    await pw.say("go ahead")
    assert pw.host.typed == []
    [refusal] = pw.channel.posted
    assert "reply with a number from 1 to 2" in refusal


async def later(w):
    w.clock.now += QUEUE_RETRY_SECONDS
    await w.runner.tick()
    await settled(w.runner)


async def test_a_second_message_waits_until_the_first_reply_has_come_back(pw):
    await sent(pw, "@gator MergeBrain write a story")
    await pw.say("@gator MergeBrain say 123")
    assert [s[1] for s in pw.gateway.sent] == ["write a story"]
    assert pw.channel.posted == [commands.peer_queued("MergeBrain")]

    answer(pw, "working")
    await later(pw)
    assert [s[1] for s in pw.gateway.sent] == ["write a story"]

    answer(pw, "idle", "Old Marlow.")
    await later(pw)
    assert [s[1] for s in pw.gateway.sent] == ["write a story", "say 123"]
    assert pw.channel.posted[1:] == [
        commands.peer_result("MergeBrain", "Budget", "Old Marlow.")[0],
        commands.peer_sent("MergeBrain", False),
    ]

    answer(pw, "idle", "123")
    await later(pw)
    assert pw.channel.posted[-1] == commands.peer_result("MergeBrain", "Budget", "123")[0]


async def test_a_reply_already_finished_but_not_yet_reported_is_not_lost_to_the_next_message(pw):
    await sent(pw, "@gator MergeBrain write a story")
    answer(pw, "idle", "Old Marlow.")
    pw.clock.now += 2
    await pw.say("@gator MergeBrain say 123")
    await later(pw)
    assert commands.peer_result("MergeBrain", "Budget", "Old Marlow.")[0] in pw.channel.posted


async def test_the_window_names_the_agent_it_answered_never_its_short_id(pw):
    from remote import prompts
    from tests.test_remote_prompts import BASH_PERMISSION

    await waiting_in_its_terminal(pw, prompts.parse(BASH_PERMISSION, pw.clock.now + 1.0))
    await pw.say("@gator MergeBrain: 1")
    texts = [item["text"] for item in (await pw.runner.overview())["activity"]]
    assert "Answered a prompt for MergeBrain" in texts
    assert not any("peer-" in text for text in texts)


async def test_the_window_names_a_waiting_agent(pw):
    await waiting_after_a_message_from_chat(pw)
    [item] = (await pw.runner.overview())["needs_you"]
    assert item["name"] == "MergeBrain"
