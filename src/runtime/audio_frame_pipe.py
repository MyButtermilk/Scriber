from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Final

AUDIO_FRAME_MAGIC: Final[bytes] = b"SAF1"
AUDIO_FRAME_VERSION: Final[int] = 2
AUDIO_FRAME_HEADER_LEN: Final[int] = 36
AUDIO_FRAME_MAX_PAYLOAD_BYTES: Final[int] = 1024 * 1024
AUDIO_FRAME_FLAG_PREBUFFER: Final[int] = 0x0001
AUDIO_FRAME_FLAG_END_OF_STREAM: Final[int] = 0x0002

_HEADER_STRUCT = struct.Struct("<4sHHIQQIHH")


class AudioFrameProtocolError(ValueError):
    """Raised when a Rust audio-frame pipe message violates the protocol."""


@dataclass(frozen=True, slots=True)
class AudioFrameHeader:
    payload_len: int
    sequence: int
    timestamp_micros: int
    frame_count: int
    channels: int
    flags: int = 0

    @property
    def expected_payload_len(self) -> int:
        return int(self.channels) * int(self.frame_count) * 2

    def validate(self) -> None:
        channels = int(self.channels)
        if not (1 <= channels <= 16):
            raise AudioFrameProtocolError(f"invalid audio frame channel count: {self.channels}")
        frame_count = int(self.frame_count)
        payload_len = int(self.payload_len)
        flags = int(self.flags)
        if frame_count <= 0:
            zero_length_eos = (
                frame_count == 0
                and payload_len == 0
                and bool(flags & AUDIO_FRAME_FLAG_END_OF_STREAM)
                and not bool(flags & AUDIO_FRAME_FLAG_PREBUFFER)
            )
            if not zero_length_eos:
                raise AudioFrameProtocolError(f"invalid audio frame count: {self.frame_count}")
        if not (0 <= payload_len <= AUDIO_FRAME_MAX_PAYLOAD_BYTES):
            raise AudioFrameProtocolError(f"audio frame payload too large: {self.payload_len}")
        expected = channels * frame_count * 2
        if payload_len != expected:
            raise AudioFrameProtocolError(
                f"audio frame payload length mismatch: expected {expected}, got {self.payload_len}"
            )

    def encode(self) -> bytes:
        self.validate()
        return _HEADER_STRUCT.pack(
            AUDIO_FRAME_MAGIC,
            AUDIO_FRAME_HEADER_LEN,
            AUDIO_FRAME_VERSION,
            int(self.payload_len),
            int(self.sequence),
            int(self.timestamp_micros),
            int(self.frame_count),
            int(self.channels),
            int(self.flags),
        )


class AudioFrameSequenceGuard:
    def __init__(self) -> None:
        self._next_sequence = 0

    @property
    def next_sequence(self) -> int:
        return self._next_sequence

    def verify_and_advance(self, header: AudioFrameHeader) -> None:
        seq = header.sequence if type(header.sequence) is int else int(header.sequence)
        if seq != self._next_sequence:
            raise AudioFrameProtocolError(
                f"audio frame sequence out of order: expected {self._next_sequence}, got {header.sequence}"
            )
        self._next_sequence = seq + 1


def decode_audio_frame_header(data: bytes | bytearray | memoryview) -> AudioFrameHeader:
    if len(data) < AUDIO_FRAME_HEADER_LEN:
        raise AudioFrameProtocolError(
            f"audio frame header too short: expected {AUDIO_FRAME_HEADER_LEN}, got {len(data)}"
        )
    if type(data) is memoryview and not data.c_contiguous:
        data = data[:AUDIO_FRAME_HEADER_LEN].tobytes()
    (
        magic,
        header_len,
        version,
        payload_len,
        sequence,
        timestamp_micros,
        frame_count,
        channels,
        flags,
    ) = _HEADER_STRUCT.unpack_from(data)
    if magic != AUDIO_FRAME_MAGIC:
        raise AudioFrameProtocolError(f"invalid audio frame magic: {magic!r}")
    if header_len != AUDIO_FRAME_HEADER_LEN:
        raise AudioFrameProtocolError(f"invalid audio frame header length: {header_len}")
    if version != AUDIO_FRAME_VERSION:
        raise AudioFrameProtocolError(f"unsupported audio frame version: {version}")
    if not (1 <= channels <= 16):
        raise AudioFrameProtocolError(f"invalid audio frame channel count: {channels}")
    if frame_count <= 0 and not (
        frame_count == 0
        and payload_len == 0
        and (flags & AUDIO_FRAME_FLAG_END_OF_STREAM)
        and not (flags & AUDIO_FRAME_FLAG_PREBUFFER)
    ):
        raise AudioFrameProtocolError(f"invalid audio frame count: {frame_count}")
    if payload_len > AUDIO_FRAME_MAX_PAYLOAD_BYTES:
        raise AudioFrameProtocolError(f"audio frame payload too large: {payload_len}")
    expected = channels * frame_count * 2
    if payload_len != expected:
        raise AudioFrameProtocolError(f"audio frame payload length mismatch: expected {expected}, got {payload_len}")
    return AudioFrameHeader(payload_len, sequence, timestamp_micros, frame_count, channels, flags)


def encode_audio_frame(header: AudioFrameHeader, payload: bytes | bytearray | memoryview) -> bytes:
    payload_bytes = bytes(payload)
    header.validate()
    if len(payload_bytes) != int(header.payload_len):
        raise AudioFrameProtocolError(
            f"audio frame payload length mismatch: expected {header.payload_len}, got {len(payload_bytes)}"
        )
    return header.encode() + payload_bytes


def decode_audio_frame(data: bytes | bytearray | memoryview) -> tuple[AudioFrameHeader, bytes]:
    view = memoryview(data)
    header = decode_audio_frame_header(view)
    expected_len = AUDIO_FRAME_HEADER_LEN + int(header.payload_len)
    if len(view) != expected_len:
        raise AudioFrameProtocolError(f"audio frame payload length mismatch: expected {expected_len}, got {len(view)}")
    return header, bytes(view[AUDIO_FRAME_HEADER_LEN:])
