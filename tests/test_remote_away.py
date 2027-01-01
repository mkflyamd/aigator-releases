"""The away list: the sessions chosen when Remote control is turned on, how chat reaches them, how an ended one
is kept as a wake target and brought back with `@gator/resume`, and the routes that set the list."""

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_state
import agent_suspend
import agent_wake
from remote import away, commands, peers, status
from remote.commands import parse
from remote.master import ARM_SECONDS, Master
from remote.state import State
from routes import remote_control
from security import verify_csrf
from tests.test_remote_peers import PeerWorld, baselined, entry
from tests.test_remote_runner import BUDGET, Clock

HOUR = 3600.0


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    """Suspended records and their wake-target file live under tmp; no stored sessions are on disk."""
    monkeypatch.setattr(agent_suspend, "STATE_FILE", tmp_path / "suspended-agents.json")
    monkeypatch.setattr(agent_state, "read_mode", lambda pty: "default")
    monkeypatch.setattr(away, "_scan_pool", lambda: [])
    monkeypatch.setattr(away, "_pool", {"rows": None, "at": 0.0})
    monkeypatch.setattr(away, "_resuming", set())


def stored_entry(session_id, project="budget", title="Old"):
    return {"session_id": session_id, "agent": "claude", "project_id": project, "title": title, "pty_id": ""}


class Gateway:
    def __init__(self, *entries):
        self.listed = list(entries)

    def entries(self):
        return list(self.listed)


def rows_of(monkeypatch, *entries):
    monkeypatch.setattr(away, "WakeGateway", lambda: Gateway(*entries))


def chosen_entry(session_id, name="Chosen", **over):
    return {
        "session_id": session_id,
        "agent": "claude",
        "project_id": "budget",
        "name": name,
        "mode": "default",
        "added_at": 1.0,
        "missing_since": None,
        "ended_at": None,
        "notified": [],
        **over,
    }


def set_list(state, *sessions, seen=()):
    state.update_away(lambda _: {"set_at": 1.0, "seen": list(seen), "sessions": list(sessions)})


# ---------------------------------------------------------------- the stored list


def test_the_list_is_stored_with_the_state_and_none_removes_it(tmp_path):
    state = State(tmp_path / "s.json")
    assert state.away() is None
    saved = state.update_away(lambda current: {"sessions": [{"session_id": "a"}], "was": current})
    assert saved["was"] is None
    assert State(tmp_path / "s.json").away() == saved
    state.update_away(lambda current: None)
    assert state.away() is None


# ---------------------------------------------------------------- what the picker shows


@pytest.mark.parametrize(
    "mode, text",
    [
        ("default", ""),
        ("plan", ""),
        ("auto", ""),
        (None, ""),
        ("bypassPermissions", away.WARN_BYPASS),
        ("dontAsk", away.WARN_BYPASS),
        ("acceptEdits", away.WARN_EDITS),
    ],
)
def test_only_modes_that_skip_the_prompts_carry_a_warning(mode, text):
    assert away.warning(mode) == text


def test_the_warnings_use_the_agreed_copy():
    assert away.WARN_BYPASS == "Chat messages could make it act on its own."
    assert away.WARN_EDITS == "Chat messages could make it change files on its own."


def test_open_and_asleep_sessions_that_ask_first_are_preticked_and_the_rest_are_not(tmp_path, monkeypatch):
    modes = {"p-live": "default", "p-wild": "bypassPermissions", "p-edit": "acceptEdits"}
    monkeypatch.setattr(agent_state, "read_mode", lambda pty: modes[pty])
    rows_of(
        monkeypatch,
        {**entry("Live", session_id="s-live", pty="p"), "pty_id": "p-live"},
        {**entry("Wild", session_id="s-wild", pty="p"), "pty_id": "p-wild"},
        {**entry("Edit", session_id="s-edit", pty="p"), "pty_id": "p-edit"},
        {**entry("Asleep", session_id="s-asleep", state="suspended"), "mode": "plan"},
        {**entry("Unknown", session_id="s-unknown", state="suspended"), "mode": None},
    )
    sessions = {r["name"]: r for r in away.snapshot(State(tmp_path / "s.json"))["sessions"]}
    assert {n: r["preticked"] for n, r in sessions.items()} == {
        "Live": True,
        "Wild": False,
        "Edit": False,
        "Asleep": True,
        "Unknown": True,
    }
    assert sessions["Live"]["state"] == "open" and sessions["Asleep"]["state"] == "asleep"
    assert sessions["Wild"]["warning"] == away.WARN_BYPASS
    assert sessions["Edit"]["warning"] == away.WARN_EDITS
    assert sessions["Live"]["warning"] == ""
    assert sessions["Live"]["project_id"] == "budget"
    assert all("pty_id" not in r for r in sessions.values())


def test_a_live_session_wins_over_its_own_suspended_record(tmp_path, monkeypatch):
    rows_of(
        monkeypatch,
        entry("Same", session_id="s-1", state="suspended"),
        entry("Same", session_id="s-1", state="live"),
    )
    only = away.snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [(r["session_id"], r["state"]) for r in only] == [("s-1", "open")]


def test_an_ended_record_is_listed_as_ended(tmp_path, monkeypatch):
    rows_of(monkeypatch, {**entry("Gone", session_id="s-1", state="suspended"), "ended": True})
    only = away.snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [(r["state"], r["preticked"]) for r in only] == [("ended", False)]


def test_stored_sessions_that_nothing_runs_are_listed_as_not_running(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-1"))
    monkeypatch.setattr(away, "_scan_pool", lambda: [stored_entry("s-1", "other", "Same"), stored_entry("s-9", "other")])
    sessions = away.idle_snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [(r["session_id"], r["state"], r["preticked"]) for r in sessions] == [("s-9", "not_running", False)]


def test_before_confirming_nothing_is_chosen_or_new(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-1"))
    snap = away.snapshot(State(tmp_path / "s.json"))
    assert snap["confirmed"] is False
    assert [(r["chosen"], r["new"]) for r in snap["sessions"]] == [(False, False)]


def test_a_session_opened_after_confirming_is_new_and_unchosen(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    rows_of(monkeypatch, entry("Old", session_id="s-old"))
    away.apply_choice(state, ["s-old"], 10.0)
    rows_of(monkeypatch, entry("Old", session_id="s-old"), entry("Fresh", session_id="s-new"))
    snap = away.snapshot(state)
    assert snap["confirmed"] is True
    flags = {r["name"]: (r["chosen"], r["new"]) for r in snap["sessions"]}
    assert flags == {"Old": (True, False), "Fresh": (False, True)}


def test_a_list_whose_window_is_over_is_not_shown(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    rows_of(monkeypatch, entry("Old", session_id="s-old"))
    away.apply_choice(state, ["s-old"], 10.0)
    snap = away.snapshot(state, active=False)
    assert snap["confirmed"] is False
    assert [(r["chosen"], r["new"]) for r in snap["sessions"]] == [(False, False)]


# ---------------------------------------------------------------- choosing


def test_confirming_records_the_chosen_sessions_and_ignores_unknown_ids(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    rows_of(monkeypatch, entry("One", session_id="s-1"), entry("Two", session_id="s-2"))
    added, removed = away.apply_choice(state, ["s-2", "s-2", "nope"], 50.0)
    assert (added, removed) == ([], [])
    saved = state.away()
    assert [s["session_id"] for s in saved["sessions"]] == ["s-2"]
    assert saved["sessions"][0]["name"] == "Two" and saved["sessions"][0]["added_at"] == 50.0
    assert saved["seen"] == ["s-1", "s-2"]
    assert saved["set_at"] == 50.0


def test_a_session_that_is_not_running_is_returned_to_be_resumed(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    rows_of(monkeypatch, entry("One", session_id="s-1"))
    monkeypatch.setattr(away, "_scan_pool", lambda: [stored_entry("s-9")])
    added, _ = away.apply_choice(state, ["s-1", "s-9"], 1.0)
    assert [e["session_id"] for e in added] == ["s-9"]


def test_changing_the_list_keeps_what_stayed_and_drops_the_ended_record_of_what_left(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    rows_of(monkeypatch, entry("One", session_id="s-1"), entry("Two", session_id="s-2"))
    away.apply_choice(state, ["s-1", "s-2"], 10.0)
    first = state.away()["sessions"][0]
    agent_suspend.remember_ended({"agent": "claude", "project_id": "budget", "session_id": "s-2", "title": "Two"})
    assert any(r["session_id"] == "s-2" for r in agent_suspend.all_records().values())
    _, removed = away.apply_choice(state, ["s-1"], 99.0)
    assert [e["session_id"] for e in removed] == ["s-2"]
    assert state.away()["sessions"] == [first]
    assert not any(r["session_id"] == "s-2" for r in agent_suspend.all_records().values())


def test_clearing_ends_the_list_and_its_wake_targets_but_not_a_real_suspended_record(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1"), chosen_entry("s-2"))
    agent_suspend.remember_ended({"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One"})
    agent_suspend._remember("real", {"agent": "claude", "project_id": "budget", "session_id": "s-2", "title": "Two", "at": time.time()}, time.time())
    away.clear(state)
    assert state.away() is None
    assert list(agent_suspend.all_records()) == ["real"]


# ---------------------------------------------------------------- ended sessions stay reachable


def test_an_ended_session_is_kept_as_a_wake_target(tmp_path):
    pty_id = agent_suspend.remember_ended(
        {"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "Memory leak", "mode": "plan"}, now=100.0
    )
    record = agent_suspend.suspended_record(pty_id)
    assert record["ended"] is True and record["at"] == 100.0 and record["mode"] == "plan"
    targets = json.loads(agent_suspend.targets_file().read_text(encoding="utf-8"))
    assert [(t["name"], t["session_id"], t["project_id"]) for t in targets] == [("Memory leak", "s-1", "budget")]
    entry_ = agent_wake._suspended_entry(pty_id, record)
    assert entry_["ended"] is True and entry_["session_id"] == "s-1"
    assert agent_wake._suspended_entry("x", {**record, "ended": False})["ended"] is False


def test_the_wake_entry_reuses_a_record_of_the_session_and_otherwise_keeps_a_new_one(tmp_path):
    kept = {"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One", "at": 5.0}
    agent_suspend._remember("old-pty", kept, 5.0)
    assert away.wake_entry(chosen_entry("s-1"))["pty_id"] == "old-pty"
    fresh = away.wake_entry(chosen_entry("s-2", name="Two", mode="plan"))
    record = agent_suspend.suspended_record(fresh["pty_id"])
    assert record["ended"] is True and record["title"] == "Two" and record["mode"] == "plan"
    assert fresh["session_id"] == "s-2" and fresh["ended"] is True


def test_a_chosen_session_that_stops_running_is_marked_ended_after_the_grace_period(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1", name="Memory leak"))
    away.sweep(state, 100.0, entries=[])
    assert state.away()["sessions"][0]["missing_since"] == 100.0
    assert state.away()["sessions"][0]["ended_at"] is None
    away.sweep(state, 100.0 + away.GRACE_SECONDS - 1, entries=[])
    assert state.away()["sessions"][0]["ended_at"] is None
    away.sweep(state, 100.0 + away.GRACE_SECONDS, entries=[])
    assert state.away()["sessions"][0]["ended_at"] == 100.0 + away.GRACE_SECONDS
    assert [r["session_id"] for r in agent_suspend.all_records().values()] == ["s-1"]


def test_a_session_that_comes_back_within_the_grace_period_is_never_ended(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1"))
    away.sweep(state, 100.0, entries=[])
    away.sweep(state, 110.0, entries=[entry("Chosen", session_id="s-1")])
    away.sweep(state, 400.0, entries=[entry("Chosen", session_id="s-1")])
    saved = state.away()["sessions"][0]
    assert saved["ended_at"] is None and agent_suspend.all_records() == {}


def test_an_ended_session_that_runs_again_leaves_the_ended_state(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1", ended_at=50.0, notified=["teams"]))
    agent_suspend.remember_ended({"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One"})
    away.sweep(state, 500.0, entries=[entry("Chosen", session_id="s-1")])
    saved = state.away()["sessions"][0]
    assert (saved["ended_at"], saved["missing_since"], saved["notified"]) == (None, None, [])
    assert agent_suspend.all_records() == {}


def test_a_session_being_resumed_is_not_called_ended(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1", missing_since=1.0))
    assert away.begin_resume("s-1") and not away.begin_resume("s-1")
    away.sweep(state, 10_000.0, entries=[])
    assert state.away()["sessions"][0]["ended_at"] is None
    away.end_resume("s-1")
    assert away.resuming("s-1") is False


def test_the_last_reported_mode_is_remembered_and_a_blank_one_does_not_erase_it(tmp_path, monkeypatch):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1", mode=None))
    reported = {"mode": "default"}
    monkeypatch.setattr(agent_state, "read_mode", lambda pty: reported["mode"])

    def saved_after_a_sweep(mode):
        reported["mode"] = mode
        away.sweep(state, 100.0, entries=[entry("Chosen", session_id="s-1")])
        return state.away()["sessions"][0]["mode"]

    assert saved_after_a_sweep("default") == "default"
    assert saved_after_a_sweep(None) == "default", "a reopened terminal has not reported one yet"
    assert saved_after_a_sweep("acceptEdits") == "acceptEdits", "the latest reported mode wins"


def test_the_wake_entry_gives_a_record_without_a_mode_the_remembered_one(tmp_path):
    record = {"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One", "at": 5.0}
    agent_suspend._remember("old-pty", record, 5.0)
    assert away.wake_entry(chosen_entry("s-1", mode="plan"))["mode"] == "plan"
    assert agent_suspend.suspended_record("old-pty") == {**record, "mode": "plan"}


def test_the_wake_entry_keeps_the_mode_a_record_already_has(tmp_path):
    record = {"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One", "mode": "default", "at": 5.0}
    agent_suspend._remember("old-pty", record, 5.0)
    away.wake_entry(chosen_entry("s-1", mode="auto"))
    assert agent_suspend.suspended_record("old-pty")["mode"] == "default"


def test_an_agent_with_no_reported_mode_is_refused_with_what_to_do():
    with pytest.raises(agent_wake.WakeRefused) as raised:
        peers._judge_mode(None)
    assert raised.value.code == "unknown_mode" and raised.value.reason.endswith("Type anything in its tab first.")


def test_each_channel_hears_of_an_ended_session_once(tmp_path):
    state = State(tmp_path / "s.json")
    set_list(state, chosen_entry("s-1", ended_at=5.0), chosen_entry("s-2"))
    assert [e["session_id"] for e in away.take_ended_notices(state, "teams")] == ["s-1"]
    assert away.take_ended_notices(state, "teams") == []
    assert [e["session_id"] for e in away.take_ended_notices(state, "slack")] == ["s-1"]


def test_a_chosen_session_is_found_by_its_spaceless_name_id_or_first_eight_characters():
    chosen = [chosen_entry("0123456789abcdef", name="Design Head"), chosen_entry("fedcba9876543210", name="Other")]  # pragma: allowlist secret
    for word in ("designhead", "DESIGNHEAD", "0123456789abcdef", "01234567"):
        assert [e["name"] for e in away.find_chosen(chosen, word)] == ["Design Head"]
    assert away.find_chosen(chosen, "design") == []
    assert away.handle("Design Head", "x") == "DesignHead"


# ---------------------------------------------------------------- grammar and copy


def test_resume_takes_one_spaceless_name_after_a_slash():
    found = parse("@gator/resume DesignHead")
    assert (found.kind, found.name) == ("resume", "designhead")
    assert parse("@gator/resume").kind == "resume" and parse("@gator/resume").name is None
    assert parse("@gator resume").kind == "resume"
    assert parse("@gator/resume 0123abcd").name == "0123abcd"


def test_resume_with_a_name_and_no_slash_is_a_plain_message_for_the_agent():
    found = parse("@gator resume DesignHead")
    assert found.kind == "send" and found.text == "resume DesignHead"


def test_resume_with_spaces_in_the_name_is_not_a_command():
    assert parse("@gator/resume Design Head").kind == "unknown"


def test_the_ended_notice_shows_three_sessions_and_counts_the_rest():
    items = [(f"Session {n}", f"Session{n}") for n in range(1, 6)]
    text = commands.away_ended(items)
    assert text.count("ended. Say `@gator/resume") == 3
    assert "Session3" in text and "Session4" not in text
    assert "+ 2 more ended." in text
    assert "more ended" not in commands.away_ended(items[:3])
    assert "`@gator/resume Session1`" in commands.away_ended(items[:1])


def test_the_refusal_copy_names_the_session_and_what_to_do():
    assert "isn’t on your away list" in commands.resume_not_chosen("Memory leak")
    assert "Add it at your desk." in commands.resume_not_chosen("Memory leak")
    assert "isn’t on your away list" in commands.peer_not_chosen("Memory leak")
    assert "I can’t pick it" in commands.pick_not_chosen("Memory leak")
    assert "`@gator/resume MemoryLeak`" in commands.peer_ended("Memory leak", "MemoryLeak")
    assert "`@gator/resume MemoryLeak`" in commands.resume_failed("Memory leak", "MemoryLeak")
    assert "`@gator/resume MemoryLeak`" in commands.peer_wake_failed("Memory leak", "MemoryLeak")
    assert "at your desk" in commands.resume_needs_person("Memory leak")
    assert "already running" in commands.resume_running("Memory leak")
    assert "still starting" in commands.peer_starting("Memory leak")
    assert "Waking it now" in commands.peer_waking("Memory leak")
    assert "I don’t know" in commands.resume_unknown("zzz")
    assert "No sessions are on your away list." in commands.resume_which([])
    assert "`@gator/resume a`" in commands.resume_which(["a", "b"])


def test_the_expiry_line_says_the_away_list_ended_only_when_there_was_one():
    with_list = commands.timed_out(ARM_SECONDS, away=True)
    assert "Remote control turned itself off after 12 hours. Your away list ended with it." in with_list
    assert "away list" not in commands.timed_out(ARM_SECONDS)


# ---------------------------------------------------------------- agent_wake


async def test_a_message_to_a_session_that_only_has_a_transcript_is_refused_as_ended(monkeypatch):
    monkeypatch.setattr(agent_wake, "find_targets", lambda *a: [])
    monkeypatch.setattr(agent_wake, "_has_stored_session", lambda *a: True)
    with pytest.raises(agent_wake.WakeRefused) as raised:
        await agent_wake._wake_and_deliver({"name": "x", "project_id": "budget"}, "Gone", "hi", False)
    assert raised.value.code == "ended"


async def test_a_message_to_a_session_nobody_knows_is_still_not_found(monkeypatch):
    monkeypatch.setattr(agent_wake, "find_targets", lambda *a: [])
    monkeypatch.setattr(agent_wake, "_has_stored_session", lambda *a: False)
    with pytest.raises(agent_wake.WakeRefused) as raised:
        await agent_wake._wake_and_deliver({"name": "x", "project_id": "budget"}, "Nobody", "hi", False)
    assert raised.value.code == "not_found"


def test_a_stored_session_is_found_by_id_or_title(monkeypatch):
    import agent_sessions
    from skills.code_agent import projects

    monkeypatch.setattr(agent_wake, "_project_repo", lambda project_id: "C:/repo/budget")
    monkeypatch.setattr(projects, "list_projects", lambda: [{"repo_path": "C:/repo/budget"}])
    monkeypatch.setattr(agent_sessions, "scan_project", lambda repo: [{"id": "AbC-1", "agent": "claude", "title": "Memory leak"}])
    assert agent_wake._has_stored_session("abc-1", "budget", False) is True
    assert agent_wake._has_stored_session("memory leak", "budget", False) is True
    assert agent_wake._has_stored_session("other", "budget", False) is False
    assert agent_wake._has_stored_session("memory leak", None, True) is True


async def test_resuming_waits_for_the_session_and_types_nothing(monkeypatch):
    pty_id = agent_suspend.remember_ended({"agent": "claude", "project_id": "budget", "session_id": "s-1", "title": "One"})
    seen = {}

    async def fake_resume(target, woken_by, message):
        seen.update(woken_by=woken_by, message=message)
        return "new-pty"

    async def fake_ready(pty, seconds):
        seen["ready"] = pty

    class Running:
        done = False

    async def fake_pty(pty):
        return Running()

    monkeypatch.setattr(agent_wake, "_resume", fake_resume)
    monkeypatch.setattr(agent_wake, "_wait_ready", fake_ready)
    monkeypatch.setattr(agent_wake, "_pty", fake_pty)
    target = agent_wake._suspended_entry(pty_id, agent_suspend.suspended_record(pty_id))
    assert await agent_wake.resume_entry(target, "Teams chat") == "new-pty"
    assert seen == {"woken_by": "Teams chat", "message": "", "ready": "new-pty"}
    assert agent_suspend.suspended_record(pty_id) is None, "the record is dropped once the session runs"
    assert agent_wake.claim("s-1"), "the session is released"
    agent_wake.release("s-1")


async def test_resuming_a_session_that_is_being_woken_is_refused_as_busy():
    assert agent_wake.claim("s-busy")
    try:
        with pytest.raises(agent_wake.WakeRefused) as raised:
            await agent_wake.resume_entry({"session_id": "s-busy", "pty_id": "x"}, "Teams chat")
        assert raised.value.code == "busy"
    finally:
        agent_wake.release("s-busy")


async def test_resuming_a_record_that_vanished_fails():
    with pytest.raises(agent_wake.WakeRefused) as raised:
        await agent_wake.resume_entry({"session_id": "s-gone", "pty_id": "missing"}, "Teams chat")
    assert raised.value.code == "failed"
    assert agent_wake.claim("s-gone")
    agent_wake.release("s-gone")


# ---------------------------------------------------------------- the chat runner


def chosen_world(tmp_path, *entries, chosen=("MergeBrain",)):
    pw = PeerWorld(tmp_path, *entries)
    pw.state.update_away(
        lambda _: {
            "set_at": 1.0,
            "seen": [],
            "sessions": [
                chosen_entry(e["session_id"], e["title"])
                for e in entries
                if e["title"] in chosen
            ],
        }
    )
    return pw


@pytest.fixture
def world(tmp_path):
    return chosen_world(
        tmp_path,
        entry("MergeBrain"),
        entry("Design Head", state="suspended"),
        entry("Stranger"),
        chosen=("MergeBrain", "Design Head"),
    )


async def test_a_chosen_session_can_be_messaged(world):
    await baselined(world)
    await world.say("@gator MergeBrain please rebase")
    assert world.gateway.sent == [("MergeBrain", "please rebase", "Teams chat")]
    assert world.channel.posted == [commands.peer_sent("MergeBrain", False)]


async def test_a_session_that_is_not_on_the_list_is_refused_and_nothing_is_sent(world):
    await baselined(world)
    await world.say("@gator Stranger please rebase")
    assert world.gateway.sent == []
    assert world.channel.posted == [commands.peer_not_chosen("Stranger")]


async def test_picking_a_session_that_is_not_on_the_list_is_refused(world):
    await baselined(world)
    await world.say("@gator/stranger")
    assert world.channel.posted == [commands.pick_not_chosen("Stranger")]
    assert world.runner._target is None


async def test_a_chosen_session_that_ended_is_refused_with_how_to_resume_it(tmp_path):
    ended = {**entry("Gone", state="suspended"), "ended": True}
    w = chosen_world(tmp_path, entry("MergeBrain"), ended, chosen=("MergeBrain", "Gone"))
    await baselined(w)
    await w.say("@gator Gone hello")
    assert w.gateway.sent == []
    assert w.channel.posted == [commands.peer_ended("Gone", "Gone")]


async def test_a_chosen_session_that_is_asleep_is_woken_with_a_notice_first(world):
    await baselined(world)
    world.gateway.woke = True
    await world.say("@gator Design Head tighten the dock")
    assert world.gateway.sent == [("Design Head", "tighten the dock", "Teams chat")]
    assert world.channel.posted[0] == commands.peer_waking("Design Head")
    assert world.channel.posted[1] == commands.peer_sent("Design Head", True)


async def test_a_wake_that_fails_says_how_to_try_again(world):
    await baselined(world)
    world.gateway.refuse, world.gateway.refuse_code = "could not start", "failed"
    await world.say("@gator Design Head hi")
    assert world.channel.posted == [commands.peer_waking("Design Head"), commands.peer_wake_failed("Design Head", "DesignHead")]


async def test_a_session_that_is_still_starting_asks_for_a_minute(world):
    await baselined(world)
    world.gateway.refuse, world.gateway.refuse_code = "waiting", "not_ready"
    await world.say("@gator Design Head hi")
    assert world.channel.posted == [commands.peer_waking("Design Head"), commands.peer_starting("Design Head")]


async def test_without_a_confirmed_list_every_session_can_be_messaged(tmp_path):
    w = PeerWorld(tmp_path, entry("Stranger"))
    await baselined(w)
    await w.say("@gator Stranger hi")
    assert w.gateway.sent == [("Stranger", "hi", "Teams chat")]


async def test_a_list_left_over_from_a_closed_window_restricts_nothing(world):
    await baselined(world)
    assert world.runner._away_list() is not None
    Master(world.state, world.clock).disarm()
    assert world.state.away() is not None
    assert world.runner._away_list() is None


def make_resume(monkeypatch, *, state=None, refuse=None, calls=None):
    calls = calls if calls is not None else []

    async def resume_entry(target, woken_by):
        calls.append((target["session_id"], woken_by))
        if refuse:
            raise agent_wake.WakeRefused(refuse, "no")
        return "pty"

    monkeypatch.setattr(agent_wake, "resume_entry", resume_entry)
    monkeypatch.setattr(away, "wake_entry", lambda e: {"session_id": e["session_id"], "pty_id": "k"})
    monkeypatch.setattr(away, "current_state", lambda sid: state)
    return calls


async def test_resume_brings_back_a_chosen_session_and_says_so(world, monkeypatch):
    calls = make_resume(monkeypatch, state="ended")
    await baselined(world)
    await world.say("@gator/resume DesignHead")
    assert calls == [("DesignHead-0000-aaaa-bbbb".lower(), "Teams chat")]
    assert world.channel.posted == [commands.resume_started("Design Head"), commands.resume_done("Design Head")]
    assert away.resuming("DesignHead-0000-aaaa-bbbb".lower()) is False


async def test_resume_names_a_session_by_its_first_eight_characters(world, monkeypatch):
    calls = make_resume(monkeypatch, state="ended")
    await baselined(world)
    await world.say("@gator/resume designhe")
    assert len(calls) == 1


async def test_resume_of_a_running_session_says_it_is_running(world, monkeypatch):
    calls = make_resume(monkeypatch, state="open")
    await baselined(world)
    await world.say("@gator/resume MergeBrain")
    assert calls == [] and world.channel.posted == [commands.resume_running("MergeBrain")]


async def test_resume_refuses_a_session_that_is_not_chosen_and_resumes_nothing(world, monkeypatch):
    calls = make_resume(monkeypatch, state="ended")
    monkeypatch.setattr(away, "find_known", lambda word: [{"name": "Stranger"}])
    await baselined(world)
    await world.say("@gator/resume stranger")
    assert calls == [] and world.channel.posted == [commands.resume_not_chosen("Stranger")]


async def test_resume_of_a_name_nobody_has_says_it_does_not_know_it(world, monkeypatch):
    calls = make_resume(monkeypatch, state="ended")
    monkeypatch.setattr(away, "find_known", lambda word: [])
    await baselined(world)
    await world.say("@gator/resume nobody")
    assert calls == [] and world.channel.posted == [commands.resume_unknown("nobody")]


async def test_resume_with_no_name_lists_the_chosen_sessions(world, monkeypatch):
    make_resume(monkeypatch, state="ended")
    await baselined(world)
    await world.say("@gator/resume")
    assert world.channel.posted == [commands.resume_which(["MergeBrain", "DesignHead"])]


async def test_resume_that_fails_says_how_to_try_again(world, monkeypatch):
    make_resume(monkeypatch, state="ended", refuse="failed")
    await baselined(world)
    await world.say("@gator/resume DesignHead")
    assert world.channel.posted == [commands.resume_started("Design Head"), commands.resume_failed("Design Head", "DesignHead")]
    assert away.resuming("DesignHead-0000-aaaa-bbbb".lower()) is False


async def test_resume_that_waits_for_a_person_says_so(world, monkeypatch):
    make_resume(monkeypatch, state="ended", refuse="not_ready")
    await baselined(world)
    await world.say("@gator/resume DesignHead")
    assert world.channel.posted[-1] == commands.resume_needs_person("Design Head")


async def test_resume_does_not_start_a_second_time_while_one_is_running(world, monkeypatch):
    calls = make_resume(monkeypatch, state="ended")
    await baselined(world)
    assert away.begin_resume("DesignHead-0000-aaaa-bbbb".lower())
    await world.say("@gator/resume DesignHead")
    assert calls == [] and world.channel.posted == [commands.resume_running("Design Head")]


async def test_resume_is_refused_when_no_list_was_confirmed(tmp_path, monkeypatch):
    w = PeerWorld(tmp_path, entry("MergeBrain"))
    calls = make_resume(monkeypatch, state="ended")
    monkeypatch.setattr(away, "find_known", lambda word: [{"name": "MergeBrain"}])
    await baselined(w)
    await w.say("@gator/resume MergeBrain")
    assert calls == [] and w.channel.posted == [commands.resume_not_chosen("MergeBrain")]


async def test_a_session_that_ended_is_announced_once_in_the_chat(world, monkeypatch):
    monkeypatch.setattr(away, "sweep", lambda state, now=None, entries=None: None)
    sid = "MergeBrain-0000-aaaa-bbbb".lower()
    world.state.update_away(
        lambda current: {**current, "sessions": [{**s, "ended_at": 5.0} if s["session_id"] == sid else s for s in current["sessions"]]}
    )
    await baselined(world)
    world.clock.now += away.GRACE_SECONDS
    await world.runner._say_ended()
    assert world.channel.posted == [commands.away_ended([("MergeBrain", "MergeBrain")])]
    world.clock.now += away.GRACE_SECONDS
    await world.runner._say_ended()
    assert len(world.channel.posted) == 1


async def test_ended_notices_wait_for_the_check_interval(world, monkeypatch):
    monkeypatch.setattr(away, "sweep", lambda state, now=None, entries=None: None)
    swept = []
    monkeypatch.setattr(away, "take_ended_notices", lambda state, channel: swept.append(channel) or [])
    await baselined(world)
    world.clock.now += 1000
    await world.runner._say_ended()
    await world.runner._say_ended()
    assert swept == ["teams"]


async def test_the_expiry_notice_says_the_list_ended_when_there_was_one(world):
    await baselined(world)
    await world.service.start(BUDGET, "job")
    world.clock.now += 12 * HOUR + 1
    await world.runner.tick()
    assert commands.timed_out(ARM_SECONDS, away=True) in world.channel.posted


async def test_the_expiry_notice_is_the_plain_one_when_no_list_was_confirmed(tmp_path):
    w = PeerWorld(tmp_path, entry("MergeBrain"))
    await baselined(w)
    await w.service.start(BUDGET, "job")
    w.clock.now += 12 * HOUR + 1
    await w.runner.tick()
    assert commands.timed_out(ARM_SECONDS) in w.channel.posted


# ---------------------------------------------------------------- arming and the routes


@pytest.fixture
def rc_config(monkeypatch):
    cfg = {"teams_remote_control_enabled": True}
    monkeypatch.setattr(status, "load_config", lambda: cfg)
    monkeypatch.setattr(status.relay_settings, "admin_allows_self_chat_autosend", lambda: True)
    monkeypatch.setattr(status.relay_settings, "user_allows_self_chat_autosend", lambda: True)
    return cfg


def test_turning_remote_off_or_starting_a_new_window_ends_the_list(tmp_path, rc_config):
    clock = Clock()
    state = State(tmp_path / "s.json")
    assert status.arm(state, clock) is None
    set_list(state, chosen_entry("s-1"))
    assert status.arm(state, clock) is None and state.away() is not None, "arming a running window keeps the list"
    assert status.restart(state, clock) is None and state.away() is not None
    status.disarm(state, clock)
    assert state.away() is None
    status.arm(state, clock)
    set_list(state, chosen_entry("s-1"))
    clock.now += 13 * HOUR
    assert status.arm(state, clock) is None
    assert state.away() is None, "a list of a window that ran out does not carry into the next one"


@pytest.fixture
def client(rc_config, monkeypatch):
    from remote.state import shared

    app = FastAPI()
    app.include_router(remote_control.router)
    app.dependency_overrides[verify_csrf] = lambda: None
    monkeypatch.setattr(away, "WakeGateway", lambda: Gateway(entry("One", session_id="s-1"), entry("Two", session_id="s-2")))
    return TestClient(app), shared()


def test_the_list_is_not_shown_while_remote_is_off(client):
    c, _ = client
    body = c.get("/api/remote/away").json()
    assert body["confirmed"] is False
    assert [r["name"] for r in body["sessions"]] == ["One", "Two"]
    assert [r["preticked"] for r in body["sessions"]] == [True, True]


def test_confirming_turns_remote_on_and_returns_the_status_with_the_list(client):
    c, state = client
    answer = c.post("/api/remote/away", json={"session_ids": ["s-1", "ghost"]})
    assert answer.status_code == 200
    body = answer.json()
    assert body["state"] == "on" and body["expires_at"] - body["armed_at"] == ARM_SECONDS
    assert body["away"]["confirmed"] is True
    assert {r["name"]: r["chosen"] for r in body["away"]["sessions"]} == {"One": True, "Two": False}
    assert [s["session_id"] for s in state.away()["sessions"]] == ["s-1"]
    assert c.get("/api/remote/away").json()["confirmed"] is True


def test_changing_the_list_does_not_start_a_new_window(client):
    c, state = client
    first = c.post("/api/remote/away", json={"session_ids": ["s-1"]}).json()
    second = c.post("/api/remote/away", json={"session_ids": ["s-2"]}).json()
    assert second["armed_at"] == first["armed_at"] and second["expires_at"] == first["expires_at"]
    assert [s["session_id"] for s in state.away()["sessions"]] == ["s-2"]


def test_an_empty_choice_turns_remote_on_with_no_sessions_and_chat_reaches_none(client):
    c, state = client
    body = c.post("/api/remote/away", json={"session_ids": []}).json()
    assert body["state"] == "on" and body["away"]["confirmed"] is True
    assert state.away()["sessions"] == []


def test_confirming_is_refused_while_replies_are_off_and_opens_no_window(client, monkeypatch):
    c, state = client
    monkeypatch.setattr(status.relay_settings, "user_allows_self_chat_autosend", lambda: False)
    refused = c.post("/api/remote/away", json={"session_ids": ["s-1"]})
    assert refused.status_code == 409 and "Replies" in refused.json()["detail"]
    assert state.master() is None and state.away() is None


def test_the_choice_is_checked_before_it_is_used(client):
    c, _ = client
    assert c.post("/api/remote/away", json={}).status_code == 422
    assert c.post("/api/remote/away", json={"session_ids": "s-1"}).status_code == 422
    assert c.post("/api/remote/away", json={"session_ids": ["x"] * 201}).status_code == 422


def test_sessions_that_are_not_running_are_resumed_in_the_background_after_confirming(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(away, "_scan_pool", lambda: [stored_entry("s-9")])
    resumed = []

    async def resume_added(entries, woken_by):
        resumed.append(([e["session_id"] for e in entries], woken_by))

    monkeypatch.setattr(away, "resume_added", resume_added)
    c.post("/api/remote/away", json={"session_ids": ["s-1", "s-9"]})
    assert resumed == [(["s-9"], "Remote control")]


async def test_resuming_the_added_sessions_survives_one_that_fails(monkeypatch):
    done = []

    async def resume_entry(target, woken_by):
        if target["session_id"] == "s-1":
            raise agent_wake.WakeRefused("failed", "no")
        done.append(target["session_id"])

    monkeypatch.setattr(agent_wake, "resume_entry", resume_entry)
    monkeypatch.setattr(away, "wake_entry", lambda e: {"session_id": e["session_id"], "pty_id": "k"})
    await away.resume_added([chosen_entry("s-1"), chosen_entry("s-2")], "Remote control")
    assert done == ["s-2"]
    assert away._resuming == set()


def test_turning_remote_off_ends_the_list(client):
    c, state = client
    c.post("/api/remote/away", json={"session_ids": ["s-1"]})
    c.post("/api/remote/disarm")
    assert state.away() is None
    assert c.get("/api/remote/away").json()["confirmed"] is False


def test_the_post_route_needs_the_csrf_token(rc_config):
    app = FastAPI()
    app.include_router(remote_control.router)
    refused = TestClient(app).post("/api/remote/away", json={"session_ids": []})
    assert refused.status_code == 403


def test_no_route_was_added_to_the_csrf_baseline():
    from pathlib import Path

    baseline = (Path(__file__).parent / "csrf_route_baseline.txt").read_text(encoding="utf-8")
    assert "remote/away" not in baseline


# ---------------------------------------------------------------- latency: lazy list and cached scan

def counting_scan(monkeypatch, *entries):
    calls = []

    def scan():
        calls.append(1)
        return list(entries)

    monkeypatch.setattr(away, "_scan_pool", scan)
    return calls


def test_the_snapshot_never_scans_the_disk_for_stored_sessions(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-1"))
    calls = counting_scan(monkeypatch, stored_entry("s-9"))
    monkeypatch.setattr(away, "not_running_rows", lambda *a, **k: pytest.fail("the snapshot must not list stored sessions"))
    body = away.snapshot(State(tmp_path / "s.json"))
    assert [r["session_id"] for r in body["sessions"]] == ["s-1"]
    assert calls == []
    assert body["idle_count"] is None


def test_the_count_of_stored_sessions_is_known_once_they_were_looked_up(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-1"))
    counting_scan(monkeypatch, stored_entry("s-1"), stored_entry("s-8"), stored_entry("s-9"))
    state = State(tmp_path / "s.json")
    away.idle_snapshot(state)
    assert away.snapshot(state)["idle_count"] == 2


def test_a_cached_scan_is_reused_and_an_old_one_is_served_while_it_is_refreshed(monkeypatch):
    calls = counting_scan(monkeypatch, stored_entry("s-9"))
    clock = {"now": 100.0}
    monkeypatch.setattr(away.time, "monotonic", lambda: clock["now"])
    refreshed = []
    monkeypatch.setattr(away, "_rescan_later", lambda: refreshed.append(1))
    assert [r["session_id"] for r in away.not_running_rows(set())] == ["s-9"]
    away.not_running_rows(set())
    away.not_running_rows({"s-9"})
    assert len(calls) == 1 and refreshed == []
    clock["now"] += away.POOL_TTL + 1
    assert [r["session_id"] for r in away.not_running_rows(set())] == ["s-9"]
    assert len(calls) == 1 and refreshed == [1]


def test_without_a_cache_the_list_can_start_a_scan_without_waiting_for_it(monkeypatch):
    started = []
    monkeypatch.setattr(away, "_rescan_later", lambda: started.append(1))
    assert away.stored_pool(wait=False) is None
    assert started == [1]


def test_stored_sessions_are_shown_newest_first_and_capped(tmp_path, monkeypatch):
    rows_of(monkeypatch)
    counting_scan(monkeypatch, *[stored_entry(f"s-{i}") for i in range(35)])
    sessions = away.idle_snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [r["session_id"] for r in sessions] == [f"s-{i}" for i in range(away.NOT_RUNNING_SHOWN)]


def test_confirming_a_running_session_does_not_scan_the_disk(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("One", session_id="s-1"))
    calls = counting_scan(monkeypatch, stored_entry("s-9"))
    away.apply_choice(State(tmp_path / "s.json"), ["s-1"], 1.0)
    assert calls == []


def test_a_scan_that_is_running_is_shared_by_the_callers_that_wait_for_it(monkeypatch):
    import threading

    gate, calls = threading.Event(), []

    def scan():
        calls.append(1)
        gate.wait(2)
        return [stored_entry("s-9")]

    monkeypatch.setattr(away, "_scan_pool", scan)
    results = []
    workers = [threading.Thread(target=lambda: results.append(away.stored_pool())) for _ in range(4)]
    for w in workers:
        w.start()
    gate.set()
    for w in workers:
        w.join(5)
    assert len(calls) == 1 and len(results) == 4


def test_the_idle_route_lists_stored_sessions_and_the_main_route_does_not(client, monkeypatch):
    c, _ = client
    calls = counting_scan(monkeypatch, stored_entry("s-9"))
    monkeypatch.setattr(away, "warm", lambda: None)
    main = c.get("/api/remote/away").json()
    assert [r["session_id"] for r in main["sessions"]] == ["s-1", "s-2"] and calls == []
    idle = c.get("/api/remote/away/idle").json()
    assert [(r["session_id"], r["state"]) for r in idle["sessions"]] == [("s-9", "not_running")]
    assert c.get("/api/remote/away").json()["idle_count"] == 1


def test_warming_scans_in_the_background_and_not_again_while_the_cache_is_fresh(monkeypatch):
    import threading

    done = threading.Event()
    calls = []

    def scan():
        calls.append(1)
        done.set()
        return [stored_entry("s-9")]

    monkeypatch.setattr(away, "_scan_pool", scan)
    monkeypatch.setattr(away, "WakeGateway", lambda: Gateway())
    away.warm()
    assert done.wait(5)
    for _ in range(100):
        if away._pool["rows"] is not None:
            break
        time.sleep(0.02)
    away.warm()
    assert calls == [1]


# ---------------------------------------------------------------- sort, remembered choice


def active(session_id, at):
    return {**stored_entry(session_id), "last_active_at": at}


def test_stored_sessions_are_listed_most_recently_active_first_whatever_order_the_scan_gave(tmp_path, monkeypatch):
    rows_of(monkeypatch)
    counting_scan(monkeypatch, active("old", 100.0), active("newest", 900.0), active("mid", 500.0))
    sessions = away.idle_snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [r["session_id"] for r in sessions] == ["newest", "mid", "old"]
    assert [r["last_active_at"] for r in sessions] == [900.0, 500.0, 100.0]


def test_a_stored_session_without_a_time_has_no_activity_hint_and_goes_last(tmp_path, monkeypatch):
    rows_of(monkeypatch)
    counting_scan(monkeypatch, stored_entry("none"), active("some", 5.0))
    sessions = away.idle_snapshot(State(tmp_path / "s.json"))["sessions"]
    assert [r["session_id"] for r in sessions] == ["some", "none"]
    assert "last_active_at" not in sessions[1]


def test_running_sessions_carry_no_activity_time(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-1"))
    assert all("last_active_at" not in r for r in away.snapshot(State(tmp_path / "s.json"))["sessions"])


def world_for_memory(monkeypatch):
    modes = {"p-safe": "default", "p-wild": "bypassPermissions", "p-edit": "acceptEdits", "p-other": "default"}
    monkeypatch.setattr(agent_state, "read_mode", lambda pty: modes[pty])
    rows_of(
        monkeypatch,
        {**entry("Safe", session_id="s-safe", pty="p"), "pty_id": "p-safe"},
        {**entry("Wild", session_id="s-wild", pty="p"), "pty_id": "p-wild"},
        {**entry("Edit", session_id="s-edit", pty="p"), "pty_id": "p-edit"},
    )


def ticks(state):
    return {r["name"]: r["preticked"] for r in away.snapshot(state)["sessions"]}


def test_with_nothing_remembered_the_usual_rule_ticks_the_sessions_that_ask_first(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    assert ticks(State(tmp_path / "s.json")) == {"Safe": True, "Wild": False, "Edit": False}


def test_the_last_choice_is_ticked_and_what_was_left_unticked_stays_unticked(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-wild", "s-safe"], 1.0)
    assert ticks(state) == {"Safe": True, "Wild": False, "Edit": False}
    away.apply_choice(state, ["s-wild"], 2.0)
    assert ticks(state) == {"Safe": False, "Wild": False, "Edit": False}


def test_a_session_that_was_not_on_offer_last_time_follows_the_usual_rule(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, [], 1.0)
    rows_of(
        monkeypatch,
        {**entry("Safe", session_id="s-safe", pty="p"), "pty_id": "p-safe"},
        {**entry("Fresh", session_id="s-fresh", pty="p"), "pty_id": "p-other"},
    )
    assert ticks(state) == {"Safe": False, "Fresh": True}


def test_choosing_nothing_is_remembered_as_choosing_nothing(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, [], 1.0)
    assert ticks(state) == {"Safe": False, "Wild": False, "Edit": False}


def test_the_last_choice_outlives_the_list_and_the_window(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-safe", "s-edit"], 1.0)
    away.clear(state)
    assert state.away() is None
    assert ticks(State(tmp_path / "s.json")) == {"Safe": True, "Wild": False, "Edit": False}


def test_a_session_that_runs_without_asking_is_never_ticked_from_memory(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    state.set_last_away({"ids": ["s-safe", "s-wild", "s-edit"], "offered": ["s-wild", "s-edit"]})
    assert ticks(state) == {"Safe": True, "Wild": False, "Edit": False}
    away.apply_choice(state, ["s-wild", "s-edit"], 1.0)
    away.clear(state)
    assert ticks(state) == {"Safe": False, "Wild": False, "Edit": False}


def test_a_remembered_session_that_is_gone_is_dropped_without_a_trace(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-safe", "s-wild"], 1.0)
    away.clear(state)
    rows_of(monkeypatch, {**entry("Safe", session_id="s-safe", pty="p"), "pty_id": "p-safe"})
    body = away.snapshot(state)
    assert [r["session_id"] for r in body["sessions"]] == ["s-safe"]
    assert body["sessions"][0]["preticked"] is True
    assert body["idle_remembered"] == []


def test_the_last_choice_is_the_last_one_confirmed_including_edits_made_while_remote_is_on(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-safe"], 1.0)
    away.apply_choice(state, ["s-safe", "s-edit"], 2.0)
    away.apply_choice(state, ["s-edit"], 3.0)
    away.apply_choice(state, ["s-safe", "s-edit"], 4.0)
    away.clear(state)
    assert ticks(state) == {"Safe": True, "Wild": False, "Edit": False}


def test_the_pickers_say_when_more_sessions_are_stored_than_are_shown(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-0"))
    state = State(tmp_path / "s.json")
    assert away.snapshot(state)["idle_more"] is False
    counting_scan(monkeypatch, *[active(f"s-{i}", 1000.0 - i) for i in range(away.NOT_RUNNING_SHOWN + 2)])
    body = away.idle_snapshot(state)
    assert body["more"] is True
    assert len(body["sessions"]) == away.NOT_RUNNING_SHOWN
    assert away.snapshot(state)["idle_more"] is True


def test_the_pickers_do_not_say_more_for_exactly_the_shown_number(tmp_path, monkeypatch):
    rows_of(monkeypatch, entry("Live", session_id="s-0"))
    state = State(tmp_path / "s.json")
    counting_scan(monkeypatch, *[active(f"s-{i}", 1000.0 - i) for i in range(away.NOT_RUNNING_SHOWN + 1)])
    body = away.idle_snapshot(state)
    assert body["more"] is False
    assert len(body["sessions"]) == away.NOT_RUNNING_SHOWN
    assert away.snapshot(state)["idle_more"] is False


def test_a_damaged_record_of_the_last_choice_is_ignored(tmp_path, monkeypatch):
    world_for_memory(monkeypatch)
    state = State(tmp_path / "s.json")
    state.set_last_away({"ids": "s-wild", "offered": [3, None]})
    assert ticks(state) == {"Safe": True, "Wild": False, "Edit": False}
    state.set_last_away({"ids": ["s-safe", 7], "offered": {"a": 1}})
    assert ticks(state) == {"Safe": True, "Wild": False, "Edit": False}


def test_a_remembered_session_that_is_not_running_is_ticked_even_beyond_the_shown_cap(tmp_path, monkeypatch):
    rows_of(monkeypatch)
    pool = [active(f"s-{i}", 1000.0 - i) for i in range(30)]
    counting_scan(monkeypatch, *pool)
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-25"], 1.0)
    away.clear(state)
    sessions = away.idle_snapshot(state)["sessions"]
    ids = [r["session_id"] for r in sessions]
    assert ids == [f"s-{i}" for i in range(away.NOT_RUNNING_SHOWN)] + ["s-25"]
    assert {r["session_id"] for r in sessions if r["preticked"]} == {"s-25"}
    body = away.snapshot(state)
    assert body["idle_remembered"] == ["s-25"]
    assert body["idle_count"] == away.NOT_RUNNING_SHOWN + 1


def test_a_remembered_session_that_is_not_running_is_only_named_once_the_stored_list_is_known(tmp_path, monkeypatch):
    rows_of(monkeypatch)
    counting_scan(monkeypatch, active("s-9", 5.0))
    state = State(tmp_path / "s.json")
    away.apply_choice(state, ["s-9"], 1.0)
    away.clear(state)
    away.forget_pool()
    assert away.snapshot(state)["idle_remembered"] == []
    away.stored_pool()
    assert away.snapshot(state)["idle_remembered"] == ["s-9"]


def test_confirming_over_the_route_remembers_the_choice_for_the_next_picker(client):
    c, state = client
    c.post("/api/remote/away", json={"session_ids": ["s-2"]})
    c.post("/api/remote/disarm")
    body = c.get("/api/remote/away").json()
    assert body["confirmed"] is False
    assert {r["name"]: r["preticked"] for r in body["sessions"]} == {"One": False, "Two": True}
    assert state.last_away()["ids"] == ["s-2"]


def test_a_mode_that_was_forgotten_carries_no_warning():
    assert away.warning("unknown") == ""
