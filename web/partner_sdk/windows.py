"""Win32 helpers: find the host app's window and report its position for docking."""

from __future__ import annotations

import sys

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_PER_MONITOR_AWARE_V2 = -4


class _RealWin32:
    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ct = ctypes
        self._wt = wintypes
        self._user32 = ctypes.windll.user32
        self._dwm = ctypes.windll.dwmapi
        u = self._user32
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        self._dwm.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]

    def foreground(self) -> int:
        return self._user32.GetForegroundWindow() or 0

    def pid(self, hwnd: int) -> int:
        pid = self._wt.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return pid.value

    def alive(self, hwnd: int) -> bool:
        return bool(self._user32.IsWindow(hwnd))

    def minimized(self, hwnd: int) -> bool:
        return bool(self._user32.IsIconic(hwnd))

    def rect(self, hwnd: int):
        prev = self._user32.SetThreadDpiAwarenessContext(self._ct.c_void_p(_PER_MONITOR_AWARE_V2))
        try:
            r = self._wt.RECT()
            hr = self._dwm.DwmGetWindowAttribute(
                hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, self._ct.byref(r), self._ct.sizeof(r)
            )
            if hr != 0:
                self._user32.GetWindowRect(hwnd, self._ct.byref(r))
            return (r.left, r.top, r.right, r.bottom)
        finally:
            if prev:
                self._user32.SetThreadDpiAwarenessContext(self._ct.c_void_p(prev))


_api = None


def _default_api():
    global _api
    if _api is None and sys.platform == "win32":
        _api = _RealWin32()
    return _api


def capture_foreground(exclude_pids: set[int], api=None) -> int | None:
    api = api or _default_api()
    if api is None:
        return None
    hwnd = api.foreground()
    if not hwnd or api.pid(hwnd) in exclude_pids:
        return None
    return hwnd


def host_state(hwnd: int, api=None) -> dict:
    api = api or _default_api()
    if api is None or not api.alive(hwnd):
        return {"alive": False, "minimized": False, "rect": None}
    if api.minimized(hwnd):
        return {"alive": True, "minimized": True, "rect": None}
    left, top, right, bottom = api.rect(hwnd)
    return {
        "alive": True,
        "minimized": False,
        "rect": {"left": left, "top": top, "right": right, "bottom": bottom},
    }
