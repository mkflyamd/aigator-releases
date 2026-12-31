"""Tells a person's keystrokes from the terminal emulator's own replies in a websocket input frame.

Keystroke recency and a dirty flag are the whole contract: `last_user_input` is when a person last typed, and
`dirty` is whether they left text in the input box. Neither reads the screen."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

# What xterm.js sends by itself: focus in and out, cursor position and status reports, device attribute and
# mode replies, mouse reports, and OSC and DCS answers.
_AUTOMATIC = re.compile(
    r"\x1b\[[IO]"
    r"|\x1b\[\d*(?:;\d+)*R"
    r"|\x1b\[[?>=]?[\d;]*c"
    r"|\x1b\[\??\d*n"
    r"|\x1b\[\??[\d;]*\$y"
    r"|\x1b\[(?:\d+;){1,3}\d+t"
    r"|\x1b\[<\d+;\d+;\d+[Mm]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1bP[^\x1b]*\x1b\\"
)
_PASTE = re.compile(r"\x1b\[200~.*?\x1b\[201~", re.DOTALL)
_NEUTRAL = frozenset("\x03\x1b")
# Shift+Tab, and Alt+M which Claude Code uses on Windows terminals that cannot send it.
_MODE_SWITCH = ("\x1b[Z", "\x1bm")


def real_input(data: str) -> str:
    """`data` without the terminal's automatic replies: empty when nobody typed anything."""
    return _AUTOMATIC.sub("", data or "")


def is_keystroke(data: str) -> bool:
    return bool(real_input(data))


def switches_mode(data: str) -> bool:
    """Whether a person pressed a key that changes the agent's permission mode."""
    typed = _PASTE.sub("", real_input(data))
    return any(key in typed for key in _MODE_SWITCH)


def _edits(text: str) -> bool:
    return bool(text) and not set(text) <= _NEUTRAL


def dirty_after(data: str, dirty: bool) -> bool:
    """Whether the input box holds typed text once `data` has gone in. Enter empties it; anything typed, pasted
    or recalled fills it; bare Escape and Ctrl-C change nothing."""
    typed = _PASTE.sub("x", real_input(data))
    if "\r" in typed:
        return _edits(typed.rsplit("\r", 1)[1])
    return True if _edits(typed) else dirty


def answering_a_prompt(pty_id: str) -> bool:
    """True while the agent shows a permission prompt or question: what is typed then (`1`, `y`, arrows) answers
    it and leaves nothing in the input box."""
    import agent_state

    return (agent_state.read_states([pty_id]).get(pty_id) or {}).get("state") == "asking"


def stamp(entry, data: str, now: float | None = None, answering: Callable[[], bool] | None = None) -> None:
    """Records one websocket input frame on a terminal entry. `answering` is asked only when the frame would change
    the draft flag: keys that answer a prompt, an Enter included, are recent input but say nothing about the box."""
    if not is_keystroke(data):
        return
    entry.last_user_input = time.time() if now is None else now
    before = getattr(entry, "dirty", False)
    after = dirty_after(data, before)
    if after != before and answering is not None and answering():
        after = before
    entry.dirty = after
