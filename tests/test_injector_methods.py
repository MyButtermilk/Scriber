from unittest.mock import MagicMock, patch

import pytest

from src.config import Config
from src.injector import (
    InjectionTargetGuard,
    TextInjector,
    _ForegroundTargetSnapshot,
    _get_pre_delay_for_window,
    inject_text_once,
)
from src.runtime import shell_ipc
from src.runtime.office_text_insert import OfficeInsertOutcome


@pytest.fixture(autouse=True)
def isolate_native_office_dispatch(monkeypatch):
    monkeypatch.setattr(
        "src.injector.try_insert_office_text", lambda *_args, **_kwargs: OfficeInsertOutcome.UNAVAILABLE
    )


def test_inject_text_once_preserves_strict_replay_target_and_method():
    guard = InjectionTargetGuard(
        title="Bound receiver",
        process_id=123,
        process_creation_time_100ns=456,
        window_handle=789,
    )

    with patch.object(TextInjector, "_inject_text_safely", autospec=True, return_value=True) as inject:
        assert inject_text_once("hello ", target_guard=guard, injection_method="paste") is True

    injector = inject.call_args.args[0]
    assert injector.target_guard is guard
    assert injector.injection_method == "paste"


def test_inject_method_type_does_not_use_sendinput_or_paste(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "type")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_called_once_with("hello ", delay=0.01)


def test_inject_method_paste_is_strict_without_sendinput_fallback(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "paste")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._paste_text", return_value=False) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_called_once_with("hello ", skip_clipboard_restore=False)
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_method_auto_falls_back_to_sendinput(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "auto")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._paste_text", return_value=False) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
        patch("src.injector.call_shell_ipc") as ipc_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_called_once_with("hello ", skip_clipboard_restore=False)
    sendinput_mock.assert_called_once_with("hello ")
    keyboard_mock.write.assert_not_called()
    ipc_mock.assert_not_called()


def test_disable_text_injection_skips_all_os_input(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", True)
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_target_title_guard_skips_wrong_foreground(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._active_window_title", return_value="Codex"),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_target_title_guard_skips_tauri_ipc_wrong_foreground(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector._active_window_title", return_value="Codex"),
        patch("src.injector.call_shell_ipc") as ipc_mock,
    ):
        injector._inject_text("hello ")

    ipc_mock.assert_not_called()


def test_inject_target_title_guard_allows_expected_foreground(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._active_window_title", return_value="Scriber Hot Path Text Target"),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_called_once_with("hello ", skip_clipboard_restore=False)
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_injector_uses_immutable_target_generation_and_method_override(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Unrelated global target")
    guard = InjectionTargetGuard(
        title="Scriber benchmark target",
        process_id=4123,
        process_creation_time_100ns=987654321,
    )
    injector = TextInjector(target_guard=guard, injection_method="paste")

    with (
        patch("src.injector.HAS_GUI", True),
        patch(
            "src.injector._active_foreground_target_snapshot",
            return_value=_ForegroundTargetSnapshot(
                title=guard.title,
                process_id=guard.process_id,
                process_creation_time_100ns=guard.process_creation_time_100ns,
                window_handle=9001,
            ),
        ),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector.call_shell_ipc") as ipc_mock,
    ):
        injector._inject_text("fixture ")

    paste_mock.assert_called_once_with(
        "fixture ",
        skip_clipboard_restore=False,
        target_guard=guard,
    )
    ipc_mock.assert_not_called()


def test_injector_rejects_recycled_target_process_before_dispatch(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    guard = InjectionTargetGuard(
        title="Scriber benchmark target",
        process_id=4123,
        process_creation_time_100ns=987654321,
    )
    injector = TextInjector(target_guard=guard, injection_method="paste")

    with (
        patch("src.injector.HAS_GUI", True),
        patch(
            "src.injector._active_foreground_target_snapshot",
            return_value=_ForegroundTargetSnapshot(
                title=guard.title,
                process_id=guard.process_id,
                process_creation_time_100ns=guard.process_creation_time_100ns + 1,
                window_handle=9001,
            ),
        ),
        patch("src.injector._paste_text", return_value=True) as paste_mock,
    ):
        injector._inject_text("fixture ")

    paste_mock.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"title": "target", "process_id": 1},
        {"title": "target", "process_creation_time_100ns": 2},
        {"title": "target", "process_id": True, "process_creation_time_100ns": 2},
        {"title": "target", "process_id": 1, "process_creation_time_100ns": 0},
        {"title": "", "process_id": 1, "process_creation_time_100ns": 2},
    ],
)
def test_injection_target_guard_rejects_incomplete_or_invalid_generation(kwargs):
    with pytest.raises(ValueError):
        InjectionTargetGuard(**kwargs)


def test_inject_method_auto_stops_fallback_after_focus_change(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "auto")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch(
            "src.injector._active_window_title",
            side_effect=["Scriber Hot Path Text Target", "Codex"],
        ),
        patch("src.injector._paste_text", return_value=False) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    paste_mock.assert_called_once_with("hello ", skip_clipboard_restore=False)
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_method_sendinput_rechecks_target_before_dispatch(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "sendinput")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch(
            "src.injector._active_window_title",
            side_effect=["Scriber Hot Path Text Target", "Codex"],
        ),
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_method_type_rechecks_target_before_keyboard_dispatch(monkeypatch):
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "type")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    injector = TextInjector()

    with (
        patch("src.injector.HAS_GUI", True),
        patch(
            "src.injector._active_window_title",
            side_effect=["Scriber Hot Path Text Target", "Codex"],
        ),
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
    ):
        injector._inject_text("hello ")

    keyboard_mock.write.assert_not_called()


def test_inject_method_tauri_uses_shell_ipc_and_forwards_markers(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "PASTE_PRE_DELAY_MS", 0)
    with patch("src.injector._active_window_title", return_value="Document - Word"):
        assert _get_pre_delay_for_window() == 0
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "Scriber Hot Path Text Target")
    shell_ipc._reset_diagnostics_for_tests()
    markers = []
    injected = []
    injector = TextInjector(on_injected=injected.append, on_injection_marker=markers.append)

    with (
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch(
            "src.injector._active_window_title",
            return_value="Scriber Hot Path Text Target",
        ),
        patch("src.injector.call_shell_ipc") as ipc_mock,
    ):
        ipc_mock.return_value = {
            "success": True,
            "payload": {
                "method": "tauri",
                "markers": ["clipboard_set", "paste"],
            },
        }
        injector._inject_text("hello ")

    ipc_mock.assert_called_once()
    command, payload = ipc_mock.call_args.args[:2]
    assert command == "injectText"
    assert payload["text"] == "hello "
    assert payload["dispatch"] == "ctrlV"
    assert payload["preDelayMode"] == "auto"
    assert payload["preDelayMs"] == Config.PASTE_PRE_DELAY_MS
    assert payload["expectedForegroundTitle"] == "Scriber Hot Path Text Target"
    assert payload["deadlineMs"] < 2500
    assert markers == [
        "injection_target_validated",
        "clipboard_set",
        "paste_requested",
        "paste",
    ]
    assert injected == ["hello "]
    snapshot = shell_ipc.diagnostic_snapshot()
    assert snapshot["lastCommand"] == "injectText"
    assert snapshot["lastSuccess"] is True
    assert snapshot["lastResponse"]["payload"]["markers"] == ["clipboard_set", "paste"]
    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()


def test_inject_method_tauri_forwards_estimated_marker_timestamps(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    shell_ipc._reset_diagnostics_for_tests()
    markers = []
    injector = TextInjector(
        on_injected=lambda _text: None,
        on_injection_marker=lambda marker, timestamp_ns=None: markers.append((marker, timestamp_ns)),
    )

    with (
        patch("src.injector.call_shell_ipc") as ipc_mock,
        patch(
            "src.injector.time.perf_counter_ns",
            side_effect=[1_000_000_000, 1_100_000_000],
        ),
    ):
        ipc_mock.return_value = {
            "success": True,
            "payload": {
                "method": "tauri",
                "markers": ["clipboard_set", "paste"],
                "timingsMs": {
                    "clipboardSet": 10.0,
                    "pasteDispatch": 45.0,
                    "total": 50.0,
                },
            },
        }
        injector._inject_text("hello ")

    assert markers == [
        ("injection_target_validated", 1_060_000_000),
        ("clipboard_set", 1_060_000_000),
        ("paste_requested", 1_095_000_000),
        ("paste", 1_095_000_000),
    ]


def test_inject_method_tauri_leaves_auto_pre_delay_deadline_to_rust(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "PASTE_PRE_DELAY_MS", 5000)
    injector = TextInjector()

    with patch("src.injector.call_shell_ipc") as ipc_mock:
        ipc_mock.return_value = {
            "success": False,
            "errorCode": "deadlineBeforePaste",
            "fallbackReason": "deadline would be exceeded",
            "payload": {},
        }
        injector._inject_text("hello ")

    ipc_mock.assert_called_once()
    _, payload = ipc_mock.call_args.args[:2]
    assert payload["preDelayMode"] == "auto"
    assert payload["preDelayMs"] == 5000


def test_inject_method_tauri_is_strict_without_python_fallback(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    injector = TextInjector()

    with (
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
        patch("src.injector.call_shell_ipc") as ipc_mock,
    ):
        ipc_mock.return_value = {
            "success": False,
            "errorCode": "transportError",
            "fallbackReason": "test failure",
            "payload": {},
        }
        injector._inject_text("hello ")

    ipc_mock.assert_called_once()
    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_method_tauri_ipc_exception_fails_closed(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    injector = TextInjector()

    with (
        patch("src.injector._paste_text", return_value=True) as paste_mock,
        patch("src.injector._send_input_text", return_value=True) as sendinput_mock,
        patch("src.injector.keyboard", new=MagicMock()) as keyboard_mock,
        patch("src.injector.call_shell_ipc", side_effect=TimeoutError("ipc timeout")) as ipc_mock,
    ):
        injector._inject_text("hello ")

    ipc_mock.assert_called_once()
    paste_mock.assert_not_called()
    sendinput_mock.assert_not_called()
    keyboard_mock.write.assert_not_called()


def test_inject_method_tauri_rejects_success_without_paste_marker(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    shell_ipc._reset_diagnostics_for_tests()
    injected = []
    markers = []
    injector = TextInjector(on_injected=injected.append, on_injection_marker=markers.append)

    with patch("src.injector.call_shell_ipc") as ipc_mock:
        ipc_mock.return_value = {
            "success": True,
            "payload": {
                "method": "tauri",
                "markers": ["clipboard_set"],
            },
        }
        injector._inject_text("hello ")

    assert injected == []
    assert markers == []
    snapshot = shell_ipc.diagnostic_snapshot()
    assert snapshot["lastCommand"] == "injectText"
    assert snapshot["lastSuccess"] is False
    assert snapshot["lastErrorCode"] == "missingPasteMarker"
    assert snapshot["lastResponse"]["success"] is False
    assert snapshot["lastResponse"]["payload"]["markers"] == ["clipboard_set"]


def test_inject_method_tauri_rejects_success_without_clipboard_set_marker(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "tauri")
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    shell_ipc._reset_diagnostics_for_tests()
    injected = []
    markers = []
    injector = TextInjector(on_injected=injected.append, on_injection_marker=markers.append)

    with patch("src.injector.call_shell_ipc") as ipc_mock:
        ipc_mock.return_value = {
            "success": True,
            "payload": {
                "method": "tauri",
                "markers": ["paste"],
            },
        }
        injector._inject_text("hello ")

    assert injected == []
    assert markers == []
    snapshot = shell_ipc.diagnostic_snapshot()
    assert snapshot["lastCommand"] == "injectText"
    assert snapshot["lastSuccess"] is False
    assert snapshot["lastErrorCode"] == "missingInjectionMarker"
    assert snapshot["lastFallbackReason"] == "missing marker(s): clipboard_set"
    assert snapshot["lastResponse"]["success"] is False
    assert snapshot["lastResponse"]["payload"]["markers"] == ["paste"]


def test_interrupted_keystroke_typing_is_terminal_and_never_retyped(monkeypatch):
    from loguru import logger

    monkeypatch.setattr(Config, "INJECT_METHOD", "type")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "")
    injected: list[str] = []
    injector = TextInjector(on_injected=injected.append)
    keyboard_mock = MagicMock()
    # keyboard.write types character by character; a failure can follow
    # characters that already reached the target.
    keyboard_mock.write.side_effect = ValueError("cannot type 'geheimer Satz'")
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        with (
            patch("src.injector.HAS_GUI", True),
            patch("src.injector._ensure_gui_modules", return_value=True),
            patch("src.injector.keyboard", new=keyboard_mock),
            patch("src.injector.pyautogui", new=MagicMock()) as pyautogui_mock,
        ):
            assert injector._inject_text_safely("geheimer Satz ") is True
    finally:
        logger.remove(sink)

    keyboard_mock.write.assert_called_once_with("geheimer Satz ", delay=0.01)
    pyautogui_mock.write.assert_not_called()
    assert injected == []
    assert not any("geheimer" in message for message in messages)


def test_keystroke_typing_uses_pyautogui_only_when_keyboard_is_unavailable(monkeypatch):
    monkeypatch.setattr(Config, "INJECT_METHOD", "type")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "")
    injected: list[str] = []
    injector = TextInjector(on_injected=injected.append)

    with (
        patch("src.injector.HAS_GUI", True),
        patch("src.injector._ensure_gui_modules", return_value=True),
        patch("src.injector.keyboard", new=None),
        patch("src.injector.pyautogui", new=MagicMock()) as pyautogui_mock,
    ):
        injector._inject_text("hello ")

    pyautogui_mock.write.assert_called_once_with("hello ", interval=0.01)
    assert injected == ["hello "]


def test_injection_failure_log_omits_exception_text(monkeypatch):
    from loguru import logger

    injector = TextInjector()
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        with patch.object(injector, "_inject_text", side_effect=OSError("clipboard held 'geheimer Satz'")):
            assert injector._inject_text_safely("geheimer Satz ") is False
    finally:
        logger.remove(sink)

    assert any("Text injection failed" in message and "OSError" in message for message in messages)
    assert not any("geheimer" in message for message in messages)
