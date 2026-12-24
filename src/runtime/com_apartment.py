"""Load comtypes without leaving COM initialized on the caller's thread.

The first import of comtypes initializes COM on its thread and never undoes
that. A pool thread would stay a single-threaded apartment, and later work on it
could not choose another one. A short-lived thread takes the first import instead.
Every user then prepares and releases COM for its own thread.
"""

from __future__ import annotations

import importlib
import sys
import threading
from contextlib import suppress
from types import ModuleType

_RPC_E_CHANGED_MODE = 0x80010106
_import_lock = threading.Lock()


def _first_import() -> None:
    # The caller repeats a failing import and reports the reason.
    with suppress(Exception):
        importlib.import_module("comtypes").CoUninitialize()


def load_comtypes() -> ModuleType:
    with _import_lock:
        if "comtypes" not in sys.modules:
            thread = threading.Thread(target=_first_import, name="comtypes-import")
            thread.start()
            thread.join()
    import comtypes

    return comtypes


def is_apartment_conflict(error: OSError) -> bool:
    """Whether COM already runs in another apartment type on this thread."""
    code = getattr(error, "winerror", None)
    return code is not None and code & 0xFFFFFFFF == _RPC_E_CHANGED_MODE
