"""Tests for the loopback-URL guard in create_or_update_llm_profile,
LM Studio /api/v0/models URL derivation, and context-window normalization.

Verifies:
- Loopback URLs (localhost, 127.0.0.1, 0.0.0.0, ::1) are rejected for
  non-temporary production profiles.
- Private LAN ranges (10.x, 192.168.x, 172.16-31.x) are ALLOWED as persistent
  production profiles — a self-hosted model on a LAN host is legitimate.
- temporary=true bypasses the guard.
- The old substring-matching bug (e.g. "10." matching "api10.openai.com") is
  fixed — only true loopback hosts are blocked.
- LM Studio metadata URL strips /v1 to produce the correct server origin
  (exercises the real _fetch_profile_models production code via mocked httpx).
- model_context_windows is normalized to positive integers regardless of
  input type (exercises the real load_profile production code).
"""
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest
from fastapi import HTTPException

import routes.config_routes as cr
import llm.registry as registry


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_profile(base_url, **extra):
    p = {"base_url": base_url, "api_key": "sk-test", "name": "test"}
    p.update(extra)
    return p


def _stub_config(monkeypatch, cfg=None):
    """Stub config load/save so tests don't touch disk."""
    cfg = cfg or {"llm_profiles": []}
    monkeypatch.setattr(cr, "_load_config", lambda: cfg)
    monkeypatch.setattr(cr, "_save_config", lambda c: None)
    # Stub _fetch_profile_models so a passing guard is observable: if the guard
    # passed, this runs and returns a canned list; if the guard blocked, the
    # HTTPException is raised before we ever get here.
    monkeypatch.setattr(cr, "_fetch_profile_models", lambda p: ["test-model"])
    # Stub load_profile so we don't hit the registry
    monkeypatch.setattr("llm.registry.load_profile", lambda p: None)
    return cfg


# ── Loopback URLs: blocked for production profiles ────────────────────────────

@pytest.mark.parametrize("url", [
    "http://localhost:8000/v1",
    "http://127.0.0.1:8000/v1",
    "http://0.0.0.0:8000/v1",
    "http://[::1]:8000/v1",
])
async def test_loopback_blocked_for_production(url, monkeypatch):
    _stub_config(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        await cr.create_or_update_llm_profile(_make_profile(url))
    assert exc.value.status_code == 400
    assert "Loopback URLs" in exc.value.detail


# ── Private LAN ranges: ALLOWED for production profiles ───────────────────────

@pytest.mark.parametrize("url", [
    "http://10.7.125.6:8000/v1",       # user's self-hosted model
    "http://10.0.0.1:8000/v1",
    "http://192.168.1.50:8000/v1",
    "http://172.16.0.1:8000/v1",
    "http://172.31.255.255:8000/v1",   # last /12 address
])
async def test_private_lan_allowed_for_production(url, monkeypatch):
    cfg = _stub_config(monkeypatch)
    result = await cr.create_or_update_llm_profile(_make_profile(url))
    # If _fetch_profile_models was called (mocked), models is populated → guard passed
    assert result.get("models") == ["test-model"]
    # Profile persisted to cfg
    assert any(p["base_url"] == url for p in cfg["llm_profiles"])


# ── Substring false-positive bug: regression test ─────────────────────────────

@pytest.mark.parametrize("url", [
    "https://api10.openai.com/v1",          # "10." substring, not private
    "https://something-192.168.example.com", # "192.168." substring in hostname
    "https://172.16.example.com/v1",         # "172.16." substring, public DNS
])
async def test_no_substring_false_positive(url, monkeypatch):
    """The old check matched substrings like '10.' anywhere in the URL,
    false-positive-matching public hostnames like api10.openai.com.
    The new check uses urlparse().hostname and only blocks true loopback,
    so these public URLs must pass the guard."""
    cfg = _stub_config(monkeypatch)
    result = await cr.create_or_update_llm_profile(_make_profile(url))
    assert result.get("models") == ["test-model"]


# ── temporary=true bypasses the guard ─────────────────────────────────────────

async def test_temporary_bypasses_loopback_guard(monkeypatch):
    cfg = _stub_config(monkeypatch)
    result = await cr.create_or_update_llm_profile(
        _make_profile("http://127.0.0.1:8000/v1", temporary=True)
    )
    assert result.get("models") == ["test-model"]
    assert result.get("temporary") is True


# ── Empty base_url: no crash (no guard, no fetch) ─────────────────────────────

async def test_empty_base_url_skips_guard(monkeypatch):
    _stub_config(monkeypatch)
    # Empty base_url should skip the guard; _fetch_profile_models is still
    # called but mocked, so we just verify no HTTPException from the guard.
    result = await cr.create_or_update_llm_profile(_make_profile(""))
    assert result.get("models") == ["test-model"]


# ── Unreachable endpoint must not freeze the event loop ───────────────────────

async def test_profile_save_does_not_block_event_loop(monkeypatch):
    import asyncio
    import time

    _stub_config(monkeypatch)
    monkeypatch.setattr(cr, "_fetch_profile_models", lambda p: (time.sleep(0.6), ["m"])[1])

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        await cr.create_or_update_llm_profile(_make_profile("http://10.7.125.6:8000/v1"))
    finally:
        task.cancel()

    assert ticks >= 5, f"event loop was blocked during profile save (ticks={ticks})"


@pytest.mark.parametrize("status", [502, 504])
async def test_unreachable_endpoint_saves_with_warning(status, monkeypatch):
    cfg = _stub_config(monkeypatch)

    def unreachable(p):
        raise HTTPException(status_code=status, detail="unreachable")

    monkeypatch.setattr(cr, "_fetch_profile_models", unreachable)
    result = await cr.create_or_update_llm_profile(_make_profile("http://10.7.125.6:8000/v1"))
    assert result["models"] == []
    assert "could not be reached" in result["warning"]
    assert len(cfg["llm_profiles"]) == 1


async def test_stalled_endpoint_hits_deadline_and_saves(monkeypatch):
    import time

    cfg = _stub_config(monkeypatch)
    monkeypatch.setattr(cr, "_PROFILE_CHECK_DEADLINE", 0.2)
    monkeypatch.setattr(cr, "_fetch_profile_models", lambda p: (time.sleep(1), ["m"])[1])
    started = time.monotonic()
    result = await cr.create_or_update_llm_profile(_make_profile("http://10.7.125.6:8000/v1"))
    assert time.monotonic() - started < 0.9
    assert result["models"] == [] and result["warning"]
    assert len(cfg["llm_profiles"]) == 1


@pytest.mark.parametrize("status", [401, 404])
async def test_bad_credentials_or_url_still_reject(status, monkeypatch):
    cfg = _stub_config(monkeypatch)

    def rejected(p):
        raise HTTPException(status_code=status, detail="nope")

    monkeypatch.setattr(cr, "_fetch_profile_models", rejected)
    with pytest.raises(HTTPException) as exc:
        await cr.create_or_update_llm_profile(_make_profile("https://api.example.com/v1"))
    assert exc.value.status_code == status
    assert cfg["llm_profiles"] == []


# ── LM Studio /api/v0/models URL derivation (real production code) ────────────

def _make_httpx_response(status_code: int, json_body: dict):
    """Build a minimal httpx.Response-alike accepted by _fetch_profile_models."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_success = (200 <= status_code < 300)
    resp.json.return_value = json_body
    return resp


@pytest.mark.parametrize("base_url,expected_lms_url", [
    ("http://localhost:1234/v1",  "http://localhost:1234/api/v0/models"),
    ("http://localhost:1234",     "http://localhost:1234/api/v0/models"),
    ("http://localhost:1234/v1/", "http://localhost:1234/api/v0/models"),
    ("http://10.7.47.65:8000/v1", "http://10.7.47.65:8000/api/v0/models"),
    ("http://10.7.47.65:8000",    "http://10.7.47.65:8000/api/v0/models"),
    ("http://localhost:1234/v2",  "http://localhost:1234/api/v0/models"),
])
def test_lmstudio_origin_strips_v1(base_url, expected_lms_url):
    """_fetch_profile_models (real code) must call httpx.get with the server
    origin (no /vN) when fetching LM Studio metadata — not /v1/api/v0/models."""
    profile = {
        "type": "local",
        "base_url": base_url,
        "api_key": "",
        "api_key_header": "",
        "user_id": "",
    }

    # Two GET calls: one for /v1/models, one for /api/v0/models
    v1_resp = _make_httpx_response(200, {"data": [{"id": "test-model"}]})
    lms_resp = _make_httpx_response(200, {"data": [
        {"id": "test-model", "loaded_context_length": 32768}
    ]})

    captured_urls = []

    def fake_get(url, **kwargs):
        captured_urls.append(url)
        if "api/v0" in url:
            return lms_resp
        return v1_resp

    with patch("httpx.get", side_effect=fake_get):
        cr._fetch_profile_models(profile)

    lms_calls = [u for u in captured_urls if "api/v0" in u]
    assert lms_calls, "Expected a call to /api/v0/models"
    assert lms_calls[0] == expected_lms_url, (
        f"Expected {expected_lms_url!r}, got {lms_calls[0]!r}"
    )
    # Also verify the loaded_context_length was captured
    assert profile.get("model_context_windows", {}).get("test-model") == 32768


def test_model_fetch_ignores_invalid_optional_context_metadata():
    profile = {
        "type": "local",
        "base_url": "http://localhost:1234/v1",
        "api_key": "",
        "api_key_header": "",
        "user_id": "",
    }
    v1_resp = _make_httpx_response(200, {"data": [
        {"id": "unknown-context", "context_window": "unknown"},
        {"id": "known-context", "context_length": "8192"},
    ]})
    lms_resp = _make_httpx_response(404, {})

    with patch("httpx.get", side_effect=[v1_resp, lms_resp]):
        models = cr._fetch_profile_models(profile)

    assert models == ["unknown-context", "known-context"]
    assert profile["model_context_windows"] == {"known-context": 8192}


def test_model_fetch_reads_vision_from_endpoint_metadata_and_keeps_hand_set_entries():
    profile = {
        "type": "local",
        "base_url": "http://localhost:1234/v1",
        "api_key": "",
        "api_key_header": "",
        "user_id": "",
        "model_vision": {"hand-set": False},
    }
    v1_resp = _make_httpx_response(200, {"data": [
        {"id": "sees", "architecture": {"input_modalities": ["text", "image"]}},
        {"id": "text-only", "input_modalities": ["text"]},
        {"id": "flagged", "capabilities": {"vision": True}},
        {"id": "hand-set", "supports_vision": True},
        {"id": "claude-looking-name"},
    ]})
    lms_resp = _make_httpx_response(200, {"data": [{"id": "lms-vlm", "type": "vlm"}, {"id": "lms-llm", "type": "llm"}]})

    with patch("httpx.get", side_effect=[v1_resp, lms_resp]):
        cr._fetch_profile_models(profile)

    assert profile["model_vision"] == {
        "sees": True, "text-only": False, "flagged": True, "hand-set": False, "lms-vlm": True, "lms-llm": False,
    }


# ── model_context_windows normalization via real load_profile ─────────────────

@pytest.mark.parametrize("ctx_windows,model_id,expected_ctx", [
    # Valid: integer kept as-is
    ({"m": 32768},   "m", 32768),
    # Valid: numeric string coerced to int
    ({"m": "32768"}, "m", 32768),
    # Valid: float truncated to int
    ({"m": 32768.9}, "m", 32768),
    # Invalid: zero -> fallback 200000
    ({"m": 0},       "m", 200000),
    # Invalid: negative -> fallback 200000
    ({"m": -1},      "m", 200000),
    # Invalid: non-numeric string -> fallback 200000
    ({"m": "bad"},   "m", 200000),
    # Invalid: None value -> fallback 200000
    ({"m": None},    "m", 200000),
    # Wrong container: None -> fallback 200000
    (None,           "m", 200000),
    # Wrong container: list -> fallback 200000
    ([1, 2, 3],      "m", 200000),
    # Wrong container: string -> fallback 200000
    ("32768",        "m", 200000),
])
def test_context_window_normalization_via_load_profile(ctx_windows, model_id, expected_ctx):
    """load_profile (real code) must normalize model_context_windows to positive
    ints and fall back to 200000 for zero, negative, invalid, and non-dict input."""
    profile = {
        "type": "openai",
        "models": [model_id],
        "active_model": model_id,
        "model_context_windows": ctx_windows,
    }
    registry.load_profile(profile)
    entry = registry.MODEL_REGISTRY.get(model_id)
    assert entry is not None, f"MODEL_REGISTRY missing {model_id!r}"
    assert entry.context_window == expected_ctx, (
        f"ctx_windows={ctx_windows!r}: expected {expected_ctx}, got {entry.context_window}"
    )


def test_context_window_mixed_valid_invalid_via_load_profile():
    """Mixed map: valid entries used, invalid dropped to 200000."""
    profile = {
        "type": "openai",
        "models": ["a", "b", "c", "d"],
        "active_model": "a",
        "model_context_windows": {"a": 8192, "b": 0, "c": "nope", "d": "4096"},
    }
    registry.load_profile(profile)
    assert registry.MODEL_REGISTRY["a"].context_window == 8192
    assert registry.MODEL_REGISTRY["b"].context_window == 200000
    assert registry.MODEL_REGISTRY["c"].context_window == 200000
    assert registry.MODEL_REGISTRY["d"].context_window == 4096


# ── Stale gateway key header must not hijack direct-provider auth ─────────────

_REAL_FETCH = cr._fetch_profile_models  # captured before _stub_config replaces it

@pytest.mark.parametrize("ptype", ["openai", "anthropic", "gemini", "local"])
async def test_save_drops_key_header_for_types_without_header_field(ptype, monkeypatch):
    """The Add Provider form defaults api_key_header to the gateway's
    Ocp-Apim-Subscription-Key and hides the field for direct providers, but
    still submits it. The server must not use it: OpenAI got the key in the
    wrong header, no Bearer, and answered 401 'Invalid API key'."""
    cfg = _stub_config(monkeypatch)
    sent = {}

    def fake_get(url, headers=None, **kwargs):
        sent["headers"] = headers
        return _make_httpx_response(200, {"data": [{"id": "gpt-4o"}]})

    monkeypatch.setattr(cr, "_fetch_profile_models", _REAL_FETCH)
    with patch("httpx.get", side_effect=fake_get):
        await cr.create_or_update_llm_profile({
            "type": ptype,
            "base_url": "https://api.openai.com",
            "api_key": "aigator-fake-api-key",  # pragma: allowlist secret
            "api_key_header": "Ocp-Apim-Subscription-Key",  # pragma: allowlist secret
            "name": "direct",
        })

    assert sent["headers"].get("Authorization") == "Bearer aigator-fake-api-key"
    assert "Ocp-Apim-Subscription-Key" not in sent["headers"]
    assert cfg["llm_profiles"][0]["api_key_header"] == ""


@pytest.mark.parametrize("ptype, header, asks_for_header", [
    ("gateway", "", True),
    ("gateway", "api-key", False),
    ("openai-compatible", "", False),
])
async def test_rejected_key_points_at_a_blank_gateway_key_header(
    ptype, header, asks_for_header, monkeypatch
):
    _stub_config(monkeypatch)
    monkeypatch.setattr(cr, "_fetch_profile_models", _REAL_FETCH)
    with patch("httpx.get", return_value=_make_httpx_response(401, {})):
        with pytest.raises(HTTPException) as exc:
            await cr.create_or_update_llm_profile({
                "type": ptype,
                "base_url": "https://gateway.example.com",
                "api_key": "aigator-fake-api-key",  # pragma: allowlist secret
                "api_key_header": header,
                "name": "gw",
            })

    expected = "Invalid API key — check your credentials"
    if asks_for_header:
        expected += ". If your gateway uses its own key header, fill in Key Header."
    assert exc.value.detail == expected
