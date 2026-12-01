"""Which provider a share goes to. The audience comes first; the provider follows from who has to open the skill."""

from . import policy as sharing_policy
from .errors import ShareError

_GITHUB_PEOPLE_NOTICE = "Each person needs a GitHub account and will be emailed an invitation by GitHub."
_NONE_SIGNED_IN = "Sign in to GitHub or Microsoft 365 first, then share again."


def _is_email(who: str) -> bool:
    return "@" in who


def choose_provider(
    scope: str,
    *,
    people: tuple[str, ...] | list[str] = (),
    org: str | None = None,
    signed_in: dict[str, bool],
    prefer: str | None = None,
    policy: "sharing_policy.SharingPolicy | None" = None,
) -> dict:
    """Returns {"kind", "reason", "notice"}. `signed_in` says which providers the sender has an identity for.

    Raises ShareError when no allowed provider can carry the audience. `prefer` is the user's own switch.
    """
    policy = policy or sharing_policy.load_policy()
    if not policy.allows_audience(scope):
        raise ShareError("policy_blocked", "Your organization's policy does not allow sharing a skill with that audience.")
    candidates = [k for k in sharing_policy.PROVIDERS if policy.allows_provider(k) and signed_in.get(k)]
    if not candidates:
        if any(signed_in.get(k) for k in sharing_policy.PROVIDERS):
            raise ShareError("policy_blocked", "Your organization's policy does not allow sharing skills through the services you are signed in to.")
        raise ShareError("forbidden", _NONE_SIGNED_IN)

    people = [p for p in people if p]
    has_email = any(_is_email(p) for p in people)
    github_ok = "github" in candidates
    onedrive_ok = "onedrive" in candidates

    if scope == "public":
        if not github_ok:
            raise ShareError("forbidden", "Sharing with anyone needs GitHub. Sign in to GitHub and allow it in your organization's policy.")
        kind, reason = "github", "Only GitHub can share a skill with anyone."
    elif scope == "organization":
        if github_ok and org:
            kind, reason = "github", f"The skill will live in a repository owned by {org}."
        elif onedrive_ok:
            kind, reason = "onedrive", "Your organization's members already have Microsoft accounts."
        else:
            raise ShareError("forbidden", "Sharing with an organization needs OneDrive, or a GitHub organization you can create repositories in.")
    elif scope == "people" and has_email:
        if onedrive_ok:
            kind, reason = "onedrive", "People given by email already have Microsoft accounts. GitHub does not match emails to accounts."
        else:
            kind, reason = "github", "OneDrive is not available."
    else:
        kind, reason = ("github", "You are signed in to GitHub.") if github_ok else ("onedrive", "You are not signed in to GitHub.")

    if prefer and prefer in candidates and prefer != kind:
        kind, reason = prefer, "You chose this."
    notice = _GITHUB_PEOPLE_NOTICE if kind == "github" and has_email else None
    return {"kind": kind, "reason": reason, "notice": notice}
