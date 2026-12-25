import threading
import time

import pytest
from remote import commands
from remote import loop as remote_loop
from remote.awake import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, KeepAwake
from remote.channel import InboundMessage
from remote.master import ARM_SECONDS
from tests.test_remote_loop import PollingChannel, Setup


class FakeExecutionState:
    def __init__(self):
        self.calls = []
        self.threads = set()

    def __call__(self, flags):
        self.calls.append(flags)
        self.threads.add(threading.get_ident())
        return True


def wait_for(condition, seconds=2.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def test_it_holds_only_the_system_awake_and_releases_on_the_same_thread():
    fake = FakeExecutionState()
    awake = KeepAwake(fake, every=60)
    awake.want(True)
    assert wait_for(lambda: awake.held)
    assert fake.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]
    assert not fake.calls[0] & 0x2
    awake.want(False)
    assert wait_for(lambda: not awake.held)
    assert fake.calls[-1] == ES_CONTINUOUS
    assert len(fake.threads) == 1


def test_it_renews_the_hold_while_wanted_and_keeps_one_thread_across_turns():
    fake = FakeExecutionState()
    awake = KeepAwake(fake, every=0.01)
    awake.want(True)
    assert wait_for(lambda: len(fake.calls) >= 4)
    awake.want(False)
    assert wait_for(lambda: not awake.held)
    awake.want(True)
    assert wait_for(lambda: awake.held)
    awake.want(False)
    assert wait_for(lambda: not awake.held)
    assert len(fake.threads) == 1
    assert threading.active_count() < 50


def test_a_refused_hold_is_not_reported_as_held():
    awake = KeepAwake(lambda flags: False, every=60)
    awake.want(True)
    assert wait_for(lambda: awake._thread is not None)
    time.sleep(0.05)
    assert awake.held is False
    awake.want(False)


@pytest.fixture
def awake(monkeypatch):
    fake = FakeExecutionState()
    held = KeepAwake(fake, every=60)
    monkeypatch.setattr(remote_loop, "_awake", held)
    yield held
    held.want(False)
    remote_loop._running[:] = []


async def test_it_is_held_from_turn_on_and_released_on_every_way_out(s, awake):
    remote_loop._running[:] = [s.loop]
    s.master.arm()
    s.enabled = True
    await s.loop.step()
    remote_loop._sync_awake()
    assert wait_for(lambda: awake.held)
    assert remote_loop.overview()["keep_awake_held"] is True

    s.enabled = False
    await s.loop.step()
    remote_loop._sync_awake()
    assert wait_for(lambda: not awake.held)
    assert remote_loop.overview()["keep_awake_held"] is False


async def test_stopall_releases_it(s, awake):
    remote_loop._running[:] = [s.loop]
    s.master.arm()
    s.enabled = True
    await s.loop.step()
    remote_loop._sync_awake()
    assert wait_for(lambda: awake.held)
    s.guard.disarm()
    remote_loop._sync_awake()
    assert wait_for(lambda: not awake.held)


async def test_the_twelve_hour_limit_releases_it(s, awake):
    remote_loop._running[:] = [s.loop]
    s.master.arm()
    s.enabled = True
    await s.loop.step()
    remote_loop._sync_awake()
    assert wait_for(lambda: awake.held)
    s.clock.now += ARM_SECONDS + 1
    remote_loop._sync_awake()
    assert wait_for(lambda: not awake.held)


async def test_it_is_not_held_before_remote_control_is_turned_on(s, awake):
    remote_loop._running[:] = [s.loop]
    await s.loop.step()
    remote_loop._sync_awake()
    time.sleep(0.05)
    assert awake.held is False


class SleptChannel(PollingChannel):
    def __init__(self, state, clock):
        super().__init__(state)
        self.clock = clock
        self.inbox = []
        self.take = 0.0

    def poll(self):
        self.polls += 1
        self.clock.now += self.take
        return list(self.inbox)


@pytest.fixture
def s(tmp_path):
    setup = Setup(tmp_path)
    setup.channel = SleptChannel(setup.state, setup.clock)
    setup.runner._channel = setup.channel
    return setup


async def start(s):
    s.master.arm()
    s.enabled = True
    await s.loop.step()
    s.channel.posted.clear()


async def test_waking_from_sleep_says_so_once_when_messages_arrived_meanwhile(s):
    await start(s)
    sent = s.clock.now + 3600
    s.channel.inbox = [InboundMessage(id="5", text="@gator hi", created_at=sent)]
    s.clock.now += 3 * 3600
    await s.loop.step()
    slept = commands.asleep(s.clock.now - 3 * 3600, s.clock.now)
    assert s.channel.posted == [slept]
    assert not any("Not sent" in text for text in s.channel.posted)
    s.clock.now += 10
    await s.loop.step()
    assert s.channel.posted == [slept]


async def test_waking_from_sleep_says_nothing_when_no_message_was_missed(s):
    await start(s)
    s.clock.now += 3 * 3600
    await s.loop.step()
    assert s.channel.posted == []


async def test_a_step_that_ran_long_is_not_taken_for_sleep(s):
    await start(s)
    s.clock.now += 10
    s.channel.take = 10 * 60
    await s.loop.step()
    s.channel.take = 0
    s.clock.now += 3
    await s.loop.step()
    assert s.channel.posted == []


async def test_nothing_is_said_about_sleep_while_the_switch_is_off(s):
    await s.loop.step()
    s.clock.now += 3 * 3600
    await s.loop.step()
    s.enabled = True
    s.master.arm()
    await s.loop.step()
    assert not any("asleep" in text for text in s.channel.posted)


def test_the_asleep_line_reads_in_twelve_hour_time_and_names_the_day_when_not_today():
    from datetime import datetime

    def at(day, hour, minute):
        return datetime(2026, 12, day, hour, minute).timestamp()

    today = commands.asleep(at(24, 14, 10), at(24, 15, 40))
    assert today == commands.system_reply(
        "This computer was asleep from 2:10 PM to 3:40 PM, so messages you sent then were not run. "
        "Send them again if you still need them.",
        [],
    )
    assert "from 11:20 PM yesterday to 3:40 AM," in commands.asleep(at(23, 23, 20), at(24, 3, 40))
    assert "from 11:20 PM Monday to 3:40 AM," in commands.asleep(at(21, 23, 20), at(24, 3, 40))
