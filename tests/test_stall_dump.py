"""A stalled teardown must say which coroutine never finished."""

import asyncio
import contextlib
import io
import threading
import time
import weakref

from .stall_dump import StallWatch, dump_pending_tasks


async def _never_set(event):
    await event.wait()


async def _stuck_in_shutdown():
    await asyncio.Event().wait()


async def _stuck_in_error_handling():
    await asyncio.Event().wait()


async def _stuck_in_a_step():
    await asyncio.Event().wait()


async def _stuck_in_a_custom_await():
    await asyncio.Event().wait()


def test_the_dump_walks_through_context_manager_exits_and_async_for():
    """The app's shutdown runs in the exit of an @asynccontextmanager, so the report must see past it."""

    @contextlib.asynccontextmanager
    async def lifespan():
        try:
            yield
        except ValueError:
            await _stuck_in_error_handling()
        await _stuck_in_shutdown()

    async def steps():
        await _stuck_in_a_step()
        yield

    async def normal_exit():
        async with lifespan():
            pass

    async def error_exit():
        async with lifespan():
            raise ValueError

    async def loop_over():
        async for _ in steps():
            pass

    async def main():
        tasks = [asyncio.create_task(f()) for f in (normal_exit, error_exit, loop_over)]
        await asyncio.sleep(0)
        out = io.StringIO()
        dump_pending_tasks(out)
        for task in tasks:
            task.cancel()
        return out.getvalue()

    text = asyncio.run(main())

    for name in ("_stuck_in_shutdown", "_stuck_in_error_handling", "_stuck_in_a_step"):
        assert name in text


def test_a_dead_weak_proxy_does_not_lose_the_report():
    class Gone:
        pass

    async def main():
        task = asyncio.create_task(_never_set(asyncio.Event()), name="stuck-task")
        await asyncio.sleep(0)
        dead = weakref.proxy(Gone())  # its object is freed at once
        out = io.StringIO()
        dump_pending_tasks(out)
        del dead
        task.cancel()
        return out.getvalue()

    assert "stuck-task" in asyncio.run(main())


def test_the_dump_names_every_frame_a_pending_task_is_waiting_in():
    async def main():
        async def outer(event):
            await _never_set(event)

        task = asyncio.create_task(outer(asyncio.Event()), name="stuck-task")
        await asyncio.sleep(0)
        out = io.StringIO()
        dump_pending_tasks(out)
        task.cancel()
        return out.getvalue()

    text = asyncio.run(main())

    assert "stuck-task" in text
    assert "outer" in text and "_never_set" in text and "test_stall_dump.py" in text


def test_the_dump_walks_through_a_custom_await():
    """aiosqlite.connect and others run their coroutine behind __await__."""

    class Connection:
        def __await__(self):
            return _stuck_in_a_custom_await().__await__()

    async def main():
        async def use():
            await Connection()

        task = asyncio.create_task(use())
        await asyncio.sleep(0)
        out = io.StringIO()
        dump_pending_tasks(out)
        task.cancel()
        return out.getvalue()

    assert "_stuck_in_a_custom_await" in asyncio.run(main())


def test_the_watch_writes_only_when_the_block_outlasts_it():
    quick, slow = io.StringIO(), io.StringIO()
    loop = asyncio.new_event_loop()
    task = loop.create_task(_never_set(asyncio.Event()), name="held-task")
    loop.run_until_complete(asyncio.sleep(0))

    with StallWatch("quick-test", quick, seconds=5):
        pass
    with StallWatch("slow-test", slow, seconds=0.05):
        time.sleep(0.5)

    task.cancel()
    loop.run_until_complete(asyncio.wait({task}))
    loop.close()
    assert quick.getvalue() == ""
    assert "slow-test" in slow.getvalue() and "held-task" in slow.getvalue()


def test_a_watch_that_cannot_start_its_timer_does_not_break_the_teardown(monkeypatch):
    """A failed test can leave Thread.start patched when its teardown begins."""

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    ran = []

    with StallWatch("any-test", io.StringIO(), seconds=5):
        ran.append(True)

    assert ran
