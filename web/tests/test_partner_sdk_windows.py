import sys

import pytest
from partner_sdk import windows


class FakeApi:
    def __init__(self, fg=100, pid=555, alive=True, minimized=False, rect=(10, 20, 810, 620)):
        self._fg, self._pid, self._alive, self._min, self._rect = fg, pid, alive, minimized, rect

    def foreground(self):
        return self._fg

    def pid(self, hwnd):
        return self._pid

    def alive(self, hwnd):
        return self._alive

    def minimized(self, hwnd):
        return self._min

    def rect(self, hwnd):
        return self._rect


def test_captures_the_foreground_window():
    assert windows.capture_foreground({1, 2}, api=FakeApi()) == 100


def test_ignores_our_own_processes():
    assert windows.capture_foreground({555}, api=FakeApi(pid=555)) is None


def test_no_foreground_window():
    assert windows.capture_foreground(set(), api=FakeApi(fg=0)) is None


def test_host_state_reports_the_rect():
    assert windows.host_state(100, api=FakeApi()) == {
        "alive": True,
        "minimized": False,
        "rect": {"left": 10, "top": 20, "right": 810, "bottom": 620},
    }


def test_host_state_minimized_has_no_rect():
    assert windows.host_state(100, api=FakeApi(minimized=True)) == {
        "alive": True,
        "minimized": True,
        "rect": None,
    }


def test_host_state_gone():
    assert windows.host_state(100, api=FakeApi(alive=False)) == {
        "alive": False,
        "minimized": False,
        "rect": None,
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_real_api_says_a_bogus_handle_is_gone():
    assert windows.host_state(1)["alive"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_rect_restores_the_thread_dpi_context():
    import ctypes

    user32 = ctypes.windll.user32
    user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetDesktopWindow.restype = ctypes.c_void_p

    original = user32.GetThreadDpiAwarenessContext()
    try:
        # DPI_AWARENESS_CONTEXT_UNAWARE: a known starting point that is not PER_MONITOR_AWARE_V2.
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-1))
        before = user32.GetThreadDpiAwarenessContext()
        windows._RealWin32().rect(user32.GetDesktopWindow())
        assert user32.GetThreadDpiAwarenessContext() == before
    finally:
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(original))
