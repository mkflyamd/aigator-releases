"""Admin policy for skill sharing: sharing-policy.json, next to sandbox-policy.json and trusted the same way.

Missing file: every implemented provider, audiences up to "organization", public off, any owner.
Present but unreadable, invalid or (POSIX) not root-owned: fail closed, so nothing is shared or installed.
"""

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path

from sandbox import policy as sandbox_policy

from .errors import ShareError

_log = logging.getLogger(__name__)

PROVIDERS = ("github", "onedrive")
AUDIENCES = ("private", "people", "organization", "public")
_KEYS = {"allowed_providers", "max_audience", "allowed_owners"}
_LOCK = threading.Lock()
_CACHE: tuple[tuple, "SharingPolicy"] | None = None
_LOGGED: set[str] = set()


@dataclass(frozen=True)
class SharingPolicy:
    allowed_providers: tuple[str, ...] = PROVIDERS
    max_audience: str = "organization"
    allowed_owners: tuple[str, ...] | None = None

    def allows_provider(self, kind: str) -> bool:
        return kind in self.allowed_providers

    def allows_audience(self, scope: str) -> bool:
        return scope in AUDIENCES and AUDIENCES.index(scope) <= AUDIENCES.index(self.max_audience)

    def allows_owner(self, owner_id: str) -> bool:
        return self.allowed_owners is None or owner_id in self.allowed_owners


DEFAULT_POLICY = SharingPolicy()
FAIL_CLOSED_POLICY = SharingPolicy(allowed_providers=(), max_audience="private", allowed_owners=())


def policy_path() -> Path:
    return sandbox_policy.policy_path().with_name("sharing-policy.json")


def parse_policy(text: str) -> SharingPolicy:
    """Strict parse. Raises ValueError for anything but a known-good policy."""
    try:
        data = json.loads(text)
    except RecursionError as exc:
        raise ValueError("policy is nested too deeply") from exc
    if not isinstance(data, dict) or set(data) - _KEYS:
        raise ValueError("policy must be an object with known keys")
    values: dict = {}
    if "allowed_providers" in data:
        found = data["allowed_providers"]
        if not isinstance(found, list) or not all(isinstance(p, str) and p in PROVIDERS for p in found):
            raise ValueError("invalid value for allowed_providers")
        values["allowed_providers"] = tuple(found)
    if "max_audience" in data:
        if data["max_audience"] not in AUDIENCES:
            raise ValueError("invalid value for max_audience")
        values["max_audience"] = data["max_audience"]
    if "allowed_owners" in data:
        owners = data["allowed_owners"]
        if not isinstance(owners, list) or not all(isinstance(o, str) and o for o in owners):
            raise ValueError("invalid value for allowed_owners")
        values["allowed_owners"] = tuple(owners)
    return SharingPolicy(**values)


def _fail_closed(reason: str) -> SharingPolicy:
    if reason not in _LOGGED:
        _LOGGED.add(reason)
        _log.error("sharing policy file %s; failing closed (nothing is shared or installed)", reason)
    return FAIL_CLOSED_POLICY


def load_policy() -> SharingPolicy:
    global _CACHE
    path = policy_path()
    try:
        st = path.stat()
    except FileNotFoundError:
        return DEFAULT_POLICY
    except OSError as exc:
        return _fail_closed(f"is unreadable ({type(exc).__name__})")
    if sandbox_policy._is_posix() and not sandbox_policy._posix_owner_ok(st):
        return _fail_closed("is not root-owned or is group/world-writable")
    stamp = (str(path), st.st_mtime_ns, st.st_size)
    with _LOCK:
        if _CACHE is not None and _CACHE[0] == stamp:
            return _CACHE[1]
    try:
        loaded = parse_policy(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        return _fail_closed(f"is invalid ({type(exc).__name__})")
    with _LOCK:
        _CACHE = (stamp, loaded)
    return loaded


def _reset_cache() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None
    _LOGGED.clear()


def check_publish(kind: str, audience_scope: str) -> None:
    policy = load_policy()
    if not policy.allows_provider(kind):
        raise ShareError("policy_blocked", "Your organization's policy does not allow sharing skills through this service.")
    if not policy.allows_audience(audience_scope):
        raise ShareError("policy_blocked", "Your organization's policy does not allow sharing a skill with that audience.")


def check_install(kind: str, owner_id: str) -> None:
    policy = load_policy()
    if not policy.allows_provider(kind):
        raise ShareError("policy_blocked", "Your organization's policy does not allow installing skills shared through this service.")
    if not policy.allows_owner(owner_id):
        raise ShareError("policy_blocked", "Your organization's policy does not allow installing skills from this publisher.")
