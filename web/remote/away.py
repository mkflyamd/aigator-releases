"""The away list: the sessions a person chose, when turning Remote on, to stay reachable from chat.

A chosen session that ends is kept as a wake target (a suspended record flagged `ended`), so chat and other
agents can bring it back by name. The list lives in the remote-control state file and ends with Remote."""

from __future__ import annotations

import asyncio
import logging
import threading
import time

import agent_state
import agent_suspend
from remote.peers import SAFE_MODES, Peer, WakeGateway
from remote.master import Master
from remote.state import State, shared

_log = logging.getLogger(__name__)

GRACE_SECONDS = 90.0
NOT_RUNNING_SHOWN = 20
POOL_SIZE = 60
POOL_TTL = 60.0
WARN_BYPASS = "Chat messages could make it act on its own."
WARN_EDITS = "Chat messages could make it change files on its own."

OPEN, ASLEEP, ENDED, NOT_RUNNING = "open", "asleep", "ended", "not_running"

# Sessions this process is bringing back right now: not "ended" while they start.
_resuming: set[str] = set()


def resuming(session_id: str) -> bool:
    return session_id in _resuming


def begin_resume(session_id: str) -> bool:
    if session_id in _resuming:
        return False
    _resuming.add(session_id)
    return True


def end_resume(session_id: str) -> None:
    _resuming.discard(session_id)


def handle(name: str, session_id: str = "") -> str:
    """What is typed after `@gator/` to name a session: its name with spaces gone."""
    return Peer({"session_id": session_id or name, "pty_id": "", "state": "", "title": name}).spaceless


def warning(mode: str | None) -> str:
    # Chat may message an accept-edits tab, but its file edits go unasked, so the away list still says so.
    if mode == "acceptEdits":
        return WARN_EDITS
    if mode in (None, agent_state.UNKNOWN_MODE) or mode in SAFE_MODES:
        return ""
    return WARN_BYPASS


def _row(entry: dict, state: str, mode: str | None) -> dict:
    peer = Peer({**entry, "title": entry.get("title") or ""})
    row = {
        "session_id": entry["session_id"],
        "agent": entry["agent"],
        "project_id": entry.get("project_id") or "",
        "name": peer.display,
        "state": state,
        "mode": mode,
        "warning": warning(mode),
        "preticked": state in (OPEN, ASLEEP) and not warning(mode),
        "pty_id": entry.get("pty_id", ""),
    }
    if entry.get("last_active_at"):
        row["last_active_at"] = entry["last_active_at"]
    return row


def _live_mode(entry: dict) -> str | None:
    if entry["state"] == "live":
        return agent_state.read_mode(entry["pty_id"])
    return entry.get("mode")


def running_rows(entries: list[dict] | None = None) -> dict[str, dict]:
    """Open and asleep sessions by session id, plus ended ones kept as wake targets. A live one wins over
    a record of the same session. Blocking."""
    entries = WakeGateway().entries() if entries is None else entries
    found: dict[str, dict] = {}
    for e in entries:
        sid = e.get("session_id")
        if not sid:
            continue
        if e["state"] == "live":
            row = _row(e, OPEN, _live_mode(e))
        elif e.get("ended"):
            row = _row(e, ENDED, e.get("mode"))
        else:
            row = _row(e, ASLEEP, e.get("mode"))
        seen = found.get(sid)
        if seen is None or _rank(row) > _rank(seen):
            found[sid] = row
    return found


def _rank(row: dict) -> int:
    return {OPEN: 3, ASLEEP: 2, ENDED: 1}[row["state"]]


# The newest stored sessions across every project. Scanning the disk is slow (seconds when cold), so the
# result is kept and served stale while a background thread rescans: nothing a person clicks waits on it.
_pool: dict = {"rows": None, "at": 0.0}
_pool_lock = threading.Lock()
_pool_refreshing = threading.Lock()


def _scan_pool() -> list[dict]:
    import agent_sessions
    from agent_capabilities import relayable
    from skills.code_agent.projects import list_projects

    found: list[tuple[float, dict]] = []
    for project in list_projects():
        repo = project.get("repo_path")
        if not repo:
            continue
        try:
            stored = agent_sessions.scan_project(repo)
        except Exception:
            _log.warning("could not read the stored sessions of %s", project.get("name"), exc_info=True)
            continue
        for rec in stored:
            if not relayable(rec["agent"]):
                continue
            entry = {
                "session_id": rec["id"],
                "agent": rec["agent"],
                "project_id": project["name"],
                "title": rec.get("title") or "",
                "pty_id": "",
                "last_active_at": rec.get("last_active_at") or 0,
            }
            found.append((entry["last_active_at"], entry))
    found.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in found[:POOL_SIZE]]


def _rescan() -> list[dict]:
    """Scans once at a time: a caller that finds a scan running waits for it and shares its result."""
    with _pool_lock:
        if _pool["rows"] is not None and time.monotonic() - _pool["at"] < POOL_TTL:
            return _pool["rows"]
        rows = _scan_pool()
        _pool["rows"], _pool["at"] = rows, time.monotonic()
        return rows


def _rescan_later() -> None:
    if not _pool_refreshing.acquire(blocking=False):
        return

    def run() -> None:
        try:
            _rescan()
        except Exception:
            _log.warning("could not refresh the stored sessions", exc_info=True)
        finally:
            _pool_refreshing.release()

    threading.Thread(target=run, name="away-pool", daemon=True).start()


def stored_pool(wait: bool = True) -> list[dict] | None:
    """The newest stored sessions. A cached list is returned at once, and rescanned in the background when
    it is old. With nothing cached, waits for a scan (blocking) or, with wait=False, starts one and returns None."""
    rows = _pool["rows"]
    if rows is not None:
        if time.monotonic() - _pool["at"] >= POOL_TTL:
            _rescan_later()
        return rows
    if wait:
        return _rescan()
    _rescan_later()
    return None


def forget_pool() -> None:
    with _pool_lock:
        _pool["rows"], _pool["at"] = None, 0.0


def warm() -> None:
    """Gets the lists the picker needs ready in the background: the running sessions and the stored pool."""
    if _pool["rows"] is not None and time.monotonic() - _pool["at"] < POOL_TTL:
        return

    def run() -> None:
        try:
            WakeGateway().entries()
            stored_pool()
        except Exception:
            _log.warning("could not warm the away list", exc_info=True)

    threading.Thread(target=run, name="away-warm", daemon=True).start()


def _not_running_entries(pool: list[dict], exclude: set[str], limit: int, include: set[str]) -> list[dict]:
    """The `limit` most recently active stored sessions that nothing is running, newest first, and also the
    ones in `include` (a remembered choice) that would fall beyond the limit."""
    entries = sorted(
        (e for e in pool if e["session_id"] not in exclude),
        key=lambda e: e.get("last_active_at") or 0,
        reverse=True,
    )
    return [e for i, e in enumerate(entries) if i < limit or e["session_id"] in include]


def not_running_rows(exclude: set[str], limit: int = NOT_RUNNING_SHOWN, include: set[str] = frozenset()) -> list[dict]:
    """The most recent stored sessions that nothing is running, newest first. Blocking on a cold cache."""
    entries = _not_running_entries(stored_pool() or [], exclude, limit, include)
    return [_row(entry, NOT_RUNNING, None) for entry in entries]


def idle_count(exclude: set[str], include: set[str] = frozenset()) -> int | None:
    """How many stored sessions are not running, from the cache only: None while nothing is cached."""
    pool = _pool["rows"]
    if pool is None:
        return None
    return len(_not_running_entries(pool, exclude, NOT_RUNNING_SHOWN, include))


def _more_than_shown(pool: list[dict] | None, exclude: set[str]) -> bool:
    """Whether more stored sessions are not running than the list shows, from the pool alone."""
    return pool is not None and sum(1 for e in pool if e["session_id"] not in exclude) > NOT_RUNNING_SHOWN


def _last(state: State) -> tuple[set[str], set[str]]:
    """The sessions chosen the last time a list was confirmed, and every running one that was on offer then."""
    record = state.last_away() or {}
    ids, offered = record.get("ids"), record.get("offered")
    chosen = {s for s in ids if isinstance(s, str)} if isinstance(ids, list) else set()
    seen = {s for s in offered if isinstance(s, str)} if isinstance(offered, list) else set()
    return chosen, seen | chosen


def _known_rows(state: State, active: bool = True) -> tuple[dict | None, dict[str, dict]]:
    """The away list and the running sessions plus the chosen ones that are not running, by session id."""
    away = state.away() if active else None
    rows = running_rows()
    for entry in (away or {}).get("sessions", []):
        if entry["session_id"] not in rows:
            rows[entry["session_id"]] = _row({**entry, "title": entry.get("name", "")}, ENDED, entry.get("mode"))
    return away, rows


def _flags(away: dict | None, row: dict, last: tuple[set[str], set[str]] = (set(), set())) -> dict:
    chosen = {s["session_id"] for s in (away or {}).get("sessions", [])}
    seen = set((away or {}).get("seen", []))
    sid = row["session_id"]
    remembered, offered = last
    if row["warning"]:
        preticked = False
    else:
        preticked = True if sid in remembered else False if sid in offered else row["preticked"]
    return {
        **{k: v for k, v in row.items() if k != "pty_id"},
        "preticked": preticked,
        "chosen": sid in chosen,
        "new": away is not None and sid not in chosen and row["state"] in (OPEN, ASLEEP) and sid not in seen,
    }


def snapshot(state: State, active: bool = True) -> dict:
    """What the picker shows at once: one row per running, asleep or chosen session, with whether it is on
    the list and whether it appeared after the list was confirmed, and how many stored sessions wait behind
    "not running" (None until they were looked up). A list of a window that is over is not shown. A session
    chosen the last time is ticked, one left unticked then stays unticked, and a new one follows the usual
    rule; one that runs without asking first is never ticked from memory. Blocking, but never scans the
    disk for stored sessions."""
    away, rows = _known_rows(state, active)
    last = _last(state)
    pool = _pool["rows"]
    stored = {e["session_id"] for e in pool} if pool is not None else set()
    return {
        "confirmed": away is not None,
        "sessions": [_flags(away, row, last) for row in rows.values()],
        "idle_count": idle_count(set(rows), last[0]),
        "idle_more": _more_than_shown(pool, set(rows)),
        "idle_remembered": sorted(last[0] & stored - set(rows)),
    }


def idle_snapshot(state: State, active: bool = True) -> dict:
    """The stored sessions nothing is running, most recently active first. Blocking on a cold cache."""
    away, rows = _known_rows(state, active)
    last = _last(state)
    shown = not_running_rows(set(rows), include=last[0])
    return {
        "sessions": [_flags(away, row, last) for row in shown],
        "more": _more_than_shown(_pool["rows"], set(rows)),
    }


def apply_choice(state: State, session_ids: list[str], now: float) -> tuple[list[dict], list[dict]]:
    """Makes `session_ids` the away list. Returns the sessions that were added and are not running (to be
    resumed) and the entries that were dropped. Ids that match no known session are ignored. Blocking."""
    _, rows = _known_rows(state)
    if any(sid not in rows for sid in session_ids):
        for entry in stored_pool() or []:
            rows.setdefault(entry["session_id"], _row(entry, NOT_RUNNING, None))
    wanted = [sid for sid in dict.fromkeys(session_ids) if sid in rows]
    added: list[dict] = []
    removed: list[dict] = []

    def change(current: dict | None) -> dict:
        old = {s["session_id"]: s for s in (current or {}).get("sessions", [])}
        sessions = []
        for sid in wanted:
            if sid in old:
                sessions.append(old[sid])
                continue
            row = rows[sid]
            entry = {
                "session_id": sid,
                "agent": row["agent"],
                "project_id": row["project_id"],
                "name": row["name"],
                "mode": row["mode"],
                "added_at": now,
                "missing_since": None,
                "ended_at": None,
                "notified": [],
            }
            sessions.append(entry)
            if row["state"] in (NOT_RUNNING, ENDED):
                added.append(entry)
        removed.extend(s for sid, s in old.items() if sid not in wanted)
        seen = (current or {}).get("seen")
        if seen is None:
            seen = [r["session_id"] for r in rows.values() if r["state"] in (OPEN, ASLEEP)]
        return {"set_at": (current or {}).get("set_at") or now, "seen": seen, "sessions": sessions}

    state.update_away(change)
    offered = [sid for sid, r in rows.items() if r["state"] in (OPEN, ASLEEP)]
    state.set_last_away({"ids": wanted, "offered": offered, "at": now})
    for entry in removed:
        forget_ended(entry["session_id"])
    return added, removed


async def resume_added(entries: list[dict], woken_by: str) -> None:
    """Brings back the sessions that were added to the list while not running, one after the other. A
    failure is logged: the person finds the session still not running and can ask from chat."""
    import agent_wake

    for entry in entries:
        sid = entry["session_id"]
        if not begin_resume(sid):
            continue
        try:
            target = await asyncio.to_thread(wake_entry, entry)
            await agent_wake.resume_entry(target, woken_by)
        except agent_wake.WakeRefused as exc:
            _log.warning("could not resume %s when the away list was confirmed: %s", entry.get("name"), exc.reason)
        except Exception:
            _log.warning("could not resume %s when the away list was confirmed", entry.get("name"), exc_info=True)
        finally:
            end_resume(sid)


def forget_ended(session_id: str) -> None:
    """Drops the wake-target records this list made for a session. A real suspended record stays."""
    for pty_id, record in agent_suspend.all_records().items():
        if record.get("session_id") == session_id and record.get("ended"):
            agent_suspend.forget(pty_id)


def clear(state: State) -> None:
    """The list ends with Remote."""
    away = state.away()
    state.update_away(lambda _: None)
    for entry in (away or {}).get("sessions", []):
        forget_ended(entry["session_id"])


def chosen(state: State) -> list[dict] | None:
    """The chosen sessions, or None when no list was ever confirmed (Remote started the old way)."""
    away = state.away()
    return None if away is None else list(away.get("sessions", []))


def saved_mode(session_id: str) -> str | None:
    """The last mode a chosen session reported, while Remote is on. Blocking."""
    state = shared()
    if not Master(state).active():
        return None
    return next((s.get("mode") for s in chosen(state) or [] if s["session_id"] == session_id), None)


def find_chosen(entries: list[dict], word: str) -> list[dict]:
    """Chosen sessions that a typed name, session id or its first eight characters picks."""
    word = word.casefold()
    return [
        e
        for e in entries
        if handle(e.get("name") or e["session_id"], e["session_id"]).casefold() == word
        or e["session_id"].casefold() == word
        or e["session_id"][:8].casefold() == word
    ]


def wake_entry(entry: dict) -> dict:
    """The suspended entry that resumes a chosen session that is not running: its own record, or a new one
    kept for it. Blocking."""
    for pty_id, record in agent_suspend.all_records().items():
        if record.get("session_id") == entry["session_id"]:
            if entry.get("mode") and not record.get("mode"):
                record = agent_suspend.set_mode(pty_id, entry["mode"]) or record
            return _as_entry(pty_id, record)
    record = {
        "agent": entry["agent"],
        "project_id": entry["project_id"],
        "session_id": entry["session_id"],
        "title": entry.get("name") or "",
    }
    if entry.get("mode"):
        record["mode"] = entry["mode"]
    pty_id = agent_suspend.remember_ended(record)
    return _as_entry(pty_id, agent_suspend.suspended_record(pty_id) or record)


def _as_entry(pty_id: str, record: dict) -> dict:
    import agent_wake

    return agent_wake._suspended_entry(pty_id, record)


def sweep(state: State, now: float | None = None, entries: list[dict] | None = None) -> None:
    """Marks the chosen sessions that stopped running. One that has been missing for GRACE_SECONDS is kept as a
    wake target; one that is running again is cleared. Blocking."""
    now = time.time() if now is None else now
    if state.away() is None:
        return
    present = running_rows(entries)

    def change(current: dict | None) -> dict | None:
        if current is None:
            return None
        for s in current.get("sessions", []):
            sid = s["session_id"]
            row = present.get(sid)
            if sid in _resuming:
                s["missing_since"] = None
                continue
            if row is not None and row["state"] in (OPEN, ASLEEP):
                # A reopened terminal reports none until a prompt, so the last one is kept to resume in.
                s["mode"] = row["mode"] or s.get("mode")
                if s.get("ended_at") or s.get("missing_since"):
                    s["ended_at"], s["missing_since"], s["notified"] = None, None, []
                    forget_ended(sid)
                continue
            if s.get("ended_at"):
                continue
            if row is not None:
                s["ended_at"] = now
                continue
            if s.get("missing_since") is None:
                s["missing_since"] = now
            if now - s["missing_since"] >= GRACE_SECONDS:
                wake_entry(s)
                s["ended_at"] = now
        return current

    state.update_away(change)


def take_ended_notices(state: State, channel: str) -> list[dict]:
    """The chosen sessions that ended and have not been announced in `channel`, marked as announced."""
    found: list[dict] = []

    def change(current: dict | None) -> dict | None:
        if current is None:
            return None
        for s in current.get("sessions", []):
            if s.get("ended_at") and channel not in s.get("notified", []):
                s["notified"] = [*s.get("notified", []), channel]
                found.append(dict(s))
        return current

    state.update_away(change)
    return found


def find_known(word: str) -> list[dict]:
    """Sessions Gator knows (running, asleep, ended or stored) that a typed name picks. Blocking."""
    rows = running_rows()
    everything = [*rows.values(), *not_running_rows(set(rows))]
    word = word.casefold()
    return [
        r
        for r in everything
        if handle(r["name"], r["session_id"]).casefold() == word or r["session_id"].casefold() == word
    ]


def current_state(session_id: str, entries: list[dict] | None = None) -> str | None:
    """open, asleep or ended for a session Gator can see, else None. Blocking."""
    row = running_rows(entries).get(session_id)
    return row["state"] if row else None
