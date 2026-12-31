"""Actions a background run could not take alone are saved for the user to approve later."""

import asyncio
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi import HTTPException

import app  # noqa: F401  (builds the tool registry)
import data_sources as ds
import task_approvals as ta
from agent_loop import _make_tool_runner
from routes import tasks as task_routes

MOVE = {"source_drive_id": "teams", "source_item_id": "i", "dest_drive_id": "site", "dest_folder_id": "f"}
SEEN = {"content": "c1", "name": "Budget.xlsx", "parent": "p1"}
DETAILS = {"source_version": SEEN}


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    ds._reset()
    monkeypatch.setattr(ta, "DB_PATH", tmp_path / "approvals.db")
    monkeypatch.setattr(
        ta, "describe_call",
        lambda tool, inputs: {"mode": inputs.get("mode", "move"), "title": "Move Budget.xlsx", "file_name": "Budget.xlsx",
                              "folder_name": "Q3", "irreversible": True},
    )
    monkeypatch.setattr(ta, "current_version", lambda inputs: dict(SEEN), raising=False)
    yield
    ds._reset()
    ta.current_task_id.set(None)


def _tc(name, inputs, call_id="c1"):
    return SimpleNamespace(id=call_id, name=name, inputs=inputs)


def _unattended(calls):
    async def execute_tool(name, inputs):
        calls.append(name)
        return {"ok": True}

    run, _, _ = _make_tool_runner(execute_tool, frozenset(), {}, lambda n, r: None, "safe", context_id=None)
    return run


async def _table():
    await ta.init_table()


async def test_a_refused_move_is_saved_against_its_task_and_does_not_run():
    await _table()
    ta.current_task_id.set("task-1")
    calls = []
    res = await _unattended(calls)(_tc("file_transfer", MOVE), asyncio.Queue())
    assert res["error"] == "saved_for_approval" and calls == []
    saved = await ta.list_for_task("task-1")
    assert [(a["tool"], a["status"]) for a in saved] == [("file_transfer", "pending")]
    assert saved[0]["details"]["title"] == "Move Budget.xlsx"
    assert "inputs" not in saved[0]


async def test_a_retried_call_is_saved_once():
    await _table()
    ta.current_task_id.set("task-1")
    run = _unattended([])
    await run(_tc("file_transfer", MOVE), asyncio.Queue())
    await run(_tc("file_transfer", dict(MOVE), "c2"), asyncio.Queue())
    assert len(await ta.list_for_task("task-1")) == 1


async def test_a_run_with_no_task_keeps_the_plain_refusal():
    await _table()
    res = await _unattended([])(_tc("file_transfer", MOVE), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"


async def test_only_file_tools_can_be_saved_for_approval():
    await _table()
    ta.current_task_id.set("task-1")
    res = await _unattended([])(_tc("delete_calendar_event", {"event_id": "e1"}), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


async def test_pending_counts_cover_open_approvals_only():
    await _table()
    first = await ta.record("t1", "file_transfer", MOVE, {})
    await ta.record("t1", "file_transfer", {**MOVE, "source_item_id": "j"}, {})
    await ta.record("t2", "file_transfer", MOVE, {})
    await ta.skip(first)
    assert await ta.pending_counts() == {"t1": 1, "t2": 1}


async def test_approving_runs_the_saved_call_once(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    ran = []

    async def execute_tool(name, inputs, **kwargs):
        ran.append((name, inputs))
        return {"status": "moved", "message": "Moved.", "dest": {"name": "Budget.xlsx", "web_url": "https://x/y"}}

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    out = await task_routes.approve_saved_action(approval_id)
    assert out["status"] == "approved" and out["result"]["dest_url"] == "https://x/y"
    assert ran == [("file_transfer", MOVE)]
    with pytest.raises(HTTPException) as again:
        await task_routes.approve_saved_action(approval_id)
    assert again.value.status_code == 409 and len(ran) == 1


async def _must_not_run(*args, **kwargs):
    raise AssertionError("this action must not run")


async def test_a_failed_approval_is_not_run_again(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)

    async def execute_tool(name, inputs, **kwargs):
        return {"status": "failed", "error": "locked", "message": "The file was not transferred: locked"}

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    first = await task_routes.approve_saved_action(approval_id)
    assert first["status"] == "failed" and "locked" in first["result"]["message"]
    monkeypatch.setattr(app, "execute_tool", _must_not_run)
    with pytest.raises(HTTPException) as again:
        await task_routes.approve_saved_action(approval_id)
    assert again.value.status_code == 409


@pytest.mark.parametrize("now", [
    {**SEEN, "content": "c2"},
    {**SEEN, "name": "Budget v2.xlsx"},
    {**SEEN, "parent": "p2"},
    {"missing": True},
])
async def test_a_file_that_changed_since_it_was_saved_is_left_alone(monkeypatch, now):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    monkeypatch.setattr(ta, "current_version", lambda inputs: now)
    monkeypatch.setattr(app, "execute_tool", _must_not_run)
    out = await task_routes.approve_saved_action(approval_id)
    assert out["status"] == "failed" and "nothing was done" in out["result"]["message"]
    assert (await ta.list_for_task("t1"))[0]["status"] == "failed"


async def test_a_file_that_was_never_read_cannot_be_checked_so_it_is_left_alone(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, {})
    monkeypatch.setattr(app, "execute_tool", _must_not_run)
    out = await task_routes.approve_saved_action(approval_id)
    assert out["status"] == "failed" and "nothing was done" in out["result"]["message"]


async def test_an_approval_stays_open_when_the_file_cannot_be_checked_right_now(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    monkeypatch.setattr(ta, "current_version", lambda inputs: None)
    monkeypatch.setattr(app, "execute_tool", _must_not_run)
    with pytest.raises(HTTPException) as err:
        await task_routes.approve_saved_action(approval_id)
    assert err.value.status_code == 503
    assert (await ta.list_for_task("t1"))[0]["status"] == "pending"


async def test_skipping_closes_an_approval_without_running_it(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)

    async def execute_tool(*args, **kwargs):
        raise AssertionError("a skipped action must not run")

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    assert (await task_routes.skip_saved_action(approval_id))["status"] == "skipped"
    with pytest.raises(HTTPException):
        await task_routes.approve_saved_action(approval_id)


async def test_an_expired_approval_cannot_be_approved(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    old = (datetime.now(timezone.utc) - timedelta(seconds=ta.APPROVAL_TTL_SECONDS + 5)).isoformat()
    import aiosqlite

    async with aiosqlite.connect(ta.DB_PATH) as db:
        await db.execute("UPDATE task_approvals SET created_at=?", (old,))
        await db.commit()
    assert (await ta.list_for_task("t1"))[0]["expired"] is True
    assert await ta.pending_counts() == {}
    with pytest.raises(HTTPException):
        await task_routes.approve_saved_action(approval_id)


async def test_an_approval_left_running_by_a_crash_comes_back_as_failed():
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    assert await ta.claim(approval_id)
    await ta.init_table()
    row = (await ta.list_for_task("t1"))[0]
    assert row["status"] == "failed" and "may or may not have happened" in row["result"]["message"]
    assert await ta.claim(approval_id) is None


def test_the_result_summary_reports_failures_and_pending_copies():
    assert ta.outcome_of({"status": "failed", "error": "nope"})["outcome"] == "failed"
    pending = ta.outcome_of({"status": "pending", "message": "Still running"})
    assert pending["outcome"] == "approved" and pending["pending"] is True
