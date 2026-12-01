# Provider-neutral skill sharing

**Status:** Proposed. Design only; no implementation in this change. Builds on the shared-skill install flow in `web/skills/_sharing/` (PR #124), the sharing UI (#134) and updates (#139).

## Goal

Skill sharing today is welded to OneDrive: `GraphSharingProvider` stores bytes, numbered `vN` folders are the version history, the OneDrive folder owner is the author, and OneDrive permissions are the audience. This design separates those five concerns so GitHub can be the default home for shared skills, with OneDrive and Google Drive as fallbacks, and so versioning is real git instead of a folder naming convention.

## Decisions

1. **Five separate layers.** Storage provider, version history, ownership, audience and publishing policy are independent interfaces. No layer reads another layer's private data.
2. **GitHub is the default provider.** OneDrive (existing) and Google Drive are fallbacks for people without a GitHub account or whose organisation blocks it.
3. **Version history is real git.** Each shared skill has one local git repository owned by AI Gator. Every publish is a commit.
4. **A live `.git` directory is never placed in a sync folder.** OneDrive and Google Drive hold immutable git bundle files, never a repository that is being written.
5. **Immutable zip bundles stay as the install payload.** The `bundle.zip` format and its `files_digest` check (`bundle.py`, `receiver._fetch`) remain exactly how a skill is reviewed and installed. Git is the history and provenance layer on top of it. This is the explicit maintainer decision on the MVP bundle format: it is kept as the snapshot, not replaced.
6. **Ownership is a stable provider id, never a display name or login.**
7. **A receiver without git can still install.** Only publishing and history browsing need git.

## Layer 1: storage provider

One interface, one implementation per provider. It stores and retrieves opaque named blobs inside a per-skill location and reports identity and audience. It knows nothing about versions or policy.

```text
StorageProvider
  kind                                   "github" | "onedrive" | "gdrive"
  identity() -> Identity                 the signed-in user, stable id included
  locate(share_ref) -> Location          resolve a share link to a skill location
  create_location(skill_id) -> Location  create (or find) the per-skill location
  read(location, name, max_bytes) -> (bytes, etag) | None
  write_create(location, name, data)     fails if the name exists
  write_replace(location, name, data, etag)   conditional on etag; ConflictError otherwise
  list(location) -> [name]
  audience(location) -> Audience
  grant(location, identities) -> [unresolved]
  share_link(location) -> str
```

Mapping:

| Provider     | Location                                    | Blob read/write                                    | Conflict check                                      |
| ------------ | ------------------------------------------- | -------------------------------------------------- | --------------------------------------------------- |
| GitHub       | A repository `ai-gator-skill-<skill-id>`    | Git objects over HTTPS; blobs are files at a ref   | Ref update is atomic (non-fast-forward is rejected) |
| OneDrive     | A folder under `AI Gator Skills` (existing) | Graph file endpoints (existing methods)            | `If-Match` etag                                     |
| Google Drive | A folder under `AI Gator Skills`            | Drive v3 `files` with `appProperties` for the etag | `If-Match` etag                                     |

The existing `GraphSharingProvider` is adapted to this interface without behaviour change. `FakeProvider` in the tests implements the same interface.

A share link is `ai-gator-skill://<kind>/<opaque-location>`. The `kind` selects the provider on the receiving side. Links created by the current OneDrive-only build keep resolving through a legacy parser that maps them to `kind=onedrive`.

## Layer 2: version history

`SkillRepository` wraps the local git repository for one skill, at `~/.gator/skill-repos/<skill-id>/`. It is the only code that runs `git`.

- A publish stages the skill folder, commits it with `git commit` using the publisher's display name and a no-reply email as author, and tags it `v<N>` where `N` is the next integer. Tags are the version numbers users already see.
- The commit's tree digest is compared with `files_digest` of the zip snapshot before anything is uploaded. A mismatch aborts the publish.
- History, diff between versions and "what changed since the version I installed" come from `git log` and `git diff` on the same repository.

### What is stored remotely, per provider

**GitHub.** The remote is the repository itself. Publishing pushes the commit and tag. Each tag also carries a release asset `snapshot.zip`, the install payload, built from that tag. A receiver with git fetches the tag; a receiver without git downloads the asset.

**OneDrive and Google Drive.** Nothing in the folder is ever modified in place except the pointer file:

```text
AI Gator Skills/<skill-id>/
  skill.json                  pointer: owner, latest, versions[] (existing format, extended with commit and bundle names)
  v<N>/snapshot.zip           install payload, immutable (existing bundle.zip, renamed)
  v<N>/manifest.json          existing manifest, extended with the commit sha
  v<N>/history.bundle         git bundle containing all history up to this version, immutable
```

`history.bundle` is produced with `git bundle create --all` and is a single self-contained file. A sync client sees a new file, never a changing repository, so there are no lock files, partial object writes or conflict copies of refs. Bare repositories are not used in sync folders for the same reason: their loose objects, packs and ref files are written non-atomically and a sync client can upload a half-written state. Only `skill.json` is replaced in place, with an etag-conditional write, exactly as today.

### Receiving

1. Read the pointer and the requested version's manifest and `snapshot.zip` through the provider.
2. Verify `bundle_sha256` and `files_digest` as `receiver._fetch` does today. The user approves the digest.
3. If git is available, verify `history.bundle` (or fetch the GitHub tag) into a temporary repository and require that the commit named in the manifest has a tree whose digest equals `files_digest`. The history is then stored for later "what changed" views.
4. Install from the snapshot through `installer.install_skill_md`. Install behaviour, the cross-process install lock and the collision check are unchanged.

### Git hardening

Every git invocation runs with `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` pointed at an empty file, `core.hooksPath` set to an empty directory, `protocol.file.allow=never`, `transfer.fsckObjects=true`, submodules and LFS disabled, and a timeout. Nothing from a fetched repository is ever checked out into an executable location; only the verified snapshot is installed. Untrusted bundles are checked with `git bundle verify` before any fetch.

### Git not installed

At startup the sharing layer runs `git --version` once and records the result.

- Receiving works without git. The receiver installs the pinned `snapshot.zip`, and the review card omits history and "what changed".
- Publishing requires git. The Share action shows "Publishing needs Git. Install Git for Windows to share skills." with a link to the installer. Nothing is published and no fallback to the old folder-number scheme is used.
- History views are hidden for skills whose history was not fetched.

## Layer 3: ownership

The owner of a shared skill is the provider's stable account identifier:

| Provider     | Owner id                                        |
| ------------ | ----------------------------------------------- |
| GitHub       | Numeric user or organisation id (not the login) |
| OneDrive     | Entra object id plus tenant id                  |
| Google Drive | Permission id of the owning account             |

`skill.json` records `owner: {kind, id}`. The first install pins that owner id in the installed skill's share state. An update is accepted only when the new artifact's owner id equals the pinned id; a different owner is treated as a new, unrelated skill and shown as a collision. Display names and git author names are cosmetic and are never used for trust decisions. A rename, login change or folder move does not change ownership.

## Layer 4: audience

`Audience` is provider-neutral and always read back from the provider, never trusted from the manifest:

```text
Audience { scope: "private" | "people" | "organization" | "public", people: [Identity] }
```

| Scope          | GitHub                                      | OneDrive                      | Google Drive                  |
| -------------- | ------------------------------------------- | ----------------------------- | ----------------------------- |
| `private`      | Private repository, owner only              | Folder not shared             | Folder not shared             |
| `people`       | Private repository with named collaborators | `grant_read` to listed emails | Reader permission per account |
| `organization` | Private repository visible to an org        | Tenant-scoped link            | Domain-scoped permission      |
| `public`       | Public repository                           | Anonymous link                | Anyone-with-link              |

The Share dialog shows the audience the provider reports after publishing, so what the user sees is what the provider enforces.

## Layer 5: publishing policy

Policy is a small admin-managed document, read the same way as `sandbox-policy.json`, and evaluated in two places with the same function:

```text
SharingPolicy {
  allowed_providers:   ["github", "onedrive", "gdrive"]   which kinds may be used
  max_audience:        "private" | "people" | "organization" | "public"
  allowed_owners:      optional list of owner ids installs are limited to
  require_git:         true                                 publishing needs git history (default)
}
```

- **Before publish:** the publisher refuses a provider not in `allowed_providers` and an audience wider than `max_audience`.
- **Before install:** the receiver refuses a skill from a provider not in `allowed_providers` or an owner not in `allowed_owners` when that list is set.

With no policy file, all providers are allowed, `max_audience` is `organization`, and `public` sharing is off. Policy never changes how a skill is sandboxed; installed shared skills go through the same marketplace skill controls as any other.

## Provider selection

GitHub is used when the user has a signed-in GitHub identity and policy allows it. Otherwise AI Gator offers the signed-in Microsoft account (OneDrive) and then Google. The user can switch provider per share in the Share dialog. A skill published through one provider is not silently moved to another; republishing to a new provider creates a new share link and leaves the old one untouched.

## Migration from the current layout

1. Introduce `StorageProvider` and adapt `GraphSharingProvider` and the test `FakeProvider` to it with no behaviour change.
2. Add the legacy link parser and a reader for existing `vN/bundle.zip` folders so every share already sent keeps working.
3. Add `SkillRepository` and the git-availability check; make publishing write the new layout (`snapshot.zip`, `history.bundle`, commit in the manifest) to OneDrive.
4. Add the GitHub provider and make it the default; add the Google Drive provider.
5. Add `SharingPolicy` evaluation to the publisher and receiver.

Each step is its own change set with the existing share tests passing before the next begins.

## Tests

- Provider contract suite run against `FakeProvider` and each real provider's adapter with recorded responses: create, read, create-conflict, replace with a stale etag, audience round trip.
- Publishing writes only immutable files plus the etag-conditional pointer in a sync-folder provider; a test fails if any other existing file is modified.
- Round trip: publish, receive with git, receive without git; both install identical bytes.
- A tampered `history.bundle`, a commit whose tree digest differs from `files_digest`, and a bundle with hooks or submodules are all rejected or ignored without executing anything.
- Update from a different owner id with the same skill name is a collision, not an update.
- Policy: disallowed provider and over-wide audience are refused at publish; disallowed provider and owner are refused at install.
- Git missing: publish is blocked with the install prompt, receive still installs.
- Legacy OneDrive links and `vN/bundle.zip` folders still install.

## Out of scope

Pull requests, forks and merge workflows between sharers; sharing outside the three providers; signing commits or bundles; changing how installed shared skills are sandboxed (see the marketplace skill controls design).
