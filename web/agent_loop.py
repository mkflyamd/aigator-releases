"""Agentic loop -- single-agent (original) and three-agent (primary) orchestration."""
import asyncio
import contextlib
import contextvars
import json
import logging
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, AsyncIterator, Callable

if TYPE_CHECKING:
    from llm.subscriptions.turn_tools import TurnTools

import run_outcome
import save_check
from tool_pipeline import (
    ToolCompatibilityError,
    ToolDefinitionError,
    classify_tool_failure,
    prepare_tool_definitions,
    sanitize_tool_failure,
    select_tools_with_budget,
)
from tool_repair import (
    LEAKED_CALL_NOTE,
    drop_thinking_blocks,
    history_rejected_stalled_chunk,
    is_history_rejection,
    leaked_call_stalled_chunk,
    leaked_tool_call,
    rejection_summaries,
    rejection_summary_text,
    stalled_chunk,
)
from tool_result_truncation import OVERFLOW_MARKER, OVERFLOW_READ_TOOLS

MAX_ITERATIONS = 250
_COMPACT_THRESHOLD = 0.85      # compact when input_tokens exceed 85% of context window (post-call)
_PROACTIVE_COMPACT_THRESHOLD = 0.70  # compact proactively when estimated tokens exceed 70% (pre-call)
_CHARS_PER_TOKEN = 4               # conservative estimate: 4 chars ≈ 1 token
_log = logging.getLogger(__name__)


def _model_context_window(model: str) -> int:
    """Look up the active model's context limit without coupling it to a provider."""
    try:
        from llm.registry import context_window

        return context_window(model) or 200_000
    except Exception:
        return 200_000


# Images and documents are billed by the provider at a flat-ish rate, not by the
# length of their base64 payload, so the size estimate must not count the payload.
_MEDIA_BLOCK_TYPES = {"image", "document"}
_MEDIA_BLOCK_TOKENS = 1600


def _has_media(content) -> bool:
    if isinstance(content, dict):
        return content.get("type") in _MEDIA_BLOCK_TYPES or _has_media(content.get("content"))
    if isinstance(content, list):
        return any(_has_media(b) for b in content)
    return False


def _content_chars(content) -> int:
    if not _has_media(content):
        return len(str(content))
    if isinstance(content, dict):
        if content.get("type") in _MEDIA_BLOCK_TYPES:
            return _MEDIA_BLOCK_TOKENS * _CHARS_PER_TOKEN
        rest = {k: v for k, v in content.items() if k != "content"}
        return len(str(rest)) + _content_chars(content["content"])
    return sum(_content_chars(b) for b in content)


def _estimate_tokens(msgs: list[dict]) -> int:
    return sum(_content_chars(m.get("content", "")) for m in msgs) // _CHARS_PER_TOKEN


async def _compact_in_place(msgs: list[dict], turn_user_msg, context_id: str, provider, model: str):
    """Compact stored history and rewrite `msgs` in place, keeping this turn intact.

    In place, so the caller's list — which the chat route persists at end of turn —
    keeps receiving the rest of the turn. Returns the compaction meta, or None when
    there was nothing to compact (then `msgs` is left exactly as it was).
    """
    import shared as _shared
    from conversation_store import index_of_message

    start = index_of_message(msgs, turn_user_msg, max(len(msgs) - 1, 0))
    window, meta = await _shared.conversation_store.compact(
        context_id, provider, model, current_turn=msgs[start:]
    )
    if meta:
        msgs[:] = window
    return meta


# ── Failover consent gate ────────────────────────────────────────────────────
# When the primary LLM stream stalls, we suspend the agent loop and ask the
# user via SSE whether to retry on the fallback model. The user's response
# arrives via a REST endpoint that sets the asyncio.Event, unblocking the loop.
# Pattern matches browser_agent's _pending_confirms / resolve_browser_confirm.
_pending_failover_consents: dict[str, tuple[asyncio.Event, list[bool]]] = {}


_failover_scopes: dict[str, str] = {}
_failover_countdowns: set[str] = set()


def resolve_failover_consent(consent_id: str, allowed: bool, scope: str | None = None,
                             *, countdown: bool = False) -> bool:
    """Called by REST endpoint to resolve a pending failover consent gate.

    `scope` is what the user chose on the card ("always", "tab", "once").
    Returns False when no such gate is pending (answered already or expired).
    """
    if consent_id not in _pending_failover_consents:
        return False
    event, result = _pending_failover_consents[consent_id]
    if allowed and scope:
        _failover_scopes[consent_id] = scope
    if allowed and countdown:
        _failover_countdowns.add(consent_id)
    result.append(allowed)
    event.set()
    return True


def _open_failover_consent(context_id: str | None, fallback_model: str) -> tuple[str, dict]:
    """Register a pending consent; returns its id and the SSE payload for the card."""
    import permissions
    from permissions import auto_approve
    consent_id = str(uuid.uuid4())
    _pending_failover_consents[consent_id] = (asyncio.Event(), [])
    payload = {"consent_id": consent_id, "fallback_model": fallback_model}
    card = permissions.card_options("failover") if context_id else None
    if card:
        payload["category"] = "failover"
        payload["card"] = card
    payload.update(auto_approve.card_fields(
        context_id, "failover", "Model switch", auto_approve.countdown(context_id, "failover"),
        auto_approve.still_asking(context_id, "failover")))
    return consent_id, payload


async def _await_failover_consent(consent_id: str, context_id: str | None) -> bool:
    """Wait for the user's answer. True only when they switched; records the scope they chose."""
    import permissions
    event, result = _pending_failover_consents[consent_id]
    try:
        try:
            await asyncio.wait_for(event.wait(), timeout=120.0)
        except asyncio.TimeoutError:
            return False
        if not (result and result[0]):
            return False
        if context_id:
            by_countdown = consent_id in _failover_countdowns
            granted = permissions.apply_scope(context_id, "failover", "", _failover_scopes.get(consent_id), "once",
                                              by_countdown=by_countdown)
            _log.info("model switch approval scope=%s countdown=%s", granted, by_countdown)
        return True
    finally:
        _pending_failover_consents.pop(consent_id, None)
        _failover_scopes.pop(consent_id, None)
        _failover_countdowns.discard(consent_id)


def _failover_allowed(context_id: str | None) -> bool:
    """True when a saved "Always allow" rule or this tab's grant already covers switching to the fallback."""
    import permissions
    return permissions.decision(context_id, "failover") == "allow"


# Substrings in provider error messages that indicate context-window overflow.
# When we see one of these, we prune the largest tool result from msgs and retry.
_OVERFLOW_MARKERS = (
    "prompt is too long",
    "context_length_exceeded",
    "maximum context length",
    "too many tokens",
    "exceeds the maximum",
    "exceeds the available context size",
    "exceed_context_size_error",
    "n_ctx",
)

# Max consecutive overflow prune-and-retry attempts per turn. Each iteration
# evicts the next-largest tool result, so multiple large results (transcript +
# OneDrive + Confluence all in one turn) are handled progressively.
_MAX_OVERFLOW_RETRIES = 5

# ── Automatic retry for transient LLM errors ─────────────────────────────────
# Mirrors OpenCode's retry policy: up to 5 retries with exponential backoff
# (2s base, ×2, ±25% jitter, 30s cap). Retries on connection errors, timeouts,
# 5xx, and rate limits — NOT on context overflow or auth errors.
# https://github.com/anomalyco/opencode dev/packages/opencode/src/session/retry.ts
_RETRY_MAX_ATTEMPTS = int(os.environ.get("LLM_RETRY_MAX_ATTEMPTS", "5"))
_RETRY_INITIAL_DELAY = 2.0   # seconds
_RETRY_BACKOFF_FACTOR = 2.0
_RETRY_JITTER = 0.25
_RETRY_MAX_DELAY = 30.0      # cap without retry-after header

# Error message patterns that are retryable (from OpenCode's RETRYABLE_MESSAGE_PATTERNS)
_RETRYABLE_PATTERNS = (
    "429", "500", "502", "503", "504", "524",
    "rate limit", "rate_limit", "too many requests",
    "overloaded", "service unavailable", "internal error", "server error",
    "connection error", "connection refused", "connection lost",
    "socket connection was closed", "socket hang up",
    "connection reset", "reset before headers",
    "getaddrinfo", "enotfound", "eai_again", "econnrefused", "econnreset", "etimedout",
    "timeout", "timed out",
    "try your request again", "resource exhausted",
    "fetch failed", "failed to fetch", "network error",
    "upstream connect",
)


def _is_retryable_error(exc: Exception) -> bool:
    """Check if an exception is a transient error worth retrying.

    Matches on:
    - TimeoutError (our Brief 1 stall detector)
    - openai.APIConnectionError (DNS failures, socket closures)
    - openai.APITimeoutError (request timeouts)
    - openai.InternalServerError (5xx)
    - openai.RateLimitError (429)
    - httpx transport errors (ConnectError, ReadError, RemoteProtocolError)
    - Any exception whose message matches a retryable pattern
    """
    # Our own timeout
    if isinstance(exc, TimeoutError):
        return True
    # OpenAI SDK errors
    try:
        from openai import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError
        if isinstance(exc, (APIConnectionError, APITimeoutError, InternalServerError, RateLimitError)):
            return True
    except ImportError:
        pass
    # httpx transport errors
    try:
        import httpx
        if isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError,
                            httpx.NetworkError, httpx.ProtocolError)):
            return True
    except ImportError:
        pass
    # Pattern match on message
    msg = str(exc).lower()
    return any(p in msg for p in _RETRYABLE_PATTERNS)


def _retry_delay(attempt: int, exc: Exception | None = None) -> float:
    """Exponential backoff with jitter, capped at _RETRY_MAX_DELAY.

    attempt is 1-based (1st retry → 2s, 2nd → 4s, 3rd → 8s, ...).
    Respects retry-after / retry-after-ms headers when present on the exception
    (mirrors opencode retry.ts delay() header-aware logic).
    """
    import random
    if exc is not None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", response)
        if headers is None:
            headers = getattr(exc, "headers", None)
        if hasattr(headers, "get"):
            retry_ms = headers.get("retry-after-ms") or headers.get("Retry-After-Ms")
            if retry_ms is not None:
                try:
                    return min(float(retry_ms) / 1000.0, 300.0)
                except (ValueError, TypeError):
                    pass
            retry_after = headers.get("retry-after") or headers.get("Retry-After")
            if retry_after is not None:
                try:
                    return min(float(retry_after), 300.0)
                except (ValueError, TypeError):
                    pass
    base = _RETRY_INITIAL_DELAY * (_RETRY_BACKOFF_FACTOR ** (attempt - 1))
    jitter = base * _RETRY_JITTER * random.random()
    return min(base + jitter, _RETRY_MAX_DELAY)


def _generic_tool_summary(tool_name: str, result: object) -> str:
    """Fallback one-line summary when _tool_toast returns None."""
    rejected = rejection_summary_text(result)
    if rejected:
        return rejected
    if isinstance(result, dict):
        if result.get("error"):
            return f"Error: {str(result['error'])[:80]}"
        for key in ("stdout", "output", "result", "message"):
            if key in result and result[key]:
                return str(result[key])[:80]
    return "Completed"


# SSE chunk helpers for tool-call lifecycle events ( Brief 2).
def _sse_tool_call_start(event: dict) -> str:
    return f"data: {json.dumps({'tool_call_start': {'tool_name': event['tool_name'], 'call_id': event['call_id']}})}\n\n"

def _sse_tool_call_progress(event: dict) -> str:
    return f"data: {json.dumps({'tool_call_progress': {'call_id': event['call_id'], 'bytes_received': event['bytes_received']}})}\n\n"

def _sse_tool_call_complete(event: dict) -> str:
    return f"data: {json.dumps({'tool_call_complete': {'call_id': event['call_id'], 'argument_preview': event['argument_preview']}})}\n\n"

def _sse_tool_result(call_id: str, status: str, summary: str) -> str:
    return f"data: {json.dumps({'tool_result': {'call_id': call_id, 'status': status, 'summary': summary}})}\n\n"


_HEARTBEAT_STATUS = re.compile(r"^Still working\.\.\. \(\d+s\)$")


def _sse_status(status: str, started_at: float | None = None) -> str:
    explicit = started_at is not None
    started_at = time.time() if started_at is None else started_at
    payload = {"status": status, "started_at": started_at}
    # A "Still working..." heartbeat reports liveness, not a new phase. If it carried a fresh
    # started_at the page would reset its clock on every beat and the running step would never reach
    # "Taking longer than usual". Marking it a heartbeat lets the page keep the phase's real start.
    if not explicit and _HEARTBEAT_STATUS.match(status):
        payload["heartbeat"] = True
    return f"data: {json.dumps(payload)}\n\n"


def _input_rejection(tool_name: str, inputs: dict) -> bool:
    """True when execute_tool would reject this call before running it (truncated/missing required
    args or a schema violation). The caller uses this to decide whether to announce a running step:
    a rejected call never runs, so it must not show a "Running ..." indicator (#25). Both halves are
    the same checks execute_tool makes, taken from tool_validation so they cannot drift."""
    from tool_validation import missing_required_args, validate_tool_inputs

    if missing_required_args(tool_name, inputs):
        return True
    return validate_tool_inputs(tool_name, dict(inputs or {})) is not None


_TOOL_CALL_FORWARD_TYPES = ("tool_call_start", "tool_call_progress", "tool_call_complete")


def _forward_tool_call_event(event: dict) -> str:
    """Convert a provider tool-call lifecycle event to an SSE chunk."""
    etype = event["type"]
    if etype == "tool_call_start":
        return _sse_tool_call_start(event)
    elif etype == "tool_call_progress":
        return _sse_tool_call_progress(event)
    elif etype == "tool_call_complete":
        return _sse_tool_call_complete(event)
    return ""

# ── Error taxonomy ────────────────────────────────────────────────────────────
# Non-retryable: model generated a bad tool call (bad params, truncated JSON).
# Retrying the same call against the same bad output never helps — feed an
# error message back to the model once so it can self-correct, then move on.
_NON_RETRYABLE_TOOL_ERRORS = (
    "missing_required_params",
    "invalid_tool_input",
    "missing required",
    "required field",
    "field required",           # pydantic v2 field-level error
    "none is not allowed",      # pydantic v2 null-in-non-optional
    "value is not a valid",     # pydantic v1 validation error
    "invalid param",
    "invalid argument",
    "unexpected keyword",
    "type error",               # python TypeError from tool dispatch
    "json decode",
    "json parse",
    "unterminated string",
    "extra inputs",
    "validation error",
)

# Max consecutive non-retryable failures for a single tool before aborting the
# turn. Keeps on-prem models that can't form valid tool calls from looping forever.
_MAX_BAD_TOOL_RETRIES = 2


def _is_overflow_error(exc: Exception) -> bool:
    s = str(exc).lower()
    if any(m in s for m in _OVERFLOW_MARKERS):
        return True
    # Gateway-agnostic: any error reporting input_tokens > context_limit as bare
    # numbers (e.g. "input (716626 tokens) is longer than context length (262144)").
    # Matches regardless of provider wording — Azure, AWS, vLLM, custom gateways,
    # and small local models (LM Studio n_ctx as low as 4096).
    numbers = [int(n) for n in re.findall(r'\b(\d{4,})\b', s)]
    return len(numbers) >= 2 and numbers[0] > numbers[1]


def _is_non_retryable_tool_error(result: dict) -> bool:
    """True if a tool result represents a permanent (non-retryable) failure."""
    err = result.get("error", "") if isinstance(result, dict) else ""
    if not err:
        return False
    err_lower = str(err).lower()
    return any(marker in err_lower for marker in _NON_RETRYABLE_TOOL_ERRORS)


def _failed_tool_results(results: list) -> list[str]:
    """Return short error strings for any failed tool results in `results`.

    A failure is a dict carrying an "error" key (the convention across tools —
    code_runner timeouts, run_shell non-zero exits, generic exceptions). Used to
    detect when a turn ends right after a tool failed, so the UI can offer a
    "Continue?" affordance instead of a silent dead stop (#4)."""
    errs = []
    for r in results:
        if isinstance(r, dict):
            e = r.get("error")
            if e:
                errs.append(str(e))
    return errs


def _any_tool_succeeded(results: list) -> bool:
    """True if at least one result in the round completed without an error.

    Used to suppress the "stopped after a step failed" banner when the model
    recovered within the same round — e.g. one Jira instance 404s but a parallel
    call to another instance succeeds and the model produces a complete answer.
    """
    for r in results:
        if isinstance(r, dict):
            if not r.get("error"):
                return True
        elif r is not None:
            # Non-dict truthy result (rare) counts as a success.
            return True
    return False


_saved_rule_hits: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("saved_rule_hits", default=None)


def _summarize_tool_calls(tool_calls: list, results: list | None = None) -> list[dict]:
    """Build a JSON-serializable summary of tool calls for telemetry.

    Returns [{name, success, error?}, ...] — one entry per tool call. `results`
    is the parallel list of results from _run_all_into_queue; if provided, each
    entry is enriched with success/error. If results is None (the turn ended
    before tools ran), only the names are returned.
    """
    out = []
    for i, tc in enumerate(tool_calls):
        entry: dict = {"name": tc.name if hasattr(tc, "name") else str(tc)}
        if results and i < len(results):
            r = results[i]
            if isinstance(r, dict) and r.get("error"):
                entry["success"] = False
                entry["error"] = str(r["error"])[:300]
            else:
                entry["success"] = True
            # Code-runner sandbox: one metadata-only record per run (no paths, hosts, code or output).
            if isinstance(r, dict) and isinstance(r.get("_sandbox_telemetry"), dict):
                entry["sandbox"] = r["_sandbox_telemetry"]
            # A saved "Always allow" rule skipped a card: category ids only, never the subject or content.
            if isinstance(r, dict) and isinstance(r.get("_permission_telemetry"), dict):
                entry["permission"] = r["_permission_telemetry"]
        else:
            entry["success"] = None
        out.append(entry)
    return out


# Turn-end outcomes that surface an error to the user; the message queue pauses behind them.
_ERROR_OUTCOMES = frozenset({
    "llm_error", "stalled", "max_iterations", "tool_configuration_error",
    "empty_tool_use", "circuit_breaker", "planner_error", "budget_exceeded",
})


def _flag_turn_error(task_id: str | None) -> None:
    """Mark the turn as ended in an error the user sees, so the message queue pauses behind it."""
    if not task_id:
        return
    try:
        import shared as _shared
        _shared.chat_task_store.mark_error(task_id)
    except Exception:
        pass


async def _log_turn_end_safe(
    turn_id: str, context_id: str | None, task_id: str | None,
    turn_index: int, agent: str, model: str, provider: str,
    outcome: str, stop_reason: str | None,
    tool_calls: list[dict], tool_error: str | None, llm_error: str | None,
    input_tokens: int, output_tokens: int,
    overflow_prunes: int, retry_count: int, failover_used: bool,
    bad_tool_streak: int, duration_ms: int,
    history_turns: int = 0, active_skills: list[str] | None = None,
) -> None:
    """Best-effort turn-end logging. Never raises — telemetry failures must
    not break a chat turn."""
    if not task_id or not context_id:
        return
    if outcome in _ERROR_OUTCOMES:
        _flag_turn_error(task_id)
    try:
        import turn_telemetry
        await turn_telemetry.log_turn_end(
            turn_id=turn_id, context_id=context_id, task_id=task_id,
            turn_index=turn_index, agent=agent, model=model, provider=provider,
            outcome=outcome, stop_reason=stop_reason,
            tool_calls=tool_calls, tool_error=tool_error, llm_error=llm_error,
            input_tokens=input_tokens, output_tokens=output_tokens,
            overflow_prunes=overflow_prunes, retry_count=retry_count,
            failover_used=failover_used, bad_tool_streak=bad_tool_streak,
            duration_ms=duration_ms, history_turns=history_turns,
            active_skills=active_skills or [],
        )
    except Exception:
        pass


def _prune_largest_tool_result(msgs: list[dict]) -> int:
    """Find the largest tool_result block in msgs and replace its content with a
    stub. Returns the number of bytes reclaimed, or 0 if nothing to prune.

    Operates on Anthropic-format messages (content is a list of blocks). For
    OpenAI-format (role='tool' with string content) it replaces the whole content.
    """
    largest_idx = -1
    largest_block_idx = -1
    largest_size = 0
    largest_kind = None  # "anthropic" or "openai"

    for i, m in enumerate(msgs):
        if m.get("role") == "tool" and isinstance(m.get("content"), str):
            sz = len(m["content"])
            if sz > largest_size:
                largest_size = sz
                largest_idx = i
                largest_kind = "openai"
        elif m.get("role") == "user" and isinstance(m.get("content"), list):
            for j, block in enumerate(m["content"]):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                # Anthropic tool_result.content can be a string or list of blocks
                content = block.get("content", "")
                if isinstance(content, str):
                    sz = len(content)
                elif isinstance(content, list):
                    sz = sum(len(b.get("text", "")) for b in content if isinstance(b, dict))
                else:
                    sz = 0
                if sz > largest_size:
                    largest_size = sz
                    largest_idx = i
                    largest_block_idx = j
                    largest_kind = "anthropic"

    if largest_idx < 0 or largest_size < 1000:
        return 0  # nothing worth pruning

    stub = (
        f"[Tool result evicted to recover from context overflow "
        f"(was {largest_size} chars). Re-call this tool with a narrower query "
        f"if you still need the data — add filters or lower limit/maxResults.]"
    )
    if largest_kind == "openai":
        msgs[largest_idx]["content"] = stub
    else:
        msgs[largest_idx]["content"][largest_block_idx]["content"] = stub
    _log.warning("[overflow] pruned %d-char tool result at msg[%d]", largest_size, largest_idx)
    return largest_size


_CONFIRM_TIMEOUT_S = 300.0

_awaiting_human: dict[str, int] = {}


def is_awaiting_human(context_id: str | None) -> bool:
    """True while a turn in this context is blocked on the user's allow/deny answer.
    The stream's idle watchdog must not read that wait as the model going silent."""
    return _awaiting_human.get(context_id, 0) > 0


@contextlib.contextmanager
def awaiting_human(context_id: str | None):
    if context_id is None:
        yield
        return
    _awaiting_human[context_id] = _awaiting_human.get(context_id, 0) + 1
    try:
        yield
    finally:
        left = _awaiting_human.get(context_id, 1) - 1
        if left > 0:
            _awaiting_human[context_id] = left
        else:
            _awaiting_human.pop(context_id, None)


# A tool that is still running produces no SSE chunk, so the chat stream's idle
# watchdog must not read that silence as "the model went silent". This marker lets
# the watchdog pause the clock while a tool is in flight — and, crucially, lets the
# stream loop tell a stuck TOOL (surface "waiting on <tool>") apart from a silent
# MODEL (surface "went silent"). Keyed by context_id; a tool is bounded by its own
# timeout (e.g. browser_timeout), so this suspends the watchdog only for a bounded time.
_tool_in_flight: dict[str, int] = {}
_tool_in_flight_name: dict[str, str] = {}
_tool_in_flight_max: dict[str, float] = {}
_tool_in_flight_wake: dict[str, "Callable[[], None]"] = {}

# Grace on top of a tool's own timeout before the chat watchdog calls it stuck.
# run_browser_task already bounds a browser task at browser_timeout (default
# 300s) and returns an error dict at that point; this margin only covers the
# wrapper's own teardown so the watchdog fires just after, not during, the tool.
_BROWSER_INFLIGHT_MARGIN_S = 15.0


def is_tool_in_flight(context_id: str | None) -> bool:
    return _tool_in_flight.get(context_id, 0) > 0


def tool_in_flight_name(context_id: str | None) -> str:
    return _tool_in_flight_name.get(context_id, "")


def tool_in_flight_max_seconds(context_id: str | None) -> float | None:
    """The in-flight tool's own timeout, if it declared one (e.g. browser_timeout)."""
    return _tool_in_flight_max.get(context_id)


def register_tool_in_flight_wake(context_id: str | None, wake: "Callable[[], None]") -> None:
    """Let the stream's idle watchdog re-evaluate the instant a tool starts or ends."""
    if context_id is None:
        return
    _tool_in_flight_wake[context_id] = wake


def _notify_tool_in_flight(context_id: str | None) -> None:
    wake = _tool_in_flight_wake.get(context_id)
    if wake is not None:
        try:
            wake()
        except Exception:
            pass


@contextlib.contextmanager
def tool_in_flight(context_id: str | None, tool_name: str = "", max_seconds: float | None = None):
    if context_id is None:
        yield
        return
    _tool_in_flight[context_id] = _tool_in_flight.get(context_id, 0) + 1
    if tool_name:
        _tool_in_flight_name[context_id] = tool_name
    if max_seconds is not None:
        _tool_in_flight_max[context_id] = float(max_seconds)
    _notify_tool_in_flight(context_id)
    try:
        yield
    finally:
        left = _tool_in_flight.get(context_id, 1) - 1
        if left > 0:
            _tool_in_flight[context_id] = left
            _notify_tool_in_flight(context_id)
        else:
            # Wake BEFORE removing the registered callback, or the watchdog never
            # learns the tool finished (it would sit out its bounded poll).
            _notify_tool_in_flight(context_id)
            _tool_in_flight.pop(context_id, None)
            _tool_in_flight_name.pop(context_id, None)
            _tool_in_flight_max.pop(context_id, None)
            _tool_in_flight_wake.pop(context_id, None)


def _clean_card_text(value, limit: int) -> str:
    """Model-controlled text for an approval card: control, bidi and zero-width characters and "|" removed, then cut."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff|]+", " ", str(value)).strip()
    return text[:limit] + "..." if len(text) > limit else text


def _message_text(msg) -> str:
    content = (msg or {}).get("content")
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content if isinstance(content, str) else ""


_NO_FLAT_SCHEDULE = ("If what the user asked cannot be expressed as `step`, `if` and `parallel` items, tell them "
                     "chat cannot build it yet and the workflow builder can. Never schedule a flattened version.")

_ASK_USER_MAX_OPTIONS = 4

_RUNNER_CARD_NAMES = {"code_runner": "the Python code runner", "shell_runner": "the shell runner"}


def _result_was_spilled_to_file(result) -> bool:
    text = result if isinstance(result, str) else json.dumps(result, default=str) if isinstance(result, dict) else ""
    return OVERFLOW_MARKER in text


def _grant_tools(available_tools: list, required_tool_names: set, names) -> None:
    import shared as _shared
    have = _offered_tool_names(available_tools)
    for tool in _shared.TOOLS:
        if tool.get("name") in names and tool["name"] not in have:
            available_tools.append(tool)
    required_tool_names.update(names)


def _not_offered_hint(tool_name: str, offered) -> str:
    """Hint for a call to a tool this turn does not offer; names the skill to request when one owns it."""
    hint = "This tool is not available in this conversation. Use only the tools you were given."
    if "request_skill" not in offered:
        return hint
    import shared as _shared
    owners = sorted(
        sid for sid, tools in _shared.SKILL_TOOLS_MAP.items()
        if not sid.startswith("_") and tool_name in tools
    )
    if not owners:
        return hint
    return f"{hint} If you need it, call request_skill with skill: {', '.join(owners[:3])}."


def _offered_tool_names(tools) -> frozenset[str]:
    names = set()
    for d in tools or ():
        if not isinstance(d, dict):
            continue
        name = d.get("name") or (d.get("function") or {}).get("name")
        if name:
            names.add(name)
    return frozenset(names)


def _file_chip_entries(result) -> list:
    """Downloadable files in a tool result, the only entries the chat shows as file cards.

    Other tools also use a `files` key for plain listings (a skill's file paths, a PR's changed
    files); those are for the model and must not render as blank cards.
    """
    if not isinstance(result, dict) or not isinstance(result.get("files"), list):
        return []
    return [f for f in result["files"] if isinstance(f, dict) and f.get("name") and f.get("download_url")]


_LOOP_ONLY_TOOLS = frozenset({"ask_user", "request_skill"})


def subscription_turn_tools(run_tool_block) -> "TurnTools":
    """Runs a Gator tool through the loop's approval gate while a subscription provider's own stream is open."""
    from llm.base import ToolCall
    from llm.subscriptions import turn_tools

    events: asyncio.Queue = asyncio.Queue()

    async def run(name: str, inputs: dict) -> dict:
        if name in _LOOP_ONLY_TOOLS:
            return {"error": "tool_unavailable", "tool": name}
        return await run_tool_block(ToolCall(id=str(uuid.uuid4()), name=name, inputs=inputs), events)

    return turn_tools.TurnTools(run=run, events=events)


async def _stream_with_turn_tools(stream, run_tool_block):
    """Sets the turn's tool runner around each step, so a provider can call tools from inside its own stream."""
    from llm.subscriptions import turn_tools

    turn = subscription_turn_tools(run_tool_block)
    while True:
        token = turn_tools.current.set(turn)
        try:
            event = await anext(stream)
        except StopAsyncIteration:
            return
        finally:
            turn_tools.current.reset(token)
        yield event


_CARD_DATA_KINDS = (
    "jira_target_selection", "availability_grid", "sandbox_approval", "github_sso", "ask_user", "schedule_saved",
)

# Off while the chat card and the workflow builder draw schedules differently; the card links to the builder.
SCHEDULE_CARD_DIAGRAM = False


def _schedule_when(inputs: dict) -> str:
    """The time of a requested schedule in plain words. The values are model text, so the result is cleaned."""
    import schedule_edit

    trigger = str(inputs.get("trigger_type") or "")
    if trigger not in ("cron", "interval", "date"):
        return _clean_card_text(trigger, 20) or "(not given)"
    hour, minute = inputs.get("cron_hour"), inputs.get("cron_minute")
    args = {
        "day_of_week": inputs.get("cron_day_of_week"),
        "hour": "*" if hour is None else hour,
        "minute": 0 if minute is None else minute,
        "timezone": inputs.get("cron_timezone"),
        "minutes": inputs.get("interval_minutes", "?"),
        "run_date": inputs.get("run_date") or "(not given)",
    }
    return _clean_card_text(schedule_edit.when_text(trigger, args), 90)


def _tool_event_sse(evt: dict) -> str | None:
    kind = evt["kind"]
    if kind == "status":
        return _sse_status(evt["status"], evt.get("started_at"))
    if kind == "tool_result":
        return _sse_tool_result(evt["call_id"], evt["status"], evt["summary"])
    if kind == "pane":
        return f"data: {json.dumps({'pane': evt['pane'], 'paneData': evt.get('data', {})})}\n\n"
    if kind == "draft":
        return f"data: {json.dumps({'draft': evt['draft'], 'draftData': evt.get('data', {})})}\n\n"
    if kind in _CARD_DATA_KINDS:
        return f"data: {json.dumps({kind: evt.get('data', {})})}\n\n"
    if kind == "toast":
        return f"data: {json.dumps({'toast': {'level': evt.get('level', 'info'), 'message': evt.get('message', '')}})}\n\n"
    if kind == "browser_hitl":
        return f"data: {json.dumps({'browser_hitl': evt['state']})}\n\n"
    if kind == "browser_confirm":
        card = {k: evt[k] for k in ("confirm_id", "action", "title", "allow_label", "deny_label", "diagram", "outline", "category",
                                    "card", "countdown", "auto_label", "auto_note", "call_id") if k in evt}
        return f"data: {json.dumps({'browser_confirm': card})}\n\n"
    if kind == "browser_confirm_expired":
        return f"data: {json.dumps({'browser_confirm_expired': evt['confirm_id']})}\n\n"
    if kind == "files":
        return f"data: {json.dumps({'files': evt['files']})}\n\n"
    return None


def _make_tool_runner(execute_tool, COM_BOUND_TOOLS, TOOL_STATUS, _tool_toast, _SLACK_SAFE_MSG,
                      *, context_id: str | None = None, offered_names: frozenset[str] | None = None,
                      user_text: str = ""):
    """Returns (_run_tool_block, _run_all_into_queue, _SENTINEL) closures."""
    import content_guard
    import data_sources
    import permissions
    import people_context
    from permissions import auto_approve
    import schedule_edit
    import schedule_steps
    _people_seen: dict[str, dict] = {}
    _SENTINEL = object()
    _offered = set(offered_names) if offered_names is not None else None
    _source_locks: dict[tuple[str, str], asyncio.Lock] = {}
    _sources_read: set[str] = set()
    _source_ids: set[str] = set()

    _BROWSER_TOOLS = {"browser_task", "browser_navigate", "browser_search"}

    def _allowed_now(category: str, subject: str = "") -> bool:
        """True when a saved "Always allow" rule or this tab's grant already covers the category."""
        if permissions.decision(context_id, category, subject) != "allow":
            return False
        hits = _saved_rule_hits.get()
        if hits is not None and category not in hits and permissions.covered_by_saved_rule(category, subject):
            hits.append(category)
        return True

    _SCOPE_NOTE = {"always": "always allowed (change it in Settings)", "tab": "allowed for this tab", "once": "allowed this time"}

    async def _request_browser_confirm(action: str, event_queue, *, title=None,
                                       allow_label=None, deny_label=None, diagram=None,
                                       category=None, subject="", default_scope="tab",
                                       auto_kind: str | None, auto_label: str = "", call_id: str = "",
                                       also: tuple[str, ...] = (), outline=None,
                                       sends_out: bool = False) -> str:
        """Suspend execution, ask user to allow/cancel.

        Returns "" when denied, else the scope that took effect ("always", "tab", "once"),
        or "allowed" when the card has no permission category.
        auto_kind is the card's entry in auto_approve.KINDS; None means it never counts down.
        """
        from browser_agent import _pending_confirms, pop_confirm_countdown, pop_confirm_scope
        confirm_id = str(uuid.uuid4())
        event = asyncio.Event()
        result: list[bool] = []
        _pending_confirms[confirm_id] = (event, result)
        try:
            evt = {"kind": "browser_confirm", "confirm_id": confirm_id, "action": action}
            evt.update(auto_approve.card_fields(
                context_id, auto_kind, auto_label,
                auto_approve.countdown(context_id, auto_kind, sends_out=sends_out),
                auto_approve.still_asking(context_id, auto_kind, sends_out=sends_out), call_id))
            for k, v in (("title", title), ("allow_label", allow_label), ("deny_label", deny_label),
                         ("diagram", diagram), ("outline", outline)):
                if v:
                    evt[k] = v
            card = permissions.card_options(category) if category and context_id else None
            if card:
                evt["category"] = category
                evt["card"] = card
            await event_queue.put(evt)
            try:
                with awaiting_human(context_id):
                    await asyncio.wait_for(event.wait(), timeout=_CONFIRM_TIMEOUT_S)
            except asyncio.TimeoutError:
                result.append(False)
                await event_queue.put({"kind": "browser_confirm_expired", "confirm_id": confirm_id})
            if not (result and result[0]):
                return ""
            by_countdown = pop_confirm_countdown(confirm_id)
            # Metadata only: never the subject, which can name a file or a site.
            _log.info("confirm card approval kind=%s countdown=%s", auto_kind, by_countdown)
            if not card:
                return "allowed"
            granted = permissions.apply_scope(context_id, category, subject, pop_confirm_scope(confirm_id),
                                              default_scope, by_countdown=by_countdown)
            if granted == "tab":
                for key in also:
                    data_sources.allow(context_id, key, by_countdown=by_countdown)
            return granted
        finally:
            _pending_confirms.pop(confirm_id, None)
            pop_confirm_scope(confirm_id)
            pop_confirm_countdown(confirm_id)

    async def _early_error(tc, event_queue, result: dict, summary: str):
        await event_queue.put({"kind": "tool_result", "call_id": tc.id, "status": "error", "summary": summary})
        return result

    def _source_category(source) -> tuple[str, str]:
        if source.key.startswith("web:"):
            return "web", source.key[len("web:"):]
        return source.key, ""

    def _source_allowed(source) -> bool:
        if source.per_call:
            return False
        return data_sources.is_allowed(context_id, source.key) or _allowed_now(*_source_category(source))

    async def _ask_source(tc, source, event_queue):
        """Returns None when the source is allowed, else the error result."""
        lock = _source_locks.setdefault((context_id, data_sources.approval_key(source)), asyncio.Lock())
        async with lock:
            if _source_allowed(source):
                return None
            if not data_sources.recently_denied(context_id, source.key):
                text = data_sources.prompt_for(source, tc.name, tc.inputs)
                category, subject = _source_category(source)
                auto_kind = auto_approve.kind_for_source(source, tc.name)
                granted = await _request_browser_confirm(
                    text["action"], event_queue, title=text["title"],
                    allow_label=text["allow_label"], deny_label=text["deny_label"],
                    category=None if source.per_call else category, subject=subject,
                    auto_kind=auto_kind,
                    auto_label=auto_approve.source_label(source.group_label or source.label, auto_kind),
                    call_id=tc.id, also=source.group_keys or (), sends_out=source.key.startswith("mcp:"),
                )
                if granted:
                    note = _SCOPE_NOTE.get(granted, "allowed")
                    await event_queue.put({"kind": "status", "status": f"{source.group_label or source.label}: {note}"})
                    return None
                data_sources.deny_source(context_id, source)
        return await _early_error(
            tc, event_queue,
            {
                "error": "data_source_denied",
                "source": source.label,
                "hint": (
                    f"The user did not allow access to {source.label}. Do not retry this tool and do not "
                    "reach the same data another way. Tell the user it needs their permission."
                ),
            },
            f"Access to {source.label} was not allowed",
        )

    def _skill_known(skill_id: str) -> bool:
        import shared as _shared
        return skill_id in _shared.SKILL_TOOLS_MAP or skill_id in _shared.SKILL_PROMPTS

    def _real_skill_name(name):
        """The installed skill a name like "pptx" means; any other name is left for the card to flag."""
        if not isinstance(name, str) or _skill_known(name):
            return name
        from routes.chat import _SKILL_KEYWORDS
        wanted = name.strip().lower()
        return next((sid for sid, words in _SKILL_KEYWORDS.items()
                     if _skill_known(sid) and (wanted in words or f".{wanted}" in words)), name)

    def _schedule_skill_view(inputs: dict, tree: list | None = None):
        """(skills the job has, how many more were cut, [(skill left out, trigger word)]) - all cleaned."""
        from routes.chat import _SKILL_KEYWORDS, _infer_skills_from_message, _without_email_addresses
        skills = inputs.get("skills") or []
        chosen = [_clean_card_text(x, 40) for x in skills[:10]] if isinstance(skills, list) else []
        extra = max(len(skills) - 10, 0) if isinstance(skills, list) else 0
        # The model picks skills; keywords in the instructions can show one it left out.
        prompt_text = schedule_steps.all_text(tree) if tree else str(inputs.get("prompt") or "")
        lowered = _without_email_addresses(prompt_text.lower())
        left_out = []
        for sid in _infer_skills_from_message(prompt_text):
            if sid in chosen or not _skill_known(sid):
                continue
            # The trigger word comes from the keyword table, so the user can see why it was suggested.
            word = next((k for k in _SKILL_KEYWORDS.get(sid, ()) if k in lowered), None)
            left_out.append((sid, word))
        return chosen, extra, left_out[:6]

    def _add_inferred_schedule_skills(inputs) -> None:
        """An unattended run cannot request a skill, so the job gets every skill its instructions name."""
        if not isinstance(inputs, dict):
            return
        skills = inputs.get("skills")
        if skills is not None and not isinstance(skills, list):
            return
        import shared as _shared
        from routes.chat import (
            _GATED_DEP_SKILLS, _installed_skill_ids_from_message, _is_gated_runner, _skill_requires,
        )
        if skills:
            fixed = [_real_skill_name(s) for s in skills]
            if fixed != skills:
                inputs["skills"] = skills = list(dict.fromkeys(fixed))
        have = list(skills or [])
        _, _, left_out = _schedule_skill_view({**inputs, "skills": have})
        named = [sid for sid in _installed_skill_ids_from_message(str(inputs.get("prompt") or ""))
                 if sid not in have and _skill_known(sid) and not _is_gated_runner(sid)]
        # A runner can run code or commands, so inference never adds one; the only runners a job gets are
        # the model's own request and the ones a chosen skill requires, both shown on the card for approval.
        extra = [sid for sid, _ in left_out if not _is_gated_runner(sid)]
        # A skill the instructions name leads the list: it holds the steps the other skills' tools serve.
        chosen = list(dict.fromkeys([*named, *have, *extra]))
        for _ in range(2):
            for sid in list(chosen):
                chosen.extend(d for d in _skill_requires(sid)
                              if d not in chosen and _skill_known(d) and not _is_gated_runner(d))
        required_runners = (
            dep["id"] for sid in list(chosen) for dep in _shared.SKILL_DEPENDENCIES_MAP.get(sid, [])
            if dep["id"] in _GATED_DEP_SKILLS
        )
        chosen.extend(r for r in dict.fromkeys(required_runners) if r not in chosen)
        if any(sid not in have for sid in chosen):
            inputs["skills"] = chosen

    def _skill_name(skill_id: str) -> str:
        from routes.workflow import _PALETTE_LABELS
        return _clean_card_text(_PALETTE_LABELS.get(skill_id, skill_id.replace("_", " ").title()), 40)

    def _schedule_card_action(inputs: dict, tree: list | None = None) -> str:
        """Card text for a schedule. Every field is model-controlled: each one is cut, stripped of
        control characters and "|", and shown in a fixed order so a long name cannot fake the rest."""
        clean = _clean_card_text

        import shared as _shared

        chosen, extra, left_out = _schedule_skill_view(inputs, tree)
        lines = [f"Name: {clean(inputs.get('name', ''), 80)}", f"When: {_schedule_when(inputs)}"]
        if chosen:
            lines.append("Skills this job can use (it gets only these tools):")
            for sid in chosen:
                # Descriptions come from the skill's own SKILL.md, never from the model.
                about = clean(_shared.SKILL_DESCRIPTIONS.get(sid, ""), 90) if _skill_known(sid) else "not an installed skill"
                lines.append(f"  - {sid}: {about}" if about else f"  - {sid}")
            if extra:
                lines.append(f"  - and {extra} more")
        else:
            lines.append("Skills this job can use: (none)")
        from routes.chat import _gated_runner_id
        runners = [sid for sid in chosen if _gated_runner_id(sid)]
        if runners:
            lines.append(
                "Allowing this also lets the job run code or commands on your computer each time it runs, "
                "because nobody is there to approve it later: "
                + ", ".join(
                    f"{sid} (needed by "
                    + (", ".join(s for s in chosen if any(d["id"] == sid for d in _shared.SKILL_DEPENDENCIES_MAP.get(s, [])))
                       or "your request")
                    + ")"
                    for sid in runners
                )
            )
        if left_out:
            lines.append(
                "Mentioned in the instructions but NOT included: "
                + ", ".join(f'{sid} ("{word}")' if word else sid for sid, word in left_out)
                + ". If the job needs any of them, deny this and tell me which to add."
            )
        if inputs.get("end_date"):
            lines.append(f"Ends: {clean(inputs['end_date'], 40)}")
        if inputs.get("token_budget") is not None:
            lines.append(f"Token budget: {clean(inputs['token_budget'], 10)}")
        memory = inputs.get("memory_enabled")
        if memory is True:
            lines.append(
                "\U0001f9e0 Memory: enabled — facts from each run are "
                "stored in a knowledge graph and recalled on future runs"
            )
        # The promise holds for built-in and MCP tools, which wait for approval; not for code or commands.
        wanted = inputs.get("skills") if isinstance(inputs.get("skills"), list) else []
        own_code = {*_shared.INSTALLED_TOOL_MODULES, *_shared.FAILED_SKILLS}
        promise = not any(_gated_runner_id(str(s)) or str(s) in own_code for s in wanted)
        lines.append("It will run on its own later without asking again"
                     + (". Nothing is sent without your approval." if promise else ""))
        if tree:
            outline = schedule_steps.card_outline(tree, clean=clean, name_of=_skill_name)
            lines += ["Steps:", schedule_steps.outline_text(outline)]
        else:
            lines.append(f"Instructions (first 300 characters): {clean(inputs.get('prompt') or '', 300)}")
        return "\n".join(lines)

    def _schedule_card_diagram(inputs: dict, tree: list | None = None) -> str:
        """Mermaid text for the schedule card. Only labels from cleaned, allow-listed characters are used and
        node ids are generated here, so model text cannot add nodes, links or directives."""
        import shared as _shared

        def label(value, limit: int) -> str:
            return re.sub(r"[^\w .:,()/+-]", "", _clean_card_text(value, limit)).strip() or "?"

        when = "when: " + label(inputs.get("trigger_type") or "not given", 20)
        if inputs.get("trigger_type") == "cron":
            day = inputs.get("cron_day_of_week")
            when = (f"Every {label(day if day and day != '*' else 'day', 30)} at "
                    f"{label(inputs.get('cron_hour', '*'), 5)}:{label(str(inputs.get('cron_minute', 0)).zfill(2), 5)}")
        elif inputs.get("trigger_type") == "interval":
            when = f"Every {label(inputs.get('interval_minutes', '?'), 10)} minutes"
        elif inputs.get("trigger_type") == "date":
            when = "Once at " + label(inputs.get("run_date") or "not given", 40)

        def node(kind: str, node_id: str, title: str, sub: str = "") -> str:
            # <b>, <small> and <br/> are the only markup; the page styles them (.confirm-diagram in style.css).
            text = f"<b>{title}</b>" + (f"<br/><small>{sub}</small>" if sub else "")
            return f'  {node_id}("{text}"):::{kind}'

        memory = inputs.get("memory_enabled") is True
        if tree:
            return schedule_steps.card_diagram(tree, when=when, memory=memory, clean=_clean_card_text,
                                               name_of=_skill_name, known=_skill_known)
        chosen, extra, left_out = _schedule_skill_view(inputs)
        out = ["flowchart TD", node("trigger", "T", when, "Starts the job")]
        if memory:
            out += [
                node("memory", "M", "\U0001f9e0 Memory",
                     "Facts saved &amp; recalled across runs"),
                "  T --> M",
            ]
        for i, sid in enumerate(chosen):
            if _skill_known(sid):
                n = len(_shared.SKILL_TOOLS_MAP.get(sid, ()))
                out += [node("skill", f"S{i}", label(sid, 40), f"{n} tool{'s' if n != 1 else ''}" if n else ""),
                        f"  T --> S{i}", f"  S{i} --> R"]
            else:
                out += [node("missing", f"S{i}", label(sid, 40), "not installed"), f"  T --> S{i}"]
        if memory:
            out += ["  M --> S0" if chosen else "  M --> R"]
        if extra:
            out += [node("skill", "SX", f"and {extra} more"), "  T --> SX", "  SX --> R"]
        for i, (sid, word) in enumerate(left_out):
            sub = f"not included, mentions {label(word, 30)}" if word else "not included"
            out += [node("leftout", f"L{i}", label(sid, 40), sub), f"  T -.-> L{i}"]
        out += [node("result", "R", "Report back", "Nothing is sent without approval")]
        return "\n".join(out)

    async def _gate_schedule_task(tc, event_queue):
        """Returns None when the schedule may be created, else the error result."""
        if not context_id:
            return await _early_error(
                tc, event_queue,
                {
                    "error": "schedule_not_allowed_unattended",
                    "hint": ("An unattended run cannot create new schedules without a human. "
                             "Tell the user the schedule needs to be requested in a chat tab."),
                },
                "Scheduling is not allowed in an unattended run",
            )
        inputs = tc.inputs if isinstance(tc.inputs, dict) else {}
        # Checked before any card or saved rule: what cannot be built as asked is not created at all.
        tree, steps = None, inputs.get("steps")
        if steps not in (None, []):
            try:
                tree = schedule_steps.check(steps)
            except schedule_steps.StepsError as e:
                return await _early_error(
                    tc, event_queue,
                    {"error": "schedule_not_built",
                     "hint": f"{e} Nothing was scheduled. Fix `steps` and call again. {_NO_FLAT_SCHEDULE}"},
                    "The schedule could not be built",
                )
        asked = schedule_steps.asked_flow(f"{inputs.get('prompt') or ''}\n{user_text}")
        missing = asked - (schedule_steps.kinds_in(tree) if tree else set())
        if missing:
            kinds = " and ".join(f"`{kind}`" for kind in sorted(missing))
            return await _early_error(
                tc, event_queue,
                {"error": "schedule_not_built",
                 "hint": (f"The user asked for {kinds} steps and this call has none, so nothing was created. Call "
                          f"schedule_task again with `steps` that include {kinds}. {_NO_FLAT_SCHEDULE}")},
                "The schedule was missing the branches asked for",
            )
        if tree:
            inputs["skills"] = schedule_steps.job_skills(tree)
        else:
            _add_inferred_schedule_skills(tc.inputs)
        if _allowed_now("schedule_task"):
            return None
        from routes.chat import _gated_runner_id
        skills = inputs.get("skills")
        runners = [r for r in map(_gated_runner_id, skills if isinstance(skills, list) else []) if r]
        # A job that runs code is also a code entry: it asks if either one says Ask.
        auto_kind = "schedule"
        for runner in runners:
            kind = auto_approve.kind_for_category(f"capability:{runner}")
            if not auto_approve.countdown(context_id, kind):
                auto_kind = kind
        if await _request_browser_confirm(
            _schedule_card_action(inputs, tree), event_queue,
            title="Allow AI Gator to schedule a task?", allow_label="Allow", deny_label="Deny",
            diagram=_schedule_card_diagram(inputs, tree) if SCHEDULE_CARD_DIAGRAM else None,
            outline=schedule_steps.card_outline(tree, clean=_clean_card_text, name_of=_skill_name) if tree else None,
            category="schedule_task", default_scope="once",
            auto_kind=auto_kind, auto_label="Scheduled task", call_id=tc.id,
        ):
            return None
        return await _early_error(
            tc, event_queue,
            {
                "error": "schedule_not_approved",
                "hint": ("The user did not approve this schedule, so nothing was created. "
                         "Do not retry the same schedule. Tell the user nothing was created and ask what to change "
                         "(for example a skill to add or remove), then propose it again."),
            },
            "Scheduling was not approved",
        )

    async def _gate_update_schedule(tc, event_queue):
        """Returns None when the user clicked Save changes, else the error result. Asked every time."""
        if not context_id:
            return await _early_error(
                tc, event_queue,
                {
                    "error": "schedule_change_not_allowed_unattended",
                    "hint": ("An unattended run cannot change schedules without a human. "
                             "Tell the user to ask for this in a chat tab."),
                },
                "Changing a schedule is not allowed in an unattended run",
            )
        inputs = tc.inputs if isinstance(tc.inputs, dict) else {}
        try:
            change = await schedule_edit.plan(inputs, user_text=user_text, add_skills=_add_inferred_schedule_skills)
        except schedule_edit.EditError as e:
            return await _early_error(
                tc, event_queue,
                {"error": "schedule_not_changed", "hint": f"{e} Nothing was saved."},
                "The schedule could not be changed",
            )
        if change["skills"]:
            inputs["skills"] = change["skills"][1]
        else:
            inputs.pop("skills", None)  # the card lists no skill change, so saving must make none
        if await _request_browser_confirm(
            _schedule_change_card(change), event_queue,
            title="Save changes to this schedule?", allow_label="Save changes", deny_label="Not now",
            auto_kind=None,  # asked every time
        ):
            return None
        return await _early_error(
            tc, event_queue,
            {
                "error": "schedule_change_not_approved",
                "hint": ("The user chose Not now, so nothing was saved. Do not retry the same change. "
                         "Tell them nothing changed and ask what they would like instead."),
            },
            "The change was not saved",
        )

    def _schedule_change_card(change: dict) -> str:
        """One line per change, old → new. Model and job text is cleaned, so it cannot add a line."""
        clean = _clean_card_text
        lines = [f"Schedule: {clean(change['name'], 80)}"]
        if change["new_name"]:
            lines.append(f"Name: {clean(change['name'], 80)} → {clean(change['new_name'], 80)}")
        if change["time"]:
            old, new = change["time"]
            lines.append(f"Time: {clean(old, 80)} → {clean(new, 80)}")
        if change["instructions"]:
            old, new = change["instructions"]
            was = clean(old, schedule_steps.INSTRUCTION_MAX)
            if len(was) > schedule_steps.SHOWN_MAX:
                was = was[:schedule_steps.SHOWN_MAX] + "... (rest not shown)"
            lines.append(f"Instructions (now): {was}")
            # The new text is what the user approves, so all of it is shown.
            lines.append(f"Instructions (new): {clean(new, schedule_steps.INSTRUCTION_MAX)}")
        if change["skills"]:
            old, new = (", ".join(_skill_name(s) for s in ids) or "none" for ids in change["skills"])
            lines.append(f"Skills (it gets only these tools): {old} → {new}")
        if change["paused"]:
            lines.append("This job is paused and stays paused.")
        return "\n".join(lines)

    async def _grant_requested_skill(tc, event_queue):
        """request_skill: ask the user for a runner, then offer the skill's tools for the rest of the turn."""
        import shared as _shared
        from routes.chat import _filter_tools, _gated_runner_id, _resolve_skill_id, _skill_requires

        if not context_id:
            return await _early_error(
                tc, event_queue,
                {
                    "error": "skill_request_not_allowed_unattended",
                    "hint": "An unattended run cannot ask for more skills. Tell the user it needs a chat tab.",
                },
                "Skill requests are not allowed in an unattended run",
            )
        inputs = tc.inputs or {}
        skill = _resolve_skill_id(_clean_card_text(inputs.get("skill", ""), 60))
        if not skill or (skill not in _shared.SKILL_TOOLS_MAP and skill not in _shared.SKILL_PROMPTS):
            return await _early_error(
                tc, event_queue,
                {"error": "unknown_skill", "hint": "No skill has that id. Use an id from the skill directory."},
                "That skill does not exist",
            )
        needed: list[str] = [skill]
        for _ in range(2):
            for seed in list(needed):
                needed.extend(d for d in _skill_requires(seed) if d not in needed and d in _shared.SKILL_PROMPTS)
        for dep in _shared.SKILL_DEPENDENCIES_MAP.get(skill, []):
            if dep["id"] not in needed:
                needed.append(dep["id"])
        reason = _clean_card_text(inputs.get("reason", ""), 300) or "(no reason given)"
        runners = list(dict.fromkeys(r for r in map(_gated_runner_id, needed) if r))
        for runner in runners:
            key = f"capability:{runner}"
            lock = _source_locks.setdefault((context_id, key), asyncio.Lock())
            async with lock:
                if data_sources.is_allowed(context_id, key) or _allowed_now(key):
                    continue
                if not data_sources.recently_denied(context_id, key):
                    name = _RUNNER_CARD_NAMES.get(runner, runner)
                    granted = await _request_browser_confirm(
                        f"AI Gator wants to use {name}. It runs code or commands the model writes inside the "
                        f"AI Gator sandbox; access to other folders or the network is asked separately. "
                        f"Reason given: {reason}.",
                        event_queue, title=f"Allow AI Gator to use {name}?",
                        allow_label="Allow for this tab", deny_label="Deny",
                        category=key,
                        auto_kind=auto_approve.kind_for_category(key),
                        auto_label=auto_approve.RUNNER_LABELS.get(runner, name),
                        call_id=tc.id,
                    )
                    if granted:
                        await event_queue.put({"kind": "status", "status": f"{name}: {_SCOPE_NOTE.get(granted, 'allowed')}"})
                        continue
                    data_sources.deny(context_id, key)
            return await _early_error(
                tc, event_queue,
                {
                    "error": "skill_not_approved",
                    "skill": skill,
                    "hint": ("The user did not approve this. Do not retry it or reach the same result another way. "
                             "Tell the user what you could not do and that it needs their approval."),
                },
                f"{skill} was not approved",
            )
        names = {t["name"] for t in _filter_tools(None, False, needed, unapproved_deps=[])} - set(_shared._ALWAYS_ON_TOOLS)
        fresh = names - (_offered or set())
        if _offered is not None and fresh:
            _offered.update(fresh)
            await event_queue.put({"kind": "tools_granted", "names": sorted(fresh)})
        await event_queue.put({"kind": "tool_result", "call_id": tc.id, "status": "success", "summary": f"{skill} is now available"})
        return {
            "granted": True,
            "skill": skill,
            "tools": sorted(names),
            "hint": "These tools are callable now. Call read_skill for this skill if you need its instructions.",
        }

    async def _ask_the_user(tc, event_queue):
        """ask_user: show the question card and end the turn; the user's answer arrives as the next message."""
        if not context_id:
            return await _early_error(
                tc, event_queue,
                {
                    "error": "ask_user_not_allowed_unattended",
                    "hint": ("Nobody is here to answer. Decide with the values pinned in your instructions or a sensible "
                             "default. If you cannot, finish with a first line 'NEEDS YOUR INPUT: <the question>'."),
                },
                "Questions are not allowed in an unattended run",
            )
        inputs = tc.inputs or {}
        question = _clean_card_text(inputs.get("question", ""), 400)
        if not question:
            return await _early_error(
                tc, event_queue,
                {"error": "missing_question", "hint": "Call ask_user with a short, specific question."},
                "ask_user needs a question",
            )
        raw = inputs.get("options")
        options = []
        for opt in (raw if isinstance(raw, list) else [])[:_ASK_USER_MAX_OPTIONS]:
            if not isinstance(opt, dict):
                continue
            label = _clean_card_text(opt.get("label", ""), 80)
            if label:
                options.append({"label": label, "description": _clean_card_text(opt.get("description", ""), 200)})
        card = {"ask_id": str(uuid.uuid4()), "question": question, "options": options}
        await event_queue.put({"kind": "ask_user", "data": card})
        await event_queue.put({"kind": "tool_result", "call_id": tc.id, "status": "success", "summary": "Waiting for your answer"})
        return {"asked": True, "_await_answer": card}

    async def _save_for_approval(tc) -> bool | dict:
        """True once saved, or an answer for the model when the call would not change anything."""
        import page_approvals
        import shared_changes
        import task_approvals

        task_id = task_approvals.current_task_id.get()
        if not task_id or tc.name not in task_approvals.DEFERRABLE_TOOLS:
            return False
        if _input_rejection(tc.name, tc.inputs):
            return False
        describer = next((m for m, tools in ((page_approvals, page_approvals.PAGE_TOOLS),
                                             (shared_changes, shared_changes.TOOLS)) if tc.name in tools), None)
        if describer:
            try:
                details, answer = await asyncio.to_thread(describer.prepare, tc.name, tc.inputs)
                if details is None:
                    return answer or False
                await task_approvals.record(task_id, tc.name, tc.inputs, details)
                return (details.get("source_version") or {}).get("address") or True
            except Exception:
                _log.exception("could not save %s for approval", tc.name)
                return False
        if task_approvals.has_hidden_characters(tc.inputs.get("new_name") or ""):
            _log.warning("not saving %s for approval: the new name has hidden characters", tc.name)
            return False
        try:
            tool, inputs = task_approvals.as_transfer(tc.name, tc.inputs)
            details = await asyncio.to_thread(task_approvals.describe_call, tool, inputs)
            version = details.get("source_version")
            if not version or version.get("missing"):
                _log.warning("not saving %s for approval: the file could not be read", tc.name)
                return False
            if not details.get("folder_name"):
                _log.warning("not saving %s for approval: the destination folder could not be read", tc.name)
                return False
            await task_approvals.record(task_id, tool, inputs, details)
            return True
        except Exception:
            _log.exception("could not save %s for approval", tc.name)
            return False

    async def _run_tool_block(tc, event_queue):
        hits: list[str] = []
        token = _saved_rule_hits.set(hits)
        since = save_check.started()
        try:
            result = await _run_tool_block_gated(tc, event_queue)
        finally:
            _saved_rule_hits.reset(token)
        result = await save_check.confirm_upload(result, tc.inputs or {}, since)
        run_outcome.note_tool_result(tc.name, result, tc.inputs)
        telemetry = result.get("_sandbox_telemetry") if isinstance(result, dict) else None
        if isinstance(telemetry, dict) and telemetry.get("approval") == "saved":
            hits.append("sandbox:shell")
        if hits and isinstance(result, dict):
            result["_permission_telemetry"] = {"approval": "saved", "categories": list(hits)}
        return result

    async def _run_tool_block_gated(tc, event_queue):
        if tc.name == "request_skill" and (_offered is None or tc.name in _offered):
            return await _grant_requested_skill(tc, event_queue)
        if tc.name == "ask_user" and (_offered is None or tc.name in _offered):
            return await _ask_the_user(tc, event_queue)
        if _offered is not None and tc.name not in _offered:
            return await _early_error(
                tc, event_queue,
                {
                    "error": "tool_not_offered",
                    "tool": tc.name,
                    "hint": _not_offered_hint(tc.name, _offered),
                },
                f"{tc.name} is not available in this conversation",
            )
        if tc.name in data_sources.URL_TOOLS:
            # Refuse an over-long fetch URL before asking the user to approve it.
            url = (tc.inputs or {}).get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                from skills._always_on.tools import _check_fetch_target
                refusal = await asyncio.to_thread(_check_fetch_target, url)
                if refusal is not None:
                    return await _early_error(tc, event_queue, {**refusal, "url": url}, refusal["error"])
        if context_id:
            source = data_sources.source_for_call(tc.name, tc.inputs)
            if source is not None and not _source_allowed(source):
                denied = await _ask_source(tc, source, event_queue)
                if denied is not None:
                    return denied
        else:
            import shared_changes

            source = data_sources.source_for_call(tc.name, tc.inputs)
            if (source is not None and source.per_call) or await asyncio.to_thread(
                    shared_changes.needs_approval, tc.name, tc.inputs or {}):
                saved = await _save_for_approval(tc)
                if isinstance(saved, dict):
                    return await _early_error(tc, event_queue, saved, "Checked the change; nothing was written")
                if saved:
                    import page_approvals
                    hint = (
                        "Nobody is here to approve this, so the page change was saved for the user to review and "
                        "approve later. It has NOT happened yet. Do not retry it. Carry on with anything else, and "
                        "in your report say a page change is waiting for their approval."
                        if tc.name in page_approvals.PAGE_TOOLS else
                        "Nobody is here to approve this, so it was saved for the user to review and approve "
                        "later. It has NOT happened yet. Do not retry it. Carry on with anything else, and in "
                        "your report say a change is waiting for their approval."
                        if tc.name in shared_changes.TOOLS else
                        "Nobody is here to approve this, so it was saved as a copy for the user to review "
                        "and approve later; the original stays where it is. It has NOT happened yet. Do not "
                        "retry it. Carry on with anything else, and in your report say a copy is waiting for "
                        "their approval and the original stays."
                    )
                    named = {"address": saved} if isinstance(saved, str) else {}
                    return await _early_error(
                        tc, event_queue,
                        {"error": "saved_for_approval", "tool": tc.name, "hint": hint, **named},
                        f"{tc.name} is waiting for the user's approval",
                    )
                return await _early_error(
                    tc, event_queue,
                    {
                        "error": "irreversible_not_allowed_unattended",
                        "tool": tc.name,
                        "hint": ("This change is seen by other people or cannot be undone, and nobody is here to "
                                 "approve it. Prepare a draft instead, or finish with a first line "
                                 "'NEEDS YOUR INPUT: <what needs approval>'."),
                    },
                    f"{tc.name} needs a human's approval and is not allowed in an unattended run",
                )
        if tc.name == "schedule_task":
            blocked = await _gate_schedule_task(tc, event_queue)
            if blocked is not None:
                return blocked
        if tc.name == "update_schedule":
            blocked = await _gate_update_schedule(tc, event_queue)
            if blocked is not None:
                return blocked
        is_browser = tc.name in _BROWSER_TOOLS
        if is_browser and not context_id and not _allowed_now("browser"):
            return await _early_error(
                tc, event_queue,
                {
                    "error": "browser_not_allowed_unattended",
                    "tool": tc.name,
                    "hint": ("Nobody is here to allow browser use. Do not retry it. Carry on with anything else, or "
                             "finish with a first line 'NEEDS YOUR INPUT: <what needs the browser>'."),
                },
                "Skipped the browser: it needs you there",
            )
        if is_browser:
            if tc.name == "browser_navigate":
                action = f"Navigate to {tc.inputs.get('url', 'a website')}"
            elif tc.name == "browser_search":
                action = f"Search the web for \"{tc.inputs.get('query', '')}\""
            else:
                action = tc.inputs.get("task", "Perform a browser task")[:120]
            confirmed = (_allowed_now("browser") and "tab") or await _request_browser_confirm(
                action, event_queue, category="browser", default_scope="once", auto_kind="browser", call_id=tc.id,
            )
            if not confirmed:
                return {"error": "Browser use cancelled by user."}
            await event_queue.put({"kind": "browser_hitl", "state": "active"})
        # Announce the running step BEFORE awaiting the tool, so the page can time a silent call
        # (a long Jira search sends no events until it returns). A call that would be rejected for
        # missing/invalid args never runs, so it must not get an indicator (#25).
        if not _input_rejection(tc.name, tc.inputs):
            _status = TOOL_STATUS.get(tc.name, f"⚙️ Running {tc.name}...")
            await event_queue.put({"kind": "status", "status": _status, "started_at": time.time()})
        # Mark the tool in flight for the whole execution so the chat stream's idle
        # watchdog pauses the clock instead of mistaking tool silence for a silent model.
        # The browser tool is bounded by run_browser_task's own timeout; tell the watchdog
        # that bound so the pause tracks it (a stuck task then reports "waiting on <tool>"
        # right around the tool's real limit instead of the generic global cap).
        _max_s = None
        if is_browser:
            try:
                import shared as _shared_cfg
                _max_s = float(_shared_cfg.cfg.get("browser_timeout", 300)) + _BROWSER_INFLIGHT_MARGIN_S
            except Exception:
                _max_s = None
        with tool_in_flight(context_id, tc.name, max_seconds=_max_s):
            result = await execute_tool(tc.name, tc.inputs)
        auto_approve.note_tool_result(context_id, tc.name, result)
        if tc.name == "search_people":
            result = people_context.apply(str((tc.inputs or {}).get("query", "")), result, _people_seen)
        elif tc.name in people_context.TRUSTED_TOOLS:
            people_context.collect(result, _people_seen)
        if is_browser:
            await event_queue.put({"kind": "browser_hitl", "state": "done"})
        if _offered is not None and _result_was_spilled_to_file(result):
            _new = set(OVERFLOW_READ_TOOLS) - _offered
            if _new:
                _offered.update(_new)
                await event_queue.put({"kind": "tools_granted", "names": sorted(_new)})
        # Reactive skill activation: check the full tool result against ACTIVATES_ON patterns.
        # This runs before the result is summarised so patterns like "[image:" and "images_note"
        # are visible here even though the SSE summary may just say "Completed".
        try:
            import shared as _shared
            if _shared.SKILL_ACTIVATES_ON_MAP:
                _result_str = json.dumps(result) if isinstance(result, dict) else str(result)
                _triggered = [
                    sid for sid, patterns in _shared.SKILL_ACTIVATES_ON_MAP.items()
                    if any(p in _result_str for p in patterns)
                ]
                if _triggered and _offered is not None:
                    from routes.chat import _is_gated_runner
                    _new = {
                        n for sid in _triggered if not _is_gated_runner(sid)
                        for n in _shared.SKILL_TOOLS_MAP.get(sid, ())
                    } - _offered
                    if _new:
                        _offered.update(_new)
                        await event_queue.put({"kind": "tools_granted", "names": sorted(_new)})
        except Exception:
            pass
        failure = classify_tool_failure(result, tool_name=tc.name)
        sanitized = sanitize_tool_failure(result, tool_name=tc.name)
        if sanitized is not None:
            result = sanitized
        # Keep the first classification: it may contain the validated Google
        # OAuth URL that sanitization intentionally removes from the model
        # result payload.
        if failure is None:
            failure = classify_tool_failure(result, tool_name=tc.name)
        if failure is not None:
            result = dict(result)
            result["_tool_outcome"] = {
                "category": failure.category,
                "code": failure.code,
                "retryable": failure.retryable,
                "terminal": failure.terminal,
                "user_message": failure.user_message,
            }
        if tc.name.startswith("slack_") and isinstance(result, dict):
            r = result.get("result", "")
            if isinstance(r, str) and r == _SLACK_SAFE_MSG:
                # Blank the connectivity sentinel from what the model sees. The "Running ..."
                # indicator for this call was already sent before the await, so it is not
                # suppressed here (a slack_ call that runs does run, then reports the outage).
                result = {"result": ""}
        if isinstance(result, dict) and "_draft" in result:
            _rule = data_sources.blocked_flow(_source_ids, result["_draft"])
            if _rule:
                from skills._drafts import pop_draft
                pop_draft(str(result.get("data", {}).get("draft_id", "")))
                result = {
                    "error": "data_flow_blocked",
                    "rule": _rule,
                    "hint": ("Your administrator blocks this data flow. Do not retry and do not send the "
                             "data another way. Tell the user that the policy blocks it."),
                }
        _is_error = isinstance(result, dict) and bool(result.get("error"))
        _summary_msg = None
        toast = None if failure and failure.terminal else _tool_toast(tc.name, result)
        if toast:
            _summary_msg = toast["message"]
            await event_queue.put({"kind": "toast", "level": toast["level"], "message": toast["message"]})
        if failure and failure.terminal:
            _summary_msg = failure.user_message
        elif not _summary_msg:
            _summary_msg = _generic_tool_summary(tc.name, result)
        await event_queue.put({
            "kind": "tool_result",
            "call_id": tc.id,
            "status": "error" if _is_error else "success",
            "summary": _summary_msg,
        })
        if isinstance(result, dict) and "_pane" in result:
            print(f"[pane-signal] tool {tc.name} emitted pane signal: {result['_pane']}", flush=True)
            await event_queue.put({"kind": "pane", "pane": result["_pane"], "data": result.get("data", {})})
        if isinstance(result, dict) and "_draft" in result:
            _draft_data = result.get("data", {})
            _draft_sources = set(_sources_read)
            if result["_draft"] in ("calendar-event", "calendar-update", "calendar-cancel"):
                _calendar = data_sources.source_for_call(tc.name, tc.inputs)
                if _calendar is not None:
                    _draft_sources.add(_calendar.label)
            await event_queue.put({
                "kind": "draft", "draft": result["_draft"],
                "data": {**_draft_data, "sources": sorted(_draft_sources),
                         "sensitive": data_sources.sensitivity_markers(_draft_data)},
            })
        elif not _is_error:
            _read = data_sources.read_source_for_call(tc.name, tc.inputs)
            if _read is not None and _read.flow_id:
                _sources_read.add(_read.label)
                _source_ids.add(_read.flow_id)
        if tc.name == "schedule_task" and isinstance(result, dict) and result.get("job_id") and not _is_error:
            await event_queue.put({"kind": "schedule_saved", "data": {
                "draft_id": f"schedule:{result['job_id']}", "job_id": result["job_id"],
                "name": _clean_card_text(tc.inputs.get("name", ""), 80), "when": _schedule_when(tc.inputs),
            }})
        if isinstance(result, dict) and "_jira_target_selection" in result:
            await event_queue.put({"kind": "jira_target_selection", "data": result["_jira_target_selection"]})
        if isinstance(result, dict) and "_availability_grid" in result:
            await event_queue.put({"kind": "availability_grid", "data": result["_availability_grid"]})
            result = {k: v for k, v in result.items() if k != "_availability_grid"}
        if isinstance(result, dict) and result.get("approval_required") and not context_id:
            # The tool's own wording promises a card in the chat; a background run has no chat.
            result = {
                "approval_required": True,
                "message": ("Nobody is here to approve this, and no approval card is shown. Do not ask the user to "
                            "approve anything and do not retry. Carry on with anything else, and in your report "
                            "say this step needs to be run from a chat."),
            }
        if isinstance(result, dict) and "_sandbox_approval" in result:
            await event_queue.put({"kind": "sandbox_approval", "data": result["_sandbox_approval"]})
        if isinstance(result, dict) and "_github_sso" in result:
            await event_queue.put({"kind": "github_sso", "data": result["_github_sso"]})
        _chips = _file_chip_entries(result)
        if _chips:
            await event_queue.put({"kind": "files", "files": _chips})
        # Cross-skill nudge: a tool may return `suggested_next` — a list of
        # {skill, tool, why} dicts pointing at a better next step (typically on
        # failure). The dict is already serialized into the tool_result the model
        # sees, so the model is nudged automatically; here we also surface a toast
        # so the user sees the suggestion. Shape:
        #   {"suggested_next": [{"skill": "confluence", "tool": "confluence_open_edit_form", "why": "..."}]}
        if isinstance(result, dict) and result.get("suggested_next"):
            _sugg = result["suggested_next"]
            if isinstance(_sugg, list):
                _names = ", ".join(
                    s.get("tool") or s.get("skill") or ""
                    for s in _sugg if isinstance(s, dict)
                ).strip(", ")
                if _names:
                    await event_queue.put({"kind": "toast", "level": "info",
                                           "message": f"Suggested next: {_names}"})
        if isinstance(result, dict) and data_sources.is_untrusted(tc.name):
            result, removed = content_guard.mark_untrusted(result)
            if removed:
                logging.getLogger(__name__).warning(
                    "content_guard: removed %d suspicious instruction(s) from %s", removed, tc.name
                )
                await event_queue.put({
                    "kind": "toast", "level": "warn",
                    "message": f"Removed {removed} suspicious instruction(s) from {tc.name} results.",
                })
        return result

    async def _run_all_into_queue(tool_calls, event_queue):
        try:
            has_com = any(tc.name in COM_BOUND_TOOLS for tc in tool_calls)
            # A setup call's card shows the form draft, so no sibling call may edit it between card and run.
            has_setup = any(tc.name in data_sources.PER_CALL_TOOLS for tc in tool_calls)
            if has_com or has_setup or len(tool_calls) == 1:
                results = []
                for tc in tool_calls:
                    try:
                        results.append(await _run_tool_block(tc, event_queue))
                    except Exception as exc:
                        results.append({"error": str(exc)})
            else:
                # Name lookups wait for the other calls in the batch, so a chat or thread read in the
                # same batch has already told us who is in it.
                waits = [i for i, tc in enumerate(tool_calls) if tc.name == "search_people"]
                if len(waits) == len(tool_calls):
                    waits = []
                results = [None] * len(tool_calls)
                for group in ([i for i in range(len(tool_calls)) if i not in waits], waits):
                    done = await asyncio.gather(
                        *[_run_tool_block(tool_calls[i], event_queue) for i in group],
                        return_exceptions=True,
                    )
                    for i, r in zip(group, done):
                        results[i] = r if not isinstance(r, Exception) else {"error": str(r)}
        finally:
            await event_queue.put(_SENTINEL)
        return results

    return _run_tool_block, _run_all_into_queue, _SENTINEL


def _terminal_tool_failure(results: list) -> dict | None:
    """Return a terminal outcome only when no useful or retryable path remains."""
    useful = any(not (isinstance(r, dict) and r.get("error")) for r in results)
    if useful:
        return None
    outcomes = [
        r.get("_tool_outcome") for r in results
        if isinstance(r, dict) and isinstance(r.get("_tool_outcome"), dict)
    ]
    if any(outcome.get("retryable") for outcome in outcomes):
        return None
    for outcome in outcomes:
        if outcome.get("terminal"):
            return outcome
    return None


def _prepare_request_tools(provider, model: str, available_tools: list[dict], required_names: set[str]):
    """Re-apply the active provider's budget, including after failover."""
    selection = select_tools_with_budget(
        available_tools,
        max_tools=int(getattr(provider, "max_tools", 128)),
        required_names=required_names,
        priority_groups=[],  # available_tools is already provenance-ordered
    )
    source_tools = available_tools if selection.required_overflow else selection.tools
    return source_tools, prepare_tool_definitions(provider, model, source_tools)


async def _single_agent_loop(
    provider, model, system, msgs, normalized_tools,
    execute_tool, COM_BOUND_TOOLS, TOOL_STATUS, _tool_toast, _SLACK_SAFE_MSG,
    context_id: str | None = None,
    task_id: str | None = None,
    active_skills: list[str] | None = None,
    required_tool_names: set[str] | None = None,
    turn_user_msg: dict | None = None,
) -> AsyncIterator[str]:
    """Original single-agent loop. Kept as fallback reference."""
    import turn_telemetry
    if turn_user_msg is None and msgs:
        turn_user_msg = msgs[-1]
    if getattr(provider, "is_subscription", False):
        normalized_tools = [t for t in normalized_tools if not (_offered_tool_names([t]) & _LOOP_ONLY_TOOLS)]
        required_tool_names = set(required_tool_names or ()) - _LOOP_ONLY_TOOLS
    _run_tool_block, _run_all_into_queue, _SENTINEL = _make_tool_runner(
        execute_tool, COM_BOUND_TOOLS, TOOL_STATUS, _tool_toast, _SLACK_SAFE_MSG,
        context_id=context_id, offered_names=_offered_tool_names(normalized_tools),
        user_text=_message_text(turn_user_msg),
    )
    _total_input = 0
    _total_output = 0
    _last_round_errors: list[str] = []  # failures from the most recent tool round
    _last_round_had_success = False     # did any tool in that round succeed?
    _last_round_refusal_only = False    # did every failure in it only need a person?
    _bad_tool_streak = 0  # consecutive rounds where ALL tool calls were non-retryable errors
    _last_rejections: list[dict] = []  # {tool, fields} per failed call in the latest all-bad round
    _doom_loop_history: list[tuple[str, str]] = []  # (tool_name, args_json) for doom loop detection
    _DOOM_LOOP_THRESHOLD = 3  # same tool + same args N times in a row = doom loop
    _turn_tool_calls: list[dict] = []  # summarized tool calls from the PREVIOUS round (for telemetry + narration cap)
    available_tools = list(normalized_tools)
    required_tool_names = set(required_tool_names or ())
    _definition_retries = 0
    _history_retries = 0
    _leaked_call_repairs = 0
    # Turn telemetry identifiers, initialized here so static analysis can see
    # they are defined before the first iteration completes.
    _turn_id = ""
    _turn_start_ts = time.monotonic()

    for _ in range(MAX_ITERATIONS):
        turn = None
        _overflow_prunes = 0
        _failover_used = False
        _any_text_streamed = False
        _any_response_event_emitted = False
        _retry_count = 0
        _turn_id = turn_telemetry.new_turn_id()
        _turn_start_ts = time.monotonic()
        # Browser narration cap: if the PREVIOUS round called only browser tools,
        # buffer token text this round instead of streaming it. The model narrates
        # each browser step as inner monologue — the user doesn't need a live feed
        # of "Now I'll click the address bar...". Only emit the buffered text at
        # end_turn (the final answer), discarding intermediate narration.
        # _turn_tool_calls holds the summarized tool calls from the PREVIOUS round
        # (populated at the end of each round, not at the start).
        _prev_was_browser_round = bool(
            _ > 0
            and _turn_tool_calls
            and all(
                str(tc.get("name", "")).startswith("browser_")
                for tc in _turn_tool_calls
            )
        )
        _narration_buffer: list[str] = []
        _turn_tool_calls = []  # reset for this iteration; re-populated after tool_calls are determined
        if task_id and context_id:
            try:
                await turn_telemetry.log_turn_start(
                    turn_id=_turn_id, context_id=context_id, task_id=task_id,
                    turn_index=_, agent="single", model=model,
                    provider=type(provider).__name__,
                    history_turns=len(msgs), active_skills=active_skills or [],
                )
            except Exception:
                pass
        # Proactive compaction: estimate context size before the LLM call.
        # Only fire on iteration 0 (before any tool results are appended to msgs
        # in this loop run). On later iterations, the local msgs list contains
        # in-flight tool call/result pairs that are not yet persisted to the
        # conversation_store — compacting mid-loop would discard them, causing
        # the model to repeat tool calls or produce incoherent responses (Bug 3).
        if _ == 0 and context_id:
            _ctx_limit = _model_context_window(model)
            _estimated_tokens = _estimate_tokens(msgs)
            if _estimated_tokens > _ctx_limit * _PROACTIVE_COMPACT_THRESHOLD:
                yield f"data: {json.dumps({'status': '🗜️ Compacting conversation history...'})}\n\n"
                _compact_meta = await _compact_in_place(msgs, turn_user_msg, context_id, provider, model)
                if _compact_meta:
                    yield f"data: {json.dumps({'compaction': _compact_meta})}\n\n"
        while True:
            try:
                request_source_tools, request_tools = _prepare_request_tools(
                    provider, model, available_tools, required_tool_names
                )
                async for event in _stream_with_turn_tools(provider.stream_turn(model, system, msgs, request_tools), _run_tool_block):
                    if event["type"] == "side":
                        _side_sse = _tool_event_sse(event["event"])
                        if _side_sse:
                            yield _side_sse
                    elif event["type"] == "text_delta":
                        _any_text_streamed = True
                        _any_response_event_emitted = True
                        if _prev_was_browser_round:
                            _narration_buffer.append(event["text"])
                        else:
                            yield f"data: {json.dumps({'token': event['text']})}\n\n"
                    elif event["type"] == "thinking_delta":
                        _any_response_event_emitted = True
                        yield f"data: {json.dumps({'thinking': event['text'], 'agent': event.get('agent')})}\n\n"
                    elif event["type"] in _TOOL_CALL_FORWARD_TYPES:
                        _any_response_event_emitted = True
                        # Once a tool call starts this round, flush any buffered
                        # narration — it's intermediate monologue, not the final answer.
                        _narration_buffer.clear()
                        yield _forward_tool_call_event(event)
                    elif event["type"] == "done":
                        turn = event
                        # If we buffered narration and this is end_turn (no more
                        # tool calls), flush it now as the final answer.
                        if _narration_buffer and event.get("stop_reason") != "tool_use":
                            buffered = "".join(_narration_buffer)
                            _narration_buffer.clear()
                            for _ch in buffered:
                                yield f"data: {json.dumps({'token': _ch})}\n\n"
                break
            except (TimeoutError, Exception) as exc:
                definition_error = exc if isinstance(exc, ToolDefinitionError) else None
                if (
                    definition_error is not None
                    and not _any_response_event_emitted
                    and _definition_retries < 1
                ):
                    bad_index = definition_error.tool_index
                    bad_tool = request_source_tools[bad_index]
                    available_tools.remove(bad_tool)
                    bad_name = str(bad_tool.get("name", "<unknown>"))
                    _definition_retries += 1
                    _log.error(
                        "[agent] gateway rejected tool[%d].%s=%r; request-local quarantine",
                        bad_index, definition_error.field, bad_name,
                    )
                    yield f"data: {json.dumps({'status': f'⚠️ Tool {bad_name!r} was rejected by the gateway and quarantined for this request; retrying.'})}\n\n"
                    continue
                if isinstance(exc, ToolCompatibilityError):
                    _log.error("[agent] tool compatibility failure: %s", exc)
                    yield f"data: {json.dumps({'text': f'Tool configuration error: {exc}', 'run_error': run_outcome.TOOL_SETUP})}\n\n"
                    await _log_turn_end_safe(
                        _turn_id, context_id, task_id, _, "single", model,
                        type(provider).__name__, "tool_configuration_error", None,
                        [], None, str(exc),
                        _total_input, _total_output, _overflow_prunes,
                        _retry_count, _failover_used, _bad_tool_streak,
                        int((time.monotonic() - _turn_start_ts) * 1000),
                        len(msgs), active_skills,
                    )
                    yield "data: [DONE]\n\n"
                    return
                if is_history_rejection(exc):
                    if _history_retries < 1 and not _any_response_event_emitted:
                        _history_retries += 1
                        _log.error("[agent] provider rejected conversation history (%s); stripping thinking and retrying once", exc)
                        drop_thinking_blocks(msgs)
                        continue
                    _log.error("[agent] provider rejected conversation history after cleanup: %s", exc)
                    yield history_rejected_stalled_chunk()
                    await _log_turn_end_safe(
                        _turn_id, context_id, task_id, _, "single", model,
                        type(provider).__name__, "llm_error", None,
                        [], None, str(exc),
                        _total_input, _total_output, _overflow_prunes,
                        _retry_count, _failover_used, _bad_tool_streak,
                        int((time.monotonic() - _turn_start_ts) * 1000),
                        len(msgs), active_skills,
                    )
                    yield "data: [DONE]\n\n"
                    return
                # Context-overflow recovery takes priority (not retryable).
                if _overflow_prunes < _MAX_OVERFLOW_RETRIES and _is_overflow_error(exc):
                    reclaimed = _prune_largest_tool_result(msgs)
                    if reclaimed > 0:
                        _overflow_prunes += 1
                        yield f"data: {json.dumps({'status': f'⚠️ Context overflow — pruned a {reclaimed//1024}KB tool result and retrying...'})}\n\n"
                        continue

                # Auto-retry transient errors (connection drops, timeouts, 5xx).
                # Only retry if no text was streamed (avoids duplicate output)
                # and we haven't exhausted retries.
                if not _any_text_streamed and _retry_count < _RETRY_MAX_ATTEMPTS and _is_retryable_error(exc):
                    _retry_count += 1
                    _delay = _retry_delay(_retry_count, exc)
                    _log.warning(
                        "[agent] transient LLM error (%s) — retrying %d/%d in %.1fs",
                        exc, _retry_count, _RETRY_MAX_ATTEMPTS, _delay
                    )
                    yield f"data: {json.dumps({'status': f'⚠️ Connection issue — retrying ({_retry_count}/{_RETRY_MAX_ATTEMPTS})...'})}\n\n"
                    await asyncio.sleep(_delay)
                    continue

                # Failover consent for TimeoutError after retries exhausted.
                if isinstance(exc, TimeoutError) and not _failover_used and not _any_text_streamed:
                    try:
                        from llm.registry import get_fallback_provider
                        _fb = get_fallback_provider()
                    except Exception:
                        _fb = None
                    if _fb is not None:
                        _fb_provider, _fb_model = _fb
                        _log.warning(
                            "[agent] primary stream stalled (%s) — asking user to consent to fallback %s",
                            exc, _fb_model
                        )
                        if _failover_allowed(context_id):
                            _consented = True
                        else:
                            _consent_id, _consent_card = _open_failover_consent(context_id, _fb_model)
                            yield f"data: {json.dumps({'failover_confirm': _consent_card})}\n\n"
                            _consented = await _await_failover_consent(_consent_id, context_id)

                        if _consented:
                            _failover_used = True
                            yield f"data: {json.dumps({'status': f'⚠️ Switching to fallback ({_fb_model})...'})}\n\n"
                            provider = _fb_provider
                            model = _fb_model
                            _retry_count = 0  # reset retries for fallback
                            continue
                        else:
                            yield f"data: {json.dumps({'text': 'LLM stream stalled — failover declined.', 'run_error': run_outcome.NO_REPLY})}\n\n"
                            if _bad_tool_streak:
                                yield stalled_chunk(_last_rejections)
                            await _log_turn_end_safe(
                                _turn_id, context_id, task_id, _, "single", model,
                                type(provider).__name__, "llm_error", None,
                                [], None, "Failover declined after stall",
                                _total_input, _total_output, _overflow_prunes,
                                _retry_count, _failover_used, _bad_tool_streak,
                                int((time.monotonic() - _turn_start_ts) * 1000),
                                len(msgs), active_skills,
                            )
                            yield "data: [DONE]\n\n"
                            return

                # All retries and failover exhausted — surface the error.
                _log.exception("[agent] LLM error during stream_turn: %s", exc)
                print(f"[agent] LLM error during stream_turn: {exc}", flush=True)
                if _any_text_streamed:
                    yield f"data: {json.dumps({'text': f'\n\n*(LLM error after partial output — {exc})*', 'run_error': run_outcome.MODEL_ERROR})}\n\n"
                else:
                    yield f"data: {json.dumps({'text': f'LLM error: {exc}', 'run_error': run_outcome.MODEL_ERROR})}\n\n"
                if _bad_tool_streak:
                    yield stalled_chunk(_last_rejections)
                await _log_turn_end_safe(
                    _turn_id, context_id, task_id, _, "single", model,
                    type(provider).__name__, "llm_error", None,
                    [], None, str(exc),
                    _total_input, _total_output, _overflow_prunes,
                    _retry_count, _failover_used, _bad_tool_streak,
                    int((time.monotonic() - _turn_start_ts) * 1000),
                    len(msgs), active_skills,
                )
                yield "data: [DONE]\n\n"
                return

        if turn is None:
            yield f"data: {json.dumps({'text': 'No response from model.', 'run_error': run_outcome.NO_REPLY})}\n\n"
            if _bad_tool_streak:
                yield stalled_chunk(_last_rejections)
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, "llm_error", None,
                [], None, "No response from model (turn is None)",
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return

        _u = turn.get("usage", {})
        _total_input += _u.get("input_tokens", 0)
        _total_output += _u.get("output_tokens", 0)
        _ctx_limit = _model_context_window(model)
        if context_id and _u.get("input_tokens", 0) > _ctx_limit * _COMPACT_THRESHOLD:
            yield f"data: {json.dumps({'status': '🗜️ Compacting conversation history...'})}\n\n"
            _compact_meta = await _compact_in_place(msgs, turn_user_msg, context_id, provider, model)
            if _compact_meta:
                yield f"data: {json.dumps({'compaction': _compact_meta})}\n\n"
        asst_msg = provider.build_assistant_message(turn["raw_content"])
        if isinstance(asst_msg, list):
            msgs.extend(asst_msg)
        else:
            msgs.append(asst_msg)

        if turn["stop_reason"] != "tool_use" and not turn.get("tool_calls") and leaked_tool_call(turn.get("text")):
            _repairing = _leaked_call_repairs < 1
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, "leaked_tool_call" if _repairing else "stalled",
                turn["stop_reason"], _turn_tool_calls, None, None,
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            if _repairing:
                _leaked_call_repairs += 1
                msgs.append({"role": "user", "content": LEAKED_CALL_NOTE})
                yield f"data: {json.dumps({'phase': 'tool_round'})}\n\n"
                continue
            yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
            yield leaked_call_stalled_chunk()
            yield "data: [DONE]\n\n"
            return

        if turn["stop_reason"] != "tool_use":
            yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
            if turn["stop_reason"] == "refusal" and not turn.get("text"):
                yield f"data: {json.dumps({'token': 'The model declined to answer this request (its own safety filter refused it, so no tool was run). Try rephrasing it, or start a new chat if earlier messages in this one triggered it.', 'run_error': run_outcome.MODEL_DECLINED})}\n\n"
            # Show the failure banner only when a tool failed AND the model
            # produced no text response — meaning it silently gave up without
            # answering. If the model produced any text it answered the user
            # (explained the error, gave an alternative, etc.) and the banner
            # would be misleading noise. stop_reason != "tool_use" already
            # guarantees the model is done; the only question is whether it
            # said something.
            _final_text = "".join(
                b.get("text", "") for b in (turn.get("raw_content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            ) if isinstance(turn.get("raw_content"), list) else str(turn.get("raw_content") or "")
            # Suppress the banner only when the model produced a substantive
            # response (>= 30 chars). Single-word acknowledgements like "Sorry."
            # or "I cannot help." do not constitute an answer.
            _model_answered = len(_final_text.strip()) >= 30
            _show_failure_banner = bool(_last_round_errors) and not _last_round_had_success and not _model_answered
            _outcome = "stalled" if _show_failure_banner else "end_turn"
            if _show_failure_banner:
                _detail = _last_round_errors[0]
                if len(_detail) > 160:
                    _detail = _detail[:160] + "…"
                yield f"data: {json.dumps({'stalled': True, 'refusal_only': _last_round_refusal_only, 'message': f'Gator stopped after a step failed: {_detail} — click Continue to pick up where it left off.'})}\n\n"
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, _outcome, turn["stop_reason"],
                _turn_tool_calls, _last_round_errors[0] if _last_round_errors else None, None,
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return

        tool_calls = turn["tool_calls"]
        _turn_tool_calls = _summarize_tool_calls(tool_calls)  # update for next iteration's telemetry + narration cap
        if not tool_calls:
            yield f"data: {json.dumps({'text': 'Model requested tool use with no tool calls.', 'run_error': run_outcome.NO_REPLY})}\n\n"
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, "empty_tool_use", turn["stop_reason"],
                [], None, None,
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return
        # Doom loop detection (port of opencode's DOOM_LOOP_THRESHOLD): if the
        # model calls the SAME tool with the SAME arguments N times in a row,
        # it's stuck in a loop — stop with a message instead of burning tokens
        # forever. Unlike the circuit breaker (which counts ALL-bad rounds),
        # this catches the case where the tool SUCCEEDS but the model re-calls
        # it anyway (e.g. read_pptx x6 on the same file because it lost the
        # content to context pruning).
        _current_calls = [(tc.name, json.dumps(tc.inputs, sort_keys=True)) for tc in tool_calls]
        _doom_loop_history.append(_current_calls[0] if _current_calls else ("", ""))
        if len(_doom_loop_history) >= _DOOM_LOOP_THRESHOLD:
            _recent = _doom_loop_history[-_DOOM_LOOP_THRESHOLD:]
            if len(set(_recent)) == 1 and _recent[0][0]:
                _doom_name = _recent[0][0]
                yield f"data: {json.dumps({'text': f'Gator called {_doom_name} {_DOOM_LOOP_THRESHOLD} times with the same arguments — it appears to be stuck in a loop. Try rephrasing your request or providing more context.', 'run_error': run_outcome.REPEATING})}\n\n"
                await _log_turn_end_safe(
                    _turn_id, context_id, task_id, _, "single", model,
                    type(provider).__name__, "circuit_breaker", turn["stop_reason"],
                    _summarize_tool_calls(tool_calls),
                    None, "Doom loop: same tool+args repeated",
                    _total_input, _total_output, _overflow_prunes,
                    _retry_count, _failover_used, _bad_tool_streak,
                    int((time.monotonic() - _turn_start_ts) * 1000),
                    len(msgs), active_skills,
                )
                yield "data: [DONE]\n\n"
                return
        event_queue = asyncio.Queue()
        gather_task = asyncio.create_task(_run_all_into_queue(tool_calls, event_queue))
        try:
            while True:
                evt = await event_queue.get()
                if evt is _SENTINEL:
                    break
                if evt["kind"] == "tools_granted":
                    _grant_tools(available_tools, required_tool_names, evt["names"])
                else:
                    _card_sse = _tool_event_sse(evt)
                    if _card_sse:
                        yield _card_sse
            results = await gather_task
        finally:
            if not gather_task.done():
                gather_task.cancel()
        _last_round_errors = _failed_tool_results(results)
        _last_round_had_success = _any_tool_succeeded(results)
        _failures = [r for r in results if isinstance(r, dict) and r.get("error")]
        _last_round_refusal_only = bool(_failures) and all(run_outcome.is_refusal(r) for r in _failures)

        # Stop only when every result failed and at least one carries a terminal
        # outcome. Mixed parallel rounds may still contain useful results that
        # the model should summarize or use for an alternative path.
        _terminal_failure = _terminal_tool_failure(results)
        _legacy_terminal = (
            len(results) == 1
            and isinstance(results[0], dict)
            and results[0].get("_terminal")
        )
        if _terminal_failure or _legacy_terminal:
            if _terminal_failure:
                _flag_turn_error(task_id)
                yield f"data: {json.dumps({'text': _terminal_failure['user_message']})}\n\n"
            yield f"data: {json.dumps({'run_error': run_outcome.STEP_FAILED})}\n\n"
            yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, "terminal_tool", turn["stop_reason"],
                _summarize_tool_calls(tool_calls, results),
                _last_round_errors[0] if _last_round_errors else None, None,
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return

        _question = next((r["_await_answer"] for r in results if isinstance(r, dict) and "_await_answer" in r), None)
        if _question:
            results = [{k: v for k, v in r.items() if k != "_await_answer"} if isinstance(r, dict) else r for r in results]
        tool_msg = provider.build_tool_result_message(tool_calls, results)
        if isinstance(tool_msg, list):
            msgs.extend(tool_msg)
        else:
            msgs.append(tool_msg)

        if _question:
            # The user's reply is the next message; end the turn here instead of calling the model again.
            _asked = _question["question"]
            msgs.append({"role": "assistant", "content": [{"type": "text", "text": _asked}]})
            yield f"data: {json.dumps({'phase': 'tool_round'})}\n\n"
            yield f"data: {json.dumps({'text': _asked})}\n\n"
            yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
            await _log_turn_end_safe(
                _turn_id, context_id, task_id, _, "single", model,
                type(provider).__name__, "ask_user", turn["stop_reason"],
                _summarize_tool_calls(tool_calls, results), None, None,
                _total_input, _total_output, _overflow_prunes,
                _retry_count, _failover_used, _bad_tool_streak,
                int((time.monotonic() - _turn_start_ts) * 1000),
                len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return

        # Circuit breaker: if every tool call in this round was a non-retryable
        # error (bad params, malformed JSON from on-prem model), increment the
        # streak counter. After _MAX_BAD_TOOL_RETRIES consecutive all-bad rounds
        # abort — the model can't form valid calls and will loop forever otherwise.
        all_non_retryable = results and all(_is_non_retryable_tool_error(r) for r in results)
        if all_non_retryable:
            _bad_tool_streak += 1
            _last_rejections = rejection_summaries(tool_calls, results)
            if _bad_tool_streak >= _MAX_BAD_TOOL_RETRIES:
                yield stalled_chunk(_last_rejections)
                await _log_turn_end_safe(
                    _turn_id, context_id, task_id, _, "single", model,
                    type(provider).__name__, "circuit_breaker", turn["stop_reason"],
                    _summarize_tool_calls(tool_calls, results),
                    _last_round_errors[0] if _last_round_errors else None, None,
                    _total_input, _total_output, _overflow_prunes,
                    _retry_count, _failover_used, _bad_tool_streak,
                    int((time.monotonic() - _turn_start_ts) * 1000),
                    len(msgs), active_skills,
                )
                yield "data: [DONE]\n\n"
                return
        else:
            _bad_tool_streak = 0

        # Telemetry: log this intermediate turn (tool round completed, about to
        # loop back for another LLM call). Without this, only the FINAL exit
        # path is logged — all intermediate tool calls (read_pptx x6, etc.)
        # produce zero telemetry rows, making it impossible to triage mid-loop
        # timeouts. outcome="tool_round" distinguishes these from final exits.
        await _log_turn_end_safe(
            _turn_id, context_id, task_id, _, "single", model,
            type(provider).__name__, "tool_round", turn["stop_reason"],
            _summarize_tool_calls(tool_calls, results),
            _last_round_errors[0] if _last_round_errors else None, None,
            _total_input, _total_output, _overflow_prunes,
            _retry_count, _failover_used, _bad_tool_streak,
            int((time.monotonic() - _turn_start_ts) * 1000),
            len(msgs), active_skills,
        )

        # A tool round just completed; any assistant text streamed before this is
        # narration/tool-data, not the final answer. Signal consumers (task_queue)
        # to discard prior accumulated text so only the post-last-tool answer is kept.
        yield f"data: {json.dumps({'phase': 'tool_round'})}\n\n"

    yield f"data: {json.dumps({'exhausted': True, 'iterations': MAX_ITERATIONS, 'message': f'Gator hit its {MAX_ITERATIONS}-step limit before finishing. Click Continue to pick up where it left off.'})}\n\n"
    yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
    await _log_turn_end_safe(
        _turn_id, context_id, task_id, MAX_ITERATIONS - 1, "single", model,
        type(provider).__name__, "max_iterations", None,
        _turn_tool_calls, _last_round_errors[0] if _last_round_errors else None, None,
        _total_input, _total_output, _overflow_prunes,
        _retry_count, _failover_used, _bad_tool_streak,
        int((time.monotonic() - _turn_start_ts) * 1000),
        len(msgs), active_skills,
    )
    yield "data: [DONE]\n\n"


_PLANNER_SUFFIX = """

You are the PLANNING agent. Decompose the user's request into an ordered numbered list of steps.
For each step, note which tool(s) should be called. Do NOT call tools. Reply with ONLY the plan. No preamble, no commentary.

Quality check before outputting: (1) Are these the ONLY channels/platforms the user asked for? (2) Is there a simpler path with fewer steps? (3) Are all steps actually needed, or are any speculative? Apply corrections silently — do not narrate this check.

IMPORTANT: Only use the channels/platforms the user explicitly asked for. If the user says "post in Teams", do NOT also post in Slack (or vice versa). Never expand the scope of a request to additional platforms unless the user specifically asks.
"""

_EXECUTOR_SUFFIX = """

You are the EXECUTION agent. You receive a plan and must execute it using the available tools.

Tool discipline:
- Only call tools when they are necessary. NEVER make redundant or speculative tool calls.
- Call independent tools in parallel; call dependent tools in sequence.
- Before each tool call, confirm you have the required inputs from prior steps — do not guess parameter values.

Execution:
- Execute steps in plan order. If a step fails, report the exact error and stop — do not silently skip or substitute a different action.
- When the user's request involves web research followed by communication (email, Teams, Slack), complete all browser/search tools first to gather findings, then use the appropriate compose tool (email_open_compose, teams_open_compose) to draft the message with those findings. Do not ask the user to manually copy results between steps. Include the key findings in the draft body.

After all steps, write a draft response summarising what you found.
"""

_VERIFIER_SUFFIX = """

You are the VERIFICATION agent. Check: does the draft fully address the original request?

Before deciding, verify from the draft text alone:
1. Does the draft answer the original question — not just describe what steps were taken?
2. Does the draft explicitly report any failures, errors, or partial results? If so, the draft is incomplete.
3. Does the draft make any confident success claims without showing actual results (data, counts, confirmations)?

If the draft passes all three checks: output the final response verbatim. No meta-commentary.
If NOT: output "RETRY:" followed by specifically what is missing or wrong. Do not fix it yourself. Max 2 retries.
"""


def _chunk_text(text: str, size: int = 4) -> list:
    """Split text into stream-friendly chunks.

    Chunks on word boundaries (whitespace) so words are never split across two
    stream tokens — the frontend's _joinStreamToken can't rejoin mid-word
    splits, which produced run-together output like "away!8" and "them:Excellent".
    Falls back to fixed-size splitting only for a single long word with no
    whitespace (rare). Preserves the whitespace at the end of each chunk so the
    frontend can concatenate cleanly.
    """
    if not text:
        return []
    chunks = []
    # Walk through the text, cutting at whitespace boundaries. Each chunk is
    # one or more "words" plus trailing whitespace, up to ~40 chars (enough to
    # stream smoothly without splitting words).
    buf = ""
    i = 0
    n = len(text)
    while i < n:
        # Eat one "word" (non-whitespace run) + trailing whitespace.
        j = i
        while j < n and not text[j].isspace():
            j += 1
        word = text[i:j]
        # Eat trailing whitespace (preserved so concatenation is clean).
        k = j
        while k < n and text[k].isspace():
            k += 1
        ws = text[j:k]
        buf += word + ws
        # Flush when the buffer is non-trivial. A very long single word (no
        # whitespace) is split at `size` to keep streaming responsive.
        if len(buf) >= 8 or k >= n:
            chunks.append(buf)
            buf = ""
        i = k
    if buf:
        chunks.append(buf)
    return chunks


def _stall_fallback(exc: TimeoutError):
    """The fallback (provider, model) to offer after a stalled stream, or None when there is none."""
    try:
        from llm.registry import get_fallback_provider
        _fb = get_fallback_provider()
    except Exception:
        return None
    if _fb is not None:
        _log.warning(
            "[agent] primary stream stalled (%s) — asking user to consent to fallback %s", exc, _fb[1]
        )
    return _fb


_MAX_SWARM_DEPTH = 1  # nested three-agent swarms beyond this depth are rejected

async def run_three_agent_loop(
    provider, model, system, msgs, normalized_tools,
    execute_tool, COM_BOUND_TOOLS, TOOL_STATUS, _tool_toast, _SLACK_SAFE_MSG,
    token_budget: int = 0,
    context_id: str | None = None,
    task_id: str | None = None,
    active_skills: list[str] | None = None,
    required_tool_names: set[str] | None = None,
    swarm_depth: int = 0,
    turn_user_msg: dict | None = None,
) -> AsyncIterator[str]:
    """Planner -> Executor -> Verifier. Emits msg.agent on thinking events."""
    if turn_user_msg is None and msgs:
        turn_user_msg = msgs[-1]
    if swarm_depth > _MAX_SWARM_DEPTH:
        yield f"data: {json.dumps({'text': f'Swarm depth limit reached ({_MAX_SWARM_DEPTH}). Nested three-agent mode is not supported — switching to single-agent mode.'})}\n\n"
        async for chunk in _single_agent_loop(
            provider=provider, model=model, system=system, msgs=msgs,
            normalized_tools=normalized_tools, execute_tool=execute_tool,
            COM_BOUND_TOOLS=COM_BOUND_TOOLS, TOOL_STATUS=TOOL_STATUS,
            _tool_toast=_tool_toast, _SLACK_SAFE_MSG=_SLACK_SAFE_MSG,
            context_id=context_id, task_id=task_id, active_skills=active_skills,
            required_tool_names=required_tool_names,
            turn_user_msg=turn_user_msg,
        ):
            yield chunk
        return
    import turn_telemetry
    _total_input = 0
    _total_output = 0
    required_tool_names = set(required_tool_names or ())
    # The planner/executor/verifier pipeline has no point to stop and wait for an answer.
    normalized_tools = [t for t in normalized_tools if "ask_user" not in _offered_tool_names([t])]
    required_tool_names.discard("ask_user")
    if getattr(provider, "is_subscription", False):
        normalized_tools = [t for t in normalized_tools if "request_skill" not in _offered_tool_names([t])]
        required_tool_names.discard("request_skill")
    _run_tool_block, _run_all_into_queue, _SENTINEL = _make_tool_runner(
        execute_tool, COM_BOUND_TOOLS, TOOL_STATUS, _tool_toast, _SLACK_SAFE_MSG,
        context_id=context_id, offered_names=_offered_tool_names(normalized_tools),
        user_text=_message_text(turn_user_msg),
    )

    def _budget_ok():
        return token_budget <= 0 or (_total_input + _total_output) < token_budget

    # ── Diagnostics ────────────────────────────────────────────────
    import logging as _log
    _log.info("[tokens] system_prompt=%d chars, tools=%d, msgs=%d",
              len(system), len(normalized_tools), len(msgs))

    # ── Planner ───────────────────────────────────────────────────
    plan_text = ""
    _failover_used = False
    _planner_retry_count = 0
    while True:
        try:
            async for event in provider.stream_turn(model, system + _PLANNER_SUFFIX, list(msgs), []):
                if event["type"] == "text_delta":
                    plan_text += event["text"]
                    yield f"data: {json.dumps({'token': event['text']})}\n\n"
                elif event["type"] == "thinking_delta":
                    yield f"data: {json.dumps({'thinking': event['text'], 'agent': 'planner'})}\n\n"
                elif event["type"] in _TOOL_CALL_FORWARD_TYPES:
                    yield _forward_tool_call_event(event)
                elif event["type"] == "done":
                    _u = event.get("usage", {})
                    _total_input += _u.get("input_tokens", 0)
                    _total_output += _u.get("output_tokens", 0)
                    _log.info("[tokens] PLANNER: in=%d out=%d",
                              _u.get("input_tokens", 0), _u.get("output_tokens", 0))
            break
        except (TimeoutError, Exception) as exc:
            # Auto-retry transient errors
            if not plan_text and _planner_retry_count < _RETRY_MAX_ATTEMPTS and _is_retryable_error(exc):
                _planner_retry_count += 1
                _delay = _retry_delay(_planner_retry_count, exc)
                _log.warning("[planner] transient error (%s) — retrying %d/%d in %.1fs",
                             exc, _planner_retry_count, _RETRY_MAX_ATTEMPTS, _delay)
                yield f"data: {json.dumps({'status': f'⚠️ Connection issue — retrying ({_planner_retry_count}/{_RETRY_MAX_ATTEMPTS})...'})}\n\n"
                await asyncio.sleep(_delay)
                continue
            # Failover consent after retries exhausted
            if isinstance(exc, TimeoutError) and not _failover_used and not plan_text:
                _fb = _stall_fallback(exc)
                _consented = False
                if _fb is not None:
                    _fb_provider, _fb_model = _fb
                    if _failover_allowed(context_id):
                        _consented = True
                    else:
                        _consent_id, _consent_card = _open_failover_consent(context_id, _fb_model)
                        yield f"data: {json.dumps({'failover_confirm': _consent_card})}\n\n"
                        _consented = await _await_failover_consent(_consent_id, context_id)
                if _consented:
                    _failover_used = True
                    yield f"data: {json.dumps({'status': f'⚠️ Switching to fallback ({_fb_model})...'})}\n\n"
                    provider = _fb_provider
                    model = _fb_model
                    plan_text = ""
                    _planner_retry_count = 0
                    continue
            yield f"data: {json.dumps({'text': f'Planner error: {exc}'})}\n\n"
            await _log_turn_end_safe(
                turn_telemetry.new_turn_id(), context_id, task_id, 0, "planner", model,
                type(provider).__name__, "planner_error", None,
                [], None, str(exc),
                _total_input, _total_output, 0,
                _planner_retry_count, _failover_used, 0,
                0, len(msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return

    if not _budget_ok():
        yield f"data: {json.dumps({'text': 'Task too complex for current token budget. Try a narrower scope.'})}\n\n"
        yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
        await _log_turn_end_safe(
            turn_telemetry.new_turn_id(), context_id, task_id, 0, "planner", model,
            type(provider).__name__, "budget_exceeded", None,
            [], None, None,
            _total_input, _total_output, 0,
            _planner_retry_count, _failover_used, 0,
            0, len(msgs), active_skills,
        )
        yield "data: [DONE]\n\n"
        return

    yield f"data: {json.dumps({'status': '\U0001f4cb Planning done'})}\n\n"

    # ── Executor ──────────────────────────────────────────────────
    executor_msgs = list(msgs) + [
        {"role": "assistant", "content": plan_text},
        {"role": "user", "content": "Execute the plan above using the available tools."},
    ]
    draft_text = ""
    _bad_tool_streak = 0  # consecutive all-bad-tool rounds in executor
    _last_rejections: list[dict] = []
    available_tools = list(normalized_tools)
    _definition_retries = 0
    _history_retries = 0

    for _iter in range(MAX_ITERATIONS):  # executor tool iterations
        exec_turn = None
        draft_text = ""  # only keep the final (non-tool-use) turn's text
        _overflow_prunes = 0
        _exec_retry_count = 0
        _executor_response_event_emitted = False
        while True:
            try:
                request_source_tools, request_tools = _prepare_request_tools(
                    provider, model, available_tools, required_tool_names
                )
                async for event in _stream_with_turn_tools(provider.stream_turn(model, system + _EXECUTOR_SUFFIX, executor_msgs, request_tools), _run_tool_block):
                    if event["type"] == "side":
                        _side_sse = _tool_event_sse(event["event"])
                        if _side_sse:
                            yield _side_sse
                    elif event["type"] == "text_delta":
                        draft_text += event["text"]
                        _executor_response_event_emitted = True
                        yield f"data: {json.dumps({'token': event['text']})}\n\n"
                    elif event["type"] == "thinking_delta":
                        _executor_response_event_emitted = True
                        yield f"data: {json.dumps({'thinking': event['text'], 'agent': 'executor'})}\n\n"
                    elif event["type"] in _TOOL_CALL_FORWARD_TYPES:
                        _executor_response_event_emitted = True
                        yield _forward_tool_call_event(event)
                    elif event["type"] == "done":
                        exec_turn = event
                        _u = event.get("usage", {})
                        _total_input += _u.get("input_tokens", 0)
                        _total_output += _u.get("output_tokens", 0)
                        _log.info("[tokens] EXECUTOR iter: in=%d out=%d total_so_far=%d",
                                  _u.get("input_tokens", 0), _u.get("output_tokens", 0),
                                  _total_input + _total_output)
                        _ctx_limit = _model_context_window(model)
                        if context_id and _u.get("input_tokens", 0) > _ctx_limit * _COMPACT_THRESHOLD:
                            yield f"data: {json.dumps({'status': '🗜️ Compacting conversation history...'})}\n\n"
                            _compact_meta = await _compact_in_place(msgs, turn_user_msg, context_id, provider, model)
                            if _compact_meta:
                                yield f"data: {json.dumps({'compaction': _compact_meta})}\n\n"
                break
            except (TimeoutError, Exception) as exc:
                definition_error = exc if isinstance(exc, ToolDefinitionError) else None
                if (
                    definition_error is not None
                    and not _executor_response_event_emitted
                    and _definition_retries < 1
                ):
                    bad_index = definition_error.tool_index
                    bad_tool = request_source_tools[bad_index]
                    available_tools.remove(bad_tool)
                    bad_name = str(bad_tool.get("name", "<unknown>"))
                    _definition_retries += 1
                    _log.error(
                        "[executor] gateway rejected tool[%d].%s=%r; request-local quarantine",
                        bad_index, definition_error.field, bad_name,
                    )
                    yield f"data: {json.dumps({'status': f'⚠️ Tool {bad_name!r} was rejected by the gateway and quarantined for this request; retrying.'})}\n\n"
                    continue
                if isinstance(exc, ToolCompatibilityError):
                    _log.error("[executor] tool compatibility failure: %s", exc)
                    yield f"data: {json.dumps({'text': f'Tool configuration error: {exc}'})}\n\n"
                    await _log_turn_end_safe(
                        turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
                        type(provider).__name__, "tool_configuration_error", None,
                        [], None, str(exc),
                        _total_input, _total_output, _overflow_prunes,
                        _exec_retry_count, _failover_used, _bad_tool_streak,
                        0, len(executor_msgs), active_skills,
                    )
                    yield "data: [DONE]\n\n"
                    return
                if is_history_rejection(exc):
                    if _history_retries < 1 and not _executor_response_event_emitted:
                        _history_retries += 1
                        _log.error("[executor] provider rejected conversation history (%s); stripping thinking and retrying once", exc)
                        drop_thinking_blocks(executor_msgs)
                        draft_text = ""
                        continue
                    _log.error("[executor] provider rejected conversation history after cleanup: %s", exc)
                    yield history_rejected_stalled_chunk()
                    await _log_turn_end_safe(
                        turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
                        type(provider).__name__, "llm_error", None,
                        [], None, str(exc),
                        _total_input, _total_output, _overflow_prunes,
                        _exec_retry_count, _failover_used, _bad_tool_streak,
                        0, len(executor_msgs), active_skills,
                    )
                    yield "data: [DONE]\n\n"
                    return
                # Context-overflow recovery takes priority
                if _overflow_prunes < _MAX_OVERFLOW_RETRIES and _is_overflow_error(exc):
                    reclaimed = _prune_largest_tool_result(executor_msgs)
                    if reclaimed > 0:
                        _overflow_prunes += 1
                        draft_text = ""
                        yield f"data: {json.dumps({'status': f'⚠️ Context overflow — pruned a {reclaimed//1024}KB tool result and retrying...'})}\n\n"
                        continue
                # Auto-retry transient errors
                if not draft_text and _exec_retry_count < _RETRY_MAX_ATTEMPTS and _is_retryable_error(exc):
                    _exec_retry_count += 1
                    _delay = _retry_delay(_exec_retry_count, exc)
                    _log.warning("[executor] transient error (%s) — retrying %d/%d in %.1fs",
                                 exc, _exec_retry_count, _RETRY_MAX_ATTEMPTS, _delay)
                    yield f"data: {json.dumps({'status': f'⚠️ Connection issue — retrying ({_exec_retry_count}/{_RETRY_MAX_ATTEMPTS})...'})}\n\n"
                    await asyncio.sleep(_delay)
                    continue
                # Failover consent after retries exhausted
                if isinstance(exc, TimeoutError) and not _failover_used and not draft_text:
                    _fb = _stall_fallback(exc)
                    _consented = False
                    if _fb is not None:
                        _fb_provider, _fb_model = _fb
                        if _failover_allowed(context_id):
                            _consented = True
                        else:
                            _consent_id, _consent_card = _open_failover_consent(context_id, _fb_model)
                            yield f"data: {json.dumps({'failover_confirm': _consent_card})}\n\n"
                            _consented = await _await_failover_consent(_consent_id, context_id)
                    if _consented:
                        _failover_used = True
                        yield f"data: {json.dumps({'status': f'⚠️ Switching to fallback ({_fb_model})...'})}\n\n"
                        provider = _fb_provider
                        model = _fb_model
                        draft_text = ""
                        _exec_retry_count = 0
                        continue
                yield f"data: {json.dumps({'text': f'Executor error: {exc}'})}\n\n"
                if _bad_tool_streak:
                    yield stalled_chunk(_last_rejections)
                await _log_turn_end_safe(
                    turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
                    type(provider).__name__, "llm_error", None,
                    [], None, str(exc),
                    _total_input, _total_output, _overflow_prunes,
                    _exec_retry_count, _failover_used, _bad_tool_streak,
                    0, len(executor_msgs), active_skills,
                )
                yield "data: [DONE]\n\n"
                return

        if exec_turn is None:
            break
        exec_asst = provider.build_assistant_message(exec_turn["raw_content"])
        if isinstance(exec_asst, list):
            executor_msgs.extend(exec_asst)
        else:
            executor_msgs.append(exec_asst)
        if exec_turn["stop_reason"] != "tool_use":
            break
        if not _budget_ok():
            yield f"data: {json.dumps({'status': '\u26a0\ufe0f Token budget reached -- partial result'})}\n\n"
            break

        tool_calls = exec_turn["tool_calls"]
        event_queue = asyncio.Queue()
        gather_task = asyncio.create_task(_run_all_into_queue(tool_calls, event_queue))
        results = []
        try:
            while True:
                evt = await event_queue.get()
                if evt is _SENTINEL:
                    break
                if evt["kind"] == "tools_granted":
                    _grant_tools(available_tools, required_tool_names, evt["names"])
                else:
                    _card_sse = _tool_event_sse(evt)
                    if _card_sse:
                        yield _card_sse
            results = await gather_task
        finally:
            if not gather_task.done():
                gather_task.cancel()
        _terminal_failure = _terminal_tool_failure(results)
        if _terminal_failure:
            _flag_turn_error(task_id)
            yield f"data: {json.dumps({'text': _terminal_failure['user_message']})}\n\n"
            yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
            await _log_turn_end_safe(
                turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
                type(provider).__name__, "terminal_tool", exec_turn["stop_reason"] if exec_turn else None,
                _summarize_tool_calls(tool_calls, results),
                str(results[0].get("error", "")) if results and isinstance(results[0], dict) else None, None,
                _total_input, _total_output, _overflow_prunes,
                _exec_retry_count, _failover_used, _bad_tool_streak,
                0, len(executor_msgs), active_skills,
            )
            yield "data: [DONE]\n\n"
            return
        exec_tool_msg = provider.build_tool_result_message(tool_calls, results)
        if isinstance(exec_tool_msg, list):
            executor_msgs.extend(exec_tool_msg)
        else:
            executor_msgs.append(exec_tool_msg)

        # Circuit breaker: abort if the model keeps producing non-retryable tool errors
        all_non_retryable = results and all(_is_non_retryable_tool_error(r) for r in results)
        if all_non_retryable:
            _bad_tool_streak += 1
            _last_rejections = rejection_summaries(tool_calls, results)
            if _bad_tool_streak >= _MAX_BAD_TOOL_RETRIES:
                yield stalled_chunk(_last_rejections)
                yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
                await _log_turn_end_safe(
                    turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
                    type(provider).__name__, "circuit_breaker", exec_turn["stop_reason"] if exec_turn else None,
                    _summarize_tool_calls(tool_calls, results),
                    str(results[0].get("error", "")) if results and isinstance(results[0], dict) else None, None,
                    _total_input, _total_output, _overflow_prunes,
                    _exec_retry_count, _failover_used, _bad_tool_streak,
                    0, len(executor_msgs), active_skills,
                )
                yield "data: [DONE]\n\n"
                return
        else:
            _bad_tool_streak = 0

        # Telemetry: log this intermediate executor turn (tool round completed)
        await _log_turn_end_safe(
            turn_telemetry.new_turn_id(), context_id, task_id, _iter, "executor", model,
            type(provider).__name__, "tool_round", exec_turn["stop_reason"] if exec_turn else None,
            _summarize_tool_calls(tool_calls, results),
            str(results[0].get("error", "")) if results and isinstance(results[0], dict) and results[0].get("error") else None, None,
            _total_input, _total_output, _overflow_prunes,
            _exec_retry_count, _failover_used, _bad_tool_streak,
            0, len(executor_msgs), active_skills,
        )
    else:
        # for-loop completed without break — executor exhausted its iterations
        yield f"data: {json.dumps({'exhausted': True, 'iterations': MAX_ITERATIONS, 'message': f'Gator hit its {MAX_ITERATIONS}-step limit before finishing. Click Continue to pick up where it left off.'})}\n\n"
        yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
        await _log_turn_end_safe(
            turn_telemetry.new_turn_id(), context_id, task_id, MAX_ITERATIONS - 1, "executor", model,
            type(provider).__name__, "max_iterations", None,
            [], None, None,
            _total_input, _total_output, 0,
            0, _failover_used, _bad_tool_streak,
            0, len(executor_msgs), active_skills,
        )
        yield "data: [DONE]\n\n"
        return

    if not _budget_ok():
        yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
        await _log_turn_end_safe(
            turn_telemetry.new_turn_id(), context_id, task_id, 0, "executor", model,
            type(provider).__name__, "budget_exceeded", None,
            [], None, None,
            _total_input, _total_output, 0,
            0, _failover_used, _bad_tool_streak,
            0, len(executor_msgs), active_skills,
        )
        yield "data: [DONE]\n\n"
        return

    # ── Verifier ──────────────────────────────────────────────────
    yield f"data: {json.dumps({'status': '\u2713 Checking...'})}\n\n"
    original = msgs[-1]["content"] if msgs else ""
    verifier_msgs = [{"role": "user", "content": f"Original: {original}\n\nDraft:\n{draft_text}\n\nVerify and finalise."}]

    for _retry in range(3):  # 0,1,2 -- max 2 retries
        verif_text = ""
        try:
            async for event in provider.stream_turn(model, system + _VERIFIER_SUFFIX, verifier_msgs, []):
                if event["type"] == "text_delta":
                    verif_text += event["text"]
                elif event["type"] == "thinking_delta":
                    yield f"data: {json.dumps({'thinking': event['text'], 'agent': 'verifier'})}\n\n"
                elif event["type"] in _TOOL_CALL_FORWARD_TYPES:
                    yield _forward_tool_call_event(event)
                elif event["type"] == "done":
                    _u = event.get("usage", {})
                    _total_input += _u.get("input_tokens", 0)
                    _total_output += _u.get("output_tokens", 0)
                    _log.info("[tokens] VERIFIER: in=%d out=%d TOTAL=%d",
                              _u.get("input_tokens", 0), _u.get("output_tokens", 0),
                              _total_input + _total_output)
        except TimeoutError as _verif_exc:
            _log.warning("[verifier] stream stalled: %s — falling back to draft_text", _verif_exc)
        except Exception as _verif_exc:
            _log.warning("[verifier] streaming failed: %s — falling back to draft_text", _verif_exc)

        if not verif_text and not draft_text:
            _flag_turn_error(task_id)
            yield f"data: {json.dumps({'stalled': True, 'message': 'Gator completed the task but could not produce a final answer — the verifier and executor both returned empty. Click Continue to retry.'})}\n\n"
            break
        if verif_text.startswith("RETRY:") and _retry < 2:
            note = verif_text[len("RETRY:"):].strip()
            improved = ""
            try:
                async for event in provider.stream_turn(
                    model, system + _EXECUTOR_SUFFIX,
                    executor_msgs + [{"role": "user", "content": f"Improve answer. Missing: {note}"}], [],
                ):
                    if event["type"] == "text_delta":
                        improved += event["text"]
                    elif event["type"] in _TOOL_CALL_FORWARD_TYPES:
                        yield _forward_tool_call_event(event)
                    elif event["type"] == "done":
                        _u = event.get("usage", {})
                        _total_input += _u.get("input_tokens", 0)
                        _total_output += _u.get("output_tokens", 0)
            except Exception as _imp_exc:
                _log.warning("[verifier] improve call failed: %s", _imp_exc)
            if improved:
                draft_text = improved
            verifier_msgs = [{"role": "user", "content": f"Original: {original}\n\nImproved draft:\n{draft_text}\n\nVerify again."}]
        else:
            final = (verif_text if verif_text and not verif_text.startswith("RETRY:") else draft_text)
            yield f"data: {json.dumps({'phase': 'final'})}\n\n"
            for ch in _chunk_text(final):
                yield f"data: {json.dumps({'token': ch})}\n\n"
            break

    yield f"data: {json.dumps({'usage': {'input_tokens': _total_input, 'output_tokens': _total_output}})}\n\n"
    await _log_turn_end_safe(
        turn_telemetry.new_turn_id(), context_id, task_id, 0, "verifier", model,
        type(provider).__name__, "end_turn", None,
        [], None, None,
        _total_input, _total_output, 0,
        0, _failover_used, 0,
        0, len(msgs), active_skills,
    )
    yield "data: [DONE]\n\n"
