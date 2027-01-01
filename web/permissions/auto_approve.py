"""Auto-approve: which approval cards may count down and press their own Allow button.

Nothing here approves anything. The server marks a card with a countdown; the chat page, when that chat is in Auto
approve, clicks it. A chat with no page to draw the card (scheduled and background runs, phone chats) waits as before.

KINDS is the whole list of what a card can ask for. Each entry is Ask or Allow; the user can change the unlocked
ones. Anything not listed asks, so a new kind of approval needs an entry here before it can ever count down.
Locked entries can each send a message or leave the sandbox.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

import secure_store
from sandbox import sandbox_level
from sandbox.policy import load_policy

from . import actions

ASK = "ask"
ALLOW = "allow"

_NAME = "permissions/auto-approve"
_VERSION = 1
SECONDS = 5
_LOCK = threading.Lock()
_log = logging.getLogger(__name__)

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
    Kind("schedule", "Schedule tasks", "They run later, while you are away."),
    Kind("messages", "Sending messages and invites", locked=True),
    Kind("jira", "Jira changes", locked=True),
    Kind("notifying", "GitHub and Confluence changes", locked=True),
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
            if not secure_store.exists(_NAME):
                return {}
            _log.warning("auto-approve settings are stored but not valid JSON; everything asks")
            return None
    except Exception as exc:
        _log.warning("auto-approve settings unreadable (%s); everything asks", type(exc).__name__)
        return None
    if not isinstance(data, dict) or data.get("version") != _VERSION or not isinstance(data.get("settings"), dict):
        _log.warning("auto-approve settings have an unknown shape or version; everything asks")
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


def end_for_tab(context_id: str) -> None:
    _read_private.discard(context_id)


def note_private_read(context_id: str | None) -> None:
    """Recorded in every mode: the chat can be switched to Auto approve after the read."""
    if context_id:
        _read_private.add(context_id)


def has_read_private(context_id: str | None) -> bool:
    return context_id in _read_private


def _sandbox_on() -> bool:
    return sandbox_level() == "enforced"


# Reads and sandbox runners are approved for the tab, or every further call would wait the countdown again.
# Anything that changes something is approved once.
_FOR_THE_TAB = frozenset({"read", "python", "shell", "failover"})


def countdown(context_id: str | None, kind_id: str | None, *, sends_out: bool = False) -> dict | None:
    """How a card of this kind may approve itself in this chat; None when it must wait.

    `sends_out`: the call hands its arguments to a connected (MCP) server.
    """
    if (not context_id or not available() or setting(kind_id) != ALLOW
            or still_asking(context_id, kind_id, sends_out=sends_out)):
        return None
    # A server lookup's result is private data, so a countdown may not cover the next one.
    for_tab = kind_id in _FOR_THE_TAB and not sends_out
    return {"seconds": SECONDS, "scope": "tab" if for_tab else "once"}


def card_fields(context_id, kind_id, label: str, timer: dict | None, note: str, call_id: str = "") -> dict:
    """What a card carries so the page can time it, or say why it will not."""
    fields = {}
    if timer:
        fields = {"countdown": timer, "auto_label": label}
    elif note:
        fields = {"auto_note": note}
    if call_id:
        fields["call_id"] = call_id
    return fields


def _could_leak(context_id: str | None, read_paths, hosts) -> bool:
    """Network access once private data is in reach: the same risk as opening a website."""
    return bool(hosts) and (bool(read_paths) or has_read_private(context_id))


def access_countdown(context_id: str | None, read_paths, hosts) -> dict | None:
    """countdown() for code asking for more folders or network."""
    return None if _could_leak(context_id, read_paths, hosts) else countdown(context_id, "access")


def access_note(context_id: str | None, read_paths, hosts) -> str:
    note = still_asking(context_id, "access")
    if note or not (context_id and available() and _could_leak(context_id, read_paths, hosts)):
        return note
    return _PRIVATE_DATA_NOTE if has_read_private(context_id) else _FILES_AND_NETWORK_NOTE


# Tools whose result holds nothing of the user's. Anything else counts as private data, so a new tool fails safe.
_NO_PRIVATE_DATA = frozenset({"fetch_webpage", "web_search", "read_skill", "request_skill", "ask_user",
                              "list_schedules", "mcp_connection_status", "schedule_task"})


# The tools whose gate answers with a card instead of running.
_SANDBOX_TOOLS = frozenset({"run_python", "run_shell", "run_on_host", "file_upload"})


def note_tool_result(context_id: str | None, tool_name: str, result=None) -> None:
    only_asked = tool_name in _SANDBOX_TOOLS and isinstance(result, dict) and "_sandbox_approval" in result
    if tool_name not in _NO_PRIVATE_DATA and not only_asked:
        note_private_read(context_id)


def no_longer_covers(context_id: str | None, request) -> bool:
    """A countdown's sandbox approval for network, unused while the chat has since read private data."""
    return request.by_countdown and _could_leak(context_id, (), request.network_hosts)


_PRIVATE_DATA_NOTE = ("No countdown: this chat has read your private data, "
                      "and a website could receive it.")
_FILES_AND_NETWORK_NOTE = "No countdown: this code gets your files and the network together."
_PRIVATE_SERVER_NOTE = ("No countdown: this chat has read your private data, "
                        "and this server could receive it.")
_PRIVATE_TASK_NOTE = ("No countdown: this chat has read your private data, "
                      "and a scheduled task could send it on.")


def still_asking(context_id: str | None, kind_id: str | None, *, sends_out: bool = False) -> str:
    """Why a card has no countdown; "" when there is nothing to explain."""
    kind = _BY_ID.get(kind_id)
    if not context_id or not available() or kind is None or kind.locked:
        return ""
    if setting(kind_id) == ASK:
        return "No countdown: your list says Ask for this."
    if kind_id == "websites" and has_read_private(context_id):
        return _PRIVATE_DATA_NOTE
    if sends_out and kind_id == "read" and has_read_private(context_id):
        return _PRIVATE_SERVER_NOTE
    if kind_id == "schedule" and has_read_private(context_id):
        return _PRIVATE_TASK_NOTE
    if kind_id in ("python", "shell") and not _sandbox_on():
        return "No countdown: the code sandbox is off."
    return ""


_SOURCE_WORDS = {"read": "read", "private": "private change", "shared": "change", "each_time": "change",
                 "notifying": "change"}


def source_label(label: str, kind_id: str | None) -> str:
    word = _SOURCE_WORDS.get(kind_id)
    return f"{label} ({word})" if word else label


def _reset() -> None:
    _read_private.clear()
