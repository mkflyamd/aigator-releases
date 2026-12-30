import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent.parent / "web"))

import pytest


def test_basic_command_returns_stdout():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="echo hello")
    assert result.get("error") is None
    assert "hello" in result["stdout"]
    assert result["shell_used"] is not None
    assert isinstance(result["runtime_ms"], int)


def test_nonzero_exit_code_sets_exit_code():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="exit 1")
    # Either exit_code is non-zero OR error is set — both are valid
    assert result["exit_code"] != 0 or result.get("error") is not None


def test_delete_command_blocked_rm():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="rm -rf /tmp/test")
    assert "error" in result
    assert "blocked" in result["error"].lower()


def test_delete_command_blocked_del():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="del somefile.txt")
    assert "error" in result
    assert "blocked" in result["error"].lower()


def test_reports_output_file_created_in_cwd(tmp_path):
    from skills.shell_runner.tools import _tool_run_shell
    # Write a .pptx into the command's cwd; it must be surfaced in output_files.
    result = _tool_run_shell(
        command='python -c "open(\'deck.pptx\',\'wb\').write(b\'PK\')"',
        cwd=str(tmp_path),
    )
    assert result["exit_code"] == 0
    paths = [f["path"] for f in result.get("output_files", [])]
    assert any(pth.endswith("deck.pptx") for pth in paths)


def test_no_output_files_key_when_nothing_created(tmp_path):
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="echo hello", cwd=str(tmp_path))
    assert result.get("error") is None
    assert "output_files" not in result


def test_default_cwd_is_app_work_dir():
    # Omitting cwd must run in the app-owned scratch dir (~/.gator/work), not the
    # user's home/repo — so build artifacts don't splatter.
    import os
    from skills.shell_runner.tools import _tool_run_shell
    from config import WORK_DIR
    result = _tool_run_shell(command='python -c "import os;print(os.getcwd())"')
    out = (result["stdout"] or "").strip()
    assert os.path.normcase(os.path.realpath(out)) == os.path.normcase(os.path.realpath(str(WORK_DIR)))
    assert WORK_DIR.is_dir()  # created on demand


def test_explicit_cwd_is_honored(tmp_path):
    # An explicit cwd (operating on a real project) must never be overridden.
    import os
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(
        command='python -c "import os;print(os.getcwd())"', cwd=str(tmp_path))
    out = (result["stdout"] or "").strip()
    assert os.path.normcase(out) == os.path.normcase(str(tmp_path))


def test_timeout_returns_error():
    from skills.shell_runner.tools import _tool_run_shell

    result = _tool_run_shell(
        command=f'"{sys.executable}" -c "import time; time.sleep(30)"',
        timeout=2,
    )
    assert result.get("error") is not None
    assert "timed out" in result["error"].lower()


def test_frozen_runtime_routes_python_through_backend(monkeypatch):
    import skills.shell_runner.tools as shell_mod

    monkeypatch.setattr(shell_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(shell_mod.sys, "executable", "/opt/AI Gator/aigator-backend")

    routed = shell_mod._route_frozen_python(
        'python -c "from bs4 import BeautifulSoup; print(BeautifulSoup)"', "bash"
    )

    assert routed.startswith("'/opt/AI Gator/aigator-backend' --run-python ")
    assert "from bs4 import BeautifulSoup" in routed


@pytest.mark.parametrize("executable", ["python", "python3", "py", "python.exe"])
def test_frozen_runtime_routes_supported_python_names(monkeypatch, executable):
    import skills.shell_runner.tools as shell_mod

    monkeypatch.setattr(shell_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(shell_mod.sys, "executable", "/opt/aigator-backend")

    assert shell_mod._route_frozen_python(f"{executable} script.py", "bash") == (
        "'/opt/aigator-backend' --run-python  script.py"
    )


def test_python_routing_preserves_stdin_heredoc(monkeypatch):
    import skills.shell_runner.tools as shell_mod

    monkeypatch.setattr(shell_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(shell_mod.sys, "executable", "/opt/aigator-backend")

    routed = shell_mod._route_frozen_python("python - <<'PY'\nprint('ready')\nPY", "bash")

    assert routed == "'/opt/aigator-backend' --run-python  - <<'PY'\nprint('ready')\nPY"


def test_python_routing_does_not_change_non_python_commands(monkeypatch):
    import skills.shell_runner.tools as shell_mod

    monkeypatch.setattr(shell_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(shell_mod.sys, "executable", "/opt/aigator-backend")

    assert shell_mod._route_frozen_python("echo python script.py", "bash") == "echo python script.py"
    assert shell_mod._route_frozen_python("python-tool script.py", "bash") == "python-tool script.py"


def test_python_routing_is_disabled_outside_packaged_app(monkeypatch):
    import skills.shell_runner.tools as shell_mod

    monkeypatch.delattr(shell_mod.sys, "frozen", raising=False)
    assert shell_mod._route_frozen_python("python script.py", "bash") == "python script.py"


def test_auto_detection_finds_shell():
    from skills.shell_runner.tools import _DETECTED_ARGV, _DETECTED_SHELL

    assert _DETECTED_SHELL is not None
    assert _DETECTED_SHELL in ("bash", "sh", "powershell", "cmd")
    if sys.platform != "win32":
        assert _DETECTED_SHELL in ("bash", "sh")
        assert _DETECTED_ARGV[0] != "cmd.exe"


def test_substring_false_positives_not_blocked():
    """Issue #57: keywords must not match inside longer words or string-literal
    argument values. Words like 'perms', 'form', 'term', 'warm', 'delegated',
    'format' (as an argument) and heredoc bodies merely mentioning rm/del must
    NOT be blocked."""
    from skills.shell_runner.tools import _has_delete_command
    for cmd in [
        'gh issue create --body "delegated perms term format warm"',
        'echo "rm is dangerous"',
        'git commit -m "reformat the code"',
        'grep perms file.txt',
        'echo "this terminal is warm"',
        'gh pr comment -b "needs reformatting"',
        "cat <<EOF\nrm -rf this is just text\nEOF",
    ]:
        assert not _has_delete_command(cmd), f"Should NOT be blocked: {cmd!r}"


def test_real_deletes_still_blocked():
    """Issue #57: genuine delete invocations must still be caught."""
    from skills.shell_runner.tools import _has_delete_command
    for cmd in [
        "rm -rf /tmp/x",
        "del foo.txt",
        "sudo rm file",
        "/usr/bin/rm x",
        "rmdir d",
        "echo hi && rm bar",
    ]:
        assert _has_delete_command(cmd), f"Should be blocked: {cmd!r}"


def test_blocked_error_names_matched_token_and_position():
    """Issue #57 item 3: the blocked error must name which token matched and
    where, not just a generic message."""
    from skills.shell_runner.tools import _tool_run_shell, _find_delete_command
    result = _tool_run_shell(command="echo hi && rm bar")
    assert "error" in result
    assert "blocked" in result["error"].lower()
    assert "rm" in result["error"]
    token, pos = _find_delete_command("echo hi && rm bar")
    assert token == "rm"
    assert str(pos) in result["error"]


def test_tool_contract():
    import skills.shell_runner.tools as mod
    from skills._skill_utils import validate_tool_contract
    assert validate_tool_contract(mod, "shell_runner") is True


def test_failed_command_that_printed_a_local_address_reports_facts_only():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(
        command="echo Viewer at http://127.0.0.1:4173/p/demo/ && exit 3")
    assert result["exit_code"] == 3
    note = result["exit_note"]
    assert "http://127.0.0.1:4173/p/demo/" in note
    assert "exited with code 3 (0x00000003)" in note


def test_exit_note_never_gives_a_verdict_about_a_server():
    from skills.shell_runner.tools import _exit_note
    for code in (1, 3, -1073740791, 0xC0000409):
        note = _exit_note("motlab edit", code, "Viewer at http://127.0.0.1:4173/", "").lower()
        for word in ("probably", "crashed", "not running", "succeeded", "is ready"):
            assert word not in note, (code, word, note)


def test_exit_note_gives_hex_for_negative_windows_codes():
    from skills.shell_runner.tools import _exit_note
    note = _exit_note("motlab edit", -1073740791, "http://localhost:4173/", "")
    assert "0xC0000409" in note


def test_exit_note_flags_windows_status_range_without_calling_it_a_crash():
    from skills.shell_runner.tools import _exit_note
    note = _exit_note("motlab edit", 0xC0000409, "http://localhost:4173/", "")
    assert "Windows status code" in note
    assert "crash" not in note.lower()


def test_exit_note_for_small_code_has_no_status_code_flag():
    from skills.shell_runner.tools import _exit_note
    assert "Windows status code" not in _exit_note("x", 3, "http://localhost:1/", "")


def test_successful_command_with_a_local_address_has_no_exit_note():
    from skills.shell_runner.tools import _tool_run_shell
    result = _tool_run_shell(command="echo Viewer at http://127.0.0.1:4173/")
    assert result["exit_code"] == 0
    assert "exit_note" not in result


def test_run_shell_description_sends_multi_line_files_to_write_file():
    import skills.shell_runner.tools as mod
    desc = next(t for t in mod.TOOL_DEFS if t["name"] == "run_shell")["description"]
    assert "write_file" in desc and "multi-line" in desc


def test_lookup_commands_exiting_one_are_described_as_not_found_not_as_a_failure():
    from skills.shell_runner.tools import _exit_note
    assert "not found" in _exit_note("where.exe whisper", 1, "", "").lower()
    assert "not found" in _exit_note("which ffmpeg", 1, "", "").lower()
    assert _exit_note("python build.py", 1, "", "") is None


@pytest.mark.parametrize("command", ["which node && npm test", "where git; npm test", "which node || npm test", "which node | head", "which node & npm test", "where git & npm test"])
def test_a_lookup_chained_with_another_command_is_not_called_a_non_failure(command):
    from skills.shell_runner.tools import _exit_note
    assert _exit_note(command, 1, "", "FAIL test_x") is None


def test_a_standalone_lookup_miss_is_a_not_found_outcome_not_a_failure(monkeypatch):
    import skills.shell_runner.tools as mod
    from skills.shell_runner.tools import _run_unsandboxed

    # run_on_host executes through _run_captured (process-tree kill + output cap),
    # not subprocess.run; stub at that seam so the real command never runs.
    monkeypatch.setattr(mod, "_run_captured", lambda *a, **k: (1, "", "INFO: Could not find files for the given pattern(s)."))
    result = _run_unsandboxed("where.exe whisper", "", "", 10, False)
    assert result["not_found"] is True
    assert "error" not in result
    assert result["exit_code"] == 1
    assert "not found" in result["exit_note"]


def test_a_chained_lookup_that_exits_one_is_still_an_error(monkeypatch):
    import skills.shell_runner.tools as mod
    from skills.shell_runner.tools import _run_unsandboxed

    monkeypatch.setattr(mod, "_run_captured", lambda *a, **k: (1, "", "FAIL test_x"))
    result = _run_unsandboxed("which node & npm test", "", "", 10, False)
    assert "not_found" not in result and "exit_note" not in result
    assert result["error"].startswith("Command exited with code 1")


def test_a_stopped_unsandboxed_run_reads_as_stopped_not_as_its_kill_code(monkeypatch):
    import skills.shell_runner.tools as mod
    from skills.shell_runner.tools import _run_unsandboxed

    # Stop tree-kills the process, so the exit code is the kill signal; the run was cancelled.
    monkeypatch.setattr(mod, "_run_captured", lambda *a, **k: (-9, "partial output", ""))
    result = _run_unsandboxed("python serve.py", "", "", 10, False, is_cancelled=lambda: True)
    assert result["error"] == "You stopped this command before it finished."
    assert "exited with code" not in result["error"]


def test_a_run_that_was_not_stopped_keeps_its_exit_code_error(monkeypatch):
    import skills.shell_runner.tools as mod
    from skills.shell_runner.tools import _run_unsandboxed

    monkeypatch.setattr(mod, "_run_captured", lambda *a, **k: (-9, "", "boom"))
    result = _run_unsandboxed("python crash.py", "", "", 10, False, is_cancelled=lambda: False)
    assert result["error"].startswith("Command exited with code -9")


@pytest.mark.parametrize("printed, expected", [
    ("Viewer at http://127.0.0.1:4173/.", "http://127.0.0.1:4173/"),
    ("see (http://localhost:4173/p/demo),", "http://localhost:4173/p/demo"),
    ("Open http://localhost:4173.", "http://localhost:4173"),
    ("go to http://[::1]:4173/x?a=1; then", "http://[::1]:4173/x?a=1"),
    ("<http://localhost:4173/a>", "http://localhost:4173/a"),
])
def test_the_printed_address_excludes_terminal_punctuation(printed, expected):
    from skills.shell_runner.tools import _exit_note
    assert f"printed {expected} and exited" in _exit_note("motlab edit", 3, printed, "")
