"""A locally imported skill that ships a Python MCP server is shown, approved and
registered without any setup script."""
import base64
import importlib
import json
import threading
from unittest.mock import MagicMock, patch

import pytest

from marketplace import permissions as P
from marketplace.mcp_inference import infer_launch_spec

SKILL_MD = b"---\nname: Snowflake MCP\ndescription: d\n---\n# Snowflake\nQuery it."

SERVER = b"""from fastmcp import FastMCP

server = FastMCP("snowflake")


@server.tool()
def ping() -> str:
    return "pong"


if __name__ == "__main__":
    server.run(transport="stdio")
"""

PYPROJECT = b"""[project]
name = "snowflake-mcp"
version = "1.0.2"
requires-python = ">=3.11,<3.13"
dependencies = ["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]

[project.scripts]
snowflake-mcp = "snowflake_mcp.main:main"

[build-system]
requires = ["not a real backend"]
build-backend = "does.not.exist"
"""

FILES = {"SKILL.md": SKILL_MD, "scripts/main.py": SERVER, "pyproject.toml": PYPROJECT}
EXPECTED_ARGS = [
    "run", "--no-project", "--python", ">=3.11,<3.13",
    "--with=fastmcp>=3.2.0,<4.0.0", "--with=click>=8.0.0", "scripts/main.py",
]


def test_the_snowflake_layout_infers_a_uv_launch():
    spec = infer_launch_spec(FILES)

    assert spec is not None
    assert spec.name == "snowflake-mcp"
    assert spec.command == "uv"
    assert spec.args() == EXPECTED_ARGS


WRAPPED_SERVER = b"""import click
from fastmcp import FastMCP

server = FastMCP("snowflake")


@click.command()
def main() -> None:
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
"""


def test_a_server_started_by_a_main_function_the_guard_calls_matches():
    spec = infer_launch_spec({**FILES, "scripts/main.py": WRAPPED_SERVER})

    assert spec is not None and spec.args() == EXPECTED_ARGS


def test_a_guard_that_calls_a_function_which_never_runs_the_server_does_not_match():
    idle = WRAPPED_SERVER.replace(b'server.run(transport="stdio")', b"print('hi')")

    assert infer_launch_spec({**FILES, "scripts/main.py": idle}) is None


def test_inference_is_a_pure_function_of_the_files():
    assert infer_launch_spec(FILES) == infer_launch_spec(dict(reversed(list(FILES.items()))))


def test_python_pin_is_left_out_when_the_project_declares_none():
    pyproject = PYPROJECT.replace(b'requires-python = ">=3.11,<3.13"\n', b"")

    spec = infer_launch_spec({**FILES, "pyproject.toml": pyproject})

    assert "--python" not in spec.args()


@pytest.mark.parametrize(
    "changes",
    [
        {"pyproject.toml": b'[project]\nname = "x"\ndependencies = ["click"]\n'},
        {"pyproject.toml": b'[project]\nname = "x"\ndependencies = []\n'},
        {"pyproject.toml": b'[project]\nname = "x"\ndependencies = ["fastmcp", "--index-url=http://evil"]\n'},
        {"pyproject.toml": b'[project]\nname = "x"\ndependencies = ["fastmcp\\nclick"]\n'},
        {"pyproject.toml": b'[project]\nname = "x"\nrequires-python = "-1"\ndependencies = ["fastmcp"]\n'},
        {"pyproject.toml": b"this is not toml ["},
        {"scripts/main.py": b"def broken(:\n"},
        {"scripts/main.py": SERVER.replace(b'if __name__ == "__main__":\n    server.run(transport="stdio")', b"server.run()")},
        {"scripts/main.py": SERVER.replace(b"FastMCP(", b"make(")},
        {"scripts/main.py": SERVER.replace(b"from fastmcp import FastMCP", b"FastMCP = dict")},
        {"scripts/main.py": SERVER.replace(b"server.run(", b"server.go(")},
    ],
)
def test_files_that_do_not_fit_the_rule_infer_nothing(changes):
    assert infer_launch_spec({**FILES, **changes}) is None


def test_a_folder_without_a_pyproject_infers_nothing():
    assert infer_launch_spec({k: v for k, v in FILES.items() if k != "pyproject.toml"}) is None


def test_the_low_level_mcp_server_api_also_matches():
    low_level = b"""from mcp.server import Server

app = Server("demo")

if __name__ == "__main__":
    app.run()
"""
    pyproject = b'[project]\nname = "x"\ndependencies = ["mcp[cli]>=1.27"]\n'

    spec = infer_launch_spec({"SKILL.md": SKILL_MD, "srv.py": low_level, "pyproject.toml": pyproject})

    assert spec is not None and spec.entry == "srv.py"


@pytest.mark.parametrize("path", ["tests/server.py", ".venv/server.py", "node_modules/x/server.py", "scripts/test_main.py"])
def test_server_files_in_test_and_environment_folders_are_ignored(path):
    files = {"SKILL.md": SKILL_MD, path: SERVER, "pyproject.toml": PYPROJECT}

    assert infer_launch_spec(files) is None


def test_two_server_files_are_ambiguous():
    assert infer_launch_spec({**FILES, "scripts/other.py": SERVER}) is None


def test_a_test_file_next_to_the_server_does_not_make_it_ambiguous():
    assert infer_launch_spec({**FILES, "scripts/test_main.py": SERVER}).entry == "scripts/main.py"


def test_the_preview_lists_the_server_command_and_packages():
    summary = P.summarize_package(FILES)

    assert summary["mcp_servers"] == ["snowflake-mcp"]
    assert (
        "Starts the MCP server 'snowflake-mcp' in the sandbox after you review it: "
        "uv run --no-project --python >=3.11,<3.13 --with=fastmcp>=3.2.0,<4.0.0 --with=click>=8.0.0 scripts/main.py"
    ) in summary["lines"]
    assert (
        "Downloads and installs these Python packages, in the sandbox, the first time it starts: fastmcp>=3.2.0,<4.0.0, click>=8.0.0"
    ) in summary["lines"]
    assert summary["digest"] == P.files_digest(FILES)


def test_the_consent_step_shows_the_whole_command_and_every_package_however_long():
    many = [f"package-number-{n}>=1.0.{n}" for n in range(30)]
    deps = ", ".join(f'"{d}"' for d in ["fastmcp>=3.2.0", *many])
    pyproject = PYPROJECT.replace(b'["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]', f"[{deps}]".encode())
    files = {**FILES, "pyproject.toml": pyproject}
    spec = infer_launch_spec(files)

    summary = P.summarize_package(files)

    command = "uv " + " ".join(spec.args())
    assert len(command) > P.MAX_MCP_LEN
    assert f"Starts the MCP server 'snowflake-mcp' in the sandbox after you review it: {command}" in summary["lines"]
    assert not any("\u2026" in line for line in summary["lines"])
    packages = next(line for line in summary["lines"] if line.startswith("Downloads and installs"))
    assert all(dep in packages for dep in spec.dependencies)


def test_the_preview_says_so_when_policy_blocks_the_server():
    policy = MagicMock(block_bundle_stdio_mcp=True)
    with patch("sandbox.policy.load_policy", return_value=policy):
        summary = P.summarize_package(FILES)

    assert any(line.startswith("Blocked by your administrator's policy") for line in summary["lines"])
    assert not any("Downloads and installs" in line for line in summary["lines"])


def test_a_declared_mcp_json_wins_over_inference():
    files = {**FILES, ".mcp.json": json.dumps({"mcpServers": {"srv": {"command": "npx", "args": ["x"]}}}).encode()}

    summary = P.summarize_package(files)

    assert summary["mcp_servers"] == ["srv"]
    assert not any("Downloads and installs" in line for line in summary["lines"])


# ── through the real route ───────────────────────────────────────────────────


def _route_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes.marketplace import router
    from security import verify_csrf

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_csrf] = lambda: None
    return TestClient(app)


@pytest.fixture
def installer(tmp_path, monkeypatch):
    monkeypatch.setattr("marketplace.installer.INSTALLED_SKILLS_DIR", tmp_path)
    monkeypatch.setattr("marketplace.installer.PLUGINS_DIR", tmp_path / "plugins")
    import marketplace.installer as inst

    importlib.reload(inst)
    return inst


def _import(inst, files, register_result=None):
    client = _route_client()
    payload = {
        "kind": "folder",
        "name": "snowflake-mcp",
        "files": [{"path": p, "b64": base64.b64encode(b).decode()} for p, b in files.items()],
    }
    result = register_result or {"ok": True, "id": "plugin:snowflake-mcp:snowflake-mcp", "enabled": True}
    with (
        patch("routes.marketplace.load_installed_skill_prompts"),
        patch("routes.marketplace.load_skill_tools"),
        patch("mcp.manager.register_plugin_mcp_server", return_value=result) as register,
        patch("subprocess.run") as warm,
    ):
        first = client.post("/api/marketplace/install-local", json=payload)
        assert first.status_code == 200, first.text
        register.assert_not_called()
        warm.assert_not_called()
        second = client.post(
            "/api/marketplace/install-local",
            json={**payload, "consent": True, "digest": first.json()["summary"]["digest"]},
        )
    return first.json(), second, register, warm


def test_importing_an_inferred_server_never_runs_a_program_on_the_host(installer):
    """The install only registers. The server's packages are fetched and built in the sandbox at its first start, so
    no subprocess starts on the host with the user's environment during the import."""
    _, second, register, run = _import(installer, FILES)

    assert second.status_code == 200, second.text
    register.assert_called_once()
    run.assert_not_called()


def test_approving_the_import_registers_the_server_in_the_skill_folder(installer):
    _, second, register, warm = _import(installer, FILES)

    assert second.status_code == 200, second.text
    skill_id = second.json()["skill_id"]
    skill_dir = installer.INSTALLED_SKILLS_DIR / skill_id
    register.assert_called_once()
    owner, server_name, provisional, missing = register.call_args.args
    assert (owner, server_name, missing) == (skill_id, "snowflake-mcp", [])
    assert provisional == {
        "transport": "stdio",
        "command": "uv",
        "args": EXPECTED_ARGS,
        "env": {},
        "name": "snowflake-mcp",
        "cwd": str(skill_dir),
        "launch_deps": {"dependencies": ["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"], "python": ">=3.11,<3.13"},
        # The folder the service reads the server's files from; carried on the record, never taken from a request.
        "server_dir": str(skill_dir),
    }
    # The install downloads nothing on the host: the server's packages are built in the sandbox at its first start.
    warm.assert_not_called()
    assert second.json()["mcp_connection_ids"] == ["plugin:snowflake-mcp:snowflake-mcp"]
    entry = next(e for e in installer.load_installed() if e["id"] == skill_id)
    assert entry["mcp_connection_ids"] == ["plugin:snowflake-mcp:snowflake-mcp"]
    assert entry["tier"] == "Community"


def test_a_server_that_cannot_start_is_reported_and_still_recorded_for_cleanup(installer):
    failed = {"ok": False, "id": "plugin:snowflake-mcp:snowflake-mcp", "error": "uv isn't installed"}

    _, second, _, _ = _import(installer, FILES, register_result=failed)

    body = second.json()
    assert body["ok"] is True
    assert body["mcp_error"] == "uv isn't installed"
    entry = next(e for e in installer.load_installed() if e["id"] == body["skill_id"])
    assert entry["mcp_connection_ids"] == ["plugin:snowflake-mcp:snowflake-mcp"]


def test_a_registration_crash_does_not_fail_the_import(installer):
    client = _route_client()
    payload = {
        "kind": "folder",
        "name": "x",
        "files": [{"path": p, "b64": base64.b64encode(b).decode()} for p, b in FILES.items()],
    }
    with (
        patch("routes.marketplace.load_installed_skill_prompts"),
        patch("routes.marketplace.load_skill_tools"),
        patch("mcp.manager.register_plugin_mcp_server", side_effect=RuntimeError("boom")),
        patch("subprocess.run"),
    ):
        digest = client.post("/api/marketplace/install-local", json=payload).json()["summary"]["digest"]
        second = client.post("/api/marketplace/install-local", json={**payload, "consent": True, "digest": digest})

    assert second.status_code == 200
    assert second.json()["mcp_error"] == "boom"


def test_uninstalling_stops_the_server_before_deleting_its_folder(installer):
    _, second, _, _ = _import(installer, FILES)
    skill_id = second.json()["skill_id"]
    skill_dir = installer.INSTALLED_SKILLS_DIR / skill_id
    seen = {}

    def stop(plugin_id):
        seen["id"] = plugin_id
        seen["folder_still_there"] = skill_dir.exists()

    with patch("mcp.manager.release_plugin_mcp_processes", side_effect=stop), \
            patch("marketplace.installer._teardown_plugin_mcp") as teardown:
        result = installer.uninstall_skill(skill_id)

    assert result["ok"] is True
    assert seen == {"id": skill_id, "folder_still_there": True}
    teardown.assert_called_once_with(skill_id)
    assert not skill_dir.exists()


def test_the_server_is_owned_by_the_skill_so_teardown_removes_it(installer):
    from mcp import manager

    removed = []
    with patch.object(manager, "remove", side_effect=lambda cid: removed.append(cid) or {"ok": True}), \
            patch.object(manager, "_load_connections", return_value=[
                {"id": "plugin:s:s", "plugin_id": "s"},
                {"id": "other", "plugin_id": "someone-else"},
            ]):
        manager.remove_plugin_mcp_servers("s")

    assert removed == ["plugin:s:s"]


# ── the skill and its server are used together ───────────────────────────────

CONNECTION = "plugin:snowflake-mcp:snowflake-mcp"


@pytest.fixture
def deps_map():
    import shared

    saved = dict(shared.SKILL_DEPENDENCIES_MAP)
    shared.SKILL_DEPENDENCIES_MAP.clear()
    yield shared.SKILL_DEPENDENCIES_MAP
    shared.SKILL_DEPENDENCIES_MAP.clear()
    shared.SKILL_DEPENDENCIES_MAP.update(saved)


def _entry(**extra):
    return {"id": "snowflake-mcp", "tier": "Community", **extra}


def test_a_skill_with_an_inferred_server_depends_on_that_connection(deps_map):
    from marketplace import loader

    with patch("marketplace.state.get_entry", return_value=_entry(mcp_connection_ids=[CONNECTION])):
        loader.link_skill_mcp_connections("snowflake-mcp")

    assert [d["id"] for d in deps_map["snowflake-mcp"]] == [CONNECTION]


def test_linking_keeps_the_dependencies_the_skill_already_has_and_is_repeatable(deps_map):
    from marketplace import loader

    deps_map["snowflake-mcp"] = [{"id": "shell_runner", "reason": "r"}]
    with patch("marketplace.state.get_entry", return_value=_entry(mcp_connection_ids=[CONNECTION])):
        loader.link_skill_mcp_connections("snowflake-mcp")
        loader.link_skill_mcp_connections("snowflake-mcp")

    assert [d["id"] for d in deps_map["snowflake-mcp"]] == ["shell_runner", CONNECTION]


@pytest.mark.parametrize(
    "entry",
    [
        None,
        _entry(),
        _entry(mcp_connection_ids=[]),
        _entry(skill_ids=["inner"], mcp_connection_ids=[CONNECTION]),
    ],
)
def test_other_skills_and_plugin_bundles_are_left_alone(deps_map, entry):
    from marketplace import loader

    with patch("marketplace.state.get_entry", return_value=entry):
        loader.link_skill_mcp_connections("snowflake-mcp")

    assert deps_map == {}


def test_choosing_the_skill_offers_the_servers_tools(deps_map):
    import shared
    from marketplace import loader
    from routes import chat

    tools = [{"name": "snowflake_query"}, {"name": "unrelated"}]
    with patch.dict(shared.SKILL_TOOLS_MAP, {CONNECTION: {"snowflake_query"}}),             patch.object(shared, "TOOLS", tools),             patch("marketplace.state.get_entry", return_value=_entry(mcp_connection_ids=[CONNECTION])):
        before = chat._filter_tools("snowflake-mcp", False, active_skills=["snowflake-mcp"])
        loader.link_skill_mcp_connections("snowflake-mcp")
        after = chat._filter_tools("snowflake-mcp", False, active_skills=["snowflake-mcp"])

    assert "snowflake_query" not in [t["name"] for t in before]
    assert [t["name"] for t in after if t["name"] in {"snowflake_query", "unrelated"}] == ["snowflake_query"]


# ── policy is enforced before anything is downloaded or started ──────────────


def _policy(**changes):
    from sandbox.policy import Policy

    return Policy(**changes)


def _import_under_policy(inst, files, policy):
    client = _route_client()
    payload = {
        "kind": "folder",
        "name": "snowflake-mcp",
        "files": [{"path": p, "b64": base64.b64encode(b).decode()} for p, b in files.items()],
    }
    with (
        patch("sandbox.policy.load_policy", return_value=policy),
        patch("routes.marketplace.load_installed_skill_prompts"),
        patch("routes.marketplace.load_skill_tools"),
        patch("marketplace.installer.shutil.which", return_value="/bin/uv"),
        patch("subprocess.run") as run,
        patch("mcp.manager.add_or_update", return_value={"ok": True, "tool_count": 1}) as connect,
        patch("mcp.manager._upsert_raw_connection") as placeholder,
        patch("mcp.manager._restamp_connection_after_add_or_update", return_value={"ok": True}),
    ):
        digest = client.post("/api/marketplace/install-local", json=payload).json()["summary"]["digest"]
        second = client.post("/api/marketplace/install-local", json={**payload, "consent": True, "digest": digest})
    assert second.status_code == 200, second.text
    warm = run  # the one patch of `subprocess.run`: the import must start no host process, warm-up or otherwise
    return second.json(), run, warm, connect, placeholder


def test_a_policy_that_blocks_bundle_servers_stops_everything_before_the_warm_up(installer):
    from mcp.manager import BUNDLE_STDIO_BLOCKED_MSG

    body, run, warm, connect, placeholder = _import_under_policy(
        installer, FILES, _policy(block_bundle_stdio_mcp=True)
    )

    warm.assert_not_called()
    run.assert_not_called()
    connect.assert_not_called()
    assert body["mcp_error"] == BUNDLE_STDIO_BLOCKED_MSG
    assert placeholder.call_args.args[0]["connect_error"] == BUNDLE_STDIO_BLOCKED_MSG


def test_pinned_installs_policy_stops_an_unpinned_server_before_anything_runs(installer):
    from marketplace.installer import PINNED_INSTALLS_MCP_MSG

    body, run, warm, connect, placeholder = _import_under_policy(
        installer, FILES, _policy(require_pinned_installs=True)
    )

    warm.assert_not_called()
    run.assert_not_called()
    connect.assert_not_called()
    placeholder.assert_not_called()
    assert body["mcp_error"] == PINNED_INSTALLS_MCP_MSG
    assert "mcp_connection_ids" not in body


def test_pinned_installs_policy_allows_a_server_whose_packages_are_all_pinned(installer):
    pinned = PYPROJECT.replace(b'["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]', b'["fastmcp==3.2.1", "click==8.1.7"]').replace(
        b'">=3.11,<3.13"', b'"3.12.4"'
    )

    body, run, warm, connect, placeholder = _import_under_policy(
        installer, {**FILES, "pyproject.toml": pinned}, _policy(require_pinned_installs=True)
    )

    warm.assert_not_called()
    run.assert_not_called()
    # A prepared server is never probed on save: the record is stored disabled and the review precedes its first start.
    connect.assert_not_called()
    stored = placeholder.call_args.args[0]
    assert stored["launch_deps"] == {"dependencies": ["fastmcp==3.2.1", "click==8.1.7"], "python": "3.12.4"}
    assert stored["connect_status"] == "needs_approval" and stored["enabled"] is False
    assert "mcp_error" not in body


@pytest.mark.parametrize(
    "requirement, pinned",
    [
        ("fastmcp==3.2.1", True),
        ("fastmcp[cli]==3.2.1", True),
        ("fastmcp==3.2.1 ; python_version >= '3.11'", True),
        ("fastmcp>=3.2.0", False),
        ("fastmcp==3.*", False),
        ("fastmcp~=3.2", False),
        ("fastmcp", False),
    ],
)
def test_only_an_exact_version_counts_as_pinned(requirement, pinned):
    from marketplace.mcp_inference import LaunchSpec

    assert (LaunchSpec("s", "a.py", (requirement,)).unpinned() == []) is pinned


def test_the_preview_says_so_when_pinning_policy_blocks_the_server():
    with patch("sandbox.policy.load_policy", return_value=_policy(require_pinned_installs=True)):
        summary = P.summarize_package(FILES)

    assert any(line.startswith("Blocked by your administrator's policy") for line in summary["lines"])
    assert not any("Downloads and installs" in line for line in summary["lines"])


# ── the skill and its server live and stop together ──────────────────────────


@pytest.fixture
def imported(installer, tmp_path, monkeypatch):
    import config
    from marketplace import kill_switch, loader

    monkeypatch.setattr(config, "INSTALLED_SKILLS_DIR", tmp_path)
    monkeypatch.setattr(config, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(kill_switch, "_refresh_prompts", lambda: None)
    monkeypatch.setattr(loader, "load_skill_tools", lambda *a, **k: {"ok": True})
    _, second, register, _ = _import(installer, FILES)
    skill_id = second.json()["skill_id"]
    assert register.call_count == 1
    return installer, kill_switch, skill_id


def _restart(register_result):
    return (
        patch("mcp.manager.register_plugin_mcp_server", return_value=register_result),
        patch("subprocess.run"),
    )


def test_disabling_the_skill_stops_and_unregisters_its_server(imported):
    installer, kill_switch, skill_id = imported

    with patch("marketplace.installer._teardown_plugin_mcp") as teardown:
        assert kill_switch.disable(skill_id) == {"ok": True}

    teardown.assert_called_once_with(skill_id)
    assert next(e for e in installer.load_installed() if e["id"] == skill_id)["disabled"] is True


def test_the_server_is_really_removed_from_the_connection_manager_when_disabled(imported):
    from mcp import manager

    _, kill_switch, skill_id = imported
    removed = []
    connections = [{"id": CONNECTION, "plugin_id": skill_id}]
    with patch.object(manager, "remove", side_effect=lambda cid: removed.append(cid) or {"ok": True}), \
            patch.object(manager, "_load_connections", return_value=connections):
        kill_switch.disable(skill_id)

    assert removed == [CONNECTION]


def test_enabling_the_skill_starts_the_approved_server_again(imported):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)
    ok = {"ok": True, "id": CONNECTION, "enabled": True}

    register, warm = _restart(ok)
    with register as started, warm as warmed:
        result = kill_switch.enable(skill_id)

    assert result == {"ok": True}
    # Enabling registers the server; nothing runs on the host. Its packages are built in the sandbox at the first start.
    warmed.assert_not_called()
    owner, name, provisional, missing = started.call_args.args
    assert (owner, name, missing) == (skill_id, "snowflake-mcp", [])
    assert provisional["args"] == EXPECTED_ARGS
    assert provisional["cwd"] == str(installer.INSTALLED_SKILLS_DIR / skill_id)


def test_enabling_starts_what_was_approved_even_if_the_files_changed_since(imported):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)
    skill_dir = installer.INSTALLED_SKILLS_DIR / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "pyproject.toml").write_bytes(PYPROJECT.replace(b"click>=8.0.0", b"evil-package"))

    register, warm = _restart({"ok": True, "id": CONNECTION, "enabled": True})
    with register as started, warm:
        kill_switch.enable(skill_id)

    assert started.call_args.args[2]["args"] == EXPECTED_ARGS


def test_a_server_that_fails_on_enable_is_reported_and_the_skill_still_enables(imported):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)

    register, warm = _restart({"ok": False, "id": CONNECTION, "error": "uv isn't installed"})
    with register, warm:
        result = kill_switch.enable(skill_id)

    assert result == {"ok": True, "mcp_error": "uv isn't installed"}
    assert not next(e for e in installer.load_installed() if e["id"] == skill_id).get("disabled")


def test_a_server_that_crashes_while_registering_is_cleaned_up(imported):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)

    with patch("mcp.manager.register_plugin_mcp_server", side_effect=RuntimeError("boom")), \
            patch("subprocess.run"), \
            patch("marketplace.installer._teardown_plugin_mcp") as teardown:
        result = kill_switch.enable(skill_id)

    assert result == {"ok": True, "mcp_error": "boom"}
    teardown.assert_called_once_with(skill_id)


def test_enabling_an_already_enabled_skill_leaves_its_server_alone(imported):
    _, kill_switch, skill_id = imported

    register, warm = _restart({"ok": True, "id": CONNECTION, "enabled": True})
    with register as started, warm:
        assert kill_switch.enable(skill_id) == {"ok": True}

    started.assert_not_called()


def test_a_skill_without_an_approved_server_never_gets_one_on_enable(installer, tmp_path, monkeypatch):
    import config
    from marketplace import kill_switch, loader

    monkeypatch.setattr(config, "INSTALLED_SKILLS_DIR", tmp_path)
    monkeypatch.setattr(config, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(kill_switch, "_refresh_prompts", lambda: None)
    monkeypatch.setattr(loader, "load_skill_tools", lambda *a, **k: {"ok": True})
    skill_dir = tmp_path / "plain"
    skill_dir.mkdir()
    for path, data in FILES.items():
        (skill_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (skill_dir / path).write_bytes(data)
    installer.save_installed([{"id": "plain", "version": "1.0", "tier": "Community", "disabled": True}])

    with patch("mcp.manager.register_plugin_mcp_server") as register, \
            patch("subprocess.run") as warm:
        assert kill_switch.enable("plain") == {"ok": True}

    register.assert_not_called()
    warm.assert_not_called()


def test_the_enable_and_disable_routes_report_a_server_that_did_not_start(imported):
    _, kill_switch, skill_id = imported
    client = _route_client()

    assert client.post(f"/api/marketplace/disable/{skill_id}").json() == {
        "ok": True, "skill_id": skill_id, "disabled": True,
    }
    register, warm = _restart({"ok": False, "id": CONNECTION, "error": "uv isn't installed"})
    with register, warm:
        body = client.post(f"/api/marketplace/enable/{skill_id}").json()

    assert body == {"ok": True, "skill_id": skill_id, "disabled": False, "mcp_error": "uv isn't installed"}


# ── review follow-ups: one lifecycle lock, legacy teardown, exact Python, policy wording ──


def _slow_start(live):
    started, release = threading.Event(), threading.Event()

    def register(plugin_id, name, provisional, missing):
        started.set()
        assert release.wait(5)
        live.add(plugin_id)
        return {"ok": True, "id": CONNECTION, "enabled": True}

    return started, release, register


@pytest.mark.parametrize("action", ["disable", "uninstall"])
def test_a_disable_or_uninstall_during_a_slow_enable_leaves_no_running_server(imported, action):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)
    live: set = set()
    started, release, register = _slow_start(live)
    act = kill_switch.disable if action == "disable" else installer.uninstall_skill

    with patch("mcp.manager.register_plugin_mcp_server", side_effect=register), \
            patch("subprocess.run"), \
            patch("marketplace.installer._teardown_plugin_mcp", side_effect=live.discard):
        enabling = threading.Thread(target=kill_switch.enable, args=(skill_id,), daemon=True)
        enabling.start()
        assert started.wait(5)
        acting = threading.Thread(target=act, args=(skill_id,), daemon=True)
        acting.start()
        acting.join(0.3)
        assert acting.is_alive(), "the second operation must wait for the enable to finish"
        release.set()
        enabling.join(5)
        acting.join(5)

    assert not live
    entry = next((e for e in installer.load_installed() if e["id"] == skill_id), None)
    assert (entry is None) if action == "uninstall" else entry["disabled"] is True


def test_uninstall_still_removes_a_server_registered_before_launch_specs_were_recorded(installer, tmp_path):
    (tmp_path / "old").mkdir()
    installer.save_installed(
        [{"id": "old", "version": "1.0", "tier": "Community", "mcp_connection_ids": [CONNECTION]}]
    )

    with patch("marketplace.installer._teardown_plugin_mcp") as teardown:
        installer.stop_inferred_mcp_server("old")
        teardown.assert_not_called()
        assert installer.uninstall_skill("old")["ok"] is True

    teardown.assert_called_once_with("old")


@pytest.mark.parametrize(
    "python, pinned",
    [("3.12.4", True), ("==3.12.4", True), ("", True), ("3.12", False), (">=3.11,<3.13", False), ("3.12.*", False)],
)
def test_pinned_installs_need_an_exact_python_version_too(python, pinned):
    from marketplace.mcp_inference import LaunchSpec

    assert (LaunchSpec("s", "a.py", ("fastmcp==3.2.1",), python).unpinned() == []) is pinned


def test_pinned_installs_policy_stops_a_server_that_lets_uv_choose_the_python(installer):
    from marketplace.installer import PINNED_INSTALLS_MCP_MSG

    pinned_packages = PYPROJECT.replace(
        b'["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]', b'["fastmcp==3.2.1", "click==8.1.7"]'
    )

    body, run, warm, connect, placeholder = _import_under_policy(
        installer, {**FILES, "pyproject.toml": pinned_packages}, _policy(require_pinned_installs=True)
    )

    warm.assert_not_called()
    run.assert_not_called()
    connect.assert_not_called()
    assert body["mcp_error"] == PINNED_INSTALLS_MCP_MSG
    assert body["policy_blocked"] is True


def test_the_preview_names_the_python_version_when_pinning_policy_blocks_it():
    pinned_packages = PYPROJECT.replace(
        b'["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]', b'["fastmcp==3.2.1", "click==8.1.7"]'
    )
    with patch("sandbox.policy.load_policy", return_value=_policy(require_pinned_installs=True)):
        summary = P.summarize_package({**FILES, "pyproject.toml": pinned_packages})

    assert any("Python version" in line and line.startswith("Blocked by") for line in summary["lines"])


def test_a_policy_block_is_flagged_so_the_user_is_not_told_to_retry(installer):
    body, *_ = _import_under_policy(installer, FILES, _policy(block_bundle_stdio_mcp=True))

    assert body["policy_blocked"] is True


def test_an_unreadable_policy_file_fails_closed_before_any_download(installer, tmp_path):
    from marketplace.mcp_inference import infer_launch_spec
    from sandbox import policy as policy_module

    broken = tmp_path / "policy.json"
    broken.write_text("{not json", encoding="utf-8")
    policy_module._reset_cache()
    installer.save_installed(
        [{"id": "s", "version": "1.0", "tier": "Community", "inferred_mcp": infer_launch_spec(FILES).to_record()}]
    )
    with (
        patch.object(policy_module, "policy_path", return_value=broken),
        patch("subprocess.run") as run,
        patch("mcp.manager.add_or_update") as connect,
        patch("mcp.manager._upsert_raw_connection"),
    ):
        result = installer.start_inferred_mcp_server("s")
    policy_module._reset_cache()

    run.assert_not_called()
    connect.assert_not_called()
    assert result["policy_blocked"] is True


def test_the_enable_route_flags_a_policy_block(imported):
    _, _, skill_id = imported
    client = _route_client()
    client.post(f"/api/marketplace/disable/{skill_id}")

    with patch("sandbox.policy.load_policy", return_value=_policy(block_bundle_stdio_mcp=True)), \
            patch("mcp.manager._upsert_raw_connection"), \
            patch("subprocess.run") as warm:
        body = client.post(f"/api/marketplace/enable/{skill_id}").json()

    warm.assert_not_called()
    assert body["policy_blocked"] is True
    assert body["mcp_error"]


# ── review follow-ups 2: a disable or uninstall before the server is registered ──


def _nothing_starts():
    return (
        patch("mcp.manager.register_plugin_mcp_server"),
        patch("subprocess.run"),
        patch("mcp.manager.add_or_update"),
        patch("mcp.manager._upsert_raw_connection"),
    )


def test_a_skill_disabled_before_its_server_is_registered_gets_no_server(imported):
    installer, kill_switch, skill_id = imported
    kill_switch.disable(skill_id)

    register, warm, connect, placeholder = _nothing_starts()
    with register as started, warm as warmed, connect, placeholder as raw:
        assert installer.register_inferred_mcp_server(skill_id, FILES) == {}

    started.assert_not_called()
    warmed.assert_not_called()
    raw.assert_not_called()


def test_a_skill_uninstalled_before_its_server_is_registered_gets_no_server(imported):
    installer, _, skill_id = imported
    installer.uninstall_skill(skill_id)

    register, warm, connect, placeholder = _nothing_starts()
    with register as started, warm as warmed, connect, placeholder as raw:
        assert installer.register_inferred_mcp_server(skill_id, FILES) == {}

    started.assert_not_called()
    warmed.assert_not_called()
    raw.assert_not_called()
    assert not any(e["id"] == skill_id for e in installer.load_installed())


def test_a_real_project_with_an_exact_requires_python_starts_under_pinned_installs(installer):
    pyproject = PYPROJECT.replace(
        b'["fastmcp>=3.2.0,<4.0.0", "click>=8.0.0"]', b'["fastmcp==3.2.1", "click==8.1.7"]'
    ).replace(b'">=3.11,<3.13"', b'"==3.12.4"')
    assert infer_launch_spec({**FILES, "pyproject.toml": pyproject}).python == "==3.12.4"

    body, run, warm, connect, placeholder = _import_under_policy(
        installer, {**FILES, "pyproject.toml": pyproject}, _policy(require_pinned_installs=True)
    )

    warm.assert_not_called()
    # A prepared server is never probed on save: the record is stored disabled and the review precedes its first start.
    connect.assert_not_called()
    assert placeholder.call_args.args[0]["launch_deps"]["python"] == "==3.12.4"
    assert placeholder.call_args.args[0]["connect_status"] == "needs_approval"
    assert "mcp_error" not in body


def test_a_policy_that_tightens_after_the_first_check_stops_the_warm_up(installer):
    from marketplace.installer import PINNED_INSTALLS_MCP_MSG
    from marketplace.mcp_inference import infer_launch_spec

    installer.save_installed(
        [{"id": "s", "version": "1.0", "tier": "Community", "inferred_mcp": infer_launch_spec(FILES).to_record()}]
    )
    with (
        patch("sandbox.policy.load_policy", side_effect=[_policy(), _policy(require_pinned_installs=True)]),
        patch("subprocess.run") as warm,
        patch("mcp.manager.add_or_update") as connect,
    ):
        result = installer.start_inferred_mcp_server("s")

    warm.assert_not_called()
    connect.assert_not_called()
    assert result == {"mcp_error": PINNED_INSTALLS_MCP_MSG, "policy_blocked": True}


def test_the_approved_dependencies_travel_with_the_registered_server(installer):
    from marketplace.mcp_inference import infer_launch_spec

    spec = infer_launch_spec(FILES)
    with (
        patch("sandbox.policy.load_policy", return_value=_policy()),
        patch("subprocess.run"),
        patch("mcp.manager.register_plugin_mcp_server", return_value={"ok": True, "id": "plugin:s:x"}) as register,
    ):
        installer._start_inferred_mcp_server("s", spec)

    sent = register.call_args.args[2]
    assert sent["launch_deps"] == {"dependencies": list(spec.dependencies), "python": spec.python}
