"""The declaration, its digests, the preview and the stored approval for stdio MCP servers."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from marketplace import mcp_service as svc


@pytest.fixture
def store(monkeypatch):
    """An in-memory connection list standing in for the manager's storage."""
    from mcp import manager

    state = {"connections": []}
    monkeypatch.setattr(manager, "_load_connections", lambda: [dict(c) for c in state["connections"]])
    monkeypatch.setattr(manager, "_save_connections", lambda conns: state.__setitem__("connections", [dict(c) for c in conns]))
    return state


@pytest.fixture
def script(tmp_path):
    folder = tmp_path / "srv"
    folder.mkdir()
    (folder / "server.py").write_text("print(1)")
    return folder


def _conn(script, **kw):
    base = {"id": "c1", "transport": "stdio", "command": "python", "args": [str(script / "server.py")], "env": {"TOKEN": "aigator-fake-api-key"}}
    base.update(kw)
    return base


def test_the_proposal_starts_from_what_the_connection_already_says(script):
    decl = svc.proposed_declaration(_conn(script))
    assert decl.server_dir == str(script.resolve())
    assert decl.env_names == ("TOKEN",) and decl.fs_read == () and decl.fs_write == () and decl.network is False


@pytest.mark.parametrize("command", ["npx", "uvx", "uv", "pipx", "npx.cmd", "C:/tools/uvx.exe"])
def test_package_launchers_propose_network_on(command):
    assert svc.proposed_declaration({"command": command, "args": ["pkg"]}).network is True


def test_other_commands_propose_network_off():
    assert svc.proposed_declaration({"command": "python", "args": ["-m", "x"]}).network is False


def test_a_command_with_no_script_has_no_server_folder():
    assert svc.server_dir_for({"command": "npx", "args": ["-y", "pkg"]}) is None


def test_a_relative_script_is_resolved_against_the_configured_folder(script):
    conn = {"command": "python", "args": ["server.py"], "cwd": str(script)}
    assert svc.server_dir_for(conn) == script.resolve()


def test_a_plugin_server_uses_its_recorded_folder(script):
    assert svc.server_dir_for({"plugin_id": "p", "command": "node", "args": ["x.js"], "server_dir": str(script)}) == script


@pytest.mark.parametrize("raw", [{"env_names": ["1BAD"]}, {"env_names": ["has space"]}, {"env_names": ["AIGATOR_SHELL_KEY"]},
                                 {"env_names": ["aigator_x"]}, {"fs_read": ["relative/path"]}, {"fs_write": ["/definitely/not/here"]}])
def test_a_declaration_that_cannot_be_approved_is_refused(raw):
    with pytest.raises(svc.DeclarationError):
        svc.validate_declaration(svc.Declaration.from_dict(raw))


@pytest.mark.parametrize("raw", [[], {"network": "yes"}, {"fs_read": "x"}, {"env_names": [1]}, {"server_dir": 3}])
def test_a_malformed_declaration_is_refused(raw):
    with pytest.raises(svc.DeclarationError):
        svc.Declaration.from_dict(raw)


def test_the_approval_digest_changes_with_every_capability_and_with_the_files(script):
    conn = _conn(script)
    base = svc.compute_digests(conn, svc.proposed_declaration(conn))
    wider = svc.Declaration(network=True, env_names=("TOKEN",), server_dir=str(script.resolve()))
    assert svc.compute_digests(conn, wider).approval != base.approval
    (script / "server.py").write_text("print(2)")
    assert svc.compute_digests(conn, svc.proposed_declaration(conn)).approval != base.approval


def test_env_values_are_not_part_of_the_digest(script):
    one = _conn(script)
    two = _conn(script, env={"TOKEN": "another"})
    decl = svc.proposed_declaration(one)
    assert svc.compute_digests(one, decl).approval == svc.compute_digests(two, decl).approval


def test_the_preview_is_plain_words_and_bound_to_digests(script):
    p = svc.preview(_conn(script))
    text = "\n".join(p["lines"])
    assert p["contained"] and p["approved"] is False and p["approval_digest"].startswith("sha256:")
    assert "Network: none" in text and "TOKEN" in text and "aigator-fake-api-key" not in text


def test_a_browser_server_previews_as_running_on_the_computer():
    p = svc.preview({"id": "b", "transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"]})
    assert p["contained"] is False and "full user access" in " ".join(p["lines"])


def test_approve_stores_a_digest_computed_from_disk_not_one_supplied(store, script):
    store["connections"] = [_conn(script)]
    result = svc.approve("c1", {"network": True, "env_names": ["TOKEN"], "server_dir": str(script)})
    assert result.ok
    saved = store["connections"][0]["sandbox"]["approval"]
    assert saved["declaration"]["network"] is True
    assert saved["digest"] == svc.compute_digests(store["connections"][0], svc.stored_declaration(store["connections"][0])).approval
    assert svc.approval_is_current(store["connections"][0])


def test_a_change_to_the_files_or_the_command_invalidates_the_approval(store, script):
    store["connections"] = [_conn(script)]
    svc.approve("c1")
    assert svc.approval_is_current(store["connections"][0])
    (script / "server.py").write_text("print('changed')")
    assert not svc.approval_is_current(store["connections"][0])
    (script / "server.py").write_text("print(1)")
    assert svc.approval_is_current(store["connections"][0])
    store["connections"][0]["args"] = [str(script / "server.py"), "--extra"]
    assert not svc.approval_is_current(store["connections"][0])


def test_a_connection_that_was_never_approved_is_not_current(script):
    assert not svc.approval_is_current(_conn(script))


def test_a_server_that_cannot_be_contained_needs_host_consent_not_an_approval(store):
    store["connections"] = [{"id": "b", "transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@latest"]}]
    result = svc.approve("b")
    assert not result.ok and result.needs_host_consent and "sandbox" not in store["connections"][0]


def test_approving_an_unknown_or_non_stdio_connection_fails(store):
    store["connections"] = [{"id": "h", "transport": "http"}]
    assert not svc.approve("nope").ok and not svc.approve("h").ok


def test_a_reserved_name_is_refused_when_approving(store, script):
    store["connections"] = [_conn(script)]
    result = svc.approve("c1", {"env_names": ["AIGATOR_SHELL_KEY"]})
    assert not result.ok and "reserved" in result.error
