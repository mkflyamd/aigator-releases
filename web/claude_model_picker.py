"""Keep Claude Code's `/model` picker in step with Gator's gateway models.

Claude Code lists only Claude models by default. Its `modelPicker` setting adds
extra rows, so before Gator starts a Claude tab it merges the gateway's
non-Claude models into ~/.claude/settings.json. Only the `modelPicker` key is
touched; the file also holds the gateway key, so its contents are never logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


GATEWAY_DESCRIPTION = "via gateway"


def build_rows(models: list[str]) -> list[dict]:
    """Picker rows for every model that is not a Claude model (those already
    have built-in rows)."""
    return [
        {"model": m, "label": m, "description": GATEWAY_DESCRIPTION}
        for m in models
        if "claude" not in m.lower()
    ]


def merge_rows(existing: object, gateway_rows: list[dict]) -> list:
    """Keep every row the user wrote and take ownership of only the rows Gator
    wrote (ours carry the gateway description). A hand-written row that names a
    gateway model is left exactly as written rather than replaced, and user rows
    keep their positions: the new gateway rows go where the old ones were."""
    if not isinstance(existing, list):
        return list(gateway_rows)
    kept = []
    insert_at = None
    for row in existing:
        if isinstance(row, dict) and row.get("description") == GATEWAY_DESCRIPTION:
            if insert_at is None:
                insert_at = len(kept)
            continue
        kept.append(row)
    at = len(kept) if insert_at is None else insert_at
    return kept[:at] + list(gateway_rows) + kept[at:]


def _indent_of(text: str) -> int | str:
    match = re.search(r"^([ \t]+)\S", text, re.MULTILINE)
    if not match:
        return 2
    return match.group(1) if "\t" in match.group(1) else len(match.group(1))


def saved_model() -> str | None:
    """The model saved by `/model` (top-level `model` in the user's Claude
    settings). Gator passes it as argv `--model` so a restarted tab comes back
    on the model the user chose, despite an env.ANTHROPIC_MODEL pin."""
    try:
        if not SETTINGS_PATH.exists():
            return None
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        value = data.get("model")
        return str(value) if value else None
    except Exception:
        return None


def pinned_model() -> str | None:
    """The env.ANTHROPIC_MODEL pin from the user's Claude settings, if any.
    It outranks /model's saved default for new sessions, so callers warn."""
    try:
        if not SETTINGS_PATH.exists():
            return None
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        env = data.get("env")
        value = env.get("ANTHROPIC_MODEL") if isinstance(env, dict) else None
        return str(value) if value else None
    except Exception:
        return None


def sync_model_picker() -> bool:
    """Merge the gateway rows into the user's Claude settings. Returns True if
    the file was written. Never raises: a failure must not stop a tab starting."""
    try:
        from llm.registry import available_models, get_active_profile

        # A Claude tab can't use a subscription plan, so its model names would fail on the tab's own endpoint.
        if get_active_profile().get("type") == "subscription":
            return False

        rows = build_rows(available_models())
        if not rows:
            return False

        existing_text = None
        data: dict = {}
        if SETTINGS_PATH.exists():
            existing_text = SETTINGS_PATH.read_text(encoding="utf-8")
            data = json.loads(existing_text)
            if not isinstance(data, dict):
                return False

        picker = data.get("modelPicker")
        if isinstance(picker, dict):
            merged = merge_rows(picker.get("options"), rows)
            if picker.get("options") == merged:
                return False
            picker["options"] = merged
        else:
            data["modelPicker"] = {"options": list(rows)}

        text = json.dumps(data, indent=_indent_of(existing_text or ""), ensure_ascii=False)
        if existing_text is None or existing_text.endswith("\n"):
            text += "\n"

        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        backup = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".gator-bak")
        if existing_text is not None and not backup.exists():
            shutil.copy2(SETTINGS_PATH, backup)

        fd, tmp = tempfile.mkstemp(dir=SETTINGS_PATH.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            os.replace(tmp, SETTINGS_PATH)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return True
    except Exception as exc:
        logger.warning("Claude model picker sync skipped: %s", type(exc).__name__)
        return False
