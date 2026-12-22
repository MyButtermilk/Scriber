import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

import src.config as config_module
from src.config import Config


def _read_fresh_mic_auto_stop(tmp_path):
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from src.config import Config; "
            "print(json.dumps([Config.MIC_AUTO_STOP_ENABLED, Config.MIC_AUTO_STOP_SILENCE_SECONDS]))",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip())


def test_microphone_auto_stop_defaults_off_with_five_second_timeout(tmp_path):
    assert _read_fresh_mic_auto_stop(tmp_path) == [False, 5]


def test_microphone_auto_stop_persists_enabled_and_timeout_across_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "_json_settings", {})
    monkeypatch.setattr(config_module, "_JSON_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_ENABLED", False)
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_SILENCE_SECONDS", 5)
    Config.set_mic_auto_stop_enabled(True)
    Config.set_mic_auto_stop_silence_seconds(7)
    Config.persist_json_settings()
    assert _read_fresh_mic_auto_stop(tmp_path) == [True, 7]


@pytest.mark.parametrize("invalid", [0, 11, True, 1.5, None, "5"])
def test_microphone_auto_stop_rejects_invalid_timeout_without_mutation(monkeypatch, invalid):
    monkeypatch.setattr(config_module, "_json_settings", {"micAutoStopSilenceSeconds": 7})
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_SILENCE_SECONDS", 7)
    with pytest.raises(ValueError, match="integer from 1 to 10"):
        Config.set_mic_auto_stop_silence_seconds(invalid)
    assert Config.MIC_AUTO_STOP_SILENCE_SECONDS == 7
    assert config_module._json_settings["micAutoStopSilenceSeconds"] == 7


@pytest.mark.parametrize("invalid", [0, 11, True, "invalid"])
def test_invalid_persisted_microphone_timeout_safely_uses_default(tmp_path, invalid):
    (tmp_path / "settings.json").write_text(json.dumps({"micAutoStopSilenceSeconds": invalid}), encoding="utf-8")
    assert _read_fresh_mic_auto_stop(tmp_path) == [False, 5]


def _read_fresh_shortcut_config(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    for key in (
        "SCRIBER_HOTKEY",
        "SCRIBER_POST_PROCESSING_HOTKEY",
        "SCRIBER_MEETING_HOTKEY",
    ):
        env.pop(key, None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; from src.config import Config; "
                "print(json.dumps({'live': Config.HOTKEY, "
                "'post': Config.POST_PROCESSING_HOTKEY, "
                "'meeting': Config.MEETING_HOTKEY}))"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip())


def _read_fresh_summary_prompt_config(
    tmp_path: Path,
    *,
    persist: bool,
) -> dict[str, object]:
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    code = (
        "import json; import src.config as module; "
        "pending_before = module.Config.json_settings_migration_pending(); "
        + ("module.Config.persist_json_settings(); " if persist else "")
        + "print(json.dumps({"
        "'prompt': module.Config.SUMMARIZATION_PROMPT, "
        "'pendingBefore': pending_before, "
        "'pendingAfter': module.Config.json_settings_migration_pending()}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip())


def _read_fresh_overlay_visualizer_style(tmp_path: Path, value: str | None) -> str:
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    if value is None:
        env.pop("SCRIBER_OVERLAY_VISUALIZER_STYLE", None)
    else:
        env["SCRIBER_OVERLAY_VISUALIZER_STYLE"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from src.config import Config; print(Config.OVERLAY_VISUALIZER_STYLE)",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _read_fresh_post_processing_fallback_model(
    tmp_path: Path,
    *,
    configured: str | None = None,
    direct_env: str | None = None,
    legacy_env: str | None = None,
) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    if configured is not None:
        (tmp_path / "settings.json").write_text(
            json.dumps({"postProcessingFallbackModel": configured}),
            encoding="utf-8",
        )
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    for key, value in (
        ("SCRIBER_POST_PROCESSING_FALLBACK_MODEL", direct_env),
        ("SCRIBER_SUMMARY_OPENROUTER_FALLBACK_MODELS", legacy_env),
    ):
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from src.config import Config; print(Config.POST_PROCESSING_FALLBACK_MODEL)",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _read_fresh_retired_model_config(
    tmp_path: Path,
    *,
    saved_azure_model: str = "MAI-Transcribe-2",
    explicit_azure_model: str | None = None,
    persist: bool = False,
) -> dict[str, object]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".env").write_text(
        f"SCRIBER_AZURE_MAI_MODEL={saved_azure_model}\n",
        encoding="utf-8",
    )
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "summarizationModel": "muse-spark-1.2",
                "meetingAnalysisModel": "muse-spark-1.2-contributor",
            }
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["SCRIBER_DATA_DIR"] = str(tmp_path)
    env["SCRIBER_SKIP_LEGACY_DATA_MIGRATION"] = "1"
    for key in (
        "SCRIBER_AZURE_MAI_MODEL",
        "SCRIBER_SUMMARIZATION_MODEL",
        "SCRIBER_MEETING_ANALYSIS_MODEL",
    ):
        env.pop(key, None)
    if explicit_azure_model is not None:
        env["SCRIBER_AZURE_MAI_MODEL"] = explicit_azure_model
    code = f"""
import json
import src.config as module
payload = {{
    "azure": module.Config.AZURE_MAI_MODEL,
    "summary": module.Config.SUMMARIZATION_MODEL,
    "meeting": module.Config.MEETING_ANALYSIS_MODEL,
    "envPendingBefore": module.Config.env_settings_migration_pending(),
    "jsonPendingBefore": module.Config.json_settings_migration_pending(),
}}
if {persist!r}:
    module.Config.persist_settings_files()
payload["envPendingAfter"] = module.Config.env_settings_migration_pending()
payload["jsonPendingAfter"] = module.Config.json_settings_migration_pending()
print(json.dumps(payload))
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip())


def test_fresh_install_shortcut_defaults(tmp_path):
    assert _read_fresh_shortcut_config(tmp_path) == {
        "live": "ctrl+shift+d",
        "post": "ctrl+shift+f",
        "meeting": "ctrl+shift+m",
    }


def test_overlay_visualizer_style_defaults_invalid_values_to_bars(tmp_path):
    assert _read_fresh_overlay_visualizer_style(tmp_path, None) == "bars"
    assert _read_fresh_overlay_visualizer_style(tmp_path, "unknown") == "bars"
    assert _read_fresh_overlay_visualizer_style(tmp_path, " ENERGY_WAVE ") == "energy_wave"
    assert _read_fresh_overlay_visualizer_style(tmp_path, " BLUE_FLAME ") == "blue_flame"
    assert _read_fresh_overlay_visualizer_style(tmp_path, " BLUE_WAVE ") == "blue_wave"


def test_fresh_post_processing_fallback_model_preserves_precedence_and_legacy_aliases(tmp_path):
    assert (
        _read_fresh_post_processing_fallback_model(
            tmp_path / "legacy",
            legacy_env="z-ai/glm-5.2,minimax/minimax-m3",
        )
        == "z-ai/glm-5.3-flash:nitro"
    )
    assert (
        _read_fresh_post_processing_fallback_model(
            tmp_path / "direct",
            direct_env="google/gemini-2.5-flash-lite:nitro",
            legacy_env="z-ai/glm-5.2",
        )
        == "google/gemini-2.5-flash-lite:nitro"
    )
    assert (
        _read_fresh_post_processing_fallback_model(
            tmp_path / "configured",
            configured="openai/gpt-oss-120b:cerebras",
            direct_env="google/gemini-2.5-flash-lite:nitro",
        )
        == "openai/gpt-oss-120b:cerebras"
    )
    assert (
        _read_fresh_post_processing_fallback_model(
            tmp_path / "configured-glm-5-2",
            configured="z-ai/glm-5.2:nitro",
        )
        == "z-ai/glm-5.3-flash:nitro"
    )
    assert (
        _read_fresh_post_processing_fallback_model(
            tmp_path / "env-glm-5-2",
            direct_env="z-ai/glm-5.2:nitro",
        )
        == "z-ai/glm-5.3-flash:nitro"
    )


def test_builtin_language_model_migration_updates_only_exact_retired_models():
    settings = {
        "summarizationModel": "z-ai/glm-5.2:nitro",
        "meetingAnalysisModel": "muse-spark-1.2",
        "postProcessingModel": "z-ai/glm-5.2:nitro",
        "postProcessingFallbackModel": "muse-spark-1.3-contributor",
        "unrelated": "z-ai/glm-5.2:nitro",
    }

    assert config_module._migrate_builtin_language_models(settings) is True
    assert settings["summarizationModel"] == "z-ai/glm-5.3-flash:nitro"
    assert settings["meetingAnalysisModel"] == "muse-spark-1.3"
    assert settings["postProcessingModel"] == "z-ai/glm-5.3-flash:nitro"
    assert settings["postProcessingFallbackModel"] == "muse-spark-1.3"
    assert settings["unrelated"] == "z-ai/glm-5.2:nitro"


@pytest.mark.parametrize("saved_azure_model", ["mai-transcribe-1.5", "MAI-Transcribe-2"])
def test_retired_mai_and_muse_models_migrate_and_persist_across_process_start(tmp_path, saved_azure_model):
    result = _read_fresh_retired_model_config(tmp_path, saved_azure_model=saved_azure_model, persist=True)

    assert result == {
        "azure": "MAI-Transcribe-2.5",
        "summary": "muse-spark-1.3",
        "meeting": "muse-spark-1.3",
        "envPendingBefore": True,
        "jsonPendingBefore": True,
        "envPendingAfter": False,
        "jsonPendingAfter": False,
    }
    persisted_env = (tmp_path / ".env").read_text(encoding="utf-8")
    persisted_settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert "SCRIBER_AZURE_MAI_MODEL=MAI-Transcribe-2.5" in persisted_env.splitlines()
    assert persisted_settings["summarizationModel"] == "muse-spark-1.3"
    assert persisted_settings["meetingAnalysisModel"] == "muse-spark-1.3"


@pytest.mark.parametrize("explicit_model", ["MAI-Transcribe-2", "mai-transcribe-1.5", "mai-transcribe-1"])
def test_explicit_azure_mai_process_override_survives_retired_default_migration(tmp_path, explicit_model):
    result = _read_fresh_retired_model_config(
        tmp_path,
        explicit_azure_model=explicit_model,
    )

    assert result["azure"] == explicit_model
    assert result["envPendingBefore"] is False


def test_frontend_and_backend_post_processing_fallback_model_lists_match():
    settings_source = (
        Path(__file__).resolve().parents[1]
        / "Frontend"
        / "client"
        / "src"
        / "components"
        / "settings"
        / "settings-catalog.ts"
    ).read_text(encoding="utf-8")
    values_block = re.search(
        r"const POST_PROCESSING_FALLBACK_MODEL_VALUES = new Set<string>\(\[(.*?)\]\);",
        settings_source,
        flags=re.DOTALL,
    )
    assert values_block is not None
    frontend_models = tuple(re.findall(r'"([a-z0-9._:/-]+)"', values_block.group(1)))

    assert frontend_models == Config.POST_PROCESSING_FALLBACK_MODELS


def test_existing_dotenv_shortcuts_override_defaults(tmp_path):
    (tmp_path / ".env").write_text(
        "SCRIBER_HOTKEY=f8\nSCRIBER_POST_PROCESSING_HOTKEY=ctrl+alt+p\nSCRIBER_MEETING_HOTKEY=ctrl+alt+m\n",
        encoding="utf-8",
    )

    assert _read_fresh_shortcut_config(tmp_path) == {
        "live": "f8",
        "post": "ctrl+alt+p",
        "meeting": "ctrl+alt+m",
    }


def test_numeric_env_helpers_fall_back_and_clamp(monkeypatch):
    monkeypatch.setenv("TEST_SCRIBER_INT", "broken")
    monkeypatch.setenv("TEST_SCRIBER_FLOAT", "nan")
    assert config_module._env_int("TEST_SCRIBER_INT", 12, minimum=1, maximum=20) == 12
    assert config_module._env_float("TEST_SCRIBER_FLOAT", 2.5, minimum=0.0, maximum=5.0) == 2.5

    monkeypatch.setenv("TEST_SCRIBER_INT", "999")
    monkeypatch.setenv("TEST_SCRIBER_FLOAT", "-4")
    assert config_module._env_int("TEST_SCRIBER_INT", 12, minimum=1, maximum=20) == 20
    assert config_module._env_float("TEST_SCRIBER_FLOAT", 2.5, minimum=0.0, maximum=5.0) == 0.0


def test_older_install_summary_prompt_is_replaced_exactly_once():
    old_custom_prompt = "Mein alter eigener Prompt mit Markdown-Ausgabe."
    settings = {"summarizationPrompt": old_custom_prompt, "unrelated": True}

    assert config_module._migrate_summarization_prompt_once(settings) is True
    assert settings["summarizationPrompt"] == config_module._CURRENT_SUMMARIZATION_PROMPT
    assert settings[config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY] == (
        config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION
    )
    assert settings["unrelated"] is True

    settings["summarizationPrompt"] = "Spätere bewusste Nutzeränderung"
    assert config_module._migrate_summarization_prompt_once(settings) is False
    assert settings["summarizationPrompt"] == "Spätere bewusste Nutzeränderung"


def test_fresh_install_marks_prompt_migration_without_storing_a_prompt():
    settings = {}

    assert config_module._migrate_summarization_prompt_once(settings) is True
    assert "summarizationPrompt" not in settings
    assert settings[config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY] == (
        config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION
    )


@pytest.mark.parametrize("stored_version", [2, "2", 3, 99])
def test_completed_summary_prompt_migration_preserves_user_prompt(stored_version):
    settings = {
        "summarizationPrompt": "Spätere bewusste Nutzeränderung",
        config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY: stored_version,
    }

    assert config_module._migrate_summarization_prompt_once(settings) is False
    assert settings["summarizationPrompt"] == "Spätere bewusste Nutzeränderung"


def test_v2_summary_prompt_migration_upgrades_only_the_exact_stock_v1_prompt():
    marker_key = config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY
    stock_settings = {
        "summarizationPrompt": config_module._LEGACY_SUMMARIZATION_PROMPT_V1,
        marker_key: 1,
    }
    edited_settings = {
        "summarizationPrompt": "Spätere bewusste Nutzeränderung mit höchstens fünf Punkten.",
        marker_key: 1,
    }

    assert config_module._migrate_summarization_prompt_once(stock_settings) is True
    assert stock_settings["summarizationPrompt"] == config_module._CURRENT_SUMMARIZATION_PROMPT
    assert stock_settings[marker_key] == config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION

    assert config_module._migrate_summarization_prompt_once(edited_settings) is True
    assert edited_settings["summarizationPrompt"] == "Spätere bewusste Nutzeränderung mit höchstens fünf Punkten."
    assert edited_settings[marker_key] == config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION


@pytest.mark.parametrize("invalid_marker", [None, True, -1, "invalid"])
def test_invalid_summary_prompt_migration_marker_is_treated_as_not_completed(
    invalid_marker,
):
    settings = {
        "summarizationPrompt": "Alter Prompt",
        config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY: invalid_marker,
    }

    assert config_module._migrate_summarization_prompt_once(settings) is True
    assert settings["summarizationPrompt"] == config_module._CURRENT_SUMMARIZATION_PROMPT
    assert settings[config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY] == (
        config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION
    )


def test_user_prompt_edit_keeps_completed_migration_marker(monkeypatch):
    marker_key = config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY
    monkeypatch.setattr(
        config_module,
        "_json_settings",
        {marker_key: config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION},
    )
    monkeypatch.setattr(config_module, "_json_settings_migration_pending", False)
    monkeypatch.setattr(
        Config,
        "SUMMARIZATION_PROMPT",
        config_module._CURRENT_SUMMARIZATION_PROMPT,
    )

    Config.set_summarization_prompt("Mein später angepasster Prompt")

    assert config_module._json_settings["summarizationPrompt"] == ("Mein später angepasster Prompt")
    assert config_module._json_settings[marker_key] == config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION
    assert Config.json_settings_migration_pending() is False


def test_prompt_upgrade_migrates_once_across_real_process_starts(tmp_path):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps({"summarizationPrompt": "Alter installierter Prompt"}),
        encoding="utf-8",
    )

    first_start = _read_fresh_summary_prompt_config(tmp_path, persist=True)

    assert first_start == {
        "prompt": config_module._CURRENT_SUMMARIZATION_PROMPT,
        "pendingBefore": True,
        "pendingAfter": False,
    }
    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    assert persisted["summarizationPrompt"] == config_module._CURRENT_SUMMARIZATION_PROMPT
    assert persisted[config_module._SUMMARIZATION_PROMPT_MIGRATION_KEY] == (
        config_module._SUMMARIZATION_PROMPT_MIGRATION_VERSION
    )

    persisted["summarizationPrompt"] = "Später vom Nutzer angepasster Prompt"
    settings_path.write_text(json.dumps(persisted), encoding="utf-8")

    second_start = _read_fresh_summary_prompt_config(tmp_path, persist=False)

    assert second_start == {
        "prompt": "Später vom Nutzer angepasster Prompt",
        "pendingBefore": False,
        "pendingAfter": False,
    }


def test_versioned_model_env_upgrades_legacy_dotenv_default(monkeypatch):
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    monkeypatch.setattr(config_module, "_env_settings_migration_pending", False)
    monkeypatch.setenv("TEST_SCRIBER_MODEL", "stt-rt-v3")

    resolved = config_module._versioned_model_env(
        "TEST_SCRIBER_MODEL",
        "stt-rt-v5",
        legacy_dotenv_defaults={"stt-rt-v3", "stt-rt-v4"},
    )

    assert resolved == "stt-rt-v5"
    assert os.environ["TEST_SCRIBER_MODEL"] == "stt-rt-v5"
    assert config_module._env_settings_migration_pending is True


def test_azure_mai_versioned_model_env_upgrades_only_persisted_old_default(monkeypatch):
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    monkeypatch.setattr(config_module, "_env_settings_migration_pending", False)
    monkeypatch.setenv("SCRIBER_AZURE_MAI_MODEL", "mai-transcribe-1.5")

    resolved = config_module._versioned_model_env(
        "SCRIBER_AZURE_MAI_MODEL",
        Config.DEFAULT_AZURE_MAI_MODEL,
        legacy_dotenv_defaults=Config._LEGACY_DEFAULT_AZURE_MAI_MODELS,
    )

    assert resolved == "MAI-Transcribe-2.5"
    assert os.environ["SCRIBER_AZURE_MAI_MODEL"] == "MAI-Transcribe-2.5"
    assert config_module._env_settings_migration_pending is True


def test_versioned_model_env_preserves_explicit_process_override(monkeypatch):
    monkeypatch.setattr(
        config_module,
        "_PROCESS_ENV_KEYS_BEFORE_DOTENV",
        frozenset({"TEST_SCRIBER_MODEL"}),
    )
    monkeypatch.setenv("TEST_SCRIBER_MODEL", "stt-rt-v3")

    resolved = config_module._versioned_model_env(
        "TEST_SCRIBER_MODEL",
        "stt-rt-v5",
        legacy_dotenv_defaults={"stt-rt-v3", "stt-rt-v4"},
    )

    assert resolved == "stt-rt-v3"


def test_versioned_model_env_uses_default_for_blank_value(monkeypatch):
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    monkeypatch.setenv("TEST_SCRIBER_MODEL", "  ")

    resolved = config_module._versioned_model_env(
        "TEST_SCRIBER_MODEL",
        "stt-rt-v5",
        legacy_dotenv_defaults={"stt-rt-v3", "stt-rt-v4"},
    )

    assert resolved == "stt-rt-v5"


def test_json_settings_loader_rejects_oversized_or_non_object_payload(monkeypatch, tmp_path):
    target = tmp_path / "settings.json"
    monkeypatch.setattr(config_module, "_JSON_SETTINGS_PATH", target)
    target.write_bytes(b"x" * (config_module._MAX_JSON_SETTINGS_BYTES + 1))
    assert config_module._load_json_settings() == {}
    assert config_module._load_json_settings_with_status() == ({}, False)

    target.write_text('["not", "an", "object"]', encoding="utf-8")
    assert config_module._load_json_settings() == {}
    assert config_module._load_json_settings_with_status() == ({}, False)


def test_missing_or_valid_json_settings_allow_automatic_migration(monkeypatch, tmp_path):
    target = tmp_path / "settings.json"
    monkeypatch.setattr(config_module, "_JSON_SETTINGS_PATH", target)
    assert config_module._load_json_settings_with_status() == ({}, True)

    target.write_text('{"summarizationPrompt": "old"}', encoding="utf-8")
    assert config_module._load_json_settings_with_status() == (
        {"summarizationPrompt": "old"},
        True,
    )


class TestConfig(unittest.TestCase):
    def test_mistral_service_mapping_exists(self):
        self.assertIn("mistral", Config.SERVICE_API_KEY_MAP)
        self.assertIn("mistral_async", Config.SERVICE_API_KEY_MAP)
        self.assertIn("mistral", Config.SERVICE_LABELS)
        self.assertIn("mistral_async", Config.SERVICE_LABELS)
        self.assertEqual(Config.SERVICE_LABELS["mistral"], "Mistral (Segmented)")

    def test_smallest_service_mapping_exists(self):
        self.assertIn("smallest", Config.SERVICE_API_KEY_MAP)
        self.assertIn("smallest_async", Config.SERVICE_API_KEY_MAP)
        self.assertIn("smallest", Config.SERVICE_LABELS)
        self.assertIn("smallest_async", Config.SERVICE_LABELS)

    def test_azure_mai_service_mapping_exists(self):
        self.assertIn("azure_mai", Config.SERVICE_API_KEY_MAP)
        self.assertIn("azure_mai", Config.SERVICE_LABELS)

    def test_assemblyai_service_mapping_exists(self):
        self.assertIn("assemblyai", Config.SERVICE_API_KEY_MAP)
        self.assertIn("assemblyai_realtime", Config.SERVICE_API_KEY_MAP)
        self.assertIn("assemblyai", Config.SERVICE_LABELS)
        self.assertIn("assemblyai_realtime", Config.SERVICE_LABELS)

    def test_gemini_transcribe_service_mappings_and_models_exist(self):
        self.assertEqual(Config.SERVICE_API_KEY_MAP["gemini_stt"], "GOOGLE_API_KEY")
        self.assertEqual(Config.SERVICE_API_KEY_MAP["gemini_realtime"], "GOOGLE_API_KEY")
        self.assertEqual(Config.DEFAULT_GEMINI_STT_MODEL, "gemini-3.5-transcribe")
        self.assertEqual(Config.DEFAULT_GEMINI_REALTIME_STT_MODEL, "gemini-3.5-transcribe-live")
        models = Config.transcription_provider_models()
        self.assertEqual(models["gemini-stt"], Config.GEMINI_STT_MODEL)
        self.assertEqual(models["gemini-realtime"], Config.GEMINI_REALTIME_STT_MODEL)

    def test_openrouter_service_mapping_exists(self):
        self.assertIn("openrouter", Config.SERVICE_API_KEY_MAP)
        self.assertNotIn("openrouter", Config.SERVICE_LABELS)

    def test_openrouter_stt_reuses_one_key_and_pins_mai_model(self):
        self.assertEqual(Config.SERVICE_API_KEY_MAP["openrouter_stt"], "OPENROUTER_API_KEY")
        self.assertEqual(Config.SERVICE_LABELS["openrouter_stt"], "Microsoft MAI Transcribe via OpenRouter")
        self.assertEqual(Config.DEFAULT_OPENROUTER_STT_MODEL, "microsoft/mai-transcribe-2.5")
        self.assertEqual(
            Config.transcription_provider_models()["openrouter_stt"],
            "microsoft/mai-transcribe-2.5",
        )

    def test_aws_transcribe_is_not_supported(self):
        self.assertNotIn("aws", Config.SERVICE_API_KEY_MAP)
        self.assertNotIn("aws", Config.SERVICE_LABELS)

    def test_soniox_default_region_is_us(self):
        self.assertEqual(Config.DEFAULT_SONIOX_REGION, "us")

    def test_historical_soniox_models_are_registered_for_default_migration(self):
        self.assertIn("stt-async-preview", Config._LEGACY_DEFAULT_SONIOX_ASYNC_MODELS)
        self.assertIn("stt-async-v4", Config._LEGACY_DEFAULT_SONIOX_ASYNC_MODELS)
        self.assertIn("stt-rt-v3", Config._LEGACY_DEFAULT_SONIOX_RT_MODELS)
        self.assertIn("stt-rt-v4", Config._LEGACY_DEFAULT_SONIOX_RT_MODELS)

    def test_post_processing_default_model_is_cerebras_gemma(self):
        self.assertEqual(Config.DEFAULT_POST_PROCESSING_MODEL, "cerebras/gemma-4-31b")
        self.assertEqual(Config.DEFAULT_POST_PROCESSING_FALLBACK_MODEL, "minimax/minimax-m3:nitro")
        self.assertIn(Config.DEFAULT_POST_PROCESSING_FALLBACK_MODEL, Config.POST_PROCESSING_FALLBACK_MODELS)
        self.assertIn("google/gemini-2.5-flash-lite:nitro", Config._LEGACY_DEFAULT_POST_PROCESSING_MODELS)
        self.assertIn("openai/gpt-oss-120b", Config._LEGACY_DEFAULT_POST_PROCESSING_MODELS)


def test_bootstrap_runtime_env_reads_only_path_keys(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    (tmp_path / ".env").write_text(
        f"SCRIBER_DATA_DIR={data_dir}\n"
        "SCRIBER_LEGACY_DATA_DIR=C:\\Legacy\\Scriber\n"
        "SONIOX_API_KEY=should-not-bootstrap\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "repo_root", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_DATA_DIR", raising=False)
    monkeypatch.delenv("SCRIBER_LEGACY_DATA_DIR", raising=False)
    monkeypatch.delenv("SONIOX_API_KEY", raising=False)

    config_module._bootstrap_runtime_env()

    assert os.environ["SCRIBER_DATA_DIR"] == str(data_dir)
    assert os.environ["SCRIBER_LEGACY_DATA_DIR"] == "C:\\Legacy\\Scriber"
    assert "SONIOX_API_KEY" not in os.environ


def test_bootstrap_runtime_env_keeps_process_values(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("SCRIBER_DATA_DIR=C:\\Old\\Scriber\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "repo_root", lambda: tmp_path)
    monkeypatch.setenv("SCRIBER_DATA_DIR", "C:\\Process\\Scriber")

    config_module._bootstrap_runtime_env()

    assert os.environ["SCRIBER_DATA_DIR"] == "C:\\Process\\Scriber"


def test_persist_to_env_file_includes_text_injection_disable(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", True)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_DISABLE_TEXT_INJECTION=1" in target.read_text(encoding="utf-8")


def test_overlay_visualizer_style_is_validated_and_persisted(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setenv("SCRIBER_OVERLAY_VISUALIZER_STYLE", "bars")
    monkeypatch.setattr(Config, "OVERLAY_VISUALIZER_STYLE", "bars", raising=False)

    for style in ("energy_wave", "blue_flame", "blue_wave", "bars"):
        Config.set_overlay_visualizer_style(f" {style.upper()} ")
        Config.persist_to_env_file(str(target))

        assert style == Config.OVERLAY_VISUALIZER_STYLE
        assert os.environ["SCRIBER_OVERLAY_VISUALIZER_STYLE"] == style
        assert f"SCRIBER_OVERLAY_VISUALIZER_STYLE={style}" in target.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="bars.*energy_wave"):
        Config.set_overlay_visualizer_style("unknown")


def test_persist_to_env_file_includes_azure_mai_model(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "AZURE_MAI_MODEL", "MAI-Transcribe-2")

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_AZURE_MAI_MODEL=MAI-Transcribe-2" in target.read_text(encoding="utf-8").splitlines()


def test_persist_to_env_file_includes_openrouter_api_key(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "openrouter-secret", raising=False)

    Config.persist_to_env_file(str(target))

    assert "OPENROUTER_API_KEY=openrouter-secret" in target.read_text(encoding="utf-8")


def test_persist_to_env_file_includes_meta_model_api_key(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "MODEL_API_KEY", "meta-secret", raising=False)

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert contents.count("MODEL_API_KEY=") == 1
    assert "MODEL_API_KEY=meta-secret" in contents


@pytest.mark.parametrize(
    "value",
    [
        "Ticket #42, Scriber",
        "Müller # intern",
        "Preis ${HOME} x",
        " padded ",
        r"C:\Data #1\key.json",
        'it\'s "new"\nline',
    ],
)
def test_env_file_keeps_special_characters_across_a_restart(monkeypatch, tmp_path, value):
    from dotenv import load_dotenv

    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "CUSTOM_VOCAB", value)
    Config.persist_to_env_file(str(target))

    monkeypatch.delenv("SCRIBER_CUSTOM_VOCAB", raising=False)
    with patch.dict(os.environ):
        load_dotenv(target, interpolate=False)
        assert os.environ["SCRIBER_CUSTOM_VOCAB"] == value
    assert "load_dotenv(env_path(), interpolate=False)" in Path(config_module.__file__).read_text(encoding="utf-8")


def test_persist_to_env_file_includes_celeris_api_key(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "CELERIS_API_KEY", "celeris-secret", raising=False)

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert contents.count("CELERIS_API_KEY=") == 1
    assert "CELERIS_API_KEY=celeris-secret" in contents


def test_persist_to_env_file_includes_modulate_api_key(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "MODULATE_API_KEY", "modulate-secret", raising=False)

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert contents.count("MODULATE_API_KEY=") == 1
    assert "MODULATE_API_KEY=modulate-secret" in contents


def test_persist_to_env_file_includes_soniox_async_v6_default(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "SONIOX_ASYNC_MODEL", Config.DEFAULT_SONIOX_ASYNC_MODEL)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_SONIOX_ASYNC_MODEL=stt-async-v6" in target.read_text(encoding="utf-8")


def test_persist_to_env_file_includes_soniox_realtime_v6_default(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "SONIOX_RT_MODEL", Config.DEFAULT_SONIOX_RT_MODEL)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_SONIOX_RT_MODEL=stt-rt-v6" in target.read_text(encoding="utf-8")


def test_persist_to_env_file_includes_soniox_region(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "SONIOX_REGION", "eu", raising=False)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_SONIOX_REGION=eu" in target.read_text(encoding="utf-8")


def test_meeting_transcription_mode_is_validated_and_persisted(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    monkeypatch.setenv("SCRIBER_MEETING_TRANSCRIPTION_MODE", "live_final")

    Config.set_meeting_transcription_mode(" FINAL_ONLY ")
    Config.persist_to_env_file(str(target))

    assert Config.MEETING_TRANSCRIPTION_MODE == "final_only"
    assert config_module._json_settings["meetingTranscriptionMode"] == "final_only"
    assert "SCRIBER_MEETING_TRANSCRIPTION_MODE=final_only" in target.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="live_final or final_only"):
        Config.set_meeting_transcription_mode("minute_chunks")


def test_persist_to_env_file_includes_assemblyai_models(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "ASSEMBLYAI_ASYNC_MODEL", Config.DEFAULT_ASSEMBLYAI_ASYNC_MODEL)
    monkeypatch.setattr(Config, "ASSEMBLYAI_RT_MODEL", Config.DEFAULT_ASSEMBLYAI_RT_MODEL)

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert "SCRIBER_ASSEMBLYAI_ASYNC_MODEL=assemblyai-stt-3-7" in contents
    assert "SCRIBER_ASSEMBLYAI_RT_MODEL=assemblyai-stt-3-7-realtime-agent" in contents


@pytest.mark.parametrize(
    ("env_name", "legacy_value", "expected", "legacy_set"),
    [
        (
            "SCRIBER_SONIOX_ASYNC_MODEL",
            "stt-async-v5",
            Config.DEFAULT_SONIOX_ASYNC_MODEL,
            Config._LEGACY_DEFAULT_SONIOX_ASYNC_MODELS,
        ),
        (
            "SCRIBER_SONIOX_RT_MODEL",
            "stt-rt-v5",
            Config.DEFAULT_SONIOX_RT_MODEL,
            Config._LEGACY_DEFAULT_SONIOX_RT_MODELS,
        ),
        (
            "SCRIBER_ASSEMBLYAI_ASYNC_MODEL",
            "universal-3-5-pro",
            Config.DEFAULT_ASSEMBLYAI_ASYNC_MODEL,
            Config._LEGACY_DEFAULT_ASSEMBLYAI_ASYNC_MODELS,
        ),
        (
            "SCRIBER_ASSEMBLYAI_RT_MODEL",
            "universal-3-5-pro",
            Config.DEFAULT_ASSEMBLYAI_RT_MODEL,
            Config._LEGACY_DEFAULT_ASSEMBLYAI_RT_MODELS,
        ),
        (
            "SCRIBER_MISTRAL_ASYNC_MODEL",
            "voxtral-mini-2602",
            Config.DEFAULT_MISTRAL_ASYNC_MODEL,
            Config._LEGACY_DEFAULT_MISTRAL_MODELS,
        ),
        (
            "SCRIBER_OPENAI_STT_MODEL",
            "gpt-4o-mini-transcribe-2025-12-15",
            Config.DEFAULT_OPENAI_STT_MODEL,
            Config._LEGACY_DEFAULT_OPENAI_STT_MODELS,
        ),
        (
            "SCRIBER_OPENAI_REALTIME_STT_MODEL",
            "gpt-realtime-whisper",
            Config.DEFAULT_OPENAI_REALTIME_STT_MODEL,
            Config._LEGACY_DEFAULT_OPENAI_REALTIME_STT_MODELS,
        ),
    ],
)
def test_stt_legacy_dotenv_defaults_auto_upgrade(monkeypatch, env_name, legacy_value, expected, legacy_set):
    monkeypatch.setenv(env_name, legacy_value)
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    assert config_module._versioned_model_env(env_name, expected, legacy_dotenv_defaults=legacy_set) == expected


def test_persist_to_env_file_includes_gemini_transcribe_models(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "GEMINI_STT_MODEL", Config.DEFAULT_GEMINI_STT_MODEL)
    monkeypatch.setattr(Config, "GEMINI_REALTIME_STT_MODEL", Config.DEFAULT_GEMINI_REALTIME_STT_MODEL)

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert "SCRIBER_GEMINI_STT_MODEL=gemini-3.5-transcribe" in contents
    assert "SCRIBER_GEMINI_REALTIME_STT_MODEL=gemini-3.5-transcribe-live" in contents


def test_gemini_legacy_dotenv_default_is_upgraded(monkeypatch):
    name = "SCRIBER_GEMINI_STT_MODEL"
    monkeypatch.setenv(name, "gemini-2.5-flash")
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    assert (
        config_module._versioned_model_env(
            name,
            Config.DEFAULT_GEMINI_STT_MODEL,
            legacy_dotenv_defaults=Config._LEGACY_DEFAULT_GEMINI_STT_MODELS,
        )
        == Config.DEFAULT_GEMINI_STT_MODEL
    )


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.5-pro"])
def test_gemini_explicit_process_model_override_is_preserved_for_provider_validation(monkeypatch, model):
    name = "SCRIBER_GEMINI_STT_MODEL"
    monkeypatch.setenv(name, model)
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset({name}))

    assert (
        config_module._versioned_model_env(
            name,
            Config.DEFAULT_GEMINI_STT_MODEL,
            legacy_dotenv_defaults=Config._LEGACY_DEFAULT_GEMINI_STT_MODELS,
        )
        == model
    )


def test_gemini_current_transcribe_model_is_preserved(monkeypatch):
    name = "SCRIBER_GEMINI_STT_MODEL"
    monkeypatch.setenv(name, Config.DEFAULT_GEMINI_STT_MODEL)
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset({name}))

    assert (
        config_module._versioned_model_env(
            name,
            Config.DEFAULT_GEMINI_STT_MODEL,
            legacy_dotenv_defaults=Config._LEGACY_DEFAULT_GEMINI_STT_MODELS,
        )
        == Config.DEFAULT_GEMINI_STT_MODEL
    )


def test_persist_to_env_file_includes_post_processing_settings(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "POST_PROCESSING_ENABLED", True)
    monkeypatch.setattr(Config, "POST_PROCESSING_HOTKEY", "ctrl+shift+p")
    monkeypatch.setattr(Config, "POST_PROCESSING_MODEL", "gemini-flash-latest")
    monkeypatch.setattr(Config, "POST_PROCESSING_FALLBACK_MODEL", "z-ai/glm-5.3-flash:nitro")

    Config.persist_to_env_file(str(target))

    contents = target.read_text(encoding="utf-8")
    assert "SCRIBER_POST_PROCESSING_ENABLED=1" in contents
    assert "SCRIBER_POST_PROCESSING_HOTKEY=ctrl+shift+p" in contents
    assert "SCRIBER_POST_PROCESSING_MODEL=gemini-flash-latest" in contents
    assert "SCRIBER_POST_PROCESSING_FALLBACK_MODEL=z-ai/glm-5.3-flash:nitro" in contents


def test_persist_to_env_file_includes_vad_segmentation_setting(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "SEGMENT_SPEECH_WITH_VAD", True)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_SEGMENT_SPEECH_WITH_VAD=1" in target.read_text(encoding="utf-8")


def test_transcription_provider_models_expose_effective_provider_names(monkeypatch):
    monkeypatch.setattr(Config, "SONIOX_RT_MODEL", "stt-rt-custom")
    monkeypatch.setattr(Config, "SONIOX_ASYNC_MODEL", "stt-async-custom")
    monkeypatch.setattr(
        Config,
        "MISTRAL_RT_MODEL",
        "voxtral-mini-transcribe-realtime-2602",
    )
    monkeypatch.setattr(Config, "MISTRAL_ASYNC_MODEL", "voxtral-mini-2602")
    monkeypatch.setattr(Config, "OPENAI_REALTIME_STT_MODEL", "realtime-custom")

    models = Config.transcription_provider_models()

    assert models["soniox-realtime"] == "stt-rt-custom"
    assert models["soniox-async"] == "stt-async-custom"
    assert models["modulate-realtime"] == "velma-2-stt-streaming"
    assert models["modulate-async"] == "velma-2-stt-batch"
    assert models["mistral-realtime"] == "voxtral-mini-2602"
    assert models["openai"] == "realtime-custom"
    assert models["google"] == "latest_long"
    assert models["groq"] == "whisper-large-v3-turbo"
    assert models["speechmatics"] == "linden-1"
    assert models["gladia-async"] == "provider default (Gladia Pre-recorded API v2)"


def test_persist_to_env_file_includes_youtube_caption_preference(monkeypatch, tmp_path):
    target = tmp_path / ".env"
    monkeypatch.setattr(Config, "YOUTUBE_PREFER_CAPTIONS", False)

    Config.persist_to_env_file(str(target))

    assert "SCRIBER_YOUTUBE_PREFER_CAPTIONS=0" in target.read_text(encoding="utf-8")


def test_json_setting_setters_are_batched_until_explicit_persist(monkeypatch, tmp_path):
    target = tmp_path / "settings.json"
    writes = []
    monkeypatch.setattr(config_module, "_JSON_SETTINGS_PATH", target)
    monkeypatch.setattr(
        config_module,
        "_atomic_write_text",
        lambda path, content: writes.append((Path(path), content)),
    )
    monkeypatch.setattr(config_module, "_json_settings_migration_pending", True)
    monkeypatch.setattr(
        Config,
        "POST_PROCESSING_FALLBACK_MODEL",
        Config.DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
    )

    Config.set_post_processing_enabled(False)
    Config.set_post_processing_engine("local")
    Config.set_local_polishing_variant("qad_q4_0")
    Config.set_summarization_model("custom/summary-model")
    Config.set_post_processing_model("test/model")
    Config.set_post_processing_fallback_model("z-ai/glm-5.3-flash:nitro")
    Config.set_segment_speech_with_vad(True)
    Config.set_youtube_prefer_captions(False)

    assert writes == []
    assert Config.json_settings_migration_pending() is True
    Config.persist_json_settings()
    assert len(writes) == 1
    assert Config.json_settings_migration_pending() is False
    assert writes[0][0] == target
    assert '"summarizationModel": "custom/summary-model"' in writes[0][1]
    assert '"postProcessingModel": "test/model"' in writes[0][1]
    assert '"postProcessingFallbackModel": "z-ai/glm-5.3-flash:nitro"' in writes[0][1]
    assert '"postProcessingEngine": "local"' in writes[0][1]
    assert '"localPolishingVariant": "qad_q4_0"' in writes[0][1]
    assert '"youtubePreferCaptions": false' in writes[0][1]


def test_local_polishing_settings_reject_unknown_values():
    with pytest.raises(ValueError, match="post-processing engine"):
        Config.set_post_processing_engine("automatic")
    with pytest.raises(ValueError, match="local polishing variant"):
        Config.set_local_polishing_variant("q4_k_m")
    with pytest.raises(ValueError, match="local polishing variant"):
        Config.set_local_polishing_variant("bf16")
    with pytest.raises(ValueError, match="fallback model"):
        Config.set_post_processing_fallback_model("cerebras/gemma-4-31b")


def test_retired_local_polishing_variants_migrate_to_qad_q4_0(monkeypatch):
    settings = {"localPolishingVariant": "bf16"}

    assert config_module._migrate_local_polishing_variant(settings) is True
    assert settings == {"localPolishingVariant": "qad_q4_0"}
    assert config_module._migrate_local_polishing_variant(settings) is False

    monkeypatch.setenv("SCRIBER_LOCAL_POLISHING_VARIANT", "q8_0")
    monkeypatch.setattr(config_module, "_PROCESS_ENV_KEYS_BEFORE_DOTENV", frozenset())
    monkeypatch.setattr(config_module, "_env_settings_migration_pending", False)

    assert config_module._migrated_local_polishing_variant_env() == "qad_q4_0"
    assert os.environ["SCRIBER_LOCAL_POLISHING_VARIANT"] == "qad_q4_0"
    assert config_module._env_settings_migration_pending is True


def test_atomic_write_cleans_unique_temporary_file_after_replace_failure(monkeypatch, tmp_path):
    target = tmp_path / "settings.json"
    target.write_text("old", encoding="utf-8")

    def _fail_replace(_source, _target):
        raise OSError("replace failed")

    monkeypatch.setattr(config_module.os, "replace", _fail_replace)

    try:
        config_module._atomic_write_text(target, "new")
    except OSError as exc:
        assert str(exc) == "replace failed"
    else:
        raise AssertionError("replace failure must propagate")

    assert target.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob(".settings.json.*.tmp")) == []
