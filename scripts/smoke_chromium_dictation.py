"""Verify Live Mic against an isolated, headed Chromium on a disposable Windows runner.

A workstation needs SCRIBER_RUN_CHROMIUM_DICTATION_SMOKE=1 and five minutes
without user input. The previous clipboard is saved first and restored last.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import struct
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.measure_history_scroll_baseline import (  # noqa: E402
    CdpClient,
    connect_to_browser,
    find_free_port,
    resolve_browser_path,
    start_browser,
)
from scripts.process_utils import terminate_process  # noqa: E402
from src import injector  # noqa: E402
from src.runtime.dictation_target import DictationInsertion, DictationTarget, capture_dictation_target  # noqa: E402
from src.runtime.windows_clipboard_lease import WindowsClipboardLease  # noqa: E402
from src.runtime.windows_editor import editor_api, focused_control, window_class  # noqa: E402


def _set_foreground(hwnd: int | None) -> None:
    """A workstation can keep another window in front of a newly started browser."""
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user32.SetForegroundWindow.argtypes = user32.BringWindowToTop.argtypes = [wintypes.HWND]
    if not hwnd:
        return
    front = editor_api().GetForegroundWindow()
    thread = editor_api().GetWindowThreadProcessId(front, None) if front else 0
    own = kernel32.GetCurrentThreadId()
    attached = bool(thread and user32.AttachThreadInput(own, thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(own, thread, False)


def _browser_window(pid: int) -> int | None:
    user32 = ctypes.WinDLL("user32")
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _parameter):
        owner = wintypes.DWORD()
        editor_api().GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if (
            owner.value == pid
            and user32.IsWindowVisible(hwnd)
            and window_class(editor_api(), hwnd) == "Chrome_WidgetWin_1"
        ):
            found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else None


async def _select(cdp: CdpClient, pid: int, field: str) -> DictationTarget:
    await cdp.call("Page.bringToFront")
    window = _browser_window(pid)
    if window and editor_api().GetForegroundWindow() != window:
        _set_foreground(window)
    for _ in range(50):
        focused = await cdp.evaluate(
            f"""(() => {{
              const el = document.getElementById('{field}');
              el.focus();
              if (el.isContentEditable) getSelection().selectAllChildren(el);
              else el.select();
              return document.hasFocus() && document.activeElement === el;
            }})()"""
        )
        target = capture_dictation_target()
        if focused and target is not None and target.process_id == pid:
            api = editor_api()
            assert window_class(api, target.window_handle) == "Chrome_WidgetWin_1"
            control = focused_control(api, target.window_handle)
            if control is not None:
                print("Verified fixture focus", field, "root" if control[0] == target.window_handle else "child")
                return target
        await asyncio.sleep(0.1)
    raise AssertionError("The test browser did not acquire the foreground editor")


class _TestLease(WindowsClipboardLease):
    """Observe the kind of reader, never its HWND, PID or clipboard contents."""

    anonymous = False
    identified = False

    def _may_render(self, user32, reader, reader_pid):
        allowed = super()._may_render(user32, reader, reader_pid)
        if not reader:
            self.anonymous = True
            assert not allowed
        elif allowed:
            self.identified = True
        return allowed


async def _probe_guarded_paste(cdp: CdpClient, target: DictationTarget) -> None:
    snapshot = injector._windows_clipboard_snapshot()
    assert isinstance(snapshot, injector._ClipboardSnapshot)
    lease = _TestLease(
        "Clipboard probe",
        [(item.format_id, item.data) for item in snapshot.formats],
        target_process_id=target.process_id,
        expected_sequence=snapshot.sequence_number,
        restore_delay_ms=750,
        dictation=DictationInsertion(target),
    )
    assert lease.publish()
    try:
        assert lease.arm_dictation_paste()
        key = {"modifiers": 2, "windowsVirtualKeyCode": 86, "key": "v", "code": "KeyV"}
        for action in ("rawKeyDown", "keyUp"):
            await cdp.call("Input.dispatchKeyEvent", {"type": action, **key})
    finally:
        lease.finish(dispatched=True)
        assert await asyncio.to_thread(lease.wait, 3)
    print("Delayed read: anonymous=", lease.anonymous, "identified=", lease.identified, "restore=", lease.status)
    assert lease.status in {"consumerAcknowledged", "fallbackDelay"}
    if lease.anonymous and not lease.identified:
        assert not lease.wait_for_handoff()


def _seed_clipboard() -> dict[int, bytes]:
    # One opaque blue pixel in a 24-bit CF_DIB, including row padding.
    dib = struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 4, 0, 0, 0, 0) + b"\xff\0\0\0"
    original = {13: "Earlier copy\0".encode("utf-16-le"), 8: dib}
    snapshot = injector._ClipboardSnapshot(
        [injector._ClipboardFormatSnapshot(fmt, data) for fmt, data in original.items()]
    )
    assert injector._windows_clipboard_restore_snapshot(snapshot)
    return original


async def _check_editor(cdp: CdpClient, pid: int, field: str, *, fast: bool) -> None:
    text = "Grüße aus Köln – 42 😀"
    if field == "chat":
        text = "Köln, Öl und Grüße aus Bayern. " * 4 + text
    if field not in {"single", "composer"}:
        text += "\r\nZweite Zeile"
    expected = text.replace("\r\n", "\n" if fast else "\u2028")
    injector.Config.FAST_CLIPBOARD_PASTE = fast
    before = _seed_clipboard() if fast else {}
    guard = DictationInsertion(None)
    # Each delivery must change the field. Reusing the previous pass's text
    # could satisfy the value check before the browser applied the paste.
    await cdp.evaluate(
        f"""(() => {{
          const el = document.getElementById('{field}');
          if (el.isContentEditable) el.textContent = 'replace';
          else el.value = 'replace';
        }})()"""
    )
    target = await _select(cdp, pid, field)
    assert target.focus_handle
    guard.bind_stop(target)
    markers: list[str] = []
    await cdp.evaluate("window.firstEdit = window.lastEdit = window.pastes = window.edits = 0")
    ready_ms = time.time_ns() / 1e6
    delivered = await injector.inject_text_once_async(
        text, target_guard=guard, injection_method="auto", on_injection_marker=markers.append
    )
    assert delivered, (guard.reason, markers, getattr(injector._ACTIVE_CLIPBOARD_LEASE, "status", None))
    dispatch_ms = time.time_ns() / 1e6 - ready_ms
    expected_markers = ["injection_target_validated", "paste_requested", "paste"]
    if fast:
        expected_markers.insert(1, "clipboard_set")
    assert markers == expected_markers, markers
    assert guard.delivered and guard.reason is None
    if fast:
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert lease and await asyncio.to_thread(lease.wait, 1)
        assert lease.status == "fastPaste", lease.status
        injector._clear_clipboard_snapshot_cache()
        restored = injector._windows_clipboard_snapshot()
        assert isinstance(restored, injector._ClipboardSnapshot)
        formats = {item.format_id: item.data for item in restored.formats}
        assert all(formats[fmt].startswith(data) for fmt, data in before.items())
        print("Clipboard restored text and DIB after", round(time.time_ns() / 1e6 - ready_ms, 1), "ms")
    for _ in range(60):
        value = await cdp.evaluate(
            f"""(() => {{
              const el = document.getElementById('{field}');
              return el.isContentEditable ? el.{"innerText" if fast else "textContent"} : el.value;
            }})()"""
        )
        if value.replace("\xa0", " ") == expected:
            break
        await asyncio.sleep(0.05)
    else:
        counts = await cdp.evaluate("[window.pastes, window.edits, window.submits]")
        raise AssertionError(
            f"Native delivery failed in {field} ({fast=}, length={len(value)}, "
            f"unchanged={value == 'replace'}, stale={value == 'Earlier copy'}, paste/input/submit={counts})"
        )
    assert await cdp.evaluate("window.submits === 0")
    assert await cdp.evaluate("window.pastes") == int(fast)
    if fast:
        assert await cdp.evaluate("window.edits") == 1
    first, last = await cdp.evaluate("[window.firstEdit, window.lastEdit]")
    assert 0 < first <= last
    print("Verified exact editor text without submit:", field, "single paste" if fast else "direct")
    # Separate actual editor events from the Windows message acknowledgement.
    # Report timings without a brittle wall-clock threshold on shared runners.
    print(
        f"Ready to editor input ({len(expected)} chars): first={first - ready_ms:.1f} ms, "
        f"last={last - ready_ms:.1f} ms, dispatch={dispatch_ms:.1f} ms"
    )


def _seconds_without_input() -> float:
    class LastInput(ctypes.Structure):
        _fields_ = (("size", ctypes.c_uint), ("tick", ctypes.c_uint))

    info = LastInput(ctypes.sizeof(LastInput))
    assert ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    ctypes.windll.kernel32.GetTickCount.restype = ctypes.c_uint
    return ((ctypes.windll.kernel32.GetTickCount() - info.tick) & 0xFFFFFFFF) / 1000


async def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Requires Windows")
    if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted":
        await run_smoke()
        return
    if os.getenv("SCRIBER_RUN_CHROMIUM_DICTATION_SMOKE") != "1":
        raise RuntimeError("Set SCRIBER_RUN_CHROMIUM_DICTATION_SMOKE=1 to run on a workstation")
    if _seconds_without_input() < 300:
        raise RuntimeError("The workstation is in use; try again after five minutes without input")
    original = injector._windows_clipboard_snapshot()
    if not isinstance(original, injector._ClipboardSnapshot):
        raise RuntimeError("The current clipboard cannot be saved")
    foreground = editor_api().GetForegroundWindow()
    try:
        await run_smoke()
    finally:
        _set_foreground(foreground)
        assert injector._windows_clipboard_restore_snapshot(original, retries=100)


async def run_smoke() -> None:
    with tempfile.TemporaryDirectory(prefix="scriber-dictation-", ignore_cleanup_errors=True) as temp:
        port = find_free_port()
        browser = start_browser(resolve_browser_path(), port, Path(temp), headed=True)
        cdp = None
        try:
            cdp = await connect_to_browser(port, timeout_sec=45)
            print("Fixture browser:", (await cdp.call("Browser.getVersion"))["product"])
            await cdp.evaluate(
                """document.body.innerHTML = '<input id="probe"><input id="single" value="replace">'
                    + '<textarea id="multi">replace</textarea><div id="chat" contenteditable>replace</div>'
                    + '<div id="composer" contenteditable>replace</div>';
                   // Chat composers read the event data in a handler, often after other work.
                   document.getElementById('composer').addEventListener('paste', e => {
                     e.preventDefault();
                     e.clipboardData.getData('text/plain');
                     const until = performance.now() + 150;
                     while (performance.now() < until);
                     document.execCommand('insertText', false, e.clipboardData.getData('text/plain'));
                   });"""
            )
            await _probe_guarded_paste(cdp, await _select(cdp, browser.pid, "probe"))
            await cdp.evaluate(
                """window.pastes = 0; window.submits = 0;
                   document.addEventListener('input', () => {
                     window.edits++;
                     window.lastEdit = performance.timeOrigin + performance.now();
                     if (!window.firstEdit) window.firstEdit = window.lastEdit;
                   }, true);
                   document.addEventListener('paste', () => window.pastes++);
                   document.addEventListener('keydown', e => { if(e.key === 'Enter') window.submits++; });"""
            )
            for fast in (False, True):
                for field in ("single", "multi", "chat", *(("composer",) if fast else ())):
                    await _check_editor(cdp, browser.pid, field, fast=fast)
        finally:
            if cdp:
                await cdp.close()
            terminate_process(browser, timeout_sec=10.0)


if __name__ == "__main__":
    asyncio.run(main())
