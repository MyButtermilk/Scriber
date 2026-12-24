# Connection configuration adapted from pipecat-ai 1.14.0.
# Copyright (c) 2024-2026, Daily. SPDX-License-Identifier: BSD-2-Clause

"""Private transport adapter for the pinned Pipecat 1.14 Soniox client.

Pipecat authenticates the handshake with the same Bearer header. This adapter
keeps websockets' wire logging disabled and never forwards transport exception
text or provider error messages. Token parsing, endpointing, keepalive and
reconnect orchestration remain inherited. Retain the class name because the
pipeline's manual-finalization and cleanup paths identify Soniox by name.
"""

import asyncio
import json
from contextlib import suppress

from loguru import logger
from pipecat.frames.frames import EndFrame, Frame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.soniox.stt import (
    FINALIZED_TOKEN,
    SonioxContextObject,
    SonioxSTTService as PipecatSonioxSTTService,
    _language_from_tokens,
    _prepare_language_hints,
)
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.types import assert_given
from websockets.protocol import State

from src.pipeline_processors import _ProviderCommitResults
from src.runtime.remote_cleanup import close_transport_in_background
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.soniox_websocket import connect_soniox_websocket

_END_FRAME_ANSWER_SECONDS = 3.0


class SonioxSTTService(PipecatSonioxSTTService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Settles once per answer to a manual finalize request, and when a
        # connection ends. An ordinary semantic endpoint never settles it.
        self.manual_finalize_results = _ProviderCommitResults()
        # Lets a stop wait until every final has reached the transcript.
        self.finals_pushed = 0
        self.manual_stop_requested = False
        self._cleanup_tasks: AsyncTaskSupervisor | None = None

    def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
        self._cleanup_tasks = cleanup_tasks

    async def _disconnect_websocket(self):
        """Close the websocket without holding back already-finalized text."""
        websocket, self._websocket = self._websocket, None
        try:
            if websocket is not None:
                logger.debug("Disconnecting from Soniox STT")
                await close_transport_in_background(
                    websocket.close,
                    self._cleanup_tasks,
                    name="soniox_realtime_ws_close",
                )
        finally:
            await self._call_event_handler("on_disconnected")

    async def stop(self, frame: EndFrame):
        """Wait briefly for the last words when no manual finalize has done so.

        A short dictation can be stopped before the handshake has completed. Its
        queued audio is sent only now, and the inherited stop would close the
        socket before the transcript arrives.
        """
        if self._websocket and self._websocket.state is State.OPEN and not self.manual_stop_requested:
            settled = self.manual_finalize_results.settled
            await self._send_stop_recording()
            if not await self.manual_finalize_results.wait_for(settled + 1, idle_timeout=_END_FRAME_ANSWER_SECONDS):
                logger.warning("Soniox did not finish the transcript before the connection was closed")
        await super().stop(frame)

    async def push_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM):
        if isinstance(frame, TranscriptionFrame) and frame.text:
            self.finals_pushed += 1
        await super().push_frame(frame, direction)

    async def _receive_messages(self):
        """Keep confirmed words when a connection ends in the middle of a sentence.

        The inherited loop emits final tokens only at an endpoint and starts each
        connection with an empty buffer, so a reconnect would drop them silently.
        """
        interruption: Exception | None = None
        try:
            await super()._receive_messages()
        except Exception as exc:
            interruption = exc
        tokens, self._final_transcription_buffer = self._final_transcription_buffer, []
        text = "".join(token["text"] for token in tokens)
        if text.strip():
            # Not an ErrorFrame: that would stop the microphone although the
            # reconnect may well succeed.
            logger.warning("Soniox connection ended inside a sentence; keeping its confirmed words")
            await self.push_frame(
                TranscriptionFrame(
                    text=text,
                    user_id=self._user_id,
                    timestamp=time_now_iso8601(),
                    language=_language_from_tokens(tokens),
                    result=tokens,
                    finalized=True,
                )
            )
            await self._user_turn_stopped()
        self.manual_finalize_results.settle()
        if interruption is not None:
            raise interruption

    async def _connect_websocket(self):
        """Establish the websocket connection to Soniox."""
        websocket = None
        try:
            if self._websocket and self._websocket.state is State.OPEN:
                return

            logger.debug("Connecting to Soniox STT")

            # Pipecat's connector bounds the closing handshake and each send, so an
            # unresponsive peer cannot hold up a stop for websockets' 10 s default.
            websocket = await connect_soniox_websocket(
                self._url,
                self._api_key,
                connect_factory=self._websocket_connect,
            )
            self._websocket = websocket

            if not self._websocket:
                raise ConnectionError("Soniox transport unavailable")

            # If vad_force_turn_endpoint is not enabled, we need to enable endpoint detection.
            # Either one or the other is required.
            enable_endpoint_detection = not self._vad_force_turn_endpoint

            s = self._settings

            context = s.context
            if isinstance(context, SonioxContextObject):
                context = context.model_dump()

            # Send the initial configuration message.
            config = {
                "model": s.model,
                "audio_format": self._audio_format,
                "num_channels": self._num_channels,
                "enable_endpoint_detection": enable_endpoint_detection,
                "max_endpoint_delay_ms": s.max_endpoint_delay_ms,
                "endpoint_sensitivity": s.endpoint_sensitivity,
                "endpoint_latency_adjustment_level": s.endpoint_latency_adjustment_level,
                "sample_rate": self.sample_rate,
                "language_hints": _prepare_language_hints(assert_given(s.language_hints)),
                "language_hints_strict": s.language_hints_strict,
                "context": context,
                "enable_speaker_diarization": s.enable_speaker_diarization,
                "enable_language_identification": s.enable_language_identification,
                "client_reference_id": s.client_reference_id,
            }

            # Send the configuration message.
            await self._websocket.send(json.dumps(config))

            await self._call_event_handler("on_connected")
            logger.debug("Connected to Soniox STT")
        except BaseException as exc:
            self._websocket = None
            if websocket is not None:
                with suppress(Exception):
                    await websocket.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not isinstance(exc, Exception):
                raise
            # Never forward transport exception text/objects: they can retain
            # the upgrade request, including its Authorization header.
            await self.push_error(error_msg=f"Unable to connect to Soniox ({type(exc).__name__})")

    async def _get_websocket(self):
        # Authentication errors can arrive immediately after opening, without
        # `tokens`. Supply that field for the pinned parser and omit raw error
        # text, which may echo credentials. Successful token messages pass intact.
        async for message in super()._get_websocket():
            try:
                content = json.loads(message)
            except ValueError, TypeError:
                raise ConnectionError("Invalid Soniox realtime response") from None
            if not isinstance(content, dict):
                raise ConnectionError("Invalid Soniox realtime response")
            if content.get("error_code") or content.get("error_message"):
                code = content.get("error_code")
                content = {
                    "tokens": content.get("tokens", []),
                    "error_code": code if type(code) is int and 100 <= code <= 599 else 500,
                    "error_message": "Soniox realtime request rejected",
                    "finished": content.get("finished", False),
                }
                message = json.dumps(content)
            yield message
            # Resumes only after the inherited parser has pushed this message.
            if any(token.get("text") == FINALIZED_TOKEN for token in content.get("tokens") or ()):
                self.manual_finalize_results.settle()
