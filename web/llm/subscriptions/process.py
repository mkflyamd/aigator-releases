"""Child-process helpers for vendor command-line tools."""

from __future__ import annotations

from collections.abc import Mapping

# Only what a vendor tool needs to start, find its own login and reach the network.
# Anything not listed is dropped, so a new secret in the parent can never leak by default.
_ALLOWED = frozenset(
    name.lower()
    for name in (
        "PATH", "PATHEXT", "SystemRoot", "SystemDrive", "ComSpec", "windir",
        "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
        "ProgramData", "ProgramFiles", "ProgramFiles(x86)", "TEMP", "TMP",
        "USERNAME", "COMPUTERNAME", "OS", "LANG", "LC_ALL", "TERM",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
    )
)


def child_environment(
    parent: Mapping[str, str], overrides: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Environment for a vendor tool: an allowlist of the parent's, names matched case-insensitively.

    The tool's own config location is never inherited: the user's own config can carry a gateway key
    that wins over a subscription login. Callers pass the directory AI Gator owns in `overrides`.
    """
    env = {name: value for name, value in parent.items() if name.lower() in _ALLOWED}
    for name, value in (overrides or {}).items():
        for existing in [n for n in env if n.lower() == name.lower()]:
            del env[existing]
        env[name] = value
    return env
