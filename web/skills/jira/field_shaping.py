"""Turn the model's `extra_fields` into the exact values Jira's editmeta says a field takes.

The model names a field the way the user did ("Additional comments") and gives a value the
way the user did ("Dec 31", "P1", "Wasim"). Jira wants a field id and a shape that depends on
the field's type. Everything here is driven by the issue's own editmeta, never by guessing.
"""
from __future__ import annotations

import datetime
import logging
import re
import urllib.parse
from typing import Any, Callable

_log = logging.getLogger(__name__)
_MAX_LISTED = 25
_CUSTOM_FIELD_ID = re.compile(r"^customfield_\d+$")
_SYSTEM_FIELD_IDS = {"assignee", "reporter", "priority", "labels", "components", "fixVersions", "versions", "duedate",
                     "environment", "parent", "description", "summary", "security", "timetracking"}
_CLOUD_ACCOUNT_ID = re.compile(r"^(?:[0-9a-f]{24}|\d+:[0-9a-f-]{36})$", re.IGNORECASE)
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y")
_RICH_SYSTEM_FIELDS = {"description", "environment"}


class FieldShapeError(ValueError):
    """The value or field cannot be sent as given; `available` lists what Jira would accept."""

    def __init__(self, message: str, available: list[str] | None = None):
        super().__init__(message)
        self.available = available or []


def _listed(names: list[str]) -> str:
    shown = ", ".join(names[:_MAX_LISTED])
    return shown + (f" (+{len(names) - _MAX_LISTED} more)" if len(names) > _MAX_LISTED else "")


def _label(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("name") or item.get("value") or item.get("id") or "")
    return str(item)


def resolve_field(key: str, fields_meta: dict, issue_key: str, *, creating: bool = False) -> str:
    """The editmeta id for a field named by id or by its human name; raises when it is not editable."""
    if key in fields_meta:
        return key
    wanted = key.strip().casefold()
    hits = [fid for fid, m in fields_meta.items() if str(m.get("name", "")).strip().casefold() == wanted]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise FieldShapeError(
            f"More than one editable field on {issue_key} is named '{key}' ({', '.join(hits)}). "
            "Pass the field id instead.", hits)
    names = sorted({str(m.get("name") or fid) for fid, m in fields_meta.items()})
    if creating:
        raise FieldShapeError(f"'{key}' is not a field Jira takes when creating {issue_key}. Fields: {_listed(names)}. "
                              "A field id (customfield_NNNNN) is sent as given.", names)
    raise FieldShapeError(
        f"'{key}' is not an editable field on {issue_key}: Jira's editmeta for this issue does not list it. "
        f"Editable fields: {_listed(names)}.", names)


def _match_allowed(value: Any, allowed: list, field_name: str) -> dict:
    """The allowed-value entry a typed value means, as {"id": ...}; raises with the real choices."""
    text = str(value.get("name") or value.get("value") or value.get("id") or "") if isinstance(value, dict) else str(value)
    wanted = text.strip().casefold()
    exact = [a for a in allowed if isinstance(a, dict)
             and wanted in {str(a.get(k, "")).strip().casefold() for k in ("id", "name", "value")}]
    if not exact:
        exact = [a for a in allowed if isinstance(a, dict) and wanted
                 and any(str(a.get(k, "")).strip().casefold().startswith(wanted) for k in ("name", "value"))]
    if len(exact) == 1 and exact[0].get("id") is not None:
        return {"id": str(exact[0]["id"])}
    choices = [_label(a) for a in allowed]
    if len(exact) > 1:
        raise FieldShapeError(
            f"'{text}' matches more than one choice for {field_name}: {_listed([_label(a) for a in exact])}.", choices)
    raise FieldShapeError(f"'{text}' is not an allowed value for {field_name}. Allowed: {_listed(choices)}.", choices)


def _shape_date(value: Any, field_name: str) -> str:
    text = str(value).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        raise FieldShapeError(f"'{text}' is not a date Jira accepts for {field_name}. Use YYYY-MM-DD.") from None


def _shape_datetime(value: Any, field_name: str) -> str:
    text = str(value).strip()
    try:
        moment = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise FieldShapeError(
            f"'{text}' is not a date and time Jira accepts for {field_name}. Use YYYY-MM-DDTHH:MM with a timezone, e.g. 2026-12-31T09:30-08:00 or 2026-12-31T17:30Z.") from None
    if moment.tzinfo is None:
        raise FieldShapeError(
            f"'{text}' has no timezone, so Gator cannot tell which moment {field_name} means. "
            "Ask the user for the timezone, then send e.g. 2026-12-31T09:30-08:00.")
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000%z")


def _shape_number(value: Any, field_name: str) -> int | float:
    try:
        number = float(str(value).replace(",", "").strip())
    except ValueError:
        raise FieldShapeError(f"'{value}' is not a number for {field_name}.") from None
    return int(number) if number.is_integer() else number


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _structured(value: Any) -> bool:
    return isinstance(value, dict) or (isinstance(value, list) and any(isinstance(v, dict) for v in value))


def shape_value(
    meta: dict,
    value: Any,
    *,
    is_cloud: bool,
    to_rich_text: Callable[[str], dict],
    find_user: Callable[[str], dict],
) -> tuple[Any, str]:
    """(value Jira accepts, text the approval card shows). Values already shaped for Jira pass through."""
    name = str(meta.get("name") or "this field")
    if value is None or _structured(value):
        return value, "" if value is None else str(value)
    schema = meta.get("schema") or {}
    kind = schema.get("type")
    custom = str(schema.get("custom") or "")
    allowed = meta.get("allowedValues") if isinstance(meta.get("allowedValues"), list) else None

    if kind == "string":
        rich = is_cloud and (custom.endswith(":textarea") or schema.get("system") in _RICH_SYSTEM_FIELDS)
        text = str(value)
        return (to_rich_text(text) if rich else text), text
    if kind == "number":
        number = _shape_number(value, name)
        return number, str(number)
    if kind == "date":
        day = _shape_date(value, name)
        return day, day
    if kind == "datetime":
        moment = _shape_datetime(value, name)
        return moment, moment
    if kind == "user":
        user = find_user(str(value))
        return user["field_value"], user["display"]
    if kind == "array":
        items = _as_list(value)
        item_kind = schema.get("items")
        if item_kind == "string" and not allowed:
            return [str(i) for i in items], ", ".join(str(i) for i in items)
        if item_kind == "user":
            users = [find_user(str(i)) for i in items]
            return [u["field_value"] for u in users], ", ".join(u["display"] for u in users)
        if allowed:
            matched = [_match_allowed(i, allowed, name) for i in items]
            return matched, ", ".join(_label(_find(allowed, m)) for m in matched)
        if item_kind == "option":
            return [{"value": str(i)} for i in items], ", ".join(str(i) for i in items)
        if item_kind in {"version", "component", "priority", "group", "project"}:
            return [{"name": str(i)} for i in items], ", ".join(str(i) for i in items)
        # json/number/any items (sprints, for one) take Jira's own ids: send numbers as numbers, anything else as given.
        passed = [int(i) if isinstance(i, str) and i.strip().isdigit() else i for i in items]
        return passed, ", ".join(str(i) for i in items)
    if kind == "option-with-child":
        parent, _, child = str(value).partition(">")
        shaped: dict = _match_allowed(parent, allowed, name) if allowed else {"value": parent.strip()}
        if child.strip():
            shaped["child"] = {"value": child.strip()}
        return shaped, str(value).strip()
    if allowed:
        match = _match_allowed(value, allowed, name)
        return match, _label(_find(allowed, match))
    if kind in {"priority", "resolution", "issuetype", "securitylevel", "version", "component"}:
        return {"name": str(value)}, str(value)
    if kind == "option":
        return {"value": str(value)}, str(value)
    return value, str(value)


def _find(allowed: list, match: dict) -> dict:
    return next((a for a in allowed if isinstance(a, dict) and str(a.get("id")) == match.get("id")), match)


def make_user_finder(search: Callable[[str], list], is_cloud: bool) -> Callable[[str], dict]:
    """Resolve a name, email or account id to the value a Jira user field takes."""

    def find(text: str) -> dict:
        wanted = text.strip()
        if is_cloud and _CLOUD_ACCOUNT_ID.match(wanted):
            return {"field_value": {"accountId": wanted}, "display": wanted}
        people = [u for u in (search(wanted) or []) if isinstance(u, dict)]
        folded = wanted.casefold()
        exact = [u for u in people if folded in {str(u.get("displayName", "")).casefold(),
                                                 str(u.get("emailAddress", "")).casefold(),
                                                 str(u.get("name", "")).casefold()}]
        pool = exact or people
        if len(pool) != 1:
            who = [f"{u.get('displayName', '?')}" + (f" <{u['emailAddress']}>" if u.get("emailAddress") else "")
                   for u in pool]
            if not pool:
                raise FieldShapeError(f"No Jira user matches '{wanted}'.")
            raise FieldShapeError(
                f"'{wanted}' matches more than one person: {_listed(who)}. Ask the user which one.", who)
        user = pool[0]
        ident = {"accountId": user.get("accountId")} if is_cloud else {"name": user.get("name")}
        return {"field_value": ident, "display": str(user.get("displayName") or wanted)}

    return find


def shape_extra_fields(
    extra: dict,
    editmeta: dict,
    issue_key: str,
    *,
    is_cloud: bool,
    to_rich_text: Callable[[str], dict],
    find_user: Callable[[str], dict],
) -> tuple[dict, dict, dict]:
    """(fields to send keyed by id, id -> field name, id -> text for the card). Raises FieldShapeError."""
    meta = editmeta.get("fields") if isinstance(editmeta, dict) else None
    if not isinstance(meta, dict):
        raise FieldShapeError(f"Jira returned no editable-field list for {issue_key}.")
    fields: dict = {}
    names: dict = {}
    shown: dict = {}
    for key, value in extra.items():
        fid = resolve_field(str(key), meta, issue_key)
        field_meta = meta[fid]
        operations = field_meta.get("operations")
        if isinstance(operations, list) and operations and "set" not in operations:
            raise FieldShapeError(
                f"'{field_meta.get('name') or key}' on {issue_key} cannot be replaced directly: "
                f"Jira only allows {', '.join(map(str, operations))} on it.")
        fields[fid], shown[fid] = shape_value(
            field_meta, value, is_cloud=is_cloud, to_rich_text=to_rich_text, find_user=find_user)
        names[fid] = str(field_meta.get("name") or fid)
    return fields, names, shown


def fetch_create_fields(get: Callable[[str], Any], project: str, issue_type: str) -> dict[str, dict]:
    """Field id -> create-meta entry (name, schema, allowedValues) for one issue type, or {} when the
    site cannot say. Tries the classic expand form, then the paginated per-issue-type form that
    Jira Cloud and Data Center 9 moved to."""
    quote = urllib.parse.quote
    wanted = issue_type.casefold()
    found: dict[str, dict] = {}
    try:
        data = get(f"issue/createmeta?projectKeys={quote(project)}&expand=projects.issuetypes.fields")
        for proj in data.get("projects", []):
            for itype in proj.get("issuetypes", []):
                if str(itype.get("name", "")).casefold() == wanted:
                    found.update(itype.get("fields") or {})
    except Exception as exc:
        _log.info("classic create-meta lookup failed: %s", exc)
    if found:
        return found
    types = get(f"issue/createmeta/{quote(project)}/issuetypes")
    listed = types.get("values") or types.get("issueTypes") or []
    type_id = next((t.get("id") for t in listed if str(t.get("name", "")).casefold() == wanted), None)
    if not type_id:
        return {}
    start = 0
    for _ in range(10):
        page = f"?startAt={start}" if start else ""
        data = get(f"issue/createmeta/{quote(project)}/issuetypes/{quote(str(type_id))}{page}")
        fields = data.get("values") or data.get("fields") or []
        if isinstance(fields, dict):
            return dict(fields)
        for fdata in fields:
            fid = fdata.get("fieldId") or fdata.get("key")
            if fid:
                found[fid] = fdata
        if data.get("isLast", True) or not fields:
            break
        start += len(fields)
    return found


def shape_create_fields(
    extra: dict,
    meta: dict[str, dict],
    where: str,
    *,
    is_cloud: bool,
    to_rich_text: Callable[[str], dict],
    find_user: Callable[[str], dict],
) -> tuple[dict, dict, dict]:
    """(fields to send keyed by id, id -> field name, id -> text for the card) for a new issue.

    A key the create screen does not list is sent as given when it is already a field id: Jira
    then says whether the screen takes it, and the approve step sets screen-refused fields after
    creating. A name Jira does not list is an error, never a guess."""
    fields: dict = {}
    names: dict = {}
    shown: dict = {}
    for key, value in extra.items():
        key = str(key)
        try:
            fid = resolve_field(key, meta, where, creating=True) if meta else None
            if fid is None:
                raise FieldShapeError(f"Jira returned no field list for {where}, so '{key}' cannot be resolved.")
        except FieldShapeError:
            if not (_CUSTOM_FIELD_ID.match(key) or key in _SYSTEM_FIELD_IDS):
                raise
            fields[key], shown[key] = value, "" if value is None else str(value)
            continue
        fields[fid], shown[fid] = shape_value(
            meta[fid], value, is_cloud=is_cloud, to_rich_text=to_rich_text, find_user=find_user)
        names[fid] = str(meta[fid].get("name") or fid)
    return fields, names, shown
