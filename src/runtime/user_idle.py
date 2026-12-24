"""How long the user has left keyboard and mouse alone."""

from __future__ import annotations

import ctypes
import sys


class _LastInputInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def seconds_since_input() -> float:
    """Return 0 where Windows cannot tell, so that callers keep waiting."""
    if sys.platform != "win32":
        return 0.0
    info = _LastInputInfo(cbSize=ctypes.sizeof(_LastInputInfo))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    # Both counters wrap after 49.7 days.
    return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000
