"""Bring-your-own-subscription providers: ChatGPT plan access and GitHub Copilot via its own CLI."""

from __future__ import annotations


def make_subscription_provider(profile: dict):
    if profile.get("provider") == "chatgpt":
        from llm.subscriptions.chatgpt.provider import ChatGPTProvider

        return ChatGPTProvider(profile)
    if profile.get("provider") == "copilot":
        from llm.subscriptions.copilot.provider import CopilotProvider

        return CopilotProvider(profile)
    raise ValueError(f"unknown subscription provider: {profile.get('provider')!r}")
