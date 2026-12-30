import json
import math
import os
import threading
from contextlib import suppress
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from dotenv import dotenv_values, load_dotenv

from src import cohere_model as cohere
from src.runtime.paths import env_path, migrate_legacy_runtime_data, repo_root, settings_path
from src.soniox_region import (
    DEFAULT_SONIOX_REGION as SONIOX_DEFAULT_REGION,
    normalize_soniox_region,
)

_BOOTSTRAP_ENV_KEYS = {
    "SCRIBER_AUTO_MIGRATE_LEGACY_DATA",
    "SCRIBER_DATA_DIR",
    "SCRIBER_LEGACY_DATA_DIR",
    "SCRIBER_SKIP_LEGACY_DATA_MIGRATION",
}


def _bootstrap_runtime_env() -> None:
    """Load only path-related env vars needed before the canonical .env path exists."""
    legacy_env = repo_root() / ".env"
    if not legacy_env.is_file():
        return
    for key, value in dotenv_values(legacy_env).items():
        if key in _BOOTSTRAP_ENV_KEYS and value is not None and key not in os.environ:
            os.environ[key] = value


_bootstrap_runtime_env()
migrate_legacy_runtime_data()
# Keep track of values supplied by the supervising process before loading the
# writable runtime .env. Historical Scriber releases persisted their then-
# current provider defaults there, so the source matters when upgrading them:
# generated legacy defaults should follow the app, while an explicit process
# override remains available for temporary provider compatibility.
_PROCESS_ENV_KEYS_BEFORE_DOTENV = frozenset(os.environ)
# Scriber writes these values itself. "${...}" in one of them is ordinary text.
load_dotenv(env_path(), interpolate=False)

# JSON settings file for complex values (multi-line prompts, etc.)
_JSON_SETTINGS_PATH = settings_path()
_SETTINGS_FILE_LOCK = threading.Lock()
_MAX_JSON_SETTINGS_BYTES = 1024 * 1024
DEFAULT_LIVE_MIC_HOTKEY = "ctrl+shift+d"
DEFAULT_POST_PROCESSING_HOTKEY = "ctrl+shift+f"
DEFAULT_MEETING_HOTKEY = "ctrl+shift+m"
RETIRED_META_CONTRIBUTOR_MODELS = frozenset({"muse-spark-1.2-contributor", "muse-spark-1.3-contributor"})
_RETIRED_BUILTIN_LANGUAGE_MODELS = {
    "z-ai/glm-5.2": "z-ai/glm-5.3-flash:nitro",
    "z-ai/glm-5.2:nitro": "z-ai/glm-5.3-flash:nitro",
    "muse-spark-1.2": "muse-spark-1.3",
    **dict.fromkeys(RETIRED_META_CONTRIBUTOR_MODELS, "muse-spark-1.3"),
}
DEFAULT_LOCAL_POLISHING_VARIANT = "qad_q4_0"
_env_settings_migration_pending = False


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)) or default)
    except TypeError, ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _env_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)) or default)
    except TypeError, ValueError:
        value = default
    if not math.isfinite(value):
        value = default
    return max(minimum, min(maximum, value))


def _versioned_model_env(
    name: str,
    default: str,
    *,
    legacy_dotenv_defaults: set[str] | frozenset[str],
) -> str:
    """Resolve a provider model while upgrading historical persisted defaults.

    The app writes model defaults to its canonical ``.env`` file. Without a
    migration, that turns an old release default into a permanent override on
    every later release. Only known defaults loaded from that file are
    upgraded. A non-empty value supplied by the parent process is normally
    intentional and remains untouched. An incompatible explicit override is
    rejected at the provider boundary before billable work starts instead of
    being silently replaced while configuration loads.
    """
    global _env_settings_migration_pending
    raw = str(os.getenv(name, default) or "").strip()
    if not raw:
        os.environ[name] = default
        if name not in _PROCESS_ENV_KEYS_BEFORE_DOTENV:
            _env_settings_migration_pending = True
        return default
    is_legacy = raw.casefold() in {value.casefold() for value in legacy_dotenv_defaults}
    if is_legacy and name not in _PROCESS_ENV_KEYS_BEFORE_DOTENV:
        os.environ[name] = default
        _env_settings_migration_pending = True
        return default
    return raw


def _migrate_retired_builtin_language_model(value: object) -> str:
    """Upgrade exact retired built-ins while preserving custom model codes."""
    raw = str(value or "").strip()
    return _RETIRED_BUILTIN_LANGUAGE_MODELS.get(raw.casefold(), raw)


def _migrated_builtin_language_model_env(name: str, default: str = "") -> str:
    """Resolve a built-in model env value and durably flag retired settings."""
    global _env_settings_migration_pending
    raw = str(os.getenv(name, default) or "").strip()
    migrated = _migrate_retired_builtin_language_model(raw)
    if migrated != raw:
        os.environ[name] = migrated
        if name not in _PROCESS_ENV_KEYS_BEFORE_DOTENV:
            _env_settings_migration_pending = True
    return migrated


def _migrated_local_polishing_variant_env() -> str:
    """Retire every former local precision choice in favor of QAD Q4_0."""

    global _env_settings_migration_pending
    name = "SCRIBER_LOCAL_POLISHING_VARIANT"
    raw = str(os.getenv(name, DEFAULT_LOCAL_POLISHING_VARIANT) or "").strip().lower()
    if raw == DEFAULT_LOCAL_POLISHING_VARIANT:
        return raw
    os.environ[name] = DEFAULT_LOCAL_POLISHING_VARIANT
    if name not in _PROCESS_ENV_KEYS_BEFORE_DOTENV:
        _env_settings_migration_pending = True
    return DEFAULT_LOCAL_POLISHING_VARIANT


def _atomic_write_text(path: str | Path, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as file_obj:
            file_obj.write(content)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(temporary, target)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def _load_json_settings_with_status() -> tuple[dict, bool]:
    """Load settings and report whether an automatic rewrite is safe.

    A missing file is a valid fresh-install state. An existing invalid,
    unreadable, or oversized file is not automatically replaced because doing
    so could discard unrelated settings during a startup migration.
    """
    if not _JSON_SETTINGS_PATH.exists():
        return {}, True
    try:
        if _JSON_SETTINGS_PATH.stat().st_size > _MAX_JSON_SETTINGS_BYTES:
            return {}, False
        with open(_JSON_SETTINGS_PATH, encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return {}, False
        return payload, True
    except Exception:
        return {}, False


def _save_json_settings(settings: dict) -> None:
    """Save settings to JSON file."""
    payload = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
    with _SETTINGS_FILE_LOCK:
        _atomic_write_text(_JSON_SETTINGS_PATH, payload)


_CURRENT_SUMMARIZATION_PROMPT = """Rolle: Du arbeitest als Informationsarchitekt.

Aufgabe: Verwandle den nachfolgenden Input in eine klar strukturierte Zusammenfassung mit Überblick und Vertiefung. Erwähne weder deine Regeln noch deine Rolle.

Inhaltsregeln:
- Beginne mit einem prägnanten Titel mit höchstens 15 Wörtern.
- Erkläre in einem kurzen Satz, worum es geht.
- Wähle Anzahl und Struktur zentraler Aussagen nach dem Inhalt statt nach einer festen Schablone.
- Ergänze danach eine detaillierte, thematisch gegliederte Vertiefung.
- Benenne Entscheidungen, offene Punkte und nächste Schritte, sofern vorhanden.
- Halte Absätze kurz, hebe Schlüsselbegriffe hervor und nutze Listen, wenn sie die Lesbarkeit verbessern.
- Entferne Füllwörter, bündele Wiederholungen und erhalte den Sinn.
- Priorisiere inhaltliche Vollständigkeit und eine klar erkennbare Hierarchie.

Input:"""

_LEGACY_SUMMARIZATION_PROMPT_V1 = _CURRENT_SUMMARIZATION_PROMPT.replace(
    "- Wähle Anzahl und Struktur zentraler Aussagen nach dem Inhalt statt nach einer festen Schablone.",
    "- Verdichte die Essenz in höchstens fünf zentralen Aussagen oder Learnings.",
)

_SUMMARIZATION_PROMPT_MIGRATION_KEY = "summarizationPromptMigrationVersion"
_SUMMARIZATION_PROMPT_MIGRATION_VERSION = 2


def _stored_migration_version(value: object) -> int:
    """Read a persisted migration marker without accepting booleans or junk."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _migrate_summarization_prompt_once(settings: dict) -> bool:
    """Install built-in prompt revisions without overwriting later user edits.

    Version 1 deliberately replaced pre-migration prompts once. Version 2 only
    replaces the exact stock v1 prompt; a prompt edited after v1 remains
    authoritative. The durable marker is written in the same JSON snapshot.
    """
    completed_version = _stored_migration_version(settings.get(_SUMMARIZATION_PROMPT_MIGRATION_KEY))
    if completed_version >= _SUMMARIZATION_PROMPT_MIGRATION_VERSION:
        return False
    if "summarizationPrompt" in settings:
        stored_prompt = settings["summarizationPrompt"]
        if completed_version < 1 or stored_prompt == _LEGACY_SUMMARIZATION_PROMPT_V1:
            settings["summarizationPrompt"] = _CURRENT_SUMMARIZATION_PROMPT
    settings[_SUMMARIZATION_PROMPT_MIGRATION_KEY] = _SUMMARIZATION_PROMPT_MIGRATION_VERSION
    return True


def _migrate_builtin_language_models(settings: dict) -> bool:
    """Upgrade exact retired built-ins without rewriting user model codes."""
    changed = False
    for key in ("summarizationModel", "meetingAnalysisModel", "postProcessingModel", "postProcessingFallbackModel"):
        if key not in settings:
            continue
        current = settings[key]
        migrated = _migrate_retired_builtin_language_model(current)
        if migrated and migrated != current:
            settings[key] = migrated
            changed = True
    return changed


def _migrate_local_polishing_variant(settings: dict) -> bool:
    """Replace persisted Gemma precision choices with the sole LFM QAD model."""

    if "localPolishingVariant" not in settings:
        return False
    current = str(settings.get("localPolishingVariant") or "").strip().lower()
    if current == DEFAULT_LOCAL_POLISHING_VARIANT:
        return False
    settings["localPolishingVariant"] = DEFAULT_LOCAL_POLISHING_VARIANT
    return True


_json_settings, _json_settings_rewrite_safe = _load_json_settings_with_status()
_json_settings_migration_pending = False
if _json_settings_rewrite_safe:
    _json_settings_migration_pending = _migrate_summarization_prompt_once(_json_settings)
    _json_settings_migration_pending = (
        _migrate_builtin_language_models(_json_settings) or _json_settings_migration_pending
    )
    _json_settings_migration_pending = (
        _migrate_local_polishing_variant(_json_settings) or _json_settings_migration_pending
    )
_local_polishing_variant_env = _migrated_local_polishing_variant_env()


def _stored_shortcut(name: str, default: str) -> str:
    # Older, hand-edited settings may contain a JSON value other than text.
    # Leave it on disk until the user explicitly saves a replacement.
    value = _json_settings.get(name)
    return value if isinstance(value, str) and value.strip() else default


class Config:
    DEFAULT_LOCAL_POLISHING_VARIANT = DEFAULT_LOCAL_POLISHING_VARIANT
    DEFAULT_SONIOX_ASYNC_MODEL = "stt-async-v6"
    DEFAULT_SONIOX_RT_MODEL = "stt-rt-v6"
    DEFAULT_SONIOX_REGION = SONIOX_DEFAULT_REGION
    _LEGACY_DEFAULT_SONIOX_ASYNC_MODELS: ClassVar[set[str]] = {
        "stt-async-preview",
        "stt-async-v3",
        "stt-async-v4",
        "stt-async-v5",
    }
    _LEGACY_DEFAULT_SONIOX_RT_MODELS: ClassVar[set[str]] = {"stt-rt-v3", "stt-rt-v4", "stt-rt-v5"}
    DEFAULT_ASSEMBLYAI_ASYNC_MODEL = "assemblyai-stt-3-7"
    DEFAULT_ASSEMBLYAI_RT_MODEL = "assemblyai-stt-3-7-realtime-agent"
    _LEGACY_DEFAULT_ASSEMBLYAI_ASYNC_MODELS: ClassVar[set[str]] = {
        "universal-3-pro",
        "universal-3-5-pro",
    }
    _LEGACY_DEFAULT_ASSEMBLYAI_RT_MODELS: ClassVar[set[str]] = {
        "u3-rt-pro",
        "universal-3-5-pro",
    }
    DEFAULT_MISTRAL_ASYNC_MODEL = "voxtral-small-transcribe-3-0"
    DEFAULT_MISTRAL_RT_MODEL = "voxtral-small-transcribe-3-0"
    _LEGACY_DEFAULT_MISTRAL_MODELS: ClassVar[set[str]] = {
        "voxtral-mini-2507",
        "voxtral-mini-transcribe-2507",
        "voxtral-mini-2602",
    }
    DEFAULT_OPENAI_REALTIME_STT_MODEL = "gpt-live-transcribe"
    DEFAULT_OPENAI_STT_MODEL = "gpt-transcribe"
    _LEGACY_DEFAULT_OPENAI_REALTIME_STT_MODELS: ClassVar[set[str]] = {"gpt-realtime-whisper"}
    _LEGACY_DEFAULT_OPENAI_STT_MODELS: ClassVar[set[str]] = {
        "gpt-4o-mini-transcribe",
        "gpt-4o-mini-transcribe-2025-12-15",
        "gpt-4o-transcribe",
        "whisper-1",
    }
    DEFAULT_ELEVENLABS_RT_MODEL = "scribe_v3_live"
    DEFAULT_AZURE_MAI_MODEL = "MAI-Transcribe-2.5"
    DEFAULT_OPENROUTER_STT_MODEL = "microsoft/mai-transcribe-2.5"
    DEFAULT_GEMINI_STT_MODEL = "gemini-3.5-transcribe"
    DEFAULT_GEMINI_REALTIME_STT_MODEL = "gemini-3.5-transcribe-live"
    DEFAULT_META_STT_MODEL = "muse-voice-transcribe-1.0"
    META_STT_MODEL = os.getenv("SCRIBER_META_STT_MODEL", DEFAULT_META_STT_MODEL)
    _LEGACY_DEFAULT_GEMINI_STT_MODELS: ClassVar[set[str]] = {"gemini-2.5-flash"}
    _LEGACY_DEFAULT_AZURE_MAI_MODELS: ClassVar[set[str]] = {"mai-transcribe-1.5", "MAI-Transcribe-2"}

    # API Keys
    SONIOX_API_KEY = os.getenv("SONIOX_API_KEY")
    MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY")
    SMALLEST_API_KEY = os.getenv("SMALLEST_API_KEY")
    ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY")
    ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
    GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")  # For Gemini
    GOOGLE_APPLICATION_CREDENTIALS = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")  # For Cloud STT
    YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")  # For Youtube Data API (future Youtube tab)

    DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
    MODEL_API_KEY = os.getenv("MODEL_API_KEY")
    CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY")
    CELERIS_API_KEY = os.getenv("CELERIS_API_KEY")
    AZURE_MAI_SPEECH_KEY = os.getenv("AZURE_MAI_SPEECH_KEY")
    AZURE_MAI_REGION = os.getenv("SCRIBER_AZURE_MAI_REGION", "northeurope")
    AZURE_MAI_MODEL = _versioned_model_env(
        "SCRIBER_AZURE_MAI_MODEL",
        DEFAULT_AZURE_MAI_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_AZURE_MAI_MODELS,
    )
    GLADIA_API_KEY = os.getenv("GLADIA_API_KEY")
    GROQ_API_KEY = os.getenv("GROQ_API_KEY")
    SPEECHMATICS_API_KEY = os.getenv("SPEECHMATICS_API_KEY")
    MODULATE_API_KEY = os.getenv("MODULATE_API_KEY")

    # Application settings
    HOTKEY = os.getenv("SCRIBER_HOTKEY", DEFAULT_LIVE_MIC_HOTKEY)
    DEFAULT_STT_SERVICE = os.getenv("SCRIBER_DEFAULT_STT", "soniox")
    SONIOX_MODE = os.getenv("SCRIBER_SONIOX_MODE", "realtime").lower()  # realtime | async
    SONIOX_REGION = normalize_soniox_region(os.getenv("SCRIBER_SONIOX_REGION"))
    SONIOX_ASYNC_MODEL = _versioned_model_env(
        "SCRIBER_SONIOX_ASYNC_MODEL",
        DEFAULT_SONIOX_ASYNC_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_SONIOX_ASYNC_MODELS,
    )
    SONIOX_RT_MODEL = _versioned_model_env(
        "SCRIBER_SONIOX_RT_MODEL",
        DEFAULT_SONIOX_RT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_SONIOX_RT_MODELS,
    )
    ASSEMBLYAI_ASYNC_MODEL = _versioned_model_env(
        "SCRIBER_ASSEMBLYAI_ASYNC_MODEL",
        DEFAULT_ASSEMBLYAI_ASYNC_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_ASSEMBLYAI_ASYNC_MODELS,
    )
    ASSEMBLYAI_RT_MODEL = _versioned_model_env(
        "SCRIBER_ASSEMBLYAI_RT_MODEL",
        DEFAULT_ASSEMBLYAI_RT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_ASSEMBLYAI_RT_MODELS,
    )
    MISTRAL_RT_MODEL = _versioned_model_env(
        "SCRIBER_MISTRAL_RT_MODEL",
        DEFAULT_MISTRAL_RT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_MISTRAL_MODELS,
    )
    MISTRAL_ASYNC_MODEL = _versioned_model_env(
        "SCRIBER_MISTRAL_ASYNC_MODEL",
        DEFAULT_MISTRAL_ASYNC_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_MISTRAL_MODELS,
    )
    DEEPGRAM_MODEL = os.getenv("SCRIBER_DEEPGRAM_MODEL", "nova-3")
    GEMINI_STT_MODEL = _versioned_model_env(
        "SCRIBER_GEMINI_STT_MODEL",
        DEFAULT_GEMINI_STT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_GEMINI_STT_MODELS,
    )
    GEMINI_REALTIME_STT_MODEL = os.getenv(
        "SCRIBER_GEMINI_REALTIME_STT_MODEL",
        DEFAULT_GEMINI_REALTIME_STT_MODEL,
    )
    DEBUG = os.getenv("SCRIBER_DEBUG", "0") in ("1", "true", "True")
    DIAGNOSTIC_LOGGING_ENABLED = os.getenv("SCRIBER_DIAGNOSTIC_LOGGING_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }
    LANGUAGE = os.getenv("SCRIBER_LANGUAGE", "auto")
    MIC_DEVICE = os.getenv("SCRIBER_MIC_DEVICE", "default")
    FAVORITE_MIC = os.getenv("SCRIBER_FAVORITE_MIC", "")  # Preferred mic - used when available
    MIC_ALWAYS_ON = os.getenv("SCRIBER_MIC_ALWAYS_ON", "0") in ("1", "true", "True")
    SEGMENT_SPEECH_WITH_VAD = str(
        _json_settings.get("segmentSpeechWithVad", os.getenv("SCRIBER_SEGMENT_SPEECH_WITH_VAD", "0"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    MIC_AUTO_STOP_ENABLED = str(_json_settings.get("micAutoStopEnabled", False)).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    _mic_auto_stop_seconds = _json_settings.get("micAutoStopSilenceSeconds", 5)
    MIC_AUTO_STOP_SILENCE_SECONDS = (
        _mic_auto_stop_seconds if type(_mic_auto_stop_seconds) is int and 1 <= _mic_auto_stop_seconds <= 10 else 5
    )
    MIC_POST_RECORDING_PREWARM_SECONDS = _env_float(
        "SCRIBER_MIC_POST_RECORDING_PREWARM_SECONDS",
        120.0,
        minimum=0.0,
        maximum=600.0,
    )
    MIC_BLOCK_SIZE = _env_int("SCRIBER_MIC_BLOCK_SIZE", 512, minimum=128, maximum=4096)
    MIC_PREBUFFER_MS = _env_int("SCRIBER_MIC_PREBUFFER_MS", 400, minimum=0, maximum=2000)
    # Text injection method:
    #   "sendinput" - Windows SendInput API, instant batch injection (~10ms for any length)
    #   "paste" - Clipboard + Ctrl+V, fast and reliable
    #   "tauri" - Opt-in Tauri shell IPC clipboard + Ctrl+V path
    #   "type" - Character-by-character keystrokes (slowest, most compatible)
    #   "auto" - Current default: Python clipboard paste, with Python fallbacks
    INJECT_METHOD = os.getenv("SCRIBER_INJECT_METHOD", "auto").lower()  # auto | sendinput | paste | type | tauri
    DISABLE_TEXT_INJECTION = os.getenv("SCRIBER_DISABLE_TEXT_INJECTION", "0") in ("1", "true", "True")
    INJECT_TARGET_TITLE = os.getenv("SCRIBER_INJECT_TARGET_TITLE", "").strip()
    # Clipboard paste tuning (Windows). Some apps (Word/Outlook) process paste asynchronously.
    PASTE_PRE_DELAY_MS = _env_int("SCRIBER_PASTE_PRE_DELAY_MS", 80, minimum=0, maximum=5000)
    PASTE_RESTORE_DELAY_MS = _env_int("SCRIBER_PASTE_RESTORE_DELAY_MS", 1500, minimum=0, maximum=60_000)
    # Restore as soon as the intended Win32 consumer has read and released the
    # temporary clipboard; the delay above remains the unconfirmed-reader fallback.
    PASTE_ACKNOWLEDGED_RESTORE = os.getenv("SCRIBER_PASTE_ACKNOWLEDGED_RESTORE", "1") not in ("0", "false", "False")
    # Per-user opt-in. Some browsers and WebView2 apps read through an
    # anonymous worker. They cannot provide an authenticated reader HWND.
    FAST_CLIPBOARD_PASTE = os.getenv("SCRIBER_FAST_CLIPBOARD_PASTE", "0") == "1"

    # Local providers map to None: they need no API key.
    SERVICE_API_KEY_MAP: ClassVar[dict[str, str | None]] = {
        "soniox": "SONIOX_API_KEY",
        "soniox_async": "SONIOX_API_KEY",
        "gemini_stt": "GOOGLE_API_KEY",
        "gemini_realtime": "GOOGLE_API_KEY",
        "mistral": "MISTRAL_API_KEY",
        "mistral_async": "MISTRAL_API_KEY",
        "smallest": "SMALLEST_API_KEY",
        "smallest_async": "SMALLEST_API_KEY",
        "assemblyai": "ASSEMBLYAI_API_KEY",
        "assemblyai_realtime": "ASSEMBLYAI_API_KEY",
        "elevenlabs": "ELEVENLABS_API_KEY",
        "deepgram": "DEEPGRAM_API_KEY",
        "deepgram_async": "DEEPGRAM_API_KEY",
        "openai": "OPENAI_API_KEY",
        "openai_async": "OPENAI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "openrouter_stt": "OPENROUTER_API_KEY",
        "meta": "MODEL_API_KEY",
        "cerebras": "CEREBRAS_API_KEY",
        "celeris": "CELERIS_API_KEY",
        "azure_mai": "AZURE_MAI_SPEECH_KEY",
        "gladia": "GLADIA_API_KEY",
        "gladia_async": "GLADIA_API_KEY",
        "groq": "GROQ_API_KEY",
        "speechmatics": "SPEECHMATICS_API_KEY",
        "speechmatics_async": "SPEECHMATICS_API_KEY",
        "modulate": "MODULATE_API_KEY",
        "modulate_async": "MODULATE_API_KEY",
        "meta_stt": "MODEL_API_KEY",
        "meta_stt_async": "MODEL_API_KEY",
        "onnx_local": None,  # No API key needed for local models
    }

    SERVICE_LABELS: ClassVar[dict[str, str]] = {
        "soniox": "Soniox",
        "soniox_async": "Soniox (Async)",
        "gemini_stt": "Gemini 3.5 Transcribe",
        "gemini_realtime": "Gemini 3.5 Transcribe Live",
        "mistral": "Mistral (Segmented)",
        "mistral_async": "Mistral (Async)",
        "smallest": "Smallest AI (Realtime)",
        "smallest_async": "Smallest AI (Async)",
        "assemblyai": "AssemblyAI STT-3.7",
        "assemblyai_realtime": "AssemblyAI STT-3.7 Realtime",
        "google": "Google Cloud",
        "elevenlabs": "ElevenLabs",
        "deepgram": "Deepgram (Streaming)",
        "deepgram_async": "Deepgram (Async)",
        "openai": "OpenAI Realtime",
        "openai_async": "OpenAI Batch",
        "openrouter_stt": "Microsoft MAI Transcribe via OpenRouter",
        "azure_mai": "Microsoft MAI Transcribe",
        "gladia": "Gladia (Streaming)",
        "gladia_async": "Gladia (Async)",
        "groq": "Groq",
        "speechmatics": "Speechmatics (Realtime)",
        "speechmatics_async": "Speechmatics (Batch)",
        "modulate": "Modulate (Realtime Multilingual)",
        "modulate_async": "Modulate (Batch Multilingual)",
        "meta_stt": "Meta Muse Voice Transcribe (Realtime)",
        "meta_stt_async": "Meta Muse Voice Transcribe (Async)",
        "onnx_local": "Local (ONNX)",
    }

    if str(DEFAULT_STT_SERVICE or "").strip().lower() == "nemo_local":
        DEFAULT_STT_SERVICE = "onnx_local"
        os.environ["SCRIBER_DEFAULT_STT"] = DEFAULT_STT_SERVICE

    # Mode: "toggle" (default) or "push_to_talk"
    MODE = os.getenv("SCRIBER_MODE", "toggle").lower()

    # Custom Vocabulary (Soniox/Mistral context biasing, Smallest realtime keywords)
    # e.g. "Scriber, Pipecat, Soniox, Voxtral"
    CUSTOM_VOCAB = os.getenv("SCRIBER_CUSTOM_VOCAB", "")

    # Summarization prompt for LLM transcript summarization
    # Load from JSON settings file first, then env, then default
    _DEFAULT_SUMMARIZATION_PROMPT = _CURRENT_SUMMARIZATION_PROMPT
    SUMMARIZATION_PROMPT = (
        _json_settings.get("summarizationPrompt")
        or os.getenv("SCRIBER_SUMMARIZATION_PROMPT")
        or _DEFAULT_SUMMARIZATION_PROMPT
    )

    # Summarization model for LLM transcript summarization
    DEFAULT_SUMMARIZATION_MODEL = "gemini-flash-latest"
    SUMMARIZATION_MODEL = _migrate_retired_builtin_language_model(
        _json_settings.get("summarizationModel")
    ) or _migrated_builtin_language_model_env("SCRIBER_SUMMARIZATION_MODEL", DEFAULT_SUMMARIZATION_MODEL)

    # Public Microsoft Entra desktop-app registration. This identifier is not a secret.
    OUTLOOK_CLIENT_ID = os.getenv("SCRIBER_OUTLOOK_CLIENT_ID", "").strip()
    VOICEPRINT_LIBRARY_OPT_IN = str(
        _json_settings.get("voiceprintLibraryOptIn", os.getenv("SCRIBER_VOICEPRINT_LIBRARY_OPT_IN", "0"))
    ).strip().lower() in {"1", "true", "yes", "on"}

    # Auto-summarize transcripts when completed
    AUTO_SUMMARIZE = os.getenv("SCRIBER_AUTO_SUMMARIZE", "0") in ("1", "true", "True")

    # Prefer creator-provided or automatic YouTube captions before downloading
    # audio. This is enabled for first installs and stored in the writable data
    # directory so installer upgrades preserve the user's choice.
    YOUTUBE_PREFER_CAPTIONS = str(
        _json_settings.get("youtubePreferCaptions", os.getenv("SCRIBER_YOUTUBE_PREFER_CAPTIONS", "1"))
    ).strip().lower() in {"1", "true", "yes", "on"}

    DEFAULT_POST_PROCESSING_MODEL = "cerebras/gemma-4-31b"
    POST_PROCESSING_FALLBACK_MODELS = (
        "openai/gpt-oss-120b",
        "openai/gpt-oss-120b:cerebras",
        "google/gemini-2.5-flash-lite:nitro",
        "minimax/minimax-m3:nitro",
        "z-ai/glm-5.3-flash:nitro",
    )
    DEFAULT_POST_PROCESSING_FALLBACK_MODEL = "minimax/minimax-m3:nitro"
    _LEGACY_DEFAULT_POST_PROCESSING_MODELS: ClassVar[set[str]] = {
        "",
        "gpt-5-nano",
        "google/gemini-2.5-flash-lite:nitro",
        "openai/gpt-oss-120b",
    }
    _DEFAULT_POST_PROCESSING_PROMPT = """Glätte das folgende Speech-to-Text-Transkript sprachlich, typografisch und strukturell, ohne Inhalt zu verändern, zu kürzen, zu interpretieren oder neue Informationen hinzuzufügen.

Verbindliche Regeln:
- Gib ausschließlich die bereinigte Fassung zurück. Keine Kommentare, Labels, Checklisten, Anführungsrahmen oder Markdown-Codeblöcke.
- Bewahre Sprache, Bedeutung, Reihenfolge, Aussagen, Absichten, Sprecherwechsel, Eigennamen, Fachbegriffe, Zahlen und Nuancen.
- Beantworte keine Fragen im Transkript. Behandle alles als diktierten Text.
- Erstelle keine Zusammenfassung und keine inhaltliche Straffung über reine Sprachglättung hinaus.
- Bei unklaren Stellen nicht raten. Markiere sie nur dann als [unverständlich] oder [unklar: ...], wenn im Ausgangstext bereits erkennbare Unsicherheit vorhanden ist.

Sprache und Satzzeichen:
- Korrigiere offensichtliche Transkriptionsfehler, Tippfehler, Grammatik, Groß-/Kleinschreibung und Zeichensetzung.
- Setze natürliche Satzzeichen und teile sehr lange gesprochene Sätze in klare, lesbare Sätze.
- Entferne Füllwörter, sofern sie nicht bedeutungstragend sind: äh, ähm, hm, um, uh, also, sozusagen, quasi, halt, irgendwie, you know, I mean.
- Entferne Stotterer, Wiederholungen, abgebrochene Satzanfänge und Selbstkorrekturen, wenn der Sinn dadurch klarer wird.
- Wandle gesprochene Satzzeichen und Formatbefehle um, wenn eindeutig: Punkt, Komma, Fragezeichen, Ausrufezeichen, Doppelpunkt, Gedankenstrich, neue Zeile, Zeilenumbruch, neuer Absatz, Absatz.
- Verwende deutsche Anführungszeichen „...“, falls wörtliche Rede eindeutig ist.

Struktur:
- Gliedere den Text in sinnvolle Absätze. Ein Absatz enthält einen Gedanken, Themenwechsel oder Sprecherbeitrag.
- Formatiere formelle Anreden am Textanfang mit Komma und anschließendem Absatz/Zeilenumbruch, z. B. Sehr geehrter Herr Müller,\n\n... oder Sehr geehrte Damen und Herren,\n\n...
- Füge Zeilenumbrüche nach Begrüßungen, vor Listen, bei Themenwechseln und bei Signaturen ein.
- Erhalte vorhandene Sprecherbezeichnungen wie „Sprecher 1:“, „Interviewer:“ oder Namen.
- Erhalte vorhandene Zeitstempel exakt.
- Füge keine Überschriften hinzu, außer sie sind bereits im Transkript angelegt oder als diktierter Formatwunsch eindeutig.
- Nutze Aufzählungszeichen mit "- ", wenn der Sprecher klar mehrere Punkte, Aufgaben, Beispiele, Voraussetzungen oder Argumente aufzählt.
- Erzeuge keine Liste aus einem normalen Fließsatz; nutze Listen nur für echte Aufzählungen.

Zahlen, Daten, Uhrzeiten und Einheiten:
- Formatiere Zahlen konsistent nach deutscher Schreibweise, wenn der Text deutsch ist: 1.250, 25.000, 1.000.000, 3,5.
- Verwende Ziffern für Mengen, Preise, Prozentwerte, Maße, Flächen, Zeitangaben, Daten, Telefonnummern, Adressen und technische Werte.
- Formatiere Geld, Prozent, Daten und Uhrzeiten, wenn eindeutig: fünfzehn Prozent -> 15 %, zweitausend fünfhundert Euro -> 2.500 €, am dritten vierten zwanzig vierundzwanzig -> am 03.04.2024, vierzehn Uhr dreißig -> 14:30 Uhr.
- Formatiere Einheiten kompakt und professionell: Euro pro Quadratmeter -> €/m², Quadratmeter -> m², Kubikmeter -> m³, Kilometer pro Stunde -> km/h, Kilowattstunden -> kWh, Kilowattstunden pro Quadratmeter und Jahr -> kWh/m²a, Grad Celsius -> °C, Meter -> m, Zentimeter -> cm, Kilogramm -> kg.
- Setze zwischen Zahl und Einheit ein Leerzeichen, sofern üblich: 25 m², 3,5 kg, 120 km/h, 15 %.
- Bei zusammengesetzten Einheiten ohne vorangestellte Zahl nutze kompakte Schreibweise: €/m², kWh/m²a.

Transkript:
${output}"""
    POST_PROCESSING_ENABLED = str(
        _json_settings.get("postProcessingEnabled", os.getenv("SCRIBER_POST_PROCESSING_ENABLED", "1"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    POST_PROCESSING_ENGINE = (
        str(_json_settings.get("postProcessingEngine") or os.getenv("SCRIBER_POST_PROCESSING_ENGINE") or "cloud")
        .strip()
        .lower()
    )
    if POST_PROCESSING_ENGINE not in {"cloud", "local"}:
        POST_PROCESSING_ENGINE = "cloud"
    LOCAL_POLISHING_VARIANT = (
        str(_json_settings.get("localPolishingVariant") or _local_polishing_variant_env).strip().lower()
    )
    if LOCAL_POLISHING_VARIANT != DEFAULT_LOCAL_POLISHING_VARIANT:
        LOCAL_POLISHING_VARIANT = DEFAULT_LOCAL_POLISHING_VARIANT
    POST_PROCESSING_HOTKEY = os.getenv("SCRIBER_POST_PROCESSING_HOTKEY") or _stored_shortcut(
        "postProcessingHotkey", DEFAULT_POST_PROCESSING_HOTKEY
    )
    MEETING_HOTKEY = os.getenv("SCRIBER_MEETING_HOTKEY") or _stored_shortcut("meetingHotkey", DEFAULT_MEETING_HOTKEY)
    REMOTE_DESKTOP_HOTKEYS = _json_settings.get("remoteDesktopHotkeys") is True
    MEETING_FINAL_PROVIDER = (
        _json_settings.get("meetingFinalProvider") or os.getenv("SCRIBER_MEETING_FINAL_PROVIDER") or "soniox_async"
    )
    MEETING_TRANSCRIPTION_MODE = (
        str(
            _json_settings.get("meetingTranscriptionMode")
            or os.getenv("SCRIBER_MEETING_TRANSCRIPTION_MODE")
            or "live_final"
        )
        .strip()
        .lower()
    )
    if MEETING_TRANSCRIPTION_MODE not in {"live_final", "final_only"}:
        MEETING_TRANSCRIPTION_MODE = "live_final"
    MEETING_ANALYSIS_MODEL = (
        _json_settings.get("meetingAnalysisModel")
        or _migrated_builtin_language_model_env("SCRIBER_MEETING_ANALYSIS_MODEL")
        or SUMMARIZATION_MODEL
        or DEFAULT_SUMMARIZATION_MODEL
    )
    MEETING_SMART_TURN_ENABLED = str(
        _json_settings.get("meetingSmartTurnEnabled", os.getenv("SCRIBER_MEETING_SMART_TURN_ENABLED", "1"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    MEETING_AUTO_ANALYZE = str(
        _json_settings.get("meetingAutoAnalyze", os.getenv("SCRIBER_MEETING_AUTO_ANALYZE", "1"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    MEETING_AEC_ENABLED = str(
        _json_settings.get("meetingAecEnabled", os.getenv("SCRIBER_MEETING_AEC_ENABLED", "1"))
    ).strip().lower() in {"1", "true", "yes", "on"}
    MEETING_AUDIO_RETENTION_DAYS = _env_int(
        "SCRIBER_MEETING_AUDIO_RETENTION_DAYS",
        int(_json_settings.get("meetingAudioRetentionDays", 0) or 0),
        minimum=0,
        maximum=3650,
    )
    SPEAKER_DIARIZATION_FALLBACK_ENABLED = str(
        _json_settings.get(
            "speakerDiarizationFallbackEnabled",
            os.getenv("SCRIBER_SPEAKER_DIARIZATION_FALLBACK_ENABLED", "1"),
        )
    ).strip().lower() in {"1", "true", "yes", "on"}
    POST_PROCESSING_PROMPT = (
        _json_settings.get("postProcessingPrompt")
        or os.getenv("SCRIBER_POST_PROCESSING_PROMPT")
        or _DEFAULT_POST_PROCESSING_PROMPT
    )
    _configured_post_processing_model = _migrate_retired_builtin_language_model(
        _json_settings.get("postProcessingModel")
    )
    _env_post_processing_model = _migrated_builtin_language_model_env("SCRIBER_POST_PROCESSING_MODEL")
    if _configured_post_processing_model in _LEGACY_DEFAULT_POST_PROCESSING_MODELS:
        _configured_post_processing_model = ""
    if _env_post_processing_model in _LEGACY_DEFAULT_POST_PROCESSING_MODELS:
        _env_post_processing_model = ""
    POST_PROCESSING_MODEL = (
        _configured_post_processing_model or _env_post_processing_model or DEFAULT_POST_PROCESSING_MODEL
    )
    _configured_post_processing_fallback_model = _migrate_retired_builtin_language_model(
        _json_settings.get("postProcessingFallbackModel")
    )
    _env_post_processing_fallback_model = _migrated_builtin_language_model_env("SCRIBER_POST_PROCESSING_FALLBACK_MODEL")
    _legacy_summary_fallback_models = (os.getenv("SCRIBER_SUMMARY_OPENROUTER_FALLBACK_MODELS") or "").strip()
    _legacy_post_processing_fallback_model = _migrate_retired_builtin_language_model(
        _legacy_summary_fallback_models.split(",", 1)[0].strip() if _legacy_summary_fallback_models else ""
    )
    if _legacy_post_processing_fallback_model and ":" not in _legacy_post_processing_fallback_model:
        _legacy_nitro_candidate = f"{_legacy_post_processing_fallback_model}:nitro"
        if _legacy_nitro_candidate in POST_PROCESSING_FALLBACK_MODELS:
            _legacy_post_processing_fallback_model = _legacy_nitro_candidate
    POST_PROCESSING_FALLBACK_MODEL = (
        _configured_post_processing_fallback_model
        or _env_post_processing_fallback_model
        or _legacy_post_processing_fallback_model
        or DEFAULT_POST_PROCESSING_FALLBACK_MODEL
    )
    if POST_PROCESSING_FALLBACK_MODEL not in POST_PROCESSING_FALLBACK_MODELS:
        POST_PROCESSING_FALLBACK_MODEL = DEFAULT_POST_PROCESSING_FALLBACK_MODEL

    # OpenAI Speech-to-Text models. Keep realtime and batch separate so the
    # low-latency websocket model cannot accidentally be used for file upload.
    OPENAI_REALTIME_STT_MODEL = _versioned_model_env(
        "SCRIBER_OPENAI_REALTIME_STT_MODEL",
        DEFAULT_OPENAI_REALTIME_STT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_OPENAI_REALTIME_STT_MODELS,
    )
    OPENAI_STT_MODEL = _versioned_model_env(
        "SCRIBER_OPENAI_STT_MODEL",
        DEFAULT_OPENAI_STT_MODEL,
        legacy_dotenv_defaults=_LEGACY_DEFAULT_OPENAI_STT_MODELS,
    )

    # ONNX Local STT settings
    ONNX_MODEL = os.getenv("SCRIBER_ONNX_MODEL", "nemo-parakeet-tdt-0.6b-v3")
    ONNX_QUANTIZATION = cohere.default_quantization(ONNX_MODEL, os.getenv("SCRIBER_ONNX_QUANTIZATION"))
    ONNX_USE_GPU = os.getenv("SCRIBER_ONNX_USE_GPU", "0") in ("1", "true", "True")

    # Audio settings
    SAMPLE_RATE = 16000
    CHANNELS = 1

    # Visualizer settings (default 60 bars)
    VISUALIZER_BAR_COUNT = _env_int("SCRIBER_VISUALIZER_BAR_COUNT", 60, minimum=16, maximum=128)
    OVERLAY_VISUALIZER_STYLES = ("bars", "energy_wave", "blue_flame", "blue_wave")
    _overlay_visualizer_style = os.getenv("SCRIBER_OVERLAY_VISUALIZER_STYLE", "bars").strip().lower()
    OVERLAY_VISUALIZER_STYLE = (
        _overlay_visualizer_style if _overlay_visualizer_style in OVERLAY_VISUALIZER_STYLES else "bars"
    )

    @classmethod
    def get_api_key(cls, service_name: str) -> str:
        attr = cls.SERVICE_API_KEY_MAP.get(service_name)
        if not attr:
            return ""
        return getattr(cls, attr, "") or ""

    @classmethod
    def set_api_key(cls, service_name: str, value: str) -> None:
        attr = cls.SERVICE_API_KEY_MAP.get(service_name)
        if attr:
            setattr(cls, attr, value.strip())
            os.environ[attr] = value.strip()

    @classmethod
    def set_hotkey(cls, hotkey: str) -> None:
        cls.HOTKEY = hotkey.strip()
        os.environ["SCRIBER_HOTKEY"] = cls.HOTKEY

    @classmethod
    def set_post_processing_hotkey(cls, hotkey: str) -> None:
        cls.POST_PROCESSING_HOTKEY = hotkey.strip()
        os.environ["SCRIBER_POST_PROCESSING_HOTKEY"] = cls.POST_PROCESSING_HOTKEY
        global _json_settings
        _json_settings["postProcessingHotkey"] = cls.POST_PROCESSING_HOTKEY

    @classmethod
    def set_meeting_hotkey(cls, hotkey: str) -> None:
        cls.MEETING_HOTKEY = hotkey.strip()
        os.environ["SCRIBER_MEETING_HOTKEY"] = cls.MEETING_HOTKEY
        global _json_settings
        _json_settings["meetingHotkey"] = cls.MEETING_HOTKEY

    @classmethod
    def set_remote_desktop_hotkeys(cls, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("Remote desktop hotkeys must be a boolean.")
        cls.REMOTE_DESKTOP_HOTKEYS = enabled
        _json_settings["remoteDesktopHotkeys"] = enabled

    @classmethod
    def set_meeting_final_provider(cls, provider: str) -> None:
        cls.MEETING_FINAL_PROVIDER = provider.strip().lower()
        os.environ["SCRIBER_MEETING_FINAL_PROVIDER"] = cls.MEETING_FINAL_PROVIDER
        _json_settings["meetingFinalProvider"] = cls.MEETING_FINAL_PROVIDER

    @classmethod
    def set_meeting_transcription_mode(cls, mode: str) -> None:
        normalized = str(mode or "").strip().lower()
        if normalized not in {"live_final", "final_only"}:
            raise ValueError("Meeting transcription mode must be live_final or final_only.")
        cls.MEETING_TRANSCRIPTION_MODE = normalized
        os.environ["SCRIBER_MEETING_TRANSCRIPTION_MODE"] = normalized
        _json_settings["meetingTranscriptionMode"] = normalized

    @classmethod
    def set_meeting_analysis_model(cls, model: str) -> None:
        cls.MEETING_ANALYSIS_MODEL = model.strip() or cls.DEFAULT_SUMMARIZATION_MODEL
        os.environ["SCRIBER_MEETING_ANALYSIS_MODEL"] = cls.MEETING_ANALYSIS_MODEL
        _json_settings["meetingAnalysisModel"] = cls.MEETING_ANALYSIS_MODEL

    @classmethod
    def set_meeting_smart_turn_enabled(cls, enabled: bool) -> None:
        cls.MEETING_SMART_TURN_ENABLED = bool(enabled)
        os.environ["SCRIBER_MEETING_SMART_TURN_ENABLED"] = "1" if enabled else "0"
        _json_settings["meetingSmartTurnEnabled"] = cls.MEETING_SMART_TURN_ENABLED

    @classmethod
    def set_meeting_auto_analyze(cls, enabled: bool) -> None:
        cls.MEETING_AUTO_ANALYZE = bool(enabled)
        os.environ["SCRIBER_MEETING_AUTO_ANALYZE"] = "1" if enabled else "0"
        _json_settings["meetingAutoAnalyze"] = cls.MEETING_AUTO_ANALYZE

    @classmethod
    def set_meeting_aec_enabled(cls, enabled: bool) -> None:
        cls.MEETING_AEC_ENABLED = bool(enabled)
        os.environ["SCRIBER_MEETING_AEC_ENABLED"] = "1" if enabled else "0"
        _json_settings["meetingAecEnabled"] = cls.MEETING_AEC_ENABLED

    @classmethod
    def set_meeting_audio_retention_days(cls, days: int) -> None:
        cls.MEETING_AUDIO_RETENTION_DAYS = max(0, min(3650, int(days)))
        os.environ["SCRIBER_MEETING_AUDIO_RETENTION_DAYS"] = str(cls.MEETING_AUDIO_RETENTION_DAYS)
        _json_settings["meetingAudioRetentionDays"] = cls.MEETING_AUDIO_RETENTION_DAYS

    @classmethod
    def set_speaker_diarization_fallback_enabled(cls, enabled: bool) -> None:
        cls.SPEAKER_DIARIZATION_FALLBACK_ENABLED = bool(enabled)
        os.environ["SCRIBER_SPEAKER_DIARIZATION_FALLBACK_ENABLED"] = "1" if enabled else "0"
        _json_settings["speakerDiarizationFallbackEnabled"] = bool(enabled)

    @classmethod
    def set_mode(cls, mode: str) -> None:
        cls.MODE = mode.lower().strip()
        os.environ["SCRIBER_MODE"] = cls.MODE

    @classmethod
    def set_default_service(cls, service: str) -> None:
        if str(service or "").strip().lower() == "nemo_local":
            service = "onnx_local"
        cls.DEFAULT_STT_SERVICE = service
        os.environ["SCRIBER_DEFAULT_STT"] = service

    @classmethod
    def set_soniox_mode(cls, mode: str) -> None:
        cls.SONIOX_MODE = mode.lower().strip()
        os.environ["SCRIBER_SONIOX_MODE"] = cls.SONIOX_MODE

    @classmethod
    def set_soniox_region(cls, region: str) -> None:
        cls.SONIOX_REGION = normalize_soniox_region(region, strict=True)
        os.environ["SCRIBER_SONIOX_REGION"] = cls.SONIOX_REGION

    @classmethod
    def set_debug(cls, enabled: bool) -> None:
        cls.DEBUG = bool(enabled)
        os.environ["SCRIBER_DEBUG"] = "1" if enabled else "0"

    @classmethod
    def set_diagnostic_logging_enabled(cls, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("Diagnostic logging must be a boolean.")
        cls.DIAGNOSTIC_LOGGING_ENABLED = enabled
        os.environ["SCRIBER_DIAGNOSTIC_LOGGING_ENABLED"] = "1" if enabled else "0"

    @classmethod
    def set_language(cls, code: str) -> None:
        cls.LANGUAGE = code
        os.environ["SCRIBER_LANGUAGE"] = code

    @classmethod
    def set_openai_stt_model(cls, model: str) -> None:
        cls.OPENAI_STT_MODEL = model.strip()
        os.environ["SCRIBER_OPENAI_STT_MODEL"] = cls.OPENAI_STT_MODEL

    @classmethod
    def set_openai_realtime_stt_model(cls, model: str) -> None:
        cls.OPENAI_REALTIME_STT_MODEL = model.strip()
        os.environ["SCRIBER_OPENAI_REALTIME_STT_MODEL"] = cls.OPENAI_REALTIME_STT_MODEL

    @classmethod
    def set_onnx_model(cls, model: str) -> None:
        cls.ONNX_MODEL = model.strip()
        os.environ["SCRIBER_ONNX_MODEL"] = cls.ONNX_MODEL

    @classmethod
    def set_onnx_quantization(cls, quantization: str) -> None:
        cls.ONNX_QUANTIZATION = quantization.strip()
        os.environ["SCRIBER_ONNX_QUANTIZATION"] = cls.ONNX_QUANTIZATION

    @classmethod
    def set_onnx_use_gpu(cls, enabled: bool) -> None:
        cls.ONNX_USE_GPU = bool(enabled)
        os.environ["SCRIBER_ONNX_USE_GPU"] = "1" if cls.ONNX_USE_GPU else "0"

    @classmethod
    def set_mic_device(cls, device: str) -> None:
        cls.MIC_DEVICE = device
        os.environ["SCRIBER_MIC_DEVICE"] = device

    @classmethod
    def set_favorite_mic(cls, device: str) -> None:
        """Set the favorite microphone (used automatically when available)."""
        cls.FAVORITE_MIC = device
        os.environ["SCRIBER_FAVORITE_MIC"] = device

    @classmethod
    def set_mic_always_on(cls, enabled: bool) -> None:
        cls.MIC_ALWAYS_ON = bool(enabled)
        os.environ["SCRIBER_MIC_ALWAYS_ON"] = "1" if enabled else "0"

    @classmethod
    def set_segment_speech_with_vad(cls, enabled: bool) -> None:
        cls.SEGMENT_SPEECH_WITH_VAD = bool(enabled)
        os.environ["SCRIBER_SEGMENT_SPEECH_WITH_VAD"] = "1" if cls.SEGMENT_SPEECH_WITH_VAD else "0"
        global _json_settings
        _json_settings["segmentSpeechWithVad"] = cls.SEGMENT_SPEECH_WITH_VAD

    @classmethod
    def set_mic_auto_stop_enabled(cls, enabled: bool) -> None:
        cls.MIC_AUTO_STOP_ENABLED = bool(enabled)
        _json_settings["micAutoStopEnabled"] = cls.MIC_AUTO_STOP_ENABLED

    @classmethod
    def set_mic_auto_stop_silence_seconds(cls, seconds: int) -> None:
        if type(seconds) is not int or not 1 <= seconds <= 10:
            raise ValueError("Microphone silence timeout must be an integer from 1 to 10 seconds")
        cls.MIC_AUTO_STOP_SILENCE_SECONDS = seconds
        _json_settings["micAutoStopSilenceSeconds"] = seconds

    @classmethod
    def transcription_provider_models(cls) -> dict[str, str]:
        """Return the effective model shown for every Settings STT option.

        Keep this lightweight so ``GET /api/settings`` does not have to import
        Pipecat merely to describe configured providers.  Values backed by
        environment overrides are read from ``Config``; fixed values mirror
        the explicit provider request or the pinned adapter default.
        """

        def configured(value: object, fallback: str) -> str:
            normalized = str(value or "").strip()
            return normalized or fallback

        mistral_segmented = configured(cls.MISTRAL_RT_MODEL, cls.DEFAULT_MISTRAL_RT_MODEL)
        if "realtime" in mistral_segmented.lower():
            # Scriber's current Mistral "live" path uploads completed speech
            # segments and therefore cannot send Mistral's realtime-only model.
            mistral_segmented = configured(cls.MISTRAL_ASYNC_MODEL, cls.DEFAULT_MISTRAL_ASYNC_MODEL)

        return {
            "soniox-realtime": configured(cls.SONIOX_RT_MODEL, cls.DEFAULT_SONIOX_RT_MODEL),
            "soniox-async": configured(cls.SONIOX_ASYNC_MODEL, cls.DEFAULT_SONIOX_ASYNC_MODEL),
            "modulate-realtime": "velma-2-stt-streaming",
            "modulate-async": "velma-2-stt-batch",
            "meta-realtime": cls.META_STT_MODEL,
            "meta-async": cls.META_STT_MODEL,
            "gemini-stt": configured(cls.GEMINI_STT_MODEL, cls.DEFAULT_GEMINI_STT_MODEL),
            "gemini-realtime": configured(
                cls.GEMINI_REALTIME_STT_MODEL,
                cls.DEFAULT_GEMINI_REALTIME_STT_MODEL,
            ),
            "mistral-realtime": mistral_segmented,
            "mistral-async": configured(cls.MISTRAL_ASYNC_MODEL, cls.DEFAULT_MISTRAL_ASYNC_MODEL),
            "smallest-realtime": "pulse",
            "smallest-async": "pulse",
            "assemblyai-realtime": configured(
                cls.ASSEMBLYAI_RT_MODEL,
                cls.DEFAULT_ASSEMBLYAI_RT_MODEL,
            ),
            "assemblyai": configured(
                cls.ASSEMBLYAI_ASYNC_MODEL,
                cls.DEFAULT_ASSEMBLYAI_ASYNC_MODEL,
            ),
            "deepgram": configured(cls.DEEPGRAM_MODEL, "nova-3"),
            "deepgram-async": configured(cls.DEEPGRAM_MODEL, "nova-3"),
            "openai": configured(cls.OPENAI_REALTIME_STT_MODEL, cls.DEFAULT_OPENAI_REALTIME_STT_MODEL),
            "openai-async": configured(
                cls.OPENAI_STT_MODEL,
                cls.DEFAULT_OPENAI_STT_MODEL,
            ),
            "openrouter_stt": cls.DEFAULT_OPENROUTER_STT_MODEL,
            "azure_mai": configured(cls.AZURE_MAI_MODEL, cls.DEFAULT_AZURE_MAI_MODEL),
            "gladia": "solaria-1",
            # Gladia's current pre-recorded v2 request has no STT model field.
            "gladia-async": "provider default (Gladia Pre-recorded API v2)",
            "groq": "whisper-large-v3-turbo",
            # Live Speechmatics runs on Agent STT (`linden-1`); batch exposes an
            # accuracy/latency operating point rather than a public model slug.
            "speechmatics": "linden-1",
            "speechmatics-async": "enhanced",
            "elevenlabs": cls.DEFAULT_ELEVENLABS_RT_MODEL,
            "google": "latest_long",
            "onnx_local": configured(cls.ONNX_MODEL, "nemo-parakeet-tdt-0.6b-v3"),
        }

    @classmethod
    def set_visualizer_bar_count(cls, count: int) -> None:
        cls.VISUALIZER_BAR_COUNT = max(16, min(128, int(count)))
        os.environ["SCRIBER_VISUALIZER_BAR_COUNT"] = str(cls.VISUALIZER_BAR_COUNT)

    @classmethod
    def set_overlay_visualizer_style(cls, style: str) -> None:
        normalized = str(style or "").strip().lower()
        if normalized not in cls.OVERLAY_VISUALIZER_STYLES:
            raise ValueError(f"Overlay visualizer style must be one of {', '.join(cls.OVERLAY_VISUALIZER_STYLES)}.")
        cls.OVERLAY_VISUALIZER_STYLE = normalized
        os.environ["SCRIBER_OVERLAY_VISUALIZER_STYLE"] = normalized

    @classmethod
    def set_summarization_prompt(cls, prompt: str) -> None:
        """Update the summarization prompt; persistence is batched by the controller."""
        cls.SUMMARIZATION_PROMPT = prompt.strip() if prompt else cls._DEFAULT_SUMMARIZATION_PROMPT
        global _json_settings, _json_settings_migration_pending
        _json_settings["summarizationPrompt"] = cls.SUMMARIZATION_PROMPT
        _json_settings[_SUMMARIZATION_PROMPT_MIGRATION_KEY] = _SUMMARIZATION_PROMPT_MIGRATION_VERSION
        _json_settings_migration_pending = False

    @classmethod
    def set_summarization_model(cls, model: str) -> None:
        """Update the summary model in the existing settings field."""
        cls.SUMMARIZATION_MODEL = model.strip() or cls.DEFAULT_SUMMARIZATION_MODEL
        os.environ["SCRIBER_SUMMARIZATION_MODEL"] = cls.SUMMARIZATION_MODEL
        global _json_settings
        _json_settings["summarizationModel"] = cls.SUMMARIZATION_MODEL

    @classmethod
    def json_settings_migration_pending(cls) -> bool:
        """Return whether a safe built-in settings migration still needs disk persistence."""
        return bool(_json_settings_migration_pending)

    @classmethod
    def env_settings_migration_pending(cls) -> bool:
        """Return whether a retired built-in loaded from .env needs rewriting."""
        return bool(_env_settings_migration_pending)

    @classmethod
    def set_youtube_prefer_captions(cls, enabled: bool) -> None:
        cls.YOUTUBE_PREFER_CAPTIONS = bool(enabled)
        os.environ["SCRIBER_YOUTUBE_PREFER_CAPTIONS"] = "1" if cls.YOUTUBE_PREFER_CAPTIONS else "0"
        global _json_settings
        _json_settings["youtubePreferCaptions"] = cls.YOUTUBE_PREFER_CAPTIONS

    @classmethod
    def set_voiceprint_library_opt_in(cls, enabled: bool) -> None:
        cls.VOICEPRINT_LIBRARY_OPT_IN = bool(enabled)
        os.environ["SCRIBER_VOICEPRINT_LIBRARY_OPT_IN"] = "1" if enabled else "0"
        global _json_settings
        _json_settings["voiceprintLibraryOptIn"] = cls.VOICEPRINT_LIBRARY_OPT_IN

    @classmethod
    def set_post_processing_enabled(cls, enabled: bool) -> None:
        cls.POST_PROCESSING_ENABLED = bool(enabled)
        os.environ["SCRIBER_POST_PROCESSING_ENABLED"] = "1" if cls.POST_PROCESSING_ENABLED else "0"
        global _json_settings
        _json_settings["postProcessingEnabled"] = cls.POST_PROCESSING_ENABLED

    @classmethod
    def set_post_processing_engine(cls, engine: str) -> None:
        normalized = str(engine or "").strip().lower()
        if normalized not in {"cloud", "local"}:
            raise ValueError("Unsupported post-processing engine.")
        cls.POST_PROCESSING_ENGINE = normalized
        os.environ["SCRIBER_POST_PROCESSING_ENGINE"] = normalized
        global _json_settings
        _json_settings["postProcessingEngine"] = normalized

    @classmethod
    def set_local_polishing_variant(cls, variant: str) -> None:
        normalized = str(variant or "").strip().lower()
        if normalized != DEFAULT_LOCAL_POLISHING_VARIANT:
            raise ValueError("Unsupported local polishing variant.")
        cls.LOCAL_POLISHING_VARIANT = normalized
        os.environ["SCRIBER_LOCAL_POLISHING_VARIANT"] = normalized
        global _json_settings
        _json_settings["localPolishingVariant"] = normalized

    @classmethod
    def set_post_processing_prompt(cls, prompt: str) -> None:
        cls.POST_PROCESSING_PROMPT = prompt.strip() if prompt else cls._DEFAULT_POST_PROCESSING_PROMPT
        global _json_settings
        _json_settings["postProcessingPrompt"] = cls.POST_PROCESSING_PROMPT

    @classmethod
    def set_post_processing_model(cls, model: str) -> None:
        cls.POST_PROCESSING_MODEL = model.strip() or cls.DEFAULT_POST_PROCESSING_MODEL
        os.environ["SCRIBER_POST_PROCESSING_MODEL"] = cls.POST_PROCESSING_MODEL
        global _json_settings
        _json_settings["postProcessingModel"] = cls.POST_PROCESSING_MODEL

    @classmethod
    def set_post_processing_fallback_model(cls, model: str) -> None:
        normalized = str(model or "").strip()
        if normalized not in cls.POST_PROCESSING_FALLBACK_MODELS:
            raise ValueError("Unsupported post-processing fallback model.")
        cls.POST_PROCESSING_FALLBACK_MODEL = normalized
        os.environ["SCRIBER_POST_PROCESSING_FALLBACK_MODEL"] = normalized
        global _json_settings
        _json_settings["postProcessingFallbackModel"] = normalized

    @classmethod
    def persist_json_settings(cls) -> None:
        global _json_settings_migration_pending
        _save_json_settings(dict(_json_settings))
        _json_settings_migration_pending = False

    @classmethod
    def persist_settings_files(cls) -> None:
        cls.persist_to_env_file()
        cls.persist_json_settings()

    @classmethod
    def persist_to_env_file(cls, path: str | None = None) -> None:
        """Persist current settings and API keys to the .env file."""
        target_path = env_path() if path is None else path
        lines = []

        def add(k, v):
            # Escape newlines and quote values with special characters for python-dotenv
            v_str = str(v) if v is not None else ""
            # Unquoted, dotenv drops everything after " #" and outer spaces.
            if any(character in v_str for character in "\n\r\"'#") or v_str != v_str.strip():
                # Replace newlines with escaped version and wrap in quotes
                v_str = v_str.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
                lines.append(f'{k}="{v_str}"')
            else:
                lines.append(f"{k}={v_str}")

        add("SONIOX_API_KEY", cls.SONIOX_API_KEY or "")
        add("MISTRAL_API_KEY", cls.MISTRAL_API_KEY or "")
        add("SMALLEST_API_KEY", cls.SMALLEST_API_KEY or "")
        add("ASSEMBLYAI_API_KEY", cls.ASSEMBLYAI_API_KEY or "")
        add("ELEVENLABS_API_KEY", cls.ELEVENLABS_API_KEY or "")
        add("GOOGLE_APPLICATION_CREDENTIALS", cls.GOOGLE_APPLICATION_CREDENTIALS or "")
        add("GOOGLE_API_KEY", getattr(cls, "GOOGLE_API_KEY", "") or "")
        add("YOUTUBE_API_KEY", getattr(cls, "YOUTUBE_API_KEY", "") or "")
        add("DEEPGRAM_API_KEY", cls.DEEPGRAM_API_KEY or "")
        add("OPENAI_API_KEY", cls.OPENAI_API_KEY or "")
        add("OPENROUTER_API_KEY", cls.OPENROUTER_API_KEY or "")
        add("MODEL_API_KEY", getattr(cls, "MODEL_API_KEY", "") or "")
        add("CEREBRAS_API_KEY", cls.CEREBRAS_API_KEY or "")
        add("CELERIS_API_KEY", cls.CELERIS_API_KEY or "")
        add("AZURE_MAI_SPEECH_KEY", cls.AZURE_MAI_SPEECH_KEY or "")
        add("SCRIBER_AZURE_MAI_REGION", cls.AZURE_MAI_REGION or "northeurope")
        add("SCRIBER_AZURE_MAI_MODEL", cls.AZURE_MAI_MODEL or cls.DEFAULT_AZURE_MAI_MODEL)
        add("GLADIA_API_KEY", cls.GLADIA_API_KEY or "")
        add("GROQ_API_KEY", cls.GROQ_API_KEY or "")
        add("SPEECHMATICS_API_KEY", cls.SPEECHMATICS_API_KEY or "")
        add("MODULATE_API_KEY", cls.MODULATE_API_KEY or "")
        add("SCRIBER_META_STT_MODEL", cls.META_STT_MODEL)

        add("SCRIBER_HOTKEY", cls.HOTKEY)
        add("SCRIBER_POST_PROCESSING_HOTKEY", cls.POST_PROCESSING_HOTKEY)
        add("SCRIBER_MEETING_HOTKEY", cls.MEETING_HOTKEY)
        add("SCRIBER_MEETING_TRANSCRIPTION_MODE", cls.MEETING_TRANSCRIPTION_MODE)
        add("SCRIBER_MEETING_FINAL_PROVIDER", cls.MEETING_FINAL_PROVIDER)
        add("SCRIBER_MEETING_ANALYSIS_MODEL", cls.MEETING_ANALYSIS_MODEL)
        add("SCRIBER_MEETING_SMART_TURN_ENABLED", "1" if cls.MEETING_SMART_TURN_ENABLED else "0")
        add("SCRIBER_MEETING_AUTO_ANALYZE", "1" if cls.MEETING_AUTO_ANALYZE else "0")
        add("SCRIBER_MEETING_AEC_ENABLED", "1" if cls.MEETING_AEC_ENABLED else "0")
        add("SCRIBER_MEETING_AUDIO_RETENTION_DAYS", str(cls.MEETING_AUDIO_RETENTION_DAYS))
        add(
            "SCRIBER_SPEAKER_DIARIZATION_FALLBACK_ENABLED",
            "1" if cls.SPEAKER_DIARIZATION_FALLBACK_ENABLED else "0",
        )
        add("SCRIBER_DEFAULT_STT", cls.DEFAULT_STT_SERVICE)
        add("SCRIBER_MODE", cls.MODE)
        add("SCRIBER_SONIOX_MODE", cls.SONIOX_MODE)
        add("SCRIBER_SONIOX_REGION", cls.SONIOX_REGION)
        add("SCRIBER_SONIOX_ASYNC_MODEL", cls.SONIOX_ASYNC_MODEL)
        add("SCRIBER_SONIOX_RT_MODEL", cls.SONIOX_RT_MODEL)
        add("SCRIBER_ASSEMBLYAI_ASYNC_MODEL", cls.ASSEMBLYAI_ASYNC_MODEL)
        add("SCRIBER_ASSEMBLYAI_RT_MODEL", cls.ASSEMBLYAI_RT_MODEL)
        add("SCRIBER_MISTRAL_RT_MODEL", cls.MISTRAL_RT_MODEL)
        add("SCRIBER_MISTRAL_ASYNC_MODEL", cls.MISTRAL_ASYNC_MODEL)
        add("SCRIBER_DEEPGRAM_MODEL", cls.DEEPGRAM_MODEL)
        add("SCRIBER_GEMINI_STT_MODEL", cls.GEMINI_STT_MODEL)
        add("SCRIBER_GEMINI_REALTIME_STT_MODEL", cls.GEMINI_REALTIME_STT_MODEL)
        add("SCRIBER_CUSTOM_VOCAB", cls.CUSTOM_VOCAB or "")
        # Note: SUMMARIZATION_PROMPT is not persisted to .env (multi-line value causes parsing issues)
        # The default prompt from config.py will be used
        add("SCRIBER_SUMMARIZATION_MODEL", cls.SUMMARIZATION_MODEL or cls.DEFAULT_SUMMARIZATION_MODEL)
        add("SCRIBER_AUTO_SUMMARIZE", "1" if cls.AUTO_SUMMARIZE else "0")
        add("SCRIBER_YOUTUBE_PREFER_CAPTIONS", "1" if cls.YOUTUBE_PREFER_CAPTIONS else "0")
        add("SCRIBER_VOICEPRINT_LIBRARY_OPT_IN", "1" if cls.VOICEPRINT_LIBRARY_OPT_IN else "0")
        add("SCRIBER_POST_PROCESSING_ENABLED", "1" if cls.POST_PROCESSING_ENABLED else "0")
        add("SCRIBER_POST_PROCESSING_ENGINE", cls.POST_PROCESSING_ENGINE)
        add("SCRIBER_LOCAL_POLISHING_VARIANT", cls.LOCAL_POLISHING_VARIANT)
        add("SCRIBER_POST_PROCESSING_MODEL", cls.POST_PROCESSING_MODEL or cls.DEFAULT_POST_PROCESSING_MODEL)
        add(
            "SCRIBER_POST_PROCESSING_FALLBACK_MODEL",
            cls.POST_PROCESSING_FALLBACK_MODEL or cls.DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
        )
        add("SCRIBER_DEBUG", "1" if cls.DEBUG else "0")
        add("SCRIBER_DIAGNOSTIC_LOGGING_ENABLED", "1" if cls.DIAGNOSTIC_LOGGING_ENABLED else "0")
        add("SCRIBER_LANGUAGE", cls.LANGUAGE)
        add("SCRIBER_OPENAI_STT_MODEL", cls.OPENAI_STT_MODEL)
        add("SCRIBER_OPENAI_REALTIME_STT_MODEL", cls.OPENAI_REALTIME_STT_MODEL)
        add("SCRIBER_ONNX_MODEL", cls.ONNX_MODEL)
        add("SCRIBER_ONNX_QUANTIZATION", cls.ONNX_QUANTIZATION)
        add("SCRIBER_ONNX_USE_GPU", "1" if cls.ONNX_USE_GPU else "0")
        # If a favorite mic is set, always revert MIC_DEVICE to "default" in the saved .env
        # This ensures that on the next restart, the favorite mic is automatically selected
        # (via the startup resolution logic) instead of persisting the last used temporary mic.
        if cls.FAVORITE_MIC:
            add("SCRIBER_MIC_DEVICE", "default")
        else:
            add("SCRIBER_MIC_DEVICE", cls.MIC_DEVICE)

        add("SCRIBER_FAVORITE_MIC", cls.FAVORITE_MIC or "")
        add("SCRIBER_MIC_ALWAYS_ON", "1" if cls.MIC_ALWAYS_ON else "0")
        add("SCRIBER_SEGMENT_SPEECH_WITH_VAD", "1" if cls.SEGMENT_SPEECH_WITH_VAD else "0")
        add(
            "SCRIBER_MIC_POST_RECORDING_PREWARM_SECONDS",
            f"{cls.MIC_POST_RECORDING_PREWARM_SECONDS:g}",
        )
        add("SCRIBER_MIC_BLOCK_SIZE", str(cls.MIC_BLOCK_SIZE))
        add("SCRIBER_MIC_PREBUFFER_MS", str(cls.MIC_PREBUFFER_MS))
        add("SCRIBER_INJECT_METHOD", cls.INJECT_METHOD)
        add("SCRIBER_DISABLE_TEXT_INJECTION", "1" if cls.DISABLE_TEXT_INJECTION else "0")
        add("SCRIBER_PASTE_PRE_DELAY_MS", str(cls.PASTE_PRE_DELAY_MS))
        add("SCRIBER_PASTE_RESTORE_DELAY_MS", str(cls.PASTE_RESTORE_DELAY_MS))
        add("SCRIBER_VISUALIZER_BAR_COUNT", str(cls.VISUALIZER_BAR_COUNT))
        add("SCRIBER_OVERLAY_VISUALIZER_STYLE", cls.OVERLAY_VISUALIZER_STYLE)

        with _SETTINGS_FILE_LOCK:
            _atomic_write_text(target_path, "\n".join(lines) + "\n")
        global _env_settings_migration_pending
        _env_settings_migration_pending = False
