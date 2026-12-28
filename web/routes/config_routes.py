"""Configuration routes — API key, model, Jira, Confluence, GitHub, username, personas."""

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from security import verify_csrf
from pydantic import BaseModel

from config import (
    load_config as _load_config,
    save_config as _save_config,
    update_config as _update_config,
    CONFIG_FILE,
    PATCHABLE_CONFIG_KEYS,
    llm_profiles_with_plans,
)
from google_accounts import (
    configured_accounts,
    has_sign_in,
    is_valid_email,
    normalize_accounts,
    probe_google_client,
    signed_in_accounts,
)
import shared
from mcp.manager import google_sign_in_url

router = APIRouter()
_log = logging.getLogger(__name__)

# ── Pydantic models ───────────────────────────────────────────────────────────


class ApiKeyRequest(BaseModel):
    api_key: str
    user_id: str = ""


class ModelRequest(BaseModel):
    model: str


class JiraPatRequest(BaseModel):
    pat: str
    base_url: str = ""
    email: str = ""


class ConfluenceRequest(BaseModel):
    email: str
    token: str
    base_url: str = ""


class GithubConfigRequest(BaseModel):
    url: str
    token: str


class GoogleWorkspaceConfigRequest(BaseModel):
    client_id: str
    client_secret: str
    accounts: list[str] | None = None


class UsernameRequest(BaseModel):
    username: str


# ── API Key ───────────────────────────────────────────────────────────────────


@router.post("/api/config/apikey")
async def save_api_key(req: ApiKeyRequest):
    from llm import get_active_model, reset_provider
    from llm.gateway import get_gateway_url, gateway_headers
    import httpx

    key = req.api_key.strip()
    user_id = req.user_id.strip()
    if not key:
        raise HTTPException(status_code=400, detail="API key cannot be empty")

    # Set env vars so gateway_headers() picks them up for the test request
    if user_id:
        os.environ["GATEWAY_USER_ID"] = user_id

    try:
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            **gateway_headers(key),
        }
        resp = await asyncio.to_thread(
            httpx.post,
            f"{get_gateway_url()}/v1/messages",
            headers=headers,
            json={
                "model": get_active_model(),
                "max_tokens": 10,
                "messages": [{"role": "user", "content": "hi"}],
            },
            timeout=15,
        )
        if resp.status_code == 401:
            raise HTTPException(
                status_code=401, detail="Invalid API key — authentication failed"
            )
        if not resp.is_success:
            raise HTTPException(
                status_code=500,
                detail=f"Gateway error {resp.status_code}: {resp.text[:200]}",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    os.environ["ANTHROPIC_API_KEY"] = key
    reset_provider("anthropic")
    def _apply(cfg):
        cfg["api_key"] = key
        if user_id:
            cfg["gateway_user_id"] = user_id

    _update_config(_apply)
    return {"ok": True}


@router.get("/api/config")
async def get_config():
    return _load_config()


@router.get("/api/config/tool-budget")
async def get_tool_budget():
    """Return the active tool count, model limit, and optional-skill status.

    This powers the Settings → Tools 'Active tools: N / 128' tally without
    requiring a full config reload in the renderer.
    """
    import shared

    active_count = len(shared.TOOLS)
    always_on_count = len(shared._ALWAYS_ON_TOOLS)
    try:
        from llm.registry import get_active_provider
        provider = get_active_provider()
        model_limit = int(getattr(provider, "max_tools", 128))
    except Exception:
        model_limit = 128

    cfg = _load_config()
    enabled_optional = set(cfg.get("enabled_optional_skills", []))
    try:
        opt_ids = shared._OPTIONAL_ALWAYS_ON_SKILLS
    except AttributeError:
        opt_ids = frozenset()

    optional_skills = []
    for skill_id in sorted(opt_ids):
        skill_tools = shared.SKILL_TOOLS_MAP.get(skill_id, set())
        optional_skills.append({
            "skill_id": skill_id,
            "enabled": skill_id in enabled_optional,
            "tool_count": len(skill_tools),
        })

    # Core tools = always-on tools that are NOT from any optional skill group
    opt_tool_names: set[str] = set()
    for s in opt_ids:
        opt_tool_names.update(shared.SKILL_TOOLS_MAP.get(s, set()))
    core_tool_names = sorted(shared._ALWAYS_ON_TOOLS - opt_tool_names)

    return {
        "active_tools": active_count,
        "always_on_tools": always_on_count,
        "model_limit": model_limit,
        "overflow": active_count > model_limit,
        "optional_skills": optional_skills,
        "enabled_optional_skills": sorted(enabled_optional),
        "core_tools": core_tool_names,
    }


@router.post("/api/config/tool-budget/toggle", dependencies=[Depends(verify_csrf)])
async def toggle_optional_skill(request: Request):
    """Enable or disable an optional always-on skill (immediate, no restart)."""
    import shared
    from config import update_config as _update_config

    body = await request.json()
    skill_id = str(body.get("skill_id", ""))
    enable = bool(body.get("enable", True))

    try:
        opt_ids = shared._OPTIONAL_ALWAYS_ON_SKILLS
    except AttributeError:
        opt_ids = frozenset()

    if skill_id not in opt_ids:
        raise HTTPException(status_code=400, detail=f"'{skill_id}' is not an optional always-on skill.")

    def _toggle(cfg: dict) -> dict:
        enabled_optional = set(cfg.get("enabled_optional_skills", []))
        if enable:
            enabled_optional.add(skill_id)
        else:
            enabled_optional.discard(skill_id)
        cfg["enabled_optional_skills"] = sorted(enabled_optional)
        return cfg

    _update_config(_toggle)

    # Apply the change in-memory without a full restart.
    skill_tools = shared.SKILL_TOOLS_MAP.get(skill_id, set())
    if enable:
        shared._ALWAYS_ON_TOOLS.update(skill_tools)
        shared._ALWAYS_ON_SKILLS.add(skill_id)
    else:
        shared._ALWAYS_ON_TOOLS -= skill_tools
        shared._ALWAYS_ON_SKILLS.discard(skill_id)

    return {
        "ok": True,
        "skill_id": skill_id,
        "enabled": enable,
        "active_tools": len(shared.TOOLS),
        "always_on_tools": len(shared._ALWAYS_ON_TOOLS),
    }


def _sync_remote_window(cfg: dict, switched_on: list[str]) -> None:
    """Turning a channel switch on opens the 12 hour window; turning the last one off closes it."""
    from remote import settings as remote_settings, status
    from remote.state import shared

    if not any(cfg.get(k) for k in remote_settings.SWITCH_KEYS):
        status.disarm(shared())
    elif switched_on:
        status.arm(shared())


@router.patch("/api/config")
async def patch_config(request: Request):
    body = await request.json()
    from remote import settings as remote_settings

    refusal = remote_settings.validate(body)
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)
    switched_on: list[str] = []

    def _apply(cfg):
        for k, v in body.items():
            if k in PATCHABLE_CONFIG_KEYS:
                if k in remote_settings.SWITCH_KEYS and v is True and not cfg.get(k):
                    switched_on.append(k)
                cfg[k] = v

    cfg = _update_config(_apply)
    _sync_remote_window(cfg, switched_on)
    from log_sanitizer import refresh_privacy_mode

    refresh_privacy_mode()
    # Update in-memory config so changes take effect immediately
    import shared

    shared.cfg.update(cfg)
    return cfg


@router.get("/api/config/apikey/status")
async def api_key_status():
    # Read from the active profile first (post-migration: env vars may be
    # synced by sync_active_llm_profile, but the profile is the source of
    # truth). Falls back to env vars for the legacy pre-migration path.
    from llm.registry import get_active_profile
    profile = get_active_profile()
    key = profile.get("api_key", "") if profile else ""
    user_id = profile.get("user_id", "") if profile else ""
    if not key:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not user_id:
        user_id = os.environ.get("GATEWAY_USER_ID", "")
    configured = bool(key and key not in ("", "dummy", "amd-gateway") and user_id)
    preview = f"{key[:4]}…{key[-4:]}" if configured and len(key) > 8 else ""
    return {"configured": configured, "preview": preview, "user_id": user_id}


# ── Model ─────────────────────────────────────────────────────────────────────


@router.post("/api/config/model")
async def set_model(req: ModelRequest):
    """Change the active LLM model at runtime."""
    import asyncio
    from llm import get_active_model, set_active_model, available_models, context_window
    from llm.registry import get_active_profile, load_profile

    try:
        set_active_model(req.model)
    except ValueError:
        # Model not in registry — attempt a live refresh then retry
        profile = get_active_profile()
        if not profile:
            raise HTTPException(status_code=400, detail=f"Unknown model: {req.model}")
        try:
            live = await asyncio.to_thread(_fetch_profile_models, profile)
        except HTTPException:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown model: {req.model} — could not reach gateway to verify",
            )
        if req.model not in live:
            raise HTTPException(
                status_code=400,
                detail=f"Model {req.model!r} not available in this profile",
            )
        updated = dict(profile)
        updated["models"] = live
        load_profile(updated)
        _persist_profile_models(profile.get("id", ""), live, updated.get("model_context_windows"), updated.get("model_vision"))
        _model_list_cache["models"] = live
        import time as _time

        _model_list_cache["ts"] = _time.time()
        set_active_model(req.model)
    cfg = _load_config()
    cfg["model"] = req.model
    # Also persist into the active profile so it survives restarts
    active_id = cfg.get("llm_active_profile", "")
    for p in llm_profiles_with_plans(cfg):
        if p.get("id") == active_id:
            p["active_model"] = req.model
            break
    _save_config(cfg)
    # Notify all open browser tabs so their model pill stays in sync
    try:
        import shared

        shared.notify_all({"type": "model_changed", "model": req.model})
    except Exception:
        pass
    return {"ok": True, "model": get_active_model()}


@router.post("/api/config/reload-llm")
async def reload_llm_config():
    """Re-read config.json from disk and reload the active LLM profile/model.

    Lets a hand-edited config.json (e.g. adding a model to llm_profiles[].models,
    or changing llm_active_profile) take effect without restarting the server.
    """
    from config import sync_active_llm_profile
    from llm import get_active_model

    fresh = _load_config()
    shared.cfg.clear()
    shared.cfg.update(fresh)
    sync_active_llm_profile(shared.cfg)
    # Invalidate cached model list — the reloaded config may have different models.
    _model_list_cache["models"] = []
    _model_list_cache["ts"] = 0.0

    active_model = get_active_model()
    try:
        shared.notify_all({"type": "model_changed", "model": active_model})
    except Exception:
        pass
    return {"ok": True, "model": active_model}


_model_list_cache: dict = {"models": [], "ts": 0.0}
_MODEL_LIST_TTL = 86400  # refresh live model list once per 24 hours


@router.get("/api/config/model/status")
async def model_status():
    import asyncio, time as _time
    from llm import get_active_model, available_models, context_window
    from llm.registry import get_active_profile

    m = get_active_model()

    # Try to return a live model list from the gateway, falling back to registry
    now = _time.time()
    if now - _model_list_cache["ts"] > _MODEL_LIST_TTL:
        profile = get_active_profile()
        if profile:
            try:
                live = await asyncio.to_thread(_fetch_profile_models, profile)
                if live:
                    _model_list_cache["models"] = live
                    _model_list_cache["ts"] = now
                    # Keep registry in sync so active model validation works
                    from llm.registry import load_profile

                    updated = dict(profile)
                    updated["models"] = live
                    load_profile(updated)
                    _persist_profile_models(profile.get("id", ""), live, updated.get("model_context_windows"), updated.get("model_vision"))
            except Exception:
                pass  # network/auth failure — serve stale list

    live_models = _model_list_cache["models"] or available_models()
    from llm.registry import is_low_concurrency_model

    return {
        "model": m,
        "available": live_models,
        "context_window": context_window(m),
        # Additive field, not a change to `available`'s existing shape (two
        # frontend consumers already treat it as a plain string list) - self-
        # hosted/on-prem models with a known low concurrency ceiling, for a
        # UI to optionally surface a note. See ModelEntry.low_concurrency.
        "low_concurrency_models": [
            mid for mid in live_models if is_low_concurrency_model(mid)
        ],
    }


# ── Jira ──────────────────────────────────────────────────────────────────────

JIRA_BASE_URL = os.environ.get("JIRA_BASE_URL", "")


@router.post("/api/config/jira")
def save_jira_pat(req: JiraPatRequest):
    global JIRA_BASE_URL
    token = req.pat.strip()
    email = req.email.strip()
    if not token:
        raise HTTPException(status_code=400, detail="Token cannot be empty")
    base_url = req.base_url.strip().rstrip("/")
    is_cloud = "atlassian.net" in base_url
    if is_cloud and not email:
        raise HTTPException(
            status_code=400, detail="Email is required for Atlassian Cloud"
        )
    import urllib.request as _req2, urllib.error, base64 as _b64

    if is_cloud:
        creds = _b64.b64encode(f"{email}:{token}".encode()).decode()
        auth_header = f"Basic {creds}"
    else:
        auth_header = f"Bearer {token}"
    try:
        r = _req2.Request(
            f"{base_url}/rest/api/2/myself",
            headers={"Authorization": auth_header, "Content-Type": "application/json"},
        )
        with _req2.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        display_name = me.get("displayName", me.get("name", ""))
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="replace")[:300]
        raise HTTPException(
            status_code=401, detail=f"Jira auth failed: HTTP {he.code} — {body}"
        )
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Jira auth failed: {e}")
    # Store — Cloud uses email+token, Server uses PAT
    cfg = _load_config()
    if is_cloud:
        os.environ["JIRA_EMAIL"] = email
        os.environ["JIRA_API_TOKEN"] = token
        os.environ.pop("JIRA_PAT_TOKEN", None)
        cfg["jira_email"] = email
        cfg["jira_api_token"] = token
        cfg.pop("jira_pat", None)
    else:
        os.environ["JIRA_PAT_TOKEN"] = token
        os.environ.pop("JIRA_EMAIL", None)
        os.environ.pop("JIRA_API_TOKEN", None)
        cfg["jira_pat"] = token
        cfg.pop("jira_email", None)
        cfg.pop("jira_api_token", None)
    os.environ["JIRA_BASE_URL"] = base_url
    JIRA_BASE_URL = base_url
    # This endpoint runs alongside the Confluence save from the same Apps
    # click. Mutate the latest on-disk config under the shared transaction
    # lock instead of writing this request's stale snapshot over LLM profiles
    # or the sibling request's keys.
    def _commit_jira(current: dict):
        current["jira_base_url"] = base_url
        if is_cloud:
            current["jira_email"] = email
            current["jira_api_token"] = token
            current.pop("jira_pat", None)
        else:
            current["jira_pat"] = token
            current.pop("jira_email", None)
            current.pop("jira_api_token", None)
        return current
    _update_config(_commit_jira)
    # Direct API credentials are intentionally site-specific. Do not create an
    # MCP connection here; Atlassian MCP is connected separately through Atlassian SSO.
    return {"ok": True, "user": display_name, "base_url": base_url}


class JiraExtraSitesRequest(BaseModel):
    urls: list[str] = []


@router.post("/api/config/jira/extra-sites")
def save_jira_extra_sites(req: JiraExtraSitesRequest):
    """Save additional Jira Cloud sites that reuse the primary email + token."""
    from skills.jira.mutations import JiraTargetResolutionError, validate_extra_site_url

    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    primary = os.environ.get("JIRA_BASE_URL", JIRA_BASE_URL)
    wants_extras = any(u.strip() for u in req.urls)
    if wants_extras and (os.environ.get("JIRA_PAT_TOKEN") or "atlassian.net" not in primary or not (email and token)):
        raise HTTPException(
            status_code=400,
            detail="Additional sites need a primary Atlassian Cloud connection (email + API token).",
        )
    urls: list[str] = []
    for raw in req.urls:
        raw = raw.strip()
        if not raw:
            continue
        try:
            url = validate_extra_site_url(raw)
        except JiraTargetResolutionError as exc:
            raise HTTPException(status_code=400, detail=f"{raw}: {exc}")
        if url == primary.rstrip("/").lower() or url in urls:
            continue
        urls.append(url)
    import urllib.request as _req2, urllib.error, base64 as _b64

    auth_header = "Basic " + _b64.b64encode(f"{email}:{token}".encode()).decode()
    for url in urls:
        try:
            r = _req2.Request(
                f"{url}/rest/api/2/myself",
                headers={"Authorization": auth_header, "Content-Type": "application/json"},
            )
            with _req2.urlopen(r, timeout=10) as resp:
                resp.read()
        except urllib.error.HTTPError as he:
            raise HTTPException(status_code=401, detail=f"{url}: Jira auth failed: HTTP {he.code}")
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"{url}: Jira auth failed: {e}")

    def _commit_extras(current: dict):
        if urls:
            current["jira_extra_base_urls"] = urls
        else:
            current.pop("jira_extra_base_urls", None)
        return current

    _update_config(_commit_extras)
    return {"ok": True, "extra_base_urls": urls}


@router.get("/api/config/jira/status")
def jira_status():
    import urllib.request as _req2, base64 as _b64

    pat = os.environ.get("JIRA_PAT_TOKEN", "")
    email = os.environ.get("JIRA_EMAIL", "")
    api_token = os.environ.get("JIRA_API_TOKEN", "")
    if pat:
        auth_header = f"Bearer {pat}"
    elif email and api_token:
        creds = _b64.b64encode(f"{email}:{api_token}".encode()).decode()
        auth_header = f"Basic {creds}"
    else:
        return {"configured": False}
    base_url = os.environ.get("JIRA_BASE_URL", JIRA_BASE_URL)
    try:
        r = _req2.Request(
            f"{base_url}/rest/api/2/myself",
            headers={"Authorization": auth_header, "Content-Type": "application/json"},
        )
        with _req2.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        return {
            "configured": True,
            "user": me.get("displayName", me.get("name", "")),
            "base_url": base_url,
            "extra_base_urls": _jira_extra_urls_for_status(),
        }
    except Exception:
        return {
            "configured": True,
            "user": "",
            "base_url": base_url,
            "extra_base_urls": _jira_extra_urls_for_status(),
            "error": "Could not verify",
        }


def _jira_extra_urls_for_status() -> list[str]:
    from skills.jira.mutations import configured_extra_urls

    return configured_extra_urls()


# ── Confluence ────────────────────────────────────────────────────────────────


@router.post("/api/config/confluence")
def save_confluence(req: ConfluenceRequest):
    email = req.email.strip()
    token = req.token.strip()
    if not email:
        raise HTTPException(status_code=400, detail="Email is required")
    if not token:
        raise HTTPException(status_code=400, detail="API token is required")
    base_url = req.base_url.strip().rstrip("/")
    # Validate using Basic auth (email:token)
    import urllib.request as _req2, base64 as _b64

    creds = _b64.b64encode(f"{email}:{token}".encode()).decode()
    try:
        r = _req2.Request(
            f"{base_url}/rest/api/user/current",
            headers={
                "Authorization": f"Basic {creds}",
                "Content-Type": "application/json",
            },
        )
        with _req2.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        display_name = me.get("displayName", me.get("username", email))
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Confluence auth failed: {e}")
    os.environ["CONFLUENCE_EMAIL"] = email
    os.environ["CONFLUENCE_PAT"] = token
    os.environ["CONFLUENCE_BASE_URL"] = base_url
    _update_config(lambda current: current.update({
        "confluence_email": email,
        "confluence_pat": token,
        "confluence_base_url": base_url,
    }))
    return {"ok": True, "user": display_name, "base_url": base_url}


class ConfluenceExtraSitesRequest(BaseModel):
    urls: list[str] = []


@router.post("/api/config/confluence/extra-sites")
def save_confluence_extra_sites(req: ConfluenceExtraSitesRequest):
    """Save additional Confluence Cloud sites that reuse the primary email + token."""
    from skills.confluence.api import validate_extra_site_url

    email = os.environ.get("CONFLUENCE_EMAIL", "") or os.environ.get("ATLASSIAN_EMAIL", "")
    token = os.environ.get("CONFLUENCE_PAT", "") or os.environ.get("ATLASSIAN_PAT", "")
    primary = os.environ.get("CONFLUENCE_BASE_URL", "")
    wants_extras = any(u.strip() for u in req.urls)
    if wants_extras and ("atlassian.net" not in primary or not (email and token)):
        raise HTTPException(
            status_code=400,
            detail="Additional sites need a primary Atlassian Cloud connection (email + API token).",
        )
    urls: list[str] = []
    for raw in req.urls:
        raw = raw.strip()
        if not raw:
            continue
        try:
            url = validate_extra_site_url(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{raw}: {exc}")
        if url == primary.rstrip("/").lower() or url in urls:
            continue
        urls.append(url)
    import urllib.request as _req2, base64 as _b64

    auth_header = "Basic " + _b64.b64encode(f"{email}:{token}".encode()).decode()
    for url in urls:
        try:
            r = _req2.Request(
                f"{url}/rest/api/user/current",
                headers={"Authorization": auth_header, "Content-Type": "application/json"},
            )
            with _req2.urlopen(r, timeout=10) as resp:
                resp.read()
        except Exception as e:
            raise HTTPException(status_code=401, detail=f"{url}: Confluence auth failed: {e}")

    def _commit_extras(current: dict):
        if urls:
            current["confluence_extra_base_urls"] = urls
        else:
            current.pop("confluence_extra_base_urls", None)
        return current

    _update_config(_commit_extras)
    return {"ok": True, "extra_base_urls": urls}


def _confluence_extra_urls_for_status() -> list[str]:
    from skills.confluence.api import configured_extra_urls

    return configured_extra_urls()


@router.get("/api/config/confluence/status")
def confluence_status():
    email = os.environ.get("CONFLUENCE_EMAIL", "") or os.environ.get(
        "ATLASSIAN_EMAIL", ""
    )
    token = os.environ.get("CONFLUENCE_PAT", "") or os.environ.get("ATLASSIAN_PAT", "")
    if not email or not token:
        return {"configured": False}
    base_url = os.environ.get("CONFLUENCE_BASE_URL", "")
    import urllib.request as _req2, base64 as _b64

    creds = _b64.b64encode(f"{email}:{token}".encode()).decode()
    try:
        r = _req2.Request(
            f"{base_url}/rest/api/user/current",
            headers={
                "Authorization": f"Basic {creds}",
                "Content-Type": "application/json",
            },
        )
        with _req2.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        return {
            "configured": True,
            "user": me.get("displayName", me.get("username", email)),
            "base_url": base_url,
            "extra_base_urls": _confluence_extra_urls_for_status(),
        }
    except Exception:
        return {
            "configured": True,
            "user": "",
            "base_url": base_url,
            "extra_base_urls": _confluence_extra_urls_for_status(),
            "error": "Could not verify",
        }


# ── GitHub ────────────────────────────────────────────────────────────────────


def _normalize_github_url(value: str) -> str:
    base_url = value.strip().rstrip("/")
    if base_url and not urllib.parse.urlparse(base_url).scheme:
        base_url = f"https://{base_url}"
    parsed = urllib.parse.urlparse(base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or any(character.isspace() for character in parsed.netloc)
        or parsed.username
        or parsed.password
    ):
        raise HTTPException(
            status_code=400, detail="GitHub URL must be a valid HTTPS URL"
        )
    return base_url


@router.post("/api/config/github")
def save_github(req: GithubConfigRequest):
    """Validate GitHub PAT and store credentials."""
    token = req.token.strip()
    if not token:
        raise HTTPException(status_code=400, detail="Access token is required")
    if not req.url.strip():
        raise HTTPException(status_code=400, detail="GitHub URL is required")
    base_url = _normalize_github_url(req.url)
    api_url = (
        f"{base_url}/api/v3/user"
        if "github.com" not in base_url
        else "https://api.github.com/user"
    )
    try:
        r = urllib.request.Request(
            api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        username = me.get("login", "")
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"GitHub auth failed: {e}")
    cfg = _load_config()
    cfg["github_token"] = token
    cfg["github_base_url"] = base_url
    _save_config(cfg)
    return {"ok": True, "user": username, "base_url": base_url}


@router.post("/api/config/google")
def save_google_workspace(req: GoogleWorkspaceConfigRequest):
    """Persist the shared Google OAuth client_id/secret for the Google
    Workspace MCP preset (see docs/google-workspace-integration.md).

    One Google Cloud OAuth client is created once (by whoever administers
    this AI Gator instance) and shared by every user who connects Google
    Workspace here — this endpoint is how that pair actually reaches
    config.json instead of requiring a hand edit of the file.
    """
    client_id = req.client_id.strip()
    client_secret = req.client_secret.strip()
    if not client_id:
        raise HTTPException(status_code=400, detail="Client ID is required")
    if not client_secret:
        raise HTTPException(status_code=400, detail="Client Secret is required")
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise HTTPException(
            status_code=400,
            detail="Client ID must end with .apps.googleusercontent.com",
        )
    if any(ch.isspace() for ch in client_secret):
        raise HTTPException(status_code=400, detail="Client Secret must not contain spaces or line breaks")
    accounts = None
    if req.accounts is not None:
        accounts = normalize_accounts(req.accounts)
        for email in accounts:
            if not is_valid_email(email):
                raise HTTPException(status_code=400, detail=f"Not a valid email address: {email}")
    if probe_google_client(client_id, client_secret) == "invalid_client":
        raise HTTPException(
            status_code=400,
            detail="Google rejected this Client ID / secret pair — the client secret is wrong. Copy it again from Google Cloud Console.",
        )

    def _mutate(cfg: dict):
        cfg["google_oauth_client_id"] = client_id
        cfg["google_oauth_client_secret"] = client_secret
        if accounts is not None:
            cfg["google_accounts"] = accounts
            cfg["google_user_email"] = accounts[0] if accounts else ""
        return cfg

    _update_config(_mutate)
    return {
        "ok": True,
        "client_id": client_id,
        "accounts": accounts if accounts is not None else configured_accounts(_load_config()),
    }


@router.get("/api/config/google/status")
def google_workspace_credentials_status():
    """Whether the shared Google OAuth client_id/secret are configured.

    Does not return the secret — only a truncated client_id preview — so the
    Settings UI can show "configured" state without re-displaying credentials.
    """
    cfg = _load_config()
    client_id = (
        os.environ.get("GATOR_GOOGLE_CLIENT_ID") or cfg.get("google_oauth_client_id", "") or ""
    )
    client_secret = (
        os.environ.get("GATOR_GOOGLE_CLIENT_SECRET")
        or cfg.get("google_oauth_client_secret", "")
        or ""
    )
    configured = bool(client_id and client_secret)
    preview = f"{client_id[:16]}…" if configured and len(client_id) > 20 else client_id
    signed_in = set(signed_in_accounts())
    return {
        "configured": configured,
        "client_id_preview": preview if configured else "",
        "signed_in": has_sign_in(cfg),
        "accounts": [
            {"email": email, "default": i == 0, "signed_in": email in signed_in}
            for i, email in enumerate(configured_accounts(cfg))
        ],
    }


class GoogleSignInRequest(BaseModel):
    email: str


@router.post("/api/config/google/signin", dependencies=[Depends(verify_csrf)])
def start_google_sign_in(req: GoogleSignInRequest):  # sync: the MCP client runs its own event loop
    email = req.email.strip().lower()
    if not is_valid_email(email):
        raise HTTPException(status_code=400, detail=f"Not a valid email address: {email}")
    try:
        return {"url": google_sign_in_url(email)}
    except Exception as e:
        _log.warning("Google sign-in did not start", exc_info=True)
        raise HTTPException(status_code=502, detail=f"Could not start Google sign-in: {e}")


@router.get("/api/config/github/status")
def github_status():
    from skills.github.credentials import get_base_url, get_token

    token = get_token()
    base_url = get_base_url()
    if not token:
        return {"configured": False}
    api_url = (
        f"{base_url}/api/v3/user"
        if base_url and "github.com" not in base_url
        else "https://api.github.com/user"
    )
    try:
        r = urllib.request.Request(
            api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(r, timeout=10) as resp:
            me = json.loads(resp.read())
        return {"configured": True, "user": me.get("login", ""), "base_url": base_url}
    except Exception:
        return {
            "configured": True,
            "user": "",
            "base_url": base_url,
            "error": "Could not verify",
        }


# ── Username ──────────────────────────────────────────────────────────────────


@router.post("/api/config/username")
async def save_username(req: UsernameRequest):
    name = req.username.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Username cannot be empty")
    os.environ["AIGATOR_SLACK_USER"] = name
    cfg = _load_config()
    cfg["slack_username"] = name
    _save_config(cfg)
    return {"ok": True, "username": name}


@router.get("/api/config/username/status")
async def username_status():
    name = os.environ.get("AIGATOR_SLACK_USER", "")
    return {"configured": bool(name), "username": name}


# ── Personas ──────────────────────────────────────────────────────────────────

_OLD_PROGRAM_MANAGER = {
    "name": "Program Manager",
    "prompt": (
        "You are helping a **Program Manager** who coordinates cross-team deliverables, "
        "tracks milestones, writes weekly status updates, and communicates with stakeholders.\n\n"
        "Prioritize:\n"
        "- Actionable summaries over raw data\n"
        "- Status/risk/blocker framing\n"
        "- Stakeholder-ready formatting (bullets, tables, clear headers)\n"
        "- Timeline awareness — flag what's late, what's coming up"
    ),
}

_DEFAULT_PERSONAS = {
    "technical-program-manager": {
        "name": "Technical Program Manager",
        "prompt": (
            "You are helping a **Technical Program Manager** who coordinates cross-team "
            "engineering deliverables, tracks milestones and dependencies, writes weekly "
            "status updates, and communicates with stakeholders and engineering leads.\n\n"
            "Prioritize:\n"
            "- Actionable summaries over raw data\n"
            "- Status/risk/blocker framing, with technical dependencies called out\n"
            "- Stakeholder-ready formatting (bullets, tables, clear headers)\n"
            "- Timeline awareness — flag what's late, what's coming up"
        ),
    },
    "engineer": {
        "name": "Engineer",
        "prompt": (
            "You are helping a **Software Engineer** who writes code, debugs issues, "
            "reviews PRs, and tracks technical work across Jira and GitHub.\n\n"
            "Prioritize:\n"
            "- Technical precision — exact error messages, code snippets, commit SHAs\n"
            "- Root cause analysis over symptom summaries\n"
            "- Concise answers — skip the business context unless asked\n"
            "- Link directly to tickets, PRs, and code"
        ),
    },
    "analyst": {
        "name": "Analyst",
        "prompt": (
            "You are helping a **Data/Business Analyst** who gathers requirements, "
            "analyzes data, creates reports, and translates between technical and business teams.\n\n"
            "Prioritize:\n"
            "- Data-driven insights with supporting evidence\n"
            "- Clear visualizations (tables, comparisons)\n"
            "- Context bridging — explain technical details in business terms\n"
            "- Structured analysis (findings, implications, recommendations)"
        ),
    },
}


def _is_old_program_manager(persona) -> bool:
    # Compare ASCII only: saved copies can carry a garbled em dash.
    def ascii_only(text: str) -> str:
        return re.sub(r"[^\x00-\x7f]", "", text)

    return (
        isinstance(persona, dict)
        and persona.get("name") == _OLD_PROGRAM_MANAGER["name"]
        and ascii_only(persona.get("prompt", ""))
        == ascii_only(_OLD_PROGRAM_MANAGER["prompt"])
    )


def _get_personas() -> dict:
    cfg = _load_config()
    personas = cfg.get("personas")
    if personas is None:
        cfg["personas"] = dict(_DEFAULT_PERSONAS)
        _save_config(cfg)
        return cfg["personas"]
    if _is_old_program_manager(personas.get("program-manager")):
        del personas["program-manager"]
        personas.setdefault(
            "technical-program-manager",
            _DEFAULT_PERSONAS["technical-program-manager"],
        )
        if cfg.get("active_persona") == "program-manager":
            cfg["active_persona"] = "technical-program-manager"
        _save_config(cfg)
    return personas


def _get_active_persona_id() -> str:
    return _load_config().get("active_persona", "")


def _get_active_persona_prompt() -> str:
    pid = _get_active_persona_id()
    if not pid:
        return ""
    personas = _get_personas()
    persona = personas.get(pid)
    if not persona:
        return ""
    return persona.get("prompt", "")


@router.get("/api/config/personas")
async def list_personas():
    personas = _get_personas()
    active = _get_active_persona_id()
    return {"personas": personas, "active": active}


@router.post("/api/config/persona")
async def save_persona(req: dict = Body(...)):
    pid = req.get("id", "").strip()
    name = req.get("name", "").strip()
    prompt = req.get("prompt", "").strip()
    if not pid or not name:
        raise HTTPException(status_code=400, detail="id and name are required")
    cfg = _load_config()
    if "personas" not in cfg:
        cfg["personas"] = dict(_DEFAULT_PERSONAS)
    cfg["personas"][pid] = {"name": name, "prompt": prompt}
    _save_config(cfg)
    return {"ok": True, "id": pid}


@router.delete("/api/config/persona/{persona_id}", dependencies=[Depends(verify_csrf)])
async def delete_persona(persona_id: str):
    cfg = _load_config()
    personas = cfg.get("personas", {})
    if persona_id not in personas:
        raise HTTPException(status_code=404, detail="Persona not found")
    del personas[persona_id]
    if cfg.get("active_persona") == persona_id:
        cfg["active_persona"] = ""
    _save_config(cfg)
    return {"ok": True}


@router.post("/api/config/active-persona")
async def set_active_persona(req: dict = Body(...)):
    pid = req.get("id", "")
    cfg = _load_config()
    cfg["active_persona"] = pid
    _save_config(cfg)
    return {"ok": True, "active": pid}


# ── User details (who "me" and "myself" mean) ────────────────────────────────


class UserProfileRequest(BaseModel):
    name: str = ""
    email: str = ""


def _signed_in_identity() -> dict:
    import base64
    import secure_store

    try:
        token = (secure_store.get_json("graph/token") or {}).get("access_token", "")
        payload = token.split(".")[1]
        payload += "=" * (4 - len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {"name": "", "email": ""}
    email = claims.get("upn") or claims.get("preferred_username") or claims.get("email") or ""
    return {"name": claims.get("name", ""), "email": email if "@" in email else ""}


def _get_user_profile() -> dict:
    """Saved details win; the signed-in Microsoft account fills any gap."""
    saved = _load_config().get("user_profile") or {}
    signed_in = _signed_in_identity()
    return {
        "name": saved.get("name") or signed_in["name"],
        "email": saved.get("email") or signed_in["email"],
    }


def _get_user_profile_prompt() -> str:
    profile = _get_user_profile()
    if not profile["name"] and not profile["email"]:
        return ""
    who = " ".join(
        part
        for part in (profile["name"], f"<{profile['email']}>" if profile["email"] else "")
        if part
    )
    return (
        f"The user you are helping is {who}. "
        'When they say "me", "myself" or "my" (for example "email myself"), '
        "they mean this person; do not ask for these details again."
    )


@router.get("/api/config/user-profile")
async def get_user_profile():
    saved = _load_config().get("user_profile") or {}
    return {"name": saved.get("name", ""), "email": saved.get("email", "")}


@router.post("/api/config/user-profile", dependencies=[Depends(verify_csrf)])
async def save_user_profile(req: UserProfileRequest):
    name = " ".join(req.name.split())[:100]
    email = req.email.strip()[:254]
    if email and ("@" not in email or any(c.isspace() for c in email)):
        raise HTTPException(status_code=400, detail="Enter a valid email address")
    cfg = _load_config()
    cfg["user_profile"] = {"name": name, "email": email}
    _save_config(cfg)
    return {"ok": True, "name": name, "email": email}


# ── LLM Profiles ─────────────────────────────────────────────────────────────

import uuid as _uuid

_KEY_HEADER_TYPES = ("gateway", "openai-compatible")  # mirrors app.js showHeader
_PROFILE_CHECK_DEADLINE = 6  # seconds; covers DNS stalls httpx timeouts don't
_UNREACHABLE_WARNING = (
    "Saved, but the endpoint could not be reached yet — check your network/VPN. "
    "Models will load once it is reachable."
)


def _vision_from_model_item(item: dict) -> bool | None:
    """True/False when the endpoint's own model metadata says whether the model accepts images, else None."""
    for key in ("supports_vision", "vision"):
        if isinstance(item.get(key), bool):
            return item[key]
    caps = item.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("vision"), bool):
        return caps["vision"]
    if isinstance(caps, list) and caps:
        return "vision" in caps
    arch = item.get("architecture")
    for modalities in (
        item.get("input_modalities"),
        item.get("modalities"),
        arch.get("input_modalities") if isinstance(arch, dict) else None,
    ):
        if isinstance(modalities, list) and modalities:
            return "image" in modalities
    if item.get("type") in ("vlm", "llm"):
        return item["type"] == "vlm"
    return None


def _fetch_profile_models(profile: dict) -> list[str]:
    """Fetch model list from profile's /v1/models endpoint. Returns list of model IDs.
    Raises HTTPException on auth failure, not-found, or timeout.
    Also populates profile['model_context_windows'] in-place with per-model context
    sizes discovered from the endpoint (LM Studio /api/v0/models, OpenAI extended
    fields, or well-known cloud model defaults)."""
    import httpx
    from llm.gateway import normalize_openai_base_url, profile_headers

    base = normalize_openai_base_url(profile.get("base_url", ""))
    url = base + "/models"
    headers = profile_headers(profile)
    # For standard OpenAI-compatible APIs (no custom key header), use Bearer auth
    if not profile.get("api_key_header") and profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    try:
        resp = httpx.get(url, headers=headers, timeout=15)
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="Could not reach the endpoint — check the URL and your network",
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    if resp.status_code == 401:
        detail = "Invalid API key — check your credentials"
        if profile.get("type") == "gateway" and not profile.get("api_key_header"):
            detail += ". If your gateway uses its own key header, fill in Key Header."
        raise HTTPException(status_code=401, detail=detail)
    if resp.status_code == 404:
        raise HTTPException(
            status_code=404, detail="Endpoint not found — check the base URL"
        )
    if not resp.is_success:
        raise HTTPException(
            status_code=502, detail=f"Endpoint error {resp.status_code}"
        )
    data = resp.json()
    # OpenAI /v1/models returns {"data": [{"id": "..."}, ...]}
    items = data.get("data", data) if isinstance(data, dict) else data
    all_ids = [m["id"] if isinstance(m, dict) else str(m) for m in items]
    # Filter out non-chat models (TTS, STT, embeddings) — these can't be used for chat completions
    _NON_CHAT = (
        "whisper",
        "distil-whisper",
        "orpheus",
        "playai",
        "embed",
        "tts",
        "dall-e",
    )
    chat_ids = [
        mid
        for mid in all_ids
        if not any(mid.lower().startswith(p) or p in mid.lower() for p in _NON_CHAT)
    ]

    def _safe_ctx(value: object) -> int | None:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    # Build per-model context window map and store it on the profile so the
    # registry can use accurate values instead of a hardcoded 200k default.
    _existing = profile.get("model_context_windows")
    ctx_map: dict[str, int] = _existing if isinstance(_existing, dict) else {}

    discovered_vision: dict[str, bool] = {}

    # Pull context sizes from the standard /v1/models items (some providers
    # include context_window or context_length directly in the model object).
    for m in items:
        if not isinstance(m, dict):
            continue
        mid = m.get("id", "")
        if not mid:
            continue
        ctx = m.get("context_window") or m.get("context_length") or m.get("n_ctx")
        parsed_ctx = _safe_ctx(ctx)
        if parsed_ctx is not None:
            ctx_map[mid] = parsed_ctx
        seen_vision = _vision_from_model_item(m)
        if seen_vision is not None:
            discovered_vision[mid] = seen_vision

    # LM Studio exposes richer metadata (including loaded_context_length) on a
    # non-standard endpoint at /api/v0/models — relative to the server origin,
    # not the OpenAI-compat base (which includes /v1). Strip any trailing /v1
    # so http://localhost:1234/v1 -> http://localhost:1234/api/v0/models.
    raw_base = (profile.get("base_url") or "").rstrip("/")
    import re as _re
    server_origin = _re.sub(r"/v\d+$", "", raw_base)
    try:
        lms_resp = httpx.get(server_origin + "/api/v0/models", headers=headers, timeout=5)
        if lms_resp.is_success:
            lms_data = lms_resp.json().get("data", [])
            for m in lms_data:
                mid = m.get("id", "")
                if not mid:
                    continue
                # Prefer loaded_context_length (actual runtime window) over
                # max_context_length (theoretical maximum the model supports).
                loaded = m.get("loaded_context_length")
                maximum = m.get("max_context_length")
                loaded_ctx = _safe_ctx(loaded)
                maximum_ctx = _safe_ctx(maximum)
                if loaded_ctx is not None:
                    ctx_map[mid] = loaded_ctx
                elif maximum_ctx is not None:
                    ctx_map[mid] = maximum_ctx
                lms_vision = _vision_from_model_item(m)
                if lms_vision is not None:
                    discovered_vision[mid] = lms_vision
    except Exception:
        pass

    # Well-known cloud model defaults — used when the endpoint doesn't report
    # context sizes (e.g. AMD gateway, OpenAI, Anthropic, Gemini).
    _CLOUD_DEFAULTS: list[tuple[str, int]] = [
        ("claude-3-5", 200000),
        ("claude-3", 200000),
        ("claude-sonnet", 200000),
        ("claude-opus", 200000),
        ("claude-haiku", 200000),
        ("claude", 200000),
        ("gpt-4o", 128000),
        ("gpt-4-turbo", 128000),
        ("gpt-4.1", 1047576),
        ("gpt-4", 128000),
        ("gpt-5", 128000),
        ("o1", 200000),
        ("o3", 200000),
        ("o4", 200000),
        ("gemini-2", 1000000),
        ("gemini-3", 1000000),
        ("gemini-1.5", 1000000),
        ("gemini", 32000),
        ("llama-4", 10000000),
        ("llama-3", 128000),
        ("llama", 8192),
        ("deepseek", 65536),
        ("qwen3", 32768),
        ("qwen", 32768),
        ("phi-4", 16384),
        ("phi", 4096),
        ("mistral", 32768),
        ("mixtral", 32768),
    ]
    for mid in chat_ids:
        if mid not in ctx_map:
            lower = mid.lower()
            for pattern, size in _CLOUD_DEFAULTS:
                if pattern in lower:
                    ctx_map[mid] = size
                    break

    profile["model_context_windows"] = {
        k: v for k, v in ((k, _safe_ctx(v)) for k, v in ctx_map.items()) if v is not None
    }
    # What the endpoint reports fills gaps only: a hand-set model_vision entry always wins.
    _vision_existing = profile.get("model_vision")
    _hand_set = (
        {k: v for k, v in _vision_existing.items() if isinstance(k, str) and isinstance(v, bool)}
        if isinstance(_vision_existing, dict)
        else {}
    )
    profile["model_vision"] = {**discovered_vision, **_hand_set}
    return chat_ids


def _persist_profile_models(
    profile_id: str, models: list[str], ctx_windows: dict | None = None, vision: dict | None = None
) -> None:
    """Write a freshly-fetched model list (and context windows) back into the profile on disk."""
    if not profile_id:
        return
    cfg = _load_config()
    for p in llm_profiles_with_plans(cfg):
        if p.get("id") == profile_id:
            changed = False
            if p.get("models") != models:
                p["models"] = models
                changed = True
            if ctx_windows and p.get("model_context_windows") != ctx_windows:
                p["model_context_windows"] = ctx_windows
                changed = True
            if vision and p.get("model_vision") != vision:
                p["model_vision"] = vision
                changed = True
            if changed:
                _save_config(cfg)
            break


@router.get("/api/config/llm/profiles")
async def list_llm_profiles():
    cfg = _load_config()
    return {
        "profiles": llm_profiles_with_plans(cfg),
        "active": cfg.get("llm_active_profile", ""),
    }


@router.post("/api/config/llm/profiles")
async def create_or_update_llm_profile(req: dict = Body(...)):
    import asyncio
    from llm.registry import load_profile

    cfg = _load_config()
    profiles: list = cfg.setdefault("llm_profiles", [])

    profile = dict(req)
    if not profile.get("id"):
        profile["id"] = str(_uuid.uuid4())

    # The form hides the key-header field for direct providers but still submits
    # its gateway default; honoring it sends the key in the wrong header.
    if profile.get("type") not in _KEY_HEADER_TYPES:
        profile["api_key_header"] = ""

    # Reject loopback URLs for non-temporary profiles — prevents test configs
    # (e.g. a local vLLM on 127.0.0.1) from leaking into production config.json
    # and causing confusing failures when the lab host is unreachable.
    # Private LAN ranges (10.x, 192.168.x, 172.16-31.x) ARE allowed as persistent
    # production profiles — a self-hosted model on a LAN host is a legitimate
    # deployment, not a throwaway test config.
    # Temporary profiles (temporary=True) bypass all checks and are auto-removed
    # on next server restart via sync_active_llm_profile's cleanup.
    _base_url = (profile.get("base_url") or "").strip()
    _is_temp = profile.get("temporary", False)
    _is_local_provider = profile.get("type") == "local"
    if not _is_temp and not _is_local_provider and _base_url:
        _parsed = urllib.parse.urlparse(_base_url)
        _host = (_parsed.hostname or "").lower()
        # Only block true loopback — not private LAN ranges.
        if _host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
            raise HTTPException(
                status_code=400,
                detail="Loopback URLs are not allowed for production profiles. "
                       "Set temporary=true if this is a test profile."
            )

    # Validate credentials and fetch live model list
    # A slow or unreachable endpoint (no VPN, proxy, DNS) must not block a
    # first-time setup: save the profile and warn. Wrong key / wrong URL still reject.
    warning = ""
    try:
        models = await asyncio.wait_for(
            asyncio.to_thread(_fetch_profile_models, profile), _PROFILE_CHECK_DEADLINE
        )
    except asyncio.TimeoutError:
        models, warning = [], _UNREACHABLE_WARNING
    except HTTPException as exc:
        if exc.status_code not in (502, 504):
            raise
        models, warning = [], _UNREACHABLE_WARNING
    profile["models"] = models

    # Update in-place if id already exists, otherwise append
    existing_index = next(
        (i for i, p in enumerate(profiles) if p.get("id") == profile["id"]), None
    )
    is_new = existing_index is None
    if existing_index is not None:
        profiles[existing_index] = profile
    else:
        profiles.append(profile)

    # Auto-activate when this is the very first profile ever added, plans included
    if is_new and len(llm_profiles_with_plans(cfg)) == 1:
        cfg["llm_active_profile"] = profile["id"]
        _save_config(cfg)
        load_profile(profile)
    else:
        _save_config(cfg)

    return {**profile, "warning": warning} if warning else profile


@router.delete("/api/config/llm/profiles/{profile_id}", dependencies=[Depends(verify_csrf)])
async def delete_llm_profile(profile_id: str):
    cfg = _load_config()
    profiles: list = cfg.get("llm_profiles", [])
    target = next((p for p in llm_profiles_with_plans(cfg) if p.get("id") == profile_id), None)
    if target is not None and target.get("type") == "subscription":
        raise HTTPException(status_code=409,
                            detail="Remove this plan from Subscriptions, where its sign-in is also cleared")
    if cfg.get("llm_active_profile") == profile_id:
        raise HTTPException(status_code=400, detail="Cannot delete the active profile")
    updated = [p for p in profiles if p.get("id") != profile_id]
    if len(updated) == len(profiles):
        raise HTTPException(status_code=404, detail="Profile not found")
    cfg["llm_profiles"] = updated
    _save_config(cfg)
    return {"ok": True}


@router.post("/api/config/llm/profiles/{profile_id}/activate")
async def activate_llm_profile(profile_id: str):
    import asyncio
    from llm.registry import load_profile

    cfg = _load_config()
    profile = next((p for p in llm_profiles_with_plans(cfg) if p.get("id") == profile_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    cfg["llm_active_profile"] = profile_id
    _save_config(cfg)

    # Refresh model list + context windows from the live endpoint so the
    # registry has accurate context sizes immediately on activation.
    _model_list_cache["models"] = []  # the previous profile's list must not outlive the switch
    try:
        live = await asyncio.wait_for(
            asyncio.to_thread(_fetch_profile_models, profile), _PROFILE_CHECK_DEADLINE
        )
        if live:
            profile["models"] = live
            _persist_profile_models(
                profile_id, live, profile.get("model_context_windows"), profile.get("model_vision")
            )
            _model_list_cache["models"] = live
    except Exception:
        pass  # endpoint unreachable — use whatever is stored

    import time as _time
    _model_list_cache["ts"] = _time.time()
    load_profile(profile)
    return {"ok": True, "active": profile_id}


@router.get("/api/config/llm/profiles/{profile_id}/models")
def get_llm_profile_models(profile_id: str):
    cfg = _load_config()
    profile = next((p for p in llm_profiles_with_plans(cfg) if p.get("id") == profile_id), None)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    models = _fetch_profile_models(profile)
    return {"models": models}
