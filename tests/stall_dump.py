"""Say what a stalled test is waiting on.

faulthandler shows thread stacks only, so an app shutdown that never finishes looks like an idle event loop. This adds
the await chain of every pending asyncio task.
"""

import asyncio
import gc
import inspect
import threading

_WRAPPERS = ("async_generator_asend", "async_generator_athrow", "coroutine_wrapper")


def _awaited(coro):
    awaited = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None) or getattr(coro, "ag_await", None)
    if awaited is None and type(coro).__name__ in _WRAPPERS:
        # A context manager exit, an `async for` step or a custom __await__. Only gc reaches what these run.
        awaited = next((o for o in gc.get_referents(coro) if inspect.isasyncgen(o) or inspect.iscoroutine(o)), None)
    return awaited


def _write_chain(coro, out):
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None) or getattr(coro, "ag_frame", None)
        if frame is None:
            out.write(f"    awaiting {coro!r}\n")
        else:
            out.write(f"    {frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}\n")
        coro = _awaited(coro)


def dump_pending_tasks(out):
    # gc rather than asyncio.all_tasks: this runs on a timer thread and does not know which loop is stuck.
    # type(o), not isinstance: isinstance raises on a dead weakref.proxy.
    for task in [o for o in gc.get_objects() if issubclass(type(o), asyncio.Task)]:
        try:
            if task.done():
                continue
            out.write(f"  task {task.get_name()} cancel requests={task.cancelling()}\n")
            _write_chain(task.get_coro(), out)
        except Exception as exc:  # noqa: BLE001 - the loop keeps running under us; keep the other tasks
            out.write(f"    could not read this task: {exc!r}\n")
    out.flush()


class StallWatch:
    """Dumps the pending tasks to `out` if the block is still running after `seconds`."""

    def __init__(self, name, out, seconds):
        self._timer = threading.Timer(seconds, self._report, args=(name, out))
        self._timer.daemon = True

    @staticmethod
    def _report(name, out):
        out.write(f"\n=== stalled: {name}; pending asyncio tasks ===\n")
        out.flush()
        dump_pending_tasks(out)

    def __enter__(self):
        try:
            self._timer.start()
        except RuntimeError:  # Thread.start still patched by a failed test: run without the watch
            pass
        return self

    def __exit__(self, *exc):
        self._timer.cancel()
        if self._timer.is_alive():
            self._timer.join()
        return False
