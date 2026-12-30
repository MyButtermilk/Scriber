import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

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


@pytest.mark.asyncio
async def test_shortcuts_are_unique_among_active_actions(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(Config, "HOTKEY", "ctrl+shift+d")
    monkeypatch.setattr(Config, "POST_PROCESSING_HOTKEY", "ctrl+shift+f")
    monkeypatch.setattr(Config, "MEETING_HOTKEY", "ctrl+shift+m")
    monkeypatch.setattr(Config, "POST_PROCESSING_ENABLED", False)
    monkeypatch.setattr(Config, "persist_settings_files", Mock())
    monkeypatch.setattr(Config, "persist_json_settings", Mock())
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    controller = ScriberWebController(asyncio.get_running_loop())
    try:
        for payload in ({"hotkey": "Shift + Ctrl + M"}, {"hotkey": 7}):
            with pytest.raises(ValueError):
                await controller.update_settings(payload)
            assert Config.HOTKEY == "ctrl+shift+d"
        # A shortcut of a disabled action is free until that action is enabled.
        await controller.update_settings({"hotkey": "Ctrl + Shift + F"})
        with pytest.raises(ValueError):
            await controller.update_settings({"postProcessingEnabled": True})
        await controller.update_settings({"hotkey": "Ctrl + Shift + M", "meetingHotkey": "Ctrl + Shift + F"})
        assert (Config.HOTKEY, Config.MEETING_HOTKEY) == ("ctrl+shift+m", "ctrl+shift+f")
    finally:
        controller.shutdown()
