import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import src.config as config_module
from src import web_api
from src.config import Config
from src.web_api import ScriberWebController


def fresh_enabled(tmp_path):
    env = {**os.environ, "SCRIBER_DATA_DIR": str(tmp_path), "SCRIBER_SKIP_LEGACY_DATA_MIGRATION": "1"}
    result = subprocess.run(
        [sys.executable, "-c", "from src.config import Config; print(Config.REMOTE_DESKTOP_HOTKEYS)"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip() == "True"


def test_remote_desktop_hotkeys_default_off_and_persist_across_restart(tmp_path, monkeypatch):
    assert not fresh_enabled(tmp_path)
    monkeypatch.setattr(config_module, "_json_settings", {})
    monkeypatch.setattr(config_module, "_JSON_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(Config, "REMOTE_DESKTOP_HOTKEYS", False)
    for enabled in (True, False):
        Config.set_remote_desktop_hotkeys(enabled)
        Config.persist_json_settings()
        assert fresh_enabled(tmp_path) is enabled


@pytest.mark.asyncio
async def test_settings_update_round_trips_the_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(Config, "REMOTE_DESKTOP_HOTKEYS", False)
    monkeypatch.setattr(Config, "persist_settings_files", Mock())
    monkeypatch.setattr(Config, "persist_json_settings", Mock())
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    controller = ScriberWebController(asyncio.get_running_loop())
    try:
        assert controller.get_settings()["remoteDesktopHotkeys"] is False
        for enabled in (True, False):
            updated = await controller.update_settings({"remoteDesktopHotkeys": enabled})
            assert updated["remoteDesktopHotkeys"] is enabled
            assert config_module._json_settings["remoteDesktopHotkeys"] is enabled
    finally:
        controller.shutdown()


@pytest.mark.parametrize("invalid", ["true", "false", 1, None, []])
def test_non_boolean_stored_value_never_enables_keyboard_hook(tmp_path, invalid):
    (tmp_path / "settings.json").write_text(json.dumps({"remoteDesktopHotkeys": invalid}), encoding="utf-8")
    assert not fresh_enabled(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["true", 1, None, []])
async def test_api_rejects_invalid_opt_in_before_any_mutation(monkeypatch, invalid):
    monkeypatch.setattr(Config, "REMOTE_DESKTOP_HOTKEYS", False)
    monkeypatch.setattr(Config, "HOTKEY", "ctrl+space")
    controller = ScriberWebController.__new__(ScriberWebController)
    controller._settings_update_lock = asyncio.Lock()
    with pytest.raises(ValueError, match="must be a boolean"):
        await controller.update_settings({"remoteDesktopHotkeys": invalid, "hotkey": "ctrl+a"})
    assert Config.REMOTE_DESKTOP_HOTKEYS is False
    assert Config.HOTKEY == "ctrl+space"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["hotkey", "meetingHotkey", "postProcessingHotkey"])
@pytest.mark.parametrize(
    "invalid", ["Ctrl + +", "Ctrl + Shift + !", "Ctrl + SS", "Ctrl+ß", "Ctrl", "Alt+K+L", "F25", "Ctrl+NumpadEqual"]
)
async def test_invalid_shortcut_rejected_before_applying_any_setting(monkeypatch, field, invalid):
    controller = ScriberWebController.__new__(ScriberWebController)
    controller._settings_update_lock = asyncio.Lock()
    mutations = Mock(side_effect=AssertionError("partial shortcut write"))
    for setter in ("set_hotkey", "set_meeting_hotkey", "set_post_processing_hotkey"):
        monkeypatch.setattr(Config, setter, mutations)
    with pytest.raises(ValueError, match="shortcut"):
        await controller.update_settings({"hotkey": "Ctrl + K", field: invalid})
    mutations.assert_not_called()


@pytest.mark.parametrize(
    ("display", "stored"),
    [
        ("Ctrl + NumpadAdd", "ctrl+numpadadd"),
        ("Ctrl + Shift + 1", "ctrl+shift+1"),
        ("Meta + Space", "windows+space"),
        ("Control + Alt + K", "ctrl+alt+k"),
        ("F24", "f24"),
        ("Ctrl + =", "ctrl+="),
        ("Ctrl + Left", "ctrl+left"),
        ("Ctrl + KeyZ", "ctrl+keyz"),
        ("Control + Digit1", "ctrl+digit1"),
    ],
)
def test_shortcuts_keep_their_key_when_normalized(display, stored):
    assert web_api._normalize_hotkey_for_backend(display) == stored
    assert web_api._normalize_hotkey_for_backend(web_api._hotkey_to_display(stored)) == stored


@pytest.fixture
def shortcut_settings(monkeypatch):
    """Run the real locked settings update with isolated values and no device or disk access."""
    monkeypatch.setattr(config_module, "_json_settings", {})
    monkeypatch.setattr(Config, "REMOTE_DESKTOP_HOTKEYS", False)
    monkeypatch.setattr(Config, "POST_PROCESSING_ENABLED", True)
    monkeypatch.setenv("SCRIBER_POST_PROCESSING_ENABLED", "1")
    for key, value in (
        ("HOTKEY", "ctrl+shift+d"),
        ("POST_PROCESSING_HOTKEY", "ctrl+shift+f"),
        ("MEETING_HOTKEY", "ctrl+shift+m"),
    ):
        monkeypatch.setattr(Config, key, value)
        monkeypatch.setenv(f"SCRIBER_{key}", value)
    controller = ScriberWebController.__new__(ScriberWebController)
    controller._settings_update_lock = asyncio.Lock()
    controller.get_settings = Mock(return_value={})
    controller.broadcast = AsyncMock()
    controller.register_hotkeys = Mock()
    controller._schedule_settings_persist = Mock()
    return controller


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"hotkey": "Shift + Control + KeyF"}, "Dictation and live post-processing"),
        ({"postProcessingHotkey": "CmdOrCtrl+Shift+D"}, "Dictation and live post-processing"),
        ({"meetingHotkey": "Ctrl + Shift + D"}, "Dictation and meetings"),
        ({"hotkey": "ctrl+shift+m"}, "Dictation and meetings"),
        ({"meetingHotkey": "shift+Ctrl+F"}, "Live post-processing and meetings"),
        ({"postProcessingHotkey": "ctrl+shift+m"}, "Live post-processing and meetings"),
        ({"hotkey": "Ctrl + J", "meetingHotkey": "Control + KeyJ"}, "Dictation and meetings"),
    ],
)
async def test_conflicting_shortcuts_rejected_atomically(shortcut_settings, patch, message):
    with pytest.raises(ValueError, match=message):
        await shortcut_settings.update_settings({"remoteDesktopHotkeys": True, **patch})
    assert (Config.HOTKEY, Config.POST_PROCESSING_HOTKEY, Config.MEETING_HOTKEY) == (
        "ctrl+shift+d",
        "ctrl+shift+f",
        "ctrl+shift+m",
    )
    assert Config.REMOTE_DESKTOP_HOTKEYS is False
    shortcut_settings.register_hotkeys.assert_not_called()
    shortcut_settings._schedule_settings_persist.assert_not_called()
    shortcut_settings.broadcast.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Option+Win+Digit1", "Super+Alt+1"),
        ("Ctrl+NumpadEnter", "Control+Enter"),
        ("Ctrl+NumPlus", "Ctrl+NumpadAdd"),
        ("Ctrl+Num2", "Ctrl+Numpad2"),
        ("Ctrl+ArrowRight", "Ctrl+Right"),
        ("Ctrl+BracketLeft", "Ctrl+["),
        ("Ctrl+Equal", "Ctrl+="),
        ("Ctrl+Esc", "Ctrl+Escape"),
        ("Ctrl+MediaPause", "Ctrl+PauseBreak"),
        ("Ctrl+VolumeMute", "Ctrl+AudioVolumeMute"),
        ("Ctrl+MediaTrackPrev", "Ctrl+MediaTrackPrevious"),
        ("Ctrl+Control+J", "Ctrl+J"),
    ],
)
async def test_windows_shortcut_aliases_cannot_be_assigned_twice(shortcut_settings, first, second):
    with pytest.raises(ValueError, match="different shortcuts"):
        await shortcut_settings.update_settings({"hotkey": first, "meetingHotkey": second})


@pytest.mark.asyncio
async def test_existing_collision_allows_other_changes_and_atomic_swaps(shortcut_settings):
    Config.POST_PROCESSING_HOTKEY = "shift+ctrl+keyd"
    await shortcut_settings.update_settings({"remoteDesktopHotkeys": True})
    await shortcut_settings.update_settings({"hotkey": "Ctrl+Shift+D", "meetingHotkey": "Ctrl+Numpad1"})
    assert Config.REMOTE_DESKTOP_HOTKEYS is True
    assert Config.MEETING_HOTKEY == "ctrl+numpad1"
    await shortcut_settings.update_settings({"postProcessingHotkey": "ctrl+1"})
    await shortcut_settings.update_settings({"hotkey": "Ctrl+1", "postProcessingHotkey": "Ctrl+Shift+D"})
    assert (Config.HOTKEY, Config.POST_PROCESSING_HOTKEY) == ("ctrl+1", "ctrl+shift+d")


@pytest.mark.asyncio
async def test_legacy_conflict_must_be_resolved_before_enabling_post_processing(shortcut_settings):
    Config.POST_PROCESSING_HOTKEY = Config.HOTKEY
    Config.POST_PROCESSING_ENABLED = False
    with pytest.raises(ValueError, match="different shortcuts"):
        await shortcut_settings.update_settings({"postProcessingEnabled": True})
    assert Config.POST_PROCESSING_ENABLED is False
    await shortcut_settings.update_settings({"postProcessingEnabled": True, "postProcessingHotkey": "Ctrl+F24"})
    assert Config.POST_PROCESSING_ENABLED is True
    assert Config.POST_PROCESSING_HOTKEY == "ctrl+f24"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["hotkey", "postProcessingHotkey", "meetingHotkey"])
@pytest.mark.parametrize("invalid", [None, 42, False, [], {"key": "Ctrl+J"}, "", "   "])
async def test_malformed_shortcut_prevents_the_entire_write(shortcut_settings, field, invalid):
    with pytest.raises(ValueError, match=field):
        await shortcut_settings.update_settings(
            {"hotkey": "Ctrl+J", "meetingHotkey": "Ctrl+U", "remoteDesktopHotkeys": True, field: invalid}
        )
    assert (Config.HOTKEY, Config.POST_PROCESSING_HOTKEY, Config.MEETING_HOTKEY) == (
        "ctrl+shift+d",
        "ctrl+shift+f",
        "ctrl+shift+m",
    )
    assert Config.REMOTE_DESKTOP_HOTKEYS is False
    shortcut_settings.register_hotkeys.assert_not_called()
    shortcut_settings._schedule_settings_persist.assert_not_called()
    shortcut_settings.broadcast.assert_not_called()


@pytest.mark.parametrize("invalid", [{"key": "legacy"}, [1], True, 42, "  "])
def test_invalid_persisted_shortcut_can_be_displayed_without_overwriting_the_profile(monkeypatch, invalid):
    legacy = {"meetingHotkey": invalid, "postProcessingHotkey": "ctrl+f20"}
    monkeypatch.setattr(config_module, "_json_settings", legacy)
    restored = config_module._stored_shortcut("meetingHotkey", "ctrl+shift+m")
    assert web_api._hotkey_to_display(restored) == "Ctrl + Shift + M"
    assert config_module._stored_shortcut("postProcessingHotkey", "ctrl+shift+f") == "ctrl+f20"
    assert legacy["meetingHotkey"] is invalid


@pytest.mark.asyncio
async def test_malformed_legacy_shortcut_can_be_replaced(shortcut_settings, monkeypatch):
    monkeypatch.setattr(Config, "POST_PROCESSING_HOTKEY", {"key": "legacy"})
    await shortcut_settings.update_settings({"postProcessingHotkey": "Ctrl+F22"})
    assert Config.POST_PROCESSING_HOTKEY == "ctrl+f22"
    shortcut_settings._schedule_settings_persist.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_shortcut_changes_only_commit_the_first_claim(shortcut_settings):
    results = await asyncio.gather(
        shortcut_settings.update_settings({"hotkey": "Ctrl+J"}),
        shortcut_settings.update_settings({"meetingHotkey": "Control+KeyJ"}),
        return_exceptions=True,
    )
    assert results[0] == {}
    assert isinstance(results[1], ValueError)
    assert (Config.HOTKEY, Config.MEETING_HOTKEY) == ("ctrl+j", "ctrl+shift+m")
    shortcut_settings._schedule_settings_persist.assert_called_once()
