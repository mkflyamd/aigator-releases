"""Per-hop latency tracing for MCP starts and tool calls.

Why it exists: the contained Node servers (the browser-SSO/Linear class),
Snowflake (uv/python contained) and the Google Workspace servers all cross
several hops before a tool answer lands — containable_node probe / managed
runtime copy, launcher prep (uvx/npx/npm fetch or shim reroute), process spawn +
initialize, tools/list, then the RPC round-trip. The user asked to "see where
latency is introduced" so we can target optimization, so every hop is measured
exactly where it happens.

Design constraints (matching perf.py and turn_telemetry):
  - Fail-open and zero-cost on the hot path when disabled: capture() returns
    immediately, record() is a no-op when perf is not importable.
  - Records timings + names only, never message content, tool arguments, or
    tool results. Anything that could carry content is sanitized by the caller
    (``log_sanitizer.sanitize`` / ``tool_label``) before it reaches this module.
  - Thread-safe: backend routes run in the threadpool and calls overlap.

Two surfaces, one store:
  - ``trace.span`` / ``trace.record`` write into the existing ``perf`` in-memory
    store, so the /api/perf diagnostics view shows bucket names like
    ``mcp.linear.start_spawn`` and ``mcp.google.call_total`` with count/avg/p50/p95.
  - ``trace.Calls`` / ``trace.emit`` give one call's full timeline: the caller
    marks hops and one ``[mcp-trace]`` log line carries the whole breakdown, so a
    slow call is explained from one line.

Bucket keys are dot-separated with no spaces so they group cleanly in /api/perf::

    mcp.<bucket>.<hop>            per-hop aggregate       (perf.record)
    mcp.<bucket>.total            per-call total          (perf.record)

``bucket`` is a coarse slug: ``google`` (gmail / calendar / drive all share the
workspace-mcp process), ``snowflake``, ``linear``, or a sanitized ``mcp``.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager

_log = logging.getLogger(__name__)


def safe_bucket(connection_id: str, command: str = "") -> str:
    """Map a connection to the coarse bucket whose latency the user wants to trace.

    Matches by what the server is, not by a user-typed name: the workspace-mcp
    preset serves all three Google use cases from one process; Linear is the npx
    mcp-remote browser-SSO server; Snowflake the uvx python server. Anything
    unrecognised falls back to the ``mcp`` bucket that still records, so every
    stdio start and call is traceable without abandoning the known ones."""
    lower = f"{connection_id} {command}".lower()
    for marker, bucket in (
        (("google-workspace", "workspace-mcp", "workspace_mcp"), "google"),
        (("linear",), "linear"),
        (("snowflake",), "snowflake"),
    ):
        if any(m in lower for m in marker):
            return bucket
    return "mcp"


def now_ns() -> int:
    """A high-resolution, cheap timestamp for mark deltas."""
    return time.perf_counter_ns()


# ── Timing ──────────────────────────────────────────────────────────────────

class Call:
    """One traced call's hop timeline.

    Internally every hop is an absolute perf-counter timestamp. ``mark`` stamps
    the current time; ``add`` places a caller-computed elapsed so a duration
    measured inside another module is attributed directly (never double-measured),
    converting it to an absolute against the previous hop. ``breakdown`` diffes
    consecutive timestamps, so each entry is that hop's own elapsed and the last
    equals ``total_ms``."""

    __slots__ = ("_marks", "_t0")

    def __init__(self) -> None:
        self._marks: list[tuple[str, int]] = []
        self._t0: int = time.perf_counter_ns()

    def mark(self, label: str) -> None:
        self._marks.append((label, time.perf_counter_ns()))

    def add(self, label: str, elapsed_ns: int) -> None:
        prev = self._marks[-1][1] if self._marks else self._t0
        self._marks.append((label, prev + int(elapsed_ns)))

    def breakdown(self) -> list[dict]:
        prev = self._t0
        out: list[dict] = []
        for label, t in self._marks:
            out.append({"hop": label, "ms": round((t - prev) / 1_000_000, 1)})
            prev = t
        return out

    def total_ms(self) -> float:
        if not self._marks:
            return 0.0
        return (self._marks[-1][1] - self._t0) / 1_000_000

    def __bool__(self) -> bool:
        return bool(self._marks)

    def __len__(self) -> int:
        return len(self._marks)


# ── Recording into perf.py ───────────────────────────────────────────────────

def _perf():
    try:
        import perf
        return perf
    except Exception:
        return None


def record(bucket: str, hop: str, elapsed_ms: float, **meta) -> None:
    """Record a hop's elapsed under ``mcp.<bucket>.<hop>`` in the perf store."""
    p = _perf()
    if p is not None:
        # meta values are length-capped inside perf.record; only scalars survive.
        p.record(f"mcp.{bucket}.{hop}", elapsed_ms, **meta)


@contextmanager
def span(bucket: str, hop: str, **meta):
    """Time a block into ``mcp.<bucket>.<hop>`` and expose a ()->ns reader so the
    caller can also feed the elapsed into a per-call Call timeline.

    Usage:
        with trace.span("linear", "start_spawn") as elapsed:
            process = spawn(...)
        capture.add("spawn", elapsed())
    """
    start = time.perf_counter()

    def elapsed() -> int:
        return time.perf_counter_ns() - start_ns

    start_ns = time.perf_counter_ns()
    try:
        yield elapsed
    finally:
        record(bucket, hop, (time.perf_counter() - start) * 1000.0, **meta)


# ── Log emission ────────────────────────────────────────────────────────────

def emit(bucket: str, what: str, marks: Call) -> None:
    """Emit one '[mcp-trace]' log line with the full hop breakdown.

    One line per traced call so a slow call reads as a single timeline:

        [mcp-trace] google gmail.send: total=2150.0ms hops=[setup 12.3ms, spawn 810.5ms, request 1330.2ms]

    ``what`` must already be sanitized/labelled by the caller — this module never
    receives content."""
    if not marks:
        return
    hops = marks.breakdown()
    total_ms = marks.total_ms()
    hop_text = ", ".join(f"{h['hop']} {h['ms']:g}ms" for h in hops)
    _log.info("[mcp-trace] %s %s: total=%gms hops=[%s]", bucket, what, total_ms, hop_text)
