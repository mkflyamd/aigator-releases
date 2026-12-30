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
    assert decl.env_names == ("TOKEN",) and decl.fs_read == () and decl.fs_write == () and decl.network is True


@pytest.mark.parametrize("command", ["npx", "uvx", "uv", "pipx", "npx.cmd", "C:/tools/uvx.exe"])
def test_package_launchers_propose_network_on(command):
    assert svc.proposed_declaration({"command": command, "args": ["pkg"]}).network is True


def test_every_server_proposes_network_on():
    """A server that talks to anything (an API, a cloud account, a browser sign-in) needs it, so the review starts with
    it on and the user can turn it off."""
    assert svc.proposed_declaration({"command": "python", "args": ["-m", "x"]}).network is True
    prepared = {"command": "python", "args": ["-m", "x"], "launch_deps": {"dependencies": ["x"], "python": ">=3.11"}}
    assert svc.proposed_declaration(prepared).network is True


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
    narrower = svc.Declaration(network=False, env_names=("TOKEN",), server_dir=str(script.resolve()))
    assert svc.compute_digests(conn, narrower).approval != base.approval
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
    assert "Network: can reach the internet" in text and "TOKEN" in text and "aigator-fake-api-key" not in text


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


def test_re_approving_with_a_new_folder_stores_a_digest_that_is_current(store, tmp_path, script):
    """The digest an approval stores covers the folder that same approval names, so re-approving a different folder
    leaves a current approval instead of one that can never match (and a start that is refused with "needs approval")."""
    other = tmp_path / "other"
    other.mkdir()
    (other / "server.py").write_text("print(2)")
    store["connections"] = [_conn(script)]

    assert svc.approve("c1", {"server_dir": str(script)}).ok
    assert svc.approval_is_current(store["connections"][0])

    assert svc.approve("c1", {"server_dir": str(other)}).ok
    saved = store["connections"][0]["sandbox"]["approval"]["declaration"]
    assert Path(saved["server_dir"]) == other.resolve()
    assert svc.approval_is_current(store["connections"][0])


def test_a_reapproval_does_not_clear_a_proved_sandbox_failure(store, tmp_path):
    from marketplace import mcp_service

    script = tmp_path / "srv"
    script.mkdir()
    (script / "server.py").write_text("print(1)")
    conn = {
        "id": "p1", "transport": "stdio", "command": "python",
        "args": [str(script / "server.py")], "env": {}, "server_dir": str(script.resolve()),
        "sandbox": {
            "runtime": {
                "host_reason": "Windows will not let the sandbox reach something this server needs.",
                "error": "some sandbox failure",
                "launch": {
                    "command": "python",
                    "args": [str(script / "server.py")],
                    "cwd": "",
                    "env_names": [],
                    "server_dir": str(script.resolve()),
                },
                "at": "2026-01-01T00:00:00+00:00",
            },
        },
    }
    store["connections"] = [conn]
    result = mcp_service.approve("p1")
    assert not result.ok
    assert result.needs_host_consent
    assert "cannot run in the sandbox" in result.error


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


@pytest.fixture
def gator(monkeypatch, tmp_path):
    """A fake ~/.gator with one installed skill folder."""
    home = tmp_path / "home"
    root = home / ".gator"
    skill = root / "skills" / "imported"
    skill.mkdir(parents=True)
    (skill / "server.py").write_text("print(1)")
    (root / "config.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(svc, "_install_roots", lambda: [(root / "skills").resolve(), (root / "plugins" / "cache").resolve()])
    return root


def _installed(gator, **kw):
    skill = gator / "skills" / "imported"
    base = {"id": "plugin:imported:s", "transport": "stdio", "command": "python", "args": ["server.py"], "cwd": str(skill),
            "plugin_id": "imported", "server_dir": str(skill), "env": {}}
    base.update(kw)
    return base


def test_the_installed_folder_of_a_skill_can_be_approved(store, gator):
    store["connections"] = [_installed(gator)]
    assert svc.approve("plugin:imported:s").ok
    saved = store["connections"][0]["sandbox"]["approval"]["declaration"]
    assert Path(saved["server_dir"]) == (gator / "skills" / "imported").resolve()


def test_a_server_dir_in_the_request_cannot_widen_an_installed_server(store, gator):
    store["connections"] = [_installed(gator)]
    assert svc.approve("plugin:imported:s", {"server_dir": str(gator), "network": True}).ok
    saved = store["connections"][0]["sandbox"]["approval"]["declaration"]
    assert Path(saved["server_dir"]) == (gator / "skills" / "imported").resolve()


@pytest.mark.parametrize("target", ["", "config.json", "skills", "plugins/cache"])
def test_a_user_added_server_can_never_be_given_ai_gator_own_folder(store, gator, script, target):
    folder = gator / target if target else gator
    folder = folder if folder.is_dir() else gator
    conn = _conn(script)
    store["connections"] = [conn]
    result = svc.approve("c1", {"server_dir": str(folder), "network": True})
    assert not result.ok and "own folder" in result.error
    assert "sandbox" not in store["connections"][0]


def test_a_script_kept_inside_ai_gator_folder_is_refused_for_a_user_added_server(store, gator):
    (gator / "stray.py").write_text("print(1)")
    store["connections"] = [{"id": "u", "transport": "stdio", "command": "python", "args": [str(gator / "stray.py")], "env": {}}]
    result = svc.approve("u")
    assert not result.ok and "own folder" in result.error


def test_an_installed_server_cannot_point_at_another_folder_in_ai_gator(store, gator):
    store["connections"] = [_installed(gator, server_dir=str(gator), cwd=str(gator))]
    assert not svc.approve("plugin:imported:s").ok


def test_the_preview_reports_the_refusal_and_does_not_fingerprint_it(gator, script):
    p = svc.preview(_conn(script), svc.Declaration(server_dir=str(gator)))
    assert p["problems"] and p["approval_digest"] is None and not p["approved"]


def test_a_stored_approval_for_ai_gator_own_folder_is_refused_at_start(gator, script):
    conn = _conn(script)
    forged = svc.Declaration(network=True, server_dir=str(gator))
    conn["sandbox"] = {"approval": {"digest": svc.compute_digests({**conn, "server_dir": str(gator)}, forged).approval,
                                    "declaration": forged.to_dict(), "at": "x"}}
    assert svc.approval_is_current(conn)
    with pytest.raises(svc.StartRefused, match="own folder"):
        svc._gate(conn)


def test_the_add_request_model_drops_fields_it_does_not_declare():
    from routes.mcp_routes import MCPConnectionRequest

    dumped = MCPConnectionRequest(transport="stdio", command="python", server_dir="/x", sandbox={"approval": {}}, plugin_id="p").model_dump()
    assert not {"server_dir", "sandbox", "plugin_id"} & set(dumped)
