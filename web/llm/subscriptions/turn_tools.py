"""The tool runner a subscription provider calls back into while its own stream is still running."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

ToolRunner = Callable[[str, dict], Awaitable[dict]]


@dataclass(frozen=True)
class TurnTools:
    run: ToolRunner
    events: asyncio.Queue


current: contextvars.ContextVar[TurnTools | None] = contextvars.ContextVar("subscription_turn_tools", default=None)
