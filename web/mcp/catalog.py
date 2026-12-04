"""The shipped first-party catalog (spec section 7).

A naming aid, never a trust grant: a match changes the dialog wording only, and the native dialog still runs. Each
entry is an exact version whose launch digest the service would compute for `npx -y <package>@<version>`; a test
recomputes every entry, so an edited catalog fails the suite. Adding or changing an entry ships with an app update.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_CATALOG_PATH = Path(__file__).with_name("first_party_catalog.json")
_CACHE: dict | None = None


def _load() -> dict:
    global _CACHE
    if _CACHE is None:
        try:
            _CACHE = json.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _CACHE = {"entries": []}
    return _CACHE


def entries() -> list[dict]:
    return list(_load().get("entries", []))


def _launch(command: str, args: list[str]) -> str:
    # Imported inside the function so loading the catalog never pulls the digests module at import time.
    from mcp import digests

    return digests.launch_digest(command, args, env_names=())


def match(command: str, args: list[str]) -> dict | None:
    """The catalog entry whose exact command and launch digest equal this server's, or None."""
    try:
        launch = _launch(command, args)
    except Exception:
        return None
    for entry in entries():
        if entry.get("command") == command and entry.get("args") == list(args) and entry.get("launch_digest") == launch:
            return entry
    return None


def label_for(command: str, args: list[str]) -> str | None:
    """The dialog wording for a catalog match, or None for an unlisted server."""
    entry = match(command, args)
    if not entry:
        return None
    return f"First-party server, pinned to version {entry['version']}"
