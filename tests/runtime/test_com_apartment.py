"""The first use of comtypes must not decide the COM apartment of its thread."""

import subprocess
import sys

import pytest

_PROBE = """
import ctypes, threading
from src.runtime.com_apartment import is_apartment_conflict, load_comtypes

results = []

def work():
    load_comtypes()
    results.append(ctypes.windll.ole32.CoInitializeEx(None, 0))
    try:
        load_comtypes().CoInitialize()
    except OSError as error:
        results.append(is_apartment_conflict(error))

worker = threading.Thread(target=work)
worker.start()
worker.join()
print(results)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="COM exists only on Windows")
def test_a_pool_thread_can_still_choose_its_apartment():
    # A fresh process, because this one may have imported comtypes already.
    result = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout.strip() == "[0, True]"
