"""Bounded dual-source live meeting transcription.

Durable audio persistence is intentionally upstream of this module. Queue
overflow may sacrifice live preview frames, but can never affect recorded audio.
"""

from __future__ import annotations

import asyncio
import json
import threading
from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any, NamedTuple
from uuid import uuid4

from loguru import logger
from websockets.asyncio.client import connect as websocket_connect

from src.runtime.pcm_audio import pcm16le_meets_rms_threshold
from src.runtime.smart_turn_mel import install_smart_turn_mel_acceleration
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.soniox_region import soniox_realtime_websocket_url
from src.soniox_websocket import connect_soniox_websocket

SONIOX_REALTIME_URL = soniox_realtime_websocket_url("us")
END_TOKENS = {"<end>", "<fin>"}
# Smart Turn V3 looks at the last 8 s of a turn, here as 16 kHz PCM16 bytes.
_SMART_TURN_WINDOW_BYTES = 8 * 32_000
_PACKET_BYTES = 320  # 10 ms, mono 16 kHz PCM16
# One wakeup and one provider message per packet cost more than the audio itself.
_BATCH_SECONDS = 0.05
# A late timer may join more, but a blocked event loop never makes one huge message.
_MAX_BATCH_BYTES = 10 * _PACKET_BYTES
# Windows timers turn 50 ms into about 60 ms, so this keeps about 2.5 s, as 256 packets did.
_BATCH_QUEUE_FRAMES = 42


@dataclass(frozen=True)
class LiveMeetingSegment:
    id: str
    source: str
    text: str
    is_final: bool
    speaker_label: str
    start_ms: int
    end_ms: int
    provider_segment_id: str


class _QueuedAudio(NamedTuple):
    pcm: bytes
    timeline_start_ms: float


@dataclass(slots=True)
class _SentTimelineSpan:
    provider_start_ms: float
    provider_end_ms: float
    meeting_start_ms: float
    meeting_end_ms: float


_provider_end = attrgetter("provider_end_ms")


@dataclass(slots=True, kw_only=True)
class _WordTimes:
    start_ms: int | None = None
    end_ms: int | None = None
    time_error: type[Exception] | None = None

    def include(self, start: int | None, end: int | None) -> None:
        if start is not None and (self.start_ms is None or start < self.start_ms):
            self.start_ms = start
        if end is not None and (self.end_ms is None or end > self.end_ms):
            self.end_ms = end


@dataclass(slots=True)
class _SpeakerRun(_WordTimes):
    first_piece: int
    speaker: str


@dataclass(slots=True)
class _TurnWords(_WordTimes):
    """Keep only the text, time range and ordered speaker votes needed by a preview."""

    pieces: list[str] = field(default_factory=list)
    speakers: dict[str, int] = field(default_factory=dict)

    def append(self, token: dict[str, Any], text: str, runs: list[_SpeakerRun] | None = None) -> None:
        raw = token.get("speaker")
        speaker = str(raw).strip() if raw is not None and text.strip() else ""
        # A single speaker needs no extra storage. Split only on a visible
        # change, keeping leading punctuation and each run's own time range.
        if runs is not None and speaker:
            if not runs and self.speakers and speaker not in self.speakers:
                first = next(iter(self.speakers))
                runs.append(
                    _SpeakerRun(0, first, start_ms=self.start_ms, end_ms=self.end_ms, time_error=self.time_error)
                )
            if runs and speaker != runs[-1].speaker:
                runs.append(_SpeakerRun(len(self.pieces), speaker))
        self.pieces.append(text)
        if speaker:
            self.speakers[speaker] = self.speakers.get(speaker, 0) + 1
        start = token.get("start_ms")
        end = token.get("end_ms")
        try:
            if start is not None:
                start = int(start)
            if end is not None:
                end = int(end)
        except (TypeError, ValueError, OverflowError) as exc:
            # Time validation belongs to the visible run being emitted. A
            # malformed later speaker must not suppress an earlier one. Keep
            # only the error class, never the provider input or traceback.
            self.time_error = self.time_error or type(exc)
            if runs:
                runs[-1].time_error = runs[-1].time_error or type(exc)
            return
        if runs:
            runs[-1].include(start, end)
        self.include(start, end)

    def copy(self) -> _TurnWords:
        return _TurnWords(
            self.pieces.copy(),
            self.speakers.copy(),
            start_ms=self.start_ms,
            end_ms=self.end_ms,
            time_error=self.time_error,
        )


SegmentCallback = Callable[[LiveMeetingSegment], Awaitable[None]]
GapCallback = Callable[[str, str], Awaitable[None]]
StatusCallback = Callable[[str, str, int], Awaitable[None]]


def create_meeting_smart_turn_analyzer() -> Any:
    """Create Pipecat's bundled Smart Turn V3 analyzer without its heavyweight extra."""
    from src.runtime.onnx_import import load_onnxruntime

    load_onnxruntime()
    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

    try:
        install_smart_turn_mel_acceleration()
    except Exception as exc:
        # Keep provider-independent endpoint detection available through the
        # numerically equivalent NumPy fallback. Frozen release gates require
        # the accelerated path, so this is only a runtime resilience boundary.
        logger.debug("Smart Turn mel acceleration setup failed: {}", type(exc).__name__)
    analyzer = LocalSmartTurnAnalyzerV3(cpu_count=1)
    analyzer.set_sample_rate(16_000)
    return analyzer


def _trim_smart_turn_audio(analyzer: Any) -> None:
    """Drop audio older than the model window, which Pipecat keeps until the turn ends.

    Pipecat analyzes at most the newest 8 s, so removing older chunks cannot
    change a result. An analysis may be reading the current list on its worker
    thread: replace the list, never shorten it in place.
    """
    chunks = analyzer._audio_buffer
    kept_bytes = 0
    for index in range(len(chunks) - 1, 0, -1):
        kept_bytes += chunks[index][1].nbytes
        if kept_bytes >= _SMART_TURN_WINDOW_BYTES:
            analyzer._audio_buffer = chunks[index:]
            return


def _pcm_has_speech(pcm: bytes, *, rms_threshold: int = 260) -> bool:
    return pcm16le_meets_rms_threshold(pcm, threshold=rms_threshold)


class SonioxMeetingStream:
    def __init__(
        self,
        *,
        meeting_id: str,
        source: str,
        api_key: str,
        model: str,
        language: str,
        diarization: bool,
        on_segment: SegmentCallback,
        on_gap: GapCallback,
        on_status: StatusCallback | None = None,
        queue_frames: int = 256,
        connect_factory: Callable[..., Any] = websocket_connect,
        session_id: str = "",
        timeline_offset_ms: int = 0,
        reconnect_initial_delay_s: float = 0.25,
        reconnect_max_delay_s: float = 5.0,
        smart_turn_analyzer: Any | None = None,
        stop_timeout_s: float = 10.0,
        realtime_url: str = SONIOX_REALTIME_URL,
    ) -> None:
        self.meeting_id = meeting_id
        self.source = source
        self.api_key = api_key
        self.model = model
        self.language = language
        self.diarization = diarization
        self.on_segment = on_segment
        self.on_gap = on_gap
        self.on_status = on_status
        self.connect_factory = connect_factory
        self.session_id = session_id or uuid4().hex
        self.timeline_offset_ms = max(0, int(timeline_offset_ms))
        self.queue: asyncio.Queue[_QueuedAudio | None] = asyncio.Queue(maxsize=max(16, queue_frames))
        self.websocket: Any = None
        self.supervisor_task: asyncio.Task | None = None
        self.send_task: asyncio.Task | None = None
        self.receive_task: asyncio.Task | None = None
        self._final_task: asyncio.Task[None] | None = None
        self._confirmed = _TurnWords()
        self._speaker_runs: list[_SpeakerRun] = []
        self.turn_index = 0
        self.dropped_frames = 0
        self.reconnect_count = 0
        self._outage_reported = False
        self._connection_proven = False
        self.reconnect_attempts = 0
        self._reconnect_initial_delay_s = max(0.01, reconnect_initial_delay_s)
        self._reconnect_max_delay_s = max(self._reconnect_initial_delay_s, reconnect_max_delay_s)
        self._stop_event = asyncio.Event()
        self._stop_lock = asyncio.Lock()
        self._stopping = False
        self._stop_sentinel_queued = False
        self._stop_timeout_s = min(30.0, max(0.05, float(stop_timeout_s)))
        self._backpressure_reported = False
        self._background_tasks = AsyncTaskSupervisor(owner=f"meeting live STT ({source})")
        self._backpressure_task: asyncio.Future[None] | None = None
        self._turn_emitted = False
        self._connection_timeline_offset_ms = float(self.timeline_offset_ms)
        self._next_timeline_ms = float(self.timeline_offset_ms)
        self._provider_audio_cursor_ms = 0.0
        self._pending_send_start_ms: float | None = None
        self._sent_timeline_spans: list[_SentTimelineSpan] = []
        self._interim_latency_samples_ms: list[int] = []
        self._speaker_numbers: dict[str, int] = {}
        self._next_speaker_number = 1
        self.smart_turn_analyzer = smart_turn_analyzer
        self._smart_turn_untrimmed_bytes = 0
        self.smart_turn_analyses = 0
        self.smart_turn_incomplete = 0
        self.smart_turn_failures = 0
        self.smart_turn_last_probability: float | None = None
        self.smart_turn_last_latency_ms: float | None = None
        self.realtime_url = realtime_url

    async def start(self) -> None:
        if self.supervisor_task is not None:
            return
        self._stopping = False
        self._stop_sentinel_queued = False
        self._stop_event.clear()
        websocket = await self._open_websocket()
        self.websocket = websocket
        self.supervisor_task = asyncio.create_task(
            self._connection_loop(websocket),
            name=f"meeting-live-supervisor-{self.source}",
        )

    async def _open_websocket(self) -> Any:
        websocket = None
        language_hints = [] if not self.language or self.language == "auto" else [self.language.split("-", 1)[0]]
        try:
            websocket = await connect_soniox_websocket(
                self.realtime_url, self.api_key, connect_factory=self.connect_factory
            )
            await websocket.send(
                json.dumps(
                    {
                        "model": self.model,
                        "audio_format": "pcm_s16le",
                        "num_channels": 1,
                        "sample_rate": 16_000,
                        "enable_endpoint_detection": True,
                        "max_endpoint_delay_ms": 500,
                        "language_hints": language_hints or None,
                        "enable_speaker_diarization": self.diarization,
                        "enable_language_identification": self.language == "auto",
                        "client_reference_id": f"scriber-meeting-{self.meeting_id[:24]}-{self.source}",
                    }
                )
            )
        except BaseException as exc:
            if websocket is not None:
                with suppress(Exception):
                    await websocket.close()
            if not isinstance(exc, Exception):
                raise
            raise RuntimeError(f"Soniox connection setup failed ({type(exc).__name__})") from None
        return websocket

    def enqueue(self, pcm: bytes, timeline_start_ms: float | None = None) -> None:
        if self._background_tasks.sealed:
            return
        if not pcm:
            return
        if self.smart_turn_analyzer is not None:
            try:
                # Loudness over a longer block would hide a short word or pause.
                for offset in range(0, len(pcm), _PACKET_BYTES):
                    packet = pcm[offset : offset + _PACKET_BYTES]
                    self.smart_turn_analyzer.append_audio(packet, _pcm_has_speech(packet))
                # One trim per window of new audio keeps the cost per packet flat.
                self._smart_turn_untrimmed_bytes += len(pcm)
                if self._smart_turn_untrimmed_bytes >= _SMART_TURN_WINDOW_BYTES:
                    self._smart_turn_untrimmed_bytes = 0
                    _trim_smart_turn_audio(self.smart_turn_analyzer)
            except Exception:
                # Smart Turn refines preview boundaries only. It must never
                # interrupt provider streaming or durable audio capture.
                self.smart_turn_failures += 1
                self.smart_turn_analyzer = None
        # Recorder timestamps are absolute. Only successfully sent bytes advance
        # the provider clock, which restarts at zero on every connection.
        start_ms = self._next_timeline_ms if timeline_start_ms is None else timeline_start_ms
        frame = _QueuedAudio(bytes(pcm), start_ms)
        self._next_timeline_ms = start_ms + len(pcm) / 32.0
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.queue.task_done()
                self.dropped_frames += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(frame)
        except asyncio.QueueFull:
            self.dropped_frames += 1
        if self.dropped_frames and not self._backpressure_reported:
            self._backpressure_reported = True
            backpressure_task = self._background_tasks.spawn(
                self._report_backpressure_safely(),
                name=f"meeting-live-backpressure-{self.source}",
            )
            if backpressure_task is not None:
                self._backpressure_task = backpressure_task
                backpressure_task.add_done_callback(self._clear_backpressure_task)

    def _clear_backpressure_task(self, task: asyncio.Future[None]) -> None:
        if self._backpressure_task is task:
            self._backpressure_task = None

    async def _report_backpressure(self) -> None:
        await self.on_gap(self.source, "live_stt_backpressure")
        if self.on_status is not None:
            await self.on_status(self.source, "degraded", self.reconnect_count)

    async def _report_backpressure_safely(self) -> None:
        try:
            await self._report_backpressure()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Meeting live-STT backpressure reporting failed: {}", type(exc).__name__)

    def _enqueue_stop_sentinel(self) -> None:
        """Request preview shutdown without ever waiting on a full audio queue.

        Durable Meeting audio is persisted before it reaches this best-effort
        preview queue. Sacrificing one queued preview frame is therefore safer
        than allowing finalization or app shutdown to wait indefinitely.
        """
        if self._stop_sentinel_queued:
            return
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            try:
                discarded = self.queue.get_nowait()
                self.queue.task_done()
                if discarded is not None:
                    self.dropped_frames += 1
            except asyncio.QueueEmpty:
                pass
            self.queue.put_nowait(None)
        self._stop_sentinel_queued = True

    @staticmethod
    def _consume_task_result(task: asyncio.Task) -> None:
        try:
            task.exception()
        except asyncio.CancelledError:
            return
        except BaseException as exc:
            logger.debug("Meeting live-STT task-result consumption failed: {}", type(exc).__name__)

    async def _cleanup_until(
        self,
        *,
        supervisor_task: asyncio.Task,
        websocket: Any,
        deadline: float,
        force: bool,
    ) -> None:
        supervised_tasks = {task for task in (supervisor_task, self.send_task, self.receive_task) if task is not None}
        if force:
            for task in supervised_tasks:
                if not task.done():
                    task.cancel()

        cleanup_tasks = set(supervised_tasks)
        # A failed or stalled transport can end without <end> or finished.
        # Give confirmed words the remaining stop budget alongside close.
        # An already-started speaker write must be joined, never replayed.
        if self._final_task is not None:
            cleanup_tasks.add(self._final_task)
        if self._confirmed.pieces or self._final_task is not None:
            cleanup_tasks.add(
                asyncio.create_task(
                    self._finish_interrupted_turn(stopping=True), name=f"meeting-live-flush-{self.source}"
                )
            )
        if websocket is not None:
            close_task = asyncio.create_task(
                websocket.close(),
                name=f"meeting-live-close-{self.source}",
            )
            cleanup_tasks.add(close_task)

        pending = {task for task in cleanup_tasks if not task.done()}
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        if pending and remaining > 0:
            _, pending = await asyncio.wait(pending, timeout=remaining)

        for task in cleanup_tasks - pending:
            self._consume_task_result(task)
        for task in pending:
            task.cancel()
            task.add_done_callback(self._consume_task_result)

    async def stop(self) -> None:
        deadline = asyncio.get_running_loop().time() + self._stop_timeout_s
        # A concurrent stop must not launch a second terminal speaker write.
        async with self._stop_lock:
            await self._stop_until(deadline)

    async def _stop_until(self, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        backpressure_pending = await self._background_tasks.close(
            timeout_seconds=min(0.25, max(0.0, deadline - loop.time())),
            cancel=True,
        )
        if backpressure_pending:
            logger.debug(
                "Meeting live-STT stop left {} backpressure task(s) pending",
                backpressure_pending,
            )
        # Keep part of the one total stop budget for forced task cancellation
        # and WebSocket closure if graceful provider finalization stalls. Very
        # small diagnostic/test budgets still need enough scheduler time for a
        # cancelled supervisor to run its child-task cleanup before stop()
        # clears the authoritative task references.
        cleanup_reserve_s = min(1.0, max(0.05, self._stop_timeout_s * 0.5))
        graceful_deadline = deadline - cleanup_reserve_s
        task = self.supervisor_task
        if task is None:
            return
        self._stopping = True
        self._stop_event.set()
        self._enqueue_stop_sentinel()

        if self.dropped_frames and not self._backpressure_reported:
            self._backpressure_reported = True
            report_timeout = max(0.0, graceful_deadline - loop.time())
            if report_timeout > 0:
                try:
                    await asyncio.wait_for(self._report_backpressure(), timeout=report_timeout)
                except Exception as exc:
                    # Preview degradation reporting is best-effort. A callback
                    # failure must never bypass supervised task/WebSocket cleanup.
                    logger.debug("Meeting live-STT backpressure reporting failed: {}", type(exc).__name__)

        graceful = False
        task_error: BaseException | None = None
        try:
            remaining = max(0.0, graceful_deadline - loop.time())
            if remaining <= 0:
                raise TimeoutError
            await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            graceful = True
        except TimeoutError:
            pass
        except BaseException as exc:
            task_error = exc
        finally:
            websocket = self.websocket
            await self._cleanup_until(
                supervisor_task=task,
                websocket=websocket,
                deadline=deadline,
                force=not graceful,
            )
            self.supervisor_task = None
            self.send_task = None
            self.receive_task = None
            self._final_task = None
            self._pending_send_start_ms = None
            self.websocket = None
        if task_error is not None:
            raise task_error

    async def _connection_loop(self, websocket: Any) -> None:
        loop = asyncio.get_running_loop()
        delay = self._reconnect_initial_delay_s
        try:
            while True:
                opened_at = loop.time()
                self.websocket = websocket
                self._connection_proven = False
                self._connection_timeline_offset_ms = self._next_timeline_ms
                self._provider_audio_cursor_ms = 0.0
                self._sent_timeline_spans = []
                self.send_task = asyncio.create_task(
                    self._send_loop(websocket), name=f"meeting-live-send-{self.source}"
                )
                self.receive_task = asyncio.create_task(
                    self._receive_loop(websocket),
                    name=f"meeting-live-receive-{self.source}",
                )
                done, pending = await asyncio.wait(
                    {self.send_task, self.receive_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                stopping_from_queue = False
                failure: BaseException | None = None
                if self.send_task in done:
                    try:
                        stopping_from_queue = await self.send_task == "stop"
                    except BaseException as exc:  # task failures must be observed
                        failure = exc

                if stopping_from_queue:
                    try:
                        await websocket.send("")
                        await asyncio.wait_for(self.receive_task, timeout=8.0)
                    except BaseException:
                        self.receive_task.cancel()
                        await asyncio.gather(self.receive_task, return_exceptions=True)
                    return

                if self.receive_task in done:
                    try:
                        await self.receive_task
                    except BaseException as exc:  # task failures must be observed
                        failure = failure or exc

                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await websocket.close()
                if self._stopping:
                    return

                # The peer may have confirmed words before drain failed or
                # was cancelled. Resolve them on this socket's clock first.
                await self._finish_interrupted_turn()
                self._pending_send_start_ms = None
                # Provider IDs are scoped to this socket. Keep the next
                # anonymous number, never the disconnected speaker map.
                self._speaker_numbers.clear()
                if not self._outage_reported:
                    self._outage_reported = True
                    await self.on_gap(self.source, "live_stt_reconnect")
                    self.reconnect_count += 1
                    if self.on_status is not None:
                        await self.on_status(self.source, "reconnecting", self.reconnect_count)

                held_s = loop.time() - opened_at if self._connection_proven else 0.0
                if held_s >= self._reconnect_max_delay_s:
                    delay = self._reconnect_initial_delay_s
                else:
                    # The provider rejected the session, for example because of
                    # a quota, or answered and soon dropped it. Do not reconnect
                    # in a tight loop. Time a working connection held counts
                    # toward the delay, so a flapping one loses less preview.
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._stop_event.wait(), timeout=delay - held_s)
                    delay = min(delay * 2.0, self._reconnect_max_delay_s)

                websocket = None
                while websocket is None and not self._stopping:
                    self.reconnect_attempts += 1
                    try:
                        websocket = await self._open_websocket()
                    except Exception:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                        delay = min(delay * 2.0, self._reconnect_max_delay_s)
                if websocket is None:
                    return
        finally:
            # During stop, cleanup owns the last write and its clock until
            # publication completes or the shared shutdown deadline expires.
            owned = [task for task in (self.send_task, self.receive_task) if task is not None]
            if not self._stopping:
                self._pending_send_start_ms = None
                if self._final_task is not None:
                    owned.append(self._final_task)
            for pending_task in owned:
                if not pending_task.done():
                    pending_task.cancel()
            await asyncio.gather(*owned, return_exceptions=True)

    async def _finish_interrupted_turn(self, *, stopping: bool = False) -> None:
        await self._join_final_task()
        if self._confirmed.pieces:
            if stopping:
                # This cleanup task is itself covered by the stop deadline.
                await self._write_confirmed_turn()
            else:
                await self._emit_final()
        elif self._turn_emitted:
            self.turn_index += 1
            self._turn_emitted = False

    async def _send_loop(self, websocket: Any) -> str:
        while True:
            frame = await self.queue.get()
            try:
                if frame is None:
                    return "stop"
                # WebSocket.send writes before awaiting transport drain. Make
                # this one frame visible to the receiver without advancing
                # the committed provider cursor until send succeeds.
                self._pending_send_start_ms = frame.timeline_start_ms
                await websocket.send(frame.pcm)
                self._record_sent_frame(frame)
                self._pending_send_start_ms = None
            finally:
                self.queue.task_done()

    def _record_sent_frame(self, frame: _QueuedAudio) -> None:
        """Map contiguous provider audio back to the possibly gapped Meeting clock."""
        duration_ms = len(frame.pcm) / 32.0
        provider_start = self._provider_audio_cursor_ms
        provider_end = provider_start + duration_ms
        meeting_start = float(frame.timeline_start_ms)
        meeting_end = meeting_start + duration_ms
        previous = self._sent_timeline_spans[-1] if self._sent_timeline_spans else None
        if (
            previous is not None
            and abs(previous.provider_end_ms - provider_start) < 0.001
            and abs(previous.meeting_end_ms - meeting_start) < 0.001
        ):
            # Only the event-loop owner extends the open span. The closed
            # spans stay ordered and immutable for subsequent timestamp seeks.
            previous.provider_end_ms = provider_end
            previous.meeting_end_ms = meeting_end
        else:
            self._sent_timeline_spans.append(
                _SentTimelineSpan(
                    provider_start_ms=provider_start,
                    provider_end_ms=provider_end,
                    meeting_start_ms=meeting_start,
                    meeting_end_ms=meeting_end,
                )
            )
        self._provider_audio_cursor_ms = provider_end

    def _meeting_time_for_provider_ms(self, value: int, *, endpoint: str, pending_start_ms: float | None = None) -> int:
        """Translate one provider timestamp through sent-audio gaps.

        At a gap, starts map to the right span and ends to the left span.
        Only a response from the peer can place a word in the pending write.
        Other lookups use the committed audio clock.
        """
        provider_ms = max(0.0, float(value))
        spans = self._sent_timeline_spans
        if spans and provider_ms < spans[0].provider_start_ms:
            return round(spans[0].meeting_start_ms)
        # Provider audio is contiguous even across dropped preview frames.
        # Its ordered end times already form an index, without a second list.
        seek = bisect_right if endpoint == "start" else bisect_left
        index = seek(spans, provider_ms, key=_provider_end)
        if index < len(spans):
            span = spans[index]
            return round(span.meeting_start_ms + provider_ms - span.provider_start_ms)
        # A start exactly at the cursor reaches this branch, while an end
        # there still belongs to the preceding committed span.
        if pending_start_ms is None:
            pending_start_ms = spans[-1].meeting_end_ms if spans else self._connection_timeline_offset_ms
        return round(pending_start_ms + (provider_ms - self._provider_audio_cursor_ms))

    async def _receive_loop(self, websocket: Any) -> None:
        async for raw in websocket:
            if await self._receive_message(json.loads(raw)):
                return

    def _append_until_endpoint(self, tokens: list[Any], index: int, interim: list[dict[str, Any]]) -> int | None:
        while index < len(tokens):
            token = tokens[index]
            # The decoded message is private to this receiver. Release each
            # consumed dictionary before awaiting any further segment writes.
            tokens[index] = None
            index += 1
            if not isinstance(token, dict):
                continue
            text = str(token.get("text", ""))
            if token.get("is_final"):
                if text in END_TOKENS:
                    return index
                self._confirmed.append(token, text, self._speaker_runs if self.diarization else None)
            elif text not in END_TOKENS:
                interim.append(token)
        return None

    async def _publish_endpoints(self, tokens: list[Any], index: int | None, interim: list[dict[str, Any]]) -> None:
        # A single response can contain confirmed words after an endpoint.
        # Keep consuming it even if the transport dies during a speaker write.
        while index is not None:
            await self._finish_provider_turn()
            index = self._append_until_endpoint(tokens, index, interim)

    async def _receive_message(self, content: dict[str, Any]) -> bool:
        tokens = content.get("tokens")
        if not isinstance(tokens, list):
            tokens = []
        interim: list[dict[str, Any]] = []
        index = self._append_until_endpoint(tokens, 0, interim)
        if index is not None:
            self._final_task = asyncio.create_task(
                self._publish_endpoints(tokens, index, interim), name=f"meeting-live-final-{self.source}"
            )
            await self._join_final_task()
        # A partial message replaces the previous provisional suffix. It
        # cannot change confirmed times, text or votes on the next message.
        preview = self._confirmed
        if interim:
            preview = preview.copy()
            for token in interim:
                preview.append(token, str(token.get("text", "")))
        if preview.pieces:
            await self._emit_run(preview, is_final=False)
        if content.get("error_code") or content.get("error_message"):
            await self._emit_final()
            raise RuntimeError(str(content.get("error_code") or "soniox_live_error"))
        if not self._connection_proven:
            self._connection_proven = True
            if self._outage_reported:
                self._outage_reported = False
                if self.on_status is not None:
                    await self.on_status(self.source, "recovered", self.reconnect_count)
        if content.get("finished"):
            await self._emit_final()
            return True
        return False

    async def _join_final_task(self) -> None:
        # A transport task can be cancelled midway through a multi-speaker
        # turn. Its replacement or stop() joins this same publication.
        task = self._final_task
        if task is not None:
            await asyncio.shield(task)
            if self._final_task is task:
                self._final_task = None

    async def _emit_final(self) -> None:
        if not self._confirmed.pieces:
            await self._write_confirmed_turn()
            return
        self._final_task = asyncio.create_task(self._write_confirmed_turn(), name=f"meeting-live-final-{self.source}")
        await self._join_final_task()

    async def _write_confirmed_turn(self) -> None:
        if self._confirmed.pieces:
            runs = self._speaker_runs
            if not runs:
                await self._emit_run(self._confirmed, is_final=True)
            else:
                for index, run in enumerate(runs):
                    end = runs[index + 1].first_piece if index + 1 < len(runs) else None
                    words = _TurnWords(
                        self._confirmed.pieces[run.first_piece : end],
                        {run.speaker: 1},
                        start_ms=run.start_ms,
                        end_ms=run.end_ms,
                        time_error=run.time_error,
                    )
                    await self._emit_run(words, is_final=True, run_index=index)
            self._confirmed = _TurnWords()
            self._speaker_runs.clear()
            self.turn_index += 1
            self._turn_emitted = False
        if self.smart_turn_analyzer is not None:
            try:
                self.smart_turn_analyzer.clear()
            except Exception:
                self.smart_turn_failures += 1

    async def _finish_provider_turn(self) -> None:
        if not self._confirmed.pieces:
            return
        analyzer = self.smart_turn_analyzer
        if analyzer is None:
            await self._write_confirmed_turn()
            return
        try:
            state, metrics = await analyzer.analyze_end_of_turn()
            self.smart_turn_analyses += 1
            probability = getattr(metrics, "probability", None)
            latency_ms = getattr(metrics, "e2e_processing_time_ms", None)
            self.smart_turn_last_probability = float(probability) if isinstance(probability, (int, float)) else None
            self.smart_turn_last_latency_ms = (
                round(float(latency_ms), 2) if isinstance(latency_ms, (int, float)) else None
            )
            if str(getattr(state, "name", state)).lower() == "incomplete":
                self.smart_turn_incomplete += 1
                await self._emit_run(self._confirmed, is_final=False)
                return
        except Exception:
            self.smart_turn_failures += 1
            self.smart_turn_analyzer = None
        await self._write_confirmed_turn()

    def _speaker_label(self, speakers: dict[str, int]) -> str:
        if not speakers:
            return "You" if self.source == "microphone" else "Meeting audio"
        for ordered_raw_speaker in speakers:
            if ordered_raw_speaker not in self._speaker_numbers:
                self._speaker_numbers[ordered_raw_speaker] = self._next_speaker_number
                self._next_speaker_number += 1
        # Dict order breaks equal-count ties by first visible appearance.
        raw_speaker = max(speakers, key=speakers.__getitem__)
        number = self._speaker_numbers[raw_speaker]
        if self.source == "microphone" and number == 1:
            return "You"
        return f"Speaker {number}"

    async def _emit_run(
        self,
        words: _TurnWords,
        *,
        is_final: bool,
        run_index: int = 0,
    ) -> None:
        text = "".join(words.pieces).strip()
        if not text:
            return
        if words.time_error is not None:
            raise words.time_error("Invalid meeting timestamp")
        label = self._speaker_label(words.speakers)
        stable_base = f"live-{self.source}-{self.session_id[:8]}-{self.turn_index}"
        stable_id = stable_base if run_index == 0 else f"{stable_base}-r{run_index}"
        # Only received words can use an uncommitted write. The reply may
        # already be queued when the sender is cancelled or drain fails.
        pending = self._pending_send_start_ms
        absolute_start_ms = self._meeting_time_for_provider_ms(
            words.start_ms or 0, endpoint="start", pending_start_ms=pending
        )
        absolute_end_ms = self._meeting_time_for_provider_ms(
            words.end_ms or 0, endpoint="end", pending_start_ms=pending
        )
        if not is_final and words.end_ms is not None:
            latency_ms = max(0, round(self._next_timeline_ms - absolute_end_ms))
            self._interim_latency_samples_ms.append(latency_ms)
            if len(self._interim_latency_samples_ms) > 4096:
                del self._interim_latency_samples_ms[:2048]
        self._turn_emitted = True
        await self.on_segment(
            LiveMeetingSegment(
                id=stable_id,
                source=self.source,
                text=text,
                is_final=is_final,
                speaker_label=label,
                start_ms=absolute_start_ms,
                end_ms=absolute_end_ms,
                provider_segment_id=stable_id,
            )
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "droppedFrames": self.dropped_frames,
            "reconnectCount": self.reconnect_count,
            "reconnectAttempts": self.reconnect_attempts,
            "queueDepth": self.queue.qsize(),
            "interimLatencySampleCount": len(self._interim_latency_samples_ms),
            "interimLatencyP95Ms": _percentile_95(self._interim_latency_samples_ms),
            "timelineCursorMs": round(self._next_timeline_ms),
            "smartTurn": {
                "enabled": self.smart_turn_analyzer is not None or self.smart_turn_analyses > 0,
                "engine": "Pipecat local",
                "model": "Smart Turn V3",
                "analyses": self.smart_turn_analyses,
                "incompleteTurns": self.smart_turn_incomplete,
                "failures": self.smart_turn_failures,
                "lastProbability": self.smart_turn_last_probability,
                "lastLatencyMs": self.smart_turn_last_latency_ms,
            },
        }


class MeetingLiveTranscriber:
    def __init__(
        self,
        *,
        meeting_id: str,
        api_key: str,
        model: str,
        language: str,
        on_segment: SegmentCallback,
        on_gap: GapCallback,
        on_status: StatusCallback | None = None,
        connect_factory: Callable[..., Any] = websocket_connect,
        timeline_offsets: dict[str, int] | None = None,
        smart_turn_analyzer: Any | None = None,
        realtime_url: str = SONIOX_REALTIME_URL,
    ) -> None:
        self.loop = asyncio.get_running_loop()
        self._pending_lock = threading.Lock()
        self._pending: list[tuple[SonioxMeetingStream, bytes, float | None]] = []
        session_id = uuid4().hex
        timeline_offsets = timeline_offsets or {}
        self.streams = {
            source: SonioxMeetingStream(
                meeting_id=meeting_id,
                source=source,
                api_key=api_key,
                model=model,
                language=language,
                diarization=True,
                on_segment=on_segment,
                on_gap=on_gap,
                on_status=on_status,
                queue_frames=_BATCH_QUEUE_FRAMES,
                connect_factory=connect_factory,
                session_id=session_id,
                timeline_offset_ms=int(timeline_offsets.get(source, 0)),
                smart_turn_analyzer=smart_turn_analyzer if source == "microphone" else None,
                realtime_url=realtime_url,
            )
            for source in ("microphone", "system")
        }

    async def start(self) -> None:
        started: list[SonioxMeetingStream] = []
        try:
            for stream in self.streams.values():
                await stream.start()
                started.append(stream)
        except Exception:
            await asyncio.gather(*(stream.stop() for stream in started), return_exceptions=True)
            raise

    def enqueue_from_thread(self, source: str, pcm: bytes, timeline_start_ms: float | None = None) -> None:
        stream = self.streams.get(source)
        if stream is None:
            return
        with self._pending_lock:
            if not self._pending:
                # The first packet starts one timer for both tracks, so a stalled
                # or lost track cannot hold back audio it already delivered.
                self.loop.call_soon_threadsafe(self.loop.call_later, _BATCH_SECONDS, self._deliver_pending)
            self._pending.append((stream, pcm, timeline_start_ms))

    def _deliver_pending(self) -> None:
        """Queue the collected packets, joined where they adjoin on the Meeting clock."""
        with self._pending_lock:
            pending, self._pending = self._pending, []
        batches: dict[SonioxMeetingStream, tuple[bytearray, float | None]] = {}
        for stream, pcm, start_ms in pending:
            if stream in batches:
                audio, first_ms = batches[stream]
                adjoins = start_ms is None or (
                    first_ms is not None and abs(first_ms + len(audio) / 32.0 - start_ms) < 0.001
                )
                if adjoins and len(audio) + len(pcm) <= _MAX_BATCH_BYTES:
                    audio += pcm
                    continue
                stream.enqueue(bytes(audio), first_ms)
            batches[stream] = (bytearray(pcm), start_ms)
        for stream, (audio, first_ms) in batches.items():
            stream.enqueue(bytes(audio), first_ms)

    async def stop(self) -> None:
        # Every pause, stop, reconnect and failure path stops the recorder first.
        self._deliver_pending()
        await asyncio.gather(*(stream.stop() for stream in self.streams.values()), return_exceptions=True)

    def snapshot(self) -> dict[str, Any]:
        streams = {source: stream.snapshot() for source, stream in self.streams.items()}
        all_latencies = [value for stream in self.streams.values() for value in stream._interim_latency_samples_ms]
        return {
            "streams": streams,
            "droppedFrames": sum(item["droppedFrames"] for item in streams.values()),
            "reconnectCount": sum(item["reconnectCount"] for item in streams.values()),
            "reconnectAttempts": sum(item["reconnectAttempts"] for item in streams.values()),
            "interimLatencySampleCount": len(all_latencies),
            "interimLatencyP95Ms": _percentile_95(all_latencies),
        }


def _percentile_95(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, (95 * len(ordered) + 99) // 100 - 1)
    return ordered[min(index, len(ordered) - 1)]
