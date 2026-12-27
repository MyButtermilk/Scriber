from __future__ import annotations

from datetime import datetime
from typing import Any, get_args

from src.core.media_progress import MediaPhase, MediaProgressSample
from src.runtime.dictation_target import INSERTION_SKIP_REASONS


class WSContractError(ValueError):
    pass


WS_API_VERSION = "1"

POST_PROCESSING_FALLBACK_REASON_CATEGORIES = frozenset(
    {
        "authentication",
        "quota_or_payment",
        "rate_limit",
        "provider_unavailable",
        "timeout",
        "output_limit",
        "request_rejected",
        "provider_error",
    }
)


def _post_processing_failure_status(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def _post_processing_public_reason(value: Any) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > 80 or not candidate.isascii():
        return ""
    return candidate if all(char.isalnum() or char in "._:-" for char in candidate) else ""


def _post_processing_fallback_reason_category(reason: str | None, status: int | None) -> str:
    normalized_status = _post_processing_failure_status(status)
    if normalized_status in {401, 403}:
        return "authentication"
    if normalized_status == 402:
        return "quota_or_payment"
    if normalized_status == 408:
        return "timeout"
    if normalized_status == 429:
        return "rate_limit"
    if normalized_status is not None and 500 <= normalized_status <= 599:
        return "provider_unavailable"

    normalized_reason = str(reason or "").strip().lower().replace("-", "_").replace(".", "_")
    if normalized_reason in {
        "auth_invalid",
        "authentication_error",
        "authentication_failed",
        "credential_rejected",
        "invalid_api_key",
        "unauthorized",
        "forbidden",
        "access_denied",
    }:
        return "authentication"
    if normalized_reason in {
        "quota_exceeded",
        "quota_cooldown",
        "payment_required",
        "insufficient_credits",
        "insufficient_quota",
        "billing_error",
    }:
        return "quota_or_payment"
    if normalized_reason in {"rate_limit", "rate_limit_error", "too_many_requests"}:
        return "rate_limit"
    if normalized_reason in {
        "server_error",
        "service_unavailable",
        "provider_unavailable",
        "provider_overloaded",
        "overloaded",
        "internal_server_error",
        "bad_gateway",
        "gateway_timeout",
    }:
        return "provider_unavailable"
    if normalized_reason in {"timeout", "request_timeout", "deadline_exceeded", "timed_out"}:
        return "timeout"
    if normalized_reason in {
        "output_limit",
        "max_tokens",
        "length",
        "incomplete_response",
        "meeting_analysis_incomplete_response",
    }:
        return "output_limit"
    if normalized_status is not None and 400 <= normalized_status <= 499:
        return "request_rejected"
    if normalized_reason in {
        "invalid_request",
        "invalid_request_error",
        "request_rejected",
        "model_not_found",
        "payload_too_large",
    }:
        return "request_rejected"
    return "provider_error"


def version_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out.setdefault("apiVersion", WS_API_VERSION)
    return out


def _optional_session(payload: dict[str, Any], session_id: str | None) -> dict[str, Any]:
    out = version_event_payload(payload)
    if session_id:
        out["sessionId"] = session_id
    return out


def status_event(status: str, listening: bool, *, session_id: str | None = None) -> dict[str, Any]:
    return _optional_session(
        {
            "type": "status",
            "status": str(status),
            "listening": bool(listening),
        },
        session_id,
    )


def audio_level_event(rms: float, *, session_id: str | None = None) -> dict[str, Any]:
    return _optional_session({"type": "audio_level", "rms": float(rms)}, session_id)


def input_warning_event(
    active: bool,
    *,
    message: str = "",
    code: str = "",
    actions: list[dict[str, str]] | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "input_warning",
        "active": bool(active),
        "message": str(message),
    }
    normalized_code = str(code or "").strip()
    if normalized_code:
        payload["code"] = normalized_code
    if actions:
        normalized_actions: list[dict[str, str]] = []
        for action in actions:
            if not isinstance(action, dict):
                continue
            action_id = str(action.get("id", "")).strip()
            label = str(action.get("label", "")).strip()
            uri = str(action.get("uri", "")).strip()
            if action_id and label and uri:
                normalized_actions.append(
                    {
                        "id": action_id,
                        "label": label,
                        "uri": uri,
                    }
                )
        if normalized_actions:
            payload["actions"] = normalized_actions
    return _optional_session(payload, session_id)


def transcript_event(
    text: str, is_final: bool, *, session_id: str | None = None, final_sequence: int | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "transcript",
        "text": text if isinstance(text, str) else str(text),
        "isFinal": bool(is_final),
    }
    if final_sequence is not None:
        payload["finalSequence"] = final_sequence
    return _optional_session(payload, session_id)


def error_event(
    message: str,
    *,
    title: str | None = None,
    provider: str | None = None,
    provider_label: str | None = None,
    category: str | None = None,
    code: str | None = None,
    retryable: bool | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "error", "message": str(message)}
    optional_strings = {
        "title": title,
        "provider": provider,
        "providerLabel": provider_label,
        "category": category,
        "code": code,
    }
    for field, value in optional_strings.items():
        normalized = str(value or "").strip()
        if normalized:
            payload[field] = normalized
    if retryable is not None:
        payload["retryable"] = bool(retryable)
    return _optional_session(payload, session_id)


def transcript_progress_event(
    *, transcript_id: str, transcript_type: str, progress: MediaProgressSample
) -> dict[str, Any]:
    """A transient measurement, independent of durable history invalidation."""
    return version_event_payload(
        {
            "type": "transcript_progress",
            "transcriptId": transcript_id,
            "transcriptType": transcript_type,
            "progress": progress.public(),
        }
    )


def summary_preview_event(transcript_id: str, html: str) -> dict[str, Any]:
    """The sanitized beginning of a summary that is still being written."""
    return version_event_payload({"type": "summary_preview", "transcriptId": transcript_id, "html": html})


def history_updated_event(
    *,
    transcript_id: str | None = None,
    transcript_type: str | None = None,
    status: str | None = None,
    step: str | None = None,
    summary_status: str | None = None,
    updated_at: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "history_updated"}
    if transcript_id:
        payload["transcriptId"] = str(transcript_id)
    if transcript_type:
        payload["transcriptType"] = str(transcript_type)
    if status:
        payload["status"] = str(status)
    if step:
        payload["step"] = str(step)
    if summary_status:
        payload["summaryStatus"] = str(summary_status)
    if updated_at:
        payload["updatedAt"] = str(updated_at)
    if reason:
        payload["reason"] = str(reason)
    return version_event_payload(payload)


def post_processing_fallback_used_event(
    event_id: str,
    primary_model: str,
    fallback_model: str,
    *,
    desktop_notification_accepted: bool = False,
    reason: str | None = None,
    primary_failure_status: int | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "post_processing_fallback_used",
        "eventId": str(event_id),
        "primaryModel": str(primary_model),
        "fallbackModel": str(fallback_model),
        "desktopNotificationAccepted": bool(desktop_notification_accepted),
    }
    normalized_reason = _post_processing_public_reason(reason)
    if normalized_reason:
        payload["reason"] = normalized_reason
    normalized_status = _post_processing_failure_status(primary_failure_status)
    if normalized_status is not None:
        payload["primaryFailureStatus"] = normalized_status
    payload["reasonCategory"] = _post_processing_fallback_reason_category(normalized_reason, normalized_status)
    return _optional_session(payload, session_id)


def frontend_performance_flush_event(
    source_instance_id: str,
    heartbeat_sequence: int,
) -> dict[str, Any]:
    return version_event_payload(
        {
            "type": "frontend_performance_flush",
            "sourceInstanceId": str(source_instance_id),
            "heartbeatSequence": max(1, int(heartbeat_sequence)),
        }
    )


def transcribing_event(*, session_id: str | None = None) -> dict[str, Any]:
    return _optional_session({"type": "transcribing"}, session_id)


def local_polishing_model_progress_event(model: dict[str, Any]) -> dict[str, Any]:
    """Publish bounded local-model lifecycle state without paths or credentials."""

    payload: dict[str, Any] = {
        "type": "local_polishing_model_progress",
        "variant": str(model.get("variant", "")),
        "status": str(model.get("status", "")),
    }
    optional_strings = ("operationId", "message", "errorCode", "runtimeError")
    for field in optional_strings:
        value = model.get(field)
        if isinstance(value, str) and value:
            payload[field] = value
    optional_numbers = ("bytesReceived", "bytesTotal", "etaSeconds")
    for field in optional_numbers:
        value = model.get(field)
        if isinstance(value, int | float) and not isinstance(value, bool):
            payload[field] = max(0, value)
    progress = model.get("progress")
    if isinstance(progress, int | float) and not isinstance(progress, bool):
        payload["progress"] = max(0.0, min(100.0, float(progress)))
    for field in ("installed", "active", "runtimeReady"):
        value = model.get(field)
        if isinstance(value, bool):
            payload[field] = value
    return version_event_payload(payload)


def session_started_event(session: dict[str, Any], *, session_id: str | None = None) -> dict[str, Any]:
    return _optional_session({"type": "session_started", "session": dict(session)}, session_id)


def session_finished_event(session: dict[str, Any], *, session_id: str | None = None) -> dict[str, Any]:
    return _optional_session({"type": "session_finished", "session": dict(session)}, session_id)


def dictation_insertion_skipped_event(transcript_id: str, reason: str) -> dict[str, Any]:
    return {"type": "dictation_insertion_skipped", "transcriptId": transcript_id, "reason": reason}


def state_event(state: dict[str, Any]) -> dict[str, Any]:
    payload = dict(state)
    payload["type"] = "state"
    return version_event_payload(payload)


def meeting_state_event(meeting: dict[str, Any]) -> dict[str, Any]:
    return version_event_payload({"type": "meeting_state", "meeting": dict(meeting)})


def meeting_segment_event(meeting_id: str, segment: dict[str, Any]) -> dict[str, Any]:
    segment_payload = dict(segment)
    start_ms = segment_payload.get("startMs")
    end_ms = segment_payload.get("endMs")
    if (
        "durationMs" not in segment_payload
        and isinstance(start_ms, (int, float))
        and not isinstance(start_ms, bool)
        and isinstance(end_ms, (int, float))
        and not isinstance(end_ms, bool)
    ):
        segment_payload["durationMs"] = max(0, end_ms - start_ms)
    return version_event_payload({"type": "meeting_segment", "meetingId": str(meeting_id), "segment": segment_payload})


def meeting_checkpoint_event(meeting_id: str, checkpoint: dict[str, Any]) -> dict[str, Any]:
    """Publish redacted checkpoint metadata without transcript snapshot text."""
    return version_event_payload(
        {
            "type": "meeting_checkpoint",
            "meetingId": str(meeting_id),
            "checkpoint": {
                "id": str(checkpoint.get("id", "")),
                "meetingId": str(checkpoint.get("meetingId") or meeting_id),
                "sequence": int(checkpoint.get("sequence", 0)),
                "cutoffMs": max(0, int(checkpoint.get("cutoffMs", 0))),
                "segmentCount": max(0, int(checkpoint.get("segmentCount", 0))),
                "sources": [str(value) for value in checkpoint.get("sources", [])],
                "frontiers": dict(checkpoint.get("frontiers", {})),
                "commitOrdinal": max(0, int(checkpoint.get("commitOrdinal", 0))),
                "snapshotSha256": str(checkpoint.get("snapshotSha256", "")),
                "createdAt": str(checkpoint.get("createdAt", "")),
                "updatedAt": str(checkpoint.get("updatedAt", "")),
            },
        }
    )


def meeting_transcript_edited_event(
    meeting_id: str,
    segment: dict[str, Any],
    *,
    transcript_edit_version: int,
    outputs_stale: bool,
) -> dict[str, Any]:
    return version_event_payload(
        {
            "type": "meeting_transcript_edited",
            "meetingId": str(meeting_id),
            "segment": dict(segment),
            "transcriptEditVersion": max(0, int(transcript_edit_version)),
            "outputsStale": bool(outputs_stale),
        }
    )


def meeting_note_event(meeting_id: str, note: dict[str, Any]) -> dict[str, Any]:
    return version_event_payload({"type": "meeting_note", "meetingId": str(meeting_id), "note": dict(note)})


def meeting_audio_level_event(meeting_id: str, source: str, rms: float) -> dict[str, Any]:
    return version_event_payload(
        {"type": "meeting_audio_level", "meetingId": str(meeting_id), "source": str(source), "rms": float(rms)}
    )


def meeting_live_status_event(meeting_id: str, source: str, status: str, reconnect_count: int) -> dict[str, Any]:
    return version_event_payload(
        {
            "type": "meeting_live_status",
            "meetingId": str(meeting_id),
            "source": str(source),
            "status": str(status),
            "reconnectCount": max(0, int(reconnect_count)),
        }
    )


def meeting_progress_event(meeting_id: str, phase: str, progress: float, status: str) -> dict[str, Any]:
    event_type = "meeting_analysis_progress" if phase == "analysis" else "meeting_finalize_progress"
    return version_event_payload(
        {
            "type": event_type,
            "meetingId": str(meeting_id),
            "progress": max(0.0, min(1.0, float(progress))),
            "status": str(status),
        }
    )


def meeting_import_progress_event(
    import_id: str,
    phase: str,
    progress: float,
    status: str,
    *,
    received_bytes: int = 0,
    expected_bytes: int | None = None,
    meeting_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "meeting_import_progress",
        "importId": str(import_id),
        "phase": str(phase),
        "progress": max(0.0, min(1.0, float(progress))),
        "status": str(status)[:160],
        "receivedBytes": max(0, int(received_bytes)),
    }
    if expected_bytes is not None:
        payload["expectedBytes"] = max(0, int(expected_bytes))
    if meeting_id:
        payload["meetingId"] = str(meeting_id)
    return version_event_payload(payload)


def meeting_chat_delta_event(meeting_id: str, thread_id: str, delta: str) -> dict[str, Any]:
    return version_event_payload(
        {
            "type": "meeting_chat_delta",
            "meetingId": str(meeting_id),
            "threadId": str(thread_id),
            "delta": str(delta),
        }
    )


def meeting_delivery_updated_event(meeting_id: str, delivery: dict[str, Any]) -> dict[str, Any]:
    return version_event_payload(
        {"type": "meeting_delivery_updated", "meetingId": str(meeting_id), "delivery": dict(delivery)}
    )


def meeting_detected_event(
    detection_id: str,
    label: str,
    *,
    source: str,
    meeting_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "meeting_detected",
        "detectionId": str(detection_id),
        "label": str(label),
        "source": str(source),
    }
    if meeting_id:
        payload["meetingId"] = str(meeting_id)
    return version_event_payload(payload)


PODCAST_EVENT_TITLE_MAX_CHARS = 300
PODCAST_EVENT_MAX_PODCASTS = 5


def _bounded_title(value: Any) -> str:
    return " ".join(str(value or "").split())[:PODCAST_EVENT_TITLE_MAX_CHARS]


def podcast_episodes_discovered_event(
    event_id: str, podcasts: list[dict[str, Any]], *, queued_count: int
) -> dict[str, Any]:
    """New episodes found by one feed refresh, grouped per podcast."""
    entries = [
        {
            "subscriptionId": str(item["subscriptionId"]),
            "title": _bounded_title(item["title"]),
            "count": max(1, int(item["count"])),
        }
        for item in podcasts
    ]
    return version_event_payload(
        {
            "type": "podcast_episodes_discovered",
            "eventId": str(event_id),
            "count": sum(entry["count"] for entry in entries),
            "queuedCount": max(0, int(queued_count)),
            "podcasts": entries[:PODCAST_EVENT_MAX_PODCASTS],
        }
    )


def podcast_episode_ready_event(
    event_id: str,
    *,
    episode_id: str,
    subscription_id: str,
    transcript_id: str,
    title: str,
    podcast_title: str,
) -> dict[str, Any]:
    """An episode's transcript and summary have just become readable."""
    return version_event_payload(
        {
            "type": "podcast_episode_ready",
            "eventId": str(event_id),
            "episodeId": str(episode_id),
            "subscriptionId": str(subscription_id),
            "transcriptId": str(transcript_id),
            "title": _bounded_title(title),
            "podcastTitle": _bounded_title(podcast_title),
        }
    )


def _require_string(payload: dict[str, Any], field: str, event_type: str) -> None:
    if not isinstance(payload.get(field), str):
        raise WSContractError(f"{event_type} event requires string '{field}'")


def _require_bool(payload: dict[str, Any], field: str, event_type: str) -> None:
    if not isinstance(payload.get(field), bool):
        raise WSContractError(f"{event_type} event requires bool '{field}'")


def _require_number(payload: dict[str, Any], field: str, event_type: str) -> None:
    if not isinstance(payload.get(field), (int, float)):
        raise WSContractError(f"{event_type} event requires numeric '{field}'")


def _validate_transcript_progress(payload: dict[str, Any]) -> None:
    _require_string(payload, "transcriptId", "transcript_progress")
    if payload.keys() - {"type", "apiVersion", "transcriptId", "transcriptType", "progress"}:
        raise WSContractError("transcript_progress contains unsupported fields")
    if not payload["transcriptId"].strip() or payload.get("transcriptType") not in ("file", "youtube"):
        raise WSContractError("transcript_progress requires a File or YouTube transcript")
    data = payload.get("progress")
    if not isinstance(data, dict) or data.get("phase") not in get_args(MediaPhase):
        raise WSContractError("transcript_progress requires a recognized phase")
    if data.keys() - {
        "phase",
        "phaseStartedAt",
        "sampledAt",
        "unit",
        "completed",
        "total",
        "etaSeconds",
        "estimatedRemainingSeconds",
    }:
        raise WSContractError("transcript_progress contains unsupported metadata")
    for key in ("phaseStartedAt", "sampledAt"):
        try:
            stamp = datetime.fromisoformat(data.get(key, ""))
        except TypeError, ValueError:
            raise WSContractError(f"transcript_progress requires ISO timestamp '{key}'") from None
        if stamp.tzinfo is None:
            raise WSContractError(f"transcript_progress requires timezone for '{key}'")
    for key in ("completed", "total", "etaSeconds", "estimatedRemainingSeconds"):
        if key in data and (type(data[key]) is not int or data[key] < (0 if key == "completed" else 1)):
            raise WSContractError(f"transcript_progress has invalid '{key}'")
    if {"unit", "completed", "total"} & data.keys():
        unit = data.get("unit")
        if "completed" not in data or (data["phase"], unit) not in (("download", "bytes"), ("transcribing", "parts")):
            raise WSContractError("transcript_progress requires an appropriate unit and count")
        if (unit == "parts" and "total" not in data) or ("total" in data and data["completed"] > data["total"]):
            raise WSContractError("transcript_progress has inconsistent totals")
    if "estimatedRemainingSeconds" in data and data["phase"] != "transcribing":
        raise WSContractError("transcript_progress requires transcription for the overall estimate")


def _validate_model_progress(payload: dict[str, Any], event_type: str) -> None:
    _require_string(payload, "modelId", event_type)
    _require_number(payload, "progress", event_type)
    _require_string(payload, "status", event_type)
    message = payload.get("message")
    if message is not None and not isinstance(message, str):
        raise WSContractError(f"{event_type} event requires string 'message' when present")


def _validate_local_polishing_progress(payload: dict[str, Any], event_type: str) -> None:
    _require_string(payload, "variant", event_type)
    if payload["variant"] != "qad_q4_0":
        raise WSContractError(f"{event_type} event has unsupported variant")
    _require_string(payload, "status", event_type)
    if payload["status"] not in {
        "not_installed",
        "downloading",
        "verifying",
        "cancelling",
        "cancelled",
        "ready",
        "unavailable",
        "error",
    }:
        raise WSContractError(f"{event_type} event has unsupported status")
    for field in ("operationId", "message", "errorCode", "runtimeError"):
        if field in payload and not isinstance(payload.get(field), str):
            raise WSContractError(f"{event_type} event requires string '{field}' when present")
    for field in ("progress", "bytesReceived", "bytesTotal", "etaSeconds"):
        if field in payload:
            _require_number(payload, field, event_type)
            if payload[field] < 0:
                raise WSContractError(f"{event_type} event requires non-negative '{field}'")
    for field in ("installed", "active", "runtimeReady"):
        if field in payload and not isinstance(payload[field], bool):
            raise WSContractError(f"{event_type} event requires bool '{field}' when present")
    if "progress" in payload and payload["progress"] > 100:
        raise WSContractError(f"{event_type} event progress exceeds 100")


def validate_event_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise WSContractError("WebSocket payload must be a dict")
    event_type = payload.get("type")
    if not isinstance(event_type, str) or not event_type:
        raise WSContractError("WebSocket payload requires non-empty string 'type'")
    api_version = payload.get("apiVersion")
    if api_version != WS_API_VERSION:
        raise WSContractError(f"WebSocket payload requires apiVersion '{WS_API_VERSION}'")

    if event_type == "state":
        _require_bool(payload, "listening", event_type)
        _require_bool(payload, "voiceEnrollmentActive", event_type)
        _require_string(payload, "status", event_type)
        _require_bool(payload, "backgroundProcessing", event_type)
        _require_string(payload, "recordingState", event_type)
        _require_bool(payload, "transcribing", event_type)
        current = payload.get("current")
        if (
            isinstance(current, dict)
            and "finalSequence" in current
            and (type(current["finalSequence"]) is not int or current["finalSequence"] < 0)
        ):
            raise WSContractError("state event requires a nonnegative current finalSequence")
        pending_fallback = payload.get("pendingPostProcessingFallback")
        if pending_fallback is not None:
            if not isinstance(pending_fallback, dict):
                raise WSContractError("state event requires object 'pendingPostProcessingFallback' when present")
            if pending_fallback.get("type") != "post_processing_fallback_used":
                raise WSContractError("state event pendingPostProcessingFallback requires a fallback event")
            validate_event_payload(pending_fallback)
    elif event_type == "status":
        _require_string(payload, "status", event_type)
        _require_bool(payload, "listening", event_type)
    elif event_type == "audio_level":
        _require_number(payload, "rms", event_type)
    elif event_type == "input_warning":
        _require_bool(payload, "active", event_type)
        _require_string(payload, "message", event_type)
        code = payload.get("code")
        if code is not None and not isinstance(code, str):
            raise WSContractError("input_warning event requires string 'code' when present")
        actions = payload.get("actions")
        if actions is not None:
            if not isinstance(actions, list):
                raise WSContractError("input_warning event requires list 'actions' when present")
            for action in actions:
                if not isinstance(action, dict):
                    raise WSContractError("input_warning actions must be objects")
                if not isinstance(action.get("id"), str):
                    raise WSContractError("input_warning action requires string 'id'")
                if not isinstance(action.get("label"), str):
                    raise WSContractError("input_warning action requires string 'label'")
                if not isinstance(action.get("uri"), str):
                    raise WSContractError("input_warning action requires string 'uri'")
    elif event_type == "transcript":
        _require_string(payload, "text", event_type)
        _require_bool(payload, "isFinal", event_type)
        if "finalSequence" in payload and (
            not payload["isFinal"] or type(payload["finalSequence"]) is not int or payload["finalSequence"] < 1
        ):
            raise WSContractError("transcript finalSequence requires a positive integer on a final event")
    elif event_type == "error":
        _require_string(payload, "message", event_type)
        for field in ("title", "provider", "providerLabel", "category", "code"):
            if field in payload and not isinstance(payload.get(field), str):
                raise WSContractError(f"error event requires string '{field}' when present")
        if "retryable" in payload and not isinstance(payload.get("retryable"), bool):
            raise WSContractError("error event requires bool 'retryable' when present")
    elif event_type == "transcript_progress":
        _validate_transcript_progress(payload)
    elif event_type == "summary_preview":
        _require_string(payload, "transcriptId", event_type)
        _require_string(payload, "html", event_type)
        if payload.keys() - {"type", "apiVersion", "transcriptId", "html"} or not payload["transcriptId"].strip():
            raise WSContractError("Invalid summary preview")
    elif event_type == "dictation_insertion_skipped":
        _require_string(payload, "transcriptId", event_type)
        _require_string(payload, "reason", event_type)
        if (
            payload.keys() - {"type", "apiVersion", "transcriptId", "reason"}
            or not payload["transcriptId"].strip()
            or payload["reason"] not in INSERTION_SKIP_REASONS
        ):
            raise WSContractError("Invalid dictation insertion notice")
    elif event_type == "history_updated":
        for field in ("transcriptId", "transcriptType", "status", "step", "summaryStatus", "updatedAt", "reason"):
            if field in payload and not isinstance(payload.get(field), str):
                raise WSContractError(f"history_updated event requires string '{field}' when present")
    elif event_type == "post_processing_fallback_used":
        for field in ("eventId", "primaryModel", "fallbackModel"):
            _require_string(payload, field, event_type)
            if not payload[field].strip():
                raise WSContractError(f"{event_type} event requires non-empty string '{field}'")
        if "reason" in payload:
            reason = payload.get("reason")
            if not isinstance(reason, str) or _post_processing_public_reason(reason) != reason:
                raise WSContractError(f"{event_type} event requires bounded public code 'reason' when present")
        reason_category = payload.get("reasonCategory")
        if reason_category is not None and reason_category not in POST_PROCESSING_FALLBACK_REASON_CATEGORIES:
            raise WSContractError(f"{event_type} event has invalid 'reasonCategory'")
        if (
            "primaryFailureStatus" in payload
            and _post_processing_failure_status(payload.get("primaryFailureStatus")) is None
        ):
            raise WSContractError(f"{event_type} event requires HTTP status int 'primaryFailureStatus' when present")
        _require_bool(payload, "desktopNotificationAccepted", event_type)
    elif event_type == "frontend_performance_flush":
        _require_string(payload, "sourceInstanceId", event_type)
        heartbeat_sequence = payload.get("heartbeatSequence")
        if not isinstance(heartbeat_sequence, int) or isinstance(heartbeat_sequence, bool) or heartbeat_sequence < 1:
            raise WSContractError("frontend_performance_flush event requires positive int 'heartbeatSequence'")
    elif event_type in {"settings_updated", "transcribing"}:
        pass
    elif event_type in {"session_started", "session_finished"}:
        if not isinstance(payload.get("session"), dict):
            raise WSContractError(f"{event_type} event requires object 'session'")
    elif event_type == "microphones_updated":
        devices = payload.get("devices")
        if not isinstance(devices, list):
            raise WSContractError("microphones_updated event requires list 'devices'")
        if not isinstance(payload.get("favoriteMicRestored"), bool):
            raise WSContractError("microphones_updated event requires bool 'favoriteMicRestored'")
    elif event_type == "onnx_download_progress":
        _validate_model_progress(payload, event_type)
    elif event_type == "onnx_models_updated":
        _require_string(payload, "modelId", event_type)
    elif event_type == "local_polishing_model_progress":
        _validate_local_polishing_progress(payload, event_type)
    elif event_type == "meeting_state":
        meeting = payload.get("meeting")
        if not isinstance(meeting, dict):
            raise WSContractError("meeting_state event requires object 'meeting'")
        _require_string(meeting, "id", event_type)
        _require_string(meeting, "state", event_type)
    elif event_type in {"meeting_segment", "meeting_note", "meeting_checkpoint"}:
        _require_string(payload, "meetingId", event_type)
        field = (
            "segment"
            if event_type == "meeting_segment"
            else "checkpoint"
            if event_type == "meeting_checkpoint"
            else "note"
        )
        if not isinstance(payload.get(field), dict):
            raise WSContractError(f"{event_type} event requires object '{field}'")
        if event_type == "meeting_segment":
            segment = payload["segment"]
            for string_field in ("id", "revision", "source", "speakerLabel", "text"):
                _require_string(segment, string_field, event_type)
            for number_field in ("startMs", "endMs", "durationMs", "sequence"):
                _require_number(segment, number_field, event_type)
            if segment["endMs"] < segment["startMs"]:
                raise WSContractError("meeting_segment event endMs must not precede startMs")
            if segment["durationMs"] != segment["endMs"] - segment["startMs"]:
                raise WSContractError("meeting_segment event durationMs must equal endMs - startMs")
            _require_bool(segment, "isFinal", event_type)
        elif event_type == "meeting_checkpoint":
            checkpoint = payload["checkpoint"]
            for string_field in ("id", "meetingId", "snapshotSha256", "createdAt", "updatedAt"):
                _require_string(checkpoint, string_field, event_type)
            for number_field in ("sequence", "cutoffMs", "segmentCount", "commitOrdinal"):
                _require_number(checkpoint, number_field, event_type)
            if not isinstance(checkpoint.get("sources"), list):
                raise WSContractError("meeting_checkpoint event requires list 'sources'")
            if not isinstance(checkpoint.get("frontiers"), dict):
                raise WSContractError("meeting_checkpoint event requires object 'frontiers'")
    elif event_type == "meeting_audio_level":
        _require_string(payload, "meetingId", event_type)
        _require_string(payload, "source", event_type)
        _require_number(payload, "rms", event_type)
    elif event_type == "meeting_transcript_edited":
        _require_string(payload, "meetingId", event_type)
        if not isinstance(payload.get("segment"), dict):
            raise WSContractError("meeting_transcript_edited event requires object 'segment'")
        segment = payload["segment"]
        for string_field in ("id", "revision", "source", "speakerLabel", "text"):
            _require_string(segment, string_field, event_type)
        for number_field in ("startMs", "endMs", "durationMs", "sequence"):
            _require_number(segment, number_field, event_type)
        if segment["endMs"] < segment["startMs"]:
            raise WSContractError("meeting_transcript_edited event endMs must not precede startMs")
        if segment["durationMs"] != segment["endMs"] - segment["startMs"]:
            raise WSContractError("meeting_transcript_edited event durationMs must equal endMs - startMs")
        _require_bool(segment, "isFinal", event_type)
        for number_field in ("transcriptEditVersion",):
            _require_number(payload, number_field, event_type)
        _require_bool(payload, "outputsStale", event_type)
    elif event_type == "meeting_live_status":
        _require_string(payload, "meetingId", event_type)
        _require_string(payload, "source", event_type)
        _require_string(payload, "status", event_type)
        status = payload["status"]
        if status not in {"reconnecting", "recovered", "degraded"}:
            raise WSContractError("meeting_live_status event status must be 'reconnecting', 'recovered', or 'degraded'")
        reconnect_count = payload.get("reconnectCount")
        if not isinstance(reconnect_count, int) or isinstance(reconnect_count, bool) or reconnect_count < 0:
            raise WSContractError("meeting_live_status event requires non-negative int 'reconnectCount'")
    elif event_type in {"meeting_finalize_progress", "meeting_analysis_progress"}:
        _require_string(payload, "meetingId", event_type)
        _require_number(payload, "progress", event_type)
        _require_string(payload, "status", event_type)
    elif event_type == "meeting_import_progress":
        for field in ("importId", "phase", "status"):
            _require_string(payload, field, event_type)
        _require_number(payload, "progress", event_type)
        if not 0 <= payload["progress"] <= 1:
            raise WSContractError("meeting_import_progress progress must be between 0 and 1")
        received = payload.get("receivedBytes")
        if not isinstance(received, int) or isinstance(received, bool) or received < 0:
            raise WSContractError("meeting_import_progress requires non-negative int 'receivedBytes'")
        if "expectedBytes" in payload:
            expected = payload["expectedBytes"]
            if not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
                raise WSContractError("meeting_import_progress expectedBytes must be non-negative")
        if "meetingId" in payload:
            _require_string(payload, "meetingId", event_type)
    elif event_type == "meeting_detected":
        _require_string(payload, "detectionId", event_type)
        _require_string(payload, "label", event_type)
        _require_string(payload, "source", event_type)
        if "meetingId" in payload:
            _require_string(payload, "meetingId", event_type)
    elif event_type == "meeting_chat_delta":
        _require_string(payload, "meetingId", event_type)
        _require_string(payload, "threadId", event_type)
        _require_string(payload, "delta", event_type)
    elif event_type == "meeting_delivery_updated":
        _require_string(payload, "meetingId", event_type)
        if not isinstance(payload.get("delivery"), dict):
            raise WSContractError("meeting_delivery_updated event requires object 'delivery'")
    elif event_type == "podcast_episodes_discovered":
        _require_string(payload, "eventId", event_type)
        for field in ("count", "queuedCount"):
            value = payload.get(field)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise WSContractError(f"{event_type} event requires non-negative int '{field}'")
        podcasts = payload.get("podcasts")
        if not isinstance(podcasts, list) or not podcasts or len(podcasts) > PODCAST_EVENT_MAX_PODCASTS:
            raise WSContractError(f"{event_type} event requires a bounded non-empty list 'podcasts'")
        for podcast in podcasts:
            if not isinstance(podcast, dict):
                raise WSContractError(f"{event_type} podcasts must be objects")
            _require_string(podcast, "subscriptionId", event_type)
            _require_string(podcast, "title", event_type)
            count = podcast.get("count")
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise WSContractError(f"{event_type} podcast requires positive int 'count'")
    elif event_type == "podcast_episode_ready":
        for field in ("eventId", "episodeId", "subscriptionId", "transcriptId", "title", "podcastTitle"):
            _require_string(payload, field, event_type)
        if not payload["transcriptId"]:
            raise WSContractError(f"{event_type} event requires non-empty 'transcriptId'")
    else:
        raise WSContractError(f"Unknown WebSocket event type: {event_type}")

    session_id = payload.get("sessionId")
    if session_id is not None and not isinstance(session_id, str):
        raise WSContractError("sessionId must be a string when present")
