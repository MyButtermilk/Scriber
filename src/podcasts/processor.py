"""One adapter reuses File admission and the complete Transcript summary lifecycle."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from src.api.file_transcription_routes import FileUploadPlan, PublicRecordPort, maybe_compress_audio_upload
from src.api.transcript_routes import SummaryOutcome, TranscriptView
from src.data.import_identity import ImportSource
from src.podcasts import LINKED_TRANSCRIPT_UNAVAILABLE
from src.podcasts.feeds import PodcastError
from src.runtime.cancellation import (
    await_with_delayed_cancellation,
    remove_tree_if_exists,
    to_thread_cancellation_barrier,
)


class PodcastControllerPort(Protocol):
    @property
    def file_upload_root(self) -> Path: ...

    @property
    def transcript_history_path(self) -> Path: ...

    def plan_file_upload(self, *, source_is_video: bool) -> FileUploadPlan: ...

    async def start_file_transcription(
        self,
        file_path: Path,
        original_filename: str,
        *,
        plan: FileUploadPlan,
        transcript_id: str | None = None,
        import_source: ImportSource | None = None,
    ) -> PublicRecordPort: ...

    async def transcript_view(self, transcript_id: str, *, durable: bool = False) -> TranscriptView | None: ...

    def transcript_was_deleted(self, transcript_id: str, *, include_pending: bool = False) -> bool: ...

    async def summarize_transcript(
        self, transcript_id: str, *, expected_summary: tuple[str, str] | None = None
    ) -> SummaryOutcome: ...


class PodcastProcessor:
    def __init__(self, controller: PodcastControllerPort, *, poll_seconds: float = 3) -> None:
        self._controller = controller
        self._poll_seconds = poll_seconds

    def plan(self) -> FileUploadPlan:
        try:
            return self._controller.plan_file_upload(source_is_video=False)
        except Exception as exc:
            raise PodcastError(
                "Configure a transcription provider in Settings before processing podcast episodes."
            ) from exc

    async def view(self, transcript_id: str, *, durable: bool = False) -> TranscriptView | None:
        if durable:
            return await self._controller.transcript_view(transcript_id, durable=True)
        return await self._controller.transcript_view(transcript_id)

    async def _poll(self, transcript_id: str) -> TranscriptView | None:
        view = await self.view(transcript_id)
        # File can retain text from a rejected write. A prior, saved
        # summary is reusable, but an unsaved one must not block a retry.
        if view is not None and not view.summary_running and view.summary.strip():
            return await self.view(transcript_id, durable=True)
        return view

    def was_deleted(self, transcript_id: str) -> bool:
        return self._controller.transcript_was_deleted(transcript_id, include_pending=True)

    @property
    def history_path(self) -> Path:
        return self._controller.transcript_history_path

    async def _summarize(self, transcript_id: str, expected_summary: tuple[str, str]) -> SummaryOutcome:
        # Deletion cancels the controller's current summary task. Reserve it
        # immediately, without making the persistent worker that task.
        summary = asyncio.create_task(
            self._controller.summarize_transcript(transcript_id, expected_summary=expected_summary),
            name="podcast_summary",
            eager_start=True,
        )
        # gather treats child cancellation as a result, but forwards every
        # worker cancellation to the child and propagates it after the join.
        await asyncio.gather(summary, return_exceptions=True)
        # Reject even a late provider result returned despite cancellation.
        if summary.cancelled() or summary.cancelling():
            raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
        return summary.result()

    async def process(
        self,
        source: Path,
        title: str,
        transcript_id: str,
        plan: FileUploadPlan | None,
        stage: Callable[[str], Awaitable[None]],
        *,
        retry_summary: tuple[str, str] | None = None,
    ) -> None:
        view = await self.view(transcript_id, durable=plan is not None)
        observed_summary = view is not None and view.summary_running
        if view is None:
            if plan is None or self.was_deleted(transcript_id):
                # The service had already found the transcript. Losing it
                # during a resume must never cause a new paid admission.
                raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
            workspace = self._controller.file_upload_root / f"podcast-{transcript_id}"
            target = workspace / f"episode{source.suffix}"
            created = adopted = False
            try:
                # Another admission may own this deterministic ID. Never
                # overwrite its source or clean up a workspace we did not create.
                _, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(workspace.mkdir, parents=True)
                )
                created = True
                if pending_cancel is not None:
                    raise pending_cancel
                await to_thread_cancellation_barrier(shutil.copyfile, source, target)
                target = await maybe_compress_audio_upload(target, max_bytes=plan.final_audio_max_bytes)
                if target.stat().st_size > plan.final_audio_max_bytes:
                    raise PodcastError("This episode exceeds the selected provider's audio size limit.")
                await stage("admitting")
                if self.was_deleted(transcript_id):
                    raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
                # The controller owns the copy at entry, including failed or canceled
                # enqueue. The podcast keeps its original downloaded audio.
                adopted = True
                _, pending_cancel = await await_with_delayed_cancellation(
                    self._controller.start_file_transcription(target, title, plan=plan, transcript_id=transcript_id)
                )
                if pending_cancel is not None:
                    raise pending_cancel
            finally:
                if created and not adopted:
                    await remove_tree_if_exists(workspace)
        await stage("transcribing")
        async with asyncio.timeout(6 * 60 * 60):
            while True:
                view = await self._poll(transcript_id)
                if view is None:
                    raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
                observed_summary = observed_summary or view.summary_running
                if view.status == "completed":
                    break
                if view.status in {"failed", "stopped", "canceled", "cancelled"}:
                    raise PodcastError(
                        "Podcast transcription failed. Open the transcript for details or retry the episode."
                    )
                await asyncio.sleep(self._poll_seconds)
            if view.summary.strip() and not view.summary_running:
                return
            expected_summary = retry_summary or ("idle", view.summary_updated_at)
            can_start = not observed_summary and view.summary_status == expected_summary[0]
            await stage("summarizing")
            # File may have finished its own summary during the stage write.
            # Once another owner has been observed, only read its result.
            while True:
                view = await self._poll(transcript_id)
                if view is None or view.status != "completed":
                    raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
                if view.summary_running:
                    can_start = False
                elif view.summary.strip():
                    return
                elif can_start and view.summary_status == expected_summary[0]:
                    can_start = False
                    outcome = await self._summarize(transcript_id, expected_summary)
                    if outcome.kind == "not_found":
                        raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
                    if outcome.kind == "completed" and outcome.summary.strip():
                        return
                    if outcome.kind != "already_running":
                        break
                else:
                    break
                await asyncio.sleep(self._poll_seconds)
            raise PodcastError("The transcript is ready, but its summary failed. Check the summary model and retry.")
