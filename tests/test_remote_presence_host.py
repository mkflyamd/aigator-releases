"""The real host and the real paste-and-Enter step against a fake terminal: keystroke recency and the draft flag are the
whole contract. Each scenario of the live matrix is replayed with the same keystroke bytes the terminal route sees."""

import time
import types

import pytest

import agent_wake
from remote import commands, keystrokes, presence, session_host
from remote.commands import NEUTRAL_SLASH
from remote.session_host import DraftHeld, InUse, LocalPtyHost, NotSubmitted
from routes import terminal


class Desk:
    def __init__(self):
        self.entry = types.SimpleNamespace(last_user_input=0.0, dirty=False, done=False)
        self.writes = []
        self.viewer = False
        self.away = False
        self.during_wait = None
        self.after_paste = None

    def type_as_user(self, data, seconds_ago=0.0):
        keystrokes.stamp(self.entry, data, now=time.time() - seconds_ago)

    @property
    def pasted(self):
        return [w for w in self.writes if w != "\r"]

    @property
    def entered(self):
        return "\r" in self.writes


@pytest.fixture
def desk(monkeypatch):
    d = Desk()

    async def wait_ready(pty_id, timeout):
        if d.during_wait:
            d.during_wait()

    def write(pty_id, data):
        d.writes.append(data)
        if d.after_paste and data != "\r":
            d.after_paste()
        return True

    monkeypatch.setattr(agent_wake, "_wait_ready", wait_ready)
    monkeypatch.setattr(agent_wake, "PASTE_TO_ENTER_SECONDS", 0)
    monkeypatch.setattr(agent_wake.agent_state, "read_states", lambda ids: {i: {"state": "idle", "at": 1.0} for i in ids})
    monkeypatch.setattr(session_host, "TYPE_SETTLE_SECONDS", 0)
    monkeypatch.setattr(presence, "is_away", lambda: d.away)
    monkeypatch.setattr(terminal, "session_owner", lambda sid, strict=False: None)
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: d.entry)
    monkeypatch.setattr(terminal, "has_viewer", lambda sid, seconds=0: d.viewer)
    monkeypatch.setattr(terminal, "write_pty_session", write)
    return d


async def deliver(text="hello", **kwargs):
    await LocalPtyHost().deliver("pty-1", text, **kwargs)


# ---------------------------------------------------------------- the presence rule


async def test_a_viewer_connected_with_no_recent_keystroke_delivers(desk):
    desk.viewer = True
    await deliver()
    assert desk.entered and "hello" in desk.pasted[0]


async def test_a_keystroke_under_20_seconds_ago_is_in_use_and_types_nothing(desk):
    desk.type_as_user("x\r", seconds_ago=19)
    with pytest.raises(InUse):
        await deliver()
    assert desk.writes == []


async def test_a_keystroke_20_seconds_ago_is_old_enough(desk):
    desk.type_as_user("x\r", seconds_ago=agent_wake.USER_TYPING_SECONDS + 1)
    await deliver()
    assert desk.entered


async def test_away_with_a_fresh_keystroke_is_still_in_use(desk):
    desk.away = True
    desk.type_as_user("x\r", seconds_ago=2)
    with pytest.raises(InUse):
        await deliver()
    assert desk.writes == []


async def test_a_probe_that_errors_counts_as_present(desk, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(presence.sys, "platform", "win32")

    def broken():
        raise OSError("no desktop")

    monkeypatch.setattr(presence, "_screen_locked", broken)
    monkeypatch.setattr(presence, "_idle_seconds", broken)
    monkeypatch.setattr(terminal, "get_pty_session", lambda sid: desk.entry)
    desk.type_as_user("half", seconds_ago=60)
    with pytest.raises(InUse):
        LocalPtyHost._check_intrusion("pty-1")


async def test_a_draft_while_present_is_in_use_and_while_away_is_held(desk):
    desk.type_as_user("half", seconds_ago=60)
    with pytest.raises(InUse):
        await deliver()
    desk.away = True
    with pytest.raises(DraftHeld):
        await deliver()
    assert desk.writes == []


async def test_a_draft_untouched_for_five_minutes_is_held_even_while_present(desk):
    desk.type_as_user("half", seconds_ago=commands.QUEUE_NOTICE_SECONDS - 5)
    with pytest.raises(InUse):
        await deliver()
    desk.type_as_user("half", seconds_ago=commands.QUEUE_NOTICE_SECONDS + 5)
    with pytest.raises(DraftHeld):
        await deliver()
    assert desk.writes == []
    await deliver(force=True)
    assert desk.entered


async def test_force_sends_after_the_draft_and_the_enter_clears_it(desk):
    desk.entry.dirty, desk.away = True, True
    await deliver(force=True)
    assert desk.entered and desk.entry.dirty is False


async def test_force_never_overrides_a_fresh_keystroke(desk):
    desk.entry.dirty, desk.away = True, True
    desk.type_as_user("more", seconds_ago=1)
    with pytest.raises(InUse):
        await deliver(force=True)
    assert desk.writes == []


async def test_gators_own_typing_sets_neither_stamp_nor_dirty(desk):
    await deliver("one")
    await deliver("two")
    assert desk.entry.last_user_input == 0.0 and desk.entry.dirty is False
    assert len(desk.pasted) == 2


# ---------------------------------------------------------------- races


async def test_a_keystroke_between_the_final_check_and_the_paste_abandons_with_nothing_typed(desk):
    desk.during_wait = lambda: desk.type_as_user("x")
    with pytest.raises(InUse):
        await deliver()
    assert desk.writes == []


async def test_proceed_saying_no_at_the_paste_types_nothing(desk):
    with pytest.raises(session_host.Declined):
        await deliver(proceed=lambda: False)
    assert desk.writes == []


async def test_a_keystroke_in_the_paste_to_enter_gap_means_no_enter_and_typed_but_not_sent(desk):
    desk.after_paste = lambda: desk.type_as_user("x")
    with pytest.raises(NotSubmitted):
        await deliver()
    assert len(desk.pasted) == 1 and not desk.entered
    assert desk.entry.dirty is True


async def test_a_failed_enter_check_leaves_the_draft_flag_alone(desk, monkeypatch):
    desk.entry.dirty = True
    monkeypatch.setattr(agent_wake.agent_state, "read_states", lambda ids: {i: {"state": "asking", "at": 1.0} for i in ids})
    with pytest.raises(session_host.HostError):
        await deliver(force=True)
    assert not desk.entered and desk.entry.dirty is True


async def test_text_left_in_the_box_because_the_state_changed_is_a_draft(desk, monkeypatch):
    monkeypatch.setattr(agent_wake.agent_state, "read_states", lambda ids: {i: {"state": "asking", "at": 1.0} for i in ids})
    assert desk.entry.dirty is False
    with pytest.raises(session_host.HostError):
        await deliver()
    assert len(desk.pasted) == 1 and not desk.entered and desk.entry.dirty is True


async def test_text_left_in_the_box_because_enter_failed_is_a_draft(desk, monkeypatch):
    monkeypatch.setattr(terminal, "write_pty_session", lambda sid, data: data != "\r" and desk.writes.append(data) is None)
    with pytest.raises(session_host.HostError):
        await deliver()
    assert len(desk.pasted) == 1 and desk.entry.dirty is True


async def test_a_keystroke_after_the_checked_stamp_means_no_enter(desk, monkeypatch):
    desk.entry.last_user_input = time.time() - 100
    monkeypatch.setattr(LocalPtyHost, "_check_intrusion", staticmethod(lambda pty_id, force=False: desk.entry.last_user_input))
    desk.after_paste = lambda: desk.type_as_user("x")
    with pytest.raises(NotSubmitted):
        await deliver()
    assert not desk.entered and desk.entry.dirty is True


async def test_declining_leaves_no_trace_when_a_person_is_typing(desk):
    desk.type_as_user("x", seconds_ago=1)
    asked = []
    with pytest.raises(InUse):
        await deliver(proceed=lambda: asked.append(1) or True)
    assert asked == []


# ---------------------------------------------------------------- slash


async def test_a_zero_width_joiner_reaches_the_box_so_an_emoji_sequence_stays_one_glyph(desk):
    family = "family \U0001f468\u200d\U0001f469\u200d\U0001f467 here"
    await deliver(family)
    assert family in desk.pasted[0]


async def test_other_invisible_and_direction_characters_are_still_removed_before_the_paste(desk):
    await deliver("a\u200bb\u200cc\u200ed\u202ee\u2066f\ufeffg\u200dh")
    pasted = desk.pasted[0].replace("\x1b[200~", "").replace("\x1b[201~", "")
    assert pasted == "a b c d e f g\u200dh"


def test_clean_drops_the_joiner_unless_asked_to_keep_it():
    assert agent_wake.clean("a\u200db") == "a b"
    assert agent_wake.clean("a\u200db", keep_joiner=True) == "a\u200db"


@pytest.mark.parametrize("text", ["\u200d/compact", " \u200d !ls", "\u200d#note"])
async def test_a_leading_joiner_does_not_hide_a_command_start_from_the_guard(desk, text):
    await deliver(text)
    assert desk.pasted[0].replace("\x1b[200~", "").startswith(NEUTRAL_SLASH)


@pytest.mark.parametrize("text", ["!ls", "#note this", "  !ls"])
async def test_text_that_starts_with_bang_or_hash_is_pasted_with_an_invisible_first_character(desk, text):
    await deliver(text)
    assert desk.pasted[0].replace("\x1b[200~", "").startswith(NEUTRAL_SLASH)


@pytest.mark.parametrize("text", ["/compact", "  /compact", NEUTRAL_SLASH + "/compact"])
async def test_text_that_starts_with_a_slash_is_pasted_with_an_invisible_first_character(desk, text):
    await deliver(text)
    assert desk.pasted[0].replace("\x1b[200~", "").startswith(NEUTRAL_SLASH + "/compact")


async def test_text_without_a_slash_is_pasted_as_it_is(desk):
    await deliver("compact the logs")
    assert NEUTRAL_SLASH not in desk.pasted[0]


# ---------------------------------------------------------------- the live matrix, with the real keystroke bytes


@pytest.mark.parametrize("keys", ["half a message", "\x1b[A", "\x1b[200~pasted text\x1b[201~", "\x15"], ids=["typed", "recalled", "pasted", "ctrl-u"])
async def test_leaving_a_draft_behind_holds_when_away_and_queues_when_present(desk, keys):
    desk.type_as_user(keys, seconds_ago=60)
    with pytest.raises(InUse):
        await deliver()
    desk.away = True
    with pytest.raises(DraftHeld):
        await deliver()
    assert desk.writes == []


async def test_typing_then_enter_leaves_nothing_to_hold(desk):
    desk.type_as_user("go\r", seconds_ago=60)
    desk.away = True
    await deliver()
    assert desk.entered


async def test_a_message_gator_sent_does_not_block_the_next_one(desk):
    await deliver("first")
    desk.away = True
    await deliver("second")
    assert len(desk.pasted) == 2 and desk.writes.count("\r") == 2


async def test_a_draft_cleared_by_enter_after_a_hold_lets_the_next_message_through(desk):
    desk.type_as_user("half", seconds_ago=60)
    desk.away = True
    with pytest.raises(DraftHeld):
        await deliver()
    desk.type_as_user("\r", seconds_ago=30)
    await deliver()
    assert desk.entered
