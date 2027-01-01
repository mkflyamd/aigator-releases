"""Durable approvals for actions a scheduled or background run was not allowed to take alone.

An unattended run cannot ask anyone, so a change that needs a person's approval (such as
moving a file into someone else's OneDrive) used to be refused and left to the model's final
text. Here the refused call is saved against its task instead, so the person can review it
later with one click. Nothing runs until they approve it, and only the small set of tools in
DEFERRABLE_TOOLS can be saved this way.
"""

import contextvars
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone

import aiosqlite

from config import TASKS_DB as DB_PATH

_log = logging.getLogger(__name__)

DEFERRABLE_TOOLS = frozenset({
    "file_transfer", "move_onedrive_file", "copy_onedrive_file",
    "create_confluence_page", "update_confluence_page", "patch_confluence_page",
    "file_upload", "update_pptx",
    "pptx_write_table_cell", "pptx_add_table_row", "pptx_replace_picture", "pptx_add_autoshape",
    "pptx_set_shape", "pptx_add_hyperlink", "pptx_apply_theme", "update_docx",
    "create_onenote_notebook", "create_onenote_section", "create_onenote_page", "update_onenote_page",
    "write_file", "edit_file", "append_file",
})
APPROVAL_TTL_SECONDS = 7 * 24 * 3600

PENDING = "pending"
RUNNING = "running"
APPROVED = "approved"
SKIPPED = "skipped"
FAILED = "failed"

current_task_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_task_id", default=None)
# Set by a workflow step, which must not count as done while one of its actions waits.
saved_in_step: contextvars.ContextVar[list | None] = contextvars.ContextVar("saved_in_step", default=None)

_DDL = """
CREATE TABLE IF NOT EXISTS task_approvals (
    approval_id TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    tool        TEXT NOT NULL,
    inputs      TEXT NOT NULL,
    details     TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    result      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (task_id, fingerprint)
)
"""

_INTERRUPTED = {
    "message": "Gator closed while this was running, so it may or may not have happened.",
    "unconfirmed": True,
}


class SourceUnreadable(Exception):
    """The file or page cannot be read right now, so it cannot be compared with what the user was shown."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expired(created_at: str) -> bool:
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() > APPROVAL_TTL_SECONDS


def _fingerprint(tool: str, inputs: dict) -> str:
    blob = json.dumps({"tool": tool, "inputs": inputs}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _public(row: dict) -> dict:
    return {
        "approval_id": row["approval_id"],
        "task_id": row["task_id"],
        "tool": row["tool"],
        "details": json.loads(row["details"]),
        "status": row["status"],
        "result": json.loads(row["result"]) if row["result"] else None,
        "expired": row["status"] == PENDING and _expired(row["created_at"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def init_table() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(_DDL)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_task_approvals_task_id ON task_approvals(task_id)")
        await db.execute(
            "UPDATE task_approvals SET status=?, result=?, updated_at=? WHERE status=?",
            (FAILED, json.dumps({"outcome": FAILED, **_INTERRUPTED}), _now(), RUNNING),
        )
        await db.commit()


def _name_of(item: dict, fallback: str) -> str:
    name = item.get("name") if isinstance(item, dict) and not item.get("error") else ""
    return name or fallback


def current_version(inputs: dict) -> dict | None:
    """The source file as it is now, or None when it cannot be read. Never raises."""
    try:
        from skills.onedrive.tools import _od_provider

        return _od_provider().version(
            {"drive_id": inputs["source_drive_id"], "item_id": inputs["source_item_id"]}
        )
    except Exception:
        _log.warning("could not read the source file", exc_info=True)
        return None


def _owner_of(drive_id: str, folder_id: str) -> str:
    try:
        from skills.onedrive.tools import _od_provider

        return _od_provider().owner_label(drive_id, folder_id)
    except Exception:
        return ""


def source_problem(row: dict) -> str:
    """Why a claimed call must not run: what it changes is no longer what the user was shown. "" when it is."""
    import page_approvals
    import shared_changes

    if row["tool"] in page_approvals.PAGE_TOOLS:
        return page_approvals.problem(row)
    if row["tool"] in shared_changes.TOOLS:
        return shared_changes.problem(row)
    saved = json.loads(row["details"]).get("source_version")
    if not saved or saved.get("missing"):
        return "Gator could not read this file when it saved the request, so nothing was done."
    now = current_version(row["inputs"])
    if now is None:
        raise SourceUnreadable()
    if now.get("missing"):
        return "The file has been moved or deleted since Gator saved this request, so nothing was done."
    if now != saved:
        return "The file has changed since Gator saved this request, so nothing was done."
    return ""


def as_transfer(tool: str, inputs: dict) -> tuple[str, dict]:
    """The call an approval runs: always a copy, so one click never takes a file away from anyone.

    A requested move is saved as a copy too. The older move and copy tools become file_transfer
    because their move cannot cross drives.
    """
    inputs = inputs if isinstance(inputs, dict) else {}
    keys = ("source_drive_id", "source_item_id", "dest_drive_id", "dest_folder_id", "new_name")
    call = {k: inputs[k] for k in keys if k in inputs}
    call["mode"] = "copy"
    return "file_transfer", call


def _plain(name: str) -> str:
    """A name from the server without control or direction-override characters."""
    from data_sources import _CONTROL_CHARS

    return _CONTROL_CHARS.sub("", str(name))


def has_hidden_characters(name: str) -> bool:
    """True when the card would show a different name from the one the call uses."""
    return _plain(name) != str(name)


def describe_call(tool: str, inputs: dict) -> dict:
    """What the review card shows, and what the file looked like then. Never raises."""
    inputs = inputs if isinstance(inputs, dict) else {}
    source, folder, source_folder = {}, {}, {}
    version = current_version(inputs)
    parent_id = (version or {}).get("parent") or ""
    try:
        from skills.onedrive.tools import _tool_get_onedrive_item

        if inputs.get("source_drive_id") and inputs.get("source_item_id"):
            source = _tool_get_onedrive_item(inputs["source_drive_id"], inputs["source_item_id"])
        if inputs.get("dest_drive_id") and inputs.get("dest_folder_id"):
            folder = _tool_get_onedrive_item(inputs["dest_drive_id"], inputs["dest_folder_id"])
        if parent_id:
            source_folder = _tool_get_onedrive_item(inputs["source_drive_id"], parent_id)
    except Exception:
        _log.warning("could not describe the saved action", exc_info=True)
    file_name = _plain(_name_of(source, "") or (version or {}).get("name") or "a file")
    new_name = _plain(inputs.get("new_name") or "")
    folder_name = _plain(_name_of(folder, ""))
    source_name = _plain(_name_of(source_folder, ""))
    folder_name, source_name = (
        "the top folder" if name == "root" else name for name in (folder_name, source_name)
    )
    return {
        "title": f"Copy {file_name}",
        "file_name": file_name,
        "renamed_to": "" if new_name == file_name else new_name,
        "file_url": source.get("web_url", "") if isinstance(source, dict) else "",
        "source_folder_name": source_name,
        "source_folder_url": source_folder.get("web_url", ""),
        "source_owner": _plain(_owner_of(inputs.get("source_drive_id"), parent_id)) if parent_id else "",
        "folder_name": folder_name,
        "folder_url": folder.get("web_url", "") if isinstance(folder, dict) else "",
        "owner": _plain(_owner_of(inputs.get("dest_drive_id"), inputs.get("dest_folder_id"))),
        "source_version": version,
    }


async def record(task_id: str, tool: str, inputs: dict, details: dict) -> str:
    """Save a refused call against its task. Saving the same call twice returns the first id.

    A rerun of the task refreshes what is still waiting, so it is compared with the file as it is now.
    """
    fingerprint = _fingerprint(tool, inputs)
    approval_id = str(uuid.uuid4())
    now = _now()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO task_approvals "
            "(approval_id, task_id, tool, inputs, details, fingerprint, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?) "
            "ON CONFLICT(task_id, fingerprint) DO UPDATE SET details=excluded.details, "
            "created_at=excluded.created_at, updated_at=excluded.updated_at "
            "WHERE task_approvals.status='pending'",
            (approval_id, task_id, tool, json.dumps(inputs), json.dumps(details), fingerprint, now, now),
        )
        await db.commit()
        async with db.execute(
            "SELECT approval_id FROM task_approvals WHERE task_id=? AND fingerprint=?", (task_id, fingerprint)
        ) as cur:
            row = await cur.fetchone()
    waiting = saved_in_step.get()
    if waiting is not None:
        waiting.append(tool)
    return row[0] if row else approval_id


async def list_for_task(task_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_approvals WHERE task_id=? ORDER BY created_at", (task_id,)
        ) as cur:
            return [_public(dict(r)) for r in await cur.fetchall()]


async def pending_counts(include_running: bool = False) -> dict[str, int]:
    """Approvals still waiting per task. With include_running, also the ones being run right now."""
    counts: dict[str, int] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT task_id, created_at, status FROM task_approvals WHERE status IN (?, ?)", (PENDING, RUNNING)
        ) as cur:
            for task_id, created_at, status in await cur.fetchall():
                if (include_running if status == RUNNING else not _expired(created_at)):
                    counts[task_id] = counts.get(task_id, 0) + 1
    return counts


async def waiting_counts(include_running: bool = False) -> dict[str, int]:
    """Per task: everything waiting on the user, saved actions and prepared drafts."""
    import task_drafts

    counts = await pending_counts(include_running=include_running)
    for task_id, n in (await task_drafts.pending_counts()).items():
        counts[task_id] = counts.get(task_id, 0) + n
    return counts


async def get(approval_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM task_approvals WHERE approval_id=?", (approval_id,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def claim(approval_id: str) -> dict | None:
    """Take the one shot at running an approval. Returns None when it is gone, taken or expired.

    A failed one is not offered again: the change may already have happened, and running it twice
    can leave two copies.
    """
    row = await get(approval_id)
    if row is None or row["status"] != PENDING or _expired(row["created_at"]):
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE task_approvals SET status=?, updated_at=? WHERE approval_id=? AND status=?",
            (RUNNING, _now(), approval_id, PENDING),
        )
        await db.commit()
        if cur.rowcount == 0:
            return None
    row["inputs"] = json.loads(row["inputs"])
    return row


async def release(approval_id: str) -> None:
    """Give back a claim whose action was never started."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE task_approvals SET status=?, updated_at=? WHERE approval_id=? AND status=?",
            (PENDING, _now(), approval_id, RUNNING),
        )
        await db.commit()


async def finish(approval_id: str, status: str, result: dict) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE task_approvals SET status=?, result=?, updated_at=? WHERE approval_id=?",
            (status, json.dumps(result, default=str), _now(), approval_id),
        )
        await db.commit()


async def repin(task_id: str, written: dict, content: str) -> None:
    """Move a task's open edits of the file version `written` over to `content`."""
    same = ("drive_id", "item_id", "content")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT approval_id, details FROM task_approvals WHERE task_id=? AND status IN (?, ?)",
            (task_id, PENDING, RUNNING),
        ) as cur:
            rows = await cur.fetchall()
        for approval_id, raw in rows:
            details = json.loads(raw)
            version = details.get("source_version") or {}
            if all(version.get(key) == written[key] for key in same):
                version["content"], version["moved"] = content, True
                await db.execute("UPDATE task_approvals SET details=? WHERE approval_id=?",
                                 (json.dumps(details), approval_id))
        await db.commit()


async def discard_for_task(task_id: str) -> None:
    """Forget a deleted task's saved actions, except one that is running right now."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM task_approvals WHERE task_id=? AND status != ?", (task_id, RUNNING))
        await db.commit()


async def skip(approval_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE task_approvals SET status=?, updated_at=? WHERE approval_id=? AND status=?",
            (SKIPPED, _now(), approval_id, PENDING),
        )
        await db.commit()
        return cur.rowcount > 0


def outcome_of(result: dict) -> dict:
    """Reduce a tool result to what the card shows: did it work, a sentence, and where the file is."""
    result = result if isinstance(result, dict) else {}
    dest = result.get("dest") if isinstance(result.get("dest"), dict) else {}
    status = str(result.get("status") or "")
    unconfirmed = bool(result.get("ambiguous") or (status == "pending" and result.get("error")))
    failed = (unconfirmed or bool(result.get("error")) or status == "failed"
              or bool(result.get("approval_required"))
              or result.get("patch_applied") is False)
    message = result.get("message") or result.get("error") or ("Done." if not failed else "It did not go through.")
    return {
        "outcome": FAILED if failed else APPROVED,
        "status": status,
        "reason": str(result.get("reason") or ""),
        "unconfirmed": unconfirmed,
        "message": str(message),
        "dest_name": dest.get("name", ""),
        "dest_url": dest.get("web_url", "") or str(result.get("url") or ""),
        "local_copy": str(result.get("local_copy") or ""),
    }
