"""A subscription child process must never inherit an API key, gateway
variable or GitHub token from the AI Gator process."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from llm.subscriptions.process import child_environment

FAKE = "aigator-fake-api-key"

SECRETS = {
    "ANTHROPIC_API_KEY": FAKE,
    "ANTHROPIC_AUTH_TOKEN": FAKE,
    "ANTHROPIC_BASE_URL": "https://gateway.invalid",
    "ANTHROPIC_CUSTOM_HEADERS": f"api-key: {FAKE}",
    "OPENAI_API_KEY": FAKE,
    "GATEWAY_URL": "https://gateway.invalid",
    "GATEWAY_USER": "someone",
    "COPILOT_GITHUB_TOKEN": FAKE,
    "GH_TOKEN": FAKE,
    "GITHUB_TOKEN": FAKE,
}


def _parent_env():
    env = {
        "PATH": "C:\\bin",
        "USERPROFILE": "C:\\Users\\someone",
        "SystemRoot": "C:\\Windows",
        "HTTPS_PROXY": "http://proxy.invalid:8080",
    }
    env.update(SECRETS)
    return env


def test_child_environment_drops_every_secret():
    child = child_environment(_parent_env())
    leaked = [name for name in SECRETS if name in child]
    assert leaked == []


def test_child_environment_keeps_what_the_vendor_tool_needs_to_find_its_login():
    child = child_environment(_parent_env())
    assert child["PATH"] == "C:\\bin"
    assert child["USERPROFILE"] == "C:\\Users\\someone"
    assert child["SystemRoot"] == "C:\\Windows"
    assert child["HTTPS_PROXY"] == "http://proxy.invalid:8080"


def test_child_environment_drops_names_it_does_not_know():
    child = child_environment({**_parent_env(), "SOME_NEW_SECRET": FAKE})
    assert "SOME_NEW_SECRET" not in child


def test_child_environment_never_passes_the_users_own_tool_config_dir():
    # The user's own tool config can carry a gateway key that wins over a subscription login.
    child = child_environment({**_parent_env(), "CLAUDE_CONFIG_DIR": "C:\\Users\\someone\\.claude", "CODEX_HOME": "C:\\x"})
    assert "CLAUDE_CONFIG_DIR" not in child
    assert "CODEX_HOME" not in child


def test_child_environment_sets_the_config_dir_gator_owns():
    child = child_environment(_parent_env(), overrides={"CLAUDE_CONFIG_DIR": "C:\\gator\\claude"})
    assert child["CLAUDE_CONFIG_DIR"] == "C:\\gator\\claude"


def test_overrides_replace_a_case_variant_of_the_same_name():
    child = child_environment({"Path": "C:\\bin"}, overrides={"PATH": "C:\\gator\\bin"})
    assert child == {"PATH": "C:\\gator\\bin"}


def test_child_environment_matches_names_case_insensitively():
    child = child_environment({"Path": "C:\\bin", "gh_token": FAKE})
    assert child == {"Path": "C:\\bin"}
