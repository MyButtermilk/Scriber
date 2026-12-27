from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import struct
import subprocess
import sys
import tempfile
import time
import wave
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Repository imports intentionally follow the sys.path bootstrap above.
from scripts.frontend_accessibility import (  # noqa: E402
    inspect_accessibility,
    inspect_keyboard,
    press_key,
    text_contrast,
)
from scripts.frontend_podcast_samples import MEDIA_VERSION, PODCAST_TRANSCRIPT_ID, PodcastSamples  # noqa: E402
from scripts.measure_history_scroll_baseline import (  # noqa: E402
    CdpClient,
    connect_to_browser,
    find_free_port,
    resolve_browser_path,
    start_browser,
    start_vite,
    terminate_process as terminate_process_parent,
    transcript_item,
    wait_http,
)
from src import cohere_model as cohere  # noqa: E402
from src.onnx_catalog import DEFAULT_MODEL, ONNX_MODELS, model_metadata  # noqa: E402

YOUTUBE_JOB_ID = "acc309fa39cf4eb7979ec379a34f60e6"
HELD_DICTATION_ID = "645e3254b8ac4c469ac805c262d12cf3"
HELD_DICTATION_TEXT = "Bitte den Termin bestätigen.\n\nNachtrag zur Wohnung."
# Use the production allowlist. The local proxy fixture returns its own SVG without a network request.
YOUTUBE_THUMBNAIL = "https://i.ytimg.com/vi/video-smoke/hqdefault.jpg"
CHANNEL_SEARCH = "Werkstatt am See"
CHANNEL_NAME = "Werkstatt Bodensee"
CHANNEL_ID = "UC" + "A" * 22
SECOND_CHANNEL_ID = "UC" + "B" * 22
SECOND_CHANNEL_HANDLE = "@Kulturküche"
ROUTE_EXPECTATIONS: dict[str, list[str]] = {
    "/": ["Live Transcription", "Recent Recordings"],
    "/youtube": ["YouTube transcription", "Recent videos"],
    "/file": ["File transcription", "Recent files"],
    "/podcasts": ["Podcasts", "Your subscriptions", "Der Markt am alten Hafen"],
    "/meetings": ["Meeting workspace", "Meetings", "Start meeting"],
    "/debug": [
        "Debug Console",
        "ui-debug-sample.log",
        "Debug console sample error",
        "Support bundle",
        "All levels",
    ],
    "/settings": ["Settings", "Microphone input", "Recording control"],
    "/transcript/mic-00001": ["Synthetic Recording 00002", "Summary", "Transcript"],
    "/transcript/file-00001": ["Synthetic File 00002", "Summary", "Transcript"],
    "/transcript/youtube-processing-smoke": [
        "Synthetic YouTube Processing",
        "Synthetic completed summary after YouTube processing.",
        "Transcript",
    ],
    "/transcript/mic-no-summary-smoke": [
        "Synthetic No Summary Recording",
        "Summarize",
        "Transcript",
    ],
    "/transcript/mic-summary-failed-smoke": [
        "Synthetic Failed Summary Recording",
        "Summary generation failed",
        "Retry Summary",
        "Transcript",
    ],
}

FAST_TAB_SWITCH_SEQUENCE = [
    "/youtube",
    "/file",
    "/podcasts",
    "/meetings",
    "/settings",
    "/",
    "/youtube",
    "/meetings",
    "/file",
    "/",
]

PRIMARY_TAB_SHELLS = [
    ("/", "live-mic"),
    ("/meetings", "meetings"),
    ("/youtube", "youtube"),
    ("/file", "file"),
    ("/podcasts", "podcasts"),
    ("/debug", "console"),
    ("/settings", "settings"),
]

SUMMARY_READING_TRACK_VIEWPORT = {
    "width": 2048,
    "height": 1252,
    "deviceScaleFactor": 1,
}


def terminate_process_tree(process: Any) -> None:
    if process.poll() is not None:
        return
    if sys.platform.startswith("win"):
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            terminate_process_parent(process)
        return
    terminate_process_parent(process)


def youtube_channel_sample(channel_id: str, publication: str = "") -> dict[str, Any]:
    """Two distinct owners and an optional publication after the first subscription."""
    first = channel_id == CHANNEL_ID
    title = "Werkstatt Bodensee – Gespräche über Stadt & Verkehr" if first else "Kulturküche München"

    def video(video_id: str, name: str, published: str) -> dict[str, Any]:
        return {
            "videoId": video_id,
            "title": name,
            "channelId": channel_id,
            "channelTitle": title,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "thumbnailUrl": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "duration": "14:20",
            "publishedAt": published,
            "viewCount": 1234,
            "likeCount": 56,
        }

    if first:
        items = [video("lake-smoke1", "Das Hafenviertel im Wandel", "2025-03-10T12:00:00Z")]
        if publication:
            items.insert(0, video("lake-smoke2", "Neue Wege zwischen Stadt und See", publication))
    else:
        items = [video("food-smoke1", "Unterwegs auf dem Wochenmarkt", "2025-04-15T10:00:00Z")]
    return {
        "channelId": channel_id,
        "title": title,
        "url": f"https://www.youtube.com/channel/{channel_id}",
        "items": items,
    }


class FrontendSmokeBackend:
    def __init__(self, *, port: int, item_count: int) -> None:
        self.port = port
        self.item_count = item_count
        self.layout_examples = False
        self.runner: web.AppRunner | None = None
        self.request_log: list[dict[str, Any]] = []
        self.settings = self._default_settings()
        self.websockets: set[web.WebSocketResponse] = set()
        self.session_token_required = False
        self.health_ready = True
        self.fail_older_recordings = False
        self.session_token = "smoke-session-token"
        self.transcript_detail_counts: dict[str, int] = {}
        self.transcript_exports: list[dict[str, str]] = []
        self.summarized_transcripts: set[str] = set()
        self.summarize_counts: dict[str, int] = {}
        self.canceled_transcripts: set[str] = set()
        self.cancel_counts: dict[str, int] = {}
        self.resume_ids: list[str] = []
        self.settings_patches: list[dict[str, Any]] = []
        self.settings_get_count = 0
        self.cleanup_switch_fault = False
        self.cohere_gate: asyncio.Event | None = None
        self.cohere_downloads = 0
        self.live_mic_state: dict[str, Any] = {
            "apiVersion": "1",
            "type": "state",
            "sessionId": None,
            "listening": False,
            "voiceEnrollmentActive": False,
            "status": "Stopped",
            "current": None,
            "backgroundProcessing": False,
            "recordingState": "idle",
            "transcribing": False,
            "micStartPending": False,
        }
        self.live_mic_controls: list[str] = []
        self.live_mic_stop_targets: list[str | None] = []
        self.live_mic_stop_received = asyncio.Event()
        self.live_mic_state_reads = 0
        self.runtime_logs_deleted = False
        self.support_bundle_count = 0
        self.file_uploads: list[dict[str, Any]] = []
        self.file_preparation_gate: asyncio.Event | None = None
        self.runtime_logs_count = 0
        self.diagnostic_requests = 0
        self.youtube_search_requests: list[str] = []
        self.youtube_transcribe_requests: list[dict[str, Any]] = []
        self.youtube_channel_requests: list[str] = []
        self.youtube_name_searches: list[str] = []
        self.youtube_channel_publication = ""
        self.youtube_channel_offline = False
        self.youtube_channel_gate: asyncio.Event | None = None
        self.autostart_enabled = False
        self.autostart_available = True
        self.autostart_requests: list[dict[str, Any]] = []
        self.deleted_transcript_ids: set[str] = set()
        self.processing_started_at = datetime.now(UTC).isoformat()
        self.podcasts = PodcastSamples(present=bool(item_count), timestamp=self.processing_started_at)
        self.media_examples: dict[str, dict[str, Any]] = {}
        self.media_help_case = ""
        self.meeting: dict[str, Any] | None = None
        self.meeting_requests: list[str] = []
        self.meeting_exports: list[str] = []
        self.meeting_email_exports: list[str] = []
        self.meeting_deliveries: list[dict[str, Any]] = []
        self.meeting_start_payload: dict[str, Any] = {}
        self.meeting_imports: dict[str, dict[str, Any]] = {}
        self.diarization_component_installed = False
        self.speaker_profiles = [
            {
                "id": "profile-smoke-a",
                "displayName": "Speaker a1b2c3",
                "sampleCount": 4,
                "isNamed": False,
                "enrolled": False,
                "enrollmentSampleCount": 0,
                "enrolledAt": "",
                "createdAt": "2026-06-01T10:00:00Z",
                "updatedAt": "2026-06-01T10:00:00Z",
                "preview": {
                    "token": "smoke-a",
                    "url": "/api/meetings/speaker-profile-preview/smoke-a",
                    "startMs": 0,
                    "endMs": 4_000,
                    "durationMs": 4_000,
                    "source": "system",
                },
            },
            {
                "id": "profile-smoke-b",
                "displayName": "Grace Hopper",
                "sampleCount": 7,
                "isNamed": True,
                "enrolled": False,
                "enrollmentSampleCount": 0,
                "enrolledAt": "",
                "createdAt": "2026-06-01T10:00:00Z",
                "updatedAt": "2026-06-01T10:00:00Z",
                "preview": {
                    "token": "smoke-b",
                    "url": "/api/meetings/speaker-profile-preview/smoke-b",
                    "startMs": 0,
                    "endMs": 4_000,
                    "durationMs": 4_000,
                    "source": "system",
                },
            },
        ]
        self.outlook_connected = False
        self.outlook_synced = False
        self.meeting_detection_candidate: dict[str, Any] | None = {
            "detectionId": "detection-smoke-1",
            "label": "Zoom",
            "source": "windowAndRenderSession",
            "detectedAt": datetime.now(UTC).isoformat(),
            "calendarEvent": None,
        }

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        @web.middleware
        async def cors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
            if request.method == "OPTIONS":
                response: web.StreamResponse = web.Response()
            elif self._requires_session_token(request) and not self._has_valid_session_token(request):
                response = web.json_response({"message": "Session token required"}, status=401)
            else:
                response = await handler(request)

            origin = request.headers.get("Origin")
            if origin:
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Scriber-Token"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            return response

        app = web.Application(middlewares=[cors_middleware])
        app.router.add_get("/api/health", self.health)
        app.router.add_get("/api/settings", self.get_settings)
        self.podcasts.register(app)
        app.router.add_put("/api/settings", self.put_settings)
        app.router.add_get("/api/state", self.live_mic_get_state)
        app.router.add_post("/api/live-mic/start", self.live_mic_start)
        app.router.add_post("/api/live-mic/stop-request", self.live_mic_stop)
        app.router.add_get("/api/autostart", self.autostart)
        app.router.add_post("/api/autostart", self.autostart)
        app.router.add_get("/api/microphones", self.microphones)
        app.router.add_post("/api/microphones/refresh", self.microphones)
        app.router.add_get("/api/runtime", self.runtime)
        app.router.add_post("/api/runtime/frontend-ready", self.frontend_ready)
        app.router.add_get("/api/onnx/models", self.local_models)
        app.router.add_post("/api/onnx/download", self.cohere_download)
        app.router.add_get("/api/local-polishing/models", self.local_models)
        app.router.add_get("/api/meetings", self.meetings)
        app.router.add_get("/api/meeting-imports", self.list_meeting_imports)
        app.router.add_post("/api/meeting-imports", self.create_meeting_import)
        app.router.add_get("/api/meeting-imports/{import_id}", self.get_meeting_import)
        app.router.add_put("/api/meeting-imports/{import_id}/content", self.upload_meeting_import)
        app.router.add_delete("/api/meeting-imports/{import_id}", self.cancel_meeting_import)
        app.router.add_post("/api/meetings/import", self.import_meeting)
        app.router.add_post("/api/meetings", self.start_meeting)
        app.router.add_get("/api/meetings/capabilities", self.meeting_capabilities)
        app.router.add_get("/api/meetings/audio-devices", self.meeting_audio_devices)
        app.router.add_post("/api/meetings/device-test", self.meeting_device_test)
        app.router.add_get("/api/meeting-profiles", self.meeting_profiles)
        app.router.add_get("/api/meetings/profiles", self.meeting_profiles)
        app.router.add_get("/api/meetings/speaker-profiles", self.meeting_speaker_profiles)
        app.router.add_get(
            "/api/meetings/speaker-profile-preview/{token}",
            self.meeting_speaker_profile_preview,
        )
        app.router.add_post("/api/meetings/speaker-profiles/enroll", self.enroll_meeting_speaker_profile)
        app.router.add_patch("/api/meetings/speaker-profiles/{profile_id}", self.patch_meeting_speaker_profile)
        app.router.add_delete("/api/meetings/speaker-profiles/{profile_id}", self.delete_meeting_speaker_profile)
        app.router.add_get("/api/meetings/speaker-model", self.meeting_speaker_model)
        app.router.add_get("/api/meetings/diarization-component", self.diarization_component)
        app.router.add_post("/api/meetings/diarization-component", self.install_diarization_component)
        app.router.add_get("/api/meetings/detection", self.meeting_detection)
        app.router.add_post("/api/meetings/detection/dismiss", self.dismiss_meeting_detection)
        app.router.add_get("/api/meetings/{meeting_id}/audio", self.meeting_audio)
        app.router.add_get("/api/meetings/{meeting_id}/audio/{source}", self.meeting_audio)
        app.router.add_get(
            "/api/meetings/{meeting_id}/speaker-assignments",
            self.meeting_speaker_assignments,
        )
        app.router.add_get("/api/meetings/{meeting_id}", self.meeting_detail)
        app.router.add_delete("/api/meetings/{meeting_id}", self.delete_meeting)
        app.router.add_post("/api/meetings/{meeting_id}/chat", self.meeting_chat)
        app.router.add_post("/api/meetings/{meeting_id}/deliveries/preview", self.meeting_delivery_preview)
        app.router.add_get("/api/meetings/{meeting_id}/deliveries", self.meeting_delivery_list)
        app.router.add_post("/api/meetings/{meeting_id}/deliveries", self.meeting_delivery)
        app.router.add_put("/api/meetings/{meeting_id}/notes", self.meeting_note)
        app.router.add_post("/api/meetings/{meeting_id}/notes", self.meeting_note)
        app.router.add_patch("/api/meetings/{meeting_id}/action-items/{item_id}", self.meeting_action_item)
        app.router.add_patch("/api/meetings/{meeting_id}/speakers/{speaker_id}/attendee", self.meeting_speaker)
        app.router.add_patch("/api/meetings/{meeting_id}/segments/{segment_id}", self.meeting_segment_edit)
        app.router.add_post("/api/meetings/{meeting_id}/segments/{segment_id}/undo", self.meeting_segment_undo)
        app.router.add_get("/api/meetings/{meeting_id}/export/{format}", self.meeting_export)
        app.router.add_get("/api/meetings/{meeting_id}/email-preview", self.meeting_email_preview)
        app.router.add_get("/api/meetings/{meeting_id}/export-email", self.meeting_export_email)
        app.router.add_post("/api/meetings/{meeting_id}/{action}", self.meeting_action)
        app.router.add_get("/api/calendar/outlook/status", self.outlook_status)
        app.router.add_post("/api/calendar/outlook/connect", self.outlook_connect)
        app.router.add_post("/api/calendar/outlook/sync", self.outlook_sync)
        app.router.add_delete("/api/calendar/outlook", self.outlook_disconnect)
        app.router.add_get("/api/youtube/search", self.youtube_search)
        app.router.add_post("/api/youtube/channel", self.youtube_channel)
        app.router.add_post("/api/youtube/channel/search", self.youtube_channel_search)
        app.router.add_get("/api/youtube/video", self.youtube_video)
        app.router.add_get("/api/youtube/thumbnail", self.youtube_thumbnail)
        app.router.add_get("/api/youtube/session", self.ok_response)
        app.router.add_get("/api/youtube/session/login", self.ok_response)
        app.router.add_get("/api/youtube/session/browser-connect", self.ok_response)
        app.router.add_post("/api/youtube/transcribe", self.youtube_transcribe)
        app.router.add_post("/api/file/transcribe", self.file_transcribe)
        app.router.add_get("/api/runtime/logs", self.runtime_logs)
        app.router.add_get("/api/runtime/post-processing-diagnostics", self.post_processing_diagnostics)
        app.router.add_delete("/api/runtime/logs", self.delete_runtime_logs)
        app.router.add_post("/api/runtime/support-bundle", self.support_bundle)
        app.router.add_get("/api/transcripts", self.transcripts)
        app.router.add_get("/api/transcripts/{transcript_id}/export/{format}", self.transcript_export)
        app.router.add_get("/api/transcripts/recent", self.recent_transcripts)
        app.router.add_get("/api/transcripts/{transcript_id}", self.transcript_detail)
        app.router.add_delete("/api/transcripts/{transcript_id}", self.delete_transcript)
        app.router.add_post("/api/transcripts/{transcript_id}/cancel", self.ok_response)
        app.router.add_post("/api/transcripts/{transcript_id}/resume-file", self.resume_file)
        app.router.add_post("/api/transcripts/{transcript_id}/summarize", self.summarize_transcript)
        app.router.add_get("/ws", self.websocket)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", self.port)
        await site.start()

    def _requires_session_token(self, request: web.Request) -> bool:
        if not self.session_token_required:
            return False
        if request.path == "/api/health":
            return False
        return request.path == "/ws" or request.path.startswith("/api/")

    def _has_valid_session_token(self, request: web.Request) -> bool:
        return (
            request.query.get("scriberToken") == self.session_token
            or request.headers.get("X-Scriber-Token") == self.session_token
        )

    async def close(self) -> None:
        if self.cohere_gate:
            self.cohere_gate.set()
        for ws in tuple(self.websockets):
            with suppress(Exception):
                await ws.close()
        self.websockets.clear()
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    async def broadcast_history_updated(self) -> None:
        stale: list[web.WebSocketResponse] = []
        for ws in tuple(self.websockets):
            try:
                await ws.send_json({"apiVersion": "1", "type": "history_updated"})
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.websockets.discard(ws)

    async def broadcast_event(self, payload: dict[str, Any]) -> None:
        stale: list[web.WebSocketResponse] = []
        for ws in tuple(self.websockets):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.websockets.discard(ws)

    async def broadcast_meeting_reconnect_cycle(self, meeting_id: str) -> None:
        await asyncio.sleep(0.25)
        base = {
            "apiVersion": "1",
            "type": "meeting_live_status",
            "meetingId": meeting_id,
            "source": "system",
            "reconnectCount": 1,
        }
        await self.broadcast_event({**base, "status": "reconnecting"})
        await asyncio.sleep(0.4)
        await self.broadcast_event({**base, "status": "recovered"})

    async def disconnect_websockets(self) -> set[web.WebSocketResponse]:
        disconnected = set(self.websockets)
        for ws in disconnected:
            with suppress(Exception):
                await ws.close(code=1012, message=b"frontend smoke reconnect")
        return disconnected

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "ready": self.health_ready,
                "apiVersion": "1",
                "runtimeMode": "frontend-browser-smoke",
                "workerVersion": "0.1.0",
            }
        )

    async def runtime(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "ready": True,
                "apiVersion": "1",
                "runtimeMode": "frontend-browser-smoke",
                "featureFlags": {"sessionTokenRequired": self.session_token_required},
            }
        )

    async def frontend_ready(self, request: web.Request) -> web.Response:
        return web.json_response({"apiVersion": "1", "ready": True})

    async def get_settings(self, request: web.Request) -> web.Response:
        self.settings_get_count += 1
        if self.cleanup_switch_fault and self.settings.get("postProcessingEngine") == "cloud":
            return web.json_response({"message": "PRIVATE_PAYLOAD"}, status=503)
        return web.json_response(self.settings)

    async def put_settings(self, request: web.Request) -> web.Response:
        patch = await request.json()
        if isinstance(patch, dict):
            self.settings_patches.append(patch)
            # Match the partial credential updates supported by the real settings API.
            keys = {**self.settings["apiKeys"], **patch.get("apiKeys", {})}
            self.settings.update(patch, apiKeys=keys)
            # A successful shortcut write returns both forms of the same
            # binding. Leaving the previous raw key simulates a failed save.
            for key in ("hotkey", "postProcessingHotkey", "meetingHotkey"):
                if key in patch:
                    self.settings[key + "Raw"] = patch[key].replace(" ", "").lower()
            if self.cleanup_switch_fault and patch.get("postProcessingEngine"):
                return web.json_response({})
        return web.json_response(self.settings)

    async def autostart(self, request: web.Request) -> web.Response:
        if request.method == "POST":
            payload = await request.json()
            if isinstance(payload, dict):
                self.autostart_enabled = bool(payload.get("enabled"))
                self.autostart_requests.append({"enabled": self.autostart_enabled})
        return web.json_response({"enabled": self.autostart_enabled, "available": self.autostart_available})

    async def microphones(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "devices": [
                    {"deviceId": "default", "label": "Default Microphone"},
                    {"deviceId": "usb-smoke-mic", "label": "USB Smoke Microphone"},
                ],
                "favoriteMicRestored": False,
            }
        )

    def reset_cohere_sample(self) -> None:
        self.settings = dict(self._default_settings(), onnxModel=DEFAULT_MODEL, onnxQuantization="int8")
        self.settings_patches.clear()
        self.cohere_gate = asyncio.Event()
        self.cohere_downloads = 0

    async def cohere_download(self, request: web.Request) -> web.Response:
        gate = self.cohere_gate
        if gate is None:
            raise web.HTTPNotFound()
        self.cohere_downloads += 1
        pair = {"modelId": cohere.MODEL_ID, "quantization": cohere.QUANTIZATION}
        if await request.json() != pair:
            raise web.HTTPBadRequest()
        if self.cohere_downloads != 1:
            raise web.HTTPConflict()
        event = {"apiVersion": "1", "type": "onnx_download_progress", **pair}
        await self.broadcast_event(dict(event, status="downloading", progress=99.9, message="Verifying model files..."))
        await gate.wait()
        await self.broadcast_event(dict(event, status="ready", progress=100, message="Download complete"))
        return web.json_response({"success": True, **pair})

    async def local_models(self, request: web.Request) -> web.Response:
        if request.path == "/api/local-polishing/models":
            return web.json_response({"available": False, "message": "catalog_not_materialized", "models": []})
        if self.cohere_gate:
            # Share the public catalog without touching the model runtime or files.
            models = []
            for key, info in ONNX_MODELS.items():
                ready = key == DEFAULT_MODEL or (key == cohere.MODEL_ID and self.cohere_gate.is_set())
                models.append(
                    {
                        **model_metadata(key),
                        "supportsTimestamps": info["supports_timestamps"],
                        "status": "ready" if ready else "not_downloaded",
                        "downloaded": ready,
                    }
                )
            return web.json_response(
                {
                    "available": True,
                    "currentModel": self.settings["onnxModel"],
                    "quantization": self.settings["onnxQuantization"],
                    "models": models,
                }
            )
        return web.json_response(
            {
                "available": False,
                "message": "Local model downloads are disabled in frontend smoke.",
                "models": [],
                "currentModel": "",
                "quantization": "int8",
            }
        )

    def reset_channel_sample(self) -> None:
        self.youtube_channel_requests.clear()
        self.youtube_name_searches.clear()
        self.youtube_search_requests.clear()
        self.youtube_transcribe_requests.clear()
        self.youtube_channel_publication = ""

    async def youtube_search(self, request: web.Request) -> web.Response:
        self.youtube_search_requests.append(request.query.get("q", ""))
        if request.query.get("q") == CHANNEL_SEARCH:
            return web.json_response({"items": youtube_channel_sample(CHANNEL_ID)["items"]})
        if self.media_help_case == "offline":
            return web.json_response({"message": "YouTube API request failed"}, status=502)
        if self.media_help_case == "access":
            return web.json_response(
                {"message": "YouTube API key is missing. PRIVATE_PAYLOAD", "reference": "ac" * 16}, status=403
            )
        return web.json_response(
            {
                "items": [
                    {
                        "videoId": "video-smoke",
                        "title": "Synthetic YouTube Result",
                        "channelTitle": "Smoke Channel",
                        "url": "https://www.youtube.com/watch?v=video-smoke",
                        "thumbnailUrl": YOUTUBE_THUMBNAIL,
                        "duration": "04:20",
                        "publishedAt": "2026-06-01T12:00:00Z",
                        "viewCount": 1234,
                        "likeCount": 56,
                    }
                ]
            }
        )

    async def youtube_channel_search(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self.youtube_name_searches.append(payload["query"])

        def hit(channel_id: str, handle: str, subscribers: int | None, description: str) -> dict[str, Any]:
            return {
                "channelId": channel_id,
                "title": youtube_channel_sample(channel_id)["title"],
                "handle": handle,
                "description": description,
                "thumbnailUrl": "https://yt3.ggpht.com/channel-smoke",
                "subscriberCount": subscribers,
                "videoCount": 128,
            }

        items = [
            hit(CHANNEL_ID, "@werkstattbodensee", 48_200, "Gespräche über Stadt, Verkehr und das Leben am See."),
            hit(SECOND_CHANNEL_ID, SECOND_CHANNEL_HANDLE, None, "Rezepte und Märkte aus München."),
        ]
        return web.json_response(
            {"items": items if payload["query"] == CHANNEL_NAME else []}, headers={"Cache-Control": "no-store"}
        )

    async def youtube_channel(self, request: web.Request) -> web.Response:
        headers = {"Cache-Control": "no-store"}
        try:
            payload = await request.json() if request.content_type == "application/json" else None
        except ValueError, RecursionError:
            payload = None
        source = payload["source"] if isinstance(payload, dict) and set(payload) == {"source"} else None
        if request.query_string or source not in (CHANNEL_ID, SECOND_CHANNEL_ID, SECOND_CHANNEL_HANDLE):
            self.youtube_channel_requests.append("invalid")
            return web.json_response({"code": "youtube_channel_invalid"}, status=400, headers=headers)
        self.youtube_channel_requests.append(source)
        if self.youtube_channel_gate is not None:
            await asyncio.wait_for(self.youtube_channel_gate.wait(), timeout=12)
        if self.youtube_channel_offline:
            return web.json_response(
                {"code": "youtube_offline", "message": "PRIVATE_PAYLOAD"}, status=502, headers=headers
            )
        channel_id = CHANNEL_ID if source == CHANNEL_ID else SECOND_CHANNEL_ID
        return web.json_response(youtube_channel_sample(channel_id, self.youtube_channel_publication), headers=headers)

    async def youtube_video(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "videoId": "0wEjbSYNUM8",
                "title": "Synthetic YouTube URL Result",
                "channelTitle": "Smoke Channel",
                "url": "https://www.youtube.com/watch?v=0wEjbSYNUM8",
                "thumbnailUrl": YOUTUBE_THUMBNAIL,
                "duration": "04:20",
                "publishedAt": "2026-06-01T12:00:00Z",
                "viewCount": 1234,
                "likeCount": 56,
            }
        )

    async def youtube_thumbnail(self, request: web.Request) -> web.Response:
        self.request_log.append({"path": "/api/youtube/thumbnail", "url": request.query.get("url", "")})
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90" viewBox="0 0 160 90">'
            '<rect width="160" height="90" fill="#2f6fed"/>'
            '<circle cx="80" cy="45" r="24" fill="#ffffff" opacity="0.9"/>'
            '<path d="M73 32v26l24-13z" fill="#2f6fed"/>'
            "</svg>"
        )
        return web.Response(body=svg.encode("utf-8"), content_type="image/svg+xml")

    async def youtube_transcribe(self, request: web.Request) -> web.Response:
        payload = await request.json()
        if isinstance(payload, dict):
            self.youtube_transcribe_requests.append(payload)
        if self.media_help_case == "unconfirmed":
            return web.json_response({"success": True, "id": None, "message": "PRIVATE_PAYLOAD"}, status=202)
        return web.json_response(
            {
                "success": True,
                "id": YOUTUBE_JOB_ID,
                "title": "Synthetic Queued YouTube Transcription",
                "date": "Today, 12:40",
                "duration": "04:20",
                "status": "processing",
                "type": "youtube",
                "language": "auto",
                "step": "Queued",
                "channel": "Smoke Channel",
                "thumbnailUrl": YOUTUBE_THUMBNAIL,
                "message": "Synthetic transcription queued.",
            }
        )

    async def meetings(self, request: web.Request) -> web.Response:
        items = [self._meeting_summary()] if self.meeting else []
        if self.layout_examples and self.item_count and not items:
            now = datetime.now(UTC)
            items = [
                {
                    "id": f"example-{index}",
                    "title": title,
                    "state": state,
                    "origin": "imported" if index == 2 else "captured",
                    "createdAt": (now - timedelta(hours=4 + index * 16)).isoformat(),
                }
                for index, (title, state) in enumerate(
                    [
                        ("Abstimmung zum neuen Büro", "ready"),
                        ("Wochenplanung im Team", "ready"),
                        ("Interview zur Ausstellung", "analyzing"),
                        ("Projektbesprechung – Zeitplan und Aufgaben", "ready"),
                        ("Freigabe der Entwurfsplanung", "analysis_failed"),
                        ("Jour fixe", "ready"),
                    ]
                )
            ]
        active = (
            self._meeting_summary()
            if self.meeting
            and self.meeting["state"] in {"starting", "recording", "paused", "stopping", "finalizing", "analyzing"}
            else None
        )
        return web.json_response(
            {
                "apiVersion": "1",
                "items": items,
                "total": len(items),
                "limit": 50,
                "offset": 0,
                "activeMeeting": active,
            }
        )

    async def diarization_component(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "available": True,
                "enabled": True,
                "installed": self.diarization_component_installed,
                "engine": "sherpa-onnx",
                "version": "1.13.3",
                "segmentationModel": "pyannote-segmentation-3.0-int8",
                "embeddingModel": "3D-Speaker ERes2Net",
                "byteSize": 73_831_494 if self.diarization_component_installed else 0,
                "license": "Apache-2.0 runtime; model licenses are stored with the component",
            }
        )

    async def install_diarization_component(self, request: web.Request) -> web.Response:
        self.diarization_component_installed = True
        return await self.diarization_component(request)

    async def import_meeting(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        filename = "Imported meeting"
        async for field in reader:
            if field.name == "file":
                filename = Path(field.filename or filename).stem
                while await field.read_chunk():
                    pass
                break
        self.meeting = self._synthetic_meeting(filename)
        self.meeting["state"] = "finalizing"
        self.meeting["captureMetadata"]["captureKind"] = "meeting-file-import"
        self.meeting_requests.append("import")
        return web.json_response(self._meeting_summary(), status=202)

    async def create_meeting_import(self, request: web.Request) -> web.Response:
        payload = await request.json()
        import_id = f"import-smoke-{len(self.meeting_imports) + 1}"
        job = {
            "apiVersion": "1",
            "id": import_id,
            "state": "created",
            "originalFilename": payload.get("filename", "Imported meeting.webm"),
            "title": payload.get("title", "Imported meeting"),
            "language": payload.get("language", "auto"),
            "profileId": payload.get("profileId", "soniox-balanced"),
            "expectedBytes": payload.get("byteSize"),
            "receivedBytes": 0,
            "progress": 0,
            "status": "Created",
            "meetingId": None,
            "cancelRequested": False,
            "errorCode": "",
            "errorMessage": "",
            "createdAt": datetime.now(UTC).isoformat(),
            "updatedAt": datetime.now(UTC).isoformat(),
            "uploadUrl": f"/api/meeting-imports/{import_id}/content",
        }
        self.meeting_imports[import_id] = job
        return web.json_response(job, status=201)

    async def list_meeting_imports(self, request: web.Request) -> web.Response:
        try:
            limit = max(1, min(50, int(request.query.get("limit", "24"))))
        except ValueError:
            return web.json_response({"message": "invalid limit"}, status=400)
        items = list(reversed(list(self.meeting_imports.values())))[:limit]
        return web.json_response(
            {
                "apiVersion": "1",
                "items": items,
                "total": len(items),
                "limit": limit,
            }
        )

    async def get_meeting_import(self, request: web.Request) -> web.Response:
        job = self.meeting_imports.get(request.match_info["import_id"])
        return web.json_response(job or {"message": "not found"}, status=200 if job else 404)

    async def upload_meeting_import(self, request: web.Request) -> web.Response:
        import_id = request.match_info["import_id"]
        job = self.meeting_imports[import_id]
        received = 0
        async for chunk in request.content.iter_chunked(64 * 1024):
            received += len(chunk)
        job.update({"state": "received", "status": "Upload safely stored", "progress": 0.86, "receivedBytes": received})
        return web.json_response(job, status=202)

    async def cancel_meeting_import(self, request: web.Request) -> web.Response:
        job = self.meeting_imports.get(request.match_info["import_id"])
        if job is None:
            return web.json_response({"message": "not found"}, status=404)
        job.update({"state": "canceled", "status": "Canceled", "cancelRequested": True})
        await self.broadcast_event(
            {
                "apiVersion": "1",
                "type": "meeting_import_progress",
                "importId": job["id"],
                "phase": "canceled",
                "progress": 0,
                "status": "Meeting import canceled",
                "receivedBytes": job["receivedBytes"],
                "expectedBytes": job["expectedBytes"],
            }
        )
        return web.json_response(job)

    async def meeting_capabilities(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "platform": "windows",
                "shellIpcAvailable": True,
                "nativeMeetingCapture": True,
                "liveMicBusy": False,
                "activeMeeting": None,
                "sources": ["microphone", "system"],
                "requiresPermissionConfirmation": False,
                "longSession": {
                    "targetDurationSeconds": 18_000,
                    "checkpointIntervalSeconds": 30,
                    "requiredFreeBytes": 6 * 1024**3,
                    "availableFreeBytes": 7 * 1024**3,
                    "estimatedCaptureSeconds": 55_924,
                    "storageReady": True,
                },
            }
        )

    def _meeting_summary(self) -> dict[str, Any]:
        assert self.meeting is not None
        return {
            key: value
            for key, value in self.meeting.items()
            if key
            not in {
                "apiVersion",
                "segments",
                "speakers",
                "notes",
                "actionItems",
                "outputs",
                "outputVersions",
                "audioGaps",
                "audioAssets",
            }
        }

    def _synthetic_meeting(self, title: str) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        return {
            "apiVersion": "1",
            "id": "meeting-smoke-1",
            "title": title or "Synthetic meeting",
            "state": "recording",
            "language": "auto",
            "liveProvider": "soniox",
            "finalProvider": "soniox_async",
            "analysisModel": "gemini-flash-latest",
            "aecEnabled": True,
            "voiceLibraryEnabled": False,
            "consentConfirmed": False,
            "origin": "captured",
            "transcriptEditVersion": 0,
            "startedAt": now,
            "endedAt": None,
            "createdAt": now,
            "updatedAt": now,
            "errorCode": "",
            "errorMessage": "",
            "captureMetadata": {
                "aecActive": True,
                "calendarEvent": {
                    "participants": [
                        {"name": "Morgan Example", "address": "morgan@example.com"},
                        {"name": "Riley Example", "address": "riley@example.com"},
                    ],
                },
                "aecMetrics": {
                    "measurement": "render-active-raw-to-clean-energy-ratio",
                    "renderActiveFrames": 1800,
                    "renderActiveDurationMs": 18000,
                    "echoReductionDb": 8.4,
                },
            },
            "audioRetentionDays": 0,
            "segments": [],
            "speakers": [],
            "notes": [],
            "actionItems": [],
            "outputs": [],
            "outputVersions": [],
            "audioGaps": [],
            "audioAssets": [],
        }

    async def start_meeting(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self.meeting_start_payload = dict(payload)
        self.meeting = self._synthetic_meeting(str(payload.get("title", "")))
        self.meeting_requests.append("start")
        self._reconnect_cycle_task = asyncio.create_task(self.broadcast_meeting_reconnect_cycle(self.meeting["id"]))
        return web.json_response(self._meeting_summary())

    @staticmethod
    def _finalize_test_meeting(meeting: dict[str, Any]) -> None:
        meeting["state"] = "ready"
        meeting["endedAt"] = datetime.now(UTC).isoformat()
        meeting["audioAssets"] = [
            {
                "id": f"asset-{kind}",
                "meetingId": meeting["id"],
                "kind": kind,
                "relativePath": f"final/{kind}.opus",
                "codec": "opus",
                "sampleRate": 16000,
                "channels": 1,
                "durationMs": 10000,
                "byteSize": 32000,
                "sha256": "a" * 64,
                "trackManifestVersion": 2,
                "trackManifest": [
                    {
                        "source": source,
                        "codec": "opus",
                        "sampleRate": 16000,
                        "channels": 1,
                        "sampleCount": 160000,
                        "durationMs": 10000,
                        "timelineOriginMs": 0,
                        "pcmSha256": "b" * 64,
                        "equalityVerified": True,
                    }
                ],
                "equalityVerified": True,
                "createdAt": datetime.now(UTC).isoformat(),
            }
            for kind, source in (
                ("playback_mix", "mixed"),
                ("playback_microphone", "microphone"),
                ("playback_system", "system"),
            )
        ]
        meeting["segments"] = [
            {
                "id": "seg-smoke-001",
                "meetingId": meeting["id"],
                "revision": "canonical",
                "source": "microphone",
                "speakerId": "speaker-smoke-1",
                "speakerLabel": "Alex",
                "startMs": 0,
                "endMs": 4200,
                "durationMs": 4200,
                "text": "We decided to launch the meeting workspace on Friday.",
                "confidence": 0.98,
                "isFinal": True,
                "sequence": 1,
                "editVersion": 0,
                "editedAt": None,
                "createdAt": datetime.now(UTC).isoformat(),
            },
            {
                "id": "seg-smoke-002",
                "meetingId": meeting["id"],
                "revision": "canonical",
                "source": "system",
                "speakerId": "speaker-smoke-2",
                "speakerLabel": "Morgan",
                "startMs": 5000,
                "endMs": 8200,
                "durationMs": 3200,
                "text": "Customer approval remains open before release.",
                "confidence": 0.96,
                "isFinal": True,
                "sequence": 2,
                "editVersion": 0,
                "editedAt": None,
                "createdAt": datetime.now(UTC).isoformat(),
            },
        ]
        meeting["speakers"] = [
            {
                "id": "speaker-smoke-1",
                "meetingId": meeting["id"],
                "label": "Speaker 1",
                "displayName": "Alex",
                "sourceHint": "microphone",
                "profileId": None,
                "confidence": 0.98,
                "createdAt": meeting["createdAt"],
                "updatedAt": datetime.now(UTC).isoformat(),
            },
            {
                "id": "speaker-smoke-2",
                "meetingId": meeting["id"],
                "label": "Speaker 2",
                "displayName": "Morgan",
                "sourceHint": "system",
                "profileId": "profile-smoke-b",
                "confidence": 0.96,
                "createdAt": meeting["createdAt"],
                "updatedAt": datetime.now(UTC).isoformat(),
            },
        ]

    def _example_meeting(self, meeting_id: str) -> dict[str, Any]:
        meeting = self._synthetic_meeting("Abstimmung zum neuen Büro und zur Ausstellung im Frühjahr")
        meeting["id"] = meeting_id
        self._finalize_test_meeting(meeting)
        meeting["transcriptionMode"] = "live_final"
        meeting["segments"][0]["text"] = "Wir können die fertigen Entwürfe am Freitag vorstellen."
        meeting["segments"][1]["text"] = "Das passt. Ich reserviere den Raum für 10 Uhr und schicke die Einladung."
        if meeting_id == "example-brief":
            base = meeting["segments"]
            sentences = [
                "Der Vermieter hat den Einzug für den 1. März zugesagt, wenn wir bis Ende Januar unterschreiben.",
                "Dann sollten wir die Ausstellung auf den 14. März legen. Vorher sind die Räume nicht fertig.",
                "Die Elektriker brauchen noch eine Woche länger, das macht den Zeitplan eng.",
                "Ich frage morgen nach, ob sie am Samstag arbeiten können.",
                "Beim Budget liegen wir bei 18.400 Euro. Die Beleuchtung ist darin noch nicht enthalten.",
                "Das klären wir mit der Buchhaltung, bevor wir bestellen.",
            ]
            meeting["segments"] = [
                {
                    **base[i % 2],
                    "id": f"brief-{i}",
                    "sequence": i + 1,
                    "startMs": i * 700,
                    "endMs": i * 700 + 600,
                    "text": sentences[i % len(sentences)],
                }
                for i in range(14)
            ]
            now = datetime.now(UTC).isoformat()
            meeting["outputs"] = [
                {
                    "id": "output-brief",
                    "kind": "analysis",
                    "schemaVersion": "MeetingAnalysisV1",
                    "version": 1,
                    "supersedesId": None,
                    "transcriptRevision": "canonical",
                    "transcriptEditVersion": meeting["transcriptEditVersion"],
                    "provider": "synthetic",
                    "status": "completed",
                    "payload": {
                        "executiveSummary": (
                            "Der Umzug ins neue Büro findet am 1. März statt. Die Ausstellung eröffnet zwei Wochen "
                            "später, damit die Elektriker ihre Arbeit abschließen können. Das Budget von 18.400 Euro "
                            "reicht für den Umzug, die Beleuchtung muss noch freigegeben werden."
                        ),
                        "decisions": [
                            {"text": "Der Mietvertrag wird bis Ende Januar unterschrieben.", "segmentIds": ["brief-0"]},
                            {
                                "text": "Die Ausstellung eröffnet am 14. März.",
                                "segmentIds": ["brief-1", "brief-7"],
                            },
                        ],
                        "risks": [
                            {"text": "Die Elektriker brauchen eine Woche länger.", "segmentIds": ["brief-2"]},
                        ],
                        "openQuestions": [
                            {"text": "Wer gibt die Kosten für die Beleuchtung frei?", "segmentIds": ["brief-4"]},
                        ],
                    },
                    "errorMessage": "",
                    "updatedAt": now,
                }
            ]
            meeting["actionItems"] = [
                {
                    "id": f"action-brief-{i}",
                    "meetingId": meeting_id,
                    "text": text,
                    "owner": owner,
                    "dueDate": None,
                    "status": status,
                    "segmentIds": [f"brief-{i + 3}"],
                    "userModified": False,
                    "createdAt": now,
                    "updatedAt": now,
                }
                for i, (text, owner, status) in enumerate(
                    [
                        (
                            "Bei den Elektrikern nachfragen, ob sie auch am Samstag arbeiten können",
                            "Jana Weber",
                            "open",
                        ),
                        ("Angebot für die Beleuchtung einholen", None, "done"),
                    ]
                )
            ]
        if meeting_id in {"example-speakers", "example-people"}:
            meeting["captureMetadata"]["calendarEvent"] = None
            speakers = meeting["speakers"]
            speakers[0]["profileId"] = "profile-smoke-a"
            speakers.append(
                {
                    **speakers[1],
                    "id": "speaker-smoke-3",
                    "label": "Speaker 3",
                    "profileId": None,
                    "displayName": "Konferenzraum Verwaltung und Gebäudetechnik",
                    "participantLinkSource": "custom_name",
                    "displayNameSource": "manual",
                }
            )
            if meeting_id == "example-people":
                meeting["captureMetadata"]["calendarEvent"] = {
                    "subject": "Büroplanung",
                    "organizer": {"name": "Marlene Schuster", "participantId": "host", "address": "host@example.com"},
                    "participants": [
                        {"name": "Grace Hopper", "participantId": "guest", "address": "person@example.com"},
                        {
                            "name": "Julia Weber-Hoffmann von der Planungsgruppe",
                            "participantId": "optional",
                            "address": "julia.weber-hoffmann@example.com",
                            "type": "optional",
                        },
                        {"name": "Room", "participantId": "room", "address": "room@example.com", "type": "resource"},
                    ],
                    "start_at": meeting["startedAt"],
                    "end_at": meeting["endedAt"],
                }
        if meeting_id == "example-long":
            base = meeting["segments"]
            meeting["segments"] = [
                {
                    **base[i % 2],
                    "id": f"paragraph-{i}",
                    "sequence": i + 1,
                    "startMs": i * 6_000,
                    "endMs": i * 6_000 + base[i % 2]["durationMs"],
                    "text": f"{i + 1}. " + base[i % 2]["text"],
                    "alignmentQuality": "estimated",
                }
                for i in range(260)
            ]
            now = datetime.now(UTC).isoformat()
            meeting["transcriptCheckpoints"] = [
                {
                    "id": "save-52",
                    "meetingId": meeting_id,
                    "sequence": 52,
                    "cutoffMs": 1_560_000,
                    "segmentCount": 260,
                    "sources": ["microphone", "mic_clean", "system"],
                    "frontiers": {},
                    "commitOrdinal": 52,
                    "snapshotSha256": "a" * 64,
                    "createdAt": now,
                    "updatedAt": now,
                }
            ]
        if meeting_id in {"example-live", "example-long"}:
            meeting["state"] = "recording"
            meeting["startedAt"] = (datetime.now(UTC) - timedelta(minutes=26, seconds=17)).isoformat()
            meeting["endedAt"] = None
            meeting["audioAssets"] = []
            for segment in meeting["segments"]:
                segment["revision"] = "live"
        return meeting

    async def meeting_detail(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        return web.json_response(self.meeting)

    async def meeting_audio(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        sample_rate = 16_000
        frames = bytearray()
        for index in range(sample_rate * 10):
            sample = int(32767 * 0.08 * math.sin(2 * math.pi * 440 * index / sample_rate))
            frames.extend(struct.pack("<h", sample))
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(frames)
        return web.Response(
            body=output.getvalue(),
            content_type="audio/wav",
            headers={"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"},
        )

    async def delete_meeting(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        meeting_id = self.meeting["id"]
        self.meeting = None
        self.meeting_requests.append("delete")
        return web.json_response({"apiVersion": "1", "success": True, "id": meeting_id})

    async def meeting_action(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        action = request.match_info["action"]
        self.meeting_requests.append(action)
        if action == "pause":
            self.meeting["state"] = "paused"
        elif action == "resume":
            self.meeting["state"] = "recording"
            self.meeting["errorCode"] = ""
            self.meeting["errorMessage"] = ""
        elif action == "stop":
            self._finalize_test_meeting(self.meeting)
        elif action == "analyze":
            analysis = {
                "executiveSummary": "The team approved a Friday launch.",
                "topics": [{"text": "Launch readiness", "segmentIds": ["seg-smoke-001"]}],
                "decisions": [{"text": "Launch on Friday", "segmentIds": ["seg-smoke-001"]}],
                "openQuestions": [{"text": "Who owns release monitoring?", "segmentIds": ["seg-smoke-001"]}],
            }
            output = {
                "id": "output-smoke-1",
                "kind": "analysis",
                "schemaVersion": "MeetingAnalysisV1",
                "version": 1,
                "supersedesId": None,
                "transcriptRevision": "canonical",
                "transcriptEditVersion": self.meeting["transcriptEditVersion"],
                "provider": "synthetic",
                "status": "completed",
                "payload": analysis,
                "errorMessage": "",
                "updatedAt": datetime.now(UTC).isoformat(),
            }
            self.meeting["outputs"] = [output]
            self.meeting["outputVersions"] = []
            self.meeting["actionItems"] = [
                {
                    "id": "action-smoke-1",
                    "meetingId": self.meeting["id"],
                    "text": "Prepare the release checklist",
                    "owner": "Alex",
                    "dueDate": None,
                    "status": "open",
                    "segmentIds": ["seg-smoke-001"],
                    "userModified": False,
                    "createdAt": self.meeting["createdAt"],
                    "updatedAt": datetime.now(UTC).isoformat(),
                }
            ]
        else:
            return web.json_response({"message": "Unsupported meeting action"}, status=400)
        self.meeting["updatedAt"] = datetime.now(UTC).isoformat()
        return web.json_response(self._meeting_summary())

    async def meeting_chat(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self.meeting_requests.append("chat")
        return web.json_response(
            {
                "apiVersion": "1",
                "message": {
                    "content": f"Friday was selected for launch. Question: {payload.get('question', '')}",
                    "citations": ["seg-smoke-001"],
                },
            }
        )

    async def meeting_export(self, request: web.Request) -> web.Response:
        export_format = request.match_info["format"]
        self.meeting_exports.append(export_format)
        return web.Response(
            text="# Synthetic meeting export\n",
            content_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="meeting-smoke.{export_format}"'},
        )

    async def meeting_email_preview(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        return web.json_response(
            {
                "apiVersion": "1",
                "recipients": [
                    {"name": "Morgan Example", "address": "morgan@example.com"},
                    {"name": "Riley Example", "address": "riley@example.com"},
                ],
                "subject": "Meeting follow-up: Browser smoke product sync",
                "body": (
                    "Hello,\n\nHere is the follow-up for Browser smoke product sync.\n\n"
                    "Summary\nThe team approved a Friday launch.\n\n"
                    "Action items\n- Prepare the release checklist [Alex]\n\nBest regards"
                ),
            }
        )

    async def meeting_export_email(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        attachment = request.query.get("attachment", "")
        self.meeting_email_exports.append(attachment or "body")
        body = (
            b"Subject: Meeting follow-up: Browser smoke product sync\r\n"
            b"To: Morgan Example <morgan@example.com>, Riley Example <riley@example.com>\r\n"
            b"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            b"Synthetic Outlook-compatible meeting draft."
        )
        return web.Response(
            body=body,
            content_type="message/rfc822",
            headers={"Content-Disposition": 'attachment; filename="Browser smoke product sync - email draft.eml"'},
        )

    async def meeting_delivery_preview(self, request: web.Request) -> web.Response:
        payload = await request.json()
        if payload.get("url") != "https://automation.example/meeting":
            return web.json_response({"message": "Unexpected smoke webhook URL"}, status=400)
        return web.json_response(
            {
                "apiVersion": "1",
                "target": payload["url"],
                "previewHash": "preview-smoke-hash",
                "byteSize": 512,
                "payload": {
                    "event": "meeting.ready",
                    "meeting": {"title": "Browser smoke product sync"},
                    "segments": [{"id": "seg-smoke-001"}],
                    "notes": [],
                },
            }
        )

    async def meeting_delivery(self, request: web.Request) -> web.Response:
        payload = await request.json()
        if payload.get("confirmed") is not True or payload.get("previewHash") != "preview-smoke-hash":
            return web.json_response({"message": "Preview confirmation required"}, status=409)
        delivery = {
            "id": "delivery-smoke-1",
            "target": "https://automation.example/meeting",
            "status": "delivered",
            "attemptCount": 1,
        }
        self.meeting_deliveries.append(delivery)
        self.meeting_requests.append("webhook")
        return web.json_response({"apiVersion": "1", "delivery": delivery}, status=201)

    async def meeting_delivery_list(self, request: web.Request) -> web.Response:
        return web.json_response({"apiVersion": "1", "items": self.meeting_deliveries})

    async def meeting_note(self, request: web.Request) -> web.Response:
        payload = await request.json()
        bookmark = request.method == "POST"
        note = {
            "id": "bookmark-smoke" if bookmark else "workspace",
            "meetingId": request.match_info["meeting_id"],
            "body": str(payload.get("body") or ""),
            "atMs": payload.get("atMs") if bookmark else None,
            "createdAt": datetime.now(UTC).isoformat(),
            "updatedAt": datetime.now(UTC).isoformat(),
        }
        assert self.meeting is not None
        self.meeting["notes"] = [item for item in self.meeting["notes"] if item["id"] != note["id"]] + [note]
        self.meeting_requests.append("bookmark" if bookmark else "note")
        return web.json_response({"apiVersion": "1", **note})

    async def meeting_action_item(self, request: web.Request) -> web.Response:
        payload = await request.json()
        assert self.meeting is not None
        item = next(value for value in self.meeting["actionItems"] if value["id"] == request.match_info["item_id"])
        item.update(payload)
        item["userModified"] = True
        item["updatedAt"] = datetime.now(UTC).isoformat()
        self.meeting_requests.append("action-item")
        return web.json_response({"apiVersion": "1", **item})

    async def meeting_speaker(self, request: web.Request) -> web.Response:
        payload = await request.json()
        assert self.meeting is not None
        speaker = next(value for value in self.meeting["speakers"] if value["id"] == request.match_info["speaker_id"])
        if payload.get("confirmed") is not True or set(payload) != {"confirmed", "displayName"}:
            return web.json_response({"message": "Expected a confirmed local label"}, status=400)
        name = " ".join(payload["displayName"].split())
        speaker.update(displayName=name, displayNameSource="manual", participantLinkSource="custom_name")
        for segment in self.meeting["segments"]:
            if segment["speakerId"] == speaker["id"]:
                segment["speakerLabel"] = name
        self.meeting_requests.append("speaker")
        return web.json_response(
            {
                "apiVersion": "1",
                "requiresConfirmation": False,
                "assignment": {
                    "speakerId": speaker["id"],
                    "displayName": name,
                    "customDisplayName": name,
                    "source": "custom_name",
                    "confirmedAttendee": None,
                    "confirmedAt": datetime.now(UTC).isoformat(),
                },
            }
        )

    async def meeting_speaker_assignments(self, request: web.Request) -> web.Response:
        if not self.meeting or request.match_info["meeting_id"] != self.meeting["id"]:
            return web.json_response({"message": "Meeting not found"}, status=404)
        items = [
            {
                "speakerId": speaker["id"],
                "speakerLabel": speaker["label"],
                "currentDisplayName": speaker["displayName"],
                "sourceHint": speaker["sourceHint"],
                "profileId": speaker["profileId"],
                "profileDisplayName": None,
                "profileIsNamed": False,
                "profileMatch": None,
                "suggestions": [],
                "confirmedAttendee": None,
                "confirmedCustomName": speaker["displayName"]
                if speaker.get("participantLinkSource") == "custom_name"
                else None,
                "participantLinkSource": speaker.get("participantLinkSource", ""),
            }
            for speaker in self.meeting["speakers"]
        ]
        calendar_event = self.meeting["captureMetadata"].get("calendarEvent")
        if self.meeting["id"] in {"example-people", "example-speakers"}:
            for index in range(2):
                profile = self.speaker_profiles[index]
                items[index].update(profileDisplayName=profile["displayName"], profileIsNamed=profile["isNamed"])
            items[1]["profileMatch"] = {
                "profileId": "profile-smoke-b",
                "displayName": "Grace Hopper",
                "confidence": 0.92,
                "evidenceCount": 4,
            }
            if calendar_event:
                items[1]["suggestions"] = [
                    {
                        "attendee": calendar_event["participants"][0],
                        "source": "voice_profile",
                        "confidence": 0.92,
                        "reason": "",
                    }
                ]
        return web.json_response(
            {
                "apiVersion": "1",
                "calendarEvent": calendar_event,
                "items": items,
                "requiresConfirmation": True,
                "llmSuggestionAvailable": self.meeting["id"] == "example-people",
                "llmModel": "synthetic",
            }
        )

    async def meeting_segment_edit(self, request: web.Request) -> web.Response:
        payload = await request.json()
        assert self.meeting is not None
        expected_version = int(payload.get("expectedEditVersion", -1))
        if expected_version != self.meeting["transcriptEditVersion"]:
            return web.json_response({"message": "Transcript changed since it was loaded"}, status=409)
        segment = next(value for value in self.meeting["segments"] if value["id"] == request.match_info["segment_id"])
        previous_text = str(segment["text"])
        segment["text"] = str(payload.get("text") or "").strip()
        segment["editVersion"] = int(segment.get("editVersion", 0)) + 1
        segment["editedAt"] = datetime.now(UTC).isoformat()
        self.meeting["transcriptEditVersion"] += 1
        segment["smokePreviousText"] = previous_text
        self.meeting_requests.append("segment-edit")
        return web.json_response(
            {
                "apiVersion": "1",
                "meetingId": self.meeting["id"],
                "segment": {key: value for key, value in segment.items() if key != "smokePreviousText"},
                "transcriptEditVersion": self.meeting["transcriptEditVersion"],
                "outputsStale": True,
            }
        )

    async def meeting_segment_undo(self, request: web.Request) -> web.Response:
        payload = await request.json()
        assert self.meeting is not None
        expected_version = int(payload.get("expectedEditVersion", -1))
        if expected_version != self.meeting["transcriptEditVersion"]:
            return web.json_response({"message": "Transcript changed since it was loaded"}, status=409)
        segment = next(value for value in self.meeting["segments"] if value["id"] == request.match_info["segment_id"])
        segment["text"] = str(segment.pop("smokePreviousText", segment["text"]))
        segment["editVersion"] = int(segment.get("editVersion", 0)) + 1
        segment["editedAt"] = datetime.now(UTC).isoformat()
        self.meeting["transcriptEditVersion"] += 1
        self.meeting_requests.append("segment-undo")
        return web.json_response(
            {
                "apiVersion": "1",
                "meetingId": self.meeting["id"],
                "segment": segment,
                "transcriptEditVersion": self.meeting["transcriptEditVersion"],
                "outputsStale": True,
            }
        )

    async def meeting_profiles(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "defaultProfileId": "soniox-balanced",
                "profiles": [
                    {
                        "id": "soniox-balanced",
                        "name": "Soniox live + final",
                        "description": "Live captions during the meeting, followed by a second transcription of the complete saved audio.",
                        "transcriptionMode": "live_final",
                        "liveProvider": "soniox",
                        "finalProvider": "soniox_async",
                        "livePreviewAvailable": True,
                        "livePreviewWarning": "",
                        "analysisModel": "gemini-flash-latest",
                        "language": "auto",
                        "stages": [
                            {
                                "id": "live",
                                "label": "During the meeting",
                                "provider": "Soniox Realtime",
                                "model": "stt-rt-v5",
                                "purpose": "Immediate captions for microphone and system audio.",
                            },
                            {
                                "id": "final",
                                "label": "After stopping",
                                "provider": "Soniox Async",
                                "model": "stt-async-v5",
                                "purpose": "Retranscribes the complete durable audio with speaker diarization.",
                            },
                            {
                                "id": "analysis",
                                "label": "Summary and actions",
                                "provider": "Gemini",
                                "model": "gemini-flash-latest",
                                "purpose": "Creates the cited summary, decisions, questions, and action items.",
                            },
                        ],
                        "aecEnabled": True,
                        "voiceLibraryEnabled": False,
                        "smartTurnEnabled": True,
                        "autoAnalyze": True,
                        "audioRetentionDays": 0,
                        "available": True,
                        "costEstimate": {
                            "currency": "USD",
                            "pricingUpdatedAt": "2026-07-13",
                            "audioTrackAssumption": 2,
                            "livePreviewPerMeetingHour": 0.24,
                            "livePerMeetingHour": 0.24,
                            "finalPerMeetingHour": 0.20,
                            "singleTrackFinalPerAudioHour": 0.10,
                            "totalPerMeetingHour": 0.44,
                            "estimateKind": "published-list-price",
                            "sources": [{"label": "Soniox pricing", "url": "https://soniox.com/pricing"}],
                            "assumption": "Estimate for a typical meeting hour with separate microphone and system-audio tracks. Provider prices can change.",
                        },
                        "fiveHourSupported": True,
                        "fiveHourReason": "Bounded WebM/Opus upload derivative.",
                        "maxDurationSeconds": 18_000,
                        "unavailableReason": "",
                    }
                ],
                "providerCapabilities": {
                    "soniox": {
                        "live": True,
                        "timestamps": True,
                        "liveDiarization": True,
                        "batchDiarization": False,
                        "local": False,
                        "maxDurationSeconds": 18_000,
                        "structuredTokens": True,
                        "fiveHourSupported": True,
                        "fiveHourReason": "Bounded WebM/Opus upload derivative.",
                    },
                    "soniox_async": {
                        "live": False,
                        "timestamps": True,
                        "liveDiarization": False,
                        "batchDiarization": True,
                        "local": False,
                        "maxDurationSeconds": 18_000,
                        "structuredTokens": True,
                        "fiveHourSupported": True,
                        "fiveHourReason": "Bounded WebM/Opus upload derivative.",
                    },
                },
            }
        )

    async def meeting_audio_devices(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "available": True,
                "reason": "",
                "source": "rust-wasapi",
                "partial": False,
                "capture": [
                    {
                        "endpointIdHash": "a" * 32,
                        "friendlyName": "USB Smoke Microphone",
                        "isDefault": True,
                        "defaultRoles": ["console"],
                    },
                    {
                        "endpointIdHash": "c" * 32,
                        "friendlyName": "Conference Camera Microphone",
                        "isDefault": False,
                        "defaultRoles": [],
                    },
                    {
                        "endpointIdHash": "d" * 32,
                        "friendlyName": "Laptop Microphone Array",
                        "isDefault": False,
                        "defaultRoles": [],
                    },
                ],
                "render": [
                    {
                        "endpointIdHash": "b" * 32,
                        "friendlyName": "Smoke Speakers",
                        "isDefault": True,
                        "defaultRoles": ["console"],
                    }
                ],
            }
        )

    async def meeting_device_test(self, request: web.Request) -> web.Response:
        payload = await request.json()
        if (
            payload.get("microphoneNativeEndpointIdHash") != "a" * 32
            or payload.get("renderNativeEndpointIdHash") != "b" * 32
        ):
            return web.json_response({"message": "Explicit synthetic routes required"}, status=400)
        self.meeting_requests.append("device-test")

        def source(rms: float, peak: float) -> dict[str, Any]:
            return {
                "frames": 150,
                "audioFrames": 24_000,
                "rms": rms,
                "peak": peak,
                "active": True,
                "errorCode": "",
            }

        return web.json_response(
            {
                "apiVersion": "1",
                "available": True,
                "durationMs": 3_000,
                "aecActive": True,
                "testTonePlayed": True,
                "sources": {
                    "microphone": source(0.18, 0.52),
                    "system": source(0.24, 0.68),
                    "mic_clean": source(0.12, 0.44),
                },
                "audioPersisted": False,
                "audioSentToProvider": False,
            }
        )

    async def meeting_speaker_profiles(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "enabled": True,
                "items": self.speaker_profiles,
                "message": "Voice Library is local and opt-in; embeddings are excluded from this response.",
            }
        )

    async def meeting_speaker_profile_preview(self, request: web.Request) -> web.Response:
        self.meeting_requests.append("speaker-profile-preview")
        output = io.BytesIO()
        with wave.open(output, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16_000)
            writer.writeframes(b"\0\0" * (4 * 16_000))
        return web.Response(
            body=output.getvalue(),
            content_type="audio/wav",
            headers={"Cache-Control": "private, no-store"},
        )

    async def patch_meeting_speaker_profile(self, request: web.Request) -> web.Response:
        payload = await request.json()
        profile = next(
            (item for item in self.speaker_profiles if item["id"] == request.match_info["profile_id"]),
            None,
        )
        if profile is None:
            return web.json_response({"message": "Speaker profile not found"}, status=404)
        profile["displayName"] = str(payload.get("displayName") or profile["displayName"])
        profile["isNamed"] = True
        profile["updatedAt"] = datetime.now(UTC).isoformat()
        self.meeting_requests.append("speaker-profile-rename")
        return web.json_response({"apiVersion": "1", **profile})

    async def enroll_meeting_speaker_profile(self, request: web.Request) -> web.Response:
        payload = await request.json()
        display_name = " ".join(str(payload.get("displayName") or "").split())
        if not display_name:
            return web.json_response({"message": "Enter the speaker's name first."}, status=400)
        microphone_hash = str(payload.get("microphoneNativeEndpointIdHash") or "")
        if microphone_hash not in {"", "a" * 32}:
            return web.json_response({"message": "Choose a valid microphone."}, status=400)
        now = datetime.now(UTC).isoformat()
        profile = {
            "id": f"profile-smoke-enrolled-{len(self.speaker_profiles) + 1}",
            "displayName": display_name,
            "sampleCount": 1,
            "isNamed": True,
            "enrolled": True,
            "enrollmentSampleCount": 1,
            "enrolledAt": now,
            "createdAt": now,
            "updatedAt": now,
            "preview": {
                "token": "smoke-enrolled",
                "url": "/api/meetings/speaker-profile-preview/smoke-enrolled",
                "startMs": 0,
                "endMs": 4_000,
                "durationMs": 4_000,
                "source": "enrollment",
            },
        }
        self.speaker_profiles.append(profile)
        self.meeting_requests.append("speaker-profile-enroll")
        return web.json_response(
            {
                "apiVersion": "1",
                "profile": profile,
                "capture": {"durationMs": 8_000, "rms": 0.12, "peak": 0.48, "quality": 0.88},
                "audioPersisted": True,
                "audioSentToProvider": False,
            },
            status=201,
        )

    async def delete_meeting_speaker_profile(self, request: web.Request) -> web.Response:
        profile_id = request.match_info["profile_id"]
        previous = len(self.speaker_profiles)
        self.speaker_profiles = [item for item in self.speaker_profiles if item["id"] != profile_id]
        if len(self.speaker_profiles) == previous:
            return web.json_response({"message": "Speaker profile not found"}, status=404)
        self.meeting_requests.append("speaker-profile-delete")
        return web.json_response({"apiVersion": "1", "success": True})

    async def meeting_speaker_model(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "optedIn": True,
                "installed": True,
                "model": "wespeaker-voxceleb-resnet34-LM",
                "revision": "smoke",
                "byteSize": 26632299,
                "expectedByteSize": 26632299,
                "sha256": "c" * 64,
                "license": "optional local model",
            }
        )

    async def meeting_detection(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "available": True,
                "detection": self.meeting_detection_candidate,
            }
        )

    async def dismiss_meeting_detection(self, request: web.Request) -> web.Response:
        payload = await request.json()
        if (
            not self.meeting_detection_candidate
            or payload.get("detectionId") != self.meeting_detection_candidate["detectionId"]
        ):
            return web.json_response({"message": "Meeting detection not found"}, status=404)
        self.meeting_detection_candidate = None
        self.meeting_requests.append("dismiss-detection")
        return web.json_response({"apiVersion": "1", "dismissed": True})

    async def outlook_status(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "apiVersion": "1",
                "configured": True,
                "connected": self.outlook_connected,
                "calendars": [],
                "selectedCalendarId": "",
                "scopes": ["User.Read", "Calendars.Read", "offline_access"],
                "lastSyncAt": "2026-06-01T11:45:00Z" if self.outlook_synced else "",
                "lastError": "",
                "nextEvent": (
                    {
                        "id": "outlook-smoke-event",
                        "subject": "Architecture review",
                        "start_at": "2026-06-02T09:00:00Z",
                        "end_at": "2026-06-02T10:00:00Z",
                        "join_url": "https://teams.microsoft.com/l/meetup-join/smoke",
                        "organizer": {"name": "Ada Lovelace", "address": "ada@example.com"},
                        "participants": [{"name": "Grace Hopper", "address": "grace@example.com"}],
                    }
                    if self.outlook_synced
                    else None
                ),
            }
        )

    async def outlook_connect(self, request: web.Request) -> web.Response:
        self.outlook_connected = True
        self.meeting_requests.append("outlook-connect")
        return web.json_response(
            {
                "apiVersion": "1",
                "authorizationUrl": "https://login.microsoftonline.com/smoke",
                "expiresIn": 600,
                "redirectUri": f"{self.base_url}/api/calendar/outlook/callback",
            }
        )

    async def outlook_sync(self, request: web.Request) -> web.Response:
        if not self.outlook_connected:
            return web.json_response({"message": "Outlook is not connected"}, status=409)
        self.outlook_synced = True
        self.meeting_requests.append("outlook-sync")
        return web.json_response({"apiVersion": "1", "changed": 1})

    async def outlook_disconnect(self, request: web.Request) -> web.Response:
        self.outlook_connected = False
        self.outlook_synced = False
        self.meeting_requests.append("outlook-disconnect")
        return web.json_response({"apiVersion": "1", "disconnected": True})

    async def file_transcribe(self, request: web.Request) -> web.Response:
        filename = ""
        with suppress(Exception):
            form = await request.post()
            file_field = form.get("file")
            filename = str(getattr(file_field, "filename", "") or "")
        self.file_uploads.append({"filename": filename})
        self.request_log.append({"path": "/api/file/transcribe", "filename": filename})
        if filename.startswith("parallel-import-") and self.file_preparation_gate is not None:
            await self.file_preparation_gate.wait()
        if filename == "unknown-smoke.wav":
            return web.json_response({"status": "processing"}, status=202)
        if filename == "too-large-smoke.wav":
            return web.json_response({"message": "Synthetic upload limit exceeded"}, status=413)
        return web.json_response(
            {
                "id": "f" * 32,
                "title": "Synthetic File Upload",
                "date": "Today, 12:03",
                "duration": "00:01",
                "status": "processing",
                "type": "file",
                "language": "auto",
                "step": "Queued",
            }
        )

    async def runtime_logs(self, request: web.Request) -> web.Response:
        self.runtime_logs_count += 1
        if self.runtime_logs_deleted:
            return web.json_response(
                {
                    "apiVersion": "1",
                    "items": [],
                    "sources": [],
                    "limit": 900,
                    "truncated": False,
                }
            )

        return web.json_response(
            {
                "apiVersion": "1",
                "items": [
                    {
                        "source": "ui-debug-sample.log",
                        "line": 1,
                        "level": "INFO",
                        "message": "Debug console sample info",
                        "timestamp": "12:01:00.100",
                        "timestampMs": None,
                        "component": "web_api",
                    },
                    {
                        "source": "ui-debug-sample.log",
                        "line": 2,
                        "level": "WARNING",
                        "message": "Debug console sample warning",
                        "timestamp": "12:01:01.200",
                        "timestampMs": None,
                        "component": "web_api",
                    },
                    {
                        "source": "ui-debug-sample.log",
                        "line": 3,
                        "level": "ERROR",
                        "message": "Debug console sample error OPENAI_API_KEY=[REDACTED]",
                        "timestamp": "12:01:02.300",
                        "timestampMs": None,
                        "component": "web_api",
                    },
                ],
                "sources": ["ui-debug-sample.log"],
                "limit": 900,
                "truncated": False,
            }
        )

    async def post_processing_diagnostics(self, request: web.Request) -> web.Response:
        self.diagnostic_requests += 1
        latest = {
            "status": "success",
            "model": "offline-demo",
            "durationMs": 127,
            "rawChars": 214,
            "processedChars": 195,
            "promptChars": 91,
            "maxOutputTokens": 2048,
        }
        return web.json_response({"apiVersion": "1", "items": [latest], "latest": latest, "count": 1, "limit": 8})

    async def delete_runtime_logs(self, request: web.Request) -> web.Response:
        self.runtime_logs_deleted = True
        return web.json_response(
            {
                "apiVersion": "1",
                "ok": True,
                "cleared": 1,
                "failed": 0,
                "clearedSources": ["ui-debug-sample.log"],
                "failures": [],
            }
        )

    async def support_bundle(self, request: web.Request) -> web.Response:
        self.support_bundle_count += 1
        return web.Response(
            body=b"PK\x03\x04synthetic-support-bundle",
            content_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="synthetic-support-bundle.zip"'},
        )

    def _active_media(self, source: str) -> dict[str, Any]:
        """Structured snapshots with no real upload, download or provider call."""
        if source in self.media_examples:
            return self.media_examples[source]
        now = datetime.now(UTC)
        youtube = source == "youtube"
        started = (now - timedelta(seconds=23 if youtube else 95)).isoformat()
        sample = (
            {"phase": "download", "unit": "bytes", "completed": 14_295_040, "total": 47_185_920, "etaSeconds": 48}
            if youtube
            else {
                "phase": "transcribing",
                "unit": "parts",
                "completed": 5,
                "total": 8,
                "etaSeconds": 50,
                "estimatedRemainingSeconds": 66,
            }
        )
        self.media_examples[source] = {
            "id": f"{source}-progress",
            "type": source,
            "status": "processing",
            "title": LAYOUT_EXAMPLES[source][0] if youtube else "Besprechung am See.m4a",
            "date": "Today, 12:50",
            "createdAt": started,
            "summaryStatus": "pending",
            "channel": "Atelier für Gestaltung" if youtube else "38.4MB",
            "duration": "28:15" if youtube else "47:10",
            "sourceUrl": "https://www.youtube.com/watch?v=0wEjbSYNUM8" if youtube else "",
            "thumbnailUrl": YOUTUBE_THUMBNAIL if youtube else "",
            "processingStartedAt": started,
            "step": "Downloading audio..." if youtube else "Transcribing...",
            "progress": {"phaseStartedAt": started, "sampledAt": now.isoformat(), **sample},
        }
        return self.media_examples[source]

    async def transcripts(self, request: web.Request) -> web.Response:
        transcript_type = request.query.get("type", "mic").strip() or "mic"
        offset = max(0, int(request.query.get("offset", "0") or "0"))
        limit = max(1, min(100, int(request.query.get("limit", "50") or "50")))
        query = (request.query.get("q", "") or "").strip().lower()
        if self.fail_older_recordings and transcript_type == "mic" and offset:
            return web.json_response({"message": "Synthetic history interruption"}, status=503)

        indexes: list[int] = [
            index
            for index in range(self.item_count)
            if f"{transcript_type}-{index:05d}" not in self.deleted_transcript_ids
        ]
        if query:
            indexes = [index for index in indexes if query in transcript_item(transcript_type, index)["title"].lower()]

        total = len(indexes)
        page_indexes = indexes[offset : offset + limit]
        items = [transcript_item(transcript_type, index) for index in page_indexes]
        if self.layout_examples:
            now = datetime.fromisoformat(self.processing_started_at)
            for item, index in zip(items, page_indexes, strict=True):
                item["createdAt"] = (now - timedelta(minutes=19 + index * 137)).isoformat()
                if index < len(LAYOUT_EXAMPLES.get(transcript_type, ())):
                    item["title"] = LAYOUT_EXAMPLES[transcript_type][index]
                    item.pop("preview", None)
                    if transcript_type == "file":
                        item["channel"] = f"{(index + 2) * 7}.4MB"
                    if transcript_type == "youtube":
                        item["channelTitle"] = item["channel"] = "Atelier für Gestaltung"
            if items and transcript_type == "youtube" and not query and offset == 0:
                items[0] = self._active_media("youtube")
        if self.item_count and transcript_type == "file" and not query and offset == 0:
            processing_item = {
                "id": "file-processing-smoke",
                "title": "Besprechung am See.m4a" if self.layout_examples else "Synthetic File Processing",
                "date": "Today, 12:50",
                "duration": "",
                "status": "processing",
                "type": "file",
                "language": "auto",
                "channel": "local audio",
                "fileSize": "12 MB",
                "step": "Preparing audio",
            }
            if self.layout_examples:
                processing_item = self._active_media("file")
            items = [processing_item, *items[: max(0, limit - 1)]]
        self.request_log.append(
            {
                "path": "/api/transcripts",
                "type": transcript_type,
                "offset": offset,
                "limit": limit,
                "returned": len(items),
                "total": total,
            }
        )
        return web.json_response(
            {
                "items": items,
                "total": total,
                "offset": offset,
                "limit": limit,
                "hasMore": offset + len(items) < total,
            }
        )

    async def transcript_detail(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info["transcript_id"]
        count = self.transcript_detail_counts.get(transcript_id, 0) + 1
        self.transcript_detail_counts[transcript_id] = count
        if transcript_id in self.deleted_transcript_ids:
            return web.json_response({"message": "Transcript not found"}, status=404)
        if transcript_id == HELD_DICTATION_ID:
            return web.json_response(
                {
                    "id": transcript_id,
                    "type": "mic",
                    "status": "failed",
                    "title": "Live Mic",
                    "language": "de",
                    "content": HELD_DICTATION_TEXT,
                    "duration": "00:16",
                    "date": "Today",
                    "createdAt": self.processing_started_at,
                    "step": "Provider connection lost. PRIVATE_PAYLOAD",
                }
            )
        if transcript_id in self.resume_ids:
            return web.json_response(
                {
                    **self._active_media("file"),
                    "type": "youtube",
                    "id": transcript_id,
                    "title": LAYOUT_EXAMPLES["youtube"][0],
                }
            )
        hints = {
            "file-partial": "Soniox API key is missing. PRIVATE_PAYLOAD",
            "youtube-login": "YouTube requires sign-in. PRIVATE_PAYLOAD",
            "file-summary": "HTTP 429 PRIVATE_PAYLOAD",
            "youtube-unconfirmed": "The provider request outcome is unknown. Automatic replay was disabled.",
            "youtube-resume": "HTTP 429 PRIVATE_PAYLOAD",
            "youtube-service": "Azure MAI is temporarily unavailable (HTTP 500). PRIVATE_PAYLOAD",
            "mic-failed": "Soniox API key is missing. PRIVATE_PAYLOAD",
        }
        if transcript_id in hints:
            source = transcript_id.split("-")[0]
            summary = transcript_id == "file-summary"
            return web.json_response(
                {
                    "id": transcript_id,
                    "type": source,
                    "duration": "28:15",
                    "title": "Live Mic" if source == "mic" else LAYOUT_EXAMPLES[source][0],
                    "date": "Today, 12:50",
                    "createdAt": self.processing_started_at,
                    "sourceUrl": "https://www.youtube.com/watch?v=0wEjbSYNUM8" if source == "youtube" else "",
                    "status": "completed" if summary else "failed",
                    "step": hints[transcript_id] if source == "mic" else "Completed" if summary else "Failed",
                    "content": "Wir bleiben beim vereinbarten Termin. Die Planung ist bis Freitag fertig."
                    if source in {"file", "mic"}
                    else "",
                    "mediaError": "" if summary or source == "mic" else hints[transcript_id],
                    "summaryStatus": "failed" if summary else "idle",
                    "summaryError": hints[transcript_id] if summary else "",
                    "resumeAvailable": transcript_id == "youtube-resume",
                }
            )
        if transcript_id in ("youtube-progress", "file-progress"):
            return web.json_response(self._active_media(transcript_id.split("-")[0]))
        if transcript_id == "youtube-processing-smoke":
            created_at = "2026-06-01T12:00:00Z"
            if count == 1:
                asyncio.get_running_loop().call_later(
                    0.2,
                    lambda: asyncio.create_task(self.broadcast_history_updated()),
                )
                return web.json_response(
                    {
                        "id": transcript_id,
                        "title": "Synthetic YouTube Processing",
                        "date": "Today, 12:00",
                        "duration": "04:20",
                        "status": "processing",
                        "type": "youtube",
                        "language": "auto",
                        "step": "Download complete",
                        "sourceUrl": "https://www.youtube.com/watch?v=0wEjbSYNUM8",
                        "channel": "Smoke Channel",
                        "thumbnailUrl": YOUTUBE_THUMBNAIL,
                        "content": "",
                        "summary": "",
                        "summaryStatus": "pending",
                        "summaryError": "",
                        "summaryUpdatedAt": "",
                        "createdAt": created_at,
                        "updatedAt": "2026-06-01T12:00:10Z",
                        "processingStartedAt": self.processing_started_at,
                    }
                )
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic YouTube Processing",
                    "date": "Today, 12:00",
                    "duration": "04:20",
                    "status": "completed",
                    "type": "youtube",
                    "language": "auto",
                    "step": "Completed",
                    "sourceUrl": "https://www.youtube.com/watch?v=0wEjbSYNUM8",
                    "channel": "Smoke Channel",
                    "thumbnailUrl": YOUTUBE_THUMBNAIL,
                    "content": "Speaker 1: Synthetic completed YouTube transcript.",
                    "summary": "Synthetic completed summary after YouTube processing.",
                    "summaryStatus": "completed",
                    "summaryError": "",
                    "summaryUpdatedAt": "2026-06-01T12:00:30Z",
                    "createdAt": created_at,
                    "updatedAt": "2026-06-01T12:00:30Z",
                }
            )
        if transcript_id == "mic-no-summary-smoke":
            summarized = transcript_id in self.summarized_transcripts
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic No Summary Recording",
                    "date": "Today, 12:10",
                    "duration": "02:34",
                    "status": "completed",
                    "type": "mic",
                    "language": "de",
                    "step": "Completed",
                    "content": "Speaker 1: Transcript content that starts without a summary.",
                    "summary": "Synthetic manual summary generated by browser smoke." if summarized else "",
                    "summaryStatus": "completed" if summarized else "idle",
                    "summaryError": "",
                    "summaryUpdatedAt": "2026-06-01T12:11:00Z" if summarized else "",
                    "createdAt": "2026-06-01T12:00:00Z",
                    "updatedAt": "2026-06-01T12:11:00Z",
                }
            )
        if transcript_id == "mic-summary-failed-smoke":
            summarized = transcript_id in self.summarized_transcripts
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic Failed Summary Recording",
                    "date": "Today, 12:20",
                    "duration": "03:21",
                    "status": "completed",
                    "type": "mic",
                    "language": "de",
                    "step": "Completed" if summarized else "Summarization failed",
                    "content": "Speaker 1: Transcript content used for summary retry validation.",
                    "summary": "Synthetic retry summary generated by browser smoke." if summarized else "",
                    "summaryStatus": "completed" if summarized else "failed",
                    "summaryError": "" if summarized else "Synthetic summary provider failed.",
                    "summaryUpdatedAt": "2026-06-01T12:21:00Z" if summarized else "2026-06-01T12:20:30Z",
                    "createdAt": "2026-06-01T12:00:00Z",
                    "updatedAt": "2026-06-01T12:21:00Z",
                }
            )
        if transcript_id == "youtube-cancel-smoke":
            canceled = transcript_id in self.canceled_transcripts
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic Cancel Processing",
                    "date": "Today, 12:30",
                    "duration": "00:00" if canceled else "",
                    "status": "stopped" if canceled else "processing",
                    "type": "youtube",
                    "language": "auto",
                    "step": "Cancelled" if canceled else "Downloading audio",
                    "sourceUrl": "https://www.youtube.com/watch?v=cancel-smoke",
                    "channel": "Smoke Channel",
                    "thumbnailUrl": YOUTUBE_THUMBNAIL,
                    "content": "",
                    "summary": "",
                    "summaryStatus": "idle",
                    "summaryError": "",
                    "summaryUpdatedAt": "",
                    "createdAt": "2026-06-01T12:30:00Z",
                    "updatedAt": "2026-06-01T12:31:00Z" if canceled else "2026-06-01T12:30:10Z",
                    "processingStartedAt": self.processing_started_at,
                }
            )
        if transcript_id == YOUTUBE_JOB_ID:
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic Queued YouTube Transcription",
                    "date": "Today, 12:40",
                    "duration": "04:20",
                    "status": "processing",
                    "type": "youtube",
                    "language": "auto",
                    "step": "Queued",
                    "sourceUrl": "https://www.youtube.com/watch?v=video-smoke",
                    "channel": "Smoke Channel",
                    "thumbnailUrl": YOUTUBE_THUMBNAIL,
                    "content": "",
                    "summary": "",
                    "summaryStatus": "pending",
                    "summaryError": "",
                    "summaryUpdatedAt": "",
                    "createdAt": "2026-06-01T12:40:00Z",
                    "updatedAt": "2026-06-01T12:40:10Z",
                    "processingStartedAt": self.processing_started_at,
                }
            )
        if transcript_id == "file-processing-smoke":
            return web.json_response(
                {
                    "id": transcript_id,
                    "title": "Synthetic File Processing",
                    "date": "Today, 12:50",
                    "duration": "",
                    "status": "processing",
                    "type": "file",
                    "language": "auto",
                    "step": "Preparing audio",
                    "channel": "local audio",
                    "content": "",
                    "summary": "",
                    "summaryStatus": "pending",
                    "summaryError": "",
                    "summaryUpdatedAt": "",
                    "createdAt": "2026-06-01T12:50:00Z",
                    "updatedAt": "2026-06-01T12:50:10Z",
                    "processingStartedAt": self.processing_started_at,
                }
            )
        if transcript_id in ("file-00001", "file-long", PODCAST_TRANSCRIPT_ID):
            item = transcript_item("file", 1)
            item.update(
                {
                    "title": (
                        "Synthetic File 00002: Desktop release review and the decisions, responsibilities, "
                        "accessibility checks, and next steps agreed by the team before publication"
                    ),
                    "content": (
                        "Speaker 1: We reviewed the desktop release candidate and agreed to keep the "
                        "recording workflow focused on one primary action. "
                        "Speaker 2: The new history layout is easier to scan, but the empty and loading "
                        "states need the same spacing as completed recordings. "
                        "Speaker 1: We will ship after the accessibility and installer checks pass."
                    ),
                    "summary": (
                        "<section>"
                        "<h2>Desktop release review</h2>"
                        "<p>The team aligned on a focused release candidate with clearer recording controls, "
                        "more consistent history views, and a final accessibility gate before publication.</p>"
                        "<ul>"
                        "<li><strong>Release scope:</strong> Keep one primary recording action and defer optional controls.</li>"
                        "<li><strong>History:</strong> Use matching spacing for complete, empty, and loading states.</li>"
                        "<li><strong>Quality gate:</strong> Complete keyboard, contrast, and installer verification.</li>"
                        "<li><strong>Decision:</strong> Publish only after every release check passes.</li>"
                        "</ul>"
                        "</section>"
                        "<section>"
                        "<h2>Decisions and owners</h2>"
                        "<h3>Interaction polish</h3>"
                        "<p>The frontend owner will normalize card edges and keep page headings aligned with "
                        "the content grid at every supported desktop width.</p>"
                        "<h3>Release readiness</h3>"
                        "<p>The release owner will validate the signed installer and updater metadata before publication.</p>"
                        "</section>"
                        "<section>"
                        "<h2>Next steps</h2>"
                        "<ol>"
                        "<li>Finish the keyboard and contrast pass.</li>"
                        "<li>Run the installed desktop smoke suite.</li>"
                        "<li>Review the final release evidence together.</li>"
                        "</ol>"
                        "</section>"
                        + "".join(
                            f"<section><h2>Review topic {index}: verification and follow-up</h2>"
                            "<p>The team reviews the complete reading experience with a long recording title. "
                            "Readers should be able to follow the summary, use its table of contents, and open "
                            "the original transcript without losing their place or moving the surrounding cards.</p>"
                            "<p>Each owner records the remaining checks, confirms the result, and discusses any "
                            "unresolved questions before the next review. The release decision remains separate "
                            "from this reading exercise, which uses synthetic content and makes no external requests.</p>"
                            "</section>"
                            for index in range(1, 9)
                        )
                    ),
                    "summaryFormat": "html",
                    "summaryStatus": "completed",
                    "summaryError": "",
                    "summaryUpdatedAt": "2026-06-01T12:05:00Z",
                    "createdAt": "2026-06-01T12:00:00Z",
                    "updatedAt": "2026-06-01T12:05:00Z",
                }
            )
            if transcript_id == PODCAST_TRANSCRIPT_ID:
                item.update(id=transcript_id, title="Der Markt am alten Hafen")
            elif transcript_id == "file-long":
                lines = (
                    "Der Überblick für die Planung ist fertig. Wir müssen noch die nächsten Gespräche mit den Firmen vereinbaren.",
                    "Die Flächen im Erdgeschoss sind vermessen. An der südlichen Seite ist genug Platz für die vorgesehenen Sitzplätze.",
                    "Ich habe die neue Zeichnung mitgebracht und kann euch nachher zeigen, wo wir mehr Tageslicht brauchen.",
                    "Dann schauen wir uns bitte auch den Platz neben dem Aufzug an. Ist dort inzwischen alles geklärt?",
                    "Die Elektriker haben uns heute früh angerufen. Der Termin am Donnerstag steht und wir können die Räume öffnen.",
                    "Wir brauchen die Zugänge spätestens am Mittwoch. Wer ist vor Ort und kann die Lieferung annehmen?",
                    "Ich spreche vorher mit der Verwaltung. Wir lassen die Materialien direkt am Eingang abstellen.",
                    "Jetzt haben wir die wichtigsten Punkte besprochen. Gibt es aus der letzten Runde noch offene Fragen?",
                )
                item.update(
                    id=transcript_id,
                    title="Projektgespräch zum Umbau und zur Einrichtung des neuen Standorts an der alten Stadtmauer",
                    content="\n".join(
                        f"[{(index * 8) // 60}:{index * 8 % 60:02d}] Speaker {index % 4}: {lines[index % len(lines)]}"
                        for index in range(720)
                    ),
                    duration="1:36:00",
                )
            return web.json_response(item)
        kind = transcript_id.split("-", maxsplit=1)[0] if "-" in transcript_id else "mic"
        index = 1
        with suppress(IndexError, ValueError):
            index = int(transcript_id.rsplit("-", maxsplit=1)[1])
        item = transcript_item(kind, index)
        item.update(
            {
                "content": "Speaker 1: This is a synthetic transcript used by the frontend browser smoke test.",
                "summary": "Synthetic summary for browser smoke.",
                "createdAt": "2026-06-01T12:00:00Z",
                "updatedAt": "2026-06-01T12:05:00Z",
            }
        )
        return web.json_response(item)

    async def transcript_export(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info["transcript_id"]
        export_format = request.match_info["format"].lower()
        if export_format not in {"pdf", "docx"}:
            return web.json_response({"message": "Unsupported export format"}, status=400)
        self.transcript_exports.append({"id": transcript_id, "format": export_format})
        content_types = {
            "pdf": "application/pdf",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }
        return web.Response(
            body=f"synthetic {export_format} export".encode(),
            content_type=content_types[export_format],
            headers={"Content-Disposition": (f'attachment; filename="Synthetic transcript.{export_format}"')},
        )

    async def recent_transcripts(self, request: web.Request) -> web.Response:
        previews = [
            "Der nächste Termin ist am Donnerstag.",
            "Projektplanung für das laufende Quartal und die nächsten Wochen",
            "Memo zur Besichtigung",
            "Vorbereitung der Präsentation",
            "Rückmeldung zum Entwurf",
            "Eine Frage zu den Terminen",
            "Interview mit dem Entwicklerteam",
            "",
        ]
        return web.json_response(
            {
                "items": [
                    {
                        "id": f"recent-{n}",
                        "status": "completed",
                        "type": ("mic", "file", "youtube")[n % 3],
                        "contentAvailable": bool(preview),
                        "preview": preview,
                        "date": "2026-06-02 12:04",
                        "duration": "01:12",
                    }
                    for n, preview in enumerate(previews)
                ]
            }
        )

    async def delete_transcript(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info["transcript_id"]
        self.deleted_transcript_ids.add(transcript_id)
        self.request_log.append({"path": "/api/transcripts/{id}", "method": "DELETE", "id": transcript_id})
        return web.json_response({"success": True})

    async def summarize_transcript(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info["transcript_id"]
        self.summarized_transcripts.add(transcript_id)
        self.summarize_counts[transcript_id] = self.summarize_counts.get(transcript_id, 0) + 1
        if transcript_id == "mic-summary-failed-smoke":
            summary = "Synthetic retry summary generated by browser smoke."
        elif transcript_id == "mic-no-summary-smoke":
            summary = "Synthetic manual summary generated by browser smoke."
        else:
            summary = "Synthetic summary for browser smoke."
        return web.json_response({"success": True, "summary": summary})

    async def resume_file(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info["transcript_id"]
        self.resume_ids.append(transcript_id)
        return web.json_response({"success": True, "id": transcript_id}, status=202)

    async def ok_response(self, request: web.Request) -> web.Response:
        transcript_id = request.match_info.get("transcript_id", "")
        if transcript_id and request.path.endswith("/cancel"):
            self.canceled_transcripts.add(transcript_id)
            self.cancel_counts[transcript_id] = self.cancel_counts.get(transcript_id, 0) + 1
        return web.json_response({"success": True})

    async def live_mic_get_state(self, request: web.Request) -> web.Response:
        self.live_mic_state_reads += 1
        return web.json_response(self.live_mic_state)

    async def live_mic_start(self, request: web.Request) -> web.Response:
        self.live_mic_controls.append("start")
        self.live_mic_state["micStartPending"] = True
        await self.broadcast_event(self.live_mic_state)
        return web.json_response(self.live_mic_state, status=202)

    async def live_mic_stop(self, request: web.Request) -> web.Response:
        self.live_mic_controls.append("stop")
        payload = await request.json() if request.can_read_body else {}
        self.live_mic_stop_targets.append(payload.get("expectedSessionId"))
        self.live_mic_stop_received.set()
        if self.live_mic_state["listening"]:
            self.live_mic_state.update(listening=False, recordingState="finalizing", transcribing=True)
        self.live_mic_state["micStartPending"] = False
        await self.broadcast_event(self.live_mic_state)
        return web.json_response({"apiVersion": "1", "stopAccepted": True})

    async def websocket(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.websockets.add(ws)
        try:
            await ws.send_json(self.live_mic_state)
            async for message in ws:
                if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        except ConnectionResetError:
            pass
        finally:
            self.websockets.discard(ws)
        return ws

    @staticmethod
    def _default_settings() -> dict[str, Any]:
        return {
            "hotkey": "Ctrl + Shift + D",
            "hotkeyRaw": "ctrl+shift+d",
            "mode": "toggle",
            "micDevice": "default",
            "favoriteMic": "",
            "language": "auto",
            "defaultSttService": "soniox",
            "sonioxMode": "realtime",
            "customVocab": "",
            "summarizationPrompt": "",
            "summarizationModel": "gemini-flash-latest",
            "autoSummarize": False,
            "postProcessingEnabled": True,
            "postProcessingEngine": "cloud",
            "localPolishingVariant": "qad_q4_0",
            "postProcessingHotkey": "Ctrl + Shift + F",
            "postProcessingHotkeyRaw": "ctrl+shift+f",
            "meetingHotkey": "Ctrl + Shift + M",
            "meetingHotkeyRaw": "ctrl+shift+m",
            "meetingFinalProvider": "soniox_async",
            "meetingAnalysisModel": "gemini-flash-latest",
            "meetingSmartTurnEnabled": True,
            "meetingAutoAnalyze": True,
            "meetingAecEnabled": True,
            "meetingAudioRetentionDays": 0,
            "voiceprintLibraryOptIn": True,
            "visualizerBarCount": 45,
            "overlayVisualizerStyle": "bars",
            "micAlwaysOn": False,
            "micAutoStopEnabled": False,
            "micAutoStopSilenceSeconds": 5,
            "onnxModel": "",
            "apiKeys": {
                "soniox": "smoke-initial-soniox-key",
                "mistral": "smoke-initial-mistral-key",
                "assemblyai": "smoke-initial-assemblyai-key",
                "deepgram": "smoke-initial-deepgram-key",
                "googleApiKey": "smoke-initial-gemini-key",
                "openrouter": "smoke-initial-openrouter-key",
            },
            "fileUploadLimits": {
                "compressionThresholdBytes": 50 * 1024 * 1024,
                "compressionThresholdLabel": "50MB",
                "providerLabel": "Soniox",
                "audioMaxBytes": 2 * 1024**3,
                "audioMaxLabel": "2GB",
                "rawAudioIngestMaxBytes": 2 * 1024**3,
                "rawAudioIngestMaxLabel": "2GB",
                "videoMaxBytes": None,
                "videoMaxLabel": None,
                "usesDirectProviderLimit": False,
            },
        }


async def install_page_error_capture(cdp: CdpClient) -> None:
    source = r"""
(() => {
  try {
    const storedLocale = window.localStorage.getItem("scriber-ui-locale");
    if (storedLocale !== "de" && storedLocale !== "en") {
      window.localStorage.setItem("scriber-ui-locale", "en");
    }
  } catch (_error) {
    // The smoke remains usable when a browser profile disables local storage.
  }
  window.__scriberSmoke = { consoleErrors: [], pageErrors: [], unhandledRejections: [] };
  const originalError = console.error.bind(console);
  console.error = (...args) => {
    window.__scriberSmoke.consoleErrors.push(args.map((arg) => String(arg)).join(" "));
    originalError(...args);
  };
  window.addEventListener("error", (event) => {
    const stack = event.error && typeof event.error.stack === "string"
      ? event.error.stack
      : "";
    window.__scriberSmoke.pageErrors.push(
      stack || String(event.message || event.error || ""),
    );
  });
  window.addEventListener("unhandledrejection", (event) => {
    window.__scriberSmoke.unhandledRejections.push(String(event.reason || ""));
  });
})();
"""
    await cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": source})


async def wait_for_route_ready(
    cdp: CdpClient,
    *,
    route: str,
    expected_text: list[str],
    expect_history_virtualized: bool,
    timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last_state: dict[str, Any] = {}
    expectation = json.dumps(expected_text)
    expression = f"""
(() => {{
  const expected = {expectation};
  const text = document.body ? document.body.innerText : "";
  const normalizedText = text.toLocaleLowerCase();
  const smoke = window.__scriberSmoke || {{}};
  const missing = expected.filter((item) => !normalizedText.includes(String(item).toLocaleLowerCase()));
  const hasOfflineBanner = !!document.querySelector('[data-connection-state]');
  const hasQueryError = /Could not load|Failed to load|Please retry loading/.test(text);
  const historyRoot = document.querySelector('[data-history-virtualized="true"]');
  const result = {{
    ready: document.readyState === "complete" && missing.length === 0 && !hasOfflineBanner && !hasQueryError && ({str(expect_history_virtualized).lower()} ? !!historyRoot : true),
    route: window.location.pathname,
    missing,
    hasOfflineBanner,
    hasQueryError,
    bodyText: text.slice(0, 1000),
    title: document.title,
    historyVirtualized: !!historyRoot,
    visibleHistoryCards: document.querySelectorAll('.perf-scroll-item').length,
    consoleErrors: smoke.consoleErrors || [],
    pageErrors: smoke.pageErrors || [],
    unhandledRejections: smoke.unhandledRejections || []
  }};
  return result;
}})()
"""
    while time.monotonic() < deadline:
        state = await cdp.evaluate(expression, timeout=5)
        last_state = state or {}
        if last_state.get("ready"):
            return last_state
        await asyncio.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for route {route}. Last state: {last_state}")


async def inspect_route(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    route: str,
    timeout_sec: float,
) -> dict[str, Any]:
    expected = ROUTE_EXPECTATIONS[route]
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}{route}"}, timeout=10)
    expect_history_virtualized = route in {"/", "/youtube", "/file"}
    state = await wait_for_route_ready(
        cdp,
        route=route,
        expected_text=expected,
        expect_history_virtualized=expect_history_virtualized,
        timeout_sec=timeout_sec,
    )
    critical_console_errors = [
        message
        for message in state.get("consoleErrors", [])
        if "WebSocket error" not in message and "ResizeObserver loop" not in message
    ]
    ok = (
        (not expect_history_virtualized or bool(state.get("historyVirtualized")))
        and not critical_console_errors
        and not state.get("pageErrors")
        and not state.get("unhandledRejections")
    )
    return {
        "route": route,
        "ok": ok,
        "expectedText": expected,
        "historyVirtualized": bool(state.get("historyVirtualized")),
        "visibleHistoryCards": int(state.get("visibleHistoryCards") or 0),
        "consoleErrors": critical_console_errors,
        "pageErrors": state.get("pageErrors", []),
        "unhandledRejections": state.get("unhandledRejections", []),
    }


async def wait_for_interaction_state(
    cdp: CdpClient,
    *,
    label: str,
    expression: str,
    timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    last_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await cdp.evaluate(expression, timeout=5)
        last_state = state or {}
        if last_state.get("ok"):
            return last_state
        await asyncio.sleep(0.25)
    browser_errors = await cdp.evaluate("window.__scriberSmoke || {}", timeout=5)
    raise RuntimeError(
        f"Timed out waiting for interaction '{label}'. Last state: {last_state}. Browser errors: {browser_errors}"
    )


async def exercise_interface_locale_switch(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
) -> dict[str, Any]:
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    initial = await wait_for_route_ready(
        cdp,
        route="/",
        expected_text=ROUTE_EXPECTATIONS["/"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )
    await click_visible_target(
        cdp,
        label="switch interface to German",
        selector='button[aria-label="Switch interface to German"]',
        timeout_sec=timeout_sec,
    )
    german = await wait_for_interaction_state(
        cdp,
        label="German interface locale",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const switchBack = document.querySelector('button[aria-label="Oberfläche auf Englisch umstellen"]');
  return {
    ok: document.documentElement.lang === 'de'
      && window.localStorage.getItem('scriber-ui-locale') === 'de'
      && text.includes('Live-Transkription')
      && text.includes('Letzte Aufnahmen')
      && !!switchBack,
    lang: document.documentElement.lang,
    storedLocale: window.localStorage.getItem('scriber-ui-locale'),
    hasGermanLiveTitle: text.includes('Live-Transkription'),
    hasGermanHistoryTitle: text.includes('Letzte Aufnahmen'),
    hasGermanSwitchBackLabel: !!switchBack,
  };
})()
""",
    )

    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 604, "deviceScaleFactor": 1.25, "mobile": False},
    )
    await click_visible_target(
        cdp,
        label="spoken language shortcut",
        selector='.recorder-preference[href="/settings#setting-language"]',
        timeout_sec=timeout_sec,
    )
    shortcut = await wait_for_interaction_state(
        cdp,
        label="spoken language shortcut focuses a visible control",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const target = document.querySelector('#setting-language');
  const label = target?.querySelector('input:checked + label');
  if (!label) return {ok:false};
  const {x,y,width,height} = label.getBoundingClientRect();
  const inView = label.contains(document.elementFromPoint(x+width/2, y+height/2));
  return {
    ok: target === document.activeElement && inView && location.hash === '#setting-language' && !scrollY,
    inView, focused: document.activeElement?.id, top:y, bottom:y+height, outerScroll:scrollY
  };
})()
""",
    )
    await cdp.call("Page.reload", timeout=10)
    persisted = await wait_for_interaction_state(
        cdp,
        label="German interface locale persistence",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: document.readyState === 'complete'
      && performance.getEntriesByType("navigation")[0]?.type === "reload"
      && document.activeElement?.id === 'setting-language'
      && document.documentElement?.lang === 'de'
      && window.localStorage.getItem('scriber-ui-locale') === 'de'
      && text.includes('Einstellungen')
      && text.includes('Oberflächensprache'),
    lang: document.documentElement?.lang,
    storedLocale: window.localStorage.getItem('scriber-ui-locale'),
    hasGermanSettingsTitle: text.includes('Einstellungen'),
    hasInterfaceLanguageControl: text.includes('Oberflächensprache'),
  };
})()
""",
    )
    await cdp.call("Emulation.clearDeviceMetricsOverride", timeout=5)
    await click_visible_target(
        cdp,
        label="switch interface back to English",
        selector='#setting-interface button[aria-label="Oberfläche auf Englisch umstellen"]',
        timeout_sec=timeout_sec,
    )
    restored = await wait_for_interaction_state(
        cdp,
        label="English interface locale restored",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: document.documentElement.lang === 'en'
      && window.localStorage.getItem('scriber-ui-locale') === 'en'
      && text.includes('Settings')
      && text.includes('Interface language')
      && !!document.querySelector('button[aria-label="Switch interface to German"]'),
    lang: document.documentElement.lang,
    storedLocale: window.localStorage.getItem('scriber-ui-locale'),
    hasEnglishSettingsTitle: text.includes('Settings'),
    hasInterfaceLanguageControl: text.includes('Interface language'),
  };
})()
""",
    )
    return {
        "name": "interface-locale-switch",
        "ok": bool(initial.get("ready"))
        and bool(german.get("ok"))
        and bool(persisted.get("ok"))
        and bool(restored.get("ok")),
        "initialLocale": "en",
        "german": german,
        "persistedAfterNavigation": persisted,
        "spokenLanguageShortcut": shortcut,
        "restored": restored,
    }


async def click_page_coordinates(cdp: CdpClient, *, x: float, y: float) -> None:
    await cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=5)
    await cdp.call(
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        timeout=5,
    )
    await cdp.call(
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        timeout=5,
    )


async def click_visible_target(
    cdp: CdpClient,
    *,
    label: str,
    selector: str,
    timeout_sec: float,
    text: str | None = None,
    exact_text: bool = True,
    prefer_last: bool = False,
) -> dict[str, Any]:
    """Click a rendered, enabled target through CDP after proving it is hit-testable."""
    probe_expression = f"""
(() => {{
  const selector = {json.dumps(selector)};
  const expectedText = {json.dumps(text)};
  const exactText = {json.dumps(exact_text)};
  const preferLast = {json.dumps(prefer_last)};
  const candidates = Array.from(document.querySelectorAll(selector)).filter((node) => {{
    const nodeText = (node.textContent || '').trim();
    const matchesText = expectedText === null
      || (exactText ? nodeText === expectedText : nodeText.includes(expectedText));
    const style = window.getComputedStyle(node);
    const rendered = node.getClientRects().length > 0
      && style.display !== 'none'
      && style.visibility !== 'hidden'
      && style.visibility !== 'collapse'
      && style.opacity !== '0';
    const enabled = !node.disabled
      && node.getAttribute('aria-disabled') !== 'true'
      && !node.hasAttribute('data-disabled');
    return matchesText && rendered && enabled;
  }});
  const node = preferLast ? candidates.at(-1) : candidates.at(0);
  if (!node) {{
    return {{
      ok: false,
      reason: 'missing rendered and enabled target',
      selector,
      expectedText,
      candidates: Array.from(document.querySelectorAll(selector))
        .map((candidate) => (candidate.textContent || '').trim())
        .filter(Boolean)
        .slice(0, 30),
    }};
  }}
  node.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});
  const rect = node.getBoundingClientRect();
  const left = Math.max(0, rect.left);
  const right = Math.min(window.innerWidth, rect.right);
  const top = Math.max(0, rect.top);
  const bottom = Math.min(window.innerHeight, rect.bottom);
  if (right <= left || bottom <= top) {{
    return {{
      ok: false,
      reason: 'target has no visible viewport area',
      selector,
      expectedText,
      rect: {{ left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom }},
      viewport: {{ width: window.innerWidth, height: window.innerHeight }},
    }};
  }}
  const x = left + (right - left) / 2;
  const y = top + (bottom - top) / 2;
  const hit = document.elementFromPoint(x, y);
  const hitMatches = !!hit && (hit === node || node.contains(hit));
  return {{
    ok: hitMatches,
    reason: hitMatches ? '' : 'target center is covered by another element',
    selector,
    expectedText,
    x,
    y,
    targetTag: node.tagName,
    targetText: (node.textContent || '').trim().slice(0, 160),
    hitTag: hit?.tagName || '',
    hitText: (hit?.textContent || '').trim().slice(0, 160),
  }};
}})()
"""
    target = await wait_for_interaction_state(
        cdp,
        label=label,
        timeout_sec=timeout_sec,
        expression=probe_expression,
    )
    # Radix dialogs and menus animate their transform on entry. A target can be
    # hit-testable for one frame and still move before the injected pointer
    # reaches it. Require a stable center just like Playwright's actionability
    # check so the smoke represents a real user click rather than a race.
    previous = target
    for _attempt in range(6):
        await asyncio.sleep(0.05)
        current = await wait_for_interaction_state(
            cdp,
            label=f"{label}-stable",
            timeout_sec=timeout_sec,
            expression=probe_expression,
        )
        if (
            abs(float(current["x"]) - float(previous["x"])) <= 0.5
            and abs(float(current["y"]) - float(previous["y"])) <= 0.5
        ):
            target = current
            break
        previous = current
        target = current
    await click_page_coordinates(cdp, x=float(target["x"]), y=float(target["y"]))
    return target


async def click_visible_button(
    cdp: CdpClient,
    *,
    label: str,
    timeout_sec: float,
    selector: str = "button",
    exact_text: bool = True,
    prefer_last: bool = True,
) -> dict[str, Any]:
    return await click_visible_target(
        cdp,
        label=f"button-{label}",
        selector=selector,
        timeout_sec=timeout_sec,
        text=label,
        exact_text=exact_text,
        prefer_last=prefer_last,
    )


async def set_file_input_files(
    cdp: CdpClient,
    *,
    label: str,
    selector: str,
    files: list[Path],
    timeout_sec: float,
) -> None:
    """Use Chromium's native file-input path instead of an untrusted synthetic change event."""
    await wait_for_interaction_state(
        cdp,
        label=label,
        timeout_sec=timeout_sec,
        expression=f"(() => ({{ ok: !!document.querySelector({json.dumps(selector)}) }}))()",
    )
    remote = await cdp.call(
        "Runtime.evaluate",
        {
            "expression": f"document.querySelector({json.dumps(selector)})",
            "returnByValue": False,
        },
        timeout=5,
    )
    object_id = str(remote.get("result", {}).get("objectId") or "")
    if not object_id:
        raise RuntimeError(f"Could not resolve file input '{label}' through CDP DOM")
    try:
        await cdp.call(
            "DOM.setFileInputFiles",
            {"files": [str(path.resolve()) for path in files], "objectId": object_id},
            timeout=5,
        )
    finally:
        await cdp.call("Runtime.releaseObject", {"objectId": object_id}, timeout=5)


def evidence_path_for_report(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(resolved)


async def capture_page_screenshot(
    cdp: CdpClient, *, output_dir: Path, label: str, reset_scroll: bool = True, clip: dict[str, float] | None = None
) -> str:
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in label).strip("-")
    path = output_dir / f"{safe_label or 'screenshot'}.png"
    if reset_scroll:
        await cdp.evaluate(
            r"""
(async () => {
  window.scrollTo({ left: 0, top: 0, behavior: 'instant' });
  document.documentElement.scrollLeft = 0;
  if (document.body) document.body.scrollLeft = 0;
  const appScroller = document.querySelector('[data-app-scroll-container="true"]');
  let ancestor = appScroller?.parentElement || null;
  while (ancestor) {
    ancestor.scrollLeft = 0;
    ancestor.scrollTop = 0;
    ancestor = ancestor.parentElement;
  }
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  return { scrollX: window.scrollX, scrollY: window.scrollY };
})()
""",
            timeout=5,
        )
    params: dict[str, Any] = {"format": "png", "fromSurface": True}
    if clip:
        params["clip"] = clip
    result = await cdp.call("Page.captureScreenshot", params, timeout=10)
    data = result.get("data")
    if not isinstance(data, str) or not data:
        raise RuntimeError("CDP Page.captureScreenshot did not return image data.")
    path.write_bytes(base64.b64decode(data))
    return evidence_path_for_report(path)


async def exercise_summary_reading_track(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    viewport_expression = r"""
(() => ({
  viewportWidth: window.innerWidth,
  viewportHeight: window.innerHeight,
  devicePixelRatio: window.devicePixelRatio
}))()
"""
    original_viewport = await cdp.evaluate(viewport_expression, timeout=5)
    original_device_metrics = {
        "width": int(original_viewport["viewportWidth"]),
        "height": int(original_viewport["viewportHeight"]),
        "deviceScaleFactor": float(original_viewport["devicePixelRatio"]),
        "mobile": False,
    }
    restored_viewport: dict[str, Any] = {}
    restored_page: dict[str, Any] = {}
    try:
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {**SUMMARY_READING_TRACK_VIEWPORT, "mobile": False},
            timeout=5,
        )
        initial = await wait_for_interaction_state(
            cdp,
            label="summary-reading-track-ready",
            timeout_sec=timeout_sec,
            expression=r"""
(async () => {
  const documentRoot = document.querySelector('.summary-document[data-summary-format="html"]');
  const overview = documentRoot?.querySelector(':scope > .summary-overview');
  const detail = documentRoot?.querySelector(':scope > section:not(.summary-overview)');
  const appScroller = document.querySelector('[data-app-scroll-container="true"]');
  const toc = document.querySelector('.summary-toc');
  const panel = document.querySelector('.transcript-summary-panel');
  const summaryScroller = panel?.querySelector('[data-summary-scroll="true"]');
  const transcriptPanel = document.querySelector(
    '.transcript-detail-accordion > .neu-recording-row:not(.transcript-summary-panel)',
  );
  const transcriptTrigger = transcriptPanel?.querySelector('button');
  const header = document.querySelector('.transcript-detail-header-sticky');
  const title = header?.querySelector('h1');
  if (!documentRoot || !overview || !detail || !appScroller || !toc || !panel
      || !summaryScroller || !transcriptPanel || !transcriptTrigger || !header || !title) {
    return { ok: false, reason: 'summary document sections are not ready' };
  }
  if (!window.__scriberSmokeSummaryReading) {
    const original = {
      url: window.location.href,
      appTop: appScroller.scrollTop,
      summaryTop: summaryScroller.scrollTop,
      tocTop: toc.scrollTop,
      windowX: window.scrollX,
      windowY: window.scrollY,
      transcriptExpanded: transcriptTrigger.getAttribute('aria-expanded'),
    };
    const settle = () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const bounds = (element) => {
      const { top, bottom, left, right } = element.getBoundingClientRect();
      return { top, bottom, left, right };
    };
    const point = (element) => {
      if (!element) return { ok: false };
      const rect = element.getBoundingClientRect();
      const x = (rect.left + rect.right) / 2;
      const y = (rect.top + rect.bottom) / 2;
      const hit = document.elementFromPoint(x, y);
      return { ok: !!hit && element.contains(hit), x, y };
    };
    const target = toc.querySelector('li:last-child a');
    const targetHref = target?.getAttribute('href') || '';
    const sample = () => {
      const panelStyle = getComputedStyle(panel);
      const reader = bounds(summaryScroller);
      const card = bounds(panel);
      const transcript = bounds(transcriptPanel);
      const rootRect = documentRoot.getBoundingClientRect();
      const overviewRect = overview.getBoundingClientRect();
      const detailRect = detail.getBoundingClientRect();
      const heading = document.getElementById(targetHref.slice(1));
      const titleRange = document.createRange();
      titleRange.selectNodeContents(title);
      const titleLines = new Set(Array.from(titleRange.getClientRects(), (rect) => Math.round(rect.top))).size;
      const transcriptContent = transcriptPanel.querySelector('.transcript-content');
      const contentRect = transcriptContent?.getBoundingClientRect();
      return {
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        titleLines,
        rootWidth: rootRect.width,
        widthDelta: Math.abs(overviewRect.width - detailRect.width),
        leftDelta: Math.abs(overviewRect.left - detailRect.left),
        overflowX: Math.max(0, documentRoot.scrollWidth - documentRoot.clientWidth),
        appOverflowY: Math.max(0, appScroller.scrollHeight - appScroller.clientHeight),
        innerOverflowY: Math.max(0, summaryScroller.scrollHeight - summaryScroller.clientHeight),
        summaryScrollTop: summaryScroller.scrollTop,
        appScrollTop: appScroller.scrollTop,
        windowScrollY: window.scrollY,
        documentTop: rootRect.top,
        card,
        toc: bounds(toc),
        reader,
        cornerRadius: Math.min(...['borderTopLeftRadius', 'borderTopRightRadius',
          'borderBottomLeftRadius', 'borderBottomRightRadius'].map((key) => parseFloat(panelStyle[key]) || 0)),
        headerClearance: card.top - header.getBoundingClientRect().bottom,
        transcriptClearance: transcript.top - card.bottom,
        transcriptInView: transcript.top >= card.bottom - 1 && transcript.bottom <= window.innerHeight + 1,
        transcriptExpanded: transcriptTrigger.getAttribute('aria-expanded') === 'true',
        transcriptTextVisible: !!transcriptContent?.textContent.trim() && !!contentRect
          && Math.min(contentRect.bottom, transcript.bottom, window.innerHeight) - Math.max(contentRect.top, transcript.top) > 16,
        wheelTarget: point(summaryScroller),
        tocTarget: point(target),
        transcriptTarget: point(transcriptTrigger),
        targetHref,
        targetTop: heading?.getBoundingClientRect().top ?? null,
        activeHref: toc.querySelector('[aria-current="location"]')?.getAttribute('href') || '',
        hash: window.location.hash,
        snapshotKind: overview.querySelector(':scope > .summary-snapshot--facts') ? 'facts' : 'takeaways',
      };
    };
    const stable = (current, initial) => {
      const drift = (key) => Math.max(...['top', 'bottom', 'left', 'right']
        .map((edge) => Math.abs(current[key][edge] - initial[key][edge])));
      return {
        cardDrift: drift('card'),
        tocDrift: drift('toc'),
        appDrift: Math.abs(current.appScrollTop - initial.appScrollTop),
        windowDrift: Math.abs(current.windowScrollY - initial.windowScrollY),
      };
    };
    window.__scriberSmokeSummaryReading = {
      sample,
      stable,
      restore: async () => {
        if (transcriptTrigger.getAttribute('aria-expanded') !== original.transcriptExpanded) transcriptTrigger.click();
        await settle();
        appScroller.scrollTo({ top: original.appTop, behavior: 'instant' });
        summaryScroller.scrollTo({ top: original.summaryTop, behavior: 'instant' });
        toc.scrollTo({ top: original.tocTop, behavior: 'instant' });
        window.history.replaceState(window.history.state, '', original.url);
        window.scrollTo({ left: original.windowX, top: original.windowY, behavior: 'instant' });
        await settle();
        return { ok: window.location.href === original.url
          && transcriptTrigger.getAttribute('aria-expanded') === original.transcriptExpanded
          && Math.abs(appScroller.scrollTop - original.appTop) <= 1
          && Math.abs(summaryScroller.scrollTop - original.summaryTop) <= 1
          && Math.abs(toc.scrollTop - original.tocTop) <= 1
          && Math.abs(window.scrollX - original.windowX) <= 1
          && Math.abs(window.scrollY - original.windowY) <= 1 };
      },
    };
    appScroller.scrollTo({ top: 0, behavior: 'instant' });
    summaryScroller.scrollTo({ top: 0, behavior: 'instant' });
    toc.scrollTo({ top: 0, behavior: 'instant' });
  }
  await document.fonts.ready;
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const state = window.__scriberSmokeSummaryReading;
  const initial = state.sample();
  state.initial = initial;
  return { ...initial, ok: initial.viewportWidth === __EXPECTED_VIEWPORT_WIDTH__
    && initial.titleLines >= 2 && initial.innerOverflowY > 800
    && initial.widthDelta <= 1 && initial.leftDelta <= 1 && initial.overflowX <= 1
    && initial.appOverflowY <= 1 && initial.cornerRadius >= 16
    && initial.headerClearance >= -1 && initial.transcriptClearance >= -1
    && initial.transcriptInView && initial.transcriptTarget.ok && initial.wheelTarget.ok
    && initial.tocTarget.ok && initial.targetTop > initial.reader.bottom };
})()
""".replace("__EXPECTED_VIEWPORT_WIDTH__", str(SUMMARY_READING_TRACK_VIEWPORT["width"])),
        )
        await cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": initial["wheelTarget"]["x"],
                "y": initial["wheelTarget"]["y"],
                "deltaX": 0,
                "deltaY": 640,
            },
            timeout=5,
        )
        wheel = await wait_for_interaction_state(
            cdp,
            label="summary-reading-track-wheel",
            timeout_sec=timeout_sec,
            expression=r"""
(() => {
  const state = window.__scriberSmokeSummaryReading;
  const current = state.sample();
  const drift = state.stable(current, state.initial);
  const scrollDelta = current.summaryScrollTop - state.initial.summaryScrollTop;
  const textDrift = Math.abs(current.documentTop - state.initial.documentTop + scrollDelta);
  return { ...current, ...drift, scrollDelta, textDrift,
    ok: scrollDelta >= 100 && textDrift <= 1 && current.appOverflowY <= 1
      && Object.values(drift).every((value) => value <= 1)
      && current.activeHref !== state.initial.activeHref };
})()
""",
        )
        await click_page_coordinates(cdp, x=float(wheel["tocTarget"]["x"]), y=float(wheel["tocTarget"]["y"]))
        navigation = await wait_for_interaction_state(
            cdp,
            label="summary-reading-track-navigation",
            timeout_sec=timeout_sec,
            expression=r"""
(() => {
  const state = window.__scriberSmokeSummaryReading;
  const current = state.sample();
  const drift = state.stable(current, state.initial);
  return { ...current, ...drift, ok: current.hash === current.targetHref
    && current.activeHref === current.targetHref
    && current.targetTop >= current.reader.top - 1 && current.targetTop < current.reader.bottom - 24
    && current.appOverflowY <= 1 && Object.values(drift).every((value) => value <= 1) };
})()
""",
        )
        if not navigation["transcriptExpanded"]:
            await click_page_coordinates(
                cdp,
                x=float(navigation["transcriptTarget"]["x"]),
                y=float(navigation["transcriptTarget"]["y"]),
            )
        transcript = await wait_for_interaction_state(
            cdp,
            label="summary-reading-track-transcript",
            timeout_sec=timeout_sec,
            expression=r"""
(() => {
  const current = window.__scriberSmokeSummaryReading.sample();
  return { ...current, ok: current.transcriptExpanded && current.transcriptTextVisible
    && current.transcriptInView && current.headerClearance >= -1
    && current.transcriptClearance >= -1 && current.appOverflowY <= 1 };
})()
""",
        )
    finally:
        try:
            restored_page = await cdp.evaluate(
                r"""
(async () => {
  try {
    return await window.__scriberSmokeSummaryReading?.restore() ?? { ok: true };
  } finally {
    delete window.__scriberSmokeSummaryReading;
  }
})()
""",
                timeout=5,
            )
        finally:
            await cdp.call("Emulation.clearDeviceMetricsOverride", timeout=5)
            restored_viewport = await cdp.evaluate(viewport_expression, timeout=5)
            if restored_viewport != original_viewport:
                # Chromium's new headless mode can retain the last emulated viewport
                # after clearing the override. Reapply the captured dimensions so the
                # remaining smoke scenarios still run with their original viewport.
                await cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    original_device_metrics,
                    timeout=5,
                )
                restored_viewport = await cdp.evaluate(viewport_expression, timeout=5)

    viewport_restored = restored_viewport == original_viewport
    return {
        "name": "summary-reading-track",
        "ok": all(item.get("ok") for item in (initial, wheel, navigation, transcript, restored_page))
        and viewport_restored,
        "viewport": SUMMARY_READING_TRACK_VIEWPORT,
        "state": {
            **initial,
            "wheel": wheel,
            "navigation": navigation,
            "transcript": transcript,
        },
        "originalViewport": original_viewport,
        "restoredViewport": restored_viewport,
        "viewportRestored": viewport_restored,
        "pageRestored": bool(restored_page.get("ok")),
    }


async def exercise_summary_comparison(
    cdp: CdpClient, *, timeout_sec: float, screenshot_dir: Path | None
) -> dict[str, Any]:
    # Use the restored notebook viewport. Both documents need real, independent
    # scroll surfaces and the previous accordion choice must survive the round trip.
    await click_visible_target(
        cdp, label="compare-documents", selector="button.reader-compare", timeout_sec=timeout_sec
    )
    comparison = await wait_for_interaction_state(
        cdp,
        label="summary-comparison",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const regions = [...document.querySelectorAll('.transcript-detail-accordion > [data-state="open"] > .t-acc-presence')];
  const [left, right] = regions.map(node => node.getBoundingClientRect());
  if (!left || !right) return {ok:false, panels:regions.length};
  const topDelta = Math.abs(left.top - right.top);
  const gap = right.left - left.right;
  const outer = document.querySelector('[data-app-scroll-container]');
  const styles = regions.map(node => {
    const content = getComputedStyle(node.querySelector('.reader-content'));
    return {overflow: getComputedStyle(node).overflowY, filter: content.filter,
      opacity: content.opacity, overflowX: node.scrollWidth - node.clientWidth};
  });
  const independent = styles.every(item => item.overflow === 'auto' && item.overflowX <= 1);
  const readable = styles.every(item => item.filter === 'none' && item.opacity === '1');
  return {topDelta, gap, styles, independent, readable, width: left.width, height: left.height,
    ok: topDelta <= 1 && gap >= 10 && independent && readable && left.width > 330 && right.width > 330
      && right.right <= innerWidth && left.height > 250 && Math.abs(left.height - right.height) <= 1
      && outer.scrollHeight - outer.clientHeight <= 1
      && !!regions[1].querySelector('.transcript-content') && !!regions[0].querySelector('.summary-document')};
})()
""",
    )
    if screenshot_dir:
        comparison["screenshot"] = await capture_page_screenshot(
            cdp, output_dir=screenshot_dir, label="transcript-comparison", reset_scroll=False
        )
    await click_visible_target(
        cdp, label="leave-comparison", selector='button.reader-compare[aria-pressed="true"]', timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="summary-restored",
        timeout_sec=timeout_sec,
        expression=r"""
(() => ({ok: !!document.querySelector('button.reader-compare[aria-pressed="false"]') &&
             !!document.querySelector('.transcript-summary-panel[data-state="open"]') &&
             !!document.querySelector('.transcript-detail-accordion > [data-state="closed"]:not(.transcript-summary-panel)')}))()
""",
    )
    return {"name": "summary-comparison", **comparison}


async def exercise_dark_boot_shell(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    await cdp.call("Network.enable", timeout=5)
    await cdp.call(
        "Page.addScriptToEvaluateOnNewDocument",
        {"source": 'window.localStorage.setItem("scriber-theme", "dark");'},
        timeout=5,
    )
    await cdp.call("Network.setBlockedURLs", {"urls": ["*/src/main.tsx*"]}, timeout=5)
    try:
        await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
        state = await wait_for_interaction_state(
            cdp,
            label="dark-boot-shell",
            timeout_sec=timeout_sec,
            expression=r"""
(() => {
  if (!document.body) return { ok: false, reason: 'body-not-ready' };
  const shell = document.querySelector('.boot-shell');
  const logos = [...document.querySelectorAll('.boot-mark img')];
  const [logo] = logos;
  const logoVisible = logos.length === 1 && logo.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const logoLoaded = !!logo?.complete && logo.naturalWidth > 0;
  const darkFilter = logo && getComputedStyle(logo).filter.includes('invert(1)');
  const background = getComputedStyle(document.body).backgroundColor;
  const foreground = shell ? getComputedStyle(shell).color : '';
  const darkClass = document.documentElement.classList.contains('dark');
  return {
    ok: !!shell && darkClass && logoVisible && logoLoaded && darkFilter
      && background === 'rgb(7, 17, 29)' && foreground === 'rgb(229, 229, 223)',
    darkClass,
    logoVisible,
    logoLoaded,
    darkFilter,
    background,
    foreground,
  };
})()
""",
        )
        screenshot = None
        if screenshot_dir is not None:
            screenshot = await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="dark-boot-shell")
        return {"name": "dark-boot-shell", "ok": True, "state": state, "screenshot": screenshot}
    finally:
        await cdp.call("Network.setBlockedURLs", {"urls": []}, timeout=5)
        await cdp.call("Page.navigate", {"url": "about:blank"}, timeout=5)


async def wait_for_fast_tab_ready(
    cdp: CdpClient,
    *,
    route: str,
    expected_text: list[str],
    timeout_sec: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    deadline = time.monotonic() + timeout_sec
    start = time.monotonic()
    samples: list[dict[str, Any]] = []
    expectation = json.dumps(expected_text)
    expression = f"""
(() => {{
  const expected = {expectation};
  const main = document.querySelector('main');
  const mainText = main ? main.innerText : '';
  const bodyText = document.body ? document.body.innerText : '';
  const normalizedBodyText = bodyText.toLocaleLowerCase();
  const missing = expected.filter((item) => !normalizedBodyText.includes(String(item).toLocaleLowerCase()));
  const visible = [...document.querySelectorAll('main [data-page-shell]')]
    .filter(node => node.getClientRects().length).map(node => node.dataset.pageShell);
  const inactive = [...document.querySelectorAll('main [data-route-active="false"]')];
  return {{
    ready: window.location.pathname === {json.dumps(route)}
      && document.readyState === 'complete'
      && visible.length === 1 && visible[0] === {json.dumps(dict(PRIMARY_TAB_SHELLS)[route])}
      && inactive.every(node => node.hidden && node.inert && !node.contains(document.activeElement))
      && missing.length === 0
      && !document.querySelector('[data-connection-state]')
      && !/Could not load|Failed to load|Please retry loading/.test(bodyText),
    route: window.location.pathname,
    missing,
    mainTextLength: mainText.trim().length,
    bodyTextLength: bodyText.trim().length,
    visible,
    showingPageLoader: [...document.querySelectorAll('main [aria-label="Loading section"]')]
      .some(node => node.getClientRects().length),
    bodyText: bodyText.slice(0, 500),
  }};
}})()
"""
    last_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await cdp.evaluate(expression, timeout=5)
        last_state = state or {}
        samples.append(
            {
                "elapsedMs": round((time.monotonic() - start) * 1000, 1),
                "route": last_state.get("route"),
                "mainTextLength": int(last_state.get("mainTextLength") or 0),
                "bodyTextLength": int(last_state.get("bodyTextLength") or 0),
                "showingPageLoader": bool(last_state.get("showingPageLoader")),
                "missing": last_state.get("missing", []),
            }
        )
        if last_state.get("ready"):
            return last_state, samples
        await asyncio.sleep(0.05)
    raise RuntimeError(f"Timed out waiting for fast tab route {route}. Last state: {last_state}")


async def exercise_fast_tab_switch(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
    max_route_ms: float,
    evidence_dir: Path,
) -> dict[str, Any]:
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1365, "height": 768, "deviceScaleFactor": 1, "mobile": False},
        timeout=5,
    )
    await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False}, timeout=5)
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/",
        expected_text=ROUTE_EXPECTATIONS["/"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )
    await asyncio.sleep(0.6)

    transitions: list[dict[str, Any]] = []
    for route in FAST_TAB_SWITCH_SEQUENCE:
        preload_state = await cdp.evaluate(
            f"""
(() => {{
  const route = {json.dumps(route)};
  const links = Array.from(document.querySelectorAll('aside a[href]'));
  const link = links.find((node) => new URL(node.href).pathname === route);
  if (!link) return {{ ok: false, reason: 'missing desktop nav link', route }};
  link.dispatchEvent(new PointerEvent('pointerenter', {{ bubbles: true, cancelable: true }}));
  link.dispatchEvent(new PointerEvent('pointerdown', {{ bubbles: true, cancelable: true }}));
  link.dispatchEvent(new FocusEvent('focus', {{ bubbles: true, cancelable: true }}));
  return {{
    ok: true,
    route,
    label: (link.textContent || '').trim(),
    currentRoute: window.location.pathname,
  }};
}})()
""",
            timeout=5,
        )
        if not preload_state or not preload_state.get("ok"):
            raise RuntimeError(f"Could not warm desktop nav link for {route}: {preload_state}")
        await asyncio.sleep(0.05)

        started = time.monotonic()
        click_state = await cdp.evaluate(
            f"""
(() => {{
  const route = {json.dumps(route)};
  const links = Array.from(document.querySelectorAll('aside a[href]'));
  const link = links.find((node) => new URL(node.href).pathname === route);
  if (!link) return {{ ok: false, reason: 'missing desktop nav link', route }};
  link.click();
  return {{
    ok: true,
    route,
    label: (link.textContent || '').trim(),
    beforeReadyState: document.readyState,
  }};
}})()
""",
            timeout=5,
        )
        if not click_state or not click_state.get("ok"):
            raise RuntimeError(f"Could not click desktop nav link for {route}: {click_state}")

        state, samples = await wait_for_fast_tab_ready(
            cdp,
            route=route,
            expected_text=ROUTE_EXPECTATIONS[route],
            timeout_sec=timeout_sec,
        )
        route_ready_ms = round((time.monotonic() - started) * 1000, 1)
        main_lengths = [int(sample.get("mainTextLength") or 0) for sample in samples]
        blank_sample_count = sum(1 for value in main_lengths if value == 0)
        loading_sample_count = sum(1 for sample in samples if sample.get("showingPageLoader"))
        transitions.append(
            {
                "route": route,
                "label": click_state.get("label"),
                "ok": route_ready_ms <= max_route_ms and blank_sample_count == 0,
                "routeReadyMs": route_ready_ms,
                "sampleCount": len(samples),
                "blankSampleCount": blank_sample_count,
                "loadingSampleCount": loading_sample_count,
                "minMainTextLength": min(main_lengths) if main_lengths else 0,
                "finalMainTextLength": int(state.get("mainTextLength") or 0),
            }
        )

    screenshot_path = await capture_page_screenshot(
        cdp,
        output_dir=evidence_dir,
        label="fast-tab-switch-final",
    )
    return {
        "name": "fast-tab-switch",
        "ok": bool(transitions) and all(item["ok"] for item in transitions),
        "maxRouteReadyMs": max_route_ms,
        "maxObservedRouteReadyMs": max(item["routeReadyMs"] for item in transitions) if transitions else 0,
        "routes": FAST_TAB_SWITCH_SEQUENCE,
        "transitions": transitions,
        "screenshot": screenshot_path,
    }


async def exercise_podcast_resume(
    cdp: CdpClient, backend: FrontendSmokeBackend, *, timeout_sec: float, screenshot_dir: Path | None
) -> dict[str, Any]:
    """Start from a fresh JS context with only the locally saved position."""
    previous = len(backend.podcasts.streams)
    await cdp.call("Page.reload", timeout=10)
    await wait_for_interaction_state(
        cdp,
        label="podcast-fresh-visit",
        timeout_sec=timeout_sec,
        expression="""({
          ok: performance.getEntriesByType('navigation')[0]?.type === 'reload' &&
            !!document.querySelector('.podcast-episode .episode-play') && !document.querySelector('audio')
        })""",
    )
    await click_visible_target(
        cdp, label="listen-again", selector=".podcast-episode .episode-play", timeout_sec=timeout_sec
    )
    offer = await wait_for_interaction_state(
        cdp,
        label="podcast-resume-offer",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const button = document.querySelector('.podcast-resume button');
          const position = button?.textContent;
          return {ok: button && /0:5[1-7]/.test(position) && button === document.activeElement &&
            !document.querySelector('audio'), position, focused:button === document.activeElement};
        })()""",
    )
    if len(backend.podcasts.streams) != previous:
        raise RuntimeError("Audio streamed before a playback choice")
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="podcast-resume", reset_scroll=False)
    await press_key(cdp, "Enter", 13)
    playback = await wait_for_interaction_state(
        cdp,
        label="podcast-resumed",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const el=document.querySelector('audio');
          return {ok:el && !el.paused && el.currentTime >= 51 && el.currentTime < 61,position:el?.currentTime};
        })()""",
    )
    await click_visible_target(
        cdp, label="close-resumed", selector='button[aria-label="Close player"]', timeout_sec=timeout_sec
    )
    return {"ok": backend.podcasts.streams[previous:] == [f"{10:032x}"], "offer": offer, "playback": playback}


async def prepare_podcast_sample(cdp: CdpClient, case: str, *, timeout_sec: float) -> None:
    # The skip-link check reaches the help button. Dismiss its explanatory
    # panel before targeting controls it may cover at narrower sizes.
    if await cdp.evaluate("!!document.querySelector('.info-tooltip-panel')"):
        await press_key(cdp, "Escape", 27)
    if case == "shelf":
        if await cdp.evaluate("!!document.querySelector('.podcast-shelf-toggle')?.offsetWidth"):
            await click_visible_target(
                cdp, label="open-shelf", selector=".podcast-shelf-toggle", timeout_sec=timeout_sec
            )
        else:
            await click_visible_target(
                cdp, label="focus-shelf", selector=".podcast-subscription", timeout_sec=timeout_sec
            )
        await press_key(cdp, "End", 35)
        await wait_for_interaction_state(
            cdp,
            label="last-subscription",
            timeout_sec=timeout_sec,
            expression="({ok:document.activeElement.matches('.podcast-subscription:last-child')})",
        )
    elif case == "resume":
        await cdp.evaluate(f"""localStorage.setItem('scriber:podcast-bookmarks:v1',JSON.stringify([{{
          subscriptionId:'{1:032x}', episodeId:'{10:032x}', mediaVersion:'{MEDIA_VERSION}',
          position:51,duration:75,savedAt:Date.now()
        }}]))""")
        await click_visible_target(
            cdp, label="resume-offer", selector=".podcast-episode .episode-play", timeout_sec=timeout_sec
        )
        await wait_for_interaction_state(
            cdp,
            label="resume-keyboard",
            timeout_sec=timeout_sec,
            expression="({ok: document.activeElement.matches('.podcast-resume button:first-child')})",
        )
    elif case == "library":
        await cdp.evaluate("""(() => {
            Object.defineProperty(navigator,'onLine',{configurable:true,value:false});
            window.dispatchEvent(new Event('offline'));
        })()""")
        await press_key(cdp, "f", 70, modifiers=2)
        await cdp.call("Input.insertText", {"text": "Hafen"})
        await click_visible_target(
            cdp, label="with-transcript", selector=".podcast-local-filters button:first-child", timeout_sec=timeout_sec
        )
        await wait_for_interaction_state(
            cdp,
            label="podcast-library-matches",
            timeout_sec=timeout_sec,
            expression="""(() => {
              const matches=Array.from(document.querySelectorAll('.episode-source'), n=>n.textContent);
              return {ok:matches.join('/')==='Stadt im Wandel/Zwischen den Zeilen' && !navigator.onLine &&
                  !!document.querySelector('.podcast-local-filters button:first-child[aria-pressed=true]') &&
                  !location.href.includes('Hafen'),matches};
            })()""",
        )
    else:
        await click_visible_target(
            cdp, label="podcast-rules", selector=".podcast-rules-trigger", timeout_sec=timeout_sec
        )
        await click_visible_target(
            cdp, label="include-title", selector=".podcast-rule-titles textarea", timeout_sec=timeout_sec
        )
        await cdp.call("Input.insertText", {"text": "Hafen"})
        await click_visible_target(
            cdp, label="episode-limit", selector=".podcast-rule-limit input", timeout_sec=timeout_sec
        )
        await cdp.call("Input.insertText", {"text": "90"})
        # Ignore scrolling inside the modal. The dialog itself should not
        # jump vertically under the pointer when the local preview arrives.
        position = """(() => {
            const field = document.querySelector('.podcast-rule-titles textarea');
            return field.getBoundingClientRect().top + field.closest('.podcast-rule-dialog').scrollTop;
        })()"""
        pending = await cdp.evaluate(position)
        await wait_for_interaction_state(
            cdp,
            label="podcast-rule-preview",
            timeout_sec=timeout_sec,
            expression="""(() => {
               const rows = document.querySelectorAll('.podcast-rule-preview li').length;
               const matches = document.querySelectorAll('.podcast-rule-preview [data-match=true]').length;
               const included = document.querySelector('.podcast-rule-titles textarea')?.value==='Hafen';
               const limited = document.querySelector('.podcast-rule-limit input')?.value==='90';
               const ready = !!document.querySelector('.podcast-rule-actions button:last-child:enabled');
               return {ok: rows===3 && matches===1 && included && limited && ready,
                       rows,matches,included,limited,ready};
            })()""",
        )
        shift = abs(await cdp.evaluate(position) - pending)
        if shift > 1:
            raise RuntimeError(f"Podcast rule input shifted {shift:.1f}px while previewing")
        await cdp.evaluate("document.querySelector('.podcast-rule-dialog').scrollTop=0")


async def finish_podcast_sample(
    cdp: CdpClient, case: str, samples: PodcastSamples, *, timeout_sec: float
) -> dict[str, Any]:
    if case == "resume":
        await press_key(cdp, "Escape", 27)
        await wait_for_interaction_state(
            cdp,
            label="dismiss-without-playback",
            timeout_sec=timeout_sec,
            expression="({ok: !document.querySelector('.podcast-player') && document.activeElement.matches('.episode-play')})",
        )
        saved = await cdp.evaluate("JSON.parse(localStorage.getItem('scriber:podcast-bookmarks:v1'))?.[0]?.position")
        await cdp.evaluate("localStorage.removeItem('scriber:podcast-bookmarks:v1')")
        return {"ok": saved == 51 and not samples.streams and not samples.progress, "position": saved}
    if case == "shelf":
        compact = await cdp.evaluate("!!document.querySelector('.podcast-shelf-toggle')?.offsetWidth")
        if compact:
            await press_key(cdp, "Escape", 27)
            await wait_for_interaction_state(
                cdp,
                label="collapse-shelf",
                timeout_sec=timeout_sec,
                expression="""({ok: !document.querySelector('.podcast-subscription').offsetWidth &&
                  document.activeElement.matches('.podcast-shelf-toggle[aria-expanded=false]')})""",
            )
            await press_key(cdp, "Enter", 13)
            await wait_for_interaction_state(
                cdp,
                label="reopen-shelf",
                timeout_sec=timeout_sec,
                expression="({ok:document.activeElement.matches('.podcast-subscription:last-child')})",
            )
        await press_key(cdp, "Enter", 13)
        selected = await wait_for_interaction_state(
            cdp,
            label="select-subscription",
            timeout_sec=timeout_sec,
            expression="""(() => {
              const show=document.querySelector('.podcast-show');
              const compact=!!document.querySelector('.podcast-shelf-toggle')?.offsetWidth;
              const focused=document.activeElement===show;
              return {ok:show?.getAttribute('aria-label')==='Weitblick' &&
                !!document.querySelector('.podcast-subscription:last-child[aria-current]') &&
                (!compact || (focused && !document.querySelector('.podcast-subscription').offsetWidth)), focused};
            })()""",
        )
        return {"ok": not samples.streams and not samples.progress, "compact": compact, "selection": selected}
    if case == "rules":
        if samples.changes:
            raise RuntimeError("Saving before explicit confirmation")
        await click_visible_target(
            cdp, label="save-rules", selector=".podcast-rule-actions button:last-child", timeout_sec=timeout_sec
        )
        await wait_for_interaction_state(
            cdp,
            label="podcast-saved-rules",
            timeout_sec=timeout_sec,
            expression="({ok: !document.querySelector('.podcast-rule-dialog') && document.activeElement.matches('.podcast-rules-trigger')})",
        )
        expected = {"include": ["Hafen"], "exclude": [], "maxDurationMinutes": 90}
        return {
            "ok": samples.previews[-1:] == [expected]
            and samples.changes == [{"rules": expected}]
            and not samples.streams
            and not samples.progress,
            "previews": len(samples.previews),
            "changes": len(samples.changes),
        }
    await click_visible_target(cdp, label="open-found-episode", selector=".podcast-episode a", timeout_sec=timeout_sec)
    await click_visible_target(cdp, label="back-to-search", selector=".reader-origin a", timeout_sec=timeout_sec)
    restored = await wait_for_interaction_state(
        cdp,
        label="podcast-library-return",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const query=document.querySelector('.podcast-local-search input')?.value;
          const focused=document.activeElement.matches('.podcast-episode a');
          const saved=JSON.stringify(history.state).includes('Hafen') || location.href.includes('Hafen');
          return {ok:query==='Hafen' && !saved && focused &&
            !!document.querySelector('.podcast-local-filters button:first-child[aria-pressed=true]'),focused,saved};
        })()""",
    )
    await click_visible_target(
        cdp, label="unread", selector=".podcast-local-filters button:last-child", timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="podcast-local-unread",
        timeout_sec=timeout_sec,
        expression="({ok:document.querySelectorAll('.episode-source').length===2 && !!document.querySelector('.podcast-local-filters button:last-child[aria-pressed=true]')})",
    )
    await press_key(cdp, "f", 70, modifiers=2)
    await press_key(cdp, "Escape", 27)
    await wait_for_interaction_state(
        cdp,
        label="podcast-search-cleared",
        timeout_sec=timeout_sec,
        expression="({ok:document.activeElement.matches('.podcast-local-search input') && !document.activeElement.value && !!document.querySelector('.podcast-identity')})",
    )
    await cdp.evaluate("""(() => { delete navigator.onLine; window.dispatchEvent(new Event('online')); })()""")
    filters = [item.get("filter") for item in samples.local_queries if item.get("q") == "Hafen"]
    return {
        "ok": {"transcript", "unread"}.issubset(filters)
        and not samples.streams
        and not samples.progress
        and not samples.directory_queries,
        "filters": filters,
        "readerReturn": restored,
    }


async def exercise_podcast_player(
    cdp: CdpClient, *, backend: FrontendSmokeBackend, timeout_sec: float, screenshot_dir: Path | None
) -> dict[str, Any]:
    """Exercise a real, silent stream with pointer and keyboard controls."""
    if backend.podcasts.streams or backend.podcasts.progress:
        raise RuntimeError("The podcast page requested audio or marked progress before Listen")

    async def click(label: str) -> None:
        await click_visible_target(cdp, label=label, selector=f'button[aria-label="{label}"]', timeout_sec=timeout_sec)

    await click("Listen")
    await wait_for_interaction_state(
        cdp,
        label="podcast-playing",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const el = document.querySelector('.podcast-player audio');
          return {ok: el?.duration === 75 && !el.paused && el.currentTime > 0.02, error: el?.error?.message};
        })()""",
    )
    await click("Pause playback")
    await click("Forward 30 seconds")
    await click("Back 15 seconds")
    await cdp.evaluate(
        """(() => {
          const el = document.querySelector('audio');
          window.__podcastStream = el;
          window.__scriberSmoke.pausedAt = el.currentTime;
          document.querySelector('[aria-label="Playback position"]').focus();
        })()""",
        timeout=5,
    )
    await press_key(cdp, "ArrowRight", 39)
    await click_visible_button(cdp, label="Still open (1)", timeout_sec=timeout_sec)
    state = await wait_for_interaction_state(
        cdp,
        label="podcast-filter-preserves-stream",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const audio = document.querySelector('audio');
          const stream = window.__podcastStream;
          const {pausedAt} = window.__scriberSmoke;
          return {
            ok: audio === stream && audio.paused && pausedAt >= 15 && pausedAt < 25 &&
              audio.currentTime > pausedAt && document.querySelectorAll('.podcast-episode').length === 1,
            pausedAt, position: audio?.currentTime, sameStream: audio === stream, paused: audio?.paused,
            seekable: audio?.seekable.length ? audio.seekable.end(audio.seekable.length-1) : 0,
            rows: document.querySelectorAll('.podcast-episode').length
          };
        })()""",
    )
    # Drag across the stream without spending a range request on every pixel.
    track = await cdp.evaluate(
        """(() => {
          const slider = document.querySelector('[aria-label="Playback position"]');
          const {x,y,width,height} = slider.getBoundingClientRect();
          window.__scriberSmoke.seeks = 0;
          window.__podcastStream.addEventListener('seeking', () => window.__scriberSmoke.seeks++);
          return {x,y:y+height/2,width};
        })()""",
        timeout=5,
    )

    async def drag(event_type: str, fraction: float) -> None:
        await cdp.call(
            "Input.dispatchMouseEvent",
            {
                "type": event_type,
                "button": "left",
                "buttons": 0 if event_type == "mouseReleased" else 1,
                "clickCount": 1 if event_type != "mouseMoved" else 0,
                "x": track["x"] + fraction * track["width"],
                "y": track["y"],
            },
            timeout=5,
        )

    await drag("mousePressed", 0.25)
    for target in (0.32, 0.46, 0.53, 0.67):
        await drag("mouseMoved", target)
    preview = await cdp.evaluate(
        """(() => ({
          value: document.querySelector('[aria-label="Playback position"]').valueAsNumber,
          position: window.__podcastStream.currentTime, seeks: window.__scriberSmoke.seeks
        }))()""",
        timeout=5,
    )
    await drag("mouseReleased", 0.67)
    if preview["seeks"] or preview["position"] != state["position"] or not 47 <= preview["value"] <= 53:
        raise RuntimeError(f"Podcast scrub did not preview locally: {preview}")
    scrub = await wait_for_interaction_state(
        cdp,
        label="podcast-seek-on-release",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const position = window.__podcastStream.currentTime, seeks = window.__scriberSmoke.seeks;
          return {ok:position >= 47 && position <= 53 && seeks === 1, position, seeks};
        })()""",
    )
    await click("Mute")
    await cdp.evaluate("""document.querySelector('[aria-label="Playback speed"]').focus()""", timeout=5)
    await press_key(cdp, "ArrowDown", 40)
    await wait_for_interaction_state(
        cdp,
        label="podcast-sound-settings",
        timeout_sec=timeout_sec,
        expression="""({ok:window.__podcastStream.muted && window.__podcastStream.playbackRate === 1.25})""",
    )
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="podcast-player")
    await click("Play audio")
    await click_visible_target(
        cdp, label="podcast-read-along", selector=".podcast-episode a", text="Open transcript", timeout_sec=timeout_sec
    )
    reading = await wait_for_interaction_state(
        cdp,
        label="podcast-continues-in-reader",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const stream = window.__podcastStream;
          const same = document.querySelector('.podcast-player audio') === stream;
          const origin = document.querySelector('.reader-origin a')?.textContent;
          return {ok: same && origin === 'Podcasts' && !stream.paused && stream.muted &&
              stream.playbackRate === 1.25 && stream.currentTime > 47,
              same, origin, paused:stream.paused, position:stream.currentTime};
        })()""",
    )
    await click("Pause playback")
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="podcast-reader")
    # The desktop reader scrolls within the workspace, a narrow reader scrolls
    # the document. The player must remain operable without moving the text.
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 320, "height": 640, "deviceScaleFactor": 1, "mobile": False},
        timeout=5,
    )
    sizes = []
    try:
        await wait_for_interaction_state(
            cdp,
            label="podcast-reader-narrow",
            timeout_sec=timeout_sec,
            expression="({ok:!!document.querySelector('.reader-mobile-title') && document.documentElement.scrollHeight > 1600})",
        )
        await cdp.evaluate("window.scrollTo(0, 750)")
        for compact in (False, True):
            dock = await wait_for_interaction_state(
                cdp,
                label="podcast-mini" if compact else "podcast-full",
                timeout_sec=timeout_sec,
                expression=f"""(() => {{
                  const panel = document.querySelector('.podcast-player[data-compact={str(compact).lower()}]');
                  if (!panel) return {{ok:false}};
                  const rect=panel.getBoundingClientRect();
                  const resize=panel.querySelector('[aria-expanded]').getBoundingClientRect();
                  const blocked=[...document.querySelectorAll('.reader-toolbar button, .reader-origin a, .podcast-player button, .podcast-player input, .podcast-player select')]
                    .filter(n=>n.getClientRects().length && n.offsetWidth)
                    .filter(n=>{{const r=n.getBoundingClientRect();return !n.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));}})
                    .map(n=>n.ariaLabel||n.textContent);
                  const timeline=panel.querySelector('.audio-track input').getBoundingClientRect().width;
                  const root=document.documentElement;
                  const same=window.__podcastStream === panel.querySelector('audio');
                  return {{ok:!blocked.length && rect.bottom===innerHeight && timeline>60 &&
                        root.scrollWidth<=root.clientWidth && window.scrollY===750 && same,
                     blocked, timeline, width:innerWidth, client:root.clientWidth, layout:root.scrollWidth,
                     same, y:window.scrollY, bottom:rect.bottom, height:rect.height,
                     xButton:resize.x+resize.width/2, yButton:resize.y+resize.height/2}};
                }})()""",
            )
            sizes.append(dock)
            if screenshot_dir:
                await capture_page_screenshot(
                    cdp,
                    output_dir=screenshot_dir,
                    label="podcast-reader-compact" if compact else "podcast-reader-320",
                    reset_scroll=False,
                )
            await click_page_coordinates(cdp, x=dock["xButton"], y=dock["yButton"])
        if sizes[1]["height"] >= sizes[0]["height"] * 0.6:
            raise RuntimeError(f"Podcast mini player did not free reading space: {sizes}")
    finally:
        await cdp.call("Emulation.clearDeviceMetricsOverride", {}, timeout=5)
    await click_visible_target(cdp, label="podcast-back", selector=".reader-origin a", timeout_sec=timeout_sec)
    returned = await wait_for_interaction_state(
        cdp,
        label="podcast-back-to-episode",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const stream=window.__podcastStream;
          const same=document.querySelector('.podcast-player audio')===stream;
          const filter=document.querySelector('.episode-filter [aria-pressed=true]')?.textContent;
          const focused=document.activeElement.matches('.podcast-episode a');
          return {ok:same && stream.paused && focused && filter?.includes('Still open'),
              same, filter, focused, paused:stream.paused, position:stream.currentTime};
        })()""",
    )
    if backend.podcasts.reads != [PODCAST_TRANSCRIPT_ID]:
        raise RuntimeError(f"Unexpected transcript read marks: {backend.podcasts.reads}")
    try:
        for width in (320, 390, 720):
            await cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": 730, "deviceScaleFactor": 1, "mobile": False},
                timeout=5,
            )
            await wait_for_interaction_state(
                cdp,
                label=f"podcast-player-{width}",
                timeout_sec=timeout_sec,
                expression="""(() => {
                  const panel = document.querySelector('.podcast-player');
                  const rect = panel.getBoundingClientRect();
                  const controls = panel.querySelectorAll('button, input, select');
                  const visible = [...controls].every(node => {
                    const {top, left, right, bottom, width} = node.getBoundingClientRect();
                    return top >= 0 && bottom <= innerHeight && left >= 0 && right <= innerWidth && width > 0;
                  });
                  return {ok: visible && panel.scrollWidth <= panel.clientWidth + 1 &&
                    rect.bottom <= innerHeight && window.__podcastStream === panel.querySelector('audio'),
                    width: innerWidth, visible, playerWidth: rect.width, playerBottom: rect.bottom};
                })()""",
            )
            if screenshot_dir:
                await capture_page_screenshot(cdp, output_dir=screenshot_dir, label=f"podcast-player-{width}")
        await click("Close player")
        await wait_for_interaction_state(
            cdp,
            label="podcast-closed",
            timeout_sec=timeout_sec,
            expression="({ok: !document.querySelector('audio') && window.__podcastStream.paused})",
        )
    finally:
        await cdp.call("Emulation.clearDeviceMetricsOverride", {}, timeout=5)
    await click_visible_button(cdp, label="All episodes", timeout_sec=timeout_sec)
    await click_visible_target(
        cdp,
        label="podcast-progressive",
        selector=".podcast-episode:nth-of-type(2) .episode-play",
        timeout_sec=timeout_sec,
    )
    progressive = await wait_for_interaction_state(
        cdp,
        label="podcast-stream-limits",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const el = document.querySelector('.podcast-player audio');
          const forward = document.querySelector('[aria-label="Forward 30 seconds"]');
          const end = el?.seekable.length ? el.seekable.end(el.seekable.length-1) : 0;
          return {ok: el?.currentTime > 0.1 && !el.paused &&
            el.muted && el.playbackRate === 1.25 && (end >= el.currentTime + 30 || forward?.disabled),
            end, disabled: forward?.disabled, muted:el?.muted, speed:el?.playbackRate};
        })()""",
    )
    await click("Close player")
    expected = [f"{number:032x}" for number in (10, 11)]
    if backend.podcasts.streams != expected or backend.podcasts.progress != [
        {"id": episode_id, "body": {"played": True}} for episode_id in expected
    ]:
        raise RuntimeError(f"Unexpected podcast events: {backend.podcasts.streams} / {backend.podcasts.progress}")
    resumed = await exercise_podcast_resume(cdp, backend, timeout_sec=timeout_sec, screenshot_dir=screenshot_dir)
    if not resumed["ok"]:
        raise RuntimeError(f"Unexpected playback requests after resume: {backend.podcasts.streams}")
    return {
        "resume": resumed,
        "name": "podcast-playback",
        "ok": True,
        "reading": reading,
        "returned": returned,
        "playerSizes": sizes,
        "state": state,
        "preview": preview,
        "scrub": scrub,
        "progressive": progressive,
    }


async def exercise_meeting_end_to_end(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None = None,
) -> dict[str, Any]:
    screenshots: list[str] = []
    import_fixture_dir = tempfile.TemporaryDirectory(prefix="scriber-meeting-browser-smoke-")
    customer_import_path = Path(import_fixture_dir.name) / "Customer interview.webm"
    durable_import_path = Path(import_fixture_dir.name) / "Durable interview.webm"
    customer_import_path.write_bytes(bytes(4096))
    durable_import_path.write_bytes(bytes(8192))
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/meetings"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/meetings",
        expected_text=ROUTE_EXPECTATIONS["/meetings"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )
    await set_file_input_files(
        cdp,
        label="meeting-import-input",
        selector='input[aria-label="Import meeting recording"]',
        files=[customer_import_path],
        timeout_sec=timeout_sec,
    )
    import_dialog = await wait_for_interaction_state(
        cdp,
        label="meeting-import-dialog",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const dialog = document.querySelector('[role="dialog"]');
  return {
    ok: !!dialog && text.includes('Import a meeting recording')
      && text.includes('Customer interview.webm')
      && text.includes('Final transcript setting')
      && text.includes('Speaker names')
      && text.includes('Included'),
    hasDialog: !!dialog,
    text: dialog?.innerText.slice(0, 900) || '',
  };
})()
""",
    )
    await click_visible_button(
        cdp,
        label="Cancel",
        selector='[role="dialog"] button',
        timeout_sec=timeout_sec,
        prefer_last=False,
    )
    await wait_for_interaction_state(
        cdp,
        label="meeting-import-dialog-closed",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: !document.body.innerText.includes('Import a meeting recording') }))()",
    )
    await set_file_input_files(
        cdp,
        label="durable-meeting-import-input",
        selector='input[aria-label="Import meeting recording"]',
        files=[durable_import_path],
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="durable-import-dialog-ready",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: document.body.innerText.includes('Durable interview.webm') }))()",
    )
    await click_visible_button(
        cdp,
        label="Import recording",
        selector='[role="dialog"] button',
        timeout_sec=timeout_sec,
        prefer_last=False,
    )
    durable_import_state = await wait_for_interaction_state(
        cdp,
        label="durable-import-upload-committed",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: document.body.innerText.includes('Upload safely stored'), text: document.querySelector('[role=dialog]')?.innerText.slice(0, 900) || '' }))()",
    )
    await click_visible_button(
        cdp,
        label="Cancel import",
        selector='[role="dialog"] button',
        timeout_sec=timeout_sec,
        prefer_last=False,
    )
    await wait_for_interaction_state(
        cdp,
        label="durable-import-canceled",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: document.body.innerText.includes('Meeting import canceled') || document.body.innerText.includes('Cancel') }))()",
    )
    await wait_for_interaction_state(
        cdp,
        label="durable-import-dialog-closed",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: !document.body.innerText.includes('Import a meeting recording') }))()",
    )
    import_fixture_dir.cleanup()
    prepared = await cdp.evaluate(
        r"""
(() => {
  const title = document.querySelector('#meeting-title');
  const microphone = document.querySelector('#meeting-microphone');
  const render = document.querySelector('#meeting-render');
  if (!title || !microphone || !render) return { ok: false, reason: 'missing start controls' };
  if (microphone.options.length !== 4) {
    return { ok: false, reason: `expected Windows default plus 3 microphones, got ${microphone.options.length}` };
  }
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  valueSetter.call(title, 'Browser smoke product sync');
  title.dispatchEvent(new Event('input', { bubbles: true }));
  const selectSetter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
  selectSetter.call(microphone, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa');
  microphone.dispatchEvent(new Event('change', { bubbles: true }));
  selectSetter.call(render, 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb');
  render.dispatchEvent(new Event('change', { bubbles: true }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not prepared or not prepared.get("ok"):
        raise RuntimeError(f"Could not prepare meeting start: {prepared}")

    async def click_button(label: str) -> dict[str, Any]:
        return await click_visible_button(
            cdp,
            label=label,
            timeout_sec=timeout_sec,
            prefer_last=True,
        )

    async def wait_text(label: str, expected: str) -> dict[str, Any]:
        return await wait_for_interaction_state(
            cdp,
            label=label,
            timeout_sec=timeout_sec,
            expression=f"""
(() => {{
  const text = document.body ? document.body.innerText : '';
  return {{ ok: text.includes({json.dumps(expected)}), route: window.location.pathname, bodyText: text.slice(0, 1200) }};
}})()
""",
        )

    async def wait_button(label: str) -> dict[str, Any]:
        return await wait_for_interaction_state(
            cdp,
            label=f"meeting-button-{label}",
            timeout_sec=timeout_sec,
            expression=f"""
(() => {{
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.textContent || '').trim() === {json.dumps(label)} && !node.disabled);
  return {{ ok: !!button, route: window.location.pathname }};
}})()
""",
        )

    await wait_text("meeting-five-hour-readiness", "Ready for a long meeting")
    await wait_text("meeting-final-stt-five-hour", "Up to 5:00:00")
    await wait_text("meeting-detection-visible", "Zoom")
    await click_button("Dismiss")
    await wait_for_interaction_state(
        cdp,
        label="meeting-detection-dismissed",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: !document.body.innerText.includes('Zoom') }))()",
    )
    await wait_button("Test microphone and playback")
    await click_button("Test microphone and playback")
    await wait_text("meeting-device-test", "Speaker sound played")
    await wait_text("meeting-device-test-signal", "Signal received")
    if screenshot_dir is not None:
        await cdp.evaluate(
            r"""
(() => {
  const heading = document.querySelector('.meetings-new-meeting-scroll h2');
  const scroller = heading?.closest('.overflow-y-auto');
  if (scroller) scroller.scrollTop = 0;
  const appScroller = heading?.closest('[data-app-scroll-container]');
  if (appScroller) appScroller.scrollTop = 0;
  window.scrollTo(0, 0);
  return { ok: !!heading, resetNestedScroller: !!scroller };
})()
""",
            timeout=5,
        )
        await asyncio.sleep(0.15)
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-start-readiness")
        )
        await cdp.evaluate(
            r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.textContent || '').includes('Test microphone and playback'));
  button?.closest('section')?.scrollIntoView({ block: 'center' });
  return { ok: !!button };
})()
""",
            timeout=5,
        )
        await asyncio.sleep(0.15)
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-start-device-test")
        )
    await wait_button("Start meeting")
    await click_button("Start meeting")
    await wait_text("meeting-live-reconnecting", "live text is back")
    await wait_text("meeting-live-recovered", "final transcript will be created from saved audio")
    if screenshot_dir is not None:
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-live-recovered")
        )

    # At any scroll position only one set of controls should be on screen.
    # Switch tabs without reloading: this also exercises shared query ownership.
    inline_controls = r"""
(() => {
  const scroller = document.querySelector('[data-app-scroll-container]');
  if (scroller) scroller.scrollTop = scroller.scrollHeight;
  const visible = (name) => {
    const button = document.querySelector('[data-testid="meeting-detail-' + name + '"]');
    if (!button) return false;
    const rect = button.getBoundingClientRect();
    return button.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
  };
  return {
    ok: visible('stop') && visible('pause') && !document.querySelector('[data-testid="active-meeting-pill"]'),
    scrollTop: scroller?.scrollTop,
    pause: visible('pause'),
    stop: visible('stop'),
  };
})()
"""
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 520, "mobile": False, "deviceScaleFactor": 1},
    )
    try:
        scrolled_controls = await wait_for_interaction_state(
            cdp,
            label="meeting-scrolled-controls",
            timeout_sec=timeout_sec,
            expression=inline_controls,
        )
        if scrolled_controls["scrollTop"] < 100:
            raise RuntimeError(f"Mobile meeting controls were not exercised after a scroll: {scrolled_controls}")
        if screenshot_dir is not None:
            screenshots.append(
                await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-mobile-sticky")
            )
    finally:
        await cdp.call("Emulation.clearDeviceMetricsOverride", {}, timeout=5)
    await click_visible_target(
        cdp, label="meeting-go-to-file", selector='aside a[href="/file"]', timeout_sec=timeout_sec
    )
    compact_controls = await wait_for_interaction_state(
        cdp,
        label="meeting-compact-controls",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const bar = document.querySelector('[data-testid="active-meeting-pill"]');
  const stop = bar?.querySelector('[data-testid="active-meeting-stop"]');
  const pause = bar?.querySelector('[data-testid="active-meeting-pause"]');
  return {
    ok: location.pathname === '/file' && bar?.dataset.state === 'recording' && !!stop && !!pause
      && !document.querySelector('[data-testid="meeting-detail-stop"]'),
    active: bar?.dataset.state,
  };
})()
""",
    )
    if screenshot_dir is not None:
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-compact-controls")
        )
    await click_visible_target(
        cdp,
        label="meeting-back-to-workspace",
        selector='[data-testid="active-meeting-pill"] button[aria-label^="Open active meeting"]',
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp, label="meeting-restored-controls", timeout_sec=timeout_sec, expression=inline_controls
    )
    await cdp.evaluate("document.querySelector('[data-app-scroll-container]').scrollTop = 0", timeout=5)

    await click_button("All meetings")
    await wait_button("Return to recording")
    await exercise_meeting_signal(cdp, backend, timeout_sec)
    if screenshot_dir is not None:
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-recording-overview")
        )
    await click_button("Return to recording")
    await wait_button("Pause")

    assert backend.meeting is not None
    backend.meeting["state"] = "interrupted"
    backend.meeting["errorCode"] = "process_interrupted"
    backend.meeting["errorMessage"] = "Scriber stopped before the meeting workflow completed."
    disconnected_sockets = await backend.disconnect_websockets()
    await wait_text("meeting-backend-restart-interrupted", "Resume capture")
    reconnected_after_crash = any(ws not in disconnected_sockets for ws in backend.websockets)
    if screenshot_dir is not None:
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-backend-restart-interrupted")
        )
    await click_button("Resume capture")
    await wait_button("Pause")

    await wait_button("Pause")
    await click_button("Pause")
    await wait_button("Resume")
    await click_button("Resume")
    await wait_button("Pause")
    await click_button("Stop")
    await wait_text("meeting-finalized", "We decided to launch the meeting workspace on Friday.")
    await wait_for_interaction_state(
        cdp,
        label="meeting-collapsed-speakers",
        timeout_sec=timeout_sec,
        expression=r"""(() => {
          const panel = document.querySelector('[data-testid="meeting-speaker-assignments"]');
          return {ok: !!panel && !panel.open && !panel.querySelector('[data-speaker-assignment-id]')};
        })()""",
    )
    playback_route = await wait_for_interaction_state(
        cdp,
        label="meeting-full-mix-playback-route",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const audio = document.querySelector('audio');
  const pathname = audio ? new URL(audio.src, window.location.href).pathname : '';
  const trackControls = document.querySelector('[aria-label="Playback track controls"]');
  return {
    ok: !!audio
      && /^\/api\/meetings\/[^/]+\/audio$/.test(pathname)
      && !pathname.endsWith('/audio/microphone')
      && !pathname.endsWith('/audio/system')
      && !trackControls,
    pathname,
    hasTrackControls: !!trackControls,
  };
})()
""",
    )
    audio_playback = await cdp.evaluate(
        r"""
(async () => {
  const audio = document.querySelector('audio');
  if (!audio) return { ok: false, reason: 'missing meeting audio player' };
  try {
    if (audio.readyState < 2) {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('audio load timeout')), 3000);
        audio.addEventListener('canplay', () => { clearTimeout(timer); resolve(); }, { once: true });
        audio.load();
      });
    }
    await audio.play();
    await new Promise((resolve) => {
      const started = performance.now();
      const poll = () => {
        if (audio.currentTime > 0.02 || performance.now() - started > 3000) resolve();
        else setTimeout(poll, 50);
      };
      poll();
    });
    const advanced = audio.currentTime > 0.02;
    audio.pause();
    const state = {
      ok: audio.duration > 0 && advanced && !audio.error,
      readyState: audio.readyState,
      duration: audio.duration,
      advanced,
    };
    return state;
  } catch (error) {
    return { ok: false, reason: String(error) };
  }
})()
""",
        timeout=5,
        user_gesture=True,
    )
    if not audio_playback or not audio_playback.get("ok"):
        raise RuntimeError(f"Meeting audio playback failed: {audio_playback}")

    await click_button("Overview")
    await wait_text("meeting-analysis-available", "Create meeting brief")
    await click_button("Create meeting brief")
    await wait_text("meeting-analysis-ready", "The team approved a Friday launch.")
    import_inbox_state = await cdp.evaluate(
        r"""
(() => {
  const body = document.body?.innerText || '';
  const hasError = body.includes('Imports could not be loaded.');
  const inbox = document.querySelector('[data-testid="meeting-import-inbox"]');
  const hasInbox = !!inbox && inbox.innerText.includes('Durable interview') && inbox.innerText.includes('Canceled');
  const falseResume = !!inbox?.innerText.includes('Continues after you restart Scriber');
  return { ok: hasInbox && !hasError && !falseResume, hasInbox, hasError, falseResume };
})()
""",
        timeout=5,
    )
    if not import_inbox_state or not import_inbox_state.get("ok"):
        raise RuntimeError(f"Meeting import inbox did not recover: {import_inbox_state}")
    if screenshot_dir is not None:
        screenshots.append(
            await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-overview-analysis")
        )

    await click_button("Action items")
    await click_visible_target(
        cdp,
        label="meeting-complete-action-item",
        selector='button[aria-label="Complete action item"]',
        timeout_sec=timeout_sec,
    )
    action_deadline = time.monotonic() + timeout_sec
    while time.monotonic() < action_deadline and "action-item" not in backend.meeting_requests:
        await asyncio.sleep(0.1)
    if "action-item" not in backend.meeting_requests:
        raise RuntimeError(f"Action item edit did not reach backend: {backend.meeting_requests}")

    await click_button("Transcript")
    search_prepared = await cdp.evaluate(
        r"""
(() => {
  const input = document.querySelector('input[aria-label="Search this meeting transcript"]');
  if (!input) return { ok: false, reason: 'missing transcript search input' };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, 'Customer approval');
  input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: 'Customer approval' }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not search_prepared or not search_prepared.get("ok"):
        raise RuntimeError(f"Could not search the meeting transcript: {search_prepared}")
    transcript_search = await wait_for_interaction_state(
        cdp,
        label="meeting-transcript-search",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body?.innerText || '';
  const marks = Array.from(document.querySelectorAll('mark')).map((node) => node.textContent || '');
  const target = document.querySelector('button[aria-label="Play transcript segment from 0:05 to 0:08"]');
  return {
    ok: text.includes('1 of 2 parts')
      && text.includes('Customer approval remains open before release.')
      && !text.includes('We decided to launch the meeting workspace on Friday.')
      && marks.some((value) => value.toLowerCase().includes('customer approval'))
      && !!target,
    marks,
    targetTitle: target?.getAttribute('title') || ''
  };
})()
""",
    )
    await click_visible_target(
        cdp,
        label="meeting-timestamped-transcript-result",
        selector='button[aria-label="Play transcript segment from 0:05 to 0:08"]',
        timeout_sec=timeout_sec,
    )
    transcript_seek = await wait_for_interaction_state(
        cdp,
        label="meeting-transcript-seek",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const audio = document.querySelector('audio');
  return {
    ok: !!audio && audio.currentTime >= 4.9 && audio.currentTime < 6.5 && !audio.error,
    currentTime: audio?.currentTime || 0,
    source: audio?.getAttribute('src') || '',
    paused: audio?.paused
  };
})()
""",
    )
    speaker_focus_clicked = await click_visible_target(
        cdp,
        label="meeting-transcript-speaker-assignment",
        selector='button[data-speaker-id="speaker-smoke-2"]',
        timeout_sec=timeout_sec,
    )
    speaker_assignment_focus = await wait_for_interaction_state(
        cdp,
        label="meeting-transcript-speaker-assignment-focus",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const row = document.querySelector('[data-speaker-assignment-id="speaker-smoke-2"]');
  const trigger = row?.querySelector('[data-speaker-assignment-trigger]');
  const panel = row?.closest('details');
  return {
    ok: !!row && !!trigger && panel?.open === true && document.activeElement === trigger,
    panelOpen: panel?.open === true,
    triggerFocused: document.activeElement === trigger,
    focused: document.activeElement?.outerHTML.slice(0, 200), trigger: trigger?.outerHTML.slice(0, 300),
  };
})()
""",
    )
    speaker_sample_clicked = await click_visible_target(
        cdp,
        label="meeting-speaker-full-mix-sample",
        selector='[data-speaker-assignment-id="speaker-smoke-2"] button',
        timeout_sec=timeout_sec,
        text="Play sample",
        exact_text=True,
    )
    speaker_sample_playback = await wait_for_interaction_state(
        cdp,
        label="meeting-speaker-full-mix-sample-playback",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const audio = document.querySelector('audio');
  const pathname = audio ? new URL(audio.src, window.location.href).pathname : '';
  return {
    ok: !!audio
      && /^\/api\/meetings\/[^/]+\/audio$/.test(pathname)
      && audio.currentTime >= 3.8
      && audio.currentTime < 5.5
      && !audio.error,
    pathname,
    currentTime: audio?.currentTime || 0,
  };
})()
""",
    )
    sample_button = '[data-speaker-assignment-id="speaker-smoke-2"] button[data-playing]'
    await click_visible_target(
        cdp,
        label="stop-meeting-sample",
        selector=sample_button,
        text="Stop sample",
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="sample-paused",
        timeout_sec=timeout_sec,
        expression="({ok:document.querySelector('audio')?.paused && !document.querySelector('button[data-playing=true]')})",
    )
    await click_visible_target(
        cdp,
        label="replay-meeting-sample",
        selector=sample_button,
        text="Play sample",
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="sample-restarted",
        timeout_sec=timeout_sec,
        expression="({ok:!document.querySelector('audio')?.paused && !!document.querySelector('button[data-playing=true]')})",
    )
    await cdp.evaluate("document.querySelector('.meeting-playback .audio-track input').focus()")
    await press_key(cdp, "ArrowLeft", 37)
    manual = await wait_for_interaction_state(
        cdp,
        label="manual-playback-clears-sample-boundary",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const mix=document.querySelector('audio');
          const active=!!document.querySelector('button[data-playing=true]');
          return {ok:!active && !mix.paused && !mix.seeking, active, paused:mix.paused, at:mix.currentTime};
        })()""",
    )
    await click_visible_target(
        cdp,
        label="speaker-sample-list",
        selector="[data-testid='meeting-speaker-toggle']",
        timeout_sec=timeout_sec,
    )
    await click_visible_target(
        cdp,
        label="saved-profile-sample",
        selector="button[data-playing]",
        text="Saved sample",
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="saved-profile-exclusive",
        timeout_sec=timeout_sec,
        expression="({ok:document.querySelector('audio')?.paused && !!document.querySelector('button[data-playing=true]')})",
    )
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-samples", reset_scroll=False)
    await click_visible_target(
        cdp, label="resume-meeting-mix", selector=".meeting-playback .audio-toggle", timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="mix-resumed-without-sample",
        timeout_sec=timeout_sec,
        expression="({ok:!document.querySelector('audio')?.paused && !document.querySelector('button[data-playing=true]')})",
    )
    await click_visible_target(
        cdp, label="pause-meeting-mix", selector=".meeting-playback .audio-toggle", timeout_sec=timeout_sec
    )
    await cdp.evaluate("document.querySelector('.meeting-playback audio').currentTime = 3.5")
    await wait_for_interaction_state(
        cdp,
        label="meeting-bookmark-position",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const button = document.querySelector('[data-testid="meeting-review-bookmark"]');
            return {ok: button?.innerText.includes('0:03'), text: button?.innerText};
        })()""",
    )
    await click_visible_target(
        cdp, label="create-bookmark", selector="[data-testid='meeting-review-bookmark']", timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="meeting-bookmark-stored",
        timeout_sec=timeout_sec,
        expression="""({ok:!!document.querySelector('button[aria-label="Play note at 0:03"]')})""",
    )
    await click_visible_button(
        cdp,
        label="Edit",
        timeout_sec=timeout_sec,
        prefer_last=False,
    )
    edit_prepared = await cdp.evaluate(
        r"""
(() => {
  const textarea = document.querySelector('textarea[aria-label^="Edit transcript for"]');
  if (!textarea) return { ok: false, reason: 'missing transcript correction textarea' };
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
  setter?.call(textarea, 'Customer approval is confirmed before release.');
  textarea.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText' }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not edit_prepared or not edit_prepared.get("ok"):
        raise RuntimeError(f"Could not prepare transcript correction: {edit_prepared}")
    await click_button("Save correction")
    transcript_correction = await wait_for_interaction_state(
        cdp,
        label="meeting-transcript-correction",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body?.innerText || '';
  return {
    ok: text.includes('Customer approval is confirmed before release.')
      && text.includes('Transcript corrected after this brief was generated')
      && text.includes('Edited'),
    hasCorrection: text.includes('Customer approval is confirmed before release.'),
    hasStaleBriefWarning: text.includes('Transcript corrected after this brief was generated'),
    hasEditedBadge: text.includes('Edited')
  };
})()
""",
    )
    await click_button("Undo latest")
    transcript_undo = await wait_for_interaction_state(
        cdp,
        label="meeting-transcript-correction-undo",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body?.innerText || '';
  return {
    ok: text.includes('Customer approval remains open before release.')
      && !text.includes('Customer approval is confirmed before release.'),
    restoredOriginal: text.includes('Customer approval remains open before release.')
  };
})()
""",
    )
    # The source name and the durable voice are deliberately different.
    # Losing focus must never confirm either change.
    local_name = "meeting-speaker-name-speaker-smoke-2"
    profile_writes = backend.meeting_requests.count("speaker-profile-rename")
    local_writes = backend.meeting_requests.count("speaker")
    await click_visible_target(
        cdp, label="edit-local-speaker", selector=f'[data-testid="edit-{local_name}"]', timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="local-name-selected",
        timeout_sec=timeout_sec,
        expression=f"""(() => {{
      const field = document.activeElement;
      return {{ok: field?.dataset.testid === '{local_name}' && field.selectionStart === 0 && field.selectionEnd === field.value.length}};
    }})()""",
    )
    await cdp.call("Input.insertText", {"text": "Project   room"}, timeout=5)
    await press_key(cdp, "Tab", 9)
    await wait_for_interaction_state(
        cdp,
        label="local-name-before-save",
        timeout_sec=timeout_sec,
        expression=f"""(() => {{
      const field = document.querySelector('[data-testid="{local_name}"]');
      return {{ok: field?.value === 'Project   room' && document.activeElement !== field}};
    }})()""",
    )
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-name-edit", reset_scroll=False)
    if backend.meeting_requests.count("speaker") != local_writes:
        raise RuntimeError("Meeting name was saved on blur")
    await click_visible_target(
        cdp, label="save-meeting-only-name", selector=".meeting-name-form button[type=submit]", timeout_sec=timeout_sec
    )
    local_assignment = await wait_for_interaction_state(
        cdp,
        label="speaker-alias-and-voice",
        timeout_sec=timeout_sec,
        expression=f"""(() => {{
      const button = document.querySelector('[data-testid="edit-{local_name}"]');
      const profile = document.querySelector('[data-testid="edit-meeting-voice-name-profile-smoke-b"]');
      const transcript = document.querySelector('button[data-speaker-id="speaker-smoke-2"]');
      return {{ok: button?.innerText.trim() === 'Project room' && profile?.innerText.trim() === 'Grace Hopper'
        && transcript?.innerText.trim() === 'Project room', stableVoice:profile?.innerText.trim() === 'Grace Hopper',
        nameUpdated: transcript?.innerText.trim() === 'Project room', focusReturned:document.activeElement === button}};
    }})()""",
    )
    local_assignment["writes"] = backend.meeting_requests.count("speaker") - local_writes
    local_assignment["profileWrites"] = backend.meeting_requests.count("speaker-profile-rename") - profile_writes

    await click_button("Notes")
    note_changed = await cdp.evaluate(
        r"""
(() => {
  const textarea = document.querySelector('main section textarea[placeholder*="Capture decisions"]');
  if (!textarea) return { ok: false, reason: 'missing meeting notes control' };
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
  valueSetter.call(textarea, 'Customer approval is still required.');
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not note_changed or not note_changed.get("ok"):
        raise RuntimeError(f"Could not edit meeting notes: {note_changed}")
    edit_deadline = time.monotonic() + timeout_sec
    while time.monotonic() < edit_deadline and not {"action-item", "speaker", "note"}.issubset(
        backend.meeting_requests
    ):
        await asyncio.sleep(0.1)
    if not {"action-item", "speaker", "note"}.issubset(backend.meeting_requests):
        state = await cdp.evaluate(
            "({errors: window.__scriberSmoke, notes: [...document.querySelectorAll('[data-testid=meeting-workspace-note]')].map(n => ({value: n.value, visible: !!n.getClientRects().length})), text: document.body.innerText.slice(-2000)})"
        )
        raise RuntimeError(f"Meeting edits did not reach backend: {backend.meeting_requests}; browser={state}")

    await cdp.evaluate("document.querySelector('.meeting-playback audio').currentTime = 0")
    await click_visible_target(
        cdp,
        label="play-meeting-note",
        selector='.meeting-note-list button[aria-label="Play note at 0:03"]',
        timeout_sec=timeout_sec,
    )
    note_playback = await wait_for_interaction_state(
        cdp,
        label="meeting-note-playback",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const mix = document.querySelector('.meeting-playback audio');
          const editor = document.querySelector('[data-testid="meeting-workspace-note"]');
          return {
            ok: !mix.paused && !mix.seeking && mix.currentTime >= 3.48 && mix.currentTime < 4.5
                && editor?.value === 'Customer approval is still required.',
            seconds: mix.currentTime,
            bookmarks: document.querySelectorAll('.meeting-note-list button').length,
          };
        })()""",
    )
    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="meeting-notes", reset_scroll=False)
    await click_visible_target(
        cdp, label="pause-after-note", selector=".meeting-playback .audio-toggle", timeout_sec=timeout_sec
    )
    await click_button("Ask meeting")
    chat_prepared = await cdp.evaluate(
        r"""
(() => {
  const textarea = document.querySelector('textarea[placeholder*="What did we decide"]');
  if (!textarea) return { ok: false, reason: 'missing chat textarea' };
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
  valueSetter.call(textarea, 'When is the launch?');
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not chat_prepared or not chat_prepared.get("ok"):
        raise RuntimeError(f"Could not prepare meeting chat: {chat_prepared}")
    await click_button("Ask meeting")
    await wait_text("meeting-chat-answer", "Friday was selected for launch.")

    await cdp.evaluate(
        r"""
(() => {
  window.__scriberSmokeDownloads = [];
  if (!window.__scriberSmokeOriginalAnchorClick) {
    window.__scriberSmokeOriginalAnchorClick = HTMLAnchorElement.prototype.click;
  }
  HTMLAnchorElement.prototype.click = function () {
    if (this.download) {
      window.__scriberSmokeDownloads.push({ name: String(this.download), href: String(this.href) });
      return;
    }
    return window.__scriberSmokeOriginalAnchorClick.call(this);
  };
  return { ok: true };
})()
""",
        timeout=5,
    )
    for export_index, export_format in enumerate(("JSON", "MD", "PDF", "DOCX"), start=1):
        await click_visible_button(
            cdp,
            label="Save or share",
            selector="button",
            timeout_sec=timeout_sec,
            exact_text=False,
            prefer_last=False,
        )
        await click_visible_target(
            cdp,
            label=f"meeting-export-item-{export_format.lower()}",
            selector=f'[aria-label="Export meeting as {export_format}"]',
            timeout_sec=timeout_sec,
        )
        await wait_for_interaction_state(
            cdp,
            label=f"meeting-export-download-{export_format.lower()}",
            timeout_sec=timeout_sec,
            expression=f"(() => ({{ ok: (window.__scriberSmokeDownloads || []).length >= {export_index} }}))()",
        )
    export_state = await cdp.evaluate(
        r"""
(() => {
  const downloads = Array.from(window.__scriberSmokeDownloads || []);
  if (window.__scriberSmokeOriginalAnchorClick) {
    HTMLAnchorElement.prototype.click = window.__scriberSmokeOriginalAnchorClick;
    delete window.__scriberSmokeOriginalAnchorClick;
  }
  delete window.__scriberSmokeDownloads;
  return {
    ok: downloads.length === 4
      && ['.json', '.md', '.pdf', '.docx'].every((suffix) =>
        downloads.some((item) => item.name.toLowerCase().endsWith(suffix))),
    downloads,
  };
})()
""",
        timeout=5,
    )
    if not export_state or not export_state.get("ok"):
        raise RuntimeError(f"Meeting exports failed: {export_state}")

    await click_visible_button(
        cdp,
        label="Save or share",
        selector="button",
        timeout_sec=timeout_sec,
        exact_text=False,
        prefer_last=False,
    )
    await click_visible_target(
        cdp,
        label="meeting-email-export-item",
        selector='[role="menuitem"]',
        timeout_sec=timeout_sec,
        text="Create email draft",
        exact_text=True,
    )
    await wait_text("meeting-email-preview", "Meeting follow-up: Browser smoke product sync")
    await wait_for_interaction_state(
        cdp,
        label="meeting-email-draft-controls",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const markdown = dialog?.querySelector('input[name="meeting-email-attachment"][value="md"]');
  const compose = Array.from(dialog?.querySelectorAll('button') || [])
    .find((node) => (node.textContent || '').includes('Open email with summary'));
  return {
    ok: !!dialog && !!markdown && !!compose,
    hasDialog: !!dialog,
    inputs: Array.from(dialog?.querySelectorAll('input') || []).map((node) => ({ name: node.name, value: node.value })),
    buttons: Array.from(dialog?.querySelectorAll('button') || []).map((node) => (node.textContent || '').trim()),
    text: (dialog?.innerText || '').slice(0, 1200),
  };
})()
""",
    )
    await click_visible_target(
        cdp,
        label="meeting-email-markdown-attachment",
        selector='[role="dialog"] label',
        timeout_sec=timeout_sec,
        text="Markdown",
        exact_text=True,
    )
    await wait_for_interaction_state(
        cdp,
        label="meeting-email-markdown-selected",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const markdown = dialog?.querySelector('input[name="meeting-email-attachment"][value="md"]');
  const downloadButton = Array.from(dialog?.querySelectorAll('button') || [])
    .find((node) => (node.textContent || '').includes('Save email draft + MD') && !node.disabled);
  return { ok: !!markdown?.checked && !!downloadButton };
})()
""",
    )
    await cdp.evaluate(
        r"""
(() => {
  window.__scriberSmokeEmailDownloads = [];
  if (!window.__scriberSmokeEmailOriginalAnchorClick) {
    window.__scriberSmokeEmailOriginalAnchorClick = HTMLAnchorElement.prototype.click;
  }
  HTMLAnchorElement.prototype.click = function () {
    if (this.download) {
      window.__scriberSmokeEmailDownloads.push({ name: String(this.download), href: String(this.href) });
      return;
    }
    return window.__scriberSmokeEmailOriginalAnchorClick.call(this);
  };
  return { ok: true };
})()
""",
        timeout=5,
    )
    try:
        await click_visible_button(
            cdp,
            label="Save email draft + MD",
            selector='[role="dialog"] button',
            timeout_sec=timeout_sec,
            exact_text=False,
            prefer_last=False,
        )
        email_export_state = await wait_for_interaction_state(
            cdp,
            label="meeting-email-draft-download",
            timeout_sec=timeout_sec,
            expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const downloads = Array.from(window.__scriberSmokeEmailDownloads || []);
  const compose = Array.from(dialog?.querySelectorAll('button') || [])
    .find((node) => (node.textContent || '').includes('Open email with summary'));
  return {
    ok: downloads.length === 1
      && downloads[0].name.toLowerCase().endsWith('.eml'),
    downloads,
    dialogOpen: !!dialog,
    hasComposeAction: !!compose,
    recipientsVisible: (dialog?.textContent || '').includes('morgan@example.com')
      && (dialog?.textContent || '').includes('riley@example.com')
  };
})()
""",
        )
    finally:
        await cdp.evaluate(
            r"""
(() => {
  if (window.__scriberSmokeEmailOriginalAnchorClick) {
    HTMLAnchorElement.prototype.click = window.__scriberSmokeEmailOriginalAnchorClick;
  }
  delete window.__scriberSmokeEmailOriginalAnchorClick;
  delete window.__scriberSmokeEmailDownloads;
  return { ok: true };
})()
""",
            timeout=5,
        )
    if not email_export_state or not email_export_state.get("ok"):
        raise RuntimeError(f"Meeting email draft failed: {email_export_state}")
    if email_export_state.get("dialogOpen"):
        try:
            await click_visible_button(
                cdp,
                label="Close",
                selector='[role="dialog"] button',
                timeout_sec=timeout_sec,
                prefer_last=False,
            )
        except RuntimeError:
            # Browser downloads may close the dialog between the captured
            # download state and the actionability-stability probe.
            already_closed = await cdp.evaluate(
                "(() => ({ ok: !document.querySelector('[role=dialog]') }))()",
                timeout=5,
            )
            if not already_closed or not already_closed.get("ok"):
                raise
    await wait_for_interaction_state(
        cdp,
        label="meeting-email-dialog-closed",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: !document.querySelector('[role=dialog]') }))()",
    )

    delivery_panel = await wait_for_interaction_state(
        cdp,
        label="meeting-delivery-panel",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const summary = Array.from(document.querySelectorAll('summary'))
    .find((node) => (node.textContent || '').includes('Delivery & integrations'));
  const details = summary?.closest('details');
  return { ok: !!summary && !!details, open: !!details?.open };
})()
""",
    )
    if not delivery_panel.get("open"):
        await click_visible_target(
            cdp,
            label="meeting-delivery-panel-toggle",
            selector="summary",
            timeout_sec=timeout_sec,
            text="Delivery & integrations",
            exact_text=False,
        )
    delivery_panel = await wait_for_interaction_state(
        cdp,
        label="meeting-delivery-panel-open",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const summary = Array.from(document.querySelectorAll('summary'))
    .find((node) => (node.textContent || '').includes('Delivery & integrations'));
  const details = summary?.closest('details');
  return { ok: !!details?.open };
})()
""",
    )

    webhook_prepared = await cdp.evaluate(
        r"""
(() => {
  const url = document.querySelector('#meeting-webhook-url');
  const secret = document.querySelector('#meeting-webhook-secret');
  if (!url || !secret) return { ok: false, reason: 'missing webhook controls' };
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  valueSetter.call(url, 'https://automation.example/meeting');
  url.dispatchEvent(new Event('input', { bubbles: true }));
  valueSetter.call(secret, 'smoke-signing-secret');
  secret.dispatchEvent(new Event('input', { bubbles: true }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not webhook_prepared or not webhook_prepared.get("ok"):
        raise RuntimeError(f"Could not prepare meeting webhook: {webhook_prepared}")
    await wait_button("Preview payload")
    await click_button("Preview payload")
    await wait_text("meeting-webhook-preview", "512 B")
    await click_visible_target(
        cdp,
        label="meeting-webhook-confirmation",
        selector="label",
        timeout_sec=timeout_sec,
        text="I reviewed this target and payload.",
        exact_text=True,
    )
    await wait_button("Send webhook")
    await click_button("Send webhook")
    await wait_text("meeting-webhook-delivered", "delivered")

    await click_visible_target(
        cdp,
        label="meeting-delete-control",
        selector='button[aria-label^="Delete "]',
        timeout_sec=timeout_sec,
    )
    await wait_text("meeting-delete-confirmation", "This cannot be undone")
    await click_button("Delete meeting")
    await wait_text("meeting-delete-complete", "Your first meeting will appear here")

    # fmt: off
    expected_requests = ["dismiss-detection", "device-test", "start", "resume", "pause", "resume", "stop", "analyze", "action-item", "speaker-profile-preview", "bookmark", "segment-edit", "segment-undo", "speaker", "note", "chat", "webhook", "delete"]
    # fmt: on
    start_payload_ok = (
        backend.meeting_start_payload.get("microphoneNativeEndpointIdHash") == "a" * 32
        and backend.meeting_start_payload.get("renderNativeEndpointIdHash") == "b" * 32
        and backend.meeting_start_payload.get("liveProvider") == "soniox"
        and backend.meeting_start_payload.get("finalProvider") == "soniox_async"
    )
    ok = (
        backend.meeting_requests == expected_requests
        and backend.meeting_exports == ["json", "md", "pdf", "docx"]
        and backend.meeting_email_exports == ["md"]
        and start_payload_ok
        and bool(scrolled_controls and scrolled_controls.get("ok"))
        and bool(compact_controls and compact_controls.get("ok"))
        and reconnected_after_crash
        and bool(playback_route and playback_route.get("ok"))
        and bool(audio_playback and audio_playback.get("ok"))
        and bool(transcript_search and transcript_search.get("ok"))
        and bool(transcript_seek and transcript_seek.get("ok"))
        and bool(speaker_focus_clicked and speaker_focus_clicked.get("ok"))
        and bool(speaker_assignment_focus and speaker_assignment_focus.get("ok"))
        and local_assignment["writes"] == 1
        and local_assignment["profileWrites"] == 0
        and local_assignment["focusReturned"]
        and bool(speaker_sample_clicked and speaker_sample_clicked.get("ok"))
        and bool(speaker_sample_playback and speaker_sample_playback.get("ok"))
        and bool(transcript_correction and transcript_correction.get("ok"))
        and bool(transcript_undo and transcript_undo.get("ok"))
        and note_playback["bookmarks"] == 1
        and bool(import_dialog and import_dialog.get("ok"))
        and bool(durable_import_state and durable_import_state.get("ok"))
        and bool(import_inbox_state and import_inbox_state.get("ok"))
    )
    return {
        "name": "meeting-end-to-end",
        "ok": ok,
        "requests": list(backend.meeting_requests),
        "exports": list(backend.meeting_exports),
        "emailExports": list(backend.meeting_email_exports),
        "startPayloadOk": start_payload_ok,
        "startPayload": dict(backend.meeting_start_payload),
        "scrolledControls": scrolled_controls,
        "compactControls": compact_controls,
        "backendCrashRecovery": {
            "ok": reconnected_after_crash,
            "disconnectedSocketCount": len(disconnected_sockets),
            "reconnected": reconnected_after_crash,
        },
        "fullMixPlaybackRoute": playback_route,
        "audioPlayback": audio_playback,
        "transcriptSearch": transcript_search,
        "transcriptSeek": transcript_seek,
        "speakerAssignmentFocus": speaker_assignment_focus,
        "localAssignment": local_assignment,
        "speakerSamplePlayback": speaker_sample_playback,
        "manualPlayback": manual,
        "transcriptCorrection": transcript_correction,
        "transcriptUndo": transcript_undo,
        "notePlayback": note_playback,
        "meetingImportDialog": import_dialog,
        "durableMeetingImport": durable_import_state,
        "meetingImportInboxRecovery": import_inbox_state,
        "screenshots": screenshots,
        "exportState": export_state,
        "emailExportState": email_export_state,
    }


async def wait_for_settings_patches(
    backend: FrontendSmokeBackend,
    *,
    label: str,
    timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        patches = list(backend.settings_patches)
        if (
            any(patch.get("summarizationModel") == "gemini-3.5-flash" for patch in patches)
            and any(patch.get("autoSummarize") is True for patch in patches)
            and any(patch.get("language") == "de" for patch in patches)
            and any(patch.get("defaultSttService") == "mistral_async" for patch in patches)
            and any(patch.get("overlayVisualizerStyle") == "energy_wave" for patch in patches)
            and [patch["visualizerBarCount"] for patch in patches if "visualizerBarCount" in patch] == [46]
            and any(patch.get("customVocab") == "Scriber, Gemini 3.5, Quality Loop" for patch in patches)
            and any(
                patch.get("summarizationPrompt") == "Bitte fasse Entscheidungen und offene Risiken knapp zusammen."
                for patch in patches
            )
            and any(
                isinstance(patch.get("apiKeys"), dict) and patch["apiKeys"].get("googleApiKey") == "smoke-gemini-key"
                for patch in patches
            )
            and any(
                isinstance(patch.get("apiKeys"), dict) and patch["apiKeys"].get("openrouter") == "smoke-openrouter-key"
                for patch in patches
            )
        ):
            return {
                "ok": True,
                "patchCount": len(patches),
                "patches": patches,
            }
        await asyncio.sleep(0.25)
    raise RuntimeError(
        f"Timed out waiting for settings patches during {label}. Observed patches: {backend.settings_patches}"
    )


async def fill_settings_textarea(
    cdp: CdpClient,
    *,
    placeholder_includes: str,
    value: str,
    timeout_sec: float,
) -> dict[str, Any]:
    focused = await wait_for_interaction_state(
        cdp,
        label=f"settings-textarea-focus-{placeholder_includes}",
        timeout_sec=timeout_sec,
        expression=f"""
(() => {{
  const needle = {json.dumps(placeholder_includes)};
  const node = Array.from(document.querySelectorAll('textarea'))
    .find((item) => (item.getAttribute('placeholder') || '').includes(needle));
  if (!node) return {{ ok: false, reason: 'missing textarea', needle }};
  node.focus();
  return {{
    ok: document.activeElement === node,
    needle,
    currentValue: node.value || ''
  }};
}})()
""",
    )
    await cdp.call("Input.insertText", {"text": value}, timeout=5)
    blurred = await wait_for_interaction_state(
        cdp,
        label=f"settings-textarea-blur-{placeholder_includes}",
        timeout_sec=timeout_sec,
        expression=f"""
(() => {{
  const needle = {json.dumps(placeholder_includes)};
  const expected = {json.dumps(value)};
  const node = Array.from(document.querySelectorAll('textarea'))
    .find((item) => (item.getAttribute('placeholder') || '').includes(needle));
  if (!node) return {{ ok: false, reason: 'missing textarea', needle }};
  if (node.value !== expected) {{
    return {{ ok: false, reason: 'text not inserted', needle, currentValue: node.value || '' }};
  }}
  node.blur();
  return {{ ok: document.activeElement !== node, needle, value: node.value }};
}})()
""",
    )
    return {"focused": focused, "blurred": blurred}


async def save_settings_credential(
    cdp: CdpClient,
    *,
    credential_id: str,
    value: str,
    timeout_sec: float,
) -> dict[str, Any]:
    credential_json = json.dumps(credential_id)
    value_json = json.dumps(value)
    state = await wait_for_interaction_state(
        cdp,
        label=f"settings-credential-{credential_id}",
        timeout_sec=timeout_sec,
        expression=f"""
(() => {{
  const credentialId = {credential_json};
  const expectedValue = {value_json};
  const marker = `__scriberSmokeCredential${{credentialId.replace(/[^a-z0-9]/gi, '')}}`;
  const dialog = document.querySelector('[role="dialog"]');
  if (!dialog) {{
    const trigger = document.querySelector(`[data-credential-id="${{credentialId}}"]`);
    if (!trigger) return {{ ok: false, reason: 'missing credential trigger', credentialId }};
    trigger.click();
    return {{ ok: false, opening: true, credentialId }};
  }}

  const title = dialog.querySelector('[role="heading"]')?.textContent?.trim()
    || dialog.querySelector('h1,h2,h3')?.textContent?.trim()
    || '';
  if (title !== credentialId) {{
    return {{ ok: false, reason: 'wrong credential dialog', credentialId, title }};
  }}

  const input = dialog.querySelector('input');
  const saveButton = Array.from(dialog.querySelectorAll('button'))
    .find((node) => ['Save', 'Saved'].includes((node.textContent || '').trim()));
  if (!input || !saveButton) {{
    return {{ ok: false, reason: 'missing credential controls', credentialId }};
  }}

  const phase = window[marker] || '';
  if (input.value !== expectedValue) {{
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, expectedValue);
    input.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertText', data: expectedValue }}));
    input.dispatchEvent(new Event('change', {{ bubbles: true }}));
    window[marker] = 'value';
    return {{ ok: false, valueEntered: true, credentialId }};
  }}

  const buttonText = (saveButton.textContent || '').trim();
  if (phase === 'value' && buttonText === 'Save') {{
    saveButton.click();
    window[marker] = 'saving';
    return {{ ok: false, saving: true, credentialId }};
  }}
  return {{
    ok: phase === 'saving' && buttonText === 'Saved',
    credentialId,
    buttonText,
    valueMatches: input.value === expectedValue
  }};
}})()
""",
    )
    await cdp.evaluate(
        r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const closeButton = Array.from(dialog?.querySelectorAll('button') || [])
    .find((node) => (node.textContent || '').trim() === 'Close');
  closeButton?.click();
  return { ok: !!closeButton };
})()
""",
        timeout=5,
    )
    await wait_for_interaction_state(
        cdp,
        label=f"settings-credential-close-{credential_id}",
        timeout_sec=timeout_sec,
        expression="(() => ({ ok: !document.querySelector('[role=\"dialog\"]') }))()",
    )
    return state


async def wait_for_favorite_mic_patch(
    backend: FrontendSmokeBackend,
    *,
    expected_device_id: str,
    timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        patches = list(backend.settings_patches)
        if any(patch.get("favoriteMic") == expected_device_id for patch in patches):
            return {
                "ok": True,
                "expectedDeviceId": expected_device_id,
                "patchCount": len(patches),
                "patches": patches,
            }
        await asyncio.sleep(0.25)
    raise RuntimeError(
        "Timed out waiting for favorite microphone setting patch. "
        f"Expected {expected_device_id}; observed patches: {backend.settings_patches}"
    )


async def exercise_settings_help_links(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    expected_links = (
        ("OpenAI", "OpenAI keys", "https://platform.openai.com/api-keys"),
        ("Deepgram", "Deepgram console", "https://console.deepgram.com/"),
        ("AssemblyAI", "AssemblyAI dashboard", "https://www.assemblyai.com/dashboard"),
        ("Gemini", "Google AI Studio", "https://aistudio.google.com/app/apikey"),
        ("OpenRouter", "OpenRouter keys", "https://openrouter.ai/settings/keys"),
        ("Google Cloud", "Google Cloud credentials", "https://console.cloud.google.com/apis/credentials"),
        ("Soniox", "Soniox console", "https://console.soniox.com/"),
        ("Smallest AI", "Smallest AI console", "https://app.smallest.ai/"),
        ("Mistral", "Mistral API keys", "https://console.mistral.ai/api-keys"),
        (
            "Azure",
            "Azure MAI Speech resource",
            "https://portal.azure.com/#create/Microsoft.CognitiveServicesSpeechServices",
        ),
        ("Gladia", "Gladia API keys", "https://app.gladia.io/api-keys"),
        ("Groq", "Groq API keys", "https://console.groq.com/keys"),
        ("Speechmatics", "Speechmatics portal", "https://portal.speechmatics.com/"),
    )
    results: list[dict[str, Any]] = []
    for credential_id, title, href in expected_links:
        state = await wait_for_interaction_state(
            cdp,
            label=f"settings-help-link-{credential_id}",
            timeout_sec=timeout_sec,
            expression=f"""
(() => {{
  const credentialId = {json.dumps(credential_id)};
  const expectedTitle = {json.dumps(title)};
  const expectedHref = {json.dumps(href)};
  const dialog = document.querySelector('[role="dialog"]');
  if (!dialog) {{
    const trigger = document.querySelector(`[data-credential-id="${{credentialId}}"]`);
    if (!trigger) return {{ ok: false, reason: 'missing credential trigger', credentialId }};
    trigger.click();
    return {{ ok: false, opening: true, credentialId }};
  }}
  const link = Array.from(dialog.querySelectorAll('a[target="_blank"]'))
    .find((node) => (node.getAttribute('title') || '') === expectedTitle);
  return {{
    ok: !!link && link.href === expectedHref,
    credentialId,
    expectedTitle,
    expectedHref,
    actualHref: link?.href || '',
    availableTitles: Array.from(dialog.querySelectorAll('a')).map((node) => node.getAttribute('title') || '')
  }};
}})()
""",
        )
        results.append(state)
        await cdp.evaluate(
            r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const closeButton = Array.from(dialog?.querySelectorAll('button') || [])
    .find((node) => (node.textContent || '').trim() === 'Close');
  closeButton?.click();
  return { ok: !!closeButton };
})()
""",
            timeout=5,
        )
        await wait_for_interaction_state(
            cdp,
            label=f"settings-help-link-close-{credential_id}",
            timeout_sec=timeout_sec,
            expression="(() => ({ ok: !document.querySelector('[role=\"dialog\"]') }))()",
        )
    return {
        "name": "settings-help-links",
        "ok": True,
        "checkedCount": len(results),
        "results": results,
    }


async def exercise_settings_favorite_mic(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    await click_visible_target(
        cdp, label="Choose microphone", selector='button[aria-label="Select input device"]', timeout_sec=timeout_sec
    )
    await click_visible_target(
        cdp,
        label="Favorite USB microphone",
        timeout_sec=timeout_sec,
        selector='input[aria-label="Set USB Smoke Microphone as favorite"] + label',
    )
    state = await wait_for_interaction_state(
        cdp,
        label="settings-favorite-mic",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const remove = document.querySelector('input[aria-label="Remove USB Smoke Microphone from favorites"]');
  const status = document.querySelector('.settings-favorite');
  const text = document.body?.innerText || '';
  return {
    ok: remove?.checked && !!status && text.includes('Favorite set'),
    hasRemoveFavoriteInput: !!remove,
    hasFavoriteToast: text.includes('Favorite set'),
    hasFavoriteStatus: !!status
  };
})()
""",
    )
    patch = await wait_for_favorite_mic_patch(
        backend,
        expected_device_id="usb-smoke-mic",
        timeout_sec=timeout_sec,
    )
    return {"name": "settings-favorite-mic", "ok": True, "state": state, "patch": patch}


async def exercise_meeting_settings(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    async def choose(label: str, option: str) -> None:
        await click_visible_target(
            cdp,
            label=label,
            selector=f'button[aria-label="{label}"]',
            timeout_sec=timeout_sec,
        )
        await click_visible_target(
            cdp, label=option, selector='[role="option"]', text=option, exact_text=False, timeout_sec=timeout_sec
        )

    await choose("Final meeting transcription model", "AssemblyAI")
    await choose("Meeting summary model", "OpenRouter · Gemini 3.8 Flash")
    for label in (
        "Keep meeting live sentences together across short pauses",
        "Clean up meeting audio",
        "Automatically analyze completed meetings",
    ):
        await click_visible_target(
            cdp,
            label=label,
            selector=f'[role="switch"][aria-label="{label}"][aria-checked=true]',
            timeout_sec=timeout_sec,
        )
    await choose("Default meeting audio retention", "30 days")
    state = await wait_for_interaction_state(
        cdp,
        label="meeting-settings",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const section = document.querySelector('#settings-meetings');
  if (!section) return { ok: false, reason: 'missing meeting settings section' };
  const finalTrigger = section.querySelector('button[aria-label="Final meeting transcription model"]');
  const analysisTrigger = section.querySelector('button[aria-label="Meeting summary model"]');
  const retentionTrigger = section.querySelector('button[aria-label="Default meeting audio retention"]');
  const smartTurn = section.querySelector('[role="switch"][aria-label="Keep meeting live sentences together across short pauses"]');
  const aec = section.querySelector('[role="switch"][aria-label="Clean up meeting audio"]');
  const autoAnalyze = section.querySelector('[role="switch"][aria-label="Automatically analyze completed meetings"]');
  if (!finalTrigger || !analysisTrigger || !retentionTrigger || !smartTurn || !aec || !autoAnalyze) {
    return { ok: false, reason: 'missing meeting pipeline control' };
  }

  const text = section.textContent || '';
  return {
    ok: (finalTrigger.textContent || '').includes('AssemblyAI')
      && (analysisTrigger.textContent || '').includes('OpenRouter · Gemini 3.8 Flash')
      && (retentionTrigger.textContent || '').includes('30 days')
      && smartTurn.getAttribute('aria-checked') === 'false'
      && aec.getAttribute('aria-checked') === 'false'
      && autoAnalyze.getAttribute('aria-checked') === 'false'
      && text.includes('Includes speaker names and exact timing.')
      && text.includes('Local speaker separation')
      && text.includes('Protected every 30 seconds.'),
    finalModel: finalTrigger.textContent,
    analysisModel: analysisTrigger.textContent,
    retention: retentionTrigger.textContent,
    smartTurn: smartTurn.getAttribute('aria-checked'),
    aec: aec.getAttribute('aria-checked'),
    autoAnalyze: autoAnalyze.getAttribute('aria-checked')
  };
})()
""",
    )
    deadline = time.monotonic() + timeout_sec
    required = {
        "meetingFinalProvider": "assemblyai",
        "meetingAnalysisModel": "google/gemini-3.8-flash",
        "meetingSmartTurnEnabled": False,
        "meetingAecEnabled": False,
        "meetingAutoAnalyze": False,
        "meetingAudioRetentionDays": 30,
    }
    while time.monotonic() < deadline:
        merged: dict[str, Any] = {}
        for patch in backend.settings_patches:
            merged.update(patch)
        if all(merged.get(key) == value for key, value in required.items()):
            return {"name": "meeting-settings", "ok": True, "state": state, "saved": required}
        await asyncio.sleep(0.05)
    raise RuntimeError(f"Meeting settings did not persist all selections. Observed patches: {backend.settings_patches}")


async def exercise_meeting_identity_settings(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    state = await wait_for_interaction_state(
        cdp,
        label="meeting-identity-settings",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const section = document.querySelector('#settings-meetings');
  if (!section) return { ok: false, reason: 'missing meeting settings section' };
  const text = section.textContent || '';
  const stage = Number(window.__scriberMeetingIdentityStage || 0);
  const setNativeValue = (node, value) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(node, value);
    node.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
    node.dispatchEvent(new Event('change', { bubbles: true }));
  };
  if (stage === 0) {
    const addVoice = Array.from(section.querySelectorAll('button'))
      .find((node) => (node.textContent || '').trim() === 'Add voice');
    if (!addVoice || addVoice.disabled) return { ok: false, waiting: 'add-voice' };
    addVoice.scrollIntoView({ block: 'center' });
    addVoice.click();
    window.__scriberMeetingIdentityStage = 1;
    return { ok: false, waiting: 'voice-enrollment-dialog' };
  }
  if (stage === 1) {
    const dialog = Array.from(document.querySelectorAll('[role="dialog"]'))
      .find((node) => (node.textContent || '').includes('Teach Scriber a voice'));
    const input = dialog?.querySelector('#voice-enrollment-name');
    if (!dialog || !input) return { ok: false, waiting: 'voice-enrollment-name' };
    setNativeValue(input, 'Katherine Johnson');
    window.__scriberMeetingIdentityStage = 2;
    return { ok: false, waiting: 'voice-enrollment-name-state' };
  }
  if (stage === 2) {
    const dialog = Array.from(document.querySelectorAll('[role="dialog"]'))
      .find((node) => (node.textContent || '').includes('Teach Scriber a voice'));
    const record = Array.from(dialog?.querySelectorAll('button') || [])
      .find((node) => (node.textContent || '').includes('Record 8-second sample'));
    if (!dialog || !record || record.disabled) return { ok: false, waiting: 'voice-enrollment-record' };
    record.click();
    window.__scriberMeetingIdentityStage = 3;
    return { ok: false, waiting: 'voice-enrollment-result' };
  }
  if (stage === 3) {
    const dialog = Array.from(document.querySelectorAll('[role="dialog"]'))
      .find((node) => (node.textContent || '').includes('Katherine Johnson is ready'));
    const done = Array.from(dialog?.querySelectorAll('button') || [])
      .find((node) => (node.textContent || '').trim() === 'Done');
    if (!dialog || !done) return { ok: false, waiting: 'voice-enrollment-success' };
    done.click();
    window.__scriberMeetingIdentityStage = 4;
    return { ok: false, waiting: 'enrolled-profile-list' };
  }
  if (stage === 4) {
    if (!text.includes('Katherine Johnson')) return { ok: false, waiting: 'enrolled-profile' };
    const play = section.querySelector('button[aria-label="Play voice sample for Katherine Johnson"]');
    if (!play) return { ok: false, waiting: 'speaker-profile-preview-control' };
    play.click();
    const profile = Array.from(section.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Speaker a1b2c3'));
    if (!profile) return { ok: false, waiting: 'anonymous-profile' };
    profile.scrollIntoView({ block: 'center' });
    profile.click();
    window.__scriberMeetingIdentityStage = 5;
    return { ok: false, waiting: 'profile-editor' };
  }
  if (stage === 5) {
    const input = section.querySelector('[data-testid="meeting-voice-name-profile-smoke-a"]');
    const save = input?.closest('form')?.querySelector('button[type="submit"]');
    if (!input || !save) return { ok: false, waiting: 'profile-editor-controls' };
    if (input.value !== 'Ada Lovelace') {
      setNativeValue(input, 'Ada Lovelace');
      return {ok:false,waiting:'profile-draft'};
    }
    if (save.disabled) return {ok:false,waiting:'profile-ready'};
    save.click();
    window.__scriberMeetingIdentityStage = 6;
    return { ok: false, waiting: 'profile-rename' };
  }
  if (stage === 6) {
    if (!text.includes('Ada Lovelace')) return { ok: false, waiting: 'renamed-profile' };
    const remove = section.querySelector('button[aria-label="Delete saved speaker Grace Hopper"]');
    if (!remove) return { ok: false, waiting: 'profile-delete-control' };
    remove.click();
    window.__scriberMeetingIdentityStage = 7;
    return { ok: false, waiting: 'profile-delete' };
  }
  if (stage === 7) {
    const dialog = document.querySelector('[role="alertdialog"]');
    const confirm = Array.from(dialog?.querySelectorAll('button') || [])
      .find((node) => (node.textContent || '').trim() === 'Delete speaker');
    if (!dialog || !confirm) return { ok: false, waiting: 'profile-delete-confirmation' };
    confirm.click();
    window.__scriberMeetingIdentityStage = 8;
    return { ok: false, waiting: 'profile-delete-request' };
  }
  if (stage === 8) {
    if (text.includes('Grace Hopper')) return { ok: false, waiting: 'deleted-profile-disappear' };
    const connect = Array.from(section.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Connect Outlook'));
    if (!connect || connect.disabled) return { ok: false, waiting: 'outlook-connect' };
    connect.scrollIntoView({ block: 'center' });
    connect.click();
    window.__scriberMeetingIdentityStage = 9;
    return { ok: false, waiting: 'outlook-connected' };
  }
  if (stage === 9) {
    if (!text.includes('Outlook is connected')) return { ok: false, waiting: 'connected-status' };
    const sync = Array.from(section.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Sync now'));
    if (!sync) return { ok: false, waiting: 'outlook-sync' };
    sync.click();
    window.__scriberMeetingIdentityStage = 10;
    return { ok: false, waiting: 'outlook-event' };
  }
  if (stage === 10) {
    if (!text.includes('Architecture review')) return { ok: false, waiting: 'synced-event' };
    const disconnect = Array.from(section.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Disconnect Outlook'));
    if (!disconnect) return { ok: false, waiting: 'outlook-disconnect' };
    disconnect.click();
    window.__scriberMeetingIdentityStage = 11;
    return { ok: false, waiting: 'outlook-disconnect-confirmation' };
  }
  if (stage === 11) {
    const dialog = Array.from(document.querySelectorAll('[role="alertdialog"]'))
      .find((node) => (node.textContent || '').includes('Disconnect Outlook?'));
    const confirm = Array.from(dialog?.querySelectorAll('button') || [])
      .find((node) => (node.textContent || '').trim() === 'Disconnect Outlook');
    if (!dialog || !confirm || confirm.disabled) {
      return { ok: false, waiting: 'outlook-disconnect-confirmation' };
    }
    confirm.click();
    window.__scriberMeetingIdentityStage = 12;
    return { ok: false, waiting: 'outlook-disconnected' };
  }
  return {
    ok: text.includes('Ada Lovelace')
      && text.includes('Katherine Johnson')
      && !text.includes('Grace Hopper')
      && text.includes('Outlook is ready to connect')
      && text.includes('2 saved speakers'),
    hasNamedProfile: text.includes('Ada Lovelace'),
    hasEnrolledProfile: text.includes('Katherine Johnson'),
    profileCount: text.includes('2 saved speakers'),
    outlookDisconnected: text.includes('Outlook is ready to connect')
  };
})()
""",
    )
    required_requests = {
        "speaker-profile-enroll",
        "speaker-profile-preview",
        "speaker-profile-rename",
        "speaker-profile-delete",
        "outlook-connect",
        "outlook-sync",
        "outlook-disconnect",
    }
    missing = required_requests.difference(backend.meeting_requests)
    if missing:
        raise RuntimeError(f"Meeting identity Settings requests missing: {sorted(missing)}")
    return {
        "name": "meeting-identity-settings",
        "ok": True,
        "state": state,
        "requests": sorted(required_requests),
    }


async def exercise_live_mic_auto_stop_settings(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    controls = r"""
  const label = Array.from(document.querySelectorAll('label')).find(node => node.textContent.trim() === 'Stop after silence');
  const toggle = label && document.getElementById(label.htmlFor);
  const secondsLabel = Array.from(document.querySelectorAll('label')).find(node => node.textContent.trim() === 'Silence duration');
  const seconds = secondsLabel && document.getElementById(secondsLabel.htmlFor);
"""
    initial = await wait_for_interaction_state(
        cdp,
        label="live-mic-auto-stop-defaults",
        timeout_sec=timeout_sec,
        expression="(() => {"
        + controls
        + """
  return { ok: !!toggle && !!seconds && toggle.getAttribute('aria-checked') === 'false'
    && seconds.disabled && seconds.value === '5' && seconds.options.length === 10 };
})()
""",
    )
    await cdp.evaluate("(() => {" + controls + "toggle.click(); return true; })()")
    await wait_for_interaction_state(
        cdp,
        label="live-mic-auto-stop-enabled",
        timeout_sec=timeout_sec,
        expression="(() => {"
        + controls
        + "return { ok: !toggle.disabled && !seconds.disabled && toggle.getAttribute('aria-checked') === 'true' }; })()",
    )
    await cdp.evaluate(
        "(() => {"
        + controls
        + """
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(seconds, '10');
  seconds.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
})()
"""
    )
    selected = await wait_for_interaction_state(
        cdp,
        label="live-mic-auto-stop-silence-duration",
        timeout_sec=timeout_sec,
        expression="(() => {"
        + controls
        + "return { ok: seconds.value === '10' && !seconds.disabled, value: seconds.value }; })()",
    )
    if (
        backend.settings.get("micAutoStopEnabled") is not True
        or backend.settings.get("micAutoStopSilenceSeconds") != 10
    ):
        raise RuntimeError("Live Mic automatic stop settings were not persisted by the browser.")
    screenshot = None
    if screenshot_dir is not None:
        await cdp.evaluate(
            "(() => {" + controls + "label.scrollIntoView({ block: 'center', behavior: 'instant' }); return true; })()"
        )
        await asyncio.sleep(0.3)
        screenshot = await capture_page_screenshot(
            cdp, output_dir=screenshot_dir, label="live-mic-auto-stop-settings", reset_scroll=False
        )
    return {
        "name": "live-mic-auto-stop-settings",
        "ok": True,
        "initial": initial,
        "selected": selected,
        "screenshot": screenshot,
    }


async def exercise_live_mic_consecutive_recordings(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    original_state = dict(backend.live_mic_state)
    backend.live_mic_controls.clear()
    backend.live_mic_state.update(
        sessionId="smoke-previous-mic",
        recordingState="finalizing",
        status="Transcribing...",
        transcribing=True,
        backgroundProcessing=True,
    )
    await backend.broadcast_event(backend.live_mic_state)
    await wait_for_interaction_state(
        cdp,
        label="live-mic-can-restart",
        timeout_sec=timeout_sec,
        expression="(() => { const button = document.getElementById('live-mic-toggle-button'); return { ok: button?.getAttribute('aria-label') === 'Start next recording' && !button.disabled }; })()",
    )
    await cdp.evaluate("document.getElementById('live-mic-toggle-button').click()")
    queued = await wait_for_interaction_state(
        cdp,
        label="live-mic-start-queued",
        timeout_sec=timeout_sec,
        expression="(() => { const button = document.getElementById('live-mic-toggle-button'); return { ok: button?.getAttribute('aria-label') === 'Cancel next recording' && !button.disabled && document.body.innerText.includes('Starts as soon as the microphone is ready') }; })()",
    )
    screenshot = None
    if screenshot_dir is not None:
        screenshot = await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="live-mic-next-recording")
    await cdp.evaluate("document.getElementById('live-mic-toggle-button').click()")
    await wait_for_interaction_state(
        cdp,
        label="live-mic-start-canceled",
        timeout_sec=timeout_sec,
        expression="(() => { const button = document.getElementById('live-mic-toggle-button'); return { ok: button?.getAttribute('aria-label') === 'Start next recording' && !button.disabled }; })()",
    )
    if backend.live_mic_controls != ["start", "stop"] or backend.live_mic_state["micStartPending"]:
        raise RuntimeError("Live Mic queued start did not expose a working cancellation.")
    await backend.broadcast_event(
        {"apiVersion": "1", "type": "session_started", "sessionId": "smoke-next-mic", "session": {}}
    )
    backend.live_mic_state.update(
        sessionId="smoke-next-mic",
        recordingState="recording",
        listening=True,
        status="Listening",
        transcribing=False,
        micStartPending=False,
    )
    await backend.broadcast_event(backend.live_mic_state)
    await backend.broadcast_event(
        {
            "apiVersion": "1",
            "type": "transcript",
            "sessionId": "smoke-next-mic",
            "isFinal": True,
            "text": "The next dictation stays visible.",
        }
    )
    await backend.broadcast_event(
        {
            "apiVersion": "1",
            "type": "session_finished",
            "sessionId": "smoke-previous-mic",
            "session": {"content": "Previous dictation."},
        }
    )
    overlapping = await wait_for_interaction_state(
        cdp,
        label="live-mic-late-finalizer",
        timeout_sec=timeout_sec,
        expression="(() => { const button = document.getElementById('live-mic-toggle-button'); const text = document.querySelector('[data-testid=\"live-mic-transcript-output\"]')?.textContent || ''; return { ok: button?.getAttribute('aria-label') === 'Stop recording' && text.includes('The next dictation stays visible.') && !text.includes('Previous dictation.'), text }; })()",
    )
    await backend.broadcast_event(
        {
            "apiVersion": "1",
            "type": "session_finished",
            "sessionId": "smoke-next-mic",
            "session": {
                "id": "smoke-next-mic",
                "status": "completed",
                "content": "Final words from the next recording.",
            },
        }
    )
    backend.live_mic_state = original_state
    await backend.broadcast_event(original_state)
    await backend.broadcast_event(
        {
            "apiVersion": "1",
            "type": "session_finished",
            "sessionId": "smoke-previous-mic",
            "session": {"id": "smoke-previous-mic", "content": "Older final result."},
        }
    )
    latest = await wait_for_interaction_state(
        cdp,
        label="live-mic-latest-saved-result",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const output = document.getElementById('live-dictation-text');
          const link = document.querySelector('.recorder-document a[aria-label="Open transcript"]');
          return {ok: link?.pathname === '/transcript/smoke-next-mic'
            && output?.textContent === 'Final words from the next recording.', target:link?.pathname};
        })()""",
    )
    await backend.broadcast_event(
        {
            "apiVersion": "1",
            "type": "history_updated",
            "transcriptType": "mic",
            "transcriptId": "smoke-next-mic",
            "reason": "deleted",
        }
    )
    cleared = await wait_for_interaction_state(
        cdp,
        label="live-mic-deleted-in-another-window",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const output = document.getElementById('live-dictation-text');
          const actions = document.querySelectorAll('.recorder-document [aria-label="Open transcript"], .recorder-document [aria-label="Copy visible text"]');
          return {ok: !!output && !output.textContent.includes('Final words') && !actions.length, actions:actions.length};
        })()""",
    )
    return {
        "name": "live-mic-consecutive-recordings",
        "ok": True,
        "queued": queued,
        "overlapping": overlapping,
        "latest": latest,
        "cleared": cleared,
        "controls": list(backend.live_mic_controls),
        "screenshot": screenshot,
    }


# The signs are drawn on a canvas. A checksum of a vertical slice tells whether
# its strings moved between two frames, without storing any picture.
SIGN_FINGERPRINT = r"""
    const fingerprint=(canvas,from,to)=>{
      const x=Math.round(canvas.width*from), width=Math.max(1,Math.round(canvas.width*(to-from)));
      const {data}=canvas.getContext('2d').getImageData(x,0,width,canvas.height);
      let sum=0;
      for(let i=3;i<data.length;i+=4) if(data[i]) sum=(Math.imul(sum,31)+i+data[i])|0;
      return sum;
    };
"""


async def exercise_dictation_navigation(
    cdp: CdpClient, *, backend: FrontendSmokeBackend, timeout_sec: float, screenshot_dir: Path | None
) -> dict[str, Any]:
    """Exercise a long synthetic live dictation without access to the user's microphone."""
    original_state = dict(backend.live_mic_state)
    session_id = "smoke-long-dictation"
    results: dict[str, Any] = {"name": "dictation-navigation"}

    async def check(name: str, expression: str) -> None:
        results[name] = await wait_for_interaction_state(
            cdp, label=f"dictation-{name}", timeout_sec=timeout_sec, expression=expression
        )

    async def click(selector: str) -> None:
        await click_visible_target(cdp, label=selector, selector=selector, timeout_sec=timeout_sec)

    async def picture(label: str) -> None:
        if screenshot_dir:
            await capture_page_screenshot(
                cdp, output_dir=screenshot_dir, label=f"dictation-{label}", reset_scroll=False
            )

    async def size(width: int, height: int) -> None:
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )

    async def peak_sign(width: int) -> None:
        await size(width, 760)
        # Observe the real drawing at the loudest legal input. No microphone access.
        readings = []
        for _ in range(24):
            await backend.broadcast_event(
                {"apiVersion": "1", "type": "audio_level", "sessionId": session_id, "rms": 0.02}
            )
            readings.append(
                await cdp.evaluate(
                    "new Promise(resolve=>requestAnimationFrame(()=>{"
                    + SIGN_FINGERPRINT
                    + r"""
    const disc=document.querySelector('#live-mic-toggle-button .recorder-disc');
    const inner=disc.getBoundingClientRect(), sign=document.querySelector('.recorder .sound-sign[role="img"]');
    const box=sign.getBoundingClientRect(), label=disc.nextElementSibling.getBoundingClientRect();
    // The ring around the button swells by up to eight percent.
    const ringRadius=box.width*198/1536*1.08, middle=inner.y+inner.height/2;
    resolve({centerError:Math.max(Math.abs(inner.width-inner.height),
        Math.abs(inner.x+inner.width/2-box.x-box.width/2), Math.abs(middle-box.y-box.height/2)),
      left:fingerprint(sign,0.15,0.4), right:fingerprint(sign,0.6,0.85), painted:fingerprint(sign,0,1)!==0,
      radius:inner.width/2, ringRadius, clearance:label.top-middle-ringRadius});
}))"""
                )
            )
        if not all(row.pop("painted") for row in readings):
            raise RuntimeError("The Live Mic sign is empty")
        sides = {side: len({row.pop(side) for row in readings}) for side in ("left", "right")}
        if min(sides.values()) < 3:
            raise RuntimeError(f"The Live Mic strings did not respond to speech at {width}px: {sides}")
        peak = {**max(readings, key=lambda row: row["centerError"]), "distinctFrames": sides}
        results[f"sign{width}"] = peak
        await picture(f"peak-{width}")
        if peak["centerError"] > 0.6 or peak["clearance"] < 2 or peak["ringRadius"] <= peak["radius"] + 8:
            raise RuntimeError(f"The Live Mic sign is not centred on its button or covers the label: {peak}")
        await backend.broadcast_event({"apiVersion": "1", "type": "audio_level", "sessionId": session_id, "rms": 0})

    async def stop_label(width: int) -> None:
        # A long shortcut and a long translation wrap to several lines.
        await size(width, 760)
        gaps = await cdp.evaluate(
            r"""(()=>{
    const hint=document.querySelector('.recorder-hint'), label=document.querySelector('.recorder-action');
    const disc=document.querySelector('.recorder-disc'), sign=document.querySelector('.recorder .sound-sign');
    const measure=()=>{
      const text=document.createRange(); text.selectNodeContents(hint);
      const button=disc.getBoundingClientRect(), art=sign.getBoundingClientRect();
      return {gap:text.getBoundingClientRect().top-label.getBoundingClientRect().bottom,
        centre:Math.abs(button.y+button.height/2-art.y-art.height/2)};
    };
    const usual=measure(), copies=[1,2].map(()=>hint.firstElementChild.cloneNode(true));
    hint.append(...copies); const long=measure(); copies.forEach(node=>node.remove());
    return {usual,long};
})()"""
        )
        results[f"stopLabel{width}"] = gaps
        if any(row["gap"] < 2 or row["centre"] > 0.6 for row in gaps.values()):
            raise RuntimeError(f"The Live Mic shortcut covers the label of its button at {width}px: {gaps}")

    content = "\n".join(f"Section {i}. Let's review the drawings with the client on Friday." for i in range(1, 66))
    backend.live_mic_controls.clear()
    backend.live_mic_state.update(
        sessionId=session_id,
        listening=True,
        recordingState="recording",
        current={"id": session_id, "content": content},
        status="Listening",
        micStartPending=False,
    )
    try:
        await size(1280, 760)
        await backend.broadcast_event(backend.live_mic_state)
        await check(
            "following",
            """(() => {
            const node = document.querySelector('#live-dictation-text');
            return {ok: node?.textContent.includes('Section 65.') && node.scrollTop > 1000
                && node.scrollHeight - node.clientHeight - node.scrollTop < 3};
        })()""",
        )
        await cdp.call(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]},
        )
        try:
            await stop_label(320)
            await stop_label(390)
            await peak_sign(390)
            await peak_sign(1280)
        finally:
            await cdp.call("Emulation.setEmulatedMedia", {"features": []})
        await cdp.evaluate("document.querySelector('#live-dictation-text').scrollTop = 90")
        await check("reading", """({ok:document.body.innerText.includes('Jump to latest text')})""")
        await backend.broadcast_event(
            {
                "apiVersion": "1",
                "type": "transcript",
                "sessionId": session_id,
                "text": "The latest figures",
                "isFinal": False,
            }
        )
        await check(
            "manualPosition",
            """(() => {
            const node = document.querySelector('#live-dictation-text');
            const jump = document.querySelector('.recorder-follow');
            return {ok: node.textContent.includes('The latest figures') && node.scrollTop === 90
              && jump?.getBoundingClientRect().bottom <= node.getBoundingClientRect().top,
                scrollTop:node.scrollTop};
        })()""",
        )
        await picture("reading")
        await click_visible_button(cdp, label="Jump to latest text", timeout_sec=timeout_sec)
        await check(
            "jump",
            """(() => {
            const node = document.querySelector('#live-dictation-text');
            return {ok: document.activeElement === node && node.scrollHeight - node.scrollTop - node.clientHeight < 3};
        })()""",
        )
        for width, height in ((1280, 760), (390, 560)):
            await size(width, height)
            await cdp.evaluate("document.querySelector('[data-app-scroll-container]').scrollTop = 1250")
            await check(
                f"scrolled{width}",
                """(() => {
                const node = document.querySelector('.recorder-stop');
                if (!node) return {ok:false};
                const rect = node.getBoundingClientRect();
                const target = document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2);
                return {ok:node.contains(target) && document.querySelector('#live-mic-toggle-button').getBoundingClientRect().bottom < 0
                    && (innerWidth >= 768 || (node.closest('header') && rect.bottom <= document.querySelector('main').getBoundingClientRect().top)),
                    y:rect.y, height:rect.height, target:target?.tagName};
            })()""",
            )
            await picture(f"scroll-{width}")
        await size(1280, 760)
        await click('aside a[href="/file"]')
        await check(
            "file",
            """(() => {
            const panel = document.querySelector('.active-dictation');
            const box = panel?.getBoundingClientRect();
            const main = document.querySelector('main').getBoundingClientRect();
            return {ok:!!panel?.querySelector('button:enabled')
                && location.pathname === '/file' && !document.body.innerText.includes("Section 65.")
                && main.top === 0 && box.right < innerWidth && box.right > innerWidth - 32
                && box.bottom < innerHeight && box.bottom > innerHeight - 32,
                top: main.top, right: box?.right, bottom: box?.bottom};
        })()""",
        )
        await picture("file")
        reads = backend.live_mic_state_reads
        await press_key(cdp, "k", 75, modifiers=2)
        await check(
            "palette",
            """({ok:!!document.querySelector('[role=dialog] [cmdk-input]')
            && document.querySelector('[role=dialog]').innerText.includes('Stop recording')})""",
        )
        await press_key(cdp, "Escape", 27)
        await check("closed", """({ok:!document.querySelector('[role=dialog]')})""")
        results["paletteExtraReads"] = backend.live_mic_state_reads - reads
        if results["paletteExtraReads"]:
            raise RuntimeError("The palette fetched another full recording snapshot.")
        await click(".active-dictation a")
        await check(
            "return",
            """(() => {
            const control = document.querySelector('#live-mic-toggle-button');
            return {ok:control?.getAttribute('aria-label') === 'Stop recording'
              && document.querySelector('#live-dictation-text').textContent.includes('Section 65.')
              && !document.querySelector('.active-dictation')};
        })()""",
        )
        await click('aside a[href="/file"]')
        await click('[data-history-id="file-00001"] .history-card')
        await size(390, 560)
        # The toolbar can mount before the separately loaded transcript.
        # Wait for the long document before performing the one scroll action.
        await check(
            "reader",
            """(() => {
            const range = document.scrollingElement.scrollHeight-innerHeight;
            return {ok:!!document.querySelector('.transcript-detail-header-sticky') && range > 500, range};
        })()""",
        )
        await cdp.evaluate("window.scrollTo(0,document.documentElement.scrollHeight)")
        await check(
            "readerControls",
            """(() => {
            const stop = document.querySelector('.active-dictation button');
            const toolbar = document.querySelector('.transcript-detail-header-sticky');
            const hit = node => {
                const rect = node.getBoundingClientRect();
                return node.contains(document.elementFromPoint(rect.x + rect.width/2,rect.y+rect.height/2));
            };
            const panel = stop.closest('.active-dictation').getBoundingClientRect();
            const lastSection = Array.from(document.querySelectorAll('[data-transcript-section-header]')).at(-1);
            return {ok:scrollY > 500 && hit(stop) && hit(toolbar) && panel.left >= 0
                && panel.bottom <= innerHeight && panel.bottom > innerHeight-32
                && lastSection && lastSection.getBoundingClientRect().bottom <= panel.top
                && toolbar.getBoundingClientRect().bottom < panel.top,
                scrollY, stopBottom:stop.getBoundingClientRect().bottom, toolbarTop:toolbar.getBoundingClientRect().top};
        })()""",
        )
        await picture("reader")
        await click(".active-dictation button")
        await check("stopped", """({ok: !document.querySelector('.active-dictation')})""")
        if backend.live_mic_controls != ["stop"]:
            raise RuntimeError(f"Unexpected recording controls: {backend.live_mic_controls}")
        results["controls"] = list(backend.live_mic_controls)
        results["ok"] = True
    finally:
        await cdp.call("Emulation.clearDeviceMetricsOverride")
        backend.live_mic_state = original_state
        await backend.broadcast_event(original_state)
    await click('aside a[href="/"]')
    return results


async def select_settings_section(cdp: CdpClient, section: str, *, timeout_sec: float) -> None:
    selector = f'[data-settings-nav-section="{section}"]'
    if await cdp.evaluate("Boolean(document.querySelector('.settings-nav select')?.offsetWidth)", timeout=5):
        await cdp.evaluate(
            f"""(() => {{
              const select = document.querySelector('.settings-nav select');
              select.value = {json.dumps(section)};
              select.dispatchEvent(new Event('change', {{bubbles:true}}));
            }})()""",
            timeout=5,
        )
    else:
        await click_visible_target(cdp, label=section, selector=selector, timeout_sec=timeout_sec)
    await wait_for_interaction_state(
        cdp,
        label=f"settings-section-{section}",
        expression=f"""(() => {{
          const current = document.querySelector({json.dumps(selector)});
          const panels = [...document.querySelectorAll('.settings-area')].filter(node => node.offsetWidth);
          return {{
            ok: current?.getAttribute('aria-current') === 'location'
              && current.hash === location.hash
              && panels.length === 1 && panels[0].id === location.hash.slice(1)
              && document.querySelector('.settings-nav select')?.value === {json.dumps(section)},
            active: location.hash, panels: panels.map(node => node.id)
          }};
        }})()""",
        timeout_sec=timeout_sec,
    )


async def exercise_settings_choices(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    async def open_section(section: str) -> None:
        await select_settings_section(cdp, section, timeout_sec=timeout_sec)

    async def click(selector: str, text: str | None = None) -> None:
        await click_visible_target(cdp, label=text or selector, selector=selector, text=text, timeout_sec=timeout_sec)

    await open_section("providers")
    await click('input[aria-label="Filter providers and models"]')
    await cdp.call("Input.insertText", {"text": "mistral"}, timeout=5)
    await click('button[role=radio][title^="Mistral Batch:"]')
    provider = await wait_for_interaction_state(
        cdp,
        label="settings-filtered-transcription-provider",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const selected = document.querySelector('.model-option[aria-checked=true]');
          const options = [...document.querySelectorAll('.model-option')];
          return {
            ok: selected?.title.startsWith('Mistral Batch:') && options.length > 0
              && options.every(node => node.title.toLowerCase().includes('mistral')),
            selected: selected?.title, options: options.length
          };
        })()""",
    )
    await open_section("language")
    await click("#setting-language label", "German")
    await press_key(cdp, "ArrowRight", 39)
    language = await wait_for_interaction_state(
        cdp,
        label="settings-language-choice",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const group = document.querySelector('#setting-language');
          const selected = group?.querySelector('input:checked')?.value;
          const focused = group?.querySelector('input:focus')?.value;
          return {ok: selected === 'de' && focused === 'en' && !group.querySelector('[role=switch]'),
            selected, focused };
        })()""",
    )
    await open_section("summarization")
    await click('button[role=radio][title^="Gemini 3.5 Flash:"]')
    await click('[role="switch"][aria-label="Auto-summarize"]')
    models = await wait_for_interaction_state(
        cdp,
        label="settings-summary-models",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const choice = title => document.querySelector('button[role=radio][title^="' + title + ':"]');
          return {
            ok: choice('Gemini 3.5 Flash')?.getAttribute('aria-checked') === 'true'
              && !!choice('MiniMax M3 Nitro') && !!choice('GLM 5.3 Flash Nitro')
              && document.querySelector('[aria-label="Auto-summarize"][role="switch"]')?.getAttribute('aria-checked') === 'true',
            selected: document.querySelector('button[role=radio][aria-checked=true]')?.title
          };
        })()""",
    )
    await open_section("transcription")
    await click('#setting-overlay button[role="radio"]', "Energy wave")
    await cdp.evaluate(
        """document.querySelector('#setting-overlay [role=slider][aria-label="Visualizer bars"]').focus()""",
        timeout=5,
    )
    await press_key(cdp, "ArrowRight", 39)
    await open_section("language")
    await open_section("transcription")
    visualizer = await wait_for_interaction_state(
        cdp,
        label="settings-overlay",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const active = document.querySelector('#setting-overlay [role=radio][aria-checked=true]')?.textContent.trim();
          const bars = document.querySelector('#setting-overlay [role=slider]')?.getAttribute('aria-valuenow');
          const samples = [...document.querySelectorAll('#setting-overlay canvas[data-render-profile="static-sample"]')];
          const visible = samples.filter(canvas => {
            const ctx = canvas.getContext("2d");
            return ctx.getImageData(0, 0, canvas.width, canvas.height).data.some(channel => channel > 0);
          }).length;
          return {ok: active === "Energy wave" && bars === "46" && visible === 4, active, bars, visible};
        })()""",
    )
    return {"ok": True, "provider": provider, "language": language, "summaries": models, "visualizer": visualizer}


async def exercise_settings_interactions(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    backend.settings_patches.clear()
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/settings"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/settings",
        expected_text=ROUTE_EXPECTATIONS["/settings"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )

    await select_settings_section(cdp, "apiKeys", timeout_sec=timeout_sec)
    mistral_credential = await save_settings_credential(
        cdp,
        credential_id="Mistral",
        value="smoke-mistral-key",
        timeout_sec=timeout_sec,
    )
    gemini_credential = await save_settings_credential(
        cdp,
        credential_id="Gemini",
        value="smoke-gemini-key",
        timeout_sec=timeout_sec,
    )
    openrouter_credential = await save_settings_credential(
        cdp,
        credential_id="OpenRouter",
        value="smoke-openrouter-key",
        timeout_sec=timeout_sec,
    )

    state = await exercise_settings_choices(cdp, timeout_sec=timeout_sec)
    await select_settings_section(cdp, "meetings", timeout_sec=timeout_sec)
    meeting_settings = await exercise_meeting_settings(
        cdp,
        backend=backend,
        timeout_sec=timeout_sec,
    )
    meeting_identity_settings = await exercise_meeting_identity_settings(
        cdp,
        backend=backend,
        timeout_sec=timeout_sec,
    )
    await select_settings_section(cdp, "apiKeys", timeout_sec=timeout_sec)
    help_links = await exercise_settings_help_links(cdp, timeout_sec=timeout_sec)
    await select_settings_section(cdp, "transcription", timeout_sec=timeout_sec)
    favorite_mic = await exercise_settings_favorite_mic(
        cdp,
        backend=backend,
        timeout_sec=timeout_sec,
    )
    await select_settings_section(cdp, "cleanup", timeout_sec=timeout_sec)
    custom_vocabulary = await fill_settings_textarea(
        cdp,
        placeholder_includes="Enter terms, one per line",
        value="Scriber, Gemini 3.5, Quality Loop",
        timeout_sec=timeout_sec,
    )
    await select_settings_section(cdp, "summarization", timeout_sec=timeout_sec)
    summary_prompt = await fill_settings_textarea(
        cdp,
        placeholder_includes="Summarize the key points",
        value="Bitte fasse Entscheidungen und offene Risiken knapp zusammen.",
        timeout_sec=timeout_sec,
    )
    patches = await wait_for_settings_patches(
        backend,
        label="settings-interactions",
        timeout_sec=timeout_sec,
    )
    return {
        "name": "settings-persistence",
        "ok": True,
        "state": state,
        "meetingSettings": meeting_settings,
        "meetingIdentitySettings": meeting_identity_settings,
        "mistralCredential": mistral_credential,
        "geminiCredential": gemini_credential,
        "openRouterCredential": openrouter_credential,
        "helpLinks": help_links,
        "favoriteMic": favorite_mic,
        "customVocabulary": custom_vocabulary,
        "summaryPrompt": summary_prompt,
        "patches": patches,
    }


async def wait_for_settings_desktop_control_effects(
    backend: FrontendSmokeBackend,
    *,
    timeout_sec: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        patches = list(backend.settings_patches)
        autostart_requests = list(backend.autostart_requests)
        if (
            any(patch.get("hotkey") == "Ctrl + Alt + H" for patch in patches)
            and any(patch.get("mode") == "push_to_talk" for patch in patches)
            and any(request.get("enabled") is True for request in autostart_requests)
            and backend.autostart_enabled is True
        ):
            return {
                "ok": True,
                "patchCount": len(patches),
                "patches": patches,
                "autostartRequests": autostart_requests,
                "autostartEnabled": backend.autostart_enabled,
            }
        await asyncio.sleep(0.25)
    raise RuntimeError(
        "Timed out waiting for Settings desktop-control effects. "
        f"Observed patches: {backend.settings_patches}; "
        f"autostart requests: {backend.autostart_requests}; "
        f"autostart enabled: {backend.autostart_enabled}"
    )


async def exercise_settings_desktop_controls(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    backend.settings_patches.clear()
    backend.autostart_requests.clear()
    backend.autostart_enabled = False
    backend.autostart_available = True

    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/settings"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/settings",
        expected_text=ROUTE_EXPECTATIONS["/settings"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )

    hotkey_trigger = await wait_for_interaction_state(
        cdp,
        label="settings-desktop-controls-hotkey-trigger",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const isVisible = (node) => !!(node && (node.offsetWidth || node.offsetHeight || node.getClientRects().length));
  const hotkeyRow = document.querySelector('#setting-hotkey');
  const hotkeyButton = hotkeyRow?.querySelector('button');
  hotkeyButton?.scrollIntoView({ block: 'center', inline: 'center' });
  const rect = hotkeyButton?.getBoundingClientRect();
  if (!hotkeyButton || !rect || rect.width <= 0 || rect.height <= 0) {
    return { ok: false, reason: 'missing visible hotkey button', hasHotkeyRow: !!hotkeyRow, text: text.slice(0, 1000) };
  }
  if (rect.top < 0 || rect.left < 0 || rect.bottom > window.innerHeight || rect.right > window.innerWidth) {
    return {
      ok: false,
      reason: 'hotkey button outside viewport after scroll',
      rect: { top: rect.top, right: rect.right, bottom: rect.bottom, left: rect.left },
      viewport: { width: window.innerWidth, height: window.innerHeight },
      label: normalize(hotkeyButton.textContent),
    };
  }
  return {
    ok: true,
    x: rect.left + rect.width / 2,
    y: rect.top + rect.height / 2,
    label: normalize(hotkeyButton.textContent),
  };
})()
""",
    )
    await click_page_coordinates(
        cdp,
        x=float(hotkey_trigger["x"]),
        y=float(hotkey_trigger["y"]),
    )

    state = await wait_for_interaction_state(
        cdp,
        label="settings-desktop-controls",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim();
  const isVisible = (node) => !!(node && (node.offsetWidth || node.offsetHeight || node.getClientRects().length));
  const hotkeyRow = document.querySelector('#setting-hotkey');
  const hotkeyButton = hotkeyRow?.querySelector('button');
  const hotkeyRect = hotkeyButton?.getBoundingClientRect();
  const hotkeyCenter = hotkeyRect
    ? { x: hotkeyRect.left + hotkeyRect.width / 2, y: hotkeyRect.top + hotkeyRect.height / 2 }
    : null;
  const elementAtHotkeyCenter = hotkeyCenter
    ? document.elementFromPoint(hotkeyCenter.x, hotkeyCenter.y)
    : null;
  const pushHoldCard = Array.from(document.querySelectorAll('button'))
    .filter(isVisible)
    .find((node) => normalize(node.textContent) === 'Push-to-talk');
  const dialog = document.querySelector('[role="dialog"]');
  const saveButton = Array.from((dialog || document).querySelectorAll('button'))
    .find((node) => normalize(node.textContent) === 'Save');
  const controls = {
    hotkeyButton: !!hotkeyButton,
    pushHoldCard: !!pushHoldCard,
  };
  if (!Object.values(controls).every(Boolean)) {
    return { ok: false, reason: 'missing settings desktop controls', controls, text: text.slice(0, 1000) };
  }

  if (!window.__scriberSmokeHotkeySaved) {
    if (!dialog || !normalize(dialog.textContent).includes('Record hotkey')) {
      return {
        ok: false,
        step: 'waiting-for-hotkey-dialog',
        controls,
        hotkeyLabel: normalize(hotkeyButton?.textContent),
        hotkeyRect: hotkeyRect ? {
          top: hotkeyRect.top,
          right: hotkeyRect.right,
          bottom: hotkeyRect.bottom,
          left: hotkeyRect.left,
          width: hotkeyRect.width,
          height: hotkeyRect.height,
        } : null,
        elementAtHotkeyCenter: elementAtHotkeyCenter ? {
          tag: elementAtHotkeyCenter.tagName,
          text: normalize(elementAtHotkeyCenter.textContent).slice(0, 120),
          className: String(elementAtHotkeyCenter.className || '').slice(0, 160),
        } : null,
        activeElement: document.activeElement ? {
          tag: document.activeElement.tagName,
          text: normalize(document.activeElement.textContent).slice(0, 120),
          className: String(document.activeElement.className || '').slice(0, 160),
        } : null,
        dialogCount: document.querySelectorAll('[role="dialog"]').length,
      };
    }
    if (!window.__scriberSmokeHotkeyDispatched) {
      window.__scriberSmokeHotkeyDispatched = true;
      window.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'H',
        code: 'KeyH',
        ctrlKey: true,
        altKey: true,
        bubbles: true,
        cancelable: true,
      }));
      return { ok: false, step: 'captured-hotkey', controls };
    }
    if (!text.includes('Ctrl + Alt + H')) {
      return { ok: false, step: 'waiting-for-hotkey-text', controls, hasHotkey: false };
    }
    if (!saveButton) {
      return { ok: false, step: 'missing-hotkey-save-button', controls };
    }
    window.__scriberSmokeHotkeySaved = true;
    saveButton.click();
    return { ok: false, step: 'saved-hotkey', controls };
  }
  if (dialog || text.includes('Record hotkey')) {
    return { ok: false, step: 'waiting-for-hotkey-dialog-close', controls };
  }
  if (!window.__scriberSmokeRecordingModeClicked) {
    window.__scriberSmokeRecordingModeClicked = true;
    pushHoldCard.click();
    return { ok: false, step: 'clicked-push-hold', controls };
  }
  const pushHoldSelected = pushHoldCard.getAttribute('data-state') === 'on';
  if (!pushHoldSelected) {
    return { ok: false, step: 'waiting-for-push-hold-selection', controls, pushHoldClass: pushHoldCard.getAttribute('class') };
  }
  return {ok: text.includes('Ctrl + Alt + H'), controls, hotkeyVisible:text.includes('Ctrl + Alt + H'),pushHoldSelected};
})()
""",
    )
    await select_settings_section(cdp, "updates", timeout_sec=timeout_sec)
    updates = await wait_for_interaction_state(
        cdp,
        label="settings-app-and-updates",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body?.innerText || "";
  const autostartSwitch = document.querySelector('button[role="switch"][aria-label="Start with Windows"]');
  const controls = {autostartVisible: !!autostartSwitch?.offsetWidth};
  if (!controls.autostartVisible) return {ok:false, controls};
  if (autostartSwitch.getAttribute('aria-checked') !== 'true') {
    if (!window.__scriberSmokeAutostartClicked) {
      window.__scriberSmokeAutostartClicked = true;
      autostartSwitch.click();
      return { ok: false, step: 'clicked-autostart', controls };
    }
    return { ok: false, step: 'waiting-for-autostart-enabled', controls, checked: autostartSwitch.getAttribute('aria-checked') };
  }
  const desktopUpdateButton = Array.from(document.querySelectorAll('button'))
    .find((node) => node.textContent.includes('Check for updates'));
  if (!desktopUpdateButton) return {ok: false, step:"waiting-for-desktop-update-button", controls};
  if (!window.__scriberSmokeDesktopUpdateClicked) {
    window.__scriberSmokeDesktopUpdateClicked = true;
    window.__scriberSmokeDesktopUpdateStartedAt = performance.now();
    desktopUpdateButton.click();
    return { ok: false, step: 'clicked-desktop-update-check', controls };
  }
  const desktopUpdateElapsedMs = Math.round(performance.now() - (window.__scriberSmokeDesktopUpdateStartedAt || performance.now()));
  const desktopUpdateReady = text.includes('Desktop updates are available in the installed Windows app.');
  if (!desktopUpdateReady) {
    return {
      ok: false,
      step: 'waiting-for-desktop-update-status',
      controls,
      desktopUpdateElapsedMs,
      hasUnavailableStatus: text.includes('Disabled') || text.includes('Unavailable'),
      hasUnavailableMessage: text.includes('Desktop updates are available in the installed Windows app.'),
    };
  }

  return {
    ok: true,
    controls,
    autostartChecked: autostartSwitch.getAttribute('aria-checked') === 'true',
    desktopUpdate: {
      unavailable: true,
      statusLabel: text.includes('Disabled') ? 'Disabled' : (text.includes('Unavailable') ? 'Unavailable' : ''),
      elapsedMs: desktopUpdateElapsedMs,
      message: 'Desktop updates are available in the installed Windows app.',
    },
  };
})()
""",
    )
    effects = await wait_for_settings_desktop_control_effects(
        backend,
        timeout_sec=timeout_sec,
    )
    return {
        "name": "settings-desktop-controls",
        "ok": True,
        "state": state,
        "updates": updates,
        "effects": effects,
    }


async def exercise_history_delete(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    """Arm and confirm the same synthetic row, then observe removal and feedback."""
    return await wait_for_interaction_state(
        cdp,
        label="history-delete",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const kind = { '/': 'Recording', '/youtube': 'Video', '/file': 'File' }[location.pathname];
  if (!kind) return { ok: false, reason: 'unexpected history route' };
  const title = `Synthetic ${kind} 00002`;
  const label = `Delete transcript ${title}`;
  const steps = window.__scriberSmokeHistoryDeletes ??= {};
  if (!steps[kind]) {
    const button = document.querySelector(`button[aria-label="${label}"]`);
    if (!button || button.disabled) return { ok: false, reason: 'missing delete target', title };
    button.click();
    steps[kind] = 'armed';
    return { ok: false, waitingForConfirmation: true };
  }
  if (steps[kind] === 'armed') {
    const confirm = document.querySelector(`button[data-confirming="true"][aria-label="Confirm deletion: ${label}"]`);
    if (!confirm) return { ok: false, reason: 'missing confirmation', title };
    confirm.click();
    steps[kind] = 'confirmed';
    return { ok: false, waitingForDelete: true };
  }
  const text = document.body?.innerText || '';
  const hasDeletedToast = text.includes('Deleted') && text.includes('Transcript removed successfully.');
  const cards = Array.from(document.querySelectorAll('.perf-scroll-item'));
  const targetRemoved = !cards.some(card => card.innerText.includes(title));
  return { ok: hasDeletedToast && targetRemoved, hasDeletedToast, targetRemoved, visibleCards: cards.length };
})()
""",
    )


async def exercise_youtube_history_interactions(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    initial_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-initial",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  const text = document.body ? document.body.innerText : '';
  return {
    ok: !!root
      && document.querySelectorAll('.perf-scroll-item').length > 0
      && text.includes('Synthetic Video 00001'),
    view: root?.getAttribute('data-history-view') || '',
    visibleCards: document.querySelectorAll('.perf-scroll-item').length,
    hasFirstVideo: text.includes('Synthetic Video 00001')
  };
})()
""",
    )

    list_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="List view"]');
  if (!button) return { ok: false, reason: 'missing list view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not list_clicked or not list_clicked.get("ok"):
        raise RuntimeError(f"Could not switch YouTube history to list view: {list_clicked}")

    list_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-list-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'list',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    search_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-search",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Search YouTube transcript history"]');
  if (!input) return { ok: false, reason: 'missing YouTube history search input' };
  if (input.value !== '00002') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, '00002');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForSearch: true };
  }
  const text = document.body ? document.body.innerText : '';
  const query = new URLSearchParams(window.location.search).get('q') || '';
  return {
    ok: query === '00002'
      && text.includes('Synthetic Video 00002')
      && !text.includes('Synthetic Video 00001'),
    query,
    hasTarget: text.includes('Synthetic Video 00002'),
    hasFilteredOutFirst: !text.includes('Synthetic Video 00001'),
    visibleCards: document.querySelectorAll('.perf-scroll-item').length
  };
})()
""",
    )

    clipboard_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-copy",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  if (!window.__scriberSmokeYoutubeClipboardWrites) {
    const writes = [];
    const clipboard = { writeText: async (value) => { writes.push(String(value)); } };
    window.__scriberSmokeYoutubeClipboardWrites = writes;
    let stubbed = false;
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: clipboard
      });
      stubbed = true;
    } catch (error) {
      try {
        Object.defineProperty(Navigator.prototype, 'clipboard', {
          configurable: true,
          get: () => clipboard
        });
        stubbed = true;
      } catch (_fallbackError) {
        window.__scriberSmokeYoutubeClipboardStubError = String(error);
      }
    }
    window.__scriberSmokeYoutubeClipboardStubbed = stubbed;
  }
  const button = document.querySelector('button[aria-label="Copy transcript Synthetic Video 00002"]');
  if (!button) {
    return {
      ok: false,
      reason: 'missing YouTube copy button',
      stubbed: !!window.__scriberSmokeYoutubeClipboardStubbed,
      stubError: window.__scriberSmokeYoutubeClipboardStubError || ''
    };
  }
  if (!window.__scriberSmokeYoutubeCopyClicked) {
    window.__scriberSmokeYoutubeCopyClicked = true;
    button.click();
    button.click();
    return {
      ok: false,
      waitingForCopy: true,
      stubbed: !!window.__scriberSmokeYoutubeClipboardStubbed
    };
  }
  const writes = window.__scriberSmokeYoutubeClipboardWrites || [];
  return {
    ok: writes.length === 1
      && writes[0].includes('synthetic transcript used by the frontend browser smoke test'),
    writes,
    stubbed: !!window.__scriberSmokeYoutubeClipboardStubbed,
    toastVisible: (document.body?.innerText || '').includes('Transcript copied to clipboard.')
  };
})()
""",
    )

    delete_state = await exercise_history_delete(cdp, timeout_sec=timeout_sec)

    clear_search_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-clear-search-before-grid",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Search YouTube transcript history"]');
  if (!input) return { ok: false, reason: 'missing YouTube history search input' };
  if (input.value !== '') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, '');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForClear: true };
  }
  const root = document.querySelector('[data-history-virtualized="true"]');
  const text = document.body ? document.body.innerText : '';
  const query = new URLSearchParams(window.location.search).get('q') || '';
  return {
    ok: query === '' && !!root && text.includes('Synthetic Video 00001'),
    query,
    hasRoot: !!root,
    hasFirstVideo: text.includes('Synthetic Video 00001')
  };
})()
""",
    )

    grid_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="Grid view"]');
  if (!button) return { ok: false, reason: 'missing grid view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not grid_clicked or not grid_clicked.get("ok"):
        raise RuntimeError(f"Could not switch YouTube history to grid view: {grid_clicked}")

    grid_state = await wait_for_interaction_state(
        cdp,
        label="youtube-history-grid-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'grid',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    return {
        "name": "youtube-history-actions",
        "ok": True,
        "initial": initial_state,
        "listView": list_state,
        "search": search_state,
        "copy": clipboard_state,
        "delete": delete_state,
        "clearSearch": clear_search_state,
        "gridView": grid_state,
    }


async def exercise_youtube_interactions(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    start_search = r"""
(() => {
  const input = document.querySelector('#youtube-source-search');
  const button = document.querySelector('button[aria-label="Find video"]');
  if (!input || !button) return { ok: false, reason: 'missing input/button' };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, 'Gestaltung Stiftung');
  input.dispatchEvent(new Event('input', { bubbles: true }));
  button.click();
  return { ok: true };
})()
"""
    search_started = await cdp.evaluate(start_search, timeout=5)
    if not search_started or not search_started.get("ok"):
        raise RuntimeError(f"Could not start YouTube search interaction: {search_started}")

    search_state = await wait_for_interaction_state(
        cdp,
        label="youtube-search-thumbnail",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const thumbnails = Array.from(document.images)
    .filter((img) => img.src.includes('/api/youtube/thumbnail'));
  const loaded = thumbnails.filter((img) => img.complete && img.naturalWidth > 0 && img.naturalHeight > 0);
  return {
    ok: text.includes('Synthetic YouTube Result') && loaded.length > 0,
    resultVisible: text.includes('Synthetic YouTube Result'),
    thumbnailCount: thumbnails.length,
    loadedThumbnailCount: loaded.length
  };
})()
""",
    )

    start_url_lookup = r"""
(() => {
  const input = document.querySelector('#youtube-source-search');
  const button = document.querySelector('button[aria-label="Find video"]');
  if (!input || !button) return { ok: false, reason: 'missing input/button' };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, 'https://www.youtube.com/watch?v=0wEjbSYNUM8');
  input.dispatchEvent(new Event('input', { bubbles: true }));
  button.click();
  return { ok: true };
})()
"""
    url_lookup_started = await cdp.evaluate(start_url_lookup, timeout=5)
    if not url_lookup_started or not url_lookup_started.get("ok"):
        raise RuntimeError(f"Could not start YouTube URL lookup interaction: {url_lookup_started}")

    url_state = await wait_for_interaction_state(
        cdp,
        label="youtube-url-thumbnail",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const thumbnails = Array.from(document.images)
    .filter((img) => img.src.includes('/api/youtube/thumbnail'));
  const loaded = thumbnails.filter((img) => img.complete && img.naturalWidth > 0 && img.naturalHeight > 0);
  return {
    ok: text.includes('Synthetic YouTube URL Result') && loaded.length > 0,
    resultVisible: text.includes('Synthetic YouTube URL Result'),
    thumbnailCount: thumbnails.length,
    loadedThumbnailCount: loaded.length
  };
})()
""",
    )

    return {"name": "youtube-thumbnails", "ok": True, "search": search_state, "url": url_state}


async def exercise_youtube_start_transcription(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    backend.youtube_search_requests.clear()
    backend.youtube_transcribe_requests.clear()
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/youtube"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/youtube",
        expected_text=ROUTE_EXPECTATIONS["/youtube"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )

    search_started = await cdp.evaluate(
        r"""
(() => {
  const input = document.querySelector('#youtube-source-search');
  const button = document.querySelector('button[aria-label="Find video"]');
  if (!input || !button) return { ok: false, reason: 'missing input/button' };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, 'Scriber queued validation');
  input.dispatchEvent(new Event('input', { bubbles: true }));
  button.click();
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not search_started or not search_started.get("ok"):
        raise RuntimeError(f"Could not start YouTube transcription search: {search_started}")

    result_state = await wait_for_interaction_state(
        cdp,
        label="youtube-start-result",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const card = document.querySelector('[aria-label="Start transcription for Synthetic YouTube Result"]');
  const source = card?.closest('article')?.querySelector('a');
  const sourceSeparate = card?.tagName === 'BUTTON'
    && source?.href === 'https://www.youtube.com/watch?v=video-smoke'
    && source.target === '_blank' && source.relList.contains('noopener') && source.relList.contains('noreferrer');
  return {
    ok: sourceSeparate && text.includes('Synthetic YouTube Result') && text.includes('Transcribe'),
    sourceSeparate,
    hasCard: !!card,
    hasTitle: text.includes('Synthetic YouTube Result'),
    hasTranscribeBadge: text.includes('Transcribe')
  };
})()
""",
    )
    if len(backend.youtube_search_requests) != 1:
        raise RuntimeError(
            f"YouTube search double click issued {len(backend.youtube_search_requests)} backend requests instead of one"
        )

    # Exercise the actual link without navigating to a public website in this isolated test.
    await cdp.evaluate(
        """
(() => {
  const source = document.querySelector('[aria-label="Open Synthetic YouTube Result on YouTube"]');
  source.addEventListener('click', event => event.preventDefault(), { once: true });
  source.click();
  source.closest('article').querySelector('h3').click();
})()
""",
        timeout=5,
    )
    if screenshot_dir is not None:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="youtube-search")
    await asyncio.sleep(0.1)
    if backend.youtube_transcribe_requests:
        raise RuntimeError("YouTube preview initiated a transcription without an explicit request")

    start_clicked = await cdp.evaluate(
        r"""
(() => {
  const card = document.querySelector('[aria-label="Start transcription for Synthetic YouTube Result"]');
  if (!card) return { ok: false, reason: 'missing result card' };
  card.click();
  card.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not start_clicked or not start_clicked.get("ok"):
        raise RuntimeError(f"Could not click YouTube transcription result: {start_clicked}")

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and not backend.youtube_transcribe_requests:
        await asyncio.sleep(0.1)
    if not backend.youtube_transcribe_requests:
        raise RuntimeError("YouTube result click did not call the synthetic transcribe endpoint")
    await asyncio.sleep(0.1)
    if len(backend.youtube_transcribe_requests) != 1:
        raise RuntimeError(
            "YouTube transcription double click issued "
            f"{len(backend.youtube_transcribe_requests)} backend requests instead of one"
        )

    queued_state = await wait_for_interaction_state(
        cdp,
        label="youtube-start-transcription",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const elapsed = (/Time elapsed\s*([0-9:]+)/.exec(text) || [])[1] || '';
  return {
    ok: window.location.pathname === '/transcript/__JOB_ID__'
      && text.includes('Synthetic Queued YouTube Transcription')
      && text.includes('Queued')
      && text.includes('Time elapsed')
      && elapsed.split(':').length === 2
      && text.includes('Stop'),
    route: window.location.pathname,
    hasTitle: text.includes('Synthetic Queued YouTube Transcription'),
    hasQueuedStep: text.includes('Queued'),
    hasElapsed: text.includes('Time elapsed'),
    hasStop: text.includes('Stop'),
    elapsed
  };
})()
""".replace("__JOB_ID__", YOUTUBE_JOB_ID),
    )
    queued_state["backendRequestCount"] = len(backend.youtube_transcribe_requests)
    queued_state["searchRequestCount"] = len(backend.youtube_search_requests)
    queued_state["backendRequest"] = backend.youtube_transcribe_requests[-1]
    return {
        "name": "youtube-start-transcription",
        "ok": True,
        "result": result_state,
        "queued": queued_state,
    }


async def exercise_file_history_interactions(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    initial_state = await wait_for_interaction_state(
        cdp,
        label="file-history-initial",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  const button = document.querySelector('button[aria-label="Upload limits"]');
  const summary = document.getElementById('file-upload-limits')?.innerText || '';
  if (!button || !summary.includes('Audio up to 2 GB')) return { ok: false, summary };
  const details = document.getElementById(button.getAttribute('aria-describedby'))?.innerText;
  if (!details) {
    button.focus();
    return { ok: false, waitingForTooltip: true };
  }
  const hasUploadLimitHint = details.includes('Soniox processes files in the app up to 2 GB');
  const hasVideoLimitHint = details.includes('Video: only the extracted audio counts towards the transcription limit.');
  const visibleCards = document.querySelectorAll('.perf-scroll-item').length;
  const hasFirstFile = document.body.innerText.includes('Synthetic File 00001');
  const ok = !!root && visibleCards > 0 && hasFirstFile && hasUploadLimitHint && hasVideoLimitHint;
  if (ok) button.blur();
  return {
    ok, view: root?.getAttribute('data-history-view') || '',
    visibleCards, hasUploadLimitHint, hasVideoLimitHint, hasFirstFile
  };
})()
""",
    )

    processing_queue_state = await wait_for_interaction_state(
        cdp,
        label="file-processing-queue",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const normalizedText = text.toLowerCase();
  const viewButton = document.querySelector('button[aria-label="View transcript Synthetic File Processing"]');
  return {
    ok: normalizedText.includes('processing queue')
      && text.includes('Synthetic File Processing')
      && text.includes('Preparing audio')
      && !!viewButton,
    hasProcessingQueue: normalizedText.includes('processing queue'),
    hasProcessingTitle: text.includes('Synthetic File Processing'),
    hasStep: text.includes('Preparing audio'),
    hasViewButton: !!viewButton
  };
})()
""",
    )

    view_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="View transcript Synthetic File Processing"]');
  if (!button) return { ok: false, reason: 'missing processing view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not view_clicked or not view_clicked.get("ok"):
        raise RuntimeError(f"Could not open file processing transcript: {view_clicked}")

    processing_detail_state = await wait_for_interaction_state(
        cdp,
        label="file-processing-detail",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const elapsed = (/Time elapsed\s*([0-9:]+)/.exec(text) || [])[1] || '';
  return {
    ok: window.location.pathname === '/transcript/file-processing-smoke'
      && text.includes('Synthetic File Processing')
      && text.includes('Preparing audio')
      && text.includes('Time elapsed')
      && elapsed.split(':').length === 2
      && text.includes('Stop'),
    route: window.location.pathname,
    hasTitle: text.includes('Synthetic File Processing'),
    hasStep: text.includes('Preparing audio'),
    hasElapsed: text.includes('Time elapsed'),
    hasStop: text.includes('Stop'),
    elapsed
  };
})()
""",
    )

    returned_to_file = await cdp.evaluate(
        r"""
(() => {
  window.location.href = `${window.location.origin}/file`;
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not returned_to_file or not returned_to_file.get("ok"):
        raise RuntimeError(f"Could not navigate back to file route: {returned_to_file}")
    await wait_for_route_ready(
        cdp,
        route="/file",
        expected_text=ROUTE_EXPECTATIONS["/file"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )

    list_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="List view"]');
  if (!button) return { ok: false, reason: 'missing list view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not list_clicked or not list_clicked.get("ok"):
        raise RuntimeError(f"Could not switch file history to list view: {list_clicked}")

    list_state = await wait_for_interaction_state(
        cdp,
        label="file-history-list-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'list',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    search_state = await wait_for_interaction_state(
        cdp,
        label="file-history-search",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Search file transcript history"]');
  if (!input) return { ok: false, reason: 'missing file search input' };
  if (input.value !== '00002') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, '00002');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForSearch: true };
  }
  const text = document.body ? document.body.innerText : '';
  const query = new URLSearchParams(window.location.search).get('q') || '';
  const queueVisible = !!document.querySelector('button[aria-label="View transcript Synthetic File Processing"]');
  return {
    queueVisible,
    ok: query === '00002' && queueVisible
      && text.includes('Synthetic File 00002')
      && !text.includes('Synthetic File 00001'),
    query,
    hasTarget: text.includes('Synthetic File 00002'),
    hasFilteredOutFirst: !text.includes('Synthetic File 00001'),
    visibleCards: document.querySelectorAll('.perf-scroll-item').length
  };
})()
""",
    )

    clipboard_state = await wait_for_interaction_state(
        cdp,
        label="file-history-copy",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  if (!window.__scriberSmokeFileClipboardWrites) {
    const writes = [];
    const clipboard = { writeText: async (value) => { writes.push(String(value)); } };
    window.__scriberSmokeFileClipboardWrites = writes;
    let stubbed = false;
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: clipboard
      });
      stubbed = true;
    } catch (error) {
      try {
        Object.defineProperty(Navigator.prototype, 'clipboard', {
          configurable: true,
          get: () => clipboard
        });
        stubbed = true;
      } catch (_fallbackError) {
        window.__scriberSmokeFileClipboardStubError = String(error);
      }
    }
    window.__scriberSmokeFileClipboardStubbed = stubbed;
  }
  const button = document.querySelector('button[aria-label="Copy transcript Synthetic File 00002"]');
  if (!button) {
    return {
      ok: false,
      reason: 'missing file copy button',
      stubbed: !!window.__scriberSmokeFileClipboardStubbed,
      stubError: window.__scriberSmokeFileClipboardStubError || ''
    };
  }
  if (!window.__scriberSmokeFileCopyClicked) {
    window.__scriberSmokeFileCopyClicked = true;
    button.click();
    button.click();
    return {
      ok: false,
      waitingForCopy: true,
      stubbed: !!window.__scriberSmokeFileClipboardStubbed
    };
  }
  const writes = window.__scriberSmokeFileClipboardWrites || [];
  return {
    ok: writes.length === 1
      && writes[0].includes('reviewed the desktop release candidate'),
    writes,
    stubbed: !!window.__scriberSmokeFileClipboardStubbed,
    toastVisible: (document.body?.innerText || '').includes('Transcript copied to clipboard.')
  };
})()
""",
    )

    delete_state = await exercise_history_delete(cdp, timeout_sec=timeout_sec)

    clear_search_state = await wait_for_interaction_state(
        cdp,
        label="file-history-clear-search-before-grid",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Search file transcript history"]');
  if (!input) return { ok: false, reason: 'missing file history search input' };
  if (input.value !== '') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, '');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForClear: true };
  }
  const root = document.querySelector('[data-history-virtualized="true"]');
  const text = document.body ? document.body.innerText : '';
  const query = new URLSearchParams(window.location.search).get('q') || '';
  return {
    ok: query === '' && !!root && text.includes('Synthetic File 00001'),
    query,
    hasRoot: !!root,
    hasFirstFile: text.includes('Synthetic File 00001')
  };
})()
""",
    )

    grid_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="Grid view"]');
  if (!button) return { ok: false, reason: 'missing grid view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not grid_clicked or not grid_clicked.get("ok"):
        raise RuntimeError(f"Could not switch file history to grid view: {grid_clicked}")

    grid_state = await wait_for_interaction_state(
        cdp,
        label="file-history-grid-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'grid',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    return {
        "name": "file-history-actions",
        "ok": True,
        "initial": initial_state,
        "processingQueue": processing_queue_state,
        "processingDetail": processing_detail_state,
        "listView": list_state,
        "search": search_state,
        "copy": clipboard_state,
        "delete": delete_state,
        "clearSearch": clear_search_state,
        "gridView": grid_state,
    }


async def exercise_parallel_file_imports(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None = None,
) -> dict[str, Any]:
    backend.file_preparation_gate = asyncio.Event()
    baseline = len(backend.file_uploads)
    layouts = []
    try:
        await cdp.evaluate(r"""
(() => {
  window.__dropImportFiles = (names) => {
    const transfer = new DataTransfer();
    names.forEach((name) => {
      const file = new File(['small test body'], name, {type: 'video/mp4'});
      // Exercise the picker's large-video admission without allocating GBs.
      Object.defineProperty(file, 'size', {value: 4 * 1024 ** 3});
      transfer.items.add(file);
    });
    const target = document.querySelector('[aria-label="Upload file for transcription"]');
    for (const type of ['dragenter', 'dragover', 'drop']) {
      target.dispatchEvent(new DragEvent(type, {bubbles: true, dataTransfer: transfer}));
    }
  };
  window.__dropImportFiles([
    'parallel-import-1-Live Steuergestaltung in 2026 SteuerMentoring mit einem sehr langen Dateinamen.mp4',
    'parallel-import-2.mp4', 'parallel-import-3.mp4'
  ]);
})()
""")
        await wait_for_interaction_state(
            cdp,
            label="parallel-file-preparation",
            timeout_sec=timeout_sec,
            expression="""({
              ok: document.querySelectorAll('.file-import-row[data-status="server_processing"]').length === 2
                && document.querySelectorAll('.file-import-row[data-status="queued"]').length === 1
            })""",
        )
        await cdp.evaluate("window.__dropImportFiles(['parallel-import-4.mp4','parallel-import-withdrawn.mp4'])")
        await wait_for_interaction_state(
            cdp,
            label="append-running-file-queue",
            timeout_sec=timeout_sec,
            expression="""({
              ok: document.querySelectorAll('.file-import-row[data-status="queued"]').length === 2
                && !document.querySelector('input[type="file"]').disabled
            })""",
        )
        await click_visible_target(
            cdp,
            label="show-all-preparations",
            selector='.file-import-more[aria-expanded="false"]',
            timeout_sec=timeout_sec,
        )
        expanded = await wait_for_interaction_state(
            cdp,
            label="waiting-file-actions",
            timeout_sec=timeout_sec,
            expression="""({
                ok:document.querySelectorAll('.file-import-row').length===5
                  && document.querySelectorAll('.file-import-row[data-status="queued"] button').length===3
                  && !document.querySelector('.file-import-row[data-status="server_processing"] button')
            })""",
        )
        await click_visible_target(
            cdp,
            label="withdraw-waiting-file",
            selector='button[aria-label="Remove parallel-import-withdrawn.mp4 from queue"]',
            timeout_sec=timeout_sec,
        )
        removed = await wait_for_interaction_state(
            cdp,
            label="withdrawn-file-focus",
            timeout_sec=timeout_sec,
            expression="""({
            ok: document.querySelectorAll('.file-import-row').length===4
             && !document.querySelector('.file-import-more')
             && document.activeElement?.ariaLabel === "Remove parallel-import-4.mp4 from queue"
        })""",
        )
        assert len(backend.file_uploads) - baseline == 2, "Import preparation concurrency exceeded two"
        await cdp.evaluate("document.querySelector('a[href=\"/settings\"]').click()")
        await wait_for_interaction_state(
            cdp, label="leave-import", timeout_sec=timeout_sec, expression="({ok: location.pathname === '/settings'})"
        )
        for event_type in ("mousePressed", "mouseReleased"):
            await cdp.call(
                "Input.dispatchMouseEvent",
                {
                    "type": event_type,
                    "x": 600,
                    "y": 300,
                    "button": "back",
                    "clickCount": 1,
                },
            )
        await wait_for_interaction_state(
            cdp,
            label="return-running-file-queue",
            timeout_sec=timeout_sec,
            expression="({ok: location.pathname === '/file' && document.querySelectorAll('.file-import-row').length === 4})",
        )
        for width, theme in ((1280, "light"), (960, "dark"), (390, "light")):
            await cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": 940,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            await cdp.evaluate(f"document.documentElement.classList.toggle('dark', {str(theme == 'dark').lower()})")
            await asyncio.sleep(0.2)
            layout = await cdp.evaluate("""(() => {
              const rows = [...document.querySelectorAll('.file-import-row')];
              const bars = [...document.querySelectorAll('.file-import-row .media-track')];
              return {
                ok: rows.length === 4 && bars.length === 2 && bars.every(bar=>!bar.hasAttribute('aria-valuenow'))
                  && rows.every(row => row.scrollWidth <= row.clientWidth + 1)
                  && bars.every(bar => getComputedStyle(bar).overflow === 'hidden')
                  && !document.querySelector('.file-import-list .wave-physics-loader'),
                rows: rows.length,
                horizontalOverflow: document.documentElement.scrollWidth > innerWidth + 1,
                indeterminateBars: bars.filter(bar => !bar.hasAttribute('aria-valuenow')).length,
              };
            })()""")
            assert layout["ok"] and not layout["horizontalOverflow"], f"Import layout overflow: {layout}"
            layout.update({"width": width, "theme": theme})
            if screenshot_dir is not None:
                layout["screenshot"] = await capture_page_screenshot(
                    cdp,
                    output_dir=screenshot_dir,
                    label=f"file-import-{width}-{theme}",
                )
            layouts.append(layout)
        await cdp.call(
            "Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]}
        )
        reduced = await cdp.evaluate("""[...document.querySelectorAll('.file-import-row .media-track > span')]
          .every(bar => getComputedStyle(bar).animationName === 'none')""")
        assert reduced, "Preparation motion must stop under reduced motion"
    finally:
        backend.file_preparation_gate.set()
        backend.file_preparation_gate = None
        await cdp.call("Emulation.setEmulatedMedia", {"features": []})
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": 1280,
                "height": 860,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )
        await cdp.evaluate("document.documentElement.classList.remove('dark')")
    await wait_for_interaction_state(
        cdp,
        label="parallel-file-imports-complete",
        timeout_sec=timeout_sec,
        expression="({ok: !document.querySelector('.file-import-row')})",
    )
    assert len(backend.file_uploads) - baseline == 4
    assert all(row["filename"] != "parallel-import-withdrawn.mp4" for row in backend.file_uploads[baseline:])
    errors = await cdp.evaluate("window.__scriberSmoke")
    assert not errors.get("consoleErrors") and not errors.get("pageErrors") and not errors.get("unhandledRejections"), (
        errors
    )
    return {
        "name": "parallel-file-imports",
        "ok": True,
        "layouts": layouts,
        "reducedMotion": reduced,
        "parallelPreparations": 2,
        "filesAccepted": 4,
        "waitingFileWithdrawn": expanded["ok"] and removed["ok"],
        "queueSurvivesNavigation": True,
    }


async def exercise_file_upload_error_interaction(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    drop_started = await cdp.evaluate(
        r"""
(() => {
  const dropzone = document.querySelector('[aria-label="Upload file for transcription"]');
  if (!dropzone) return { ok: false, reason: 'missing dropzone' };
  const file = new File([new Uint8Array([82, 73, 70, 70])], 'too-large-smoke.wav', { type: 'audio/wav' });
  const dataTransfer = new DataTransfer();
  dataTransfer.items.add(file);
  dropzone.dispatchEvent(new DragEvent('dragenter', { bubbles: true, dataTransfer }));
  dropzone.dispatchEvent(new DragEvent('dragover', { bubbles: true, dataTransfer }));
  dropzone.dispatchEvent(new DragEvent('drop', { bubbles: true, dataTransfer }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not drop_started or not drop_started.get("ok"):
        raise RuntimeError(f"Could not dispatch file upload error interaction: {drop_started}")

    state = await wait_for_interaction_state(
        cdp,
        label="file-upload-error",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const row = document.querySelector('.file-import-row[data-status="failed"]');
  const message = row?.querySelector('[role=alert]')?.innerText || '';
  const identifiesLimit = message.includes('File exceeds the import limit');
  const suggestsRemedy = message.includes('Export a smaller copy or split');
  const rawErrorShown = document.body.innerText.includes('Synthetic upload limit exceeded');
  return {
    ok: window.location.pathname === '/file' && identifiesLimit && suggestsRemedy && !rawErrorShown,
    route: window.location.pathname, identifiesLimit, suggestsRemedy, rawErrorShown
  };
})()
""",
    )
    await click_visible_target(
        cdp,
        label="dismiss-upload-failure",
        selector='.file-import-row[data-status="failed"] .file-import-remove',
        timeout_sec=timeout_sec,
    )
    await cdp.evaluate("""(() => {
        const input = document.querySelector('input[type="file"]');
        const transfer = new DataTransfer();
        transfer.items.add(new File(['sample'], 'unknown-smoke.wav', {type:'audio/wav'}));
        input.files=transfer.files;
        input.dispatchEvent(new Event('change', {bubbles:true}));
    })()""")
    uncertain = await wait_for_interaction_state(
        cdp,
        label="missing-upload-ack",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const row=document.querySelector('.file-import-row[data-status="unconfirmed"]');
          return {ok:!!row && row.textContent.includes('Start not confirmed')
            && row.textContent.includes('may already be running')
            && row.querySelector('.media-help-actions button')?.textContent.includes('Check history')
            && !row.querySelector('[role=progressbar]')};
        })()""",
    )
    await click_visible_target(
        cdp,
        label="check-before-duplicate",
        selector='.file-import-row[data-status="unconfirmed"] .media-help-actions button',
        timeout_sec=timeout_sec,
    )
    uncertain["history"] = await wait_for_interaction_state(
        cdp,
        label="safe-file-history-focus",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const target = document.activeElement;
            return {ok: target.matches(".media-queue,.transcription-history") && !target.matches('button'),
                    region:target.getAttribute("aria-label") || target.getAttribute("aria-labelledby")};
        })()""",
    )
    await click_visible_target(
        cdp,
        label="dismiss-unconfirmed-upload",
        selector='button[aria-label="Dismiss notice for unknown-smoke.wav"]',
        timeout_sec=timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="return-to-file-picker",
        timeout_sec=timeout_sec,
        expression="({ok: !document.querySelector('.file-import-row') && document.activeElement?.id==='file-open'})",
    )
    return {"name": "file-upload-error", "ok": True, "state": state, "unconfirmed": uncertain}


async def exercise_file_drop_interaction(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    drop_started = await cdp.evaluate(
        r"""
(() => {
  const dropzone = document.querySelector('[aria-label="Upload file for transcription"]');
  if (!dropzone) return { ok: false, reason: 'missing dropzone' };
  const file = new File([new Uint8Array([82, 73, 70, 70])], 'smoke.wav', { type: 'audio/wav' });
  const dataTransfer = new DataTransfer();
  dataTransfer.items.add(file);
  dropzone.dispatchEvent(new DragEvent('dragenter', { bubbles: true, dataTransfer }));
  dropzone.dispatchEvent(new DragEvent('dragover', { bubbles: true, dataTransfer }));
  dropzone.dispatchEvent(new DragEvent('drop', { bubbles: true, dataTransfer }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not drop_started or not drop_started.get("ok"):
        raise RuntimeError(f"Could not dispatch file drop interaction: {drop_started}")

    state = await wait_for_interaction_state(
        cdp,
        label="file-drop-upload",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: window.location.pathname === '/file' && text.includes('File uploaded') && text.includes('Transcription started'),
    route: window.location.pathname,
    hasUploadConfirmation: text.includes('File uploaded'),
    pickerEnabled: !document.querySelector('input[type="file"]')?.disabled
  };
})()
""",
    )
    return {"name": "file-drag-drop", "ok": True, "state": state}


async def exercise_debug_console_interaction(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    backend.support_bundle_count = 0
    await click_visible_target(
        cdp, label="show-log-settings", selector='button.debug-options[aria-expanded="false"]', timeout_sec=timeout_sec
    )
    initial = await cdp.evaluate(
        r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const stickyRoot = document.querySelector('.sticky');
  const dateInput = document.querySelector('input[type="date"]');
  const newestSwitch = document.querySelector('[aria-label="Show newest logs first"]');
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  return {
    ok: text.includes('Debug console sample error') && text.includes('Clear logs')
      && text.includes('Auto scroll') && text.includes('Newest first')
      && dateInput?.value === today && newestSwitch?.getAttribute('aria-checked') === 'true',
    sticky: stickyRoot ? getComputedStyle(stickyRoot).position === 'sticky' : false,
    dateFilterToday: dateInput ? dateInput.value === today : false,
    newestFirst: newestSwitch ? newestSwitch.getAttribute('aria-checked') === 'true' : false,
    hasErrorLog: text.includes('Debug console sample error')
  };
})()
""",
        timeout=5,
    )
    if not initial or not initial.get("ok"):
        raise RuntimeError(f"Debug console did not render sample logs: {initial}")

    refresh_before = backend.runtime_logs_count
    refresh_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.getAttribute('aria-label') || '') === 'Refresh logs');
  if (!button) return { ok: false, reason: 'missing refresh button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not refresh_started or not refresh_started.get("ok"):
        raise RuntimeError(f"Could not click debug refresh button: {refresh_started}")

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and backend.runtime_logs_count <= refresh_before:
        await asyncio.sleep(0.1)
    if backend.runtime_logs_count <= refresh_before:
        raise RuntimeError(
            "Debug refresh button did not request runtime logs. "
            f"Before={refresh_before}, after={backend.runtime_logs_count}"
        )

    refresh_state = await wait_for_interaction_state(
        cdp,
        label="debug-refresh-controls-refresh",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: text.includes('of 3') && text.includes('Debug console sample error'),
    hasAllEntries: text.includes('of 3'),
    hasErrorLog: text.includes('Debug console sample error')
  };
})()
""",
    )
    refresh_state["runtimeLogsBefore"] = refresh_before
    refresh_state["runtimeLogsAfter"] = backend.runtime_logs_count

    toggles_off = await wait_for_interaction_state(
        cdp,
        label="debug-refresh-controls-toggles-off",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const autoRefresh = document.querySelector('[aria-label="Toggle auto refresh"]');
  const autoScroll = document.querySelector('[aria-label="Toggle auto scroll"]');
  const newest = document.querySelector('[aria-label="Show newest logs first"]');
  if (!autoRefresh || !autoScroll || !newest) {
    return { ok: false, reason: 'missing debug switches' };
  }
  if (!window.__scriberSmokeDebugTogglesOffClicked) {
    window.__scriberSmokeDebugTogglesOffClicked = true;
    if (autoRefresh.getAttribute('aria-checked') === 'true') autoRefresh.click();
    if (autoScroll.getAttribute('aria-checked') === 'true') autoScroll.click();
    if (newest.getAttribute('aria-checked') === 'true') newest.click();
    return { ok: false, waitingForToggleState: true };
  }
  return {
    ok: autoRefresh.getAttribute('aria-checked') === 'false'
      && autoScroll.getAttribute('aria-checked') === 'false'
      && newest.getAttribute('aria-checked') === 'false',
    autoRefresh: autoRefresh.getAttribute('aria-checked'),
    autoScroll: autoScroll.getAttribute('aria-checked'),
    newestFirst: newest.getAttribute('aria-checked')
  };
})()
""",
    )

    toggles_on = await wait_for_interaction_state(
        cdp,
        label="debug-refresh-controls-toggles-on",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const autoRefresh = document.querySelector('[aria-label="Toggle auto refresh"]');
  const autoScroll = document.querySelector('[aria-label="Toggle auto scroll"]');
  const newest = document.querySelector('[aria-label="Show newest logs first"]');
  if (!autoRefresh || !autoScroll || !newest) {
    return { ok: false, reason: 'missing debug switches' };
  }
  if (!window.__scriberSmokeDebugTogglesOnClicked) {
    window.__scriberSmokeDebugTogglesOnClicked = true;
    if (autoRefresh.getAttribute('aria-checked') !== 'true') autoRefresh.click();
    if (autoScroll.getAttribute('aria-checked') !== 'true') autoScroll.click();
    if (newest.getAttribute('aria-checked') !== 'true') newest.click();
    return { ok: false, waitingForToggleState: true };
  }
  return {
    ok: autoRefresh.getAttribute('aria-checked') === 'true'
      && autoScroll.getAttribute('aria-checked') === 'true'
      && newest.getAttribute('aria-checked') === 'true',
    autoRefresh: autoRefresh.getAttribute('aria-checked'),
    autoScroll: autoScroll.getAttribute('aria-checked'),
    newestFirst: newest.getAttribute('aria-checked')
  };
})()
""",
    )

    await click_visible_target(
        cdp, label="hide-log-settings", selector='button.debug-options[aria-expanded="true"]', timeout_sec=timeout_sec
    )
    if backend.diagnostic_requests != 0:
        raise RuntimeError("The closed diagnostic dialog requested post-processing details")
    await click_visible_target(cdp, label="show-log-timings", selector="button.debug-timings", timeout_sec=timeout_sec)
    timings = await wait_for_interaction_state(
        cdp,
        label="log-timings",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const panel = document.querySelector('.diagnostic-dialog');
  return {ok: !!panel && panel.innerText.includes('offline-demo') && panel.innerText.includes('127 ms')
    && panel.scrollWidth <= panel.clientWidth + 1
    && panel.querySelectorAll('.diagnostic-samples dd').length === 3};
})()
""",
    )
    timings["requests"] = backend.diagnostic_requests
    if screenshot_dir:
        timings["screenshot"] = await capture_page_screenshot(
            cdp, output_dir=screenshot_dir, label="log-timings", reset_scroll=False
        )
    await click_visible_target(
        cdp, label="close-log-timings", selector=".diagnostic-dialog > button", text="Close", timeout_sec=timeout_sec
    )
    await click_visible_target(
        cdp, label="filter-log-error", selector='button[data-level="error"]', timeout_sec=timeout_sec
    )
    errors = await wait_for_interaction_state(
        cdp,
        label="only-log-errors",
        timeout_sec=timeout_sec,
        expression=r"""
(() => ({ok: document.querySelectorAll('.debug-log-row').length === 1
  && !!document.querySelector('.debug-log-row[data-level="error"]')}))()
""",
    )
    await click_visible_target(
        cdp, label="reset-log-level", selector='button[data-level="error"]', timeout_sec=timeout_sec
    )

    filter_state = await wait_for_interaction_state(
        cdp,
        label="debug-refresh-controls-filter",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Filter logs"]');
  if (!input) return { ok: false, reason: 'missing filter input' };
  if (input.value !== 'warning') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, 'warning');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForFilter: true };
  }
  const text = document.body ? document.body.innerText : '';
  return {
    ok: /1 of 3 logs visible/i.test(text)
      && text.includes('Debug console sample warning')
      && !text.includes('Debug console sample error'),
    hasOneEntry: /1 of 3 logs visible/i.test(text),
    hasWarningLog: text.includes('Debug console sample warning'),
    errorHidden: !text.includes('Debug console sample error')
  };
})()
""",
    )

    reset_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.textContent || '').trim() === 'Reset');
  if (!button) return { ok: false, reason: 'missing reset filters button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not reset_started or not reset_started.get("ok"):
        raise RuntimeError(f"Could not reset debug filters: {reset_started}")

    reset_state = await wait_for_interaction_state(
        cdp,
        label="debug-refresh-controls-reset",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Filter logs"]');
  const text = document.body ? document.body.innerText : '';
  return {
    ok: input
      && input.value === ''
      && text.includes('of 3')
      && text.includes('Debug console sample error')
      && text.includes('Debug console sample warning'),
    filterValue: input ? input.value : null,
    hasAllEntries: text.includes('of 3'),
    hasErrorLog: text.includes('Debug console sample error'),
    hasWarningLog: text.includes('Debug console sample warning')
  };
})()
""",
    )
    refresh_controls = {
        "refresh": refresh_state,
        "togglesOff": toggles_off,
        "togglesOn": toggles_on,
        "filter": filter_state,
        "reset": reset_state,
    }

    spy_setup = await cdp.evaluate(
        r"""
(() => {
  const writes = [];
  const downloads = [];
  const objectUrls = [];
  const clipboard = { writeText: async (value) => { writes.push(String(value)); } };
  window.__scriberSmokeDebugClipboardWrites = writes;
  window.__scriberSmokeDebugDownloads = downloads;
  window.__scriberSmokeDebugObjectUrls = objectUrls;
  let clipboardStubbed = false;
  try {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: clipboard
    });
    clipboardStubbed = true;
  } catch (error) {
    try {
      Object.defineProperty(Navigator.prototype, 'clipboard', {
        configurable: true,
        get: () => clipboard
      });
      clipboardStubbed = true;
    } catch (_fallbackError) {
      window.__scriberSmokeDebugClipboardStubError = String(error);
    }
  }
  window.__scriberSmokeDebugOriginalCreateObjectURL = URL.createObjectURL;
  window.__scriberSmokeDebugOriginalRevokeObjectURL = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => {
    objectUrls.push({ type: String(blob?.type || ''), size: Number(blob?.size || 0) });
    return 'blob:scriber-debug-support-bundle';
  };
  URL.revokeObjectURL = (url) => {
    window.__scriberSmokeDebugRevokedUrl = String(url);
  };
  if (!window.__scriberSmokeDebugOriginalAnchorClick) {
    window.__scriberSmokeDebugOriginalAnchorClick = HTMLAnchorElement.prototype.click;
  }
  HTMLAnchorElement.prototype.click = function() {
    downloads.push({
      href: String(this.href || ''),
      download: String(this.download || '')
    });
  };
  return { ok: true, clipboardStubbed };
})()
""",
        timeout=5,
    )
    if not spy_setup or not spy_setup.get("ok"):
        raise RuntimeError(f"Could not install debug console spies: {spy_setup}")

    copy_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.getAttribute('aria-label') || '') === 'Copy visible logs');
  if (!button) return { ok: false, reason: 'missing copy button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not copy_started or not copy_started.get("ok"):
        raise RuntimeError(f"Could not click debug copy button: {copy_started}")

    copied = await wait_for_interaction_state(
        cdp,
        label="debug-copy-visible",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const writes = window.__scriberSmokeDebugClipboardWrites || [];
  const text = document.body ? document.body.innerText : '';
  const copiedText = writes.join('\n');
  return {
    ok: writes.length === 1
      && copiedText.includes('Debug console sample error OPENAI_API_KEY=[REDACTED]')
      && copiedText.includes('ui-debug-sample.log:3')
      && text.includes('Copied 3 visible log entries.'),
    writes,
    hasRedactedSecret: copiedText.includes('OPENAI_API_KEY=[REDACTED]'),
    hasActionStatus: text.includes('Copied 3 visible log entries.')
  };
})()
""",
    )

    support_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.getAttribute('aria-label') || '') === 'Download support bundle');
  if (!button) return { ok: false, reason: 'missing support bundle button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not support_started or not support_started.get("ok"):
        raise RuntimeError(f"Could not click debug support bundle button: {support_started}")

    support = await wait_for_interaction_state(
        cdp,
        label="debug-support-bundle",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const downloads = window.__scriberSmokeDebugDownloads || [];
  const objectUrls = window.__scriberSmokeDebugObjectUrls || [];
  const text = document.body ? document.body.innerText : '';
  return {
    ok: downloads.some((item) => String(item.download || '').endsWith('.zip'))
      && objectUrls.some((item) => item.type === 'application/zip' && item.size > 0)
      && text.includes('Support bundle downloaded as'),
    downloads,
    objectUrls,
    revokedUrl: window.__scriberSmokeDebugRevokedUrl || '',
    hasActionStatus: text.includes('Support bundle downloaded as')
  };
})()
""",
    )
    support["backendPostCount"] = backend.support_bundle_count
    if backend.support_bundle_count < 1:
        raise RuntimeError("Support bundle action did not call synthetic backend")

    clear_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => node.getAttribute('aria-label') === 'Clear view');
  if (!button) return { ok: false, reason: 'missing clear button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not clear_started or not clear_started.get("ok"):
        raise RuntimeError(f"Could not click debug clear button: {clear_started}")

    cleared = await wait_for_interaction_state(
        cdp,
        label="debug-clear",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: text.includes('No matching events') && text.includes('Cleared') && !text.includes('Debug console sample error'),
    hasEmptyState: text.includes('No matching events'),
    hasActionStatus: text.includes('Cleared'),
    errorLogStillVisible: text.includes('Debug console sample error')
  };
})()
""",
    )
    await click_visible_target(
        cdp, label="restore-log-view", selector=".debug-log-tools button", text="Restore view", timeout_sec=timeout_sec
    )
    restored = await wait_for_interaction_state(
        cdp,
        label="all-logs-restored",
        timeout_sec=timeout_sec,
        expression=r"""
(() => ({ok: document.querySelectorAll('.debug-log-row').length === 3
  && !!document.querySelector('.debug-log-row[data-level="error"]')}))()
""",
    )
    if backend.runtime_logs_deleted:
        raise RuntimeError("View-only action erased the underlying log files")
    return {
        "name": "debug-console-actions",
        "timings": timings,
        "errorFilter": errors,
        "restored": restored,
        "ok": True,
        "initial": initial,
        "refreshControls": refresh_controls,
        "spySetup": spy_setup,
        "copied": copied,
        "supportBundle": support,
        "cleared": cleared,
    }


async def exercise_transcript_processing_refresh(cdp: CdpClient, *, timeout_sec: float) -> dict[str, Any]:
    state = await wait_for_interaction_state(
        cdp,
        label="transcript-processing-refresh",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const youtubeLink = document.querySelector('a[data-testid="youtube-source-link"]');
  const youtubeLinkStyle = youtubeLink ? getComputedStyle(youtubeLink) : null;
  const youtubeLinkRect = youtubeLink ? youtubeLink.getBoundingClientRect() : null;
  const youtubeLinkVisible = !!youtubeLink
    && youtubeLinkStyle?.display !== 'none'
    && youtubeLinkStyle?.visibility !== 'hidden'
    && Number(youtubeLinkRect?.width || 0) > 0
    && Number(youtubeLinkRect?.height || 0) > 0;
  const youtubeLinkLabel = youtubeLink?.getAttribute('aria-label') || '';
  return {
    ok: text.includes('Synthetic completed summary after YouTube processing.')
      && !text.includes('Download complete')
      && !text.includes('Time elapsed')
      && youtubeLinkVisible
      && youtubeLinkLabel === 'Open on YouTube',
    hasCompletedSummary: text.includes('Synthetic completed summary after YouTube processing.'),
    hasStaleDownloadStep: text.includes('Download complete'),
    hasProcessingElapsed: text.includes('Time elapsed'),
    youtubeLinkVisible,
    youtubeLinkLabel,
    route: window.location.pathname
  };
})()
""",
    )
    return {"name": "transcript-processing-refresh", "ok": True, "state": state}


async def exercise_transcript_cancel_action(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    transcript_id = "youtube-cancel-smoke"
    backend.canceled_transcripts.discard(transcript_id)
    backend.cancel_counts.pop(transcript_id, None)
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/{transcript_id}"}, timeout=10)
    initial_state = await wait_for_route_ready(
        cdp,
        route=f"/transcript/{transcript_id}",
        expected_text=[
            "Synthetic Cancel Processing",
            "Downloading audio",
            "Time elapsed",
            "Stop",
        ],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )
    elapsed_state = await wait_for_interaction_state(
        cdp,
        label="transcript-current-attempt-elapsed",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const elapsed = (/Time elapsed\s*([0-9:]+)/.exec(text) || [])[1] || '';
  return {
    ok: elapsed.split(':').length === 2,
    elapsed,
    hasLegacyCreatedAtOverflow: elapsed.split(':').length > 2
  };
})()
""",
    )

    stop_started = await cdp.evaluate(
        r"""
(() => {
  const button = Array.from(document.querySelectorAll('button'))
    .find((node) => (node.textContent || '').trim() === 'Stop');
  if (!button) return { ok: false, reason: 'missing stop button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not stop_started or not stop_started.get("ok"):
        raise RuntimeError(f"Could not click transcript Stop button: {stop_started}")

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline and backend.cancel_counts.get(transcript_id, 0) < 1:
        await asyncio.sleep(0.1)
    if backend.cancel_counts.get(transcript_id, 0) < 1:
        raise RuntimeError("Transcript Stop button did not call the synthetic cancel endpoint")

    stopped_state = await wait_for_interaction_state(
        cdp,
        label="transcript-cancel-action",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const stopButtonStillVisible = Array.from(document.querySelectorAll('button'))
    .some((node) => (node.textContent || '').trim() === 'Stop');
  return {
    ok: text.includes('Stop request confirmed')
      && text.includes('Synthetic Cancel Processing')
      && !text.includes('Downloading audio')
      && !text.includes('Time elapsed')
      && !stopButtonStillVisible,
    route: window.location.pathname,
    hasToast: text.includes('Stop request confirmed'),
    hasTitle: text.includes('Synthetic Cancel Processing'),
    processingBannerHidden: !text.includes('Downloading audio') && !text.includes('Time elapsed'),
    stopButtonStillVisible
  };
})()
""",
    )
    stopped_state["backendCancelCount"] = backend.cancel_counts.get(transcript_id, 0)
    return {
        "name": "transcript-cancel-action",
        "ok": True,
        "initial": initial_state,
        "elapsed": elapsed_state,
        "stopped": stopped_state,
    }


async def exercise_transcript_detail_actions(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    backend: FrontendSmokeBackend,
    timeout_sec: float,
) -> dict[str, Any]:
    backend.settings_get_count = 0
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/mic-00001"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/transcript/mic-00001",
        expected_text=ROUTE_EXPECTATIONS["/transcript/mic-00001"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )
    deadline = time.monotonic() + timeout_sec
    while backend.settings_get_count == 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    settings_request_state = {
        # One request is the app-wide bootstrap. The transcript detail must not
        # add a second request for a mic transcript.
        "ok": backend.settings_get_count == 1,
        "settingsGetCount": backend.settings_get_count,
        "bootstrapOnly": backend.settings_get_count == 1,
    }
    if not settings_request_state["ok"]:
        raise RuntimeError(
            "Mic transcript detail added settings traffic beyond bootstrap: "
            f"{backend.settings_get_count} total request(s)"
        )
    layout_state = await cdp.evaluate(
        r"""
(() => {
  const header = document.querySelector('[data-transcript-detail-header="true"]');
  const content = document.querySelector('.transcript-detail-shell');
  if (!header || !content) {
    return {
      ok: false,
      reason: !header ? 'missing transcript detail header hook' : 'missing transcript detail content shell'
    };
  }
  const round = (value) => Math.round(value * 100) / 100;
  const headerRect = header.getBoundingClientRect();
  const contentRect = content.getBoundingClientRect();
  const headerStyles = getComputedStyle(header);
  const borderRadius = parseFloat(headerStyles.borderTopLeftRadius) || 0;
  const leftDelta = Math.abs(headerRect.left - contentRect.left);
  const widthDelta = Math.abs(headerRect.width - contentRect.width);
  return {
    ok: leftDelta <= 2 && widthDelta <= 2 && borderRadius <= 1 && headerStyles.boxShadow === 'none',
    headerWidth: round(headerRect.width),
    contentWidth: round(contentRect.width),
    leftDelta: round(leftDelta),
    widthDelta: round(widthDelta),
    borderRadius: round(borderRadius),
    boxShadow: headerStyles.boxShadow
  };
})()
""",
        timeout=5,
    )
    if not layout_state or not layout_state.get("ok"):
        raise RuntimeError(f"Transcript detail header does not align with its content shell: {layout_state}")
    detail_requests_before_generic_update = backend.transcript_detail_counts.get("mic-00001", 0)
    await backend.broadcast_history_updated()
    deadline = time.monotonic() + timeout_sec
    while (
        time.monotonic() < deadline
        and backend.transcript_detail_counts.get("mic-00001", 0) <= detail_requests_before_generic_update
    ):
        await asyncio.sleep(0.05)
    detail_requests_after_generic_update = backend.transcript_detail_counts.get("mic-00001", 0)
    generic_refresh_state = {
        "ok": detail_requests_after_generic_update > detail_requests_before_generic_update,
        "before": detail_requests_before_generic_update,
        "after": detail_requests_after_generic_update,
    }
    if not generic_refresh_state["ok"]:
        raise RuntimeError("Generic history_updated event did not refresh the active transcript detail")

    setup_state = await cdp.evaluate(
        r"""
(() => {
  const writes = [];
  const downloads = [];
  const clipboard = { writeText: async (value) => { writes.push(String(value)); } };
  window.__scriberSmokeDetailClipboardWrites = writes;
  window.__scriberSmokeDetailDownloads = downloads;
  window.__scriberSmokeDetailOriginalAnchorClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (this.download) {
      downloads.push({ name: String(this.download), href: String(this.href) });
      return;
    }
    return window.__scriberSmokeDetailOriginalAnchorClick.call(this);
  };
  let clipboardStubbed = false;
  try {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: clipboard
    });
    clipboardStubbed = true;
  } catch (error) {
    try {
      Object.defineProperty(Navigator.prototype, 'clipboard', {
        configurable: true,
        get: () => clipboard
      });
      clipboardStubbed = true;
    } catch (_fallbackError) {
      window.__scriberSmokeDetailClipboardStubError = String(error);
    }
  }
  window.__scriberSmokeDetailClipboardStubbed = clipboardStubbed;
  return { ok: true, clipboardStubbed };
})()
""",
        timeout=5,
    )
    if not setup_state or not setup_state.get("ok"):
        raise RuntimeError(f"Could not install transcript detail action spies: {setup_state}")

    copy_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-copy",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  if (!window.__scriberSmokeDetailCopyStarted) {
    const transcriptButton = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Copy transcript'));
    const summaryButton = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Copy summary'));
    if (!transcriptButton || !summaryButton) {
      return {
        ok: false,
        reason: 'missing copy buttons',
        hasTranscriptButton: !!transcriptButton,
        hasSummaryButton: !!summaryButton
      };
    }
    window.__scriberSmokeDetailCopyStarted = true;
    transcriptButton.click();
    summaryButton.click();
    return { ok: false, waitingForCopy: true };
  }
  const writes = window.__scriberSmokeDetailClipboardWrites || [];
  return {
    ok: writes.some((value) => value.includes('synthetic transcript used by the frontend browser smoke test'))
      && writes.some((value) => value.includes('Synthetic summary for browser smoke.')),
    writes,
    clipboardStubbed: !!window.__scriberSmokeDetailClipboardStubbed,
    toastVisible: (document.body?.innerText || '').includes('Copied to Clipboard')
  };
})()
""",
    )

    copy_failure_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-copy-failure",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  if (!window.__scriberSmokeDetailCopyFailureStarted) {
    const failingClipboard = { writeText: async () => { throw new Error('synthetic clipboard denial'); } };
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: failingClipboard
      });
    } catch (_error) {
      Object.defineProperty(Navigator.prototype, 'clipboard', {
        configurable: true,
        get: () => failingClipboard
      });
    }
    const button = Array.from(document.querySelectorAll('button'))
      .find((node) => {
        const label = node.textContent || '';
        return label.includes('Copy transcript') || label.includes('Copied!');
      });
    if (!button) return { ok: false, reason: 'missing transcript copy button' };
    window.__scriberSmokeDetailCopyFailureStarted = true;
    button.click();
    return { ok: false, waitingForFailureToast: true };
  }
  const text = document.body ? document.body.innerText : '';
  return {
    ok: text.includes('Copy failed') && text.includes('could not access the clipboard'),
    hasFailureToast: text.includes('Copy failed'),
    hasFailureDescription: text.includes('could not access the clipboard')
  };
})()
""",
    )

    export_pdf_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-export-pdf",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const activate = (node) => {
    node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
    node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0 }));
    node.click();
  };
  const downloads = window.__scriberSmokeDetailDownloads || [];
  if (!window.__scriberSmokePdfExportClicked) {
    const exportButton = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Export'));
    if (!exportButton) return { ok: false, reason: 'missing export button' };
    window.__scriberSmokePdfExportClicked = true;
    activate(exportButton);
    return { ok: false, waitingForMenu: true };
  }
  if (!window.__scriberSmokePdfMenuClicked) {
    const pdfItem = Array.from(document.querySelectorAll('[role="menuitem"]'))
      .find((node) => (node.textContent || '').includes('Export as PDF'));
    if (!pdfItem) return { ok: false, reason: 'missing pdf export menu item' };
    window.__scriberSmokePdfMenuClicked = true;
    activate(pdfItem);
    return { ok: false, waitingForPdfDownload: true };
  }
  return {
    ok: downloads.some((item) => String(item.name).toLowerCase().endsWith('.pdf')),
    downloads
  };
})()
""",
    )

    export_docx_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-export-docx",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const activate = (node) => {
    node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
    node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0 }));
    node.click();
  };
  const downloads = window.__scriberSmokeDetailDownloads || [];
  if (!window.__scriberSmokeDocxExportClicked) {
    const exportButton = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Export'));
    if (!exportButton) return { ok: false, reason: 'missing export button' };
    if (exportButton.disabled || document.querySelector('[role="menu"]')) return { ok: false, reason: 'pdf export still running' };
    window.__scriberSmokeDocxExportClicked = true;
    activate(exportButton);
    return { ok: false, waitingForMenu: true };
  }
  if (!window.__scriberSmokeDocxMenuClicked) {
    const docxItem = Array.from(document.querySelectorAll('[role="menuitem"]'))
      .find((node) => (node.textContent || '').includes('Export as DOCX'));
    if (!docxItem) return { ok: false, reason: 'missing docx export menu item' };
    window.__scriberSmokeDocxMenuClicked = true;
    activate(docxItem);
    return { ok: false, waitingForDocxDownload: true };
  }
  return {
    ok: downloads.some((item) => String(item.name).toLowerCase().endsWith('.docx')),
    downloads
  };
})()
""",
    )

    export_spy_state = await cdp.evaluate(
        r"""
(() => {
  const downloads = Array.from(window.__scriberSmokeDetailDownloads || []);
  if (window.__scriberSmokeDetailOriginalAnchorClick) {
    HTMLAnchorElement.prototype.click = window.__scriberSmokeDetailOriginalAnchorClick;
    delete window.__scriberSmokeDetailOriginalAnchorClick;
  }
  delete window.__scriberSmokeDetailDownloads;
  return {
    ok: downloads.some((item) => String(item.name).toLowerCase().endsWith('.pdf'))
      && downloads.some((item) => String(item.name).toLowerCase().endsWith('.docx')),
    downloads
  };
})()
""",
        timeout=5,
    )
    expected_exports = [
        {"id": "mic-00001", "format": "pdf"},
        {"id": "mic-00001", "format": "docx"},
    ]
    if not export_spy_state or not export_spy_state.get("ok") or backend.transcript_exports != expected_exports:
        raise RuntimeError(
            "Transcript exports did not traverse the fetch/download path: "
            f"downloads={export_spy_state}, backend={backend.transcript_exports}"
        )

    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/mic-no-summary-smoke"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/transcript/mic-no-summary-smoke",
        expected_text=ROUTE_EXPECTATIONS["/transcript/mic-no-summary-smoke"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )
    summarize_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-summarize",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  if (!window.__scriberSmokeSummarizeClicked) {
    const button = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').trim() === 'Summarize');
    if (!button) {
      return {
        ok: false,
        reason: 'missing summarize ready state',
        hasButton: !!button,
        hasGeneratedSummary: text.includes('Synthetic manual summary generated by browser smoke.')
      };
    }
    window.__scriberSmokeSummarizeClicked = true;
    button.click();
    return { ok: false, waitingForSummary: true };
  }
  return {
    ok: text.includes('Synthetic manual summary generated by browser smoke.')
      && text.includes('Summary generated'),
    hasGeneratedSummary: text.includes('Synthetic manual summary generated by browser smoke.'),
    hasToast: text.includes('Summary generated')
  };
})()
""",
    )

    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/mic-summary-failed-smoke"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/transcript/mic-summary-failed-smoke",
        expected_text=ROUTE_EXPECTATIONS["/transcript/mic-summary-failed-smoke"],
        expect_history_virtualized=False,
        timeout_sec=timeout_sec,
    )
    retry_state = await wait_for_interaction_state(
        cdp,
        label="transcript-detail-retry-summary",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  if (!window.__scriberSmokeRetrySummaryClicked) {
    const button = Array.from(document.querySelectorAll('button'))
      .find((node) => (node.textContent || '').includes('Retry Summary'));
    if (!button || !text.includes('Summary generation failed')) {
      return {
        ok: false,
        reason: 'missing retry summary ready state',
        hasButton: !!button,
        hasFailedState: text.includes('Summary generation failed')
      };
    }
    window.__scriberSmokeRetrySummaryClicked = true;
    button.click();
    return { ok: false, waitingForRetrySummary: true };
  }
  return {
    ok: text.includes('Synthetic retry summary generated by browser smoke.')
      && text.includes('Summary generated')
      && !text.includes('Summary generation failed'),
    hasRetrySummary: text.includes('Synthetic retry summary generated by browser smoke.'),
    failedStateCleared: !text.includes('Summary generation failed'),
    hasToast: text.includes('Summary generated')
  };
})()
""",
    )

    return {
        "name": "transcript-detail-actions",
        "ok": True,
        "micSettingsRequests": settings_request_state,
        "layout": layout_state,
        "genericHistoryRefresh": generic_refresh_state,
        "spySetup": setup_state,
        "copy": copy_state,
        "copyFailure": copy_failure_state,
        "exportPdf": export_pdf_state,
        "exportDocx": export_docx_state,
        "exportDownloads": export_spy_state,
        "exports": list(backend.transcript_exports),
        "summarize": summarize_state,
        "retrySummary": retry_state,
    }


async def exercise_rapid_theme_change(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
) -> dict[str, Any]:
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/",
        expected_text=ROUTE_EXPECTATIONS["/"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )
    await cdp.call(
        "Emulation.setEmulatedMedia",
        {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]},
        timeout=5,
    )
    # A browser may defer a native view-transition callback until after a
    # second press. Both presses must count, including with the sidebar folded.
    rapid = await cdp.evaluate(r"""(async () => {
        const button=document.querySelector('button.magic-theme-toggle');
        const startedDark=document.documentElement.classList.contains('dark');
        button.focus();
        button.click();
        button.click();
        await new Promise(resolve=>requestAnimationFrame(resolve));
        return {startedDark, stored:localStorage.getItem('scriber-theme'),native:!!document.startViewTransition};
    })()""")
    if rapid["stored"] != ("dark" if rapid["startedDark"] else "light"):
        raise RuntimeError(f"Second press did not reverse the theme: {rapid}")
    settled = await wait_for_interaction_state(
        cdp,
        label="native-theme-change",
        timeout_sec=timeout_sec,
        expression=r"""
    (() => {
      const button=document.querySelector('button.magic-theme-toggle');
      const root=document.documentElement;
      const dark=root.classList.contains('dark');
      const sky=button.querySelector('.theme-sky').getBoundingClientRect();
      const disc=button.querySelector('.theme-disc').getBoundingClientRect();
      const center=disc.x+disc.width/2;
      const delta=Math.abs(center-(dark?sky.right-sky.height/2:sky.left+sky.height/2));
      return {ok:!root.dataset.themeRevealActive && document.activeElement===button
        && button.ariaChecked===String(dark) && delta<.1 && localStorage.getItem('scriber-theme')===(dark?'dark':'light'),
        dark,delta};
    })()""",
    )
    initial = await cdp.evaluate(
        r"""
(() => {
  const toggle = document.querySelector('button.magic-theme-toggle[role="switch"]');
  if (!toggle) return { ok: false, reason: 'missing theme toggle' };
  window.__scriberSmokeOriginalStartViewTransition = document.startViewTransition;
  Object.defineProperty(document, 'startViewTransition', {
    configurable: true,
    value: undefined
  });
  const startedDark = document.documentElement.classList.contains('dark');
  window.__scriberSmokeThemeStartedDark = startedDark;
  toggle.click();
  return { ok: true, startedDark };
})()
""",
        timeout=5,
    )
    if not initial or not initial.get("ok"):
        raise RuntimeError(f"Could not start rapid theme-change smoke: {initial}")

    first_toggle = await wait_for_interaction_state(
        cdp,
        label="rapid-theme-change-first-toggle",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const startedDark = !!window.__scriberSmokeThemeStartedDark;
  const currentDark = document.documentElement.classList.contains('dark');
  const storedTheme = window.localStorage.getItem('scriber-theme') || '';
  const expectedStoredTheme = startedDark ? 'light' : 'dark';
  return {
    ok: currentDark !== startedDark && storedTheme === expectedStoredTheme,
    startedDark,
    currentDark,
    storedTheme,
    expectedStoredTheme
  };
})()
""",
    )

    await cdp.call(
        "Emulation.setEmulatedMedia",
        {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]},
        timeout=5,
    )
    selection = await wait_for_interaction_state(
        cdp,
        label="rapid-theme-change-selection",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const activate = (node) => {
    node.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0 }));
    node.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'mouse', button: 0 }));
    node.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0 }));
    node.click();
  };
  const toggle = document.querySelector('button.magic-theme-toggle[role="switch"]');
  if (!toggle) return { ok: false, reason: 'missing theme toggle' };
  const target = window.__scriberSmokeThemeStartedDark ? 'dark' : 'light';
  activate(toggle);
  return { ok: true, target };
})()
""",
    )

    await asyncio.sleep(0.8)
    final_state = await cdp.evaluate(
        r"""
(() => {
  const startedDark = !!window.__scriberSmokeThemeStartedDark;
  const finalDark = document.documentElement.classList.contains('dark');
  const storedTheme = window.localStorage.getItem('scriber-theme') || '';
  const expectedStoredTheme = startedDark ? 'dark' : 'light';
  const revealActive = document.documentElement.dataset.themeRevealActive === 'true';
  const overlays = document.querySelectorAll('.theme-reveal-overlay').length;
  const original = window.__scriberSmokeOriginalStartViewTransition;
  if (original) {
    Object.defineProperty(document, 'startViewTransition', {
      configurable: true,
      value: original
    });
  } else {
    delete document.startViewTransition;
  }
  return {
    ok: finalDark === startedDark
      && storedTheme === expectedStoredTheme
      && !revealActive
      && overlays === 0,
    startedDark,
    finalDark,
    storedTheme,
    expectedStoredTheme,
    revealActive,
    overlays
  };
})()
""",
        timeout=5,
    )
    await cdp.call("Emulation.setEmulatedMedia", {"features": []}, timeout=5)
    if not final_state or not final_state.get("ok"):
        raise RuntimeError(f"Rapid theme change resolved to stale state: {final_state}")
    return {
        "name": "rapid-theme-change",
        "nativeSwitch": {**rapid, **settled},
        "ok": True,
        "initial": initial,
        "firstToggle": first_toggle,
        "selection": selection,
        "final": final_state,
    }


async def exercise_history_return(cdp: CdpClient, *, timeout_sec: float, filtered: bool) -> dict[str, Any]:
    """Reopen a filtered result or a row several virtual screens down and go back."""
    suffix = "filtered" if filtered else "scrolled"
    await wait_for_interaction_state(
        cdp,
        label=f"history-open-{suffix}",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const scroller = document.querySelector('[data-app-scroll-container]');
  if (!scroller) return { ok: false };
  const filtered = new URLSearchParams(location.search).has('q');
  if (!filtered && scroller.scrollTop < 3000) {
    scroller.scrollTop = 3200;
    return { ok: false, waitingForScroll: true };
  }
  const top = scroller.getBoundingClientRect().top;
  const card = Array.from(scroller.querySelectorAll('[data-history-id]')).find((node) => {
    const rect = node.getBoundingClientRect();
    return rect.top >= top + 120 && rect.bottom < scroller.getBoundingClientRect().bottom;
  });
  const button = card?.querySelector("h3 button");
  if (!button || card.closest("[inert]")) return { ok: false };
  window.__scriberReturnTarget = {
    id: card.dataset.historyId,
    top: card.getBoundingClientRect().top - top
  };
  button.focus({ preventScroll: true });
  button.click();
  return { ok: true };
})()
""",
    )
    await wait_for_interaction_state(
        cdp,
        label=f"history-go-back-{suffix}",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const back = document.querySelector('a[aria-label="Go back"]');
  if (!back || location.pathname !== "/transcript/" + window.__scriberReturnTarget.id) return { ok: false };
  back.click();
  return { ok: true };
})()
""",
    )
    return await wait_for_interaction_state(
        cdp,
        label=f"history-restored-{suffix}",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const expected = window.__scriberReturnTarget;
  const card = document.activeElement?.closest('[data-history-id]');
  const scroller = document.querySelector('[data-app-scroll-container]');
  const search = document.querySelector('input[aria-label="Search recording history"]');
  const view = card?.closest('[data-history-view]')?.dataset.historyView;
  const delta = scroller && card
    ? Math.abs(card.getBoundingClientRect().top - scroller.getBoundingClientRect().top - expected.top)
    : null;
  if (delta !== null && !expected.measured) {
    requestAnimationFrame(() => { expected.measured = true; });
    return { ok: false, waitingForMeasurement: true };
  }
  return {
    ok: location.pathname === '/' && card?.dataset.historyId === expected.id && view === 'list'
      && search?.value === EXPECTED_QUERY && delta !== null && delta <= 3,
    view, delta, scrollTop: scroller?.scrollTop, focusedId: card?.dataset.historyId,
    query: search?.value, expected, route: location.pathname
  };
})()
""".replace("EXPECTED_QUERY", json.dumps("00002" if filtered else "")),
    )


async def exercise_history_interactions(
    cdp: CdpClient,
    *,
    backend: FrontendSmokeBackend,
    frontend_base_url: str,
    timeout_sec: float,
) -> dict[str, Any]:
    initial_state = await wait_for_interaction_state(
        cdp,
        label="history-initial",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  const scroll = root?.closest('[data-app-scroll-container]');
  const text = document.body ? document.body.innerText : '';
  const visibleTitles = Array.from(document.querySelectorAll('.perf-scroll-item'))
    .slice(0, 5)
    .map((node) => (node.textContent || '').trim().slice(0, 120));
  return {
    ok: !!root
      && document.querySelectorAll('.perf-scroll-item').length > 0
      && text.includes('Synthetic Recording 00001'),
    view: root?.getAttribute('data-history-view') || '',
    visibleCards: document.querySelectorAll('.perf-scroll-item').length,
    hasFirstRecording: text.includes('Synthetic Recording 00001'),
    scrollTop: scroll?.scrollTop || 0,
    visibleTitles
  };
})()
""",
    )

    history_requests_before_reconnect = sum(
        1 for entry in backend.request_log if entry.get("path") == "/api/transcripts" and entry.get("type") == "mic"
    )
    disconnected_sockets = await backend.disconnect_websockets()
    reconnect_deadline = time.monotonic() + timeout_sec
    reconnect_state: dict[str, Any] = {}
    while time.monotonic() < reconnect_deadline:
        history_requests_after_reconnect = sum(
            1 for entry in backend.request_log if entry.get("path") == "/api/transcripts" and entry.get("type") == "mic"
        )
        has_reconnected_socket = any(ws not in disconnected_sockets for ws in backend.websockets)
        reconnect_state = {
            "ok": has_reconnected_socket and history_requests_after_reconnect > history_requests_before_reconnect,
            "disconnectedSockets": len(disconnected_sockets),
            "hasReconnectedSocket": has_reconnected_socket,
            "historyRequestsBefore": history_requests_before_reconnect,
            "historyRequestsAfter": history_requests_after_reconnect,
        }
        if reconnect_state["ok"]:
            break
        await asyncio.sleep(0.1)
    if not reconnect_state.get("ok"):
        raise RuntimeError(f"Transcript history did not refresh after WebSocket reconnect: {reconnect_state}")

    list_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="List view"]');
  if (!button) return { ok: false, reason: 'missing list view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not list_clicked or not list_clicked.get("ok"):
        raise RuntimeError(f"Could not switch history to list view: {list_clicked}")

    list_state = await wait_for_interaction_state(
        cdp,
        label="history-list-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'list',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    scrolled_return = await exercise_history_return(cdp, timeout_sec=timeout_sec, filtered=False)

    search_state = await wait_for_interaction_state(
        cdp,
        label="history-search",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const input = document.querySelector('input[aria-label="Search recording history"]');
  if (!input) return { ok: false, reason: 'missing recording search input' };
  if (input.value !== '00002') {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
    setter?.call(input, '00002');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    return { ok: false, waitingForSearch: true };
  }
  const text = document.body ? document.body.innerText : '';
  const query = new URLSearchParams(window.location.search).get('q') || '';
  return {
    ok: query === '00002'
      && text.includes('Synthetic Recording 00002')
      && !text.includes('Synthetic Recording 00001'),
    query,
    hasTarget: text.includes('Synthetic Recording 00002'),
    hasFilteredOutFirst: !text.includes('Synthetic Recording 00001'),
    visibleCards: document.querySelectorAll('.perf-scroll-item').length
  };
})()
""",
    )

    clipboard_state = await wait_for_interaction_state(
        cdp,
        label="history-copy",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  if (!window.__scriberSmokeClipboardWrites) {
    const writes = [];
    const clipboard = { writeText: async (value) => { writes.push(String(value)); } };
    window.__scriberSmokeClipboardWrites = writes;
    let stubbed = false;
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: clipboard
      });
      stubbed = true;
    } catch (error) {
      try {
        Object.defineProperty(Navigator.prototype, 'clipboard', {
          configurable: true,
          get: () => clipboard
        });
        stubbed = true;
      } catch (_fallbackError) {
        window.__scriberSmokeClipboardStubError = String(error);
      }
    }
    window.__scriberSmokeClipboardStubbed = stubbed;
  }
  const button = document.querySelector('button[aria-label="Copy transcript Synthetic Recording 00002"]');
  if (!button) {
    return {
      ok: false,
      reason: 'missing copy button',
      stubbed: !!window.__scriberSmokeClipboardStubbed,
      stubError: window.__scriberSmokeClipboardStubError || ''
    };
  }
  if (!window.__scriberSmokeCopyClicked) {
    window.__scriberSmokeCopyClicked = true;
    button.click();
    button.click();
    return {
      ok: false,
      waitingForCopy: true,
      stubbed: !!window.__scriberSmokeClipboardStubbed
    };
  }
  const writes = window.__scriberSmokeClipboardWrites || [];
  return {
    ok: writes.length === 1
      && writes[0].includes('synthetic transcript used by the frontend browser smoke test'),
    writes,
    stubbed: !!window.__scriberSmokeClipboardStubbed,
    toastVisible: (document.body?.innerText || '').includes('Transcript copied to clipboard.')
  };
})()
""",
    )

    filtered_return = await exercise_history_return(cdp, timeout_sec=timeout_sec, filtered=True)

    grid_clicked = await cdp.evaluate(
        r"""
(() => {
  const button = document.querySelector('button[aria-label="Grid view"]');
  if (!button) return { ok: false, reason: 'missing grid view button' };
  button.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not grid_clicked or not grid_clicked.get("ok"):
        raise RuntimeError(f"Could not switch history to grid view: {grid_clicked}")

    grid_state = await wait_for_interaction_state(
        cdp,
        label="history-grid-view",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const root = document.querySelector('[data-history-virtualized="true"]');
  return {
    ok: root?.getAttribute('data-history-view') === 'grid',
    view: root?.getAttribute('data-history-view') || ''
  };
})()
""",
    )

    delete_state = await exercise_history_delete(cdp, timeout_sec=timeout_sec)
    delete_state["backend"] = {
        "deletedTranscriptIds": sorted(backend.deleted_transcript_ids),
        "targetDeleted": "mic-00001" in backend.deleted_transcript_ids,
        "unrelatedControlDeleted": "mic-00002" in backend.deleted_transcript_ids,
    }
    if not delete_state["backend"]["targetDeleted"] or delete_state["backend"]["unrelatedControlDeleted"]:
        raise RuntimeError(f"Unexpected backend delete state: {delete_state['backend']}")

    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/mic-00001"}, timeout=10)
    delete_state["reopened"] = await wait_for_interaction_state(
        cdp,
        label="deleted-recording-not-readable",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const text = document.body?.innerText || '';
          return {ok: location.pathname === '/transcript/mic-00001' && text.includes('Could not load transcript')
            && !text.includes('Synthetic summary for browser smoke.') && !text.includes('Synthetic Recording 00002')};
        })()""",
    )
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/transcript/mic-00002"}, timeout=10)
    detail_state = await wait_for_interaction_state(
        cdp,
        label="history-detail-nav",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  return {
    ok: window.location.pathname === '/transcript/mic-00002'
      && text.includes('Synthetic Recording 00003')
      && text.includes('Synthetic summary for browser smoke.'),
    route: window.location.pathname,
    hasTitle: text.includes('Synthetic Recording 00003'),
    hasSummary: text.includes('Synthetic summary for browser smoke.')
  };
})()
""",
    )

    return {
        "name": "history-search-copy-navigation",
        "ok": True,
        "initial": initial_state,
        "reconnect": reconnect_state,
        "listView": list_state,
        "search": search_state,
        "scrolledReturn": scrolled_return,
        "filteredReturn": filtered_return,
        "copy": clipboard_state,
        "gridView": grid_state,
        "delete": delete_state,
        "detail": detail_state,
    }


async def exercise_command_palette(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
    screenshot_dir: Path | None = None,
) -> dict[str, Any]:
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/",
        expected_text=ROUTE_EXPECTATIONS["/"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )

    open_palette = await cdp.evaluate(
        r"""
(() => {
  const eventInit = { key: 'k', code: 'KeyK', ctrlKey: true, bubbles: true, cancelable: true };
  document.dispatchEvent(new KeyboardEvent('keydown', eventInit));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not open_palette or not open_palette.get("ok"):
        raise RuntimeError(f"Could not dispatch command palette shortcut: {open_palette}")

    initial_state = await wait_for_interaction_state(
        cdp,
        label="command-palette-open",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const text = dialog ? dialog.innerText : '';
  const navigation = [...(dialog?.querySelectorAll('[cmdk-item][data-value^="nav:"]') ?? [])];
  const mismatchedIcons = navigation.filter(item => {
    const palette = item.querySelector('svg');
    const sidebar = document.querySelector(`aside a[data-page-accent="${item.dataset.pageAccent}"] svg`);
    return !palette || !sidebar || palette.innerHTML !== sidebar.innerHTML ||
      [palette, sidebar].some(icon => {
        const {width, height} = icon.getBoundingClientRect();
        return width !== 18 || height !== 18;
      });
  }).map(item => item.dataset.pageAccent);
  return {
    ok: !!dialog
      && navigation.length > 0 && !mismatchedIcons.length
      && dialog.querySelector('[cmdk-input]') === document.activeElement
      && dialog.querySelector('[cmdk-item][aria-selected="true"]')?.dataset.value?.startsWith('nav:')
      && text.includes('Actions')
      && text.includes('Navigation')
      && text.includes('Start recording')
      && text.includes('Debug Console'),
    mismatchedIcons,
    hasDialog: !!dialog,
    text: text.slice(0, 600)
  };
})()
""",
    )

    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="command-palette")

    debug_clicked = await cdp.evaluate(
        r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const item = Array.from((dialog || document).querySelectorAll('[cmdk-item]'))
    .find((node) => (node.textContent || '').includes('Debug Console'));
  if (!item) return { ok: false, reason: 'missing debug item' };
  item.dispatchEvent(new PointerEvent('pointermove', { bubbles: true }));
  item.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not debug_clicked or not debug_clicked.get("ok"):
        raise RuntimeError(f"Could not click Debug Console command palette item: {debug_clicked}")

    debug_state = await wait_for_interaction_state(
        cdp,
        label="command-palette-debug-nav",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const dialog = document.querySelector('[role="dialog"]');
  return {
    ok: window.location.pathname === '/debug'
      && text.includes('Debug console')
      && !dialog,
    route: window.location.pathname,
    paletteClosed: !dialog
  };
})()
""",
    )

    reopen_palette = await cdp.evaluate(
        r"""
(() => {
  document.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'k',
    code: 'KeyK',
    ctrlKey: true,
    bubbles: true,
    cancelable: true
  }));
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not reopen_palette or not reopen_palette.get("ok"):
        raise RuntimeError(f"Could not reopen command palette: {reopen_palette}")

    transcript_search_state = await wait_for_interaction_state(
        cdp,
        label="command-palette-transcript-loaded",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const input = dialog ? dialog.querySelector('input') : null;
  if (!dialog || !input) return { ok: false, hasDialog: !!dialog };
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, 'Synthetic Recording 00003');
  input.dispatchEvent(new Event('input', { bubbles: true }));
  const text = dialog.innerText;
  return {
    ok: text.includes('Transcripts') && text.includes('Synthetic Recording 00003'),
    hasTranscriptGroup: text.includes('Transcripts'),
    hasTargetTranscript: text.includes('Synthetic Recording 00003')
  };
})()
""",
    )

    transcript_clicked = await cdp.evaluate(
        r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const item = Array.from((dialog || document).querySelectorAll('[cmdk-item]'))
    .find((node) => (node.textContent || '').includes('Synthetic Recording 00003'));
  if (!item) return { ok: false, reason: 'missing transcript item' };
  item.dispatchEvent(new PointerEvent('pointermove', { bubbles: true }));
  item.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not transcript_clicked or not transcript_clicked.get("ok"):
        raise RuntimeError(f"Could not click transcript command palette item: {transcript_clicked}")

    transcript_state = await wait_for_interaction_state(
        cdp,
        label="command-palette-transcript-nav",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const dialog = document.querySelector('[role="dialog"]');
  return {
    ok: window.location.pathname === '/transcript/mic-00002'
      && text.includes('Synthetic Recording 00003')
      && text.includes('Summary')
      && !dialog,
    route: window.location.pathname,
    paletteClosed: !dialog
  };
})()
""",
    )

    return {
        "name": "command-palette",
        "ok": True,
        "initial": initial_state,
        "debug": debug_state,
        "transcriptSearch": transcript_search_state,
        "transcript": transcript_state,
    }


async def exercise_mobile_navigation(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
    screenshot_dir: Path | None = None,
) -> dict[str, Any]:
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
        timeout=5,
    )
    await cdp.call(
        "Emulation.setTouchEmulationEnabled",
        {"enabled": True, "configuration": "mobile"},
        timeout=5,
    )
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    await wait_for_route_ready(
        cdp,
        route="/",
        expected_text=ROUTE_EXPECTATIONS["/"],
        expect_history_virtualized=True,
        timeout_sec=timeout_sec,
    )

    header_state = await cdp.evaluate(
        r"""
(() => {
  const trigger = document.querySelector('button[aria-label="Open navigation"]');
  const desktopSidebar = document.querySelector('aside');
  const triggerStyle = trigger ? getComputedStyle(trigger) : null;
  const sidebarStyle = desktopSidebar ? getComputedStyle(desktopSidebar) : null;
  return {
    ok: !!trigger
      && triggerStyle.display !== 'none'
      && trigger.getBoundingClientRect().width >= 44
      && trigger.getBoundingClientRect().height >= 44
      && (!desktopSidebar || sidebarStyle.display === 'none'),
    triggerVisible: !!trigger && triggerStyle.display !== 'none',
    triggerWidth: trigger ? Math.round(trigger.getBoundingClientRect().width) : 0,
    triggerHeight: trigger ? Math.round(trigger.getBoundingClientRect().height) : 0,
    desktopSidebarDisplay: sidebarStyle ? sidebarStyle.display : '',
    viewportWidth: window.innerWidth
  };
})()
""",
        timeout=5,
    )
    if not header_state or not header_state.get("ok"):
        raise RuntimeError(f"Mobile navigation header was not usable: {header_state}")

    open_sheet = await cdp.evaluate(
        r"""
(() => {
  const trigger = document.querySelector('button[aria-label="Open navigation"]');
  if (!trigger) return { ok: false, reason: 'missing trigger' };
  trigger.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not open_sheet or not open_sheet.get("ok"):
        raise RuntimeError(f"Could not open mobile navigation sheet: {open_sheet}")

    sheet_state = await wait_for_interaction_state(
        cdp,
        label="mobile-navigation-sheet",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const links = Array.from((dialog || document).querySelectorAll('a'))
    .map((link) => (link.textContent || '').trim())
    .filter(Boolean);
  const resting = Array.from(dialog?.querySelectorAll('nav a:not([aria-current], :hover)') || []);
  const ink = new Set(resting.flatMap(link => [
    getComputedStyle(link).color, getComputedStyle(link.querySelector('svg')).stroke,
    ...Array.from(link.querySelectorAll('span'), label=>getComputedStyle(label).color),
  ]));
  const neutral = resting.length >= 5 && ink.size === 1;
  return {
    ok: !!dialog && neutral
      && Math.abs(dialog.getBoundingClientRect().left) < 0.5
      && dialog.getBoundingClientRect().right <= innerWidth
      && ['Live Mic', 'Meetings', 'YouTube', 'File', 'Console', 'Settings'].every((label) => links.includes(label)),
    hasDialog: !!dialog,
    neutral,
    links
  };
})()
""",
    )

    if screenshot_dir:
        await capture_page_screenshot(cdp, output_dir=screenshot_dir, label="mobile-navigation")

    settings_clicked = await cdp.evaluate(
        r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const link = Array.from((dialog || document).querySelectorAll('a'))
    .find((node) => (node.textContent || '').trim() === 'Settings');
  if (!link) return { ok: false, reason: 'missing settings link' };
  link.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not settings_clicked or not settings_clicked.get("ok"):
        raise RuntimeError(f"Could not click mobile Settings nav item: {settings_clicked}")

    settings_state = await wait_for_interaction_state(
        cdp,
        label="mobile-navigation-settings",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const dialog = document.querySelector('[role="dialog"]');
  return {
    ok: window.location.pathname === '/settings'
      && text.includes('Settings')
      && text.includes('Microphone input')
      && document.querySelector('.settings-nav select')?.offsetWidth > 0
      && document.querySelector('.settings-nav option[value=apiKeys]')?.textContent === 'API keys'
      && !dialog,
    route: window.location.pathname,
    sheetClosed: !dialog
  };
})()
""",
    )

    await select_settings_section(cdp, "language", timeout_sec=timeout_sec)
    await press_key(cdp, "f", 70, modifiers=2)
    await wait_for_interaction_state(
        cdp,
        label="settings-search-focused",
        timeout_sec=timeout_sec,
        expression="""({ok: document.activeElement?.getAttribute("aria-label") === 'Search settings'})""",
    )
    await cdp.call("Input.insertText", {"text": "custom vocabulary"}, timeout=5)
    await wait_for_interaction_state(
        cdp,
        label="settings-search-match",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const selected = document.querySelector('.settings-results [aria-selected=true]');
          const input = document.activeElement;
          return {ok: selected?.textContent.includes("Custom vocabulary")
            && input.getAttribute('aria-activedescendant') === selected.id};
        })()""",
    )
    await press_key(cdp, "Enter", 13)
    settings_state["search"] = await wait_for_interaction_state(
        cdp,
        label="settings-search-activated",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const target = document.activeElement;
          const viewport = document.querySelector('[data-app-scroll-container]');
          return {ok: target?.id === 'setting-vocabulary' && location.hash === '#settings-cleanup'
            && !document.querySelector('.settings-results')
            && viewport.scrollWidth <= viewport.clientWidth + 1 && window.scrollY === 0,
            anchor: target?.id, route: location.hash, outerScroll: window.scrollY};
        })()""",
    )

    await cdp.evaluate("""(() => {
        const node = document.getElementById('cleanup-model');
        node.scrollIntoView({block: 'center', behavior: 'instant'});
        node.focus({preventScroll: true});
    })()""")
    await press_key(cdp, "ArrowDown", 40)
    picker = await wait_for_interaction_state(
        cdp,
        label="mobile-model-choices",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const list = document.querySelector('[role=listbox]');
            if (!list) return {ok:false};
            const rect = list.getBoundingClientRect();
            const focus = document.activeElement;
            const option = focus?.getBoundingClientRect();
            const inView = rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight;
            return {ok: inView && list.contains(focus) && focus.matches('[role=option]')
              && focus.contains(document.elementFromPoint(option.x + option.width/2, option.y + option.height/2)),
              width: Math.round(rect.width), inView, options: list.querySelectorAll('[role=option]').length};
        })()""",
    )
    if screenshot_dir:
        picker["screenshot"] = await capture_page_screenshot(
            cdp,
            output_dir=screenshot_dir,
            label="settings-mobile-picker",
            reset_scroll=False,
        )
    await press_key(cdp, "Escape", 27)
    settings_state["picker"] = {
        **picker,
        **await wait_for_interaction_state(
            cdp,
            label="mobile-model-dismissed",
            timeout_sec=timeout_sec,
            expression="""({ok: !document.querySelector('[role=listbox]') && document.activeElement?.id === 'cleanup-model',
            focus: document.activeElement?.id})""",
        ),
    }
    reopen_sheet = await cdp.evaluate(
        r"""
(() => {
  const trigger = document.querySelector('button[aria-label="Open navigation"]');
  if (!trigger) return { ok: false, reason: 'missing trigger after settings nav' };
  trigger.click();
  return { ok: true };
})()
""",
        timeout=5,
    )
    if not reopen_sheet or not reopen_sheet.get("ok"):
        raise RuntimeError(f"Could not reopen mobile navigation sheet: {reopen_sheet}")

    youtube_clicked = await wait_for_interaction_state(
        cdp,
        label="mobile-navigation-youtube-click",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const dialog = document.querySelector('[role="dialog"]');
  const link = Array.from((dialog || document).querySelectorAll('a'))
    .find((node) => (node.textContent || '').trim() === 'YouTube');
  if (!dialog || !link) return { ok: false, hasDialog: !!dialog };
  link.click();
  return { ok: true };
})()
""",
    )

    youtube_state = await wait_for_interaction_state(
        cdp,
        label="mobile-navigation-youtube",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const dialog = document.querySelector('[role="dialog"]');
  return {
    ok: window.location.pathname === '/youtube'
      && text.includes('YouTube transcription')
      && text.includes('Recent videos')
      && !dialog,
    route: window.location.pathname,
    sheetClosed: !dialog
  };
})()
""",
    )

    await cdp.call("Emulation.clearDeviceMetricsOverride", timeout=5)
    await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False}, timeout=5)
    return {
        "name": "mobile-navigation",
        "ok": True,
        "header": header_state,
        "sheet": sheet_state,
        "settings": settings_state,
        "youtubeClick": youtube_clicked,
        "youtube": youtube_state,
    }


async def exercise_mobile_route_layouts(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    routes: list[str],
    timeout_sec: float,
) -> dict[str, Any]:
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
        timeout=5,
    )
    await cdp.call(
        "Emulation.setTouchEmulationEnabled",
        {"enabled": True, "configuration": "mobile"},
        timeout=5,
    )

    results: list[dict[str, Any]] = []
    for route in routes:
        await cdp.call("Page.navigate", {"url": f"{frontend_base_url}{route}"}, timeout=10)
        excluded_expected_text = {
            "/transcript/mic-no-summary-smoke": {"Summarize"},
            "/transcript/mic-summary-failed-smoke": {"Summary generation failed", "Retry Summary"},
        }.get(route, set())
        expected_text = [value for value in ROUTE_EXPECTATIONS[route] if value not in excluded_expected_text]
        await wait_for_route_ready(
            cdp,
            route=route,
            expected_text=expected_text,
            expect_history_virtualized=route in {"/", "/youtube", "/file"},
            timeout_sec=timeout_sec,
        )
        state = await cdp.evaluate(
            f"""
(() => {{
  const route = {json.dumps(route)};
  const doc = document.documentElement;
  const body = document.body;
  const main = document.querySelector('main') || body;
  const desktopSidebar = document.querySelector('aside');
  const sidebarStyle = desktopSidebar ? getComputedStyle(desktopSidebar) : null;
  const visibleControls = Array.from(document.querySelectorAll('button, a, input, textarea, [role="button"]'))
    .filter((node) => {{
      const rect = node.getBoundingClientRect();
      const style = getComputedStyle(node);
      const label = (node.textContent || node.getAttribute('aria-label') || '').trim();
      const intersectsViewport = rect.right > 0 && rect.bottom > 0 && rect.left < window.innerWidth && rect.top < window.innerHeight;
      return rect.width > 0
        && rect.height > 0
        && intersectsViewport
        && label !== 'Skip to main content'
        && style.visibility !== 'hidden'
        && style.display !== 'none'
        && style.opacity !== '0';
    }});
  const tooSmallControls = visibleControls
    .filter((node) => {{
      const tag = node.tagName.toLowerCase();
      if (tag === 'input' || tag === 'textarea') return false;
      const rect = node.getBoundingClientRect();
      const wrappingLabel = node.closest('label');
      if (wrappingLabel) {{
        const labelRect = wrappingLabel.getBoundingClientRect();
        if (labelRect.width >= 44 && labelRect.height >= 44) return false;
      }}
      return rect.width < 26 || rect.height < 26;
    }})
    .slice(0, 8)
    .map((node) => {{
      const rect = node.getBoundingClientRect();
      return {{
        tag: node.tagName.toLowerCase(),
        text: (node.textContent || node.getAttribute('aria-label') || '').trim().slice(0, 60),
        width: Math.round(rect.width),
        height: Math.round(rect.height)
      }};
    }});
  const scrollWidth = Math.max(doc.scrollWidth || 0, body?.scrollWidth || 0);
  const overflowX = Math.max(0, scrollWidth - window.innerWidth);
  const mainTextLength = (main?.innerText || '').trim().length;
  const historyRoot = main.querySelector('[data-history-virtualized="true"]');
  const historyViewport = historyRoot?.closest('[data-app-scroll-container]');
  const mountedCards = historyRoot?.querySelectorAll('.perf-scroll-item').length ?? 0;
  return {{
    ok: overflowX <= 2
      && (!historyRoot || (historyViewport?.clientHeight <= innerHeight && mountedCards <= 32))
      && mainTextLength > 0
      && (!desktopSidebar || sidebarStyle.display === 'none' || route.startsWith('/transcript/'))
      && tooSmallControls.length === 0,
    route,
    viewportWidth: window.innerWidth,
    scrollWidth,
    overflowX,
    mainTextLength,
    mountedCards,
    desktopSidebarDisplay: sidebarStyle ? sidebarStyle.display : '',
    visibleControlCount: visibleControls.length,
    tooSmallControls
  }};
}})()
""",
            timeout=5,
        )
        if not state or not state.get("ok"):
            raise RuntimeError(f"Mobile route layout check failed for {route}: {state}")
        results.append(state)

    await cdp.call("Emulation.clearDeviceMetricsOverride", timeout=5)
    await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False}, timeout=5)
    return {
        "name": "mobile-route-layouts",
        "ok": bool(results) and all(item.get("ok") for item in results),
        "routes": routes,
        "routeCount": len(results),
        "maxOverflowX": max((float(item.get("overflowX") or 0) for item in results), default=0),
        "results": results,
    }


async def exercise_desktop_page_shell_layouts(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
    screenshot_dir: Path | None,
) -> dict[str, Any]:
    await cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 2048, "height": 1252, "deviceScaleFactor": 1, "mobile": False},
        timeout=5,
    )
    await cdp.call(
        "Emulation.setTouchEmulationEnabled",
        {"enabled": False},
        timeout=5,
    )

    results: list[dict[str, Any]] = []
    screenshots: list[str] = []
    try:
        for route, shell_id in PRIMARY_TAB_SHELLS:
            await cdp.call("Page.navigate", {"url": f"{frontend_base_url}{route}"}, timeout=10)
            await wait_for_route_ready(
                cdp,
                route=route,
                expected_text=ROUTE_EXPECTATIONS[route],
                expect_history_virtualized=route in {"/", "/youtube", "/file"},
                timeout_sec=timeout_sec,
            )
            await cdp.evaluate(
                r"""
(() => {
  window.scrollTo(0, 0);
  document.querySelectorAll('[data-app-scroll-container], aside').forEach((node) => {
    node.scrollTop = 0;
    node.scrollLeft = 0;
  });
  return { ok: true };
})()
""",
                timeout=5,
            )
            # Let route-level queries and lazy modules settle before measuring or
            # capturing evidence; an initial paint that disappears is not a pass.
            await asyncio.sleep(0.35)
            state = await cdp.evaluate(
                f"""
(() => {{
  const route = {json.dumps(route)};
  const shellId = {json.dumps(shell_id)};
  const shell = Array.from(document.querySelectorAll('[data-page-shell]'))
    .find((node) => node.getAttribute('data-page-shell') === shellId);
  const scrollContainer = document.querySelector('[data-app-scroll-container="true"]');
  const desktopSidebar = document.querySelector('aside');
  const sidebarStyle = desktopSidebar ? getComputedStyle(desktopSidebar) : null;
  const smoke = window.__scriberSmoke || {{}};
  if (!shell || !scrollContainer) {{
    return {{
      ok: false,
      route,
      shellId,
      reason: !shell ? 'missing data-page-shell hook' : 'missing app scroll container',
      bodyText: (document.body?.innerText || '').slice(0, 500),
      consoleErrors: smoke.consoleErrors || [],
      pageErrors: smoke.pageErrors || [],
      unhandledRejections: smoke.unhandledRejections || []
    }};
  }}

  const round = (value) => Math.round(value * 100) / 100;
  const shellRect = shell.getBoundingClientRect();
  const containerRect = scrollContainer.getBoundingClientRect();
  const style = getComputedStyle(shell);
  const paddingLeft = parseFloat(style.paddingLeft) || 0;
  const paddingRight = parseFloat(style.paddingRight) || 0;
  const pageIntro = shell.querySelector('[data-page-intro="true"]');
  const pageIntroRect = pageIntro ? pageIntro.getBoundingClientRect() : null;
  const pageIntroStyle = pageIntro ? getComputedStyle(pageIntro) : null;
  const expectsPageIntro = route !== '/debug';
  const expectedContentLeft = shellRect.left + paddingLeft;
  const expectedContentWidth = shellRect.width - paddingLeft - paddingRight;
  const introLeftDelta = pageIntroRect ? Math.abs(pageIntroRect.left - expectedContentLeft) : null;
  const introWidthDelta = pageIntroRect ? Math.abs(pageIntroRect.width - expectedContentWidth) : null;
  const introBorderRadius = pageIntroStyle ? parseFloat(pageIntroStyle.borderTopLeftRadius) || 0 : null;
  const introMatchesContent = !expectsPageIntro || (
    pageIntroRect !== null
    && introLeftDelta <= 2
    && introWidthDelta <= 2
    && introBorderRadius <= 2
  );
  const computedMaxWidth = parseFloat(style.maxWidth);
  const containerContentRight = containerRect.left + scrollContainer.clientWidth;
  const leftGutter = shellRect.left - containerRect.left;
  const rightGutter = containerContentRight - shellRect.right;
  const containerCenter = containerRect.left + scrollContainer.clientWidth / 2;
  const shellCenter = shellRect.left + shellRect.width / 2;
  const availableSlack = scrollContainer.clientWidth - shellRect.width;
  const maxWidthReached = Number.isFinite(computedMaxWidth)
    && Math.abs(shellRect.width - computedMaxWidth) <= 2;

  return {{
    ok: shellRect.width > 0
      && scrollContainer.clientWidth > 0
      && leftGutter >= -2
      && rightGutter >= -2
      && introMatchesContent
      && sidebarStyle?.display !== 'none',
    route,
    shellId,
    viewportWidth: window.innerWidth,
    viewportHeight: window.innerHeight,
    rectWidth: round(shellRect.width),
    contentWidth: round(shellRect.width - paddingLeft - paddingRight),
    paddingLeft: round(paddingLeft),
    paddingRight: round(paddingRight),
    expectsPageIntro,
    introMatchesContent,
    introLeftDelta: introLeftDelta === null ? null : round(introLeftDelta),
    introWidthDelta: introWidthDelta === null ? null : round(introWidthDelta),
    introBorderRadius: introBorderRadius === null ? null : round(introBorderRadius),
    computedMaxWidth: Number.isFinite(computedMaxWidth) ? round(computedMaxWidth) : null,
    maxWidthReached,
    containerClientWidth: scrollContainer.clientWidth,
    availableSlack: round(availableSlack),
    leftGutter: round(leftGutter),
    rightGutter: round(rightGutter),
    gutterImbalance: round(Math.abs(leftGutter - rightGutter)),
    centerDelta: round(Math.abs(shellCenter - containerCenter)),
    desktopSidebarDisplay: sidebarStyle?.display || ''
  }};
}})()
""",
                timeout=5,
            )
            results.append(
                state
                or {
                    "ok": False,
                    "route": route,
                    "shellId": shell_id,
                    "reason": "layout measurement returned no state",
                }
            )
            if screenshot_dir is not None:
                screenshots.append(
                    await capture_page_screenshot(
                        cdp,
                        output_dir=screenshot_dir,
                        label=f"desktop-shell-{shell_id}",
                    )
                )
    finally:
        await cdp.call("Emulation.clearDeviceMetricsOverride", timeout=5)
        await cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False}, timeout=5)

    measured = [
        item
        for item in results
        if all(
            isinstance(item.get(key), (int, float))
            for key in (
                "rectWidth",
                "contentWidth",
                "paddingLeft",
                "paddingRight",
                "gutterImbalance",
                "centerDelta",
                "availableSlack",
            )
        )
    ]

    def spread(key: str) -> float:
        values = [float(item[key]) for item in measured]
        return round(max(values) - min(values), 2) if values else 999_999.0

    max_width_spread = spread("rectWidth")
    max_content_width_spread = spread("contentWidth")
    max_padding_spread = max(spread("paddingLeft"), spread("paddingRight"))
    max_gutter_imbalance = max(
        (float(item["gutterImbalance"]) for item in measured),
        default=999_999.0,
    )
    max_center_delta = max(
        (float(item["centerDelta"]) for item in measured),
        default=999_999.0,
    )
    intro_measurements = [item for item in measured if item.get("expectsPageIntro") is True]
    max_intro_left_delta = max(
        (
            float(item["introLeftDelta"])
            for item in intro_measurements
            if isinstance(item.get("introLeftDelta"), (int, float))
        ),
        default=999_999.0,
    )
    max_intro_width_delta = max(
        (
            float(item["introWidthDelta"])
            for item in intro_measurements
            if isinstance(item.get("introWidthDelta"), (int, float))
        ),
        default=999_999.0,
    )
    expected_intros = {route for route, _shell in PRIMARY_TAB_SHELLS if route != "/debug"}
    page_intros_aligned = {item["route"] for item in intro_measurements} == expected_intros and all(
        item.get("introMatchesContent") is True for item in intro_measurements
    )
    live = next((item for item in measured if item.get("route") == "/"), None)
    meetings = next((item for item in measured if item.get("route") == "/meetings"), None)
    meeting_at_most_live = bool(live and meetings and float(meetings["rectWidth"]) <= float(live["rectWidth"]) + 1)
    max_width_reached = len(measured) == len(PRIMARY_TAB_SHELLS) and all(
        item.get("maxWidthReached") is True and float(item["availableSlack"]) >= 96 for item in measured
    )
    ok = (
        len(results) == len(PRIMARY_TAB_SHELLS)
        and len(measured) == len(PRIMARY_TAB_SHELLS)
        and all(item.get("ok") for item in results)
        and max_width_spread <= 2
        and max_content_width_spread <= 2
        and max_padding_spread <= 2
        and max_gutter_imbalance <= 2
        and max_center_delta <= 2
        and page_intros_aligned
        and max_intro_left_delta <= 2
        and max_intro_width_delta <= 2
        and meeting_at_most_live
        and max_width_reached
    )
    return {
        "name": "desktop-page-shell-layouts",
        "ok": ok,
        "viewport": {"width": 2048, "height": 1252, "deviceScaleFactor": 1},
        "routes": [route for route, _shell_id in PRIMARY_TAB_SHELLS],
        "routeCount": len(results),
        "maxWidthSpread": max_width_spread,
        "maxContentWidthSpread": max_content_width_spread,
        "maxPaddingSpread": max_padding_spread,
        "maxGutterImbalance": max_gutter_imbalance,
        "maxCenterDelta": max_center_delta,
        "maxIntroLeftDelta": round(max_intro_left_delta, 2),
        "maxIntroWidthDelta": round(max_intro_width_delta, 2),
        "pageIntrosAligned": page_intros_aligned,
        "meetingAtMostLive": meeting_at_most_live,
        "maxWidthReached": max_width_reached,
        "results": results,
        "screenshots": screenshots,
    }


async def inspect_token_required_browser_state(
    cdp: CdpClient,
    *,
    frontend_base_url: str,
    timeout_sec: float,
) -> dict[str, Any]:
    await cdp.call("Page.navigate", {"url": f"{frontend_base_url}/"}, timeout=10)
    state = await wait_for_interaction_state(
        cdp,
        label="token-required-browser-state",
        timeout_sec=timeout_sec,
        expression=r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const smoke = window.__scriberSmoke || {};
  const websocketErrors = (smoke.consoleErrors || [])
    .filter((message) => String(message).includes('WebSocket error'));
  return {
    ok: !!document.querySelector('[data-connection-state="session"]') && !document.querySelector('main')
      && text.includes('Open Scriber on your desktop') && text.includes('desktop session token') && websocketErrors.length === 0,
    hasOfflineBanner: !!document.querySelector('[data-connection-state="session"]'),
    hasTokenMessage: text.includes('desktop session token'),
    websocketErrorCount: websocketErrors.length,
    consoleErrors: smoke.consoleErrors || []
  };
})()
""",
    )
    return {"name": "token-required-browser-state", "ok": True, "state": state}


LAYOUT_EXAMPLES = {
    "mic": (
        "Vielen Dank für das Gespräch. Im Anhang finden Sie die besprochenen Grundrisse für den zweiten Bauabschnitt.",
        "Für Freitag bitte die neuen Angebote und die Kostenübersicht mitbringen.",
        "Notiz zur Ortsbesichtigung am Marktplatz. Der Eingang zum Innenhof bleibt während des Umbaus geöffnet.",
        "Bitte bestätigen Sie den Termin am Dienstag um zehn Uhr.",
        "Die nächste Projektbesprechung findet im Konferenzraum am Hafen statt.",
        "Entwurf für die Einladung zur Eröffnung im September",
    ),
    "file": (
        "Rundgang durch die Altstadt.m4a",
        "Entwurfsvorstellung.mp4",
        "Interview mit Lea Brandt.wav",
        "Notizen.mp3",
    ),
    "youtube": (
        "Wie eine Stadt ans Wasser zurückkehrt",
        "Werkstattbesuch im Norden",
        "Ein Haus aus Holz",
        "Form und Farbe",
    ),
}
LAYOUT_PAGES = {
    **dict.fromkeys(ROUTE_EXPECTATIONS, "main h1"),
    "/#held": "main #live-mic-toggle-button:enabled",
    "/#unverified": "main #live-mic-toggle-button:enabled",
    "/settings": "main #settings-transcription",
    "/settings#setting-cleanup": "main #setting-cleanup",
    "/settings#setting-onnx": "main #setting-onnx #onnx-model:enabled",
    **{
        f"/settings#settings-{section}": f"main #settings-{section}"
        for section in (
            "transcription",
            "providers",
            "cleanup",
            "meetings",
            "summaries",
            "api-keys",
            "language",
            "updates",
        )
    },
    "/transcript/file-long": "main [data-summary-scroll] .summary-document",
    "/transcript/file-progress": "main .media-progress[data-phase=transcribing]",
    "/transcript/youtube-progress": "main .media-progress[data-phase=download]",
    "/transcript/file-partial": "main .media-help",
    "/transcript/youtube-login": "main .media-help",
    "/transcript/file-summary": "main .media-help",
    "/transcript/youtube-unconfirmed": "main .media-help",
    "/transcript/youtube-resume": "main .media-help[data-kind=rate]",
    "/transcript/youtube-service": "main .media-help[data-kind=providerService]",
    "/transcript/mic-failed": "main .media-help[data-kind=missingKey]",
    "/youtube#access": "main #youtube-source-search",
    "/youtube#channels": "main #youtube-source-search",
    "/youtube#offline": "main #youtube-source-search",
    "/youtube#unconfirmed": "main #youtube-source-search",
    "/file#help": "main input[type=file]",
    "/podcasts": "main .podcast-library article, main [data-page-shell='podcasts'] [data-empty-library]",
    "/podcasts#library": "main .podcast-library article",
    "/podcasts#rules": "main .podcast-rules-trigger",
    "/podcasts#shelf": "main .podcast-subscription",
    "/podcasts#resume": "main .podcast-episode .episode-play",
    "/meetings/example-0": "main [data-testid='meeting-detail-title']",
    "/meetings/example-brief": "main .meeting-brief",
    "/meetings/example-live": "main [data-testid='meeting-detail-stop']",
    "/meetings/example-long": "main [data-testid='meeting-detail-stop']",
    "/meetings/example-speakers": "main [data-testid='meeting-speaker-assignments']",
    "/meetings/example-people": "main [data-testid='meeting-speaker-assignments']",
}
LAYOUT_HEIGHTS = {320: 720, 390: 844, 768: 900, 960: 640, 1024: 768, 1280: 860, 1440: 960, 1920: 1080}


async def inspect_window_layouts(
    cdp: CdpClient, args: argparse.Namespace, base_url: str, backend: FrontendSmokeBackend
) -> dict[str, Any]:
    """Exercise the real window entry points, with simulated Tauri status and no native side effects."""
    locale, theme = args.layout.split("-")
    output = Path(args.evidence_dir or Path(args.output).with_suffix(""))
    samples: list[dict[str, Any]] = []
    await cdp.call(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": f"""
localStorage.setItem('scriber-theme', '{theme}');
localStorage.setItem('scriber-ui-locale', '{locale}');
"""
            + r"""
const windowFlags = new URLSearchParams(location.search);
if (windowFlags.has('tray') || windowFlags.has('shellFixture')) {
  const handlers = new Map(), listeners = new Map();
  const status = {recordingActive:false, recordingMode:'idle', updateAvailable:false, updateInstalling:false};
  const calls = [];
  window.__nativeFixture = {
    calls,
    send(name, payload) {
      const callback=handlers.get(listeners.get(name));
      if (!callback) throw new Error('Missing fixture listener: '+name);
      callback({event:name, payload});
    }
  };
  window.__TAURI_EVENT_PLUGIN_INTERNALS__ = {unregisterListener: () => {}};
  window.__TAURI_INTERNALS__ = {
    transformCallback(callback) {const id=handlers.size+1; handlers.set(id,callback); return id;},
    unregisterCallback(id) { handlers.delete(id); },
    async invoke(command, args) {
      switch (command) {
        case 'get_backend_access': return {baseUrl: __BACKEND__, sessionToken:''};
        case 'ensure_backend_running': return {baseUrl: __BACKEND__, ready:true, running:true};
        case 'navigation_listener_ready': return null;
        case 'plugin:app|version': return '0.5.156';
        case 'plugin:event|listen': listeners.set(args.event,args.handler); return args.handler;
        case 'plugin:event|unlisten': listeners.delete(args.event); return;
        case 'global_hotkey_status': return {hotkey:'Ctrl+Space', meetingHotkey:'Ctrl+Shift+F9'};
        case 'tray_status': return status;
        case 'set_tray_recording_state': return status;
        case 'native_overlay_renderer_ready':
          return {revision:1, mode:'recording', visible:true, ownerId:'61b1a206-56f6-456e-a709-ddbd4aacd221'};
        case 'tray_action':
          calls.push(args.action);
          if(args.action==='open_settings') throw new Error('Tray action failed.');
          return;
        case 'hide_tray_panel': return;
        default: throw new Error('No native commands in the browser fixture');
      }
    },
  };
}
""".replace("__BACKEND__", json.dumps(backend.base_url))
        },
    )

    async def size(width: int, height: int, scale: float = 1) -> None:
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": scale, "mobile": False},
        )

    async def arrive(route: str, ready: str) -> None:
        await cdp.call("Page.navigate", {"url": base_url + route})
        await wait_for_interaction_state(
            cdp,
            label=route,
            timeout_sec=args.page_timeout_sec,
            expression=f"""
(() => ({{ok: location.pathname+location.search==={json.dumps(route)} && document.readyState==='complete'
        && !!document.querySelector({json.dumps(ready)}), title:document.title}}))()
""",
        )

    async def move_pointer(x: int, y: int) -> None:
        await cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})

    if args.overlay_samples:
        # Fixed speech envelopes and phases make tiny shape changes comparable across runs.
        await move_pointer(1, 1)
        for scale in (1, 1.25, 1.5, 1.75, 2, 3):
            await size(732, 216, scale)
            await arrive(
                "/?overlay=1&overlayMode=recording&overlayStyle=blue_wave&overlayRms=0", ".native-recording-pill canvas"
            )
            state = await cdp.evaluate(r"""
(async () => {
  const {createBlueWave} = await import('/src/lib/blue-wave-paint.ts');
  const example = document.querySelector('.native-recording-pill').parentElement;
  const stop = example.querySelector('button');
  const pill = example.querySelector('.native-recording-pill');
  const box = pill.getBoundingClientRect();
  const icon = stop.querySelector('.native-stop-icon').getBoundingClientRect();
  const outer = parseFloat(getComputedStyle(pill).borderTopLeftRadius);
  const stopRadius = icon.width/2;
  const stopGap = icon.left-box.left;
  const centered = Math.abs(icon.width-icon.height)<0.1 && Math.abs(icon.x+stopRadius-box.x-outer)<0.1
    && Math.abs(icon.y+stopRadius-box.y-outer)<0.1;
  const radii = {outer,stopRadius,stopGap};
  const noMic = !pill.querySelector('svg');
  const board = document.createElement('div');
  board.style.cssText = 'position:fixed;inset:0;display:grid;grid-template-columns:repeat(3,1fr);z-index:10';
  const poses = [[0.9,1370],[0.98,100],[0.92,680],[1,1900],[0.82,3400],[0.74,4100],[0.46,0],[0.24,2000],[0,3000]];
  const scale = devicePixelRatio;
  const bounds = [];
  for (const [level, now] of poses) {
    const cell = document.createElement('div');
    cell.style.cssText = 'display:grid;place-items:center;background:'+['#ecf1f6','#171b24','#96b2d8'][bounds.length%3];
    board.append(cell);
    const copy = example.cloneNode(true);
    copy.querySelector('button').remove();
    cell.append(copy);
    const canvas = copy.querySelector('canvas'), ctx = canvas.getContext('2d');
    const width = 212, height = 44;
    canvas.width = width*scale;
    canvas.height = height*scale;
    ctx.setTransform(scale,0,0,scale,0,0);
    const draw = createBlueWave({ctx,width,height,pixelRatio:scale});
    draw(level,now,16,false);
    const {data} = ctx.getImageData(0,0,canvas.width,canvas.height);
    let left = canvas.width, right = -1, top = canvas.height, bottom = -1, outsideBlue = 0;
    for (let i=3;i<data.length;i+=4) {
      if (data[i]<32) continue;
      // Keep saturated blues at or below 225 degrees, even along the fading tail.
      const red=data[i-3], green=data[i-2], blue=data[i-1];
      if (data[i]>=96 && blue-red>32 && 4*(green-red)<blue-red) outsideBlue++;
      const y = Math.floor(i/4/canvas.width);
      const x = Math.floor(i/4)%canvas.width;
      left=Math.min(x,left);
      right=Math.max(x,right);
      top=Math.min(y,top);
      bottom=Math.max(y,bottom);
    }
    bounds.push({level,now,left:left/scale,right:(right+1)/scale,top:top/scale,bottom:(bottom+1)/scale,outsideBlue});
  }
  document.body.append(board);
  // Time the real renderer, including pixel transport. Wall-clock samples are
  // evidence only, not a threshold tied to a particular test machine.
  const canvas = document.createElement('canvas');
  canvas.width = 212*scale;
  canvas.height = 44*scale;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(scale,0,0,scale,0,0);
  const draw = createBlueWave({ctx,width:212,height:44,pixelRatio:scale});
  const times=[];
  for (let batch=0;batch<13;batch++) {
    const start=performance.now();
    for(let i=0;i<16;i++){
      const frame=batch*16+i;
      ctx.clearRect(0,0,212,44);
      draw(0.65+0.35*Math.cos(frame*0.1),frame*(1000/60),16,false);
    }
    if(batch>1) times.push((performance.now()-start)/16);
  }
  times.sort((a,b)=>a-b);
  const {pageErrors,unhandledRejections} = window.__scriberSmoke;
  return {scale,bounds,radii,centered,noMic,pageErrors,unhandledRejections,medianDrawMs:times[5],slowDrawMs:times[9]};
})()
""")
            quiet = state["bounds"][-1]
            state["ok"] = (
                state["scale"] == scale
                and state["centered"]
                and state["radii"] == {"outer": 22, "stopRadius": 15, "stopGap": 7}
                and state["noMic"]
                and not state["pageErrors"]
                and not state["unhandledRejections"]
                and all(
                    0 < pose["top"] < 22 < pose["bottom"] < 44
                    and pose["left"] < 15
                    and pose["right"] > 197
                    and not pose["outsideBlue"]
                    for pose in state["bounds"]
                )
                and state["bounds"][0]["bottom"] - state["bounds"][0]["top"] > 25
                and abs(quiet["top"] + quiet["bottom"] - 44) < 0.1
                and quiet["bottom"] - quiet["top"] <= 1.21 + 2 / scale
            )
            state["screenshot"] = await capture_page_screenshot(
                cdp, output_dir=output, label=f"blue-wave-{scale}x-{args.layout}", reset_scroll=False
            )
            samples.append(state)
        return {"ok": all(sample["ok"] for sample in samples), "samples": samples}

    async def recorder_geometry(width: int) -> dict[str, Any]:
        # A long provider name can add a line when the settings return after Stop.
        session = f"geometry-{width}"
        content = "First line\n" + "More speech. " * 90

        async def measure(phase: str) -> dict[str, Any]:
            return await wait_for_interaction_state(
                cdp,
                label=f"recorder-{width}-{phase}",
                timeout_sec=args.page_timeout_sec,
                expression=f"""(() => {{
                    const card = document.querySelector('.recorder');
                    const rect = card.getBoundingClientRect();
                    const disc = card.querySelector('.recorder-disc')?.getBoundingClientRect();
                    const model = card.querySelector('.recorder-pref-full');
                    const preview = card.querySelector('.recorder-text');
                    const action = card.querySelector('.recorder-action'), hint = card.querySelector('.recorder-shortcut');
                    const gap = hint && hint.getBoundingClientRect().top - action.getBoundingClientRect().bottom;
                    const ok = disc && (gap === null || gap >= 0) && card.dataset.phase === '{phase}' && (card.dataset.phase === 'recording'
                      ? !model : model?.textContent.includes('Smallest AI'));
                    return {{ok, gap, height:rect.height, buttonY:disc?.top-rect.top,
                      wrapped:model && model.offsetHeight > 1.5 * parseFloat(getComputedStyle(model).lineHeight),
                      scrollable:preview.scrollHeight > preview.clientHeight, previewHeight:preview.clientHeight}};
                }})()""",
            )

        before = await measure("ready")
        await backend.broadcast_event(
            dict(
                backend.live_mic_state,
                sessionId=session,
                listening=True,
                recordingState="recording",
                status="Listening",
                current={"id": session, "content": content},
            )
        )
        active = await measure("recording")
        await backend.broadcast_event(
            {
                "apiVersion": "1",
                "type": "session_finished",
                "sessionId": session,
                "session": {"id": session, "status": "completed", "content": content},
            }
        )
        await backend.broadcast_event(backend.live_mic_state)
        after = await measure("ready")
        stable = all(abs(before[k] - sample[k]) < 0.5 for k in ("height", "buttonY") for sample in (active, after))
        wrapped = locale != "de" or width != 1160 or after["wrapped"]
        ok = stable and wrapped and active["scrollable"] and after["scrollable"]
        return {"ok": ok, "idle": before, "recording": active, "finished": after}

    # Only the desktop shell renders the draggable title bar. Its left edge
    # must follow the actual navigation rail, including when zoom hides it.
    original_settings = backend.settings
    backend.settings = dict(original_settings, defaultSttService="smallest", language="de")
    for width, route, ready in (
        (1280, "/meetings", ".meeting-stage"),
        (1280, "/", ".recorder-console"),
        (1160, "/", ".recorder-console"),
        (960, "/", ".recorder-console"),
        (390, "/", ".recorder-console"),
    ):
        await size(width, 800, 1.25)
        await arrive(f"{route}?shellFixture=1", ready)
        state = await cdp.evaluate(r"""
(async () => {
  await document.fonts.ready;
  const bar = document.querySelector('.desktop-titlebar');
  const drag = bar.querySelector('[data-tauri-drag-region]');
  const frame = bar.closest('.app-window-frame');
  const rail = document.querySelector('.workspace-sidebar');
  const left = getComputedStyle(rail, '::before');
  const rect = rail.getBoundingClientRect();
  const main = getComputedStyle(document.querySelector('#main-content .bg-background'));
  const aligned = rect.width
    ? left.top === '0px' && left.left === '0px' && parseFloat(left.width) === rect.right
      && parseFloat(left.height) === frame.clientHeight && parseFloat(left.borderRightWidth) > 0
      && left.backgroundColor !== main.backgroundColor
    : getComputedStyle(rail).display === 'none';
  return {sidebar:rect.width, aligned, draggable:document.elementFromPoint(16, 16) === drag,
    matchesPage:getComputedStyle(bar).backgroundColor === 'rgba(0, 0, 0, 0)'
      && getComputedStyle(frame).backgroundColor === main.backgroundColor,
    controls:bar.querySelectorAll('button').length};
})()
""")
        state["ok"] = (
            state["sidebar"] == {1280: 222, 1160: 222, 960: 72, 390: 0}[width]
            and state["aligned"]
            and state["draggable"]
            and state["matchesPage"]
            and state["controls"] == 3
        )
        state["screenshot"] = await capture_page_screenshot(
            cdp,
            output_dir=output,
            label=f"titlebar-{route.strip('/') or 'live'}-{width}-{args.layout}",
            reset_scroll=False,
        )
        if route == "/":
            state["recorder"] = await recorder_geometry(width)
            state["ok"] = state["ok"] and state["recorder"]["ok"]
        samples.append({"route": route, "width": width, **state})
    backend.settings = original_settings

    async def tray_view(name: str, count: int) -> None:
        await move_pointer(1, 1)
        for height in (668, 560, 480):
            await size(386, height)
            state = await cdp.evaluate(r"""
(async()=>{
  await document.fonts.ready;
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  const buttons = [...document.querySelectorAll('.tray-panel button')];
  const body = document.querySelector('.tray-panel-body');
  const labelOverflow = [...document.querySelectorAll('.tray-panel-actions .tray-action-label, .tray-panel-footer .tray-action-label, kbd')]
    .filter(label => label.scrollWidth > label.clientWidth + 1);
  const pane = document.querySelector('.tray-panel-surface');
  const edge = pane.querySelector('.tray-panel-error') ?? pane.querySelector('.tray-panel-footer button:last-child');
  const panel = getComputedStyle(pane);
  const surface = panel.backgroundColor;
  const accents = buttons.filter(node=>node.dataset.pageAccent).map(node=>{
    const row=getComputedStyle(node), icon=node.querySelector('svg');
    return {section:node.dataset.pageAccent, enabled:!node.disabled, text:row.color,
      icon:icon && getComputedStyle(icon).color,
      background:row.backgroundColor==='rgba(0, 0, 0, 0)' ? surface : row.backgroundColor};
  });
  let aligned=true;
  if (edge) {
    const outer=pane.getBoundingClientRect(), inner=edge.getBoundingClientRect();
    const inset=parseFloat(panel.borderRadius)-parseFloat(getComputedStyle(edge).borderRadius);
    aligned=Math.abs(outer.bottom-inner.bottom-inset)<0.25 && Math.abs(outer.right-inner.right-inset)<0.25;
  }
  const [red,green,blue] = surface.match(/[\d.]+/g).map(Number);
  const clipped = buttons.filter(button=>{
    const box = button.getBoundingClientRect();
    const center = document.elementFromPoint(box.left+box.width/2, box.top+box.height/2);
    return box.top < 0 || box.left < 0 || box.bottom>innerHeight || box.right>innerWidth ||
      box.height<24 || box.width<24 || (!button.disabled && !button.contains(center));
  });
  const {pageErrors,unhandledRejections}=window.__scriberSmoke;
  return {aligned, accents, count:buttons.length, width:innerWidth,height:innerHeight,
    labelOverflow:labelOverflow.map(item=>item.innerText),darkSurface:(red+green+blue)/3<128,
    installerEnabled:!!document.querySelector('.tray-panel-update:enabled'),
    theme:document.documentElement.classList.contains('dark')?'dark':'light',locale:document.documentElement.lang,
    clipped:clipped.map(item=>item.innerText.slice(0,40)),bodyOverflow:body.scrollHeight-body.clientHeight,
    minHeight:Math.min(...buttons.map(button=>button.getBoundingClientRect().height)),pageErrors,unhandledRejections};
})()
""")
            state["ok"] = (
                state["count"] == count
                and state["aligned"]
                and state["height"] == height
                and state["theme"] == theme
                and state["locale"] == locale
                and not state["clipped"]
                and not state["labelOverflow"]
                and not state["installerEnabled"]
                and state["darkSurface"] == (theme == "dark")
                and state["bodyOverflow"] <= 1
                and not state["pageErrors"]
                and not state["unhandledRejections"]
            )
            rows = state["accents"]
            sections = [] if name == "recent" else ["voice", "meetings", "file", "youtube", "podcasts"]
            state["ok"] = state["ok"] and [row["section"] for row in rows] == sections
            for row in rows:
                if row["enabled"]:
                    label = text_contrast(row["text"], row["background"], 1) or 0
                    icon = text_contrast(row["icon"] or "", row["background"], 1) or 0
                    row.update(labelContrast=round(label, 2), iconContrast=round(icon, 2))
                    state["ok"] = state["ok"] and label >= 4.5 and icon >= 3
            state["screenshot"] = await capture_page_screenshot(
                cdp, output_dir=output, label=f"tray-{name}-{height}-{args.layout}", reset_scroll=False
            )
            samples.append({"route": f"tray-{name}", **state})

    await size(386, 668)
    await arrive("/?tray=1", ".tray-panel-actions button:not(:disabled)")
    await wait_for_interaction_state(
        cdp,
        label="tray-shortcut",
        timeout_sec=args.page_timeout_sec,
        expression="""(() => ({ok:document.querySelector('.tray-panel-actions')?.innerText.includes('F9')}))()""",
    )
    await tray_view("main", 12)
    await cdp.evaluate(
        """window.__nativeFixture.send('scriber-tray-status',{recordingActive:false,recordingMode:'idle',meetingState:'paused',updateAvailable:true,updateVersion:'0.5.157'})"""
    )
    paused = "Pausiert" if locale == "de" else "Paused"
    open_meeting = "Meeting öffnen" if locale == "de" else "Open meeting"
    blocked = "Diktat nach dem Meeting" if locale == "de" else "Dictation after meeting"
    await wait_for_interaction_state(
        cdp,
        label="tray-meeting",
        timeout_sec=args.page_timeout_sec,
        expression=f"""(() => {{
          const buttons=document.querySelectorAll('.tray-panel-actions button');
          return {{ok:document.querySelector('.tray-state')?.textContent === {json.dumps(paused)} &&
            buttons[0]?.disabled && buttons[0].textContent.includes({json.dumps(blocked)}) && !buttons[1].disabled &&
            buttons[1]?.textContent.includes({json.dumps(open_meeting)})}};
        }})()""",
    )
    await tray_view("meeting", 13)
    await cdp.evaluate(
        """window.__nativeFixture.send('scriber-tray-status',{recordingActive:true,recordingMode:'recording',updateAvailable:true,updateVersion:'0.5.157'})"""
    )
    await wait_for_interaction_state(
        cdp,
        label="tray-update",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:!!document.querySelector('.tray-panel-update')})""",
    )
    await tray_view("update", 13)
    await click_visible_target(
        cdp,
        label="tray-action-error",
        selector=".tray-panel-actions button",
        text="Einstellungen" if locale == "de" else "Settings",
        timeout_sec=args.page_timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="tray-error",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:!!document.querySelector('.tray-panel-error')})""",
    )
    await tray_view("error", 13)
    await click_visible_target(
        cdp,
        label="tray-history",
        selector=".tray-panel-actions button",
        text="Letzte Transkripte" if locale == "de" else "Recent Transcripts",
        exact_text=False,
        timeout_sec=args.page_timeout_sec,
    )
    await wait_for_interaction_state(
        cdp,
        label="tray-recent",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:document.querySelectorAll('.tray-recent-row').length===8, body:document.body.innerText.slice(0,180)})""",
    )
    await tray_view("recent", 10)
    for key, code, target in (
        ("ArrowUp", 38, ".tray-recent-row:enabled"),
        ("ArrowLeft", 37, ".tray-recent-open"),
        ("Home", 36, ".tray-panel-actions button:first-child"),
        ("End", 35, ".tray-panel-footer button:last-child"),
        ("ArrowDown", 40, ".tray-panel-actions button:first-child"),
    ):
        await press_key(cdp, key, code)
        await wait_for_interaction_state(
            cdp,
            label="tray-keyboard-" + key,
            timeout_sec=args.page_timeout_sec,
            expression=f"""({{ok:document.activeElement?.matches({json.dumps(target)})
                && window.__nativeFixture.calls.join() === 'open_settings', focused:document.activeElement?.className}})""",
        )

    # Use the same entry point as the settings panel. Browsing samples must
    # not persist a selection or require a real microphone.
    trigger = '#setting-overlay button[aria-haspopup="dialog"]'
    for width in args.widths:
        await size(width, LAYOUT_HEIGHTS[width])
        await arrive("/settings", trigger)
        await click_visible_target(cdp, label="overlay-preview", selector=trigger, timeout_sec=args.page_timeout_sec)
        await wait_for_interaction_state(
            cdp,
            label="preview-ready",
            timeout_sec=args.page_timeout_sec,
            expression="({ok:!!document.activeElement?.closest('[role=dialog]')?.querySelector('.overlay-demo canvas')})",
        )
        await press_key(cdp, "ArrowRight", 39)
        state = await cdp.evaluate(r"""
(async () => {
  await document.fonts.ready;
  await new Promise(resolve=>setTimeout(resolve,560));
  const dialog=document.querySelector('[role=dialog]');
  const sample=dialog.querySelector('.overlay-sample');
  const box=sample.getBoundingClientRect();
  const canvas=sample.querySelector('canvas');
  const still=document.querySelector('#setting-overlay canvas[data-visualizer-style=blue-wave]').parentElement;
  const clipped=Array.from(dialog.querySelectorAll('button')).filter(button=>{
    const b=button.getBoundingClientRect();
    return b.top<0 || b.bottom>innerHeight || b.left<0 || b.right>innerWidth ||
      !button.contains(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2));
  });
  const image=canvas.toDataURL();
  await new Promise(resolve=>setTimeout(resolve,200));
  const {pageErrors,unhandledRejections}=window.__scriberSmoke;
  return {width:innerWidth,style:canvas.dataset.visualizerStyle,animated:image!==canvas.toDataURL(),
    previewWidth:box.width,previewHeight:box.height,noMic:![still,sample].some(pill=>pill.querySelector('svg')),
    overflow:dialog.scrollWidth-dialog.clientWidth,clipped:clipped.length,pageErrors,unhandledRejections};
})()
""")
        state["screenshot"] = await capture_page_screenshot(
            cdp, output_dir=output, label=f"overlay-preview-{width}-{args.layout}", reset_scroll=False
        )
        await press_key(cdp, "Escape", 27)
        await wait_for_interaction_state(
            cdp,
            label="preview-restored",
            timeout_sec=args.page_timeout_sec,
            expression=f"""({{ok:document.activeElement?.matches({json.dumps(trigger)}) &&
               !!document.querySelector('#setting-overlay [role=radio][aria-checked=true] canvas[data-render-profile=static-sample]:not([data-visualizer-style])')}})""",
        )
        state["ok"] = (
            state["style"] == "blue-wave"
            and state["animated"]
            and abs(state["previewWidth"] - 212) < 1
            and abs(state["previewHeight"] - 44) < 1
            and state["noMic"]
            and state["overflow"] <= 1
            and not state["clipped"]
            and not state["pageErrors"]
            and not state["unhandledRejections"]
        )
        samples.append({"route": "overlay-preview", **state})

    await size(244, 72, 2)
    for mode, style, rms in (
        ("initializing", "bars", None),
        ("recording", "bars", None),
        ("recording", "energy_wave", None),
        ("recording", "blue_flame", None),
        ("recording", "blue_wave", None),
        ("recording", "blue_wave", 0),
        ("recording", "blue_wave", 0.003),
        ("initializing", "blue_wave", None),
        ("transcribing", "blue_wave", None),
        ("transcribing", "bars", None),
        ("error", "bars", None),
    ):
        await move_pointer(1, 1)
        level_query = "" if rms is None else f"&overlayRms={rms}"
        sample_name = style if rms is None else f"{style}-rms-{rms}"
        await arrive(f"/?overlay=1&overlayMode={mode}&overlayStyle={style}{level_query}", ".native-recording-pill")
        idle_shot = None
        idle_hidden = True
        if mode == "recording":
            await cdp.evaluate("document.fonts.ready.then(() => new Promise(resolve => setTimeout(resolve, 300)))")
            idle_hidden = await cdp.evaluate("""(() => {
              const button=document.querySelector('.native-recording-stop');
              return getComputedStyle(button).opacity==='0' && !button.contains(document.elementFromPoint(38,36));
            })()""")
            idle_shot = await capture_page_screenshot(
                cdp, output_dir=output, label=f"overlay-idle-{sample_name}-{args.layout}", reset_scroll=False
            )
        # Hover the waveform, away from the button, to expose Stop.
        await move_pointer(122, 36)
        state = await cdp.evaluate(r"""
(async () => {
  await document.fonts.ready;
  await new Promise(resolve=>setTimeout(resolve,240));
  const pill=document.querySelector('.native-recording-pill'),stop=pill.querySelector('button');
  const {left,top,width,height}=pill.getBoundingClientRect();
  const targets=[left+22, left+width/2, left+width-10].map(x=>document.elementFromPoint(x,top+height/2));
  const icon=pill.querySelector('.native-stop-icon')?.getBoundingClientRect();
  const concentric=!icon || (icon.width===30 && icon.height===30 &&
      icon.left+15===left+height/2 && icon.top+15===top+height/2);
  const canvas=pill.querySelector('canvas[data-visualizer-style=blue-wave]');
  const frame=canvas?.toDataURL();
  if (canvas) await new Promise(resolve=>setTimeout(resolve,240));
  const moving=frame!==canvas?.toDataURL();
  const clipped=[...pill.querySelectorAll('[role="status"] span')].filter(s=>s.scrollWidth-s.clientWidth>1);
  const hiddenAnimations=pill.getAnimations({subtree:true}).filter(animation=>animation.effect?.target?.closest('[aria-hidden=true].opacity-0'));
  const {pageErrors,unhandledRejections}=window.__scriberSmoke;
  return {left,top,width,height,locale:document.documentElement.lang,style:pill.dataset.visualizerStyle,
    concentric,moving,stopClickable:!!stop && getComputedStyle(stop).opacity==='1' && stop.contains(targets[0]),
    waveClickable:!!stop && targets.slice(1).some(target=>stop.contains(target)),stopTabbable:stop?.tabIndex===0,
    hiddenAnimations:hiddenAnimations.length,
    clipped:clipped.length,pageErrors,unhandledRejections};
})()
""")
        state["ok"] = (
            state["width"] == 212
            and state["height"] == 44
            and state["locale"] == locale
            and state["style"] == style
            and state["concentric"]
            and state["moving"] == (mode == "recording" and style == "blue_wave" and rms != 0)
            and state["stopClickable"] == (mode == "recording")
            and not state["waveClickable"]
            and idle_hidden
            and not state["hiddenAnimations"]
            and state["stopTabbable"] == (mode == "recording")
            and not state["clipped"]
            and not state["pageErrors"]
            and not state["unhandledRejections"]
        )
        state["screenshot"] = await capture_page_screenshot(
            cdp, output_dir=output, label=f"overlay-{mode}-{sample_name}-{args.layout}", reset_scroll=False
        )
        if idle_shot:
            state["idleScreenshot"] = idle_shot
        samples.append({"route": f"overlay-{mode}", **state})

    # A missing native transition must never schedule another request. Exercise
    # the real POST against the fixture, including the shell's hyphenated UUID.
    owner = "61b1a206-56f6-456e-a709-ddbd4aacd221"
    backend.settings["overlayVisualizerStyle"] = "blue_wave"
    await arrive("/?overlay=1&shellFixture=1", ".native-recording-pill[data-visualizer-style=blue_wave] button")
    await move_pointer(1, 1)
    await press_key(cdp, "Tab", 9)
    await wait_for_interaction_state(
        cdp,
        label="overlay-stop-keyboard",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:document.activeElement?.matches('.native-recording-stop') &&
            getComputedStyle(document.activeElement).opacity==='1'})""",
    )
    await click_page_coordinates(cdp, x=122, y=36)
    samples.append(
        {
            "route": "overlay-wave-press",
            "ok": await cdp.evaluate("!!document.querySelector('.native-recording-stop[data-feedback=false]')"),
        }
    )
    await click_page_coordinates(cdp, x=38, y=36)
    await click_page_coordinates(cdp, x=38, y=36)
    await asyncio.wait_for(backend.live_mic_stop_received.wait(), timeout=args.page_timeout_sec)
    for busy in (True, False):
        name = "stopping" if busy else "stop-retry"
        icon = ".native-dictation-progress" if busy else ".native-stop-icon"
        feedback = await wait_for_interaction_state(
            cdp,
            label=name,
            timeout_sec=max(8, args.page_timeout_sec),
            expression=f"""(() => {{
              const pill=document.querySelector('.native-recording-pill'), status=pill?.querySelector('[role=status]');
              const icon=pill?.querySelector('{icon}')?.getBoundingClientRect();
              if (!icon || !status) return {{ok:false}};
              const rect=pill.getBoundingClientRect(), button=pill.querySelector('button');
              return {{ok:button.getAttribute('aria-disabled')==='{str(busy).lower()}',
                centerOffset:Math.hypot(icon.left+icon.width/2-rect.left-22, icon.top+icon.height/2-rect.top-22),
                clipped:status.scrollWidth>status.clientWidth+1, label:status.textContent,
                hasCanvas:!!pill.querySelector('canvas'), hit:button.contains(document.elementFromPoint(38,36))}};
            }})()""",
        )
        feedback["screenshot"] = await capture_page_screenshot(
            cdp, output_dir=output, label=f"overlay-{name}-{args.layout}", reset_scroll=False
        )
        # Rotation can round the transformed DOMRect by a fraction of a layout unit.
        feedback["ok"] = (
            feedback["centerOffset"] < 0.001
            and feedback["hit"]
            and feedback["label"]
            and not feedback["clipped"]
            and not feedback["hasCanvas"]
            and backend.live_mic_stop_targets == [owner]
        )
        samples.append({"route": f"overlay-{name}", **feedback})
    # The pending state is optimistic. Only the server can confirm receipt.
    backend.live_mic_stop_received.clear()
    await click_page_coordinates(cdp, x=132, y=34)
    await asyncio.wait_for(backend.live_mic_stop_received.wait(), timeout=args.page_timeout_sec)
    await wait_for_interaction_state(
        cdp,
        label="explicit-stop-retry",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:!!document.querySelector('.native-recording-stop[aria-disabled=true]')})""",
    )
    await cdp.evaluate("""window.__nativeFixture.send('scriber-overlay-state',
       {revision: 2, mode: 'transcribing', visible:true})""")
    await wait_for_interaction_state(
        cdp,
        label="overlay-transcribing",
        timeout_sec=args.page_timeout_sec,
        expression="""({ok:!!document.querySelector('.native-recording-pill[data-mode=transcribing]') &&
           !document.querySelector('.native-recording-stop')})""",
    )
    samples.append({"route": "overlay-stop-confirmed", "ok": backend.live_mic_stop_targets == [owner, owner]})
    return {"ok": all(sample["ok"] for sample in samples), "samples": samples}


async def inspect_connection_states(
    cdp: CdpClient, args: argparse.Namespace, base_url: str, backend: FrontendSmokeBackend
) -> dict[str, Any]:
    """Exercise the rendered app and its real health probes without unavailable external services."""
    locale, theme = args.layout.split("-")
    output = Path(args.evidence_dir or Path(args.output).with_suffix(""))
    await cdp.call(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": f"localStorage.setItem('scriber-theme', '{theme}'); localStorage.setItem('scriber-ui-locale', '{locale}');"
        },
    )
    samples = []

    async def size(width: int) -> None:
        await cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": LAYOUT_HEIGHTS[width],
                "mobile": False,
                "deviceScaleFactor": 1,
            },
        )

    async def check(label: str, condition: str) -> None:
        await wait_for_interaction_state(
            cdp,
            label=label,
            timeout_sec=max(15, args.page_timeout_sec),
            expression="(() => { const field=document.querySelector('[data-transcript-find-bar] input');"
            + "const phase=document.querySelector('[data-connection-state]')?.dataset.connectionState;"
            + "return {ok:Boolean("
            + condition
            + "), phase, route:location.pathname, focused:document.activeElement?.tagName,"
            + "retryTop:document.querySelector('main .query-error')?.getBoundingClientRect().top,"
            + "retryBottom:document.querySelector('main .query-error button')?.getBoundingClientRect().bottom,"
            + "height:innerHeight}; })()",
        )

    async def capture(label: str, width: int) -> None:
        result = await cdp.evaluate("""(async () => {
          await document.fonts.ready;
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const state = document.querySelector('[data-connection-state]') || document.querySelector('.workspace-message');
          const overflow = Math.max(document.documentElement.scrollWidth - innerWidth, state.scrollWidth - state.clientWidth);
          const controls = [...state.querySelectorAll('button,a')];
          const clipped = controls.some(node => {
            const rect = node.getBoundingClientRect();
            return rect.width < 1 || rect.left < 0 || rect.right > innerWidth || rect.bottom > innerHeight;
          });
          const {pageErrors, unhandledRejections} = window.__scriberSmoke;
          return {ok: !clipped && !overflow && !pageErrors.length && !unhandledRejections.length,
            width: innerWidth, overflow, clipped, pageErrors, unhandledRejections};
        })()""")
        result["screenshot"] = await capture_page_screenshot(
            cdp,
            output_dir=output,
            label=f"{label}-{width}-{args.layout}",
            reset_scroll=False,
        )
        result["state"] = label
        samples.append(result)

    backend.health_ready = False
    await size(args.widths[0])
    await cdp.call("Page.navigate", {"url": base_url + "/transcript/file-00001"})
    # The frame with its navigation is up, but no page is mounted in it yet.
    await check(
        "starting",
        "phase === 'starting' && document.querySelector('aside a[href]') "
        "&& document.querySelector('main > .connection-screen:only-child') "
        "&& !document.querySelector('[data-app-scroll-container]')",
    )
    await capture("starting", args.widths[0])
    await check("startup-recovery", "phase === 'unavailable' && document.querySelector('.connection-screen button')")
    if backend.websockets or backend.request_log or backend.transcript_detail_counts:
        raise RuntimeError("The workspace started requesting transcripts or a socket during startup")
    for width in args.widths:
        await size(width)
        await capture("unavailable", width)
    await size(args.widths[0])
    backend.health_ready = True
    await click_visible_target(
        cdp, label="Retry", selector=".connection-screen button", timeout_sec=args.page_timeout_sec
    )
    await check("recovered", "!phase && document.querySelector('[data-transcript-find-toggle]')")
    await click_visible_target(
        cdp, label="Find", selector="[data-transcript-find-toggle]", timeout_sec=args.page_timeout_sec
    )
    await check("reader-focus", "field && field === document.activeElement")
    await cdp.call("Input.insertText", {"text": "recording"})
    await cdp.evaluate("""(() => {
        const input = document.activeElement;
        window.__readerInput = input;
        input.setSelectionRange(2, 6);
    })()""")
    backend.health_ready = False
    await cdp.evaluate("window.dispatchEvent(new Event('focus'))")
    same_field = (
        "field && field === window.__readerInput && field === document.activeElement "
        "&& field.value === 'recording' && field.selectionStart === 2 && field.selectionEnd === 6"
    )
    await check("offline-reader", "phase === 'reconnecting' && " + same_field)
    await capture("reconnecting", args.widths[0])
    backend.health_ready = True
    await cdp.evaluate("window.dispatchEvent(new Event('focus'))")
    await check("reconnected-reader", "!phase && " + same_field)
    if backend.item_count > 100:
        backend.fail_older_recordings = True
        await cdp.call("Page.navigate", {"url": base_url + "/?view=list"})
        await check("recent-recordings", "document.querySelector('[data-history-id=mic-00000]')")
        await cdp.evaluate("""(() => {
          const viewport = document.querySelector('[data-app-scroll-container]');
          viewport.scrollTo({top: viewport.scrollHeight, behavior:'instant'});
        })()""")
        await check(
            "older-recordings-failed",
            "document.querySelector('[data-history-id=mic-00099]') && document.querySelector('main .query-error button')",
        )
        await check(
            "page-retry-in-view",
            "document.querySelector('main .query-error button').getBoundingClientRect().bottom <= innerHeight",
        )
        await capture_page_screenshot(cdp, output_dir=output, label="older-unavailable", reset_scroll=False)
        backend.fail_older_recordings = False
        await click_visible_target(
            cdp, label="Retry older recordings", selector="main .query-error button", timeout_sec=args.page_timeout_sec
        )
        await check(
            "older-recordings-recovered",
            "!document.querySelector('main .query-error') && document.querySelector('[data-history-id=mic-00100]')",
        )
        await click_visible_target(
            cdp,
            label="Search recordings",
            selector="main .transcript-history-search input",
            timeout_sec=args.page_timeout_sec,
        )
        await cdp.call("Input.insertText", {"text": "NoMatchingRecording" * 10})
        await check("no-recording-matches", "document.querySelector('[data-history-empty=filtered] button')")
        await capture_page_screenshot(cdp, output_dir=output, label="no-matches", reset_scroll=False)
        await click_visible_target(
            cdp,
            label="Reset filter",
            selector="[data-history-empty=filtered] button",
            timeout_sec=args.page_timeout_sec,
        )
        await check(
            "filter-reset",
            "document.activeElement.matches('.transcript-history-search input') "
            "&& !document.activeElement.value && document.querySelector('[data-history-id=mic-00000]') "
            "&& !new URLSearchParams(location.search).has('q')",
        )
    await cdp.call("Page.navigate", {"url": base_url + "/missing-page"})
    await check("missing-route", "document.querySelector('.workspace-message a')")
    await capture("missing", args.widths[0])
    backend.session_token_required = True
    await cdp.call("Page.navigate", {"url": base_url + "/"})
    await check("session-required", "phase === 'session' && !document.querySelector('main')")
    for width in args.widths:
        await size(width)
        await capture("session", width)
    return {
        "ok": all(item["ok"] for item in samples),
        "samples": samples,
        "selectionPreserved": True,
        "noEarlyWorkspaceRequests": True,
        "historyRetryAndReset": backend.item_count > 100,
    }


async def exercise_choice_panel(
    cdp: CdpClient, output: Path, label: str, *, selector: str, timeout_sec: float
) -> dict[str, Any]:
    """Keyboard-only open and close, including Radix menus outside the page's DOM."""
    trigger = f"document.querySelector({json.dumps(selector)})"
    await cdp.evaluate(f"""(() => {{
      const button={trigger};
      button.scrollIntoView({{block:'center',behavior:'instant'}});
      button.focus({{preventScroll:true}});
    }})()""")
    await press_key(cdp, "ArrowDown", 40)
    await wait_for_interaction_state(
        cdp,
        label="open-options",
        timeout_sec=timeout_sec,
        expression="({ok:!!document.activeElement?.closest('.option-row')})",
    )
    result = await cdp.evaluate(r"""(async () => {
      const row=document.activeElement.closest('.option-row'), panel=row.closest('.option-panel');
      await Promise.all(panel.getAnimations().map(a=>a.finished));
      const rect=panel.getBoundingClientRect(), item=row.getBoundingClientRect();
      const bounds=rect.left>=0 && rect.right<=innerWidth+1 && rect.top>=0 && rect.bottom<=innerHeight+1;
      const radius=node=>parseFloat(getComputedStyle(node).borderTopLeftRadius);
      const inset=item.left-rect.left, outer=radius(panel), inner=radius(row);
      const accent=node=>getComputedStyle(node).getPropertyValue('--primary').trim();
      const accentMatched=accent(panel)===accent(document.querySelector('main [data-page-accent]'));
      const visible=row.contains(document.elementFromPoint(item.x+item.width/2,item.y+item.height/2));
      const fits=panel.scrollWidth<=panel.clientWidth+1 && [...panel.querySelectorAll('.option-row')].every(node=>
        node.clientHeight>=36 && node.scrollWidth<=node.clientWidth+1);
      return {bounds,accentMatched,visible,fits,inset,outer,inner,
        ok:bounds && accentMatched && visible && fits && inner>0 && Math.abs(outer-inner-inset)<0.25};
    })()""")
    await capture_page_screenshot(cdp, output_dir=output, label=label, reset_scroll=False)
    await press_key(cdp, "Escape", 27)
    await wait_for_interaction_state(
        cdp,
        label="close-options",
        timeout_sec=timeout_sec,
        expression=f"({{ok: !document.querySelector('.option-panel') && document.activeElement === {trigger}}})",
    )
    return result


async def exercise_speaker_confirmation(
    cdp: CdpClient, output: Path, label: str, *, suggestions: bool, timeout_sec: float
) -> dict[str, Any]:
    """Keyboard preview and cancellation. Never submit the paid or permanent action."""
    if suggestions:
        trigger = ".meeting-assignment-info button"
    else:
        await click_visible_target(
            cdp, label="expand-voice-merge", selector=".meeting-merge-voices summary", timeout_sec=timeout_sec
        )
        await wait_for_interaction_state(
            cdp,
            label="choose-two-voices",
            timeout_sec=timeout_sec,
            expression="({ok:document.querySelectorAll('.meeting-merge-fields select').length===2})",
        )
        for index in (0, 1):
            await cdp.evaluate(f"document.querySelectorAll('.meeting-merge-fields select')[{index}].focus()")
            await press_key(cdp, "ArrowDown", 40)
        trigger = ".meeting-merge-voices > button"
    await wait_for_interaction_state(
        cdp,
        label="available-review",
        timeout_sec=timeout_sec,
        expression=f"""(() => {{
      const button = document.querySelector({json.dumps(trigger)});
      if(button && !button.disabled) button.focus();
      return {{ok:button && document.activeElement===button}};
    }})()""",
    )
    await press_key(cdp, "Enter", 13)
    await wait_for_interaction_state(
        cdp,
        label="guard-voice-dialog",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const modal=document.querySelector('[role=alertdialog]');
          return {ok:modal?.querySelector('button')===document.activeElement,visible:!!modal,
              active:document.activeElement?.tagName, dialogFocused:modal?.contains(document.activeElement),
              expanded:document.activeElement?.getAttribute('aria-expanded')};
        })()""",
    )
    result = await cdp.evaluate(r"""(async () => {
      await document.fonts.ready;
      await new Promise(resolve=>setTimeout(resolve,300));
      const dialog=document.querySelector('[role=alertdialog]');
      const buttons=[...dialog.querySelectorAll('button')];
      const rect=dialog.getBoundingClientRect();
      const bounds=rect.left>=0 && rect.right<=innerWidth+1 && rect.top>=0 && rect.bottom<=innerHeight+1;
      const visible=buttons.every(button=>{
        const r=button.getBoundingClientRect();
        return r.height>=32 && r.left>=rect.left && r.right<=rect.right+1 && button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
      });
      const copy=dialog.innerText;
      const review=copy.includes('synthetic') ? !copy.includes('@') :
        copy.includes('Speaker a1b2c3') && copy.includes('Grace Hopper') &&
        copy.indexOf('Grace Hopper')<copy.indexOf('Speaker a1b2c3');
      const panel=document.querySelector('main [data-page-shell]');
      const palette=node=>['--primary','--ring','--action','--accent'].map(token=>getComputedStyle(node).getPropertyValue(token).trim());
      const origin=palette(panel);
      const current=palette(dialog);
      const accentMatched=origin.every((value,index)=>value && value===current[index]);
      return {bounds,visible,review,accentMatched,cancelFocused:document.activeElement===buttons[0],overflow:dialog.scrollWidth-dialog.clientWidth};
    })()""")
    await capture_page_screenshot(cdp, output_dir=output, label=label, reset_scroll=False)
    await press_key(cdp, "Escape", 27)
    await wait_for_interaction_state(
        cdp,
        label="dismiss-voice-review",
        timeout_sec=timeout_sec,
        expression=f"""({{
      ok: !document.querySelector('[role=alertdialog]') && document.activeElement === document.querySelector({json.dumps(trigger)})
    }})""",
    )
    if not suggestions:
        await click_visible_target(
            cdp, label="collapse-voice-merge", selector=".meeting-merge-voices summary", timeout_sec=timeout_sec
        )
    result["ok"] = (
        result["bounds"]
        and result["visible"]
        and result["review"]
        and result["accentMatched"]
        and result["cancelFocused"]
        and result["overflow"] <= 1
    )
    return result


async def exercise_long_reader(cdp: CdpClient, output: Path, label: str, timeout_sec: float) -> dict[str, Any]:
    """Read partway into a summary, look up two terms, and return to the same section."""
    before = await cdp.evaluate(r"""(() => {
        const mobile=matchMedia('(max-width:767px)').matches;
        const summary=mobile ? document.scrollingElement : document.querySelector('[data-summary-scroll]');
        summary.scrollTop=720;
        return {mobile, hiddenBlocks:document.querySelectorAll('[data-transcript-block]').length,
                nodes:document.querySelectorAll('*').length,top:summary.scrollTop};
    })()""")
    await press_key(cdp, "f", 70, modifiers=2)
    await wait_for_interaction_state(
        cdp,
        label="focus-reader-search",
        timeout_sec=timeout_sec,
        expression="({ok:document.activeElement?.matches('[data-transcript-find-bar] input')})",
    )
    await cdp.evaluate("window.__readerStart=performance.now()")
    await cdp.call("Input.insertText", {"text": "e"})
    hit_sample = r"""(async expected => {
        const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
        const count=document.querySelector('[data-transcript-find-counter]');
        const counter=()=>count.textContent.replace(/[, .]/g,'');
        while (counter()!==expected+'/9900' && performance.now()-window.__readerStart<5000) await frame();
        await frame();
        await frame();
        const durationMs=Math.round(performance.now()-window.__readerStart);
        delete window.__readerStart;
        const painted=CSS.highlights?.get('scriber-transcript-hits');
        const valid=!painted || [...painted].every(range=>range.startContainer.isConnected &&
           range.startContainer.data.slice(range.startOffset,range.endOffset).toLowerCase()==='e');
        const current=CSS.highlights?.get('scriber-transcript-current')?.values().next().value;
        const rect=current?.getBoundingClientRect();
        const target=painted && [...painted][expected-1];
        const active=!!rect && !!target && current.toString().toLowerCase()==='e' &&
          target.startContainer===current.startContainer && target.startOffset===current.startOffset &&
          current.startContainer.parentElement?.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2));
        return {active,y:rect?.top,painted:painted?.size??0,valid,durationMs, count:count.textContent, marks:document.querySelectorAll('.transcript-content mark').length,
            blocks:document.querySelectorAll('[data-transcript-block]').length, nodes:document.querySelectorAll('*').length};
    })"""
    common = await cdp.evaluate(hit_sample + "(1)")
    await cdp.evaluate("window.__readerStart=performance.now()")
    await press_key(cdp, "Enter", 13, modifiers=8)
    wrapped = await cdp.evaluate(hit_sample + "(9900)")
    await capture_page_screenshot(cdp, output_dir=output, label=label + "-end", reset_scroll=False)
    await press_key(cdp, "Enter", 13)
    await cdp.evaluate("window.__readerStart=performance.now()")
    for _ in range(18):
        await press_key(cdp, "Enter", 13)
    stepped = await cdp.evaluate(hit_sample + "(19)")
    await press_key(cdp, "a", 65, modifiers=2)
    await cdp.call("Input.insertText", {"text": "uberblick"})
    # Press the key immediately. The next match belongs to the new search
    # even if its filtered result count has not reached the screen yet.
    await press_key(cdp, "Enter", 13, modifiers=8)
    last = await cdp.evaluate(r"""(async () => {
        const start=performance.now();
        const sample=()=>{
          const mark=document.querySelector('.transcript-content mark[data-active=true]');
          const count=document.querySelector('[data-transcript-find-counter]');
          const rect=mark?.getBoundingClientRect();
          const pane=mark?.closest('.t-acc-presence').getBoundingClientRect();
          const header=document.querySelector('.transcript-detail-header-sticky').getBoundingClientRect();
          const visible=!!rect && mark.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2));
          return {ok:visible && mark.textContent==='Überblick' && count?.innerText.replace(/\s/g,'')==='90/90',visible,count:count?.innerText,
            pane:pane && Math.round(Math.min(innerHeight,pane.bottom)-Math.max(header.bottom,pane.top)),
            y:rect?.top,focused:document.activeElement?.type==='search',scrollY};
        };
        while (!sample().ok && performance.now()-start<2500) await new Promise(resolve=>requestAnimationFrame(resolve));
        await new Promise(resolve=>setTimeout(resolve,300));
        return sample();
    })()""")
    await capture_page_screenshot(cdp, output_dir=output, label=label, reset_scroll=False)
    await press_key(cdp, "Escape", 27)
    await wait_for_interaction_state(
        cdp,
        label="close-reader-search",
        timeout_sec=timeout_sec,
        expression="({ok:document.activeElement?.matches('[data-transcript-find-toggle]')})",
    )
    if before["mobile"]:
        await click_visible_target(cdp, label="back-to-summary", selector="button.reader-jump", timeout_sec=timeout_sec)
    after = await cdp.evaluate(r"""(async () => {
        await new Promise(resolve=>setTimeout(resolve,300));
        const summary=matchMedia('(max-width:767px)').matches ? document.scrollingElement : document.querySelector('[data-summary-scroll]');
        return {current:CSS.highlights?.has("scriber-transcript-current"),painted:CSS.highlights?.get("scriber-transcript-hits")?.size??0,top:summary.scrollTop,marks:document.querySelectorAll('.transcript-content mark').length};
    })()""")
    return {
        "ok": before["top"] > 0
        and abs(after["top"] - before["top"]) <= 1
        and not before["hiddenBlocks"]
        and all(
            sample["valid"]
            and sample["active"]
            and sample["painted"] == 9900
            and not sample["marks"]
            and sample["blocks"] == 720
            for sample in (common, wrapped, stepped)
        )
        and common["count"].startswith("1 /")
        and wrapped["count"].replace(",", "").replace(".", "").startswith("9900 /")
        and stepped["count"].startswith("19 /")
        and not after["current"]
        and not after["painted"]
        and not after["marks"]
        and last["pane"] >= 190
        and last["ok"]
        and last["focused"],
        "before": before,
        "common": common,
        "wrapped": wrapped,
        "stepped": stepped,
        "last": last,
        "after": after,
    }


async def exercise_live_meeting_scroll(
    cdp: CdpClient, backend: FrontendSmokeBackend, timeout_sec: float
) -> dict[str, Any]:
    """Append a real socket message while a reader has scrolled into the previous turn."""
    before = await cdp.evaluate("""(async () => {
        const node = document.querySelector('.meeting-transcript-scroll');
        node.scrollTop -= 190;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return {offset: node.scrollTop, distance: node.scrollHeight - node.clientHeight - node.scrollTop};
    })()""")
    if not backend.meeting or before["distance"] < 100:
        return {"ok": False, "before": before}
    segment = {
        **backend.meeting["segments"][0],
        "id": "paragraph-260",
        "sequence": 261,
        "startMs": 1_560_000,
        "endMs": 1_564_200,
        "text": "Den Raum habe ich reserviert.",
    }
    await backend.broadcast_event(
        {"apiVersion": "1", "type": "meeting_segment", "meetingId": backend.meeting["id"], "segment": segment}
    )
    after = await wait_for_interaction_state(
        cdp,
        label="meeting-live-reading",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const node = document.querySelector('.meeting-transcript-scroll');
            return {ok: !!node.querySelector('[data-index="260"]'), offset: node.scrollTop,
                jump: !!node.parentElement.querySelector(':scope > button')};
        })()""",
    )
    if not after["jump"]:
        return {"ok": False, "before": before, "after": after}
    await click_visible_target(
        cdp,
        label="meeting-jump-to-latest",
        selector=".meeting-transcript-scroll + button",
        timeout_sec=timeout_sec,
    )
    end = await wait_for_interaction_state(
        cdp,
        label="meeting-last-turn",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const node = document.querySelector('.meeting-transcript-scroll');
            const missing = node.scrollHeight - node.scrollTop - node.clientHeight;
            return {ok: missing < 2 && node.innerText.includes('Den Raum habe ich reserviert.'), missing};
        })()""",
    )
    await press_key(cdp, "f", 70, modifiers=2)
    await wait_for_interaction_state(
        cdp,
        label="live-search-focused",
        timeout_sec=timeout_sec,
        expression="""({ok:document.activeElement?.dataset.testid === 'meeting-review-search'})""",
    )
    await cdp.call("Input.insertText", {"text": "Freitag"}, timeout=5)
    await press_key(cdp, "Enter", 13)
    match = await wait_for_interaction_state(
        cdp,
        label="meeting-live-first-match",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const node = document.querySelector('.meeting-transcript-scroll');
            const total = document.querySelector('[data-testid="meeting-review-match-count"]');
            return {ok:node?.scrollTop < 2 && !!node?.querySelector('[data-index="0"] mark') &&
              total?.innerText.includes('130'), label:total?.innerText, offset:node?.scrollTop};
        })()""",
    )
    await press_key(cdp, "Escape", 27)
    resumed = await wait_for_interaction_state(
        cdp,
        label="meeting-live-search-back-to-end",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const node = document.querySelector('.meeting-transcript-scroll');
            const missing = node?.scrollHeight - node?.scrollTop - node?.clientHeight;
            return {ok: missing < 2 && !!node?.querySelector('[data-index="260"]')
              && document.activeElement?.value === '', missing, offset:node?.scrollTop,
              jump: !!node?.parentElement.querySelector(':scope > button'),
              focus:document.activeElement?.dataset.testid, label:document.querySelector('[data-testid="meeting-review-match-count"]')?.innerText};
        })()""",
    )
    return {
        "ok": abs(after["offset"] - before["offset"]) < 2,
        "before": before,
        "after": after,
        "end": end,
        "match": match,
        "resumed": resumed,
    }


async def exercise_navigation_hover(cdp: CdpClient, output: Path, label: str) -> dict[str, Any]:
    """The selected section stays colored when the pointer previews a different one."""
    sample = r"""(async () => {
      const current=document.querySelector('aside nav [aria-current]');
      const target=document.querySelector('aside nav [data-page-accent="podcasts"]');
      const box=target.getBoundingClientRect();
      await new Promise(resolve=>requestAnimationFrame(resolve));
      await Promise.allSettled(target.getAnimations({subtree:true}).map(a=>a.finished));
      const colors=link=>[getComputedStyle(link).color,getComputedStyle(link.querySelector('svg')).stroke,
         getComputedStyle(link).backgroundColor];
      const badge=target.querySelector('span[aria-description]');
      return { x:box.x+box.width/2, y:box.y+box.height/2, hovered:target.matches(':hover'),
               active:colors(current), target:colors(target), badge:badge && getComputedStyle(badge).backgroundColor };
    })()"""
    before = await cdp.evaluate(sample)
    await cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": before["x"], "y": before["y"]})
    during = await cdp.evaluate(sample)
    await capture_page_screenshot(cdp, output_dir=output, label=label, reset_scroll=False)
    await cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1})
    after = await cdp.evaluate(sample)
    return {
        "ok": not before["hovered"]
        and during["hovered"]
        and before == after
        and before["active"] == during["active"]
        and all(a != b for a, b in zip(before["target"], during["target"], strict=True))
        and (not before["badge"] or before["badge"] != during["badge"]),
        "idle": before["target"],
        "hover": during["target"],
        "badgeIdle": before["badge"],
        "badgeHover": during["badge"],
    }


async def exercise_progress_motion(
    cdp: CdpClient, backend: FrontendSmokeBackend, source: str, *, timeout_sec: float
) -> dict[str, Any]:
    """Measure painted positions, not just the React values or declared transition."""
    record = backend.media_examples[source]
    initial = record["progress"]
    is_video = source == "youtube"
    counts = [17, 20, 23, 26, 29, 32, 35] if is_video else [6, 7]
    factor = 1024**2 if is_video else 1
    final_percent = round(counts[-1] * factor * 100 / initial["total"])

    async def publish(progress: dict[str, Any]) -> None:
        await backend.broadcast_event(
            {
                "apiVersion": "1",
                "type": "transcript_progress",
                "transcriptId": record["id"],
                "transcriptType": source,
                "progress": progress,
            }
        )

    await cdp.evaluate("""(() => {
      const rail = document.querySelector('.media-track');
      const fill = rail.querySelector('.media-fill');
      const samples = [];
      const record = now => {
        const transform = new DOMMatrixReadOnly(getComputedStyle(fill).transform);
        const box=rail.getBoundingClientRect();
        samples.push({position: 1 + transform.m41/box.width, y:box.y, time:now});
      };
      const measure = {active:true,samples};
      window.__progressMotion=measure;
      const frame = now => {
        if (!measure.active || !fill.isConnected) return;
        record(now);
        requestAnimationFrame(frame);
      };
      record(performance.now());
      requestAnimationFrame(frame);
    })()""")
    for count in counts:
        # Keep the HTTP response old and interleave a sample for another job.
        at = datetime.now(UTC).isoformat()
        await backend.broadcast_event(
            {
                "apiVersion": "1",
                "type": "transcript_progress",
                "transcriptId": "another",
                "transcriptType": source,
                "progress": {**initial, "sampledAt": at, "completed": 1},
            }
        )
        await publish({**initial, "sampledAt": at, "completed": count * factor})
        await asyncio.sleep(0.25)
    await publish(initial)
    await wait_for_interaction_state(
        cdp,
        label="current measured progress",
        timeout_sec=timeout_sec,
        expression=f"""(() => ({{
          ok: document.querySelector('.media-track')?.getAttribute('aria-valuenow') === '{final_percent}'
        }}))()""",
    )
    await asyncio.sleep(0.55)
    data = await cdp.evaluate("""(() => {
      const measure=window.__progressMotion;
      measure.active=false;
      const {samples}=measure;
      const deltas=samples.slice(1).map((s,i)=>s.position-samples[i].position);
      const positions=samples.map(s=>s.position);
      const y=samples.map(s=>s.y);
      return {
        reduced:matchMedia('(prefers-reduced-motion: reduce)').matches,
        frames:samples.length,changes: deltas.filter(d=>d>0.00001).length,
        first:positions.at(0),last:positions.at(-1), maxAdvance: Math.max(...deltas),
        backwards: deltas.filter(d=>d<-.00001).length,layoutShift:Math.max(...y)-Math.min(...y),
        percent:document.querySelector('.media-track')?.getAttribute('aria-valuenow'),
        forecast:document.querySelector('.media-time[data-estimate]')?.innerText || '',
        staleContent:!!document.querySelector('.transcript-detail-accordion')
      };
    })()""")
    now = datetime.now(UTC).isoformat()
    await publish({"phase": "retrying", "phaseStartedAt": now, "sampledAt": now, "etaSeconds": 9})
    data["retry"] = await wait_for_interaction_state(
        cdp,
        label="retry without stale percentage",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const root=document.querySelector('.media-progress[data-phase="retrying"]');
          const animation=root?.querySelector('.media-pulse');
          const label=root?.querySelector('.media-time[data-estimate]')?.innerText;
          const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
          return {ok:!!animation && !root.querySelector('[aria-valuenow], .media-percent') &&
            !!label?.match(/Next attempt|Nächster Versuch/) &&
            (!reduced || getComputedStyle(animation).animationName==='none'), label};
        })()""",
    )
    data["ok"] = (
        data["backwards"] == 0
        and data["layoutShift"] < 1
        and data["percent"] == str(final_percent)
        and abs(data["last"] - counts[-1] * factor / initial["total"]) < 0.001
        and (data["changes"] <= len(counts) if data["reduced"] else data["changes"] > len(counts))
        and bool(data["forecast"])
        and not data["staleContent"]
        and data["retry"]["ok"]
    )
    return data


async def prepare_held_dictation(
    cdp: CdpClient, backend: FrontendSmokeBackend, case: str, *, timeout_sec: float
) -> None:
    """A completed dictation can be offered from a different page without revealing its text."""
    await cdp.evaluate("""(() => {
        window.__heldWrites=[];
        Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
          writeText:async text=>{window.__heldWrites.push(text);}
        }});
    })()""")
    event = {
        "apiVersion": "1",
        "type": "dictation_insertion_skipped",
        "reason": "target_changed" if case == "held" else "insertion_unconfirmed",
        "transcriptId": HELD_DICTATION_ID,
    }
    await backend.broadcast_event(event)
    await backend.broadcast_event(event)
    await wait_for_interaction_state(
        cdp,
        label="held-dictation",
        timeout_sec=timeout_sec,
        expression=f"""(() => {{
            const bar=document.querySelector('.held-dictation');
            const button=bar?.querySelector('.held-actions button');
            return {{ok: bar?.querySelector('a')?.pathname === '/transcript/{HELD_DICTATION_ID}'
                && Boolean(button)==={json.dumps(case == "held")} && window.__heldWrites.length===0
                && !bar?.innerText.includes('Nachtrag') && !bar?.innerText.includes('PRIVATE_PAYLOAD')}};
        }})()""",
    )


async def exercise_held_dictation(
    cdp: CdpClient, backend: FrontendSmokeBackend, case: str, *, timeout_sec: float
) -> dict[str, Any]:
    selector = ".held-actions button" if case == "held" else ".held-actions a"
    before = backend.transcript_detail_counts.get(HELD_DICTATION_ID, 0)
    await cdp.evaluate(f"document.querySelector({json.dumps(selector)}).focus()")
    await press_key(cdp, "Enter", 13)
    expected = (
        f"window.__heldWrites.length === 1 && window.__heldWrites[0] === {json.dumps(HELD_DICTATION_TEXT)}"
        if case == "held"
        else f"window.__heldWrites.length === 0 && location.pathname === '/transcript/{HELD_DICTATION_ID}'"
        " && document.querySelector('main')?.innerText.includes('Nachtrag')"
    )
    await wait_for_interaction_state(
        cdp,
        label="held-dictation-action",
        timeout_sec=timeout_sec,
        expression=f"({{ok: !document.querySelector('.held-dictation') && {expected}}})",
    )
    reads = backend.transcript_detail_counts.get(HELD_DICTATION_ID, 0) - before
    return {
        "ok": reads == 1,
        "reads": reads,
        "action": case,
        "writes": await cdp.evaluate("window.__heldWrites.length"),
    }


def hidden_channel_targets(positions: dict[str, Any]) -> list[str]:
    """Report controls outside the viewport or covered by a sticky header."""
    return [
        name
        for name, rect in positions["targets"].items()
        if not rect or not rect["hit"] or rect["top"] < -1 or rect["bottom"] > positions["height"] + 1
    ]


class YoutubeChannelSample:
    """Drive local subscriptions through the rendered controls, once at each requested width."""

    def __init__(
        self, cdp: CdpClient, backend: FrontendSmokeBackend, *, timeout_sec: float, output: Path, label: str
    ) -> None:
        self.cdp = cdp
        self.backend = backend
        self.timeout_sec = timeout_sec
        self.output = output
        self.label = label
        self.steps: list[str] = []
        self.screenshots: dict[str, str] = {}
        self.placement: dict[str, dict[str, Any]] = {}

    async def click(self, selector: str) -> None:
        await click_visible_target(self.cdp, label=selector, selector=selector, timeout_sec=self.timeout_sec)

    async def expect(self, step: str, **expected: Any) -> None:
        await wait_for_interaction_state(
            self.cdp,
            label=f"{self.label}-{step}",
            timeout_sec=self.timeout_sec,
            expression="""(() => {
              if (!document.body || !window.__scriberSmoke) return {ok:false, ready:document.readyState};
              const one = selector => document.querySelector(selector);
              const all = selector => Array.from(document.querySelectorAll(selector));
              const video = card => new URL(card.querySelector('a.video-original').href).searchParams.get('v');
              const saved = JSON.parse(localStorage.getItem('scriber:youtube-subscriptions:v1') || '[]');
              const cards = all('.youtube-result-card');
              const actual = {
                search: !!one('#youtube-source-search'),
                channelView: !!one('.youtube-views button:last-child[aria-pressed=true]') && !!one('#youtube-channel-search'),
                channel: one('.youtube-channel-header a')?.pathname.split('/').pop() || '',
                preview: !!one('.youtube-channel-header > button:enabled'),
                selected: !!one('.youtube-channel-list li button[aria-pressed=true]'),
                subscriptions: all('.youtube-channel-list li').length,
                saved: saved.length,
                videos: cards.map(video),
                hits: all('.youtube-channel-hit h3').map(node => node.textContent),
                fresh: cards.filter(card => card.querySelector('.youtube-new')).map(video),
                badges: all('.youtube-channel-list .youtube-new').length,
                filtered: !!one('.youtube-channel-actions button[aria-pressed=true]'),
                loading: !!one('.youtube-channel-progress button:enabled'),
                offline: !!one('.media-help[data-kind=offline] [role=alert]'),
                empty: !!one('.youtube-channel-empty'),
                safe: !document.body.innerText.includes('PRIVATE_PAYLOAD') && !location.href.includes('PRIVATE_PAYLOAD')
                  && saved.every(row=>Object.keys(row).every(key=>['channelId','title','confirmedAt','seenThrough'].includes(key)))
                  && !JSON.stringify(saved).includes('PRIVATE_PAYLOAD') && !JSON.stringify(saved).includes('https://')
                  && !window.__scriberSmoke.pageErrors.length && !window.__scriberSmoke.unhandledRejections.length,
              };
              const ok = actual.safe && Object.entries(__EXPECTED__).every(([key, value]) =>
                JSON.stringify(actual[key]) === JSON.stringify(value));
              return {ok, ...actual};
            })()""".replace("__EXPECTED__", json.dumps(expected)),
        )
        self.steps.append(step)

    async def capture(self, name: str, selector: str, **targets: str) -> None:
        # A click helper can scroll an unreachable-looking result into view.
        # First record the actual response to the user's preceding action.
        positions = await self.cdp.evaluate(
            """(async () => {
              await document.fonts.ready;
              await new Promise(resolve=>setTimeout(resolve,420));
              const before = document.querySelector(__SELECTOR__).getBoundingClientRect();
              const targets = {};
              for (const [name, selector] of Object.entries(__TARGETS__)) {
                const node = document.querySelector(selector);
                if (!node) { targets[name] = null; continue; }
                const box = node.getBoundingClientRect();
                const x = box.left + box.width/2;
                const hit = box.width > 0 && box.height > 0 &&
                  [box.top+5, box.top+box.height/2, box.bottom-5].every(y=>node.contains(document.elementFromPoint(x,y)));
                targets[name] = {top:Math.round(box.top),bottom:Math.round(box.bottom),hit};
              }
              const controls = document.querySelectorAll('.youtube-views button,.youtube-lookup button,' +
                '.youtube-channel-workspace button,.youtube-channel-header h2,.youtube-channel-workspace .youtube-new');
              const clipped = [...controls].filter(node => {
                const rect = node.getBoundingClientRect();
                return rect.width && (rect.left < -2 || rect.right > innerWidth + 2 ||
                  node.scrollWidth > node.clientWidth + 3 || node.scrollHeight > node.clientHeight + 3);
              }).map(node => node.className.slice(0, 60));
              return {initialTop: Math.round(before.top), initiallyVisible: before.top < innerHeight && before.bottom > 0,
                height:innerHeight, targets, clipped};
            })()""".replace("__SELECTOR__", json.dumps(selector)).replace("__TARGETS__", json.dumps(targets))
        )
        self.placement[name] = {**positions, "hidden": hidden_channel_targets(positions)}
        if targets:
            label = "entry" if name == "preview" else "feedback"
            self.screenshots[label] = await capture_page_screenshot(
                self.cdp, output_dir=self.output, label=f"{self.label}-{label}", reset_scroll=False
            )
        await self.cdp.evaluate(
            """(async () => {
              document.querySelector(__SELECTOR__).scrollIntoView({block:'center',behavior:'instant'});
              await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
            })()""".replace("__SELECTOR__", json.dumps(selector))
        )
        self.screenshots[name] = await capture_page_screenshot(
            self.cdp, output_dir=self.output, label=f"{self.label}-{name}", reset_scroll=False
        )

    async def prepare(self) -> None:
        backend = self.backend
        if await self.cdp.evaluate("!!document.querySelector('.info-tooltip-panel')"):
            await press_key(self.cdp, "Escape", 27)
        await self.click("#youtube-source-search")
        await self.cdp.call("Input.insertText", {"text": CHANNEL_SEARCH})
        await self.click(".youtube-lookup button[type=submit]")
        await self.click(".youtube-channel-link")
        await self.expect(
            "preview", channelView=True, channel=CHANNEL_ID, preview=True, saved=0, videos=["lake-smoke1"]
        )
        await self.capture(
            "preview",
            ".youtube-channel-header",
            title=".youtube-channel-header h2",
            subscribe=".youtube-channel-header > button:enabled",
        )
        await self.click(".youtube-channel-header > button")
        await self.expect("subscribe", selected=True, subscriptions=1, saved=1, fresh=[], badges=0)
        await self.click(".youtube-views button:first-child")
        await self.expect("video-search-retained", search=True, videos=["lake-smoke1"])
        await self.click(".youtube-views button:last-child")
        await self.click("#youtube-channel-search")
        await self.cdp.call("Input.insertText", {"text": CHANNEL_NAME})
        await self.click(".youtube-lookup button[type=submit]")
        titles = [youtube_channel_sample(channel_id)["title"] for channel_id in (CHANNEL_ID, SECOND_CHANNEL_ID)]
        await self.expect("name-search", hits=titles, saved=1, videos=[])
        await self.capture("results", ".youtube-channel-hits")
        await self.click(".youtube-field button")
        await self.expect("name-search-cleared", hits=[], saved=1)
        await self.click("#youtube-channel-search")
        await self.cdp.call(
            "Input.insertText", {"text": f"https://www.youtube.com/{SECOND_CHANNEL_HANDLE}/videos?si=PRIVATE_PAYLOAD"}
        )
        await self.click(".youtube-lookup button[type=submit]")
        await self.expect("handle", channel=SECOND_CHANNEL_ID, preview=True, saved=1, videos=["food-smoke1"])
        await self.click(".youtube-channel-header > button")
        await self.expect("second-subscription", subscriptions=2, saved=2, selected=True, fresh=[])
        await self.click(".youtube-channel-list > button:first-child")
        await self.expect("all", selected=False, videos=["food-smoke1", "lake-smoke1"])
        await self.click(".youtube-channel-list li:last-child button")
        await self.expect("switch", channel=CHANNEL_ID, selected=True, videos=["lake-smoke1"])

        # Use the same clock that established seenThrough. The second, explicitly
        # requested read sees a newer publication, never a future-dated upload.
        backend.youtube_channel_publication = await self.cdp.evaluate("new Date().toISOString()")
        gate = backend.youtube_channel_gate = asyncio.Event()
        try:
            await self.click(".youtube-channel-header .youtube-channel-actions button:first-child")
            await self.expect("refreshing", loading=True, videos=["lake-smoke1"])
        finally:
            gate.set()
            backend.youtube_channel_gate = None
        await self.expect("new", loading=False, videos=["lake-smoke2", "lake-smoke1"], fresh=["lake-smoke2"], badges=1)
        await self.capture("feed", ".video-results > .youtube-channel-actions")
        await self.cdp.evaluate(
            "document.querySelector('.youtube-page').scrollIntoView({block:'start',behavior:'instant'})"
        )

    async def finish(self) -> dict[str, Any]:
        backend = self.backend
        filters = ".video-results > .youtube-channel-actions"
        await self.click(filters + " button[aria-pressed=false]")
        await self.expect("new-only", filtered=True, videos=["lake-smoke2"])
        await self.click(filters + " button:last-child")
        await self.expect("seen", filtered=True, empty=True, videos=[], badges=0)
        await self.click(filters + " button[aria-pressed=true]")
        await self.expect("all-seen", videos=["lake-smoke2", "lake-smoke1"], fresh=[])
        backend.youtube_channel_offline = True
        try:
            await self.click(".youtube-channel-header .youtube-channel-actions button:first-child")
            await self.expect("offline", offline=True, loading=False, videos=["lake-smoke2", "lake-smoke1"], saved=2)
            await self.capture(
                "offline", ".media-help[data-kind=offline]", help=".media-help[data-kind=offline] [role=alert]"
            )
        finally:
            backend.youtube_channel_offline = False

        # Reopening the library must restore the choices and seen date without
        # issuing a single lookup until the user actually chooses a channel.
        await self.cdp.call("Page.reload", timeout=10)
        await self.expect("reloaded", search=True, saved=2)
        await self.click(".youtube-views button:last-child")
        await self.expect("local-list", subscriptions=2, videos=[], loading=False)
        idle_reads = len(backend.youtube_channel_requests)
        await self.click(".youtube-channel-list li:last-child button")
        await self.expect("seen-after-reload", channel=CHANNEL_ID, videos=["lake-smoke2", "lake-smoke1"], fresh=[])
        remove = ".youtube-channel-header .youtube-channel-actions button:last-child"
        await self.click(remove)
        await self.expect("remove", subscriptions=1, saved=1, videos=[])
        await self.click(".youtube-channel-list li button")
        await self.expect("remaining", channel=SECOND_CHANNEL_ID, videos=["food-smoke1"])
        await self.click(remove)
        await self.expect("remove-last", subscriptions=0, saved=0, empty=True, videos=[])
        await self.click(".youtube-views button:first-child")
        await self.expect("back", search=True, videos=[])
        expected = [CHANNEL_ID, SECOND_CHANNEL_HANDLE, CHANNEL_ID, CHANNEL_ID, CHANNEL_ID, SECOND_CHANNEL_ID]
        return {
            "ok": idle_reads == 4
            and backend.youtube_channel_requests == expected
            and backend.youtube_search_requests == [CHANNEL_SEARCH]
            and backend.youtube_name_searches == [CHANNEL_NAME]
            and not backend.youtube_transcribe_requests
            and not any(view["clipped"] or view["hidden"] for view in self.placement.values()),
            "steps": self.steps,
            "screenshots": self.screenshots,
            "placement": self.placement,
            "searches": len(backend.youtube_search_requests),
            "channelReads": len(backend.youtube_channel_requests),
            "starts": len(backend.youtube_transcribe_requests),
        }


async def prepare_media_help(cdp: CdpClient, case: str, *, timeout_sec: float) -> None:
    """Drive failed requests against the isolated backend. Never change host network state."""
    if case == "offline":
        await cdp.evaluate("""(() => {
            Object.defineProperty(navigator, 'onLine', {configurable:true, value:false});
            window.dispatchEvent(new Event('offline'));
        })()""")
    if case == "help":
        await cdp.evaluate("""(() => {
            document.querySelector('#file-open').focus();
            const input = document.querySelector('input[type=file]');
            const transfer = new DataTransfer();
            for (const name of ['too-large-smoke.wav', 'unknown-smoke.wav']) {
              transfer.items.add(new File(['sample'], name, {type:'audio/wav'}));
            }
            input.files = transfer.files;
            input.dispatchEvent(new Event('change', {bubbles:true}));
        })()""")
        await wait_for_interaction_state(
            cdp,
            label="file-help",
            timeout_sec=timeout_sec,
            expression="({ok:document.querySelectorAll('.file-import-row .media-help').length === 2})",
        )
        return

    await cdp.evaluate("""(() => {
        const input = document.querySelector('#youtube-source-search');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, 'Interviews am Bodensee');
        input.dispatchEvent(new Event('input',{bubbles:true}));
    })()""")
    await click_visible_target(
        cdp, label="send-search", selector="main form button[type=submit]", timeout_sec=timeout_sec
    )
    if case == "unconfirmed":
        await click_visible_target(
            cdp, label="help-start", selector=".video-results article button", timeout_sec=timeout_sec
        )
    await wait_for_interaction_state(
        cdp,
        label=f"youtube-{case}",
        timeout_sec=timeout_sec,
        expression="""(() => {
            const help = document.querySelector('main .media-help');
            return {ok:!!help?.querySelector('button') && !!help.querySelector('[role=alert]')
              && document.querySelector('#youtube-source-search').value === 'Interviews am Bodensee'
              && !document.body.innerText.includes('PRIVATE_PAYLOAD'),
              kind:help?.dataset.kind, pressed:document.activeElement?.tagName,
              first:document.querySelector('main')?.innerText.slice(0,200)};
        })()""",
    )


async def exercise_media_help(cdp: CdpClient, backend: FrontendSmokeBackend, *, timeout_sec: float) -> dict[str, Any]:
    """Visit fixes through the real controls and count attempted requests."""
    case = backend.media_help_case

    async def activate(selector: str, step: str) -> None:
        await click_visible_target(cdp, selector=selector, label=f"{case}-{step}", timeout_sec=timeout_sec)

    async def expect(selector: str, step: str) -> None:
        await wait_for_interaction_state(
            cdp,
            label=f"{case}-{step}",
            timeout_sec=timeout_sec,
            expression="({ok:!!document.querySelector(" + json.dumps(selector) + ")})",
        )

    primary = ".media-help-actions button:first-child"
    expected = {"searches": 1, "starts": 0, "files": 0}
    if case == "access":
        # A reference is optional. Only the user should expose it for support.
        await activate('.media-help[data-kind="youtubeKey"] summary', "show-reference")
        await expect(".media-help-support[open] .media-help-ref", "shown")
        if "ac" * 16 not in await cdp.evaluate("document.querySelector('.media-help-ref').innerText"):
            raise RuntimeError("YouTube search error did not preserve the support reference")
        await activate('.media-help[data-kind="youtubeKey"] ' + primary, "open-settings")
        await expect("main #settings-api-keys", "destination")
    elif case == "offline":
        # A browser offline event must not pause reads from the local service.
        await press_key(cdp, "k", 75, modifiers=2)
        await expect("[role=dialog] [cmdk-input]:focus", "local-search")
        await cdp.call("Input.insertText", {"text": "Synthetic Recording 00003"})
        await expect('[data-command-transcripts=search] [data-value="transcript:mic-00002"]', "local-results")
        await press_key(cdp, "Escape", 27)
        await expect("body:not(:has([cmdk-input]))", "close-local-search")
        await cdp.evaluate("""(() => {
            delete navigator.onLine;
            window.dispatchEvent(new Event('online'));
        })()""")
        await expect('.media-help[data-kind="backOnline"] [role=status]', "back-online")
        if len(backend.youtube_search_requests) != 1:
            raise RuntimeError("YouTube retried without a user action after reconnection")
        backend.media_help_case = ""
        await activate('.media-help[data-kind="backOnline"] ' + primary, "repeat-search")
        await expect(".video-results article button", "results")
        expected["searches"] = 2
    else:
        if case == "unconfirmed":
            await activate('.media-help[data-kind="unconfirmed"] .media-help-actions button:last-child', "another")
            await expect("[role=alertdialog] button:focus", "explicit-confirmation")
            await press_key(cdp, "Escape", 27)
            await expect("body:not(:has([role=alertdialog]))", "cancel")
            expected["starts"] = 1
        else:
            await expect('.file-import-row .media-help[data-kind="fileSize"]', "size")
            expected.update(searches=0, files=2)
        await activate('.media-help[data-kind="unconfirmed"] ' + primary, "check-history")
        await expect(".media-queue:focus, .transcription-history:focus", "safe-destination")
    counts = {
        "searches": len(backend.youtube_search_requests),
        "starts": len(backend.youtube_transcribe_requests),
        "files": len(backend.file_uploads),
    }
    return {"ok": counts == expected, "case": case, **counts}


async def select_cohere(cdp: CdpClient, timeout_sec: float) -> None:
    await click_visible_target(cdp, label="onnx-model", selector="#onnx-model", timeout_sec=timeout_sec)
    await click_visible_button(
        cdp, label="Cohere Transcribe 2", selector="[role=option]", exact_text=False, timeout_sec=timeout_sec
    )
    await wait_for_interaction_state(
        cdp,
        label="cohere-only-q4",
        timeout_sec=timeout_sec,
        expression="""(() => {
          const format = document.querySelector('#onnx-fixed-format')?.innerText;
          const selector = document.querySelector('#onnx-quantization');
          return {ok: format === 'Q4' && !selector, format};
        })()""",
    )
    await cdp.evaluate("document.querySelector('#setting-onnx').scrollIntoView({block:'start',behavior:'instant'})")


async def exercise_cohere(
    cdp: CdpClient, backend: FrontendSmokeBackend, output: Path, label: str, *, locale: str, timeout_sec: float
) -> dict[str, Any]:
    """Keep the simulated installation separate from the explicit provider and spoken-language choices."""
    gate = backend.cohere_gate
    assert gate is not None
    screenshots = {}
    selection = {"onnxModel": cohere.MODEL_ID, "onnxQuantization": cohere.QUANTIZATION}
    activate = "Lokal (ONNX) verwenden" if locale == "de" else "Use Local ONNX"
    language = "Transkriptionssprache" if locale == "de" else "Transcription language"

    async def click(text: str) -> None:
        await click_visible_button(cdp, label=text, selector="#setting-onnx button", timeout_sec=timeout_sec)

    async def expect(step: str, condition: str) -> None:
        await wait_for_interaction_state(
            cdp,
            label=f"cohere-{step}",
            timeout_sec=timeout_sec,
            expression=f"""(() => {{
              const text = document.querySelector('#setting-onnx')?.innerText || '';
              const status = document.querySelector('#setting-onnx [aria-live=polite]')?.innerText;
              const provider = document.querySelector('#settings-providers [role=radio][aria-checked=true]')?.innerText;
              const cloud = provider?.includes('Soniox') && document.querySelector('#onnx-provider-hint')?.innerText.includes('Soniox');
              const local = provider?.includes('Cohere Transcribe 2');
              const details = document.querySelector('#setting-onnx details[open]');
              const buttons = [...document.querySelectorAll('#setting-onnx button:enabled')].map(b=>b.innerText.trim());
              const ready = buttons.includes({json.dumps(activate)});
              const warning = /Nachbearbeitung.*Cloud|cleanup.*cloud/i.test(text);
              const codes = [...document.querySelectorAll('.settings-languages input')].map(i=>i.value).sort();
              const chosen = document.querySelector('.settings-languages input:checked')?.value;
              return {{ok: {condition}, status, cloud, local, buttons, warning, codes, chosen}};
            }})()""",
        )
        if step != "selected":
            screenshots[step] = await capture_page_screenshot(
                cdp, output_dir=output, label=f"{label}-{step}", reset_scroll=False
            )

    await expect(
        "selected",
        "cloud && warning && !ready && !details && text.includes('Cohere Transcribe 2') && text.includes('14 ')"
        " && /Keine Zeitmarken|No word timestamps/.test(text)",
    )
    # Measure complete words instead of imposing a particular header or badge arrangement.
    hint = await cdp.evaluate(r"""(() => {
      const box = document.querySelector('#onnx-provider-hint');
      const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
      const range = document.createRange();
      let splitWords = 0;
      while (walker.nextNode()) {
        const node = walker.currentNode;
        for (const word of node.data.matchAll(/\p{L}+/gu)) {
          range.setStart(node, word.index);
          range.setEnd(node, word.index + word[0].length);
          if (range.getClientRects().length > 1) splitWords++;
        }
      }
      return {width:box.clientWidth, splitWords};
    })()""")
    summary = "#setting-onnx details > summary"
    await click_visible_target(cdp, label="cohere-source", selector=summary, timeout_sec=timeout_sec)
    await expect(
        "details",
        f"details?.innerText.includes({json.dumps(cohere.REPO)}) && details.querySelector('p').innerText.split(',').length === 14",
    )
    await click_visible_target(cdp, label="cohere-close-source", selector=summary, timeout_sec=timeout_sec)
    explicit = backend.settings_patches == [selection] and not backend.cohere_downloads
    try:
        await click("Herunterladen" if locale == "de" else "Download")
        await expect(
            "verifying", "cloud && !details && !ready && /Wird geprüft|Verifying/.test(status) && text.includes('99%')"
        )
        progress = await cdp.evaluate("""(() => {
          const bar = document.querySelector('#setting-onnx [role=progressbar]');
          const label = [...document.querySelectorAll('#setting-onnx span')].find(n => n.innerText.trim()==='99%');
          if (!bar?.firstElementChild || !label) return {lines:0};
          const range = document.createRange();
          range.selectNodeContents(label);
          return {
            lines: new Set([...range.getClientRects()].map(r=>Math.round(r.top))).size,
            forced: matchMedia('(forced-colors: active)').matches,
            track: getComputedStyle(bar).backgroundColor,
            fill: getComputedStyle(bar.firstElementChild).backgroundColor,
          };
        })()""")
    finally:
        gate.set()
    await expect("installed", "cloud && warning && ready && /^(Heruntergeladen|Downloaded)$/.test(status)")
    explicit = explicit and backend.settings_patches == [selection] and backend.cohere_downloads == 1
    await click(activate)
    await expect("active", f"local && warning && !ready && buttons.includes({json.dumps(language)})")
    await click(language)
    await click_visible_target(
        cdp, label="spoken-german", selector=".settings-languages input[value=de] + label", timeout_sec=timeout_sec
    )
    codes = sorted(["auto", *cohere.LANGUAGES])
    await expect("languages", f"chosen === 'de' && JSON.stringify(codes) === JSON.stringify({json.dumps(codes)})")
    expected = [selection, {"defaultSttService": "onnx_local"}, {"language": "de"}]
    readable = hint["width"] > 0 and not hint["splitWords"] and progress["lines"] == 1
    if progress.get("forced"):
        progress["contrast"] = text_contrast(progress["fill"], progress["track"], 1)
        readable = readable and (progress["contrast"] or 0) >= 3
    return {
        "ok": readable and explicit and backend.settings_patches == expected,
        "hint": hint,
        "progress": progress,
        "explicitSwitch": explicit,
        "downloads": backend.cohere_downloads,
        "languages": codes,
        "screenshots": screenshots,
    }


async def exercise_meeting_signal(cdp: CdpClient, backend: FrontendSmokeBackend, timeout_sec: float) -> None:
    """Each ring of the sign follows its own input while the other one rests."""
    assert backend.meeting is not None
    meeting_id = backend.meeting["id"]

    async def frames(source: str, rms: float) -> dict[str, int]:
        """Play a level for a moment and count the different pictures of both rings."""
        seen: dict[str, set[int]] = {"microphone": set(), "system": set()}
        for _ in range(12):
            await backend.broadcast_event(
                {
                    "apiVersion": "1",
                    "type": "meeting_audio_level",
                    "meetingId": meeting_id,
                    "source": source,
                    "rms": rms,
                }
            )
            sample = await cdp.evaluate(
                "new Promise(resolve=>setTimeout(()=>requestAnimationFrame(()=>{"
                + SIGN_FINGERPRINT
                + r"""
                const sign=document.querySelector('.meetings-page .sound-sign[data-sign="meetings"]');
                resolve({microphone:fingerprint(sign,0.2,0.36), system:fingerprint(sign,0.64,0.8)});
              }),40))"""
            )
            for side, value in sample.items():
                seen[side].add(value)
        return {side: len(values) for side, values in seen.items()}

    async def rest() -> None:
        deadline = time.monotonic() + timeout_sec
        while max((await frames("microphone", 0)).values()) > 1:
            if time.monotonic() > deadline:
                raise RuntimeError("The meeting sign keeps moving in silence")

    for source, other in (("microphone", "system"), ("system", "microphone")):
        # A previous viewport may still be displaying the two-channel sample.
        await rest()
        moved = await frames(source, 0.32)
        if moved[source] < 4 or moved[other] != 1:
            raise RuntimeError(f"The meeting sign does not separate its inputs ({source}): {moved}")
        await frames(source, 0)
    await rest()


async def inspect_layouts(
    cdp: CdpClient, args: argparse.Namespace, base_url: str, backend: FrontendSmokeBackend
) -> dict[str, Any]:
    """Reproduce responsive layouts with synthetic records in an isolated Chrome profile."""
    locale, theme = args.layout.split("-")
    motion = "reduce" if args.accessibility else "no-preference"
    features = [{"name": "prefers-reduced-motion", "value": motion}]
    if args.accessibility == "contrast":
        features.extend(
            [
                {"name": "forced-colors", "value": "active"},
                {"name": "prefers-color-scheme", "value": theme},
            ]
        )
    await cdp.call("Emulation.setEmulatedMedia", {"features": features})
    await cdp.call(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": f"localStorage.setItem('scriber-theme', '{theme}'); localStorage.setItem('scriber-ui-locale', '{locale}');"
        },
    )
    output = Path(args.evidence_dir or Path(args.output).with_suffix(""))
    samples = []
    for route in args.routes:
        backend.media_examples.clear()
        # Seed the detail before the shell's compact active-meeting read. A
        # previous route must never provide a second, unrelated recording.
        backend.meeting = (
            backend._example_meeting(route.removeprefix("/meetings/"))
            if route.startswith("/meetings/example-")
            else None
        )
        slug = route.strip("/").replace("/", "-").replace("#settings-", "-").replace("#", "-") or "live"
        # A hash change alone keeps the previous document's focus and scroll position.
        # Load each settings sample from a fresh page, as for all other workspaces.
        path, _, fragment = route.partition("#")
        url = f"{path}?sample={fragment}#{fragment}" if fragment else path
        dictation_case = fragment if path == "/" and fragment in {"held", "unverified"} else ""
        if dictation_case:
            slug = f"live-{dictation_case}"
        channel_case = route == "/youtube#channels"
        # Count unexpected requests during the initial page load too.
        if channel_case:
            backend.reset_channel_sample()
        backend.media_help_case = fragment if path in {"/file", "/youtube"} and not channel_case else ""
        cleanup_check = route == "/settings#setting-cleanup"
        cohere_check = route == "/settings#setting-onnx"
        previous_settings = backend.settings
        podcast_case = fragment if path == "/podcasts" and fragment in {"rules", "library", "shelf", "resume"} else ""
        backend.podcasts.large_shelf = podcast_case == "shelf"
        backend.cleanup_switch_fault = cleanup_check
        if cleanup_check:
            backend.settings["postProcessingEngine"] = "local"
            backend.settings_patches.clear()
        initial_focus = None
        speaker_panel = route in {"/meetings/example-speakers", "/meetings/example-people"}
        for width_index, width in enumerate(args.widths):
            last_width = width_index == len(args.widths) - 1
            if cohere_check:
                # Each width exercises the entire choice from a clean cloud configuration.
                backend.reset_cohere_sample()
                url = f"{path}?sample={fragment}-{width_index}#{fragment}"
            if width_index == 0 or cohere_check:
                await cdp.call("Page.navigate", {"url": base_url + url})
                await wait_for_interaction_state(
                    cdp,
                    label=route,
                    timeout_sec=args.page_timeout_sec,
                    expression=f"""(() => ({{
                      ok: location.pathname + location.hash === {json.dumps(route)} && document.readyState === 'complete'
                        && !!document.querySelector({json.dumps(LAYOUT_PAGES[route])}),
                      text: document.body?.innerText.slice(0, 180)
                    }}))()""",
                )
            await cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": LAYOUT_HEIGHTS[width],
                    "mobile": False,
                    "deviceScaleFactor": args.display_scale,
                },
            )
            if width_index == 0 and (
                speaker_panel
                or dictation_case
                or podcast_case
                or channel_case
                or cleanup_check
                or cohere_check
                or backend.media_help_case
            ):
                # The first Tab belongs to a fresh page. Once a user activates
                # a control, the next Tab should continue from that control.
                if args.accessibility and not args.layout_end:
                    initial_focus = await inspect_keyboard(
                        cdp, anchor_id=fragment if cleanup_check or cohere_check else None
                    )
                if backend.media_help_case:
                    backend.youtube_search_requests.clear()
                    backend.youtube_transcribe_requests.clear()
                    backend.file_uploads.clear()
                    await prepare_media_help(cdp, backend.media_help_case, timeout_sec=args.page_timeout_sec)
                if dictation_case:
                    await prepare_held_dictation(cdp, backend, dictation_case, timeout_sec=args.page_timeout_sec)
                if podcast_case:
                    await prepare_podcast_sample(cdp, podcast_case, timeout_sec=args.page_timeout_sec)
                if cleanup_check:
                    await click_visible_target(
                        cdp,
                        label="switch-to-cloud",
                        selector="#setting-cleanup .segmented-control button:first-child",
                        timeout_sec=args.page_timeout_sec,
                    )
                    await wait_for_interaction_state(
                        cdp,
                        label="cleanup-unconfirmed",
                        timeout_sec=args.page_timeout_sec,
                        expression="""(() => {
                          const button = document.querySelector('[data-cleanup-confirmation=unconfirmed] button');
                          const controls = document.querySelectorAll('#setting-cleanup .segmented-control button');
                          return {ok: button?.getBoundingClientRect().top >= 0 && controls.length === 2
                            && getComputedStyle(controls[0].parentNode, '::before').content === 'none'
                            && [...controls].every(node => node.disabled && node.getAttribute('aria-pressed') !== 'true')
                            && !document.body.innerText.includes('PRIVATE_PAYLOAD')};
                        })()""",
                    )
            if cohere_check:
                await select_cohere(cdp, args.page_timeout_sec)
            channel_sample = None
            if channel_case:
                channel_sample = YoutubeChannelSample(
                    cdp,
                    backend,
                    timeout_sec=args.page_timeout_sec,
                    output=output,
                    label=f"{slug}-{width}-{args.layout}",
                )
                await channel_sample.prepare()
            if speaker_panel and width_index == 0:
                await click_visible_target(
                    cdp,
                    label="review-speaker-assignments",
                    selector="[data-testid='meeting-speaker-assignments'] > summary",
                    timeout_sec=args.page_timeout_sec,
                )
                await wait_for_interaction_state(
                    cdp,
                    label="speaker-assignment-list",
                    timeout_sec=args.page_timeout_sec,
                    expression="({ok:document.querySelectorAll('[data-speaker-assignment-id]').length === 3})",
                )
            if speaker_panel and not args.layout_end:
                await cdp.evaluate(r"""(async () => {
                  await document.fonts.ready;
                  const list = document.querySelector('[data-testid="meeting-speaker-assignments"]');
                  list.scrollIntoView({block:'start',behavior:'instant'});
                  const bar = document.querySelector('main [data-page-intro]');
                  if(getComputedStyle(bar).position === 'sticky') {
                    document.querySelector('[data-app-scroll-container]').scrollBy({top:-bar.getBoundingClientRect().height,behavior:'instant'});
                  }
                })()""")
            if args.layout_end:
                await cdp.evaluate(r"""(async () => {
                  await document.fonts.ready;
                  const viewport = document.querySelector('[data-app-scroll-container]');
                  const target = viewport.scrollHeight > viewport.clientHeight ? viewport : document.scrollingElement;
                  target.scrollTo({ top: target.scrollHeight, behavior: 'instant' });
                })()""")
            state = await cdp.evaluate(r"""
(async () => {
  await document.fonts.ready;
  await new Promise(resolve => setTimeout(resolve, 420));
  const root = document.documentElement;
  const viewport = document.querySelector('[data-app-scroll-container]');
  const header = document.querySelector('main [data-page-intro]');
  const firstItem = document.querySelector('main .perf-scroll-item');
  const overflow = Math.max(root.scrollWidth - innerWidth, viewport.scrollWidth - viewport.clientWidth);
  const { pageErrors, unhandledRejections } = window.__scriberSmoke;
  const controls = Array.from(document.querySelectorAll('main button, main a, main input, main select'));
  const clipped = controls.filter(node => {
    const box = node.getBoundingClientRect();
    return box.width > 2 && box.height > 2 && box.top < innerHeight && box.bottom > 0
      && (box.right > innerWidth + 2 || box.left < -2);
  });
  // Navigation stays mounted when the sidebar collapses. Compare the actual
  // selection with the visible page, including a reader reached by a deep link.
  const page = document.querySelector('main [data-page-accent]');
  const links = Array.from(document.querySelectorAll('aside nav [data-page-accent]'));
  const selected = links.filter(link => link.hasAttribute('aria-current'));
  const accent = node => getComputedStyle(node).getPropertyValue('--primary').trim();
  const railHeader = document.querySelector('.workspace-sidebar > :first-child');
  const title = document.querySelector('.page-intro h1');
  const centerY = node => {
    const rect = node.getBoundingClientRect();
    return rect.top + rect.height / 2;
  };
  const headingOffset = title && railHeader?.offsetWidth ? centerY(title) - centerY(railHeader) : null;
  const active = selected[0];
  const selection = active && getComputedStyle(active);
  const glyph = active?.querySelector('svg');
  const resting = links.filter(link => !link.matches('[aria-current], :hover'));
  const ink = new Set(resting.flatMap(link => {
    const glyph = link.querySelector('svg');
    return [getComputedStyle(link).color, getComputedStyle(glyph).stroke,
      ...Array.from(link.querySelectorAll('span'), label=>getComputedStyle(label).color)];
  }));
  // Selections can be translucent and use any color space. Paint them over
  // their surroundings to read the color that is really on screen.
  const swatch = document.createElement('canvas').getContext('2d', {willReadFrequently:true});
  const painted = (node, ...colors) => {
    const layers = [...colors].reverse();
    for (let parent = node; parent; parent = parent.parentElement) layers.push(getComputedStyle(parent).backgroundColor);
    for (const color of layers.reverse()) { swatch.fillStyle = color; swatch.fillRect(0, 0, 1, 1); }
    return `rgb(${[...swatch.getImageData(0, 0, 1, 1).data].slice(0, 3).join(', ')})`;
  };
  const palette = {
    page: page?.dataset.pageAccent, section: active?.dataset.pageAccent,
    text: active && painted(active, selection.color), background: active && painted(active),
    glyph: glyph && painted(active, getComputedStyle(glyph).stroke),
    neutral: ink.size === 1 && resting.length >= 5,
    distinct: new Set(links.filter(link => !['settings', 'debug'].includes(link.dataset.pageAccent)).map(accent)).size,
    matched: selected.length===1 && !!page && active.dataset.pageAccent===page.dataset.pageAccent
      && accent(page)===accent(active),
  };
  const startPanel = document.querySelector('.stage');
  const panelColors = startPanel && getComputedStyle(startPanel);
  const isLight = color => {
    const rgb = color.match(/[\d.]+/g).map(Number);
    return rgb[0]*0.21 + rgb[1]*0.72 + rgb[2]*0.07 > 128;
  };
  const startPanelTheme = panelColors && !matchMedia('(forced-colors: active)').matches && {
    background: panelColors.backgroundColor,
    text: panelColors.color,
    artwork: startPanel.querySelector('.sound-sign')?.getBoundingClientRect().height > 0,
    matched: isLight(panelColors.backgroundColor) !== root.classList.contains('dark')
      && isLight(panelColors.color) === root.classList.contains('dark'),
  };
  const micDisc = document.querySelector('.recorder-disc');
  let micSign = null;
  if (micDisc?.getBoundingClientRect().width) {
    const disc = micDisc.getBoundingClientRect();
    const box = document.querySelector('.recorder .sound-sign').getBoundingClientRect();
    const dot = getComputedStyle(document.querySelector('.recorder-status'), '::before');
    const contrast = matchMedia('(forced-colors: active)').matches;
    micSign = {radius: disc.width/2, ring: box.width*198/1536,
      painted: contrast || (getComputedStyle(micDisc).backgroundColor !== 'rgba(0, 0, 0, 0)'
        && dot.backgroundColor !== 'rgba(0, 0, 0, 0)'),
      concentric: disc.width===disc.height && getComputedStyle(micDisc).borderRadius==='50%' && (contrast
        || Math.max(Math.abs(disc.x+disc.width/2-box.x-box.width/2), Math.abs(disc.y+disc.height/2-box.y-box.height/2)) < 0.6)};
  }
  // Check pairs which intentionally share a corner. DOMRect includes the
  // outer border, so a one-pixel stroke must be part of the measured inset.
  let nestedCorners=0;
  const cornerErrors=[];
  function checkCorner(frame, child) {
    const outer=frame.getBoundingClientRect(), inner=child.getBoundingClientRect();
    if (!outer.width || !inner.width || !inner.height) return;
    const r = node=>parseFloat(getComputedStyle(node).borderTopLeftRadius);
    const delta = r(frame)-r(child);
    const x=Math.min(inner.left-outer.left,outer.right-inner.right);
    const y=Math.min(inner.top-outer.top,outer.bottom-inner.bottom);
    nestedCorners++;
    if (Math.abs(delta-x)>0.25 || Math.abs(delta-y)>0.25) {
      cornerErrors.push({child:child.className.slice(0,40),outer:r(frame),inner:r(child),x,y});
    }
  }
  for(const item of document.querySelectorAll(
    '.theme-disc, .segmented-control > button, .transcript-history-search input, .youtube-field button, '+
    '.video-duration, .podcast-subscription .podcast-cover, .meeting-open, .meeting-match-count button, .model-option'
  )) checkCorner(item.parentElement, item);
  for(const card of document.querySelectorAll('[data-view="grid"] > .history-card')) {
    const art=card.querySelector('.video-frame, .file-history-icon');
    if(art) checkCorner(card,art);
  }
  for(const controls of document.querySelectorAll('.transcription-history-controls')) {
    const search=controls.querySelector('.transcript-history-search');
    const toggle=controls.querySelector('.transcription-view-toggle');
    if(search && toggle && Math.abs(search.offsetHeight-toggle.offsetHeight)>1) {
      cornerErrors.push({controlHeights:[search.offsetHeight,toggle.offsetHeight]});
    }
  }
  const languageMargins = [];
  for(const name of document.querySelectorAll('.language-toggle button span[lang]')) {
    const label=name.getBoundingClientRect(), button=name.parentElement.getBoundingClientRect();
    if(!button.width)continue;
    const margin=Math.min(label.left-button.left,button.right-label.right);
    const settings=!!name.closest('#setting-interface');
    const midX=button.left+button.width/2, midY=button.top+button.height/2;
    const visible = !settings && midY>=22 && midY<innerHeight-22;
    const modal = document.querySelector('[role=dialog][data-state=open], [role=alertdialog][data-state=open]');
    // A modal must block both edges of an underlying button. Outside a
    // modal both edges of the 44px touch target have to remain reachable.
    const blocked = !!modal && !modal.contains(name);
    const hit = !visible || [-21,21].every(dy=>
      (document.elementFromPoint(midX,midY+dy)?.closest('button')===name.parentElement) !== blocked);
    languageMargins.push({margin,settings,language:name.lang,checked:name.parentElement.ariaChecked,hit,blocked});
  }
  const sky = document.querySelector("aside .theme-sky");
  const rect=sky?.getBoundingClientRect();
  const control=sky?.closest("button");
  const center=sky?.querySelector(".theme-disc")?.getBoundingClientRect();
  const sidebar=document.querySelector("aside .sidebar-controls");
  const sidebarRect=sidebar?.getBoundingClientRect();
  const appearance=rect?.width && center && {
    x:Math.abs(center.x+center.width/2-(root.classList.contains("dark")?rect.right-rect.height/2:rect.left+rect.height/2)),
    y:Math.abs(center.y+center.height/2-(rect.y+rect.height/2)),
    width:rect.width, height:rect.height, thumb:center.width, scale:devicePixelRatio,
    checked:control.ariaChecked, hitHeight:control.offsetHeight,
    clip:{x:0,y:Math.max(0,sidebarRect.top),width:sidebar.closest("aside").offsetWidth,
      height:Math.min(innerHeight,sidebarRect.bottom+12)-sidebarRect.top,scale:Math.max(1,3/devicePixelRatio)}
  };
  const transcript = document.querySelector('.meeting-transcript-scroll');
  const liveTranscript = transcript && document.querySelector('[data-testid="meeting-detail-stop"]') && {
    top: transcript.getBoundingClientRect().top,
    height: transcript.clientHeight,
    visible: Math.min(transcript.getBoundingClientRect().bottom, innerHeight) - transcript.getBoundingClientRect().top,
    secondBar: !!document.querySelector('.active-meeting-bar'),
    canJump: !!transcript.parentElement.querySelector(":scope > button"),
    last: transcript.querySelector('[data-index]:last-child')?.dataset.index,
    missing: Math.max(0, transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight),
    lastTextBottom: transcript.querySelector('[data-index]:last-child .meeting-segment-body')?.getBoundingClientRect().bottom,
    mounted: transcript.querySelectorAll('.meeting-segment-body').length,
    sticky: document.querySelector('[data-testid="meeting-detail-actions"]').offsetHeight,
  };
  return {
    palette, headingOffset, micSign, startPanelTheme, languageMargins, appearance, nestedCorners, cornerErrors, liveTranscript,
    width: innerWidth, height: innerHeight, locale: root.lang, theme: root.classList.contains('dark') ? 'dark' : 'light',
    introHeight: header?.offsetHeight, firstItemY: firstItem?.getBoundingClientRect().top, overflow,
    mountedHistoryCards: document.querySelectorAll('main .perf-scroll-item').length,
    emptyLibrary: !!document.querySelector('main [data-history-empty="new"], main [data-empty-library]')
      && !document.querySelector('main .transcript-history-search, main .transcription-view-toggle'),
    viewportHeight: viewport.clientHeight, pageHeight: root.scrollHeight,
    clippedText: controls.filter(node => {
      const box = node.getBoundingClientRect();
      return box.width > 2 && box.height > 2 && box.top < innerHeight && box.bottom > 0
        && node.scrollWidth - node.clientWidth > 3 && node.offsetWidth >= 40
        && node.tagName === 'BUTTON' && !node.classList.contains('truncate')
        // Its label is meant to be wider than the round button.
        && node.id !== 'live-mic-toggle-button';
    }).map(n => (n.ariaLabel || n.innerText || '').slice(0, 64)),
    clipped: clipped.map(n => (n.ariaLabel || n.innerText || '').slice(0, 64)),
    pageErrors, unhandledRejections,
  };
})()
""")
            state["ok"] = (
                state["width"] == width
                and state["theme"] == theme
                and (
                    width < 768
                    or args.layout_end
                    or route not in {"/", "/file", "/youtube", "/podcasts", "/meetings", "/debug", "/settings"}
                    or (state["headingOffset"] is not None and abs(state["headingOffset"]) <= 1)
                )
                and (not (panel := state["startPanelTheme"]) or (panel["matched"] and panel["artwork"]))
                and state["locale"] == locale
                and state["overflow"] <= 2
                and not state["clipped"]
                and not state["clippedText"]
                and not state["cornerErrors"]
                and not state["pageErrors"]
                and not state["unhandledRejections"]
            )
            for name in state["languageMargins"]:
                state["ok"] = (
                    state["ok"]
                    and name["hit"]
                    and name["margin"] >= (8 if name["settings"] else 4)
                    and (name["checked"] == "true") == (name["language"] == locale)
                )
            if width >= 768:
                control = state.get("appearance")
                state["ok"] = (
                    state["ok"]
                    and bool(control)
                    and control["x"] < 0.1
                    and control["y"] < 0.1
                    and control["hitHeight"] >= 44
                    and control["scale"] == args.display_scale
                    and (control["checked"] == "true") == (theme == "dark")
                )
                if route == "/" and control and control["clip"]["height"] > 0:
                    control["screenshot"] = await capture_page_screenshot(
                        cdp,
                        output_dir=output,
                        label=f"appearance-{width}-{args.layout}",
                        reset_scroll=False,
                        clip=control["clip"],
                    )
            palette = state["palette"]
            state["ok"] = state["ok"] and palette["matched"] and palette["distinct"] == 5
            if args.accessibility != "contrast":
                state["ok"] = state["ok"] and palette["neutral"]
            if palette["matched"]:
                ratio = text_contrast(palette["text"], palette["background"], 1)
                glyph_ratio = text_contrast(palette.get("glyph", ""), palette["background"], 1)
                palette["contrast"] = round(ratio, 2) if ratio else None
                palette["glyphContrast"] = round(glyph_ratio, 2) if glyph_ratio else None
                state["ok"] = state["ok"] and (ratio or 0) >= 4.5 and (glyph_ratio or 0) >= 3
            if route == "/meetings/example-long" and not args.layout_end:
                live = state["liveTranscript"]
                state["ok"] = (
                    state["ok"]
                    and bool(live)
                    and live["visible"] >= 160
                    and live["missing"] < 2
                    and live["last"] == "259"
                    and live["lastTextBottom"] <= state["height"] - 3
                    and not live["canJump"]
                    and not live["secondBar"]
                    and 0 < live["mounted"] < 40
                )
            if speaker_panel and not args.layout_end:
                positions = await cdp.evaluate(r"""(() => {
                  const rows = [...document.querySelectorAll('[data-speaker-assignment-id]')];
                  const top = rows[0], second = rows[1], last=rows[2];
                  const pick = node=>node.querySelector('[data-speaker-assignment-trigger]');
                  const identities=rows.map(row=>pick(row)).map(el=>el.tagName);
                  const clipped=[...document.querySelectorAll('[data-speaker-assignment-id] [role=combobox]>span, [data-speaker-assignment-id] strong')]
                    .filter(el=>el.scrollWidth>el.clientWidth+1 || el.scrollHeight>el.clientHeight+1);
                  const bottom = node => Math.round(node.querySelector('button[type=submit]').getBoundingClientRect().bottom);
                  return {identities,clipped:clipped.length,firstActionBottom:bottom(top),secondActionBottom:bottom(second),
                    separateClearAction:!last.querySelector('button[type=submit]') && !!last.querySelector('.meeting-assignment-clear')};
                })()""")
                state["speakerReview"] = positions
                has_people = route.endswith("-people")
                state["ok"] = (
                    state["ok"]
                    and not positions["clipped"]
                    and positions["separateClearAction"]
                    and positions["identities"] == ["BUTTON" if has_people else "INPUT"] * 3
                    and positions["firstActionBottom"] <= state["height"]
                    and (has_people or positions["secondActionBottom"] <= state["height"])
                )
            if sign := state["micSign"]:
                state["ok"] = state["ok"] and sign["concentric"] and sign["painted"]
            if route == "/meetings/example-live" and not args.accessibility:
                await exercise_meeting_signal(cdp, backend, args.page_timeout_sec)
            state["screenshot"] = await capture_page_screenshot(
                cdp,
                output_dir=output,
                label=f"{slug}-{width}-{args.layout}",
                reset_scroll=not (args.layout_end or speaker_panel),
            )
            if not args.items and route in {"/", "/file", "/youtube", "/meetings", "/podcasts"}:
                state["ok"] = state["ok"] and state["emptyLibrary"] and not state["mountedHistoryCards"]
            if args.accessibility:
                report = await inspect_accessibility(cdp)
                state["accessibility"] = report
                state["ok"] = (
                    state["ok"]
                    and report["controls"] > 0
                    and not report["unnamed"]
                    and report["textSamples"] > 0
                    and not report["contrast"]
                    and not report["animations"]
                    and report["reducedMotion"]
                    and report["forcedColors"] == (args.accessibility == "contrast")
                )
                if last_width and not args.layout_end:
                    state["keyboard"] = initial_focus or await inspect_keyboard(cdp)
                    state["ok"] = state["ok"] and state["keyboard"]["ok"]
            if speaker_panel and (width_index == 0 or last_width) and not args.layout_end:
                state["speakerConfirmation"] = await exercise_speaker_confirmation(
                    cdp,
                    output,
                    f"{slug}-review-{width}-{args.layout}",
                    suggestions=route.endswith("-people"),
                    timeout_sec=args.page_timeout_sec,
                )
                state["ok"] = state["ok"] and state["speakerConfirmation"]["ok"]
                state["options"] = await exercise_choice_panel(
                    cdp,
                    output,
                    f"{slug}-options-{width}-{args.layout}",
                    selector=(
                        "[data-speaker-assignment-trigger]"
                        if route.endswith("-people")
                        else ".meeting-detail-actions [aria-haspopup=menu]"
                    ),
                    timeout_sec=args.page_timeout_sec,
                )
                state["ok"] = state["ok"] and state["options"]["ok"]
            if route == "/" and width in {960, 1280} and not args.layout_end and args.accessibility != "contrast":
                state["navigationHover"] = await exercise_navigation_hover(
                    cdp, output, f"{slug}-hover-{width}-{args.layout}"
                )
                state["ok"] = state["ok"] and state["navigationHover"]["ok"]
            if (
                route in {"/transcript/file-progress", "/transcript/youtube-progress"}
                and last_width
                and not args.layout_end
            ):
                state["motion"] = await exercise_progress_motion(
                    cdp, backend, route.split("/")[-1].split("-")[0], timeout_sec=args.page_timeout_sec
                )
                state["ok"] = state["ok"] and state["motion"]["ok"]
            if route == "/transcript/file-long" and last_width and not args.layout_end:
                state["reader"] = await exercise_long_reader(
                    cdp, output, f"{slug}-find-{width}-{args.layout}", args.page_timeout_sec
                )
                state["ok"] = state["ok"] and state["reader"]["ok"]
            if route == "/meetings/example-long" and last_width and not (args.accessibility or args.layout_end):
                state["liveReading"] = await exercise_live_meeting_scroll(cdp, backend, args.page_timeout_sec)
                state["ok"] = state["ok"] and state["liveReading"]["ok"]
            if route in {"/transcript/mic-failed", "/transcript/youtube-resume", "/transcript/youtube-service"}:
                state["ok"] = state["ok"] and not await cdp.evaluate(
                    "document.body.innerText.includes('PRIVATE_PAYLOAD')"
                )
            if route == "/transcript/youtube-resume" and last_width and not args.layout_end:
                attempts = len(backend.youtube_transcribe_requests)
                await click_visible_target(
                    cdp,
                    label="resume-video",
                    selector=".media-help-actions button:last-child",
                    timeout_sec=args.page_timeout_sec,
                )
                await wait_for_interaction_state(
                    cdp,
                    label="resume-video-progress",
                    timeout_sec=args.page_timeout_sec,
                    expression="({ok:!!document.querySelector('main .media-progress[data-phase=transcribing]')})",
                )
                state["resumed"] = (
                    backend.resume_ids == ["youtube-resume"] and len(backend.youtube_transcribe_requests) == attempts
                )
                state["ok"] = state["ok"] and state["resumed"]
            if dictation_case and last_width and not args.layout_end:
                state["held"] = await exercise_held_dictation(
                    cdp, backend, dictation_case, timeout_sec=args.page_timeout_sec
                )
                state["ok"] = state["ok"] and state["held"]["ok"]
            if channel_sample:
                state["youtubeChannels"] = await channel_sample.finish()
                state["ok"] = state["ok"] and state["youtubeChannels"]["ok"]
                if not last_width:
                    backend.reset_channel_sample()
            if cohere_check and not args.layout_end:
                state["cohere"] = await exercise_cohere(
                    cdp,
                    backend,
                    output,
                    f"{slug}-{width}-{args.layout}",
                    locale=locale,
                    timeout_sec=args.page_timeout_sec,
                )
                state["ok"] = state["ok"] and state["cohere"]["ok"]
            if backend.media_help_case and last_width and not args.layout_end:
                state["recovery"] = await exercise_media_help(cdp, backend, timeout_sec=args.page_timeout_sec)
                state["ok"] = state["ok"] and state["recovery"]["ok"]
            if podcast_case in {"shelf", "resume"} and not args.layout_end:
                state["podcastFocus"] = await cdp.evaluate("""(() => {
                  const active=document.activeElement;
                  const resume=document.querySelector('.podcast-resume');
                  const toggle=document.querySelector('.podcast-shelf-toggle');
                  const row=active.getBoundingClientRect();
                  const hit=active.contains(document.elementFromPoint(row.x+row.width/2,row.y+row.height/2));
                  const oneStop=document.querySelectorAll('.podcast-subscription[tabindex="0"]').length===1;
                  if (!resume) {
                    const open=!toggle.offsetWidth || toggle.getAttribute('aria-expanded')==='true';
                    const boxes = document.querySelectorAll(
                      '.podcast-shelf, #subscription-list, .podcast-shelf-header, .podcast-overview button, ' +
                      '.podcast-subscription, .podcast-subscription-copy, .podcast-subscription-copy [aria-label], ' +
                      '.podcast-local-search, .podcast-local-filters, .podcast-identity, .podcast-automatic, ' +
                      '.podcast-filters, .episode-filter, .podcast-show'
                    );
                    const clipped = [...boxes].filter(node => node.scrollWidth > node.clientWidth + 1)
                      .map(node => node.className || node.id);
                    return {ok:active.matches('.podcast-subscription:last-child') && oneStop && hit && open &&
                      !clipped.length, hit, oneStop, open, clipped};
                  }
                  const title=document.querySelector('.podcast-player h3');
                  const clipped=title.scrollWidth>title.clientWidth;
                  const width=resume.closest('.podcast-player').clientWidth;
                  return {ok:active.matches('.podcast-resume button:first-child') && active.innerText.includes('00:51')
                    && !document.querySelector('audio') && hit && !(width>=560 && clipped), hit,clipped,width};
                })()""")
                state["ok"] = state["ok"] and state["podcastFocus"]["ok"]
            if podcast_case and last_width and not args.layout_end:
                state["podcastSample"] = await finish_podcast_sample(
                    cdp, podcast_case, backend.podcasts, timeout_sec=args.page_timeout_sec
                )
                state["ok"] = state["ok"] and state["podcastSample"]["ok"]
            if cleanup_check and last_width and not args.layout_end:
                reads = backend.settings_get_count
                backend.cleanup_switch_fault = False
                await click_visible_target(
                    cdp,
                    label="verify-cleanup",
                    selector="[data-cleanup-confirmation] button",
                    timeout_sec=args.page_timeout_sec,
                )
                await wait_for_interaction_state(
                    cdp,
                    label="cloud-confirmed",
                    timeout_sec=args.page_timeout_sec,
                    expression="""({
                      ok: !document.querySelector('[data-cleanup-confirmation]') && !!document.querySelector(
                        '#setting-cleanup .segmented-control button:first-child[aria-pressed="true"]:enabled')
                    })""",
                )
                state["cleanupCheck"] = {
                    "settingsReads": backend.settings_get_count - reads,
                    "engineChanges": sum("postProcessingEngine" in patch for patch in backend.settings_patches),
                }
                state["ok"] = state["ok"] and state["cleanupCheck"] == {"settingsReads": 1, "engineChanges": 1}
            samples.append({"route": route, **state})
        if cohere_check:
            backend.settings = previous_settings
            backend.cohere_gate = None
    return {"ok": bool(samples) and all(sample["ok"] for sample in samples), "samples": samples}


async def run_browser_smoke(args: argparse.Namespace) -> dict[str, Any]:
    backend_port = find_free_port()
    frontend_port = find_free_port()
    debug_port = find_free_port()
    backend = FrontendSmokeBackend(port=backend_port, item_count=args.items)
    backend.layout_examples = bool(args.layout)
    vite = None
    browser = None
    cdp: CdpClient | None = None
    interface_locale_check: dict[str, Any] | None = None

    await backend.start()
    with tempfile.TemporaryDirectory(prefix="scriber-frontend-browser-", ignore_cleanup_errors=True) as temp_dir:
        profile_dir = Path(temp_dir) / "browser-profile"
        profile_dir.mkdir(parents=True, exist_ok=True)

        try:
            vite = start_vite(frontend_port, backend.base_url)
            wait_http(f"http://127.0.0.1:{frontend_port}/", timeout_sec=args.startup_timeout_sec)

            browser_path = resolve_browser_path(args.browser)
            browser = start_browser(browser_path, debug_port, profile_dir, headed=args.headed)
            cdp = await connect_to_browser(debug_port)
            await install_page_error_capture(cdp)

            frontend_base_url = f"http://127.0.0.1:{frontend_port}"
            if args.connection_states:
                return await inspect_connection_states(cdp, args, frontend_base_url, backend)
            if args.auxiliary_windows:
                return await inspect_window_layouts(cdp, args, frontend_base_url, backend)
            if args.layout:
                return await inspect_layouts(cdp, args, frontend_base_url, backend)
            screenshot_dir = Path(args.evidence_dir).resolve() if args.evidence_dir else None
            dark_boot_check = await exercise_dark_boot_shell(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
                screenshot_dir=screenshot_dir,
            )
            interface_locale_check = await exercise_interface_locale_switch(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
            )
            routes = [route for route in args.routes if route in ROUTE_EXPECTATIONS]
            scenarios = []
            command_palette_check: dict[str, Any] | None = None
            transcript_detail_actions_check: dict[str, Any] | None = None
            transcript_cancel_check: dict[str, Any] | None = None
            rapid_theme_change_check: dict[str, Any] | None = None
            fast_tab_switch_check: dict[str, Any] | None = None
            desktop_page_shell_layouts_check: dict[str, Any] | None = None
            mobile_navigation_check: dict[str, Any] | None = None
            mobile_route_layouts_check: dict[str, Any] | None = None
            token_required_check: dict[str, Any] | None = None
            for route in routes:
                scenario = await inspect_route(
                    cdp,
                    frontend_base_url=frontend_base_url,
                    route=route,
                    timeout_sec=args.page_timeout_sec,
                )
                screenshot_labels = {
                    "/": "live-transcription",
                    "/meetings": "meetings",
                    "/youtube": "youtube-transcription",
                    "/file": "file-transcription",
                    "/podcasts": "podcasts",
                    "/debug": "debug-console",
                    "/settings": "settings",
                    "/transcript/file-00001": "transcript-detail",
                }
                if screenshot_dir and route in screenshot_labels:
                    await cdp.evaluate(
                        r"""
(() => {
  window.scrollTo(0, 0);
  document.querySelectorAll('[data-app-scroll-container], aside').forEach((node) => {
    node.scrollTop = 0;
  });
  return { ok: true };
})()
""",
                        timeout=5,
                    )
                    # Capture the settled surface rather than the route-entry fade.
                    await asyncio.sleep(0.9)
                    screenshot_label = screenshot_labels[route]
                    scenario["screenshot"] = await capture_page_screenshot(
                        cdp,
                        output_dir=screenshot_dir,
                        label=screenshot_label,
                    )
                interaction_checks: list[dict[str, Any]] = []
                if route == "/":
                    interaction_checks.append(
                        await exercise_live_mic_consecutive_recordings(
                            cdp,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                            screenshot_dir=screenshot_dir,
                        )
                    )
                    interaction_checks.append(
                        await exercise_dictation_navigation(
                            cdp, backend=backend, timeout_sec=args.page_timeout_sec, screenshot_dir=screenshot_dir
                        )
                    )
                    interaction_checks.append(
                        await exercise_history_interactions(
                            cdp,
                            backend=backend,
                            frontend_base_url=frontend_base_url,
                            timeout_sec=args.page_timeout_sec,
                        )
                    )
                elif route == "/youtube":
                    interaction_checks.append(
                        await exercise_youtube_history_interactions(cdp, timeout_sec=args.page_timeout_sec)
                    )
                    interaction_checks.append(
                        await exercise_youtube_interactions(cdp, timeout_sec=args.page_timeout_sec)
                    )
                    interaction_checks.append(
                        await exercise_youtube_start_transcription(
                            cdp,
                            screenshot_dir=screenshot_dir,
                            frontend_base_url=frontend_base_url,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                        )
                    )
                elif route == "/file":
                    interaction_checks.append(
                        await exercise_parallel_file_imports(
                            cdp,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                            screenshot_dir=screenshot_dir,
                        )
                    )
                    interaction_checks.append(
                        await exercise_file_history_interactions(cdp, timeout_sec=args.page_timeout_sec)
                    )
                    interaction_checks.append(
                        await exercise_file_upload_error_interaction(cdp, timeout_sec=args.page_timeout_sec)
                    )
                    interaction_checks.append(
                        await exercise_file_drop_interaction(cdp, timeout_sec=args.page_timeout_sec)
                    )
                elif route == "/meetings":
                    interaction_checks.append(
                        await exercise_meeting_end_to_end(
                            cdp,
                            frontend_base_url=frontend_base_url,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                            screenshot_dir=Path(args.evidence_dir).resolve() if args.evidence_dir else None,
                        )
                    )
                elif route == "/podcasts":
                    interaction_checks.append(
                        await exercise_podcast_player(
                            cdp, backend=backend, timeout_sec=args.page_timeout_sec, screenshot_dir=screenshot_dir
                        )
                    )
                elif route == "/debug":
                    interaction_checks.append(
                        await exercise_debug_console_interaction(
                            cdp,
                            screenshot_dir=screenshot_dir,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                        )
                    )
                elif route == "/settings":
                    interaction_checks.append(
                        await exercise_live_mic_auto_stop_settings(
                            cdp,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                            screenshot_dir=screenshot_dir,
                        )
                    )
                    interaction_checks.append(
                        await exercise_settings_interactions(
                            cdp,
                            frontend_base_url=frontend_base_url,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                        )
                    )
                    interaction_checks.append(
                        await exercise_settings_desktop_controls(
                            cdp,
                            frontend_base_url=frontend_base_url,
                            backend=backend,
                            timeout_sec=args.page_timeout_sec,
                        )
                    )
                elif route == "/transcript/youtube-processing-smoke":
                    interaction_checks.append(
                        await exercise_transcript_processing_refresh(cdp, timeout_sec=args.page_timeout_sec)
                    )
                elif route == "/transcript/file-00001":
                    interaction_checks.append(
                        await exercise_summary_reading_track(cdp, timeout_sec=args.page_timeout_sec)
                    )
                    interaction_checks.append(
                        await exercise_summary_comparison(
                            cdp, timeout_sec=args.page_timeout_sec, screenshot_dir=screenshot_dir
                        )
                    )
                if interaction_checks:
                    scenario["interactionChecks"] = interaction_checks
                    scenario["ok"] = bool(scenario["ok"]) and all(item.get("ok") for item in interaction_checks)
                scenarios.append(scenario)
                # Independent scenarios use the same synthetic IDs for search, reading and export.
                backend.deleted_transcript_ids.clear()

            command_palette_check = await exercise_command_palette(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
                screenshot_dir=screenshot_dir,
            )

            transcript_detail_actions_check = await exercise_transcript_detail_actions(
                cdp,
                frontend_base_url=frontend_base_url,
                backend=backend,
                timeout_sec=args.page_timeout_sec,
            )

            transcript_cancel_check = await exercise_transcript_cancel_action(
                cdp,
                frontend_base_url=frontend_base_url,
                backend=backend,
                timeout_sec=args.page_timeout_sec,
            )

            rapid_theme_change_check = await exercise_rapid_theme_change(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
            )

            if args.fast_tab_switch:
                output_path = Path(args.output).resolve()
                evidence_dir = Path(args.evidence_dir).resolve() if args.evidence_dir else output_path.with_suffix("")
                fast_tab_switch_check = await exercise_fast_tab_switch(
                    cdp,
                    frontend_base_url=frontend_base_url,
                    timeout_sec=args.page_timeout_sec,
                    max_route_ms=args.fast_tab_max_ms,
                    evidence_dir=evidence_dir,
                )

            desktop_page_shell_layouts_check = await exercise_desktop_page_shell_layouts(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
                screenshot_dir=screenshot_dir,
            )

            mobile_navigation_check = await exercise_mobile_navigation(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
                screenshot_dir=screenshot_dir,
            )

            mobile_route_layouts_check = await exercise_mobile_route_layouts(
                cdp,
                frontend_base_url=frontend_base_url,
                routes=routes,
                timeout_sec=args.page_timeout_sec,
            )

            backend.session_token_required = True
            token_required_check = await inspect_token_required_browser_state(
                cdp,
                frontend_base_url=frontend_base_url,
                timeout_sec=args.page_timeout_sec,
            )
        finally:
            if cdp:
                with suppress(Exception):
                    await cdp.call("Page.navigate", {"url": "about:blank"}, timeout=2)
                await cdp.close()
                await asyncio.sleep(0.1)
            await backend.close()
            await asyncio.sleep(0.1)
            if browser:
                terminate_process_tree(browser)
            if vite:
                terminate_process_tree(vite)

    ok = (
        bool(scenarios)
        and all(item["ok"] for item in scenarios)
        and bool(dark_boot_check and dark_boot_check.get("ok"))
        and bool(interface_locale_check and interface_locale_check.get("ok"))
        and bool(command_palette_check and command_palette_check.get("ok"))
        and bool(transcript_detail_actions_check and transcript_detail_actions_check.get("ok"))
        and bool(transcript_cancel_check and transcript_cancel_check.get("ok"))
        and bool(rapid_theme_change_check and rapid_theme_change_check.get("ok"))
        and (fast_tab_switch_check is None or bool(fast_tab_switch_check.get("ok")))
        and bool(desktop_page_shell_layouts_check and desktop_page_shell_layouts_check.get("ok"))
        and bool(mobile_navigation_check and mobile_navigation_check.get("ok"))
        and bool(mobile_route_layouts_check and mobile_route_layouts_check.get("ok"))
        and bool(token_required_check and token_required_check.get("ok"))
    )
    virtualized_routes = [
        item["route"]
        for item in scenarios
        if item["route"] in {"/", "/youtube", "/file"} and item["historyVirtualized"]
    ]
    interaction_checks = [check for item in scenarios for check in item.get("interactionChecks", [])]
    if dark_boot_check:
        interaction_checks.append(dark_boot_check)
    if interface_locale_check:
        interaction_checks.append(interface_locale_check)
    if token_required_check:
        interaction_checks.append(token_required_check)
    if command_palette_check:
        interaction_checks.append(command_palette_check)
    if transcript_detail_actions_check:
        interaction_checks.append(transcript_detail_actions_check)
    if transcript_cancel_check:
        interaction_checks.append(transcript_cancel_check)
    if rapid_theme_change_check:
        interaction_checks.append(rapid_theme_change_check)
    if fast_tab_switch_check:
        interaction_checks.append(fast_tab_switch_check)
    if desktop_page_shell_layouts_check:
        interaction_checks.append(desktop_page_shell_layouts_check)
    if mobile_navigation_check:
        interaction_checks.append(mobile_navigation_check)
    if mobile_route_layouts_check:
        interaction_checks.append(mobile_route_layouts_check)
    return {
        "schemaVersion": 1,
        "generatedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ok": ok,
        "summary": {
            "routeCount": len(scenarios),
            "routes": [item["route"] for item in scenarios],
            "virtualizedHistoryRoutes": virtualized_routes,
            "criticalConsoleErrorCount": sum(len(item["consoleErrors"]) for item in scenarios),
            "pageErrorCount": sum(len(item["pageErrors"]) for item in scenarios),
            "unhandledRejectionCount": sum(len(item["unhandledRejections"]) for item in scenarios),
            "interactionCheckCount": len(interaction_checks),
            "interactionChecks": [item.get("name", "") for item in interaction_checks],
        },
        "scenarios": scenarios,
        "darkBootCheck": dark_boot_check,
        "interfaceLocaleCheck": interface_locale_check,
        "commandPaletteCheck": command_palette_check,
        "transcriptDetailActionsCheck": transcript_detail_actions_check,
        "transcriptCancelCheck": transcript_cancel_check,
        "rapidThemeChangeCheck": rapid_theme_change_check,
        "fastTabSwitchCheck": fast_tab_switch_check,
        "desktopPageShellLayoutsCheck": desktop_page_shell_layouts_check,
        "mobileNavigationCheck": mobile_navigation_check,
        "mobileRouteLayoutsCheck": mobile_route_layouts_check,
        "tokenRequiredCheck": token_required_check,
    }


async def run_browser_smoke_with_clean_shutdown(args: argparse.Namespace) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()

    def handle_loop_exception(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        if sys.platform.startswith("win") and isinstance(exc, ConnectionResetError):
            # Chromium/Vite teardown can close the pipe before the proactor transport
            # finishes its connection-lost callback. The smoke result already captures
            # browser/page errors; keep this expected shutdown noise out of evidence.
            return
        if previous_handler is not None:
            previous_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(handle_loop_exception)
    try:
        return await run_browser_smoke(args)
    finally:
        loop.set_exception_handler(previous_handler)


def parse_routes(value: str) -> list[str]:
    routes = [part.strip() for part in value.split(",") if part.strip()]
    return routes or list(ROUTE_EXPECTATIONS)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Smoke test Scriber React routes in a real browser with a synthetic backend."
    )
    parser.add_argument("--routes")
    parser.add_argument(
        "--layout",
        choices=("de-light", "de-dark", "en-light", "en-dark"),
        help="Measure localized route layouts and save PNGs instead of exercising interactions.",
    )
    parser.add_argument(
        "--accessibility",
        choices=("standard", "contrast"),
        help="Inspect control names and AA text contrast with reduced motion and optional system colors. Requires --layout.",
    )
    parser.add_argument(
        "--connection-states",
        action="store_true",
        help="Simulate startup delay, disconnect and session loss. Requires --layout.",
    )
    windows = parser.add_mutually_exclusive_group()
    windows.add_argument(
        "--overlay-samples",
        action="store_true",
        help="Inspect fixed Blue Wave levels and phases at 100%% through 300%% desktop scale. Requires --layout.",
    )
    windows.add_argument(
        "--auxiliary-windows",
        action="store_true",
        help="Measure the desktop title bar, tray and recording overlay with synthetic events. Requires --layout.",
    )
    parser.add_argument(
        "--layout-end",
        action="store_true",
        help="Inspect controls at the bottom of long pages instead of the initial viewport.",
    )
    parser.add_argument("--widths", nargs="+", type=int, choices=sorted(LAYOUT_HEIGHTS), default=[1280, 960, 390])
    parser.add_argument(
        "--display-scale",
        type=float,
        choices=(1, 1.25, 1.5, 1.75, 2, 3),
        default=1,
        help="Windows scale factor for workspace layout checks.",
    )
    parser.add_argument("--items", type=int, default=120, help="History items, or 0 for an empty --layout workspace.")
    parser.add_argument("--browser", default="")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--startup-timeout-sec", type=float, default=30.0)
    parser.add_argument("--page-timeout-sec", type=float, default=20.0)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--output", default="tmp/frontend-browser-smoke.json")
    parser.add_argument("--fast-tab-switch", action="store_true")
    parser.add_argument("--fast-tab-max-ms", type=float, default=2000.0)
    parser.add_argument("--evidence-dir", default="")
    args = parser.parse_args(argv)
    args.auxiliary_windows = args.auxiliary_windows or args.overlay_samples
    if args.display_scale != 1 and (not args.layout or args.auxiliary_windows or args.connection_states):
        parser.error("--display-scale requires a workspace layout")
    if args.accessibility and (not args.layout or args.auxiliary_windows or args.connection_states):
        parser.error("--accessibility requires a workspace layout")
    if args.connection_states and (not args.layout or args.auxiliary_windows or args.routes):
        parser.error("--connection-states requires --layout and has its own scenarios")
    if args.layout_end and (not args.layout or args.auxiliary_windows or args.connection_states):
        parser.error("--layout-end requires a workspace layout")
    if args.auxiliary_windows and (not args.layout or args.routes):
        parser.error("--auxiliary-windows requires --layout and has its own scenarios")
    if args.layout:
        args.routes = (
            parse_routes(args.routes)
            if args.routes
            else [
                "/",
                "/meetings",
                "/file",
                "/youtube",
                "/podcasts",
                "/settings",
                *(["/transcript/file-00001"] if args.items else []),
                "/debug",
            ]
        )
        if any(route not in LAYOUT_PAGES for route in args.routes):
            parser.error("Unknown layout route")
        if args.validate_only or args.fast_tab_switch:
            parser.error("Layout inspection is a separate browser run")
    else:
        args.routes = parse_routes(args.routes or "")
    if args.items < 0 or (args.items == 0 and (not args.layout or args.connection_states or args.auxiliary_windows)):
        parser.error("Use --items 0 only for empty workspace layouts")
    if not args.items and any(route.startswith(("/transcript/", "/meetings/")) for route in args.routes):
        parser.error("An empty workspace has no detail pages")
    return args


def write_result(result: dict[str, Any], output_path: str) -> None:
    if output_path:
        path = Path(output_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    # A redirected Windows console can use cp1252, even for a German test.
    # Keep readable UTF-8 evidence on disk and use JSON escapes on stdout.
    print(json.dumps(result, indent=2))


def build_validate_result(args: argparse.Namespace) -> dict[str, Any]:
    valid_routes = [route for route in args.routes if route in ROUTE_EXPECTATIONS]
    fast_tab_switch_check = (
        {
            "name": "fast-tab-switch",
            "ok": True,
            "maxRouteReadyMs": args.fast_tab_max_ms,
            "maxObservedRouteReadyMs": min(args.fast_tab_max_ms, 250.0),
            "routes": FAST_TAB_SWITCH_SEQUENCE,
            "transitions": [
                {
                    "route": route,
                    "ok": True,
                    "routeReadyMs": 100.0,
                    "blankSampleCount": 0,
                    "loadingSampleCount": 0,
                }
                for route in FAST_TAB_SWITCH_SEQUENCE
            ],
            "screenshot": "validate-only",
            "validateOnly": True,
        }
        if args.fast_tab_switch
        else None
    )
    dark_boot_check = {
        "name": "dark-boot-shell",
        "ok": True,
        "state": {"darkClass": True, "logoVisible": True, "logoLoaded": True, "darkFilter": True},
        "screenshot": None,
        "validateOnly": True,
    }
    scenarios = [
        {
            "route": route,
            "ok": True,
            "expectedText": ROUTE_EXPECTATIONS.get(route, []),
            "historyVirtualized": route in {"/", "/youtube", "/file"},
            "visibleHistoryCards": 0,
            "consoleErrors": [],
            "pageErrors": [],
            "unhandledRejections": [],
            "interactionChecks": [{"name": "history-search-copy-navigation", "ok": True}]
            if route == "/"
            else [
                {"name": "youtube-history-actions", "ok": True},
                {"name": "youtube-thumbnails", "ok": True},
                {"name": "youtube-start-transcription", "ok": True},
            ]
            if route == "/youtube"
            else [
                {"name": "parallel-file-imports", "ok": True},
                {"name": "file-history-actions", "ok": True},
                {"name": "file-upload-error", "ok": True},
                {"name": "file-drag-drop", "ok": True},
            ]
            if route == "/file"
            else [{"name": "podcast-playback", "ok": True}]
            if route == "/podcasts"
            else [{"name": "meeting-end-to-end", "ok": True}]
            if route == "/meetings"
            else [{"name": "debug-console-actions", "ok": True}]
            if route == "/debug"
            else [{"name": "settings-persistence", "ok": True}, {"name": "settings-desktop-controls", "ok": True}]
            if route == "/settings"
            else [{"name": "transcript-processing-refresh", "ok": True}]
            if route == "/transcript/youtube-processing-smoke"
            else [
                {
                    "name": "summary-reading-track",
                    "ok": True,
                    "viewport": SUMMARY_READING_TRACK_VIEWPORT,
                    "state": {
                        "viewportWidth": SUMMARY_READING_TRACK_VIEWPORT["width"],
                        "viewportHeight": SUMMARY_READING_TRACK_VIEWPORT["height"],
                    },
                    "originalViewport": {"viewportWidth": 1280, "viewportHeight": 900, "devicePixelRatio": 1},
                    "restoredViewport": {"viewportWidth": 1280, "viewportHeight": 900, "devicePixelRatio": 1},
                    "viewportRestored": True,
                },
                {"name": "summary-comparison", "ok": True},
            ]
            if route == "/transcript/file-00001"
            else [],
            "validateOnly": True,
        }
        for route in valid_routes
    ]
    mobile_route_layouts_check = {
        "name": "mobile-route-layouts",
        "ok": True,
        "routes": valid_routes,
        "routeCount": len(valid_routes),
        "maxOverflowX": 0,
        "results": [
            {
                "route": route,
                "ok": True,
                "viewportWidth": 390,
                "scrollWidth": 390,
                "overflowX": 0,
                "mainTextLength": 1,
                "visibleControlCount": 0,
                "tooSmallControls": [],
                "validateOnly": True,
            }
            for route in valid_routes
        ],
        "validateOnly": True,
    }
    desktop_page_shell_layouts_check = {
        "name": "desktop-page-shell-layouts",
        "ok": True,
        "viewport": {"width": 2048, "height": 1252, "deviceScaleFactor": 1},
        "routes": [route for route, _shell_id in PRIMARY_TAB_SHELLS],
        "routeCount": len(PRIMARY_TAB_SHELLS),
        "maxWidthSpread": 0,
        "maxContentWidthSpread": 0,
        "maxPaddingSpread": 0,
        "maxGutterImbalance": 0,
        "maxCenterDelta": 0,
        "maxIntroLeftDelta": 0,
        "maxIntroWidthDelta": 0,
        "pageIntrosAligned": True,
        "meetingAtMostLive": True,
        "maxWidthReached": True,
        "results": [
            {
                "route": route,
                "shellId": shell_id,
                "ok": True,
                "viewportWidth": 2048,
                "viewportHeight": 1252,
                "rectWidth": 1320,
                "contentWidth": 1272,
                "paddingLeft": 24,
                "paddingRight": 24,
                "expectsPageIntro": route != "/debug",
                "introMatchesContent": True,
                "introLeftDelta": 0 if route != "/debug" else None,
                "introWidthDelta": 0 if route != "/debug" else None,
                "introBorderRadius": 0 if route != "/debug" else None,
                "computedMaxWidth": 1320,
                "maxWidthReached": True,
                "containerClientWidth": 1768,
                "availableSlack": 448,
                "leftGutter": 224,
                "rightGutter": 224,
                "gutterImbalance": 0,
                "centerDelta": 0,
                "desktopSidebarDisplay": "flex",
                "validateOnly": True,
            }
            for route, shell_id in PRIMARY_TAB_SHELLS
        ],
        "screenshots": [],
        "validateOnly": True,
    }
    return {
        "schemaVersion": 1,
        "generatedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ok": bool(scenarios),
        "summary": {
            "routeCount": len(scenarios),
            "routes": [item["route"] for item in scenarios],
            "virtualizedHistoryRoutes": [item["route"] for item in scenarios if item["historyVirtualized"]],
            "criticalConsoleErrorCount": 0,
            "pageErrorCount": 0,
            "unhandledRejectionCount": 0,
            "interactionCheckCount": (
                sum(len(item.get("interactionChecks", [])) for item in scenarios)
                + 8
                + (1 if fast_tab_switch_check else 0)
            ),
            "interactionChecks": [check["name"] for item in scenarios for check in item.get("interactionChecks", [])]
            + [
                "command-palette",
                "transcript-detail-actions",
                "transcript-cancel-action",
                "rapid-theme-change",
                *(["fast-tab-switch"] if fast_tab_switch_check else []),
                "desktop-page-shell-layouts",
                "mobile-navigation",
                "mobile-route-layouts",
                "token-required-browser-state",
            ],
            "validateOnly": True,
        },
        "scenarios": scenarios,
        "darkBootCheck": dark_boot_check,
        "commandPaletteCheck": {
            "name": "command-palette",
            "ok": True,
            "validateOnly": True,
        },
        "transcriptDetailActionsCheck": {
            "name": "transcript-detail-actions",
            "ok": True,
            "validateOnly": True,
        },
        "transcriptCancelCheck": {
            "name": "transcript-cancel-action",
            "ok": True,
            "validateOnly": True,
        },
        "rapidThemeChangeCheck": {
            "name": "rapid-theme-change",
            "ok": True,
            "validateOnly": True,
        },
        "fastTabSwitchCheck": fast_tab_switch_check,
        "desktopPageShellLayoutsCheck": desktop_page_shell_layouts_check,
        "mobileNavigationCheck": {
            "name": "mobile-navigation",
            "ok": True,
            "validateOnly": True,
        },
        "mobileRouteLayoutsCheck": mobile_route_layouts_check,
        "tokenRequiredCheck": {
            "name": "token-required-browser-state",
            "ok": True,
            "validateOnly": True,
        },
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.validate_only:
        result = build_validate_result(args)
    else:
        result = asyncio.run(run_browser_smoke_with_clean_shutdown(args))
    write_result(result, args.output)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
