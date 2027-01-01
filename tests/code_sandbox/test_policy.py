import pytest

from sandbox import policy as pol


@pytest.fixture
def policy_file(tmp_path, monkeypatch):
    path = tmp_path / "sandbox-policy.json"
    monkeypatch.setattr(pol, "policy_path", lambda: path)
    monkeypatch.setattr(pol, "_is_posix", lambda: False)
    pol._reset_cache()
    return path


def test_missing_file_gives_defaults(policy_file):
    assert pol.load_policy() == pol.Policy("enabled", "ask", "ask", False)


def test_managed_policy_without_host_shell_denies_host_commands(policy_file):
    policy_file.write_text('{"network": "deny"}')
    assert pol.load_policy().host_shell == "deny"


def test_managed_policy_can_allow_host_commands(policy_file):
    policy_file.write_text('{"host_shell": "allow"}')
    assert pol.load_policy().host_shell == "allow"


def test_no_policy_file_allows_host_commands(policy_file):
    assert pol.load_policy().host_shell == "allow"


def test_managed_policy_without_auto_approve_turns_it_off(policy_file):
    policy_file.write_text('{"network": "deny"}')
    assert pol.load_policy().auto_approve == "deny"


def test_managed_policy_can_allow_auto_approve(policy_file):
    policy_file.write_text('{"auto_approve": "allow"}')
    assert pol.load_policy().auto_approve == "allow"


def test_no_policy_file_allows_auto_approve(policy_file):
    assert pol.load_policy().auto_approve == "allow"


def test_valid_file_is_parsed(policy_file):
    policy_file.write_text('{"code_runner": "disabled", "network": "deny", "filesystem": "strict", "require_sandbox": true}')
    assert pol.load_policy() == pol.Policy("disabled", "deny", "strict", True, host_shell="deny", auto_approve="deny")


def test_partial_file_keeps_defaults_for_missing_keys(policy_file):
    policy_file.write_text('{"network": "deny"}')
    assert pol.load_policy() == pol.Policy("enabled", "deny", "ask", False, host_shell="deny", auto_approve="deny")


@pytest.mark.parametrize("text", [
    "not json", "[]", '{"network": "allow"}', '{"filesystem": 1}',
    '{"require_sandbox": "yes"}', '{"code_runner": "on"}',
])
def test_invalid_file_fails_closed(policy_file, text):
    policy_file.write_text(text)
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY
    assert pol.FAIL_CLOSED_POLICY == pol.Policy("enabled", "deny", "strict", True, "deny", ("Native", "Verified"), True, block_bundle_stdio_mcp=True, host_shell="deny", persistent_permissions="deny", host_mcp_user_consent=False, agent_messaging="deny", self_chat_autosend="deny", auto_approve="deny")


@pytest.mark.parametrize("text", [
    '{"network": ["deny"]}', '{"filesystem": {}}', '{"code_runner": ["enabled"]}',
    '{"network": null}', '{"code_runner": 1}', '{"require_sandbox": 1}',
    '{"require_sandbox": null}', '{"require_sandbox": []}',
    "",
])
def test_malformed_values_fail_closed(policy_file, text):
    policy_file.write_text(text)
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY


@pytest.mark.parametrize("text", [
    pytest.param("[" * 100000, id="deep-list"),
    pytest.param('{"a":' * 100000, id="deep-object"),
])
def test_deeply_nested_json_fails_closed(policy_file, text):
    policy_file.write_text(text)
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY


@pytest.mark.parametrize("text", [
    '{"requires_sandbox": false}', '{"network": "ask", "extra": 1}', '{"Network": "deny"}',
])
def test_unknown_keys_fail_closed(policy_file, text):
    policy_file.write_text(text)
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY


def test_parse_policy_raises_value_error_for_hostile_input():
    for text in ('{"network": ["deny"]}', "[" * 100000, '{"typo": 1}'):
        with pytest.raises(ValueError):
            pol.parse_policy(text)


def test_unreadable_path_fails_closed(policy_file):
    policy_file.mkdir()  # a directory where the file should be: stat works, read fails
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY


def test_posix_writable_or_non_root_file_fails_closed(policy_file, monkeypatch):
    policy_file.write_text('{"network": "ask"}')
    monkeypatch.setattr(pol, "_is_posix", lambda: True)
    # Non-root: the file is not root-owned. Root (CI containers): the explicit
    # chmod makes it group/world-writable. On Windows os.stat already reports
    # 0o666. Every case must fail closed.
    policy_file.chmod(0o666)
    assert pol.load_policy() == pol.FAIL_CLOSED_POLICY


def test_owner_check_accepts_root_owned_0644():
    from types import SimpleNamespace
    assert pol._posix_owner_ok(SimpleNamespace(st_uid=0, st_mode=0o100644))
    assert not pol._posix_owner_ok(SimpleNamespace(st_uid=0, st_mode=0o100664))
    assert not pol._posix_owner_ok(SimpleNamespace(st_uid=501, st_mode=0o100644))


def test_cache_follows_mtime(policy_file):
    import os
    policy_file.write_text('{"network": "deny"}')
    assert pol.load_policy().network == "deny"
    policy_file.write_text('{"network": "ask", "filesystem": "strict"}')
    st = policy_file.stat()
    os.utime(policy_file, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    assert pol.load_policy() == pol.Policy("enabled", "ask", "strict", False, host_shell="deny", auto_approve="deny")


def test_policy_paths_per_platform(monkeypatch):
    monkeypatch.setenv("ProgramData", r"C:\ProgramData")
    assert pol.platform_policy_path("win32").parts[-2:] == ("AIGator", "sandbox-policy.json")
    assert pol.platform_policy_path("darwin").as_posix() == "/Library/Application Support/AIGator/sandbox-policy.json"
    assert pol.platform_policy_path("linux").as_posix() == "/etc/aigator/sandbox-policy.json"


def test_as_dict():
    assert pol.Policy().as_dict() == {
        "code_runner": "enabled", "network": "ask", "filesystem": "ask", "require_sandbox": False,
        "saved_permissions": "allow", "host_shell": "allow", "persistent_permissions": "allow",
        "marketplace_allowed_tiers": ("Native", "Verified", "Community", "Mine"),
        "require_pinned_installs": False, "approved_digests": None, "blocked_data_flows": (),
        "block_bundle_stdio_mcp": False,
        "host_mcp_user_consent": True, "host_mcp_exceptions": (),
        "agent_messaging": "allow", "self_chat_autosend": "allow", "auto_approve": "allow",
    }


@pytest.mark.parametrize("key", ["agent_messaging", "self_chat_autosend", "auto_approve"])
def test_relay_switches(key):
    from sandbox.policy import parse_policy, DEFAULT_POLICY, FAIL_CLOSED_POLICY
    assert getattr(DEFAULT_POLICY, key) == "allow"
    assert getattr(parse_policy('{"%s": "deny"}' % key), key) == "deny"
    assert getattr(FAIL_CLOSED_POLICY, key) == "deny"
    for bad in ('"maybe"', "true", "1", "null"):
        with pytest.raises(ValueError):
            parse_policy('{"%s": %s}' % (key, bad))


def test_block_bundle_stdio_mcp_field():
    from sandbox.policy import parse_policy, DEFAULT_POLICY, FAIL_CLOSED_POLICY
    assert DEFAULT_POLICY.block_bundle_stdio_mcp is False
    assert parse_policy('{"block_bundle_stdio_mcp": true}').block_bundle_stdio_mcp is True
    assert FAIL_CLOSED_POLICY.block_bundle_stdio_mcp is True
    for bad in ('"yes"', "1", "null", "[]"):
        with pytest.raises(ValueError):
            parse_policy('{"block_bundle_stdio_mcp": %s}' % bad)


def test_saved_permissions_field():
    from sandbox.policy import parse_policy, DEFAULT_POLICY, FAIL_CLOSED_POLICY
    assert DEFAULT_POLICY.saved_permissions == "allow"
    assert parse_policy('{"saved_permissions": "deny"}').saved_permissions == "deny"
    assert FAIL_CLOSED_POLICY.saved_permissions == "deny"
    assert DEFAULT_POLICY.as_dict()["saved_permissions"] == "allow"
    with pytest.raises(ValueError):
        parse_policy('{"saved_permissions": "maybe"}')


def test_persistent_permissions_field():
    from sandbox.policy import parse_policy, DEFAULT_POLICY, FAIL_CLOSED_POLICY
    assert DEFAULT_POLICY.persistent_permissions == "allow"
    assert parse_policy('{"persistent_permissions": "deny"}').persistent_permissions == "deny"
    assert FAIL_CLOSED_POLICY.persistent_permissions == "deny"
    with pytest.raises(ValueError):
        parse_policy('{"persistent_permissions": "maybe"}')


def test_blocked_data_flows_parse_and_validate():
    from sandbox.policy import parse_policy
    assert parse_policy('{"blocked_data_flows": ["email > slack", "*>jira"]}').blocked_data_flows == ("email>slack", "*>jira")
    assert parse_policy('{"blocked_data_flows": []}').blocked_data_flows == ()
    for bad in ('"email>"', '["emial>slack"]', '["email>sharepoint"]', '["email"]', '["a>b>c"]', '[1]'):
        with pytest.raises(ValueError):
            parse_policy('{"blocked_data_flows": %s}' % bad)


def test_blocked_flow_matching(monkeypatch):
    import data_sources
    monkeypatch.setattr(pol, "load_policy", lambda: pol.Policy(blocked_data_flows=("email>slack", "web>*", "*>jira")))
    assert data_sources.blocked_flow({"email"}, "slack-post") == "email>slack"
    assert data_sources.blocked_flow({"email"}, "teams-message") is None
    assert data_sources.blocked_flow({"web"}, "email-send") == "web>*"
    assert data_sources.blocked_flow({"confluence"}, "jira-create") == "*>jira"
    assert data_sources.blocked_flow(set(), "jira-create") is None


def test_sensitivity_markers():
    import data_sources
    assert data_sources.sensitivity_markers({"subject": "Roadmap", "body": "AMD Restricted and confidential"}) == [
        "AMD Restricted", "confidential"]
    assert data_sources.sensitivity_markers({"body": "lunch at noon"}) == []
