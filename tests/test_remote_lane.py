"""A project's remote session is one lane: it sleeps when the idle sweep suspends it and wakes by
its own session id on the next message. Nothing here may start a second session in its place."""

import asyncio

import pytest

from remote import commands
from remote.service import WAKE_MIN_INTERVAL, Aborted, Refusal, RemoteError
from remote.session_host import HostError, RestoredSession
from tests.test_remote_runner import BUDGET, OTHER, World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


async def asleep(w, text="first task"):
    """A baselined chat with one lane that the idle sweep has since suspended."""
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, f"@gator {text}"))
    w.host.suspend("pty-1")
    return w.service.list()[0]


async def woken(w):
    await asyncio.gather(*list(w.runner._wakes))


def posted(w):
    return "\n".join(w.channel.posted)


async def test_a_started_lane_is_stored_with_its_project_session_and_state(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    lane = w.state.lanes("teams")["budget"]
    assert (lane["project_id"], lane["pty_id"], lane["short"]) == ("budget", "pty-1", "remote-1")
    assert lane["vendor_session_id"] == "vendor-1"
    assert lane["state"] == "live"
    assert lane["last_activity"] == w.clock.now


async def test_a_sleeping_lane_is_not_reported_as_an_exited_process(w):
    await asleep(w)
    await w.runner.tick()
    assert "exited" not in posted(w)
    assert w.service.list()[0].state == "sleeping"
    assert w.state.lanes("teams")["budget"]["state"] == "sleeping"


async def test_list_and_status_say_sleeping(w):
    await asleep(w)
    await w.runner.tick()
    await w.feed(w.msg(102, "@gator list"))
    assert "1. remote-1 · Budget · sleeping" in w.channel.posted[-1]
    await w.feed(w.msg(103, "@gator status remote-1"))
    assert w.channel.posted[-1] == commands.session_status(
        "remote-1", "sleeping", w.clock.now, w.clock.now, project="Budget"
    )


async def test_a_lane_that_wakes_on_its_own_is_live_again_at_the_next_tick(w):
    await asleep(w)
    await w.runner.tick()
    w.host.sleeping_ids.discard("pty-1")
    w.host.alive_ids.add("pty-1")
    await w.runner.tick()
    assert w.service.list()[0].state == "live"
    assert w.state.lanes("teams")["budget"]["state"] == "live"


async def test_a_live_lane_whose_process_vanished_still_reports_the_exit_once(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.alive_ids.discard("pty-1")
    await w.runner.tick()
    await w.runner.tick()
    assert posted(w).count(commands.agent_exited("remote-1", project="Budget")) == 1
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_a_sleeping_lane_whose_save_vanished_says_it_is_gone_and_is_dropped(w):
    await asleep(w)
    await w.runner.tick()
    w.host.sleeping_ids.discard("pty-1")
    await w.runner.tick()
    assert commands.lane_lost("remote-1", project="Budget") in w.channel.posted
    assert "exited" not in posted(w)
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_the_next_message_acks_at_once_and_wakes_the_same_session_in_the_background(w):
    gate = w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    assert w.channel.posted[-1] == commands.waking("remote-1", project="Budget")
    assert w.host.delivered == [("pty-1", "first task")]
    assert w.service.list()[0].waking is True
    gate.set()
    await woken(w)
    assert w.host.delivered[-1] == ("pty-1", "second task")
    assert w.host.n == 1
    lane = w.service.list()[0]
    assert (lane.state, lane.waking) == ("live", False)
    assert w.state.lanes("teams")["budget"]["state"] == "live"


async def test_the_polling_loop_keeps_running_while_a_lane_wakes(w):
    w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await w.feed(w.msg(103, "@gator list"))
    await w.runner.tick()
    assert "remote-1" in w.channel.posted[-1]
    assert w.host.woken[0][0] == "pty-1"
    w.host.wake_gate.set()
    await woken(w)


async def test_the_wake_resumes_with_the_lane_labels_so_it_stays_pinned(w):
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    pty_id, project_id, labels = w.host.woken[0]
    assert (pty_id, project_id) == ("pty-1", "budget")
    assert labels["remote_channel"] == "teams"
    assert labels["remote_short"] == "remote-1"


async def test_a_second_message_while_the_lane_wakes_does_not_wake_it_twice(w):
    gate = w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await w.feed(w.msg(103, "@gator third task"))
    assert w.channel.posted[-1] == commands.still_waking("remote-1", project="Budget")
    gate.set()
    await woken(w)
    assert len(w.host.woken) == 1
    await w.settle()
    assert w.host.delivered == [("pty-1", "first task"), ("pty-1", "second task"), ("pty-1", "third task")]


async def test_a_wake_that_failed_is_reported_and_no_fresh_session_is_started(w):
    w.host.wake_error = HostError("The session could not be woken.")
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    assert w.channel.posted[-1] == commands.wake_failed("remote-1", "The session could not be woken.", project="Budget")
    assert w.host.n == 1
    assert w.host.delivered == [("pty-1", "first task")]
    lane = w.service.list()[0]
    assert (lane.state, lane.waking) == ("sleeping", False)


async def test_an_unexpected_wake_error_is_reported_too(w):
    w.host.wake_error = RuntimeError("boom")
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    assert "could not be woken" in w.channel.posted[-1]
    assert w.host.n == 1
    assert w.service.list()[0].waking is False


async def test_a_lane_that_just_failed_to_wake_is_not_retried_in_a_burst(w):
    w.host.wake_error = HostError("The session could not be woken.")
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    await w.feed(w.msg(103, "@gator third task"))
    assert "Try again in" in w.channel.posted[-1]
    assert len(w.host.woken) == 1
    w.clock.now += WAKE_MIN_INTERVAL + 1
    w.host.wake_error = None
    await w.feed(w.msg(104, "@gator fourth task"))
    await woken(w)
    assert len(w.host.woken) == 2
    assert w.host.delivered[-1] == ("pty-1", "fourth task")


async def test_a_wake_that_cannot_ever_work_fails_the_lane_until_it_is_stopped(w):
    w.host.wake_error = HostError("The saved session is gone, so it cannot be woken.", True)
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    assert w.service.list()[0].state == "failed"
    assert w.state.lanes("teams")["budget"]["state"] == "failed"
    w.clock.now += WAKE_MIN_INTERVAL + 1
    await w.feed(w.msg(103, "@gator third task"))
    assert w.channel.posted[-1] == commands.wake_failed(
        "remote-1", "The saved session is gone, so it cannot be woken.", permanent=True, project="Budget"
    )
    assert "Send your message again" not in w.channel.posted[-1]
    assert len(w.host.woken) == 1
    assert w.host.n == 1


async def test_a_failed_lane_shows_in_status_and_starts_fresh_only_after_stop(w):
    w.host.wake_error = HostError("The saved session is gone.", True)
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    await w.feed(w.msg(103, "@gator status remote-1"))
    assert "Could not be woken" in w.channel.posted[-1]
    await w.feed(w.msg(104, "@gator stop remote-1"))
    assert w.service.list() == []
    await w.feed(w.msg(105, "@gator a new beginning"))
    assert w.host.n == 2
    assert w.host.delivered[-1] == ("pty-2", "a new beginning")


async def test_a_second_start_in_a_project_with_a_sleeping_lane_is_refused(w):
    await asleep(w)
    with pytest.raises(Refusal, match="Already has a session"):
        await w.service.start(BUDGET, "again")
    assert w.host.n == 1


async def test_turning_remote_control_off_while_a_lane_wakes_sends_nothing_and_says_nothing(w):
    gate = w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await asyncio.sleep(0)
    w.runner.sync_enabled(False)
    assert w.host.woke_with[0][1]() is True
    gate.set()
    await woken(w)
    assert w.host.delivered == [("pty-1", "first task")]
    assert w.channel.posted == [commands.waking("remote-1", project="Budget")]
    assert w.service.list()[0].waking is False


async def test_a_wake_is_not_started_once_the_arm_cap_has_run_out(w):
    session = await asleep(w)
    w.service.begin_wake(session)
    with pytest.raises(Aborted):
        await w.service.wake(session, "late", proceed=lambda: False)
    assert w.host.woken == []
    assert session.waking is False


async def test_shutting_down_ends_the_background_wakes(w):
    w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await asyncio.sleep(0)
    tasks = list(w.runner._wakes)
    assert tasks
    await w.runner.shutdown()
    assert all(t.done() for t in tasks)
    assert w.service.list()[0].waking is False
    assert w.host.delivered == [("pty-1", "first task")]


async def test_a_message_that_arrives_mid_wake_gets_the_short_waking_line_and_follows_the_first(w):
    gate = w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await w.feed(w.msg(103, "@gator third task"))
    assert w.channel.posted[-1] == commands.still_waking("remote-1", project="Budget")
    gate.set()
    await woken(w)
    await w.settle()
    assert [t for _, t in w.host.delivered] == ["first task", "second task", "third task"]


async def test_nothing_wakes_once_remote_control_has_expired(w):
    await asleep(w)
    w.guard.disarm()
    await w.feed(w.msg(102, "@gator second task"))
    assert w.host.woken == []
    assert w.runner._wakes == set()


async def test_an_idle_sleeping_lane_is_kept_not_expired(tmp_path):
    w = World(tmp_path)
    w.service._idle = 3600
    await asleep(w)
    await w.runner.tick()
    w.clock.now += 10 * 3600
    w.guard.arm()
    await w.service.tick()
    assert w.host.killed == []
    assert [s.state for s in w.service.list()] == ["sleeping"]
    assert w.state.lanes("teams")["budget"]["state"] == "sleeping"


async def test_an_idle_live_lane_expires_and_is_closed_cleanly(tmp_path):
    w = World(tmp_path)
    w.service._idle = 3600
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.clock.now += 3600
    w.guard.arm()
    await w.service.tick()
    assert w.host.killed == ["pty-1"]
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_a_host_that_does_not_answer_never_costs_a_lane_its_place(w):
    await asleep(w)
    await w.runner.tick()
    w.host.unreachable = True
    await w.runner.tick()
    assert [s.state for s in w.service.list()] == ["sleeping"]
    assert w.state.lanes("teams")["budget"]["state"] == "sleeping"
    assert commands.lane_lost("remote-1", project="Budget") not in w.channel.posted
    assert "exited" not in posted(w)


async def test_a_message_to_a_lane_shown_asleep_that_was_resumed_by_hand_goes_straight_in(w):
    await asleep(w)
    await w.runner.tick()
    w.host.sleeping_ids.discard("pty-1")
    w.host.alive_ids.add("pty-1")
    await w.feed(w.msg(102, "@gator second task"))
    assert w.host.woken == []
    await w.settle()
    assert w.host.delivered[-1] == ("pty-1", "second task")
    assert w.service.list()[0].state == "live"


async def test_a_send_that_finds_the_process_suspended_meanwhile_wakes_instead_of_failing(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    real = w.host.deliver

    async def suspended_once(pty_id, text, proceed=None):
        w.host.deliver = real
        w.host.suspend(pty_id)
        raise HostError("The session exited before it was ready.")

    w.host.deliver = suspended_once
    await w.feed(w.msg(102, "@gator second task"))
    await w.settle()
    assert commands.waking("remote-1", project="Budget") in w.channel.posted
    assert [p for p, _, _ in w.host.woken] == ["pty-1"]
    await w.settle()
    assert w.host.delivered[-1] == ("pty-1", "second task")


async def test_a_send_that_fails_for_another_reason_says_so_with_the_session_prefix(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))

    async def refuse(pty_id, text, proceed=None):
        raise HostError("Someone is using that session in AI Gator right now.")

    w.host.deliver = refuse
    await w.feed(w.msg(102, "@gator second task"))
    await asyncio.gather(*list(w.runner._wakes), return_exceptions=True)
    assert w.channel.posted[-1] == commands.send_failed(
        "remote-1", "Someone is using that session in AI Gator right now.", project="Budget"
    )


async def test_stop_all_closes_a_sleeping_lane_and_drops_what_was_saved(w):
    await asleep(w)
    await w.runner.tick()
    await w.feed(w.msg(102, "@gator/stopall"))
    assert w.host.killed == ["pty-1"]
    assert w.host.sleeping_ids == set()
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_stop_of_a_sleeping_lane_by_name_closes_it(w):
    await asleep(w)
    await w.feed(w.msg(102, "@gator stop remote-1"))
    assert w.host.killed == ["pty-1"]
    assert w.state.lanes("teams") == {}


async def test_a_sleeping_lane_survives_a_backend_restart_and_wakes_there(w):
    await asleep(w)
    await w.runner.tick()
    w.restart()
    await w.runner.restore()
    lane = w.service.list()[0]
    assert (lane.short, lane.pty_id, lane.vendor_session_id, lane.state) == ("remote-1", "pty-1", "vendor-1", "sleeping")
    await w.feed(w.msg(103, "@gator list"))
    assert "sleeping" in w.channel.posted[-1]
    await w.feed(w.msg(104, "@gator second task"))
    await woken(w)
    assert w.host.delivered[-1] == ("pty-1", "second task")
    assert w.host.n == 1


async def test_a_failed_lane_survives_a_restart_as_failed(w):
    w.host.wake_error = HostError("The saved session is gone.", True)
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    w.restart()
    await w.runner.restore()
    assert w.service.list()[0].state == "failed"


async def test_a_stored_lane_with_neither_process_nor_save_is_dropped_on_restart(w):
    await asleep(w)
    w.host.sleeping_ids.clear()
    w.restart()
    await w.runner.restore()
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_a_live_session_found_after_a_restart_replaces_a_stale_lane_with_nothing_saved(w):
    await asleep(w)
    w.host.sleeping_ids.clear()
    w.host.restorable = [
        RestoredSession(
            pty_id="pty-5", project=BUDGET, short="budget", vendor_session_id="vendor-5", created_at=w.clock.now
        )
    ]
    w.host.alive_ids.add("pty-5")
    w.restart()
    await w.runner.restore()
    sessions = w.service.list()
    assert [(s.pty_id, s.state) for s in sessions] == [("pty-5", "live")]
    assert [lane["pty_id"] for lane in w.state.lanes("teams").values()] == ["pty-5"]
    assert w.host.killed == ["pty-1"]


async def test_a_newer_terminal_never_costs_a_sleeping_lane_its_saved_session(w):
    session = await asleep(w)
    w.host.restorable = [
        RestoredSession(
            pty_id="pty-5", project=BUDGET, short="budget", vendor_session_id="vendor-5", created_at=w.clock.now
        )
    ]
    w.host.alive_ids.add("pty-5")
    w.restart()
    await w.runner.restore()
    assert [(s.pty_id, s.state) for s in w.service.list()] == [("pty-1", "failed")]
    assert w.host.killed == []
    assert w.host.sleeping_ids == {"pty-1"}
    assert "pty-5" in w.host.alive_ids
    assert w.state.lanes("teams")["budget"]["state"] == "failed"
    assert commands.lane_replaced(session.short, project="Budget") in w.channel.posted
    assert sum(text == commands.lane_replaced(session.short, project="Budget") for text in w.channel.posted) == 1
    await w.feed(w.msg(103, "@gator again"))
    assert "stop remote-1" in w.channel.posted[-1]
    await w.feed(w.msg(104, "@gator stop remote-1"))
    assert w.host.killed == ["pty-1"]
    assert w.host.sleeping_ids == set()


async def test_a_newer_terminal_does_not_replace_a_lane_whose_session_is_saved_on_disk(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.alive_ids.discard("pty-1")
    w.host.saved_ids.add("vendor-1")
    w.host.restorable = [
        RestoredSession(
            pty_id="pty-5", project=BUDGET, short="budget", vendor_session_id="vendor-5", created_at=w.clock.now
        )
    ]
    w.host.alive_ids.add("pty-5")
    w.restart()
    await w.runner.restore()
    assert [(s.pty_id, s.state) for s in w.service.list()] == [("pty-1", "failed")]
    assert w.host.killed == []


async def test_a_second_running_terminal_for_a_project_is_left_alone_and_reported(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.restorable = [
        RestoredSession(pty_id=p, project=BUDGET, short="budget", vendor_session_id=f"v-{p}", created_at=w.clock.now)
        for p in ("pty-1", "pty-7")
    ]
    w.host.alive_ids.add("pty-7")
    w.restart()
    await w.runner.restore()
    assert [s.pty_id for s in w.service.list()] == ["pty-1"]
    assert w.host.killed == []
    assert "pty-7" in w.host.alive_ids
    assert any("second remote terminal" in text for text in w.channel.posted)


async def test_a_live_lane_whose_process_died_while_the_backend_was_down_sleeps_when_its_session_is_saved(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.alive_ids.discard("pty-1")
    w.host.saved_ids.add("vendor-1")
    w.restart()
    await w.runner.restore()
    assert [s.state for s in w.service.list()] == ["sleeping"]
    await w.feed(w.msg(103, "@gator second task"))
    await woken(w)
    assert w.host.delivered[-1] == ("pty-1", "second task")
    assert w.host.n == 1


async def test_a_live_lane_whose_process_died_with_nothing_saved_is_dropped_on_restore(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.alive_ids.discard("pty-1")
    w.restart()
    await w.runner.restore()
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}


async def test_lanes_of_different_projects_sleep_and_wake_independently(w):
    await asleep(w)
    other = await w.service.start(OTHER, "other task")
    assert other.state == "live"
    await w.runner.tick()
    await w.feed(w.msg(102, "@gator remote-2 more"))
    assert w.host.woken == []
    await w.settle()
    assert w.host.delivered[-1] == ("pty-2", "more")
    await w.feed(w.msg(103, "@gator remote-1 second task"))
    await woken(w)
    assert [p for p, _, _ in w.host.woken] == ["pty-1"]
    assert any(text.startswith(commands.agent_prefix("remote-1", "Budget", True)) for text in w.channel.posted)


async def test_a_message_to_a_lane_the_sweep_suspended_since_the_last_tick_still_wakes_it(w):
    await w.feed(w.msg(100, "old note"))
    await w.feed(w.msg(101, "@gator first task"))
    w.host.suspend("pty-1")
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    assert w.host.woken[0][0] == "pty-1"
    assert w.host.delivered[-1] == ("pty-1", "second task")


async def test_a_stop_during_the_wake_waits_for_the_spawn_and_then_closes_what_came_up(tmp_path):
    w = World(tmp_path)
    gate = w.host.wake_gate = asyncio.Event()
    session = await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await asyncio.sleep(0)
    stopping = asyncio.create_task(w.service.stop(session.id))
    await asyncio.sleep(0)
    assert not stopping.done()
    gate.set()
    await stopping
    await woken(w)
    assert w.host.killed[-1] == "pty-1"
    assert w.host.alive_ids == set()
    assert w.host.delivered == [("pty-1", "first task")]
    assert w.service.list() == []
    assert w.state.lanes("teams") == {}
    assert w.channel.posted[-1] == commands.agent_stopped("remote-1", project="Budget")
    assert not any("Nothing was sent" in text for text in w.channel.posted)


async def test_stop_all_during_a_wake_closes_what_came_up_too(tmp_path):
    w = World(tmp_path)
    gate = w.host.wake_gate = asyncio.Event()
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await asyncio.sleep(0)
    stopping = asyncio.create_task(w.service.stop_all())
    await asyncio.sleep(0)
    gate.set()
    stopped, failed = await stopping
    await woken(w)
    assert (len(stopped), failed) == (1, [])
    assert w.host.alive_ids == set()
    assert w.host.delivered == [("pty-1", "first task")]


# ------------------------------------------------ a lane whose session is open in another terminal

async def open_elsewhere(w, *, peer_state="live"):
    """A sleeping lane whose saved session the user has since resumed in a terminal of their own."""
    lane = await asleep(w)
    w.host.elsewhere[lane.pty_id] = "pty-open"
    return lane


def terminal_entry():
    return {
        "state": "live", "pty_id": "pty-open", "agent": "claude", "project_id": "budget",
        "session_id": "vendor-1", "title": "Releases",
    }


@pytest.fixture
def pw(tmp_path):
    from tests.test_remote_peers import PeerWorld

    return PeerWorld(tmp_path, terminal_entry())


async def test_a_lane_open_in_another_terminal_gets_the_message_there_and_is_never_woken(pw):
    await open_elsewhere(pw)
    await pw.feed(pw.msg(102, "@gator is it done yet"))
    assert pw.gateway.sent == [("Releases", "is it done yet", "Teams chat")]
    assert pw.host.woken == []
    assert pw.channel.posted[-1] == commands.peer_sent("Releases", False)
    assert commands.waking("remote-1", project="Budget") not in pw.channel.posted
    assert pw.host.killed == [] and pw.host.n == 1
    assert [s.short for s in pw.service.list()] == ["remote-1"]


async def test_the_reply_of_the_open_terminal_is_watched_for(pw):
    await open_elsewhere(pw)
    await pw.feed(pw.msg(102, "@gator is it done yet"))
    assert [s.pty_id for s in pw.service.watched("adopted")] == ["pty-open"]


async def test_an_open_terminal_that_is_busy_is_told_so_and_nothing_else_happens(pw):
    await open_elsewhere(pw)
    pw.gateway.refuse, pw.gateway.refuse_code = "The agent is busy with a turn.", "not_ready"
    await pw.feed(pw.msg(102, "@gator is it done yet"))
    assert pw.channel.posted[-1] == commands.peer_refused("Releases", "The agent is busy with a turn.")
    assert "busy with a turn" in pw.channel.posted[-1]
    assert "Send your message again to retry" not in posted(pw)
    assert pw.host.woken == [] and pw.host.killed == [] and pw.host.n == 1
    assert [s.short for s in pw.service.list()] == ["remote-1"]


async def test_an_open_terminal_waiting_on_a_prompt_is_told_so(pw):
    await open_elsewhere(pw)
    reason = "The agent is waiting for the user to answer a permission prompt."
    pw.gateway.refuse, pw.gateway.refuse_code = reason, "not_ready"
    await pw.feed(pw.msg(102, "@gator go on"))
    assert reason in pw.channel.posted[-1]
    assert pw.host.woken == [] and pw.host.n == 1


async def test_an_open_terminal_that_cannot_be_messaged_keeps_the_lane_and_says_so_once(pw):
    await open_elsewhere(pw)
    pw.gateway.refuse, pw.gateway.refuse_code = "It is set to run without asking for permission.", "unsafe_mode"
    await pw.feed(pw.msg(102, "@gator second task"))
    assert pw.host.woken == []
    assert pw.host.killed == []
    assert pw.host.n == 1
    assert pw.host.delivered == [("pty-1", "first task")]
    note = commands.lane_opened_elsewhere("remote-1", project="Budget")
    assert pw.channel.posted[-1] == note
    assert pw.channel.posted.count(note) == 1
    assert "stop remote-1" in note and "another terminal" in note
    assert [(s.pty_id, s.state) for s in pw.service.list()] == [("pty-1", "failed")]
    assert "Send your message again to retry" not in posted(pw)


async def test_a_lane_whose_open_terminal_is_not_a_reachable_agent_is_kept_and_never_killed(w):
    await open_elsewhere(w)
    await w.feed(w.msg(102, "@gator second task"))
    assert w.host.woken == [] and w.host.killed == [] and w.host.n == 1
    assert w.channel.posted[-1] == commands.lane_opened_elsewhere("remote-1", project="Budget")
    assert commands.waking("remote-1", project="Budget") not in w.channel.posted
    assert w.state.lanes("teams")["budget"]["pty_id"] == "pty-1"
    assert w.state.lanes("teams")["budget"]["state"] == "failed"
    await w.feed(w.msg(103, "@gator again"))
    assert "stop remote-1" in w.channel.posted[-1]
    assert w.host.n == 1


async def test_a_live_terminal_that_replaced_the_lane_is_never_killed_on_restore(w):
    session = await asleep(w)
    w.host.alive_ids.add(session.pty_id)
    w.host.sleeping_ids.clear()
    w.host.restorable = [
        RestoredSession(
            pty_id="pty-5", project=BUDGET, short="budget", vendor_session_id="vendor-5", created_at=w.clock.now
        )
    ]
    w.host.alive_ids.add("pty-5")
    w.restart()
    await w.runner.restore()
    assert w.host.killed == []
    assert w.state.lanes("teams")["budget"]["pty_id"] == "pty-1"
    assert w.state.lanes("teams")["budget"]["state"] == "failed"
    assert [(s.pty_id, s.state) for s in w.service.list()] == [("pty-1", "failed")]
    assert w.channel.posted.count(commands.lane_replaced(session.short, project="Budget")) == 1


async def test_a_refusal_that_cannot_succeed_never_says_to_send_again(w):
    await open_elsewhere(w)
    await w.feed(w.msg(102, "@gator second task"))
    await w.feed(w.msg(103, "@gator again"))
    assert "retry" not in posted(w)
    assert commands.waking("remote-1", project="Budget") not in w.channel.posted


async def test_a_session_opened_elsewhere_while_it_wakes_is_routed_the_same_way(pw):
    gate = pw.host.wake_gate = asyncio.Event()
    lane = await asleep(pw)
    await pw.feed(pw.msg(102, "@gator second task"))
    assert pw.channel.posted[-1] == commands.waking("remote-1", project="Budget")
    pw.host.elsewhere[lane.pty_id] = "pty-open"
    gate.set()
    await woken(pw)
    assert pw.gateway.sent == [("Releases", "second task", "Teams chat")]
    assert pw.channel.posted[-1] == commands.peer_sent("Releases", False)
    assert lane.waking is False


async def test_messages_queued_during_a_wake_follow_the_first_to_the_terminal_it_moved_to(pw):
    gate = pw.host.wake_gate = asyncio.Event()
    lane = await asleep(pw)
    await pw.feed(pw.msg(102, "@gator second task"))
    await pw.feed(pw.msg(103, "@gator third task"))
    await pw.feed(pw.msg(104, "@gator fourth task"))
    pw.host.elsewhere[lane.pty_id] = "pty-open"
    gate.set()
    await woken(pw)
    burst = "second task [next message] third task [next message] fourth task"
    assert [text for _, text, _ in pw.gateway.sent] == [burst]
    assert lane.queued == []


async def test_messages_queued_during_a_wake_are_reported_unsent_when_the_terminal_it_moved_to_cannot_take_them(w):
    gate = w.host.wake_gate = asyncio.Event()
    lane = await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await w.feed(w.msg(103, "@gator third task"))
    w.host.elsewhere[lane.pty_id] = "pty-open"
    gate.set()
    await woken(w)
    assert w.host.killed == [] and w.host.n == 1
    assert w.channel.posted.count(commands.lane_opened_elsewhere("remote-1", project="Budget")) == 1
    assert commands.queued_not_sent("remote-1", 1, project="Budget") in w.channel.posted
    assert lane.state == "failed"


async def test_a_session_that_stopped_being_open_elsewhere_while_it_woke_is_not_blamed_on_the_terminal(w):
    from remote.session_host import OPEN_ELSEWHERE_MESSAGE, OpenElsewhere

    w.host.wake_error = OpenElsewhere(OPEN_ELSEWHERE_MESSAGE)
    await asleep(w)
    await w.feed(w.msg(102, "@gator second task"))
    await woken(w)
    assert "another terminal" not in posted(w)
    assert w.channel.posted[-1] == commands.wake_failed(
        "remote-1", "The session changed while it was waking.", project="Budget"
    )


async def test_a_host_that_cannot_be_asked_where_the_session_is_wakes_nothing(w):
    await asleep(w)
    w.host.unreachable = True
    await w.feed(w.msg(102, "@gator second task"))
    assert w.host.woken == []
    assert commands.waking("remote-1", project="Budget") not in w.channel.posted


async def test_stop_all_lists_the_sessions_asleep_and_the_prompts_that_were_waiting(w):
    lane = await asleep(w)
    await w.service.needs_wake(lane)
    assert lane.state == "sleeping"
    await w.feed(w.msg(102, "@gator/stopall"))
    assert w.channel.posted[-1] == commands.stopped(1, asleep=["remote-1"])
    assert "Asleep, so their saved sessions are gone: remote-1." in w.channel.posted[-1]


async def test_the_12_hour_end_lists_the_sessions_asleep(w):
    lane = await asleep(w)
    await w.service.needs_wake(lane)
    w.clock.now += 12 * 3600 + 1
    await w.runner.tick()
    assert w.channel.posted[-1] == commands.timed_out(12 * 3600, asleep=["remote-1"])
