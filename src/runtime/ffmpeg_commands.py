from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_AUDIO_SAMPLE_RATE = 16000
DEFAULT_AUDIO_CHANNELS = 1
DEFAULT_OPUS_BITRATE = "64k"
# FFmpeg defaults to 10. On recorded speech at 64 kbit/s, 5 leaves the same
# error in the signal and needs about a quarter less time. Below 5 it grows.
_OPUS_UPLOAD_COMPLEXITY = "5"

_QUIET = ("-hide_banner", "-loglevel", "error")
_LOCAL_OUTPUT = (*_QUIET, "-nostdin", "-y")
_FIRST_AUDIO = ("-vn", "-map", "0:a:0")


def _path_arg(path: str | Path) -> str:
    raw = str(path)
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        raise ValueError("FFmpeg command builders accept only local file paths; use yt-dlp for website URLs.")
    return str(Path(raw))


def _audio_format(sample_rate: int, channels: int) -> list[str]:
    return ["-ar", str(int(sample_rate)), "-ac", str(int(channels))]


def _transcode_audio(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    codec: str,
    sample_rate: int,
    channels: int,
    bitrate: str | None = None,
    container: str | None = None,
) -> list[str]:
    args = [ffmpeg, *_LOCAL_OUTPUT, "-i", _path_arg(source_path), *_FIRST_AUDIO, "-c:a", codec]
    if bitrate is not None:
        args.extend(["-b:a", str(bitrate)])
    if codec == "libopus":
        args.extend(["-compression_level", _OPUS_UPLOAD_COMPLEXITY])
    args.extend(_audio_format(sample_rate, channels))
    if container:
        args.extend(["-f", container])
    args.append(_path_arg(target_path))
    return args


def webm_opus_transcode_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    bitrate: str = DEFAULT_OPUS_BITRATE,
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return _transcode_audio(
        ffmpeg,
        source_path,
        target_path,
        codec="libopus",
        sample_rate=sample_rate,
        channels=channels,
        bitrate=bitrate,
    )


def ogg_opus_transcode_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    bitrate: str = DEFAULT_OPUS_BITRATE,
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return _transcode_audio(
        ffmpeg,
        source_path,
        target_path,
        codec="libopus",
        sample_rate=sample_rate,
        channels=channels,
        bitrate=bitrate,
        container="ogg",
    )


def flac_transcode_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return _transcode_audio(
        ffmpeg,
        source_path,
        target_path,
        codec="flac",
        sample_rate=sample_rate,
        channels=channels,
        container="flac",
    )


def mp3_transcode_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    bitrate: str = "64k",
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return _transcode_audio(
        ffmpeg,
        source_path,
        target_path,
        codec="libmp3lame",
        sample_rate=sample_rate,
        channels=channels,
        bitrate=bitrate,
    )


def wav_pcm_transcode_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
    *,
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    """Normalize local media to a standard PCM WAV accepted by local ASR."""
    return _transcode_audio(
        ffmpeg,
        source_path,
        target_path,
        codec="pcm_s16le",
        sample_rate=sample_rate,
        channels=channels,
        container="wav",
    )


def meeting_multitrack_flac_args(
    ffmpeg: str,
    microphone_clean_path: str | Path,
    system_path: str | Path,
    target_path: str | Path,
    *,
    microphone_raw_path: str | Path | None = None,
) -> list[str]:
    """Create independently addressable mic-clean/system and optional mic-raw FLAC tracks."""
    paths: list[tuple[str | Path, str]] = []
    if microphone_raw_path is not None:
        paths.append((microphone_raw_path, "Microphone raw"))
    paths.extend([(microphone_clean_path, "Microphone clean"), (system_path, "System audio")])
    return meeting_lossless_archive_args(ffmpeg, paths, target_path)


def meeting_lossless_archive_args(
    ffmpeg: str,
    tracks: list[tuple[str | Path, str]],
    target_path: str | Path,
    *,
    stream_copy: bool = False,
) -> list[str]:
    """Create a Matroska/FLAC archive with one addressable stream per source."""
    if not tracks:
        raise ValueError("A meeting archive requires at least one audio track.")
    inputs: list[str] = []
    maps: list[str] = []
    metadata: list[str] = []
    for index, (path, title) in enumerate(tracks):
        inputs.extend(["-i", _path_arg(path)])
        maps.extend(["-map", f"{index}:a:0"])
        metadata.extend([f"-metadata:s:a:{index}", f"title={title}"])
    return [
        ffmpeg,
        *_LOCAL_OUTPUT,
        *inputs,
        *maps,
        "-c:a",
        "copy" if stream_copy else "flac",
        *metadata,
        "-f",
        "matroska",
        _path_arg(target_path),
    ]


def lossless_flac_track_args(
    ffmpeg: str,
    source_path: str | Path,
    target_path: str | Path,
) -> list[str]:
    """Encode one canonical meeting PCM track as a lossless FLAC working file."""
    return [
        ffmpeg,
        *_LOCAL_OUTPUT,
        "-i",
        _path_arg(source_path),
        "-map",
        "0:a:0",
        "-vn",
        "-c:a",
        "flac",
        *_audio_format(DEFAULT_AUDIO_SAMPLE_RATE, DEFAULT_AUDIO_CHANNELS),
        "-f",
        "flac",
        _path_arg(target_path),
    ]


def meeting_opus_playback_args(
    ffmpeg: str,
    source_paths: list[str | Path],
    target_path: str | Path,
    *,
    timeline_origins_ms: list[int] | None = None,
) -> list[str]:
    """Create a mono Opus playback derivative from one or more source tracks."""
    if not source_paths:
        raise ValueError("Meeting playback requires at least one audio track.")
    origins = list(timeline_origins_ms or [0] * len(source_paths))
    if len(origins) != len(source_paths):
        raise ValueError("Meeting playback requires one timeline origin per source track.")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in origins):
        raise ValueError("Meeting playback timeline origins must be non-negative milliseconds.")
    inputs: list[str] = []
    for path in source_paths:
        inputs.extend(["-i", _path_arg(path)])
    delay_filters = [f"[{index}:a]adelay={origin}:all=1[a{index}]" for index, origin in enumerate(origins)]
    if len(source_paths) == 1:
        filter_graph = delay_filters[0]
        output_label = "[a0]"
    else:
        labels = "".join(f"[a{index}]" for index in range(len(source_paths)))
        delay_filters.append(f"{labels}amix=inputs={len(source_paths)}:duration=longest:normalize=0[a]")
        filter_graph = ";".join(delay_filters)
        output_label = "[a]"
    return [
        ffmpeg,
        *_LOCAL_OUTPUT,
        *inputs,
        "-filter_complex",
        filter_graph,
        "-map",
        output_label,
        "-c:a",
        "libopus",
        "-b:a",
        DEFAULT_OPUS_BITRATE,
        *_audio_format(DEFAULT_AUDIO_SAMPLE_RATE, DEFAULT_AUDIO_CHANNELS),
        _path_arg(target_path),
    ]


def mp3_encode_pcm_pipe_args(
    ffmpeg: str,
    *,
    input_sample_rate: int,
    input_channels: int,
    bitrate: str = "64k",
    output_sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    output_channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return [
        ffmpeg,
        *_QUIET,
        "-f",
        "s16le",
        *_audio_format(input_sample_rate, input_channels),
        "-i",
        "pipe:0",
        *_FIRST_AUDIO,
        "-c:a",
        "libmp3lame",
        "-b:a",
        str(bitrate),
        *_audio_format(output_sample_rate, output_channels),
        "-f",
        "mp3",
        "pipe:1",
    ]


def mp3_capture_args(ffmpeg: str, *, sample_rate: int, channels: int) -> list[str]:
    """Encode PCM from standard input like :func:`mp3_transcode_args` encodes its WAV.

    The caller appends a seekable output path. Both then write the same bytes.
    """
    return [
        ffmpeg,
        *_QUIET,
        "-y",
        "-f",
        "s16le",
        *_audio_format(sample_rate, channels),
        "-i",
        "pipe:0",
        *_FIRST_AUDIO,
        "-c:a",
        "libmp3lame",
        "-b:a",
        "64k",
        *_audio_format(DEFAULT_AUDIO_SAMPLE_RATE, DEFAULT_AUDIO_CHANNELS),
    ]


def pcm_pipe_decode_args(
    ffmpeg: str,
    source_path: str | Path,
    *,
    sample_rate: int = DEFAULT_AUDIO_SAMPLE_RATE,
    channels: int = DEFAULT_AUDIO_CHANNELS,
) -> list[str]:
    return [
        ffmpeg,
        *_QUIET,
        "-nostdin",
        "-i",
        _path_arg(source_path),
        *_FIRST_AUDIO,
        "-ac",
        str(int(channels)),
        "-ar",
        str(int(sample_rate)),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "-",
    ]


def _probe(
    ffprobe: str,
    file_path: str | Path,
    entries: str,
    *,
    stream: str = "",
    output: str = "default=noprint_wrappers=1:nokey=1",
    max_packets: int | None = None,
) -> list[str]:
    args = [ffprobe, "-v", "error"]
    if stream:
        args.extend(["-select_streams", stream])
    if max_packets is not None:
        args.extend(["-read_intervals", f"%+#{max_packets}"])
    args.extend(["-show_entries", entries, "-of", output, _path_arg(file_path)])
    return args


def ffprobe_duration_args(ffprobe: str, file_path: str | Path) -> list[str]:
    return _probe(ffprobe, file_path, "format=duration")


def mp3_decode_clock_args(ffmpeg: str, file_path: str | Path) -> list[str]:
    """Count decoded mono samples without storing PCM or requiring the null muxer."""
    decode = pcm_pipe_decode_args(ffmpeg, file_path, sample_rate=8_000, channels=1)
    # Emit only the final progress report within the 120 second process
    # deadline. Only the small report goes to stdout, never the audio.
    return [*decode[:-1], "-nostats", "-stats_period", "121", "-progress", "pipe:1", "-y", os.devnull]


def ffprobe_audio_format_args(ffprobe: str, file_path: str | Path) -> list[str]:
    """Return one bounded JSON probe for the first audio stream.

    Container names and codec names are both required: an ``ogg`` or ``webm``
    suffix alone is never evidence that the payload contains Opus.
    """
    mp3 = Path(file_path).suffix.lower() == ".mp3"
    return _probe(
        ffprobe,
        file_path,
        ("frame=nb_samples:" if mp3 else "") + "stream=codec_name,codec_type,sample_fmt,bits_per_sample,"
        "bits_per_raw_sample,sample_rate,channels:format=format_name,duration",
        stream="a:0",
        output="json",
        # A decoder can reject every frame even when the demuxer exits 0.
        max_packets=16 if mp3 else None,
    )


def ffprobe_video_stream_args(
    ffprobe: str,
    file_path: str | Path,
    *,
    include_all_streams: bool = False,
) -> list[str]:
    return _probe(ffprobe, file_path, "stream=codec_type", stream="" if include_all_streams else "v:0")


def classify_ffmpeg_stderr(stderr: str) -> str:
    text = (stderr or "").strip()
    lowered = text.lower()
    if "stream map" in lowered and "matches no streams" in lowered:
        return "No audio stream was found in the selected file."
    if any(
        marker in lowered
        for marker in (
            "invalid data found",
            "moov atom not found",
            "duplicate element",
            "invalid as first byte of an ebml number",
            "exceeds containing master element",
            "error opening input: end of file",
        )
    ):
        return "The media file appears to be corrupted or incomplete."
    if "unknown decoder" in lowered or "unsupported codec" in lowered or "decoder not found" in lowered:
        return "The media file uses an audio codec that this app cannot decode."
    return text
