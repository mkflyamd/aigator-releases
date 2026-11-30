"""The title of the session behind a lane, for the prefix of Remote's own replies.

The title comes from the saved session record, which is a blocking disk read, so it is read off the event loop and
remembered for a short time: a title appears after the first turn and can change, but one reply is never held up
for a read of the sessions folder. Any failure is no title, and the reply keeps its fixed prefix."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

_log = logging.getLogger(__name__)

TTL_SECONDS = 30.0
MAX_ENTRIES = 256


def _read_title(project_id: str, session_id: str) -> str:
    import agent_wake

    return agent_wake.title_of(project_id, "claude", session_id)


def _linked(pty_id: str) -> str | None:
    import generic_agent

    return generic_agent.linked_session_id(pty_id)


class SessionTitles:
    """`await of(session)` is the session's title, or "" when there is none. A terminal that Remote did not start
    has no session id of its own, so the one the app linked to it is used."""

    def __init__(
        self,
        lookup: Callable[[str, str], str] = _read_title,
        linked: Callable[[str], str | None] = _linked,
        clock: Callable[[], float] = time.time,
        ttl: float = TTL_SECONDS,
    ):
        self._lookup = lookup
        self._linked = linked
        self._clock = clock
        self._ttl = ttl
        self._seen: dict[tuple[str, str], tuple[float, str]] = {}

    async def of(self, session) -> str:
        try:
            session_id = session.vendor_session_id or self._linked(session.pty_id)
        except Exception as exc:
            _log.debug("Remote control could not find the session behind a terminal: %s", exc)
            return ""
        if not session_id:
            return ""
        key = (session.project.id, session_id)
        now = self._clock()
        hit = self._seen.get(key)
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        try:
            title = await asyncio.to_thread(self._lookup, session.project.id, session_id)
        except Exception as exc:
            _log.debug("Remote control could not read a session title: %s", exc)
            return ""
        title = title if isinstance(title, str) else ""
        if len(self._seen) >= MAX_ENTRIES:
            self._seen = {k: v for k, v in self._seen.items() if now - v[0] < self._ttl}
            if len(self._seen) >= MAX_ENTRIES:
                self._seen.clear()
        self._seen[key] = (now, title)
        return title
