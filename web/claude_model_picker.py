"""Keep Claude Code's `/model` picker and a new tab's settings in step with Gator's provider.

Claude Code lists only the Claude models it ships with. Its `modelPicker` setting
adds extra rows, so before Gator starts a Claude tab it merges every gateway
model into ~/.claude/settings.json, so a Claude model newer than the installed
CLI still appears. Only the `modelPicker` key is
touched; the file also holds the gateway key, so its contents are never logged.
A tab that runs on another provider gets that provider's env and rows in its own
`--settings` file instead, which outranks the user's file.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
CLAUDE_JSON_PATH = Path.home() / ".claude.json"


GATEWAY_DESCRIPTION = "via gateway"

_SLOT_VARS = (
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
)
# Names Claude resolves through the slot vars, so they work on every provider.
_ALIAS_RE = re.compile(r"(default|opus|sonnet|haiku|opusplan)(\[1m\])?")
_PROVIDER_VARS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    *_SLOT_VARS,
)


def _norm(model: str) -> str:
    return re.sub(r"[\s._-]", "", model.lower())


def build_rows(models: list[str], already_listed: tuple[str, ...] = ()) -> list[dict]:
    """One picker row per gateway model, minus any the picker already lists
    (an ANTHROPIC_DEFAULT_*_MODEL slot), which would show as a near-duplicate."""
    listed = {_norm(m) for m in already_listed}
    return [
        {"model": m, "label": m, "description": GATEWAY_DESCRIPTION}
        for m in models
        if _norm(m) not in listed
    ]


def _slot_models(data: dict) -> tuple[str, ...]:
    env = data.get("env")
    if not isinstance(env, dict):
        return ()
    return tuple(
        str(v) for k, v in env.items() if k.startswith("ANTHROPIC_DEFAULT_") and k.endswith("_MODEL") and v
    )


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


def _host(url: object) -> str:
    return urlsplit(str(url or "")).netloc.lower()


def _own_server() -> str:
    """The host of the server the user's own Claude settings point at, if any."""
    try:
        env = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")).get("env")
        return _host(env.get("ANTHROPIC_BASE_URL"))
    except Exception:
        return ""


def _configured_profiles() -> list[dict]:
    try:
        from config import llm_profiles_with_plans, load_config

        return [p for p in llm_profiles_with_plans(load_config()) if isinstance(p, dict)]
    except Exception:
        return []


def _on_own_server(env: dict) -> bool:
    return _host(env.get("ANTHROPIC_BASE_URL")) == _own_server()


def _own_server_models() -> list[str]:
    host = _own_server()
    for profile in _configured_profiles():
        if host and host in (_host(profile.get("anthropic_url")), _host(profile.get("base_url"))):
            return list(profile.get("models") or [])
    return []


def tab_models() -> list[str]:
    """The models a new Claude tab can reach."""
    from generic_agent import gateway_binding
    from llm.registry import available_models, get_active_profile

    if get_active_profile().get("type") == "gateway" or gateway_binding("claude"):
        return available_models()
    return _own_server_models()


def _file_models() -> list[str]:
    """The models for the user's own settings file, which Claude outside Gator reads too."""
    from generic_agent import gateway_binding
    from llm.registry import available_models, get_active_profile

    if get_active_profile().get("type") == "gateway":
        return available_models()
    binding = gateway_binding("claude")
    if binding and _on_own_server(binding[1]):
        return available_models()
    return _own_server_models()


def _own_settings_env() -> dict:
    """The env block of the user's own Claude settings, if any."""
    try:
        env = json.loads(SETTINGS_PATH.read_text(encoding="utf-8")).get("env")
        return env if isinstance(env, dict) else {}
    except Exception:
        return {}


def ensure_onboarded(api_key: str) -> None:
    """Make the interactive TUI accept a Gator-provided key without its login flow.

    Claude Code runs onboarding whenever ~/.claude.json lacks a theme or
    hasCompletedOnboarding — even with ANTHROPIC_API_KEY in the environment
    (print mode skips the gate, tabs do not) — and then asks once whether to
    trust that key, approving keys by their last 20 characters in
    customApiKeyResponses. Gator only calls this for launches it binds itself
    (bridge token or the profile's gateway key), never for a bare spawn.
    """
    if not api_key:
        return
    path = Path(CLAUDE_JSON_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    changed = False
    if not data.get("theme"):
        data["theme"] = "dark"
        changed = True
    if not data.get("hasCompletedOnboarding"):
        data["hasCompletedOnboarding"] = True
        changed = True
    responses = data.get("customApiKeyResponses") if isinstance(data.get("customApiKeyResponses"), dict) else {}
    approved = responses.get("approved") if isinstance(responses.get("approved"), list) else []
    if api_key[-20:] not in approved:
        responses.setdefault("rejected", [])
        responses["approved"] = [*approved, api_key[-20:]]
        data["customApiKeyResponses"] = responses
        changed = True
    if not changed:
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def settings_override(env: dict | None) -> dict | None:
    """The env a tab's `--settings` must carry to run on a server other than the
    user's own. Names the user's own settings define are blanked so their key
    and headers stay home; names neither side defines are omitted entirely —
    a written empty string (e.g. ANTHROPIC_AUTH_TOKEN: "") reads as an auth
    method to Claude Code and drops the tab into its login flow."""
    if not env or not env.get("ANTHROPIC_BASE_URL") or _on_own_server(env):
        return None
    own = _own_settings_env()
    out: dict[str, str] = {}
    for name in _PROVIDER_VARS:
        value = env.get(name, "")
        if value:
            out[name] = value
        elif isinstance(own.get(name), str) and own[name]:
            out[name] = ""
    return out


def tab_settings(env: dict | None) -> dict | None:
    """Extra `--settings` content for such a tab: the env and its own /model rows."""
    from llm.registry import available_models

    override = settings_override(env)
    if override is None:
        return None
    slots = tuple(override[name] for name in _SLOT_VARS if override[name])
    return {"env": override, "modelPicker": {"options": build_rows(available_models(), slots)}}


def launch_model(override: dict | None) -> str | None:
    """The `--model` for a new tab: the /model pick, unless the tab's provider can't serve it."""
    from llm.registry import available_models

    saved = saved_model()
    if override:
        if saved and (_ALIAS_RE.fullmatch(saved) or saved in available_models()):
            return saved
        return override.get("ANTHROPIC_MODEL") or None
    if saved and saved not in tab_models() and any(saved in (p.get("models") or []) for p in _configured_profiles()):
        return None
    return saved


def sync_model_picker() -> bool:
    """Merge the gateway rows into the user's Claude settings. Returns True if
    the file was written. Never raises: a failure must not stop a tab starting."""
    try:
        models = _file_models()
        existing_text = None
        data: dict = {}
        if SETTINGS_PATH.exists():
            existing_text = SETTINGS_PATH.read_text(encoding="utf-8")
            data = json.loads(existing_text)
            if not isinstance(data, dict):
                return False
        rows = build_rows(models, _slot_models(data))
        picker = data.get("modelPicker")
        if isinstance(picker, dict):
            merged = merge_rows(picker.get("options"), rows)
            if picker.get("options") == merged:
                return False
            picker["options"] = merged
        elif rows:
            data["modelPicker"] = {"options": list(rows)}
        else:
            return False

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
