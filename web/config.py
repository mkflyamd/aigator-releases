"""Config file helpers — extracted from app.py for reuse without circular imports."""

import json
import logging
import shutil
import uuid
import os
import tempfile
import threading
import time
from pathlib import Path

import secure_store

_log = logging.getLogger(__name__)
_CONFIG_LOCK = threading.RLock()

# New canonical path — everything uses GATOR_DIR going forward
GATOR_DIR = Path.home() / ".gator"
PLUGINS_DIR = GATOR_DIR / "plugins"
CATALOG_CACHE = GATOR_DIR / "catalog_cache.json"

# Aliases kept for backward compatibility during migration window
# After migration completes on user's machine, these resolve to the same paths as above
CONFIG_FILE = GATOR_DIR / "config.json"
INSTALLED_SKILLS_DIR = GATOR_DIR / "skills"
OUTPUTS_DIR = GATOR_DIR / "outputs"
# App-owned scratch/working dir for shell commands that don't target a specific
# project. Keeps transient build artifacts (node_modules, generators) out of the
# user's home/repo. Stable (not per-call) so multi-step builds — npm install then
# node build.js — share one folder and relative paths resolve across calls.
WORK_DIR = GATOR_DIR / "work"

# Additional default search root for user-authored agent skills, mirroring the
# ~/.agents/skills convention used by other agent tooling. This directory is only
# *searched* (read) for skills — marketplace/`skill_manager` installs still write
# to INSTALLED_SKILLS_DIR. Drop a skill folder (containing SKILL.md) here and it
# becomes available to the agent on the next skill scan.
AGENTS_SKILLS_DIR = Path.home() / ".agents" / "skills"

# All roots searched for user/installed skills, in precedence order (earlier wins
# on skill_id collisions). Consumers that discover or resolve skills by id should
# iterate this list rather than hard-coding INSTALLED_SKILLS_DIR.
#
# PLUGINS_DIR/cache is included so shared.load_installed_skill_prompts()'s
# recursive rglob("SKILL.md") scan picks up skills bundled inside marketplace
# plugins (e.g. PLUGINS_DIR/cache/claude-plugins-official/amd-skills/1.0.0/
# local-ai-use/SKILL.md) without a separate registration mechanism — see the
# 2026-08-07 plugin-marketplace milestone, decision #3.
USER_SKILL_DIRS = [INSTALLED_SKILLS_DIR, AGENTS_SKILLS_DIR, PLUGINS_DIR / "cache"]

# Legacy location where the SQLite DBs used to live (Windows-only path).
# DBs now live in GATOR_DIR alongside the rest of the user state.
_LEGACY_DB_DIR = Path.home() / "AppData" / "Roaming" / "AIGator"


def _relocated_db(filename: str) -> Path:
    """Return the GATOR_DIR path for *filename*, moving any legacy copy once.

    The two SQLite DBs (tasks.db, scheduler.db) used to live under
    ``~/AppData/Roaming/AIGator``. On first run after the move, carry an
    existing DB (plus its -wal/-shm sidecars) over to ``~/.gator`` so users
    keep their queued tasks and scheduled jobs. Idempotent and cross-platform.
    """
    new = GATOR_DIR / filename
    old = _LEGACY_DB_DIR / filename
    if old.exists() and not new.exists():
        try:
            GATOR_DIR.mkdir(parents=True, exist_ok=True)
            # Move the main DB first so its arrival at `new` is the success marker.
            for suffix in ("", "-wal", "-shm"):
                src = old.with_name(old.name + suffix)
                if src.exists():
                    shutil.move(str(src), str(new.with_name(new.name + suffix)))
            _log.info("Relocated %s from %s to %s", filename, _LEGACY_DB_DIR, GATOR_DIR)
        except OSError as exc:
            # Old DB locked (app still running) or move blocked — don't crash
            # startup. Fall back to wherever the main DB currently is and retry
            # next launch (only if it didn't already land at `new`).
            _log.warning("Could not relocate %s: %s", filename, exc)
    # Prefer the new path; only fall back to the legacy one if the DB is still
    # sitting there (move was skipped or failed). Fresh users always get `new`.
    return old if (old.exists() and not new.exists()) else new


TASKS_DB = _relocated_db("tasks.db")
SCHEDULER_DB = _relocated_db("scheduler.db")

PATCHABLE_CONFIG_KEYS = frozenset({
    "token_budget_per_task", "token_budget_daily",
    "cost_input_rate", "cost_output_rate",
    "three_agent_mode",
    "browser_mode",     # fast | balanced | thorough
    "browser_display",  # pane | external
    "browser_timeout",  # seconds (default 300)
    "privacy_mode",     # true = logs and telemetry omit tool names, file paths and error detail
    "browser_native",   # true → use installed Chrome/Edge via CDP instead of Playwright Chromium
    "browser_prefer",   # chrome | edge | auto (used when browser_native=true)
    "browser_profile",        # legacy: gator | personal — personal no longer opens CDP
    "browser_profile_name",   # legacy Chrome profile directory name; no longer used
    # LLM Gateway
    "llm_gateway_url",
    "llm_gateway_key_header",
    "llm_gateway_user_field",
    # Marketplace
    "marketplace_enabled",
    "marketplace_allowed_tiers",
    "marketplace_clawhub_url",
    "marketplace_verified_url",
    "marketplace_anthropic_enabled",
    "marketplace_claude_plugins_official_enabled",
    "marketplace_enterprise_url",
    # Marketplace Phase 2
    "code_runner_timeout_verified",
    "code_runner_timeout_community",
    "marketplace_verified_manifest_url",
    # OTA updates
    "update_check_interval_days",
    # LLM profiles
    "llm_profiles",
    "llm_active_profile",
    "theme",   # "system" | "light" | "dark"
    # Teams remote control of the OpenCode terminal - off by default, see
    # web/teams_remote_control.py
    "teams_remote_control_enabled",
    # Slack self-DM remote control, same switch semantics - see web/remote/slack_channel.py
    "slack_remote_control_enabled",
    # Remote control settings, checked on save by remote/settings.py
    "remote_default_project",
    "remote_agent_name",
    "remote_session_idle_hours",
    "remote_stale_minutes",
    "remote_peer_messages_per_hour",
    # Global kill-switch for agent-completed browser payments - default False,
    # deliberately not surfaced as a Settings UI toggle (see issue #152:
    # product decision is "not ready to let this app move money"). Enforced
    # in browser_agent.py's payment guard, independent of task wording or
    # which browser profile (including personal-profile autofill) is active.
    "allow_agent_payments",
    # Slack pane mode: "native" (DEFAULT when in the Electron shell — tiles the
    # real app.slack.com UI) or "classic" (custom API-built UI in third pane).
    # Unset => native in the shell, classic in a plain browser. Set "classic" to
    # force the old UI = instant full revert, no reinstall.
    "slack_pane_mode",
    # Teams pane mode: "native" (DEFAULT in the shell — tiles the real
    # teams.microsoft.com/v2 web client). Teams has no config opt-out wired up:
    # it's native whenever running in the shell, classic only outside it.
    "teams_pane_mode",
    # Outlook pane mode: "native" (DEFAULT when in the Electron shell — tiles the
    # real outlook.office.com / outlook.cloud.microsoft OWA client) or "classic"
    # (custom third-pane email UI on the Graph API in web/routes/email.py).
    # Unset => native in the shell. Set "classic" to force the old UI.
    "outlook_pane_mode",
    # OneDrive pane mode: "native" (DEFAULT in the shell — tiles the real
    # {tenant}-my.sharepoint.com OneDrive for Business web client) or "classic"
    # (custom third-pane file browser on the Graph API in web/routes/onedrive.py).
    # Unset => native in the shell. Set "classic" to force the old UI.
    "onedrive_pane_mode",
    # OneNote pane mode: "native" (DEFAULT in the shell — tiles the real
    # onenote.com / {tenant}-my.sharepoint.com OneNote for the web client) or
    # "classic" (custom third-pane notebook browser on the Graph API in
    # web/routes/onenote.py). Unset => native in the shell. Set "classic" to
    # force the old UI.
    "onenote_pane_mode",
    # Confluence pane mode: "native" (DEFAULT in the shell — tiles the real
    # atlassian.net/wiki Confluence web client) or "classic" (custom third-pane
    # page browser on the Atlassian REST API in web/routes/confluence.py).
    # Unset => native in the shell. Set "classic" to force the old UI.
    "confluence_pane_mode",
    # Jira pane mode: "native" (DEFAULT in the shell — tiles the real
    # atlassian.net/jira Jira web client) or "classic" (custom third-pane issue
    # browser on the Atlassian REST API in web/routes/jira.py).
    # Unset => native in the shell. Set "classic" to force the old UI.
    "jira_pane_mode",
    # GitHub pane mode: "native" (DEFAULT in the shell — tiles the real
    # github.com / github.enterprise.com web client) or "classic" (custom
    # third-pane PR/issue browser on the GitHub REST API in web/routes/github.py).
    # Unset => native in the shell. Set "classic" to force the old UI.
    "github_pane_mode",
    # Desktop + browser notifications and their sounds - both OFF by default.
    # When notifications_enabled is False the server-side
    # send_desktop_notification() call is skipped and the front-end
    # _showNotification() returns early. When notification_sounds_enabled is
    # False (the default), browser Notifications are created with silent:true.
    "notifications_enabled",
    "notification_sounds_enabled",
    # Tool budget — optional skills the user has explicitly enabled as always-on.
    # Values are skill_id strings from shared._OPTIONAL_ALWAYS_ON_SKILLS.
    # Empty list (default) means no optional skills are always-on;
    # they load on demand via skill selection/inference.
    "enabled_optional_skills",
})


# Personal access tokens that must never be written to config.json (or its
# backup / damaged copies). They live DPAPI-encrypted in secure_store under
# "config/<key>" and are overlaid onto the dict returned by load_config().
_PAT_KEYS = ("jira_api_token", "jira_pat", "confluence_pat", "github_token")


def _pat_name(key: str) -> str:
    return f"config/{key}"


def _read_config_file() -> dict:
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text())
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def config_is_readable() -> bool:
    """True when there is no config file yet, or the file parses as an object. False means the file exists but is
    corrupt: `load_config` treats that as empty, which is right for reading but wrong for anything that deletes what
    the config fails to mention. A caller that would delete based on an empty list must check this first."""
    if not CONFIG_FILE.exists():
        return True
    try:
        return isinstance(json.loads(CONFIG_FILE.read_text()), dict)
    except Exception:
        return False


def _scrub_config_copies() -> None:
    """Remove PAT keys from backup copies; delete unparseable copies that held them.

    Covers ``config.json.*`` (backups and hand-made copies) and
    ``config*.damaged`` next to CONFIG_FILE. Unparseable ``.damaged`` files are
    always removed (they cannot be scrubbed structurally); any other unparseable
    copy is removed only if it mentions a PAT key name.
    """
    parent = CONFIG_FILE.parent
    if not parent.exists():
        return
    copies = list(parent.glob("config.json.*")) + list(parent.glob("config*.damaged"))
    for path in copies:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _log.warning("Could not read %s for scrubbing: %s", path.name, type(exc).__name__)
            continue
        try:
            data = json.loads(text)
        except Exception:
            data = None
        if not isinstance(data, dict):
            if path.name.endswith(".damaged") or any(k in text for k in _PAT_KEYS):
                try:
                    path.unlink()
                except OSError as exc:
                    _log.warning("Could not remove %s: %s", path.name, type(exc).__name__)
            continue
        if any(k in data for k in _PAT_KEYS):
            for key in _PAT_KEYS:
                data.pop(key, None)
            try:
                _write_json_locked(data, path, backup=False)
            except OSError as exc:
                _log.warning("Could not scrub %s: %s", path.name, type(exc).__name__)


def _migrate_config_secrets(raw: dict) -> dict:
    """Move legacy plaintext PATs from config.json into secure_store (idempotent).

    A PAT is removed from config.json only after it has been written to
    secure_store and read back identically. If secure_store fails for a key
    (e.g. unsupported OS) that key stays in config.json and nothing is scrubbed,
    so a PAT can never be lost. Only exception types are logged, never values.
    If secure_store already holds a different value for a key, the stored value
    wins and the plaintext copy is discarded.
    """
    with _CONFIG_LOCK:
        current = _read_config_file()
        legacy = {k: current[k] for k in _PAT_KEYS if k in current}
        if not legacy:
            return raw
        removable = set()
        all_ok = True
        for key, value in legacy.items():
            if not (isinstance(value, str) and value.strip()):
                removable.add(key)  # empty / non-string: nothing worth keeping
                continue
            name = _pat_name(key)
            try:
                existing = secure_store.get(name)
                if existing is None:
                    secure_store.set(name, value)
                    if secure_store.get(name) != value:
                        raise ValueError("read-back verification failed")
                elif existing != value:
                    _log.warning("config key %s differs from secure_store; keeping stored value", key)
                removable.add(key)
            except Exception as exc:
                all_ok = False
                _log.error("could not migrate config key %s to secure_store (kept in config.json): %s",
                           key, type(exc).__name__)
        if not removable:
            return raw
        remaining = {k: v for k, v in current.items() if k not in removable}
        try:
            _write_json_locked(remaining, CONFIG_FILE, backup=False)
        except OSError as exc:
            _log.error("could not rewrite config.json after PAT migration: %s", type(exc).__name__)
            return raw
        if all_ok:
            _scrub_config_copies()
        return remaining


def load_config() -> dict:
    """Load saved config (API key etc.) from disk; PATs come from secure_store."""
    raw = _read_config_file()
    if any(k in raw for k in _PAT_KEYS):
        raw = _migrate_config_secrets(raw)
    for key in _PAT_KEYS:
        try:
            value = secure_store.get(_pat_name(key))
        except Exception as exc:
            _log.error("could not read config key %s from secure_store: %s", key, type(exc).__name__)
            continue
        if value:
            raw[key] = value
    return raw


def save_config(data: dict) -> None:
    """Atomically write config and retain the prior complete file as backup."""
    with _CONFIG_LOCK:
        _write_config_locked(data)


def _write_config_locked(data: dict) -> None:
    # PATs go to secure_store first; if that fails the exception propagates and
    # config.json is left untouched (never fall back to plaintext). A PAT that
    # is absent/empty in *data* is deleted (full-replace semantics).
    for key in _PAT_KEYS:
        name = _pat_name(key)
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            if secure_store.get(name) != value:
                secure_store.set(name, value)
        else:
            secure_store.delete(name)
    _write_json_locked({k: v for k, v in data.items() if k not in _PAT_KEYS}, CONFIG_FILE, backup=True)


def _refresh_backup(target: Path) -> None:
    """Copy *target* to ``<target>.bak``, never carrying PAT values into it."""
    backup = target.with_name(target.name + ".bak")
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            if any(k in parsed for k in _PAT_KEYS):
                for key in _PAT_KEYS:
                    parsed.pop(key, None)
                _atomic_write_json(parsed, backup)
                return
        elif any(k in text for k in _PAT_KEYS):
            # Unparseable file that may hold a plaintext PAT: keep the previous
            # (scrubbed) backup rather than copying it.
            return
        shutil.copy2(target, backup)
    except OSError as exc:
        _log.warning("Could not refresh config backup: %s", exc)


# Windows refuses to replace a file that another handle (a reader, an indexer, antivirus) holds open for a moment.
_REPLACE_ATTEMPTS = 8
_REPLACE_BACKOFF_SECONDS = 0.05


def _replace_with_retry(src, dst) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))


def _atomic_write_json(data: dict, target: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix="config.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_name, target)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def _write_json_locked(data: dict, target: Path, backup: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    # Keep a recoverable last-known-good file before replacing config. A stale
    # writer can no longer leave a truncated JSON file, and the preceding full
    # state is available if a caller bug ever writes the wrong object. PAT keys
    # are stripped from the backup (they live in secure_store only).
    if backup and target.exists():
        _refresh_backup(target)
    _atomic_write_json(data, target)


def sweep_legacy_secrets() -> None:
    """Startup pass: migrate any remaining plaintext tokens/PATs. Never raises."""
    try:
        secure_store.migrate_all()
    except Exception as exc:
        _log.error("legacy token sweep failed: %s", type(exc).__name__)
    try:
        load_config()  # migrates legacy PATs out of config.json (and scrubs copies)
    except Exception as exc:
        _log.error("legacy config sweep failed: %s", type(exc).__name__)
    try:
        # Finish a scrub interrupted after config.json was already cleaned.
        with _CONFIG_LOCK:
            _scrub_config_copies()
    except Exception as exc:
        _log.error("legacy config backup scrub failed: %s", type(exc).__name__)


def update_config(mutator) -> dict:
    """Read, mutate, and atomically persist config under one shared lock.

    Use this for feature-specific updates so a concurrent settings save cannot
    overwrite unrelated keys such as LLM profiles or MCP connections.
    """
    with _CONFIG_LOCK:
        current = load_config()
        updated = mutator(current)
        if updated is None:
            updated = current
        _write_config_locked(updated)
        return updated


def llm_profiles_with_plans(cfg: dict) -> list[dict]:
    # Plans sit under their own key so a rolled-back build never reads one as an OpenAI profile.
    return [*cfg.get("llm_profiles", []), *cfg.get("subscription_profiles", [])]


def sync_active_llm_profile(cfg: dict) -> None:
    """Resolve the active LLM profile from *cfg* and load it into the runtime
    registry. Shared by startup (web/app.py) and the /api/config/reload-llm
    endpoint so a hand-edited config.json can be picked up without a restart.

    Also syncs env vars from the active profile so legacy code paths that read
    os.environ (api_key_status endpoint, browser_worker, browser_agent) work
    after the legacy top-level api_key/gateway_user_id keys were migrated into
    llm_profiles[]. Without this, those paths see empty env vars and falsely
    report "not configured" or build broken browser-use clients.

    Cleans up temporary profiles (temporary=True) on every call — these are
    test configs that should not survive a server restart. Production profiles
    are never removed.
    """
    import os
    from llm.registry import load_profile, set_active_model

    profiles = cfg.get("llm_profiles", [])

    # Auto-remove temporary profiles — they're test configs that leaked into
    # config.json during a session and should not persist across restarts.
    # Only removes profiles flagged temporary=True AND not the active profile.
    _active_id = cfg.get("llm_active_profile", "")
    _cleaned = [p for p in profiles if not (p.get("temporary") and p.get("id") != _active_id)]
    if len(_cleaned) != len(profiles):
        cfg["llm_profiles"] = _cleaned
        profiles = _cleaned
        # Persist the cleanup so it survives across reloads
        try:
            from config import save_config as _save
            _save(cfg)
        except Exception:
            pass  # best-effort — don't block startup if write fails

    all_profiles = llm_profiles_with_plans(cfg)
    active_profile_id = cfg.get("llm_active_profile", "")
    active_profile = next((p for p in all_profiles if p.get("id") == active_profile_id), None)
    if active_profile is None and profiles:
        # Never a plan here: using one spends the user's subscription, so they have to pick it.
        active_profile = profiles[0]
    if not active_profile:
        return
    load_profile(active_profile)

    # Sync env vars from the active profile (post-migration: the legacy
    # top-level keys are gone, so app.py's startup env-var block skips them).
    if active_profile.get("api_key"):
        os.environ["ANTHROPIC_API_KEY"] = active_profile["api_key"]
    if active_profile.get("user_id"):
        os.environ["GATEWAY_USER_ID"] = active_profile["user_id"]
    if active_profile.get("base_url"):
        os.environ["LLM_GATEWAY_URL"] = active_profile["base_url"]
    if active_profile.get("api_key_header"):
        os.environ["GATEWAY_KEY_HEADER"] = active_profile["api_key_header"]
        os.environ["GATEWAY_USER_FIELD"] = "user"

    # Sync model selection: only apply legacy cfg["model"] if it belongs to the active profile
    cfg_model = cfg.get("model", "")
    if cfg_model and cfg_model in (active_profile.get("models") or []):
        try:
            set_active_model(cfg_model)
        except ValueError:
            pass


def migrate_llm_config(cfg: dict) -> bool:
    """Migrate legacy api_key/gateway_user_id to llm_profiles format.

    Returns True if a migration was performed (caller should save cfg).
    No-op if llm_profiles already exists or there is nothing to migrate.
    """
    if cfg.get("llm_profiles"):
        return False
    api_key = cfg.get("api_key", "")
    if not api_key:
        return False

    profile_id = str(uuid.uuid4())
    base_url = cfg.get("llm_gateway_url", "") or "https://llm-api.company.com/Unified"
    profile = {
        "id": profile_id,
        "name": "Enterprise Gateway",
        "type": "gateway",
        "base_url": base_url,
        "api_key": api_key,
        "api_key_header": "Ocp-Apim-Subscription-Key",
        "user_id": cfg.get("gateway_user_id", ""),
        "models": [],          # populated on first /v1/models call
        "active_model": cfg.get("model", ""),
    }
    cfg["llm_profiles"] = [profile]
    cfg["llm_active_profile"] = profile_id
    cfg.pop("api_key", None)
    cfg.pop("gateway_user_id", None)
    return True
