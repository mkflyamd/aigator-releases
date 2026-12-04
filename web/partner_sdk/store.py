"""In-memory state for the partner SDK: pairing, grants, shelf, event fan-out."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Callable

SCOPES = ("rail", "context:read", "context:write", "apps:open")
PENDING_TTL_S = 120.0
MAX_ITEMS = 100


@dataclass(frozen=True)
class Grant:
    origin: str
    host_name: str
    scopes: tuple[str, ...]
    is_ui: bool = False


@dataclass
class _Pairing:
    id: str
    host_name: str
    origin: str
    created: float
    state: str = "pending"
    token: str | None = None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SdkStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self.reset()

    def reset(self):
        self._pairings: dict[str, _Pairing] = {}
        self._grants: dict[str, Grant] = {}
        self._items: list[dict] = []
        self._subscribers: set[asyncio.Queue] = set()
        self._commands: list[dict] = []
        self._host_window: int | None = None

    def _expired(self, p: _Pairing) -> bool:
        return self._clock() - p.created > PENDING_TTL_S

    def request_pairing(self, host_name: str, origin: str) -> str:
        for p in self._pairings.values():
            if p.origin == origin and p.state == "pending" and not self._expired(p):
                return p.id
        pid = uuid.uuid4().hex
        self._pairings[pid] = _Pairing(pid, host_name, origin, self._clock())
        return pid

    def pending_approvals(self) -> list[dict]:
        return [
            {"id": p.id, "host_name": p.host_name, "origin": p.origin}
            for p in self._pairings.values()
            if p.state == "pending" and not self._expired(p)
        ]

    def resolve(self, pairing_id: str, allow: bool) -> bool:
        p = self._pairings.get(pairing_id)
        if not p or p.state != "pending" or self._expired(p):
            return False
        if not allow:
            p.state = "denied"
            return True
        self.revoke_origin(p.origin)
        token = secrets.token_urlsafe(32)
        self._grants[_hash(token)] = Grant(p.origin, p.host_name, SCOPES)
        p.state, p.token = "approved", token
        return True

    def pairing_status(self, pairing_id: str, origin: str) -> dict:
        p = self._pairings.get(pairing_id)
        if not p or p.origin != origin:
            return {"state": "unknown"}
        if p.state == "pending":
            return {"state": "expired" if self._expired(p) else "pending"}
        if p.state == "denied":
            return {"state": "denied"}
        token, p.token = p.token, None
        if token is None:
            return {"state": "approved"}
        return {"state": "approved", "token": token, "scopes": list(SCOPES)}

    def authenticate(self, token: str, origin: str | None) -> Grant | None:
        grant = self._grants.get(_hash(token))
        if grant is None:
            return None
        if origin is not None and origin != grant.origin:
            return None
        return grant

    def is_paired_origin(self, origin: str) -> bool:
        return any(g.origin == origin for g in self._grants.values())

    def revoke_origin(self, origin: str):
        self._grants = {h: g for h, g in self._grants.items() if g.origin != origin}

    def items(self) -> list[dict]:
        return list(self._items)

    def add_item(self, label: str, url: str, source: str) -> dict:
        if len(self._items) >= MAX_ITEMS:
            raise ValueError("shelf full")
        item = {"id": uuid.uuid4().hex[:12], "label": label, "url": url, "source": source}
        self._items.append(item)
        self._publish({"type": "context", "action": "added", "item": item})
        return item

    def remove_item(self, item_id: str) -> bool:
        for item in self._items:
            if item["id"] == item_id:
                self._items.remove(item)
                self._publish({"type": "context", "action": "removed", "item": item})
                return True
        return False

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self._subscribers.discard(q)

    def _publish(self, event: dict):
        for q in self._subscribers:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def enqueue_shell_command(self, cmd: dict):
        self._commands.append(cmd)

    def drain_shell_commands(self) -> list[dict]:
        cmds, self._commands = self._commands, []
        return cmds

    def publish_layout(self, inset: int):
        self._publish({"type": "layout", "inset": inset})

    def hand_to_composer(self, label: str, url: str) -> dict:
        item = self.add_item(label, url, "user")
        self._publish({"type": "composer", "item": item})
        return item

    def set_host_window(self, hwnd: int | None):
        self._host_window = hwnd

    def host_window(self) -> int | None:
        return self._host_window


store = SdkStore()
