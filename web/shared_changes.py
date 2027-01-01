"""Changes other people can see, made by a background run, are saved for the user to approve
(see task_approvals): uploads into a folder that is not the user's own, team notebooks, shared decks
and text files in a team folder that OneDrive syncs to this computer.
So is any upload of a file the run would have to ask to read, since it has nobody to ask.
Downloading onto, or recalculating, a file in a team folder cannot be shown, so the run reports it instead.

The card shows what would be written and where. It runs only if what it changes is still as shown.
A move or copy inside a shared drive is saved by task_approvals as a copy, like any other file move.
"""

import asyncio
import collections
import contextlib
import difflib
import hashlib
import inspect
import json
import logging
import os
import shutil
import tempfile
import weakref
from pathlib import Path
from urllib.parse import quote, unquote

import page_approvals
import task_approvals
from permissions import actions
from sandbox.paths import PathNotGrantable, normalize_grant_paths
from skills._files import local_access

_log = logging.getLogger(__name__)

_NOTEBOOK_TOOLS = frozenset({
    "create_onenote_notebook", "create_onenote_section", "create_onenote_page", "update_onenote_page",
})
_DECK_TOOLS = frozenset({
    "update_pptx", "pptx_write_table_cell", "pptx_add_table_row", "pptx_replace_picture", "pptx_add_autoshape",
    "pptx_set_shape", "pptx_add_hyperlink", "pptx_apply_theme",
})
_FILE_TOOLS = _DECK_TOOLS | {"update_docx"}  # every tool that writes a OneDrive file back
TEXT_TOOLS = frozenset({"write_file", "edit_file", "append_file"})
_NEW_OFFICE_TOOLS = frozenset({"create_pptx", "create_docx", "create_excel"})
TOOLS = _NOTEBOOK_TOOLS | _FILE_TOOLS | TEXT_TOOLS | {"file_upload"}
# Tools that change a local file and have no card: the argument that names the file.
_LOCAL_WRITERS = {"download_onedrive_file": "local_path", "recalc_excel": "file_path"}
# Where OneDrive on a Mac keeps team folders. There is no registry to ask there.
_MAC_TEAM_FOLDER = "/library/cloudstorage/onedrive-sharedlibraries"
_SYNC_KEY = r"Software\SyncEngines\Providers\OneDrive"
# The Office app each tool edits when its target is the file open there.
_OPEN_APPS = {**dict.fromkeys(_DECK_TOOLS, ("ppt", "presentation")),
              "update_docx": ("word", "document"), "update_excel": ("excel", "workbook")}
_TRANSFERS = frozenset({"file_transfer", "move_onedrive_file", "copy_onedrive_file"})
_ONENOTE_SCRIPTS = Path(__file__).parent / "skills" / "m365-onenote" / "scripts"
_ONEDRIVE_SCRIPTS = Path(__file__).parent / "skills" / "m365-onedrive" / "scripts"
_UNDESCRIBED = (None, None)
_writing: weakref.WeakValueDictionary = weakref.WeakValueDictionary()  # (drive, item) -> asyncio.Lock
_NOT_THERE_YET = {"op": "context", "text": "A cell the table does not have yet"}


def _client(scripts: Path):
    from skills._m365.helpers import get_skill_client

    return get_skill_client(scripts)


def _provider():
    from skills.onedrive.tools import _od_provider

    return _od_provider()


def _note_own_drive() -> None:
    own = _provider().own_drive_id()
    if isinstance(own, str) and own:
        actions.note_own_drive(own)


def _item_id(inputs: dict) -> str:
    """The OneDrive item a file edit targets, or "" for a file on this computer or the open one."""
    from skills.ppt.tools import _is_onedrive_ref, _parse_onedrive_ref

    ref = str(inputs.get("file_path") or "open")
    return _parse_onedrive_ref(ref) if _is_onedrive_ref(ref) else ""


def _open_file_address(tool: str, ref: str) -> str:
    """Where the file open in Office lives, or "" when there is none to change."""
    try:
        import pythoncom
    except ImportError:
        return ""
    from skills import _office_com

    app_name, kind = _OPEN_APPS[tool]
    pythoncom.CoInitialize()
    try:
        app, error = getattr(_office_com, f"get_{app_name}_app")()
        if error:
            return ""
        opened, error = getattr(_office_com, f"get_{app_name}_{kind}")(app, ref)
        address = "" if error else str(opened.FullName)
        app = opened = None  # let go before COM is torn down
        return address
    finally:
        pythoncom.CoUninitialize()


def _is_shared_address(address: str) -> bool:
    """True for a web address outside the user's own OneDrive."""
    if not _is_web(address) or address.lower().startswith("https://d.docs.live.net/"):  # a personal OneDrive
        return False
    own = _client(_ONEDRIVE_SCRIPTS).get("/me/drive", params={"$select": "webUrl"}).get("webUrl") or ""
    return not (own and unquote(address).lower().startswith(unquote(own).rstrip("/").lower() + "/"))


def _is_web(ref: str) -> bool:
    return ref.lower().startswith(("http://", "https://"))


def _sync_mounts() -> list[tuple[str, str]]:
    """(folder, web address) of everything OneDrive keeps in sync on this computer."""
    try:
        import winreg

        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SYNC_KEY)
    except (ImportError, FileNotFoundError):
        return []
    mounts = []
    with root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key, contextlib.suppress(FileNotFoundError):
                mounts.append((winreg.QueryValueEx(key, "MountPoint")[0],
                               winreg.QueryValueEx(key, "UrlNamespace")[0]))
    return mounts


def _web_address(path: str) -> str:
    """Where OneDrive syncs a local file to, or "" when it does not."""
    place = _sync_place(path)
    return place[0].rstrip("/") + "/" + quote("/".join(place[1])) if place else ""


def _sync_place(path: str) -> tuple[str, list[str]] | None:
    """(web address of the synced folder, names below it) of a local file, or None. The innermost folder counts:
    a team library is often synced inside the user's own OneDrive folder. Folders are compared as folders,
    not as text, since one file can be spelled many ways (long-path prefix, network share of this computer)."""
    if not path:
        return None
    mounts = []
    for folder, url in _sync_mounts():
        with contextlib.suppress(OSError):
            mounts.append((os.stat(folder), url))
    current, below = os.path.realpath(path), []
    while mounts and os.path.dirname(current) != current:
        below.insert(0, os.path.basename(current))
        current = os.path.dirname(current)
        try:
            here = os.stat(current)
        except OSError:  # a folder the change would create
            continue
        for root, url in mounts:
            if os.path.samestat(here, root):
                return url, below
    return None


def _is_shared(ref: str) -> bool:
    """True for a file, named by web address or local path, that other people see."""
    if _is_web(ref):
        return _is_shared_address(ref)
    if ref and _MAC_TEAM_FOLDER in os.path.realpath(ref).replace(os.sep, "/").lower():
        return True
    return _is_shared_address(_web_address(ref))


def _address(ref: str) -> str:
    """One comparable form of a file, whether it is named by web address or local path."""
    if not _is_web(ref):
        ref = _web_address(ref) or ref
    return unquote(ref).replace("\\", "/").lower()


def _redirect_target(ref: str) -> str:
    """The file a run named by web address or local path, for same_file. A synced path gives only the two ends
    of the web address: OneDrive records the usual library as "Documents", not "Shared Documents", and leaves
    out any folder the sync is limited to."""
    place = None if _is_web(ref) else _sync_place(ref)
    if not place:
        return _address(ref)
    site = _address(place[0]).rstrip("/").rsplit("/", 1)[0]
    return f"{site}/*/{'/'.join(place[1])}".lower()  # "*" cannot be in a file name


def same_file(target: str, address: str) -> bool:
    site, _, below = target.partition("/*/")
    if not below:
        return target == address
    return address.startswith(site + "/") and address.endswith("/" + below)


def _open_address(tool: str, ref: str) -> str:
    """The address of the document open in Office, or "" when it cannot be read."""
    try:
        return _address(_open_file_address(tool, ref))
    except Exception:
        return ""


def _item_address(item: dict) -> str:
    """The direct web address of a OneDrive file, in the form Office reports for an open one."""
    try:
        url = _client(_ONEDRIVE_SCRIPTS).get(
            f"/drives/{quote(item['drive_id'], safe='')}/items/{quote(item['id'], safe='')}",
            params={"$select": "webDavUrl"},
        ).get("webDavUrl")
    except Exception:
        _log.warning("could not read the address of a saved file", exc_info=True)
        return ""
    return _address(url) if url else ""


def wrote_something(result) -> bool:
    """True when any part of a tool's answer says a change was made."""
    result = result if isinstance(result, dict) else {}
    parts = [result, *(result.get("results") or [])]
    return any(part.get("ok") or part.get("updated") for part in parts if isinstance(part, dict))


def in_own_drive(item_id: str) -> bool:
    try:
        _client(_ONEDRIVE_SCRIPTS).get(f"/me/drive/items/{quote(item_id, safe='')}", params={"$select": "id"})
        return True
    except Exception:
        return False


def needs_approval(tool: str, inputs: dict) -> bool:
    """True when this call would change something other people see. Not knowing whose it is counts. Never raises."""
    try:
        if tool in _NOTEBOOK_TOOLS:
            return bool(str(inputs.get("site_id") or "").strip())
        if tool == "update_docx" and inputs.get("action") == "introspect_table":  # only reads
            return False
        if tool in TEXT_TOOLS:
            return _is_shared(str(inputs.get("path") or ""))
        if tool in _LOCAL_WRITERS:
            path = str(inputs.get(_LOCAL_WRITERS[tool]) or "")
            return _is_shared(os.path.expanduser(path) if tool == "download_onedrive_file" else path)
        if tool in _NEW_OFFICE_TOOLS:
            return _is_shared(str(inputs.get("file_path") or ""))
        if tool in _OPEN_APPS:
            item = _item_id(inputs) if tool in _FILE_TOOLS else ""
            if item:
                return not in_own_drive(item)
            ref = str(inputs.get("file_path") or "open")
            return _is_shared(_open_file_address(tool, ref) if ref.startswith("open") else ref)
        if tool == "file_upload" or tool in _TRANSFERS:
            _note_own_drive()
            if tool == "file_upload":  # or reading the file would ask, and a background run has nobody to ask
                return (not actions._is_own_drive(inputs.get("dest_drive_id"))
                        or local_access.read_needs_approval(str(inputs.get("local_path") or "")))
            return actions.action_for_call(tool, inputs) != actions.WRITE_PRIVATE
        return False
    except Exception:
        _log.warning("could not tell who sees the %s call", tool, exc_info=True)
        return True


def prepare(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    """(card details, None) to save the call, (None, answer) to hand back to the model instead,
    or (None, None) when it cannot be saved. Never raises."""
    try:
        if tool == "file_upload":
            return _upload_card(inputs)
        if tool in _FILE_TOOLS:
            return _file_card(tool, inputs)
        if tool in TEXT_TOOLS:
            return _text_card(tool, inputs)
        return _notebook_card(tool, inputs)
    except Exception:
        _log.warning("could not describe the %s call", tool, exc_info=True)
        return _UNDESCRIBED


def _card(title: str, action: str, where: str, changes: list[dict], source: str, version: dict, **more) -> dict:
    shown = page_approvals._CHANGES_SHOWN
    return {
        "kind": "change",
        "title": title,
        "action": action,
        "where": task_approvals._plain(where),
        "changes": changes[:shown],
        "more_changes": max(0, len(changes) - shown),
        "links": [],
        "source": page_approvals._source_text(source),
        "link_name": "",
        "link_url": "",
        "source_version": version,
        **more,
    }


def _lines(op: str, text: str) -> list[dict]:
    return [{"op": op, "text": task_approvals._plain(line.strip())}
            for line in str(text or "").splitlines() if line.strip()]


def _digest(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _upload_card(inputs: dict) -> tuple[dict | None, dict | None]:
    from skills.onedrive.tools import _tool_get_onedrive_item

    local = str(inputs.get("local_path") or "")
    if not os.path.isfile(os.path.expanduser(local)):
        return None, {"error": f"Local file not found: {local}"}
    try:
        (path,) = normalize_grant_paths(local)
    except PathNotGrantable as exc:
        return None, {"error": f"{exc} Do not retry with this value."}
    name = str(inputs.get("name") or os.path.basename(path))
    if task_approvals.has_hidden_characters(name):
        return _UNDESCRIBED
    drive, folder_id = inputs["dest_drive_id"], inputs["dest_folder_id"]
    folder = _tool_get_onedrive_item(drive, folder_id)
    if folder.get("error") or not folder.get("name"):
        return _UNDESCRIBED
    folder_name = "the top folder" if folder["name"] == "root" else folder["name"]
    owner = task_approvals._owner_of(drive, folder_id)
    size = os.path.getsize(path)
    return _card(
        f"Upload {name}", "upload",
        f"to {folder_name}" + (f" in {owner}" if owner else " (Microsoft 365 did not say whose folder this is)"),
        [{"op": "add", "text": f"New file {name} ({max(1, round(size / 1024))} KB)"}],
        str(path), {"sha256": _digest(str(path))},
        link_name=task_approvals._plain(folder_name), link_url=folder.get("web_url", ""), upload_name=name,
        private=actions._is_own_drive(drive),
    ), None


def _text_lines(path: str, encoding: str) -> list[str]:
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return []
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace").splitlines()
    try:  # what the file is, not what the call says it is
        return data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return data.decode(encoding, errors="replace").splitlines()


_MATCH_LIMIT = 4_000_000  # pairs of equal lines: what line matching costs, about a second at this many


def _try_on_copy(tool: str, inputs: dict, path: str) -> tuple[str, list[dict]]:
    """(the tool's own error, the lines it would remove and add), so the card shows exactly what it does."""
    from skills.file_ops import tools as files

    handler = getattr(files, f"_tool_{tool}")
    accepted = inspect.signature(handler).parameters  # the app drops other arguments before the call
    encoding = inputs.get("encoding") or "utf-8"
    with tempfile.TemporaryDirectory() as scratch:
        copy = os.path.join(scratch, os.path.basename(path))
        if os.path.isfile(path):
            shutil.copyfile(path, copy)
        out = handler(**{**{k: v for k, v in inputs.items() if k in accepted}, "path": copy})
        if out.get("error"):
            return out["error"].replace(copy, path), []
        before, after = _text_lines(path, encoding), _text_lines(copy, encoding)
    # Set aside what both start and end with: comparing every line of a long file holds the app up.
    shortest, start, end = min(len(before), len(after)), 0, 0
    while start < shortest and before[start] == after[start]:
        start += 1
    while end < shortest - start and before[-1 - end] == after[-1 - end]:
        end += 1
    before, after = before[start : len(before) - end], after[start : len(after) - end]
    counts = collections.Counter(after)
    if sum(counts[line] for line in before) <= _MATCH_LIMIT:
        opcodes = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    else:  # too repetitive to match line by line: show the whole block removed, then added
        opcodes = [("replace", 0, len(before), 0, len(after))]
    changes: list[dict] = []
    for op, i1, i2, j1, j2 in opcodes:
        if op != "equal":
            changes += _lines("remove", "\n".join(before[i1:i2])) + _lines("add", "\n".join(after[j1:j2]))
    return "", changes


def _text_card(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    from skills.file_ops import tools as files

    path = str(inputs.get("path") or "")
    if files.is_secrets_path(path):
        return None, {"error": files.PROTECTED_MSG}
    path = os.path.realpath(path)
    name = os.path.basename(path)
    if task_approvals.has_hidden_characters(name):
        return _UNDESCRIBED
    existed = os.path.isfile(path)
    data = Path(path).read_bytes() if existed else b""
    binary = b"\0" in data and not data.startswith((b"\xff\xfe", b"\xfe\xff"))
    if binary or os.path.splitext(name)[1].lower() in files._NOT_TEXT:
        return None, {"error": f"{name} is not a text file, so the change cannot be shown for approval. "
                               "Change Office files with update_docx, update_excel or update_pptx."}
    digest = _digest(path) if existed else ""
    error, changes = _try_on_copy(tool, inputs, path)
    if error:
        return None, {"error": error}
    # A rewrite depends on the whole file, an edit on the lines it replaces, an append on neither.
    pinned = {"existed": existed}
    if tool == "write_file":
        pinned["sha256"] = digest
    elif tool == "edit_file":
        pinned["removes"] = _removed(changes)
    source = json.dumps(inputs, indent=2)
    if len(changes) > page_approvals._CHANGES_SHOWN and _removed(changes):
        source += "\n\nEvery line this removes:\n" + "\n".join(_removed(changes))
    return _card(
        f"{'Update' if existed else 'Create'} {name}", "update" if existed else "create",
        f"in the shared folder {os.path.basename(os.path.dirname(path))}",
        changes or [{"op": "context", "text": "Only spacing or blank lines change"}],
        source,
        {"name": name, "path": path, "address": _address(path), **pinned},
    ), None


def _field_lines(inputs: dict) -> list[dict]:
    return [{"op": "add", "text": task_approvals._plain(f"{key}: {value}")}
            for key, value in inputs.items()
            if key not in ("file_path", "operations", "slide_locator") and value not in (None, "", [])]


def _changes_of(tool: str, inputs: dict, item: dict) -> list[dict]:
    batched = "batch" in (inputs.get("update_type"), inputs.get("action"))
    operations = (inputs.get("operations") or []) if batched else [inputs]
    changes: list[dict] = []
    if tool == "update_pptx":
        from skills.ppt.tools import text_a_rewrite_removes

        overwritten = [""] * len(operations)
        if any((op.get("update_type") or "title") != "replace" for op in operations):
            overwritten = text_a_rewrite_removes(item["id"], item["drive_id"], operations)
        for op, old in zip(operations, overwritten):
            changes.append({"op": "context", "text": f"Slide {op.get('slide_number')}"})
            if op.get("update_type") == "replace":  # a rewrite replaces everything, whatever find_text says
                old = op.get("find_text")
            changes += _lines("remove", old) + _lines("add", op.get("new_text"))
        return changes
    if tool == "pptx_write_table_cell":
        from skills.ppt.tools import text_a_cell_write_removes

        old = text_a_cell_write_removes(item["id"], item["drive_id"], inputs)  # refuses a column that is not there
        if inputs.get("text") is not None:  # no text: only the look changes
            changes += [_NOT_THERE_YET] if old is None else _lines("remove", old)
    for op in operations:
        if op.get("slide_locator") is not None:
            changes.append({"op": "context", "text": task_approvals._plain(f"Slide {op['slide_locator']}")})
        if op.get("action") == "table_update":
            from skills.docx.tools import text_a_table_write_removes

            for old in text_a_table_write_removes(item["id"], op.get("table_index") or 0, op.get("cells") or []):
                changes += _lines("remove", old)
        if op.get("action") == "find_replace":
            changes += _lines("remove", op.get("find_text")) + _lines("add", op.get("replace_text"))
        else:
            changes += _field_lines(op)
    return changes


def _removed(changes: list[dict]) -> list[str]:
    return [change["text"] for change in changes if change["op"] == "remove"]


def _file_card(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    from skills.onedrive.tools import _try_direct_lookup_with_download_url

    ref = _item_id(inputs)
    if not ref:
        target = str(inputs.get("file_path") or "open")
        return None, {"error": "This file is shared with other people, and nobody is here to approve changing it. "
                               "Pass its OneDrive reference (onedrive://...) as file_path so the change can be "
                               "saved for approval.", "pass_reference": True,
                      "open_file": _open_address(tool, target) if target.startswith("open") else _redirect_target(target)}
    item = _try_direct_lookup_with_download_url(_client(_ONEDRIVE_SCRIPTS), ref, "")
    if not item or not item.get("drive_id"):
        return _UNDESCRIBED
    version = _provider().version({"drive_id": item["drive_id"], "item_id": item["id"]})
    if not version or version.get("missing"):
        return _UNDESCRIBED
    pinned = {}
    if tool == "pptx_replace_picture":
        picture = str(inputs.get("new_image_path") or "")
        if not os.path.isfile(picture):
            return None, {"error": f"Picture not found: {picture}"}
        pinned = {"image_sha256": _digest(picture)}
    try:
        changes = _changes_of(tool, inputs, item)
    except ValueError as exc:  # a slide or table that is not there: say that, it is not a refusal
        return None, {"error": str(exc)}
    if _NOT_THERE_YET not in changes:
        pinned["removes"] = _removed(changes)
    name = task_approvals._plain(item["name"])
    owner = task_approvals._owner_of(item["drive_id"], version.get("parent", ""))
    return _card(
        f"Update {name}", "update", f"in {owner}" if owner else "in a shared folder",
        changes, json.dumps(inputs, indent=2),
        {"drive_id": item["drive_id"], "item_id": item["id"], "name": item["name"],
         "address": _item_address(item), "content": version["content"], **pinned},
        link_name=name, link_url=item.get("web_url", ""),
    ), None


def _page(page_id: str, site_id: str) -> dict:
    from skills.onenote.tools import _eid, _onenote_root

    return _client(_ONENOTE_SCRIPTS).get(
        f"{_onenote_root(site_id)}/pages/{_eid(page_id)}", params={"$select": "title,lastModifiedDateTime,links"}
    )


def _page_html(page_id: str, site_id: str) -> str:
    from skills.onenote.tools import _fetch_page_html, _onenote_root

    return _fetch_page_html(_client(_ONENOTE_SCRIPTS), _onenote_root(site_id), page_id, include_ids=True)


def _site_name(site_id: str) -> str:
    with contextlib.suppress(Exception):
        name = _client(_ONENOTE_SCRIPTS).get(f"/sites/{quote(site_id, safe=',')}",
                                             params={"$select": "displayName"}).get("displayName")
        if name:
            return f"in the {name} site's notebook"
    return "in a team notebook"


def _rewrites(inputs: dict) -> bool:
    """True when the change depends on the page being as it was; adding to the top or bottom does not."""
    action, target = inputs.get("action") or "append", inputs.get("target") or "body"
    return action not in ("append", "prepend") or target != "body"


def _notebook_card(tool: str, inputs: dict) -> tuple[dict | None, dict | None]:
    from skills.onenote import page_edit

    where = _site_name(str(inputs["site_id"]))
    title = str(inputs.get("title") or inputs.get("name") or "")
    if task_approvals.has_hidden_characters(title):
        return _UNDESCRIBED
    html = bool(inputs.get("html"))
    text = str(inputs.get("body") or inputs.get("content") or "")
    added = page_approvals._lines(text) if html else text.splitlines()
    added = _lines("add", "\n".join(added))
    links = page_approvals._new_links("", text) if html else []
    if tool != "update_onenote_page":
        kind = tool.removeprefix("create_onenote_")
        return _card(
            f"Create {kind} {title}", "create", where, _lines("add", title) + added, text or title, {}, links=links,
        ), None

    page = _page(inputs["page_id"], inputs["site_id"])
    page_title = task_approvals._plain(page.get("title") or "a page")
    target = inputs.get("target") or "body"
    removed: list[dict] = []
    if inputs.get("action") == "replace":
        if target == "title":
            removed = _lines("remove", page_title)
        else:
            old = page_edit.element_html(_page_html(inputs["page_id"], inputs["site_id"]), target)
            if old is None:
                return None, {"error": "target_not_found", "hint": "Read the page again; element ids change."}
            removed = _lines("remove", "\n".join(page_approvals._lines(old)))
    return _card(
        f"Update {page_title}", "update", where, removed + added, text,
        {"modified": page.get("lastModifiedDateTime", "")} if _rewrites(inputs) else {},
        link_name=page_title, link_url=((page.get("links") or {}).get("oneNoteWebUrl") or {}).get("href", ""),
        links=links,
    ), None


def problem(row: dict) -> str:
    """Why a claimed change must not run. "" when what it changes is still what the user was shown."""
    details, inputs = json.loads(row["details"]), row["inputs"]
    saved = details["source_version"]
    changed = "{} has changed since Gator saved this request, so nothing was done."
    if row["tool"] == "file_upload":
        try:
            same = _digest(details["source"]) == saved["sha256"]
        except FileNotFoundError:
            return "The file on this computer is gone, so nothing was uploaded."
        except OSError as exc:
            raise task_approvals.SourceUnreadable() from exc
        return "" if same else changed.format("The file on this computer")
    if not saved:
        return ""
    if row["tool"] in TEXT_TOOLS:
        try:
            there = os.path.exists(saved["path"])
            if saved.get("existed") and not there:
                return "The file is gone or was renamed, so nothing was done."
            if "sha256" in saved and (_digest(saved["path"]) if there else "") != saved["sha256"]:
                return changed.format("The file")
            if "removes" in saved:
                error, changes = _try_on_copy(row["tool"], inputs, saved["path"])
                if error or _removed(changes) != saved["removes"]:
                    return "The file no longer holds what this request showed it would replace, so nothing was done."
        except OSError as exc:
            raise task_approvals.SourceUnreadable() from exc
        return ""
    if row["tool"] in _FILE_TOOLS:
        now = None
        with contextlib.suppress(Exception):
            now = _provider().version({"drive_id": saved["drive_id"], "item_id": saved["item_id"]})
        if now is None:
            raise task_approvals.SourceUnreadable()
        what = "The deck" if row["tool"] in _DECK_TOOLS else "The document"
        if now.get("content") != saved["content"]:
            return changed.format(what)
        # Moved on past the run's own writes: one of them may have rewritten what this one replaces.
        if saved.get("moved") and "removes" in saved:
            try:
                item = {"id": saved["item_id"], "drive_id": saved["drive_id"]}
                removes = _removed(_changes_of(row["tool"], inputs, item))
            except ValueError:
                removes = None
            except Exception as exc:
                raise task_approvals.SourceUnreadable() from exc
            if removes != saved["removes"]:
                return f"{what} no longer holds what this request showed it would replace, so nothing was done."
        if "image_sha256" not in saved:
            return ""
        try:
            same = _digest(inputs["new_image_path"]) == saved["image_sha256"]
        except FileNotFoundError:
            return "The picture on this computer is gone, so nothing was done."
        except OSError as exc:
            raise task_approvals.SourceUnreadable() from exc
        return "" if same else changed.format("The picture on this computer")
    try:
        page = _page(inputs["page_id"], inputs["site_id"])
    except Exception as exc:
        raise task_approvals.SourceUnreadable() from exc
    return "" if page.get("lastModifiedDateTime", "") == saved["modified"] else changed.format("The page")


def one_at_a_time(row: dict):
    """Two approved edits of one file written at once would each upload over the other."""
    saved = json.loads(row["details"]).get("source_version") or {}
    if row["tool"] in TEXT_TOOLS and "path" in saved:
        return _writing.setdefault(saved["path"], asyncio.Lock())
    if row["tool"] not in _FILE_TOOLS or "item_id" not in saved:
        return contextlib.nullcontext()
    return _writing.setdefault((saved["drive_id"], saved["item_id"]), asyncio.Lock())


async def follow_own_write(row: dict) -> None:
    """After one of a run's edits is written, its other edits of that file, saved against the same
    version, are pinned to the version it wrote. Anyone else's change still differs from that."""
    saved = json.loads(row["details"]).get("source_version") or {}
    if row["tool"] not in _FILE_TOOLS or "item_id" not in saved:
        return
    now = await asyncio.to_thread(_provider().version, {"drive_id": saved["drive_id"], "item_id": saved["item_id"]})
    if not now or now.get("missing"):
        return
    await task_approvals.repin(row["task_id"], saved, now["content"])


def upload(row: dict) -> dict:
    """Upload what the card showed. The click is the approval to read that file and write that folder."""
    details, inputs = json.loads(row["details"]), row["inputs"]
    out = _provider().upload(
        details["source"], {"drive_id": inputs["dest_drive_id"], "folder_id": inputs["dest_folder_id"]},
        details["upload_name"],
    )
    return out if out.get("error") else {**out, "url": out.get("web_url", "")}
