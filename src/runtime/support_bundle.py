from __future__ import annotations

import json
import os
import platform
import re
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.runtime.log_clear_state import clear_offset_for_path, load_clear_offsets
from src.runtime.log_io import open_log_reader
from src.runtime.paths import data_dir, logs_dir, repo_root, settings_path, support_bundles_dir
from src.version import app_version

_SENSITIVE_KEY_RE = re.compile(
    r"(api[_-]?key|speech[_-]?key|token|secret|password|credential|authorization|cookie|session)",
    re.IGNORECASE,
)
_ASSIGNMENT_SECRET_RE = re.compile(
    r"(?i)\b([A-Z0-9_]{0,128}(?:API[_-]?KEY|SPEECH[_-]?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Z0-9_]{0,128})"
    r"\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_JSON_SECRET_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9_-])("?[A-Za-z0-9_-]{0,128}'
    r"(?:apiKey|api_key|speechKey|speech_key|token|secret|password|credential|authorization|cookie|session)"
    r'[A-Za-z0-9_-]{0,128}"?\s*:\s*)"[^"]*"'
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_TOKEN_AUTH_RE = re.compile(r"(?i)\bToken\s+[A-Za-z0-9._~+/=-]+")
_OPENAI_STYLE_SECRET_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{8,})")
_GROQ_STYLE_SECRET_RE = re.compile(r"\b(gsk_[A-Za-z0-9_-]{20,})")
_CELERIS_STYLE_SECRET_RE = re.compile(r"\b(ck_[A-Za-z0-9_-]{8,})")
_GOOGLE_STYLE_SECRET_RE = re.compile(r"\b(AIza[A-Za-z0-9_-]{20,})")
_URL_SECRET_PARAM_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|key|token|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|session[_-]?token|scriber[_-]?token|auth|authorization|secret)=)"
    r"[^&#\s\"']+"
)
_SHELL_IPC_PIPE_RE = re.compile(
    r"(?:\\\\){1,2}\.(?:\\){1,2}pipe(?:\\){1,2}scriber-shell-[A-Za-z0-9_.-]+",
    re.IGNORECASE,
)
_NATIVE_AUDIO_ENDPOINT_RE = re.compile(
    r"SWD(?:\\+|#)+MMDEVAPI(?:\\+|#)+[^\s\"',;<>]+",
    re.IGNORECASE,
)
_PATH_VALUE_END = r"(?=(?:\s+[A-Za-z_][A-Za-z0-9_.-]{0,63}\s*[:=])|[\"'\r\n,;]|$)"
_WINDOWS_ABSOLUTE_PATH_RE = re.compile(r"(?i)\b[A-Z]:[\\/]+.*?" + _PATH_VALUE_END)
_WINDOWS_UNC_PATH_RE = re.compile(r"(?i)(?<![\\A-Za-z0-9])\\\\[^\\\r\n]+(?:\\+[^\r\n]+?)+?" + _PATH_VALUE_END)
_UNIX_ABSOLUTE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:])/"
    r"(?:"
    r"(?:home|Users)/[^/\s\"']+"
    r"|root"
    r"|tmp"
    r"|var"
    r"|private"
    r"|run/user/\d+"
    r"|mnt/[A-Za-z]/Users/[^/\s\"']+"
    r"|(?:"
    r"opt|srv|etc|usr|bin|sbin|lib|lib64|proc|sys|dev|data|app|"
    r"workspace|workspaces|media|Volumes|Library|Applications|System|"
    r"nix|snap|storage"
    r")"
    r")"
    r"(?:/.*?)?" + _PATH_VALUE_END
)
_PROCESS_ID_ASSIGNMENT_RE = re.compile(
    r"""(?ix)
    (
        ["']?
        (?:
            PID
            | PROCESS[_-]?ID
            | [A-Z_][A-Z0-9_-]{0,127}PID
            | [A-Z_][A-Z0-9_-]{0,120}PROCESS[_-]?ID
        )
        ["']?
        \s*[:=]\s*
    )
    \d+
    """
)
_SENSITIVE_DIAGNOSTIC_KEYS = {
    "app_pid",
    "apppid",
    "backend_pid",
    "backendpid",
    "child_pid",
    "childpid",
    "parent_pid",
    "parentpid",
    "pid",
    "process_id",
    "processid",
}
_SENSITIVE_PATH_KEY_RE = re.compile(
    r"(?:^|[_-])(?:data|executable|install|log|output|parent|root|temp|work)?(?:dir|directory|path)$",
    re.IGNORECASE,
)
_COMPACT_KEY_RE = re.compile(r"[^a-z0-9]+")
_PID_SUFFIX_FOLDED_RE = re.compile(r"(?:^|[_-])(?:pid|process[_-]?id)$")
_PID_SUFFIX_CAMEL_RE = re.compile(r"(?:Pid|PID|ProcessId|ProcessID)$")
_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "endpointid",
        "prewarmid",
        "prewarm_id",
        *_SENSITIVE_DIAGNOSTIC_KEYS,
    }
)
# Necessary-condition screen covering all 15 redaction regexes below. If this
# single scan finds no match, none of the 15 patterns can match the string.
_REDACT_FAST_SCREEN_RE = re.compile(r"[:=/\\]|sk-|gsk_|ck_|AIza|(?i:bearer|token|mmdevapi)")
_MAX_LOG_BYTES = 750_000
_MAX_LOG_FILES = 32
_MAX_SUPPORT_BUNDLES = 20
_MAX_SETTINGS_BYTES = 1024 * 1024


@lru_cache(maxsize=1024)
def _is_sensitive_key_str(key_str: str) -> bool:
    folded_key = key_str.casefold()
    if folded_key in _SENSITIVE_EXACT_KEYS:
        return True
    compact_key = _COMPACT_KEY_RE.sub("", folded_key)
    if (
        compact_key == "pid"
        or compact_key.endswith("processid")
        or (len(compact_key) > 3 and compact_key.endswith("pid"))
        or _PID_SUFFIX_FOLDED_RE.search(folded_key) is not None
        or _PID_SUFFIX_CAMEL_RE.search(key_str) is not None
    ):
        return True
    return bool(_SENSITIVE_KEY_RE.search(key_str) or _SENSITIVE_PATH_KEY_RE.search(key_str))


def is_sensitive_key(key: str) -> bool:
    return _is_sensitive_key_str(key if type(key) is str else str(key))


def redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return redact_mapping(dict(value))
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, value in mapping.items():
        key_str = str(key)
        if is_sensitive_key(key_str):
            redacted[key_str] = "[REDACTED]"
        else:
            redacted[key_str] = redact_value(value)
    return redacted


def redact_text(text: str) -> str:
    redacted = text if type(text) is str else str(text)
    if "\x00" in redacted:
        redacted = redacted.replace("\x00", "")
    if not redacted or _REDACT_FAST_SCREEN_RE.search(redacted) is None:
        return redacted
    has_colon = ":" in redacted
    has_equals = "=" in redacted
    if has_colon and '"' in redacted:
        redacted = _JSON_SECRET_RE.sub(r'\1"[REDACTED]"', redacted)
    if has_colon or has_equals:
        redacted = _ASSIGNMENT_SECRET_RE.sub(r"\1=[REDACTED]", redacted)
    lowered = redacted.lower()
    if "bearer" in lowered:
        redacted = _BEARER_RE.sub("Bearer [REDACTED]", redacted)
    if "token" in lowered:
        redacted = _TOKEN_AUTH_RE.sub("Token [REDACTED]", redacted)
    if "sk-" in redacted:
        redacted = _OPENAI_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
    if "gsk_" in redacted:
        redacted = _GROQ_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
    if "ck_" in redacted:
        redacted = _CELERIS_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
    if "AIza" in redacted:
        redacted = _GOOGLE_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
    if has_equals and ("?" in redacted or "&" in redacted):
        redacted = _URL_SECRET_PARAM_RE.sub(r"\1[REDACTED]", redacted)
    has_backslash = "\\" in redacted
    has_slash = "/" in redacted
    if has_backslash:
        redacted = _SHELL_IPC_PIPE_RE.sub("[REDACTED_PIPE]", redacted)
    if "mmdevapi" in lowered:
        redacted = _NATIVE_AUDIO_ENDPOINT_RE.sub("[REDACTED_ENDPOINT_ID]", redacted)
    if "\\\\" in redacted:
        redacted = _WINDOWS_UNC_PATH_RE.sub("[REDACTED_PATH]", redacted)
    if has_colon and (has_backslash or has_slash):
        redacted = _WINDOWS_ABSOLUTE_PATH_RE.sub("[REDACTED_PATH]", redacted)
    if has_slash:
        redacted = _UNIX_ABSOLUTE_PATH_RE.sub("[REDACTED_PATH]", redacted)
    if has_colon or has_equals:
        redacted = _PROCESS_ID_ASSIGNMENT_RE.sub(
            r"\1[REDACTED_PROCESS_ID]",
            redacted,
        )
    return redacted


def _read_tail(path: Path, *, max_bytes: int = _MAX_LOG_BYTES, start_offset: int = 0) -> str:
    with open_log_reader(path) as handle:
        # Rotation may replace the path after opening. Measure the generation
        # actually held by this reader, not the replacement active file.
        size = os.fstat(handle.fileno()).st_size
        start_offset = max(0, min(start_offset, size))
        readable_size = size - start_offset
        if readable_size > max_bytes:
            handle.seek(size - max_bytes - 1)
            starts_on_line = handle.read(1) == b"\n"
            data = handle.read(max_bytes)
            if not starts_on_line:
                data = data.partition(b"\n")[2]
        else:
            if start_offset:
                handle.seek(start_offset)
            data = handle.read(readable_size)
    text = data.decode("utf-8", errors="replace")
    if path.suffix.lower() == ".jsonl":
        # Share the decoded, allowlisted projection with the Debug Console.
        # Import lazily because that module uses this module's redaction helpers.
        from src.runtime.debug_logs import _decode_log_object, _project_log_object

        lines: list[str] = []
        for number, line in enumerate(text.split("\n"), start=1):
            payload = _decode_log_object(line)
            if payload is None:
                continue
            entry = _project_log_object(payload, source=path.name, line_number=number)
            if payload.get("event") == "managed_backend_exit" and "record" not in payload:
                # Preserve native exit evidence without copying arbitrary extras.
                public = {"event": "managed_backend_exit", "timestampMs": entry.timestamp_ms}
                for key in ("pidHash", "launchKind", "status"):
                    value = payload.get(key)
                    if isinstance(value, str):
                        public[key] = redact_text(value)
                    elif key == "status" and type(value) is int:
                        public[key] = value
            else:
                public = entry.to_public()
            # Escape unpaired surrogates and Unicode line separators so a
            # damaged record cannot break the ZIP writer or split a JSON line.
            lines.append(json.dumps(public, ensure_ascii=True) + "\n")
        return "".join(lines)
    prefix = "[truncated to last complete lines]\n" if readable_size > max_bytes else ""
    return prefix + redact_text(text)


def _write_json(zf: zipfile.ZipFile, name: str, value: dict[str, Any]) -> None:
    zf.writestr(name, json.dumps(redact_mapping(value), indent=2, sort_keys=True))


def _include_text_file(zf: zipfile.ZipFile, source: Path, archive_name: str) -> None:
    if source.is_file():
        zf.writestr(archive_name, _read_tail(source))


def _redacted_environment() -> dict[str, Any]:
    relevant_prefixes = (
        "SCRIBER_",
        "OPENAI_",
        "SONIOX_",
        "ASSEMBLYAI_",
        "DEEPGRAM_",
        "AZURE_",
        "GOOGLE_",
        "GROQ_",
    )
    selected = {
        key: value for key, value in os.environ.items() if key.startswith(relevant_prefixes) or is_sensitive_key(key)
    }
    return redact_mapping(dict(sorted(selected.items())))


def _safe_state(state: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "listening",
        "status",
        "inputWarning",
        "inputWarningCode",
        "backgroundProcessing",
        "recordingState",
        "transcribing",
        "sessionId",
    }
    return {key: state.get(key) for key in sorted(allowed) if key in state}


def _write_runtime_files(
    zf: zipfile.ZipFile,
    *,
    runtime_info: dict[str, Any],
    app_state: dict[str, Any],
    audio_diagnostics: dict[str, Any] | None = None,
    post_processing_diagnostics: dict[str, Any] | None = None,
) -> None:
    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    _write_json(
        zf,
        "manifest.json",
        {
            "generatedAt": generated_at,
            "appVersion": app_version(),
            "apiVersion": runtime_info.get("apiVersion"),
            "runtimeMode": runtime_info.get("runtimeMode"),
            "launchKind": runtime_info.get("launchKind"),
            "pid": runtime_info.get("pid"),
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": platform.python_version(),
            },
        },
    )
    _write_json(zf, "runtime.json", runtime_info)
    _write_json(zf, "state.redacted.json", _safe_state(app_state))
    if audio_diagnostics is not None:
        _write_json(zf, "audio-diagnostics.redacted.json", audio_diagnostics)
    if post_processing_diagnostics is not None:
        _write_json(zf, "post-processing-diagnostics.redacted.json", post_processing_diagnostics)
    _write_json(zf, "environment.redacted.json", _redacted_environment())


def _write_config_files(zf: zipfile.ZipFile) -> None:
    current_settings_path = settings_path()
    if current_settings_path.is_file():
        try:
            if current_settings_path.stat().st_size > _MAX_SETTINGS_BYTES:
                _include_text_file(
                    zf,
                    current_settings_path,
                    "config/settings.redacted.txt",
                )
            else:
                settings_payload = json.loads(current_settings_path.read_text(encoding="utf-8"))
                if isinstance(settings_payload, dict):
                    _write_json(zf, "config/settings.redacted.json", settings_payload)
                else:
                    zf.writestr("config/settings.redacted.txt", redact_text(str(settings_payload)))
        except Exception:
            _include_text_file(zf, current_settings_path, "config/settings.redacted.txt")

    env_path = data_dir() / ".env"
    if not env_path.is_file() and (repo_root() / ".env").is_file():
        env_path = repo_root() / ".env"
    if env_path.is_file():
        _include_text_file(zf, env_path, "config/env.redacted.txt")


def _write_log_files(zf: zipfile.ZipFile) -> None:
    seen: set[Path] = set()
    archive_names: set[str] = set()
    candidates: list[Path] = []
    clear_offsets = load_clear_offsets()
    for directory in (logs_dir(), data_dir() / "logs", repo_root()):
        if not directory.exists():
            continue
        try:
            directory_root = directory.resolve()
        except OSError:
            continue
        for pattern in ("*.log", "*.jsonl", "*crash*.json", "*crash*.jsonl"):
            for candidate in directory.glob(pattern):
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if resolved.is_file() and resolved.is_relative_to(directory_root):
                    candidates.append(resolved)

    def newest_first(path: Path) -> tuple[int, str]:
        try:
            return (-path.stat().st_mtime_ns, str(path))
        except OSError:
            return (0, str(path))

    paths = sorted(set(candidates), key=newest_first)
    for path in paths[:_MAX_LOG_FILES]:
        if path in seen:
            continue
        seen.add(path)
        try:
            archive_name = f"logs/{path.name}"
            if archive_name in archive_names:
                archive_name = f"logs/{path.parent.name}-{path.name}"
            suffix = 2
            while archive_name in archive_names:
                archive_name = f"logs/{path.parent.name}-{suffix}-{path.name}"
                suffix += 1
            archive_names.add(archive_name)
            zf.writestr(archive_name, _read_tail(path, start_offset=clear_offset_for_path(path, clear_offsets)))
        except OSError:
            continue


def create_support_bundle(
    *,
    runtime_info: dict[str, Any],
    app_state: dict[str, Any],
    audio_diagnostics: dict[str, Any] | None = None,
    post_processing_diagnostics: dict[str, Any] | None = None,
    output_dir: Path | None = None,
) -> Path:
    target_dir = output_dir or support_bundles_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    unique = uuid4().hex[:8]
    bundle_path = target_dir / f"scriber-support-{stamp}-{unique}.zip"
    temporary_path = bundle_path.with_suffix(".zip.tmp")

    try:
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            _write_runtime_files(
                zf,
                runtime_info=runtime_info,
                app_state=app_state,
                audio_diagnostics=audio_diagnostics,
                post_processing_diagnostics=post_processing_diagnostics,
            )
            _write_config_files(zf)
            _write_log_files(zf)
        os.replace(temporary_path, bundle_path)
    finally:
        temporary_path.unlink(missing_ok=True)

    def bundle_mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    bundles = sorted(
        target_dir.glob("scriber-support-*.zip"),
        key=bundle_mtime,
        reverse=True,
    )
    for stale_path in bundles[_MAX_SUPPORT_BUNDLES:]:
        with suppress(OSError):
            stale_path.unlink(missing_ok=True)

    return bundle_path
