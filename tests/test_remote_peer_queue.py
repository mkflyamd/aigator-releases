"""A chat message to an agent that is mid-turn waits for it to finish, instead of being refused."""

import asyncio

import pytest

import agent_wake
from remote import commands
from remote.peers import Peer, PeerRefused, WakeGateway
from remote.loop import RemoteLoop
from remote.runner import QUEUE_RETRY_SECONDS
from tests.test_remote_peers import PeerWorld, entry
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

    async def gated(peer, text, sender_name, *, allow_unknown=False):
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

    async def deliver_then_switch_off(peer, text, sender_name, *, allow_unknown=False):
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

    async def broken(peer, text, sender_name, *, allow_unknown=False):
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
