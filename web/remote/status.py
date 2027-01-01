"""What the Remote control switch shows, and the rules for starting and stopping the window."""

from __future__ import annotations

import time
from typing import Callable

from config import load_config
from relay import settings as relay_settings
from remote.master import CHANNELS, WARN_SECONDS, Master
from remote.settings import SWITCH_KEYS
from remote.state import State

WARN_HOUR_SECONDS = 3600.0
RECENT_POLL_SECONDS = 30.0
REASONS = {
    "not_set_up": "Turn on Teams or Slack in Settings first.",
    "replies_blocked_admin": "Your administrator has switched off replies to your own chat, so remote control cannot answer you.",
    "replies_off": "Replies to your own chat are off. Turn them on in Settings first.",
    "stopped_from_chat": "You stopped remote control from chat.",
    "off": "Remote control is not turned on. Arm it in Settings.",
    "expiring": "The time is up. Stopping your remote sessions.",
    "expired": "Remote control reached its 12 hour limit and turned off.",
}


def _enabled_channels(config: dict) -> list[str]:
    return [name for name, key in zip(CHANNELS, SWITCH_KEYS) if config.get(key)]


def blocker(config: dict | None = None) -> str | None:
    """Why remote control cannot start now, as a state name, or None."""
    config = load_config() if config is None else config
    if not _enabled_channels(config):
        return "not_set_up"
    if not relay_settings.admin_allows_self_chat_autosend():
        return "replies_blocked_admin"
    if not relay_settings.user_allows_self_chat_autosend():
        return "replies_off"
    return None


def reason(state: str) -> str | None:
    return REASONS.get(state)


def _link(state: State, channel: str, armed_at: float | None, now: float) -> str:
    """Whether the chat can reach this computer: a failure wins, and "ok" needs a poll that worked in this window
    or in the last few seconds before it, since the chats are also polled while the window is closed."""
    down = state.channel_value(channel, "connection")
    if down:
        return "signed_out" if down.get("signed_out") else "unreachable"
    if armed_at is not None and state.channel_value(channel, "connected") == armed_at:
        return "ok"
    polled = state.channel_value(channel, "polled_at")
    if polled is not None and now - polled <= RECENT_POLL_SECONDS:
        return "ok"
    return "checking"


def _down_reason(armed: list[dict], down: list[dict]) -> str:
    """Our words, never the provider's."""
    if len(down) == len(armed):
        return "Messages from chat are not reaching this computer."
    said = [
        f"{c['name'].title()} is signed out." if c["link"] == "signed_out" else f"Gator can't reach {c['name'].title()}."
        for c in down
    ]
    said += [f"{c['name'].title()} still works." for c in armed if c["link"] == "ok"]
    return " ".join(said)


def compute(state: State, clock: Callable[[], float] = time.time, config: dict | None = None) -> dict:
    config = load_config() if config is None else config
    master = Master(state, clock)
    record = master.record()
    enabled = _enabled_channels(config)
    window = master.active()
    blocked = blocker(config)
    now = clock()
    channels = [
        {
            "name": name,
            "enabled": name in enabled,
            "armed": window and name in enabled and not state.disarmed(name),
            "link": _link(state, name, record["armed_at"] if window else None, now),
        }
        for name in CHANNELS
    ]
    if record is not None and not window:
        pending = any(state.channel_value(name, "expiry_handled") != record["deadline"] for name in enabled)
        name = "expiring" if pending else "expired"
    elif window:
        remaining = master.remaining()
        if blocked in ("replies_blocked_admin", "replies_off"):
            name = blocked
        elif not any(c["armed"] for c in channels):
            name = "stopped_from_chat" if enabled else "not_set_up"
        elif remaining <= WARN_SECONDS:
            name = "warn_15m"
        elif remaining <= WARN_HOUR_SECONDS:
            name = "warn_1h"
        else:
            name = "on"
    else:
        name = blocked or "off"
    text = reason(name)
    if name in ("on", "warn_1h", "warn_15m"):
        armed = [c for c in channels if c["armed"]]
        down = [c for c in armed if c["link"] in ("signed_out", "unreachable")]
        if down:
            name, text = "connection_failed", _down_reason(armed, down)
    return {
        "state": name,
        "reason": text,
        "blocked_by": blocked,
        "channels": channels,
        "armed_at": record["armed_at"] if window else None,
        "expires_at": record["deadline"] if record is not None else None,
        "now": now,
    }


def _end_away_list(state: State) -> None:
    from remote import away

    away.clear(state)


def arm(state: State, clock: Callable[[], float] = time.time) -> str | None:
    """Starts the window. Returns the state that refused it, or None when it is running."""
    blocked = blocker()
    if blocked:
        return blocked
    if not Master(state, clock).active():
        _end_away_list(state)
    Master(state, clock).arm()
    return None


def restart(state: State, clock: Callable[[], float] = time.time) -> str | None:
    """Gives the window a fresh 12 hours. Returns the state that refused it, leaving the current
    window as it is, or None when the new window is running."""
    blocked = blocker()
    if blocked:
        return blocked
    if not Master(state, clock).active():
        _end_away_list(state)
    Master(state, clock).restart()
    return None


def disarm(state: State, clock: Callable[[], float] = time.time) -> None:
    Master(state, clock).disarm()
    _end_away_list(state)
