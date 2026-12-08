"""YouTube transcription intake, caption/audio finalization, and speaker diarization fallback."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.api.upload_policy import file_upload_limits
from src.audio_prepare import PreparedProviderAudio, audio_preparation_implementation
from src.core.error_taxonomy import ErrorCategory, classify_error_message
from src.core.provider_audio_formats import (
    AudioInputFormat,
    ProviderAudioRouteKind,
    resolve_batch_provider_audio_capabilities,
    select_audio_input_format,
)
from src.core.provider_errors import ProviderTransportError
from src.data.job_store import JobType
from src.provider_transcript import azure_mai_used_text_fallback, has_speaker_evidence, normalize_provider_segments
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.provider_http import ProviderRequestAcceptanceUnknown
from src.speaker_diarization import DiarizationIneligibleError, format_speaker_transcript
from src.transcript_artifacts import (
    FrozenTranscriptionRoute,
    duration_label_to_ms,
    freeze_caption_route,
    stage_units_from_captions,
    stage_units_from_local_segments,
    stage_units_from_provider,
)
from src.web_api_models import TranscriptPersistenceError, TranscriptRecord
from src.youtube_api import UNSUPPORTED_YOUTUBE_URL_MESSAGE, is_youtube_url_like
from src.youtube_download import YouTubeDownloadError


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
        if not is_youtube_url_like(url):
            raise ValueError(UNSUPPORTED_YOUTUBE_URL_MESSAGE)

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
                    message=f"YouTube job queued: {rec.title}",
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

        async with self._resume_jobs_lock:
            _, parent_cancel = await await_with_delayed_cancellation(self._ensure_artifact_transcript_row(rec))
            if parent_cancel is not None:
                await to_thread_cancellation_barrier(_wa().db.delete_transcript, rec.id)
                raise parent_cancel
            try:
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
            except BaseException:
                job_id = self._job_ids_by_transcript.get(rec.id)
                commit_confirmed = bool(job_id and self._uncertain_job_commits.get(rec.id) != job_id)
                if commit_confirmed:
                    await await_with_delayed_cancellation(adopt_durable_job())
                elif job_id:
                    self._add_to_history(rec)
                    request_reconciliation("uncertain enqueue commit")
                else:
                    await to_thread_cancellation_barrier(_wa().db.delete_transcript, rec.id)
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
        if not content.strip():
            _wa()._raise_empty_transcript(provider, "YouTube transcription")
        _wa().logger.info("YouTube {} completed: {} chars", source, len(content))
        rec.status = "completed"
        rec.step = "Completed"
        rec.updated_at = _wa().datetime.now().isoformat()
        auto_summary_task = self._claim_auto_summary_task(rec, content)
        # Save the transcript before summary generation so slow LLM work never
        # leaves completed content only in memory.
        await self._save_transcript_to_db_async(
            rec,
            require_success=True,
            terminal_parent_transition=True,
        )
        await self._broadcast_history_updated(record=rec, reason="transcript_completed")
        self._emit_workflow_event(
            message=("YouTube captions loaded" if source == "captions" else "YouTube transcription completed"),
            event=("youtube.captions.completed" if source == "captions" else "pipeline.transcription.completed"),
            workflow="youtube",
            stage="transcript_done",
            component="youtube_captions" if source == "captions" else "pipeline",
            record=rec,
            provider=provider,
            milestone=True,
            duration_ms=(_wa().time.monotonic() - started_at) * 1000,
            outcome="success",
            meta={"chars": len(content), "source": source},
        )

        if auto_summary_task is not None:
            try:
                from src.summarization import summarize_text

                rec.mark_summary_pending()
                await self._save_transcript_summary_state_async(rec, require_success=True)
                await self._broadcast_history_updated(record=rec, reason="summary_pending")
                summarize_started = _wa().time.monotonic()
                self._emit_workflow_event(
                    message=f"Summary generation started ({_wa().Config.SUMMARIZATION_MODEL})",
                    event="summary.generation.started",
                    workflow="youtube",
                    stage="summarizing",
                    component="summarization",
                    record=rec,
                    provider=provider,
                    milestone=True,
                    outcome="started",
                )
                summary = await summarize_text(
                    content,
                    _wa().Config.SUMMARIZATION_MODEL,
                    duration=rec.duration,
                )
                rec.mark_summary_completed(summary)
                await self._save_transcript_summary_state_async(
                    rec,
                    include_summary=True,
                    require_success=True,
                )
                await self._broadcast_history_updated(record=rec, reason="summary_completed")
                _wa().logger.info(f"YouTube auto-summarization completed: {len(rec.summary)} chars")
                self._emit_workflow_event(
                    message="Summary generation completed",
                    event="summary.generation.completed",
                    workflow="youtube",
                    stage="summary_done",
                    component="summarization",
                    record=rec,
                    provider=provider,
                    milestone=True,
                    duration_ms=(_wa().time.monotonic() - summarize_started) * 1000,
                    outcome="success",
                    meta={"chars": len(rec.summary)},
                )
            except asyncio.CancelledError:
                _wa().logger.info("YouTube auto-summarization canceled after transcription completed")
                if rec.summary_status == "completed":
                    await self._save_transcript_summary_state_async(rec, include_summary=True)
                    await self._broadcast_history_updated(record=rec, reason="summary_completed")
                else:
                    rec.mark_summary_failed("Summary canceled")
                    await self._save_transcript_summary_state_async(rec)
                    await self._broadcast_history_updated(record=rec, reason="summary_canceled")
            except Exception as sum_err:
                _wa().logger.warning(
                    "Auto-summarization failed (error_type={})",
                    type(sum_err).__name__,
                )
                rec.mark_summary_failed(sum_err)
                await self._save_transcript_summary_state_async(rec)
                await self._broadcast_history_updated(record=rec, reason="summary_failed")
                self._emit_workflow_event(
                    message="Summary generation failed",
                    event="summary.generation.failed",
                    workflow="youtube",
                    stage="summarizing",
                    level="WARNING",
                    component="summarization",
                    record=rec,
                    provider=provider,
                    outcome="failure",
                    error_category=classify_error_message(str(sum_err)).value,
                    meta={"error_type": type(sum_err).__name__},
                )
            finally:
                self._unregister_summary_task(rec.id, auto_summary_task)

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
                "Optional local speaker separation failed; keeping the provider transcript unchanged: {}: {}",
                type(exc).__name__,
                str(exc),
            )
            return []
        rendered = format_speaker_transcript(segments)
        if rendered:
            rec.replace_content(rendered)
        return segments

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
        out_dir = self._downloads_dir / "youtube" / _wa()._safe_work_directory_component(rec.id)
        prefer_captions = (
            rec._youtube_prefer_captions
            if isinstance(rec._youtube_prefer_captions, bool)
            else bool(_wa().Config.YOUTUBE_PREFER_CAPTIONS)
        )
        if prefer_captions:
            rec.step = "Checking YouTube captions..."
            rec.updated_at = _wa().datetime.now().isoformat()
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
                    caption_error,
                )
            if captions is not None and captions.cues:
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
                await self._finalize_youtube_content(
                    rec,
                    content=content,
                    provider="youtube_captions_auto" if captions.is_automatic else "youtube_captions",
                    started_at=captions_started,
                    source="captions",
                )
                self._emit_workflow_event(
                    message="YouTube job completed",
                    event="api.job.completed",
                    workflow="youtube",
                    stage="job_done",
                    record=rec,
                    provider="youtube_captions_auto" if captions.is_automatic else "youtube_captions",
                    milestone=True,
                    duration_ms=(_wa().time.monotonic() - workflow_started) * 1000,
                    outcome="success",
                )
                await self._broadcast_history_updated(record=rec, reason="job_done")
                return
            if captions is not None:
                _wa().logger.warning(
                    "YouTube caption track for {} had no valid timed cues; falling back to audio",
                    rec.id,
                )

        if provider is None:
            provider = self._select_available_provider()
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
        provider_audio_path: Path | None = None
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

        workflow_phase = {"value": "downloading"}
        provider_result_received = False
        provider_result_attempt_id = ""
        provider_request_fence_persisted = False
        rec.step = "Preparing audio download..."
        rec.updated_at = _wa().datetime.now().isoformat()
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
        source_asset_id = ""
        try:
            download_started = _wa().time.monotonic()

            # Track download progress with speed and ETA
            last_broadcast_time = [0.0]  # Use list to allow mutation in closure

            def on_download_progress(progress) -> None:
                if workflow_phase["value"] != "downloading" or rec.status != "processing":
                    return
                now = _wa().time.monotonic()
                # Throttle broadcasts to max 4 per second to avoid flooding
                # BUT always allow "finished" status through to show 100%
                if progress.status not in {"finished", "retrying"} and now - last_broadcast_time[0] < 0.25:
                    return
                last_broadcast_time[0] = now

                # Build step message with speed and ETA
                if progress.status == "finished":
                    step = "Download complete"
                elif progress.status == "retrying":
                    delay = f"{progress.retry_delay_seconds:g}"
                    step = (
                        f"Retrying audio download in {delay}s ({progress.retry_attempt}/{progress.retry_max_attempts})"
                    )
                elif progress.downloaded_bytes <= 0:
                    step = "Preparing audio download..."
                elif progress.speed and progress.eta:
                    step = f"Downloading... {progress.percent:.0f}% • {progress.speed} • ETA {progress.eta}"
                elif progress.speed:
                    step = f"Downloading... {progress.percent:.0f}% • {progress.speed}"
                elif progress.percent > 0:
                    step = f"Downloading... {progress.percent:.0f}%"
                else:
                    step = "Downloading audio..."

                def apply_progress() -> None:
                    if workflow_phase["value"] != "downloading" or rec.status != "processing":
                        return
                    rec.step = step
                    rec.updated_at = _wa().datetime.now().isoformat()
                    self._spawn_detached(
                        self._broadcast_history_updated(record=rec, reason="progress"),
                        name="youtube_download_progress_broadcast",
                    )

                self._loop.call_soon_threadsafe(apply_progress)

            job_id = self._job_ids_by_transcript.get(rec.id)
            retained_source = (
                await asyncio.to_thread(self._job_store.checkpoint_source_path, job_id) if job_id else None
            )
            if retained_source is not None:
                if not retained_source.is_file():
                    raise ValueError("The original transcription source is no longer available")
                audio_path = retained_source
            else:
                download_timeout = self._timeout_seconds("SCRIBER_TIMEOUT_YOUTUBE_DOWNLOAD_SEC", 300.0)
                audio_path = await self._await_with_timeout(
                    _wa().download_youtube_audio(
                        rec.source_url,
                        output_dir=out_dir,
                        on_progress=on_download_progress,
                    ),
                    timeout_seconds=download_timeout,
                    timeout_label="YouTube download",
                )
            probed_duration_seconds = await asyncio.to_thread(_wa()._probe_media_duration_seconds, Path(audio_path))
            duration_seconds = _wa()._resolved_media_duration_seconds(probed_duration_seconds, rec.duration)
            if duration_seconds > 0.0:
                rec.duration = _wa()._format_duration(duration_seconds)
            _wa()._validate_provider_media_duration(
                provider=provider,
                model=route.model,
                duration_seconds=duration_seconds,
                workflow_label="YouTube",
            )
            source_asset_id = await self._register_transcript_source_asset(
                rec, Path(audio_path), asset_kind="youtube_audio"
            )
            provider_audio_path = Path(audio_path)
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
                previous_route = route
                route = self._freeze_background_provider_route(
                    workload="youtube",
                    provider=route.provider,
                    language=route.language,
                    model=route.model,
                    provider_route=route.provider_route,
                    audio_input_format=prepared_audio.selected_format.value,
                    audio_selection_mode=prepared_audio.selection_mode.value,
                    audio_preparation_implementation=(prepared_audio.implementation),
                    provider_region=route.provider_region,
                    provider_endpoint_sha256=route.provider_endpoint_sha256,
                )
                route = self._restore_response_contract(route, self._job_execution_route(previous_route))
                await self._finalize_job_execution_route(rec, route, prepared_audio)
            workflow_phase["value"] = "preparing"
            rec.step = "Preparing transcription..."
            rec.updated_at = _wa().datetime.now().isoformat()
            await self._broadcast_history_updated(record=rec, reason="progress")
            self._emit_workflow_event(
                message="YouTube download completed",
                event="youtube.download.completed",
                workflow="youtube",
                stage="download_done",
                component="youtube_download",
                record=rec,
                provider=provider,
                milestone=True,
                duration_ms=(_wa().time.monotonic() - download_started) * 1000,
                outcome="success",
            )

            def on_transcription(text: str, is_final: bool) -> None:
                if not is_final:
                    return
                rec.append_final_text(text)
                _wa().logger.debug(
                    "YouTube transcription received: "
                    f"{len(text)} chars, buffered segments: {len(rec._pending_content_segments)}"
                )

            def on_progress(step: str) -> None:
                if rec.status != "processing":
                    return
                rec.step = step
                rec.updated_at = _wa().datetime.now().isoformat()
                self._spawn_detached_threadsafe(
                    lambda: self._broadcast_history_updated(record=rec, reason="progress"),
                    name="youtube_transcription_progress_broadcast",
                )

            rec.step = "Transcribing..."
            rec.updated_at = _wa().datetime.now().isoformat()
            await self._broadcast_history_updated(record=rec, reason="progress")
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
                enable_speaker_diarization=True,
                execution_route=route.execution_route(),
                direct_file_expected_duration_seconds=duration_seconds,
                provider_http_transport=getattr(self, "_provider_http_transport", None),
            )

            pipeline.transcription_checkpoint = await self._file_transcription_checkpoint(rec, Path(audio_path), route)

            # Use direct file upload for Soniox/Mistral async APIs (more efficient), fallback to pipecat for others
            transcribe_timeout = self._pipeline_transcription_timeout_seconds(
                pipeline,
                env_key="SCRIBER_TIMEOUT_YOUTUBE_TRANSCRIBE_SEC",
            )
            workflow_phase["value"] = "provider"
            provider_request_fence_persisted = await self._mark_job_provider_request_may_be_committed(
                rec,
                provider=provider,
            )
            try:
                if _wa().supports_direct_file_upload(provider):
                    provider_path = provider_audio_path or Path(audio_path)
                    if prepared_audio is None:
                        provider_call = pipeline.transcribe_file_direct(str(provider_path))
                    else:
                        provider_call = pipeline.transcribe_file_direct(
                            str(provider_path),
                            prepared_audio=prepared_audio,
                        )
                    await self._await_with_timeout(
                        provider_call,
                        timeout_seconds=transcribe_timeout,
                        timeout_label="YouTube transcription",
                    )
                else:
                    await self._await_with_timeout(
                        pipeline.transcribe_file(str(audio_path)),
                        timeout_seconds=transcribe_timeout,
                        timeout_label="YouTube transcription",
                    )
            except Exception as exc:
                request_may_be_committed = bool(getattr(pipeline, "_provider_request_started", False))
                if provider_request_fence_persisted and not request_may_be_committed:
                    await self._mark_job_provider_request_safe_to_retry(
                        rec,
                        provider=provider,
                    )
                if request_may_be_committed and not (
                    isinstance(exc, ProviderTransportError) and exc.status is not None and exc.status >= 400
                ):
                    raise ProviderRequestAcceptanceUnknown(provider) from exc
                raise

            provider_result_received = True
            provider_text = rec.content_text()
            provider_units, evidence = stage_units_from_provider(
                provider=provider,
                payload=getattr(pipeline, "last_structured_transcript_payload", None),
                text=provider_text,
                duration_ms=(
                    max(1, round(duration_seconds * 1_000))
                    if duration_seconds > 0.0
                    else duration_label_to_ms(rec.duration, fallback_ms=0)
                ),
            )
            workflow_phase["value"] = "postprocessing"
            attempt = await self._persist_provider_stage_before_local_diarization_async(
                attempt=attempt,
                owner=owner,
                transcript_text=provider_text,
                units=provider_units,
                evidence=evidence,
            )
            provider_result_attempt_id = attempt.id
            await self._mark_job_provider_result_durable(
                rec,
                provider=provider,
                attempt_id=attempt.id,
            )
            mark_result_durable = getattr(
                pipeline,
                "mark_provider_result_durable",
                None,
            )
            if callable(mark_result_durable):
                mark_result_durable()
            local_segments = await self._apply_speaker_diarization_fallback(
                rec,
                provider=provider,
                pipeline=pipeline,
                audio_path=Path(audio_path),
            )
            units = stage_units_from_local_segments(local_segments) if local_segments else provider_units
            if local_segments:
                evidence = {
                    **evidence,
                    "localDiarizationApplied": True,
                    "localSpeakerIntervals": len(units),
                }
            content = await self._commit_transcript_artifact_async(
                rec,
                attempt=attempt,
                owner=owner,
                transcript_text=provider_text,
                units=units,
                evidence=evidence,
                source_asset_id=source_asset_id,
            )
            workflow_phase["value"] = "completed"
            if rec.id in self._job_ids_by_transcript:
                await self._record_job_executed_route(
                    rec,
                    route,
                    prepared=prepared_audio,
                )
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
        except (ValueError, ImportError) as exc:
            _wa().logger.warning("YouTube transcription rejected: {}", exc)
            await stop_current_attempt(canceled=False)
            if workflow_phase["value"] == "provider":
                self._record_provider_failure(provider, exc)
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
            if await self._schedule_retry_if_allowed(rec, retry_error):
                return
            rec.status = "failed"
            rec.step = "Failed"
            rec.append_final_text(f"[Error] {exc}")
            self._emit_workflow_event(
                message="YouTube transcription failed",
                event="api.job.failed",
                workflow="youtube",
                stage="job_failed",
                level="ERROR",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="failure",
                error_category=classify_error_message(str(exc)).value,
                meta={"error_type": type(exc).__name__},
            )
        except TimeoutError as exc:
            await stop_current_attempt(canceled=False)
            if workflow_phase["value"] == "provider":
                self._record_provider_failure(provider, exc)
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
            if await self._schedule_retry_if_allowed(rec, retry_error):
                return
            rec.status = "failed"
            rec.step = "Failed"
            rec.append_final_text(f"[Timeout] {exc}")
            self._emit_workflow_event(
                message="YouTube transcription timed out",
                event="api.job.failed",
                workflow="youtube",
                stage="job_failed",
                level="ERROR",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="timeout",
                error_category=classify_error_message(str(exc)).value,
                meta={"error_type": type(exc).__name__},
            )
        except YouTubeDownloadError as exc:
            await stop_current_attempt(canceled=False)
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
            if await self._schedule_retry_if_allowed(rec, retry_error):
                return
            rec.status = "failed"
            rec.step = "Failed"
            rec.append_final_text(f"[Download error] {exc}")
            self._emit_workflow_event(
                message="YouTube download failed",
                event="youtube.download.failed",
                workflow="youtube",
                stage="downloading",
                level="ERROR",
                component="youtube_download",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="failure",
                error_category=classify_error_message(str(exc)).value,
                meta={"error_type": type(exc).__name__},
            )
        except TranscriptPersistenceError as exc:
            await stop_current_attempt(canceled=False)
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
            if await self._schedule_retry_if_allowed(rec, retry_error):
                return
            rec.status = "failed"
            rec.step = "Failed to save transcript"
            rec.append_final_text(f"[Storage error] {exc}")
            self._emit_workflow_event(
                message="YouTube transcript persistence failed",
                event="api.job.failed",
                workflow="youtube",
                stage="job_failed",
                level="ERROR",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="failure",
                error_category=ErrorCategory.INTERNAL_BUG.value,
            )
        except Exception as exc:
            _wa().logger.exception("YouTube transcription failed")
            await stop_current_attempt(canceled=False)
            if workflow_phase["value"] == "provider":
                self._record_provider_failure(provider, exc)
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=provider_result_received,
                provider_result_attempt_id=provider_result_attempt_id,
            )
            if await self._schedule_retry_if_allowed(rec, retry_error):
                return
            rec.status = "failed"
            rec.step = "Failed"
            provider_error = (
                self._provider_user_error(exc, provider=provider) if isinstance(exc, ProviderTransportError) else None
            )
            message = provider_error.message if provider_error else str(exc)
            rec.append_final_text(f"[Error] {message}")
            self._emit_workflow_event(
                message=f"YouTube job failed: {message}" if provider_error else "YouTube job failed",
                event="api.job.failed",
                workflow="youtube",
                stage="job_failed",
                level="ERROR",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="failure",
                error_category=(provider_error.category if provider_error else classify_error_message(str(exc))).value,
                meta={
                    "error_type": type(exc).__name__,
                    **(exc.diagnostic_metadata() if isinstance(exc, ProviderTransportError) else {}),
                },
            )
        finally:
            await stop_current_attempt(canceled=None)
            await prepare_stack.aclose()
            if rec.status == "completed":
                self._emit_workflow_event(
                    message="YouTube job completed",
                    event="api.job.completed",
                    workflow="youtube",
                    stage="job_done",
                    record=rec,
                    provider=provider,
                    milestone=True,
                    duration_ms=(_wa().time.monotonic() - workflow_started) * 1000,
                    outcome="success",
                )
            rec.updated_at = _wa().datetime.now().isoformat()
            if rec.status != "completed" and not rec._persistence_failed:
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
            await self._broadcast_history_updated(record=rec, reason="job_done")
            # A retry keeps its processing source. Terminal cleanup is a
            # durable two-step lifecycle so the tombstone explains why
            # playback is unavailable after the canonical commit.
            if rec.status != "processing" and not await self._retain_checkpoint_source(rec):
                try:
                    self._mark_source_assets_purge_pending(rec.id)
                    if out_dir.exists():
                        await _wa().remove_tree_if_exists(out_dir)
                        _wa().logger.debug(f"Cleaned up YouTube download directory: {out_dir}")
                    self._mark_source_assets_purged(rec.id, reason=f"youtube_{rec.status}_task_released")
                except Exception as cleanup_err:
                    _wa().logger.warning(f"Failed to cleanup YouTube download: {cleanup_err}")
