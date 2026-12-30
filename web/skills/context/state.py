"""Universal context pinning — shared across all skills, scoped per tab (context_id).
Persisted to disk so pins survive server restarts."""

from __future__ import annotations
import copy
import json
import logging
import os
import threading
from pathlib import Path

_PINS_FILE = Path.home() / ".config" / "gator" / "pinned_contexts.json"

GLOBAL_CONTEXT_ID = "__global__"

SAVE_FAILED = "save_failed"
NOT_GLOBAL = "not_global"

_log = logging.getLogger(__name__)


def _load() -> dict[str, dict[str, dict]]:
    try:
        if _PINS_FILE.exists():
            return json.loads(_PINS_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"default": {}}


# Pin tools run on agent threads while routes run on the event loop; one lock
# serializes mutation + write so neither interleaves with the other.
_lock = threading.RLock()


def _save() -> bool:
    tmp = _PINS_FILE.with_name(_PINS_FILE.name + ".tmp")
    try:
        _PINS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(pinned_contexts, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _PINS_FILE)
        return True
    except Exception:
        _log.exception("Could not save pinned contexts to %s", _PINS_FILE)
        return False


# {context_id: {key: {source, id, label, meta}}}
pinned_contexts: dict[str, dict[str, dict]] = _load()


def get_pins(context_id: str = "default", include_global: bool = True) -> list[dict]:
    """A snapshot copied under the lock, so callers never see a writer mid-update."""
    with _lock:
        tab_entries = pinned_contexts.get(context_id, {})
        global_entries = pinned_contexts.get(GLOBAL_CONTEXT_ID, {})
        if not include_global or context_id == GLOBAL_CONTEXT_ID or not global_entries:
            return copy.deepcopy(list(tab_entries.values()))
        tab_only = [e for k, e in tab_entries.items() if k not in global_entries]
        return copy.deepcopy(
            [{**e, "scope": "global"} for e in global_entries.values()] + tab_only
        )


def find_slack_channel_for_ts(message_ts: str) -> str:
    """Search ALL contexts for a Slack pin with this message_ts and return its channel_id.

    Used to recover a missing channel_id when a pin was captured without one (e.g. in the
    Threads dock where __gatorCurrentCtx.channel was null at pin time). Scans cross-context
    so a pin created in one tab can recover its channel from a healthy pin in another tab.
    """
    with _lock:
        for ctx in pinned_contexts.values():
            for entry in ctx.values():
                if entry.get("source") != "slack":
                    continue
                pin_id = entry.get("id", "")
                candidate = pin_id.split(":")[0] if ":" in pin_id else ""
                if not candidate:
                    continue
                meta = entry.get("meta", {})
                if meta.get("message_ts") == message_ts:
                    return candidate
    return ""


def set_pin(
    source: str,
    item_id: str,
    label: str,
    meta: dict | None = None,
    context_id: str = "default",
) -> dict:
    key = f"{source}::{item_id}"
    entry = {"source": source, "id": item_id, "label": label, "meta": meta or {}}
    with _lock:
        had_bucket = context_id in pinned_contexts
        bucket = pinned_contexts.setdefault(context_id, {})
        had_entry = key in bucket
        previous = bucket.get(key)
        bucket[key] = entry
        if not _save():
            if had_entry:
                bucket[key] = previous
            else:
                bucket.pop(key, None)
                if not had_bucket and not bucket:
                    pinned_contexts.pop(context_id, None)
            return {"pinned": False, "error": SAVE_FAILED, "source": source, "id": item_id}
        total = len(bucket)
    return {"pinned": True, "label": label, "source": source, "id": item_id, "total": total}


def _cleanup_web_pin(source: str, item_id: str) -> None:
    if source != "webpin":
        return
    from skills.webpin.store import delete_if_unreferenced

    delete_if_unreferenced(item_id)


def set_pin_scope(
    source: str, item_id: str, scope: str, context_id: str = "default"
) -> dict:
    key = f"{source}::{item_id}"
    if scope == "global":
        src_id, dst_id = context_id, GLOBAL_CONTEXT_ID
    else:
        src_id, dst_id = GLOBAL_CONTEXT_ID, context_id
    result = {"moved": False, "scope": scope, "source": source, "id": item_id}
    with _lock:
        entry = pinned_contexts.get(src_id, {}).pop(key, None)
        if entry is not None:
            pinned_contexts.setdefault(dst_id, {})[key] = entry
        moved = key in pinned_contexts.get(dst_id, {})
        if moved and not _save():
            if entry is not None:
                pinned_contexts[dst_id].pop(key, None)
                pinned_contexts[src_id][key] = entry
            moved = False
            result["error"] = SAVE_FAILED
        result["moved"] = moved
    return result


def remove_pin(
    source: str, item_id: str, context_id: str = "default", scope: str = "tab"
) -> dict:
    key = f"{source}::{item_id}"
    result = {"unpinned": False, "source": source, "id": item_id}
    with _lock:
        if scope == "global":
            # A stale global delete must not erase a pin that was demoted to tab-local meanwhile
            if key not in pinned_contexts.get(GLOBAL_CONTEXT_ID, {}):
                result["error"] = NOT_GLOBAL
                return result
            # Global removal also drops tabs' own copies, which get_pins hides behind the global pin
            buckets = list(pinned_contexts)
        else:
            buckets = [context_id]
        removed = {
            bucket: pinned_contexts[bucket].pop(key)
            for bucket in buckets
            if key in pinned_contexts.get(bucket, {})
        }
        if not removed:
            return result
        if not _save():
            for bucket, entry in removed.items():
                pinned_contexts[bucket][key] = entry
            result["error"] = SAVE_FAILED
            return result
    # Outside the lock: the cleanup re-takes it to check for remaining references.
    _cleanup_web_pin(source, item_id)
    result["unpinned"] = True
    return result


def _web_pin_ids_for_app(app_id: str) -> set[str]:
    return {
        e.get("id", "")
        for bucket in pinned_contexts.values()
        for e in bucket.values()
        if e.get("source") == "webpin" and (e.get("meta") or {}).get("app_id") == app_id
    }


def count_web_pins_for_app(app_id: str) -> int:
    with _lock:
        return len(_web_pin_ids_for_app(app_id))


def detach_web_pins_for_app(app_id: str) -> dict:
    """Drop an app's web pins from the pin state and save. On a failed save the pins are put back and the result
    carries SAVE_FAILED. Snapshots stay on disk: finish with cleanup_web_pins once the deletion is final."""
    with _lock:
        ids = _web_pin_ids_for_app(app_id)
        removed: dict[str, dict] = {}
        for context_id, bucket in pinned_contexts.items():
            for key in [k for k, e in bucket.items() if e.get("source") == "webpin" and e.get("id") in ids]:
                removed.setdefault(context_id, {})[key] = bucket.pop(key)
        if removed and not _save():
            restore_web_pins(removed)
            return {"ids": ids, "removed": {}, "error": SAVE_FAILED}
        return {"ids": ids, "removed": removed}


def restore_web_pins(removed: dict[str, dict]) -> bool:
    """Put pins taken out by detach_web_pins_for_app back, and save."""
    with _lock:
        for context_id, entries in removed.items():
            pinned_contexts.setdefault(context_id, {}).update(entries)
        return _save()


def cleanup_web_pins(ids: set[str]) -> None:
    for pin_id in ids:
        _cleanup_web_pin("webpin", pin_id)


def clear_pins(context_id: str = "default") -> dict:
    with _lock:
        had_bucket = context_id in pinned_contexts
        bucket = pinned_contexts.pop(context_id, {})
        if not _save():
            if had_bucket:
                pinned_contexts[context_id] = bucket
            return {"cleared": 0, "context_id": context_id, "error": SAVE_FAILED}
    for entry in bucket.values():
        _cleanup_web_pin(entry.get("source", ""), entry.get("id", ""))
    return {"cleared": len(bucket), "context_id": context_id}
