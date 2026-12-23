"""Import ONNX Runtime without freezing the event loop.

ONNX Runtime looks for graphics adapters while its extension module is
initialized. A powered-down discrete GPU then has to wake up first, which takes
about half a second on a laptop with two GPUs. Python holds the GIL during
module initialization, so the backend answers no hotkey and no request
meanwhile, even when a worker thread does the import.

A DXGI call made through ctypes waits for the same wake-up with the GIL
released. The GPU powers down again within a second, so the import has to
follow at once.
"""

from __future__ import annotations

import contextlib
import ctypes
import importlib
import sys
import threading
import uuid
from typing import Any

_IID_IDXGI_FACTORY1 = uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387")
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800

_load_lock = threading.Lock()


def _wake_graphics_adapters() -> None:
    create = ctypes.WinDLL("dxgi.dll", winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32).CreateDXGIFactory1
    create.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    create.restype = ctypes.c_long
    factory = ctypes.c_void_p()
    if create(_IID_IDXGI_FACTORY1.bytes_le, ctypes.byref(factory)) < 0 or not factory:
        return
    # IUnknown::Release is the third entry of every COM method table.
    methods = ctypes.cast(factory, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(methods[2])(factory)


def load_onnxruntime() -> Any:
    """Return the ``onnxruntime`` module. The first call waits with the GIL released.

    Load it before the pipeline import, not beside it on a second thread. That
    froze the event loop for about a second when measured, presumably because
    both need the Windows loader lock.
    """

    with _load_lock:
        if sys.platform == "win32" and "onnxruntime" not in sys.modules:
            # ONNX Runtime copes with a missing or failing DXGI on its own.
            with contextlib.suppress(Exception):
                _wake_graphics_adapters()
        return importlib.import_module("onnxruntime")
