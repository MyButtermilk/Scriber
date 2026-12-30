from __future__ import annotations

import asyncio
import hashlib
import json
import re
import socket
import sqlite3
import threading
import wave
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from migrated_database import migrated_database  # noqa: F401

from src import database, summarization, web_api
from src.api import voice_component_routes
from src.api.voice_component_routes import APP_VOICE_COMPONENT_STATE
from src.data.meeting_import_store import MeetingImportStatus, MeetingImportStore
from src.data.meeting_store import MeetingCreate, MeetingStore
from src.data.transcript_artifact_store import SourceAssetState, TranscriptArtifactStore
from src.meeting_finalizer import PreparedMeetingTrack
from src.runtime import shell_ipc
from src.speaker_enrollment import voice_reference_wav

pytestmark = pytest.mark.usefixtures("migrated_database")


def test_meeting_analysis_rejected_gemini_key_has_actionable_failure_message():
    error = summarization.provider_transport_error(
        "gemini",
        "summarization",
        status=400,
        code="authentication_error",
    )

    code, message = web_api._meeting_analysis_failure_details(error)

    assert code == "meeting_analysis_provider_auth"
    assert message == "Gemini rejected the API key. Check or replace the Gemini key in Settings."


def test_meeting_device_test_duration_override_is_bounded_and_fail_closed(monkeypatch):
    monkeypatch.delenv("SCRIBER_MEETING_DEVICE_TEST_MAX_DURATION_MS", raising=False)
    assert web_api._meeting_device_test_max_duration_ms() == 5_000

    monkeypatch.setenv("SCRIBER_MEETING_DEVICE_TEST_MAX_DURATION_MS", "60000")
    assert web_api._meeting_device_test_max_duration_ms() == 60_000

    for invalid in ("", "invalid", "4999", "60001", "-1"):
        monkeypatch.setenv("SCRIBER_MEETING_DEVICE_TEST_MAX_DURATION_MS", invalid)
        assert web_api._meeting_device_test_max_duration_ms() == 5_000


def test_background_outlook_sync_uses_the_shared_bounded_http_timeout():
    import inspect

    maintenance = inspect.getsource(web_api.ScriberWebController._meeting_maintenance_loop)
    assert "ClientSession(timeout=" in maintenance
    assert "_OUTBOUND_HTTP_TIMEOUT" in maintenance
    assert web_api._OUTBOUND_HTTP_TIMEOUT.total == 15


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_status", "expected_error"),
    [
        (ValueError("Reconnect Outlook."), 409, "ValueError"),
        (TimeoutError(), 504, "TimeoutError"),
        (RuntimeError("transport failed"), 502, "RuntimeError"),
    ],
)
async def test_manual_outlook_sync_persists_a_safe_error_for_cached_calendar_warning(
    failure, expected_status, expected_error
):
    class Calendar:
        def __init__(self):
            self.errors = []

        async def sync(self, _session):
            raise failure

        def record_sync_error(self, error_type):
            self.errors.append(error_type)

    calendar = Calendar()
    app = web_api.create_app(SimpleNamespace(_outlook_calendar=calendar))
    app[web_api.APP_HTTP_SESSION] = object()
    handler = _route_handler(app, "POST", "/api/calendar/outlook/sync")

    response = await handler(_DirectRequest(app))

    assert response.status == expected_status
    assert calendar.errors == [expected_error]
    assert "transport failed" not in response.text


class FakeRecorder:
    def __init__(self, *_args, **_kwargs):
        self.sources = []
        self.expected_disconnect = False

    def start(self, sources):
        self.sources = sources
        self.expected_disconnect = False

    def prepare_for_expected_disconnect(self):
        self.expected_disconnect = True

    def cancel_expected_disconnect(self):
        self.expected_disconnect = False

    def stop(self, **_kwargs):
        self.expected_disconnect = False
        return {"microphone": {"chunks": 1}, "system": {"chunks": 1}}


def _valid_meeting_native_payload(
    capture_id: str,
    *,
    aec_active: bool = True,
) -> dict:
    return {
        "captureId": capture_id,
        "sampleRate": 16_000,
        "frameDurationMs": 10,
        "aecActive": aec_active,
        "sources": [
            {"source": "microphone", "framePipe": "private-microphone"},
            {"source": "system", "framePipe": "private-system"},
            {"source": "mic_clean", "framePipe": "private-mic-clean"},
        ],
    }


def _test_audio_claim(owner_kind: str, owner_id: str) -> web_api.AudioAdmissionClaim:
    return web_api.AudioAdmissionClaim(
        owner_kind=owner_kind,
        owner_id=owner_id,
        controller_id="test-controller",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-07-17T00:00:00Z",
    )


class FakeLiveTranscriber:
    def enqueue_from_thread(self, _source, _pcm):
        pass

    async def stop(self):
        pass

    def snapshot(self):
        return {
            "streams": {},
            "droppedFrames": 0,
            "reconnectCount": 0,
            "reconnectAttempts": 0,
            "interimLatencySampleCount": 2,
            "interimLatencyP95Ms": 750,
        }


class AdmissionPipeline:
    service_name = "openai"

    def __init__(self):
        self.stop_gate = asyncio.Event()

    async def start(self):
        await self.stop_gate.wait()

    async def stop(self, **_kwargs):
        self.stop_gate.set()


class InactivePrewarm:
    is_active = False


class FakeDeviceProbe:
    def start(self, sources):
        self.sources = sources

    def stop(self):
        return {
            "microphone": {
                "frames": 10,
                "audioFrames": 1_600,
                "rms": 0.2,
                "peak": 0.5,
                "active": True,
                "errorCode": "",
            },
            "system": {"frames": 10, "audioFrames": 1_600, "rms": 0.3, "peak": 0.6, "active": True, "errorCode": ""},
            "mic_clean": {"frames": 10, "audioFrames": 1_600, "rms": 0.1, "peak": 0.4, "active": True, "errorCode": ""},
        }


class FakeWebhookResponse:
    def __init__(self, status):
        self.status = status
        self.connection = SimpleNamespace(
            transport=SimpleNamespace(
                get_extra_info=lambda name: ("93.184.216.34", 443) if name == "peername" else None
            )
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeWebhookSession:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeWebhookResponse(self.statuses.pop(0))

    async def close(self):
        pass


class _RecordingState:
    @staticmethod
    def state(_meeting_id):
        return "recording"


@pytest.mark.asyncio
async def test_meeting_capture_watchdog_survives_two_real_transport_timeouts_between_healthy_checks(monkeypatch):
    """The IPC adapter returns a failed envelope for a timeout instead of raising."""
    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_recorders = {}
    calls = []
    statuses = iter(["recording"] * 6 + ["paused"])
    controller._meeting_store = SimpleNamespace(state=lambda _id: next(statuses))
    monkeypatch.setattr(shell_ipc.sys, "platform", "win32")
    monkeypatch.setenv(shell_ipc.SHELL_IPC_PIPE_ENV, r"\\.\pipe\scriber-shell-synthetic")
    monkeypatch.setenv(shell_ipc.SHELL_IPC_TOKEN_ENV, "synthetic-token")

    def transport(_pipe, line, _seconds):
        request = json.loads(line)
        calls.append(request["command"])
        if len(calls) % 3:
            raise TimeoutError("synthetic busy pipe")
        return json.dumps(
            {
                "apiVersion": request["apiVersion"],
                "requestId": request["requestId"],
                "success": True,
                "payload": {"active": True},
            }
        )

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)
    monkeypatch.setattr(shell_ipc, "_call_shell_ipc_windows", transport)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_ipc.call_shell_ipc)
    try:
        await controller._meeting_capture_watchdog("transient", "current")
        assert calls == ["audioMeetingStatus"] * 6
        assert not controller._shutting_down
    finally:
        shell_ipc._reset_diagnostics_for_tests()


@pytest.mark.asyncio
async def test_meeting_capture_watchdog_stops_visibly_on_disk_full(monkeypatch):
    transitions = []
    events = []
    shell_calls = []

    class Store(_RecordingState):
        def get(self, _meeting_id):
            return {"id": "meeting-disk", "state": "recording"}

        def transition(self, meeting_id, state, **kwargs):
            transitions.append((meeting_id, state, kwargs))
            return {"id": meeting_id, "state": state, **kwargs}

    class Recorder:
        def snapshot(self):
            return {"system": {"errorCode": "disk_full"}}

        def stop(self, **_kwargs):
            return self.snapshot()

    async def no_wait(_seconds):
        return None

    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_store = Store()
    controller._meeting_recorders = {"meeting-disk": Recorder()}
    controller._meeting_live_transcribers = {"meeting-disk": FakeLiveTranscriber()}
    controller._resume_idle_mic_prewarm_after_meeting = lambda: None
    controller.broadcast = lambda payload: _append_event(events, payload)
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        return {
            "success": True,
            "payload": {
                "stopped": True,
                "sidecar": {
                    "framesProcessed": 250,
                    "bytesForwarded": 240_000,
                    "sidecarUptimeMs": 2_500,
                    "relayError": None,
                    "aecMetrics": {
                        "measurement": "render-active-raw-to-clean-energy-ratio",
                        "renderActiveFrames": 200,
                        "renderActiveDurationMs": 2_000,
                        "renderEnergy": 50_000.0,
                        "rawMicEnergy": 10_000.0,
                        "cleanMicEnergy": 1_000.0,
                        "echoReductionDb": 10.0,
                    },
                },
            },
        }

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    await web_api.ScriberWebController._meeting_capture_watchdog(controller, "meeting-disk", "capture-disk")

    assert transitions[0][1] == "capture_failed"
    assert transitions[0][2]["error_code"] == "meeting_storage_full"
    assert "drive is full" in transitions[0][2]["error_message"]
    assert events[-1]["type"] == "meeting_state"
    assert shell_calls[-1][0] == "audioMeetingStop"


@pytest.mark.asyncio
@pytest.mark.parametrize("registered_watchdog", [False, True])
@pytest.mark.parametrize("failure", ["exception", "transportError"])
@pytest.mark.parametrize(
    ("claim_kind", "claim_id", "should_release"),
    [
        ("meeting", "meeting-status-errors", True),
        ("live_mic", "foreign-live-session", False),
    ],
)
async def test_meeting_capture_watchdog_fails_after_three_status_errors_and_releases_only_matching_claim(
    monkeypatch,
    failure,
    claim_kind,
    claim_id,
    should_release,
    registered_watchdog,
):
    meeting_id = "meeting-status-errors"
    capture_id = "capture-status-errors"
    transitions = []
    events = []
    shell_calls = []
    released = []
    prewarm_resumes = []

    class Store(_RecordingState):
        def get(self, _meeting_id):
            return {
                "id": meeting_id,
                "state": "recording",
                "captureMetadata": {"captureId": capture_id},
            }

        def transition(self, changed_id, state, **kwargs):
            transitions.append((changed_id, state, kwargs))
            return {"id": changed_id, "state": state, **kwargs}

    class Recorder:
        def __init__(self):
            self.stop_count = 0

        @staticmethod
        def snapshot():
            return {"system": {"errorCode": ""}}

        def stop(self, **_kwargs):
            self.stop_count += 1
            return {"system": {"errorCode": ""}}

    class Live:
        def __init__(self):
            self.stop_count = 0

        async def stop(self):
            self.stop_count += 1

    async def no_wait(_seconds):
        return None

    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_store = Store()
    recorder = Recorder()
    live = Live()
    controller._meeting_recorders = {meeting_id: recorder}
    controller._meeting_live_transcribers = {meeting_id: live}
    claim = _test_audio_claim(claim_kind, claim_id)
    controller._persistent_audio_claim = claim
    controller._resume_idle_mic_prewarm_after_meeting = lambda: prewarm_resumes.append(True)
    controller.broadcast = lambda payload: _append_event(events, payload)
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        if command == "audioMeetingStatus":
            if failure == "transportError":
                return {"success": False, "errorCode": "transportError", "payload": {}}
            raise OSError("private IPC transport failed")
        assert command == "audioMeetingStop"
        return {"success": True, "payload": {"stopped": True}}

    async def release_audio(changed_controller, released_claim):
        assert changed_controller is controller
        released.append(released_claim)
        if changed_controller._persistent_audio_claim is released_claim:
            changed_controller._persistent_audio_claim = None
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    if registered_watchdog:
        controller._loop = asyncio.get_running_loop()
        controller._meeting_capture_watchdogs = {}
        controller.start_meeting_capture_watchdog(meeting_id, capture_id)
        watchdog = controller._meeting_capture_watchdogs[meeting_id]
        # Capture cleanup stops its registered watchdog. Its cancellation must
        # not strand the native-audio claim after the recorder has stopped.
        await asyncio.wait_for(asyncio.gather(watchdog, return_exceptions=True), timeout=5)
    else:
        await web_api.ScriberWebController._meeting_capture_watchdog(
            controller,
            meeting_id,
            capture_id,
        )

    assert [command for command, _payload in shell_calls] == [
        "audioMeetingStatus",
        "audioMeetingStatus",
        "audioMeetingStatus",
        "audioMeetingStop",
    ]
    assert transitions == [
        (
            meeting_id,
            "interrupted",
            {
                "error_code": "meeting_capture_status_unavailable",
                "error_message": (
                    "A meeting audio source stopped unexpectedly. The durable audio recorded so far was preserved."
                ),
                "capture_metadata": {
                    "captureId": capture_id,
                    "persistence": {"system": {"errorCode": ""}},
                },
            },
        )
    ]
    assert recorder.stop_count == 1
    assert live.stop_count == 1
    assert prewarm_resumes == [True]
    assert events[-1]["type"] == "meeting_state"
    assert web_api._meeting_capture_ownership_registry(controller) == {}
    if should_release:
        assert released == [claim]
        assert controller._persistent_audio_claim is None
    else:
        assert released == []
        assert controller._persistent_audio_claim is claim


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claim_kind", "claim_id"),
    [
        ("meeting", "meeting-reader-timeout"),
        ("live_mic", "foreign-live-session"),
    ],
)
async def test_meeting_capture_watchdog_retains_every_claim_until_reader_join(
    monkeypatch,
    claim_kind,
    claim_id,
):
    meeting_id = "meeting-reader-timeout"
    capture_id = "capture-reader-timeout"
    transitions = []
    events = []
    released = []
    timeline = []

    class Store(_RecordingState):
        def get(self, _meeting_id):
            return {
                "id": meeting_id,
                "state": "recording",
                "captureMetadata": {"captureId": capture_id},
            }

        def transition(self, changed_id, state, **kwargs):
            transitions.append((changed_id, state, kwargs))
            return {"id": changed_id, "state": state, **kwargs}

    class Recorder:
        def __init__(self):
            self.timed_out = False
            self.expected_disconnect = False

        def prepare_for_expected_disconnect(self):
            self.expected_disconnect = True

        def snapshot(self):
            return {
                "microphone": {
                    "chunks": 1,
                    "errorCode": "reader_stop_timeout" if self.timed_out else "",
                }
            }

        def stop(self, **_kwargs):
            timeline.append("recorder_stop")
            self.timed_out = True
            raise RuntimeError("Meeting audio reader did not stop before the timeout.")

    class Live:
        def __init__(self):
            self.stop_count = 0

        async def stop(self):
            self.stop_count += 1

    async def no_wait(_seconds):
        return None

    store = Store()
    recorder = Recorder()
    live = Live()
    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_store = store
    controller._meeting_recorders = {meeting_id: recorder}
    controller._meeting_live_transcribers = {meeting_id: live}
    claim = _test_audio_claim(claim_kind, claim_id)
    controller._persistent_audio_claim = claim
    controller._resume_idle_mic_prewarm_after_meeting = lambda: None
    controller.broadcast = lambda payload: _append_event(events, payload)
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    def shell_call(command, payload, **_kwargs):
        assert payload == {"meetingId": meeting_id, "captureId": capture_id}
        if command == "audioMeetingStatus":
            timeline.append("native_status")
            return {
                "success": False,
                "errorCode": "meeting_capture_inactive",
                "payload": {"reason": "meeting_capture_inactive"},
            }
        assert command == "audioMeetingStop"
        timeline.append("native_stop")
        return {"success": True, "payload": {"stopped": True}}

    async def release_audio(changed_controller, released_claim):
        assert changed_controller is controller
        assert transitions[-1][1] in {"capture_failed", "interrupted"}
        released.append(released_claim)
        if changed_controller._persistent_audio_claim is released_claim:
            changed_controller._persistent_audio_claim = None
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    await web_api.ScriberWebController._meeting_capture_watchdog(
        controller,
        meeting_id,
        capture_id,
    )

    assert timeline == ["native_status", "native_stop", "recorder_stop"]
    assert transitions == []
    assert controller._meeting_recorders == {meeting_id: recorder}
    assert recorder.expected_disconnect is True
    assert live.stop_count == 0
    assert events == []
    assert released == []
    assert controller._persistent_audio_claim is claim


@pytest.mark.asyncio
async def test_meeting_capture_watchdog_retains_claim_when_native_stop_is_unconfirmed(
    monkeypatch,
):
    meeting_id = "meeting-unconfirmed-watchdog-stop"
    capture_id = "capture-unconfirmed-watchdog-stop"
    transitions = []
    released = []
    prewarm_resumes = []
    events = []

    class Store(_RecordingState):
        @staticmethod
        def get(_meeting_id):
            return {
                "id": meeting_id,
                "state": "recording",
                "captureMetadata": {"captureId": capture_id},
            }

        @staticmethod
        def transition(*args, **kwargs):
            transitions.append((args, kwargs))
            raise AssertionError("unconfirmed producer stop must not persist terminal state")

    class Recorder:
        stop_count = 0

        @staticmethod
        def snapshot():
            return {"system": {"errorCode": "reader_failed"}}

        def stop(self, **_kwargs):
            self.stop_count += 1
            raise AssertionError("reader must not join before producer stop is confirmed")

    class Live:
        stop_count = 0

        async def stop(self):
            self.stop_count += 1

    async def no_wait(_seconds):
        return None

    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_store = Store()
    recorder = Recorder()
    live = Live()
    controller._meeting_recorders = {meeting_id: recorder}
    controller._meeting_live_transcribers = {meeting_id: live}
    claim = _test_audio_claim("meeting", meeting_id)
    controller._persistent_audio_claim = claim
    controller._resume_idle_mic_prewarm_after_meeting = lambda: prewarm_resumes.append(True)
    controller.broadcast = lambda payload: _append_event(events, payload)
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStatus":
            return {
                "success": False,
                "errorCode": "meeting_capture_inactive",
                "payload": {"reason": "meeting_capture_inactive"},
            }
        assert command == "audioMeetingStop"
        return {"success": False, "errorCode": "meeting_capture_stop_failed"}

    async def release_audio(*args):
        released.append(args)
        raise AssertionError("unconfirmed producer stop must retain admission")

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    await web_api.ScriberWebController._meeting_capture_watchdog(
        controller,
        meeting_id,
        capture_id,
    )

    ownership = web_api._meeting_capture_ownership_registry(controller)[meeting_id]
    assert ownership.native_capture_started is True
    assert ownership.recorder is recorder
    assert recorder.stop_count == 0
    assert live.stop_count == 0
    assert transitions == []
    assert released == []
    assert controller._persistent_audio_claim is claim
    assert prewarm_resumes == []
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reread_state", "reread_capture_id"),
    [
        ("paused", "capture-watchdog-race"),
        ("recording", "capture-replacement"),
    ],
)
async def test_meeting_capture_watchdog_aborts_stale_status_failure_after_locked_reread(
    monkeypatch,
    reread_state,
    reread_capture_id,
):
    meeting_id = "meeting-watchdog-race"
    capture_id = "capture-watchdog-race"
    released = []
    shell_calls = []
    prewarm_resumes = []

    class Store:
        def __init__(self):
            self.get_count = 0
            self.transitions = []

        def state(self, _meeting_id):
            self.get_count += 1
            return "recording"

        def get(self, _meeting_id):
            self.get_count += 1
            return {
                "id": meeting_id,
                "state": reread_state,
                "captureMetadata": {"captureId": reread_capture_id},
            }

        def transition(self, changed_id, state, **kwargs):
            self.transitions.append((changed_id, state, kwargs))
            return {"id": changed_id, "state": state, **kwargs}

    class Recorder:
        def __init__(self):
            self.stop_count = 0

        @staticmethod
        def snapshot():
            return {"system": {"errorCode": ""}}

        def stop(self):
            self.stop_count += 1
            return {"system": {"errorCode": ""}}

    async def no_wait(_seconds):
        return None

    store = Store()
    recorder = Recorder()
    controller = object.__new__(web_api.ScriberWebController)
    controller._shutting_down = False
    controller._meeting_store = store
    controller._meeting_recorders = {meeting_id: recorder}
    controller._meeting_live_transcribers = {}
    claim = _test_audio_claim("meeting", meeting_id)
    controller._persistent_audio_claim = claim
    controller._resume_idle_mic_prewarm_after_meeting = lambda: prewarm_resumes.append(True)

    async def unexpected_broadcast(_payload):
        raise AssertionError("stale watchdog observation must not broadcast")

    controller.broadcast = unexpected_broadcast
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        assert command == "audioMeetingStatus"
        raise OSError("private IPC transport failed")

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    await web_api.ScriberWebController._meeting_capture_watchdog(
        controller,
        meeting_id,
        capture_id,
    )

    assert store.get_count == 4
    assert [command for command, _payload in shell_calls] == [
        "audioMeetingStatus",
        "audioMeetingStatus",
        "audioMeetingStatus",
    ]
    assert store.transitions == []
    assert recorder.stop_count == 0
    assert controller._meeting_recorders == {meeting_id: recorder}
    assert released == []
    assert controller._persistent_audio_claim is claim
    assert prewarm_resumes == []


async def _append_event(items, value):
    items.append(value)


class FakeController:
    def __init__(self, store):
        self._detached_task_supervisor = web_api.AsyncTaskSupervisor(owner="test meeting controller")
        self._meeting_store = store
        self._meeting_recorders = {}
        self._meeting_live_transcribers = {}
        self._is_listening = False
        self._is_stopping = False
        self._meeting_device_test_active = False
        self.events = []
        self.scheduled = []
        self.analysis_scheduled = []
        self.capture_watchdogs = {}
        self.prewarm_paused = False

    async def broadcast(self, payload):
        self.events.append(payload)

    async def start_meeting_capture(self, command):
        return await web_api.ScriberWebController.start_meeting_capture(self, command)

    async def pause_meeting_capture(self, meeting_id):
        return await web_api.ScriberWebController.pause_meeting_capture(self, meeting_id)

    async def resume_meeting_capture(self, meeting_id):
        return await web_api.ScriberWebController.resume_meeting_capture(self, meeting_id)

    async def stop_meeting_capture(self, meeting_id):
        return await web_api.ScriberWebController.stop_meeting_capture(self, meeting_id)

    async def reprocess_meeting(self, meeting_id, command):
        return await web_api.ScriberWebController.reprocess_meeting(self, meeting_id, command)

    async def retry_meeting_finalization(self, meeting_id, command):
        return await web_api.ScriberWebController.retry_meeting_finalization(
            self,
            meeting_id,
            command,
        )

    async def analyze_meeting_again(self, meeting_id):
        return await web_api.ScriberWebController.analyze_meeting_again(self, meeting_id)

    async def list_meetings(self, query):
        return await web_api.ScriberWebController.list_meetings(self, query)

    async def meeting_detail(self, meeting_id, query):
        return await web_api.ScriberWebController.meeting_detail(self, meeting_id, query)

    async def discard_meeting(self, meeting_id):
        return await web_api.ScriberWebController.discard_meeting(self, meeting_id)

    async def get_meeting_capabilities(self):
        return await web_api.ScriberWebController.get_meeting_capabilities(self)

    async def list_meeting_audio_devices(self):
        return await web_api.ScriberWebController.list_meeting_audio_devices(self)

    async def run_meeting_device_test(self, command):
        return await web_api.ScriberWebController.run_meeting_device_test(self, command)

    _meeting_discard_workspace_path = staticmethod(web_api.ScriberWebController._meeting_discard_workspace_path)

    async def _settle_discarded_meeting_workspace(self, meeting_id, *, meeting_root):
        return await web_api.ScriberWebController._settle_discarded_meeting_workspace(
            self,
            meeting_id,
            meeting_root=meeting_root,
        )

    def _reserve_meeting_processing(self, meeting_id, schedule):
        return web_api.ScriberWebController._reserve_meeting_processing(
            self,
            meeting_id,
            schedule,
        )

    def schedule_meeting_finalization(self, meeting_id, **_kwargs):
        self.scheduled.append(meeting_id)
        return True

    def schedule_meeting_analysis(self, meeting_id, **_kwargs):
        self.analysis_scheduled.append(meeting_id)
        return True

    def start_meeting_capture_watchdog(self, meeting_id, capture_id):
        self.capture_watchdogs[meeting_id] = capture_id

    def stop_meeting_capture_watchdog(self, meeting_id):
        self.capture_watchdogs.pop(meeting_id, None)

    async def _pause_idle_mic_prewarm_for_meeting(self):
        self.prewarm_paused = True

    def _resume_idle_mic_prewarm_after_meeting(self):
        self.prewarm_paused = False

    async def start_meeting_live_transcription(self, meeting, **_kwargs):
        live = FakeLiveTranscriber()
        self._meeting_live_transcribers[meeting["id"]] = live
        return live


@pytest.mark.asyncio
async def test_device_test_renews_and_retains_lease_when_native_stop_is_unconfirmed(
    monkeypatch,
    tmp_path,
    request,
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "device-test-retained-lease.db")
    request.addfinalizer(database._close_all_connections)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    claim = object()
    released = []
    acquired = {}
    stop_calls = 0

    async def claim_audio(_controller, **kwargs):
        acquired.update(kwargs)
        return claim

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    def shell_call(command, _payload, **_kwargs):
        nonlocal stop_calls
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": {
                    "captureId": "device-test-capture",
                    "aecActive": True,
                    "sources": [],
                },
            }
        assert command == "audioMeetingStop"
        stop_calls += 1
        return {"success": False, "errorCode": "transportError", "payload": {}}

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "MeetingDeviceLevelProbe", FakeDeviceProbe)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/device-test")

    request = _DirectRequest(app, payload={"durationMs": 500})
    request.can_read_body = True
    response = await handler(request)

    assert response.status == 503
    assert acquired["heartbeat"] is True
    assert callable(acquired["loss_handler"])
    assert stop_calls == 2
    assert released == []
    assert controller._meeting_device_test_active is True
    assert controller.prewarm_paused is True


@pytest.mark.asyncio
async def test_cancelled_device_test_waits_for_late_native_start_then_stops_before_release(
    monkeypatch, tmp_path, request
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "late-device-start.db")
    request.addfinalizer(database._close_all_connections)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    start_entered = threading.Event()
    finish_start = threading.Event()
    timeline: list[str] = []
    controller = FakeController(store)
    claim = object()
    release_entered = asyncio.Event()
    finish_release = asyncio.Event()

    async def claim_audio(_controller, **_kwargs):
        return claim

    async def release_audio(_controller, released_claim):
        assert released_claim is claim
        release_entered.set()
        await finish_release.wait()
        timeline.append("lease_release")
        return True

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            start_entered.set()
            assert finish_start.wait(timeout=15.0)
            timeline.append("start_return")
            return {
                "success": True,
                "payload": {"captureId": "late-device-capture", "sources": []},
            }
        assert command == "audioMeetingStop"
        timeline.append("native_stop")
        return {"success": True, "payload": {"stopped": True}}

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "MeetingDeviceLevelProbe", FakeDeviceProbe)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/device-test")
    request = _DirectRequest(app, payload={"durationMs": 500})
    request.can_read_body = True

    task = asyncio.create_task(handler(request))
    assert await asyncio.to_thread(start_entered.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False
    finish_start.set()

    await asyncio.wait_for(release_entered.wait(), timeout=5.0)
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False
    finish_release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert timeline == ["start_return", "native_stop", "lease_release"]
    assert controller._meeting_device_test_active is False
    assert controller.prewarm_paused is False


@pytest.mark.asyncio
async def test_device_test_loss_during_native_start_stops_capture_and_cannot_return_success(
    monkeypatch, tmp_path, request
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "device-start-loss.db")
    request.addfinalizer(database._close_all_connections)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    start_entered = threading.Event()
    finish_start = threading.Event()
    timeline: list[str] = []
    captured = {}
    controller = FakeController(store)
    claim = object()

    async def claim_audio(_controller, **kwargs):
        captured.update(kwargs)
        return claim

    async def release_audio(_controller, released_claim):
        assert released_claim is claim
        timeline.append("lease_release")
        return True

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            start_entered.set()
            assert finish_start.wait(timeout=15.0)
            timeline.append("start_return")
            return {
                "success": True,
                "payload": {"captureId": "lost-device-capture", "sources": []},
            }
        assert command == "audioMeetingStop"
        timeline.append("native_stop")
        return {"success": True, "payload": {"stopped": True}}

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "MeetingDeviceLevelProbe", FakeDeviceProbe)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/device-test")
    request = _DirectRequest(app, payload={"durationMs": 500})
    request.can_read_body = True

    request_task = asyncio.create_task(handler(request))
    assert await asyncio.to_thread(start_entered.wait, 5.0)
    loss_task = asyncio.create_task(captured["loss_handler"](claim, "superseded"))
    await asyncio.sleep(0)
    assert loss_task.done() is False
    finish_start.set()

    response = await asyncio.wait_for(request_task, timeout=5.0)
    await asyncio.wait_for(loss_task, timeout=5.0)

    assert response.status == 503
    assert timeline == ["start_return", "native_stop", "lease_release"]
    assert controller._meeting_device_test_active is False
    assert controller.prewarm_paused is False


@pytest.mark.asyncio
async def test_meeting_lease_loss_stops_native_and_persists_before_admission_release(monkeypatch):
    timeline: list[str] = []
    meeting_id = "meeting-loss-order"

    class AdmissionStore:
        def acquire(self, **kwargs):
            return web_api.AudioAdmissionClaim(
                owner_kind=kwargs["owner_kind"],
                owner_id=kwargs["owner_id"],
                controller_id=kwargs["controller_id"],
                state_version=1,
                lease_expires_at="2099-01-01T00:00:00Z",
                updated_at="2026-08-14T00:00:00Z",
            )

        def release(self, _claim):
            timeline.append("admission_release")
            return True

    class CaptureStore:
        state = "recording"

        def get(self, _meeting_id):
            return {
                "id": meeting_id,
                "state": self.state,
                "captureMetadata": {"captureId": "capture-loss-order"},
            }

        def transition(self, _meeting_id, state, **kwargs):
            timeline.append("meeting_persist")
            self.state = state
            return {"id": meeting_id, "state": state, **kwargs}

    class Recorder:
        def prepare_for_expected_disconnect(self):
            timeline.append("prepare_disconnect")

        def stop(self, *, expected_disconnect):
            assert expected_disconnect is True
            timeline.append("recorder_persist")
            return {"microphone": {"chunks": 1}}

    async def broadcast(_payload):
        timeline.append("broadcast")

    controller = SimpleNamespace(
        _audio_admission_store=AdmissionStore(),
        _audio_controller_id="controller-loss-order",
        _persistent_audio_claim=None,
        _shutting_down=False,
        _meeting_store=CaptureStore(),
        _meeting_recorders={},
        _meeting_live_transcribers={},
        stop_meeting_capture_watchdog=lambda _meeting_id: timeline.append("watchdog_stop"),
        clear_meeting_audio_level_state=lambda _meeting_id: None,
        _resume_idle_mic_prewarm_after_meeting=lambda: timeline.append("prewarm_resume"),
        broadcast=broadcast,
    )
    recorder = Recorder()
    ownership = web_api._MeetingCaptureOwnership(
        failure_state="capture_failed",
        meeting_id=meeting_id,
        capture_id="capture-loss-order",
        native_capture_started=True,
        recorder=recorder,
        resume_prewarm=True,
    )
    controller._meeting_recorders[meeting_id] = recorder

    def shell_call(command, _payload, **_kwargs):
        assert command == "audioMeetingStop"
        timeline.append("native_stop")
        return {"success": True, "payload": {"stopped": True}}

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    owner = web_api._audio_admission_owner(controller)
    claim = await owner.acquire(
        owner_kind="meeting",
        owner_id=meeting_id,
        heartbeat=False,
        loss_handler=web_api._meeting_audio_loss_handler(controller, ownership),
    )

    await owner.note_loss(claim, reason="superseded")

    assert timeline.index("native_stop") < timeline.index("recorder_persist")
    assert timeline.index("recorder_persist") < timeline.index("meeting_persist")
    assert timeline.index("meeting_persist") < timeline.index("admission_release")
    assert controller._persistent_audio_claim is None


@pytest.mark.asyncio
async def test_meeting_lease_loss_retains_admission_when_native_stop_is_unconfirmed(monkeypatch):
    meeting_id = "meeting-loss-unconfirmed"
    releases = []
    stop_calls = 0

    class AdmissionStore:
        def acquire(self, **kwargs):
            return web_api.AudioAdmissionClaim(
                owner_kind=kwargs["owner_kind"],
                owner_id=kwargs["owner_id"],
                controller_id=kwargs["controller_id"],
                state_version=1,
                lease_expires_at="2099-01-01T00:00:00Z",
                updated_at="2026-08-14T00:00:00Z",
            )

        def release(self, claim):
            releases.append(claim)
            return True

    class CaptureStore:
        def get(self, _meeting_id):
            return {
                "id": meeting_id,
                "state": "recording",
                "captureMetadata": {"captureId": "capture-unconfirmed"},
            }

        def transition(self, *_args, **_kwargs):
            raise AssertionError("unconfirmed native producer must block persistence cleanup")

    class Recorder:
        @staticmethod
        def prepare_for_expected_disconnect():
            return None

        def stop(self, **_kwargs):
            raise AssertionError("recorder must not stop before native stop confirmation")

    async def broadcast(_payload):
        return None

    controller = SimpleNamespace(
        _audio_admission_store=AdmissionStore(),
        _audio_controller_id="controller-loss-unconfirmed",
        _persistent_audio_claim=None,
        _shutting_down=False,
        _meeting_store=CaptureStore(),
        _meeting_recorders={},
        _meeting_live_transcribers={},
        stop_meeting_capture_watchdog=lambda _meeting_id: None,
        clear_meeting_audio_level_state=lambda _meeting_id: None,
        _resume_idle_mic_prewarm_after_meeting=lambda: None,
        broadcast=broadcast,
    )
    recorder = Recorder()
    ownership = web_api._MeetingCaptureOwnership(
        failure_state="capture_failed",
        meeting_id=meeting_id,
        capture_id="capture-unconfirmed",
        native_capture_started=True,
        recorder=recorder,
        resume_prewarm=True,
    )

    def shell_call(command, _payload, **_kwargs):
        nonlocal stop_calls
        assert command == "audioMeetingStop"
        stop_calls += 1
        return {"success": False, "errorCode": "transportError", "payload": {}}

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    owner = web_api._audio_admission_owner(controller)
    owner.loss_retry_seconds = 0
    claim = await owner.acquire(
        owner_kind="meeting",
        owner_id=meeting_id,
        heartbeat=False,
        loss_handler=web_api._meeting_audio_loss_handler(controller, ownership),
    )

    with pytest.raises(web_api._MeetingCaptureCleanupIncomplete):
        await owner.note_loss(claim, reason="superseded")

    assert stop_calls == owner.loss_retry_attempts
    assert releases == []
    assert controller._persistent_audio_claim == claim
    assert ownership.native_capture_started is True


class _DirectRequest:
    def __init__(self, app, *, payload=None, meeting_id=""):
        self.app = app
        self.match_info = {"id": meeting_id} if meeting_id else {}
        self._payload = payload or {}
        self.query = {}

    async def json(self):
        return self._payload


def _route_handler(app, method, canonical):
    for route in app.router.routes():
        if route.method == method and route.resource.canonical == canonical:
            return route.handler
    raise AssertionError(f"Route not found: {method} {canonical}")


@pytest.mark.asyncio
async def test_meeting_list_limit_one_still_returns_the_independent_active_meeting():
    captured = {}
    active = {"id": "active-meeting", "state": "recording"}

    class Store:
        @staticmethod
        def list(*, limit, offset):
            captured.update(limit=limit, offset=offset)
            return {"items": [], "total": 42, "limit": limit, "offset": offset}

        @staticmethod
        def active():
            return active

    controller = object.__new__(web_api.ScriberWebController)
    controller._meeting_store = Store()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "GET", "/api/meetings")
    request = _DirectRequest(app)
    request.query = {"limit": "1", "offset": "0"}

    response = await handler(request)
    payload = json.loads(response.body)

    assert response.status == 200
    assert captured == {"limit": 1, "offset": 0}
    assert payload["items"] == []
    assert payload["activeMeeting"] == active


@pytest.mark.asyncio
async def test_speaker_attendee_confirmation_resolves_opaque_id_from_frozen_snapshot():
    captured = {}

    class Store:
        @staticmethod
        def detail(meeting_id):
            assert meeting_id == "meeting-participants"
            return {
                "captureMetadata": {
                    "calendarEvent": {
                        "organizer": None,
                        "participants": [
                            {
                                "participantId": "opaque-participant",
                                "name": "Márta Example",
                                "address": "marta@example.com",
                                "type": "required",
                                "response": "accepted",
                            }
                        ],
                        "currentUser": None,
                    }
                },
                "speakers": [],
                "segments": [],
            }

        @staticmethod
        def assign_speaker_participant(meeting_id, speaker_id, participant, *, source):
            captured.update(
                meeting_id=meeting_id,
                speaker_id=speaker_id,
                participant=participant,
                source=source,
            )
            return {
                "speakerId": speaker_id,
                "confirmedAttendee": {
                    "name": participant["name"],
                    "address": participant["address"],
                },
            }

    controller = SimpleNamespace(_meeting_store=Store())
    app = web_api.create_app(controller)
    handler = _route_handler(app, "PATCH", "/api/meetings/{id}/speakers/{speakerId}/attendee")
    request = _DirectRequest(
        app,
        meeting_id="meeting-participants",
        payload={
            "participantId": "opaque-participant",
            "confirmed": True,
            "suggestionSource": "llm",
            # These untrusted values are ignored; the cache snapshot wins.
            "name": "Attacker",
            "address": "attacker@example.net",
        },
    )
    request.match_info["speakerId"] = "speaker-1"
    response = await handler(request)
    payload = json.loads(response.body)

    assert response.status == 200
    assert captured == {
        "meeting_id": "meeting-participants",
        "speaker_id": "speaker-1",
        "participant": {
            "participantId": "opaque-participant",
            "name": "Márta Example",
            "address": "marta@example.com",
            "type": "required",
            "response": "accepted",
            "isCurrentUser": False,
        },
        "source": "llm",
    }
    assert payload["assignment"]["confirmedAttendee"]["participantId"] == "opaque-participant"


@pytest.mark.asyncio
async def test_speaker_attendee_confirmation_rejects_unknown_opaque_id():
    class Store:
        @staticmethod
        def detail(_meeting_id):
            return {
                "captureMetadata": {"calendarEvent": {"participants": []}},
                "speakers": [],
                "segments": [],
            }

    app = web_api.create_app(SimpleNamespace(_meeting_store=Store()))
    handler = _route_handler(app, "PATCH", "/api/meetings/{id}/speakers/{speakerId}/attendee")
    request = _DirectRequest(
        app,
        meeting_id="meeting-participants",
        payload={"participantId": "unknown", "confirmed": True},
    )
    request.match_info["speakerId"] = "speaker-1"
    response = await handler(request)
    assert response.status == 409


@pytest.mark.asyncio
async def test_speaker_assignment_accepts_meeting_local_free_name_without_calendar():
    captured = {}

    class Store:
        @staticmethod
        def assign_speaker_display_name(meeting_id, speaker_id, display_name):
            captured.update(
                meeting_id=meeting_id,
                speaker_id=speaker_id,
                display_name=display_name,
            )
            return {
                "speakerId": speaker_id,
                "displayName": "Project room",
                "confirmedAttendee": None,
                "customDisplayName": "Project room",
                "source": "custom_name",
                "confirmedAt": "2026-07-15T12:00:00Z",
            }

    app = web_api.create_app(SimpleNamespace(_meeting_store=Store()))
    handler = _route_handler(app, "PATCH", "/api/meetings/{id}/speakers/{speakerId}/attendee")
    request = _DirectRequest(
        app,
        meeting_id="meeting-without-calendar",
        payload={"displayName": "  Project   room  ", "confirmed": True},
    )
    request.match_info["speakerId"] = "speaker-1"

    response = await handler(request)
    payload = json.loads(response.body)

    assert response.status == 200
    assert captured == {
        "meeting_id": "meeting-without-calendar",
        "speaker_id": "speaker-1",
        "display_name": "  Project   room  ",
    }
    assert payload["assignment"]["customDisplayName"] == "Project room"
    assert payload["assignment"]["confirmedAttendee"] is None


@pytest.mark.asyncio
async def test_speaker_assignment_rejects_ambiguous_participant_and_free_name():
    app = web_api.create_app(SimpleNamespace(_meeting_store=SimpleNamespace()))
    handler = _route_handler(app, "PATCH", "/api/meetings/{id}/speakers/{speakerId}/attendee")
    request = _DirectRequest(
        app,
        meeting_id="meeting-1",
        payload={
            "participantId": "participant-1",
            "displayName": "Another name",
            "confirmed": True,
        },
    )
    request.match_info["speakerId"] = "speaker-1"

    response = await handler(request)

    assert response.status == 400


@pytest.mark.asyncio
async def test_legacy_calendar_snapshot_gets_opaque_id_that_patch_can_confirm():
    captured = {}
    legacy_event = {
        "id": "legacy-graph-event",
        "organizer": {
            "name": "Owner",
            "address": "owner@example.com",
        },
        "participants": [
            {
                "name": "Legacy Participant",
                "address": "legacy@example.com",
                "type": "required",
                "response": "accepted",
            }
        ],
    }

    class Store:
        @staticmethod
        def detail(_meeting_id):
            return {
                "captureMetadata": {"calendarEvent": legacy_event},
                "speakers": [
                    {
                        "id": "speaker-legacy",
                        "label": "Speaker 1",
                        "displayName": "Speaker 1",
                        "sourceHint": "system",
                    }
                ],
                "segments": [],
                "analysisModel": "gpt-5-mini",
            }

        @staticmethod
        def speaker_profiles():
            return []

        @staticmethod
        def assign_speaker_participant(meeting_id, speaker_id, participant, *, source):
            captured.update(
                meeting_id=meeting_id,
                speaker_id=speaker_id,
                participant=participant,
                source=source,
            )
            return {"speakerId": speaker_id}

    app = web_api.create_app(SimpleNamespace(_meeting_store=Store()))
    get_handler = _route_handler(app, "GET", "/api/meetings/{id}/speaker-assignments")
    get_response = await get_handler(_DirectRequest(app, meeting_id="meeting-legacy"))
    get_payload = json.loads(get_response.body)
    participant_id = get_payload["calendarEvent"]["participants"][0]["participantId"]

    assert get_response.status == 200
    assert re.fullmatch(r"[0-9a-f]{20}", participant_id)
    assert participant_id != "legacy@example.com"

    patch_handler = _route_handler(app, "PATCH", "/api/meetings/{id}/speakers/{speakerId}/attendee")
    patch_request = _DirectRequest(
        app,
        meeting_id="meeting-legacy",
        payload={"participantId": participant_id, "confirmed": True},
    )
    patch_request.match_info["speakerId"] = "speaker-legacy"
    patch_response = await patch_handler(patch_request)

    assert patch_response.status == 200
    assert captured["participant"]["participantId"] == participant_id
    assert captured["participant"]["address"] == "legacy@example.com"
    assert captured["source"] == "manual"


@pytest.mark.asyncio
async def test_meeting_audio_devices_falls_back_to_three_redacted_pycaw_captures(
    monkeypatch,
):
    app = web_api.create_app(object.__new__(web_api.ScriberWebController))
    handler = _route_handler(app, "GET", "/api/meetings/audio-devices")
    raw_ids = [f"private-native-endpoint-{index}" for index in range(3)]
    fallback = [
        {
            "endpointId": raw_id,
            "endpointIdHash": hashlib.sha256(raw_id.encode()).hexdigest()[:16],
            "friendlyName": label,
            "flow": "capture",
            "isDefault": index == 1,
        }
        for index, (raw_id, label) in enumerate(
            zip(
                raw_ids,
                ("Jabra Engage 75", "Insta360 Link", "Realtek Array"),
                strict=True,
            )
        )
    ]

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "call_shell_ipc",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("private pipe path")),
    )
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        lambda: fallback,
    )

    response = await handler(_DirectRequest(app))
    payload = json.loads(response.body)

    assert response.status == 200
    assert payload["available"] is True
    assert payload["source"] == "pycaw-fallback"
    assert payload["partial"] is True
    assert payload["reason"] == "shellIpcRequestFailed"
    assert payload["render"] == []
    assert [entry["friendlyName"] for entry in payload["capture"]] == [
        "Jabra Engage 75",
        "Insta360 Link",
        "Realtek Array",
    ]
    serialized = json.dumps(payload)
    assert all(raw_id not in serialized for raw_id in raw_ids)
    assert "private pipe path" not in serialized


@pytest.mark.asyncio
async def test_meeting_audio_devices_does_not_offer_native_selection_without_shell_ipc(
    monkeypatch,
):
    app = web_api.create_app(object.__new__(web_api.ScriberWebController))
    handler = _route_handler(app, "GET", "/api/meetings/audio-devices")
    fallback_called = False

    def fallback_inventory():
        nonlocal fallback_called
        fallback_called = True
        return []

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: False)
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        fallback_inventory,
    )

    response = await handler(_DirectRequest(app))
    payload = json.loads(response.body)

    assert response.status == 200
    assert payload == {
        "apiVersion": web_api.REST_API_VERSION,
        "available": False,
        "capture": [],
        "render": [],
        "source": "unavailable",
        "partial": True,
        "reason": "shellIpcUnavailable",
    }
    assert fallback_called is False


@pytest.mark.asyncio
async def test_meeting_audio_devices_fills_empty_rust_capture_and_keeps_render(
    monkeypatch,
):
    app = web_api.create_app(object.__new__(web_api.ScriberWebController))
    handler = _route_handler(app, "GET", "/api/meetings/audio-devices")
    microphone_hash = "a" * 16
    render_hash = "b" * 16

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "call_shell_ipc",
        lambda *_args, **_kwargs: {
            "success": True,
            "payload": {
                "available": True,
                "endpoints": [
                    {
                        "endpointIdHash": render_hash,
                        "friendlyName": "Desk Speakers",
                        "flow": "render",
                        "isDefault": True,
                        "defaultRoles": ["console"],
                    }
                ],
            },
        },
    )
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        lambda: [
            {
                "endpointIdHash": microphone_hash,
                "friendlyName": "Fallback microphone",
                "flow": "capture",
                "isDefault": True,
            }
        ],
    )

    response = await handler(_DirectRequest(app))
    payload = json.loads(response.body)

    assert payload["available"] is True
    assert payload["source"] == "rust-wasapi+pycaw-fallback"
    assert payload["partial"] is True
    assert payload["reason"] == "captureInventoryEmpty"
    assert [entry["endpointIdHash"] for entry in payload["capture"]] == [microphone_hash]
    assert [entry["endpointIdHash"] for entry in payload["render"]] == [render_hash]


@pytest.mark.asyncio
async def test_meeting_detail_exposes_the_immutable_final_route_snapshot():
    class Store:
        @staticmethod
        def detail(meeting_id, *, revision):
            assert meeting_id == "meeting-route"
            assert revision == "canonical"
            return {"id": meeting_id}

    class Artifacts:
        @staticmethod
        def get_head(_meeting_id):
            return SimpleNamespace(artifact_id="artifact")

        @staticmethod
        def get_artifact(_artifact_id):
            return SimpleNamespace(attempt_id="attempt")

        @staticmethod
        def get_route_snapshot(_attempt_id):
            return SimpleNamespace(
                provider="soniox_async",
                model="stt-async-v5",
                transport="webm_opus_task_derivative",
                language="de",
                timestamp_mode="word_or_segment",
                diarization_mode="native_if_evidenced_else_local",
            )

    controller = object.__new__(web_api.ScriberWebController)
    controller._meeting_store = Store()
    controller._transcript_artifacts = Artifacts()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "GET", "/api/meetings/{id}")
    response = await handler(_DirectRequest(app, meeting_id="meeting-route"))
    payload = json.loads(response.body)

    assert payload["finalRoute"] == {
        "provider": "soniox_async",
        "model": "stt-async-v5",
        "transport": "webm_opus_task_derivative",
        "language": "de",
        "timestampMode": "word_or_segment",
        "diarizationMode": "native_if_evidenced_else_local",
    }


@pytest.mark.asyncio
async def test_meeting_detail_survives_unreadable_final_route_metadata():
    class Store:
        @staticmethod
        def detail(meeting_id, *, revision):
            return {"id": meeting_id, "revision": revision}

    class Artifacts:
        @staticmethod
        def get_head(_meeting_id):
            raise RuntimeError("corrupt artifact metadata")

    controller = object.__new__(web_api.ScriberWebController)
    controller._meeting_store = Store()
    controller._transcript_artifacts = Artifacts()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "GET", "/api/meetings/{id}")
    response = await handler(_DirectRequest(app, meeting_id="meeting-corrupt-route"))
    payload = json.loads(response.body)

    assert response.status == 200
    assert payload["id"] == "meeting-corrupt-route"
    assert payload["finalRoute"] is None


@pytest.mark.asyncio
async def test_meeting_title_patch_persists_and_broadcasts_the_updated_summary():
    calls = []

    class Store:
        @staticmethod
        def rename(meeting_id, title):
            calls.append((meeting_id, title))
            return {"id": meeting_id, "title": title.strip(), "state": "ready"}

    class Controller:
        _meeting_store = Store()

        @staticmethod
        async def broadcast(event):
            calls.append(event)

    app = web_api.create_app(Controller())
    handler = _route_handler(app, "PATCH", "/api/meetings/{id}")
    response = await handler(_DirectRequest(app, meeting_id="meeting-title", payload={"title": "Customer review"}))
    payload = json.loads(response.body)

    assert response.status == 200
    assert payload["title"] == "Customer review"
    assert calls[0] == ("meeting-title", "Customer review")
    assert calls[1]["type"] == "meeting_state"
    assert calls[1]["meeting"]["title"] == "Customer review"


@pytest.mark.asyncio
async def test_meeting_capabilities_reports_verified_five_hour_storage(monkeypatch):
    class Store:
        def active(self):
            return None

    class Controller:
        _meeting_store = Store()
        _is_listening = False
        _is_stopping = False

        async def get_meeting_capabilities(self):
            return await web_api.ScriberWebController.get_meeting_capabilities(self)

    class DiskUsage:
        free = 7 * 1024 * 1024 * 1024

    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api.shutil, "disk_usage", lambda _path: DiskUsage())
    app = web_api.create_app(Controller())
    handler = _route_handler(app, "GET", "/api/meetings/capabilities")

    response = await handler(_DirectRequest(app))
    payload = json.loads(response.body)

    assert payload["nativeMeetingCapture"] is True
    assert payload["longSession"] == {
        "targetDurationSeconds": 18_000,
        "checkpointIntervalSeconds": 30,
        "requiredFreeBytes": 6 * 1024 * 1024 * 1024,
        "availableFreeBytes": 7 * 1024 * 1024 * 1024,
        "estimatedCaptureSeconds": (5 * 1024 * 1024 * 1024) // (16_000 * 2 * 3),
        "storageReady": True,
    }


@pytest.mark.asyncio
async def test_meeting_profile_treats_missing_live_key_as_non_blocking_preview_warning(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "onnx_local")
    monkeypatch.setattr(web_api.Config, "get_api_key", lambda _provider: "")

    app = web_api.create_app(SimpleNamespace())
    handler = _route_handler(app, "GET", "/api/meeting-profiles")
    response = await handler(_DirectRequest(app))
    profile = json.loads(response.body)["profiles"][0]

    assert response.status == 200
    assert profile["finalProvider"] == "onnx_local"
    assert profile["available"] is True
    assert profile["unavailableReason"] == ""
    assert profile["livePreviewAvailable"] is False
    assert "Durable local recording" in profile["livePreviewWarning"]
    assert profile["name"] == "Live text + Local ONNX STT final"
    assert "Live captions are unavailable" in profile["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [False, True])
async def test_meeting_profile_and_picker_agree_about_local_cohere_availability(monkeypatch, installed):
    from src import cohere_model as cohere, onnx_stt

    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "final_only")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "onnx_local")
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", cohere.MODEL_ID)
    monkeypatch.setattr(web_api.Config, "get_api_key", lambda _provider: "")
    monkeypatch.setattr(onnx_stt, "is_onnx_available", lambda: True)
    lookups = []

    def downloaded(model):
        lookups.append(model)
        return installed

    monkeypatch.setattr(onnx_stt, "is_model_downloaded", downloaded)
    app = web_api.create_app(SimpleNamespace())
    handler = _route_handler(app, "GET", "/api/meeting-profiles")
    body = json.loads((await handler(_DirectRequest(app))).body)
    profile = body["profiles"][0]
    option = next(row for row in body["finalProviderOptions"] if row["id"] == "onnx_local")
    assert lookups == [cohere.MODEL_ID]
    assert profile["available"] is option["available"] is installed
    assert profile["unavailableReason"] == option["unavailableReason"] == ("" if installed else cohere.MISSING_ERROR)
    assert profile["stages"][1]["model"] == option["model"] == cohere.MODEL_ID
    assert not body["providerCapabilities"]["onnx_local"]["timestamps"]


@pytest.mark.asyncio
async def test_final_only_profile_disables_live_preview_and_reports_two_track_cost(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "final_only")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "soniox_async")
    monkeypatch.setattr(web_api.Config, "get_api_key", lambda _provider: "configured")

    app = web_api.create_app(SimpleNamespace())
    handler = _route_handler(app, "GET", "/api/meeting-profiles")
    response = await handler(_DirectRequest(app))
    profile = json.loads(response.body)["profiles"][0]

    assert response.status == 200
    assert profile["transcriptionMode"] == "final_only"
    assert profile["livePreviewAvailable"] is False
    assert profile["livePreviewWarning"] == ""
    assert profile["stages"][0]["provider"] == "Off"
    assert profile["costEstimate"]["audioTrackAssumption"] == 2
    assert profile["costEstimate"]["livePerMeetingHour"] == 0.0
    assert profile["costEstimate"]["finalPerMeetingHour"] == 0.2
    assert profile["costEstimate"]["singleTrackFinalPerAudioHour"] == 0.1
    assert profile["costEstimate"]["totalPerMeetingHour"] == 0.2


@pytest.mark.asyncio
async def test_live_and_final_profile_reports_both_soniox_passes(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "soniox_async")
    monkeypatch.setattr(web_api.Config, "get_api_key", lambda _provider: "configured")

    app = web_api.create_app(SimpleNamespace())
    handler = _route_handler(app, "GET", "/api/meeting-profiles")
    response = await handler(_DirectRequest(app))
    profile = json.loads(response.body)["profiles"][0]

    assert profile["transcriptionMode"] == "live_final"
    assert profile["costEstimate"]["livePerMeetingHour"] == 0.24
    assert profile["costEstimate"]["finalPerMeetingHour"] == 0.2
    assert profile["costEstimate"]["totalPerMeetingHour"] == 0.44


@pytest.mark.asyncio
async def test_openrouter_mai_meeting_profile_uses_shared_key_and_conservative_capabilities(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "final_only")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "openrouter_stt")
    monkeypatch.setattr(
        web_api.Config,
        "get_api_key",
        lambda provider: "shared-openrouter-key" if provider == "openrouter_stt" else "",
    )

    app = web_api.create_app(SimpleNamespace())
    handler = _route_handler(app, "GET", "/api/meeting-profiles")
    response = await handler(_DirectRequest(app))
    payload = json.loads(response.body)
    profile = payload["profiles"][0]
    capabilities = payload["providerCapabilities"]["openrouter_stt"]

    assert response.status == 200
    assert profile["available"] is True
    assert profile["finalProvider"] == "openrouter_stt"
    assert profile["stages"][1]["model"] == "microsoft/mai-transcribe-2.5"
    assert profile["costEstimate"]["singleTrackFinalPerAudioHour"] == 0.10
    assert profile["costEstimate"]["finalPerMeetingHour"] == 0.20
    assert capabilities["timestamps"] is False
    assert capabilities["batchDiarization"] is False
    assert capabilities["localDiarizationFallback"] is True
    assert capabilities["fiveHourSupported"] is False


def test_azure_mai_meeting_cost_uses_current_published_price_and_source():
    estimate = web_api._meeting_stt_cost_estimate("azure_mai", "final_only")

    assert estimate["singleTrackFinalPerAudioHour"] == 0.10
    assert estimate["finalPerMeetingHour"] == 0.20
    assert estimate["pricingUpdatedAt"] == "2026-12-04"
    assert "December 31, 2026" in estimate["assumption"]
    assert estimate["estimateKind"] == "published_hourly"
    assert estimate["sources"] == [
        {
            "label": "Microsoft MAI Transcribe pricing",
            "url": "https://microsoft.ai/models/mai-transcribe-2-5/",
        }
    ]


@pytest.mark.asyncio
async def test_final_only_mode_never_starts_a_live_preview_provider():
    class Controller:
        async def start_meeting_live_transcription(self, *_args, **_kwargs):
            raise AssertionError("final-only meetings must not open a live provider")

    live, degraded = await web_api._start_meeting_live_preview_best_effort(
        Controller(),
        {"id": "meeting-final-only", "transcriptionMode": "final_only"},
    )

    assert live is None
    assert degraded is False
    assert web_api._meeting_live_preview_metadata(
        {"transcriptionMode": "final_only"},
        degraded=False,
        error_code="live_stt_start_failed",
    ) == {
        "status": "disabled",
        "provider": "",
        "model": "",
        "errorCode": "",
    }


class TrackingRecorder:
    instances = []

    def __init__(self, *_args, **_kwargs):
        self.started = False
        self.start_count = 0
        self.stop_count = 0
        self.expected_disconnect = False
        self.on_pcm = _kwargs.get("on_pcm")
        type(self).instances.append(self)

    def start(self, _sources):
        self.started = True
        self.start_count += 1
        self.expected_disconnect = False

    def prepare_for_expected_disconnect(self):
        self.expected_disconnect = True

    def cancel_expected_disconnect(self):
        self.expected_disconnect = False

    def stop(self, **_kwargs):
        self.started = False
        self.stop_count += 1
        self.expected_disconnect = False
        return {"microphone": {"chunks": 1, "errorCode": ""}}


class TrackingLiveTranscriber(FakeLiveTranscriber):
    def __init__(self):
        self.stop_count = 0

    async def stop(self):
        self.stop_count += 1


def _recording_meeting_control_controller(monkeypatch, tmp_path, db_name):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / db_name)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title=f"Control {db_name}"))
    capture_id = f"capture-{meeting['id']}"
    meeting = store.transition(
        meeting["id"],
        "recording",
        capture_metadata={"captureId": capture_id},
    )
    controller = FakeController(store)
    recorder = TrackingRecorder()
    recorder.start(_valid_meeting_native_payload(capture_id)["sources"])
    controller._meeting_recorders[meeting["id"]] = recorder
    controller.start_meeting_capture_watchdog(meeting["id"], capture_id)
    return controller, store, meeting, recorder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"audioRetentionDays": "nope"},
        {"aecEnabled": "false"},
        {"voiceLibraryEnabled": 1},
        {"analysisModel": "muse-spark-1.3-contributor"},
        {"processId": 1234},
    ],
)
async def test_meeting_start_rejects_invalid_command_before_admission(
    monkeypatch,
    tmp_path,
    payload,
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "invalid-meeting-command.db")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    shell_calls = []
    monkeypatch.setattr(
        web_api,
        "call_shell_ipc",
        lambda command, *_args, **_kwargs: shell_calls.append(command),
    )
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post("/api/meetings", json={"title": "Invalid", **payload})

        assert response.status == 400
        assert await response.json() == {"message": "Invalid meeting capture payload."}
        assert store.list(limit=10)["items"] == []
        assert shell_calls == []
        assert getattr(controller, "_persistent_audio_claim", None) is None
    finally:
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_saved_speaker_preview_plays_without_retained_meeting_audio(monkeypatch, tmp_path):
    monkeypatch.setattr(voice_component_routes.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "saved-preview.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    store.set_speaker_library_enabled(True)
    audio, duration_ms = voice_reference_wav(b"\0\0" * (4 * 16_000), sample_rate=16_000)
    profile = store.enroll_speaker_profile(
        "Alice",
        [1.0] + [0.0] * 255,
        preview_audio=audio,
        preview_duration_ms=duration_ms,
        preview_source="enrollment",
    )

    class Model:
        @staticmethod
        def status():
            return {"installed": True}

    controller = SimpleNamespace(_meeting_store=store, _speaker_model=Model())
    app = web_api.create_app(controller)
    list_handler = _route_handler(app, "GET", "/api/meetings/speaker-profiles")
    listed_response = await list_handler(_DirectRequest(app))
    listed = next(item for item in json.loads(listed_response.body)["items"] if item["id"] == profile["id"])
    assert listed["preview"]["source"] == "enrollment"

    preview_handler = _route_handler(app, "GET", "/api/meetings/speaker-profile-preview/{token}")
    response = await preview_handler(SimpleNamespace(app=app, match_info={"token": listed["preview"]["token"]}))

    assert response.status == 200
    assert response.body == audio
    assert response.headers["Cache-Control"] == "private, no-store"
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "stop"])
@pytest.mark.parametrize(
    ("owner_kind", "owner_id", "case_name"),
    [
        ("live_mic", "foreign-live-session", "foreign-live"),
        ("meeting", "different-meeting", "wrong-meeting"),
    ],
)
async def test_nonmatching_audio_claim_cannot_control_or_release_meeting_capture(
    monkeypatch,
    tmp_path,
    action,
    owner_kind,
    owner_id,
    case_name,
):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        f"{case_name}-{action}.db",
    )
    claim = _test_audio_claim(owner_kind, owner_id)
    controller._persistent_audio_claim = claim
    shell_calls = []
    released = []

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        raise AssertionError("non-matching audio claim must be rejected before IPC")

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", f"/api/meetings/{{id}}/{action}")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))

    assert response.status == 409
    assert json.loads(response.body) == {"message": "This Meeting does not own native audio capture."}
    assert store.get(meeting["id"])["state"] == "recording"
    assert shell_calls == []
    assert released == []
    assert controller._persistent_audio_claim is claim
    assert controller.capture_watchdogs == {meeting["id"]: meeting["captureMetadata"]["captureId"]}
    assert recorder.stop_count == 0
    assert recorder.expected_disconnect is False
    database._close_all_connections()


@pytest.mark.asyncio
async def test_pause_ipc_exception_restores_watchdog_and_preserves_state_and_claim(
    monkeypatch,
    tmp_path,
):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        "pause-ipc-exception.db",
    )
    claim = _test_audio_claim("meeting", meeting["id"])
    controller._persistent_audio_claim = claim
    shell_calls = []
    released = []

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        raise OSError("private named-pipe failure")

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/pause")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))

    assert response.status == 503
    response_payload = json.loads(response.body)
    assert response_payload == {"message": "Native Meeting audio control is temporarily unavailable."}
    assert "named-pipe" not in json.dumps(response_payload)
    assert shell_calls == [
        (
            "audioMeetingPause",
            {
                "meetingId": meeting["id"],
                "captureId": meeting["captureMetadata"]["captureId"],
            },
        )
    ]
    assert store.get(meeting["id"])["state"] == "recording"
    assert controller.capture_watchdogs == {meeting["id"]: meeting["captureMetadata"]["captureId"]}
    assert recorder.stop_count == 0
    assert recorder.expected_disconnect is False
    assert released == []
    assert controller._persistent_audio_claim is claim
    assert controller.events == []
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "expected_state", "releases_claim", "finalization_scheduled"),
    [("pause", "paused", False, False), ("stop", "finalizing", True, True)],
)
async def test_cancelled_capture_command_settles_native_stop_and_recorder_before_unwinding(
    monkeypatch,
    tmp_path,
    action,
    expected_state,
    releases_claim,
    finalization_scheduled,
):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        f"cancel-{action}-command.db",
    )
    claim = _test_audio_claim("meeting", meeting["id"])
    controller._persistent_audio_claim = claim
    command_entered = threading.Event()
    finish_command = threading.Event()
    released = []

    def shell_call(command, _payload, **_kwargs):
        assert command == f"audioMeeting{action.title()}"
        command_entered.set()
        assert finish_command.wait(timeout=15.0)
        return {"success": True, "payload": {"stopped": True}}

    async def release_audio(changed_controller, released_claim):
        assert store.get(meeting["id"])["state"] == "stopping"
        assert recorder.stop_count == 1
        released.append(released_claim)
        changed_controller._persistent_audio_claim = None
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", f"/api/meetings/{{id}}/{action}")
    task = asyncio.create_task(handler(_DirectRequest(app, meeting_id=meeting["id"])))
    assert await asyncio.to_thread(command_entered.wait, 5.0)

    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False
    finish_command.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert store.get(meeting["id"])["state"] == expected_state
    assert recorder.stop_count == 1
    assert controller.capture_watchdogs == {}
    assert released == ([claim] if releases_claim else [])
    assert controller._persistent_audio_claim is (None if releases_claim else claim)
    assert controller.scheduled == ([meeting["id"]] if finalization_scheduled else [])
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "stop"])
@pytest.mark.parametrize("recorder_fails", [False, True])
async def test_stop_keeps_native_capture_end_through_delayed_provider_cleanup(
    monkeypatch, tmp_path, action, recorder_fails
):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch, tmp_path, "stop-capture-end.db"
    )
    controller._persistent_audio_claim = _test_audio_claim("meeting", meeting["id"])
    native_end = datetime(2026, 9, 25, 11, 23, 38, tzinfo=UTC)
    clock = native_end

    if recorder_fails:

        def failed_recorder_stop(**_kwargs):
            recorder.stop_count += 1
            raise RuntimeError("Meeting audio reader did not stop before the timeout.")

        recorder.stop = failed_recorder_stop
        recorder.snapshot = lambda: {"microphone": {"chunks": 1, "errorCode": "reader_stop_timeout"}}

    class Clock:
        @staticmethod
        def now(_tz):
            return clock

    class DelayedLiveTranscriber(FakeLiveTranscriber):
        async def stop(self):
            nonlocal clock
            assert recorder.stop_count == 1
            clock = datetime(2026, 9, 27, 18, 58, 9, tzinfo=UTC)
            await super().stop()

    async def release_audio(changed_controller, _claim):
        changed_controller._persistent_audio_claim = None
        return True

    controller._meeting_live_transcribers[meeting["id"]] = DelayedLiveTranscriber()
    monkeypatch.setattr(web_api, "datetime", Clock)
    monkeypatch.setattr("src.data.meeting_store._utc_now", lambda: clock.isoformat().replace("+00:00", "Z"))
    monkeypatch.setattr(
        web_api, "call_shell_ipc", lambda *_args, **_kwargs: {"success": True, "payload": {"stopped": True}}
    )
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", f"/api/meetings/{{id}}/{action}")
    try:
        response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))
        assert response.status == (503 if recorder_fails else 202 if action == "stop" else 200)
        result = json.loads(response.body)
        if recorder_fails:
            result = result["meeting"]
        assert result["state"] == (
            "capture_failed" if recorder_fails else "finalizing" if action == "stop" else "paused"
        )
        assert result["endedAt"] == ("2026-09-25T11:23:38Z" if action == "stop" or recorder_fails else None)
        assert result["updatedAt"] == "2026-09-27T18:58:09Z"
        assert store.get(meeting["id"])["endedAt"] == result["endedAt"]
    finally:
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("request_end", ["response", "cancel", "timeout", "shutdown", "uncertain"])
async def test_real_release_database_lock_does_not_strand_stop(monkeypatch, tmp_path, request_end):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        "real-stop-release-lock.db",
    )
    admission = web_api.AudioAdmissionStore(database._DB_PATH)
    admission.initialize()
    controller._audio_admission_store = admission
    controller._audio_controller_id = "test-stop-controller"
    controller._loop = asyncio.get_running_loop()
    controller._meeting_tasks = {}
    claim = await web_api._claim_persistent_audio(
        controller,
        owner_kind="meeting",
        owner_id=meeting["id"],
        heartbeat=False,
    )
    await web_api._audio_admission_owner(controller).mark_durable(claim)
    finalizer_started = asyncio.Event()

    async def run_finalizer(meeting_id):
        assert store.get(meeting_id)["state"] == "finalizing"
        assert controller._persistent_audio_claim is None
        assert recorder.stop_count == 1
        finalizer_started.set()

    controller._run_meeting_finalization = run_finalizer
    controller.schedule_meeting_finalization = lambda *args, **kwargs: (
        web_api.ScriberWebController.schedule_meeting_finalization(controller, *args, **kwargs)
    )
    monkeypatch.setattr(
        web_api, "call_shell_ipc", lambda *_args, **_kwargs: {"success": True, "payload": {"stopped": True}}
    )
    if request_end == "timeout":
        monkeypatch.setattr(web_api, "_MEETING_STOP_RESPONSE_TIMEOUT_SECONDS", 0.08)
    busy_observed = threading.Event()
    blocker = sqlite3.connect(database._DB_PATH, check_same_thread=False)
    real_release, real_connect = admission.release, admission._connect
    release_calls = 0

    def short_busy_timeout():
        conn = real_connect()
        conn.execute("PRAGMA busy_timeout=20")
        return conn

    def contended_release(target):
        nonlocal release_calls
        if release_calls == 0:
            blocker.execute("BEGIN IMMEDIATE")
        release_calls += 1
        if release_calls > 1 and request_end == "uncertain":
            raise OSError("lease release result is unknown")
        try:
            return real_release(target)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            busy_observed.set()
            raise

    monkeypatch.setattr(admission, "_connect", short_busy_timeout)
    monkeypatch.setattr(admission, "release", contended_release)
    request_task = asyncio.create_task(controller.stop_meeting_capture(meeting["id"]))
    try:
        assert await asyncio.to_thread(busy_observed.wait, 5.0)
        assert store.get(meeting["id"])["state"] == "stopping"
        assert controller._persistent_audio_claim is claim
        assert meeting["id"] in controller._meeting_tasks
        assert not finalizer_started.is_set()
        if request_end == "cancel":
            for _ in range(2):
                request_task.cancel()
                await asyncio.sleep(0)
            assert not request_task.done()
        elif request_end == "timeout":
            outcome = await asyncio.wait_for(request_task, 5.0)
            assert outcome.status == 503
            assert controller._detached_task_supervisor.pending_count == 1
            assert not controller._meeting_tasks[meeting["id"]].done()
            duplicate = await controller.stop_meeting_capture(meeting["id"])
            assert duplicate.status == 503
        elif request_end == "shutdown":
            controller._shutting_down = True
            await controller._detached_task_supervisor.close(timeout_seconds=0.01, cancel=True)
            # SQLite's writer remains locked beyond the close deadline. The
            # owned retry must nevertheless retire before this lock is lifted.
            assert await controller._detached_task_supervisor.drain(timeout_seconds=1, cancel=True) == 0
            with pytest.raises(asyncio.CancelledError):
                await request_task
            assert not finalizer_started.is_set()
            assert controller._persistent_audio_claim is claim
            assert store.get(meeting["id"])["state"] == "stopping"
            assert recorder.stop_count == 1
            blocker.rollback()
            assert store.recover_interrupted() == 1
            assert store.get(meeting["id"])["state"] == "finalization_failed"
            return
        blocker.rollback()
        if request_end == "uncertain":
            assert (await asyncio.wait_for(request_task, 5.0)).status == 503
            assert store.get(meeting["id"])["state"] == "finalization_failed"
            assert controller._persistent_audio_claim is claim
            assert (
                web_api._meeting_capture_ownership_registry(controller)[meeting["id"]].native_capture_started is False
            )
            assert not finalizer_started.is_set()
            assert recorder.stop_count == 1
            return
        if request_end == "cancel":
            # Observe the cancellation already requested above. wait_for would
            # inject another cancellation on slow Windows CI and translate the
            # expected CancelledError into TimeoutError, obscuring settlement.
            # This is a lifecycle assertion, not a two-second latency budget.
            done, _ = await asyncio.wait({request_task}, timeout=10)
            assert request_task in done, "Meeting stop did not settle after releasing the database lock"
            with pytest.raises(asyncio.CancelledError):
                await request_task
        elif request_end == "response":
            assert (await asyncio.wait_for(request_task, 5.0)).status == 202
        await asyncio.wait_for(finalizer_started.wait(), 5.0)
        assert release_calls >= 2
        assert store.get(meeting["id"])["state"] == "finalizing"
        assert admission.active() is None
        assert recorder.stop_count == 1
        assert controller._meeting_recorders == {}
        assert web_api._meeting_capture_ownership_registry(controller) == {}
    finally:
        blocker.rollback()
        blocker.close()
        await controller._detached_task_supervisor.drain(timeout_seconds=3)
        monkeypatch.setattr(admission, "release", real_release)
        await web_api._audio_admission_owner(controller).close(task_drain_timeout_seconds=1)
        database._close_all_connections()


@pytest.mark.asyncio
async def test_stop_reserves_finalizer_before_committing_finalizing(monkeypatch, tmp_path):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        "stop-finalizer-reservation.db",
    )
    claim = _test_audio_claim("meeting", meeting["id"])
    controller._persistent_audio_claim = claim
    controller.schedule_meeting_finalization = lambda *_args, **_kwargs: False

    monkeypatch.setattr(
        web_api,
        "call_shell_ipc",
        lambda command, _payload, **_kwargs: {
            "success": True,
            "payload": {"stopped": True},
        },
    )
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/stop")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))

    assert response.status == 503
    assert json.loads(response.body) == {"message": "Meeting finalization could not be reserved."}
    assert store.get(meeting["id"])["state"] == "recording"
    assert recorder.stop_count == 0
    assert controller._persistent_audio_claim is claim
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "stop"])
async def test_capture_command_reader_stop_timeout_retains_claim_until_reader_join(
    monkeypatch,
    tmp_path,
    action,
):
    controller, store, meeting, recorder = _recording_meeting_control_controller(
        monkeypatch,
        tmp_path,
        f"{action}-reader-stop-timeout.db",
    )
    claim = _test_audio_claim("meeting", meeting["id"])
    controller._persistent_audio_claim = claim
    controller.prewarm_paused = True
    live = TrackingLiveTranscriber()
    controller._meeting_live_transcribers[meeting["id"]] = live
    released = []
    shell_calls = []

    def recorder_snapshot():
        return {
            "microphone": {
                "chunks": 1,
                "errorCode": "reader_stop_timeout",
            }
        }

    def recorder_stop(**_kwargs):
        recorder.stop_count += 1
        raise RuntimeError("Meeting audio reader did not stop before the timeout.")

    recorder.snapshot = recorder_snapshot
    recorder.stop = recorder_stop

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        return {
            "success": True,
            "payload": {
                "stopped": True,
                "captureId": meeting["captureMetadata"]["captureId"],
            },
        }

    async def release_audio(changed_controller, released_claim):
        assert changed_controller is controller
        persisted = store.get(meeting["id"])
        assert persisted["state"] == "capture_failed"
        released.append(released_claim)
        if changed_controller._persistent_audio_claim is released_claim:
            changed_controller._persistent_audio_claim = None
        return True

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", f"/api/meetings/{{id}}/{action}")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))

    assert response.status == 503
    response_payload = json.loads(response.body)
    assert response_payload["meeting"]["state"] == "capture_failed"
    assert response_payload["meeting"]["errorCode"] == "meeting_recorder_stop_timeout"
    assert "cleanup deadline" in response_payload["message"]
    assert shell_calls == [
        (
            f"audioMeeting{action.title()}",
            {
                "meetingId": meeting["id"],
                "captureId": meeting["captureMetadata"]["captureId"],
            },
        )
    ]
    persisted = store.get(meeting["id"])
    assert persisted["state"] == "capture_failed"
    assert persisted["captureMetadata"]["persistence"] == {
        "microphone": {"chunks": 1, "errorCode": "reader_stop_timeout"}
    }
    assert controller.capture_watchdogs == {}
    assert controller._meeting_recorders[meeting["id"]] is recorder
    assert live.stop_count == 1
    assert meeting["id"] not in controller._meeting_live_transcribers
    assert released == []
    assert controller._persistent_audio_claim is claim
    assert controller.prewarm_paused is True
    assert controller.events[-1]["meeting"]["state"] == "capture_failed"
    database._close_all_connections()


def _capture_cancellation_controller(monkeypatch, tmp_path, db_name):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / db_name)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    TrackingRecorder.instances = []
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", TrackingRecorder)
    lives = []

    async def start_live(meeting, **_kwargs):
        live = TrackingLiveTranscriber()
        lives.append(live)
        controller._meeting_live_transcribers[meeting["id"]] = live
        return live

    controller.start_meeting_live_transcription = start_live
    return controller, store, lives


def _calendar_start_controller(monkeypatch, tmp_path, db_name, calendar):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / db_name)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller._outlook_calendar = calendar
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    TrackingRecorder.instances = []
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", TrackingRecorder)

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"capture-{db_name}"),
            }
        if command == "audioMeetingStop":
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    return controller, store


def _audio_race_controller(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "audio-admission.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False)
    # These tests exercise admission ordering once the transcription runtime is
    # available. Keep that boundary explicit so an isolated run does not enter
    # the separate capture-first cold-import path before reaching the gated
    # prewarm pause below.
    monkeypatch.setattr(web_api, "ScriberPipeline", object())
    database.init_database()

    controller = web_api.ScriberWebController(asyncio.get_running_loop())
    controller._mic_prewarm = InactivePrewarm()
    controller._select_available_provider = lambda: "openai"
    controller._validate_live_provider_ready = lambda _provider: None
    controller._show_initializing_overlay_async = lambda **_kwargs: None
    controller._hide_recording_overlay_async = lambda **_kwargs: None
    controller._start_mic_watchdog = lambda: None
    controller.start_meeting_capture_watchdog = lambda *_args, **_kwargs: None
    controller._resume_idle_mic_prewarm_after_capture = lambda: None
    controller._resume_idle_mic_prewarm_after_meeting = lambda: None

    async def pause_prewarm():
        return None

    controller._pause_idle_mic_prewarm_for_capture = pause_prewarm
    controller._pause_idle_mic_prewarm_for_meeting = pause_prewarm

    async def broadcast(_payload):
        return None

    async def start_live(meeting, **_kwargs):
        live = FakeLiveTranscriber()
        controller._meeting_live_transcribers[meeting["id"]] = live
        return live

    controller.broadcast = broadcast
    controller.start_meeting_live_transcription = start_live
    pipelines: list[AdmissionPipeline] = []

    def make_pipeline(**_kwargs):
        pipeline = AdmissionPipeline()
        pipelines.append(pipeline)
        return pipeline

    monkeypatch.setattr(web_api, "_create_scriber_pipeline", make_pipeline)
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", FakeRecorder)
    return controller, pipelines


@pytest.mark.asyncio
async def test_meeting_loss_during_blocked_create_persists_failed_row_before_releasing_claim(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    create_entered = threading.Event()
    finish_create = threading.Event()
    original_create = controller._meeting_store.create
    shell_calls = []

    def blocked_create(request):
        create_entered.set()
        assert finish_create.wait(timeout=15.0)
        return original_create(request)

    controller._meeting_store.create = blocked_create

    def shell_call(command, _payload, **_kwargs):
        shell_calls.append(command)
        raise AssertionError("loss before transfer must prevent native capture start")

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    request_task = asyncio.create_task(handler(_DirectRequest(app, payload={"title": "Create loss"})))
    assert await asyncio.to_thread(create_entered.wait, 5.0)
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None

    loss_task = asyncio.create_task(owner.note_loss(claim, reason="superseded"))
    await asyncio.sleep(0)
    assert loss_task.done() is False
    finish_create.set()

    response = await asyncio.wait_for(request_task, timeout=5.0)
    await asyncio.wait_for(loss_task, timeout=5.0)

    assert response.status == 503
    meetings = controller._meeting_store.list(limit=10)["items"]
    assert len(meetings) == 1
    assert meetings[0]["state"] == "capture_failed"
    assert meetings[0]["errorCode"] == "audio_admission_lost"
    assert shell_calls == []
    assert controller._audio_admission_store.active() is None
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    controller.shutdown()
    controller.close_persistence_stores()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_loss_during_blocked_native_start_stops_late_capture_before_release(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    start_entered = threading.Event()
    finish_start = threading.Event()
    timeline: list[str] = []

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            timeline.append("start-entered")
            start_entered.set()
            assert finish_start.wait(timeout=15.0)
            timeline.append("start-returned")
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-lost-during-start"),
            }
        assert command == "audioMeetingStop"
        timeline.append("native-stop")
        return {"success": True, "payload": {"stopped": True}}

    original_release = controller._audio_admission_store.release

    def release_claim(claim):
        timeline.append("lease-release")
        return original_release(claim)

    controller._audio_admission_store.release = release_claim
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    request_task = asyncio.create_task(handler(_DirectRequest(app, payload={"title": "Native start loss"})))
    assert await asyncio.to_thread(start_entered.wait, 5.0)
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None

    loss_task = asyncio.create_task(owner.note_loss(claim, reason="superseded"))
    await asyncio.sleep(0)
    finish_start.set()

    response = await asyncio.wait_for(request_task, timeout=5.0)
    await asyncio.wait_for(loss_task, timeout=5.0)

    assert response.status == 503
    persisted = controller._meeting_store.get(claim.owner_id)
    assert persisted["state"] == "capture_failed"
    assert persisted["errorCode"] == "audio_admission_lost"
    assert timeline.index("start-returned") < timeline.index("native-stop")
    assert timeline.index("native-stop") < timeline.index("lease-release")
    assert controller._meeting_recorders == {}
    assert controller._meeting_live_transcribers == {}
    assert controller._audio_admission_store.active() is None
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    controller.shutdown()
    controller.close_persistence_stores()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_loss_during_live_preview_start_stops_late_preview(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    preview_entered = asyncio.Event()
    finish_preview = asyncio.Event()
    lives: list[TrackingLiveTranscriber] = []

    async def start_live(meeting, **_kwargs):
        preview_entered.set()
        await finish_preview.wait()
        live = TrackingLiveTranscriber()
        lives.append(live)
        controller._meeting_live_transcribers[meeting["id"]] = live
        return live

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-preview-loss"),
            }
        assert command == "audioMeetingStop"
        return {"success": True, "payload": {"stopped": True}}

    controller.start_meeting_live_transcription = start_live
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    request_task = asyncio.create_task(
        handler(
            _DirectRequest(
                app,
                payload={"title": "Preview loss", "transcriptionMode": "live_final"},
            )
        )
    )
    await asyncio.wait_for(preview_entered.wait(), timeout=5.0)
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None

    await asyncio.wait_for(owner.note_loss(claim, reason="superseded"), timeout=5.0)
    finish_preview.set()
    response = await asyncio.wait_for(request_task, timeout=5.0)

    assert response.status == 503
    assert len(lives) == 1
    assert lives[0].stop_count == 1
    assert controller._meeting_live_transcribers == {}
    assert controller._meeting_recorders == {}
    assert controller._audio_admission_store.active() is None
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    controller.shutdown()
    controller.close_persistence_stores()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_loss_at_durable_commit_does_not_deadlock_or_report_success(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    mark_entered = asyncio.Event()
    continue_mark = asyncio.Event()
    original_mark_durable = web_api.AudioAdmissionOwner.mark_durable

    async def pause_durability_latch(owner, claim):
        mark_entered.set()
        await continue_mark.wait()
        return await original_mark_durable(owner, claim)

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-loss-at-commit"),
            }
        assert command == "audioMeetingStop"
        return {"success": True, "payload": {"stopped": True}}

    monkeypatch.setattr(web_api.AudioAdmissionOwner, "mark_durable", pause_durability_latch)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    request_task = asyncio.create_task(
        handler(
            _DirectRequest(
                app,
                payload={"title": "Commit loss", "transcriptionMode": "final_only"},
            )
        )
    )
    await asyncio.wait_for(mark_entered.wait(), timeout=5.0)
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None
    ownership = controller._meeting_capture_ownerships[claim.owner_id]
    loss_task = asyncio.create_task(owner.note_loss(claim, reason="superseded"))
    async with asyncio.timeout(2):
        while not ownership.loss_requested:
            await asyncio.sleep(0)
    continue_mark.set()

    timed_out = False
    response = None
    try:
        try:
            response = await asyncio.wait_for(asyncio.shield(request_task), timeout=1)
        except TimeoutError:
            timed_out = True
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await asyncio.wait_for(loss_task, timeout=5.0)
    finally:
        if not request_task.done():
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        if not loss_task.done():
            loss_task.cancel()
            await asyncio.gather(loss_task, return_exceptions=True)
        await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        controller.shutdown()
        controller.close_persistence_stores()
        database._close_all_connections()

    assert timed_out is False
    assert response is not None
    assert response.status == 503
    payload = json.loads(response.body)
    assert payload["meeting"]["state"] == "capture_failed"
    assert payload["meeting"]["errorCode"] == "audio_admission_lost"
    assert controller._audio_admission_store.active() is None


@pytest.mark.asyncio
async def test_meeting_loss_during_blocked_pause_serializes_single_native_stop_and_reader_join(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    pause_entered = threading.Event()
    finish_pause = threading.Event()
    timeline: list[str] = []

    class OrderedRecorder(FakeRecorder):
        def stop(self, **kwargs):
            timeline.append("recorder-stop")
            return super().stop(**kwargs)

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-command-loss"),
            }
        if command == "audioMeetingPause":
            timeline.append("pause-entered")
            pause_entered.set()
            assert finish_pause.wait(timeout=15.0)
            timeline.append("pause-returned")
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError("loss must not issue a second native stop")

    original_release = controller._audio_admission_store.release

    def release_claim(claim):
        timeline.append("lease-release")
        return original_release(claim)

    controller._audio_admission_store.release = release_claim
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", OrderedRecorder)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    start_handler = _route_handler(app, "POST", "/api/meetings")
    started = await start_handler(
        _DirectRequest(
            app,
            payload={"title": "Command loss", "transcriptionMode": "final_only"},
        )
    )
    assert started.status == 201
    meeting_id = json.loads(started.body)["id"]
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None

    pause_handler = _route_handler(app, "POST", "/api/meetings/{id}/pause")
    pause_task = asyncio.create_task(pause_handler(_DirectRequest(app, meeting_id=meeting_id)))
    assert await asyncio.to_thread(pause_entered.wait, 5.0)
    loss_task = asyncio.create_task(owner.note_loss(claim, reason="superseded"))
    await asyncio.sleep(0)
    finish_pause.set()

    response = await asyncio.wait_for(pause_task, timeout=5.0)
    await asyncio.wait_for(loss_task, timeout=5.0)

    assert response.status == 503
    persisted = controller._meeting_store.get(meeting_id)
    assert persisted["state"] == "capture_failed"
    assert persisted["errorCode"] == "audio_admission_lost"
    assert timeline.count("recorder-stop") == 1
    assert timeline.index("pause-returned") < timeline.index("recorder-stop")
    assert timeline.index("recorder-stop") < timeline.index("lease-release")
    assert controller._audio_admission_store.active() is None
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    controller.shutdown()
    controller.close_persistence_stores()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_start_rejects_duplicate_native_frame_pipes_and_cleans_up(
    monkeypatch,
    tmp_path,
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "invalid-pipe-topology.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "final_only")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    TrackingRecorder.instances = []
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", TrackingRecorder)
    shell_calls = []

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, dict(payload)))
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": {
                    "captureId": "capture-invalid-pipes",
                    "sampleRate": 16_000,
                    "frameDurationMs": 10,
                    "sources": [
                        {
                            "source": "microphone",
                            "framePipe": "private-duplicate-pipe",
                        },
                        {
                            "source": "system",
                            "framePipe": "private-duplicate-pipe",
                        },
                        {
                            "source": "mic_clean",
                            "framePipe": "private-clean-pipe",
                        },
                    ],
                },
            }
        assert command == "audioMeetingStop"
        assert payload["captureId"] == "capture-invalid-pipes"
        return {"success": True, "payload": {"stopped": True}}

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")

    response = await handler(
        _DirectRequest(
            app,
            payload={
                "title": "Invalid native pipes",
                "transcriptionMode": "final_only",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 503
    assert payload["message"] == (
        "Native meeting capture returned an incomplete audio stream contract. No recording was started."
    )
    assert payload["meeting"]["state"] == "capture_failed"
    assert payload["meeting"]["errorCode"] == "native_capture_contract_invalid"
    assert "private-duplicate-pipe" not in json.dumps(payload)
    assert [command for command, _payload in shell_calls] == [
        "audioMeetingStart",
        "audioMeetingStop",
    ]
    assert TrackingRecorder.instances == []
    assert store.active() is None
    assert controller._meeting_recorders == {}
    assert controller._meeting_live_transcribers == {}
    assert controller.prewarm_paused is False
    assert controller._audio_admission_store.active() is None
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_start_keeps_durable_capture_when_live_preview_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "degraded-live-preview.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    lifecycle: list[str] = []
    native_stops: list[str] = []
    durability_states: list[str] = []
    mark_durable = web_api.AudioAdmissionOwner.mark_durable

    async def record_durability(owner, claim):
        durability_states.append(store.get(claim.owner_id)["state"])
        return await mark_durable(owner, claim)

    monkeypatch.setattr(web_api.AudioAdmissionOwner, "mark_durable", record_durability)

    class OrderedRecorder(TrackingRecorder):
        def start(self, sources):
            lifecycle.append("recorder")
            super().start(sources)

    TrackingRecorder.instances = []
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", OrderedRecorder)

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            lifecycle.append("native")
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-degraded-preview"),
            }
        if command == "audioMeetingStop":
            native_stops.append(command)
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    async def fail_live_preview(meeting, **_kwargs):
        lifecycle.append("live")
        assert controller._meeting_recorders[meeting["id"]].started is True
        raise RuntimeError("provider connection failed")

    controller.start_meeting_live_transcription = fail_live_preview
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")

    response = await handler(_DirectRequest(app, payload={"title": "Durable without preview"}))
    payload = json.loads(response.body)

    assert response.status == 201
    assert lifecycle == ["native", "recorder", "live"]
    assert payload["state"] == "recording"
    assert payload["errorCode"] == "live_stt_start_failed"
    assert payload["errorMessage"] == ("Live transcription is unavailable. Durable local audio recording continues.")
    assert payload["captureMetadata"]["livePreview"] == {
        "status": "degraded",
        "provider": "soniox",
        "model": web_api.Config.SONIOX_RT_MODEL,
        "errorCode": "live_stt_start_failed",
    }
    assert controller._meeting_recorders[payload["id"]].started is True
    assert controller.capture_watchdogs[payload["id"]] == "capture-degraded-preview"
    assert native_stops == []
    assert durability_states == ["recording"]
    assert [event["type"] for event in controller.events[-3:]] == [
        "meeting_state",
        "meeting_live_status",
        "meeting_live_status",
    ]
    assert {(event["source"], event["status"]) for event in controller.events[-2:]} == {
        ("microphone", "degraded"),
        ("system", "degraded"),
    }
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["onnx_local", "soniox_async"])
async def test_meeting_start_pins_local_model_before_calendar_lookup(monkeypatch, tmp_path, provider):
    from src import cohere_model as cohere, onnx_stt

    releases = []
    monkeypatch.setattr(onnx_stt, "release_idle_model", releases.append)

    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", provider)
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", cohere.MODEL_ID)

    class Calendar:
        def current_event(self):
            # The user changes Settings while capture admission is still in progress.
            assert bool(onnx_stt._model_users[cohere.MODEL_ID]) is (provider == "onnx_local")
            web_api.Config.ONNX_MODEL = "nemo-parakeet-tdt-0.6b-v3"
            return None

    controller, store = _calendar_start_controller(monkeypatch, tmp_path, "model-selection.db", Calendar())
    native_call = web_api.call_shell_ipc
    starting = []

    def observe_admission(command, payload, **kwargs):
        if command == "audioMeetingStart":
            starting.append(store.active())
        return native_call(command, payload, **kwargs)

    monkeypatch.setattr(web_api, "call_shell_ipc", observe_admission)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    try:
        response = await handler(
            _DirectRequest(
                app,
                payload={"transcriptionMode": "final_only", "initialOnnxModel": "untrusted"},
            )
        )
        assert response.status == 201
        assert releases == [cohere.MODEL_ID]
        assert not onnx_stt._model_users[cohere.MODEL_ID]
        meeting = store.active()
        assert meeting["state"] == "recording"
        assert meeting["finalProvider"] == provider
        assert web_api.Config.ONNX_MODEL != cohere.MODEL_ID
        assert starting[0]["state"] == "starting"
        assert meeting["captureMetadata"]["captureId"]
        for metadata in (
            starting[0]["captureMetadata"],
            meeting["captureMetadata"],
            json.loads(response.body)["captureMetadata"],
        ):
            if provider == "onnx_local":
                assert metadata["initialOnnxModel"] == cohere.MODEL_ID
            else:
                assert "initialOnnxModel" not in metadata
    finally:
        await web_api._release_persistent_audio(controller)
        database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_start_freezes_only_the_locally_resolved_calendar_event(monkeypatch, tmp_path):
    frozen_event = {
        "id": "graph-event-1",
        "subject": "Customer planning",
        "start_at": "2026-07-14T08:00:00+00:00",
        "end_at": "2026-07-14T09:00:00+00:00",
        "organizer": {
            "participantId": "organizer-id",
            "name": "Olivia Owner",
            "address": "olivia@example.com",
            "isCurrentUser": False,
        },
        "participants": [
            {
                "participantId": "participant-id",
                "name": "Pat Participant",
                "address": "pat@example.com",
                "type": "required",
                "response": "accepted",
                "isCurrentUser": False,
            }
        ],
        "currentUser": {
            "participantId": "self-id",
            "name": "Alex Example",
            "address": "alex@example.com",
            "isCurrentUser": True,
        },
        "calendarSyncedAt": "2026-07-14T07:55:00+00:00",
        "snapshotCreatedAt": "2026-07-14T07:59:00+00:00",
    }

    class Calendar:
        snapshot_calls: list[str] = []

        def event_snapshot(self, event_id):
            self.snapshot_calls.append(event_id)
            return json.loads(json.dumps(frozen_event))

        def current_event(self):
            raise AssertionError("explicit selection must not use current_event")

    calendar = Calendar()
    controller, _store = _calendar_start_controller(monkeypatch, tmp_path, "selected-calendar.db", calendar)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    response = await handler(
        _DirectRequest(
            app,
            payload={
                "calendarEventId": "graph-event-1",
                "transcriptionMode": "final_only",
                # Untrusted WebView context must be ignored entirely.
                "calendarEvent": {
                    "subject": "Spoofed title",
                    "participants": [{"address": "attacker@example.net"}],
                },
                "participants": [{"address": "attacker@example.net"}],
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 201
    assert calendar.snapshot_calls == ["graph-event-1"]
    assert payload["title"] == "Customer planning"
    assert payload["captureMetadata"]["calendarEventSelection"] == "explicit"
    assert payload["captureMetadata"]["calendarEvent"] == frozen_event
    assert "attacker@example.net" not in json.dumps(payload)
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_start_with_explicit_null_calendar_event_skips_legacy_lookup(monkeypatch, tmp_path):
    class Calendar:
        def event_snapshot(self, _event_id):
            raise AssertionError("null selection must not resolve a snapshot")

        def current_event(self):
            raise AssertionError("null selection must not use current_event")

    controller, _store = _calendar_start_controller(monkeypatch, tmp_path, "no-calendar.db", Calendar())
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    response = await handler(
        _DirectRequest(
            app,
            payload={
                "title": "Unscheduled conversation",
                "calendarEventId": None,
                "transcriptionMode": "final_only",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 201
    assert payload["captureMetadata"]["calendarEventSelection"] == "none"
    assert "calendarEvent" not in payload["captureMetadata"]
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_start_rejects_stale_selected_calendar_event_before_capture():
    class Calendar:
        def __init__(self):
            self.calls = []

        def event_snapshot(self, event_id):
            self.calls.append(event_id)
            return None

        def current_event(self):
            raise AssertionError("explicit selection must not use current_event")

    class Controller(SimpleNamespace):
        async def start_meeting_capture(self, command):
            return await web_api.ScriberWebController.start_meeting_capture(self, command)

    calendar = Calendar()
    app = web_api.create_app(Controller(_outlook_calendar=calendar))
    handler = _route_handler(app, "POST", "/api/meetings")
    response = await handler(
        _DirectRequest(
            app,
            payload={
                "title": "Stale calendar item",
                "calendarEventId": "deleted-event",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 409
    assert calendar.calls == ["deleted-event"]
    assert "no longer available" in payload["message"]


@pytest.mark.asyncio
async def test_final_only_start_skips_live_provider_but_records_durably(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "final-only-start.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    monkeypatch.setattr(web_api.Config, "get_api_key", lambda _provider: "")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    TrackingRecorder.instances = []
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", TrackingRecorder)

    async def unexpected_live_provider(*_args, **_kwargs):
        raise AssertionError("final-only capture must not open Soniox Realtime")

    controller.start_meeting_live_transcription = unexpected_live_provider

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-final-only"),
            }
        if command == "audioMeetingStop":
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")

    response = await handler(
        _DirectRequest(
            app,
            payload={
                "title": "Quiet durable capture",
                "transcriptionMode": "final_only",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 201
    assert payload["state"] == "recording"
    assert payload["transcriptionMode"] == "final_only"
    assert payload["captureMetadata"]["livePreview"] == {
        "status": "disabled",
        "provider": "",
        "model": "",
        "errorCode": "",
    }
    assert controller._meeting_recorders[payload["id"]].started is True
    assert all(event["type"] != "meeting_live_status" for event in controller.events)
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_pcm_without_live_preview_still_emits_local_audio_level():
    controller = object.__new__(web_api.ScriberWebController)
    controller._loop = asyncio.get_running_loop()
    controller._meeting_levels = web_api.MeetingLevels({object(): "meter"})
    events: list[dict] = []
    controller._enqueue_control_broadcast = events.append

    web_api.ScriberWebController.on_meeting_pcm(
        controller,
        "meeting-local-only",
        None,
        "mic_clean",
        (2_000).to_bytes(2, "little", signed=True) * 160,
    )
    await asyncio.sleep(0)

    assert len(events) == 1
    assert events[0]["type"] == "meeting_audio_level"
    assert events[0]["source"] == "microphone"
    assert events[0]["rms"] == pytest.approx(2_000 / 32_768)


def test_meeting_audio_level_throttle_state_is_cleared_per_meeting():
    controller = object.__new__(web_api.ScriberWebController)
    levels = controller._meeting_levels = web_api.MeetingLevels({object(): "presence"})
    assert levels.sample("meeting-a", "microphone", b"\0\0") == 0
    assert levels.sample("meeting-a", "system", b"\0\0") == 0
    assert levels.sample("meeting-b", "microphone", b"\0\0") == 0

    controller.clear_meeting_audio_level_state("meeting-a")

    assert levels.sample("meeting-a", "microphone", b"\0\0") == 0
    assert levels.sample("meeting-a", "system", b"\0\0") == 0
    assert levels.sample("meeting-b", "microphone", b"\0\0") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_state", ["paused", "interrupted"])
async def test_final_only_resume_stays_final_only_when_global_setting_changes(monkeypatch, tmp_path, resume_state):
    controller, store, lives = _capture_cancellation_controller(
        monkeypatch, tmp_path, f"final-only-resume-{resume_state}.db"
    )
    meeting = store.create(
        MeetingCreate(
            title=f"Final-only {resume_state}",
            transcription_mode="final_only",
        )
    )
    store.transition(
        meeting["id"],
        "recording",
        capture_metadata={"captureId": "capture-before-resume", "deviceSelection": {}},
    )
    if resume_state == "paused":
        store.transition(
            meeting["id"],
            "paused",
            capture_metadata={
                "captureId": "capture-before-resume",
                "deviceSelection": {},
                "pauseStartedAtMs": 0,
                "pauseStartedAtUtc": datetime.now(UTC).isoformat(),
            },
        )
    else:
        store.transition(meeting["id"], "interrupted")

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingResume":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"capture-final-only-{resume_state}"),
            }
        if command == "audioMeetingStop":
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/resume")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))
    payload = json.loads(response.body)

    assert response.status == 200
    assert payload["state"] == "recording"
    assert payload["transcriptionMode"] == "final_only"
    assert payload["captureMetadata"]["livePreview"]["status"] == "disabled"
    assert payload["errorCode"] == ""
    assert lives == []
    assert all(event["type"] != "meeting_live_status" for event in controller.events)
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
async def test_interrupted_resume_offset_failure_releases_audio_before_native_start(monkeypatch, tmp_path):
    controller, store, lives = _capture_cancellation_controller(monkeypatch, tmp_path, "offset-failure.db")
    meeting_id = store.create(MeetingCreate(title="Interrupted"))["id"]
    store.transition(meeting_id, "recording")
    store.transition(meeting_id, "interrupted")

    def failed_read(*_args):
        raise OSError("storage unavailable")

    monkeypatch.setattr(store, "next_audio_offset_ms", failed_read)
    shell_calls = []
    monkeypatch.setattr(web_api, "call_shell_ipc", lambda command, *_a, **_kw: shell_calls.append(command))
    records = []
    sink = web_api.logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        outcome = await controller.resume_meeting_capture(meeting_id)
        assert outcome.status == 503
        assert store.get(meeting_id)["state"] == "interrupted"
        assert web_api._meeting_audio_claim(controller, meeting_id) is None
        assert not shell_calls and not lives
        (failure,) = [item for item in records if item["extra"].get("event") == "meeting.resume.failed"]
        meta = failure["extra"]["meta"]
        assert meta["error_type"] == "OSError"
        assert any(
            frame.startswith("src.web_api_meeting_session:_resume_owned_meeting_capture:")
            for frame in meta["error_stack"]
        )
        assert failure["exception"] is None
        assert "storage unavailable" not in failure["message"] + repr(failure["extra"])
    finally:
        web_api.logger.remove(sink)
        await web_api._release_persistent_audio(controller)
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_state", ["paused", "interrupted"])
async def test_meeting_resume_keeps_durable_capture_when_live_preview_fails(monkeypatch, tmp_path, resume_state):
    controller, store, _lives = _capture_cancellation_controller(
        monkeypatch, tmp_path, f"degraded-{resume_state}-preview.db"
    )
    meeting = store.create(MeetingCreate(title=f"Resume {resume_state}"))
    store.transition(
        meeting["id"],
        "recording",
        capture_metadata={"captureId": "capture-before-resume", "deviceSelection": {}},
    )
    if resume_state == "paused":
        store.transition(
            meeting["id"],
            "paused",
            capture_metadata={
                "captureId": "capture-before-resume",
                "deviceSelection": {},
                "pauseStartedAtMs": 0,
                "pauseStartedAtUtc": datetime.now(UTC).isoformat(),
            },
        )
    else:
        store.transition(meeting["id"], "interrupted")

    lifecycle: list[str] = []
    native_stops: list[str] = []

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingResume":
            lifecycle.append("native")
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"capture-{resume_state}-degraded"),
            }
        if command == "audioMeetingStop":
            native_stops.append(command)
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    async def fail_live_preview(_meeting, **_kwargs):
        lifecycle.append("live")
        assert controller._meeting_recorders[meeting["id"]].started is True
        raise RuntimeError("provider unavailable")

    original_start = TrackingRecorder.start

    def track_start(self, sources):
        lifecycle.append("recorder")
        return original_start(self, sources)

    monkeypatch.setattr(TrackingRecorder, "start", track_start)
    controller.start_meeting_live_transcription = fail_live_preview
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/resume")

    response = await handler(_DirectRequest(app, meeting_id=meeting["id"]))
    payload = json.loads(response.body)

    assert response.status == 200
    assert lifecycle == ["native", "recorder", "live"]
    assert payload["state"] == "recording"
    assert payload["errorCode"] == "live_stt_resume_failed"
    assert payload["captureMetadata"]["livePreview"]["status"] == "degraded"
    assert controller._meeting_recorders[meeting["id"]].started is True
    assert native_stops == []
    assert [event["type"] for event in controller.events[-3:]] == [
        "meeting_state",
        "meeting_live_status",
        "meeting_live_status",
    ]
    await web_api._release_persistent_audio(controller)
    database._close_all_connections()


@pytest.mark.asyncio
async def test_default_device_reconnect_keeps_recorder_when_live_preview_fails(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "device-reconnect-preview.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller.on_meeting_pcm = lambda *_args, **_kwargs: None
    meeting = store.create(MeetingCreate(title="Default device reconnect"))
    meeting = store.transition(
        meeting["id"],
        "recording",
        capture_metadata={
            "captureId": "capture-before-device-change",
            "deviceSelection": {"microphoneMode": "default"},
        },
    )
    recorder = TrackingRecorder()
    recorder.started = True
    controller._meeting_recorders[meeting["id"]] = recorder
    controller._persistent_audio_claim = _test_audio_claim("meeting", meeting["id"])
    commands: list[str] = []

    def shell_call(command, _payload, **_kwargs):
        commands.append(command)
        if command == "audioMeetingStop":
            return {"success": True, "payload": {"stopped": True}}
        if command == "audioMeetingResume":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-after-device-change"),
            }
        raise AssertionError(command)

    async def fail_live_preview(_meeting, **_kwargs):
        assert recorder.started is True
        raise RuntimeError("provider unavailable")

    controller.start_meeting_live_transcription = fail_live_preview
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)

    await web_api.ScriberWebController._reconnect_meeting_after_device_change(
        controller,
        meeting,
        reason="default-device-changed",
        auto_resume=True,
    )

    persisted = store.get(meeting["id"])
    assert persisted["state"] == "recording"
    assert persisted["errorCode"] == "live_stt_resume_failed"
    assert persisted["captureMetadata"]["livePreview"]["status"] == "degraded"
    assert recorder.started is True
    assert recorder.stop_count == 1
    assert recorder.start_count == 1
    assert commands == ["audioMeetingStop", "audioMeetingResume"]
    assert [event["type"] for event in controller.events[-3:]] == [
        "meeting_state",
        "meeting_live_status",
        "meeting_live_status",
    ]
    database._close_all_connections()


@pytest.mark.asyncio
async def test_device_reconnect_loss_during_blocked_resume_stops_late_native_capture(
    monkeypatch,
    tmp_path,
):
    controller, _pipelines = _audio_race_controller(monkeypatch, tmp_path)
    resume_entered = threading.Event()
    finish_resume = threading.Event()
    timeline: list[str] = []
    stop_count = 0

    def shell_call(command, _payload, **_kwargs):
        nonlocal stop_count
        if command == "audioMeetingStart":
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("capture-before-reconnect-loss"),
            }
        if command == "audioMeetingStop":
            stop_count += 1
            timeline.append(f"native-stop-{stop_count}")
            return {"success": True, "payload": {"stopped": True}}
        assert command == "audioMeetingResume"
        timeline.append("resume-entered")
        resume_entered.set()
        assert finish_resume.wait(timeout=15.0)
        timeline.append("resume-returned")
        return {
            "success": True,
            "payload": _valid_meeting_native_payload("capture-after-reconnect-loss"),
        }

    original_release = controller._audio_admission_store.release

    def release_claim(claim):
        timeline.append("lease-release")
        return original_release(claim)

    controller._audio_admission_store.release = release_claim
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    app = web_api.create_app(controller)
    start_handler = _route_handler(app, "POST", "/api/meetings")
    started = await start_handler(
        _DirectRequest(
            app,
            payload={"title": "Reconnect loss", "transcriptionMode": "final_only"},
        )
    )
    assert started.status == 201
    meeting_id = json.loads(started.body)["id"]
    meeting = controller._meeting_store.get(meeting_id)
    owner = web_api._audio_admission_owner(controller)
    claim = owner.current
    assert claim is not None

    reconnect_task = asyncio.create_task(
        controller._reconnect_meeting_after_device_change(
            meeting,
            reason="default-device-changed",
            auto_resume=True,
        )
    )
    assert await asyncio.to_thread(resume_entered.wait, 5.0)
    loss_task = asyncio.create_task(owner.note_loss(claim, reason="superseded"))
    await asyncio.sleep(0)
    finish_resume.set()

    await asyncio.wait_for(reconnect_task, timeout=5.0)
    await asyncio.wait_for(loss_task, timeout=5.0)

    persisted = controller._meeting_store.get(meeting_id)
    assert persisted["state"] == "capture_failed"
    assert persisted["errorCode"] == "audio_admission_lost"
    assert timeline == [
        "native-stop-1",
        "resume-entered",
        "resume-returned",
        "native-stop-2",
        "lease-release",
    ]
    assert controller._meeting_recorders == {}
    assert controller._meeting_live_transcribers == {}
    assert controller._audio_admission_store.active() is None
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    controller.shutdown()
    controller.close_persistence_stores()
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "payload"),
    [
        ("/api/meetings/device-test", {"durationMs": 500}),
        ("/api/meetings", {"title": "Blocked by another controller"}),
    ],
)
async def test_persisted_audio_claim_blocks_a_second_controller_capture_route(
    monkeypatch,
    tmp_path,
    endpoint,
    payload,
):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "cross-controller-audio.db")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    owner = FakeController(store)
    contender = FakeController(store)
    owner._audio_controller_id = "controller-owner"
    contender._audio_controller_id = "controller-contender"
    claim = await web_api._claim_persistent_audio(
        owner,
        owner_kind="live_mic",
        owner_id="live-session-owner",
        heartbeat=False,
    )
    shell_calls: list[str] = []
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "call_shell_ipc",
        lambda command, *_args, **_kwargs: shell_calls.append(command),
    )
    client = TestClient(TestServer(web_api.create_app(contender)))
    await client.start_server()
    try:
        response = await client.post(endpoint, json=payload)
        assert response.status == 409
        assert (await response.json())["message"] == ("Another Scriber controller owns native audio capture.")
        assert shell_calls == []
        active = contender._audio_admission_store.active()
        assert active is not None
        assert (active.owner_kind, active.owner_id, active.controller_id) == (
            "live_mic",
            "live-session-owner",
            "controller-owner",
        )
    finally:
        await web_api._release_persistent_audio(owner, claim)
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_live_mic_prewarm_claim_blocks_concurrent_meeting_start(monkeypatch, tmp_path):
    controller, pipelines = _audio_race_controller(monkeypatch, tmp_path)
    prewarm_entered = asyncio.Event()
    release_prewarm = asyncio.Event()
    native_starts: list[str] = []

    async def gated_prewarm_pause():
        prewarm_entered.set()
        await release_prewarm.wait()

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            native_starts.append(command)
        return {"success": False, "fallbackReason": "must not start"}

    controller._pause_idle_mic_prewarm_for_capture = gated_prewarm_pause
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        live_task = asyncio.create_task(controller.start_listening())
        await asyncio.wait_for(prewarm_entered.wait(), timeout=5.0)
        meeting_task = asyncio.create_task(client.post("/api/meetings", json={"title": "Race"}))
        await asyncio.sleep(0.05)
        assert meeting_task.done() is False

        release_prewarm.set()
        assert await live_task is None
        response = await asyncio.wait_for(meeting_task, timeout=5.0)
        assert response.status == 409
        assert native_starts == []
        assert controller._is_listening is True
        assert len(pipelines) == 1
        await controller.stop_listening()
    finally:
        release_prewarm.set()
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_native_start_claim_blocks_live_mic_during_ipc_await(monkeypatch, tmp_path):
    controller, pipelines = _audio_race_controller(monkeypatch, tmp_path)
    controller._pause_idle_mic_prewarm_for_capture = lambda: asyncio.sleep(0)
    ipc_entered = threading.Event()
    release_ipc = threading.Event()

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingStart":
            ipc_entered.set()
            assert release_ipc.wait(timeout=15.0)
            return {
                "success": True,
                "payload": _valid_meeting_native_payload("race-start"),
            }
        return {"success": True, "payload": {}}

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        meeting_task = asyncio.create_task(client.post("/api/meetings", json={"title": "Claim first"}))
        assert await asyncio.to_thread(ipc_entered.wait, 10.0)
        live_task = asyncio.create_task(controller.start_listening())
        await asyncio.sleep(0.05)
        assert live_task.done() is False

        release_ipc.set()
        response = await asyncio.wait_for(meeting_task, timeout=10.0)
        meeting = await response.json()
        assert response.status == 201
        info = await asyncio.wait_for(live_task, timeout=10.0)
        assert info is not None and info.code == "meeting_active"
        assert pipelines == []
        assert controller._is_listening is False
        controller._meeting_store.transition(meeting["id"], "capture_failed")
    finally:
        release_ipc.set()
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_state", ["paused", "interrupted"])
async def test_meeting_resume_claim_blocks_live_mic_until_recording_is_persisted(monkeypatch, tmp_path, resume_state):
    controller, pipelines = _audio_race_controller(monkeypatch, tmp_path)
    controller._pause_idle_mic_prewarm_for_capture = lambda: asyncio.sleep(0)
    meeting = controller._meeting_store.create(MeetingCreate(title=f"Resume {resume_state}"))
    controller._meeting_store.transition(meeting["id"], "recording")
    controller._meeting_store.transition(meeting["id"], resume_state)
    ipc_entered = threading.Event()
    release_ipc = threading.Event()

    def shell_call(command, _payload, **_kwargs):
        if command == "audioMeetingResume":
            ipc_entered.set()
            assert release_ipc.wait(timeout=15.0)
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"resume-{resume_state}"),
            }
        return {"success": True, "payload": {}}

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        resume_task = asyncio.create_task(client.post(f"/api/meetings/{meeting['id']}/resume"))
        assert await asyncio.to_thread(ipc_entered.wait, 10.0)
        live_task = asyncio.create_task(controller.start_listening())
        await asyncio.sleep(0.05)
        assert live_task.done() is False

        release_ipc.set()
        response = await asyncio.wait_for(resume_task, timeout=10.0)
        assert response.status == 200
        assert (await response.json())["state"] == "recording"
        info = await asyncio.wait_for(live_task, timeout=10.0)
        assert info is not None and info.code == "meeting_active"
        assert pipelines == []
        controller._meeting_store.transition(meeting["id"], "capture_failed")
    finally:
        release_ipc.set()
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_stage",
    ["after_create", "live_start", "native_start", "recording_commit", "broadcast"],
)
async def test_meeting_start_cancellation_releases_every_owned_stage(monkeypatch, tmp_path, cancel_stage):
    controller, store, lives = _capture_cancellation_controller(
        monkeypatch, tmp_path, f"cancel-start-{cancel_stage}.db"
    )
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    request = _DirectRequest(app, payload={"title": f"Cancel {cancel_stage}"})
    async_entered = asyncio.Event()
    async_release = asyncio.Event()
    thread_entered = threading.Event()
    thread_release = threading.Event()
    native_active = False
    native_stops = 0

    if cancel_stage == "after_create":

        async def pause_at_boundary():
            controller.prewarm_paused = True
            async_entered.set()
            await async_release.wait()

        controller._pause_idle_mic_prewarm_for_meeting = pause_at_boundary

    if cancel_stage == "live_start":

        async def partially_start_live(meeting, **_kwargs):
            live = TrackingLiveTranscriber()
            lives.append(live)
            controller._meeting_live_transcribers[meeting["id"]] = live
            async_entered.set()
            await async_release.wait()
            return live

        controller.start_meeting_live_transcription = partially_start_live

    original_transition = store.transition
    if cancel_stage == "recording_commit":

        def transition_at_boundary(meeting_id, state, **kwargs):
            if state == "recording":
                thread_entered.set()
                assert thread_release.wait(timeout=15.0)
            return original_transition(meeting_id, state, **kwargs)

        store.transition = transition_at_boundary

    if cancel_stage == "broadcast":

        async def broadcast_at_boundary(payload):
            controller.events.append(payload)
            if payload.get("type") == "meeting_state" and payload.get("meeting", {}).get("state") == "recording":
                async_entered.set()
                await async_release.wait()

        controller.broadcast = broadcast_at_boundary

    def shell_call(command, _payload, **_kwargs):
        nonlocal native_active, native_stops
        if command == "audioMeetingStart":
            if cancel_stage == "native_start":
                thread_entered.set()
                assert thread_release.wait(timeout=15.0)
            native_active = True
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"capture-{cancel_stage}"),
            }
        if command == "audioMeetingStop":
            native_active = False
            native_stops += 1
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    task = asyncio.create_task(handler(request))
    try:
        if cancel_stage in {"after_create", "live_start", "broadcast"}:
            await asyncio.wait_for(async_entered.wait(), timeout=5.0)
        else:
            assert await asyncio.to_thread(thread_entered.wait, 5.0)
        task.cancel()
        thread_release.set()
        async_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)

        meetings = store.list(limit=10)["items"]
        assert len(meetings) == 1
        expected_state = "interrupted" if cancel_stage in {"recording_commit", "broadcast"} else "capture_failed"
        assert meetings[0]["state"] == expected_state
        assert meetings[0]["errorCode"] == "meeting_start_canceled"
        assert store.active() is None
        assert controller._meeting_recorders == {}
        assert controller._meeting_live_transcribers == {}
        assert controller.capture_watchdogs == {}
        assert controller.prewarm_paused is False
        assert native_active is False
        if cancel_stage in {"live_start", "native_start", "recording_commit", "broadcast"}:
            assert native_stops == 1
        else:
            assert native_stops == 0
        for recorder in TrackingRecorder.instances:
            assert recorder.started is False
            assert recorder.stop_count == 1
        for live in lives:
            assert live.stop_count == 1
    finally:
        thread_release.set()
        async_release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        database._close_all_connections()


@pytest.mark.asyncio
async def test_repeated_start_cancellation_waits_for_admission_release(monkeypatch, tmp_path):
    controller, store, _lives = _capture_cancellation_controller(
        monkeypatch,
        tmp_path,
        "repeated-cancel-start-release.db",
    )
    setup_entered = asyncio.Event()
    finish_setup = asyncio.Event()
    release_entered = asyncio.Event()
    finish_release = asyncio.Event()

    async def pause_at_boundary():
        controller.prewarm_paused = True
        setup_entered.set()
        await finish_setup.wait()

    original_release = web_api._release_persistent_audio

    async def gated_release(changed_controller, claim=None):
        release_entered.set()
        await finish_release.wait()
        return await original_release(changed_controller, claim)

    controller._pause_idle_mic_prewarm_for_meeting = pause_at_boundary
    monkeypatch.setattr(web_api, "_release_persistent_audio", gated_release)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings")
    task = asyncio.create_task(handler(_DirectRequest(app, payload={"title": "Cancel twice"})))
    await asyncio.wait_for(setup_entered.wait(), timeout=5.0)

    task.cancel()
    finish_setup.set()
    await asyncio.wait_for(release_entered.wait(), timeout=5.0)
    task.cancel()
    await asyncio.sleep(0)

    assert task.done() is False
    assert controller._audio_admission_store.active() is not None
    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert controller._audio_admission_store.active() is None
    assert store.list(limit=10)["items"][0]["state"] == "capture_failed"
    database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_state", ["paused", "interrupted"])
@pytest.mark.parametrize("cancel_stage", ["native_start", "broadcast"])
async def test_meeting_resume_cancellation_returns_to_owned_interrupted_state(
    monkeypatch, tmp_path, resume_state, cancel_stage
):
    boundary_timeout = 10.0
    controller, store, lives = _capture_cancellation_controller(
        monkeypatch, tmp_path, f"cancel-resume-{resume_state}-{cancel_stage}.db"
    )
    meeting = store.create(MeetingCreate(title=f"Resume {resume_state}"))
    store.transition(meeting["id"], "recording")
    store.transition(meeting["id"], resume_state)
    controller.prewarm_paused = resume_state == "paused"
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/resume")
    request = _DirectRequest(app, meeting_id=meeting["id"])
    async_entered = asyncio.Event()
    async_release = asyncio.Event()
    thread_entered = threading.Event()
    thread_release = threading.Event()
    native_active = False
    native_stops = 0

    if cancel_stage == "broadcast":

        async def broadcast_at_boundary(payload):
            controller.events.append(payload)
            if payload.get("type") == "meeting_state" and payload.get("meeting", {}).get("state") == "recording":
                async_entered.set()
                await async_release.wait()

        controller.broadcast = broadcast_at_boundary

    def shell_call(command, _payload, **_kwargs):
        nonlocal native_active, native_stops
        if command == "audioMeetingResume":
            if cancel_stage == "native_start":
                thread_entered.set()
                assert thread_release.wait(timeout=boundary_timeout)
            native_active = True
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(f"resume-{resume_state}-{cancel_stage}"),
            }
        if command == "audioMeetingStop":
            native_active = False
            native_stops += 1
            return {"success": True, "payload": {"stopped": True}}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    task = asyncio.create_task(handler(request))
    try:
        if cancel_stage == "native_start":
            assert await asyncio.to_thread(thread_entered.wait, boundary_timeout)
        else:
            await asyncio.wait_for(
                async_entered.wait(),
                timeout=boundary_timeout,
            )
        task.cancel()
        thread_release.set()
        async_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=boundary_timeout)

        persisted = store.get(meeting["id"])
        assert persisted["state"] == "interrupted"
        assert persisted["errorCode"] == "meeting_resume_canceled"
        assert store.active() is None
        assert controller._meeting_recorders == {}
        assert controller._meeting_live_transcribers == {}
        assert controller.capture_watchdogs == {}
        assert controller.prewarm_paused is False
        assert native_active is False
        assert native_stops == 1
        if cancel_stage == "native_start":
            assert TrackingRecorder.instances == []
            assert lives == []
        else:
            assert len(TrackingRecorder.instances) == 1
            assert TrackingRecorder.instances[0].stop_count == 1
            assert TrackingRecorder.instances[0].started is False
            assert len(lives) == 1
            assert lives[0].stop_count == 1
    finally:
        thread_release.set()
        async_release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        database._close_all_connections()


class FakeDiarizationComponent:
    installed = False
    busy = False

    def status(self):
        return {
            "available": True,
            "installed": self.installed,
            "engine": "sherpa-onnx",
            "version": "1.13.3",
            "segmentationModel": "pyannote-segmentation-3.0-int8",
            "embeddingModel": "3D-Speaker ERes2Net",
            "byteSize": 0,
            "license": "Apache-2.0",
        }

    async def status_async(self, *, force=False):
        assert force is False
        return self.status()

    async def install(self, _session):
        self.installed = True
        return self.status()

    def delete(self):
        self.installed = False

    async def delete_async(self):
        if self.busy:
            return False
        self.delete()
        return True


def _prepared_durable_import(
    tmp_path: Path,
    import_store: MeetingImportStore,
    *,
    import_id: str,
):
    record = import_store.create(
        import_id=import_id,
        source_filename="interview.wav",
        expected_bytes=4,
        profile_snapshot={
            "id": "test",
            "language": "de",
            "finalProvider": "openai_async",
            "analysisModel": "test-analysis",
            "audioRetentionDays": 0,
            "autoAnalyze": False,
        },
        metadata={"title": "Durable interview", "origin": "imported"},
    )
    return _prepare_synthetic_import(tmp_path, import_store, record)


def _prepare_synthetic_import(tmp_path, import_store, record):
    import_store.begin_receiving(record.id)
    source_root = tmp_path / "meeting-imports" / record.id
    source_root.mkdir(parents=True)
    source_path = source_root / "source.wav"
    source_path.write_bytes(b"RIFF")
    import_store.mark_received(
        record.id,
        relative_path=source_path.relative_to(tmp_path).as_posix(),
        byte_count=4,
        sha256=web_api.MeetingFinalizer._sha256_file(source_path),
    )
    import_store.transition(record.id, MeetingImportStatus.PROBING)
    import_store.transition(
        record.id,
        MeetingImportStatus.PREPARING,
        probe={"durationMs": 1_250},
    )
    normalized_path = source_root / "system.wav"
    with wave.open(str(normalized_path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 20_000)
    return import_store.mark_prepared(
        record.id,
        relative_path=normalized_path.relative_to(tmp_path).as_posix(),
        byte_count=normalized_path.stat().st_size,
        sha256=web_api.MeetingFinalizer._sha256_file(normalized_path),
        probe={"durationMs": 1_250},
    )


def _durable_import_controller(meeting_store, import_store):
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_import_store = import_store
    controller._meeting_store = meeting_store
    controller._is_listening = False
    controller._is_stopping = False
    controller._shutting_down = False
    controller._listening_lock = asyncio.Lock()
    controller._meeting_tasks = {}
    controller._meeting_import_tasks = {}
    controller._meeting_import_upload_tasks = {}
    controller._speaker_model = None
    controller._speaker_diarizer = None
    controller.events = []
    controller.scheduled = []

    async def broadcast(payload):
        controller.events.append(payload)

    controller.broadcast = broadcast
    controller.schedule_meeting_finalization = lambda meeting_id, **_kwargs: (
        controller.scheduled.append(meeting_id) or True
    )
    controller.schedule_meeting_analysis = lambda meeting_id, **_kwargs: controller.scheduled.append(meeting_id) or True
    return controller


@pytest.mark.asyncio
async def test_legacy_multipart_meeting_import_is_retired_in_favor_of_durable_protocol(
    monkeypatch,
):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    client = TestClient(TestServer(web_api.create_app(SimpleNamespace())))
    await client.start_server()
    try:
        response = await client.post(
            "/api/meetings/import",
            data=b"retired multipart payload",
            headers={"Content-Type": "multipart/form-data; boundary=retired"},
        )
        assert response.status == 410
        payload = await response.json()
        assert payload["apiVersion"] == web_api.REST_API_VERSION
        assert payload["createUrl"] == "/api/meeting-imports"
        assert "durable import" in payload["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_meeting_import_keeps_local_model_across_restart_and_workspace_commit(monkeypatch, tmp_path):
    from src import cohere_model as cohere

    database._close_all_connections()
    db_path = tmp_path / "import-model.db"
    monkeypatch.setattr(database, "_DB_PATH", db_path)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "onnx_local")
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", cohere.MODEL_ID)
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _provider: None)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    imports = MeetingImportStore(db_path)
    try:
        controller = _durable_import_controller(store, imports)
        app = web_api.create_app(controller)
        create = _route_handler(app, "POST", "/api/meeting-imports")
        response = await create(
            _DirectRequest(
                app,
                payload={
                    "filename": "sample.wav",
                    "byteSize": 4,
                    "expectedFinalProvider": "onnx_local",
                    "initialOnnxModel": "untrusted",
                },
            )
        )
        assert response.status == 201
        import_id = json.loads(response.body)["id"]
        record = imports.require(import_id)
        assert record.profile_snapshot["initialOnnxModel"] == cohere.MODEL_ID
        monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "soniox_async")
        monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "nemo-parakeet-tdt-0.6b-v3")
        assert not controller.is_onnx_model_in_use(cohere.MODEL_ID)
        controller._meeting_import_upload_tasks[import_id] = asyncio.current_task()
        assert controller.is_onnx_model_in_use(cohere.MODEL_ID)
        assert not controller.is_onnx_model_in_use(web_api.Config.ONNX_MODEL)
        controller._meeting_import_upload_tasks.clear()
        _prepare_synthetic_import(tmp_path, imports, record)
        assert controller.is_onnx_model_in_use(cohere.MODEL_ID)
        imports.close()
        imports = MeetingImportStore(db_path)
        worker = _durable_import_controller(store, imports)
        await worker._run_meeting_import(import_id)
        persisted = imports.require(import_id)
        assert persisted.status == MeetingImportStatus.FINALIZING
        assert worker.scheduled == [persisted.meeting_id]
        meeting = store.get(persisted.meeting_id)
        assert meeting["finalProvider"] == "onnx_local"
        finalizer = web_api.MeetingFinalizer(
            store, tmp_path, AsyncMock(), AsyncMock(), artifact_store=SimpleNamespace()
        )
        route = finalizer._frozen_meeting_route(meeting)
        assert (route.provider, route.model) == ("onnx_local", cohere.MODEL_ID)
        assert meeting["captureMetadata"]["initialOnnxModel"] == cohere.MODEL_ID
        assert meeting["captureMetadata"]["importId"] == import_id
        assert worker.is_onnx_model_in_use(cohere.MODEL_ID)
    finally:
        imports.close()
        database._close_all_connections()


@pytest.mark.parametrize("state", ["starting", "recording", "paused", "stopping", "finalizing", "analyzing"])
def test_active_local_meeting_reserves_only_its_frozen_recognizer_until_analysis(state):
    from src import cohere_model as cohere

    meeting = {
        "state": state,
        "finalProvider": "onnx_local",
        "captureMetadata": {"initialOnnxModel": cohere.MODEL_ID},
    }
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_store = SimpleNamespace(active=lambda: meeting)
    controller._meeting_import_store = SimpleNamespace(list_unfinished=lambda: [])
    assert controller.is_onnx_model_in_use(cohere.MODEL_ID) is (state != "analyzing")
    assert not controller.is_onnx_model_in_use("parakeet-primeline")
    meeting["finalProvider"] = "soniox_async"
    assert not controller.is_onnx_model_in_use(cohere.MODEL_ID)


@pytest.mark.asyncio
async def test_durable_meeting_import_commits_upload_before_background_processing(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meeting-import-api.db")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "openai_async")
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _provider: None)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller._speaker_diarizer = FakeDiarizationComponent()
    controller._downloads_dir = tmp_path / "downloads"
    controller._meeting_import_store = MeetingImportStore(tmp_path / "meeting-import-api.db")
    controller._meeting_import_tasks = {}
    controller.scheduled_imports = []
    controller.schedule_meeting_import = lambda import_id: controller.scheduled_imports.append(import_id) or True

    async def broadcast_import(record, progress, status):
        controller.events.append({"record": record, "progress": progress, "status": status})

    controller._broadcast_meeting_import = broadcast_import
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        created = await client.post(
            "/api/meeting-imports",
            json={
                "filename": "Customer interview.webm",
                "byteSize": 4096,
                "title": "Customer interview",
                "language": "de",
                "profileId": "soniox-balanced",
            },
        )
        assert created.status == 201
        created_payload = await created.json()
        import_id = created_payload["id"]
        assert created_payload["state"] == "created"
        assert created_payload["uploadUrl"].endswith(f"/{import_id}/content")

        uploaded = await client.put(
            f"/api/meeting-imports/{import_id}/content",
            data=b"a" * 4096,
            headers={"Content-Type": "audio/webm"},
        )
        assert uploaded.status == 202
        uploaded_payload = await uploaded.json()
        assert uploaded_payload["state"] == "received"
        assert controller.scheduled_imports == [import_id]
        persisted = controller._meeting_import_store.require(import_id)
        assert "initialOnnxModel" not in persisted.profile_snapshot
        assert persisted.status == MeetingImportStatus.RECEIVED
        assert persisted.original_bytes == 4096
        assert (tmp_path / persisted.original_relative_path).read_bytes() == b"a" * 4096

        replayed = await client.put(
            f"/api/meeting-imports/{import_id}/content",
            data=b"b" * 4096,
            headers={"Content-Type": "audio/webm"},
        )
        assert replayed.status == 202
        replayed_payload = await replayed.json()
        assert replayed_payload["state"] == "received"
        unchanged = controller._meeting_import_store.require(import_id)
        assert unchanged.status == MeetingImportStatus.RECEIVED
        assert unchanged.original_sha256 == persisted.original_sha256
        assert (tmp_path / unchanged.original_relative_path).read_bytes() == b"a" * 4096
    finally:
        await client.close()
        controller._meeting_import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_import_collection_recovers_jobs_without_exposing_staging_details(monkeypatch, tmp_path):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    import_store = MeetingImportStore(tmp_path / "meeting-import-list.db")
    active = import_store.create(
        import_id="active-import",
        source_filename="Board review.wav",
        expected_bytes=4,
        profile_snapshot={"id": "balanced", "language": "de", "apiKey": "must-not-leak"},
        metadata={"title": "Board review", "origin": "imported"},
    )
    import_store.begin_receiving(active.id)
    import_store.mark_received(
        active.id,
        relative_path="meeting-imports/active-import/source.wav",
        byte_count=4,
        sha256="a" * 64,
    )
    failed = import_store.create(
        import_id="failed-import",
        source_filename="Interview.mp3",
        expected_bytes=8,
        profile_snapshot={"id": "balanced", "language": "en"},
        metadata={"title": "Interview", "origin": "imported"},
    )
    import_store.mark_failed(
        failed.id,
        error_code="decode_failed",
        error_message=r"C:\Users\private\recording.mp3 sk-test-secret",
    )
    retryable = import_store.create(
        import_id="retryable-import",
        source_filename="Planning.wav",
        expected_bytes=4,
        profile_snapshot={"id": "balanced", "language": "en"},
        metadata={"title": "Planning", "origin": "imported"},
    )
    import_store.begin_receiving(retryable.id)
    import_store.mark_received(
        retryable.id,
        relative_path="meeting-imports/retryable-import/source.wav",
        byte_count=4,
        sha256="b" * 64,
    )
    import_store.transition(retryable.id, MeetingImportStatus.PROBING)
    import_store.transition(retryable.id, MeetingImportStatus.PREPARING)
    import_store.mark_prepared(
        retryable.id,
        relative_path="meeting-imports/retryable-import/system.wav",
        byte_count=44,
        sha256="c" * 64,
        probe={"durationMs": 1_000},
    )
    import_store.transition(retryable.id, MeetingImportStatus.COMMITTING, meeting_id="meeting-retryable")
    import_store.mark_failed(
        retryable.id,
        error_code="finalization_failed",
        error_message="Final processing stopped.",
    )
    controller = object.__new__(web_api.ScriberWebController)
    controller._meeting_import_store = import_store
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.get("/api/meeting-imports?limit=10")
        assert response.status == 200
        payload = await response.json()
        assert payload["apiVersion"] == web_api.REST_API_VERSION
        assert [item["id"] for item in payload["items"]] == [
            active.id,
            retryable.id,
            failed.id,
        ]
        assert payload["items"][0]["state"] == "received"
        assert payload["items"][0]["canCancel"] is True
        assert payload["items"][1]["canRetry"] is True
        assert payload["items"][1]["meetingId"] == "meeting-retryable"
        assert payload["items"][2]["canRetry"] is False
        serialized = str(payload)
        assert "relativePath" not in serialized
        assert "sha256" not in serialized
        assert "profileSnapshot" not in serialized
        assert "C:\\Users\\private" not in serialized
        assert "sk-test-secret" not in serialized

        invalid = await client.get("/api/meeting-imports?limit=not-a-number")
        assert invalid.status == 400
    finally:
        await client.close()
        import_store.close()


@pytest.mark.asyncio
async def test_durable_import_worker_commits_workspace_and_enters_shared_finalizer(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "durable-worker.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api, "require_media_tool", lambda _name: "ffmpeg")
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _path: 1.25)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "durable-worker.db")
    record = import_store.create(
        source_filename="interview.wav",
        expected_bytes=4,
        profile_snapshot={
            "id": "test",
            "language": "de",
            "finalProvider": "openai_async",
            "analysisModel": "test-analysis",
            "audioRetentionDays": 0,
            "autoAnalyze": False,
        },
        metadata={"title": "Durable interview", "origin": "imported"},
    )
    import_store.begin_receiving(record.id)
    source_root = tmp_path / "meeting-imports" / record.id
    source_root.mkdir(parents=True)
    source_path = source_root / "source.wav"
    source_path.write_bytes(b"RIFF")
    import_store.mark_received(
        record.id,
        relative_path=source_path.relative_to(tmp_path).as_posix(),
        byte_count=4,
        sha256=web_api.MeetingFinalizer._sha256_file(source_path),
    )

    class PreparedAudioProcess:
        returncode = 0

        def __init__(self, destination: Path):
            self.destination = destination

        async def communicate(self):
            with wave.open(str(self.destination), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16_000)
                output.writeframes(b"\0\0" * 20_000)
            return b"", b""

        def kill(self):
            self.returncode = -1

        async def wait(self):
            return self.returncode

    async def fake_subprocess(*args, **_kwargs):
        return PreparedAudioProcess(Path(args[-1]))

    monkeypatch.setattr(web_api.asyncio, "create_subprocess_exec", fake_subprocess)
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_import_store = import_store
    controller._meeting_store = meeting_store
    controller._is_listening = False
    controller._is_stopping = False
    controller._meeting_tasks = {}
    controller._meeting_import_tasks = {}
    events = []
    scheduled = []

    async def broadcast(payload):
        events.append(payload)

    controller.broadcast = broadcast
    controller.schedule_meeting_finalization = lambda meeting_id, **_kwargs: scheduled.append(meeting_id) or True
    await controller._run_meeting_import(record.id)

    persisted = import_store.require(record.id)
    assert persisted.status == MeetingImportStatus.FINALIZING
    assert persisted.meeting_id in scheduled
    meeting = meeting_store.get(persisted.meeting_id)
    assert meeting["state"] == "finalizing"
    assert meeting["origin"] == "imported"
    assert meeting["transcriptionMode"] == "final_only"
    assert meeting["liveProvider"] == "file-import"
    assert meeting["consentConfirmed"] is False
    assert meeting["captureMetadata"]["importId"] == record.id
    chunks = meeting_store.audio_chunks(persisted.meeting_id, "system")
    assert len(chunks) == 1
    assert (tmp_path / "meetings" / chunks[0]["relativePath"]).is_file()
    assert any(event.get("type") == "meeting_import_progress" for event in events)
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_durable_import_rejects_audio_beyond_the_final_provider_duration(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "duration-limit-import.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _path: 8_101.0)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "duration-limit-import.db")
    record = import_store.create(
        source_filename="long-interview.wav",
        expected_bytes=4,
        profile_snapshot={
            "id": "test",
            "language": "de",
            "finalProvider": "gladia_async",
            "analysisModel": "test-analysis",
            "audioRetentionDays": 0,
            "autoAnalyze": False,
        },
        metadata={"title": "Long interview", "origin": "imported"},
    )
    import_store.begin_receiving(record.id)
    source_root = tmp_path / "meeting-imports" / record.id
    source_root.mkdir(parents=True)
    source_path = source_root / "source.wav"
    source_path.write_bytes(b"RIFF")
    import_store.mark_received(
        record.id,
        relative_path=source_path.relative_to(tmp_path).as_posix(),
        byte_count=4,
        sha256=web_api.MeetingFinalizer._sha256_file(source_path),
    )
    controller = _durable_import_controller(meeting_store, import_store)

    await controller._run_meeting_import(record.id)

    persisted = import_store.require(record.id)
    assert persisted.status == MeetingImportStatus.FAILED
    assert "up to 135 minutes" in persisted.error_message
    assert controller.scheduled == []
    assert not source_root.exists()
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_durable_import_shutdown_keeps_waiting_job_recoverable(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "shutdown-import.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "shutdown-import.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="shutdown-waiting")
    controller = _durable_import_controller(meeting_store, import_store)
    controller._is_listening = True
    entered_wait = asyncio.Event()

    async def broadcast(payload):
        controller.events.append(payload)
        if payload.get("type") == "meeting_import_progress":
            entered_wait.set()

    controller.broadcast = broadcast
    task = asyncio.create_task(controller._run_meeting_import(waiting.id))
    await asyncio.wait_for(entered_wait.wait(), timeout=5.0)
    controller._shutting_down = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    persisted = import_store.require(waiting.id)
    assert persisted.status == MeetingImportStatus.WAITING_FOR_WORKSPACE
    assert persisted.cancel_requested is False
    assert (tmp_path / persisted.original_relative_path).is_file()
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_durable_import_recovers_claim_before_meeting_creation(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "claim-recovery.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "claim-recovery.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="claim-recovery")
    claimed_meeting_id = "1" * 32
    import_store.transition(
        waiting.id,
        MeetingImportStatus.COMMITTING,
        expected_status=MeetingImportStatus.WAITING_FOR_WORKSPACE,
        meeting_id=claimed_meeting_id,
    )
    controller = _durable_import_controller(meeting_store, import_store)

    await controller._run_meeting_import(waiting.id)

    persisted = import_store.require(waiting.id)
    assert persisted.status == MeetingImportStatus.FINALIZING
    assert persisted.meeting_id == claimed_meeting_id
    assert meeting_store.get(claimed_meeting_id)["state"] == "finalizing"
    assert meeting_store.list(limit=10)["total"] == 1
    assert not (tmp_path / "meeting-imports" / waiting.id).exists()
    assert (tmp_path / persisted.normalized_relative_path).is_file()
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_durable_import_recovers_directory_move_before_job_transition(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "move-recovery.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "move-recovery.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="move-recovery")
    meeting_id = "2" * 32
    claimed = import_store.transition(
        waiting.id,
        MeetingImportStatus.COMMITTING,
        meeting_id=meeting_id,
    )
    meeting_store.create(
        MeetingCreate(
            title="Recovered import",
            origin="imported",
            capture_metadata={"importId": waiting.id},
        ),
        meeting_id=meeting_id,
    )
    destination = tmp_path / "meetings" / meeting_id / "import"
    destination.parent.mkdir(parents=True)
    (tmp_path / "meeting-imports" / waiting.id).replace(destination)
    assert meeting_store.recover_interrupted() == 1
    controller = _durable_import_controller(meeting_store, import_store)

    await controller._run_meeting_import(claimed.id)

    persisted = import_store.require(claimed.id)
    assert persisted.status == MeetingImportStatus.FINALIZING
    assert persisted.original_relative_path.startswith(f"meetings/{meeting_id}/import/")
    assert meeting_store.list(limit=10)["total"] == 1
    assert meeting_store.get(meeting_id)["state"] == "finalizing"
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_durable_import_pre_finalization_failure_removes_workspace(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "cleanup-failure.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "cleanup-failure.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="cleanup-failure")
    claimed = import_store.transition(
        waiting.id,
        MeetingImportStatus.COMMITTING,
        meeting_id="3" * 32,
    )
    (tmp_path / claimed.normalized_relative_path).write_bytes(b"changed-after-hash")
    controller = _durable_import_controller(meeting_store, import_store)

    await controller._run_meeting_import(claimed.id)

    persisted = import_store.require(claimed.id)
    assert persisted.status == MeetingImportStatus.FAILED
    assert persisted.error_code == "ValueError"
    with pytest.raises(web_api.MeetingNotFound):
        meeting_store.get(claimed.meeting_id)
    assert not (tmp_path / "meetings" / claimed.meeting_id).exists()
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_finalizing_recovery_failure_preserves_workspace_for_discard(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "finalizing-recovery.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "finalizing-recovery.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="finalizing-recovery")
    meeting_id = "6" * 32
    import_store.transition(waiting.id, MeetingImportStatus.COMMITTING, meeting_id=meeting_id)
    meeting_store.create(
        MeetingCreate(
            title="Broken finalizing import",
            origin="imported",
            capture_metadata={"importId": waiting.id},
        ),
        meeting_id=meeting_id,
    )
    meeting_store.transition(meeting_id, "finalizing")
    destination = tmp_path / "meetings" / meeting_id / "import"
    destination.parent.mkdir(parents=True)
    (tmp_path / "meeting-imports" / waiting.id).replace(destination)
    import_store.transition(
        waiting.id,
        MeetingImportStatus.FINALIZING,
        original_relative_path=(destination / "source.wav").relative_to(tmp_path).as_posix(),
        normalized_relative_path=(destination / "system.wav").relative_to(tmp_path).as_posix(),
    )
    controller = _durable_import_controller(meeting_store, import_store)

    await controller._run_meeting_import(waiting.id)

    assert import_store.require(waiting.id).status == MeetingImportStatus.FAILED
    assert meeting_store.get(meeting_id)["state"] == "finalization_failed"
    assert (destination / "source.wav").is_file()
    assert (destination / "system.wav").is_file()
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_cancel_after_workspace_claim_returns_meeting_handoff(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "cancel-claim.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "cancel-claim.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="cancel-claim")
    claimed = import_store.transition(
        waiting.id,
        MeetingImportStatus.COMMITTING,
        meeting_id="4" * 32,
    )
    controller = _durable_import_controller(meeting_store, import_store)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.delete(f"/api/meeting-imports/{claimed.id}")
        payload = await response.json()
        assert response.status == 409
        assert payload["meetingId"] == claimed.meeting_id
        assert import_store.require(claimed.id).status == MeetingImportStatus.COMMITTING
        assert import_store.require(claimed.id).cancel_requested is False
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_cancel_waits_for_active_upload_before_removing_staging(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "cancel-upload.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "cancel-upload.db")
    record = import_store.create(
        import_id="cancel-upload",
        source_filename="long.wav",
        expected_bytes=2 * 1024 * 1024,
        profile_snapshot={"id": "test", "finalProvider": "openai_async"},
    )
    controller = _durable_import_controller(meeting_store, import_store)
    receiving = asyncio.Event()

    async def broadcast(payload):
        controller.events.append(payload)
        if payload.get("type") == "meeting_import_progress" and payload.get("phase") == "receiving":
            receiving.set()

    controller.broadcast = broadcast
    release_upload = asyncio.Event()

    async def slow_body():
        yield b"a" * (1024 * 1024)
        await release_upload.wait()
        yield b"b" * (1024 * 1024)

    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    upload_task = asyncio.create_task(
        client.put(
            f"/api/meeting-imports/{record.id}/content",
            data=slow_body(),
            headers={"Content-Type": "audio/wav"},
        )
    )
    try:
        await asyncio.wait_for(receiving.wait(), timeout=5.0)
        response = await client.delete(f"/api/meeting-imports/{record.id}")
        assert response.status == 200
        assert (await response.json())["state"] == "canceled"
        assert import_store.require(record.id).status == MeetingImportStatus.CANCELED
        assert not (tmp_path / "meeting-imports" / record.id).exists()
    finally:
        release_upload.set()
        await asyncio.gather(upload_task, return_exceptions=True)
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_shutdown_after_received_preserves_accepted_import_source(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "shutdown-received.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "shutdown-received.db")
    record = import_store.create(
        import_id="shutdown-received",
        source_filename="accepted.wav",
        expected_bytes=4,
        profile_snapshot={"id": "test", "finalProvider": "openai_async"},
    )
    controller = _durable_import_controller(meeting_store, import_store)
    controller.schedule_meeting_import = lambda _import_id: True
    accepted = asyncio.Event()
    hold_response = asyncio.Event()

    async def broadcast(payload):
        controller.events.append(payload)
        if payload.get("type") == "meeting_import_progress" and payload.get("phase") == "received":
            accepted.set()
            await hold_response.wait()

    controller.broadcast = broadcast
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    request_task = asyncio.create_task(
        client.put(
            f"/api/meeting-imports/{record.id}/content",
            data=b"RIFF",
            headers={"Content-Type": "audio/wav"},
        )
    )
    try:
        await asyncio.wait_for(accepted.wait(), timeout=5.0)
        controller._shutting_down = True
        handler = controller._meeting_import_upload_tasks[record.id]
        handler.cancel()
        await asyncio.gather(request_task, return_exceptions=True)

        persisted = import_store.require(record.id)
        assert persisted.status == MeetingImportStatus.RECEIVED
        accepted_path = tmp_path / persisted.original_relative_path
        assert accepted_path.is_file()
        assert accepted_path.read_bytes() == b"RIFF"
    finally:
        hold_response.set()
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_post_commit_bookkeeping_failure_never_deletes_accepted_import(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "accepted-bookkeeping.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "accepted-bookkeeping.db")
    record = import_store.create(
        import_id="accepted-bookkeeping",
        source_filename="accepted.wav",
        expected_bytes=4,
        profile_snapshot={"id": "test", "finalProvider": "openai_async"},
    )
    controller = _durable_import_controller(meeting_store, import_store)

    def fail_schedule(_import_id):
        raise RuntimeError("synthetic scheduler bookkeeping failure")

    controller.schedule_meeting_import = fail_schedule
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.put(
            f"/api/meeting-imports/{record.id}/content",
            data=b"RIFF",
            headers={"Content-Type": "audio/wav"},
        )
        assert response.status == 202
        persisted = import_store.require(record.id)
        assert persisted.status == MeetingImportStatus.RECEIVED
        assert (tmp_path / persisted.original_relative_path).read_bytes() == b"RIFF"
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_finalizer_failure_updates_durable_import_and_retry_reopens_it(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "finalizer-failure.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "finalizer-failure.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="finalizer-failure")
    import_store.transition(waiting.id, MeetingImportStatus.COMMITTING, meeting_id="5" * 32)
    controller = _durable_import_controller(meeting_store, import_store)
    await controller._run_meeting_import(waiting.id)

    async def fail_finalizer(_self, _meeting_id, _progress):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(web_api.MeetingFinalizer, "run", fail_finalizer)
    await controller._run_meeting_finalization("5" * 32)
    failed = import_store.require(waiting.id)
    assert failed.status == MeetingImportStatus.FAILED
    assert failed.error_code == "RuntimeError"
    assert meeting_store.get("5" * 32)["state"] == "finalization_failed"

    controller.schedule_meeting_finalization = lambda _meeting_id, **_kwargs: True
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(f"/api/meetings/{'5' * 32}/retry")
        assert response.status == 202
        reopened = import_store.require(waiting.id)
        assert reopened.status == MeetingImportStatus.FINALIZING
        assert reopened.error_code == ""
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_analysis_output_limit_failure_persists_safe_public_guidance(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "analysis-output-limit.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    meeting = meeting_store.create(MeetingCreate(title="Long analysis"))
    meeting_store.transition(meeting["id"], "finalizing")
    import_store = MeetingImportStore(tmp_path / "analysis-output-limit.db")
    controller = _durable_import_controller(meeting_store, import_store)

    class OutputLimitedFinalizer:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        async def run(meeting_id, _progress):
            meeting_store.transition(meeting_id, "analyzing")
            raise summarization.SummaryOutputLimitError("minimax hit max_tokens with private provider diagnostics")

    monkeypatch.setattr(web_api, "MeetingFinalizer", OutputLimitedFinalizer)

    await controller._run_meeting_finalization(meeting["id"])

    failed = meeting_store.get(meeting["id"])
    assert failed["state"] == "analysis_failed"
    assert failed["errorCode"] == "meeting_analysis_incomplete_response"
    assert failed["errorMessage"] == (
        "The AI service did not return a complete meeting brief. "
        "Your transcript, recording, speaker names, and notes are safe."
    )
    assert "minimax" not in failed["errorMessage"]
    assert "max_tokens" not in failed["errorMessage"]

    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_finalization_preloads_and_builds_its_pipeline_off_the_event_loop(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "pipeline-off-loop.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    meeting = meeting_store.create(MeetingCreate(title="Off loop", final_provider="gladia_async", auto_analyze=False))
    meeting_store.transition(meeting["id"], "finalizing")
    import_store = MeetingImportStore(tmp_path / "pipeline-off-loop.db")
    controller = _durable_import_controller(meeting_store, import_store)
    events = []

    def build(**_kwargs):
        events.append(("build", threading.get_ident()))
        raise RuntimeError("fixture stops before the provider")

    async def one_track(_self, _meeting_id):
        events.append(("prepare", threading.get_ident()))
        return {"microphone": PreparedMeetingTrack(tmp_path / "mic.flac", 1_000, 0, 16_000, "0" * 64)}

    monkeypatch.setattr(web_api, "_preload_scriber_pipeline_runtime", lambda: events.append(("preload", 0)))
    monkeypatch.setattr(web_api, "_create_scriber_pipeline", build)
    monkeypatch.setattr(web_api.MeetingFinalizer, "_prepare_captured_tracks", one_track)
    monkeypatch.setattr(web_api.MeetingFinalizer, "_consolidate_audio_assets", AsyncMock())
    await controller._run_meeting_finalization(meeting["id"])

    assert [name for name, _thread in events] == ["preload", "prepare", "build"]
    assert events[2][1] != threading.get_ident()
    assert meeting_store.get(meeting["id"])["state"] == "finalization_failed"
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_finalization_progress_is_persisted_before_websocket_broadcast(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meeting-progress.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Persistent progress"))
    store.transition(meeting["id"], "finalizing")
    callback_seen = asyncio.Event()
    release = asyncio.Event()
    late_callback_seen = asyncio.Event()
    hold_finalizer = asyncio.Event()
    events = []

    class BlockingFinalizer:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        async def run(meeting_id, progress):
            await progress("Creating canonical transcript", 0.42)
            callback_seen.set()
            await release.wait()
            store.transition(meeting_id, "ready")
            await progress("Meeting ready", 1.0)
            late_callback_seen.set()
            await hold_finalizer.wait()
            return store.get(meeting_id)

    async def broadcast(payload):
        events.append(payload)

    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_store = store
    controller._speaker_model = None
    controller._speaker_diarizer = None
    controller._transcript_artifacts = None
    controller.broadcast = broadcast
    monkeypatch.setattr(web_api, "MeetingFinalizer", BlockingFinalizer)

    task = asyncio.create_task(controller._run_meeting_finalization(meeting["id"]))
    try:
        await asyncio.wait_for(callback_seen.wait(), timeout=5.0)
        expected = {
            "phase": "finalize",
            "progress": 0.42,
            "status": "Creating canonical transcript",
        }
        for payload in (
            store.get(meeting["id"]),
            store.active(),
            store.list()["items"][0],
            store.detail(meeting["id"]),
        ):
            assert payload["processingProgress"] is not None
            assert {key: payload["processingProgress"][key] for key in expected} == expected
            assert payload["processingProgress"]["updatedAt"]
        assert events[-1]["type"] == "meeting_finalize_progress"
        assert events[-1]["progress"] == pytest.approx(0.42)
        assert events[-1]["status"] == "Creating canonical transcript"
        event_count = len(events)
        release.set()
        await asyncio.wait_for(late_callback_seen.wait(), timeout=5.0)
        assert len(events) == event_count
        assert store.get(meeting["id"])["processingProgress"] is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        database._close_all_connections()


@pytest.mark.asyncio
async def test_import_recovery_projects_analysis_failure_to_retryable_failed_job(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "analysis-crash-import.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    import_store = MeetingImportStore(tmp_path / "analysis-crash-import.db")
    waiting = _prepared_durable_import(tmp_path, import_store, import_id="analysis-crash-import")
    meeting_id = "6" * 32
    import_store.transition(waiting.id, MeetingImportStatus.COMMITTING, meeting_id=meeting_id)
    controller = _durable_import_controller(meeting_store, import_store)
    await controller._run_meeting_import(waiting.id)
    assert import_store.require(waiting.id).status == MeetingImportStatus.FINALIZING
    meeting_store.transition(meeting_id, "analyzing")
    meeting_store.transition(
        meeting_id,
        "analysis_failed",
        error_code="process_interrupted_during_analysis",
        error_message="Canonical transcript is intact.",
    )

    await controller._run_meeting_import(waiting.id)

    failed = import_store.require(waiting.id)
    assert failed.status == MeetingImportStatus.FAILED
    assert failed.error_code == "process_interrupted_during_analysis"
    assert failed.error_message == "Canonical transcript is intact."
    assert failed.meeting_id == meeting_id
    import_store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_analysis_retry_atomically_uses_current_configured_model(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "analysis-retry-model.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "MEETING_ANALYSIS_MODEL", "gpt-5-mini")
    monkeypatch.setattr(web_api.Config, "OPENAI_API_KEY", "configured-key")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Retry with new model", analysis_model="gemini-flash-latest"))
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "analyzing")
    store.transition(meeting["id"], "analysis_failed")
    import_store = MeetingImportStore(tmp_path / "analysis-retry-model.db")
    controller = FakeController(store)
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(f"/api/meetings/{meeting['id']}/retry")
        payload = await response.json()

        assert response.status == 202
        assert payload["state"] == "analyzing"
        assert payload["analysisModel"] == "gpt-5-mini"
        assert store.get(meeting["id"])["analysisModel"] == "gpt-5-mini"
        assert controller.analysis_scheduled == [meeting["id"]]
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_cancelled_analysis_retry_atomically_restores_previous_model_state_and_error(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "analysis-retry-cancel-rollback.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "OPENAI_API_KEY", "configured-key")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(
        MeetingCreate(
            title="Cancelled analysis retry",
            analysis_model="gemini-flash-latest",
        )
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "analyzing")
    store.transition(
        meeting["id"],
        "analysis_failed",
        error_code="meeting_analysis_provider_failed",
        error_message="The summary provider could not complete this meeting.",
    )
    import_store = MeetingImportStore(tmp_path / "analysis-retry-cancel-rollback.db")
    controller = FakeController(store)
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    transition_entered = threading.Event()
    release_transition = threading.Event()
    original_transition = store.transition

    def blocking_transition(meeting_id, new_state, **kwargs):
        result = original_transition(meeting_id, new_state, **kwargs)
        if new_state == "analyzing" and kwargs.get("analysis_model") == "gpt-5-mini":
            transition_entered.set()
            assert release_transition.wait(timeout=5)
        return result

    store.transition = blocking_transition

    def schedule_analysis(meeting_id, *, start_gate):
        async def wait_for_start():
            await start_gate.wait()

        controller._meeting_tasks[meeting_id] = asyncio.create_task(wait_for_start())
        return True

    controller.schedule_meeting_analysis = schedule_analysis
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/retry")
    request = _DirectRequest(
        app,
        meeting_id=meeting["id"],
        payload={"analysisModel": "gpt-5-mini"},
    )
    request.can_read_body = True
    request_task = asyncio.create_task(handler(request))
    try:
        assert await asyncio.wait_for(asyncio.to_thread(transition_entered.wait, 5), timeout=6)
        request_task.cancel()
        release_transition.set()
        with pytest.raises(asyncio.CancelledError):
            await request_task

        persisted = store.get(meeting["id"])
        assert persisted["state"] == "analysis_failed"
        assert persisted["analysisModel"] == "gemini-flash-latest"
        assert persisted["errorCode"] == "meeting_analysis_provider_failed"
        assert persisted["errorMessage"] == "The summary provider could not complete this meeting."
        assert controller._meeting_tasks[meeting["id"]].cancelled()
    finally:
        release_transition.set()
        if not request_task.done():
            request_task.cancel()
            await asyncio.gather(request_task, return_exceptions=True)
        await asyncio.gather(*controller._meeting_tasks.values(), return_exceptions=True)
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_retry_does_not_mutate_state_while_previous_task_is_still_owned(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "retry-owned.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    meeting_store = MeetingStore()
    meeting_store.initialize()
    meeting = meeting_store.create(MeetingCreate(title="Retry race"))
    meeting_store.transition(meeting["id"], "finalizing")
    meeting_store.transition(
        meeting["id"],
        "finalization_failed",
        error_code="provider_failed",
        error_message="Provider failed.",
    )
    import_store = MeetingImportStore(tmp_path / "retry-owned.db")
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_store = meeting_store
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    controller._loop = asyncio.get_running_loop()
    blocker = asyncio.Event()
    owned_task = asyncio.create_task(blocker.wait())
    controller._meeting_tasks[meeting["id"]] = owned_task

    async def broadcast(_payload):
        return None

    controller.broadcast = broadcast
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(f"/api/meetings/{meeting['id']}/retry")
        assert response.status == 409
        assert meeting_store.get(meeting["id"])["state"] == "finalization_failed"
        assert controller._meeting_tasks[meeting["id"]] is owned_task
    finally:
        owned_task.cancel()
        await asyncio.gather(owned_task, return_exceptions=True)
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_local_initial_retry_checks_the_admitted_model_before_reserving_work(monkeypatch, tmp_path):
    from src import cohere_model as cohere

    database._close_all_connections()
    db_path = tmp_path / "initial-model-retry.db"
    monkeypatch.setattr(database, "_DB_PATH", db_path)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "nemo-parakeet-tdt-0.6b-v3")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(
        MeetingCreate(
            title="Retry local meeting",
            final_provider="onnx_local",
            capture_metadata={"initialOnnxModel": cohere.MODEL_ID},
        )
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "finalization_failed")
    checked = []

    def readiness(provider, *, model=None):
        checked.append((provider, model))
        return cohere.MISSING_ERROR if model == cohere.MODEL_ID else None

    monkeypatch.setattr(web_api, "_provider_readiness_error", readiness)
    controller = FakeController(store)
    app = web_api.create_app(controller)
    retry = _route_handler(app, "POST", "/api/meetings/{id}/retry")
    request = _DirectRequest(app, meeting_id=meeting["id"], payload={"finalProvider": "onnx_local"})
    request.can_read_body = True
    try:
        response = await retry(request)
        assert response.status == 409
        assert json.loads(response.body)["message"] == cohere.MISSING_ERROR
        assert checked == [("onnx_local", cohere.MODEL_ID)]
        assert store.get(meeting["id"])["state"] == "finalization_failed"
        assert not controller.scheduled
    finally:
        database._close_all_connections()


@pytest.mark.asyncio
async def test_finalization_retry_can_switch_to_a_ready_compatible_provider(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "retry-provider.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(
        MeetingCreate(
            title="Switch final provider",
            final_provider="gladia_async",
        )
    )
    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=0,
        relative_path="retry-provider/system.wav",
        started_at_ms=0,
        ended_at_ms=9_000_000,
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    store.reserve_full_reprocess(
        meeting["id"],
        final_provider="gladia_async",
        final_model="pre-recorded-v2",
        analysis_model="gpt-5-mini",
        voice_library_enabled=False,
    )
    store.transition(meeting["id"], "finalization_failed")
    import_store = MeetingImportStore(tmp_path / "retry-provider.db")
    controller = FakeController(store)
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        rejected = await client.post(
            f"/api/meetings/{meeting['id']}/retry",
            json={"finalProvider": "gladia_async"},
        )
        assert rejected.status == 409
        assert store.get(meeting["id"])["finalProvider"] == "gladia_async"
        assert store.get(meeting["id"])["state"] == "finalization_failed"

        accepted = await client.post(
            f"/api/meetings/{meeting['id']}/retry",
            json={"finalProvider": "deepgram_async"},
        )
        payload = await accepted.json()
        assert accepted.status == 202
        assert payload["state"] == "finalizing"
        assert payload["finalProvider"] == "deepgram_async"
        assert store.get(meeting["id"])["finalProvider"] == "deepgram_async"
        assert store.get(meeting["id"])["captureMetadata"]["reprocessFinalModel"] == web_api.provider_batch_model(
            "deepgram_async"
        )
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider, frozen_model, retained_mix_ms, expected_error",
    [
        ("mistral_async", "voxtral-mini-2602", 0, None),
        ("mistral_async", "voxtral-mini-2602", 10_800_001, "180 minutes"),
        ("onnx_local", "nemo-parakeet-tdt-0.6b-v3", 0, None),
        ("onnx_local", "cohere-transcribe-2", 0, "Download Cohere Transcribe 2"),
    ],
)
async def test_full_reprocess_retry_checks_availability_and_duration_of_its_frozen_model(
    monkeypatch, tmp_path, provider, frozen_model, retained_mix_ms, expected_error
):
    from src import cohere_model as cohere, onnx_stt

    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "retry-frozen-model.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    if provider == "onnx_local":
        current = "nemo-parakeet-tdt-0.6b-v3" if frozen_model == cohere.MODEL_ID else cohere.MODEL_ID
        monkeypatch.setattr(web_api.Config, "ONNX_MODEL", current)
        monkeypatch.setattr(onnx_stt, "is_onnx_available", lambda: True)
        monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda name: name != cohere.MODEL_ID)
    else:
        monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
        monkeypatch.setattr(web_api.Config, "MISTRAL_ASYNC_MODEL", "voxtral-mini-2507")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(
        MeetingCreate(
            title="Keep the frozen transcription route",
            final_provider=provider,
        )
    )
    store.add_audio_chunk(
        meeting["id"],
        source="system",
        sequence=0,
        relative_path="retry-frozen-model/system.wav",
        started_at_ms=0,
        ended_at_ms=7_200_000,
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    if retained_mix_ms:
        _persist_meeting_playback(
            store, meeting["id"], _retained_meeting_mix(tmp_path, meeting["id"], "mixed", retained_mix_ms)
        )
    store.reserve_full_reprocess(
        meeting["id"],
        final_provider=provider,
        final_model=frozen_model,
        analysis_model="gpt-5-mini",
        voice_library_enabled=False,
    )
    store.transition(meeting["id"], "finalization_failed")
    import_store = MeetingImportStore(tmp_path / "retry-frozen-model.db")
    controller = FakeController(store)
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(
            f"/api/meetings/{meeting['id']}/retry",
            json={"finalProvider": provider},
        )
        payload = await response.json()
        if expected_error:
            assert response.status == 409
            assert expected_error in payload["message"]
            assert store.get(meeting["id"])["state"] == "finalization_failed"
            return
        assert response.status == 202
        assert payload["state"] == "finalizing"
        persisted = store.get(meeting["id"])
        assert persisted["captureMetadata"]["reprocessFinalModel"] == frozen_model
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_full_reprocess_retry_busy_rollback_restores_provider_and_model(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "retry-model-rollback.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(
        MeetingCreate(
            title="Rollback the complete route",
            final_provider="soniox_async",
        )
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    store.reserve_full_reprocess(
        meeting["id"],
        final_provider="soniox_async",
        final_model="stt-async-v4",
        analysis_model="gpt-5-mini",
        voice_library_enabled=False,
    )
    store.transition(meeting["id"], "finalization_failed")
    import_store = MeetingImportStore(tmp_path / "retry-model-rollback.db")
    controller = FakeController(store)
    controller._meeting_import_store = import_store
    controller._meeting_tasks = {}
    controller.schedule_meeting_finalization = lambda *_args, **_kwargs: False
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(
            f"/api/meetings/{meeting['id']}/retry",
            json={"finalProvider": "deepgram_async"},
        )
        assert response.status == 409
        persisted = store.get(meeting["id"])
        assert persisted["state"] == "finalization_failed"
        assert persisted["finalProvider"] == "soniox_async"
        assert persisted["captureMetadata"]["reprocessFinalModel"] == ("stt-async-v4")
    finally:
        await client.close()
        import_store.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_discard_rejects_workspace_owned_by_running_finalizer(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "discard-barrier.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Still processing"))
    store.transition(meeting["id"], "finalizing")
    workspace = tmp_path / "meetings" / meeting["id"]
    workspace.mkdir(parents=True)
    sentinel = workspace / "owned.wav"
    sentinel.write_bytes(b"owned")
    controller = FakeController(store)
    controller._meeting_tasks = {}
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.delete(f"/api/meetings/{meeting['id']}")
        assert response.status == 409
        assert sentinel.is_file()
        assert store.get(meeting["id"])["state"] == "finalizing"
    finally:
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_maintenance_finishes_crash_interrupted_discard(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "discard-recovery.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Discard tombstone"))
    store.transition(meeting["id"], "discarded")
    workspace = tmp_path / "meetings" / meeting["id"]
    workspace.mkdir(parents=True)
    (workspace / "leftover.wav").write_bytes(b"leftover")
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._meeting_store = store

    await controller._prune_discarded_meeting_workspaces()

    assert not workspace.exists()
    with pytest.raises(web_api.MeetingNotFound):
        store.get(meeting["id"])
    database._close_all_connections()


@pytest.mark.asyncio
async def test_maintenance_finishes_crash_interrupted_transcript_source_purge(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "source-purge-recovery.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    database.save_transcript(
        {
            "id": "transcript-source-purge",
            "title": "Source purge",
            "date": "",
            "duration": "00:00",
            "status": "completed",
            "type": "file",
            "language": "auto",
            "step": "",
            "sourceUrl": "",
            "channel": "",
            "thumbnailUrl": "",
            "content": "Done",
            "createdAt": "",
            "updatedAt": "",
        }
    )
    source = tmp_path / "downloads" / "files" / "job-1" / "source.wav"
    source.parent.mkdir(parents=True)
    payload = b"durable source"
    source.write_bytes(payload)
    store = TranscriptArtifactStore(tmp_path / "source-purge-recovery.db")
    asset = store.add_source_asset(
        transcript_id="transcript-source-purge",
        source_track="mix",
        asset_kind="uploaded_audio",
        purpose="processing_only",
        relative_path=source.relative_to(tmp_path).as_posix(),
        sha256=hashlib.sha256(payload).hexdigest(),
        byte_count=len(payload),
        asset_id="pending-source",
    )
    pending = store.mark_source_asset_purge_pending(asset.id, expected_version=asset.state_version)
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._transcript_artifacts = store

    await controller._resume_pending_transcript_source_purges()

    assert not source.exists()
    recovered = store.get_source_asset(pending.id)
    assert recovered is not None
    assert recovered.state == SourceAssetState.PURGED
    assert recovered.relative_path == ""
    assert recovered.tombstone_reason == "startup_processing_source_purge_recovered"
    store.close()
    database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_api_runs_capture_lifecycle_without_fabricated_consent(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(web_api.Config, "MEETING_TRANSCRIPTION_MODE", "live_final")
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "soniox_async")
    monkeypatch.setattr(
        web_api.Config,
        "MEETING_ANALYSIS_MODEL",
        web_api.Config.SUMMARIZATION_MODEL or web_api.Config.DEFAULT_SUMMARIZATION_MODEL,
    )
    database.init_database()
    store = MeetingStore()
    store.initialize()
    controller = FakeController(store)
    controller._speaker_diarizer = FakeDiarizationComponent()
    durability_states: list[str] = []
    mark_durable = web_api.AudioAdmissionOwner.mark_durable

    async def record_durability(owner, claim):
        durability_states.append(store.get(claim.owner_id)["state"])
        return await mark_durable(owner, claim)

    monkeypatch.setattr(web_api.AudioAdmissionOwner, "mark_durable", record_durability)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", FakeRecorder)
    monkeypatch.setattr(web_api, "MeetingDeviceLevelProbe", FakeDeviceProbe)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    shell_calls = []

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, dict(payload)))
        if command in {"audioMeetingPause", "audioMeetingStop"}:
            recorder = controller._meeting_recorders.get(str(payload.get("meetingId") or ""))
            if recorder is not None:
                assert recorder.expected_disconnect is True
        if command == "audioEndpointInventory":
            return {
                "success": True,
                "payload": {
                    "available": True,
                    "endpoints": [
                        {
                            "endpointIdHash": "a" * 32,
                            "friendlyName": "USB Mic",
                            "flow": "capture",
                            "isDefault": True,
                            "defaultRoles": ["console"],
                        },
                        {
                            "endpointIdHash": "b" * 32,
                            "friendlyName": "Desk Speakers",
                            "flow": "render",
                            "isDefault": True,
                            "defaultRoles": ["console"],
                        },
                        {
                            "endpointIdHash": "not-a-hash",
                            "friendlyName": "Rejected",
                            "flow": "capture",
                            "isDefault": False,
                        },
                    ],
                },
            }
        if command in {"audioMeetingStart", "audioMeetingResume"}:
            return {
                "success": True,
                "payload": _valid_meeting_native_payload(
                    "mic.system",
                    aec_active=False,
                ),
            }
        return {
            "success": True,
            "payload": {
                "stopped": True,
                "sidecar": {
                    "relay": {
                        "framesProcessed": 250,
                        "bytesForwarded": 240_000,
                        "sidecarUptimeMs": 2_500,
                        "relayError": None,
                        "aecMetrics": {
                            "measurement": "render-active-raw-to-clean-energy-ratio",
                            "renderActiveFrames": 100,
                            "renderActiveDurationMs": 1_000,
                            "renderEnergy": 50_000.0,
                            "rawMicEnergy": 10_000.0,
                            "cleanMicEnergy": 1_000.0,
                            "echoReductionDb": 10.0,
                        },
                    },
                },
            },
        }

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        component = await client.get("/api/meetings/diarization-component")
        assert component.status == 200
        assert (await component.json())["installed"] is False
        installed_component = await client.post("/api/meetings/diarization-component")
        assert installed_component.status == 200
        assert (await installed_component.json())["installed"] is True
        controller._speaker_diarizer.busy = True
        busy_delete = await client.delete("/api/meetings/diarization-component")
        assert busy_delete.status == 409
        assert (await busy_delete.json())["deleted"] is False
        assert controller._speaker_diarizer.installed is True
        controller._speaker_diarizer.busy = False
        deleted_component = await client.delete("/api/meetings/diarization-component")
        assert deleted_component.status == 200
        assert (await deleted_component.json())["installed"] is False

        hotkey = await client.post("/api/meetings/hotkey")
        assert hotkey.status == 202
        assert (await hotkey.json())["requiresConfirmation"] is True
        assert controller.events[-1]["type"] == "meeting_detected"

        profiles = await client.get("/api/meeting-profiles")
        assert profiles.status == 200
        profile_payload = await profiles.json()
        assert profile_payload["defaultProfileId"] == "soniox-balanced"
        assert profile_payload["providerCapabilities"]["soniox"]["live"] is True
        assert all(
            profile_payload["providerCapabilities"][provider]["batchDiarization"] is True
            for provider in ("soniox_async", "assemblyai", "mistral_async", "deepgram_async")
        )
        native_diarization_providers = {
            "soniox_async",
            "assemblyai",
            "mistral_async",
            "deepgram_async",
            "gladia_async",
            "smallest_async",
            "speechmatics_async",
            "gemini_stt",
            "azure_mai",
        }
        local_fallback_providers = {
            "openai_async",
            "openrouter_stt",
            "onnx_local",
            "groq",
            "modulate_async",
        }
        capabilities = profile_payload["providerCapabilities"]
        assert all(capabilities[provider]["batchDiarization"] is True for provider in native_diarization_providers)
        assert all(
            capabilities[provider].get("localDiarizationFallback", False) is False
            for provider in native_diarization_providers
        )
        assert all(capabilities[provider]["batchDiarization"] is False for provider in local_fallback_providers)
        assert all(capabilities[provider]["localDiarizationFallback"] is True for provider in local_fallback_providers)
        assert {
            "soniox_async",
            "assemblyai",
            "mistral_async",
            "deepgram_async",
            "gladia_async",
            "smallest_async",
            "speechmatics_async",
            "openai_async",
            "openrouter_stt",
            "gemini_stt",
            "azure_mai",
            "onnx_local",
            "groq",
            "modulate_async",
        }.issubset({item["id"] for item in profile_payload["finalProviderOptions"]})
        assert profile_payload["providerCapabilities"]["openai_async"]["batchDiarization"] is False
        assert profile_payload["providerCapabilities"]["openai_async"]["localDiarizationFallback"] is True
        assert profile_payload["providerCapabilities"]["openrouter_stt"]["batchDiarization"] is False
        assert profile_payload["providerCapabilities"]["openrouter_stt"]["timestamps"] is False
        assert profile_payload["providerCapabilities"]["openrouter_stt"]["structuredTokens"] is False
        assert profile_payload["providerCapabilities"]["openrouter_stt"]["localDiarizationFallback"] is True
        assert profile_payload["providerCapabilities"]["modulate_async"]["batchDiarization"] is False
        assert profile_payload["providerCapabilities"]["modulate_async"]["localDiarizationFallback"] is True
        assert profile_payload["providerCapabilities"]["soniox_async"]["fiveHourSupported"] is True
        assert profile_payload["providerCapabilities"]["assemblyai"]["fiveHourSupported"] is True
        assert profile_payload["providerCapabilities"]["deepgram_async"]["fiveHourSupported"] is False
        assert profile_payload["providerCapabilities"]["azure_mai"]["fiveHourSupported"] is True
        assert profile_payload["providerCapabilities"]["onnx_local"]["fiveHourSupported"] is True
        assert profile_payload["providerCapabilities"]["openai_async"]["fiveHourSupported"] is False
        assert profile_payload["providerCapabilities"]["openrouter_stt"]["fiveHourSupported"] is False
        assert profile_payload["providerCapabilities"]["smallest_async"]["fiveHourSupported"] is False
        assert "not yet verified" in profile_payload["providerCapabilities"]["openai_async"]["fiveHourReason"]
        assert "not yet verified" in profile_payload["providerCapabilities"]["openrouter_stt"]["fiveHourReason"]
        assert profile_payload["providerCapabilities"]["soniox_async"]["maxDurationSeconds"] == 18_000
        assert profile_payload["providerCapabilities"]["gladia_async"]["maxDurationSeconds"] == 8_100
        assert profile_payload["providerCapabilities"]["gemini_stt"]["maxDurationSeconds"] == 1_800
        assert profile_payload["providerCapabilities"]["mistral_async"]["maxDurationSeconds"] == 1_800
        assert profile_payload["profiles"][0]["fiveHourSupported"] is True
        assert profile_payload["profiles"][0]["name"] == "Live text + Soniox Async final"
        assert [stage["model"] for stage in profile_payload["profiles"][0]["stages"]] == [
            web_api.Config.SONIOX_RT_MODEL,
            web_api.Config.SONIOX_ASYNC_MODEL,
            web_api.Config.SUMMARIZATION_MODEL or web_api.Config.DEFAULT_SUMMARIZATION_MODEL,
        ]

        devices = await client.get("/api/meetings/audio-devices")
        assert devices.status == 200
        device_payload = await devices.json()
        assert device_payload["available"] is True
        assert device_payload["source"] == "rust-wasapi"
        assert device_payload["partial"] is False
        assert device_payload["reason"] == ""
        assert device_payload["capture"] == [
            {
                "endpointIdHash": "a" * 32,
                "friendlyName": "USB Mic",
                "isDefault": True,
                "defaultRoles": ["console"],
            }
        ]
        assert device_payload["render"] == [
            {
                "endpointIdHash": "b" * 32,
                "friendlyName": "Desk Speakers",
                "isDefault": True,
                "defaultRoles": ["console"],
            }
        ]
        device_test = await client.post(
            "/api/meetings/device-test",
            json={
                "microphoneNativeEndpointIdHash": "a" * 32,
                "renderNativeEndpointIdHash": "b" * 32,
                "durationMs": 500,
                "aecEnabled": True,
            },
        )
        assert device_test.status == 200
        device_test_payload = await device_test.json()
        assert device_test_payload["audioPersisted"] is False
        assert device_test_payload["audioSentToProvider"] is False
        assert device_test_payload["sources"]["microphone"]["rms"] == 0.2
        assert device_test_payload["sources"]["system"]["active"] is True
        assert device_test_payload["testTonePlayed"] is False
        assert controller.prewarm_paused is False
        assert controller._audio_admission_store.active() is None
        device_start = next(
            payload
            for command, payload in shell_calls
            if command == "audioMeetingStart" and str(payload.get("meetingId", "")).startswith("device-test-")
        )
        assert device_start["microphoneNativeEndpointIdHash"] == "a" * 32
        assert device_start["renderNativeEndpointIdHash"] == "b" * 32
        preflight = await client.options(
            "/api/meetings/example/action-items/example",
            headers={"Origin": "http://localhost:5000", "Access-Control-Request-Method": "PATCH"},
        )
        assert preflight.status == 204
        assert "PATCH" in preflight.headers["Access-Control-Allow-Methods"]

        started = await client.post(
            "/api/meetings",
            json={
                "title": "Call",
                "microphoneDeviceId": "  usb-selected  ",
                "microphoneNativeEndpointIdHash": "  mic-hash  ",
                "renderNativeEndpointIdHash": "  render-hash  ",
            },
        )
        assert started.status == 201
        meeting = await started.json()
        assert meeting["state"] == "recording"
        assert meeting["origin"] == "captured"
        assert meeting["consentConfirmed"] is False
        assert meeting["captureMetadata"]["sources"] == [
            "microphone",
            "system",
            "mic_clean",
        ]
        assert meeting["captureMetadata"]["captureStartLatencyMs"] >= 0
        assert meeting["captureMetadata"]["timelineOffsetMs"] == 0
        assert meeting["captureMetadata"]["timelineStartedAtUtc"]
        assert meeting["captureMetadata"]["deviceSelection"]["microphoneMode"] == "explicit"
        assert meeting["captureMetadata"]["deviceSelection"]["microphoneDeviceId"] == "usb-selected"
        assert "framePipe" not in str(meeting)
        active_audio_claim = controller._audio_admission_store.active()
        assert active_audio_claim is not None
        assert (active_audio_claim.owner_kind, active_audio_claim.owner_id) == ("meeting", meeting["id"])
        start_payload = next(
            payload
            for command, payload in shell_calls
            if command == "audioMeetingStart" and payload.get("meetingId") == meeting["id"]
        )
        assert start_payload["microphoneDeviceId"] == "usb-selected"
        assert start_payload["microphoneNativeEndpointIdHash"] == "mic-hash"
        assert start_payload["renderNativeEndpointIdHash"] == "render-hash"
        active_hotkey = await client.post("/api/meetings/hotkey")
        assert (await active_hotkey.json())["meetingId"] == meeting["id"]

        note = await client.post(f"/api/meetings/{meeting['id']}/notes", json={"body": "Ship Friday"})
        assert note.status == 201
        note_payload = await note.json()
        events_before_ordered_note = len(controller.events)
        newer_note = await client.put(
            f"/api/meetings/{meeting['id']}/notes",
            json={
                "id": "workspace",
                "body": "New view draft",
                "writerId": "writer_new_view_123",
                "writeGeneration": 20,
            },
        )
        newer_note_payload = await newer_note.json()
        assert newer_note.status == 200
        assert newer_note_payload["writeApplied"] is True
        stale_note = await client.put(
            f"/api/meetings/{meeting['id']}/notes",
            json={
                "id": "workspace",
                "body": "Late old keepalive",
                "writerId": "writer_old_view_123",
                "writeGeneration": 19,
            },
        )
        stale_note_payload = await stale_note.json()
        assert stale_note.status == 200
        assert stale_note_payload["writeApplied"] is False
        assert stale_note_payload["writeGeneration"] == 20
        assert stale_note_payload["body"] == "New view draft"
        assert len(controller.events) == events_before_ordered_note + 1
        oversized_note = await client.put(
            f"/api/meetings/{meeting['id']}/notes",
            json={
                "id": "workspace",
                "body": "ü" * ((48 * 1024 // 2) + 1),
                "writerId": "writer_new_view_123",
                "writeGeneration": 21,
            },
        )
        assert oversized_note.status == 400
        paused = await client.post(f"/api/meetings/{meeting['id']}/pause")
        assert (await paused.json())["state"] == "paused"
        assert controller._audio_admission_store.active().owner_id == meeting["id"]
        resumed = await client.post(f"/api/meetings/{meeting['id']}/resume")
        resumed_payload = await resumed.json()
        assert resumed_payload["state"] == "recording"
        assert resumed_payload["captureMetadata"]["timelineStartedAtUtc"]
        resume_payload = next(payload for command, payload in shell_calls if command == "audioMeetingResume")
        assert resume_payload["microphoneNativeEndpointIdHash"] == "mic-hash"
        assert resume_payload["renderNativeEndpointIdHash"] == "render-hash"
        stopped = await client.post(f"/api/meetings/{meeting['id']}/stop")
        assert stopped.status == 202
        assert (await stopped.json())["state"] == "finalizing"
        assert controller._audio_admission_store.active() is None
        assert controller.scheduled == [meeting["id"]]

        listing = await client.get("/api/meetings")
        payload = await listing.json()
        assert payload["total"] == 1
        detail = await client.get(f"/api/meetings/{meeting['id']}")
        detail_payload = await detail.json()
        notes_by_id = {item["id"]: item for item in detail_payload["notes"]}
        assert notes_by_id[note_payload["id"]]["body"] == "Ship Friday"
        assert notes_by_id["workspace"]["body"] == "New view draft"
        assert len(detail_payload["audioGaps"]) == 1
        assert detail_payload["audioGaps"][0]["reason"] == "pause"
        assert detail_payload["captureMetadata"]["timelineOffsetMs"] == detail_payload["audioGaps"][0]["endedAtMs"]
        assert len(detail_payload["captureMetadata"]["persistenceSessions"]) == 2
        assert len(detail_payload["captureMetadata"]["liveTranscriptionSessions"]) == 2
        assert detail_payload["captureMetadata"]["liveTranscriptionSessions"][-1]["interimLatencyP95Ms"] == 750
        assert len(detail_payload["captureMetadata"]["nativeStopSessions"]) == 2
        assert detail_payload["captureMetadata"]["nativeStopSessions"][-1]["relayHealthy"] is True
        assert detail_payload["captureMetadata"]["aecMetrics"]["echoReductionDb"] == 10.0
        assert "relayError" not in detail_payload["captureMetadata"]["nativeStopSessions"][-1]
        store.transition(
            meeting["id"],
            "interrupted",
            error_code="process_interrupted",
            error_message="Scriber restarted during capture.",
        )
        recovered = await client.post(f"/api/meetings/{meeting['id']}/resume")
        assert recovered.status == 200
        recovered_payload = await recovered.json()
        assert recovered_payload["state"] == "recording"
        assert recovered_payload["errorMessage"] == ""
        assert recovered_payload["captureMetadata"]["deviceSelection"]["microphoneNativeEndpointIdHash"] == "mic-hash"
        assert controller._audio_admission_store.active().owner_id == meeting["id"]
        assert durability_states == ["recording", "recording", "recording"]
        recovered_detail = store.detail(meeting["id"])
        assert recovered_detail["audioGaps"][-1]["reason"] == "crash-recovery"
        assert recovered_detail["captureMetadata"]["timelineOffsetMs"] == recovered_detail["audioGaps"][-1]["endedAtMs"]
        assert recovered_detail["captureMetadata"]["timelineStartedAtUtc"]
        assert meeting["id"] in controller.capture_watchdogs
        store.transition(meeting["id"], "interrupted")
        insecure_preview = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries/preview",
            json={"url": "http://127.0.0.1/hook"},
        )
        assert insecure_preview.status == 400
        unconfirmed = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries",
            json={"url": "https://example.com/hook", "confirmed": False},
        )
        assert unconfirmed.status == 409

        async def public_dns(_loop, host, port, **_kwargs):
            assert host == "webhook.example"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        async def no_retry_delay(_seconds):
            return None

        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", public_dns)
        monkeypatch.setattr(web_api.asyncio, "sleep", no_retry_delay)
        preview = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries/preview",
            json={"url": "https://webhook.example/hook?token=not-stored"},
        )
        assert preview.status == 200
        preview_payload = await preview.json()
        assert preview_payload["target"] == "https://webhook.example/hook?token=not-stored"
        assert "embedding" not in str(preview_payload).lower()

        changed_target = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries",
            json={
                "url": "https://webhook.example/other?token=not-stored",
                "confirmed": True,
                "previewHash": preview_payload["previewHash"],
            },
        )
        assert changed_target.status == 409

        fake_session = FakeWebhookSession([500, 429, 204])
        monkeypatch.setattr(
            web_api.ClientSession,
            "post",
            lambda _session, url, **kwargs: fake_session.post(url, **kwargs),
        )
        delivered = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries",
            json={
                "url": "https://webhook.example/hook?token=not-stored",
                "confirmed": True,
                "previewHash": preview_payload["previewHash"],
                "secret": "webhook-signing-secret",
            },
        )
        assert delivered.status == 201
        delivery = (await delivered.json())["delivery"]
        assert delivery["status"] == "delivered"
        assert delivery["attemptCount"] == 3
        assert delivery["target"] == "https://webhook.example/hook"
        assert "not-stored" not in str(delivery)
        assert "webhook-signing-secret" not in str(delivery)
        assert len(fake_session.calls) == 3
        delivery_ids = set()
        for url, kwargs in fake_session.calls:
            assert url == "https://webhook.example/hook?token=not-stored"
            assert kwargs["allow_redirects"] is False
            assert kwargs["headers"]["X-Scriber-Signature"].startswith("sha256=")
            delivery_ids.add(kwargs["headers"]["Idempotency-Key"])
        assert delivery_ids == {preview_payload["previewHash"]}
        assert delivery["idempotencyKey"] == preview_payload["previewHash"]

        replayed = await client.post(
            f"/api/meetings/{meeting['id']}/deliveries",
            json={
                "url": "https://webhook.example/hook?token=not-stored",
                "confirmed": True,
                "previewHash": preview_payload["previewHash"],
                "secret": "different-secret-must-not-resend",
            },
        )
        assert replayed.status == 200
        replayed_delivery = (await replayed.json())["delivery"]
        assert replayed_delivery["id"] == delivery["id"]
        assert len(fake_session.calls) == 3

        deleted = await client.delete(f"/api/meetings/{meeting['id']}")
        assert deleted.status == 200
        assert (await deleted.json())["success"] is True
        missing = await client.get(f"/api/meetings/{meeting['id']}")
        assert missing.status == 404
        assert (await (await client.get("/api/meetings")).json())["total"] == 0
    finally:
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_transcript_correction_api_is_versioned_and_broadcasts(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Correction review", consent_confirmed=True))
    store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "editable-segment",
                "revision": "canonical",
                "source": "system",
                "speakerLabel": "Remote",
                "startMs": 100,
                "endMs": 900,
                "text": "Launch on Thorsday",
                "isFinal": True,
            }
        ],
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    store.save_output(meeting["id"], kind="analysis", payload={"actionItems": []})
    controller = FakeController(store)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        edited = await client.patch(
            f"/api/meetings/{meeting['id']}/segments/editable-segment",
            json={"text": "Launch on Thursday", "expectedEditVersion": 0},
        )
        assert edited.status == 200
        payload = await edited.json()
        assert payload["segment"]["text"] == "Launch on Thursday"
        assert payload["transcriptEditVersion"] == 1
        assert payload["outputsStale"] is True
        assert controller.events[-1]["type"] == "meeting_transcript_edited"

        conflict = await client.patch(
            f"/api/meetings/{meeting['id']}/segments/editable-segment",
            json={"text": "Launch next Thursday", "expectedEditVersion": 0},
        )
        assert conflict.status == 409

        history = await client.get(f"/api/meetings/{meeting['id']}/segments/editable-segment/edits")
        assert history.status == 200
        assert (await history.json())["items"][0]["text"] == "Launch on Thursday"

        undone = await client.post(
            f"/api/meetings/{meeting['id']}/segments/editable-segment/undo",
            json={"expectedEditVersion": 1},
        )
        assert undone.status == 200
        assert (await undone.json())["segment"]["text"] == "Launch on Thorsday"
    finally:
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
async def test_meeting_audio_range_requires_auth_and_exports_exclude_voiceprints(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "LANGUAGE", "en")
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "meeting-secret-token")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting = store.create(MeetingCreate(title="Secure meeting", consent_confirmed=True))
    meeting = store.transition(
        meeting["id"],
        "recording",
        capture_metadata={
            "calendarEvent": {
                "participants": [
                    {"name": "Morgan Example", "address": "morgan@example.com"},
                ]
            }
        },
    )
    segment = store.add_segments(
        meeting["id"],
        [
            {
                "id": "segment-secure",
                "revision": "canonical",
                "source": "system",
                "speakerLabel": "Remote",
                "startMs": 0,
                "endMs": 1000,
                "text": "Public transcript content",
                "isFinal": True,
            }
        ],
    )[0]
    store.register_speaker_embedding(meeting["id"], segment["speakerId"], segment["id"], [0.0] * 255 + [1.0])
    final_dir = tmp_path / "meetings" / meeting["id"] / "final"
    final_dir.mkdir(parents=True)
    audio_bytes = b"OggS-secure-meeting-audio"
    (final_dir / "playback.opus").write_bytes(audio_bytes)
    controller = FakeController(store)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        denied = await client.get(f"/api/meetings/{meeting['id']}/audio")
        assert denied.status == 401
        denied_audio_export = await client.get(f"/api/meetings/{meeting['id']}/export/audio")
        assert denied_audio_export.status == 401

        search_denied = await client.get(f"/api/meetings/{meeting['id']}/search?q=Public")
        assert search_denied.status == 401

        search = await client.get(
            f"/api/meetings/{meeting['id']}/search?q=Public",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert search.status == 200
        search_payload = await search.json()
        assert search_payload["query"] == "Public"
        assert search_payload["items"][0]["id"] == "segment-secure"
        assert search_payload["items"][0]["durationMs"] == 1000

        headers = {"X-Scriber-Token": "meeting-secret-token", "Range": "bytes=5-10"}
        ranged = await client.get(f"/api/meetings/{meeting['id']}/audio", headers=headers)
        assert ranged.status == 206
        assert await ranged.read() == audio_bytes[5:11]
        assert ranged.headers["Cache-Control"] == "private, no-store"
        assert ranged.headers["Accept-Ranges"] == "bytes"
        assert ranged.headers["Content-Type"].startswith("audio/")

        audio_export = await client.get(
            f"/api/meetings/{meeting['id']}/export/audio",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert audio_export.status == 200
        assert await audio_export.read() == audio_bytes
        assert audio_export.headers["Cache-Control"] == "private, no-store"
        assert audio_export.headers["Content-Type"].startswith("audio/")
        assert "Secure meeting - audio.opus" in audio_export.headers["Content-Disposition"]

        traversal = await client.get(
            f"/api/meetings/{meeting['id']}/audio/%2e%2e", headers={"X-Scriber-Token": "meeting-secret-token"}
        )
        assert traversal.status == 404

        exported = await client.get(
            f"/api/meetings/{meeting['id']}/export/json",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert exported.status == 200
        export_text = (await exported.read()).decode("utf-8")
        assert "Public transcript content" in export_text
        assert "embedding_blob" not in export_text
        assert "embeddingBlob" not in export_text
        assert "speaker_profile_observations" not in export_text

        email_preview = await client.get(
            f"/api/meetings/{meeting['id']}/email-preview",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert email_preview.status == 200
        preview_payload = await email_preview.json()
        assert preview_payload["recipients"] == [{"name": "Morgan Example", "address": "morgan@example.com"}]
        assert preview_payload["subject"] == "Meeting follow-up: Secure meeting"
        assert "Public transcript content" not in preview_payload["body"]

        email_export = await client.get(
            f"/api/meetings/{meeting['id']}/export-email?attachment=md",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert email_export.status == 200
        assert email_export.headers["Content-Type"].startswith("message/rfc822")
        email_bytes = await email_export.read()
        assert b"\n" not in email_bytes.replace(b"\r\n", b"")
        message = BytesParser(policy=policy.default).parsebytes(email_bytes)
        assert message["X-Unsent"] == "1"
        assert "morgan@example.com" in str(message["To"])
        attachments = list(message.iter_attachments())
        assert len(attachments) == 1
        assert attachments[0].get_filename() == "Secure meeting.md"
        assert "Public transcript content" in attachments[0].get_content()
        assert "Attached: Secure meeting.md" in message.get_body(preferencelist=("plain",)).get_content()

        async def fake_document_export(*, export_format, document_labels, **_kwargs):
            assert document_labels["summary"] == "Summary"
            if export_format == "pdf":
                return b"%PDF-selected", "application/pdf", "pdf"
            return (
                b"PK-selected-docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "docx",
            )

        monkeypatch.setattr(web_api, "_render_transcript_export_async", fake_document_export)
        for attachment_format, expected_type, expected_payload in (
            ("pdf", "application/pdf", b"%PDF-selected"),
            (
                "docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                b"PK-selected-docx",
            ),
        ):
            selected_export = await client.get(
                f"/api/meetings/{meeting['id']}/export-email?attachment={attachment_format}",
                headers={"X-Scriber-Token": "meeting-secret-token"},
            )
            assert selected_export.status == 200
            selected_message = BytesParser(policy=policy.default).parsebytes(await selected_export.read())
            selected_attachments = list(selected_message.iter_attachments())
            assert len(selected_attachments) == 1
            assert selected_attachments[0].get_filename() == (f"Secure meeting.{attachment_format}")
            assert selected_attachments[0].get_content_type() == expected_type
            assert selected_attachments[0].get_payload(decode=True) == expected_payload

        body_only_export = await client.get(
            f"/api/meetings/{meeting['id']}/export-email",
            headers={"X-Scriber-Token": "meeting-secret-token"},
        )
        assert body_only_export.status == 200
        body_only_message = BytesParser(policy=policy.default).parsebytes(await body_only_export.read())
        assert list(body_only_message.iter_attachments()) == []
        assert "Attached:" not in body_only_message.get_body(preferencelist=("plain",)).get_content()
    finally:
        await client.close()
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("asset_source", ["legacy", "system", "mixed", "microphone"])
async def test_voice_profile_preview_uses_only_an_opaque_bounded_capability(monkeypatch, tmp_path, asset_source):
    monkeypatch.setattr(voice_component_routes.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(voice_component_routes, "data_dir", lambda: tmp_path)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    store.set_speaker_library_enabled(True)
    meeting = store.create(MeetingCreate(title="Local preview", consent_confirmed=True))
    segment = store.replace_segments(
        meeting["id"],
        "canonical",
        [
            {
                "id": "preview-voice",
                "source": "system",
                "speakerLabel": "Remote",
                "startMs": 0,
                "endMs": 4_000,
                "text": "Short local sample",
            }
        ],
    )[0]
    profile = store.register_speaker_embedding(
        meeting["id"],
        segment["speakerId"],
        segment["id"],
        [1.0] + [0.0] * 255,
    )
    store.transition(meeting["id"], "finalizing")
    store.transition(meeting["id"], "ready")
    asset = _retained_meeting_mix(tmp_path, meeting["id"], "system" if asset_source == "legacy" else asset_source)
    if asset_source == "legacy":
        recording = tmp_path / "meetings" / asset["relativePath"]
        recording.rename(recording.with_name("system.opus"))
        asset["kind"] = "playback_system"
        asset["relativePath"] = f"{meeting['id']}/final/system.opus"
    _persist_meeting_playback(store, meeting["id"], asset)

    class Model:
        @staticmethod
        def status():
            return {"installed": True}

    controller = SimpleNamespace(_meeting_store=store, _speaker_model=Model())
    app = web_api.create_app(controller)
    list_handler = _route_handler(app, "GET", "/api/meetings/speaker-profiles")
    response = await list_handler(_DirectRequest(app))
    payload = json.loads(response.body)
    listed = next(item for item in payload["items"] if item["id"] == profile["profileId"])
    preview = listed["preview"]
    if asset_source in {"mixed", "microphone"}:
        assert preview is None
        database._close_all_connections()
        return
    assert re.fullmatch(r"[0-9a-f]{32}", preview["token"])
    assert preview["durationMs"] == 4_000
    assert preview["url"].endswith(preview["token"])
    serialized = json.dumps(preview).casefold()
    assert meeting["id"].casefold() not in serialized
    assert "relativepath" not in serialized
    assert "sha256" not in serialized
    assert "\\" not in serialized

    rendered_audio, _rendered_duration_ms = voice_reference_wav(
        b"\0\0" * (4 * 16_000),
        sample_rate=16_000,
    )

    async def render(grant):
        assert grant.profile_id == profile["profileId"]
        assert grant.duration_ms == 4_000
        assert (
            voice_component_routes._speaker_preview_path(
                grant.meeting_id, grant.source, grant.mix_asset, verify_hash=True
            )
            == tmp_path / "meetings" / asset["relativePath"]
        )
        return rendered_audio

    monkeypatch.setattr(voice_component_routes, "_render_speaker_profile_preview", render)
    preview_handler = _route_handler(
        app,
        "GET",
        "/api/meetings/speaker-profile-preview/{token}",
    )
    preview_response = await preview_handler(SimpleNamespace(app=app, match_info={"token": preview["token"]}))
    assert preview_response.status == 200
    assert preview_response.body.startswith(b"RIFF")
    assert preview_response.headers["Cache-Control"] == "private, no-store"

    store.delete_speaker_profile(profile["profileId"])
    revoked = await preview_handler(SimpleNamespace(app=app, match_info={"token": preview["token"]}))
    assert revoked.status == 404
    database._close_all_connections()


class _EnrollmentStore:
    def __init__(self):
        self.enrollments = []

    @staticmethod
    def active():
        return None

    @staticmethod
    def speaker_library_enabled():
        return True

    @staticmethod
    def speaker_profiles():
        return []

    def enroll_speaker_profile(
        self,
        display_name,
        embedding,
        *,
        quality,
        profile_id="",
        preview_audio=None,
        preview_duration_ms=0,
        preview_source="",
    ):
        self.enrollments.append(
            {
                "displayName": display_name,
                "embedding": embedding,
                "quality": quality,
                "profileId": profile_id,
                "previewAudio": preview_audio,
                "previewDurationMs": preview_duration_ms,
                "previewSource": preview_source,
            }
        )
        return {
            "id": "profile-enrolled",
            "displayName": display_name,
            "sampleCount": 1,
            "isNamed": True,
            "enrolled": True,
            "enrollmentSampleCount": 1,
            "enrolledAt": "2026-07-13T12:00:00+00:00",
            "createdAt": "2026-07-13T12:00:00+00:00",
            "updatedAt": "2026-07-13T12:00:00+00:00",
        }


class _EnrollmentModel:
    def __init__(self, *, installed=True, fail=False):
        self.installed = installed
        self.fail = fail
        self.samples = []

    def status(self):
        return {"installed": self.installed}

    async def extract_pcm16(self, pcm, *, sample_rate):
        self.samples.append((pcm, sample_rate))
        if self.fail:
            raise RuntimeError("inference failed")
        return [1.0] + [0.0] * 255


class _EnrollmentController:
    def __init__(self, *, installed=True, fail=False):
        self._meeting_store = _EnrollmentStore()
        self._speaker_model = _EnrollmentModel(installed=installed, fail=fail)
        self._meeting_device_test_active = False
        self._voice_enrollment_active = False
        self._is_listening = False
        self._is_stopping = False
        self.prewarm_paused = False
        self.state_broadcasts = []

    def get_state(self):
        return {
            "listening": self._is_listening,
            "voiceEnrollmentActive": self._voice_enrollment_active,
            "status": "Stopped",
            "inputWarning": "",
            "inputWarningCode": "",
            "inputWarningActions": [],
            "current": None,
            "sessionId": None,
            "backgroundProcessing": False,
            "recordingState": "idle",
            "transcribing": False,
        }

    async def broadcast(self, payload):
        self.state_broadcasts.append(payload)

    async def _pause_idle_mic_prewarm_for_capture(self):
        self.prewarm_paused = True

    def _resume_idle_mic_prewarm_after_capture(self):
        self.prewarm_paused = False


@pytest.mark.asyncio
async def test_voice_enrollment_api_gates_opt_in_model_and_active_audio(monkeypatch):
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)

    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    request = _DirectRequest(app, payload={"displayName": "Alice"})

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", False)
    response = await handler(request)
    assert response.status == 409
    assert "Turn on Voice Library" in json.loads(response.body)["message"]

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    controller._speaker_model.installed = False
    response = await handler(request)
    assert response.status == 409
    assert "Download the local voice recognition model" in json.loads(response.body)["message"]

    controller._speaker_model.installed = True
    controller._is_listening = True
    response = await handler(request)
    assert response.status == 409
    assert "Stop Live Mic" in json.loads(response.body)["message"]
    assert controller._voice_enrollment_active is False


@pytest.mark.asyncio
async def test_voice_enrollment_transport_failure_is_actionable_and_redacted(monkeypatch):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    claim = object()
    released = []

    async def claim_audio(_controller, **_kwargs):
        return claim

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    def shell_call(command, _payload, **_kwargs):
        assert command == "audioCaptureStart"
        return {
            "success": False,
            "errorCode": "transportError",
            "fallbackReason": "RuntimeError: OSError: [Errno 121] WaitNamedPipeW failed",
            "payload": {},
        }

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    response = await handler(_DirectRequest(app, payload={"displayName": "Alice"}))
    payload = json.loads(response.body)

    assert response.status == 503
    assert payload == {
        "message": ("Scriber's microphone service was temporarily busy. Wait a moment and try the sample again.")
    }
    assert "WaitNamedPipe" not in json.dumps(payload)
    assert released == [claim]
    assert controller._voice_enrollment_active is False
    assert controller.prewarm_paused is False


@pytest.mark.asyncio
async def test_voice_enrollment_api_is_local_private_and_cleans_up(monkeypatch):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    shell_calls = []
    released = []
    captures = []
    claim = object()

    class Capture:
        def __init__(self, *, sample_rate, max_duration_seconds):
            assert sample_rate == 16_000
            assert max_duration_seconds == 9.0
            self.started_with = ""
            self.cleared = False
            captures.append(self)

        def start(self, frame_pipe):
            self.started_with = frame_pipe

        @staticmethod
        def stop():
            return {
                "active": True,
                "errorCode": "",
                "durationMs": 8_000,
                "rms": 0.1,
                "peak": 0.4,
                "clippingRatio": 0,
            }

        @staticmethod
        def pcm16():
            return b"private-pcm"

        def clear(self):
            self.cleared = True

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        if command == "audioCaptureStart":
            return {
                "success": True,
                "payload": {
                    "streamId": "private-stream",
                    "framePipe": "private-pipe",
                    "sampleRate": 16_000,
                    "channels": 1,
                    "sampleFormat": "pcm_i16_le",
                },
            }
        assert command == "audioCaptureStop"
        assert payload == {"streamId": "private-stream"}
        return {"success": True, "payload": {"stopped": True}}

    async def no_wait(duration_ms):
        assert duration_ms == 8_000

    async def claim_audio(_controller, **kwargs):
        assert kwargs["owner_kind"] == "voice_enrollment"
        assert kwargs["heartbeat"] is True
        assert callable(kwargs["loss_handler"])
        return claim

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "VoiceEnrollmentCapture", Capture)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_wait_for_voice_enrollment", no_wait)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)
    monkeypatch.setattr(
        web_api,
        "voice_reference_wav",
        lambda pcm, *, sample_rate: (
            (b"RIFF" + b"\0" * 60, 4_000)
            if pcm == b"private-pcm" and sample_rate == 16_000
            else (_ for _ in ()).throw(AssertionError("unexpected enrollment PCM"))
        ),
    )

    response = await handler(
        _DirectRequest(
            app,
            payload={
                "displayName": "  Alice   Example ",
                "durationMs": 8_000,
                "microphoneNativeEndpointIdHash": "abcdef0123456789",
            },
        )
    )
    payload = json.loads(response.body)

    assert response.status == 201
    assert payload["profile"]["displayName"] == "Alice Example"
    assert payload["capture"] == {
        "durationMs": 8_000,
        "rms": 0.1,
        "peak": 0.4,
        "quality": 0.956,
    }
    assert payload["audioPersisted"] is True
    assert payload["audioSentToProvider"] is False
    serialized = json.dumps(payload).lower()
    assert "private-pcm" not in serialized
    assert "private-pipe" not in serialized
    assert "private-stream" not in serialized
    assert "embedding" not in serialized
    assert shell_calls == [
        (
            "audioCaptureStart",
            {
                "sampleRate": 16_000,
                "channels": 1,
                "blockSize": 512,
                "devicePreference": "default",
                "nativeEndpointIdHash": "abcdef0123456789",
                "prebufferMs": 0,
            },
        ),
        ("audioCaptureStop", {"streamId": "private-stream"}),
    ]
    assert controller._speaker_model.samples == [(b"private-pcm", 16_000)]
    assert controller._meeting_store.enrollments[0]["displayName"] == "Alice Example"
    assert controller._meeting_store.enrollments[0]["embedding"] == [1.0] + [0.0] * 255
    assert controller._meeting_store.enrollments[0]["previewAudio"].startswith(b"RIFF")
    assert controller._meeting_store.enrollments[0]["previewDurationMs"] == 4_000
    assert controller._meeting_store.enrollments[0]["previewSource"] == "enrollment"
    assert captures[0].started_with == "private-pipe"
    assert captures[0].cleared is True
    assert released == [claim]
    assert controller._voice_enrollment_active is False
    assert controller.prewarm_paused is False
    assert [item["voiceEnrollmentActive"] for item in controller.state_broadcasts] == [
        True,
        False,
    ]
    assert all(item["type"] == "state" for item in controller.state_broadcasts)
    assert all(item["apiVersion"] == "1" for item in controller.state_broadcasts)


@pytest.mark.asyncio
async def test_voice_enrollment_cancellation_after_claim_releases_owned_lease(
    monkeypatch,
):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    claim_started = asyncio.Event()
    finish_claim = asyncio.Event()
    claim = object()
    released = []

    async def delayed_claim(_controller, **_kwargs):
        claim_started.set()
        await finish_claim.wait()
        return claim

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", delayed_claim)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    task = asyncio.create_task(handler(_DirectRequest(app, payload={"displayName": "Alice"})))
    await asyncio.wait_for(claim_started.wait(), timeout=5.0)
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False

    finish_claim.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert released == [claim]
    assert controller._voice_enrollment_active is False
    assert controller.prewarm_paused is False


@pytest.mark.asyncio
async def test_voice_enrollment_retains_ownership_when_shell_stop_is_unconfirmed(
    monkeypatch,
):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    stop_calls = []
    released = []
    captures = []
    claim = object()

    class Capture:
        def __init__(self, **_kwargs):
            self.cleared = False
            captures.append(self)

        @staticmethod
        def start(_frame_pipe):
            return None

        @staticmethod
        def stop():
            return {
                "active": True,
                "errorCode": "",
                "durationMs": 8_000,
                "rms": 0.1,
                "peak": 0.4,
                "clippingRatio": 0,
            }

        def clear(self):
            self.cleared = True

    def shell_call(command, _payload, **_kwargs):
        if command == "audioCaptureStart":
            return {
                "success": True,
                "payload": {
                    "streamId": "uncertain-stream",
                    "framePipe": "private-pipe",
                    "sampleRate": 16_000,
                    "channels": 1,
                    "sampleFormat": "pcm_i16_le",
                },
            }
        stop_calls.append(command)
        return {
            "success": False,
            "errorCode": "transportError",
            "payload": {},
        }

    async def no_wait(_duration_ms):
        return None

    async def claim_audio(_controller, **_kwargs):
        return claim

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "VoiceEnrollmentCapture", Capture)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_wait_for_voice_enrollment", no_wait)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    response = await handler(_DirectRequest(app, payload={"displayName": "Alice"}))

    assert response.status == 503
    # The normal stop and the cleanup retry both failed at the IPC boundary.
    assert stop_calls == ["audioCaptureStop", "audioCaptureStop"]
    assert captures[0].cleared is True
    assert released == []
    assert controller._voice_enrollment_active is True
    assert controller.prewarm_paused is True


@pytest.mark.asyncio
async def test_voice_enrollment_rejects_unexpected_native_audio_format(monkeypatch):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    shell_calls = []

    def shell_call(command, payload, **_kwargs):
        shell_calls.append((command, payload))
        if command == "audioCaptureStart":
            return {
                "success": True,
                "payload": {
                    "streamId": "wrong-format-stream",
                    "framePipe": "private-pipe",
                    "sampleRate": 48_000,
                    "channels": 1,
                    "sampleFormat": "pcm_i16_le",
                },
            }
        return {"success": True, "payload": {"stopped": True}}

    async def claim_audio(_controller, **_kwargs):
        return object()

    async def release_audio(_controller, _claim):
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    response = await handler(_DirectRequest(app, payload={"displayName": "Alice"}))

    assert response.status == 503
    assert "unsupported audio format" in json.loads(response.body)["message"]
    assert [item[0] for item in shell_calls] == [
        "audioCaptureStart",
        "audioCaptureStop",
    ]
    assert controller._meeting_store.enrollments == []
    assert controller._speaker_model.samples == []
    assert controller._voice_enrollment_active is False


@pytest.mark.asyncio
async def test_voice_enrollment_api_cleans_up_after_inference_failure(monkeypatch):
    controller = _EnrollmentController(fail=True)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    stopped = []
    released = []
    captures = []

    class Capture:
        cleared = False

        def __init__(self, **_kwargs):
            captures.append(self)

        @staticmethod
        def start(_frame_pipe):
            pass

        @staticmethod
        def stop():
            return {
                "active": True,
                "errorCode": "",
                "durationMs": 8_000,
                "rms": 0.1,
                "peak": 0.4,
                "clippingRatio": 0,
            }

        @staticmethod
        def pcm16():
            return b"private-pcm"

        def clear(self):
            self.cleared = True

    def shell_call(command, _payload, **_kwargs):
        if command == "audioCaptureStart":
            return {
                "success": True,
                "payload": {
                    "streamId": "stream",
                    "framePipe": "pipe",
                    "sampleRate": 16_000,
                    "channels": 1,
                    "sampleFormat": "pcm_i16_le",
                },
            }
        stopped.append(command)
        return {"success": True, "payload": {"stopped": True}}

    async def no_wait(_duration_ms):
        return None

    async def claim_audio(_controller, **_kwargs):
        return object()

    async def release_audio(_controller, released_claim):
        released.append(released_claim)
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "VoiceEnrollmentCapture", Capture)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_wait_for_voice_enrollment", no_wait)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    response = await handler(_DirectRequest(app, payload={"displayName": "Alice"}))

    assert response.status == 503
    assert json.loads(response.body) == {"message": "The voice sample could not be completed. Try again."}
    assert stopped == ["audioCaptureStop"]
    assert released
    assert captures[0].cleared is True
    assert controller._voice_enrollment_active is False
    assert controller.prewarm_paused is False
    assert [item["voiceEnrollmentActive"] for item in controller.state_broadcasts] == [
        True,
        False,
    ]


@pytest.mark.asyncio
async def test_voice_enrollment_does_not_recreate_data_after_opt_out(monkeypatch):
    controller = _EnrollmentController()
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/speaker-profiles/enroll")
    stopped = []

    class Capture:
        def __init__(self, **_kwargs):
            self.cleared = False

        @staticmethod
        def start(_frame_pipe):
            return None

        @staticmethod
        def stop():
            return {
                "active": True,
                "errorCode": "",
                "durationMs": 8_000,
                "rms": 0.1,
                "peak": 0.4,
                "clippingRatio": 0,
            }

        @staticmethod
        def pcm16():
            return b"private-pcm"

        def clear(self):
            self.cleared = True

    def shell_call(command, _payload, **_kwargs):
        if command == "audioCaptureStart":
            return {
                "success": True,
                "payload": {
                    "streamId": "stream",
                    "framePipe": "pipe",
                    "sampleRate": 16_000,
                    "channels": 1,
                    "sampleFormat": "pcm_i16_le",
                },
            }
        stopped.append(command)
        return {"success": True, "payload": {"stopped": True}}

    async def opt_out_while_recording(_duration_ms):
        monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", False)

    async def claim_audio(_controller, **_kwargs):
        return object()

    async def release_audio(_controller, _claim):
        return True

    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "VoiceEnrollmentCapture", Capture)
    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "_wait_for_voice_enrollment", opt_out_while_recording)
    monkeypatch.setattr(web_api, "_claim_persistent_audio", claim_audio)
    monkeypatch.setattr(web_api, "_release_persistent_audio", release_audio)

    response = await handler(_DirectRequest(app, payload={"displayName": "Alice"}))

    assert response.status == 409
    assert "turned off" in json.loads(response.body)["message"]
    assert controller._speaker_model.samples == []
    assert controller._meeting_store.enrollments == []
    assert stopped == ["audioCaptureStop"]
    assert controller._voice_enrollment_active is False
    assert controller.prewarm_paused is False


@pytest.mark.asyncio
async def test_voice_library_delete_waits_for_profile_mutation_lock(monkeypatch):
    operations = []

    class Store(_EnrollmentStore):
        @staticmethod
        def delete_all_speaker_profiles():
            operations.append("profiles")
            return 2

    class Model(_EnrollmentModel):
        @staticmethod
        def delete():
            operations.append("model")

    controller = _EnrollmentController()
    controller._meeting_store = Store()
    controller._speaker_model = Model()
    controller._schedule_settings_persist = lambda: operations.append("settings")
    app = web_api.create_app(controller)
    handler = _route_handler(app, "DELETE", "/api/meetings/speaker-library")
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)

    mutation_lock = app[APP_VOICE_COMPONENT_STATE].mutation_lock
    await mutation_lock.acquire()
    task = asyncio.create_task(handler(_DirectRequest(app)))
    await asyncio.sleep(0)
    assert task.done() is False

    mutation_lock.release()
    response = await task

    assert response.status == 200
    assert json.loads(response.body)["deletedProfiles"] == 2
    assert operations == ["profiles", "model", "settings"]
    assert web_api.Config.VOICEPRINT_LIBRARY_OPT_IN is False


@pytest.mark.asyncio
async def test_voice_model_download_cannot_restore_model_after_library_delete(
    monkeypatch,
):
    download_started = asyncio.Event()
    finish_download = asyncio.Event()
    operations = []

    class Store(_EnrollmentStore):
        enabled = True

        @classmethod
        def speaker_library_enabled(cls):
            return cls.enabled

        @classmethod
        def delete_all_speaker_profiles(cls):
            cls.enabled = False
            operations.append("profiles-deleted")
            return 0

    class Model(_EnrollmentModel):
        async def stage_download(self, _session):
            operations.append("download-started")
            download_started.set()
            await finish_download.wait()
            operations.append("download-staged")
            return object()

        @staticmethod
        def promote_staged(_staged):
            operations.append("promoted")
            return {"installed": True}

        @staticmethod
        def discard_staged(_staged):
            operations.append("staging-discarded")

        @staticmethod
        def delete():
            operations.append("model-deleted")

    controller = _EnrollmentController()
    controller._meeting_store = Store()
    controller._speaker_model = Model()
    controller._schedule_settings_persist = lambda: operations.append("settings-scheduled")
    app = web_api.create_app(controller)
    app[web_api.APP_HTTP_SESSION] = object()
    download_handler = _route_handler(app, "POST", "/api/meetings/speaker-model")
    delete_handler = _route_handler(app, "DELETE", "/api/meetings/speaker-library")
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)

    download_task = asyncio.create_task(download_handler(_DirectRequest(app)))
    await asyncio.wait_for(download_started.wait(), timeout=5.0)
    delete_response = await asyncio.wait_for(delete_handler(_DirectRequest(app)), timeout=5.0)
    finish_download.set()
    download_response = await asyncio.wait_for(download_task, timeout=5.0)

    assert delete_response.status == 200
    assert download_response.status == 409
    assert "turned off" in json.loads(download_response.body)["message"]
    assert "promoted" not in operations
    assert operations == [
        "download-started",
        "profiles-deleted",
        "model-deleted",
        "settings-scheduled",
        "download-staged",
        "staging-discarded",
    ]


@pytest.mark.asyncio
async def test_voice_model_promotion_cancellation_finishes_durable_opt_out_cleanup(
    monkeypatch,
):
    promotion_started = threading.Event()
    finish_promotion = threading.Event()
    operations = []

    class Store(_EnrollmentStore):
        enabled = True

        @classmethod
        def speaker_library_enabled(cls):
            return cls.enabled

    class Model(_EnrollmentModel):
        installed = False

        async def stage_download(self, _session):
            operations.append("staged")
            return object()

        @classmethod
        def promote_staged(cls, _staged):
            operations.append("promotion-started")
            promotion_started.set()
            assert finish_promotion.wait(timeout=15.0)
            cls.installed = True
            operations.append("promoted")
            return {"installed": True}

        @staticmethod
        def discard_staged(_staged):
            operations.append("staging-discarded")

        @classmethod
        def delete(cls):
            cls.installed = False
            operations.append("model-deleted")

    controller = _EnrollmentController()
    controller._meeting_store = Store()
    controller._speaker_model = Model()
    app = web_api.create_app(controller)
    app[web_api.APP_HTTP_SESSION] = object()
    handler = _route_handler(app, "POST", "/api/meetings/speaker-model")
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)

    task = asyncio.create_task(handler(_DirectRequest(app)))
    assert await asyncio.to_thread(promotion_started.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False

    # Simulate an opt-out committed by another process while the atomic model
    # replacement is still running in the executor.
    Store.enabled = False
    finish_promotion.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert Model.installed is False
    assert operations == [
        "staged",
        "promotion-started",
        "promoted",
        "model-deleted",
    ]


def test_meeting_processing_components_report_actual_local_models_only():
    from types import SimpleNamespace

    detail = {
        "smartTurnEnabled": True,
        "transcriptionMode": "live_final",
        "origin": "captured",
        "finalProvider": "soniox_async",
        "captureMetadata": {
            "liveTranscriptionSessions": [
                {
                    "streams": {
                        "microphone": {
                            "smartTurn": {
                                "enabled": True,
                                "engine": "Pipecat local",
                                "model": "Smart Turn V3",
                                "analyses": 4,
                                "failures": 0,
                            }
                        }
                    }
                }
            ]
        },
    }
    track = SimpleNamespace(evidence={"nativeSpeakerEvidence": False})
    derivation = SimpleNamespace(
        derivation_kind="local_speaker_diarization",
        evidence={
            "engine": "sherpa-onnx",
            "engineVersion": "1.12.11",
            "model": "pyannote-segmentation-3.0-int8",
            "workerVersion": "1.0.0",
        },
    )

    components = web_api._meeting_processing_components(
        detail,
        final_route={"provider": "soniox_async", "model": "stt-async-v4"},
        track_results=[track],
        track_derivations=[derivation],
    )

    assert components["diarization"] == {
        "used": True,
        "engine": "Sherpa-ONNX 1.12.11",
        "model": "pyannote-segmentation-3.0-int8",
        "mode": "local_fallback",
    }
    assert components["vad"]["used"] is False
    assert components["turnDetection"]["used"] is True
    assert components["turnDetection"]["model"] == "Smart Turn V3"
    assert components["turnDetection"]["analysisCount"] == 4


def test_meeting_processing_components_do_not_confuse_settings_with_usage():
    components = web_api._meeting_processing_components(
        {
            "smartTurnEnabled": True,
            "transcriptionMode": "live_final",
            "origin": "captured",
            "captureMetadata": {},
        }
    )

    assert components["diarization"]["used"] is False
    assert components["vad"]["used"] is False
    assert components["turnDetection"]["used"] is False
    assert components["turnDetection"]["mode"] == "no_live_session_evidence"


def test_meeting_processing_components_do_not_relabel_other_vad_as_silero():
    track = SimpleNamespace(
        evidence={
            "processingComponents": {
                "vad": {
                    "used": True,
                    "engine": "WebRTC VAD",
                    "model": "aggressiveness-2",
                }
            }
        }
    )

    components = web_api._meeting_processing_components(
        {"captureMetadata": {}},
        track_results=[track],
    )

    assert components["vad"] == {
        "used": True,
        "engine": "WebRTC VAD",
        "model": "aggressiveness-2",
        "mode": "audio_segmentation",
    }


def test_smart_turn_usage_survives_bounded_live_session_history():
    capture_metadata = {}
    for index in range(25):
        snapshot = {
            "streams": {
                "microphone": {
                    "smartTurn": {
                        "enabled": True,
                        "engine": "Pipecat local",
                        "model": "Smart Turn V3",
                        "analyses": 1,
                        "incompleteTurns": index % 2,
                        "failures": 1 if index == 7 else 0,
                        "lastProbability": 0.92,
                        "lastLatencyMs": 18.4,
                    }
                }
            },
            "debugTranscript": "must not enter aggregate",
        }
        web_api._merge_meeting_live_processing_aggregate(
            capture_metadata,
            snapshot,
        )
        sessions = capture_metadata.get("liveTranscriptionSessions", [])
        capture_metadata["liveTranscriptionSessions"] = [
            *sessions[-19:],
            snapshot,
        ]

    assert len(capture_metadata["liveTranscriptionSessions"]) == 20
    aggregate = capture_metadata["liveProcessingAggregate"]
    assert aggregate == {
        "schemaVersion": 1,
        "smartTurn": {
            "enabledSeen": True,
            "engine": "Pipecat local",
            "model": "Smart Turn V3",
            "analyses": 25,
            "incompleteTurns": 12,
            "failures": 1,
        },
    }
    assert "lastProbability" not in json.dumps(aggregate)
    assert "debugTranscript" not in json.dumps(aggregate)

    components = web_api._meeting_processing_components(
        {
            "smartTurnEnabled": True,
            "transcriptionMode": "live_final",
            "origin": "captured",
            "captureMetadata": capture_metadata,
        }
    )
    assert components["turnDetection"]["used"] is True
    assert components["turnDetection"]["analysisCount"] == 25
    assert components["turnDetection"]["failureCount"] == 1


def _persist_meeting_playback(store, meeting_id, asset):
    return store.add_audio_asset(
        meeting_id,
        kind=asset["kind"],
        relative_path=asset["relativePath"],
        codec="opus",
        sample_rate=48_000,
        channels=1,
        duration_ms=asset["durationMs"],
        byte_size=asset["byteSize"],
        sha256=asset["sha256"],
        track_manifest=asset["trackManifest"],
    )


def _retained_meeting_mix(tmp_path, meeting_id, source, duration_ms=4_000):
    final = tmp_path / "meetings" / meeting_id / "final"
    final.mkdir(parents=True, exist_ok=True)
    recording = final / "playback.opus"
    recording.write_bytes(b"OggS" + bytes(24) + b"OpusHead" + bytes(28))
    return {
        "kind": "playback_mix",
        "relativePath": f"{meeting_id}/final/playback.opus",
        "byteSize": recording.stat().st_size,
        "sha256": hashlib.sha256(recording.read_bytes()).hexdigest(),
        "codec": "opus",
        "sampleRate": 48_000,
        "channels": 1,
        "durationMs": duration_ms,
        "trackManifestVersion": 2,
        "trackManifest": [
            {
                "source": source,
                "streamIndex": 0,
                "codec": "opus",
                "sampleRate": 48_000,
                "channels": 1,
                "timelineOriginMs": 0,
                "durationMs": duration_ms,
                "sampleCount": 16 * duration_ms,
                "pcmSha256": "a" * 64,
                "equalityVerified": False,
            }
        ],
    }


class _ReprocessStore:
    @staticmethod
    def speaker_library_enabled():
        return True

    @staticmethod
    def required_microphone_sources(_meeting_id):
        return frozenset()


def _ready_reprocess_detail(tmp_path: Path, meeting_id: str) -> dict:
    final_dir = tmp_path / "meetings" / meeting_id / "final"
    final_dir.mkdir(parents=True)
    archive = final_dir / "meeting-tracks.mka"
    microphone = final_dir / "microphone.opus"
    archive.write_bytes(b"lossless-archive")
    microphone.write_bytes(b"speaker-playback")
    return {
        "id": meeting_id,
        "state": "ready",
        "segments": [
            {
                "id": "segment-1",
                "revision": "canonical",
                "source": "microphone",
                "startMs": 0,
                "endMs": 4_000,
                "text": "Hello",
            }
        ],
        "audioAssets": [
            {
                "kind": "multitrack_flac",
                "relativePath": f"{meeting_id}/final/meeting-tracks.mka",
                "byteSize": archive.stat().st_size,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "equalityVerified": True,
                "durationMs": 4_000,
                "trackManifest": [
                    {
                        "source": "microphone",
                        "streamIndex": 0,
                        "codec": "flac",
                        "timelineOriginMs": 0,
                        "durationMs": 4_000,
                        "sampleCount": 64_000,
                        "pcmSha256": "a" * 64,
                        "equalityVerified": True,
                    }
                ],
            },
            {
                "kind": "playback_microphone",
                "relativePath": f"{meeting_id}/final/microphone.opus",
                "durationMs": 4_000,
                "byteSize": microphone.stat().st_size,
                "sha256": hashlib.sha256(microphone.read_bytes()).hexdigest(),
            },
        ],
    }


@pytest.mark.asyncio
async def test_reprocess_capabilities_require_current_models_and_valid_archive(monkeypatch, tmp_path):
    meeting_id = "a" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)

    controller = SimpleNamespace(
        _meeting_store=_ReprocessStore(),
        _speaker_model=SimpleNamespace(status=lambda: {"installed": True}),
    )
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)

    available = await web_api._meeting_reprocessing_capabilities(controller, detail)

    assert available["speakerIdentityAvailable"] is True
    assert available["fullTranscriptAvailable"] is True

    detail["audioAssets"][0]["trackManifest"][0]["durationMs"] = "invalid"
    malformed = await web_api._meeting_reprocessing_capabilities(controller, detail)

    assert malformed["fullTranscriptAvailable"] is False
    assert "verified recording" in malformed["fullTranscriptUnavailableReason"].lower()

    # A shorter mix must not reduce provider admission below the retained original.
    archive = detail["audioAssets"][0]
    archive["durationMs"] = archive["trackManifest"][0]["durationMs"] = 5_000
    archive["trackManifest"][0]["sampleCount"] = 80_000
    detail["audioAssets"].append(_retained_meeting_mix(tmp_path, meeting_id, "mixed", duration_ms=3_000))
    monkeypatch.setattr(web_api, "meeting_max_duration_seconds", lambda *_args: 4)
    limited = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert not limited["fullTranscriptAvailable"]
    assert "selected model" in limited["fullTranscriptUnavailableReason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_minutes,available", [(60, False), (61, True)])
async def test_legacy_retranscription_uses_last_track_end_on_the_meeting_clock(
    monkeypatch, tmp_path, limit_minutes, available
):
    meeting_id = "e" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    archive = detail["audioAssets"][0]
    archive["trackManifest"].append(
        {
            **archive["trackManifest"][0],
            "source": "system",
            "streamIndex": 1,
            "timelineOriginMs": 59 * 60_000,
            "durationMs": 2 * 60_000,
            "sampleCount": 2 * 60 * 16_000,
        }
    )
    detail["audioAssets"] = [archive]
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    monkeypatch.setattr(web_api, "meeting_max_duration_seconds", lambda *_args: limit_minutes * 60)

    capabilities = await web_api._meeting_reprocessing_capabilities(
        SimpleNamespace(_meeting_store=_ReprocessStore()), detail
    )

    assert capabilities["fullTranscriptAvailable"] is available
    if not available:
        assert "60 minutes" in capabilities["fullTranscriptUnavailableReason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_source", ["mixed", "mic_clean"])
async def test_reprocessing_requires_raw_audio_for_gap_in_clean_microphone(monkeypatch, tmp_path, old_source):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "microphone-gaps.db")
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    database.init_database()
    store = MeetingStore()
    store.initialize()
    try:
        store.set_speaker_library_enabled(True)
        meeting_id = store.create(MeetingCreate(title="Microphone coverage", consent_confirmed=True))["id"]
        for source, seq, start, end in (
            ("microphone", 0, 0, 4_000),
            ("mic_clean", 0, 0, 1_000),
            ("mic_clean", 1, 3_000, 4_000),
        ):
            store.add_audio_chunk(
                meeting_id,
                source=source,
                sequence=seq,
                relative_path=f"{meeting_id}/audio/{source}-{seq:06d}.wav",
                started_at_ms=start,
                ended_at_ms=end,
            )
        detail = _ready_reprocess_detail(tmp_path, meeting_id)
        raw_archive = detail["audioAssets"][0]
        detail["audioAssets"] = [_retained_meeting_mix(tmp_path, meeting_id, old_source)]
        controller = SimpleNamespace(
            _meeting_store=store, _speaker_model=SimpleNamespace(status=lambda: {"installed": True})
        )
        missing_raw = await web_api._meeting_reprocessing_capabilities(controller, detail)
        assert not missing_raw["fullTranscriptAvailable"]
        assert not missing_raw["speakerIdentityAvailable"]

        detail["audioAssets"].append(raw_archive)
        with_raw_archive = await web_api._meeting_reprocessing_capabilities(controller, detail)
        assert with_raw_archive["fullTranscriptAvailable"]
        assert not with_raw_archive["speakerIdentityAvailable"]
    finally:
        database._close_all_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("source,speaker_ready", [("mixed", False), ("mic_clean", True), ("system", False)])
async def test_reprocessing_from_single_retained_opus(monkeypatch, tmp_path, source, speaker_ready):
    meeting_id = "d" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    mix = _retained_meeting_mix(tmp_path, meeting_id, source)
    detail["audioAssets"] = [mix]
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    controller = SimpleNamespace(
        _meeting_store=_ReprocessStore(),
        _speaker_model=SimpleNamespace(status=lambda: {"installed": True}),
    )
    caps = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert caps["fullTranscriptAvailable"]
    assert caps["speakerIdentityAvailable"] is speaker_ready
    if source == "mixed":
        assert "combined recording" in caps["speakerIdentityUnavailableReason"]

    monkeypatch.setattr(web_api, "meeting_max_duration_seconds", lambda *_args: 3)
    caps = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert not caps["fullTranscriptAvailable"]
    assert "selected model" in caps["fullTranscriptUnavailableReason"]

    mix["relativePath"] = f"{meeting_id}/final/microphone.opus"
    caps = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert not caps["fullTranscriptAvailable"]
    assert "verified recording" in caps["fullTranscriptUnavailableReason"]
    assert not caps["speakerIdentityAvailable"]


@pytest.mark.asyncio
async def test_reprocess_capabilities_expose_and_gate_the_active_speaker_task(monkeypatch, tmp_path):
    meeting_id = "f" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)

    gate = asyncio.Event()
    task = asyncio.create_task(
        gate.wait(),
        name=f"meeting-speaker-refresh-{meeting_id[:8]}",
    )
    controller = SimpleNamespace(
        _meeting_store=_ReprocessStore(),
        _speaker_model=SimpleNamespace(status=lambda: {"installed": True}),
        _meeting_tasks={meeting_id: task},
    )
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    try:
        capabilities = await web_api._meeting_reprocessing_capabilities(
            controller,
            detail,
        )
    finally:
        gate.set()
        await task

    assert capabilities["processingRunning"] is True
    assert capabilities["speakerIdentityRunning"] is True
    assert capabilities["speakerIdentityAvailable"] is False
    assert capabilities["fullTranscriptAvailable"] is False
    assert "already being refreshed" in capabilities["speakerIdentityUnavailableReason"].lower()


@pytest.mark.asyncio
async def test_speaker_refresh_worker_broadcasts_terminal_state_on_failure(monkeypatch, tmp_path):
    meeting_id = "9" * 32
    events = []

    class FailingFinalizer:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        async def reprocess_speaker_identity(_meeting_id):
            raise RuntimeError("local model unavailable")

    class Store:
        @staticmethod
        def get(_meeting_id):
            return {"id": _meeting_id, "state": "ready", "title": "Meeting"}

    async def broadcast(payload):
        events.append(payload)

    controller = SimpleNamespace(
        _meeting_store=Store(),
        _speaker_model=object(),
        _speaker_diarizer=object(),
        _transcript_artifacts=None,
        _meeting_tasks={meeting_id: asyncio.current_task()},
        broadcast=broadcast,
    )
    monkeypatch.setattr(web_api, "MeetingFinalizer", FailingFinalizer)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)

    with pytest.raises(RuntimeError, match="local model unavailable"):
        await web_api.ScriberWebController._run_meeting_speaker_reprocessing(
            controller,
            meeting_id,
        )

    assert any(
        event.get("type") == "meeting_analysis_progress"
        and event.get("progress") == 1.0
        and event.get("status") == "Speaker matches could not be refreshed"
        for event in events
    )
    assert events[-1]["type"] == "meeting_state"
    assert events[-1]["meeting"]["state"] == "ready"
    assert meeting_id not in controller._meeting_tasks


@pytest.mark.asyncio
async def test_meeting_workers_share_a_gate_but_import_jobs_have_their_own_slot():
    gate = asyncio.Event()
    calls = []

    async def finalize(key):
        calls.append(("finalize", key))

    async def analyze(key):
        calls.append(("analyze", key))

    controller = SimpleNamespace(
        _loop=asyncio.get_running_loop(),
        _meeting_tasks={},
        _meeting_import_tasks={},
        _run_meeting_finalization=finalize,
        _run_meeting_analysis=analyze,
        _run_meeting_import=analyze,
    )
    api = web_api.ScriberWebController
    assert api.schedule_meeting_finalization(controller, "one", start_gate=gate)
    first = controller._meeting_tasks["one"]
    assert not api.schedule_meeting_analysis(controller, "one")
    assert api.schedule_meeting_import(controller, "one")
    assert not api.schedule_meeting_import(controller, "one")
    await controller._meeting_import_tasks["one"]
    assert calls == [("analyze", "one")]
    gate.set()
    await first
    assert api.schedule_meeting_analysis(controller, "one")
    await controller._meeting_tasks["one"]
    assert calls == [("analyze", "one"), ("finalize", "one"), ("analyze", "one")]
    assert not controller._meeting_tasks
    assert not controller._meeting_import_tasks


@pytest.mark.asyncio
async def test_speaker_refresh_scheduler_consumes_background_failure():
    meeting_id = "8" * 32

    async def fail(_meeting_id):
        raise RuntimeError("background failure")

    controller = SimpleNamespace(
        _meeting_tasks={},
        _loop=asyncio.get_running_loop(),
        _run_meeting_speaker_reprocessing=fail,
    )
    assert web_api.ScriberWebController.schedule_meeting_speaker_reprocessing(
        controller,
        meeting_id,
    )
    task = controller._meeting_tasks[meeting_id]
    result = await task
    await asyncio.sleep(0)

    assert result == {
        "meetingId": meeting_id,
        "errorCode": "RuntimeError",
    }
    assert meeting_id not in controller._meeting_tasks


@pytest.mark.asyncio
async def test_reprocess_capabilities_accept_analysis_failed_and_require_playback_integrity(monkeypatch, tmp_path):
    meeting_id = "d" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    detail["state"] = "analysis_failed"

    controller = SimpleNamespace(
        _meeting_store=_ReprocessStore(),
        _speaker_model=SimpleNamespace(status=lambda: {"installed": True}),
    )
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)

    available = await web_api._meeting_reprocessing_capabilities(controller, detail)

    assert available["speakerIdentityAvailable"] is True
    assert available["fullTranscriptAvailable"] is True

    detail["audioAssets"][1]["sha256"] = "not-a-sha256"
    incomplete = await web_api._meeting_reprocessing_capabilities(controller, detail)

    assert incomplete["speakerIdentityAvailable"] is False
    assert "playback audio" in incomplete["speakerIdentityUnavailableReason"].lower()


@pytest.mark.asyncio
async def test_speaker_reprocess_requires_system_speaker_but_not_microphone_speaker_id(monkeypatch, tmp_path):
    meeting_id = "e" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    system_path = tmp_path / "meetings" / meeting_id / "final" / "system.opus"
    system_path.write_bytes(b"system-speaker-playback")
    detail["segments"] = [
        {
            "id": "system-segment",
            "revision": "canonical",
            "source": "system",
            "startMs": 0,
            "endMs": 4_000,
            "text": "Remote participant",
        }
    ]
    detail["audioAssets"][1] = {
        "kind": "playback_system",
        "relativePath": f"{meeting_id}/final/system.opus",
        "byteSize": system_path.stat().st_size,
        "sha256": hashlib.sha256(system_path.read_bytes()).hexdigest(),
    }

    controller = SimpleNamespace(
        _meeting_store=_ReprocessStore(),
        _speaker_model=SimpleNamespace(status=lambda: {"installed": True}),
    )
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)

    without_diarization = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert without_diarization["speakerIdentityAvailable"] is False

    detail["segments"][0]["speakerId"] = "speaker-remote"
    with_diarization = await web_api._meeting_reprocessing_capabilities(controller, detail)
    assert with_diarization["speakerIdentityAvailable"] is True


@pytest.mark.asyncio
async def test_speaker_reprocess_returns_accepted_without_waiting_for_local_model(monkeypatch, tmp_path):
    meeting_id = "b" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    started = asyncio.Event()
    finish = asyncio.Event()

    class Store(_ReprocessStore):
        @staticmethod
        def detail(_meeting_id):
            assert _meeting_id == meeting_id
            return detail

        @staticmethod
        def get(_meeting_id):
            return {"id": _meeting_id, "state": "ready", "title": "Meeting"}

        @staticmethod
        def speaker_library_enabled():
            return True

    class Controller(web_api.ScriberWebController):
        def __init__(self):
            self._meeting_store = Store()
            self._speaker_model = SimpleNamespace(status=lambda: {"installed": True})
            self._meeting_tasks = {}

        def schedule_meeting_speaker_reprocessing(self, selected_id, *, start_gate):
            async def run():
                await start_gate.wait()
                started.set()
                await finish.wait()

            self._meeting_tasks[selected_id] = asyncio.create_task(run())
            return True

    controller = Controller()
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/reprocess")

    response = await handler(
        _DirectRequest(
            app,
            payload={"mode": "speaker_identity"},
            meeting_id=meeting_id,
        )
    )

    assert response.status == 202
    assert json.loads(response.body)["mode"] == "speaker_identity"
    await asyncio.wait_for(started.wait(), timeout=5.0)
    assert controller._meeting_tasks[meeting_id].done() is False
    finish.set()
    await controller._meeting_tasks[meeting_id]


@pytest.mark.asyncio
async def test_full_reprocess_reserves_current_settings_and_opens_worker_gate(monkeypatch, tmp_path):
    meeting_id = "c" * 32
    detail = _ready_reprocess_detail(tmp_path, meeting_id)
    detail["audioAssets"] = [_retained_meeting_mix(tmp_path, meeting_id, "mixed")]
    detail["state"] = "analysis_failed"
    reserved = {}
    broadcasts = []

    class Store(_ReprocessStore):
        @staticmethod
        def detail(_meeting_id):
            return detail

        @staticmethod
        def speaker_library_enabled():
            return True

        @staticmethod
        def reserve_full_reprocess(_meeting_id, **kwargs):
            reserved.update(meeting_id=_meeting_id, **kwargs)
            return {"id": _meeting_id, "state": "finalizing", "title": "Meeting"}

    class Controller(web_api.ScriberWebController):
        def __init__(self):
            self._meeting_store = Store()
            self._speaker_model = SimpleNamespace(status=lambda: {"installed": True})
            self._meeting_tasks = {}

        def schedule_meeting_finalization(self, selected_id, *, start_gate):
            async def run():
                await start_gate.wait()

            self._meeting_tasks[selected_id] = asyncio.create_task(run())
            return True

        async def broadcast(self, payload):
            broadcasts.append(payload)

    controller = Controller()
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", True)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "deepgram_async")
    monkeypatch.setattr(web_api.Config, "MEETING_ANALYSIS_MODEL", "gpt-5-mini")
    monkeypatch.setattr(web_api, "_provider_readiness_error", lambda _provider: None)
    app = web_api.create_app(controller)
    handler = _route_handler(app, "POST", "/api/meetings/{id}/reprocess")

    response = await handler(
        _DirectRequest(
            app,
            payload={"mode": "full_transcript"},
            meeting_id=meeting_id,
        )
    )

    assert response.status == 202
    assert reserved == {
        "meeting_id": meeting_id,
        "final_provider": "deepgram_async",
        "final_model": "nova-3",
        "analysis_model": "gpt-5-mini",
        "voice_library_enabled": True,
    }
    assert broadcasts[-1]["type"] == "meeting_state"
    await controller._meeting_tasks[meeting_id]
