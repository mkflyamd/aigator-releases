"""Two AI Gator processes installing the same shared skill take turns: the second is an update in place, so one entry remains."""

import multiprocessing
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # spawned children inherit sys.path and import race_worker by name

import race_worker  # noqa: E402
from marketplace import installer  # noqa: E402
from marketplace import state as skill_state  # noqa: E402
from skills._sharing import messages, publisher  # noqa: E402

_RESULT_WAIT = 120


def test_two_processes_installing_the_same_skill_take_turns_and_leave_one_entry(provider, make_mine, skills_dir, tmp_path):
    skill_id = make_mine("Weekly Report")
    out = publisher.publish(provider, skill_id, author="Mayuresh Kulkarni")
    installer.save_installed([])
    shutil.rmtree(skills_dir / "mine")

    setup = {
        "skills_dir": str(skills_dir),
        "plugins_dir": str(tmp_path / "plugins"),
        "policy_path": str(tmp_path / "sandbox-policy.json"),
    }
    snapshot = (dict(provider.folders), dict(provider.files), dict(provider.created_by), dict(provider.modified_by))
    ref = messages.parse_share_link(out["link"])

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    results = ctx.Queue()
    workers = [
        ctx.Process(
            target=race_worker.install_in_a_process,
            args=(setup, snapshot, ref, 1, out["digest"], barrier, results),
        )
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    outcomes = sorted(results.get(timeout=_RESULT_WAIT) for _ in workers)
    for worker in workers:
        worker.join(_RESULT_WAIT)
        assert worker.exitcode == 0

    assert outcomes == ["installed", "installed"]
    assert [e["id"] for e in installer.load_installed() if e.get("id") == skill_id] == [skill_id]
    assert skill_state.get_entry(skill_id)["shared_version"] == 1
