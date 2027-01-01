"""cancel_task() must actually interrupt an already-RUNNING task, not just
a still-queued one.

Bug: the original cancel_task() only did `UPDATE tasks SET status=
'cancelled' WHERE ... AND status='pending'` — the instant a task flipped
to 'running' (worker() picked it up), Cancel silently did nothing at all,
forever, with no error shown, until the task finished or crashed on its
own. Root cause: worker() awaited _run_task(...) directly inline inside
its own single long-lived task, so there was no separate, individually-
cancellable asyncio.Task per background job to cancel in the first place.

Fix mirrors the mechanism interactive chat already uses for the same
problem (chat_task_store.cancel(): actually cancel the underlying
asyncio.Task, which raises CancelledError at its current await point).
"""
import asyncio
import json

import pytest


def _fresh_db(tmp_path):
    return tmp_path / "tasks.db"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _make_hanging_run_fn(started: "asyncio.Event", reached_unreachable: "list"):
    async def _run_fn(prompt, skills=None, model=None):
        yield f"data: {json.dumps({'text': 'partial output before the hang'})}\n\n"
        started.set()
        await asyncio.sleep(100)  # would hang "forever" without cancellation
        reached_unreachable.append(True)  # must never execute if cancel worked
        yield f"data: {json.dumps({'text': 'unreachable'})}\n\n"

    return _run_fn


@pytest.fixture
def tq(tmp_path, monkeypatch):
    import task_queue as _tq

    monkeypatch.setattr(_tq, "DB_PATH", _fresh_db(tmp_path))
    return _tq


def test_cancel_interrupts_an_already_running_task(tq):
    reached_unreachable: list = []

    async def _scenario():
        await tq.init_db()
        task_id = await tq.enqueue("do something slow")

        started = asyncio.Event()
        run_fn = _make_hanging_run_fn(started, reached_unreachable)
        worker_task = asyncio.create_task(tq.worker(run_fn))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            # The task must now be tracked as genuinely running, not just
            # queued — this is exactly the state the old cancel_task()
            # could never reach into.
            row_while_running = await tq.get_task(task_id)
            assert row_while_running["status"] == "running"
            assert task_id in tq._RUNNING_TASKS

            cancelled = await tq.cancel_task(task_id)
            assert cancelled is True

            for _ in range(100):
                row = await tq.get_task(task_id)
                if row["status"] == "cancelled":
                    return row
                await asyncio.sleep(0.02)
            pytest.fail("task never reached status='cancelled' after cancel_task()")
        finally:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

    row = _run(_scenario())
    assert row["status"] == "cancelled"
    assert row["result"] == "Cancelled by user."
    assert row["reason"] == "It was cancelled."
    assert not reached_unreachable, (
        "code after the cancellation point ran — the task was not actually "
        "interrupted, just relabeled after the fact"
    )
    assert task_id_not_leaked_in_running_tasks(tq)


def task_id_not_leaked_in_running_tasks(tq) -> bool:
    return len(tq._RUNNING_TASKS) == 0


def test_stop_worker_returns_while_a_task_is_running(tq):
    """A swallowed cancel in _run_task must not keep the worker looping, or
    app shutdown waits on it forever."""

    async def _scenario():
        await tq.init_db()
        await tq.enqueue("do something slow")

        started = asyncio.Event()
        await tq.start_worker(_make_hanging_run_fn(started, []))
        worker_task = tq._worker_task
        await asyncio.wait_for(started.wait(), timeout=3)

        return await _stop_worker_within_5s(tq, worker_task)

    assert _run(_scenario()), "stop_worker() never returned"


async def _stop_worker_within_5s(tq, worker_task) -> bool:
    """stop_worker() that fails in place of hanging when the worker ignores its cancel."""
    # Not wait_for: stop_worker() would absorb its timeout cancel and pass.
    stopping = asyncio.create_task(tq.stop_worker())
    done, _ = await asyncio.wait({stopping}, timeout=5)
    stopped = bool(done) and worker_task.done()
    if not stopped:
        worker_task.cancel()
        await asyncio.wait({stopping}, timeout=5)
    return stopped


def test_a_failing_run_makes_the_worker_back_off(tq, monkeypatch):
    """An exception out of _run_task must reach the worker's backoff, not restart the task at once."""
    real_sleep = asyncio.sleep
    runs: list = []

    async def _scenario():
        backed_off = asyncio.Event()

        async def _sleep(seconds, *args):
            if seconds == 5:
                backed_off.set()
                seconds = 100  # hold the worker in its backoff
            await real_sleep(seconds, *args)

        async def _failing_run_task(task_id, *args, **kwargs):
            runs.append(task_id)
            raise RuntimeError("database is locked")

        await tq.init_db()
        await tq.enqueue("fails")
        monkeypatch.setattr(tq, "_run_task", _failing_run_task)
        monkeypatch.setattr(asyncio, "sleep", _sleep)
        await tq.start_worker(None)
        worker_task = tq._worker_task
        done, _ = await asyncio.wait({asyncio.ensure_future(backed_off.wait())}, timeout=3)
        await _stop_worker_within_5s(tq, worker_task)
        return bool(done)

    assert _run(_scenario()), "the worker did not back off"
    assert len(runs) == 1


def test_a_cancel_during_the_completion_writes_does_not_stop_the_worker(tq, monkeypatch):
    """A cancel that lands after the run ends the task as cancelled. Reading its result would then end the worker."""

    async def _run_fn(prompt, skills=None, model=None):
        yield f"data: {json.dumps({'text': 'done'})}\n\n"
        yield "data: [DONE]\n\n"

    async def _scenario():
        await tq.init_db()
        first = await tq.enqueue("first")
        second = await tq.enqueue("second")
        notifying = asyncio.Event()

        async def _notify(task_id, *args):
            if task_id == first:
                notifying.set()
                await asyncio.sleep(100)

        monkeypatch.setattr(tq, "_notify_callback", _notify)
        await tq.start_worker(_run_fn)
        worker_task = tq._worker_task
        try:
            await asyncio.wait_for(notifying.wait(), timeout=3)
            await tq.cancel_task(first)
            for _ in range(150):
                row = await tq.get_task(second)
                if row["status"] == "done":
                    break
                await asyncio.sleep(0.02)
            return row["status"]
        finally:
            await _stop_worker_within_5s(tq, worker_task)

    assert _run(_scenario()) == "done", "the worker stopped after the cancel"


def test_stop_worker_cancels_and_finishes_the_running_task(tq):
    """Stopping the worker must not leave its task running behind it."""

    async def _scenario():
        await tq.init_db()
        task_id = await tq.enqueue("do something slow")
        started = asyncio.Event()
        await tq.start_worker(_make_hanging_run_fn(started, []))
        await asyncio.wait_for(started.wait(), timeout=3)
        running = tq._RUNNING_TASKS[task_id]
        await _stop_worker_within_5s(tq, tq._worker_task)
        finished = running.done()
        row = await tq.get_task(task_id)
        if not finished:
            running.cancel()
            await asyncio.wait({running})
        return finished, row

    finished, row = _run(_scenario())
    assert finished, "the task outlived the worker"
    assert row["status"] == "cancelled"


def test_cancel_still_works_for_a_still_pending_task(tq):
    """Preserves the original, already-correct behavior: a task that
    hasn't started running yet can still be cancelled before the worker
    ever picks it up."""

    async def _scenario():
        await tq.init_db()
        task_id = await tq.enqueue("never actually runs")
        cancelled = await tq.cancel_task(task_id)
        row = await tq.get_task(task_id)
        return cancelled, row

    cancelled, row = _run(_scenario())
    assert cancelled is True
    assert row["status"] == "cancelled"


def test_cancel_unknown_task_returns_false(tq):
    async def _scenario():
        await tq.init_db()
        return await tq.cancel_task("does-not-exist")

    assert _run(_scenario()) is False


def test_cancel_already_done_task_returns_false(tq):
    async def _run_fn(prompt, skills=None, model=None):
        yield f"data: {json.dumps({'text': 'done fast'})}\n\n"
        yield "data: [DONE]\n\n"

    async def _scenario():
        await tq.init_db()
        task_id = await tq.enqueue("finishes immediately")
        await tq._run_task(task_id, "finishes immediately", _run_fn)
        return await tq.cancel_task(task_id)

    assert _run(_scenario()) is False


def test_worker_loop_survives_a_cancel_and_processes_the_next_task(tq):
    """The whole point of wrapping _run_task in its own asyncio.Task,
    tracked separately from the worker loop's own task: cancelling one job
    must not kill background-task processing entirely — the worker must
    carry on and pick up the next pending task normally afterward."""

    async def _scenario():
        await tq.init_db()
        slow_task_id = await tq.enqueue("slow one")
        fast_task_id = await tq.enqueue("fast one")

        started = asyncio.Event()
        call_count = {"n": 0}

        async def _run_fn(prompt, skills=None, model=None):
            call_count["n"] += 1
            if call_count["n"] == 1:
                yield f"data: {json.dumps({'text': 'partial'})}\n\n"
                started.set()
                await asyncio.sleep(100)
            else:
                yield f"data: {json.dumps({'text': 'the fast one finished'})}\n\n"
                yield "data: [DONE]\n\n"

        worker_task = asyncio.create_task(tq.worker(_run_fn))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            await tq.cancel_task(slow_task_id)

            for _ in range(150):
                row = await tq.get_task(fast_task_id)
                if row["status"] == "done":
                    return row
                await asyncio.sleep(0.02)
            pytest.fail("worker never processed the second task after cancelling the first")
        finally:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

    row = _run(_scenario())
    assert row["status"] == "done"
    assert row["result"] == "the fast one finished"
