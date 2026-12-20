"""What the user and the administrator allow. The admin policy always wins."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import agent_suspend
from sandbox import policy

logger = logging.getLogger(__name__)

SAVE_TRIES = 3
SAVE_RETRY_SECONDS = 0.1
_PTY_ID = re.compile(r'"(pty:[^"\\]*)(?:"|$)')

_lock = threading.Lock()


def settings_file() -> Path:
    return agent_suspend.STATE_FILE.parent / "relay" / "settings.json"


def _read() -> dict | None:
    """No file yet means the defaults. A file that is there but does not parse returns None. A read
    that fails raises, so a write never treats a file it could not read as damaged."""
    try:
        text = settings_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError:
        return None
    try:
        found = json.loads(text)
    except ValueError:
        return None
    if not isinstance(found, dict):
        return None
    opted = found.get("opted_out", [])
    for key in ("agent_messaging", "self_chat_autosend"):
        if key in found and not isinstance(found[key], bool):
            return None
    if not isinstance(opted, list) or not all(isinstance(e, str) for e in opted):
        return None
    return found


def readable() -> bool:
    try:
        _read()
    except OSError:
        return False
    return True


def _load() -> dict | None:
    """For reads: a file that cannot be read or trusted returns None, and callers deny."""
    try:
        return _read()
    except OSError:
        return None


def _salvage() -> dict:
    """What a damaged file still tells us for certain: the agents the user opted out. Bytes that
    are not UTF-8 are replaced, and a file that no longer parses is read for its "pty:" ids, so a
    repair never drops an opt-out."""
    text = settings_file().read_bytes().decode("utf-8", errors="replace")
    try:
        found = json.loads(text)
    except ValueError:
        kept = sorted(set(_PTY_ID.findall(text)))
        return {"opted_out": kept} if kept else {}
    opted = found.get("opted_out") if isinstance(found, dict) else None
    if isinstance(opted, str):
        opted = [opted]
    kept = sorted({e for e in opted if isinstance(e, str)}) if isinstance(opted, list) else []
    return {"opted_out": kept} if kept else {}


def _keep_untrusted_copy() -> None:
    """Before a repair overwrites an untrusted file, keep its bytes beside it for the user to read."""
    path = settings_file()
    if path.exists():
        shutil.copyfile(path, path.with_name(f"{path.name}.untrusted-{uuid.uuid4().hex}"))


def _save_settings(data: dict) -> None:
    """Raises when the file cannot be written, so a change that did not stick is never reported
    as done. A Windows replace can fail while a scanner holds the old file; two short retries cover it."""
    for attempt in range(SAVE_TRIES):
        try:
            agent_suspend._write_atomic(settings_file(), json.dumps(data))
            return
        except OSError:
            if attempt == SAVE_TRIES - 1:
                logger.warning("could not save the relay settings", exc_info=True)
                raise
            time.sleep(SAVE_RETRY_SECONDS)


def admin_allows_messaging() -> bool:
    return policy.load_policy().agent_messaging == "allow"


def user_allows_messaging() -> bool:
    data = _load()
    return data is not None and data.get("agent_messaging", True) is not False


def messaging_allowed() -> bool:
    return admin_allows_messaging() and user_allows_messaging()


def set_user_messaging(enabled: bool) -> None:
    """The user's own switch: it also repairs a file that could not be trusted."""
    with _lock:
        data = _read()
        if data is None:
            _keep_untrusted_copy()
            data = _salvage()
        data["agent_messaging"] = bool(enabled)
        _save_settings(data)


def admin_allows_self_chat_autosend() -> bool:
    return policy.load_policy().self_chat_autosend == "allow"


def user_allows_self_chat_autosend() -> bool:
    data = _load()
    return data is not None and data.get("self_chat_autosend", False) is True


def self_chat_autosend_allowed() -> bool:
    """True only when the administrator and the user both allow posting to the user's own
    Teams/Slack self-chat. Off by default. Anything else stays draft-only."""
    return admin_allows_self_chat_autosend() and user_allows_self_chat_autosend()


def set_user_self_chat_autosend(enabled: bool) -> None:
    with _lock:
        data = _read()
        if data is None:
            _keep_untrusted_copy()
            data = {**_salvage(), "agent_messaging": False}
        data["self_chat_autosend"] = bool(enabled)
        _save_settings(data)


def opted_out(endpoint_id: str) -> bool:
    data = _load()
    return data is None or endpoint_id in data.get("opted_out", [])


def set_opted_out(endpoint_id: str, value: bool) -> None:
    with _lock:
        data = _read()
        if data is None:
            _keep_untrusted_copy()
            data = {**_salvage(), "agent_messaging": False}
        opted = set(data.get("opted_out", []))
        opted.add(endpoint_id) if value else opted.discard(endpoint_id)
        data["opted_out"] = sorted(opted)
        _save_settings(data)
