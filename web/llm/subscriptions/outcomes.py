"""Last outcome of plan requests per ChatGPT account: a usage limit pauses the plan, not-eligible stays until a request works."""

from __future__ import annotations

import threading
import time

USAGE_LIMIT = "usage_limit"
NOT_ELIGIBLE = "not_eligible"
SIGN_IN_REQUIRED = "sign_in_required"
SIGNED_OUT = "signed_out"
BLOCKED = "blocked"
USAGE_PAUSE_SECONDS = 3600

_lock = threading.Lock()
_marks: dict[str, tuple[str, float]] = {}


def record(account: str, kind: str) -> None:
    if kind not in (USAGE_LIMIT, NOT_ELIGIBLE, SIGN_IN_REQUIRED, SIGNED_OUT, BLOCKED):
        return
    with _lock:
        _marks[account] = (kind, time.monotonic())


def clear(account: str) -> None:
    with _lock:
        _marks.pop(account, None)


def current(account: str) -> str | None:
    with _lock:
        mark = _marks.get(account)
    if mark is None:
        return None
    kind, since = mark
    if kind == USAGE_LIMIT and time.monotonic() - since >= USAGE_PAUSE_SECONDS:
        return None
    return kind


def reset() -> None:
    with _lock:
        _marks.clear()
