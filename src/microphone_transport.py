"""Pipecat adapter for a native microphone session that may already be running."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pipecat.frames.frames import EndFrame, InputAudioRawFrame as InputAudioRawFrame, StartFrame
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_transport import TransportParams

if TYPE_CHECKING:
    from src.microphone import MicrophoneInput


def as_pipeline_input(source: MicrophoneInput | FrameProcessor) -> FrameProcessor:
    """Keep existing Pipecat sources and adapt the native capture session."""
    return source if isinstance(source, FrameProcessor) else source.transport


class MicrophoneTransport(BaseInputTransport):
    def __init__(self, capture: MicrophoneInput, sample_rate: int, channels: int):
        super().__init__(
            params=TransportParams(
                audio_in_enabled=True,
                audio_in_sample_rate=sample_rate,
                audio_in_channels=channels,
                audio_in_passthrough=True,
            )
        )
        self._capture: MicrophoneInput | None = capture

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        if self._capture is None:
            raise RuntimeError("Microphone transport already closed")
        await self._capture.start(frame)

    async def stop(self, frame: EndFrame) -> None:
        if self._capture is not None:
            await self._capture.stop(frame)

    async def stop_transport(self, frame: EndFrame | None) -> None:
        await super().stop(frame if frame is not None else EndFrame())

    async def cleanup(self) -> None:
        try:
            await super().cleanup()
        finally:
            # The input retains its transport for the provider drain fence.
            self._capture = None
