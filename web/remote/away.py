"""The away list: the sessions a person chose, when turning Remote on, to stay reachable from chat.

A chosen session that ends is kept as a wake target (a suspended record flagged `ended`), so chat and other
agents can bring it back by name. The list lives in the remote-control state file and ends with Remote."""

from __future__ import annotations

import asyncio
import logging
import time

import agent_state
import agent_suspend
from remote.peers import SAFE_MODES, Peer, WakeGateway
from remote.state import State

_log = logging.getLogger(__name__)

GRACE_SECONDS = 90.0
NOT_RUNNING_SHOWN = 20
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
    if mode is None or mode in SAFE_MODES:
        return ""
    return WARN_EDITS if mode == "acceptEdits" else WARN_BYPASS


def _row(entry: dict, state: str, mode: str | None) -> dict:
    peer = Peer({**entry, "title": entry.get("title") or ""})
    return {
        "session_id": entry["session_id"],
        "agent": entry["agent"],
        "project_id": entry.get("project_id") or "",
        "name": peer.display,
        "state": state,
        "mode": mode,
        "warning": warning(mode),
        "preticked": state in (OPEN, ASLEEP) and (mode is None or mode in SAFE_MODES),
        "pty_id": entry.get("pty_id", ""),
    }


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


def not_running_rows(exclude: set[str], limit: int = NOT_RUNNING_SHOWN) -> list[dict]:
    """The most recent stored sessions of every project that nothing is running, newest first. Blocking."""
    import agent_sessions
    from agent_capabilities import relayable
    from skills.code_agent.projects import list_projects

    found: list[dict] = []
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
            if rec["id"] in exclude or not relayable(rec["agent"]):
                continue
            found.append((rec.get("last_active_at") or 0, project["name"], rec))
    found.sort(key=lambda item: item[0], reverse=True)
    rows = []
    for _, project_name, rec in found[:limit]:
        entry = {
            "session_id": rec["id"],
            "agent": rec["agent"],
            "project_id": project_name,
            "title": rec.get("title") or "",
            "pty_id": "",
        }
        rows.append(_row(entry, NOT_RUNNING, None))
    return rows


def snapshot(state: State, active: bool = True) -> dict:
    """Everything the picker shows: one row per session, with whether it is on the list and whether it
    appeared after the list was confirmed. A list of a window that is over is not shown. Blocking."""
    away = state.away() if active else None
    chosen = {s["session_id"]: s for s in (away or {}).get("sessions", [])}
    seen = set((away or {}).get("seen", []))
    rows = running_rows()
    for sid, entry in chosen.items():
        if sid not in rows:
            rows[sid] = _row({**entry, "title": entry.get("name", "")}, ENDED, entry.get("mode"))
    rows_list = list(rows.values())
    stored = not_running_rows(set(rows))
    out = []
    for row in [*rows_list, *stored]:
        sid = row["session_id"]
        out.append(
            {
                **{k: v for k, v in row.items() if k != "pty_id"},
                "chosen": sid in chosen,
                "new": away is not None and sid not in chosen and row["state"] in (OPEN, ASLEEP) and sid not in seen,
            }
        )
    return {"confirmed": away is not None, "sessions": out}


def apply_choice(state: State, session_ids: list[str], now: float) -> tuple[list[dict], list[dict]]:
    """Makes `session_ids` the away list. Returns the sessions that were added and are not running (to be
    resumed) and the entries that were dropped. Ids that match no known session are ignored. Blocking."""
    rows = {r["session_id"]: r for r in snapshot(state)["sessions"]}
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

