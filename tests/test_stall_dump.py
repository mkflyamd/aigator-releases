"""A stalled teardown must say which coroutine never finished."""

import asyncio
import io
import time

from .stall_dump import StallWatch, dump_pending_tasks


async def _never_set(event):
    await event.wait()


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


def test_the_watch_writes_only_when_the_block_outlasts_it():
    quick, slow = io.StringIO(), io.StringIO()

    with StallWatch("quick-test", quick, seconds=5):
        pass
    with StallWatch("slow-test", slow, seconds=0.05):
        time.sleep(0.5)

    assert quick.getvalue() == ""
    assert "slow-test" in slow.getvalue()
