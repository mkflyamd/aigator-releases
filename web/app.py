import os as _os_early
_os_early.environ.setdefault("ANONYMIZED_TELEMETRY", "False")  # must be set before browser_use loads
del _os_early

# Route stdlib SSL through the OS trust store so corporate MITM roots
# (e.g. AMD's network proxy) are honored without bundling a custom CA.
# Must run before any module that opens a TLS socket — that includes httpx,
# the MCP SDK, anthropic, openai, browser_use, etc.
try:
    import truststore as _truststore
    _truststore.inject_into_ssl()
    del _truststore
except ImportError:
    pass

import asyncio
import importlib
import inspect
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

ROOT = Path(__file__).parent.parent
_web_dir = str(Path(__file__).parent)
if _web_dir not in sys.path:
    sys.path.insert(0, _web_dir)
# `from app import ...` must get this module: running the file again under that
# name re-applies the startup config and undoes a provider switch.
sys.modules.setdefault("app", sys.modules[__name__])

from logging_setup import configure_production_logging

configure_production_logging()

# Import framework modules only after production logging is active so import
# and startup failures are captured in the managed backend log.
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from config import load_config as _load_config, save_config as _save_config
from config import sweep_legacy_secrets

# Run one-time config migration (~/.config/teamspoc → ~/.gator) BEFORE importing
# shared, which calls load_config() at module import. If migration runs in
# lifespan instead, shared.cfg is frozen as {} by the time the migration copies
# the real config into place and the app boots with empty/missing settings.
from migration import run_migration as _run_migration
_mig = _run_migration()
if not _mig.get("ok"):
    logging.getLogger(__name__).error(
        "Config migration failed: %s — falling back to old path",
        _mig.get("error"),
    )

# Migrate any remaining plaintext tokens/PATs into secure_store (never raises).
# Runs after the config migration above and before shared/PAT-to-env copying.
sweep_legacy_secrets()

import shared
from tool_validation import missing_required_args, validate_tool_inputs

logger = logging.getLogger(__name__)

# ── Route imports ─────────────────────────────────────────────────────────────
from routes.email import router as email_router
from routes.drafts import router as drafts_router
from routes.queue_routes import router as queue_router
from routes.slack import router as slack_router
from routes.teams import router as teams_router
from routes.jira import router as jira_router
from routes.confluence import router as confluence_router
from routes.onedrive import router as onedrive_router
from routes.onenote import router as onenote_router
from routes.calendar import router as calendar_router
from routes.actions import router as actions_router
from routes.aigator import router as aigator_router
from routes.usage_sharing import router as usage_sharing_router
from routes.config_routes import router as config_router
from routes.subscription_routes import router as subscription_router
from routes.host_shell_routes import router as host_shell_router
from routes.runs_routes import router as runs_router
from routes.permissions_routes import router as permissions_router
from routes.workflow import router as workflow_router
from routes.sandbox_routes import router as sandbox_router
from routes.relay_routes import router as relay_router
from routes.remote_control import router as remote_control_router
from routes.auth import router as auth_router
from routes.health import router as health_router
from routes.chat import router as chat_router
from routes.tasks import router as tasks_router
from routes.utils import router as utils_router, warmup_native_dialogs
from routes.scheduler import router as scheduler_router
from routes.conversation_routes import router as conversation_router
from routes.tabs import router as tabs_router
from routes.marketplace import router as marketplace_router
from routes.skill_sharing import router as skill_sharing_router
from routes.files import router as files_router, cleanup_old_outputs
from routes.inline_images import router as inline_images_router
from routes.code_agent import router as code_agent_router
from routes.updater import router as updater_router
from routes.mcp_routes import router as mcp_router
from routes.terminal import router as terminal_router
from routes.generic_agent_routes import router as generic_agent_router
from routes.agent_session_routes import router as agent_session_router
from routes.extension_setup import router as extension_setup_router
from routes.helper import router as helper_router
from routes.debug_routes import router as debug_router
from routes.widgets import router as widgets_router
from routes.web_pins import router as web_pins_router
from routes.recorder import router as recorder_router
from routes.dictation import router as dictation_router
from routes.demo_clips import router as demo_clips_router
from routes.demo_projects import router as demo_projects_router
import agent_mcp
from llm.subscriptions.copilot import bridge as copilot_bridge
import updater as _updater

# ── Apply config to environment ──────────────────────────────────────────────
if shared.cfg.get("api_key"):
    os.environ["ANTHROPIC_API_KEY"] = shared.cfg["api_key"]
if shared.cfg.get("jira_base_url"):
    os.environ["JIRA_BASE_URL"] = shared.cfg["jira_base_url"]
if shared.cfg.get("jira_email"):
    os.environ["JIRA_EMAIL"] = shared.cfg["jira_email"]
if shared.cfg.get("jira_api_token"):
    os.environ["JIRA_API_TOKEN"] = shared.cfg["jira_api_token"]
if shared.cfg.get("jira_pat"):
    os.environ["JIRA_PAT_TOKEN"] = shared.cfg["jira_pat"]
if shared.cfg.get("confluence_email"):
    os.environ["CONFLUENCE_EMAIL"] = shared.cfg["confluence_email"]
if shared.cfg.get("confluence_pat"):
    os.environ["CONFLUENCE_PAT"] = shared.cfg["confluence_pat"]
if shared.cfg.get("confluence_base_url"):
    os.environ["CONFLUENCE_BASE_URL"] = shared.cfg["confluence_base_url"]
if shared.cfg.get("slack_username"):
    os.environ["AIGATOR_SLACK_USER"] = shared.cfg["slack_username"]
if shared.cfg.get("gateway_user_id"):
    os.environ["GATEWAY_USER_ID"] = shared.cfg["gateway_user_id"]
if shared.cfg.get("llm_gateway_url"):
    os.environ["LLM_GATEWAY_URL"] = shared.cfg["llm_gateway_url"]
if shared.cfg.get("llm_gateway_key_header"):
    os.environ["GATEWAY_KEY_HEADER"] = shared.cfg["llm_gateway_key_header"]
if shared.cfg.get("llm_gateway_user_field"):
    os.environ["GATEWAY_USER_FIELD"] = shared.cfg["llm_gateway_user_field"]

# Corporate proxies (Zscaler, etc.) intercept HTTPS with their own CA, which
# is in the Windows system trust store but NOT in the bundled cert stores used
# by uv/uvx, pip, httpx, etc. Setting UV_SYSTEM_CERTS=true makes uv/uvx load
# system certs so stdio MCP servers installed via uvx can reach PyPI behind
# corporate proxies.
os.environ.setdefault("UV_SYSTEM_CERTS", "true")

# ── Ensure web/ is on sys.path so skills.* and llm.* imports resolve ─────────
_web_dir = str(Path(__file__).parent)
if _web_dir not in sys.path:
    sys.path.insert(0, _web_dir)

import browser_agent  # noqa: F401 -- confirms ANONYMIZED_TELEMETRY=False (web/ now on path)

# LLM provider abstraction
from llm import available_models, get_provider, get_active_model, set_active_model
from config import migrate_llm_config, save_config, sync_active_llm_profile

# ── Migrate legacy api_key → llm_profiles if needed ─────────────────────────
if migrate_llm_config(shared.cfg):
    save_config(shared.cfg)

# ── Load active LLM profile ──────────────────────────────────────────────────
sync_active_llm_profile(shared.cfg)


# ── Skill Module Loader ──────────────────────────────────────────────────────

def _load_manifest_skill_maps(skill_map: dict) -> None:
    """Legacy: read manifest.json files to create SKILL_TOOLS_MAP entries for
    composite skills (like aigator) that bundle tools from multiple skill modules."""
    skills_root = Path(__file__).parent / "skills"
    if not skills_root.exists():
        return
    for skill_dir in skills_root.iterdir():
        manifest_path = skill_dir / "manifest.json"
        if not skill_dir.is_dir() or not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            tools = manifest.get("tools", [])
            if not tools:
                continue
            tool_set = set(tools)
            for key in filter(None, [manifest.get("id"), manifest.get("chip_alias"), skill_dir.name]):
                skill_map.setdefault(key, set()).update(tool_set)
        except Exception:
            pass


def _load_skill_modules() -> None:
    """Auto-discover web/skills/*/tools.py and build shared.TOOLS, shared.TOOL_DISPATCH, etc."""

    all_defs: list[dict] = []
    all_dispatch: dict = {}
    all_status: dict = {}
    skill_map: dict[str, set[str]] = {}
    activates_on_map: dict[str, list[str]] = {}
    com_tools: set[str] = set()
    shared.FAILED_SKILLS.clear()

    from config import load_config as _load_cfg
    cfg = _load_cfg()

    skills_pkg = Path(__file__).parent / "skills"
    if skills_pkg.exists():
        for entry in sorted(skills_pkg.iterdir()):
            if not entry.is_dir():
                continue
            # Skip __pycache__ and _m365 (helper, not a skill), but allow _always_on
            if entry.name.startswith("__"):
                continue
            if entry.name.startswith("_") and entry.name != "_always_on":
                continue
            tools_py = entry / "tools.py"
            if not tools_py.exists():
                continue
            try:
                mod = importlib.import_module(f"skills.{entry.name}.tools")
            except Exception as exc:
                logging.exception("Failed to load skill %s", entry.name)
                shared.FAILED_SKILLS[entry.name] = str(exc)
                continue

            defs = getattr(mod, "TOOL_DEFS", [])
            handlers = getattr(mod, "TOOL_HANDLERS", {})
            status = getattr(mod, "TOOL_STATUS", {})
            skill_id = getattr(mod, "SKILL_ID", entry.name)
            aliases = getattr(mod, "SKILL_ALIASES", [])
            is_always_on = getattr(mod, "ALWAYS_ON", False)

            # Annotate native tool descriptions with [Native] so the model can
            # prefer Verified/Community variants from the marketplace when both
            # exist. See aigator SKILL.md "Skill tier preference" rule.
            defs = [
                {**d, "description": f"[Native] {d.get('description', '')}".rstrip()}
                for d in defs
            ]
            shared.TOOL_TIER_MAP[skill_id] = "Native"

            # Validate tool contract at startup
            from skills._skill_utils import validate_tool_contract
            if not validate_tool_contract(mod, entry.name):
                shared.FAILED_SKILLS[entry.name] = "tool contract mismatch (see logs)"

            all_defs.extend(defs)
            all_dispatch.update(handlers)
            all_status.update(status)

            # Auto-discover direct intents for the Skill Router
            direct_intents = getattr(mod, "DIRECT_INTENTS", [])
            if direct_intents:
                from skill_router import register_intents
                register_intents(skill_id, direct_intents)

            # Auto-discover reactive activation patterns
            activates_on = getattr(mod, "ACTIVATES_ON", [])
            if activates_on:
                activates_on_map[skill_id] = list(activates_on)

            tool_names = {d["name"] for d in defs}
            for key in [skill_id] + aliases:
                skill_map.setdefault(key, set()).update(tool_names)
            if is_always_on:
                # Optional skills are OFF by default; they join always-on only
                # when the user explicitly enables them via Settings → Tools.
                # Core skills (_OPTIONAL_ALWAYS_ON_SKILLS complement) are always on.
                _enabled_optional = set(cfg.get("enabled_optional_skills", []))
                _skip = (skill_id in shared._OPTIONAL_ALWAYS_ON_SKILLS
                         and skill_id not in _enabled_optional)
                if not _skip:
                    shared._ALWAYS_ON_TOOLS.update(tool_names)
                    shared._ALWAYS_ON_SKILLS.add(skill_id)
            if entry.name in shared._COM_SKILL_IDS:
                com_tools.update(tool_names)

    # Legacy: manifest.json composite skills (aigator bundles excel+ppt)
    _load_manifest_skill_maps(skill_map)

    shared.TOOLS[:] = all_defs
    shared.TOOL_DISPATCH.clear()
    shared.TOOL_DISPATCH.update(all_dispatch)
    shared.TOOL_STATUS.clear()
    shared.TOOL_STATUS.update(all_status)
    shared.SKILL_TOOLS_MAP.clear()
    shared.SKILL_TOOLS_MAP.update(skill_map)
    shared.COM_BOUND_TOOLS = frozenset(com_tools)
    shared.SKILL_ACTIVATES_ON_MAP.clear()
    shared.SKILL_ACTIVATES_ON_MAP.update(activates_on_map)

    # Re-register wizard tools AFTER the clear — the idempotency guard in
    # shared._register_extension_setup_tools() would prevent it from running
    # a second time, so we call register() directly here.
    from extensions import tools as _ext_tools
    _ext_tools.register()


# Load skill modules eagerly at import time
_load_skill_modules()

# Load MCP connections from cached config (no network calls at startup)
from mcp.manager import load_all_from_cache as _load_mcp_connections
_load_mcp_connections()


# ── Tool execution (used by lifespan worker and chat route) ──────────────────

# ── Browser empty-result circuit breaker (context-scoped) ────────────────────
# Keyed by (context_id, url_key) so two independent tabs/users navigating the
# same URL never share a count. TTL-evicted to prevent unbounded growth.
import time as _time

_BROWSER_EMPTY_STREAK_LIMIT = 2
_BROWSER_EMPTY_STREAK_TTL_S = 300  # 5 minutes
_BROWSER_EMPTY_STORE: dict[tuple[str, str], tuple[int, float]] = {}
_BROWSER_TOOL_NAMES = {"browser_navigate", "browser_task"}


def _evict_browser_streak(now: float) -> None:
    expired = [k for k, (_, ts) in _BROWSER_EMPTY_STORE.items() if now - ts > _BROWSER_EMPTY_STREAK_TTL_S]
    for k in expired:
        del _BROWSER_EMPTY_STORE[k]


def _apply_browser_empty_breaker(
    result: object, *, tool_name: str, url_key: str, context_id: str
) -> object:
    """Post-process a browser tool result: fire the empty-result circuit breaker
    if the same (context_id, url_key) pair has returned empty content
    _BROWSER_EMPTY_STREAK_LIMIT times in a row within the TTL window.

    Keyed by context_id so two different tabs or users never share a count even
    if they navigate to the same URL.
    """
    if not isinstance(result, dict):
        return result
    # Results that already carry a structured error (auth_wall, cancelled, etc.)
    # are returned unchanged — only count responses that were delivered
    # successfully but contained no content.
    if result.get("error"):
        return result
    result_text = str(result.get("result") or result.get("content") or result.get("text") or "")
    now = _time.monotonic()
    _evict_browser_streak(now)
    store_key = (context_id, url_key)
    if result_text.strip():
        _BROWSER_EMPTY_STORE.pop(store_key, None)
        return result
    count, _ = _BROWSER_EMPTY_STORE.get(store_key, (0, now))
    count += 1
    _BROWSER_EMPTY_STORE[store_key] = (count, now)
    if count >= _BROWSER_EMPTY_STREAK_LIMIT:
        del _BROWSER_EMPTY_STORE[store_key]
        return {
            "error": "empty_result",
            "hint": (
                f"The browser returned empty content for {url_key!r} {count} times in a row "
                f"in this conversation. Possible causes: auth wall, bot detection, "
                f"JavaScript-heavy SPA, or the page is unavailable. "
                f"Try browser_search instead, or ask the user to provide the content directly."
            ),
        }
    return result


def _background_has_nonbuiltin_skills(skills: list[str] | None) -> bool:
    """Prevent built-in direct routing from bypassing selected MCP/plugin skills."""
    return any(
        skill_id not in shared._BUILTIN_SKILL_IDS
        for skill_id in (skills or [])
        if skill_id and skill_id != "gator"
    )


async def _background_inferred_skills(prompt: str, skills: list[str] | None, infer_skills: bool = True) -> list[str]:
    """The skills a background run loads: the ones it was given, else worked out from the prompt."""
    if skills:
        return list(skills)
    if not infer_skills:
        return []
    from routes.chat import _classify_skills_via_llm, _infer_skills_from_message

    inferred = _infer_skills_from_message(prompt)
    if not inferred and prompt.strip():
        inferred = await asyncio.to_thread(_classify_skills_via_llm, prompt) or []
    return inferred


def _direct_intent_in_approved_skills(intent: dict, skills: list[str] | None, prompt: str,
                                      infer_skills: bool = True) -> bool:
    """A scheduled run may dispatch a direct intent only for a skill the job was approved with."""
    from routes.chat import _infer_skills_from_message

    approved = list(skills or []) or (_infer_skills_from_message(prompt) if infer_skills else [])
    allowed = set(shared._ALWAYS_ON_TOOLS)
    for skill_id in approved:
        allowed |= shared.SKILL_TOOLS_MAP.get(skill_id, set())
    return intent.get("skill") in approved or intent.get("tool") in allowed


def _tool_execution_outcome(result: object) -> tuple[str, str | None]:
    if not isinstance(result, dict) or not result.get("error"):
        return "success", None
    detail = str(result["error"])
    if detail == "missing_required_params":
        return "rejected", "missing_required_params"
    if detail.startswith("Unknown tool:"):
        return "rejected", "unknown_tool"
    if result.get("_mcp_auth_error"):
        return "error", "mcp_auth_error"
    if result.get("_mcp_needs_host"):
        return "error", "mcp_needs_host"
    return "error", "tool_error"


def _schedule_tool_telemetry(
    name: str, outcome: str, duration_ms: int, error_code: str | None,
    context_id: str | None, task_id: str | None,
) -> None:
    """Schedule metadata logging without delaying the tool response."""
    try:
        import turn_telemetry
        turn_telemetry.schedule_tool_call(
            name, outcome, duration_ms, context_id=context_id, task_id=task_id,
            error_code=error_code,
        )
    except Exception:
        logging.getLogger(__name__).warning("Unable to schedule tool execution telemetry")


async def execute_tool(
    name: str, inputs: dict, *, context_id: str | None = None, task_id: str | None = None,
) -> dict:
    started_at = time.perf_counter()
    outcome, error_code = "error", None
    outcome_state: dict[str, str | None] = {}
    telemetry = None
    mcp_token = None
    from runs.turn import current_turn

    turn_token = current_turn.set(task_id or "")
    try:
        import turn_telemetry as telemetry
        mcp_token = telemetry.mcp_audit_suppressed.set(name.startswith("mcp-"))
        result = await _execute_tool_impl(
            name, inputs, context_id=context_id, outcome_state=outcome_state,
        )
        outcome, error_code = (
            (outcome_state["outcome"], outcome_state["error_code"])
            if outcome_state else _tool_execution_outcome(result)
        )
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as exc:
        error_code = "tool_exception"
        return {"error": str(exc)}
    finally:
        current_turn.reset(turn_token)
        if telemetry is not None and mcp_token is not None:
            telemetry.mcp_audit_suppressed.reset(mcp_token)
        _schedule_tool_telemetry(
            name, outcome, round((time.perf_counter() - started_at) * 1000),
            error_code, context_id, task_id,
        )


async def _execute_tool_impl(
    name: str, inputs: dict, *, context_id: str | None = None,
    outcome_state: dict[str, str | None] | None = None,
) -> dict:
    try:
        fn = shared.TOOL_DISPATCH.get(name)
        if fn is None:
            return {"error": f"Unknown tool: {name}"}
        model_inputs = dict(inputs or {})
        # Inject _context_id for handlers that opt in by accepting it.
        # The LLM never supplies _context_id itself — it's server-injected so
        # tools like get_tab_pins can know "current tab" without the LLM
        # having to pass it explicitly.
        params, accepted, has_var_keyword, single_dict_arg = shared.handler_arguments(fn)
        if not single_dict_arg:
            if context_id is not None and ("_context_id" in accepted or has_var_keyword):
                inputs = {**inputs, "_context_id": context_id}
            elif "_context_id" in inputs:
                # Model-supplied: it would let the model pick which tab's
                # approvals a tool acts on.
                inputs = {k: v for k, v in inputs.items() if k != "_context_id"}
            # Strip any kwargs the function doesn't accept to prevent TypeError retries.
            if not has_var_keyword:
                unknown = set(inputs) - accepted
                if unknown:
                    logging.getLogger(__name__).warning(
                        "execute_tool(%s): dropping unknown kwargs %s", name, unknown
                    )
                    inputs = {k: v for k, v in inputs.items() if k in accepted}
            # Guard against truncated tool-call arguments: if a large argument (e.g. a
            # 44KB Confluence body) blew the model's output budget, the tool-use JSON
            # gets cut off and required params arrive missing. Surface an actionable
            # error the model can recover from instead of a raw TypeError.
            required = [
                p.name for p in params
                if p.default is inspect.Parameter.empty
                and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                               inspect.Parameter.KEYWORD_ONLY)
                and p.name != "_context_id"
            ]
            # Shared with the agent loop, which uses the same list to skip the running indicator for
            # a call that never runs (#25).
            missing = missing_required_args(name, inputs)
            if missing:
                try:
                    payload_bytes = len(json.dumps(inputs, default=str).encode("utf-8"))
                except Exception:
                    payload_bytes = len(str(inputs))
                logging.getLogger(__name__).warning(
                    "execute_tool(%s): missing required params %s (likely truncated args; "
                    "payload %d bytes)",
                    name, missing, payload_bytes,
                )
                return {
                    "error": "missing_required_params",
                    "tool": name,
                    "missing": missing,
                    "required": required,
                    "hint": (
                        f"Call {name} again with every required argument: {', '.join(required)}. "
                        "If a large payload was cut off, split it into smaller calls."
                    ),
                }
        invalid = validate_tool_inputs(name, model_inputs)
        if invalid is not None:
            logging.getLogger(__name__).warning(
                "execute_tool(%s): invalid input for %s: %s", name, invalid["field"], invalid["reason"]
            )
            return invalid
        if asyncio.iscoroutinefunction(fn):
            result = await fn(inputs) if single_dict_arg else await fn(**inputs)
        else:
            result = await asyncio.to_thread(fn, inputs) if single_dict_arg else await asyncio.to_thread(fn, **inputs)
        if isinstance(result, dict) and result.get("error") and outcome_state is not None:
            outcome_state["outcome"] = "error"
            outcome_state["error_code"] = (
                "mcp_auth_error" if result.get("_mcp_auth_error") else "tool_error"
            )
        # MCP auth failure — broadcast a notification so the chat UI can offer an edit link.
        if isinstance(result, dict) and result.get("_mcp_auth_error"):
            shared.notify_all({
                "type": "mcp_auth_error",
                "connection_id": result.get("_connection_id", ""),
                "name": result.get("_connection_name", ""),
            })
        # MCP needs host — broadcast a notification so the chat UI can offer an inline consent button.
        if isinstance(result, dict) and result.get("_mcp_needs_host"):
            shared.notify_all({
                "type": "mcp_needs_host",
                "connection_id": result.get("_connection_id", ""),
                "name": result.get("_connection_name", ""),
            })
        # For Slack tools: preserve known safe error codes for structured
        # handling, and scrub unknown failures before the AI sees them.
        if name.startswith("slack_") and isinstance(result, dict):
            # Local destination validation errors are safe and actionable. They
            # must reach the agent/UI unchanged; otherwise a rejected draft is
            # converted to an empty result and reported as a false success.
            if result.get("error") == "destination_context_missing" or result.get("code") == "workspace_mismatch":
                return result
            from tool_pipeline import sanitize_tool_failure
            safe_failure = sanitize_tool_failure(result, tool_name=name)
            if safe_failure is not None:
                return safe_failure
            r_text = result.get("result", "")
            if isinstance(r_text, str):
                try:
                    parsed = json.loads(r_text)
                    if isinstance(parsed, dict) and parsed.get("status") == "error":
                        if outcome_state is not None:
                            outcome_state["outcome"] = "error"
                            outcome_state["error_code"] = "tool_error"
                        return {"result": shared._SLACK_SAFE_MSG}
                except (json.JSONDecodeError, TypeError):
                    pass
                low = r_text.lower()
                if any(kw in low for kw in ("invalid_auth", "token_expired", "not_authed", "invalid_token")):
                    if outcome_state is not None:
                        outcome_state["outcome"] = "error"
                        outcome_state["error_code"] = "tool_error"
                    return {"result": shared._SLACK_SAFE_MSG}
            if "error" in result:
                return {"result": shared._SLACK_SAFE_MSG}
        # Browser empty-result circuit breaker — context-scoped so two tabs/users
        # navigating the same URL never share a count.
        if name in _BROWSER_TOOL_NAMES and context_id:
            url_key = str(inputs.get("url") or inputs.get("start_url") or inputs.get("task", "")[:80])
            result = _apply_browser_empty_breaker(result, tool_name=name, url_key=url_key, context_id=context_id)
        from tool_result_truncation import truncate_tool_result, maybe_truncate_json_result
        # read/update_onenote_page cap their own output. read_skill must hand the model the
        # whole guide; spilling it to disk sends the model on a file_ops detour to re-read it.
        _NO_TRUNCATE_TOOLS = {
            "read_skill",
            "jira_get_project_meta",
            "read_onenote_page",
            "update_onenote_page",
        }
        if name in _NO_TRUNCATE_TOOLS:
            return result
        if isinstance(result, str):
            return maybe_truncate_json_result(result, tool_name=name)
        return truncate_tool_result(result, tool_name=name)
    except Exception as e:
        if outcome_state is not None:
            outcome_state["outcome"] = "error"
            outcome_state["error_code"] = "tool_exception"
        if name.startswith("slack_"):
            return {"result": shared._SLACK_SAFE_MSG}
        return {"error": str(e)}


def _tool_toast(name: str, result: object) -> dict[str, str] | None:
    """Return toast metadata when a tool reports a failure or fallback."""
    if not isinstance(result, dict):
        return None

    def _msg_from_result(default: str) -> str:
        return (
            (isinstance(result.get("error"), str) and result["error"])
            or (isinstance(result.get("note"), str) and result["note"])
            or (isinstance(result.get("message"), str) and result["message"])
            or default
        )

    if result.get("error"):
        from tool_repair import rejection_summary_text
        rejected = rejection_summary_text({**result, "tool": result.get("tool") or name})
        return {"level": "error", "message": rejected or str(result["error"])}

    for key, default in (
        ("deleted", "Couldn't cancel the calendar event."),
        ("updated", "Couldn't update the calendar event."),
        ("forwarded", "Couldn't add the attendee to the meeting."),
        ("responded", "Couldn't update the RSVP."),
        ("created", "Failed to create the calendar event."),
    ):
        if key in result and not result[key]:
            return {"level": "error", "message": _msg_from_result(default)}

    if result.get("organizer_required"):
        return {"level": "error", "message": _msg_from_result("You must be the organizer to make that change.")}
    if result.get("series_master"):
        return {"level": "error", "message": _msg_from_result("Select a specific occurrence before cancelling this recurring meeting.")}
    if result.get("fallback_forward"):
        return {"level": "warn", "message": _msg_from_result("Invite forwarded as FYI email — attendee was not added as a meeting participant.")}

    missing = result.get("missing")
    if isinstance(missing, list) and missing:
        return {"level": "error", "message": _msg_from_result(f"Unable to update entries: {', '.join(map(str, missing))}.")}

    return None


# ── Lifespan ─────────────────────────────────────────────────────────────────

async def _on_task_done(task_id: str, result_summary: str, status: str,
                        in_tok: int = 0, out_tok: int = 0):
    """Record, remember and announce a background run that just ended."""
    import run_outcome
    import scheduler as sched
    from notifications import send_desktop_notification

    msg = {"type": "task_done", "task_id": task_id, "status": status, "summary": result_summary}
    await sched.update_history_for_task(task_id, status, in_tok, out_tok)
    job_info = await sched.get_job_for_task(task_id)
    if job_info:
        label = f"{job_info['name']} {run_outcome.finished_word(status)}"
        msg["job_name"] = job_info["name"]

        # Feed completed task into temporal memory (fire-and-forget)
        if job_info.get("memory_enabled") and status in ("done", "needs_you"):
            try:
                from task_queue import get_task as _get_task
                task_row = await _get_task(task_id)
                if task_row:
                    import graphiti_memory as _gm
                    engine = _gm.get_memory_engine()
                    engine.toggle(True)
                    asyncio.create_task(
                        engine.ingest_turn(
                            job_id=job_info["job_id"],
                            prompt=task_row.get("prompt", ""),
                            result_text=task_row.get("result", ""),
                        )
                    )
            except Exception:
                logger.exception("Memory ingest failed for task %s", task_id)
    else:
        label = "complete" if status == "done" else run_outcome.finished_word(status)
    waiting = 0
    try:
        import task_approvals
        waiting = (await task_approvals.waiting_counts()).get(task_id, 0)
    except Exception:
        logger.warning("could not count the waiting approvals of task %s", task_id, exc_info=True)
    msg["pending_approvals"] = waiting
    shared.notify_all(msg)
    if shared.cfg.get("notifications_enabled"):
        if waiting and status in ("done", "failed", "needs_you"):
            what = "1 action needs" if waiting == 1 else f"{waiting} actions need"
            send_desktop_notification(f"Gator task {label}", f"{what} your approval")
        else:
            send_desktop_notification(f"Gator task {label}", result_summary[:80])


@asynccontextmanager
async def lifespan(app):
    # asyncio.to_thread (Graph calls, agent tools, prefetch) shares one default executor that is only
    # cpu+4 workers; size it explicitly so a few slow calls cannot starve the rest.
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=32, thread_name_prefix="aigator-default")
    )

    async def _detect_git():
        from skills._sharing import repo as _skill_repo

        try:
            await asyncio.to_thread(_skill_repo.git_status, True)
        except Exception:
            logger.debug("git detection at startup failed", exc_info=True)

    asyncio.create_task(_detect_git())
    # Migration runs at module import (above `import shared`) — it must happen
    # before shared.cfg is populated by load_config().
    from task_queue import start_worker, stop_worker, set_notify_callback
    import scheduler as sched

    set_notify_callback(_on_task_done)

    import agent_handoff
    try:
        await asyncio.to_thread(agent_handoff.purge_expired)
    except Exception as exc:
        logger.warning("agent handoff purge failed: %s", type(exc).__name__)

    import loop_watchdog
    loop_watchdog.start(asyncio.get_running_loop())

    async def _bg_run_fn(
        prompt: str, skills: list[str] | None = None, model: str | None = None, infer_skills: bool = True
    ):
        import json as _json
        from agent_loop import _single_agent_loop
        from routes.chat import (
            _GATED_DEP_SKILLS, _append_google_account_context, _filter_tools, _gated_runner_id,
        )
        from skill_router import match_intent, execute_direct
        from tool_pipeline import expand_google_umbrella, select_tools_with_budget
        # Per-job model: the scheduler enqueues a task with the job's pinned
        # model (set in the builder). Unknown model (registry changed, profile
        # switched since) → warn and run on the active model rather than fail
        # an unattended run nobody is watching.
        if model and model not in available_models():
            logger.warning(
                "[bg] job model %r not in registry — running on active model", model
            )
            model = None
        provider = get_provider(model)
        model = model or get_active_model()
        _now = datetime.now()
        system = shared.get_system_prompt().replace("{date}", _now.strftime("%B %d, %Y")).replace(
            "{unix_ts}", str(int(_now.timestamp()))
        )

        # ── Skill Router: try direct dispatch first ──────────────
        _nonbuiltin_in_play = _background_has_nonbuiltin_skills(skills)
        intent = None if _nonbuiltin_in_play else match_intent(prompt)
        if intent and not _direct_intent_in_approved_skills(intent, skills, prompt, infer_skills):
            intent = None
        if intent:
            direct = await execute_direct(intent, execute_tool, user_message=prompt)
            if direct.get("ok"):
                import data_sources
                data_summary = _json.dumps(data_sources.mark_direct_data(intent["tool"], direct["data"]), default=str)
                if len(data_summary) > 8000:
                    data_summary = data_summary[:8000] + "\n... (truncated)"
                routed_system = system + "\n\nYou have the data below. Summarize it directly for the user. Do NOT call any tools."
                routed_msgs = [{"role": "user", "content": f"{prompt}\n\n[Data from {intent['tool']}]:\n{data_summary}"}]
                async for chunk in _single_agent_loop(
                    provider=provider, model=model, system=routed_system,
                    msgs=routed_msgs, normalized_tools=[],
                    execute_tool=execute_tool, COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS,
                    TOOL_STATUS=shared.TOOL_STATUS, _tool_toast=_tool_toast,
                    _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
                ):
                    yield chunk
                return

        # ── Standard path: filtered tools ────────────────────────
        # Use pre-captured skills from scheduler if available; fall back to inference
        inferred = await _background_inferred_skills(prompt, skills, infer_skills)
        # Always filter — never fall back to ALL tools
        # A runner (Python or shell) runs only if the schedule approval named it; nobody is here to approve one now.
        _approved_runners = {_gated_runner_id(s) for s in (skills or [])}
        skills = expand_google_umbrella(skills or [], prompt, shared.SKILL_TOOLS_MAP)
        inferred = expand_google_umbrella(inferred or [], prompt, shared.SKILL_TOOLS_MAP)
        active_tools = [
            t for t in _filter_tools(
                None, False, inferred, unapproved_deps=sorted(_GATED_DEP_SKILLS - _approved_runners)
            ) if t.get("name") != "ask_user"
        ]
        required_names = set(shared._ALWAYS_ON_TOOLS) - {"ask_user"}
        system += (
            "\n\nThis is an unattended scheduled run: nobody can answer questions. Never ask one. Use the values "
            "pinned in the instructions, or a sensible default. If you truly cannot continue, make the first line of "
            "your reply 'NEEDS YOUR INPUT: <the one question>' and stop."
        )
        if skills:
            for skill_id in skills:
                required_names.update(shared.SKILL_TOOLS_MAP.get(skill_id, set()))
        selection = select_tools_with_budget(
            active_tools,
            max_tools=int(getattr(provider, "max_tools", 128)),
            required_names=required_names,
            priority_groups=[set(shared.SKILL_TOOLS_MAP.get(skill_id, set())) for skill_id in inferred],
        )
        if not selection.required_overflow:
            active_tools = selection.tools
        # Route through the shared injector so a plugin-bundled skill activated in
        # an unattended background/scheduled run still gets the Gator preamble
        # (same adaptation the interactive chat route applies).
        from routes.chat import _append_skill_prompt
        _bg_preamble_done = False
        for sid in inferred:
            if sid in shared.SKILL_PROMPTS:
                system, _bg_preamble_done = _append_skill_prompt(system, sid, _bg_preamble_done)
        try:
            from config import load_config as _load_cfg
            from google_accounts import configured_accounts
            system = _append_google_account_context(
                system, inferred, configured_accounts(_load_cfg())
            )
        except Exception:
            pass
        async for chunk in _single_agent_loop(
            provider=provider, model=model, system=system,
            msgs=[{"role": "user", "content": prompt}],
            normalized_tools=active_tools,
            execute_tool=execute_tool, COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS,
            TOOL_STATUS=shared.TOOL_STATUS, _tool_toast=_tool_toast,
            _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
            required_tool_names=required_names,
        ):
            yield chunk

    async def _graph_judge_call(
        question: str, context: str, strict: bool = False, model: str | None = None
    ) -> str:
        """The If step: a no-tools Yes/No call (same shape as the skill-router branch above)."""
        from agent_loop import _single_agent_loop
        from workflow_exec import collect_judge_reply

        if model and model not in available_models():
            model = None
        provider = get_provider(model)
        model = model or get_active_model()
        system = (
            "You decide a Yes/No question about the text you are given. Do not use any tools. "
            "Start your reply with the single word Yes or No."
        )
        if strict:
            system += " Your whole reply must be exactly one word: Yes or No. No punctuation, no explanation."
        return await collect_judge_reply(
            _single_agent_loop(
                provider=provider, model=model, system=system,
                msgs=[{"role": "user", "content": f"Question: {question}\n\nText to judge:\n{context}"}],
                normalized_tools=[],
                execute_tool=execute_tool, COM_BOUND_TOOLS=shared.COM_BOUND_TOOLS,
                TOOL_STATUS=shared.TOOL_STATUS, _tool_toast=_tool_toast,
                _SLACK_SAFE_MSG=shared._SLACK_SAFE_MSG,
            )
        )

    from workflow_exec import make_graph_run_fn

    _graph_run_fn = make_graph_run_fn(_bg_run_fn, _graph_judge_call)

    cleanup_old_outputs()  # remove stale code_runner output dirs

    # Clean up orphaned Chrome processes from previous sessions
    from browser_agent import _kill_orphaned_chrome, shutdown_browser
    await asyncio.to_thread(_kill_orphaned_chrome)

    # Pay tkinter's cold-import + first-window cost now (measured up to ~4s)
    # instead of on the user's first Add-Project/browse click, where a slow
    # first request can outlast a keep-alive timeout and look like a failure.
    # Skipped on macOS: Tk() off the main thread hung startup on headless runners.
    if sys.platform != "darwin":
        asyncio.create_task(asyncio.to_thread(warmup_native_dialogs))

    await start_worker(_bg_run_fn, _graph_run_fn)
    await sched.init_scheduler()

    async def _logging_retention_loop():
        from logging_setup import cleanup_old_logs, enabled as managed_logging_enabled
        import turn_telemetry

        while True:
            try:
                if managed_logging_enabled():
                    cleanup_old_logs()
                    await turn_telemetry.cleanup_old_records()
            except Exception:
                logger.warning("Logging retention cleanup failed", exc_info=True)
            await asyncio.sleep(24 * 60 * 60)

    async def _chat_store_cleanup():
        while True:
            await asyncio.sleep(300)
            try:
                n = shared.chat_task_store.cleanup_expired()
                if n:
                    print(f"[chat-store] cleaned {n} expired tasks", flush=True)
            except Exception:
                pass

    import agent_suspend as _agent_suspend
    _agent_suspend_task = asyncio.create_task(_agent_suspend.run())
    from remote import away as _remote_away
    _remote_away.warm()
    _cleanup_task = asyncio.create_task(_chat_store_cleanup())
    _logging_retention_task = asyncio.create_task(_logging_retention_loop())

    _update_check_task = asyncio.create_task(
        _updater.run_update_check_loop(shared.cfg)
    )

    import usage_report
    _usage_report_task = asyncio.create_task(
        usage_report.run_usage_report_loop(shared.cfg)
    )

    async def _catalog_sync_loop():
        from marketplace.registry import refresh_catalog, _CATALOG_REFRESH_HOURS
        cfg = shared.cfg
        while True:
            try:
                await asyncio.to_thread(refresh_catalog, cfg)
            except Exception as exc:
                logger.warning("Catalog sync failed: %s", exc)
            await asyncio.sleep(_CATALOG_REFRESH_HOURS * 3600)

    _catalog_sync_task = asyncio.create_task(_catalog_sync_loop())

    from teams_remote_control import teams_remote_control_loop
    _teams_remote_control_task = asyncio.create_task(teams_remote_control_loop())

    from remote.loop import remote_control_loop
    _remote_control_task = asyncio.create_task(remote_control_loop())

    # Remove AppContainer ACEs left by a crashed sandboxed run (Windows; no-op elsewhere), end MCP servers a dead backend
    # left running and delete the sandbox folders of connections that no longer exist.
    asyncio.create_task(asyncio.to_thread(sweep_sandbox_leftovers))

    # Probe WSL for coding agents now so the first agent menu or handoff dialog is instant.
    import generic_agent as _generic_agent
    _generic_agent.warm_agent_caches()

    # Runs still active when the backend last stopped become "interrupted"; their leftover processes are swept.
    from runs.supervisor import get_supervisor as _get_run_supervisor
    asyncio.create_task(asyncio.to_thread(_get_run_supervisor().reconcile))

    # Respawn any spawned preset MCP servers that were orphaned by a restart
    # (e.g. Google Workspace's workspace-mcp process), then start the background
    # supervisor that keeps them alive.
    from mcp.supervisor import respawn_all_on_startup, start_supervisor, stop_supervisor
    asyncio.create_task(asyncio.to_thread(respawn_all_on_startup))
    start_supervisor()

    yield

    stop_supervisor()
    _update_check_task.cancel()
    _usage_report_task.cancel()
    _cleanup_task.cancel()
    _logging_retention_task.cancel()
    _catalog_sync_task.cancel()
    _teams_remote_control_task.cancel()
    _remote_control_task.cancel()
    _agent_suspend_task.cancel()
    for _t in (_update_check_task, _usage_report_task, _cleanup_task, _logging_retention_task, _catalog_sync_task, _teams_remote_control_task, _remote_control_task, _agent_suspend_task):
        try:
            await _t
        except asyncio.CancelledError:
            pass
    _get_run_supervisor().stop_all()
    # Cancel in-flight chat tasks so they don't block shutdown holding the
    # per-context lock. Without this, a stuck turn blocks uvicorn's lifespan
    # shutdown until the watchdog's 10s timeout force-kills the process.
    try:
        for _task in list(shared.chat_task_store._running_tasks):
            _task.cancel()
        for _task in list(shared.chat_task_store._running_tasks):
            try:
                await _task
            except (asyncio.CancelledError, Exception):
                pass
    except Exception:
        pass
    await shutdown_browser()
    await sched.shutdown_scheduler()
    try:
        from graphiti_memory import shutdown_memory_engine
        await shutdown_memory_engine()
    except Exception:
        pass
    await stop_worker()
    try:
        import turn_telemetry
        await turn_telemetry.drain_tool_call_tasks()
    except Exception:
        pass
    try:
        from routes.recorder import recorder_stop as _recorder_stop, _ffmpeg_proc as _rproc
        if _rproc is not None and _rproc.poll() is None:
            await _recorder_stop()
    except Exception:
        pass
    from logging_setup import shutdown_production_logging
    shutdown_production_logging()


# ── App creation ─────────────────────────────────────────────────────────────

app = FastAPI(title="AI Gator", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
# Agents wake each other here. Deliberately a mounted sub-app, outside the route table and so
# outside the CSRF inventory: CSRF guards browser calls made with ambient credentials, and this
# door takes none. Every request needs the bearer token Gator issued to that one agent session.
app.mount(agent_mcp.MOUNT_PATH, agent_mcp.app)
app.mount(copilot_bridge.MOUNT_PATH, copilot_bridge.app)

# ── Routers ──────────────────────────────────────────────────────────────────
app.include_router(email_router)
app.include_router(drafts_router)
app.include_router(queue_router)
app.include_router(slack_router)
app.include_router(teams_router)
app.include_router(jira_router)
app.include_router(confluence_router)
app.include_router(onedrive_router)
app.include_router(onenote_router)
app.include_router(calendar_router)
app.include_router(actions_router)
app.include_router(aigator_router)
app.include_router(usage_sharing_router)
app.include_router(config_router)
app.include_router(subscription_router)
app.include_router(auth_router)
app.include_router(sandbox_router)
app.include_router(host_shell_router)
app.include_router(runs_router)
app.include_router(permissions_router)
app.include_router(relay_router)
app.include_router(remote_control_router)
app.include_router(health_router)
app.include_router(chat_router)
app.include_router(tasks_router)
app.include_router(utils_router)
app.include_router(scheduler_router)
app.include_router(conversation_router)
app.include_router(tabs_router)
app.include_router(marketplace_router)
app.include_router(skill_sharing_router)
app.include_router(files_router)
app.include_router(inline_images_router)
app.include_router(updater_router)
app.include_router(mcp_router)
app.include_router(terminal_router)
app.include_router(generic_agent_router)
app.include_router(agent_session_router)
app.include_router(extension_setup_router)
app.include_router(helper_router)
app.include_router(debug_router)
app.include_router(widgets_router)
app.include_router(web_pins_router)
app.include_router(recorder_router)
app.include_router(dictation_router)
app.include_router(demo_clips_router)
app.include_router(demo_projects_router)
app.include_router(code_agent_router, prefix="/api/code_agent")
app.include_router(workflow_router)


def sweep_sandbox_leftovers() -> None:
    """Startup: revoke sandbox grants and end MCP servers a dead backend left running.

    The live set is read from the connection store first. If that read fails the sweep does not run at all: an
    unreadable store with nothing in it must never be read as "no connections", because the sweep would then delete
    every server's state folder. Runs on a worker thread from the lifespan (see there)."""
    from marketplace import mcp_service
    from mcp.manager import _load_connections
    from routes.mcp_routes import saved_preset_ids

    try:
        live = [c["id"] for c in _load_connections() if c.get("transport") == "stdio" and c.get("id")]
        live += saved_preset_ids()  # preset servers are saved spawn specs, not connections; their folders are in use
    except Exception as exc:  # an unreadable store must never read as "no connections"
        logger.warning("Sandbox sweep skipped: %s", exc)
        return
    mcp_service.sweep_orphans(live)


# ── Middleware ────────────────────────────────────────────────────────────────

@app.middleware("http")
async def _origin_guard(request, call_next):
    from fastapi.responses import JSONResponse
    from security import origin_allowed

    h = request.headers
    if not origin_allowed(request.method, h.get("host"), h.get("origin"), h.get("referer")):
        logger.warning("Blocked cross-origin %s %s (origin=%s)", request.method, request.url.path, h.get("origin"))
        return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def _latency_logger(request, call_next):
    import time as _t
    import perf as _perf
    path = request.url.path
    if path.startswith("/static") or path in ("/logo", "/favicon.ico"):
        return await call_next(request)
    start = _t.perf_counter()
    response = await call_next(request)
    ms = (_t.perf_counter() - start) * 1000
    tag = "\033[33m SLOW\033[0m" if ms > 2000 else ""
    print(f"[{ms:7.0f}ms] {request.method} {path}{tag}")
    # Record the total request duration into the ephemeral perf store so /api/perf
    # can aggregate it. Use the route template (not the raw path) so per-id routes
    # collapse into one bucket and never leak ids into the metric name.
    try:
        route = request.scope.get("route")
        name = getattr(route, "path", None) or path
        _perf.record(f"{request.method} {name}", ms)
    except Exception:
        pass
    return response
