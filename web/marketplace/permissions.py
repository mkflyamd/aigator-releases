"""Declared permissions of a marketplace skill and the summary the install card shows."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from marketplace.mcp_inference import infer_launch_spec

MAX_ENTRIES = 20
MAX_ENTRY_LEN = 200
MAX_HOOK_LEN = 300
MAX_MCP_LEN = 200
_UNSAFE_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]")
_FRONTMATTER = re.compile(r"^---\r?\n(.*?)\r?\n---", re.DOTALL)
_PLUGIN_JSON = ".claude-plugin/plugin.json"


def _clean_list(value) -> tuple[str, ...] | None:
    """() for a missing value, a deduped tuple for a valid list, None when malformed."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_ENTRIES:
        return None
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_ENTRY_LEN:
            return None
        if item not in out:
            out.append(item)
    return tuple(out)


@dataclass(frozen=True)
class Permissions:
    filesystem: tuple[str, ...] = ()
    network: tuple[str, ...] = ()
    invalid: bool = False

    @property
    def wants_network(self) -> bool:
        return bool(self.network) and not self.invalid

    def to_dict(self) -> dict:
        return {"filesystem": list(self.filesystem), "network": list(self.network), "invalid": self.invalid}

    @classmethod
    def from_dict(cls, data) -> "Permissions":
        if not isinstance(data, dict):
            return cls()
        fs, net = _clean_list(data.get("filesystem")), _clean_list(data.get("network"))
        if fs is None or net is None or data.get("invalid"):
            return cls(invalid=True)
        return cls(filesystem=fs, network=net)


def parse_permissions(raw) -> Permissions:
    if raw is None:
        return Permissions()
    if not isinstance(raw, dict):
        return Permissions(invalid=True)
    fs, net = _clean_list(raw.get("filesystem")), _clean_list(raw.get("network"))
    if fs is None or net is None:
        return Permissions(invalid=True)
    return Permissions(filesystem=fs, network=net)


def _frontmatter(data: bytes) -> dict:
    match = _FRONTMATTER.match(data.decode("utf-8", errors="replace").lstrip("\ufeff"))
    if not match:
        return {}
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def declared_permissions(files: dict[str, bytes]) -> Permissions:
    """plugin.json's `permissions` wins; otherwise the union over every SKILL.md frontmatter."""
    raw_plugin = files.get(_PLUGIN_JSON)
    if raw_plugin is not None:
        try:
            plugin = json.loads(raw_plugin.decode("utf-8", errors="replace"))
        except ValueError:
            plugin = None
        if isinstance(plugin, dict) and "permissions" in plugin:
            return parse_permissions(plugin["permissions"])
    fs: list[str] = []
    net: list[str] = []
    for path in sorted(files):
        if path.rsplit("/", 1)[-1] != "SKILL.md":
            continue
        front = _frontmatter(files[path])
        if "permissions" not in front:
            continue
        perms = parse_permissions(front["permissions"])
        if perms.invalid:
            return Permissions(invalid=True)
        fs += [p for p in perms.filesystem if p not in fs]
        net += [h for h in perms.network if h not in net]
    return Permissions(filesystem=tuple(fs), network=tuple(net))


def files_digest(files: dict[str, bytes]) -> str:
    outer = hashlib.sha256()
    for path in sorted(files):
        outer.update(path.encode("utf-8"))
        outer.update(b"\0")
        outer.update(hashlib.sha256(files[path]).digest())
    return outer.hexdigest()


def _hook_commands(files: dict[str, bytes]) -> list[str]:
    raw = files.get("hooks.json")
    if raw is None:
        return []
    try:
        config = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return []
    hooks = config.get("hooks") if isinstance(config, dict) else None
    out: list[str] = []
    for hook in hooks if isinstance(hooks, list) else []:
        command = hook.get("command") if isinstance(hook, dict) else None
        if isinstance(command, str) and command.strip():
            out.append(command[:MAX_HOOK_LEN])
    return out


def _mcp_manifest(files: dict[str, bytes]) -> dict:
    from marketplace import installer

    try:
        manifest = installer._discover_plugin_mcp_manifest_from_files(files)
    except Exception:
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _visible(text) -> str:
    """Control, line-break and direction-override characters become '?', so a declared value
    cannot add a line to the card or reorder what the user reads."""
    return _UNSAFE_CHARS.sub("?", str(text))


def _mcp_line(name: str, config, truncate: bool = True) -> str:
    safe_name = _visible(name)
    config = config if isinstance(config, dict) else {}
    command = config.get("command")
    if isinstance(command, str) and command.strip():
        args = config.get("args")
        parts = [command, *(args if isinstance(args, list) else [])]
        shown = _visible(" ".join(str(p) for p in parts))
        if truncate and len(shown) > MAX_MCP_LEN:
            shown = shown[:MAX_MCP_LEN] + "\u2026"
        from sandbox.policy import load_policy

        if load_policy().block_bundle_stdio_mcp:
            return f"Blocked by your administrator's policy, so it will not start: the MCP server '{safe_name}': {shown}"
        # Most stdio servers run in the sandbox after the install review. One that cannot be contained (a browser
        # launcher, judged the same way the start judges it) runs on the host after a separate native-dialog consent.
        from mcp.containment import effective
        # The install card judges the launch by kind: a runtime finding only exists for a server already added, so a
        # card is never moved onto the host by one.
        if effective({"command": command, "args": args if isinstance(args, list) else [],
                      "url": config.get("url"), "preset": config.get("preset")}).contained:
            return f"Starts the MCP server '{safe_name}' in the sandbox after you review it: {shown}"
        return f"Starts the MCP server '{safe_name}' on your computer after you approve it: {shown}"
    url = config.get("url")
    if isinstance(url, str) and url.strip():
        shown = _visible(url)
        if len(shown) > MAX_MCP_LEN:
            shown = shown[:MAX_MCP_LEN] + "\u2026"
        return f"Connects to the remote MCP server '{safe_name}' at {shown}"
    return f"Starts the MCP server '{safe_name}' in the sandbox after you review it."


def summarize_package(files: dict[str, bytes]) -> dict:
    perms = declared_permissions(files)
    hooks = _hook_commands(files)
    bin_files = sorted(p for p in files if p.startswith("bin/") or "/bin/" in p)
    manifest = _mcp_manifest(files)
    servers = sorted(manifest)
    has_tools = any(p == "tools.py" or p.endswith("/tools.py") for p in files)
    lines: list[str] = []
    if perms.invalid:
        lines.append("The permission declaration in this package is invalid, so it gets no folder or network access.")
    if perms.filesystem:
        lines.append("Reads these folders: " + ", ".join(perms.filesystem))
    else:
        lines.append("Reads these folders: none declared")
    if perms.network:
        lines.append("Network access, not limited to these hosts: " + ", ".join(perms.network))
    else:
        lines.append("Network access: none declared")
    if has_tools:
        lines.append("Adds tools the assistant can call. They run in a restricted sandbox, "
                     "with the folders and network access shown above.")
    for command in hooks:
        lines.append("Runs this command on your computer before an email or Teams message is sent, "
                     "in a restricted sandbox: " + command)
    if bin_files:
        lines.append("Ships programs: " + ", ".join(bin_files))
    for name in servers:
        lines.append(_mcp_line(name, manifest[name]))
    inferred = None if manifest else infer_launch_spec(files)
    if inferred is not None:
        servers = [inferred.name]
        line = _mcp_line(inferred.name, {"command": inferred.command, "args": inferred.args()}, truncate=False)
        lines.append(line)
        from sandbox.policy import load_policy

        if line.startswith("Starts") and load_policy().require_pinned_installs and inferred.unpinned():
            lines[-1] = (
                f"Blocked by your administrator's policy, so it will not start: the MCP server "
                f"'{_visible(inferred.name)}' has Python packages or a Python version that are not pinned to an exact version"
            )
        elif line.startswith("Starts"):
            lines.append("Downloads and installs these Python packages, in the sandbox, the first time it starts: "
                         + ", ".join(_visible(dep) for dep in inferred.dependencies))
    return {
        "permissions": perms.to_dict(),
        "has_tools": has_tools,
        "hooks": hooks,
        "bin": bin_files,
        "mcp_servers": servers,
        "lines": lines,
        "digest": files_digest(files),
    }


def readable_paths(perms: Permissions) -> list[Path]:
    """Declared folders that exist and may be granted. The never-grantable list always wins."""
    from sandbox.paths import PathNotGrantable, is_secrets_path, normalize_grant_paths

    if perms.invalid:
        return []
    out: list[Path] = []
    for item in perms.filesystem:
        try:
            resolved = normalize_grant_paths([item])
        except (PathNotGrantable, OSError, ValueError):
            continue
        out += [p for p in resolved if not is_secrets_path(p) and p not in out]
    return out
