"""Actions a background run could not take alone are saved for the user to approve later."""

import asyncio
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import aiosqlite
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
REAL_DESCRIBE = ta.describe_call


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    ds._reset()
    monkeypatch.setattr(ta, "DB_PATH", tmp_path / "approvals.db")
    monkeypatch.setattr(
        ta, "describe_call",
        lambda tool, inputs: {"mode": inputs.get("mode", "move"), "title": "Move Budget.xlsx", "file_name": "Budget.xlsx",
                              "folder_name": "Q3", "irreversible": True, "source_version": dict(SEEN)},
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

    async with aiosqlite.connect(ta.DB_PATH) as db:
        await db.execute("UPDATE task_approvals SET created_at=?", (old,))
        await db.commit()
    assert (await ta.list_for_task("t1"))[0]["expired"] is True
    assert await ta.pending_counts() == {}
    with pytest.raises(HTTPException):
        await task_routes.approve_saved_action(approval_id)


async def test_an_approval_left_running_by_a_crash_comes_back_unconfirmed():
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    assert await ta.claim(approval_id)
    await ta.init_table()
    row = (await ta.list_for_task("t1"))[0]
    assert row["status"] == "failed" and "may or may not have happened" in row["result"]["message"]
    assert row["result"]["unconfirmed"] is True
    assert await ta.claim(approval_id) is None


def test_the_result_summary_keeps_the_transfer_status():
    assert ta.outcome_of({"status": "failed", "error": "nope"})["outcome"] == "failed"
    for status in ("moved", "copied", "pending"):
        out = ta.outcome_of({"status": status, "message": "x"})
        assert (out["outcome"], out["status"], out["unconfirmed"]) == ("approved", status, False)
    # The card words a copy by why it was a copy.
    assert ta.outcome_of({"status": "copied", "reason": "locked"})["reason"] == "locked"
    assert ta.outcome_of({"status": "copied", "reason": None})["reason"] == ""
    assert ta.outcome_of({"status": "failed", "error": "x", "local_copy": "C:/d/a.txt"})["local_copy"] == "C:/d/a.txt"


@pytest.mark.parametrize("result", [
    {"status": "pending", "error": "timed out", "message": "The copy may have finished."},
    {"error": "no answer", "ambiguous": True},
])
def test_a_result_nobody_can_confirm_is_marked_as_unconfirmed(result):
    assert ta.outcome_of(result)["unconfirmed"] is True


@pytest.mark.parametrize("tool,asked", [
    ("file_transfer", {"mode": "move"}),
    ("file_transfer", {}),
    ("move_onedrive_file", {}),
    ("copy_onedrive_file", {}),
])
async def test_every_saved_file_action_is_a_copy_so_the_original_stays(tool, asked):
    await _table()
    ta.current_task_id.set("task-1")
    base = {k: v for k, v in MOVE.items() if k != "mode"}
    res = await _unattended([])(_tc(tool, {**base, **asked, "new_name": "B.xlsx"}), asyncio.Queue())
    assert res["error"] == "saved_for_approval"
    assert "copy" in res["hint"] and "original stays" in res["hint"]
    row = await ta.get((await ta.list_for_task("task-1"))[0]["approval_id"])
    assert row["tool"] == "file_transfer"
    assert json.loads(row["inputs"]) == {**base, "new_name": "B.xlsx", "mode": "copy"}


async def test_a_call_that_could_not_run_is_not_saved():
    await _table()
    ta.current_task_id.set("task-1")
    res = await _unattended([])(_tc("file_transfer", {"source_drive_id": "teams"}), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


@pytest.mark.parametrize("version", [None, {"missing": True}])
async def test_a_file_that_cannot_be_read_is_not_offered_for_approval(monkeypatch, version):
    await _table()
    ta.current_task_id.set("task-1")
    monkeypatch.setattr(ta, "describe_call", lambda tool, inputs: {"source_version": version})
    res = await _unattended([])(_tc("file_transfer", MOVE), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


async def test_a_move_to_a_folder_that_cannot_be_read_is_not_saved(monkeypatch):
    from skills.onedrive import tools

    await _table()
    ta.current_task_id.set("task-1")
    monkeypatch.setattr(ta, "describe_call", REAL_DESCRIBE)
    monkeypatch.setattr(ta, "_owner_of", lambda drive, folder: "")
    monkeypatch.setattr(
        tools, "_tool_get_onedrive_item",
        lambda drive, item: {"error": "throttled"} if item == MOVE["dest_folder_id"] else {"name": "Budget.xlsx"},
    )
    res = await _unattended([])(_tc("file_transfer", MOVE), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


@pytest.mark.parametrize("new_name", ["Budget.xlsx​", "Budget‮xslx.exe"])
async def test_a_name_the_card_cannot_show_as_it_is_is_not_saved(new_name):
    await _table()
    ta.current_task_id.set("task-1")
    res = await _unattended([])(_tc("file_transfer", {**MOVE, "new_name": new_name}), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


def test_the_card_names_the_current_file_and_the_destination_owner(monkeypatch):
    from skills.onedrive import tools

    names = {"p1": "root", "i": "Budget‮.xlsx", "f": "Q3"}
    monkeypatch.setattr(tools, "_tool_get_onedrive_item", lambda drive, item: {"name": names[item]})
    monkeypatch.setattr(tools, "_od_provider", lambda: SimpleNamespace(
        owner_label=lambda drive, folder: f"{drive}/{folder} owner"))
    monkeypatch.setattr(ta, "current_version", lambda inputs: dict(SEEN))
    out = REAL_DESCRIBE("file_transfer", {**MOVE, "new_name": "Final.xlsx", "mode": "copy"})
    assert out["title"] == "Copy Budget.xlsx"
    assert out["renamed_to"] == "Final.xlsx"
    assert out["owner"] == "site/f owner"
    assert out["source_folder_name"] == "the top folder"
    assert out["source_owner"] == "teams/p1 owner"
    assert out["source_version"] == SEEN


def test_a_move_to_the_top_of_a_drive_names_the_top_folder(monkeypatch):
    from skills.onedrive import tools

    monkeypatch.setattr(tools, "_tool_get_onedrive_item", lambda drive, item: {"name": "root"})
    monkeypatch.setattr(ta, "current_version", lambda inputs: dict(SEEN))
    monkeypatch.setattr(ta, "_owner_of", lambda drive, folder: "")
    assert REAL_DESCRIBE("file_transfer", {**MOVE, "mode": "move"})["folder_name"] == "the top folder"


def test_the_card_names_the_file_from_its_version_when_the_item_read_fails(monkeypatch):
    from skills.onedrive import tools

    monkeypatch.setattr(tools, "_tool_get_onedrive_item", lambda drive, item: {"error": "throttled"})
    monkeypatch.setattr(ta, "current_version", lambda inputs: {**SEEN, "name": "Budget.xlsx"})
    monkeypatch.setattr(ta, "_owner_of", lambda drive, folder: "")
    assert REAL_DESCRIBE("file_transfer", {**MOVE, "mode": "copy"})["title"] == "Copy Budget.xlsx"


async def test_a_run_that_breaks_while_approved_is_not_confirmed(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)

    async def execute_tool(*args, **kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    out = await task_routes.approve_saved_action(approval_id)
    assert out["status"] == "failed" and out["result"]["unconfirmed"] is True


async def test_the_answer_is_still_given_when_saving_it_fails(monkeypatch):
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)

    async def execute_tool(*args, **kwargs):
        return {"status": "moved", "message": "Moved."}

    async def finish(*args):
        raise OSError("disk full")

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    monkeypatch.setattr(ta, "finish", finish)
    out = await task_routes.approve_saved_action(approval_id)
    assert out["status"] == "approved" and out["result"]["message"] == "Moved."


async def test_two_claims_at_once_get_one_run():
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    claims = await asyncio.gather(ta.claim(approval_id), ta.claim(approval_id))
    assert sum(c is not None for c in claims) == 1


@pytest.fixture
async def queue(tmp_path, monkeypatch):
    import scheduler
    import task_queue

    async def delete_run_nodes(ids):
        return None

    monkeypatch.setattr(task_queue, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(scheduler, "delete_run_nodes", delete_run_nodes)
    await task_queue.init_db()
    await _table()
    return task_queue


async def _add_task(queue, task_id, created_at, status="done"):
    async with aiosqlite.connect(queue.DB_PATH) as db:
        await db.execute(
            "INSERT INTO tasks (task_id, prompt, status, created_at) VALUES (?, 'p', ?, ?)",
            (task_id, status, created_at),
        )
        await db.commit()


async def test_clearing_completed_tasks_keeps_those_still_waiting(queue):
    await _add_task(queue, "waiting", "2026-01-01")
    await _add_task(queue, "finished", "2026-01-02")
    await ta.record("waiting", "file_transfer", MOVE, DETAILS)
    assert (await task_routes.clear_completed_tasks())["deleted"] == 1
    assert await queue.get_task("waiting") and not await queue.get_task("finished")


async def test_clearing_deletes_nothing_when_the_waiting_approvals_cannot_be_counted(queue, monkeypatch):
    await _add_task(queue, "waiting", "2026-01-01")
    await ta.record("waiting", "file_transfer", MOVE, DETAILS)

    async def _broken(**kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ta, "pending_counts", _broken)
    with pytest.raises(HTTPException) as refused:
        await task_routes.clear_completed_tasks()
    assert refused.value.status_code == 503
    assert await queue.get_task("waiting")
    assert len(await ta.list_for_task("waiting")) == 1


async def test_deleting_a_task_cancels_its_saved_actions(queue):
    await _add_task(queue, "t1", "2026-01-01")
    await ta.record("t1", "file_transfer", MOVE, DETAILS)
    await task_routes.delete_task("t1")
    assert await ta.list_for_task("t1") == []


async def test_a_running_action_is_not_reported_as_waiting_but_keeps_its_task(queue):
    await _add_task(queue, "busy", "2026-01-01")
    approval_id = await ta.record("busy", "file_transfer", MOVE, DETAILS)
    assert await ta.claim(approval_id)
    assert await ta.pending_counts() == {}
    assert (await task_routes.get_tasks_endpoint())[0]["pending_approvals"] == 0
    assert (await task_routes.clear_completed_tasks())["deleted"] == 0
    assert await queue.get_task("busy")


async def test_the_task_list_keeps_an_old_task_that_is_still_waiting(queue):
    await _add_task(queue, "old", "2026-01-01")
    for n in range(50):
        await _add_task(queue, f"t{n}", f"2026-02-01T00:00:{n:02d}")
    await ta.record("old", "file_transfer", MOVE, DETAILS)
    listed = {t["task_id"]: t for t in await task_routes.get_tasks_endpoint()}
    assert listed["old"]["pending_approvals"] == 1
    assert (await task_routes.get_task_status("old"))["approvals"][0]["status"] == "pending"


async def test_a_background_run_saves_its_refused_call_against_its_own_task(queue):
    await _add_task(queue, "bg", "2026-01-01", "pending")

    async def run_fn(prompt, skills=None, model=None):
        await _unattended([])(_tc("file_transfer", MOVE), asyncio.Queue())
        yield "data: [DONE]"

    await queue._run_task("bg", "p", run_fn)
    assert [a["status"] for a in await ta.list_for_task("bg")] == ["pending"]


async def test_a_closed_approval_cannot_be_skipped():
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, DETAILS)
    assert await ta.claim(approval_id)
    await ta.finish(approval_id, "approved", {"message": "Moved."})
    with pytest.raises(HTTPException) as refused:
        await task_routes.skip_saved_action(approval_id)
    assert refused.value.status_code == 409
    assert (await ta.get(approval_id))["status"] == "approved"


async def test_an_action_that_cannot_be_saved_is_refused(monkeypatch):
    await _table()
    ta.current_task_id.set("task-1")

    async def record(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ta, "record", record)
    calls = []
    res = await _unattended(calls)(_tc("file_transfer", MOVE), asyncio.Queue())
    assert res["error"] == "irreversible_not_allowed_unattended" and calls == []
    assert await ta.list_for_task("task-1") == []


async def test_a_rerun_refreshes_only_what_is_still_waiting():
    await _table()
    approval_id = await ta.record("t1", "file_transfer", MOVE, {"title": "old"})
    assert await ta.record("t1", "file_transfer", MOVE, {"title": "new"}) == approval_id
    assert (await ta.list_for_task("t1"))[0]["details"] == {"title": "new"}
    await ta.skip(approval_id)
    assert await ta.record("t1", "file_transfer", MOVE, {"title": "later"}) == approval_id
    row = (await ta.list_for_task("t1"))[0]
    assert (row["status"], row["details"]) == ("skipped", {"title": "new"})
