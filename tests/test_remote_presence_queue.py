"""A message for a session the user is typing in waits for them to pause; a half-written draft is held for their word.
The desk is a fake host that refuses the way the real one does, on the injected clock."""

import asyncio
import re
import types

import pytest

from remote import commands, runner as runner_module
from remote.session_host import Declined, DraftHeld, InUse, NotSubmitted
from tests.test_remote_chat_window import opened, say
from tests.test_remote_runner import World

NAMES = ("pty-1", "remote-1")


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "DEFER_POLL_SECONDS", 0)
    return World(tmp_path)


def desk_for(w):
    """The person at the keyboard: `typing_until` is a clock time, `dirty` a half-written message, `away` the
    presence probe, `paste_gate` holds a delivery after it has passed its last check."""
    desk = types.SimpleNamespace(
        typing_until=0.0,
        dirty=False,
        away=False,
        forced=[],
        gap=False,
        paste_gate=None,
        on_paste=None,
        passed=asyncio.Event(),
        draft_at=None,
        sticky=False,
    )

    async def deliver(pty_id, text, proceed=None, *, force=False):
        if w.clock.now < desk.typing_until:
            raise InUse("The user is typing in that session.")
        if desk.dirty and not force:
            stale = desk.draft_at is not None and w.clock.now - desk.draft_at >= commands.QUEUE_NOTICE_SECONDS
            raise (DraftHeld if desk.away or stale else InUse)("A half-written message is waiting in that session.")
        if proceed is not None and not proceed():
            raise Declined("Remote control turned off before the message was typed.")
        desk.passed.set()
        if desk.paste_gate is not None:
            await desk.paste_gate.wait()
        if desk.on_paste is not None:
            desk.on_paste()
        if desk.gap:
            raise NotSubmitted("A person typed as the message went in.")
        desk.forced.append(force)
        w.host.delivered.append((pty_id, text))
        desk.dirty = desk.sticky

    w.host.deliver = deliver
    return desk


async def idle_session(w):
    """An open chat, a session that finished its first turn, and a desk."""
    await opened(w)
    await say(w, "run the tests")
    w.host.states["pty-1"] = {"state": "idle", "at": w.clock.now + 1}
    w.host.last["pty-1"] = "Done."
    await w.runner.tick()
    w.channel.posted.clear()
    w.host.delivered.clear()
    return desk_for(w)


async def pump(n=30):
    for _ in range(n):
        await asyncio.sleep(0)


async def eventually(check, tries=3000):
    """Posts go through a worker thread, so how many loop turns they take is not fixed. It returns the moment the
    check holds; the bound only matters for a slow, instrumented run."""
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.01)
    assert check()


def copy(fn, *args, **kwargs):
    return fn("remote-1", *args, project="Budget", **kwargs)


async def free(w, desk):
    desk.typing_until, desk.dirty = 0.0, False
    await pump()
    await w.settle()


def posted(w, text):
    return w.channel.posted.count(text)


# ---------------------------------------------------------------- at the desk: queue, never refuse


async def test_a_session_with_no_recent_keystroke_gets_the_message_at_once(w):
    desk = await idle_session(w)
    await say(w, "next")
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [False]
    assert w.channel.posted == []


async def test_a_keystroke_under_20_seconds_ago_queues_the_message_and_types_nothing(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    assert w.host.delivered == []
    assert w.channel.posted == [copy(commands.queued)]
    assert "@gator/cancel to drop it." in w.channel.posted[0]
    assert "Sent" not in " ".join(w.channel.posted)


async def test_the_queued_message_goes_in_after_the_pause_and_only_then_is_sent_said(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    w.clock.now += 19
    await pump()
    assert w.host.delivered == []
    assert posted(w, copy(commands.sent_after_wait)) == 0
    w.clock.now += 2
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert w.channel.posted == [copy(commands.queued), copy(commands.sent_after_wait)]
    assert w.runner._outbox == {} and w.runner._waiting == {} and w.runner._drains == {}


async def test_a_draft_at_the_desk_queues_instead_of_holding(w):
    desk = await idle_session(w)
    desk.dirty = True
    await say(w, "next")
    await eventually(lambda: w.channel.posted == [copy(commands.queued)])
    assert w.host.delivered == []


async def test_away_with_a_fresh_keystroke_still_queues(w):
    desk = await idle_session(w)
    desk.away, desk.typing_until = True, w.clock.now + 20
    await say(w, "next")
    await eventually(lambda: w.channel.posted == [copy(commands.queued)])
    assert w.host.delivered == []


async def test_away_with_no_draft_delivers_even_with_a_viewer_connected(w):
    desk = await idle_session(w)
    desk.away = True
    await say(w, "next")
    assert w.host.delivered == [("pty-1", "next")]


async def test_the_five_minute_notice_is_said_once(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    await say(w, "next")
    await pump()
    w.clock.now += commands.QUEUE_NOTICE_SECONDS - 1
    await pump()
    assert posted(w, copy(commands.still_queued)) == 0
    w.clock.now += 2
    await eventually(lambda: posted(w, copy(commands.still_queued)) == 1)
    w.clock.now += 1200
    await pump()
    assert posted(w, copy(commands.still_queued)) == 1
    assert "Still queued, 5 min. You are still typing in this session." in copy(commands.still_queued)
    assert w.host.delivered == []


async def test_a_queue_holds_five_and_the_sixth_is_refused_with_the_count(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    for n in range(6):
        await say(w, f"m{n}")
    await pump()
    assert len(w.runner._outbox["pty-1"] if "pty-1" in w.runner._outbox else next(iter(w.runner._outbox.values()))) == 5
    assert w.channel.posted[-1] == copy(commands.queue_full, 5)
    assert "Not queued. 5 messages are already waiting for you to pause." in w.channel.posted[-1]
    assert "@gator/cancel to drop them, or send it from AI Gator." in w.channel.posted[-1]


async def test_the_queue_is_typed_in_order_once_the_user_pauses(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "one")
    await say(w, "two")
    await pump()
    w.clock.now += 21
    await pump()
    await w.settle()
    assert [text for _, text in w.host.delivered] == ["one", "two"]


async def test_cancel_drops_the_queued_message_and_the_drain_never_sends_it(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.dropped(1)]
    assert "Dropped. That message was not sent." in w.channel.posted[0]
    assert w.runner._outbox == {} and w.runner._drains == {} and w.runner._waiting == {}
    w.clock.now += 60
    await pump()
    await w.settle()
    assert w.host.delivered == []


async def test_cancel_with_nothing_waiting_says_so(w):
    await idle_session(w)
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.nothing_waiting()]


async def test_cancel_announces_how_many_were_dropped(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    await say(w, "one")
    await say(w, "two")
    await pump()
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.dropped(2)]
    assert "2 messages were not sent" in w.channel.posted[0]


async def test_a_message_being_typed_is_past_cancelling_and_goes_in_exactly_once(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    desk.paste_gate = asyncio.Event()
    w.clock.now += 21
    await asyncio.wait_for(desk.passed.wait(), 1)
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.nothing_waiting()]
    desk.paste_gate.set()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]


async def test_a_keystroke_between_the_paste_and_enter_says_typed_but_not_sent(w):
    desk = await idle_session(w)
    desk.gap = True
    await say(w, "next")
    assert w.host.delivered == []
    assert w.channel.posted == [copy(commands.typed_not_sent)]
    assert "Sent" not in w.channel.posted[0]


async def test_a_queued_message_that_hits_the_gap_says_typed_but_not_sent_never_sent(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    desk.gap = True
    w.clock.now += 21
    await pump()
    await w.settle()
    assert posted(w, copy(commands.typed_not_sent)) == 1
    assert posted(w, copy(commands.sent_after_wait)) == 0
    assert w.runner._outbox == {}


# ---------------------------------------------------------------- queue safety


async def test_turning_remote_control_off_drops_the_queue_and_announces_the_count(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "one")
    await say(w, "two")
    await pump()
    w.channel.posted.clear()
    w.state.set_disarmed("teams", True)
    await w.runner.tick()
    w.clock.now += 60
    await pump()
    await w.settle()
    await w.runner.tick()
    assert w.host.delivered == []
    assert w.channel.posted == [commands.messages_not_sent(2)]
    assert w.runner._outbox == {} and w.runner._drains == {} and w.runner._waiting == {}


async def test_turning_it_off_and_on_again_does_not_revive_the_queue(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "one")
    await pump()
    w.state.set_disarmed("teams", True)
    await w.runner.tick()
    w.state.set_disarmed("teams", False)
    await w.runner.tick()
    w.clock.now += 60
    await pump()
    await w.settle()
    assert w.host.delivered == []


async def test_the_twelve_hour_end_drops_the_queue_and_announces_the_count(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 13 * 3600
    await say(w, "one")
    await pump()
    w.channel.posted.clear()
    w.clock.now += 12 * 3600 + 1
    await w.runner.tick()
    await pump()
    await w.settle()
    await w.runner.tick()
    assert w.host.delivered == []
    assert posted(w, commands.messages_not_sent(1)) == 1
    assert w.runner._outbox == {}


async def test_stop_drops_the_queue_and_says_how_many(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    await say(w, "one")
    await say(w, "two")
    await pump()
    w.channel.posted.clear()
    await say(w, "@gator/stop")
    await pump()
    await w.settle()
    await w.runner.tick()
    assert w.host.killed == ["pty-1"]
    assert w.host.delivered == []
    assert w.runner._outbox == {}
    assert posted(w, commands.messages_not_sent(2)) == 1


async def test_a_restart_drops_the_queue_and_puts_the_count_in_the_restart_line(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    await say(w, "one")
    await say(w, "two")
    await pump()
    await w.runner.shutdown()
    w.restart()
    w.host.restorable = []
    w.channel.posted.clear()
    await w.runner.restore()
    assert w.channel.posted == [commands.restarted(1, 0, 2)]
    assert w.host.delivered == []


async def test_an_unarmed_runner_never_types_what_was_enqueued(w):
    desk = await idle_session(w)
    session = w.service.list()[0]
    w.guard.disarm()
    w.runner._enqueue(session, "sneaky")
    await pump()
    await w.settle()
    assert w.host.delivered == []
    assert desk.forced == []
    assert w.runner._outbox == {}


async def test_nothing_is_queued_for_a_message_that_is_not_the_users(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    w.state.record_post("teams", "900")
    await w.feed(w.msg(900, "@gator recorded as Gator's own"))
    await w.feed(w.msg(901, "[\U0001F40A Claude · remote-1] @gator not a command"))
    await pump()
    assert w.runner._outbox == {}
    assert w.channel.posted == []


async def test_the_same_message_is_never_typed_twice(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 20
    await say(w, "next")
    await pump()
    w.clock.now += 21
    await pump()
    await w.settle()
    w.clock.now += 600
    await pump()
    await w.runner.tick()
    await pump()
    assert w.host.delivered == [("pty-1", "next")]


# ---------------------------------------------------------------- away and a half-written draft: hold


HELD = "Not sent yet. A half-written message is waiting in that session, and sending now would join the two."


async def test_away_with_a_draft_holds_and_asks(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    assert w.host.delivered == []
    assert w.channel.posted == [copy(commands.held)]
    text = w.channel.posted[0]
    assert HELD in text
    assert "1. Send it after the draft: @gator/send-anyway\n2. Drop it: @gator/cancel\nReply 1 or 2." in text
    assert w.runner._asked[0] == "hold" and w.runner._asked[1] in w.runner._outbox


async def test_the_held_message_text_is_not_kept_anywhere_but_the_queue(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    waiting = next(iter(w.runner._waiting.values()))
    assert set(vars(waiting)) == {"since", "held", "told", "reminded", "fresh", "forced"}
    assert all(not isinstance(v, str) for v in vars(waiting).values())


async def test_send_anyway_types_it_after_the_draft_and_says_so(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    w.channel.posted.clear()
    await say(w, "@gator/send-anyway")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [True]
    assert w.channel.posted == [copy(commands.sent_after_draft)]
    assert w.channel.posted[0].endswith("Sent after the draft.")


async def test_a_bare_1_answers_the_live_hold_by_sending(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    await say(w, "1")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [True]


async def test_a_bare_2_answers_the_live_hold_by_dropping(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    w.channel.posted.clear()
    await say(w, "2")
    await pump()
    await w.settle()
    assert w.channel.posted == [commands.dropped(1, held=True)]
    assert "Dropped. Nothing was sent." in w.channel.posted[0]
    assert w.host.delivered == []
    assert w.runner._outbox == {}


async def test_cancel_drops_a_held_message_too(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.dropped(1, held=True)]
    assert w.host.delivered == []


async def test_a_bare_number_with_nothing_held_is_an_ordinary_message(w):
    desk = await idle_session(w)
    await say(w, "1")
    assert w.host.delivered == [("pty-1", "1")]
    assert desk.forced == [False]


async def test_a_bare_number_after_the_hold_is_gone_is_an_ordinary_message(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    await say(w, "@gator/cancel")
    desk.dirty = False
    w.channel.posted.clear()
    await say(w, "2")
    assert w.host.delivered == [("pty-1", "2")]


async def test_a_bare_1_at_minute_five_still_answers_the_hold(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    w.clock.now += 5 * 60
    await say(w, "1")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [True]


async def test_a_bare_1_after_the_ten_minute_reminder_sends_and_is_not_queued_as_text(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "write the release notes")
    await pump()
    w.clock.now += runner_module.ASKED_SECONDS + commands.HOLD_REMIND_SECONDS + 1
    await pump()
    reminder = copy(commands.hold_reminder, "write the release notes")
    await eventually(lambda: posted(w, reminder) == 1)
    await say(w, "1")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "write the release notes")]
    assert desk.forced == [True]


async def test_a_bare_number_long_after_the_question_is_an_ordinary_message(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    w.clock.now += commands.HOLD_REMIND_SECONDS + 1
    desk.dirty = False
    await say(w, "2")
    await pump()
    await w.settle()
    assert ("pty-1", "2") in w.host.delivered


async def test_later_messages_join_the_hold_up_to_five(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "m0")
    await pump()
    await say(w, "m1")
    assert w.channel.posted[-1] == copy(commands.held_joined, 2)
    for n in range(2, 5):
        await say(w, f"m{n}")
    await say(w, "m5")
    assert w.channel.posted[-1] == copy(commands.queue_full, 5)
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.dropped(5, held=True)]


async def test_send_anyway_releases_only_what_is_held_now_and_each_is_rechecked_at_the_paste(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "one")
    await pump()
    await say(w, "two")
    await say(w, "@gator/send-anyway")
    assert next(iter(w.runner._waiting.values())).forced == 2
    desk.typing_until = w.clock.now + 20
    await pump()
    assert w.host.delivered == []
    w.clock.now += 21
    await pump()
    await w.settle()
    assert [text for _, text in w.host.delivered] == ["one", "two"]
    assert desk.forced[0] is True


async def test_send_anyway_with_nothing_held_says_so(w):
    await idle_session(w)
    await say(w, "@gator/send-anyway")
    assert w.channel.posted == [commands.nothing_waiting()]


async def test_the_ten_minute_reminder_is_said_once_and_the_hold_waits_for_the_user(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "write the release notes for the whole quarter please")
    await pump()
    w.clock.now += commands.HOLD_REMIND_SECONDS - 1
    await pump()
    assert not any("Still holding" in p for p in w.channel.posted)
    w.clock.now += 2
    reminder = copy(commands.hold_reminder, "write the release notes for the whole quarter please")
    await eventually(lambda: posted(w, reminder) == 1)
    assert "Still holding 'write the release notes for the whole q…'. Reply 1 to send, 2 to drop." in reminder
    w.clock.now += 30 * 60
    await pump()
    assert posted(w, reminder) == 1
    assert w.runner._asked[0] == "hold" and w.runner._outbox
    assert w.host.delivered == []


async def test_a_draft_that_is_gone_when_the_user_returns_lets_the_held_message_through_after_the_hold_is_answered(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    desk.dirty = False
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [False]


# ---------------------------------------------------------------- the live matrix, as the runner sees it


async def test_a_failed_or_timed_out_needs_you_post_is_tried_again_after_the_retry_window(w):
    from tests.test_remote_needs_you import routed, show
    from tests.test_remote_prompts import BASH_PERMISSION
    from tests.test_remote_runner import BUDGET

    await opened(w)
    await w.service.start(BUDGET, "task")
    real_post = w.channel.post
    attempts = []

    def flaky(text, reply_to=None):
        attempts.append(text)
        raise TimeoutError("the chat did not answer")

    w.channel.post = flaky
    await show(w, "pty-1", BASH_PERMISSION, at=1)
    assert routed(w) == []
    tries = len(attempts)
    w.clock.now += 30
    await w.runner.tick()
    assert len(attempts) == tries
    w.channel.post = real_post
    w.clock.now += runner_module.RETRY_POST_SECONDS
    await w.runner.tick()
    assert len(routed(w)) == 1


# ---------------------------------------------------------------- review fixes


async def test_a_draft_untouched_for_five_minutes_while_present_is_held_and_offers_send_anyway(w):
    desk = await idle_session(w)
    desk.dirty, desk.draft_at = True, w.clock.now
    await say(w, "next")
    await eventually(lambda: w.channel.posted == [copy(commands.queued)])
    w.clock.now += commands.QUEUE_NOTICE_SECONDS + 1
    await eventually(lambda: copy(commands.held) in w.channel.posted)
    assert "@gator/send-anyway" in w.channel.posted[-1]
    assert w.host.delivered == []
    await say(w, "@gator/send-anyway")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")]
    assert desk.forced == [True]


async def hold_with_a_prompt_open(w):
    """A live hold question in one session and a permission prompt showing in another."""
    from tests.test_remote_needs_you import show
    from tests.test_remote_prompts import ASK_USER_QUESTION

    desk = await idle_session(w)
    await w.service.start(_other(), "second")
    desk.forced.clear()
    w.host.delivered.clear()
    desk.dirty = desk.away = True
    await say(w, "remote-1: next")
    await eventually(lambda: posted(w, copy(commands.held, several=True)) == 1)
    assert w.runner._asked[0] == "hold"
    await show(w, "pty-2", ASK_USER_QUESTION)
    w.channel.posted.clear()
    return desk


@pytest.mark.parametrize("digit", ["1", "2"])
async def test_a_bare_digit_with_a_hold_question_and_a_prompt_showing_answers_neither(w, digit):
    desk = await hold_with_a_prompt_open(w)
    await say(w, digit)
    await pump()
    assert w.host.typed == []
    assert desk.forced == [] and w.host.delivered == []
    assert w.runner._asked is not None and w.runner._asked[0] == "hold"
    assert next(iter(w.runner._waiting.values())).forced == 0
    assert any(box for box in w.runner._outbox.values())


async def test_the_two_questions_reply_names_the_typed_forms(w):
    await hold_with_a_prompt_open(w)
    await say(w, "1")
    assert w.channel.posted == [commands.two_questions()]
    assert (
        "Two questions are open. Use `@gator/send-anyway` or `@gator/cancel`, or quote-reply the one you mean."
        in w.channel.posted[0]
    )


async def test_a_typed_send_anyway_still_works_while_a_prompt_is_showing(w):
    desk = await hold_with_a_prompt_open(w)
    await say(w, "@gator/send-anyway")
    await pump()
    await w.settle()
    assert w.host.delivered == [("pty-1", "next")] and desk.forced == [True]
    assert w.host.typed == []


async def test_the_hold_copy_drops_the_digits_while_a_prompt_is_showing(w):
    from tests.test_remote_needs_you import show
    from tests.test_remote_prompts import ASK_USER_QUESTION

    desk = await idle_session(w)
    await w.service.start(_other(), "second")
    await show(w, "pty-2", ASK_USER_QUESTION)
    w.channel.posted.clear()
    desk.dirty = desk.away = True
    await say(w, "remote-1: next")
    text = copy(commands.held, digits=False, several=True)
    await eventually(lambda: posted(w, text) == 1)
    assert "@gator/send-anyway" in text and "@gator/cancel" in text
    assert "Reply" not in text and "1." not in text and "2." not in text


def test_the_copy_keeps_the_typed_forms_and_drops_the_digits():
    for text in (
        copy(commands.held, digits=False),
        copy(commands.held_joined, 2, digits=False),
        copy(commands.hold_reminder, "next", digits=False),
        commands.which_waiting("cancel", ["remote-1", "remote-2"], digits=False),
        commands.which_to_stop(["remote-1", "remote-2"], digits=False),
    ):
        assert "Reply" not in text and not re.search(r"(?m)^\d\.", text) and "@gator/" in text
    assert "@gator/send-anyway" in copy(commands.held_joined, 2, digits=False)
    assert "@gator/cancel remote-1" in commands.which_waiting("cancel", ["remote-1", "remote-2"], digits=False)
    assert "Reply 1 or 2." in commands.which_waiting("cancel", ["remote-1", "remote-2"])


def _other():
    from tests.test_remote_runner import OTHER

    return OTHER


async def test_a_stray_message_ends_the_question(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await eventually(lambda: posted(w, copy(commands.held)) == 1)
    assert w.runner._asked is not None
    assert await w.runner._answer_asked("what time is it") is False
    assert w.runner._asked is None
    assert await w.runner._answer_asked("1") is False
    assert desk.forced == []


async def test_a_command_ends_the_question_so_a_later_1_is_text(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "next")
    await pump()
    await say(w, "@gator/list")
    assert w.runner._asked is None
    await say(w, "1")
    await pump()
    assert desk.forced == []
    assert w.channel.posted[-1] == copy(commands.held_joined, 2)


async def test_a_question_is_live_for_two_minutes_and_a_hold_until_its_reminder(w):
    assert runner_module.ASKED_SECONDS == 120
    assert commands.HOLD_REMIND_SECONDS == 600


async def two_held_sessions(w):
    desk = await idle_session(w)
    other = await w.service.start(_other(), "second")
    w.host.states["pty-2"] = {"state": "idle", "at": w.clock.now + 1}
    w.host.last["pty-2"] = "Done."
    await w.runner.tick()
    w.host.delivered.clear()
    desk.forced.clear()
    desk.dirty = desk.away = desk.sticky = True
    await say(w, "remote-1: one")
    await pump()
    await say(w, f"{other.short}: two")
    await pump()
    w.channel.posted.clear()
    return desk, other


async def test_with_two_held_sessions_a_typed_send_anyway_asks_which(w):
    desk, other = await two_held_sessions(w)
    await say(w, "@gator/send-anyway")
    assert w.channel.posted == [commands.which_waiting("send-anyway", ["remote-1", other.short])]
    assert "1. @gator/send-anyway remote-1" in w.channel.posted[0]
    assert desk.forced == []


async def test_with_two_held_sessions_1_acts_on_one_only(w):
    desk, other = await two_held_sessions(w)
    await say(w, "@gator/send-anyway")
    await say(w, "1")
    await eventually(lambda: w.host.delivered)
    assert w.host.delivered == [("pty-1", "one")]
    assert desk.forced == [True]
    assert [s for s, box in w.runner._outbox.items() if box] != []
    assert w.runner._asked is None


async def test_with_two_held_sessions_a_bare_1_on_the_hold_question_acts_on_the_asked_session_only(w):
    desk, other = await two_held_sessions(w)
    assert w.runner._asked == ("hold", other.id, w.runner._asked[2])
    await say(w, "2")
    await pump()
    assert w.host.delivered == []
    assert other.id not in w.runner._outbox
    assert any(box for box in w.runner._outbox.values())


async def test_cancel_with_a_name_drops_only_that_session(w):
    desk, other = await two_held_sessions(w)
    await say(w, f"@gator/cancel {other.short}")
    assert w.channel.posted == [commands.dropped(1, held=True)]
    assert other.id not in w.runner._outbox
    assert any(box for box in w.runner._outbox.values())


async def test_cancel_with_two_waiting_asks_which(w):
    desk, other = await two_held_sessions(w)
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.which_waiting("cancel", ["remote-1", other.short])]
    await say(w, "2")
    assert w.channel.posted[-1] == commands.dropped(1, held=True)
    assert other.id not in w.runner._outbox


async def test_cancel_during_the_in_use_retry_never_leaves_the_message_queued(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 3600
    await say(w, "next")
    await pump()
    assert w.runner._typing == set()
    w.channel.posted.clear()
    await say(w, "@gator/cancel")
    assert w.channel.posted == [commands.dropped(1)]
    assert w.runner._outbox == {} and w.runner._drains == {}
    desk.typing_until = 0.0
    w.clock.now += 3600
    await pump()
    await w.settle()
    assert w.host.delivered == []


async def test_a_queued_message_is_dropped_with_a_notice_after_an_hour(w):
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 10 * commands.QUEUE_TTL_SECONDS
    await say(w, "next")
    await pump()
    w.clock.now += commands.QUEUE_TTL_SECONDS - 1
    await pump()
    assert posted(w, copy(commands.queue_expired, 1)) == 0
    w.clock.now += 2
    await pump()
    await w.settle()
    assert posted(w, copy(commands.queue_expired, 1)) == 1
    assert "not sent" in copy(commands.queue_expired, 1) and "an hour" in copy(commands.queue_expired, 1)
    assert w.runner._outbox == {} and w.runner._waiting == {} and w.runner._drains == {}
    assert w.host.delivered == []


async def test_a_late_joined_message_keeps_its_own_hour(w, monkeypatch):
    monkeypatch.setattr(commands, "QUEUE_TTL_SECONDS", 900)
    desk = await idle_session(w)
    desk.typing_until = w.clock.now + 10 * commands.QUEUE_TTL_SECONDS
    await say(w, "first")
    await pump()
    w.clock.now += 600
    await pump()
    await say(w, "second")
    await pump()
    w.clock.now += 400
    await pump()
    await eventually(lambda: posted(w, copy(commands.queue_expired, 1)) == 1)
    assert [str(m) for m in next(iter(w.runner._outbox.values()))] == ["second"]
    assert w.host.delivered == []
    w.clock.now += 600
    await pump()
    await eventually(lambda: posted(w, copy(commands.queue_expired, 1)) == 2)
    await w.settle()
    assert w.runner._outbox == {} and w.runner._waiting == {} and w.host.delivered == []


async def test_a_held_message_is_dropped_with_a_notice_after_an_hour(w):
    desk = await idle_session(w)
    desk.dirty = desk.away = True
    await say(w, "one")
    await pump()
    await say(w, "two")
    w.clock.now += commands.QUEUE_TTL_SECONDS + 1
    await pump()
    await w.settle()
    assert posted(w, copy(commands.queue_expired, 2)) == 1
    assert w.runner._outbox == {} and w.runner._waiting == {}
    assert w.host.delivered == []


async def test_text_that_starts_with_a_path_is_sent_to_the_agent(w):
    await idle_session(w)
    await say(w, "@gator /home/x.py is broken")
    assert w.host.delivered == [("pty-1", commands.NEUTRAL_SLASH + "/home/x.py is broken")]


async def test_the_text_sent_is_the_text_written(w):
    await idle_session(w)
    await say(w, "@gator the \u2122 and \u2026 stay")
    assert w.host.delivered == [("pty-1", "the \u2122 and \u2026 stay")]
