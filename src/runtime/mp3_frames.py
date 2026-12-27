"""Count MPEG Layer III packets for duration gates and byte-accurate split planning."""

from __future__ import annotations

import mmap
import os
import subprocess
from array import array
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

from src.runtime.ffmpeg_commands import mp3_decode_clock_args
from src.runtime.media_tools import require_media_tool
from src.runtime.subprocess_utils import hidden_subprocess_kwargs

_MPEG_V1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG_V2_L3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MPEG_SAMPLE_RATES = {
    3: (44_100, 48_000, 32_000, 0),  # MPEG 1
    2: (22_050, 24_000, 16_000, 0),  # MPEG 2
    0: (11_025, 12_000, 8_000, 0),  # MPEG 2.5
}


@dataclass(frozen=True, slots=True)
class Mp3FrameIndex:
    """Exact MPEG Layer III frame table for fast planning and part verification."""

    samples_per_frame: int
    # Start of every frame, then the end of the last one. Uniform frames need
    # only a range; variable frames use four bytes each.
    byte_offsets: array[int] | range
    sample_rate: int
    channels: int
    byte_length: int
    has_id3_metadata: bool
    variable_bitrate: bool = False

    @property
    def duration_ms(self) -> int:
        return max(1, round((len(self.byte_offsets) - 1) * self.samples_per_frame * 1000 / self.sample_rate))

    @property
    def packet_bytes(self) -> int:
        return self.byte_offsets[-1] - self.byte_offsets[0]

    def window_estimate(self, start_ms: int, end_ms: int) -> tuple[int, int]:
        start_sample = max(0, start_ms * self.sample_rate // 1000)
        end_sample = max(start_sample, end_ms * self.sample_rate // 1000)
        last = len(self.byte_offsets) - 1
        left = min(last, start_sample // self.samples_per_frame)
        right = min(last, end_sample // self.samples_per_frame + 1)
        est_bytes = max(0, self.byte_offsets[right] - self.byte_offsets[left])
        est_samples = max(0, right - left) * self.samples_per_frame
        est_duration_ms = max(1, round(est_samples * 1000 / self.sample_rate)) if est_samples else 0
        return est_bytes, est_duration_ms

    def end_ms_for_bytes(self, start_ms: int, byte_budget: int) -> int:
        """Last nominal end whose complete frame estimate fits this byte budget."""
        left = start_ms * self.sample_rate // (1000 * self.samples_per_frame)
        limit = self.byte_offsets[left] + max(0, byte_budget)
        right = bisect_right(self.byte_offsets, limit) - 1
        if right == len(self.byte_offsets) - 1:
            return self.duration_ms
        # window_estimate includes the frame containing the end timestamp.
        return max(start_ms, (right * self.samples_per_frame * 1000 - 1) // self.sample_rate)


def scan_mp3_frames(path: Path) -> Mp3FrameIndex | None:
    """Parse a clean MPEG Layer III file strictly; return ``None`` on any anomaly."""
    if path.suffix.lower() != ".mp3" or not path.is_file():
        return None
    try:
        with path.open("rb") as source:
            # The offsets have four bytes. Larger streams require decoding.
            if not 4 <= os.fstat(source.fileno()).st_size <= 0xFFFFFFFF:
                return None
            with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
                return _parse_mp3_frames(data)
    except OSError, ValueError:
        # A readable file need not support memory mapping.
        return None


def decoded_duration_ms(progress: bytes) -> int:
    """Read the actual PCM byte count. The packet clock can drift on rate changes."""
    lines = progress.rsplit(b"progress=continue", 1)[-1].splitlines()
    sizes = [line.removeprefix(b"total_size=") for line in lines if line.startswith(b"total_size=")]
    if len(sizes) != 1 or not sizes[0].isdigit() or lines[-1] != b"progress=end":
        raise ValueError("Incomplete MP3 sample count.")
    byte_count = int(sizes[0])
    if byte_count <= 0 or byte_count % 2:
        raise ValueError("Incomplete MP3 sample count.")
    # At 8 kHz mono s16le there are 16 bytes/ms. Round up at hard limits.
    return (byte_count + 15) // 16


def mp3_duration_ms(source: Path, *, timeout: float) -> int:
    """Measure an MP3 in a worker. Fall back to decoded samples only for uncertain layouts."""
    scanned = scan_mp3_frames(source)
    if scanned is not None:
        return scanned.duration_ms
    if not source.is_file():
        raise ValueError("MP3 source is not a file.")
    result = subprocess.run(
        mp3_decode_clock_args(require_media_tool("ffmpeg"), source),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
        **hidden_subprocess_kwargs(),
    )
    if result.returncode:
        raise ValueError("MP3 sample count failed.")
    return decoded_duration_ms(result.stdout)


def _uniform_frame_offsets(data: mmap.mmap, pos: int, end: int, frame_size: int) -> range | None:
    # The first three header bytes fix the MPEG version, layer, sample rate,
    # bitrate and padding. Check every frame, not just a sample. Strided reads
    # in bounded blocks avoid both per-frame Python work and large allocations.
    if (end - pos) % frame_size:
        return None
    header = data[pos : pos + 3]
    step = frame_size * 65_536
    for start in range(pos, end, step):
        stop = min(start + step, end)
        count = (stop - start) // frame_size
        for offset, value in enumerate(header):
            if data[start + offset : stop : frame_size].count(value) != count:
                return None
    return range(pos, end + 1, frame_size)


def _parse_mp3_frames(data: mmap.mmap) -> Mp3FrameIndex | None:
    total_bytes = len(data)
    pos = 0
    has_id3 = False
    if data[:3] == b"ID3" and total_bytes >= 10:
        b6, b7, b8, b9 = data[6], data[7], data[8], data[9]
        if (b6 | b7 | b8 | b9) & 0x80:
            return None
        tag_size = (b6 << 21) | (b7 << 14) | (b8 << 7) | b9
        pos = 10 + tag_size + (10 if data[5] & 0x10 else 0)
        has_id3 = True
    end = (
        total_bytes - 128
        if total_bytes >= 128 and data[total_bytes - 128 : total_bytes - 125] == b"TAG"
        else total_bytes
    )
    # APEv2 size includes the footer, but not the optional header. Only
    # skip a matching pair. A footer alone is insufficient to cut audio.
    if end >= 32 and data[end - 32 : end - 24] == b"APETAGEX":
        footer = data[end - 32 : end]
        size = int.from_bytes(footer[12:16], "little")
        header = end - size - 32
        if (
            size < 32
            or header < pos
            or int.from_bytes(footer[8:12], "little") != 2000
            or footer[23] != 0x80
            or data[header : header + 32] != footer[:23] + b"\xa0" + footer[24:]
        ):
            return None
        end = header
    if pos >= end:
        return None
    byte_offsets = array("I", (pos,))
    samples_per_frame = 0
    first_sr = 0
    first_ch = 0
    first_bitrate = 0
    variable_bitrate = False
    frames = 0
    while pos + 4 <= end:
        b0 = data[pos]
        b1 = data[pos + 1]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            return None
        version = (b1 >> 3) & 0x03
        layer = (b1 >> 1) & 0x03
        if version == 1 or layer != 1:
            return None
        b2 = data[pos + 2]
        bitrate_idx = (b2 >> 4) & 0x0F
        rate_idx = (b2 >> 2) & 0x03
        padding = (b2 >> 1) & 0x01
        if bitrate_idx == 0 or bitrate_idx == 15 or rate_idx == 3:
            return None
        sample_rate = _MPEG_SAMPLE_RATES[version][rate_idx]
        if version == 3:
            bitrate = _MPEG_V1_L3_BITRATES[bitrate_idx] * 1000
            samples_per_frame = 1152
            frame_size = (144 * bitrate) // sample_rate + padding
        else:
            bitrate = _MPEG_V2_L3_BITRATES[bitrate_idx] * 1000
            samples_per_frame = 576
            frame_size = (72 * bitrate) // sample_rate + padding
        if frame_size < 4 or pos + frame_size > end:
            return None
        if frames == 0:
            first_sr = sample_rate
            first_ch = 1 if ((data[pos + 3] >> 6) & 0x03) == 3 else 2
            if pos + 40 <= pos + frame_size and data[pos + 36 : pos + 40] == b"VBRI":
                return None
            xing_offset = pos + 4 + ((17 if first_ch == 1 else 32) if version == 3 else (9 if first_ch == 1 else 17))
            if xing_offset + 4 <= pos + frame_size and data[xing_offset : xing_offset + 4] in (b"Xing", b"Info"):
                pos += frame_size
                byte_offsets[0] = pos
                frames += 1
                continue
        elif sample_rate != first_sr:
            return None
        # A single plausible header is not enough to establish the format.
        if len(byte_offsets) == 1:
            first_bitrate = bitrate
            if end - pos >= 2 * frame_size:
                uniform = _uniform_frame_offsets(data, pos, end, frame_size)
                if uniform is not None:
                    return Mp3FrameIndex(samples_per_frame, uniform, first_sr, first_ch, total_bytes, has_id3)
        elif bitrate != first_bitrate:
            variable_bitrate = True
        pos += frame_size
        byte_offsets.append(pos)
        frames += 1
    if pos != end or len(byte_offsets) < 3 or first_sr <= 0:
        return None
    return Mp3FrameIndex(
        samples_per_frame=samples_per_frame,
        byte_offsets=byte_offsets,
        sample_rate=first_sr,
        channels=first_ch,
        byte_length=total_bytes,
        has_id3_metadata=has_id3,
        variable_bitrate=variable_bitrate,
    )
