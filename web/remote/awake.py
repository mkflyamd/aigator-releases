"""Keeps the computer from sleeping while remote control is live: a sleeping computer cannot poll the chats.

Only the system is kept awake, never the display."""

from __future__ import annotations

import sys
import threading
from typing import Callable

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
REASSERT_SECONDS = 30.0


def _set_execution_state(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))


class KeepAwake:
    def __init__(self, apply: Callable[[int], bool] = _set_execution_state, every: float = REASSERT_SECONDS):
        self._apply = apply
        self._every = every
        self._wanted = False
        self._held = False
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def held(self) -> bool:
        return self._held

    def want(self, wanted: bool) -> None:
        with self._lock:
            if wanted == self._wanted:
                return
            self._wanted = wanted
            if wanted and self._thread is None:
                self._thread = threading.Thread(target=self._run, name="remote-keep-awake", daemon=True)
                self._thread.start()
        self._wake.set()

    def _run(self) -> None:
        # The execution state belongs to the thread that set it, so this one thread sets, renews and clears it.
        while True:
            self._wake.clear()
            if self._wanted:
                self._held = self._apply(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            elif self._held:
                self._apply(ES_CONTINUOUS)
                self._held = False
            self._wake.wait(self._every)
