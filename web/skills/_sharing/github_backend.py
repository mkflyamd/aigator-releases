"""The GitHub implementation of the Backend interface, over the REST Git Data and Releases APIs, in process.

Nothing here starts a process: the token lives only in this process's request headers, never in argv or a child's
environment. A skill is a repository `ai-gator-skill-<skill-id>`. Version N is a commit whose tree is exactly the
skill's files, a `vN` tag on that commit, and a release for the tag carrying `snapshot.zip` and `manifest.json`.
"""

import base64
import io
import json
import re
import zipfile
from typing import Callable, NamedTuple
from urllib.parse import quote, urlparse

from marketplace.github_fetcher import MAX_TOTAL_BYTES
from skills.github import credentials

from . import bundle, messages
from .backend import JSON_MAX_BYTES, MAX_BUNDLE_BYTES, Artifact, checked_doc
from .errors import ShareError
from .repo import git_tree_sha

REPO_PREFIX = messages.REPO_PREFIX
INVITATION_NOTICE = "GitHub will email an invitation to each person you add. AI Gator does not send these emails."

_MAX_VERSION_CLAIMS = 5
_MAX_RELEASE_PAGES = 3
_MAX_FILES = 2000
_API_MAX_BYTES = 8 * 1024 * 1024
_TAG = re.compile(r"^v([1-9][0-9]{0,6})$")
_USERNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_TAKEN = (
    "Other versions of this skill are being saved on GitHub right now, so nothing was overwritten. "
    "Try again in a minute."
)
_CHANGED = "This skill changed on GitHub while you were saving it. Nothing was overwritten. Try again."
_HISTORY_MISMATCH = "History does not match the published skill."
_AUDIENCES = ("private", "people", "organization", "public")


class Response(NamedTuple):
    status: int
    headers: dict
    body: bytes


Transport = Callable[[str, str, dict, "bytes | None", int], Response]


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, max_bytes: int) -> Response:
    """One HTTP exchange. Redirects are never followed here, so a token is only ever sent where it was aimed."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=30) as resp:
            return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(max_bytes + 1))
    except urllib.error.HTTPError as err:
        return Response(err.code, {k.lower(): v for k, v in err.headers.items()}, err.read(max_bytes + 1))
    except (urllib.error.URLError, OSError) as err:
        raise ShareError("unavailable", "Could not reach GitHub. Check your connection and try again.") from err


def repo_name(skill_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(skill_id)).strip("-.") or "skill"
    return (REPO_PREFIX + slug)[:100]


def _json_bytes(doc: dict) -> bytes:
    return json.dumps(doc, indent=2, sort_keys=True).encode("utf-8")


def _files_from_zip(data: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if len(infos) > _MAX_FILES or sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
                raise ShareError("too_large", "This skill has too many or too large files to save on GitHub.")
            for info in infos:
                parts = info.filename.split("/")
                if info.filename.startswith("/") or any(p in ("", ".", "..") for p in parts):
                    raise ShareError("invalid", "The skill has a file path that cannot be saved on GitHub.")
                files[info.filename] = zf.read(info)
    except zipfile.BadZipFile as err:
        raise ShareError("invalid", "The skill's files could not be read.") from err
    return files


class GitHubBackend:
    kind = "github"
    label = "GitHub"
    invitation_notice = INVITATION_NOTICE

    def __init__(self, transport: Transport = urllib_transport):
        self._transport = transport

    # ---- plumbing -------------------------------------------------------------------------------

    def _api(self) -> str:
        return f"{credentials.get_base_url()}/api/v3" if credentials.is_enterprise() else "https://api.github.com"

    def _uploads(self) -> str:
        return f"{credentials.get_base_url()}/api/uploads" if credentials.is_enterprise() else "https://uploads.github.com"

    def _web(self) -> str:
        return credentials.get_base_url() if credentials.is_enterprise() else "https://github.com"

    def _host(self) -> str:
        return (urlparse(credentials.get_base_url()).hostname if credentials.is_enterprise() else "") or "github.com"

    def _headers(self, accept: str = "application/vnd.github+json", content_type: str | None = "application/json") -> dict:
        token = credentials.get_token()
        if not token:
            raise ShareError("forbidden", "Sign in to GitHub in Settings first.")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "AI-Gator",
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def _error(resp: Response) -> ShareError:
        status = resp.status
        text = resp.body[:500].decode("utf-8", "replace")
        if status == 401:
            return ShareError("forbidden", "GitHub did not accept your sign-in. Sign in again in Settings.")
        if status == 403 or status == 429:
            if resp.headers.get("x-github-sso"):
                return ShareError("forbidden", "Your GitHub organization requires you to authorize your token for SSO first.")
            if status == 429 or resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in text.lower():
                return ShareError("throttled", "GitHub is limiting requests right now. Try again in a minute.")
            return ShareError("forbidden", "GitHub did not allow that.")
        if status == 404:
            return ShareError("not_found", "This was not found on GitHub, or you do not have access to it.")
        if status == 409:
            return ShareError("conflict", "GitHub reported a conflict.")
        if status == 422:
            return ShareError("invalid", "GitHub refused that request.")
        return ShareError("unavailable", f"GitHub could not complete that (status {status}).")

    def _request(self, method, url, *, body=None, headers=None, ok=(200,), max_bytes=_API_MAX_BYTES) -> Response:
        resp = self._transport(method, url, headers if headers is not None else self._headers(), body, max_bytes)
        if len(resp.body) > max_bytes:
            raise ShareError("too_large", "GitHub returned more data than AI Gator accepts.")
        if resp.status not in ok:
            raise self._error(resp)
        return resp

    def _call(self, method: str, path: str, doc=None, *, ok=(200,)):
        body = json.dumps(doc).encode("utf-8") if doc is not None else None
        resp = self._request(method, f"{self._api()}{path}", body=body, ok=ok)
        if not resp.body:
            return None
        try:
            return json.loads(resp.body)
        except ValueError as err:
            raise ShareError("invalid", "GitHub returned something AI Gator could not read.") from err

    def _path(self, location: dict) -> str:
        owner, repo = location.get("owner"), location.get("repo")
        if not isinstance(owner, str) or not isinstance(repo, str) or not _NAME.match(owner) or not _NAME.match(repo):
            raise ShareError("invalid", "That is not a GitHub skill location.")
        return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

    def _repo(self, location: dict) -> dict:
        found = self._call("GET", self._path(location))
        if not isinstance(found, dict) or not isinstance(found.get("owner"), dict):
            raise ShareError("invalid", "GitHub returned something AI Gator could not read.")
        return found

    @staticmethod
    def _location(repo: dict) -> dict:
        return {
            "owner": repo["owner"]["login"],
            "repo": repo["name"],
            "web_url": repo.get("html_url", ""),
            "name": repo["name"],
        }

    def _head(self, location: dict, branch: str) -> str:
        try:
            ref = self._call("GET", f"{self._path(location)}/git/ref/heads/{quote(branch, safe='/')}")
        except ShareError as err:
            if err.code in ("not_found", "conflict"):
                return ""
            raise
        return str(((ref or {}).get("object") or {}).get("sha") or "")

    # ---- identity, location ---------------------------------------------------------------------

    def identity(self) -> dict:
        me = self._call("GET", "/user") or {}
        return {"id": str(me.get("id") or ""), "name": str(me.get("login") or "")}

    def locate(self, share_ref: dict, verify: bool = False) -> dict:
        location = {
            "owner": share_ref.get("owner"),
            "repo": share_ref.get("repo"),
            "web_url": share_ref.get("web_url", ""),
            "name": share_ref.get("repo", ""),
        }
        self._path(location)
        if verify:
            return self._location(self._repo(location))
        return location

    def create_location(self, skill_id: str, audience=None, *, parent: dict | None = None) -> dict:
        wanted = audience if isinstance(audience, dict) else {}
        scope = wanted.get("scope", "private")
        if scope not in _AUDIENCES:
            raise ShareError("invalid", "That audience is not available on GitHub.")
        org = wanted.get("org") if scope == "organization" else None
        if scope == "organization" and not org:
            raise ShareError("invalid", "Choose the GitHub organization that should own this skill.")
        owner = org or self.identity()["name"]
        name = repo_name(skill_id)
        try:
            return self._location(self._repo({"owner": owner, "repo": name}))
        except ShareError as err:
            if err.code != "not_found":
                raise
        body = {
            "name": name,
            "private": scope != "public",
            "auto_init": True,
            "description": f"AI Gator skill {skill_id}",
        }
        path = f"/orgs/{quote(org, safe='')}/repos" if org else "/user/repos"
        try:
            created = self._call("POST", path, body, ok=(201,))
        except ShareError as err:
            if err.code in ("forbidden", "not_found") and org:
                raise ShareError(
                    "forbidden",
                    f"You cannot create repositories in {org}. Choose OneDrive for this audience instead.",
                ) from err
            raise
        return self._location(created)

    # ---- versions -------------------------------------------------------------------------------

    @staticmethod
    def _release_entry(release: dict) -> dict | None:
        match = _TAG.match(str(release.get("tag_name") or ""))
        if not match or release.get("draft"):
            return None
        try:
            body = json.loads(release.get("body") or "")
        except ValueError:
            return None
        if not isinstance(body, dict) or not isinstance(body.get("files_digest"), str):
            return None
        author = release.get("author") or {}
        return {"number": int(match.group(1)), "body": body, "author": str(author.get("id") or "")}

    def _pointer(self, location: dict, head: str) -> dict | None:
        found: dict[int, dict] = {}
        for page in range(1, _MAX_RELEASE_PAGES + 1):
            releases = self._call("GET", f"{self._path(location)}/releases?per_page=100&page={page}")
            if not isinstance(releases, list):
                break
            for release in releases:
                entry = self._release_entry(release) if isinstance(release, dict) else None
                if entry:
                    found.setdefault(entry["number"], entry)
            if len(releases) < 100:
                break
        if not found:
            return None
        newest = found[max(found)]
        meta = newest["body"]
        versions = [
            {
                "version": number,
                "files_digest": entry["body"]["files_digest"],
                "created_at": str(entry["body"].get("created_at") or ""),
                **({"commit": entry["body"]["commit"]} if isinstance(entry["body"].get("commit"), str) else {}),
            }
            for number, entry in sorted(found.items())
        ]
        doc = {
            "schema": bundle.SCHEMA,
            "name": str(meta.get("name") or ""),
            "title": str(meta.get("title") or meta.get("name") or ""),
            "description": str(meta.get("description") or ""),
            "author": str(meta.get("author") or ""),
            "author_id": newest["author"],
            "latest": max(found),
            "versions": versions,
            "updated_at": str(meta.get("created_at") or ""),
        }
        return {"latest": doc["latest"], "versions": versions, "etag": head, "doc": checked_doc(doc)}

    def latest(self, location: dict) -> dict | None:
        repo = self._repo(location)
        return self._pointer(location, self._head(location, repo.get("default_branch") or "main"))

    def _release(self, location: dict, version: int) -> dict:
        try:
            release = self._call("GET", f"{self._path(location)}/releases/tags/v{int(version)}")
        except ShareError as err:
            if err.code == "not_found":
                raise ShareError("not_found", f"Version {version} of this shared skill is incomplete.") from err
            raise
        if not isinstance(release, dict) or release.get("draft"):
            raise ShareError("not_found", f"Version {version} of this shared skill is incomplete.")
        return release

    @staticmethod
    def _asset(release: dict, name: str) -> dict | None:
        for asset in release.get("assets") or []:
            if isinstance(asset, dict) and asset.get("name") == name:
                return asset
        return None

    @staticmethod
    def _check_asset(asset: dict, cap: int) -> None:
        size = asset.get("size")
        if asset.get("state") != "uploaded" or isinstance(size, bool) or not isinstance(size, int):
            raise ShareError("not_found", "A file of this shared skill is incomplete.")
        if size > cap:
            raise ShareError("too_large", "A file of this shared skill is larger than AI Gator accepts.")

    def _download(self, location: dict, asset: dict, cap: int) -> bytes:
        url = f"{self._api()}{self._path(location)}/releases/assets/{int(asset['id'])}"
        resp = self._request("GET", url, headers=self._headers("application/octet-stream", None), ok=(200, 302), max_bytes=cap)
        if resp.status == 302:
            target = resp.headers.get("location", "")
            if urlparse(target).scheme != "https":
                raise ShareError("invalid", "GitHub sent the file somewhere AI Gator will not fetch it from.")
            # The signed address carries its own authorization; the token is never sent to it.
            resp = self._request(
                "GET", target, headers={"Accept": "application/octet-stream", "User-Agent": "AI-Gator"}, ok=(200,), max_bytes=cap
            )
        return resp.body

    def _tag_tree(self, location: dict, version: int) -> str:
        """The git tree id of the commit the version's tag points at, as GitHub reports it."""
        base = self._path(location)
        try:
            ref = self._call("GET", f"{base}/git/ref/tags/v{int(version)}") or {}
            target = ref.get("object") or {}
            if target.get("type") == "tag":
                target = (self._call("GET", f"{base}/git/tags/{quote(str(target.get('sha')), safe='')}") or {}).get("object") or {}
            if target.get("type") != "commit":
                raise ShareError("history_mismatch", _HISTORY_MISMATCH)
            commit = self._call("GET", f"{base}/git/commits/{quote(str(target.get('sha')), safe='')}") or {}
        except ShareError as err:
            if err.code == "not_found":
                raise ShareError("history_mismatch", _HISTORY_MISMATCH) from err
            raise
        tree = (commit.get("tree") or {}).get("sha")
        if not isinstance(tree, str) or not tree:
            raise ShareError("history_mismatch", _HISTORY_MISMATCH)
        return tree

    def fetch(self, location: dict, version: int) -> Artifact:
        release = self._release(location, version)
        zip_asset, manifest_asset = self._asset(release, "snapshot.zip"), self._asset(release, "manifest.json")
        if zip_asset is None or manifest_asset is None:
            raise ShareError("not_found", f"Version {version} of this shared skill is incomplete.")
        self._check_asset(manifest_asset, JSON_MAX_BYTES)
        self._check_asset(zip_asset, MAX_BUNDLE_BYTES)
        manifest_raw = self._download(location, manifest_asset, JSON_MAX_BYTES)
        zip_bytes = self._download(location, zip_asset, MAX_BUNDLE_BYTES)
        try:
            manifest = json.loads(manifest_raw)
        except ValueError as err:
            raise ShareError("invalid", "This shared skill's manifest is not valid, so it was not opened.") from err
        return {
            "snapshot_zip": zip_bytes,
            "manifest": manifest,
            "history_bundles": None,
            "history_tree": self._tag_tree(location, version),
        }

    # ---- ownership ------------------------------------------------------------------------------

    def owner(self, location: dict) -> dict:
        """The numeric id of the account that owns the repository, from GitHub. Never a login, never a manifest field."""
        owner = self._repo(location)["owner"]
        return {"id": str(owner.get("id") or ""), "name": str(owner.get("login") or ""), "tenant": self._host()}

    def version_creator(self, location: dict, version: int) -> str:
        """The account that made the release and uploaded both of its files, or "" when that cannot be shown.

        A repository owned by an organization is trusted as the organization: a version counts as the owner's when
        its creator is a current member of that organization.
        """
        try:
            release = self._release(location, version)
        except ShareError as err:
            if err.code == "not_found":
                return ""
            raise
        creator = str((release.get("author") or {}).get("id") or "")
        assets = [self._asset(release, "snapshot.zip"), self._asset(release, "manifest.json")]
        if not creator or any(
            a is None or a.get("state") != "uploaded" or str((a.get("uploader") or {}).get("id") or "") != creator
            for a in assets
        ):
            return ""
        owner = self._repo(location)["owner"]
        if owner.get("type") != "Organization":
            return creator
        login = (release.get("author") or {}).get("login")
        if not isinstance(login, str) or not _USERNAME.match(login):
            return ""
        member = self._transport(
            "GET",
            f"{self._api()}/orgs/{quote(str(owner.get('login')), safe='')}/members/{quote(login, safe='')}",
            self._headers(),
            None,
            _API_MAX_BYTES,
        )
        return str(owner.get("id") or "") if member.status == 204 else ""

    def can_publish(self, location: dict) -> bool:
        repo = self._repo(location)
        owner = repo["owner"]
        if str(owner.get("id") or "") == self.identity()["id"]:
            return True
        return owner.get("type") == "Organization" and bool((repo.get("permissions") or {}).get("push"))

    # ---- audience -------------------------------------------------------------------------------

    def audience(self, location: dict, *rest) -> dict:
        repo = self._repo(location)
        owner = repo["owner"]
        if not repo.get("private"):
            return {"kind": "public", "name": "Anyone on GitHub", "approx_count": None}
        if owner.get("type") == "Organization":
            return {"kind": "organization", "name": f"Members of {owner.get('login')}", "approx_count": None}
        base = self._path(location)
        try:
            collaborators = self._call("GET", f"{base}/collaborators?affiliation=direct&per_page=100") or []
            invitations = self._call("GET", f"{base}/invitations?per_page=100") or []
        except ShareError as err:
            if err.code in ("forbidden", "not_found"):
                return {"kind": "people", "name": "Some people", "approx_count": None}
            raise
        others = [c for c in collaborators if isinstance(c, dict) and c.get("id") != owner.get("id")]
        count = len(others) + len(invitations)
        if not count:
            return {"kind": "private", "name": "Only you", "approx_count": None}
        return {"kind": "people", "name": "1 person" if count == 1 else f"{count} people", "approx_count": count}

    def requires_ack(self, audience: dict) -> bool:
        return audience["kind"] != "private"

    def grant(self, location: dict, identities: list[str], *, invitation_ack: bool = False) -> list[str]:
        """Invite GitHub usernames as read-only collaborators. GitHub emails each invitation, so this never runs
        without the caller saying the person using AI Gator was told so. Returns who could not be invited."""
        if identities and not invitation_ack:
            raise ShareError("invitation_unacknowledged", INVITATION_NOTICE)
        unresolved = []
        for who in identities:
            if not isinstance(who, str) or not _USERNAME.match(who):
                unresolved.append(who)
                continue
            try:
                self._call("PUT", f"{self._path(location)}/collaborators/{quote(who, safe='')}", {"permission": "pull"}, ok=(201, 204))
            except ShareError as err:
                if err.code in ("not_found", "invalid"):
                    unresolved.append(who)
                    continue
                raise
        return unresolved

    def share_link(self, location: dict) -> str:
        return messages.make_share_link(location, "github")

    # ---- publish --------------------------------------------------------------------------------

    def _write_tree(self, location: dict, files: dict[str, bytes]) -> str:
        base = self._path(location)
        entries = []
        for path in sorted(files):
            blob = self._call(
                "POST",
                f"{base}/git/blobs",
                {"content": base64.b64encode(files[path]).decode("ascii"), "encoding": "base64"},
                ok=(201,),
            )
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        tree = self._call("POST", f"{base}/git/trees", {"tree": entries}, ok=(201,))
        return tree["sha"]

    def _release_body(self, manifest: dict) -> str:
        history = manifest.get("history") if isinstance(manifest.get("history"), dict) else {}
        body = {
            "schema": manifest["schema"],
            "name": manifest["name"],
            "version": manifest["version"],
            "title": manifest["title"],
            "description": manifest["description"],
            "author": manifest["author"],
            "files_digest": manifest["files_digest"],
            "created_at": manifest["created_at"],
        }
        if history.get("commit"):
            body["commit"] = history["commit"]
        return json.dumps(body, sort_keys=True)

    def publish(self, location: dict, version: int, artifact, expect: dict | None) -> dict:
        """Add version N: a commit with exactly the skill's files, a vN tag, then a release with both files.

        `expect` is the pointer last read. The tag is created first and never overwritten, so a taken number moves
        on to the next one; the branch only ever moves forward, so a stale pointer is a conflict, not a lost update.
        """
        base = self._path(location)
        repo = self._repo(location)
        branch = repo.get("default_branch") or "main"
        head = self._head(location, branch)
        current = self._pointer(location, head)
        if (expect is None) != (current is None) or (expect is not None and expect["etag"] != head):
            raise ShareError("conflict", _CHANGED)
        me = self._call("GET", "/user") or {}

        renumber = callable(artifact)
        for _ in range(_MAX_VERSION_CLAIMS):
            built = artifact(version) if renumber else artifact
            manifest, zip_bytes = built["manifest"], built["snapshot_zip"]
            files = _files_from_zip(zip_bytes)
            expected_tree = built.get("history_tree") or git_tree_sha(files)
            if git_tree_sha(files) != expected_tree:
                raise ShareError("history_mismatch", "The saved history does not match the skill's files, so nothing was shared.")
            tree = self._write_tree(location, files)
            if tree != expected_tree:
                raise ShareError("history_mismatch", "GitHub stored different files than the skill has, so nothing was shared.")
            stamp = {
                "name": str(manifest["author"] or me.get("login") or "AI Gator")[:200],
                "email": f"{me.get('id')}+{me.get('login')}@users.noreply.{self._host()}",
                "date": manifest["created_at"],
            }
            commit = self._call(
                "POST",
                f"{base}/git/commits",
                {
                    "message": f"AI Gator skill {manifest['name']} v{version}",
                    "tree": tree,
                    "parents": [head] if head else [],
                    "author": stamp,
                    "committer": stamp,
                },
                ok=(201,),
            )["sha"]
            try:
                self._call("POST", f"{base}/git/refs", {"ref": f"refs/tags/v{version}", "sha": commit}, ok=(201,))
            except ShareError as err:
                if err.code != "invalid":
                    raise
                if not renumber:
                    raise ShareError("conflict", _TAKEN) from err
                version += 1
                continue
            break
        else:
            raise ShareError("conflict", _TAKEN)

        try:
            if head:
                self._call("PATCH", f"{base}/git/refs/heads/{quote(branch, safe='/')}", {"sha": commit, "force": False})
            else:
                self._call("POST", f"{base}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit}, ok=(201,))
        except ShareError as err:
            if err.code in ("invalid", "conflict"):
                self._call("DELETE", f"{base}/git/refs/tags/v{version}", ok=(204,))
                raise ShareError("conflict", _CHANGED) from err
            raise

        release = self._call(
            "POST",
            f"{base}/releases",
            {
                "tag_name": f"v{version}",
                "name": f"v{version}",
                "body": self._release_body(manifest),
                "draft": True,
                "prerelease": False,
            },
            ok=(201,),
        )
        upload = f"{self._uploads()}{base}/releases/{int(release['id'])}/assets"
        for name, data, kind in (
            ("snapshot.zip", zip_bytes, "application/zip"),
            ("manifest.json", _json_bytes(manifest), "application/json"),
        ):
            self._request(
                "POST",
                f"{upload}?name={quote(name)}",
                body=data,
                headers=self._headers(content_type=kind),
                ok=(201,),
            )
        self._call("PATCH", f"{base}/releases/{int(release['id'])}", {"draft": False})

        pointer = self._pointer(location, commit)
        return {**pointer, "etag": commit, "manifest": manifest, "version": version}
