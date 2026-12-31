"""File and direct-upload batch transcription runner mixin for ScriberPipeline."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

import aiohttp
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame
from pipecat.pipeline.worker import PipelineParams
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import SegmentedSTTService

from src.audio_file_input import FfmpegAudioFileInput
from src.audio_prepare import PreparedProviderAudio, ProviderAudioPreparationError
from src.config import Config
from src.core.error_diagnostics import exception_diagnostics
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    AudioInputFormat,
    ProviderAudioCapabilityError,
    ProviderAudioInputCapabilities,
    ProviderAudioRouteKind,
    coerce_audio_input_format,
    require_exact_audio_input_format,
    resolve_batch_provider_audio_capabilities,
)
from src.core.provider_errors import provider_transport_error
from src.pipeline_processors import (
    TranscriptionCallbackProcessor,
    _delete_soniox_resources,
    _FileCommitFlushFrame,
    _FileCommitSegmenter,
    _FileProviderErrorProcessor,
    _format_speaker_transcript_tokens,
    _provider_commit_results,
    _ProviderIngressDrainProcessor,
    _soniox_transcription_request,
)
from src.runtime.provider_progress import get_accepted_job
from src.soniox_region import soniox_rest_api_base_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.core.media_progress import PartProgressCallback
    from src.data.transcription_part_store import DurableTranscriptionCheckpoint

_DIRECT_CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
}
_FILE_COMMIT_PERIODIC_SERVICES = frozenset({"openai", "elevenlabs"})
_FILE_COMMIT_FINALIZED_SERVICES = frozenset({"deepgram"})


def _pl() -> Any:
    return sys.modules["src.pipeline"]


def _direct_provider_key(provider: str, credential: str) -> str:
    api_key = Config.get_api_key(provider)
    if not api_key:
        raise ValueError(f"{credential} key is missing")
    return api_key


class _ScriberPipelineFileRunnerMixin:
    """Runs Pipecat file pipelines and direct batch provider uploads."""

    if TYPE_CHECKING:
        service_name: str
        execution_route: dict[str, Any] | None
        transcription_checkpoint: DurableTranscriptionCheckpoint | None
        direct_file_expected_duration_seconds: float
        direct_file_speaker_diarization: bool
        enable_speaker_diarization: bool
        is_active: bool
        pipeline: Any
        task: Any
        runner: Any
        on_progress: Callable[[str], None] | None
        on_part_progress: PartProgressCallback | None
        on_status_change: Callable[[str], Any] | None
        on_transcription: Callable[[str, bool], None] | None
        _last_error_diagnostics: dict[str, Any]
        _start_done: asyncio.Event

        def _record_terminal_error(self, message: str) -> None: ...
        def last_error_diagnostics(self) -> dict[str, Any]: ...
        def _provider_session(self) -> contextlib.AbstractAsyncContextManager[aiohttp.ClientSession]: ...
        def _create_stt_service(self, session: aiohttp.ClientSession, *, for_file: bool = False) -> Any: ...
        def _log_stt_runtime_configuration(self, *, workload: str) -> None: ...
        def _requires_provider_ingress_audio_drain(self) -> bool: ...
        def mark_provider_request_may_be_committed(self) -> None: ...
        async def _await_provider_ingress_audio_drain(self, audio_input: Any) -> bool: ...
        def _direct_file_batch_timeout_seconds(self) -> float: ...
        def _direct_file_upload_timeout_seconds(self) -> float: ...
        def _direct_file_poll_timeout_seconds(self) -> float: ...
        def _execution_language(self) -> str: ...
        def _execution_selected_language(self) -> str | None: ...
        def _execution_custom_vocab(self) -> str: ...
        def _execution_model(self, fallback: str) -> str: ...
        def _execution_provider_region(self, fallback: str) -> str: ...
        def _bind_execution_provider_endpoint(self, endpoint_identity: str) -> str: ...

    async def _cleanup_aborted_file_pipeline(
        self,
        run_task: asyncio.Task | None,
        file_input: FfmpegAudioFileInput | None,
    ) -> None:
        try:
            await _pl().asyncio.wait_for(
                self._cancel_worker_past_end_frame(self.task, reason="file transcription aborted"),
                timeout=5.0,
            )
        except Exception as exc:
            logger.debug(f"File pipeline task cancellation warning: {exc}")
        if self.runner:
            try:
                await _pl().asyncio.wait_for(self.runner.cancel(), timeout=5.0)
            except Exception as exc:
                logger.debug(f"File pipeline runner cancellation warning: {exc}")
        if run_task is not None:
            # Let the runner finish its own shutdown first; cancel it only when
            # it does not, and never wait for it without a bound.
            _done, pending = await asyncio.wait({run_task}, timeout=_pl()._FILE_PIPELINE_ABORT_TIMEOUT_SECONDS)
            if pending:
                run_task.cancel()
                _done, pending = await asyncio.wait({run_task}, timeout=_pl()._FILE_PIPELINE_ABORT_TIMEOUT_SECONDS)
            if pending:
                logger.warning("File pipeline runner did not finish after cancellation")
            else:
                await asyncio.gather(run_task, return_exceptions=True)
        if file_input is not None:
            try:
                await _pl().asyncio.wait_for(file_input.stop(EndFrame()), timeout=7.0)
            except Exception as exc:
                logger.debug(f"File input abort cleanup warning: {exc}")

    async def _handle_file_pipeline_error(self, task, frame) -> None:
        error_msg = str(frame.error) if hasattr(frame, "error") else str(frame)
        error = getattr(frame, "exception", None)
        self._last_error_diagnostics.update(exception_diagnostics(error if isinstance(error, Exception) else error_msg))
        self._record_terminal_error(error_msg)
        logger.bind(meta=self.last_error_diagnostics()).error("File pipeline processing failed")
        # The provider has dropped or will drop part of the file. Stop feeding
        # it rather than returning a transcript with a silent gap.
        await self._cancel_worker_past_end_frame(task, reason="file provider failed")

    async def _cancel_worker_past_end_frame(self, task: Any, *, reason: str) -> None:
        """Cancel the worker even while it waits for an EndFrame.

        Pipecat queues a worker cancellation behind the EndFrame it waits for
        without a bound. A processor that fails on that EndFrame never forwards
        it, so only a CancelFrame sent into the pipeline itself reaches the sink
        and lets the worker finish.
        """
        if task is None or task.has_finished():
            return
        try:
            await task.cancel(reason=reason)
        except Exception as exc:
            logger.debug("Pipeline worker cancel warning: {}", type(exc).__name__)
        if self.pipeline is not None and not task.has_finished():
            try:
                await self.pipeline.queue_frame(CancelFrame(reason=reason))
            except Exception as exc:
                logger.debug("Pipeline cancel frame warning: {}", type(exc).__name__)

    async def _commit_file_tail_and_wait(
        self,
        file_input: Any,
        segmenter: _FileCommitSegmenter,
        stt_service: Any,
        run_task: asyncio.Task,
    ) -> None:
        """Commit the file's last segment and wait for every committed result.

        EndFrame disconnects these services at once, so results still on the
        way, including the one for the tail, would be dropped.
        """
        flush = _FileCommitFlushFrame()
        await file_input.push_frame(flush, FrameDirection.DOWNSTREAM)
        flushed = asyncio.ensure_future(flush.wait())
        try:
            await asyncio.wait(
                {flushed, run_task},
                timeout=_pl()._FILE_COMMIT_FLUSH_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            flushed.cancel()
            await asyncio.gather(flushed, return_exceptions=True)
        if run_task.done():
            return
        if not flush.acknowledged:
            raise RuntimeError("File transcription did not confirm that its last audio segment was committed.")
        if not getattr(stt_service, "reports_provider_commit_results", False):
            return

        results = _provider_commit_results(stt_service)
        settled = asyncio.ensure_future(
            results.wait_for(segmenter.commits, idle_timeout=_pl()._FILE_COMMIT_RESULT_IDLE_TIMEOUT_SECONDS)
        )
        try:
            await asyncio.wait({settled, run_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not settled.done():
                settled.cancel()
            await asyncio.gather(settled, return_exceptions=True)
        if not settled.cancelled() and settled.result() is False:
            raise RuntimeError(
                "The transcription provider did not return every committed file segment "
                f"({results.settled} of {segmenter.commits} results received)."
            )

    async def _wait_for_file_input_or_pipeline_end(
        self,
        file_input: FfmpegAudioFileInput,
        run_task: asyncio.Task,
    ) -> None:
        feed_done = asyncio.ensure_future(file_input.done.wait())
        try:
            await asyncio.wait({feed_done, run_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not feed_done.done():
                feed_done.cancel()
            await asyncio.gather(feed_done, return_exceptions=True)

    async def transcribe_file(self, file_path: str) -> None:
        self._provider_request_started = False
        self._provider_request_state = "not_started"
        self._provider_ingress_drain_processor = None
        if self.is_active:
            return
        self._terminal_error = None
        self._last_error_diagnostics = {}
        logger.info("Transcribing audio file (provider={})", self.service_name)
        self._start_done.clear()
        file_input: FfmpegAudioFileInput | None = None
        run_task: asyncio.Task | None = None
        pipeline_finished = False
        try:
            async with self._provider_session() as session:
                stt_service = self._create_stt_service(session, for_file=True)
                self._log_stt_runtime_configuration(workload="file")

                file_input = _pl().FfmpegAudioFileInput(
                    file_path,
                    sample_rate=Config.SAMPLE_RATE,
                    channels=Config.CHANNELS,
                )

                transcript_cb = (
                    TranscriptionCallbackProcessor(
                        self.on_transcription,
                        enable_speaker_diarization=self.enable_speaker_diarization,
                    )
                    if self.on_transcription
                    else None
                )
                periodic_commits = self.service_name in _FILE_COMMIT_PERIODIC_SERVICES or isinstance(
                    stt_service, SegmentedSTTService
                )
                commit_segmenter = (
                    _FileCommitSegmenter(periodic=periodic_commits)
                    if periodic_commits or self.service_name in _FILE_COMMIT_FINALIZED_SERVICES
                    else None
                )
                steps = [file_input]
                if commit_segmenter is not None:
                    steps.append(commit_segmenter)
                steps.append(stt_service)
                if self._requires_provider_ingress_audio_drain():
                    self._provider_ingress_drain_processor = _ProviderIngressDrainProcessor()
                    steps.append(self._provider_ingress_drain_processor)
                steps.append(_FileProviderErrorProcessor())
                if transcript_cb:
                    steps.append(transcript_cb)

                self.pipeline = _pl().Pipeline(steps)
                self.task = _pl().PipelineWorker(
                    self.pipeline,
                    params=PipelineParams(),
                    enable_rtvi=False,
                    enable_turn_tracking=False,
                    check_dangling_tasks=False,
                    # A file with a long silent or music passage produces no
                    # transcription frames; Pipecat would cancel it as idle and
                    # the truncated transcript would look complete.
                    idle_timeout_secs=None,
                )

                @self.task.event_handler("on_pipeline_error")
                async def handle_file_pipeline_error(task, frame):
                    await self._handle_file_pipeline_error(task, frame)

                self.runner = _pl().WorkerRunner(handle_sigint=False, handle_sigterm=False)
                await self.runner.add_workers(self.task)
                self.is_active = True

                if self.on_status_change:
                    self.on_status_change("Transcribing...")

                self.mark_provider_request_may_be_committed()
                run_task = asyncio.create_task(
                    self.runner.run(),
                    name="scriber_file_pipeline",
                )

                # Wait until the input transport has finished feeding (and its internal audio queue has drained),
                # then end the pipeline gracefully so providers can flush final transcripts.
                await self._wait_for_file_input_or_pipeline_end(file_input, run_task)
                if commit_segmenter is not None and not run_task.done():
                    await self._commit_file_tail_and_wait(file_input, commit_segmenter, stt_service, run_task)
                if run_task.done():
                    # A provider failure cancelled the pipeline mid-file. The
                    # aborted-pipeline cleanup below stops the decoder.
                    await run_task
                    raise RuntimeError(
                        self._terminal_error or "File transcription ended before the whole file was processed."
                    )
                await self._await_provider_ingress_audio_drain(file_input)
                await self.task.stop_when_done()

                # Not awaiting the task itself keeps a cancellation of this call
                # out of the runner, whose shutdown would then wait for a worker
                # stuck on its EndFrame; the cleanup below ends that worker.
                await asyncio.wait({run_task})
                await run_task
                pipeline_finished = True

                if file_input.error:
                    raise RuntimeError(file_input.error)
                if self._terminal_error:
                    raise RuntimeError(self._terminal_error)
                self._provider_request_state = "result_received"

        except (ValueError, ImportError) as e:
            logger.error("Configuration error (error_type={})", type(e).__name__)
            self.is_active = False
            if self.on_status_change:
                self.on_status_change(f"Error: {e}")
            raise
        except Exception as e:
            logger.error("File transcription failed (error_type={})", type(e).__name__)
            self.is_active = False
            if self.on_status_change:
                self.on_status_change("Error")
            raise
        finally:
            if not pipeline_finished:
                await self._cleanup_aborted_file_pipeline(run_task, file_input)
            self.is_active = False
            self._start_done.set()

    @contextlib.asynccontextmanager
    async def _direct_audio_upload(self, path: Path) -> AsyncIterator[tuple[Any, BinaryIO]]:
        async with self._provider_session() as session:
            with path.open("rb") as audio:
                yield session, audio

    def _publish_direct_file(self, text: str, *, provider: str | None = None) -> None:
        if text and self.on_transcription:
            if provider:
                logger.info("{} direct transcription completed ({} chars)", provider, len(text))
            self.on_transcription(text, True)
        if self.on_progress:
            self.on_progress("Completed")

    def _publish_soniox_file(self, payload: dict[str, Any]) -> None:
        self.last_structured_transcript_payload = payload
        text = _format_speaker_transcript_tokens(payload.get("tokens", []), fallback=payload.get("text") or None)
        self._publish_direct_file(text, provider="Soniox")

    @staticmethod
    def _direct_file_content_type(path: Path) -> str:
        known = _DIRECT_CONTENT_TYPES.get(path.suffix.lower())
        if known:
            return known
        import mimetypes

        return mimetypes.guess_type(str(path))[0] or "application/octet-stream"

    @staticmethod
    def _execution_audio_value(
        route: Mapping[str, Any],
        snake_case: str,
        camel_case: str,
    ) -> Any:
        if snake_case in route:
            return route[snake_case]
        return route.get(camel_case)

    def _frozen_provider_audio_capability(
        self,
    ) -> tuple[ProviderAudioInputCapabilities, AudioInputFormat | None] | None:
        """Validate capability metadata without touching source bytes or HTTP."""

        route = self.execution_route
        if route is None:
            return None
        raw_capability_id = self._execution_audio_value(
            route,
            "provider_audio_capability_id",
            "providerAudioCapabilityId",
        )
        raw_revision = self._execution_audio_value(
            route,
            "provider_audio_capability_revision",
            "providerAudioCapabilityRevision",
        )
        capability_id = str(raw_capability_id or "").strip()
        revision = str(raw_revision or "").strip()
        if not capability_id and not revision:
            transport = str(route.get("transport") or "").strip().lower()
            if transport == "direct_upload":
                raise ProviderAudioPreparationError(
                    "Frozen direct-upload route has no verified provider audio capability."
                )
            return None
        if not capability_id or not revision:
            raise ProviderAudioPreparationError("Frozen provider audio capability metadata is incomplete.")

        provider = str(self.service_name or "").strip().lower()
        frozen_provider = str(route.get("provider") or "").strip().lower()
        if frozen_provider and frozen_provider != provider:
            raise ProviderAudioPreparationError("Frozen provider audio route does not match the active provider.")
        model = str(route.get("model") or "").strip()
        if not provider or not model:
            raise ProviderAudioPreparationError("Frozen provider audio route requires provider and model identifiers.")
        try:
            capability = resolve_batch_provider_audio_capabilities(provider, model)
        except ProviderAudioCapabilityError as exc:
            raise ProviderAudioPreparationError("Frozen provider/model has no verified audio capability.") from exc
        if capability.capability_id != capability_id or capability.revision != revision:
            raise ProviderAudioPreparationError("Frozen provider audio capability does not match the active registry.")
        frozen_route = str(self._execution_audio_value(route, "provider_route", "providerRoute") or "").strip()
        if frozen_route and frozen_route != capability.route:
            raise ProviderAudioPreparationError("Frozen provider audio route does not match its capability.")

        raw_format = self._execution_audio_value(
            route,
            "audio_input_format",
            "audioInputFormat",
        )
        raw_verified = self._execution_audio_value(
            route,
            "audio_input_format_verified",
            "audioInputFormatVerified",
        )
        if raw_verified is not None and not isinstance(raw_verified, bool):
            raise ProviderAudioPreparationError("Frozen provider audio verification marker is invalid.")
        if raw_verified is False:
            raise ProviderAudioPreparationError("Frozen provider audio format is not verified for this route.")

        frozen_format: AudioInputFormat | None = None
        if raw_format not in (None, ""):
            if raw_verified is not True:
                raise ProviderAudioPreparationError("Frozen provider audio format lacks a verified marker.")
            try:
                frozen_format = coerce_audio_input_format(raw_format)
            except ProviderAudioCapabilityError as exc:
                raise ProviderAudioPreparationError(
                    "Frozen provider audio format is not an exact representation."
                ) from exc
        elif raw_verified is True:
            raise ProviderAudioPreparationError("Frozen provider audio verification marker has no exact format.")
        return capability, frozen_format

    @staticmethod
    def _validate_prepared_provider_audio(
        prepared: object,
        *,
        capability: ProviderAudioInputCapabilities,
        frozen_format: AudioInputFormat | None,
    ) -> PreparedProviderAudio:
        if not isinstance(prepared, PreparedProviderAudio):
            raise ProviderAudioPreparationError("Prepared provider audio has an invalid boundary object.")
        if not prepared.path.is_file() or prepared.byte_length <= 0:
            raise ProviderAudioPreparationError("Prepared provider audio file is missing or empty.")
        if prepared.path.stat().st_size != prepared.byte_length:
            raise ProviderAudioPreparationError("Prepared provider audio changed after format verification.")
        if prepared.capability_id != capability.capability_id or prepared.capability_revision != capability.revision:
            raise ProviderAudioPreparationError("Prepared audio does not match the frozen provider capability.")
        try:
            require_exact_audio_input_format(
                capability,
                prepared.selected_format,
                route_kind=ProviderAudioRouteKind.BATCH,
            )
        except ProviderAudioCapabilityError as exc:
            raise ProviderAudioPreparationError(
                "Prepared audio format is not verified for the frozen provider route."
            ) from exc
        if frozen_format is not None and prepared.selected_format != frozen_format:
            raise ProviderAudioPreparationError("Prepared audio does not match the frozen exact audio format.")
        return prepared

    async def transcribe_file_direct(
        self,
        file_path: str,
        *,
        prepared_audio: PreparedProviderAudio | None = None,
    ) -> None:
        """Prepare and upload one file through its frozen provider route."""

        self._provider_request_started = False
        self._provider_request_state = "not_started"
        if self.is_active:
            return

        path = Path(file_path)
        if not path.exists():
            raise ValueError(f"File not found: {file_path}")

        logger.info("Transcribing file directly (provider={})", self.service_name)
        self._log_stt_runtime_configuration(workload="file_direct")
        self.is_active = True

        try:
            frozen_audio = self._frozen_provider_audio_capability()
            async with contextlib.AsyncExitStack() as stack:
                if frozen_audio is None:
                    if prepared_audio is not None:
                        raise ProviderAudioPreparationError(
                            "Prepared provider audio requires frozen capability metadata."
                        )
                    content_type = self._direct_file_content_type(path)
                else:
                    capability, frozen_format = frozen_audio
                    if prepared_audio is None:
                        work_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="scriber-provider-audio-"))
                        prepared_audio = await stack.enter_async_context(
                            _pl().prepare_provider_audio_file(
                                path,
                                provider=str(self.service_name or "").strip().lower(),
                                model=self._execution_model(""),
                                work_dir=work_dir,
                            )
                        )
                    elif frozen_format is None:
                        # Borrow caller-owned files only when their exact format was frozen.
                        raise ProviderAudioPreparationError(
                            "Prepared provider audio requires a frozen verified exact format."
                        )
                    prepared_audio = self._validate_prepared_provider_audio(
                        prepared_audio, capability=capability, frozen_format=frozen_format
                    )
                    path = prepared_audio.path
                    content_type = prepared_audio.content_type

                # No provider session before the frozen identity and format checks.
                await self._transcribe_file_direct_prepared(
                    path,
                    content_type=content_type,
                    capability_prepared=prepared_audio is not None,
                    prepared_audio=prepared_audio,
                )
                self._provider_request_state = "result_received"
        except Exception as e:
            logger.error("Direct file transcription failed (error_type={})", type(e).__name__)
            if self.on_status_change:
                self.on_status_change("Error")
            raise
        finally:
            self.is_active = False

    async def _transcribe_file_direct_prepared(
        self,
        path: Path,
        *,
        content_type: str,
        capability_prepared: bool,
        prepared_audio: PreparedProviderAudio | None = None,
    ) -> None:
        """Run the existing provider request against already selected bytes."""

        batch_timeout_seconds = self._direct_file_batch_timeout_seconds()
        upload_timeout_seconds = self._direct_file_upload_timeout_seconds()
        poll_timeout_seconds = self._direct_file_poll_timeout_seconds()
        if self.direct_file_expected_duration_seconds:
            logger.info(
                "Direct-file timeout budget: "
                f"duration={self.direct_file_expected_duration_seconds:.1f}s, "
                f"upload={upload_timeout_seconds:.1f}s, "
                f"batch={batch_timeout_seconds:.1f}s, "
                f"poll={poll_timeout_seconds:.1f}s"
            )

        if self.service_name == "assemblyai":
            from src.assemblyai_async_stt import (
                assemblyai_transcript_payload_to_text,
                transcribe_with_assemblyai_pre_recorded,
            )

            api_key = _direct_provider_key("assemblyai", "AssemblyAI API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_assemblyai_pre_recorded(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    speaker_labels=self.direct_file_speaker_diarization,
                    model=self._execution_model(Config.ASSEMBLYAI_ASYNC_MODEL),
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                    upload_timeout_secs=upload_timeout_seconds,
                )

            self.last_structured_transcript_payload = payload
            text = assemblyai_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            return self._publish_direct_file(text, provider="AssemblyAI")

        if self.service_name in ("mistral", "mistral_async"):
            from src.mistral_stt import (
                format_mistral_segments_with_speakers,
                transcribe_with_mistral,
            )

            api_key = _direct_provider_key("mistral", "Mistral API")
            file_size = path.stat().st_size

            language = self._execution_selected_language()

            if self.on_progress:
                self.on_progress("Uploading audio...")

            async with self._provider_session() as session:
                if self.on_progress:
                    self.on_progress("Processing transcription...")
                logger.info("Mistral direct upload (bytes={})", file_size)

                with open(path, "rb") as f:
                    payload = await transcribe_with_mistral(
                        session=session,
                        api_key=api_key,
                        model=self._execution_model(Config.MISTRAL_ASYNC_MODEL or Config.DEFAULT_MISTRAL_ASYNC_MODEL),
                        file_content=f,
                        filename=path.name,
                        content_type=content_type,
                        language=language,
                        context_bias=self._execution_custom_vocab(),
                        diarize=self.direct_file_speaker_diarization,
                        timestamp_granularities=["segment"],
                        timeout_secs=batch_timeout_seconds,
                    )

            self.last_structured_transcript_payload = payload
            segments = payload.get("segments")
            text = ""
            if isinstance(segments, list) and segments:
                text = format_mistral_segments_with_speakers([s for s in segments if isinstance(s, dict)])
            if not text:
                text = str(payload.get("text") or "").strip()
            return self._publish_direct_file(text, provider="Mistral")

        if self.service_name in ("smallest", "smallest_async"):
            from src.smallest_stt import (
                smallest_transcript_payload_to_text,
                transcribe_with_smallest_pre_recorded,
            )

            api_key = _direct_provider_key("smallest", "Smallest AI API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_smallest_pre_recorded(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    language=self._execution_language(),
                    word_timestamps=True,
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            self.last_structured_transcript_payload = payload
            text = smallest_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            return self._publish_direct_file(text, provider="Smallest AI")

        if self.service_name == "deepgram_async":
            from src.cloud_async_stt import (
                deepgram_transcript_payload_to_text,
                transcribe_with_deepgram_pre_recorded,
            )

            api_key = _direct_provider_key("deepgram", "Deepgram API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_deepgram_pre_recorded(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    model=self._execution_model(Config.DEEPGRAM_MODEL),
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            self.last_structured_transcript_payload = payload
            text = deepgram_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            return self._publish_direct_file(text, provider="Deepgram")

        if self.service_name == "openai_async":
            from src.cloud_async_stt import (
                openai_transcript_payload_to_text,
                transcribe_with_openai_audio_transcription,
            )

            api_key = _direct_provider_key("openai", "OpenAI API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_openai_audio_transcription(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    model=self._execution_model(Config.OPENAI_STT_MODEL),
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            text = openai_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="OpenAI")

        if self.service_name == "openrouter_stt":
            from src.cloud_async_stt import (
                OPENROUTER_STT_URL,
                openai_transcript_payload_to_text,
                transcribe_openrouter_file,
            )

            api_key = _direct_provider_key("openrouter_stt", "OpenRouter API")
            self._bind_execution_provider_endpoint(OPENROUTER_STT_URL)

            async with self._provider_session() as session:
                payload = await transcribe_openrouter_file(
                    session=session,
                    api_key=api_key,
                    path=path,
                    content_type=content_type,
                    model=self._execution_model(Config.DEFAULT_OPENROUTER_STT_MODEL),
                    language=self._execution_language(),
                    on_progress=self.on_progress,
                    on_part_progress=self.on_part_progress,
                    timeout_secs=batch_timeout_seconds,
                    checkpoint=self.transcription_checkpoint,
                    request_word_timestamps=(
                        self.execution_route.get("timestamp_mode") in {"word", "word_or_segment"}
                        if self.execution_route is not None
                        else None
                    ),
                )

            text = openai_transcript_payload_to_text(payload, prefer_speaker_labels=False)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="OpenRouter MAI")

        if self.service_name == "gemini_stt":
            from src.cloud_async_stt import (
                gemini_transcript_payload_to_text,
                transcribe_with_gemini_audio,
            )

            api_key = _direct_provider_key("gemini_stt", "Gemini API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_gemini_audio(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    model=self._execution_model(Config.GEMINI_STT_MODEL),
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            text = gemini_transcript_payload_to_text(payload)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="Gemini")

        if self.service_name == "azure_mai":
            from src.azure_mai_stt import (
                azure_mai_content_type,
                azure_mai_transcript_payload_to_text,
                prepared_azure_mai_audio_file,
                transcribe_azure_mai_file_parts,
                validate_azure_mai_region,
            )

            api_key = _direct_provider_key("azure_mai", "Azure MAI Speech")

            bound_model = self._execution_model(Config.AZURE_MAI_MODEL)
            region = validate_azure_mai_region(
                self._execution_provider_region(Config.AZURE_MAI_REGION), model=bound_model
            )
            self._bind_execution_provider_endpoint(f"azure-mai-region:{region}")
            if self.on_progress:
                self.on_progress("Preparing audio...")

            async with self._provider_session() as session:
                upload_context = (
                    contextlib.nullcontext(path) if capability_prepared else prepared_azure_mai_audio_file(path)
                )
                async with upload_context as upload_path:
                    payload = await transcribe_azure_mai_file_parts(
                        audio_path=upload_path,
                        session=session,
                        speech_key=api_key,
                        region=region,
                        content_type=content_type if capability_prepared else azure_mai_content_type(upload_path),
                        language=self._execution_language(),
                        model=bound_model,
                        custom_vocab=self._execution_custom_vocab(),
                        diarize=self.direct_file_speaker_diarization,
                        on_progress=self.on_progress,
                        on_part_progress=self.on_part_progress,
                        timeout_secs=batch_timeout_seconds,
                        checkpoint=self.transcription_checkpoint,
                        prepared_audio=prepared_audio,
                    )

            text = azure_mai_transcript_payload_to_text(payload)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="Azure MAI")

        if self.service_name in ("gladia", "gladia_async"):
            from src.gladia_stt import (
                gladia_transcript_payload_to_text,
                transcribe_with_gladia_pre_recorded,
            )

            api_key = _direct_provider_key("gladia", "Gladia API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_gladia_pre_recorded(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            text = gladia_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="Gladia")

        if self.service_name in {"meta_stt", "meta_stt_async"}:
            from src.meta_stt import META_STT_BATCH_URL, transcribe_with_meta

            endpoint = self._bind_execution_provider_endpoint(META_STT_BATCH_URL)
            if self.on_progress:
                self.on_progress("Transcribing...")
            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_meta(
                    session=session,
                    api_key=Config.get_api_key("meta_stt"),
                    audio_source=audio,
                    model=self._execution_model(Config.META_STT_MODEL),
                    language=self._execution_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    mode="DIARIZATION" if self.direct_file_speaker_diarization else "ENDPOINTING",
                    timeout_secs=batch_timeout_seconds,
                    endpoint=endpoint,
                )
            self.last_structured_transcript_payload = payload
            text = payload["transcript"].strip()
            return self._publish_direct_file(text)

        if self.service_name in {"modulate", "modulate_async"}:
            from src.modulate_stt import (
                modulate_transcript_payload_to_text,
                transcribe_with_modulate_multilingual,
            )

            api_key = _direct_provider_key("modulate", "Modulate API")

            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_modulate_multilingual(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    language=self._execution_language(),
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                )

            # The adapter has already removed Modulate's utterance array and
            # every enrichment field.  Only final text and duration cross
            # this boundary.
            self.last_structured_transcript_payload = payload
            text = modulate_transcript_payload_to_text(payload)
            return self._publish_direct_file(text, provider="Modulate")

        if self.service_name == "speechmatics_async":
            from src.cloud_async_stt import (
                speechmatics_transcript_payload_to_text,
                transcribe_with_speechmatics_batch,
            )

            api_key = _direct_provider_key("speechmatics", "Speechmatics API")

            speechmatics_base_url = self._bind_execution_provider_endpoint(
                os.getenv(
                    "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
                    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
                )
            )
            async with self._direct_audio_upload(path) as (session, audio):
                payload = await transcribe_with_speechmatics_batch(
                    session=session,
                    api_key=api_key,
                    audio_source=audio,
                    filename=path.name,
                    content_type=content_type,
                    language=self._execution_language(),
                    language_is_frozen=True,
                    custom_vocab=self._execution_custom_vocab(),
                    diarize=self.direct_file_speaker_diarization,
                    on_progress=self.on_progress,
                    timeout_secs=batch_timeout_seconds,
                    base_url=speechmatics_base_url,
                )

            text = speechmatics_transcript_payload_to_text(payload, prefer_speaker_labels=True)
            self.last_structured_transcript_payload = payload
            return self._publish_direct_file(text, provider="Speechmatics")

        await self._transcribe_soniox_file(path, content_type, upload_timeout_seconds, poll_timeout_seconds)

    async def _transcribe_soniox_file(
        self, path: Path, content_type: str, upload_timeout_seconds: float, poll_timeout_seconds: float
    ) -> None:
        """Reuse durable remote IDs without repeating a paid submission."""
        api_key = _direct_provider_key("soniox", "Soniox API")

        if self.direct_file_expected_duration_seconds > 18_000:
            raise ValueError("Soniox file transcription accepts audio up to 300 minutes.")

        headers = {"Authorization": f"Bearer {api_key}"}
        soniox_region = self._execution_provider_region(Config.SONIOX_REGION)
        base_url = self._bind_execution_provider_endpoint(soniox_rest_api_base_url(soniox_region))
        model = self._execution_model(Config.SONIOX_ASYNC_MODEL or Config.DEFAULT_SONIOX_ASYNC_MODEL)
        file_id = None
        transcription_id = None
        checkpoint = self.transcription_checkpoint
        result_durable = False
        if checkpoint is not None:
            await checkpoint.bind(
                manifest={
                    "schemaVersion": 1,
                    "kind": "soniox_remote_job",
                    "sourceByteLength": path.stat().st_size,
                    "parts": [
                        {"index": 0, "operation": "upload"},
                        {"index": 1, "operation": "transcription"},
                    ],
                },
                request_shape={
                    "model": model,
                    "language": self._execution_language(),
                    "customVocabulary": self._execution_custom_vocab(),
                    "speakerDiarization": self.direct_file_speaker_diarization,
                    "contentType": content_type,
                    "region": soniox_region,
                },
            )
            file_id = await checkpoint.remote_id(0)
            transcription_id = await checkpoint.remote_id(1)

        if self.on_progress:
            self.on_progress("Uploading audio...")

        async with self._provider_session() as session:
            try:
                cached_payload = await checkpoint.lookup(1, allow_remote=True) if checkpoint is not None else None
                if cached_payload is not None:
                    result_durable = True
                    return self._publish_soniox_file(cached_payload)
                if file_id is None:
                    logger.info("Soniox direct upload (bytes={})", path.stat().st_size)
                    data = aiohttp.FormData()
                    with open(path, "rb") as f:
                        data.add_field("file", f, filename=path.name, content_type=content_type)
                        if checkpoint is not None:
                            await checkpoint.mark_started(0)
                        async with session.post(
                            f"{base_url}/files",
                            data=data,
                            headers=headers,
                            timeout=aiohttp.ClientTimeout(total=upload_timeout_seconds),
                        ) as resp:
                            if checkpoint is not None and resp.status >= 400:
                                await checkpoint.mark_rejected(0, resp.status)
                            await _pl()._raise_soniox_status(resp, "upload")
                            file_id = (await _pl().read_response_json_limited(resp, 64 * 1024 * 1024))["id"]
                            if checkpoint is not None:
                                await checkpoint.save_remote_id(0, file_id)

                if transcription_id is None:
                    payload = _soniox_transcription_request(
                        file_id, model, self._execution_custom_vocab(), diarize=self.direct_file_speaker_diarization
                    )
                    if checkpoint is not None:
                        await checkpoint.mark_started(1)
                    async with session.post(
                        f"{base_url}/transcriptions",
                        json=payload,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=60),
                    ) as resp2:
                        if checkpoint is not None and resp2.status >= 400:
                            await checkpoint.mark_rejected(1, resp2.status)
                        await _pl()._raise_soniox_status(resp2, "transcription_create")
                        transcription_id = (await _pl().read_response_json_limited(resp2, 64 * 1024 * 1024))["id"]
                        if checkpoint is not None:
                            await checkpoint.save_remote_id(1, transcription_id)

                # Poll for completion
                if self.on_progress:
                    self.on_progress("Processing transcription...")

                done_statuses = {"completed", "done", "succeeded", "success"}
                error_statuses = {"error", "failed", "canceled", "cancelled"}
                poll_start = asyncio.get_running_loop().time()
                poll_timeout = poll_timeout_seconds
                poll_count = 0

                async def read_status(r: Any) -> str:
                    await _pl()._raise_soniox_status(r, "transcription_poll")
                    status_payload = await _pl().read_response_json_limited(r, 64 * 1024 * 1024)
                    status = (status_payload.get("status") or "").lower()
                    if status in error_statuses:
                        raise provider_transport_error(
                            "soniox",
                            "transcription",
                            code="provider_error",
                            response_body=str(status_payload.get("error_message", ""))[: 64 * 1024],
                        )
                    return status

                while True:
                    elapsed = asyncio.get_running_loop().time() - poll_start
                    if elapsed > poll_timeout:
                        raise TimeoutError("Soniox transcription timed out")

                    status = await get_accepted_job(
                        session,
                        f"{base_url}/transcriptions/{transcription_id}",
                        read=read_status,
                        deadline=poll_start + poll_timeout,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=15),
                    )
                    if status in done_statuses:
                        break

                    poll_count += 1
                    # Log every 10 seconds for debugging
                    if poll_count % 10 == 0:
                        logger.debug(f"Soniox direct polling: {int(elapsed)}s elapsed")

                    await asyncio.sleep(1)

                # Get transcript
                if self.on_progress:
                    self.on_progress("Retrieving transcript...")

                async def read_transcript(r3: Any) -> dict[str, Any]:
                    nonlocal result_durable
                    await _pl()._raise_soniox_status(r3, "transcript_fetch")
                    transcript_payload = await _pl().read_response_json_limited(r3, 64 * 1024 * 1024)
                    if not isinstance(transcript_payload, dict) or not (
                        isinstance(transcript_payload.get("text"), str)
                        or isinstance(transcript_payload.get("tokens"), list)
                    ):
                        raise RuntimeError("Soniox response did not include a valid transcript")
                    if "tokens" in transcript_payload and (
                        not isinstance(transcript_payload["tokens"], list)
                        or not all(
                            isinstance(token, dict) and isinstance(token.get("text"), str)
                            for token in transcript_payload["tokens"]
                        )
                    ):
                        raise RuntimeError("Soniox response included invalid transcript tokens")
                    if checkpoint is not None:
                        await checkpoint.save_success(1, transcript_payload)
                        result_durable = True
                    # A cancelled response exit must not lose an already received paid result.
                    self.last_structured_transcript_payload = transcript_payload
                    return transcript_payload

                transcript_payload = await get_accepted_job(
                    session,
                    f"{base_url}/transcriptions/{transcription_id}/transcript",
                    read=read_transcript,
                    deadline=poll_start + poll_timeout,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=60),
                )
                self._publish_soniox_file(transcript_payload)
            finally:
                if checkpoint is None or result_durable:
                    await _delete_soniox_resources(session, base_url, headers, file_id, transcription_id)
