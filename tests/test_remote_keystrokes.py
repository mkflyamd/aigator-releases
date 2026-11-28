import types

import pytest

from remote import keystrokes

AUTOMATIC = [
    "\x1b[I",
    "\x1b[O",
    "\x1b[24;80R",
    "\x1b[?1;2c",
    "\x1b[>0;276;0c",
    "\x1b[0n",
    "\x1b[?2026;2$y",
    "\x1b]10;rgb:ffff/ffff/ffff\x07",
    "\x1b]11;rgb:0000/0000/0000\x1b\\",
    "\x1bP>|xterm.js(5)\x1b\\",
    "\x1b[<0;10;5M",
    "\x1b[I\x1b[24;80R",
]


def entry(dirty=False, at=0.0):
    return types.SimpleNamespace(last_user_input=at, dirty=dirty)


@pytest.mark.parametrize("data", AUTOMATIC)
def test_automatic_replies_are_not_keystrokes(data):
    e = entry()
    keystrokes.stamp(e, data, now=100.0)
    assert e.last_user_input == 0.0
    assert e.dirty is False


@pytest.mark.parametrize("data", ["a", "hello", "\r", "\x03", "\x1b", "\x1b[A", "\x1b[3~", "\x15", "\x1b[200~pasted\x1b[201~"])
def test_real_input_stamps(data):
    e = entry()
    keystrokes.stamp(e, data, now=100.0)
    assert e.last_user_input == 100.0


def test_a_reply_mixed_with_typing_still_counts_the_typing():
    e = entry()
    keystrokes.stamp(e, "\x1b[Ia", now=5.0)
    assert e.last_user_input == 5.0 and e.dirty is True


@pytest.mark.parametrize("data", ["a", "abc", "\x1b[A", "\x15", "\x1b[200~text\x1b[201~", "\x1b[200~text\r\x1b[201~"])
def test_typing_pasting_and_recall_make_the_box_dirty(data):
    e = entry()
    keystrokes.stamp(e, data, now=1.0)
    assert e.dirty is True


def test_bare_enter_escape_and_ctrl_c_do_not_make_it_dirty():
    for data in ("\r", "\x1b", "\x03"):
        e = entry()
        keystrokes.stamp(e, data, now=1.0)
        assert e.dirty is False


def test_only_enter_clears_dirty():
    for data in ("\x1b", "\x03", "\x15", "\x1b[I"):
        e = entry(dirty=True)
        keystrokes.stamp(e, data, now=1.0)
        assert e.dirty is True, data
    e = entry(dirty=True)
    keystrokes.stamp(e, "\r", now=1.0)
    assert e.dirty is False


def test_text_then_enter_in_one_frame_is_a_submit():
    e = entry()
    keystrokes.stamp(e, "go\r", now=1.0)
    assert e.dirty is False


def test_text_after_enter_in_one_frame_is_a_new_draft():
    e = entry()
    keystrokes.stamp(e, "go\rmore", now=1.0)
    assert e.dirty is True


def test_automatic_reply_leaves_a_dirty_box_dirty_and_the_stamp_alone():
    e = entry(dirty=True, at=3.0)
    keystrokes.stamp(e, "\x1b[O", now=50.0)
    assert e.dirty is True and e.last_user_input == 3.0


def test_gator_typing_through_write_pty_session_does_not_stamp(monkeypatch):
    from routes import terminal

    written = []
    e = types.SimpleNamespace(last_user_input=0.0, dirty=False, done=False, write=written.append)
    monkeypatch.setattr(terminal, "get_pty_session", lambda _id: e)
    assert terminal.write_pty_session("p", "gator typed")
    assert written == ["gator typed"]
    assert e.last_user_input == 0.0 and e.dirty is False
