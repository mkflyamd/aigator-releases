"""Centralized LLM Gateway configuration.

ALL LLM client creation that goes through a gateway MUST use
``gateway_headers()`` or ``create_gateway_chat_anthropic()`` from this module.
Never construct gateway headers inline.

Configure via config.json (see docs/gateway-setup.md). At startup, app.py
reads config and sets the env vars this module reads.
"""

from __future__ import annotations

import os
import time

import httpx

# Backward-compatible constant — use get_gateway_url() for dynamic access.
# This reflects the value at import time; callers that need the live value
# should call get_gateway_url() instead.
LLM_GATEWAY_URL: str = "https://api.anthropic.com"


def get_gateway_url() -> str:
    """Return the configured gateway URL, reading from env on every call."""
    return os.environ.get("LLM_GATEWAY_URL", "https://api.anthropic.com")


def normalize_openai_base_url(raw: str) -> str:
    """Normalize a user-entered base URL to the correct OpenAI-wire base.

    The OpenAI SDK appends ``/chat/completions`` and ``/models`` itself, so the
    base must end at the version segment. Rules (on the trimmed, trailing-slash-
    stripped URL):

    - empty -> ""
    - contains ``/v1beta/openai`` (Gemini) -> as-is (Gemini has no ``/v1``)
    - already ends with ``/v1`` -> as-is
    - otherwise -> append ``/v1``

    Covers OpenAI (``api.openai.com`` -> ``+/v1``), Groq
    (``api.groq.com/openai`` -> ``/openai/v1``), LM Studio / Ollama
    (``host:port`` -> ``+/v1``), and Gemini (``.../v1beta/openai`` unchanged).
    """
    url = (raw or "").strip().rstrip("/")
    if not url:
        return ""
    if "/v1beta/openai" in url:
        return url
    if url.endswith("/v1"):
        return url
    return url + "/v1"


def gateway_headers(api_key: str | None = None) -> dict[str, str]:
    """Return configured gateway headers, or empty dict for direct Anthropic.

    Reads from env vars set at startup:
    - ``GATEWAY_KEY_HEADER`` — header name for the API key (e.g. ``Ocp-Apim-Subscription-Key``)
    - ``GATEWAY_USER_FIELD`` — header name for the user identifier (e.g. ``user``)
    - ``GATEWAY_USER_ID``   — the user identifier value
    """
    key_header = os.environ.get("GATEWAY_KEY_HEADER", "")
    user_field = os.environ.get("GATEWAY_USER_FIELD", "")
    user = os.environ.get("GATEWAY_USER_ID", "")

    headers: dict[str, str] = {}
    if key_header:
        key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        if key:
            headers[key_header] = key
    if user_field and user:
        headers[user_field] = user
    return headers


def profile_headers(profile: dict) -> dict:
    """Build auth headers generically from a profile dict.

    Supports any provider type — reads api_key_header and user_id fields.
    Falls back to GATEWAY_USER_ID env var when user_id is absent so that
    the ``user`` header is always present (required for gateway compliance).
    """
    headers: dict[str, str] = {}
    key = profile.get("api_key", "")
    key_header = profile.get("api_key_header", "")
    user_id = profile.get("user_id", "") or os.environ.get("GATEWAY_USER_ID", "")
    if key_header and key:
        headers[key_header] = key
    if user_id:
        headers["user"] = user_id
    return headers


_CLAUDE_FORMAT_RETRY_SECONDS = 300
_claude_format_yes: set[tuple[str, str, str]] = set()
_claude_format_no_until: dict[tuple[str, str, str], float] = {}


def claude_format_root(url: str) -> str:
    """The base URL for Claude clients, which append ``/v1/messages`` themselves."""
    return (url or "").strip().rstrip("/").removesuffix("/v1")


def claude_format_key(profile: dict) -> str:
    """The key to send; a local server has none, but Claude clients require one."""
    return profile.get("api_key") or ("local" if profile.get("type") == "local" else "")


def _claude_format_request(profile: dict) -> tuple[str, str, str] | None:
    """(root, key, model) to check, or None when there is nothing to find out."""
    if profile.get("type") in ("gateway", "subscription") or profile.get("anthropic_url"):
        return None
    root = claude_format_root(profile.get("base_url"))
    key = claude_format_key(profile)
    model = profile.get("active_model") or next(iter(profile.get("models") or []), "")
    return (root, key, model) if root and key and model else None


def check_claude_format(profile: dict) -> bool:
    """Ask the provider for one token in Claude's format. Blocks; a no is asked again later."""
    request = _claude_format_request(profile)
    if not request:
        return False
    if request in _claude_format_yes:
        return True
    if _claude_format_no_until.get(request, 0.0) > time.monotonic():
        return False
    root, key, model = request
    try:
        response = httpx.post(
            f"{root}/v1/messages",
            headers={**profile_headers(profile), "x-api-key": key, "anthropic-version": "2023-06-01"},
            json={"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]},
            timeout=10,
        )
        accepted = response.status_code == 200 and response.json().get("type") == "message"
    except Exception:
        accepted = False
    if accepted:
        _claude_format_yes.add(request)
    else:
        _claude_format_no_until[request] = time.monotonic() + _CLAUDE_FORMAT_RETRY_SECONDS
    return accepted


def speaks_claude_format(profile: dict) -> bool:
    """The answer check_claude_format already got; never touches the network."""
    return _claude_format_request(profile) in _claude_format_yes


def is_gateway_url(url: str) -> bool:
    """Return True if *url* matches the configured gateway URL."""
    configured = get_gateway_url()
    if configured == "https://api.anthropic.com":
        return False
    return (url or "").startswith(configured)


def create_gateway_chat_anthropic(model: str, api_key: str, base_url: str = ""):
    """Create a ChatAnthropic instance pre-configured for the active gateway."""
    from browser_use.llm.anthropic.chat import ChatAnthropic

    url = base_url or f"{get_gateway_url()}/"

    # Prefer profile_headers (reads api_key_header from the active profile) so
    # that the correct subscription key header is sent even when the legacy
    # GATEWAY_KEY_HEADER env var is not set (profiles-only config).
    try:
        from .registry import get_active_profile

        _profile = get_active_profile()
        extra = profile_headers(_profile) if _profile else gateway_headers(api_key)
    except Exception:
        extra = gateway_headers(api_key)

    kwargs = {"model": model, "api_key": api_key, "base_url": url}
    if extra:
        kwargs["default_headers"] = extra
    return ChatAnthropic(**kwargs)


def create_gateway_chat_openai(model: str, api_key: str, base_url: str = ""):
    """Create a ChatOpenAI instance with gateway headers when routed through a gateway."""
    from browser_use.llm.openai.chat import ChatOpenAI

    kwargs = {"model": model, "api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
        if is_gateway_url(base_url):
            try:
                from .registry import get_active_profile

                _profile = get_active_profile()
                extra = (
                    profile_headers(_profile) if _profile else gateway_headers(api_key)
                )
            except Exception:
                extra = gateway_headers(api_key)
            if extra:
                kwargs["default_headers"] = extra
    return ChatOpenAI(**kwargs)
