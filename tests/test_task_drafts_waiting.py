"""A draft a background run prepared is waiting on the user until it is sent, handed off,
skipped, or expires. It counts as "needs approval" the same way a saved action does."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import run_outcome
import scheduler
import task_approvals as ta
import task_drafts as td
import task_queue
from routes import tasks as task_routes
from security import get_csrf_token
from skills import _drafts

MAIL = {"to": "bob@contoso.example", "message": "hi"}


@pytest.fixture
async def queue(tmp_path, monkeypatch):
    async def nothing(*_args):
        return None

    db = tmp_path / "tasks.db"
    monkeypatch.setattr(task_queue, "DB_PATH", db)
    monkeypatch.setattr(td, "DB_PATH", db)
    monkeypatch.setattr(ta, "DB_PATH", db)
    monkeypatch.setattr(scheduler, "delete_run_nodes", nothing)
    monkeypatch.setattr(scheduler, "set_history_status", nothing)
    monkeypatch.setattr(_drafts, "_pending_drafts", {})
    await task_queue.init_db()
    return task_queue


async def _add_task(task_id, status="done", reason=None):
    async with aiosqlite.connect(task_queue.DB_PATH) as db:
        await db.execute(
            "INSERT INTO tasks (task_id, prompt, status, reason, created_at) VALUES (?, 'p', ?, ?, '2026-01-01')",
            (task_id, status, reason),
        )
        await db.commit()


async def _add_draft(task_id, draft_id):
    await td.record_draft(task_id, draft_id, "email-send", {"draft_id": draft_id}, MAIL)


async def _age(draft_id, days):
    then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    async with aiosqlite.connect(td.DB_PATH) as db:
        await db.execute("UPDATE task_drafts SET created_at=? WHERE draft_id=?", (then, draft_id))
        await db.commit()


async def _listed(task_id):
    return next(t for t in await task_routes.get_tasks_endpoint() if t["task_id"] == task_id)


def _draft_run(draft_id):
    async def run_fn(prompt, skills=None, model=None):
        yield f"data: {json.dumps({'draft': 'email-send', 'draftData': {'draft_id': draft_id}})}\n\n"
        yield f"data: {json.dumps({'token': 'Draft ready.'})}\n\n"

    return run_fn


async def test_a_waiting_draft_counts_as_needing_approval(queue):
    await _add_task("t1")
    await _add_draft("t1", "d1")
    await _add_draft("t1", "d2")
    assert (await _listed("t1"))["pending_approvals"] == 2


@pytest.mark.parametrize("status", ["sent", "handed_off", "skipped"])
async def test_a_decided_draft_no_longer_counts(queue, status):
    await _add_task("t1")
    await _add_draft("t1", "d1")
    await td.sync_status("d1", status)
    assert (await _listed("t1"))["pending_approvals"] == 0


async def test_an_expired_draft_no_longer_counts(queue):
    await _add_task("t1")
    await _add_draft("t1", "d1")
    await _age("d1", 8)
    assert (await _listed("t1"))["pending_approvals"] == 0


async def test_clearing_completed_tasks_keeps_one_with_a_waiting_draft(queue):
    await _add_task("t1")
    await _add_draft("t1", "d1")
    assert (await task_routes.clear_completed_tasks())["deleted"] == 0
    assert await task_queue.get_task("t1")


async def test_deleting_a_task_drops_its_drafts(queue):
    await _add_task("t1")
    await _add_draft("t1", "d1")
    await task_routes._discard_approvals(["t1"])
    assert await td.list_for_task("t1") == []


async def test_a_run_that_leaves_a_draft_needs_you(queue):
    await _add_task("t1", "pending")
    draft_id = _drafts.create_draft("email-send", MAIL, {})
    await task_queue._run_task("t1", "p", _draft_run(draft_id))
    task = await task_queue.get_task("t1")
    assert (task["status"], task["reason"]) == ("needs_you", run_outcome.APPROVAL_WAITING)


@pytest.mark.parametrize("status", ["sent", "handed_off", "skipped"])
async def test_the_run_is_done_once_its_draft_is_decided(queue, status):
    await _add_task("t1", "needs_you", run_outcome.APPROVAL_WAITING)
    await _add_draft("t1", "d1")
    await td.sync_status("d1", status)
    await task_queue.settle_decided_runs()
    assert (await task_queue.get_task("t1"))["status"] == "done"


async def test_the_run_keeps_waiting_while_a_draft_is_open(queue):
    await _add_task("t1", "needs_you", run_outcome.APPROVAL_WAITING)
    await _add_draft("t1", "d1")
    await task_queue.settle_decided_runs()
    assert (await task_queue.get_task("t1"))["status"] == "needs_you"


async def test_a_draft_nobody_sent_in_time_fails_the_run(queue):
    await _add_task("t1", "needs_you", run_outcome.APPROVAL_WAITING)
    await _add_draft("t1", "d1")
    await _age("d1", 8)
    await task_queue.settle_decided_runs()
    task = await task_queue.get_task("t1")
    assert (task["status"], task["reason"]) == ("failed", run_outcome.DRAFT_EXPIRED)


def _client():
    from routes.drafts import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app, headers={"X-CSRF-Token": get_csrf_token("testserver")})


def test_skipping_a_draft_means_it_can_never_be_sent(queue):
    draft_id = _drafts.create_draft("email-send", MAIL, {})
    asyncio.run(_add_draft("t1", draft_id))
    client = _client()

    assert client.post(f"/api/drafts/{draft_id}/skip").status_code == 200

    assert [d["status"] for d in asyncio.run(td.list_for_task("t1"))] == ["skipped"]
    assert client.post(f"/api/drafts/{draft_id}/approve", json={}).status_code == 404


def test_a_draft_can_be_skipped_after_a_restart(queue):
    asyncio.run(_add_draft("t1", "d1"))  # durable only: nothing in memory

    assert _client().post("/api/drafts/d1/skip").status_code == 200

    assert [d["status"] for d in asyncio.run(td.list_for_task("t1"))] == ["skipped"]


def test_a_draft_that_is_being_sent_cannot_be_skipped(queue):
    draft_id = _drafts.create_draft("email-send", MAIL, {})
    asyncio.run(_add_draft("t1", draft_id))
    assert _drafts.claim_for_sending(draft_id)

    assert _client().post(f"/api/drafts/{draft_id}/skip").status_code == 409

    assert [d["status"] for d in asyncio.run(td.list_for_task("t1"))] == ["pending"]


def test_skipping_an_unknown_draft_says_it_is_gone(queue):
    assert _client().post("/api/drafts/nope/skip").status_code == 404
