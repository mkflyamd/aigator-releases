"""A host start is not a sandbox start: nothing the sandbox launcher installs for itself may reach the server's env."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import google_accounts
from mcp import consent


def _spawn(monkeypatch, tmp_path, platform, args=("--yes",)):
    seen = {}

    class FakePopen:
        pid = 4321

        def __init__(self, argv, **kw):
            seen["env"] = kw["env"]

    class NoRecords:
        def reclaim(self, container):
            return False

        def record(self, container, pid):
            pass

        def forget(self, container):
            pass

    monkeypatch.setattr(consent, "host_records", lambda: NoRecords())
    monkeypatch.setattr(sys, "platform", platform)
    # Faking win32 on a POSIX runner: the flags the launcher reads only exist on real Windows.
    if platform == "win32":
        monkeypatch.setattr(consent.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(consent.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(consent, "HostProcess", lambda proc, on_release=None: proc)
    monkeypatch.setattr(consent, "server_home", lambda _cid: tmp_path)
    monkeypatch.setenv("PATH", "x")
    consent.spawn_host({"id": "c1", "args": list(args), "env": {"NAME": "v"}}, Path("npx"))
    return seen["env"]


import pytest


def test_host_start_does_not_preload_the_sandbox_node_shim(monkeypatch, tmp_path):
    env = _spawn(monkeypatch, tmp_path, "win32")
    assert "NODE_OPTIONS" not in env  # the shim file only exists inside a sandbox run, so --require of it kills Node
    assert env["NAME"] == "v"  # the declared environment still arrives


def test_host_start_keeps_the_machines_trust_and_proxy_settings(monkeypatch, tmp_path):
    # A corporate network re-signs TLS; without these a package download (npx) never completes and the start times out.
    for name in ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.setenv(name, "corp-" + name)
    monkeypatch.setenv("AIGATOR_SHELL_KEY", "aigator-fake-api-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "aigator-fake-api-key")
    env = _spawn(monkeypatch, tmp_path, "win32")
    assert env["NODE_EXTRA_CA_CERTS"] == "corp-NODE_EXTRA_CA_CERTS"
    assert env["SSL_CERT_FILE"] == "corp-SSL_CERT_FILE"
    assert env["HTTPS_PROXY"] == "corp-HTTPS_PROXY"
    assert env["NO_PROXY"] == "corp-NO_PROXY"
    assert "AIGATOR_SHELL_KEY" not in env and "ANTHROPIC_API_KEY" not in env


def test_host_start_makes_uv_trust_the_machines_certificate_store(monkeypatch, tmp_path):
    # Preparation sets this for its own sandboxed uv; a host `uv run --with ...` downloads the same packages and
    # fails with UnknownIssuer behind TLS inspection unless uv also reads the OS store.
    monkeypatch.delenv("UV_NATIVE_TLS", raising=False)
    monkeypatch.delenv("UV_SYSTEM_CERTS", raising=False)
    env = _spawn(monkeypatch, tmp_path, "win32")
    assert env["UV_NATIVE_TLS"] == "1"
    assert env["UV_SYSTEM_CERTS"] == "true"


GOOGLE_ARGS = ("workspace-mcp", "--transport", "streamable-http")


def test_host_start_saves_google_sign_ins_where_ai_gator_reads_them(monkeypatch, tmp_path):
    # A host start moves the server's home folder into its own state/, so the server would save the sign-in there.
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path / "creds"))
    env = _spawn(monkeypatch, tmp_path, "win32", GOOGLE_ARGS)
    assert env["WORKSPACE_MCP_CREDENTIALS_DIR"] == str(google_accounts.credentials_dir())


def test_host_start_leaves_other_servers_without_a_google_folder(monkeypatch, tmp_path):
    env = _spawn(monkeypatch, tmp_path, "win32")
    assert "WORKSPACE_MCP_CREDENTIALS_DIR" not in env


def test_host_start_keeps_a_google_sign_in_saved_in_the_server_folder(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(creds))
    stranded = tmp_path / "state" / ".google_workspace_mcp" / "credentials"
    stranded.mkdir(parents=True)
    (stranded / "user@example.com.json").write_text("{}", encoding="utf-8")
    (stranded / "oauth_states.json").write_text("{}", encoding="utf-8")
    _spawn(monkeypatch, tmp_path, "win32", GOOGLE_ARGS)
    assert google_accounts.signed_in_accounts() == ["user@example.com"]
    assert not (stranded / "user@example.com.json").exists()  # moved, so Clear credentials cannot be undone by it
    assert not (creds / "oauth_states.json").exists()


def test_host_start_does_not_replace_a_newer_google_sign_in(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(creds))
    stranded = tmp_path / "state" / ".google_workspace_mcp" / "credentials"
    stranded.mkdir(parents=True)
    creds.mkdir()
    (stranded / "user@example.com.json").write_text('{"from": "old"}', encoding="utf-8")
    (creds / "user@example.com.json").write_text('{"from": "new"}', encoding="utf-8")
    os.utime(stranded / "user@example.com.json", (1, 1))
    _spawn(monkeypatch, tmp_path, "win32", GOOGLE_ARGS)
    assert (creds / "user@example.com.json").read_text(encoding="utf-8") == '{"from": "new"}'
    assert not (stranded / "user@example.com.json").exists()  # else it would come back after Clear credentials


def test_host_start_replaces_an_older_google_sign_in(monkeypatch, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(real))
    stranded = tmp_path / "state" / ".google_workspace_mcp" / "credentials"
    stranded.mkdir(parents=True)
    (real / "user@example.com.json").write_text('{"from": "old"}', encoding="utf-8")
    os.utime(real / "user@example.com.json", (1, 1))
    (stranded / "user@example.com.json").write_text('{"from": "new"}', encoding="utf-8")

    google_accounts.host_start_env(["workspace-mcp"], tmp_path / "state")

    assert (real / "user@example.com.json").read_text(encoding="utf-8") == '{"from": "new"}'
    assert not (stranded / "user@example.com.json").exists()


@pytest.mark.parametrize("package", ["workspace-mcp@latest", "workspace-mcp==1.2.3"])
def test_host_start_recognises_a_versioned_google_package(monkeypatch, tmp_path, package):
    import google_accounts

    monkeypatch.setenv("WORKSPACE_MCP_CREDENTIALS_DIR", str(tmp_path / "creds"))
    env = google_accounts.host_start_env([package], tmp_path / "state")
    assert env == {"WORKSPACE_MCP_CREDENTIALS_DIR": str(tmp_path / "creds")}
