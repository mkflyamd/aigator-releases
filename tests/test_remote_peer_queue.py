"""A chat message to an agent that is mid-turn waits for it to finish, instead of being refused."""

from types import SimpleNamespace
import asyncio

import pytest

import agent_wake
from remote import commands, prompts
from remote.peers import Peer, PeerRefused, WakeGateway
from remote.loop import RemoteLoop
from remote.runner import QUEUE_RETRY_SECONDS
from tests.test_remote_peers import PeerWorld, entry
from tests.test_remote_prompt_flow import show
from tests.test_remote_prompts import BASH_PERMISSION
from tests.test_remote_runner import baselined, settled

BUSY = "The agent is busy with a turn."
ASKING = "The agent is waiting for the user to answer a permission prompt."


@pytest.fixture
def pw(tmp_path):
    return PeerWorld(tmp_path, entry("MergeBrain"), entry("Design Head", state="suspended"))


@pytest.fixture
def two(tmp_path):
    return PeerWorld(tmp_path, entry("MergeBrain"), entry("Reviewer"))


async def second_peer_delivering(two, announce_name):
    """Queues MergeBrain and Reviewer, then leaves Reviewer's retry mid-delivery. Whatever the runner awaits while
    it reports MergeBrain lets that delivery finish, so Reviewer is sent while the runner is still working through the list."""
    await baselined(two)
    busy(two)
    await two.say("@gator MergeBrain please rebase")
    await two.say("@gator Reviewer please look")
    first, second = two.runner._queued.values()
    idle(two)
    release = asyncio.Event()
    deliver = two.gateway.deliver

    async def gated(peer, text, sender_name, *, allow_unknown=False, still_wanted=None):
        await release.wait()
        return await deliver(peer, text, sender_name)

    two.gateway.deliver = gated
    second.attempting = True
    retry = asyncio.ensure_future(two.runner._retry_queued(second))
    await asyncio.sleep(0)
    announce = two.runner._audit_refusal

    async def audit_then_let_the_second_land(name, *args):
        if name == announce_name:
            release.set()
            await retry
        await announce(name, *args)

    two.runner._audit_refusal = audit_then_let_the_second_land


def busy(pw, state="working", reason=BUSY):
    pw.gateway.refuse, pw.gateway.refuse_code, pw.gateway.refuse_state = reason, "not_ready", state


def idle(pw):
    pw.gateway.refuse = None


async def tick(pw, seconds=QUEUE_RETRY_SECONDS):
    pw.clock.now += seconds
    await pw.runner.tick()
    await settled(pw.runner)


async def test_a_busy_agent_gets_a_queued_notice_and_the_message_once_it_is_idle(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.peer_queued("MergeBrain")

    idle(pw)
    await tick(pw)
    assert pw.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert pw.channel.posted[-1] == commands.peer_sent("MergeBrain", False)

    await tick(pw)
    assert len(pw.gateway.sent) == 1


async def test_a_retry_still_in_flight_is_not_started_again(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    idle(pw)
    pw.clock.now += QUEUE_RETRY_SECONDS
    await pw.runner.tick()
    await pw.runner.tick()
    await settled(pw.runner)
    assert [s[1] for s in pw.gateway.sent] == ["please rebase"]


async def test_an_agent_waiting_on_a_permission_prompt_is_refused_not_queued(pw):
    await baselined(pw)
    busy(pw, state="asking", reason=ASKING)
    await pw.say("@gator MergeBrain please rebase")
    assert pw.channel.posted[-1] == commands.peer_refused("MergeBrain", ASKING)
    assert pw.runner._queued == {}


async def test_a_queued_refusal_shows_the_prompt_that_blocks_it(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    busy(pw, state="asking", reason=ASKING)
    pw.gateway.refuse_prompt = "Command: rm build"
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_refused("MergeBrain", ASKING + chr(10) + "Command: rm build")
    assert pw.runner._queued == {}


async def test_a_prompt_that_appears_while_queued_refuses_and_drops_the_message(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    busy(pw, state="asking", reason=ASKING)
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_refused("MergeBrain", ASKING)
    assert pw.runner._queued == {}
    assert pw.gateway.sent == []


async def test_a_message_still_busy_after_thirty_minutes_is_dropped_with_a_notice(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    for _ in range(commands.PEER_HOLD_SECONDS // int(QUEUE_RETRY_SECONDS)):
        await tick(pw)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.peer_hold_expired("MergeBrain")
    assert pw.runner._queued == {}


async def test_switching_remote_off_while_a_message_waits_says_it_was_not_sent(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    pw.runner.sync_enabled(False)
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.runner._queued == {}


async def test_a_retry_still_in_flight_when_remote_switches_off_is_left_to_report_itself(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    queued.attempting = True
    pw.runner.sync_enabled(False)
    await tick(pw)
    assert commands.peer_switched_off("MergeBrain") not in pw.channel.posted
    assert list(pw.runner._queued.values()) == [queued]

    pw.runner.sync_enabled(True)
    await pw.say("@gator MergeBrain and also this")
    assert pw.channel.posted[-1] == commands.peer_already_queued("MergeBrain")

    queued.attempting = False
    pw.runner.sync_enabled(False)
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.runner._queued == {}

    idle(pw)
    await tick(pw)
    assert pw.gateway.sent == []


async def test_a_retry_spawned_before_remote_switches_off_does_not_send(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    idle(pw)
    queued.attempting = True
    retry = pw.runner._retry_queued(queued)
    pw.runner.sync_enabled(False)
    await retry
    assert pw.gateway.sent == []
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.runner._queued == {}


async def test_a_retry_in_flight_when_remote_switches_off_reports_its_own_outcome(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    idle(pw)
    deliver = pw.gateway.deliver

    async def deliver_then_switch_off(peer, text, sender_name, *, allow_unknown=False, still_wanted=None):
        result = await deliver(peer, text, sender_name)
        pw.runner.sync_enabled(False)
        await pw.runner.tick()
        return result

    pw.gateway.deliver = deliver_then_switch_off
    queued.attempting = True
    await pw.runner._retry_queued(queued)
    assert pw.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert pw.channel.posted[-1] == commands.peer_sent("MergeBrain", False)
    assert commands.peer_switched_off("MergeBrain") not in pw.channel.posted
    assert pw.runner._queued == {}


async def test_a_retry_spawned_before_stopall_does_not_send(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    idle(pw)
    queued.attempting = True
    pw.guard.disarm()
    await pw.runner._retry_queued(queued)
    assert pw.gateway.sent == []


async def test_a_message_whose_retry_was_refused_after_a_switch_off_is_not_sent_after_switching_back_on(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    queued.attempting = True
    pw.runner.sync_enabled(False)
    await tick(pw)
    assert list(pw.runner._queued.values()) == [queued]
    pw.runner.sync_enabled(True)
    await pw.runner._retry_queued(queued)
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.runner._queued == {}
    idle(pw)
    await tick(pw)
    assert pw.gateway.sent == []


async def test_a_delivery_that_fails_partway_is_reported_as_unconfirmed(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    idle(pw)

    async def broken(peer, text, sender_name, *, allow_unknown=False, still_wanted=None):
        raise OSError("pty closed")

    pw.gateway.deliver = broken
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_delivery_uncertain("MergeBrain")
    assert pw.runner._queued == {}


async def test_switching_remote_off_and_on_before_a_tick_still_says_the_message_was_not_sent(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    pw.runner.sync_enabled(False)
    pw.runner.sync_enabled(True)
    idle(pw)
    await tick(pw)
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.gateway.sent == []
    assert pw.runner._queued == {}


async def test_a_second_message_to_a_queued_agent_is_refused_and_the_first_still_goes(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    await pw.say("@gator MergeBrain and also this")
    assert pw.channel.posted[-1] == commands.peer_already_queued("MergeBrain")

    idle(pw)
    await tick(pw)
    assert [s[1] for s in pw.gateway.sent] == ["please rebase"]


async def test_a_queued_message_keeps_the_chat_window_open_until_it_is_delivered_or_given_up(pw):
    await baselined(pw)
    await pw.say("@gator hi")
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    until = pw.state.window(pw.channel.name)[1]
    await tick(pw, seconds=commands.WINDOW_SECONDS * 0.6)
    assert pw.state.window(pw.channel.name)[1] > until
    assert pw.runner._queued
    assert pw.gateway.sent == []


async def test_the_wake_gateway_passes_on_what_the_agent_was_doing(monkeypatch):
    async def refuse(*args, **kwargs):
        raise agent_wake.WakeRefused("not_ready", BUSY, state="working")

    monkeypatch.setattr(agent_wake, "deliver_entry", refuse)
    monkeypatch.setattr(agent_wake, "audit_refusal", lambda *args: None)
    with pytest.raises(PeerRefused) as raised:
        await WakeGateway().deliver(Peer(entry("MergeBrain")), "hi", "Teams chat")
    assert (raised.value.code, raised.value.state) == ("not_ready", "working")


async def test_switching_off_does_not_call_a_message_unsent_that_went_out_while_an_earlier_one_was_reported(two):
    await second_peer_delivering(two, "MergeBrain")
    two.runner.sync_enabled(False)
    await tick(two)
    assert two.gateway.sent == [("Reviewer", "please look", "Teams chat")]
    assert commands.peer_switched_off("MergeBrain") in two.channel.posted
    assert commands.peer_switched_off("Reviewer") not in two.channel.posted
    assert two.runner._queued == {}


async def test_a_wait_that_ran_out_does_not_call_a_message_expired_that_went_out_while_an_earlier_one_was_reported(two):
    await second_peer_delivering(two, "MergeBrain")
    two.clock.now += commands.PEER_HOLD_SECONDS
    await two.runner.tick()
    await settled(two.runner)
    assert two.gateway.sent == [("Reviewer", "please look", "Teams chat")]
    assert commands.peer_hold_expired("MergeBrain") in two.channel.posted
    assert commands.peer_hold_expired("Reviewer") not in two.channel.posted
    assert two.runner._queued == {}


async def test_the_loop_reports_a_waiting_message_as_unsent_while_remote_stays_off(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    loop = RemoteLoop(pw.runner, lambda: False, clock=pw.clock, poll_every=10.0)
    await loop.step()
    assert commands.peer_switched_off("MergeBrain") in pw.channel.posted
    assert pw.runner._queued == {}
    idle(pw)
    pw.clock.now += QUEUE_RETRY_SECONDS
    await loop.step()
    await settled(pw.runner)
    assert pw.gateway.sent == []


async def test_a_retry_that_hits_a_momentary_claim_collision_keeps_waiting(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    pw.gateway.refuse = "This agent is being woken, messaged or suspended right now; try again shortly."
    pw.gateway.refuse_code, pw.gateway.refuse_state = "busy", ""
    posted = len(pw.channel.posted)
    await tick(pw)
    assert len(pw.runner._queued) == 1
    assert pw.channel.posted[posted:] == []

    idle(pw)
    await tick(pw)
    assert pw.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert pw.runner._queued == {}


# ---------------------------------------------------------------- nothing is typed once it is no longer wanted


def slow_delivery(pw, meanwhile):
    """A delivery that waits, as for an agent to be ready, then asks whether the message is still wanted."""
    deliver = pw.gateway.deliver

    async def waiting(peer, text, sender_name, *, allow_unknown=False, still_wanted=None):
        await meanwhile()
        if not still_wanted():
            raise PeerRefused("The message was withdrawn.", "withdrawn")
        return await deliver(peer, text, sender_name)

    pw.gateway.deliver = waiting


async def queued_message(pw):
    await baselined(pw)
    busy(pw)
    await pw.say("@gator MergeBrain please rebase")
    [queued] = pw.runner._queued.values()
    idle(pw)
    return queued


async def retry(pw, queued):
    queued.attempting = True
    await pw.runner._retry_queued(queued)


async def test_stop_all_while_a_retry_waits_keeps_it_from_being_typed(pw):
    queued = await queued_message(pw)

    async def stop_all():
        pw.guard.disarm()

    slow_delivery(pw, stop_all)
    await retry(pw, queued)
    assert pw.gateway.sent == []


@pytest.mark.parametrize("back_on", [False, True])
async def test_switching_remote_off_while_a_retry_waits_keeps_it_from_being_typed(pw, back_on):
    queued = await queued_message(pw)

    async def switch():
        pw.runner.sync_enabled(False)
        if back_on:
            pw.runner.sync_enabled(True)

    slow_delivery(pw, switch)
    await retry(pw, queued)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.peer_switched_off("MergeBrain")
    assert pw.runner._queued == {}


async def test_cancel_drops_a_queued_message_even_while_its_retry_waits(pw):
    queued = await queued_message(pw)

    async def cancel():
        await pw.say("@gator/cancel MergeBrain")

    slow_delivery(pw, cancel)
    await retry(pw, queued)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.dropped(1, held=False)
    assert pw.runner._queued == {}


async def test_cancel_with_no_name_drops_the_only_queued_message(pw):
    await queued_message(pw)
    await pw.say("@gator/cancel")
    assert pw.channel.posted[-1] == commands.dropped(1, held=False)
    await tick(pw)
    assert pw.gateway.sent == []


async def test_cancel_asks_which_of_two_queued_messages_and_takes_a_number(two):
    await baselined(two)
    busy(two)
    await two.say("@gator MergeBrain please rebase")
    await two.say("@gator Reviewer please look")
    await two.say("@gator/cancel")
    assert two.channel.posted[-1] == commands.which_waiting("cancel", ["MergeBrain", "Reviewer"], digits=True)

    await two.say("@gator 2")
    assert two.channel.posted[-1] == commands.dropped(1, held=False)
    idle(two)
    await tick(two)
    assert [s[1] for s in two.gateway.sent] == ["please rebase"]


async def test_a_second_message_does_not_overtake_a_queued_one_once_the_agent_is_idle(pw):
    await queued_message(pw)
    await pw.say("@gator MergeBrain and also this")
    assert pw.channel.posted[-1] == commands.peer_already_queued("MergeBrain")
    assert pw.gateway.sent == []


async def test_a_queued_message_lost_to_a_restart_is_counted(pw):
    await queued_message(pw)
    await pw.runner.shutdown()
    assert pw.state.channel_value(pw.channel.name, "lost_at_shutdown") == 1
    assert pw.gateway.sent == []


async def test_a_queued_message_is_not_sent_to_an_agent_taken_off_the_away_list(pw):
    await queued_message(pw)
    pw.runner._chosen = lambda peer: False
    await tick(pw)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.peer_not_chosen("MergeBrain")
    assert pw.runner._queued == {}


async def test_a_retry_over_the_hourly_limit_is_dropped_with_a_notice(pw):
    queued = await queued_message(pw)
    pw.limit[0] = 1
    pw.runner._peers.limiter.record(queued.session_id)
    await tick(pw)
    assert pw.gateway.sent == []
    assert pw.runner._queued == {}
    assert "MergeBrain" in pw.channel.posted[-1]


async def test_a_retry_that_finds_the_mode_unknown_asks_before_sending(pw):
    await queued_message(pw)
    pw.gateway.unknown = True
    await tick(pw)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1].startswith(commands.mode_unknown("MergeBrain", False).split(".")[0])
    assert pw.runner._queued == {}


# ---------------------------------------------------------------- an older message cannot answer a newer prompt


async def test_a_message_held_for_a_yes_keeps_the_time_it_was_written(pw):
    await baselined(pw)
    pw.gateway.unknown = True
    await pw.say("@gator MergeBrain yes")
    written = pw.runner._asked[1][3]
    seen = []
    real = pw.runner._message_peer

    async def message(*args, **kwargs):
        seen.append(pw.runner._sent_at)
        await real(*args, **kwargs)

    pw.runner._message_peer = message
    pw.clock.now += 30
    await pw.say("@gator 1")
    assert seen == [written]


async def test_a_message_held_for_a_pick_keeps_the_time_it_was_written(tmp_path):
    twins = PeerWorld(tmp_path, entry("Twin", session_id="sid-a", pty="aa"), entry("Twin", session_id="sid-b", pty="bb"))
    await baselined(twins)
    await twins.say("@gator/Twin yes")
    written = twins.runner._menu.sent_at
    seen = []

    async def pick(peer, text=""):
        seen.append((text, twins.runner._sent_at))

    twins.runner._pick_peer = pick
    twins.clock.now += 30
    await twins.say("2")
    assert seen == [("yes", written)]


# ---------------------------------------------------------------- the wake audit keeps its delivery records


@pytest.mark.parametrize(
    "code, state, retrying, audited",
    [
        ("not_ready", "working", True, 0),
        ("busy", "", True, 0),
        ("not_ready", "working", False, 1),
        ("not_ready", "asking", True, 1),
        ("withdrawn", "", True, 0),
    ],
)
async def test_only_a_refusal_that_ends_a_retry_is_audited(monkeypatch, code, state, retrying, audited):
    async def refuse(*args, **kwargs):
        raise agent_wake.WakeRefused(code, BUSY, state=state)

    lines = []
    monkeypatch.setattr(agent_wake, "deliver_entry", refuse)
    monkeypatch.setattr(agent_wake, "audit_refusal", lambda *args: lines.append(args))
    with pytest.raises(PeerRefused):
        await WakeGateway().deliver(
            Peer(entry("MergeBrain")), "hi", "Teams chat", still_wanted=(lambda: True) if retrying else None
        )
    assert len(lines) == audited


async def test_the_wake_gateway_asks_whether_the_message_is_still_wanted_before_typing(monkeypatch):
    typed = []

    async def deliver_entry(sender, e, message, **kw):
        await kw["before_type"]("p1")
        typed.append(message)
        return {"woke": False}

    async def checked(self, pty_id, *, allow_unknown=False):
        return None

    monkeypatch.setattr(agent_wake, "deliver_entry", deliver_entry)
    monkeypatch.setattr(WakeGateway, "_check_permission_mode", checked)
    with pytest.raises(PeerRefused) as raised:
        await WakeGateway().deliver(Peer(entry("MergeBrain")), "hi", "Teams chat", still_wanted=lambda: False)
    assert raised.value.code == "withdrawn" and typed == []


async def test_a_yes_for_an_agent_that_has_gone_types_nothing(pw):
    await baselined(pw)
    pw.gateway.unknown = True
    await pw.say("@gator MergeBrain please rebase")
    pw.gateway.listed = [entry("Other")]
    await pw.say("@gator 1")
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.summon_unreachable("MergeBrain")


# ---------------------------------------------------------------- what else can happen while a message waits


async def test_a_cancel_number_for_a_message_already_sent_reaches_no_agent(two):
    await baselined(two)
    busy(two)
    await two.say("@gator MergeBrain please rebase")
    await two.say("@gator Reviewer please look")
    await two.say("@gator/cancel")
    idle(two)
    await tick(two)
    sent = list(two.gateway.sent)
    await two.say("@gator 1")
    assert two.channel.posted[-1] == commands.nothing_waiting()
    assert two.gateway.sent == sent and two.host.delivered == []


async def test_a_queued_message_lost_to_a_killed_backend_is_counted(pw):
    await queued_message(pw)
    after = PeerWorld(pw.tmp, entry("MergeBrain"))
    await after.runner.restore()
    assert commands.restarted(0, 0, lost=1) in after.channel.posted
    assert after.state.channel_value(after.channel.name, "queued_unsent") is None


async def test_a_queued_message_lost_to_a_shutdown_is_not_counted_twice(pw):
    await queued_message(pw)
    await pw.runner.shutdown()
    after = PeerWorld(pw.tmp, entry("MergeBrain"))
    await after.runner.restore()
    assert commands.restarted(0, 0, lost=1) in after.channel.posted


async def test_nothing_queued_is_typed_while_stop_all_is_still_stopping(pw):
    queued = await queued_message(pw)
    release = asyncio.Event()
    stop_all = pw.service.stop_all
    stopping = []

    async def slow_stop_all():
        await release.wait()
        return await stop_all()

    async def start_stopping():
        stopping.append(asyncio.ensure_future(pw.runner._stop_all()))
        await asyncio.sleep(0)

    pw.service.stop_all = slow_stop_all
    slow_delivery(pw, start_stopping)
    await retry(pw, queued)
    release.set()
    await stopping[0]
    assert pw.gateway.sent == []


async def test_taking_an_agent_off_the_away_list_while_a_retry_waits_keeps_it_from_being_typed(pw):
    queued = await queued_message(pw)

    async def unchoose():
        pw.runner._chosen = lambda peer: False

    slow_delivery(pw, unchoose)
    await retry(pw, queued)
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.peer_not_chosen("MergeBrain")


async def test_a_yes_types_nothing_when_the_agents_terminal_now_belongs_to_another(pw):
    await baselined(pw)
    pw.gateway.unknown = True
    await pw.say("@gator MergeBrain please rebase")
    pw.gateway.listed = [{**entry("Other"), "pty_id": entry("MergeBrain")["pty_id"]}]
    await pw.say("@gator 1")
    assert pw.gateway.sent == []
    assert pw.channel.posted[-1] == commands.summon_unreachable("MergeBrain")


# ---------------------------------------------------------------- a list of agents and a prompt both take replies


async def twins_with_a_session(tmp_path):
    twins = PeerWorld(tmp_path, entry("Twin", session_id="sid-a", pty="aa"), entry("Twin", session_id="sid-b", pty="bb"))
    await baselined(twins)
    await twins.say("@gator run the tests")
    await twins.settle()
    return twins


async def test_a_numbered_prompt_closes_a_list_holding_a_message_and_says_it_was_not_sent(tmp_path):
    twins = await twins_with_a_session(tmp_path)
    await twins.say("@gator/Twin please rebase")
    await show(twins, "pty-1", BASH_PERMISSION)
    assert twins.channel.posted[-1] == commands.pick_closed()
    await twins.say("1")
    assert twins.host.typed == [("pty-1", (prompts.ENTER,))]
    assert twins.gateway.sent == []


async def test_a_prompt_with_no_numbers_leaves_the_list_open(tmp_path):
    twins = await twins_with_a_session(tmp_path)
    await twins.say("@gator/Twin please rebase")
    await show(twins, "pty-1", {"tool_name": "mcp__tracker__create", "tool_input": {}})
    assert commands.pick_closed() not in twins.channel.posted
    await twins.say("2")
    assert [sent[1] for sent in twins.gateway.sent] == ["please rebase"]


async def test_allow_answers_the_prompt_while_a_list_is_open(tmp_path):
    twins = await twins_with_a_session(tmp_path)
    await show(twins, "pty-1", BASH_PERMISSION)
    await twins.say("@gator/summon")
    await twins.say("allow")
    assert twins.host.typed == [("pty-1", (prompts.ENTER,))]
    assert commands.summon_no_match("allow") not in twins.channel.posted


async def test_a_failed_stop_all_does_not_hold_queued_messages_for_good(pw):
    queued = await queued_message(pw)

    async def stop_all():
        return [], [SimpleNamespace(short="budget")]

    pw.service.stop_all = stop_all
    await pw.runner._stop_all()

    async def nothing():
        pass

    slow_delivery(pw, nothing)
    await retry(pw, queued)
    assert len(pw.gateway.sent) == 1


async def test_a_queued_message_is_still_held_when_its_count_cannot_be_saved(pw):
    def full_disk(count):
        raise OSError("no space left")

    pw.runner._queued._record = full_disk
    queued = await queued_message(pw)
    assert list(pw.runner._queued.values()) == [queued]
    assert pw.channel.posted[-1] == commands.peer_queued("MergeBrain")


async def two_twins_queued(tmp_path):
    twins = PeerWorld(tmp_path, entry("Twin", session_id="sid-a", pty="aa"), entry("Twin", session_id="sid-b", pty="bb"))
    await baselined(twins)
    peers = twins.runner._ordered(await twins.runner._peer_list(refresh=True))
    for peer, text in zip(peers, ("please rebase", "run the tests")):
        await twins.runner._queue(peer, text, "project")
    return twins, {queued.text: sid for sid, queued in twins.runner._queued.items()}


@pytest.mark.parametrize("command", ["@gator/cancel", "@gator/cancel Twin"])
async def test_a_number_drops_only_one_of_two_agents_that_share_a_name(tmp_path, command):
    twins, queued = await two_twins_queued(tmp_path)
    await twins.say(command)
    assert twins.channel.posted[-1] == commands.which_waiting(
        "cancel", ["Twin", "Twin"], previews=["please rebase", "run the tests"], bare=False
    )
    await twins.say("@gator 2")
    assert list(twins.runner._queued) == [queued["please rebase"]]
    assert twins.channel.posted[-1] == commands.dropped(1, held=False)


async def test_shared_names_leave_no_number_to_pick_while_a_prompt_is_showing(tmp_path):
    twins, queued = await two_twins_queued(tmp_path)
    twins.runner._prompt_showing = lambda: True
    await twins.say("@gator/cancel")
    assert twins.channel.posted[-1] == commands.which_waiting(
        "cancel", ["Twin", "Twin"], digits=False, previews=["please rebase", "run the tests"]
    )
    twins.runner._prompt_showing = lambda: False
    await twins.say("1")
    assert sorted(twins.runner._queued) == sorted(queued.values())
