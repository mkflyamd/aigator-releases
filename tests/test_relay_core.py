"""The relay core: switches, sender stamping, idempotency, hop depth, limits, links, audit."""

import asyncio
import json
from pathlib import Path

import pytest

import agent_suspend
from relay import core, settings
from relay.model import META_KEY, TaskState, chat_endpoint, pty_endpoint
from sandbox import policy as pol

A = pty_endpoint("a", "Alpha", "demo")
B = pty_endpoint("b", "Beta", "demo")
D = pty_endpoint("d", "Delta", "demo")
C = pty_endpoint("c", "Gamma", "other")
REJECTED = TaskState.REJECTED.value
FAILED = TaskState.FAILED.value
WORKING = TaskState.WORKING.value
CANCELED = TaskState.CANCELED.value


class FakeAdapter:
    kind = "pty"

    def __init__(self, endpoints, *, leaky=False):
        self.endpoints = list(endpoints)
        self.leaky = leaky
        self.delivered = []
        self.gate = None
        self.error = None
        self.lookup_error = None
        self.name_list = []

    async def resolve(self, ref, sender, *, allow_cross_project):
        if self.lookup_error is not None:
            raise self.lookup_error
        found = [e for e in self.endpoints if ref in (e.id, e.name)]
        if allow_cross_project or self.leaky:
            return found
        return [e for e in found if e.project_id == sender.project_id]

    async def names(self, sender):
        return list(self.name_list)

    async def deliver(self, sender, target, text, mode):
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        self.delivered.append((sender.id, target.id, text, mode))
        return "submitted"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    monkeypatch.setattr(pol, "policy_path", lambda: tmp_path / "sandbox-policy.json")
    monkeypatch.setattr(pol, "_is_posix", lambda: False)
    pol._reset_cache()
    now = [1_000_000.0]
    audit = []
    adapter = FakeAdapter([A, B, D, C])
    relay = core.Relay(clock=lambda: now[0], audit=audit.append)
    relay.register(adapter)
    return type("World", (), {"relay": relay, "adapter": adapter, "now": now, "audit": audit, "tmp": tmp_path})()


def code_of(task):
    return task["metadata"][META_KEY]["code"]


def state_of(task):
    return task["status"]["state"]


async def test_message_comes_back_as_an_a2a_task(world):
    task = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    assert state_of(task) == WORKING
    assert task["contextId"].startswith("pair:")
    message = task["history"][0]
    assert message["messageId"] == "m1"
    assert message["role"] == "ROLE_USER"
    assert message["parts"] == [{"text": "Hello"}]
    meta = task["metadata"][META_KEY]
    assert meta["sender"]["id"] == A.id
    assert meta["target"]["id"] == B.id
    assert meta["delivery"] == "submitted"
    assert world.adapter.delivered == [(A.id, B.id, "Hello", core.SUBMIT)]
    assert world.relay.task(task["id"]) == task


async def test_same_message_id_is_delivered_once(world):
    first = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    again = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    assert again["id"] == first["id"]
    assert len(world.adapter.delivered) == 1


async def test_a_retry_while_the_first_send_is_still_in_flight_is_not_reported_delivered(world):
    world.adapter.gate = asyncio.Event()
    first = asyncio.ensure_future(world.relay.submit(A, "Beta", "Hello", message_id="m1"))
    await asyncio.sleep(0)
    retry = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    assert state_of(retry) == FAILED and code_of(retry) == "busy"
    world.adapter.gate.set()
    done = await first
    assert state_of(done) == WORKING
    again = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    assert again["id"] == done["id"]
    assert len(world.adapter.delivered) == 1


async def test_a_send_abandoned_before_delivery_can_be_retried_with_the_same_id(world):
    world.adapter.error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    world.adapter.error = None
    retried = await world.relay.submit(A, "Beta", "Hello", message_id="m1")
    assert state_of(retried) == WORKING
    assert len(world.adapter.delivered) == 1


async def test_a_retry_after_a_refusal_is_delivered_once_it_can_go(world):
    late = pty_endpoint("e", "Eta", "demo")
    refused = await world.relay.submit(A, "Eta", "Hello", message_id="r1")
    assert state_of(refused) == FAILED
    world.adapter.endpoints.append(late)
    retried = await world.relay.submit(A, "Eta", "Hello", message_id="r1")
    assert state_of(retried) == WORKING
    again = await world.relay.submit(A, "Eta", "Hello", message_id="r1")
    assert again["id"] == retried["id"]
    assert [d[1] for d in world.adapter.delivered] == [late.id]


async def test_a_reused_message_id_for_different_text_is_refused_not_dropped(world):
    first = await world.relay.submit(A, "Beta", "Hello", message_id="m2")
    other = await world.relay.submit(A, "Beta", "Other words", message_id="m2")
    assert state_of(other) == REJECTED
    assert code_of(other) == "invalid"
    assert other["id"] != first["id"]
    assert world.relay.task(first["id"]) == first
    assert [d[2] for d in world.adapter.delivered] == ["Hello"]


async def test_a_reused_message_id_for_a_different_target_is_refused_not_dropped(world):
    await world.relay.submit(A, "Beta", "Hello", message_id="m3")
    other = await world.relay.submit(A, "Delta", "Hello", message_id="m3")
    assert state_of(other) == REJECTED
    assert [d[1] for d in world.adapter.delivered] == [B.id]


async def test_the_same_message_sent_by_id_then_by_name_is_delivered_once(world):
    first = await world.relay.submit(A, B.id, "Hello", message_id="m4")
    again = await world.relay.submit(A, "Beta", "Hello", message_id="m4")
    assert again["id"] == first["id"]
    assert state_of(again) == WORKING
    assert [d[1] for d in world.adapter.delivered] == [B.id]


async def test_an_identical_retry_is_still_a_retry_after_the_target_stops_resolving(world):
    first = await world.relay.submit(A, "Beta", "Hello", message_id="m6")
    world.adapter.endpoints = [e for e in world.adapter.endpoints if e != B]
    again = await world.relay.submit(A, "Beta", "Hello", message_id="m6")
    assert again["id"] == first["id"]
    assert state_of(again) == WORKING and code_of(again) == ""
    assert [d[1] for d in world.adapter.delivered] == [B.id]


async def test_a_retry_to_a_name_that_now_means_another_agent_is_refused(world):
    first = await world.relay.submit(A, "Beta", "Hello", message_id="m8")
    new_beta = pty_endpoint("e", "Beta", "demo")
    world.adapter.endpoints = [e for e in world.adapter.endpoints if e != B] + [new_beta]
    again = await world.relay.submit(A, "Beta", "Hello", message_id="m8")
    assert again["id"] != first["id"]
    assert state_of(again) == REJECTED and code_of(again) == "invalid"
    assert [d[1] for d in world.adapter.delivered] == [B.id]


@pytest.mark.parametrize("error", [OSError("settings locked"), KeyError("session_id")])
async def test_a_lookup_that_raises_is_refused_and_audited(world, error):
    world.adapter.lookup_error = error
    task = await world.relay.submit(A, "Beta", "Hello", message_id="m7")
    assert state_of(task) == FAILED and code_of(task) == "lookup_failed"
    assert "locked" not in str(task)
    assert world.audit[-1]["code"] == "lookup_failed" and world.audit[-1]["state"] == FAILED
    world.adapter.lookup_error = None
    assert state_of(await world.relay.submit(A, "Beta", "Hello", message_id="m7")) == WORKING


async def test_admin_lock_wins_over_the_user_switch(world):
    (world.tmp / "sandbox-policy.json").write_text('{"agent_messaging": "deny"}')
    settings.set_user_messaging(True)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "admin_denied"
    assert world.adapter.delivered == []


async def test_user_switch_off_refuses(world):
    settings.set_user_messaging(False)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "switched_off"
    assert world.adapter.delivered == []


async def test_opted_out_target_refuses(world):
    settings.set_opted_out(B.id, True)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "opted_out"
    assert world.adapter.delivered == []


async def test_opted_out_target_refuses_a_send_on_a_link(world):
    link = world.relay.create_link(A, B)
    settings.set_opted_out(B.id, True)
    task = await world.relay.send_on_link(link.id, A, "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "opted_out"
    assert world.adapter.delivered == []


@pytest.mark.parametrize("text", ["", "   ", "x" * 5000])
async def test_empty_and_oversized_messages_are_refused(world, text):
    task = await world.relay.submit(A, "Beta", text)
    assert state_of(task) == REJECTED and code_of(task) == "invalid"


async def test_an_agent_cannot_message_itself(world):
    task = await world.relay.submit(A, "Alpha", "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "invalid"


async def test_other_project_is_not_found_without_a_link(world):
    task = await world.relay.submit(A, "Gamma", "Hello")
    assert state_of(task) == FAILED and code_of(task) == "not_found"
    assert world.adapter.delivered == []


async def test_a_name_that_matches_nothing_lists_the_names_the_adapter_can_reach(world):
    world.adapter.name_list = ["Beta", "Delta"]
    task = await world.relay.submit(A, "Gamma", "Hello")
    assert code_of(task) == "not_found"
    assert "No agent with that name or id in this project. Names you can use: Beta, Delta." in json.dumps(task)


async def test_core_refuses_cross_project_even_if_an_adapter_leaks_it(world):
    world.adapter.leaky = True
    task = await world.relay.submit(A, "Gamma", "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "cross_project"
    assert world.adapter.delivered == []


async def test_a_link_may_cross_projects(world):
    link = world.relay.create_link(A, C)
    task = await world.relay.send_on_link(link.id, A, "Hello")
    assert state_of(task) == WORKING
    assert task["contextId"] == f"link:{link.id}"
    assert world.adapter.delivered == [(A.id, C.id, "Hello", core.SUBMIT)]


async def test_two_agents_with_one_name_are_ambiguous(world):
    twin = pty_endpoint("b2", "Beta", "demo")
    world.adapter.endpoints.append(twin)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == FAILED and code_of(task) == "ambiguous"
    ids = {c["id"] for c in task["metadata"][META_KEY]["candidates"]}
    assert ids == {B.id, twin.id}


async def test_a_target_kind_with_no_adapter_fails(world):
    tab = chat_endpoint("t1", "Chat", "demo")
    link = world.relay.create_link(A, tab)
    task = await world.relay.send_on_link(link.id, A, "Hello")
    assert state_of(task) == FAILED and code_of(task) == "no_adapter"


async def test_unlinked_agent_is_limited_to_five_an_hour(world):
    for i in range(core.UNLINKED_LIMIT):
        assert state_of(await world.relay.submit(A, "Beta", f"m{i}")) == WORKING
    refused = await world.relay.submit(A, "Beta", "one more")
    assert state_of(refused) == REJECTED and code_of(refused) == "rate_limited"
    world.now[0] += core.HOUR + 1
    assert state_of(await world.relay.submit(A, "Beta", "later")) == WORKING


async def test_refused_messages_do_not_use_up_the_limit(world):
    settings.set_opted_out(B.id, True)
    for i in range(core.UNLINKED_LIMIT + 2):
        await world.relay.submit(A, "Beta", f"m{i}")
    settings.set_opted_out(B.id, False)
    assert state_of(await world.relay.submit(A, "Beta", "now")) == WORKING


async def test_link_hourly_limit_pauses_the_link_until_resumed(world):
    link = world.relay.create_link(A, B)
    for i in range(core.LINK_LIMIT):
        assert state_of(await world.relay.send_on_link(link.id, A, f"m{i}")) == WORKING
    over = await world.relay.send_on_link(link.id, A, "over")
    assert code_of(over) == "limit_reached"
    paused = await world.relay.send_on_link(link.id, A, "while paused")
    assert code_of(paused) == "link_paused"
    assert world.relay.links()[0]["paused"] == "limit_reached"
    world.now[0] += core.HOUR + 1
    assert world.relay.resume_link(link.id)
    assert state_of(await world.relay.send_on_link(link.id, A, "again")) == WORKING


async def test_resuming_a_limit_paused_link_inside_the_hour_lets_messages_through(world):
    link = world.relay.create_link(A, B)
    for i in range(core.LINK_LIMIT):
        await world.relay.send_on_link(link.id, A, f"m{i}")
    assert code_of(await world.relay.send_on_link(link.id, A, "over")) == "limit_reached"
    assert world.relay.resume_link(link.id)
    assert state_of(await world.relay.send_on_link(link.id, A, "after resume")) == WORKING
    for i in range(core.LINK_LIMIT - 1):
        assert state_of(await world.relay.send_on_link(link.id, A, f"n{i}")) == WORKING
    assert code_of(await world.relay.send_on_link(link.id, A, "over again")) == "limit_reached"


async def test_resuming_a_repeat_paused_link_inside_the_hour_lets_a_new_message_through(world):
    link = world.relay.create_link(A, B)
    for _ in range(3):
        await world.relay.send_on_link(link.id, A, "ping")
    assert world.relay.links()[0]["paused"] == "repeated"
    assert world.relay.resume_link(link.id)
    assert state_of(await world.relay.send_on_link(link.id, A, "something else")) == WORKING


async def test_same_message_over_and_over_pauses_the_link(world):
    link = world.relay.create_link(A, B)
    assert state_of(await world.relay.send_on_link(link.id, A, "ping")) == WORKING
    assert state_of(await world.relay.send_on_link(link.id, A, "ping")) == WORKING
    third = await world.relay.send_on_link(link.id, A, "ping")
    assert code_of(third) == "repeated"
    assert world.relay.links()[0]["paused"] == "repeated"


async def test_refused_sends_of_the_same_text_do_not_pause_the_link(world):
    link = world.relay.create_link(A, B)
    world.adapter.error = core.Refused("not_ready", "The agent is busy with a turn.")
    for _ in range(core.REPEAT_LIMIT):
        assert state_of(await world.relay.send_on_link(link.id, A, "ping")) == FAILED
    assert world.relay.links()[0]["paused"] == ""
    world.adapter.error = None
    assert state_of(await world.relay.send_on_link(link.id, A, "ping")) == WORKING


async def test_back_and_forth_stops_at_the_hop_cap(world):
    link = world.relay.create_link(A, B)
    senders = [A, B]
    for i in range(core.MAX_HOPS):
        task = await world.relay.send_on_link(link.id, senders[i % 2], f"m{i}")
        assert state_of(task) == WORKING
        assert task["metadata"][META_KEY]["hop"] == i + 1
    over = await world.relay.send_on_link(link.id, senders[core.MAX_HOPS % 2], "one too many")
    assert state_of(over) == REJECTED and code_of(over) == "hop_limit"


async def test_one_message_at_a_time_to_a_target(world):
    world.adapter.gate = asyncio.Event()
    first = asyncio.ensure_future(world.relay.submit(A, "Beta", "first"))
    await asyncio.sleep(0)
    second = await world.relay.submit(D, "Beta", "second")
    assert state_of(second) == FAILED and code_of(second) == "busy"
    world.adapter.gate.set()
    assert state_of(await first) == WORKING
    assert state_of(await world.relay.submit(D, "Beta", "third")) == WORKING


async def test_stopping_a_link_cancels_what_is_in_flight(world):
    world.adapter.gate = asyncio.Event()
    link = world.relay.create_link(A, B)
    pending = asyncio.ensure_future(world.relay.send_on_link(link.id, A, "slow"))
    await asyncio.sleep(0)
    assert world.relay.stop_link(link.id)
    result = await pending
    assert state_of(result) == CANCELED
    assert world.adapter.delivered == []
    after = await world.relay.send_on_link(link.id, A, "too late")
    assert code_of(after) == "no_link"
    assert world.relay.links() == []


async def test_a_stopped_message_is_audited_by_size_only(world):
    world.adapter.gate = asyncio.Event()
    pending = asyncio.ensure_future(world.relay.submit(D, "Beta", "slow secret"))
    await asyncio.sleep(0)
    world.relay.stop_all()
    assert state_of(await pending) == CANCELED
    stopped = [line for line in world.audit if line.get("state") == CANCELED][0]
    assert "message" not in stopped and stopped["message_bytes"] == len("slow secret")


async def test_stop_all_cancels_in_flight_messages_and_ends_links(world):
    world.adapter.gate = asyncio.Event()
    link = world.relay.create_link(A, B)
    pending = asyncio.ensure_future(world.relay.submit(D, "Beta", "slow"))
    await asyncio.sleep(0)
    world.relay.stop_all()
    assert state_of(await pending) == CANCELED
    assert world.relay.links() == []
    assert code_of(await world.relay.send_on_link(link.id, A, "no")) == "no_link"


async def test_a_stop_from_a_request_thread_cancels_the_delivery_on_the_loop(world):
    world.adapter.gate = asyncio.Event()
    pending = asyncio.ensure_future(world.relay.submit(D, "Beta", "slow"))
    await asyncio.sleep(0)
    await asyncio.to_thread(world.relay.stop_all)
    assert state_of(await pending) == CANCELED
    assert world.adapter.delivered == []


async def test_stop_all_after_the_delivery_finished_does_not_report_it_as_canceled(world):
    deliver = world.adapter.deliver

    async def delivered_then_stopped(sender, target, text, mode):
        result = await deliver(sender, target, text, mode)
        asyncio.get_running_loop().call_soon(world.relay.stop_all)
        return result

    world.adapter.deliver = delivered_then_stopped
    task = await world.relay.submit(D, "Beta", "already in")
    assert world.adapter.delivered and state_of(task) == WORKING
    assert world.audit[-1]["state"] == WORKING


async def test_a_stop_that_lands_as_the_delivery_finishes_does_not_cancel_it(world):
    world.adapter.gate = asyncio.Event()
    pending = asyncio.ensure_future(world.relay.submit(D, "Beta", "almost done"))
    await asyncio.sleep(0)
    world.adapter.gate.set()
    world.relay.stop_all()
    task = await pending
    assert world.adapter.delivered and state_of(task) == WORKING


async def test_two_linked_agents_with_one_name_are_not_routed_silently(world):
    twin = pty_endpoint("b2", "Beta", "demo")
    world.adapter.endpoints.append(twin)
    world.relay.create_link(A, B)
    world.relay.create_link(A, twin)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == FAILED and code_of(task) == "ambiguous"
    assert world.adapter.delivered == []


async def test_a_name_shared_by_two_linked_agents_is_refused_even_when_one_shares_the_project(world):
    twin = pty_endpoint("b2", "Beta", "other")
    world.adapter.endpoints.append(twin)
    world.relay.create_link(A, B)
    world.relay.create_link(A, twin)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == FAILED and code_of(task) == "ambiguous"
    assert world.adapter.delivered == []


def test_resuming_a_link_is_audited(world):
    link = world.relay.create_link(A, B)
    link.paused = "repeated"
    assert world.relay.resume_link(link.id)
    assert world.audit[-1]["event"] == "link_resumed"


async def test_a_flood_of_refusals_does_not_evict_a_message_in_flight(world, monkeypatch):
    monkeypatch.setattr(core, "TASKS_KEEP", 3)
    world.adapter.gate = asyncio.Event()
    pending = asyncio.ensure_future(world.relay.submit(D, "Beta", "slow"))
    await asyncio.sleep(0)
    for n in range(10):
        await world.relay.submit(A, "Beta", "", message_id=f"empty-{n}")
    world.relay.stop_all()
    assert state_of(await pending) == CANCELED
    assert world.adapter.delivered == []


async def test_a_flood_of_refusals_does_not_reset_the_hourly_limit(world, monkeypatch):
    monkeypatch.setattr(core, "TASKS_KEEP", 8)
    for n in range(core.UNLINKED_LIMIT):
        assert state_of(await world.relay.submit(A, "Beta", f"note {n}")) == WORKING
    for n in range(20):
        await world.relay.submit(A, "Beta", "", message_id=f"empty-{n}")
    over = await world.relay.submit(A, "Beta", "one more")
    assert state_of(over) == REJECTED and code_of(over) == "rate_limited"
    assert len(world.adapter.delivered) == core.UNLINKED_LIMIT


async def test_old_tasks_are_still_forgotten_once_the_hour_has_passed(world, monkeypatch):
    monkeypatch.setattr(core, "TASKS_KEEP", 3)
    for n in range(core.UNLINKED_LIMIT):
        await world.relay.submit(A, "Beta", f"note {n}")
    world.now[0] += core.HOUR + 1
    for n in range(5):
        await world.relay.submit(A, "Beta", "", message_id=f"empty-{n}")
    assert len(world.relay._tasks) <= 3
    assert state_of(await world.relay.submit(A, "Beta", "fresh hour")) == WORKING


async def test_a_link_expires(world):
    link = world.relay.create_link(A, B, seconds=10)
    assert state_of(await world.relay.send_on_link(link.id, A, "in time")) == WORKING
    world.now[0] += 11
    assert code_of(await world.relay.send_on_link(link.id, A, "too late")) == "no_link"
    assert world.relay.links() == []


async def test_a_link_is_capped_at_a_day(world):
    link = world.relay.create_link(A, B, seconds=10 * core.MAX_LINK_SECONDS)
    assert link.expires_at - world.now[0] == core.MAX_LINK_SECONDS


async def test_a_message_on_a_link_cannot_come_from_a_stranger(world):
    link = world.relay.create_link(A, B)
    task = await world.relay.send_on_link(link.id, D, "let me in")
    assert state_of(task) == REJECTED and code_of(task) == "no_link"
    assert world.adapter.delivered == []


async def test_a_message_addressed_by_session_id_goes_over_the_link(world):
    partner = pty_endpoint("e", "Epsilon", "demo", "sess-b")
    world.adapter.endpoints.append(partner)
    link = world.relay.create_link(A, partner)
    task = await world.relay.submit(A, "sess-b", "Hello")
    assert state_of(task) == WORKING and task["contextId"] == f"link:{link.id}"


async def test_a_paused_link_yields_to_another_link_to_the_same_agent(world):
    paused = world.relay.create_link(A, B)
    paused.paused = "repeated"
    fresh = world.relay.create_link(A, B)
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == WORKING and task["contextId"] == f"link:{fresh.id}"


async def test_a_stop_that_lands_mid_send_refuses_the_send(world, monkeypatch):
    link = world.relay.create_link(A, B)
    answer = settings.opted_out

    def stop_then_answer(endpoint_id):
        world.relay.stop_link(link.id)
        return answer(endpoint_id)

    monkeypatch.setattr(settings, "opted_out", stop_then_answer)
    task = await world.relay.send_on_link(link.id, A, "Hello")
    assert state_of(task) == REJECTED and code_of(task) == "no_link"
    assert world.adapter.delivered == []


@pytest.mark.parametrize(
    "error, state, code",
    [
        (core.Refused("target_busy", "typing", permanent=False), FAILED, "target_busy"),
        (core.Refused("declined", "no", permanent=True), REJECTED, "declined"),
        (RuntimeError("boom"), FAILED, "error"),
    ],
)
async def test_adapter_failures_become_task_states(world, error, state, code):
    world.adapter.error = error
    task = await world.relay.submit(A, "Beta", "Hello")
    assert state_of(task) == state and code_of(task) == code
    assert "boom" not in str(task)


async def test_the_target_can_be_messaged_again_after_a_failure(world):
    world.adapter.error = RuntimeError("boom")
    await world.relay.submit(A, "Beta", "one")
    world.adapter.error = None
    assert state_of(await world.relay.submit(A, "Beta", "two")) == WORKING


async def test_every_message_is_audited_with_a_short_preview(world):
    world.relay.create_link(A, B)
    await world.relay.submit(A, "Beta", "x" * 300)
    await world.relay.submit(A, "Nobody", "Hello")
    events = [line["event"] for line in world.audit]
    assert events == ["link_created", "message", "message"]
    sent = world.audit[1]
    assert sent["state"] == WORKING and len(sent["message"]) == core.PREVIEW_CHARS
    refused = world.audit[2]
    assert refused["code"] == "not_found"
    assert "message" not in refused and refused["message_bytes"] == len("Hello")


async def test_a_refused_message_is_audited_by_size_only(world):
    secret = ("private " * 40).strip()
    await world.relay.submit(A, "Beta", secret, message_id="secret")
    settings.set_user_messaging(False)
    await world.relay.submit(A, "Beta", secret, message_id="refused")
    refused = [line for line in world.audit if line.get("code") == "switched_off"]
    assert refused and all("message" not in line and secret not in str(line) for line in refused)
    assert refused[0]["message_bytes"] == len(secret)


def test_audit_file_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    for i in range(core.AUDIT_KEEP + 5):
        core.write_audit({"n": i})
    lines = core.audit_file().read_text(encoding="utf-8").splitlines()
    assert len(lines) == core.AUDIT_KEEP
    assert lines[-1] == '{"n": %d}' % (core.AUDIT_KEEP + 4)


def test_a_write_that_fails_halfway_leaves_the_audit_file_as_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    core.write_audit({"n": 1})
    before = core.audit_file().read_text(encoding="utf-8")
    real_write = Path.write_text

    def torn(self, data, *args, **kwargs):
        real_write(self, data[:3], *args, **kwargs)
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", torn)
        core.write_audit({"n": 2})
    assert core.audit_file().read_text(encoding="utf-8") == before
