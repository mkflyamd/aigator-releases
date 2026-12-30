"""Child-process side of test_receiver_race. Top-level module so a spawned interpreter can import it by name."""

import json
import time
from pathlib import Path

from skills._sharing.onedrive import OneDriveBackendMixin

_INSTALL_WIDENED_BY = 0.5
_BARRIER_WAIT = 120


class SnapshotProvider(OneDriveBackendMixin):
    """Read-only provider over a copy of the fake provider's folders and files, so it can cross a process boundary."""

    def __init__(self, folders, files, created_by, modified_by):
        self.folders = folders
        self.files = files
        self.created_by = created_by
        self.modified_by = modified_by

    def item_meta(self, folder, name=None):
        key = (folder["folder_id"], name)
        if key not in self.created_by:
            return None
        return {"created_by": {"id": self.created_by[key], "name": "", "tenant": "t1"}, "modified_by": self.modified_by[key]}

    def child_folder(self, parent, name, create=True):
        found = self.folders.get((parent["folder_id"], name))
        return dict(found) if found else None

    def read_file(self, folder, name, max_bytes=None):
        return self.files.get((folder["folder_id"], name))

    def read_json(self, folder, name, max_bytes=None):
        found = self.read_file(folder, name, max_bytes)
        return (json.loads(found[0]), found[1]) if found else None


def install_in_a_process(setup, snapshot, ref, version, digest, barrier, results):
    from marketplace import installer
    from sandbox import policy
    from skills._sharing import receiver
    from skills._sharing.errors import ShareError

    installer.INSTALLED_SKILLS_DIR = Path(setup["skills_dir"])
    installer.PLUGINS_DIR = Path(setup["plugins_dir"])
    policy.policy_path = lambda: Path(setup["policy_path"])
    policy._is_posix = lambda: False
    policy._reset_cache()

    real_install = installer.install_skill_md

    def slow_install(*args, **kwargs):
        time.sleep(_INSTALL_WIDENED_BY)  # keeps the check-then-install window open so a missing lock shows up
        return real_install(*args, **kwargs)

    installer.install_skill_md = slow_install
    provider = SnapshotProvider(*snapshot)
    barrier.wait(_BARRIER_WAIT)
    try:
        result = receiver.install(provider, ref, version=version, digest=digest)
        results.put("installed" if result.get("ok") else str(result.get("error")))
    except ShareError as e:
        results.put(e.code)
