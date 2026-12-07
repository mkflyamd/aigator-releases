"""Upgrading from the installer track to the tray track must not invalidate a stored host approval: the tray adopts
the consent key Electron already wrote (same DPAPI user) the first time it runs.

Electron protects that file with Chromium's OSCrypt, which calls CryptProtectData with an EMPTY entropy blob, while
secure_store's own blobs use a fixed entropy. So store_at must be able to unprotect either, or the adoption silently
fails and the tray invents a new key — every stored approval stops verifying.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "web"))

import secure_store


def _electron_shaped_blob(text: str) -> bytes:
    """DPAPI-protected exactly the way Electron's safeStorage is on Windows: no entropy, current user."""
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    crypt32.CryptProtectData.restype = wintypes.BOOL
    data = text.encode("utf-8")
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _Blob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob), "AI Gator", None, None, None, 0x1, ctypes.byref(out_blob))
    if not ok:
        raise OSError(ctypes.WinError())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def test_store_at_adopts_an_electron_shaped_blob(monkeypatch, tmp_path):
    if sys.platform != "win32":
        import pytest
        pytest.skip("DPAPI seeding is Windows-only")
    monkeypatch.setattr(secure_store, "_path", lambda name: tmp_path / (name.replace("/", "~") + ".bin"))
    monkeypatch.setattr(secure_store, "_ensure_root", lambda: tmp_path.mkdir(parents=True, exist_ok=True))
    key = "a" * 64
    src = tmp_path / "electron-key.bin"
    src.write_bytes(_electron_shaped_blob(key))
    assert secure_store.store_at("tray/consent-key", None, src) is True
    assert secure_store.get("tray/consent-key") == key


def test_store_at_reads_the_store_s_own_blobs_too(monkeypatch, tmp_path):
    if sys.platform != "win32":
        import pytest
        pytest.skip("DPAPI seeding is Windows-only")
    monkeypatch.setattr(secure_store, "_path", lambda name: tmp_path / (name.replace("/", "~") + ".bin"))
    monkeypatch.setattr(secure_store, "_ensure_root", lambda: tmp_path.mkdir(parents=True, exist_ok=True))
    key = "b" * 64
    src = tmp_path / "own.bin"
    src.write_bytes(secure_store._protect(key.encode()))
    assert secure_store.store_at("tray/consent-key", None, src) is True
    assert secure_store.get("tray/consent-key") == key


def test_store_at_is_false_and_silent_for_a_bad_file(monkeypatch, tmp_path):
    def _refuse(blob):
        raise ValueError("not a protected blob")

    monkeypatch.setattr(secure_store, "_unprotect", _refuse)
    monkeypatch.setattr(secure_store, "_use_dpapi", lambda: False)
    src = tmp_path / "garbage.bin"
    src.write_bytes(b"not a dpapi blob")
    assert secure_store.store_at("tray/consent-key", None, src) is False


def test_store_at_is_false_silent_for_a_missing_file(tmp_path):
    assert secure_store.store_at("tray/consent-key", None, tmp_path / "absent.bin") is False
