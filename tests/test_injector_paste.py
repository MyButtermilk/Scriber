import ctypes
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pipecat.frames.frames import EndFrame, TranscriptionFrame

from src.config import Config
from src.injector import (
    _CLIPBOARD_ACCESS_FAILED,
    InjectionTargetGuard,
    TextInjector,
    _ClipboardFormatSnapshot,
    _ClipboardSnapshot,
    _ForegroundTargetSnapshot,
    _paste_text,
    _windows_clipboard_format_is_restorable,
    _windows_clipboard_get_text,
    _windows_clipboard_restore_snapshot,
    _windows_clipboard_set_text,
    _windows_clipboard_snapshot,
)
from src.runtime.windows_editor import DirectInsertOutcome


@pytest.fixture(autouse=True)
def legacy_clipboard_path(monkeypatch):
    # These tests exercise legacy fallback seams. The opt-in real Win32 probe
    # and the lease tests exercise acknowledged restoration independently.
    monkeypatch.setattr(Config, "PASTE_ACKNOWLEDGED_RESTORE", False)
    # Auto mode probes native Office before the mocked clipboard. A real
    # focused Word or Outlook editor must never receive the test payload.
    monkeypatch.setattr("src.injector.try_insert_office_text", lambda *_a, **_kw: DirectInsertOutcome.UNAVAILABLE)
    monkeypatch.setattr("src.injector._send_paste_shortcut", MagicMock(side_effect=AssertionError("real Ctrl+V")))
    monkeypatch.setattr("src.injector._send_input_text", MagicMock(side_effect=AssertionError("real keystrokes")))
    monkeypatch.setattr("src.injector.keyboard", MagicMock())
    monkeypatch.setattr("src.injector.pyautogui", MagicMock())


def _snapshot() -> _ClipboardSnapshot:
    return _ClipboardSnapshot(
        formats=[_ClipboardFormatSnapshot(format_id=13, data=b"old\x00")],
        total_bytes=4,
    )


@pytest.mark.asyncio
async def test_paste_injection_uses_ctrl_v_and_restores_clipboard(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)

    injector = TextInjector(inject_immediately=False)
    frame = TranscriptionFrame(text="hello world", user_id="user", timestamp="now")

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()) as get_clip,
        patch("src.injector._windows_clipboard_set_text", return_value=True) as set_clip,
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 100]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
        patch("src.injector.keyboard") as mock_kb,
        patch("src.injector.time.sleep", return_value=None),
    ):
        mock_kb.press_and_release.return_value = None

        await injector.process_frame(frame, MagicMock())
        await injector.process_frame(EndFrame(), MagicMock())

    get_clip.assert_called_once()
    set_clip.assert_called_once_with("hello world ")
    restore_clip.assert_called_once()
    mock_kb.press_and_release.assert_called_once_with("ctrl+v")


def test_paste_text_refuses_to_overwrite_when_clipboard_snapshot_fails():
    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._windows_clipboard_snapshot", return_value=_CLIPBOARD_ACCESS_FAILED),
        patch("src.injector._windows_clipboard_set_text", return_value=True) as set_clip,
        patch("src.injector.keyboard") as mock_kb,
    ):
        mock_kb.press_and_release.return_value = None
        assert _paste_text("new text") is False

    set_clip.assert_not_called()
    mock_kb.press_and_release.assert_not_called()


def test_paste_text_emits_clipboard_and_paste_markers(monkeypatch):
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)
    markers: list[str] = []
    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True),
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 100]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True),
        patch("src.injector.keyboard") as mock_kb,
        patch("src.injector.time.sleep", return_value=None),
    ):
        mock_kb.press_and_release.return_value = None
        assert _paste_text("new text", on_marker=markers.append) is True

    assert markers == [
        "injection_target_validated",
        "clipboard_set",
        "paste_requested",
        "paste",
    ]
    mock_kb.press_and_release.assert_called_once_with("ctrl+v")


def test_paste_text_does_not_restore_when_clipboard_sequence_changes(monkeypatch):
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True),
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 101]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
        patch("src.injector.keyboard") as mock_kb,
        patch("src.injector.time.sleep", return_value=None),
    ):
        mock_kb.press_and_release.return_value = None
        assert _paste_text("new text") is True

    restore_clip.assert_not_called()


def test_paste_text_does_not_restore_when_clipboard_sequence_is_unavailable(monkeypatch):
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True),
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[None, None]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
        patch("src.injector.keyboard") as mock_kb,
        patch("src.injector.time.sleep", return_value=None),
    ):
        mock_kb.press_and_release.return_value = None
        assert _paste_text("new text") is True

    restore_clip.assert_not_called()


def test_paste_text_rechecks_target_title_before_ctrl_v(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)
    markers: list[str] = []

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch(
            "src.injector._active_window_title",
            side_effect=["Scriber Hot Path Text Target", "Codex"],
        ),
        patch("src.injector._get_pre_delay_for_window", return_value=0),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True) as set_clip,
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 100]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
        patch("src.injector.keyboard") as mock_kb,
    ):
        assert _paste_text("new text", on_marker=markers.append) is False

    assert markers == ["injection_target_validated", "clipboard_set"]
    set_clip.assert_called_once_with("new text")
    restore_clip.assert_called_once()
    mock_kb.press_and_release.assert_not_called()


def test_paste_text_rechecks_explicit_process_generation_after_ctrl_v(monkeypatch):
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)
    guard = InjectionTargetGuard(
        title="Scriber benchmark target",
        process_id=4123,
        process_creation_time_100ns=987654321,
    )
    markers: list[str] = []

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch(
            "src.injector._active_foreground_target_snapshot",
            side_effect=[
                _ForegroundTargetSnapshot(
                    guard.title,
                    guard.process_id,
                    guard.process_creation_time_100ns,
                    9001,
                ),
                _ForegroundTargetSnapshot(
                    guard.title,
                    guard.process_id,
                    guard.process_creation_time_100ns,
                    9001,
                ),
                _ForegroundTargetSnapshot(
                    "Scriber benchmark target *",
                    guard.process_id,
                    guard.process_creation_time_100ns + 1,
                    9001,
                ),
            ],
        ),
        patch("src.injector._get_pre_delay_for_window", return_value=0),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True),
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 100]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
        patch("src.injector.keyboard") as mock_kb,
    ):
        mock_kb.press_and_release.return_value = None
        assert (
            _paste_text(
                "new text",
                on_marker=markers.append,
                target_guard=guard,
            )
            is True
        )

    assert markers == [
        "injection_target_validated",
        "clipboard_set",
        "paste_requested",
        "paste",
        "target_changed_after_paste",
    ]
    mock_kb.press_and_release.assert_called_once_with("ctrl+v")
    restore_clip.assert_called_once()


def test_paste_text_never_retries_after_uncertain_keyboard_dispatch(monkeypatch):
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)
    markers: list[str] = []

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._get_pre_delay_for_window", return_value=0),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", return_value=True),
        patch("src.injector._windows_clipboard_sequence_number", side_effect=[100, 100]),
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True),
        patch("src.injector.keyboard") as mock_keyboard,
        patch("src.injector.pyautogui") as mock_pyautogui,
    ):
        mock_keyboard.press_and_release.side_effect = RuntimeError("partial dispatch")
        assert _paste_text("new text", on_marker=markers.append) is True

    assert markers == [
        "injection_target_validated",
        "clipboard_set",
        "paste_requested",
        "paste_dispatch_uncertain",
    ]
    mock_keyboard.press_and_release.assert_called_once_with("ctrl+v")
    mock_pyautogui.hotkey.assert_not_called()


def test_paste_text_restores_previous_text_when_set_fails():
    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._windows_clipboard_snapshot", return_value=_snapshot()),
        patch("src.injector._windows_clipboard_set_text", side_effect=[False, True]) as set_clip,
        patch("src.injector._windows_clipboard_restore_snapshot", return_value=True) as restore_clip,
    ):
        assert _paste_text("new text") is False

    set_clip.assert_called_once_with("new text")
    restore_clip.assert_called_once()


def test_windows_clipboard_get_text_reports_open_failure():
    class _User32:
        def OpenClipboard(self, _owner):
            return False

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": object()})()

    with (
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector.ctypes.windll", windll, create=True),
        patch("src.injector.time.sleep", return_value=None),
    ):
        result = _windows_clipboard_get_text(retries=2, delay_secs=0)

    assert result is _CLIPBOARD_ACCESS_FAILED


def test_windows_clipboard_get_text_distinguishes_missing_text_format():
    class _User32:
        def OpenClipboard(self, _owner):
            return True

        def IsClipboardFormatAvailable(self, _format):
            return False

        def CloseClipboard(self):
            return True

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": object()})()

    with (
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector.ctypes.windll", windll, create=True),
    ):
        result = _windows_clipboard_get_text()

    assert result is None


def test_windows_clipboard_set_text_reports_open_failure_without_gui_fallback():
    class _User32:
        def OpenClipboard(self, _owner):
            return False

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": object()})()

    with (
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector.ctypes.windll", windll, create=True),
        patch("src.injector.time.sleep", return_value=None),
    ):
        result = _windows_clipboard_set_text("new text", retries=2, delay_secs=0)

    assert result is False


def test_windows_clipboard_set_text_configures_64_bit_handle_signature():
    class _Callable:
        def __init__(self, func):
            self.func = func
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.func(*args)

    class _User32:
        def __init__(self):
            self.OpenClipboard = _Callable(lambda _owner: True)
            self.EmptyClipboard = _Callable(lambda: True)
            self.CloseClipboard = _Callable(lambda: True)
            self.SetClipboardData = _Callable(self._set_clipboard_data)

        def _set_clipboard_data(self, _format_id, handle):
            if self.SetClipboardData.argtypes is None:
                raise OverflowError("int too long to convert")
            return handle

    class _Kernel32:
        def __init__(self):
            self.buffer = ctypes.create_string_buffer(64)
            self.GlobalAlloc = _Callable(lambda _flags, _size: 0x1_0000_0000)
            self.GlobalLock = _Callable(lambda _handle: ctypes.addressof(self.buffer))
            self.GlobalUnlock = _Callable(lambda _handle: True)
            self.GlobalFree = _Callable(lambda _handle: 0)

    user32 = _User32()
    windll = type("_Windll", (), {"user32": user32, "kernel32": _Kernel32()})()

    with patch("src.injector.sys.platform", "win32"), patch("src.injector.ctypes.windll", windll, create=True):
        result = _windows_clipboard_set_text("new text")

    assert result is True
    assert user32.SetClipboardData.argtypes is not None


def test_windows_clipboard_format_filter_rejects_non_hglobal_handles():
    assert _windows_clipboard_format_is_restorable(8) is True  # CF_DIB
    assert _windows_clipboard_format_is_restorable(13) is True  # CF_UNICODETEXT
    assert _windows_clipboard_format_is_restorable(0xC000) is True
    assert _windows_clipboard_format_is_restorable(0xFFFF) is True
    assert _windows_clipboard_format_is_restorable(0xBFFF) is False
    assert _windows_clipboard_format_is_restorable(2) is False  # CF_BITMAP
    assert _windows_clipboard_format_is_restorable(14) is False  # CF_ENHMETAFILE


def test_windows_clipboard_snapshot_keeps_registered_formats_and_skips_handle_formats():
    class _Callable:
        def __init__(self, func):
            self.func = func

        def __call__(self, *args):
            return self.func(*args)

    dib = ctypes.create_string_buffer(b"dib-data")
    get_data_calls: list[int] = []

    class _User32:
        def __init__(self):
            self.OpenClipboard = _Callable(lambda _owner: True)
            self.CloseClipboard = _Callable(lambda: True)
            self.EnumClipboardFormats = _Callable(self._enum_clipboard_formats)
            self.GetClipboardData = _Callable(self._get_clipboard_data)

        def _enum_clipboard_formats(self, previous):
            return {0: 2, 2: 8, 8: 0xC001, 0xC001: 0}.get(previous, 0)

        def _get_clipboard_data(self, format_id):
            get_data_calls.append(format_id)
            if format_id == 2:
                raise AssertionError("CF_BITMAP must not be treated as HGLOBAL")
            return 1234

    class _Kernel32:
        def __init__(self):
            self.GlobalSize = _Callable(lambda _handle: len(dib.raw))
            self.GlobalLock = _Callable(lambda _handle: ctypes.addressof(dib))
            self.GlobalUnlock = _Callable(lambda _handle: True)

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": _Kernel32()})()

    with (
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector.ctypes.windll", windll, create=True),
    ):
        snapshot = _windows_clipboard_snapshot()

    assert isinstance(snapshot, _ClipboardSnapshot)
    assert get_data_calls == [8, 0xC001]
    assert snapshot.unsupported_format_count == 1
    assert [(item.format_id, item.data) for item in snapshot.formats] == [
        (8, dib.raw),
        (0xC001, dib.raw),
    ]


def test_windows_clipboard_restore_preserves_registered_format_id_and_bytes():
    class _Callable:
        def __init__(self, func):
            self.func = func

        def __call__(self, *args):
            return self.func(*args)

    registered_data = b"Version:0.9\r\nStartHTML:00000097\r\n"
    restored: list[tuple[int, bytes]] = []

    class _Kernel32:
        def __init__(self):
            self.buffer = ctypes.create_string_buffer(len(registered_data))
            self.GlobalAlloc = _Callable(lambda _flags, _size: 1234)
            self.GlobalLock = _Callable(lambda _handle: ctypes.addressof(self.buffer))
            self.GlobalUnlock = _Callable(lambda _handle: True)
            self.GlobalFree = _Callable(lambda _handle: 0)

    kernel32 = _Kernel32()

    class _User32:
        def __init__(self):
            self.OpenClipboard = _Callable(lambda _owner: True)
            self.CloseClipboard = _Callable(lambda: True)
            self.EmptyClipboard = _Callable(lambda: True)
            self.SetClipboardData = _Callable(self._set_clipboard_data)

        def _set_clipboard_data(self, format_id, _handle):
            restored.append(
                (
                    int(format_id),
                    ctypes.string_at(ctypes.addressof(kernel32.buffer), len(registered_data)),
                )
            )
            return 1234

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": kernel32})()
    snapshot = _ClipboardSnapshot(
        formats=[_ClipboardFormatSnapshot(format_id=0xC001, data=registered_data)],
        total_bytes=len(registered_data),
    )

    with (
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector.ctypes.windll", windll, create=True),
    ):
        assert _windows_clipboard_restore_snapshot(snapshot) is True

    assert restored == [(0xC001, registered_data)]


@pytest.mark.asyncio
@pytest.mark.parametrize("inject_immediately", [True, False])
async def test_auto_injection_uses_one_clipboard_paste_with_registered_only_clipboard(
    monkeypatch,
    inject_immediately,
):
    """Realtime and buffered finalization share the same atomic paste path."""

    monkeypatch.setattr(Config, "INJECT_METHOD", "auto")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "")
    monkeypatch.setattr(Config, "PASTE_RESTORE_DELAY_MS", 0)
    registered_snapshot = _ClipboardSnapshot(
        formats=[_ClipboardFormatSnapshot(format_id=0xC001, data=b"registered")],
        total_bytes=10,
    )
    injector = TextInjector(inject_immediately=inject_immediately)
    frame = TranscriptionFrame(text="hello world", user_id="user", timestamp="now")

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector.sys.platform", "win32"),
        patch("src.injector._ensure_gui_modules", return_value=True),
        patch("src.injector._get_pre_delay_for_window", return_value=0),
        patch(
            "src.injector._windows_clipboard_snapshot",
            return_value=registered_snapshot,
        ),
        patch("src.injector._windows_clipboard_set_text", return_value=True) as set_clipboard,
        patch(
            "src.injector._windows_clipboard_sequence_number",
            side_effect=[100, 100],
        ),
        patch(
            "src.injector._windows_clipboard_restore_snapshot",
            return_value=True,
        ) as restore_clipboard,
        patch("src.injector._send_input_text", return_value=True) as send_input,
        patch("src.injector.keyboard") as mock_keyboard,
        patch.object(injector, "push_frame", new=AsyncMock()),
    ):
        mock_keyboard.press_and_release.return_value = None
        await injector.process_frame(frame, MagicMock())
        if not inject_immediately:
            set_clipboard.assert_not_called()
        await injector.process_frame(EndFrame(), MagicMock())

    set_clipboard.assert_called_once_with("hello world ")
    mock_keyboard.press_and_release.assert_called_once_with("ctrl+v")
    mock_keyboard.write.assert_not_called()
    send_input.assert_not_called()
    restore_clipboard.assert_called_once_with(registered_snapshot, expected_sequence=100)


def _make_snapshot_windll(payload: bytes, *, sequence: int = 500):
    class _Callable:
        def __init__(self, func):
            self.func = func
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self.func(*args)

    buf = ctypes.create_string_buffer(payload)
    state = {"sequence": sequence, "open_calls": 0}

    class _User32:
        def __init__(self):
            self.OpenClipboard = _Callable(self._open)
            self.CloseClipboard = _Callable(lambda: True)
            self.EnumClipboardFormats = _Callable(lambda prev: 13 if prev == 0 else 0)
            self.GetClipboardData = _Callable(lambda _fmt: 42)
            self.GetClipboardSequenceNumber = _Callable(lambda: state["sequence"])

        def _open(self, _owner):
            state["open_calls"] += 1
            return True

    class _Kernel32:
        def __init__(self):
            self.GlobalSize = _Callable(lambda _handle: len(payload))
            self.GlobalLock = _Callable(lambda _handle: ctypes.addressof(buf))
            self.GlobalUnlock = _Callable(lambda _handle: True)

    windll = type("_Windll", (), {"user32": _User32(), "kernel32": _Kernel32()})()
    return windll, state, buf


@pytest.mark.parametrize("failure", ["handle", "size", "lock", "repeat", "limit", "bitmap_only", "enum_error"])
def test_windows_clipboard_never_saves_partial_image_alongside_text(monkeypatch, failure):
    from src import injector

    windll, _state, _buf = _make_snapshot_windll(b"text")
    monkeypatch.setattr(injector.sys, "platform", "win32")
    monkeypatch.setattr(injector.ctypes, "windll", windll, raising=False)
    user, kernel = windll.user32, windll.kernel32
    injector._clear_clipboard_snapshot_cache()
    formats = {0: 13, 13: 2, 2: 8, 8: 0}
    user.EnumClipboardFormats.func = formats.__getitem__
    user.GetClipboardData.func = lambda fmt: fmt
    if failure == "handle":
        user.GetClipboardData.func = lambda fmt: 0 if fmt == 8 else fmt
    elif failure == "size":
        kernel.GlobalSize.func = lambda handle: 0 if handle == 8 else 4
    elif failure == "lock":
        kernel.GlobalLock.func = lambda handle: 0 if handle == 8 else ctypes.addressof(_buf)
    elif failure == "repeat":
        formats[8] = 8
    elif failure == "limit":
        monkeypatch.setattr(injector, "_MAX_CLIPBOARD_SNAPSHOT_FORMATS", 2)
    elif failure == "bitmap_only":
        formats[2] = 0
    elif failure == "enum_error":
        kernel.SetLastError = lambda _error: None
        kernel.GetLastError = lambda: 5
    assert _windows_clipboard_snapshot() is _CLIPBOARD_ACCESS_FAILED
    assert injector._CLIPBOARD_SNAPSHOT_CACHE is None


@pytest.mark.parametrize("failure", ["handle", "size"])
def test_unreadable_application_format_does_not_block_the_users_text(monkeypatch, failure):
    from src import injector

    windll, _state, _buf = _make_snapshot_windll(b"text")
    monkeypatch.setattr(injector.sys, "platform", "win32")
    monkeypatch.setattr(injector.ctypes, "windll", windll, raising=False)
    injector._clear_clipboard_snapshot_cache()
    windll.user32.EnumClipboardFormats.func = {0: 0xC123, 0xC123: 13, 13: 0}.__getitem__
    windll.user32.GetClipboardData.func = lambda fmt: 0 if fmt == 0xC123 and failure == "handle" else fmt
    windll.kernel32.GlobalSize.func = lambda handle: 0 if handle == 0xC123 else 4
    snapshot = _windows_clipboard_snapshot()
    assert [(item.format_id, item.data) for item in snapshot.formats] == [(13, b"text")]
    assert snapshot.unsupported_format_count == 1
    injector._clear_clipboard_snapshot_cache()


def test_windows_clipboard_snapshot_caches_by_sequence_and_invalidates_on_change_or_ttl():
    from src import injector as injector_mod

    injector_mod._clear_clipboard_snapshot_cache()
    windll, state, _buf = _make_snapshot_windll(b"hello\x00", sequence=701)
    clock = [100.0]
    try:
        with (
            patch("src.injector.sys.platform", "win32"),
            patch("src.injector.ctypes.windll", windll, create=True),
            patch("src.injector.time.monotonic", side_effect=lambda: clock[0]),
        ):
            first = _windows_clipboard_snapshot()
            second = _windows_clipboard_snapshot()
            assert isinstance(first, _ClipboardSnapshot)
            assert isinstance(second, _ClipboardSnapshot)
            assert state["open_calls"] == 1
            assert second.sequence_number == 701
            assert [(f.format_id, f.data) for f in second.formats] == [(13, b"hello\x00")]
            assert windll.user32.OpenClipboard.argtypes is not None

            # Sequence change invalidates cache and triggers a full read.
            state["sequence"] = 702
            third = _windows_clipboard_snapshot()
            assert isinstance(third, _ClipboardSnapshot)
            assert state["open_calls"] == 2
            assert third.sequence_number == 702

            # TTL expiry invalidates cache even if sequence is unchanged.
            clock[0] += injector_mod._CLIPBOARD_SNAPSHOT_CACHE_TTL_SECONDS + 1.0
            fourth = _windows_clipboard_snapshot()
            assert isinstance(fourth, _ClipboardSnapshot)
            assert state["open_calls"] == 3
    finally:
        injector_mod._clear_clipboard_snapshot_cache()


def test_windows_clipboard_snapshot_skips_cache_above_size_cap_and_rebinds_new_api_doubles():
    from src import injector as injector_mod

    injector_mod._clear_clipboard_snapshot_cache()
    small_windll, small_state, _buf1 = _make_snapshot_windll(b"small\x00", sequence=801)
    large_payload = b"x" * (injector_mod._CLIPBOARD_SNAPSHOT_CACHE_MAX_BYTES + 1)
    large_windll, large_state, _buf2 = _make_snapshot_windll(large_payload, sequence=802)
    try:
        with (
            patch("src.injector.sys.platform", "win32"),
            patch("src.injector.ctypes.windll", small_windll, create=True),
        ):
            snap1 = _windows_clipboard_snapshot()
            assert isinstance(snap1, _ClipboardSnapshot)
            assert small_state["open_calls"] == 1
            assert injector_mod._CLIPBOARD_SNAPSHOT_CACHE is not None
            assert small_windll.user32.OpenClipboard.argtypes is not None

        with (
            patch("src.injector.sys.platform", "win32"),
            patch("src.injector.ctypes.windll", large_windll, create=True),
        ):
            snap2 = _windows_clipboard_snapshot()
            assert isinstance(snap2, _ClipboardSnapshot)
            assert large_state["open_calls"] == 1
            assert large_windll.user32.OpenClipboard.argtypes is not None
            # Oversized snapshot must clear cache and not be cached.
            assert injector_mod._CLIPBOARD_SNAPSHOT_CACHE is None
            snap3 = _windows_clipboard_snapshot()
            assert isinstance(snap3, _ClipboardSnapshot)
            assert large_state["open_calls"] == 2
    finally:
        injector_mod._clear_clipboard_snapshot_cache()


def test_dictation_caches_original_only_after_restore_and_reuses_it_on_next_read():
    from src import injector as injector_mod
    from src.runtime.dictation_target import DictationInsertion, DictationTarget

    target = DictationTarget(123, 456, 789, 42)
    injector_mod._clear_clipboard_snapshot_cache()
    windll, state, _buf = _make_snapshot_windll(b"user-copy\x00", sequence=900)
    try:
        with (
            patch("src.injector.sys.platform", "win32"),
            patch("src.injector.ctypes.windll", windll, create=True),
            patch("src.runtime.dictation_target.capture_dictation_target", return_value=target),
            patch("src.injector._ACTIVE_CLIPBOARD_LEASE", None),
            patch("src.injector.WindowsClipboardLease") as lease,
            patch("src.injector._wait_for_hotkey_release"),
            patch("src.injector._send_paste_shortcut", lambda *, before_dispatch: before_dispatch()),
        ):
            assert _paste_text("dictation", target_guard=DictationInsertion(target))
            assert state["open_calls"] == 1
            assert injector_mod._CLIPBOARD_SNAPSHOT_CACHE is None
            assert lease.call_args.args[1] == [(13, b"user-copy\x00")]
            assert lease.call_args.kwargs["expected_sequence"] == 900

            # Simulate WindowsClipboardLease restoring the snapshot and advancing sequence to 903.
            state["sequence"] = 903
            lease.call_args.kwargs["on_restored"](903)

            next_snap = _windows_clipboard_snapshot()
            assert isinstance(next_snap, _ClipboardSnapshot)
            assert state["open_calls"] == 1  # Skipped OpenClipboard!
            assert next_snap.sequence_number == 903
            assert [(f.format_id, f.data) for f in next_snap.formats] == [(13, b"user-copy\x00")]
    finally:
        injector_mod._clear_clipboard_snapshot_cache()
