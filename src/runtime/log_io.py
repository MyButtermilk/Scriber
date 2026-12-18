from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO


def open_log_reader(path: Path) -> BinaryIO:
    """Read a log without preventing Windows from rotating its generation."""
    if os.name != "nt":
        return path.open("rb")
    return _open_shared(path, append=False)


def open_log_appender(path: Path) -> BinaryIO:
    """Keep appends synchronous and allow other owners to rotate the file."""
    if os.name != "nt":
        return path.open("ab", buffering=0)
    return _open_shared(path, append=True)


def _open_shared(path: Path, *, append: bool) -> BinaryIO:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    # FILE_APPEND_DATA (no overwrite) or GENERIC_READ, share read/write/delete,
    # OPEN_ALWAYS or OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL.
    handle = create_file(str(path), 0x4 if append else 0x80000000, 0x7, None, 4 if append else 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        flags = os.O_WRONLY | os.O_APPEND if append else os.O_RDONLY
        descriptor = msvcrt.open_osfhandle(handle, flags | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        close_handle(handle)
        raise
    try:
        return os.fdopen(descriptor, "ab", buffering=0) if append else os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
