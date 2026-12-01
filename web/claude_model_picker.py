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


def build_rows(models: list[str]) -> list[dict]:
    """Picker rows for every model that is not a Claude model (those already
    have built-in rows)."""
    return [
        {"model": m, "label": m, "description": "via gateway"}
        for m in models
        if "claude" not in m.lower()
    ]


def _indent_of(text: str) -> int | str:
    match = re.search(r"^([ \t]+)\S", text, re.MULTILINE)
    if not match:
        return 2
    return match.group(1) if "\t" in match.group(1) else len(match.group(1))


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
        from llm.registry import available_models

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
            if picker.get("options") == rows:
                return False
            picker["options"] = rows
        else:
            data["modelPicker"] = {"options": rows}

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
