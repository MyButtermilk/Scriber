"""The upload policy shared by File transcription uploads and Meeting imports."""

from __future__ import annotations

from pathlib import Path

from src.api.upload_policy import (
    ALLOWED_UPLOAD_EXTENSIONS,
    MAX_UPLOAD_FILENAME_UTF16_UNITS,
    VIDEO_EXTENSIONS,
    FileUploadLimits,
    file_upload_limits,
    format_upload_limit,
    safe_upload_filename,
)


def test_filename_sanitisation_flattens_paths_and_rejects_traversal():
    for raw, expected in (
        ("subdir/evil.mp3", "evil.mp3"),
        ("", "uploaded_file"),
        ("   ", "uploaded_file"),
        (".", "uploaded_file"),
        ("..", "uploaded_file"),
        ("trailing.  ", "trailing"),
    ):
        assert safe_upload_filename(raw) == expected, f"{raw=!r}"

    for raw in (
        "..\\..\\escape.wav",
        "../../escape.wav",
        "C:\\Windows\\System32\\cmd.exe.mp3",
        "/etc/passwd.wav",
    ):
        cleaned = safe_upload_filename(raw)
        assert "/" not in cleaned and "\\" not in cleaned, f"{raw=!r} -> {cleaned=!r}"
        assert cleaned not in {".", ".."}, f"{raw=!r} -> {cleaned=!r}"
        assert Path(cleaned).name == cleaned, f"{raw=!r} -> {cleaned=!r}"


def test_characters_ntfs_rejects_and_reserved_device_names_are_sanitised():
    for raw in ("bad<name>.mp3", 'q:"uote".wav', "pipe|bar.m4a", "null\x00byte.mp3", "lone\ud800surrogate.mp3"):
        cleaned = safe_upload_filename(raw)
        assert not set(cleaned) & set('<>:"/\\|?*'), f"{raw=!r} -> {cleaned=!r}"
        assert "\x00" not in cleaned, f"{raw=!r}"
        assert not any(0xD800 <= ord(character) <= 0xDFFF for character in cleaned), f"{raw=!r}"

    for reserved in ("CON.mp3", "AUX", "COM1.mp3", "COM¹.mp3", "LPT³.flac", "CON .txt", "NUL.extra.log"):
        assert safe_upload_filename(reserved).startswith("_"), f"{reserved=!r}"

    for raw in ("../CON<bad>.mp3", "folder/ file.mp3"):
        once = safe_upload_filename(raw)
        assert safe_upload_filename(once) == once, f"{raw=!r}"


def test_filename_length_bounds_preserve_extension_reserved_prefix_and_utf16_units():
    long_audio = safe_upload_filename(f"{'a' * 400}.mp3")
    assert len(long_audio) == MAX_UPLOAD_FILENAME_UTF16_UNITS and long_audio.endswith(".mp3")
    assert len(safe_upload_filename("b" * 400)) == MAX_UPLOAD_FILENAME_UTF16_UNITS
    assert len(safe_upload_filename(f"a.{'x' * 200}")) <= MAX_UPLOAD_FILENAME_UTF16_UNITS

    for candidate in (f"CON.{'x' * 200}", f"CONx.{'a' * 176}"):
        cleaned = safe_upload_filename(candidate)
        assert cleaned.startswith("_")
        assert len(cleaned.encode("utf-16-le")) // 2 <= MAX_UPLOAD_FILENAME_UTF16_UNITS

    non_bmp = safe_upload_filename(f"{'😀' * 126}.mp3")
    assert len(non_bmp.encode("utf-16-le")) // 2 <= MAX_UPLOAD_FILENAME_UTF16_UNITS
    assert non_bmp.endswith(".mp3")
    assert safe_upload_filename(f"{'.' * 180}a") == "uploaded_file"


def test_shared_media_policy_extensions_and_limit_formatting():
    assert isinstance(ALLOWED_UPLOAD_EXTENSIONS, frozenset)
    assert isinstance(VIDEO_EXTENSIONS, frozenset)
    assert ".mp4" in ALLOWED_UPLOAD_EXTENSIONS and ".mp3" in ALLOWED_UPLOAD_EXTENSIONS
    assert VIDEO_EXTENSIONS < ALLOWED_UPLOAD_EXTENSIONS
    assert ".exe" not in ALLOWED_UPLOAD_EXTENSIONS

    for limit_bytes, expected in (
        (25 * 1024 * 1024, "25MB"),
        (2 * 1024 * 1024 * 1024, "2GB"),
        (int(1.5 * 1024 * 1024 * 1024), "1.5GB"),
        (0, "0MB"),
    ):
        assert format_upload_limit(limit_bytes) == expected


def test_provider_bound_limits_and_ingest_boundaries(monkeypatch):
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)

    for provider, expected_bytes, expected_label in (
        ("soniox", 2 * 1024 * 1024 * 1024, "2GB"),
        ("soniox_async", 2 * 1024 * 1024 * 1024, "2GB"),
        ("mistral", 512 * 1024 * 1024, "512MB"),
        ("assemblyai", 2_200_000_000, "2.2GB"),
        ("smallest", 25 * 1024 * 1024, "25MB"),
        ("azure_mai", 2 * 1024 * 1024 * 1024, "2GB"),
        ("openrouter_stt", 2 * 1024 * 1024 * 1024, "2GB"),
        ("modulate_async", 100 * 1024 * 1024, "100MB"),
        ("openai", 2048 * 1024 * 1024, "2GB"),
    ):
        limits = file_upload_limits(provider, source_is_video=False)
        assert isinstance(limits, FileUploadLimits), f"{provider=}"
        assert (limits.final_audio.max_bytes, limits.final_audio.label) == (expected_bytes, expected_label), (
            f"{provider=}"
        )

    assert file_upload_limits("soniox", source_is_video=False).ingest.max_bytes == 2048 * 1024 * 1024
    assert file_upload_limits("assemblyai", source_is_video=False).ingest.max_bytes == 2_200_000_000


def test_environment_override_and_video_admission_limits(monkeypatch):
    monkeypatch.setenv("SCRIBER_UPLOAD_MAX_BYTES", "123")
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)

    limits = file_upload_limits("soniox", source_is_video=False)
    assert limits.final_audio.max_bytes == 123
    assert limits.final_audio.label == "0MB"
    assert limits.ingest.max_bytes == 2048 * 1024 * 1024

    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.setenv("SCRIBER_UPLOAD_MAX_MB", "300")
    assert file_upload_limits("soniox", source_is_video=False).final_audio.max_bytes == 300 * 1024 * 1024

    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)
    video_limits = file_upload_limits("smallest", source_is_video=True)
    assert video_limits.source_is_video is True
    assert video_limits.ingest is None
    assert video_limits.final_audio.max_bytes == 25 * 1024 * 1024
