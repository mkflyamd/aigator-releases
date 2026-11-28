"""Tells a person's keystrokes from the terminal emulator's own replies in a websocket input frame.

Keystroke recency and a dirty flag are the whole contract: `last_user_input` is when a person last typed, and
`dirty` is whether they left text in the input box. Neither reads the screen."""

from __future__ import annotations

import re
import time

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


def real_input(data: str) -> str:
    """`data` without the terminal's automatic replies: empty when nobody typed anything."""
    return _AUTOMATIC.sub("", data or "")


def is_keystroke(data: str) -> bool:
    return bool(real_input(data))


def _edits(text: str) -> bool:
    return bool(text) and not set(text) <= _NEUTRAL


def dirty_after(data: str, dirty: bool) -> bool:
    """Whether the input box holds typed text once `data` has gone in. Enter empties it; anything typed, pasted
    or recalled fills it; bare Escape and Ctrl-C change nothing."""
    typed = _PASTE.sub("x", real_input(data))
    if "\r" in typed:
        return _edits(typed.rsplit("\r", 1)[1])
    return True if _edits(typed) else dirty


def stamp(entry, data: str, now: float | None = None) -> None:
    """Records one websocket input frame on a terminal entry."""
    if not is_keystroke(data):
        return
    entry.last_user_input = time.time() if now is None else now
    entry.dirty = dirty_after(data, getattr(entry, "dirty", False))
