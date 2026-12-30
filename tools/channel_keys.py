"""Print the per-user shell/consent channel keys, creating them on first use.

The dev launchers use this so a dev shell has the same channel the shipped tray track has: the shell key proves a
request comes from the shell, and the consent key lets the shell sign a host-approval the backend will verify. Same
names the tray uses, so dev and the installed app share one channel identity per user.

Output is one line, "<shell key>;<consent key>". Prints an empty line when the encrypted store is unavailable — the
launcher then starts without a channel, exactly as before.
"""
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "web"))
import secure_store  # noqa: E402

NAMES = ("tray/shell-key", "tray/consent-key")


def main() -> int:
    values = []
    for name in NAMES:
        try:
            value = secure_store.get(name)
            if not value:
                value = secrets.token_hex(32)
                secure_store.set(name, value)
        except Exception:
            return 0
        values.append(value)
    print(";".join(values))
    return 0


if __name__ == "__main__":
    sys.exit(main())
