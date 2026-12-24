"""Reads the answer of `claude auth status --json`."""

from __future__ import annotations

import json
from dataclasses import dataclass

_SUBSCRIPTION_METHODS = frozenset({"claude.ai", "oauth_token"})


@dataclass(frozen=True)
class ClaudeStatus:
    state: str  # signed_in | signed_out | not_subscription | unreadable
    account: str | None = None
    plan: str | None = None


def parse_claude_status(text: str) -> ClaudeStatus:
    """Only a claude.ai or OAuth-token login on Anthropic's own service counts as a subscription."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return ClaudeStatus("unreadable")
    if not isinstance(data, dict) or "loggedIn" not in data:
        return ClaudeStatus("unreadable")
    if data["loggedIn"] is not True:
        return ClaudeStatus("signed_out")
    if data.get("authMethod") not in _SUBSCRIPTION_METHODS or data.get("apiProvider") != "firstParty":
        return ClaudeStatus("not_subscription")
    return ClaudeStatus("signed_in", account=data.get("email"), plan=data.get("subscriptionType"))
