"""Google Workspace account handling shared by config, MCP dispatch and chat."""
from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_REDIRECT_URI = "http://localhost:8080/oauth2callback"
_log = logging.getLogger(__name__)


class GoogleAccountError(Exception):
    """No Google account can be chosen for a tool call."""


def normalize_accounts(raw) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        email = str(item or "").strip().lower()
        if email and email not in out:
            out.append(email)
    return out


def is_valid_email(value: str) -> bool:
    return bool(_EMAIL_RE.match(value or ""))


def configured_accounts(cfg: dict) -> list[str]:
    if "google_accounts" in cfg:
        return normalize_accounts(cfg.get("google_accounts"))
    return normalize_accounts([cfg.get("google_user_email")])


def credentials_dir() -> pathlib.Path:
    override = os.environ.get("WORKSPACE_MCP_CREDENTIALS_DIR") or os.environ.get("GOOGLE_MCP_CREDENTIALS_DIR")
    if override:
        return pathlib.Path(override)
    return pathlib.Path.home() / ".google_workspace_mcp" / "credentials"


# Where a host-started server keeps its sign-ins when it is not told otherwise, relative to its home.
_SERVER_CREDENTIALS = pathlib.Path(".google_workspace_mcp", "credentials")


def _token_files(directory: pathlib.Path | None = None) -> list[pathlib.Path]:
    directory = directory or credentials_dir()
    if not directory.is_dir():
        return []
    # workspace-mcp keeps its pending sign-ins beside the per-account tokens.
    return [p for p in directory.glob("*.json") if p.stem != "oauth_states"]


def _server_token_files(state: pathlib.Path) -> list[pathlib.Path]:
    # A contained server can write `state`: a link there would point us at files it has no access to.
    directory = state / _SERVER_CREDENTIALS
    if any(_is_link(part) for part in (state, directory.parent, directory)):
        return []
    return [path for path in _token_files(directory) if not _is_link(path)]


def _is_link(path: pathlib.Path) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def signed_in_accounts() -> list[str]:
    return sorted(urllib.parse.unquote(p.stem).lower() for p in _token_files())


def has_sign_in(cfg: dict) -> bool:
    signed_in = signed_in_accounts()
    accounts = configured_accounts(cfg)
    return any(a in signed_in for a in accounts) if accounts else bool(signed_in)


def forget_sign_ins() -> None:
    from mcp.containment import mcp_root

    for path in _token_files():
        path.unlink(missing_ok=True)
    # A server writes its own folder, so nothing in one may keep the other tokens from being cleared.
    for state in mcp_root().glob("*/state"):
        try:
            for path in _server_token_files(state):
                path.unlink(missing_ok=True)
        except OSError:
            _log.warning("Could not clear Google sign-ins in %s", state, exc_info=True)


def host_start_env(args: list, state: pathlib.Path) -> dict[str, str]:
    """A host start moves the server's home into `state`, so workspace-mcp is told to use the folder we read."""
    if not any(re.split(r"[@=<>~]", str(a))[0] == "workspace-mcp" for a in args):
        return {}
    directory = credentials_dir()
    # Sign-ins that earlier starts left in the server's own home.
    for path in _server_token_files(state):
        target = directory / path.name
        if target.exists() and target.stat().st_mtime >= path.stat().st_mtime:
            path.unlink()  # a copy left behind would come back after Clear credentials
        else:
            directory.mkdir(parents=True, exist_ok=True)
            shutil.move(path, target)
    return {"WORKSPACE_MCP_CREDENTIALS_DIR": str(directory)}


def auth_url_in(reply: str) -> str:
    match = re.search(r"https://accounts\.google\.com/o/oauth2/auth\?[^\s<>\"')\]]+", reply or "")
    return match.group(0) if match else ""


def _unknown_account(wanted: str, known: list[str]) -> GoogleAccountError:
    return GoogleAccountError(
        f"{wanted} is not a Google account set up in AI Gator (set up: {', '.join(known)}). "
        "Nothing was read or changed. Ask the user which of these accounts to use, "
        "or add this one in Settings → Google Workspace."
    )


def resolve_google_account(requested: str | None, accounts: list[str], signed_in: list[str]) -> str:
    wanted = (requested or "").strip().lower()
    if accounts:
        if not wanted:
            return accounts[0]
        if wanted in accounts:
            return wanted
        raise _unknown_account(wanted, accounts)
    if len(signed_in) == 1:
        if wanted and wanted != signed_in[0]:
            raise _unknown_account(wanted, signed_in)
        return signed_in[0]
    raise GoogleAccountError(
        "No Google account is set. Add your Google email in Settings → Google Workspace."
    )


def resolve_google_account_for_call(requested: str | None) -> str:
    from config import load_config

    accounts = configured_accounts(load_config())
    return resolve_google_account(requested, accounts, [] if accounts else signed_in_accounts())


def _post_token(data: dict, timeout: float) -> tuple[int, dict]:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(_TOKEN_URL, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return exc.code, payload


def probe_google_client(client_id: str, client_secret: str, timeout: float = 5.0) -> str:
    """Post a dummy code: invalid_client means a wrong id/secret, invalid_grant means they are valid."""
    try:
        _status, payload = _post_token(
            {
                "grant_type": "authorization_code",
                "code": "aigator-probe",
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": _REDIRECT_URI,
            },
            timeout,
        )
    except Exception:
        return "unknown"
    return "invalid_client" if payload.get("error") == "invalid_client" else "ok"
