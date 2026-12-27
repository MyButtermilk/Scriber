"""YouTube transcription intake, caption/audio finalization, and speaker diarization fallback."""

from __future__ import annotations

import asyncio
import contextlib
import math
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.api.upload_policy import file_upload_limits
from src.audio_prepare import PreparedProviderAudio, audio_preparation_implementation
from src.core.provider_audio_formats import (
    AudioInputFormat,
    ProviderAudioRouteKind,
    resolve_batch_provider_audio_capabilities,
    select_audio_input_format,
)
from src.data.import_identity import DuplicateCheckUnavailable, DuplicateImport, ImportSource, youtube_key
from src.data.job_store import JobType
from src.provider_transcript import azure_mai_used_text_fallback, has_speaker_evidence, normalize_provider_segments
from src.runtime.cancellation import await_with_delayed_cancellation
from src.speaker_diarization import DiarizationIneligibleError, format_speaker_transcript
from src.transcript_artifacts import (
    FrozenTranscriptionRoute,
    freeze_caption_route,
    stage_units_from_captions,
)
from src.web_api_models import TranscriptPersistenceError, TranscriptRecord
from src.youtube_api import UNSUPPORTED_YOUTUBE_URL_MESSAGE, is_youtube_transcription_url
from src.youtube_download import DownloadProgress


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiYoutubeMixin:
    """YouTube transcription intake, caption/audio finalization, and speaker diarization fallback."""

    async def start_youtube_transcription(self, payload: dict[str, Any]) -> TranscriptRecord:
        url = (payload.get("url") if isinstance(payload.get("url"), str) else "") or ""
        url = url.strip()
        if not url:
            raise ValueError("Missing video URL")
        if len(url) > 2048:
            raise ValueError("Video URL is too long")
        if not is_youtube_transcription_url(url):
            raise ValueError(UNSUPPORTED_YOUTUBE_URL_MESSAGE)

        source = None
        if payload.get("duplicates") == "check" or "videoId" in payload:
            video_id = youtube_key(url)
            if video_id is None or ("videoId" in payload and payload["videoId"] != video_id.decode("ascii")):
                raise ValueError(UNSUPPORTED_YOUTUBE_URL_MESSAGE)
            if payload.get("duplicates") == "check":
                source = ImportSource("youtube", video_id, check_duplicates=True)
                await self.check_import_duplicate(source)

        title = (payload.get("title") if isinstance(payload.get("title"), str) else "").strip()[:500] or "YouTube"
        channel = (payload.get("channelTitle") if isinstance(payload.get("channelTitle"), str) else "").strip()[:300]
        thumbnail = (payload.get("thumbnailUrl") if isinstance(payload.get("thumbnailUrl"), str) else "").strip()[:2048]
        duration = (payload.get("duration") if isinstance(payload.get("duration"), str) else "").strip()[:32] or "00:00"
        prefer_captions = (
            payload["preferCaptions"]
            if isinstance(payload.get("preferCaptions"), bool)
            else bool(_wa().Config.YOUTUBE_PREFER_CAPTIONS)
        )
        candidates = self._provider_candidates()
        frozen_provider = candidates[0] if candidates else str(_wa().Config.DEFAULT_STT_SERVICE or "soniox")
        if not prefer_captions:
            _wa()._validate_provider_ready(frozen_provider)

        started_at = _wa().datetime.now()
        rec = TranscriptRecord(
            id=uuid4().hex,
            title=title,
            date=_wa()._format_date_label(started_at),
            duration=duration,
            status="processing",
            type="youtube",
            language=_wa().Config.LANGUAGE or "auto",
            step="Queued",
            source_url=url,
            channel=channel,
            thumbnail_url=thumbnail,
            processing_started_at=started_at.isoformat(),
            _youtube_prefer_captions=prefer_captions,
        )
        frozen_route = self._freeze_background_provider_route(
            workload="youtube",
            provider=frozen_provider,
            language=rec.language,
        )
        frozen_route_payload = self._job_execution_route(frozen_route)
        job_scheduled = False

        def request_reconciliation(stage: str) -> None:
            try:
                self._schedule_retry_scan(0.0)
            except Exception:
                _wa().logger.exception(
                    "Failed to request reconciliation for YouTube job {} after {}",
                    rec.id,
                    stage,
                )

        async def adopt_durable_job() -> None:
            """Publish and schedule one job whose exact queue row is durable."""

            nonlocal job_scheduled
            self._add_to_history(rec)
            try:
                self._emit_workflow_event(
                    message="YouTube job queued",
                    event="api.job.created",
                    workflow="youtube",
                    stage="job_created",
                    record=rec,
                    milestone=True,
                    outcome="queued",
                )
            except Exception:
                _wa().logger.exception("Failed to emit queued event for YouTube job {}", rec.id)

            if not job_scheduled:
                try:
                    self._schedule_youtube_job(rec)
                    job_scheduled = True
                except Exception:
                    if rec.id in self._running_tasks:
                        job_scheduled = True
                    else:
                        _wa().logger.exception("Failed to schedule durable YouTube job {}", rec.id)
                        request_reconciliation("task scheduling")

            try:
                await self._broadcast_history_updated(record=rec, reason="job_created")
            except Exception:
                _wa().logger.exception("Failed to broadcast durable YouTube job {}", rec.id)

        async with self._resume_jobs_lock, self._background_admission_guard(rec.id) as reserved:
            if not reserved:
                raise TranscriptPersistenceError("Could not reserve YouTube admission")
            parent = (
                self._ensure_artifact_transcript_row(rec, import_source=source)
                if source is not None
                else self._ensure_artifact_transcript_row(rec)
            )
            try:
                # The parent write can fail after commit, before enqueue begins.
                _, parent_cancel = await await_with_delayed_cancellation(parent)
                if parent_cancel is not None:
                    raise parent_cancel
                await self._enqueue_background_job_async(
                    rec,
                    job_type=JobType.YOUTUBE,
                    payload={
                        "url": rec.source_url,
                        "title": rec.title,
                        "channel": rec.channel,
                        "thumbnailUrl": rec.thumbnail_url,
                        "duration": rec.duration,
                        "language": rec.language,
                        "preferCaptions": prefer_captions,
                        **(
                            {"plannedFallbackRoute": frozen_route_payload}
                            if prefer_captions
                            else {"executionRoute": frozen_route_payload}
                        ),
                    },
                )
            except DuplicateImport, DuplicateCheckUnavailable:
                # The duplicate guard rejected this insert before any write.
                raise
            except BaseException:
                job_id = self._job_ids_by_transcript.get(rec.id)
                commit_confirmed = bool(job_id and self._uncertain_job_commits.get(rec.id) != job_id)
                if commit_confirmed:
                    await await_with_delayed_cancellation(adopt_durable_job())
                elif job_id:
                    self._add_to_history(rec)
                    request_reconciliation("uncertain enqueue commit")
                else:
                    await self._rollback_unqueued_parent(rec)
                raise

            if self._uncertain_job_commits.get(rec.id) == self._job_ids_by_transcript.get(rec.id):
                self._add_to_history(rec)
                request_reconciliation("uncertain enqueue commit")
                try:
                    await self._broadcast_history_updated(record=rec, reason="job_admission_pending")
                except Exception:
                    _wa().logger.exception(
                        "Failed to broadcast pending YouTube job admission {}",
                        rec.id,
                    )
                return rec

            _, pending_cancel = await await_with_delayed_cancellation(adopt_durable_job())
            if pending_cancel is not None:
                raise pending_cancel
        return rec

    async def _finalize_youtube_content(
        self,
        rec: TranscriptRecord,
        *,
        content: str,
        provider: str,
        started_at: float,
        source: str,
    ) -> None:
        await self._complete_media_content(
            rec, workflow="youtube", content=content, provider=provider, started_at=started_at, source=source
        )

    async def _apply_speaker_diarization_fallback(
        self,
        rec: TranscriptRecord,
        *,
        provider: str,
        pipeline: Any,
        audio_path: Path,
        source: str = "system",
    ) -> list[dict[str, Any]]:
        """Apply optional Sherpa-ONNX only when STT lacks native diarization."""
        if not _wa().Config.SPEAKER_DIARIZATION_FALLBACK_ENABLED:
            return []
        payload = getattr(pipeline, "last_structured_transcript_payload", None)
        if provider == "azure_mai" and azure_mai_used_text_fallback(payload):
            return []
        provider_segments = normalize_provider_segments(provider, payload, source)
        if has_speaker_evidence(provider_segments):
            return []
        content = rec.content_text().strip()
        if not content:
            return []
        if not await _wa().diarization_component_installed(self._speaker_diarizer):
            _wa().logger.info(
                "Local speaker separation is enabled but the optional component is not installed; "
                "keeping the provider transcript unchanged"
            )
            return []
        rec.step = "Separating speakers locally..."
        rec.updated_at = _wa().datetime.now().isoformat()
        self._publish_media_progress(rec, "speakers")
        await self._broadcast_history_updated(record=rec, reason="progress")
        try:
            segments, _turns = await self._speaker_diarizer.transcribe_with_fallback_speakers(
                audio_path=audio_path,
                provider=provider,
                payload=payload,
                text=content,
                source=source,
            )
        except DiarizationIneligibleError:
            _wa().logger.info(
                "Local speaker separation skipped because the recording exceeds the current "
                "60-minute eligibility limit; keeping the provider transcript unchanged"
            )
            return []
        except Exception as exc:
            # Speaker separation is an optional post-processing step. The
            # provider transcript has already completed and been persisted, so
            # a local model/media failure must degrade gracefully instead of
            # turning a successful File or YouTube transcription into a failed
            # job.
            _wa().logger.warning(
                "Optional local speaker separation failed, keeping the provider transcript unchanged ({})",
                type(exc).__name__,
            )
            return []
        rendered = format_speaker_transcript(segments)
        if rendered:
            rec.replace_content(rendered)
        return segments

    def _record_youtube_download_progress(self, rec: TranscriptRecord, progress: DownloadProgress) -> None:
        """Keep the legacy step label and the structured measurement in sync on the loop."""
        if progress.status == "finished":
            step = "Download complete"
            self._publish_media_progress(rec, "preparing")
        elif progress.status == "retrying":
            delay = f"{progress.retry_delay_seconds:g}"
            step = f"Retrying audio download in {delay}s ({progress.retry_attempt}/{progress.retry_max_attempts})"
            if rec.step == step:
                return
            self._publish_media_progress(rec, "retrying", eta_seconds=math.ceil(progress.retry_delay_seconds) or None)
        elif progress.downloaded_bytes <= 0:
            step = "Preparing audio download..."
            self._publish_media_progress(rec, "download")
        else:
            completed = progress.downloaded_bytes
            total = (
                progress.total_bytes if not progress.total_is_estimate and progress.total_bytes >= completed else None
            )
            eta = progress.eta_seconds if progress.eta_seconds > 0 and completed != total else None
            if not eta and total and completed < total and 0 < progress.speed_bytes < math.inf:
                eta = math.ceil((total - completed) / progress.speed_bytes)
            self._publish_media_progress(
                rec, "download", unit="bytes", completed=completed, total=total, eta_seconds=eta
            )
            step = f"Downloading... {100 * completed // total}%" if total else "Downloading audio..."
            if progress.speed:
                step += f" • {progress.speed}"
            if progress.eta and eta:
                step += f" • ETA {progress.eta}"
        rec.step = step
        rec.updated_at = _wa().datetime.now().isoformat()
        if progress.status == "retrying":
            self._spawn_detached(
                self._broadcast_history_updated(record=rec, reason="progress"),
                name="youtube_download_progress_broadcast",
            )

    async def _youtube_audio_source(self, rec: TranscriptRecord, provider: str, out_dir: Path) -> Path:
        """Reuse the frozen checkpoint source directly or report the actual download."""
        job_id = self._job_ids_by_transcript.get(rec.id)
        retained = await asyncio.to_thread(self._job_store.checkpoint_source_path, job_id) if job_id else None
        if retained is not None:
            if not retained.is_file():
                raise ValueError("The original transcription source is no longer available")
            return retained

        rec.step = "Preparing audio download..."
        rec.updated_at = _wa().datetime.now().isoformat()
        self._publish_media_progress(rec, "download")
        await self._broadcast_history_updated(record=rec, reason="progress")
        self._emit_workflow_event(
            message="YouTube download started",
            event="youtube.download.started",
            workflow="youtube",
            stage="downloading",
            component="youtube_download",
            record=rec,
            provider=provider,
            milestone=True,
            outcome="started",
        )
        started = _wa().time.monotonic()
        owner = rec._media_progress
        downloading = True
        last_sample: float | None = None
        retrying = False

        def apply_progress(progress: DownloadProgress) -> None:
            if downloading and rec.media_progress_active and rec._media_progress is owner:
                self._record_youtube_download_progress(rec, progress)

        def on_download_progress(progress: DownloadProgress) -> None:
            # Throttle yt-dlp callbacks before they enter the controller loop.
            nonlocal last_sample, retrying
            if not downloading:
                return
            if progress.status == "downloading":
                now = _wa().time.monotonic()
                if last_sample is not None and now - last_sample < 0.25:
                    return
                if progress.downloaded_bytes <= 0 and not retrying:
                    return  # The initial download phase has already been published.
                retrying = False
                if progress.downloaded_bytes > 0:
                    last_sample = now
            elif progress.status == "retrying":
                last_sample = None
                retrying = True
            self._loop.call_soon_threadsafe(apply_progress, progress)

        try:
            audio_path = await self._await_with_timeout(
                _wa().download_youtube_audio(rec.source_url, output_dir=out_dir, on_progress=on_download_progress),
                timeout_seconds=self._timeout_seconds("SCRIBER_TIMEOUT_YOUTUBE_DOWNLOAD_SEC", 300.0),
                timeout_label="YouTube download",
            )
        finally:
            downloading = False
        self._emit_workflow_event(
            message="YouTube download completed",
            event="youtube.download.completed",
            workflow="youtube",
            stage="download_done",
            component="youtube_download",
            record=rec,
            provider=provider,
            milestone=True,
            duration_ms=(_wa().time.monotonic() - started) * 1000,
            outcome="success",
        )
        return Path(audio_path)

    async def _run_youtube_transcription(
        self,
        rec: TranscriptRecord,
        *,
        provider: str | None,
        frozen_route: FrozenTranscriptionRoute | None = None,
    ) -> None:
        workflow_started = _wa().time.monotonic()
        await self._ensure_artifact_transcript_row(rec)
        if frozen_route is None:
            frozen_route = self._scheduled_frozen_routes.get(rec.id)
        if frozen_route is not None:
            recovered_content = await self._recover_bound_provider_result(
                rec,
                frozen_route,
            )
            if recovered_content is not None:
                rec._youtube_stt_provider_used = frozen_route.provider
                await self._finalize_youtube_content(
                    rec,
                    content=recovered_content,
                    provider=frozen_route.provider,
                    started_at=workflow_started,
                    source="audio",
                )
                return
        # A queued job may predate URL validation. Preserve a recoverable
        # result above, but never start new work for an ambiguous source.
        if not is_youtube_transcription_url(rec.source_url):
            rec.fail_media(UNSUPPORTED_YOUTUBE_URL_MESSAGE)
            await self._finish_media_job(rec, workflow="youtube", provider=provider or "", started_at=workflow_started)
            return
        out_dir = self._downloads_dir / "youtube" / _wa()._safe_work_directory_component(rec.id)
        prefer_captions = (
            rec._youtube_prefer_captions
            if isinstance(rec._youtube_prefer_captions, bool)
            else bool(_wa().Config.YOUTUBE_PREFER_CAPTIONS)
        )
        # A part checkpoint binds this job to its downloaded audio. Captions
        # published in the meantime must not replace that frozen route.
        job_id = self._job_ids_by_transcript.get(rec.id)
        if prefer_captions and job_id:
            prefer_captions = not await asyncio.to_thread(self._job_store.has_transcription_checkpoint, job_id)
        if prefer_captions:
            rec.step = "Checking YouTube captions..."
            rec.updated_at = _wa().datetime.now().isoformat()
            self._publish_media_progress(rec, "captions")
            await self._broadcast_history_updated(record=rec, reason="progress")
            captions_started = _wa().time.monotonic()
            try:
                caption_timeout = self._timeout_seconds("SCRIBER_TIMEOUT_YOUTUBE_CAPTIONS_SEC", 90.0)
                captions = await self._await_with_timeout(
                    _wa().download_youtube_transcript(
                        rec.source_url,
                        preferred_language=rec.language,
                    ),
                    timeout_seconds=caption_timeout,
                    timeout_label="YouTube captions",
                )
            except asyncio.CancelledError:
                raise
            except Exception as caption_error:
                captions = None
                _wa().logger.warning(
                    "YouTube captions unavailable for {} ({}); falling back to audio transcription",
                    rec.id,
                    type(caption_error).__name__,
                )
            if captions is not None and captions.cues:
                self._publish_media_progress(rec, "finalizing")
                rec.language = captions.language or rec.language
                if captions.duration_seconds is not None:
                    rec.duration = _wa()._format_duration(captions.duration_seconds)
                route = freeze_caption_route(
                    workload="youtube",
                    language=rec.language,
                    automatic=captions.is_automatic,
                )
                if rec.id in self._job_ids_by_transcript:
                    await self._select_job_execution_route(rec, route)
                attempt, owner, recovery = await self._begin_transcript_artifact_async(rec, route)
                if recovery is None:
                    units, evidence = stage_units_from_captions(captions.cues)
                    transcript_text = captions.text
                else:
                    units = recovery.stage_result.units
                    evidence = recovery.stage_result.evidence
                    transcript_text = recovery.stage_result.transcript_text
                content = await self._commit_transcript_artifact_async(
                    rec,
                    attempt=attempt,
                    owner=owner,
                    transcript_text=transcript_text,
                    units=units,
                    evidence=evidence,
                )
                if rec.id in self._job_ids_by_transcript:
                    await self._record_job_executed_route(rec, route)
                caption_provider = "youtube_captions_auto" if captions.is_automatic else "youtube_captions"
                await self._finalize_youtube_content(
                    rec,
                    content=content,
                    provider=caption_provider,
                    started_at=captions_started,
                    source="captions",
                )
                await self._finish_media_job(
                    rec, workflow="youtube", provider=caption_provider, started_at=workflow_started
                )
                return
            if captions is not None:
                _wa().logger.warning(
                    "YouTube caption track for {} had no valid timed cues; falling back to audio",
                    rec.id,
                )

        # Caption lookup can outlive a settings change. Check the original
        # audio fallback only once captions and durable recovery are ruled out.
        if frozen_route is not None:
            provider = frozen_route.provider
        elif provider is None:
            provider = self._select_available_provider()
        if frozen_route is not None and provider == "onnx_local":
            _wa()._validate_local_provider_ready(provider, model=frozen_route.model)
        else:
            _wa()._validate_provider_ready(provider)
        rec._youtube_stt_provider_used = provider
        route = frozen_route or self._freeze_background_provider_route(
            workload="youtube",
            provider=provider,
            language=rec.language,
        )
        frozen_audio_selection = None
        if frozen_route is not None and _wa().supports_direct_file_upload(provider):
            if not route.provider_audio_capability_id:
                raise ValueError("The frozen provider/model route has no verified batch audio capability.")
            capability = resolve_batch_provider_audio_capabilities(
                route.provider,
                route.model,
            )
            frozen_audio_selection = select_audio_input_format(
                capability,
                route_kind=ProviderAudioRouteKind.BATCH,
                # The downloader owns this exact postcondition; it validates
                # container and codec rather than inferring Opus from .webm.
                original_format=AudioInputFormat.WEBM_OPUS,
            )
            if (
                route.audio_input_format_verified is True
                and route.audio_input_format != frozen_audio_selection.audio_format
            ):
                raise TranscriptPersistenceError("Persisted YouTube audio format no longer matches the frozen route")
            previous_route = route
            route = self._freeze_background_provider_route(
                workload="youtube",
                provider=route.provider,
                language=route.language,
                language_is_frozen=True,
                model=route.model,
                provider_route=route.provider_route,
                audio_input_format=frozen_audio_selection.audio_format.value,
                audio_selection_mode=frozen_audio_selection.mode.value,
                audio_preparation_implementation=(audio_preparation_implementation(frozen_audio_selection)),
                provider_region=route.provider_region,
                provider_endpoint_sha256=route.provider_endpoint_sha256,
            )
            route = self._restore_response_contract(route, self._job_execution_route(previous_route))

        if rec.id in self._job_ids_by_transcript:
            await self._select_job_execution_route(rec, route)

        attempt, owner, recovery = await self._begin_transcript_artifact_async(rec, route)
        if recovery is not None:
            self._publish_media_progress(rec, "finalizing")
            content = await self._commit_transcript_artifact_async(
                rec,
                attempt=attempt,
                owner=owner,
                transcript_text=recovery.stage_result.transcript_text,
                units=recovery.stage_result.units,
                evidence=recovery.stage_result.evidence,
            )
            if rec.id in self._job_ids_by_transcript:
                await self._record_job_executed_route(rec, route)
            await self._finalize_youtube_content(
                rec,
                content=content,
                provider=recovery.route_snapshot.provider,
                started_at=workflow_started,
                source="audio",
            )
            return
        lease_guard_stop, lease_guard_task = self._start_transcript_artifact_lease_guard(
            attempt=attempt,
            owner=owner,
        )
        pipeline: Any | None = None
        prepared_audio: PreparedProviderAudio | None = None
        prepare_stack = contextlib.AsyncExitStack()
        await prepare_stack.__aenter__()

        async def stop_current_attempt(*, canceled: bool | None) -> None:
            if lease_guard_stop is not None and lease_guard_task is not None:
                await self._stop_transcript_artifact_lease_guard(
                    lease_guard_stop,
                    lease_guard_task,
                )
            if canceled is not None and attempt is not None:
                await self._terminate_artifact_attempt_before_result_async(
                    attempt,
                    owner=owner,
                    canceled=canceled,
                )

        workflow_phase = "downloading"
        provider_result_received = False
        provider_result_attempt_id = ""
        provider_request_fence_persisted = False
        try:
            _wa()._preload_scriber_pipeline_runtime()
            audio_path = await self._youtube_audio_source(rec, provider, out_dir)
            workflow_phase = "preparing"
            rec.step = "Preparing transcription..."
            rec.updated_at = _wa().datetime.now().isoformat()
            self._publish_media_progress(rec, "preparing")
            probed_duration_seconds = await asyncio.to_thread(_wa()._probe_media_duration_seconds, audio_path)
            duration_seconds = _wa()._resolved_media_duration_seconds(probed_duration_seconds, rec.duration)
            if duration_seconds > 0.0:
                rec.duration = _wa()._format_duration(duration_seconds)
            _wa()._validate_provider_media_duration(
                provider=provider,
                model=route.model,
                duration_seconds=duration_seconds,
                workflow_label="YouTube",
            )
            register_source = await self._source_asset_registration(rec, audio_path, route, asset_kind="youtube_audio")
            prepare_stack.push_async_callback(self._finish_pending_source_asset, register_source)
            if frozen_route is not None and _wa().supports_direct_file_upload(provider):
                if not route.provider_audio_capability_id:
                    raise ValueError("The frozen provider/model route has no verified batch audio capability.")
                prepared_audio = await prepare_stack.enter_async_context(
                    _wa().prepare_provider_audio_file(
                        audio_path,
                        provider=route.provider,
                        model=route.model,
                        work_dir=out_dir,
                        max_bytes=file_upload_limits(provider, source_is_video=False).final_audio.max_bytes,
                        frozen_selection=frozen_audio_selection,
                    )
                )
                route = await self._finalize_prepared_route(rec, route, prepared_audio)
            await self._broadcast_history_updated(record=rec, reason="progress")

            def on_transcription(text: str, is_final: bool) -> None:
                if not is_final:
                    return
                rec.append_final_text(text)
                _wa().logger.debug(
                    "YouTube transcription received: "
                    f"{len(text)} chars, buffered segments: {len(rec._pending_content_segments)}"
                )

            on_progress, on_part_progress = self._media_provider_callbacks(rec, route, duration_seconds, attempt)
            transcribe_started = _wa().time.monotonic()
            self._emit_workflow_event(
                message=f"YouTube transcription started ({provider})",
                event="pipeline.transcription.started",
                workflow="youtube",
                stage="transcribing",
                component="pipeline",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="started",
            )

            pipeline = await _wa()._create_scriber_pipeline_off_loop(
                service_name=provider,
                on_status_change=None,
                on_audio_level=None,
                on_transcription=on_transcription,
                on_progress=on_progress,
                on_part_progress=on_part_progress,
                enable_speaker_diarization=True,
                execution_route=route.execution_route(),
                direct_file_expected_duration_seconds=duration_seconds,
                provider_http_transport=getattr(self, "_provider_http_transport", None),
            )

            pipeline.transcription_checkpoint = await self._file_transcription_checkpoint(
                rec, audio_path, route, register_source=register_source
            )

            transcribe_timeout = self._pipeline_transcription_timeout_seconds(
                pipeline,
                env_key="SCRIBER_TIMEOUT_YOUTUBE_TRANSCRIBE_SEC",
            )
            workflow_phase = "provider"
            provider_request_fence_persisted = await self._mark_job_provider_request_may_be_committed(
                rec,
                provider=provider,
            )
            try:
                await self._await_with_timeout(
                    self._provider_file_call(pipeline, provider, audio_path, prepared_audio),
                    timeout_seconds=transcribe_timeout,
                    timeout_label="YouTube transcription",
                )
            except Exception as exc:
                await self._check_provider_request_failure(
                    rec, provider, pipeline, provider_request_fence_persisted, exc
                )
                raise

            provider_result_received = True
            self._publish_media_progress(rec, "finalizing")
            stage = self._provider_transcript(rec, provider, pipeline, duration_seconds)
            workflow_phase = "postprocessing"
            attempt = await self._persist_provider_stage_before_local_diarization_async(
                attempt=attempt,
                owner=owner,
                **stage,
            )
            provider_result_attempt_id = attempt.id
            content = await self._commit_media_stage(
                rec,
                stage,
                attempt=attempt,
                owner=owner,
                provider=provider,
                pipeline=pipeline,
                audio_path=audio_path,
                source_asset_id=await register_source(None),
            )
            workflow_phase = "completed"
            if rec.id in self._job_ids_by_transcript:
                await self._record_job_executed_route(rec, route, prepared=prepared_audio)
            await self._finalize_youtube_content(
                rec,
                content=content,
                provider=provider,
                started_at=transcribe_started,
                source="audio",
            )
        except asyncio.CancelledError:
            await stop_current_attempt(canceled=True)
            raise
        except Exception as exc:
            await stop_current_attempt(canceled=False)
            await self._fail_media_transcription(
                rec,
                exc,
                workflow="youtube",
                provider=provider,
                provider_phase=workflow_phase == "provider",
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
        finally:
            await stop_current_attempt(canceled=None)
            await prepare_stack.aclose()
            await self._finish_media_job(rec, workflow="youtube", provider=provider, started_at=workflow_started)
            # A retry keeps its processing source. Terminal cleanup is a
            # durable two-step lifecycle so the tombstone explains why
            # playback is unavailable after the canonical commit.
            if rec.status != "processing" and not await self._retain_checkpoint_source(rec):
                try:
                    await self._release_source_directory(rec.id, out_dir, reason=f"youtube_{rec.status}_task_released")
                except Exception as cleanup_err:
                    _wa().logger.warning("YouTube download cleanup failed (error_type={})", type(cleanup_err).__name__)
