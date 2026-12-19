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
import uuid
from datetime import datetime, timezone

import aiosqlite

from config import TASKS_DB as DB_PATH

DEFERRABLE_TOOLS = frozenset({"file_transfer", "move_onedrive_file", "copy_onedrive_file"})
APPROVAL_TTL_SECONDS = 7 * 24 * 3600

PENDING = "pending"
RUNNING = "running"
APPROVED = "approved"
SKIPPED = "skipped"
FAILED = "failed"

current_task_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_task_id", default=None)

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
    "message": "Gator closed while this was running. Check the destination folder before trying again.",
}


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
        "expired": row["status"] in (PENDING, FAILED) and _expired(row["created_at"]),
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


def describe_call(tool: str, inputs: dict) -> dict:
    """Plain-language details for the review card. Looks up file and folder names, and never raises."""
    inputs = inputs if isinstance(inputs, dict) else {}
    mode = inputs.get("mode") or ("copy" if tool == "copy_onedrive_file" else "move")
    source, folder = {}, {}
    try:
        from skills.onedrive.tools import _tool_get_onedrive_item

        if inputs.get("source_drive_id") and inputs.get("source_item_id"):
            source = _tool_get_onedrive_item(inputs["source_drive_id"], inputs["source_item_id"])
        if inputs.get("dest_drive_id") and inputs.get("dest_folder_id"):
            folder = _tool_get_onedrive_item(inputs["dest_drive_id"], inputs["dest_folder_id"])
    except Exception:
        pass
    file_name = inputs.get("new_name") or _name_of(source, "a file")
    folder_name = _name_of(folder, "the destination folder")
    verb = "Copy" if mode == "copy" else "Move"
    return {
        "mode": mode,
        "title": f"{verb} {file_name}",
        "file_name": file_name,
        "file_url": source.get("web_url", "") if isinstance(source, dict) else "",
        "folder_name": folder_name,
        "folder_url": folder.get("web_url", "") if isinstance(folder, dict) else "",
        "irreversible": mode != "copy",
    }


async def record(task_id: str, tool: str, inputs: dict, details: dict) -> str:
    """Save a refused call against its task. Saving the same call twice returns the first id."""
    fingerprint = _fingerprint(tool, inputs)
    approval_id = str(uuid.uuid4())
    now = _now()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO task_approvals "
            "(approval_id, task_id, tool, inputs, details, fingerprint, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (approval_id, task_id, tool, json.dumps(inputs), json.dumps(details), fingerprint, now, now),
        )
        await db.commit()
        async with db.execute(
            "SELECT approval_id FROM task_approvals WHERE task_id=? AND fingerprint=?", (task_id, fingerprint)
        ) as cur:
            row = await cur.fetchone()
    return row[0] if row else approval_id


async def list_for_task(task_id: str) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM task_approvals WHERE task_id=? ORDER BY created_at", (task_id,)
        ) as cur:
            return [_public(dict(r)) for r in await cur.fetchall()]


async def pending_counts() -> dict[str, int]:
    """Open approvals per task, ignoring ones past their expiry."""
    counts: dict[str, int] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT task_id, created_at FROM task_approvals WHERE status IN (?, ?)", (PENDING, RUNNING)
        ) as cur:
            for task_id, created_at in await cur.fetchall():
                if not _expired(created_at):
                    counts[task_id] = counts.get(task_id, 0) + 1
    return counts


async def get(approval_id: str) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM task_approvals WHERE approval_id=?", (approval_id,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def claim(approval_id: str) -> dict | None:
    """Take the one shot at running an approval. Returns None when it is gone, taken or expired."""
    row = await get(approval_id)
    if row is None or row["status"] not in (PENDING, FAILED) or _expired(row["created_at"]):
        return None
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE task_approvals SET status=?, updated_at=? WHERE approval_id=? AND status IN (?, ?)",
            (RUNNING, _now(), approval_id, PENDING, FAILED),
        )
        await db.commit()
        if cur.rowcount == 0:
            return None
    row["inputs"] = json.loads(row["inputs"])
    return row


async def finish(approval_id: str, status: str, result: dict) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE task_approvals SET status=?, result=?, updated_at=? WHERE approval_id=?",
            (status, json.dumps(result, default=str), _now(), approval_id),
        )
        await db.commit()


async def skip(approval_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE task_approvals SET status=?, updated_at=? WHERE approval_id=? AND status IN (?, ?)",
            (SKIPPED, _now(), approval_id, PENDING, FAILED),
        )
        await db.commit()
        return cur.rowcount > 0


def outcome_of(result: dict) -> dict:
    """Reduce a tool result to what the card shows: did it work, a sentence, and where the file is."""
    result = result if isinstance(result, dict) else {}
    dest = result.get("dest") if isinstance(result.get("dest"), dict) else {}
    failed = bool(result.get("error")) or result.get("status") == "failed"
    message = result.get("message") or result.get("error") or ("Done." if not failed else "It did not go through.")
    return {
        "outcome": FAILED if failed else APPROVED,
        "pending": result.get("status") == "pending",
        "message": str(message),
        "dest_name": dest.get("name", ""),
        "dest_url": dest.get("web_url", ""),
    }
