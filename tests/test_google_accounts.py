import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest

import google_accounts as ga


def test_normalize_accounts_lowercases_dedupes_and_drops_empties():
    assert ga.normalize_accounts([" A@Example.test ", "", "a@example.test", "b@example.test", None]) == [
        "a@example.test",
        "b@example.test",
    ]
    assert ga.normalize_accounts(None) == []


def test_is_valid_email():
    assert ga.is_valid_email("a@example.test")
    assert not ga.is_valid_email("not-an-email")
    assert not ga.is_valid_email("a b@example.test")


def test_configured_accounts_prefers_list_then_legacy_single_email():
    assert ga.configured_accounts({"google_accounts": ["A@example.test", "b@example.test"]}) == [
        "a@example.test",
        "b@example.test",
    ]
    assert ga.configured_accounts({"google_user_email": "Old@Example.test"}) == ["old@example.test"]
    assert ga.configured_accounts({}) == []


def test_configured_accounts_empty_list_wins_over_stale_single_email():
    cfg = {"google_accounts": [], "google_user_email": "old@example.test"}
    assert ga.configured_accounts(cfg) == []


def test_signed_in_accounts_reads_credentials_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path))
    (tmp_path / "One@Example.test.json").write_text("{}")
    (tmp_path / "two@example.test.json").write_text("{}")
    (tmp_path / "notes.txt").write_text("x")
    assert ga.signed_in_accounts() == ["one@example.test", "two@example.test"]


def test_signed_in_accounts_missing_dir_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path / "absent"))
    assert ga.signed_in_accounts() == []


def test_resolve_keeps_listed_account():
    assert ga.resolve_google_account("B@example.test", ["a@example.test", "b@example.test"], []) == "b@example.test"


def test_resolve_defaults_only_when_the_request_is_blank():
    accounts = ["a@example.test", "b@example.test"]
    assert ga.resolve_google_account(None, accounts, []) == "a@example.test"
    assert ga.resolve_google_account("", accounts, []) == "a@example.test"
    assert ga.resolve_google_account("   ", accounts, []) == "a@example.test"


def test_resolve_rejects_an_explicit_account_that_is_not_set_up():
    accounts = ["a@example.test", "b@example.test"]
    with pytest.raises(ga.GoogleAccountError) as exc:
        ga.resolve_google_account("other@example.test", accounts, [])
    message = str(exc.value)
    assert "other@example.test" in message
    assert "a@example.test" in message and "b@example.test" in message
    assert "Nothing was read or changed" in message


def test_resolve_with_no_accounts_uses_sole_signed_in_file():
    assert ga.resolve_google_account(None, [], ["only@example.test"]) == "only@example.test"
    assert ga.resolve_google_account("ONLY@example.test", [], ["only@example.test"]) == "only@example.test"


def test_resolve_with_no_accounts_rejects_a_different_explicit_account():
    with pytest.raises(ga.GoogleAccountError):
        ga.resolve_google_account("x@example.test", [], ["only@example.test"])


def test_resolve_with_no_accounts_and_no_unique_file_raises():
    with pytest.raises(ga.GoogleAccountError) as exc:
        ga.resolve_google_account(None, [], [])
    assert "Settings" in str(exc.value)
    with pytest.raises(ga.GoogleAccountError):
        ga.resolve_google_account(None, [], ["a@example.test", "b@example.test"])


def test_resolve_for_call_loads_config(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setattr("config.load_config", lambda: {"google_accounts": ["a@example.test"]})
    assert ga.resolve_google_account_for_call("A@example.test") == "a@example.test"
    assert ga.resolve_google_account_for_call(None) == "a@example.test"
    with pytest.raises(ga.GoogleAccountError):
        ga.resolve_google_account_for_call("zzz@example.test")


def test_probe_invalid_client(monkeypatch):
    monkeypatch.setattr(ga, "_post_token", lambda data, timeout: (401, {"error": "invalid_client"}))
    assert ga.probe_google_client("id.apps.googleusercontent.com", "aigator-fake-api-key") == "invalid_client"


def test_probe_invalid_grant_means_credentials_are_valid(monkeypatch):
    monkeypatch.setattr(ga, "_post_token", lambda data, timeout: (400, {"error": "invalid_grant"}))
    assert ga.probe_google_client("id.apps.googleusercontent.com", "aigator-fake-api-key") == "ok"


def test_probe_network_failure_is_unknown(monkeypatch):
    def boom(data, timeout):
        raise OSError("offline")

    monkeypatch.setattr(ga, "_post_token", boom)
    assert ga.probe_google_client("id.apps.googleusercontent.com", "aigator-fake-api-key") == "unknown"


def _token_dir(tmp_path, monkeypatch, *names):
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path))
    for name in names:
        (tmp_path / f"{name}.json").write_text("{}")


def test_pending_sign_in_states_are_not_an_account(tmp_path, monkeypatch):
    _token_dir(tmp_path, monkeypatch, "oauth_states", "a%2Bx@example.test")
    assert ga.signed_in_accounts() == ["a+x@example.test"]


def test_has_sign_in_needs_a_token_for_a_configured_account(tmp_path, monkeypatch):
    _token_dir(tmp_path, monkeypatch, "oauth_states")
    assert not ga.has_sign_in({})
    _token_dir(tmp_path, monkeypatch, "b@example.test")
    assert ga.has_sign_in({})
    assert ga.has_sign_in({"google_accounts": ["a@example.test", "b@example.test"]})
    assert not ga.has_sign_in({"google_accounts": ["a@example.test"]})


def test_forget_sign_ins_removes_token_files_only(tmp_path, monkeypatch):
    _token_dir(tmp_path, monkeypatch, "oauth_states", "a@example.test", "b@example.test")
    ga.forget_sign_ins()
    assert [p.name for p in tmp_path.iterdir()] == ["oauth_states.json"]


def test_forget_sign_ins_also_removes_tokens_left_in_a_server_folder(tmp_path, monkeypatch):
    # The next host start would move such a token back and undo Clear credentials.
    monkeypatch.setattr("mcp.containment.mcp_root", lambda: tmp_path / "mcp")
    _token_dir(tmp_path, monkeypatch)
    left = tmp_path / "mcp" / "abc" / "state" / ".google_workspace_mcp" / "credentials"
    left.mkdir(parents=True)
    (left / "a@example.test.json").write_text("{}")
    ga.forget_sign_ins()
    assert list(left.iterdir()) == []


@pytest.mark.parametrize("reply", [
    "**ACTION REQUIRED**\nAuthorization URL: https://accounts.google.com/o/oauth2/auth?client_id=x&state=y\nThen retry.",
    "[Click here](https://accounts.google.com/o/oauth2/auth?client_id=x&state=y)",
])
def test_auth_url_is_read_from_the_helper_reply(reply):
    assert ga.auth_url_in(reply) == "https://accounts.google.com/o/oauth2/auth?client_id=x&state=y"


def test_auth_url_ignores_other_hosts():
    assert ga.auth_url_in("https://accounts.google.com.example.test/o/oauth2/auth?x=1") == ""
    assert ga.auth_url_in("Already authenticated") == ""


def _link_dir(link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


# A contained server can write its state folder, so a link there must not reach files outside it.
@pytest.mark.parametrize("planted", [(".google_workspace_mcp", "credentials"), (".google_workspace_mcp",)])
def test_a_link_in_a_server_folder_is_not_followed(tmp_path, monkeypatch, planted):
    outside = tmp_path / "outside"
    victim = outside.joinpath(*(("credentials",) if len(planted) == 1 else ()), "settings.json")
    victim.parent.mkdir(parents=True)
    victim.write_text("keep", encoding="utf-8")
    real = tmp_path / "real"
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(real))
    monkeypatch.setattr("mcp.containment.mcp_root", lambda: tmp_path / "mcp")
    state = tmp_path / "mcp" / "conn" / "state"
    _link_dir(state.joinpath(*planted), outside)

    ga.host_start_env(["workspace-mcp"], state)
    ga.forget_sign_ins()

    assert victim.read_text(encoding="utf-8") == "keep"
    assert not (real / "settings.json").exists()


@pytest.mark.parametrize("broken", ["unreadable folder", "entry that cannot be removed"])
def test_one_broken_server_folder_does_not_keep_other_tokens(tmp_path, monkeypatch, broken):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "a@example.test.json").write_text("{}")
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(shared))
    monkeypatch.setattr("mcp.containment.mcp_root", lambda: tmp_path / "mcp")
    bad, good = (tmp_path / "mcp" / n / "state" / ".google_workspace_mcp" / "credentials" for n in ("a", "b"))
    good.mkdir(parents=True)
    (good / "b@example.test.json").write_text("{}")
    bad.mkdir(parents=True)
    if broken == "unreadable folder":
        real_is_dir = pathlib.Path.is_dir

        def is_dir(path):
            if path == bad:
                raise PermissionError(path)
            return real_is_dir(path)

        monkeypatch.setattr(pathlib.Path, "is_dir", is_dir)
    else:
        (bad / "c@example.test.json").mkdir()

    ga.forget_sign_ins()

    assert list(shared.iterdir()) == []
    assert list(good.iterdir()) == []
