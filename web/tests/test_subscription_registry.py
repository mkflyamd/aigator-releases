"""Subscription profiles route to the subscription provider and never fall back."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

import config
import llm.registry as registry
import llm.subscriptions as subscriptions


def _subscription_profile(**extra):
    profile = {
        "id": "sub-chatgpt",
        "name": "ChatGPT plan",
        "type": "subscription",
        "provider": "chatgpt",
        "models": ["gpt-5"],
        "active_model": "gpt-5",
    }
    profile.update(extra)
    return profile


def test_subscription_models_route_to_subscription_provider():
    registry.load_profile(_subscription_profile())

    assert registry.MODEL_REGISTRY["gpt-5"].provider == "subscription"
    assert registry.get_active_model() == "gpt-5"


def test_get_provider_builds_subscription_provider_from_profile(monkeypatch):
    seen = []
    sentinel = object()

    def fake_make(profile):
        seen.append(profile)
        return sentinel

    monkeypatch.setattr(subscriptions, "make_subscription_provider", fake_make)
    registry.load_profile(_subscription_profile())

    assert registry.get_provider() is sentinel
    assert seen[0]["provider"] == "chatgpt"


def test_unknown_subscription_provider_is_rejected():
    with pytest.raises(ValueError):
        subscriptions.make_subscription_provider({"provider": "claude"})


def test_subscription_profile_has_no_fallback(tmp_path, monkeypatch):
    fallback = {"id": "amd-gateway", "type": "openai", "models": ["gpt-x"], "active_model": "gpt-x"}
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"llm_profiles": [fallback]}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", str(cfg_path))
    registry.load_profile(_subscription_profile(fallback_profile_id="amd-gateway"))

    assert registry.get_fallback_provider() is None


def test_subscription_profile_is_never_used_as_fallback(tmp_path, monkeypatch):
    sub = _subscription_profile(id="sub-chatgpt")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"llm_profiles": [], "subscription_profiles": [sub]}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_FILE", str(cfg_path))
    registry.load_profile({
        "id": "amd-gateway",
        "type": "openai",
        "models": ["gpt-x"],
        "active_model": "gpt-x",
        "fallback_profile_id": "sub-chatgpt",
    })

    assert registry.get_fallback_provider() is None
