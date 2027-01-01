"""Says what happened to a saved file: refused by OneDrive, or saved here and not uploaded."""

from __future__ import annotations

import asyncio
import logging
import os
import time

from skills._files.errors import may_have_happened

_log = logging.getLogger(__name__)

WAIT_SECONDS = 20
_UPLOADED = {1, 2, 3}  # System.StorageProviderState: online only, in sync, always available
_PATH_KEYS = ("file_path", "path", "output_path")


class SaveRefused(RuntimeError):
    """OneDrive did not take a save. `sent` means the file's bytes had already gone up."""

    def __init__(self, name: str, status: int, sent: bool = False):
        if status == 423:
            self.reason = f"Not saved: {name} is open somewhere. Close it and run this again."
            message = (
                f"{name} is open somewhere (PowerPoint, Word, a browser or Teams), so OneDrive refused the "
                "save. Nothing changed in OneDrive. Tell the user to close it and try again."
            )
        elif sent and may_have_happened(status):
            self.reason = f"Not confirmed: check {name}, OneDrive did not confirm the save."
            message = f"OneDrive did not confirm the save of {name}. It may or may not have changed. Check the file."
        else:
            self.reason = f"Not saved: OneDrive refused {name} (error {status})."
            message = f"{self.reason} Nothing changed in OneDrive."
        super().__init__(message)
        self.unconfirmed = sent and status != 423 and may_have_happened(status)


def failed_result(exc: Exception, what: str) -> dict:
    """The tool result for a failed OneDrive read or save."""
    if isinstance(exc, SaveRefused):
        return {"error": str(exc), "not_saved": exc.reason, **({"ambiguous": True} if exc.unconfirmed else {})}
    return {"error": f"{what}: {exc}"}


def _provider_state(path: str) -> int | None:
    """What Windows reports for a cloud-synced file; None for any other file."""
    try:
        import pythoncom
        from win32com.propsys import propsys
    except ImportError:
        return None
    try:
        pythoncom.CoInitialize()
        try:
            key = propsys.PSGetPropertyKeyFromName("System.StorageProviderState")
            return propsys.SHGetPropertyStoreFromParsingName(path).GetValue(key).GetValue() or None
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        _log.warning("could not read the upload state of %s", path, exc_info=True)
        return None


def started() -> float:
    return time.time()


def _written_since(path: str, since: float) -> bool:
    try:
        return os.path.getmtime(path) >= since - 2
    except OSError:
        return False


async def confirm_upload(result, inputs: dict, since: float):
    """After a tool wrote a synced file, wait for the upload and say so when it does not happen."""
    if not isinstance(result, dict) or result.get("error"):
        return result
    path = next((inputs[k] for k in _PATH_KEYS if isinstance(inputs.get(k), str)), "")
    if not os.path.isabs(path) or not _written_since(path, since):
        return result
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        state = await asyncio.to_thread(_provider_state, path)
        if state is None:
            return result
        if state in _UPLOADED or time.monotonic() >= deadline:
            break
        await asyncio.sleep(1)
    upload = {"file": os.path.normcase(os.path.abspath(path)), "confirmed": state in _UPLOADED}
    if not upload["confirmed"]:
        name = os.path.basename(path)
        upload["reason"] = f"Saved on this computer only: OneDrive has not uploaded {name}."
        result["warning"] = (
            f"{upload['reason']} Others and the web copy still see the old version. It may be open somewhere "
            "else, or sync may be paused. Tell the user this; do not say OneDrive is updated."
        )
    result["upload"] = upload
    return result
