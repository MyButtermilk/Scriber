"""HTTP transport for Live Mic lifecycle commands."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from aiohttp import web
from loguru import logger

from src.core.rest_contracts import (
    RESTContractError,
    validate_tauri_activation_marker_request_payload,
    validate_tauri_hotkey_marker_request_payload,
)
from src.core.ws_contracts import error_event
from src.runtime.dictation_target import DictationTarget
from src.runtime.provider_replay import ProviderReplayConflict

_TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV = "SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID"


@dataclass(frozen=True, slots=True)
class PushToTalkCommand:
    """One ordered edge of a native push-to-talk gesture."""

    gesture_id: str
    revision: int

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> PushToTalkCommand | None:
        if "pushToTalk" not in payload:
            return None
        marker = payload["pushToTalk"]
        if not isinstance(marker, dict) or set(marker) != {"gestureId", "revision"}:
            raise RESTContractError("pushToTalk requires gestureId and revision")
        gesture = marker["gestureId"]
        revision = marker["revision"]
        try:
            valid_gesture = isinstance(gesture, str) and str(UUID(gesture)) == gesture
        except ValueError:
            valid_gesture = False
        if not valid_gesture or type(revision) is not int or not 0 < revision < 2**64:
            raise RESTContractError("pushToTalk requires a UUID and positive bounded revision")
        return cls(gesture_id=gesture, revision=revision)


async def _read_control_payload(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body or request.content_length == 0:
        return {}
    if request.content_length is not None and request.content_length > 2048:
        raise RESTContractError("Live Mic request body exceeds the marker limit")
    body = bytearray()
    while chunk := await request.content.read(2049 - len(body)):
        body.extend(chunk)
        if len(body) > 2048:
            raise RESTContractError("Live Mic request body exceeds the marker limit")
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise RESTContractError("Live Mic request body must be JSON") from exc
    if not isinstance(payload, dict):
        raise RESTContractError("Live Mic request body must be a dict")
    return payload


def _dictation_target(payload: dict[str, Any]) -> DictationTarget | None:
    if "dictationTarget" not in payload:
        return None
    try:
        return DictationTarget.from_payload(payload["dictationTarget"])
    except ValueError as exc:
        raise RESTContractError("Invalid dictation target") from exc


@dataclass(frozen=True, slots=True)
class LiveMicStartCommand:
    """Validated immutable input for one Live Mic start."""

    post_process: bool
    tauri_hotkey_marker: Mapping[str, Any] | None
    provider_replay_activation: bool
    push_to_talk: PushToTalkCommand | None = None
    dictation_target: DictationTarget | None = None

    @classmethod
    async def from_request(
        cls,
        request: web.Request,
        *,
        post_process: bool,
    ) -> LiveMicStartCommand:
        payload = await _read_control_payload(request)
        push_to_talk = PushToTalkCommand.from_payload(payload)
        payload = {key: value for key, value in payload.items() if key != "pushToTalk"}
        if "benchmarkActivationMarker" in payload:
            marker = validate_tauri_activation_marker_request_payload(
                payload,
                configured_run_id=os.getenv(_TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV),
                expected_parent_pid=os.getppid(),
                now_ns=time.perf_counter_ns(),
            )
            return cls(
                post_process=post_process,
                tauri_hotkey_marker=marker,
                provider_replay_activation=True,
                push_to_talk=push_to_talk,
            )
        if "benchmarkHotkeyMarker" in payload:
            marker = validate_tauri_hotkey_marker_request_payload(
                payload,
                configured_run_id=os.getenv(_TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV),
                expected_parent_pid=os.getppid(),
                now_ns=time.perf_counter_ns(),
            )
            return cls(
                post_process=post_process,
                tauri_hotkey_marker=marker,
                provider_replay_activation=False,
                push_to_talk=push_to_talk,
            )
        return cls(
            post_process=post_process,
            tauri_hotkey_marker=None,
            provider_replay_activation=False,
            push_to_talk=push_to_talk,
            dictation_target=_dictation_target(payload),
        )


@dataclass(frozen=True, slots=True)
class LiveMicOutcome:
    """Transport-neutral result of one Live Mic command."""

    status: int
    payload: Mapping[str, Any]


class LiveMicControllerPort(Protocol):
    async def start_live_mic(self, command: LiveMicStartCommand) -> LiveMicOutcome: ...

    async def resolve_live_mic_toggle(
        self, *, dictation_target: DictationTarget | None = None
    ) -> LiveMicOutcome | None: ...

    async def stop_live_mic(self) -> LiveMicOutcome: ...

    def request_live_mic_stop(
        self,
        push_to_talk: PushToTalkCommand | None = None,
        *,
        expected_session_id: str | None = None,
        dictation_target: DictationTarget | None = None,
    ) -> LiveMicOutcome: ...


class LiveMicReplayPort(Protocol):
    @property
    def pending_activation(self) -> bool: ...

    async def activate(
        self, marker: Mapping[str, Any], push_to_talk: PushToTalkCommand | None = None
    ) -> LiveMicOutcome: ...


@dataclass(frozen=True, slots=True)
class LiveMicRoutes:
    control: LiveMicControllerPort
    replay: LiveMicReplayPort


APP_LIVE_MIC_ROUTES: web.AppKey[LiveMicRoutes] = web.AppKey(
    "live_mic_routes",
    LiveMicRoutes,
)


def _runtime_unavailable_payload() -> dict[str, Any]:
    return error_event(
        "Scriber could not load the live microphone runtime. Restart or reinstall Scriber, then try again.",
        title="Live microphone unavailable",
        category="runtime_unavailable",
        code="live_mic_runtime_unavailable",
        retryable=False,
    )


async def _start_live_request(
    request: web.Request,
    *,
    post_process: bool,
    toggle: bool = False,
) -> web.Response:
    routes = request.app[APP_LIVE_MIC_ROUTES]
    try:
        command = await LiveMicStartCommand.from_request(
            request,
            post_process=post_process,
        )
    except RESTContractError as exc:
        # A malformed start payload must not strand an active recording. Stop
        # it without granting permission to deliver to any window.
        if toggle:
            outcome = await routes.control.resolve_live_mic_toggle()
            if outcome is not None:
                return web.json_response(dict(outcome.payload), status=outcome.status)
        return web.json_response({"message": str(exc)}, status=400)
    if toggle:
        outcome = await routes.control.resolve_live_mic_toggle(dictation_target=command.dictation_target)
        if outcome is not None:
            return web.json_response(dict(outcome.payload), status=outcome.status)
    try:
        if command.provider_replay_activation:
            if command.post_process or command.tauri_hotkey_marker is None:
                raise ProviderReplayConflict("provider replay activation path is invalid")
            if command.push_to_talk is not None:
                outcome = await routes.replay.activate(command.tauri_hotkey_marker, command.push_to_talk)
            else:
                outcome = await routes.replay.activate(command.tauri_hotkey_marker)
        else:
            if routes.replay.pending_activation:
                raise ProviderReplayConflict("provider replay requires its armed native activation")
            outcome = await routes.control.start_live_mic(command)
    except ProviderReplayConflict as exc:
        return web.json_response({"message": str(exc)}, status=409)
    except Exception:
        logger.exception(
            "Live microphone runtime failed during {} start",
            "post-processing" if post_process else "standard",
        )
        return web.json_response(_runtime_unavailable_payload(), status=503)
    return web.json_response(dict(outcome.payload), status=outcome.status)


async def start_live(request: web.Request) -> web.Response:
    return await _start_live_request(request, post_process=False)


async def start_live_post_processing(request: web.Request) -> web.Response:
    return await _start_live_request(request, post_process=True)


async def stop_live(request: web.Request) -> web.Response:
    outcome = await request.app[APP_LIVE_MIC_ROUTES].control.stop_live_mic()
    return web.json_response(dict(outcome.payload), status=outcome.status)


def _overlay_stop_target(payload: dict[str, Any]) -> str | None:
    if "expectedSessionId" not in payload:
        return None
    value = payload["expectedSessionId"]
    if "pushToTalk" in payload or not isinstance(value, str):
        raise RESTContractError("A recording stop requires a single session UUID")
    try:
        owner = UUID(value)
    except ValueError as exc:
        raise RESTContractError("Invalid stop session UUID") from exc
    if not owner.int or value not in (str(owner), owner.hex):
        raise RESTContractError("Invalid stop session UUID")
    return owner.hex


async def request_stop_live(request: web.Request) -> web.Response:
    try:
        payload = await _read_control_payload(request)
        marker = PushToTalkCommand.from_payload(payload)
        session_id = _overlay_stop_target(payload)
        target = _dictation_target(payload)
        if target is not None and marker is None and session_id is None:
            raise RESTContractError("A stop target requires a gesture or recording identity")
    except RESTContractError as exc:
        return web.json_response({"message": str(exc)}, status=400)
    control = request.app[APP_LIVE_MIC_ROUTES].control
    outcome = control.request_live_mic_stop(marker, expected_session_id=session_id, dictation_target=target)
    return web.json_response(dict(outcome.payload), status=outcome.status)


async def toggle_live(request: web.Request) -> web.Response:
    return await _start_live_request(request, post_process=False, toggle=True)


async def toggle_live_post_processing(request: web.Request) -> web.Response:
    return await _start_live_request(request, post_process=True, toggle=True)


def register_live_mic_routes(
    app: web.Application,
    *,
    control: LiveMicControllerPort,
    replay: LiveMicReplayPort,
) -> None:
    app[APP_LIVE_MIC_ROUTES] = LiveMicRoutes(control=control, replay=replay)
    app.router.add_post("/api/live-mic/start", start_live)
    app.router.add_post("/api/live-mic/start-post-processing", start_live_post_processing)
    app.router.add_post("/api/live-mic/stop", stop_live)
    app.router.add_post("/api/live-mic/stop-request", request_stop_live)
    app.router.add_post("/api/live-mic/toggle", toggle_live)
    app.router.add_post("/api/live-mic/toggle-post-processing", toggle_live_post_processing)
