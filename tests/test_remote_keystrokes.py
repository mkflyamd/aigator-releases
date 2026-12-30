import asyncio
import json
import threading
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_state
from remote import keystrokes
from routes import terminal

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


@pytest.mark.parametrize("data", ["1", "y", "\x1b[A", "\x1b[B", "\r"])
def test_a_key_that_answers_a_prompt_stamps_but_leaves_no_draft(data):
    e = entry()
    keystrokes.stamp(e, data, now=7.0, answering=lambda: True)
    assert e.last_user_input == 7.0 and e.dirty is False


def test_an_enter_that_answers_a_prompt_does_not_clear_the_draft():
    e = entry(dirty=True)
    keystrokes.stamp(e, "\r", now=7.0, answering=lambda: True)
    assert e.last_user_input == 7.0 and e.dirty is True
    keystrokes.stamp(e, "\r", now=8.0, answering=lambda: False)
    assert e.dirty is False


@pytest.mark.parametrize("state", ["working", "idle"])
def test_a_keystroke_while_the_session_is_not_asking_sets_dirty(monkeypatch, state):
    import agent_state

    monkeypatch.setattr(agent_state, "read_states", lambda ids: {i: {"state": state} for i in ids})
    e = entry()
    keystrokes.stamp(e, "1", now=7.0, answering=lambda: keystrokes.answering_a_prompt("p"))
    assert e.dirty is True


def test_a_keystroke_while_the_session_is_asking_leaves_no_draft(monkeypatch):
    import agent_state

    monkeypatch.setattr(agent_state, "read_states", lambda ids: {i: {"state": "asking"} for i in ids})
    e = entry()
    keystrokes.stamp(e, "1", now=7.0, answering=lambda: keystrokes.answering_a_prompt("p"))
    assert e.dirty is False


def test_typing_while_not_at_a_prompt_is_a_draft():
    e = entry()
    keystrokes.stamp(e, "1", now=7.0, answering=lambda: False)
    assert e.dirty is True


def test_a_prompt_is_not_asked_about_unless_the_frame_would_change_the_draft_flag():
    asked = []
    e = entry(dirty=True)
    keystrokes.stamp(e, "more", now=1.0, answering=lambda: asked.append(1) or True)
    keystrokes.stamp(e, "\x1b[O", now=2.0, answering=lambda: asked.append(1) or True)
    assert asked == [] and e.dirty is True


@pytest.mark.parametrize("state, expected", [("asking", True), ("idle", False), ("working", False), (None, False)])
def test_answering_a_prompt_reads_the_agent_state(monkeypatch, state, expected):
    import agent_state

    monkeypatch.setattr(agent_state, "read_states", lambda ids: {i: {"state": state} for i in ids} if state else {})
    assert keystrokes.answering_a_prompt("p") is expected


@pytest.mark.parametrize("data", ["[Z", "m", "[I[Z"])
def test_the_keys_that_switch_the_mode_are_recognised(data):
    assert keystrokes.switches_mode(data) is True


@pytest.mark.parametrize("data", ["", "	", "m", "", "[A", "[200~[Z[201~"])
def test_other_keys_and_pasted_text_do_not_switch_the_mode(data):
    assert keystrokes.switches_mode(data) is False


@pytest.mark.parametrize("data, forgotten", [("\x1b[Z", True), ("m", False)])
def test_shift_tab_typed_in_a_tab_forgets_the_saved_permission_mode(monkeypatch, data, forgotten):
    class Entry:
        done, meta, first_offset, ws_clients, size_owner, ws_disconnected_at = False, None, 0, 0, None, None
        ws_hidden: set = set()

        def __init__(self):
            self.written, self.wrote = [], threading.Event()

        def subscribe(self, loop):
            return asyncio.Event()

        def unsubscribe(self, wake):
            pass

        def read_from(self, seq):
            return "", 0

        def write(self, text):
            self.written.append(text)
            self.wrote.set()

    entry, calls = Entry(), []
    monkeypatch.setattr(terminal, "get_pty_session", lambda pty: entry)
    monkeypatch.setattr(agent_state, "forget_mode", calls.append)
    app = FastAPI()
    app.include_router(terminal.router)
    with TestClient(app).websocket_connect("/api/terminal/agent?session_id=p1") as ws:
        ws.send_text(json.dumps({"type": "input", "data": data}))
        assert entry.wrote.wait(5)
    assert entry.written == [data] and calls == (["p1"] if forgotten else [])
