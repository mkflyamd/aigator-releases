"""Auto-approve: a per-chat switch that answers some approval cards with "allow once".

KINDS is the whole list of what a card can ask for. Each entry is Ask or Allow while the switch is on; the user can
change the unlocked ones. Anything not listed asks, so a new kind of approval needs an entry here before the switch
can ever skip it. Locked entries can each send a message or leave the sandbox.
"""
from __future__ import annotations

import contextvars
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass

import secure_store
from sandbox import sandbox_level
from sandbox.policy import load_policy

from . import actions

ASK = "ask"
ALLOW = "allow"

_NAME = "permissions/auto-approve"
_VERSION = 1
_LOCK = threading.Lock()
_log = logging.getLogger(__name__)

_used: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("auto_approved", default=None)

_on: set[str] = set()
_read_private: set[str] = set()


@dataclass(frozen=True)
class Kind:
    id: str
    label: str
    description: str = ""
    default: str = ASK
    locked: bool = False


KINDS = (
    Kind("read", "Look things up in your apps", "Search and read mail, files, tickets and pages.", ALLOW),
    Kind("private", "Change things only you see", "Your own drafts, notes and files.", ALLOW),
    Kind("websites", "Open websites", "Still asks after the chat has read private data.", ALLOW),
    Kind("python", "Run Python in the sandbox", "Asks if the sandbox is off.", ALLOW),
    Kind("shell", "Run commands in the sandbox", "Asks if the sandbox is off.", ALLOW),
    Kind("failover", "Switch models if one fails", "Finishes the reply with another model.", ALLOW),
    Kind("shared", "Change shared pages and files", "Others see it. Includes shared-folder uploads."),
    Kind("access", "Give code more folders or network", "More than the sandbox normally has."),
    Kind("each_time", "Changes that can't be undone", "Such as deleting for good. Asks even if other rows allow it."),
    Kind("notifying", "GitHub and Confluence changes", "Includes comments. People watching are notified."),
    Kind("schedule", "Schedule tasks", "They run later, while you are away."),
    Kind("messages", "Sending messages and invites", locked=True),
    Kind("jira", "Jira changes", locked=True),
    Kind("mcp_other", "Connected tools that may send", locked=True),
    Kind("browser", "Controlling the browser", locked=True),
    Kind("host", "Running outside the sandbox", locked=True),
    Kind("setup", "Connecting servers and extensions", locked=True),
)
_BY_ID = {kind.id: kind for kind in KINDS}

_CATEGORY_KINDS = {
    "web": "websites",
    "browser": "browser",
    "schedule_task": "schedule",
    "failover": "failover",
    "capability:code_runner": "python",
    "capability:shell_runner": "shell",
    "sandbox:shell": "access",
    "sandbox:python": "access",
}
RUNNER_LABELS = {"code_runner": "Python", "shell_runner": "Shell commands"}
_ACTION_KINDS = {actions.READ: "read", actions.WRITE_PRIVATE: "private", actions.WRITE_PUBLIC: "shared"}

# The tools that raise a card on every call. Listed one by one so that a new one asks until it is added.
EACH_CALL_KINDS = {
    **dict.fromkeys(("add_calendar_attendees", "update_calendar_event", "delete_calendar_event",
                     "respond_calendar_event", "create_ooo_event"), "messages"),
    **dict.fromkeys(("delete_contact", "file_transfer", "move_onedrive_file", "copy_onedrive_file"), "each_time"),
    # These notify the people who watch the issue or page.
    **dict.fromkeys(("github_create_issue", "github_add_issue_comment", "github_gh",
                     "create_confluence_page", "patch_confluence_page", "update_confluence_page"), "notifying"),
}


def kind_for_category(category_id: str) -> str | None:
    kind = _CATEGORY_KINDS.get(category_id)
    if kind:
        return kind
    if category_id.startswith(("data:", "mcp:")):
        return _ACTION_KINDS.get(category_id.rpartition(":")[2])
    return None


def kind_for_source(source, tool_name: str) -> str | None:
    """The list entry for a data_sources card, or None when the call is not in the list."""
    import data_sources

    if source.key.startswith("web:"):
        return "websites"
    if tool_name in data_sources.PER_CALL_TOOLS:
        return "setup"
    if not source.per_call:
        return kind_for_category(source.key)
    if source.key.startswith("mcp:"):
        return "mcp_other"
    return EACH_CALL_KINDS.get(tool_name)


def _stored() -> dict | None:
    """The user's changes; None when the store cannot be read."""
    try:
        data = secure_store.get_json(_NAME)
        if data is None:
            return None if secure_store.exists(_NAME) else {}
    except Exception as exc:
        _log.warning("auto-approve settings unreadable (%s); everything asks", type(exc).__name__)
        return None
    if not isinstance(data, dict) or data.get("version") != _VERSION or not isinstance(data.get("settings"), dict):
        return None
    return data["settings"]


def editable() -> bool:
    return load_policy().persistent_permissions != "deny"


def setting(kind_id: str | None) -> str:
    kind = _BY_ID.get(kind_id)
    if kind is None or kind.locked:
        return ASK
    stored = _stored()
    if stored is None:
        return ASK
    value = stored.get(kind.id)
    if value == ASK:
        return ASK
    # An admin lock drops what the user loosened and keeps what they tightened.
    return ALLOW if value == ALLOW and editable() else kind.default


def set_setting(kind_id: str, value: str) -> None:
    kind = _BY_ID.get(kind_id)
    if kind is None or kind.locked or value not in (ASK, ALLOW):
        raise ValueError("this entry cannot be changed")
    if not editable():
        raise ValueError("your administrator has locked this list")
    with _LOCK:
        stored = _stored()
        if stored is None:
            raise RuntimeError("auto-approve settings are unreadable; not overwriting them")
        secure_store.set_json(_NAME, {"version": _VERSION, "settings": {**stored, kind.id: value}})


def reset_settings() -> None:
    """Back to the defaults; also the way out of an unreadable list."""
    if not editable():
        raise ValueError("your administrator has locked this list")
    with _LOCK:
        secure_store.set_json(_NAME, {"version": _VERSION, "settings": {}})


def is_editable_kind(kind_id: str) -> bool:
    return kind_id in _BY_ID and not _BY_ID[kind_id].locked


def available() -> bool:
    return load_policy().auto_approve != "deny"


def turn_on(context_id: str | None) -> None:
    if not context_id:
        raise ValueError("auto-approve is for a chat tab")
    if not available():
        raise ValueError("your administrator has turned off auto-approve")
    _on.add(context_id)
    _log.info("auto-approve on context=%s", context_id)


def turn_off(context_id: str) -> None:
    if context_id in _on:
        _on.discard(context_id)
        _log.info("auto-approve off context=%s", context_id)


def is_on(context_id: str | None) -> bool:
    return context_id in _on and available()


def chats_on() -> list[str]:
    return sorted(_on) if available() else []


def end_for_tab(context_id: str) -> None:
    turn_off(context_id)
    _read_private.discard(context_id)


def note_private_read(context_id: str | None) -> None:
    """Recorded whether or not the switch is on: it can be turned on after the read."""
    if context_id:
        _read_private.add(context_id)


def has_read_private(context_id: str | None) -> bool:
    return context_id in _read_private


def _sandbox_on() -> bool:
    return sandbox_level() == "enforced"


def covers(context_id: str | None, kind_id: str | None) -> bool:
    """True when a card of this kind may be answered for the user in this chat."""
    if not is_on(context_id) or setting(kind_id) != ALLOW:
        return False
    if kind_id == "websites" and has_read_private(context_id):
        return False
    if kind_id in ("python", "shell") and not _sandbox_on():
        return False
    return True


@contextmanager
def collecting():
    """The labels of what was answered for the user while one tool call ran."""
    used: list[str] = []
    token = _used.set(used)
    try:
        yield used
    finally:
        _used.reset(token)


def record(label: str) -> None:
    used = _used.get()
    if used is not None and label not in used:
        used.append(label)


def answer(context_id: str | None, kind_id: str | None, label: str) -> bool:
    """covers(), and the answer is recorded."""
    if not covers(context_id, kind_id):
        return False
    record(label)
    return True


def _could_leak(context_id: str | None, read_paths, hosts) -> bool:
    """Network access once private data is in reach: the same risk as opening a website."""
    return bool(hosts) and (bool(read_paths) or has_read_private(context_id))


def answer_access(context_id: str | None, read_paths, hosts) -> bool:
    """answer() for code asking for more folders or network."""
    return not _could_leak(context_id, read_paths, hosts) and answer(context_id, "access", "Extra folders or network")


def access_note(context_id: str | None, read_paths, hosts) -> str:
    note = still_asking(context_id, "access")
    if note or not (is_on(context_id) and _could_leak(context_id, read_paths, hosts)):
        return note
    return _PRIVATE_DATA_NOTE


# Tools whose result holds nothing of the user's. Anything else counts as private data, so a new tool fails safe.
_NO_PRIVATE_DATA = frozenset({"fetch_webpage", "web_search", "read_skill", "request_skill", "ask_user",
                              "list_schedules", "mcp_connection_status", "schedule_task"})


def note_tool_result(context_id: str | None, tool_name: str) -> None:
    if tool_name not in _NO_PRIVATE_DATA:
        note_private_read(context_id)


_PRIVATE_DATA_NOTE = ("Still asking with auto-approve on: this chat has read your private data, "
                      "and a website could receive it.")


def still_asking(context_id: str | None, kind_id: str | None) -> str:
    """Why a card is shown although the switch is on; "" when there is nothing to explain."""
    kind = _BY_ID.get(kind_id)
    if not is_on(context_id) or kind is None or kind.locked:
        return ""
    if setting(kind_id) == ASK:
        return "Still asking: your auto-approve list says Ask for this."
    if kind_id == "websites" and has_read_private(context_id):
        return _PRIVATE_DATA_NOTE
    if kind_id in ("python", "shell") and not _sandbox_on():
        return "Still asking with auto-approve on: the code sandbox is off."
    return ""


_SOURCE_WORDS = {"read": "read", "private": "private change", "shared": "change", "each_time": "change",
                 "notifying": "change"}


def source_label(label: str, kind_id: str | None) -> str:
    word = _SOURCE_WORDS.get(kind_id)
    return f"{label} ({word})" if word else label


def _reset() -> None:
    _on.clear()
    _read_private.clear()
