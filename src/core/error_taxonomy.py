from __future__ import annotations

from enum import Enum


# Keep the established ``str(member)`` representation; persisted values use ``.value``.
class ErrorCategory(str, Enum):  # noqa: UP042
    TRANSIENT_NETWORK = "transient_network"
    TRANSIENT_PROVIDER = "transient_provider"
    AUTH_INVALID = "auth_invalid"
    AUTH_EXPIRED = "auth_expired"
    DEVICE_UNAVAILABLE = "device_unavailable"
    DEVICE_PERMISSION = "device_permission"
    CONFIG_INVALID = "config_invalid"
    AUDIO_INVALID = "audio_invalid"
    PROVIDER_LIMIT = "provider_limit"
    INTERNAL_BUG = "internal_bug"


_CATEGORY_TO_USER_MESSAGE: dict[ErrorCategory, str] = {
    ErrorCategory.TRANSIENT_NETWORK: "Could not connect to STT service. Please check your internet connection and try again.",
    ErrorCategory.TRANSIENT_PROVIDER: "STT service is temporarily unavailable. Please try again shortly.",
    ErrorCategory.AUTH_INVALID: "Invalid API key. Please check your credentials in Settings.",
    ErrorCategory.AUTH_EXPIRED: "STT service requires payment or your plan has expired.",
    ErrorCategory.DEVICE_UNAVAILABLE: "Selected microphone is not available. Please reconnect it or choose another input device.",
    ErrorCategory.DEVICE_PERMISSION: "Microphone access is blocked. Please grant microphone permissions and retry.",
    ErrorCategory.CONFIG_INVALID: "Invalid configuration detected. Please verify your settings.",
    ErrorCategory.AUDIO_INVALID: "Audio could not be processed. Please retry with a clearer or longer recording.",
    ErrorCategory.PROVIDER_LIMIT: "Provider rate limit or quota reached. Please wait or switch provider.",
    ErrorCategory.INTERNAL_BUG: "Recording failed due to an internal error. Please retry.",
}


def microphone_start_error_code(message: str) -> str | None:
    """Recognize only native startup messages and their owned pipeline envelopes."""
    native_message = (message or "").strip()
    for prefix in ("Error processing frame: ", "Microphone initialization failed: "):
        if native_message.startswith(prefix):
            native_message = native_message[len(prefix) :]
    if native_message in {
        "Rust audio capture did not deliver a first live frame in time",
        "rustFirstLiveFrameTimeout",
    }:
        return "rustFirstLiveFrameTimeout"
    if native_message.startswith(
        (
            "Rust audio capture start failed: ",
            "Rust audio capture failed before first frame became live-ready: ",
        )
    ) or native_message in {
        "Rust mic prewarm adoption could not be committed after native capture started",
        "rustAudioCaptureStartFailed",
    }:
        return "rustAudioCaptureStartFailed"
    return None


def classify_error_message(message: str) -> ErrorCategory:
    if microphone_start_error_code(message) is not None:
        return ErrorCategory.DEVICE_UNAVAILABLE
    text = (message or "").lower().strip()
    if not text:
        return ErrorCategory.INTERNAL_BUG

    if any(token in text for token in ("payment required", "plan expired", "subscription")):
        return ErrorCategory.AUTH_EXPIRED
    if any(token in text for token in ("402", "quota exceeded", "credit", "insufficient balance")):
        return ErrorCategory.PROVIDER_LIMIT
    if any(token in text for token in ("401", "unauthorized", "invalid api key", "authentication failed")):
        return ErrorCategory.AUTH_INVALID
    if any(token in text for token in ("403", "forbidden")):
        return ErrorCategory.AUTH_INVALID
    if any(token in text for token in ("permission denied", "access denied", "microphone access")):
        return ErrorCategory.DEVICE_PERMISSION
    if any(token in text for token in ("device unavailable", "no default input", "invalid device")):
        return ErrorCategory.DEVICE_UNAVAILABLE
    if any(
        token in text
        for token in (
            "audio could not be processed",
            "corrupt or unsupported",
            "unsupported audio",
            "unprocessable entity",
            "asr_unprocessable_entity",
            "data-0000",
            "unable to read the entire client request",
        )
    ):
        return ErrorCategory.AUDIO_INVALID
    if any(
        token in text
        for token in (
            "timeout",
            "timed out",
            "did not finish within",
            "connection",
            "cannot connect",
            "could not connect",
            "clientconnectorerror",
            "websocket",
            "handshake",
            "dns",
            "downloaded youtube media is incomplete",
        )
    ):
        return ErrorCategory.TRANSIENT_NETWORK
    if any(token in text for token in ("rate limit", "429", "too many requests")):
        return ErrorCategory.PROVIDER_LIMIT
    if any(token in text for token in ("invalid config", "missing api key", "configuration")):
        return ErrorCategory.CONFIG_INVALID
    if any(
        token in text
        for token in (
            "service unavailable",
            "internal server error",
            "503",
            "502",
            "bad gateway",
            "no stt provider is currently available",
            "circuit open",
            "circuits are open",
            "cannot continue request",
        )
    ):
        return ErrorCategory.TRANSIENT_PROVIDER
    return ErrorCategory.INTERNAL_BUG


def user_message_for_category(category: ErrorCategory) -> str:
    return _CATEGORY_TO_USER_MESSAGE.get(category, _CATEGORY_TO_USER_MESSAGE[ErrorCategory.INTERNAL_BUG])


def is_retryable(category: ErrorCategory) -> bool:
    return category in {ErrorCategory.TRANSIENT_NETWORK, ErrorCategory.TRANSIENT_PROVIDER}
