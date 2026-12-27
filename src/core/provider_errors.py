from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import Any

from src import cohere_model as cohere
from src.config import Config
from src.core.error_taxonomy import (
    ErrorCategory,
    classify_error_message,
    is_retryable,
    microphone_start_error_code,
    user_message_for_category,
)
from src.runtime.provider_dependencies import ProviderRuntimeDependencyError


class OnnxModelMissing(RuntimeError):
    """Local readiness requires an explicit model download."""

    code = "onnx_model_missing"
    message = cohere.MISSING_ERROR

    def __init__(self) -> None:
        super().__init__(self.message)


class SpeechmaticsLanguageRequired(ValueError):
    """Agent STT needs a language before a recording can start."""

    code = "speechmatics_language_required"
    message = (
        "Speechmatics STT Streaming requires a language. Select the spoken language in Settings "
        "or choose Speechmatics Batch for automatic language detection."
    )

    def __init__(self) -> None:
        super().__init__(self.message)


class ProviderTransportError(RuntimeError):
    """Credential-free provider failure safe for logs and public classifiers.

    Provider response bodies can contain echoed prompts, transcript fragments,
    or other user content.  This exception deliberately retains only bounded
    protocol metadata and never stores the response body.
    """

    def __init__(
        self,
        *,
        provider: str,
        operation: str,
        status: int | None = None,
        code: str = "",
        retryable: bool | None = None,
        response_bytes: int | None = None,
        request_bytes: int | None = None,
        reason: str = "",
        upstream_code: str = "",
    ) -> None:
        self.provider = _bounded_identifier(provider, fallback="provider")
        self.operation = _bounded_identifier(operation, fallback="request")
        self.status = status if isinstance(status, int) and 100 <= status <= 599 else None
        self.code = code if _is_safe_code(code) else ""
        self.retryable = retryable
        self.reason = reason if reason in _PROVIDER_REASON_MESSAGES else ""
        self.upstream_code = upstream_code if _is_safe_code(upstream_code) else ""
        self.response_bytes = (
            max(0, int(response_bytes))
            if isinstance(response_bytes, int) and not isinstance(response_bytes, bool)
            else None
        )
        self.request_bytes = (
            max(0, int(request_bytes))
            if isinstance(request_bytes, int) and not isinstance(request_bytes, bool)
            else None
        )

        details: list[str] = []
        if self.status is not None:
            details.append(f"status={self.status}")
        if self.code:
            details.append(f"code={self.code}")
        suffix = f" ({', '.join(details)})" if details else ""
        super().__init__(f"{self.provider} {self.operation} failed{suffix}")

    def diagnostic_metadata(self) -> dict[str, Any]:
        """Bounded protocol details that survive the public log projection."""
        return {
            "provider_operation": self.operation,
            **({"status": self.status} if self.status is not None else {}),
            **({"provider_error_code": self.code} if self.code else {}),
            **({"reason": self.reason} if self.reason else {}),
            **({"upstream_error_code": self.upstream_code} if self.upstream_code else {}),
            **({"response_bytes": self.response_bytes} if self.response_bytes is not None else {}),
            **({"request_bytes": self.request_bytes} if self.request_bytes is not None else {}),
        }


@dataclass(frozen=True)
class ProviderUserError:
    provider: str
    provider_label: str
    title: str
    message: str
    category: ErrorCategory
    code: str = ""
    retryable: bool = False


# Do not mistake a URI/host port such as ``example.com:443`` for an HTTP
# status.  Provider exceptions commonly include that form without any response
# having been received at all.
_HTTP_STATUS_RE = re.compile(r"(?<![\d:])([1-5]\d{2})(?!\d)")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{2,80}$")
_KNOWN_CODES = (
    "model_not_available",
    "model_not_found",
    "invalid_request_error",
    "authentication_error",
    "rate_limit_error",
    "quota_exceeded",
    "server_error",
    "ServiceUnavailable",
    "InternalServerError",
    "InvalidRequest",
    "InvalidArgument",
    "PipelineError",
    "Conflict",
    "NotFound",
    "NoSuchKey",
    "ASR_UNPROCESSABLE_ENTITY",
    "TOO_MANY_REQUESTS",
    "INVALID_AUTH",
    "INSUFFICIENT_PERMISSIONS",
    "unsupported_audio",
    "diarization_unavailable",
    "audio_limit_exceeded",
    "audio_error",
    "missing_upload_url",
    "missing_transcript_id",
    "missing_file_uri",
    "missing_job_id",
    "missing_provider_runtime",
    SpeechmaticsLanguageRequired.code,
    "onnx_model_missing",
    "onnx_model_verification_failed",
    "missing_api_key",
    "provider_error",
    "interaction_budget_exceeded",
    "interaction_cancelled",
    "interaction_failed",
    "interaction_in_progress",
    "interaction_incomplete",
    "interaction_invalid_response",
    "interaction_invalid_status",
    "interaction_queued",
    "invalid_json",
    "empty_response",
    "response_read_failed",
    "unexpected_status",
    "DATA-0000",
    "NET-0000",
    "NET-0001",
    "rustFirstLiveFrameTimeout",
    "rustAudioCaptureStartFailed",
)
_SAFE_EXCEPTION_CODES = (
    "APIError",
    "APIConnectionError",
    "APITimeoutError",
    "AuthenticationError",
    "BadRequestError",
    "ClientError",
    "ClientConnectionError",
    "ClientConnectorCertificateError",
    "ClientConnectorError",
    "ClientConnectorSSLError",
    "ClientOSError",
    "ClientPayloadError",
    "ClientResponseError",
    "ConnectionTimeoutError",
    "JSONDecodeError",
    "OSError",
    "PermissionDeniedError",
    "RateLimitError",
    "RuntimeError",
    "ServerConnectionError",
    "ServerDisconnectedError",
    "ServerTimeoutError",
    "SocketTimeoutError",
    "TimeoutError",
    "UnprocessableEntityError",
)
_SAFE_PUBLIC_CODES = frozenset(
    code.casefold() for code in (*_KNOWN_CODES, *_SAFE_EXCEPTION_CODES, "1008", "4001", "4029")
)

# Canonical summaries only. Never retain a provider's free-form message: it
# may contain credentials, filenames, prompts, or echoed private audio text.
_PROVIDER_REASON_MESSAGES = {
    "request_too_large": "The provider rejected the request because its payload is too large.",
    "audio_too_long": "The provider rejected the recording duration.",
    "unsupported_audio": "The provider could not decode the audio format.",
    "model_unavailable": "No provider endpoint is available for the selected model.",
    "insufficient_credits": "The provider reports insufficient credits.",
    "rate_limited": "The provider's rate limit was reached.",
    "authentication_failed": "The provider rejected the API credentials.",
    "upstream_timeout": "The upstream transcription provider timed out.",
    "upstream_unavailable": "The upstream transcription provider is unavailable.",
}
_PROVIDER_REASON_SIGNALS = (
    (
        "request_too_large",
        (
            "payload too large",
            "request too large",
            "entity too large",
            "content too large",
            "file too large",
            "maximum request size",
            "max request size",
        ),
    ),
    ("audio_too_long", ("duration too long", "maximum audio duration", "audio duration exceeds")),
    (
        "unsupported_audio",
        ("unsupported audio", "unsupported format", "unsupported codec", "could not decode", "cannot decode"),
    ),
    ("model_unavailable", ("no endpoints found", "no available provider", "model not found", "model not available")),
    ("insufficient_credits", ("insufficient credits", "credit balance", "spending limit")),
    ("rate_limited", ("rate limit", "too many requests")),
    ("authentication_failed", ("invalid api key", "authentication failed", "unauthorized")),
    ("upstream_timeout", ("gateway timeout", "timed out", "timeout")),
    ("upstream_unavailable", ("service unavailable", "no healthy upstream", "bad gateway")),
)

_REASON_STATUSES = {
    "request_too_large": {400, 413},
    "audio_too_long": {400, 413, 422},
    "unsupported_audio": {400, 415, 422},
    "model_unavailable": {400, 404, 503},
    "insufficient_credits": {402, 429},
    "rate_limited": {429},
    "authentication_failed": {401, 403},
    "upstream_timeout": {408, 502, 503, 504},
    "upstream_unavailable": {500, 502, 503, 504},
}


@dataclass(frozen=True, slots=True)
class _ErrorContext:
    """Only public identity and code are shared by the provider classifiers."""

    provider: str
    label: str
    code: str

    def error(
        self, category: ErrorCategory, message: str, *, fallback_code: str = "", retryable: bool | None = None
    ) -> ProviderUserError:
        return _make_error(
            self.provider, self.label, category, message, code=self.code or fallback_code, retryable=retryable
        )


def provider_user_error(provider: str | None, error: Exception | str) -> ProviderUserError:
    dependency_error = error if isinstance(error, ProviderRuntimeDependencyError) else None
    transport_error = error if isinstance(error, ProviderTransportError) else None
    raw = _error_text(error)
    if transport_error is None and dependency_error is None:
        microphone_error = _native_microphone_start_error(raw)
        if microphone_error is not None:
            return microphone_error
    normalized_provider = _normalize_provider(
        provider or getattr(dependency_error, "provider", None) or getattr(transport_error, "provider", None),
        raw,
    )
    label = _provider_label(normalized_provider)
    fields, combined = _payload_signals(raw)
    status = transport_error.status if transport_error is not None else _status_code(raw, fields)
    code = (transport_error.code if transport_error else "") or _public_error_code(raw, fields, status=status)

    if dependency_error:
        return _make_error(
            normalized_provider,
            label,
            ErrorCategory.CONFIG_INVALID,
            f"{label} runtime is missing from this Scriber build. Reinstall Scriber or switch transcription provider.",
            code="missing_provider_runtime",
            retryable=False,
        )

    if normalized_provider == "speechmatics" and isinstance(error, SpeechmaticsLanguageRequired):
        return _make_error(
            normalized_provider, label, ErrorCategory.CONFIG_INVALID, error.message, code=error.code, retryable=False
        )

    if normalized_provider == "onnx_local":
        for message, reason in (
            (OnnxModelMissing.message, OnnxModelMissing.code),
            (cohere.VERIFICATION_ERROR, "onnx_model_verification_failed"),
        ):
            if message in raw:
                return _make_error(
                    normalized_provider, label, ErrorCategory.CONFIG_INVALID, message, code=reason, retryable=False
                )

    if status == 413 or (transport_error is not None and code == "audio_limit_exceeded" and status is None):
        if normalized_provider == "openrouter_stt":
            message = (
                f"{label} rejected an MP3 upload as too large{(' (HTTP 413)' if status == 413 else '')}. "
                "Scriber splits long recordings automatically. Please retry or select another transcription provider."
            )
        else:
            message = (
                f"{label} audio upload is too large{(' (HTTP 413)' if status == 413 else '')}. "
                "Use a smaller supported audio file, split the recording, or select another transcription provider."
            )
        return _make_error(
            normalized_provider,
            label,
            ErrorCategory.AUDIO_INVALID,
            message,
            code=code or "413",
            retryable=False,
        )

    if _has(combined, "api key is missing", "api_key is missing", "missing api key"):
        return _make_error(
            normalized_provider,
            label,
            ErrorCategory.CONFIG_INVALID,
            f"{label} API key is missing. Add it in Settings.",
            code="missing_api_key",
            retryable=False,
        )

    if normalized_provider == "openrouter_stt" and status in {402, 429}:
        credit_failure = (
            status == 402
            or (transport_error is not None and transport_error.reason == "insufficient_credits")
            or _has(combined, "insufficient credits", "spending limit")
        )
        message = (
            f"{label} reports insufficient credits or a spending limit (HTTP {status}). Check the provider billing limits."
            if credit_failure
            else f"{label} is temporarily rate limited (HTTP 429). Wait briefly or switch transcription provider."
        )
        return _make_error(
            normalized_provider,
            label,
            ErrorCategory.PROVIDER_LIMIT,
            message,
            code=code or str(status),
            retryable=not credit_failure,
        )

    classify = _PROVIDER_CLASSIFIERS.get(_provider_family(normalized_provider))
    specific = classify(_ErrorContext(normalized_provider, label, code), combined, status) if classify else None

    if specific:
        if transport_error is not None and transport_error.status is not None and transport_error.status >= 400:
            authoritative_category = _transport_error_category(
                transport_error,
                fallback=specific.category,
            )
            retryable = transport_error.retryable
            if retryable is None and specific.category is authoritative_category:
                retryable = specific.retryable
            return _make_error(
                normalized_provider,
                label,
                authoritative_category,
                (
                    specific.message
                    if specific.category is authoritative_category
                    else _generic_provider_message(label, authoritative_category)
                ),
                code=transport_error.code or str(transport_error.status or ""),
                retryable=retryable,
            )
        return specific

    category = classify_error_message(raw)
    if transport_error is not None:
        category = _transport_error_category(transport_error, fallback=category)
    message = _generic_provider_message(label, category)
    if normalized_provider == "openrouter_stt" and transport_error is not None:
        if status is not None:
            message += f" HTTP {status}."
        # A body hint must not contradict the authoritative HTTP status.
        if status in _REASON_STATUSES.get(transport_error.reason, ()):
            message += " " + _PROVIDER_REASON_MESSAGES[transport_error.reason]
    return _make_error(
        normalized_provider,
        label,
        category,
        message,
        code=code,
        retryable=transport_error.retryable if transport_error is not None else None,
    )


def _native_microphone_start_error(raw: str) -> ProviderUserError | None:
    code = microphone_start_error_code(raw)
    if code == "rustFirstLiveFrameTimeout":
        message = (
            "Microphone did not become ready in time. Please try again. "
            "If this repeats, reconnect it or choose another input device."
        )
    elif code == "rustAudioCaptureStartFailed":
        message = "Microphone could not start. Please reconnect it or choose another input device and try again."
    else:
        return None
    return _make_error("microphone", "Microphone", ErrorCategory.DEVICE_UNAVAILABLE, message, code=code, retryable=True)


def provider_transport_error(
    provider: str,
    operation: str,
    *,
    status: int | None = None,
    response_body: str | bytes | None = None,
    code: str = "",
    retryable: bool | None = None,
    request_bytes: int | None = None,
) -> ProviderTransportError:
    """Build a sanitized provider error without retaining response content."""

    extracted_code, reason, upstream_code = _provider_response_details(response_body, code)
    if isinstance(response_body, bytes):
        response_bytes = len(response_body)
    elif isinstance(response_body, str):
        response_bytes = len(response_body.encode("utf-8", errors="replace"))
    else:
        response_bytes = None
    return ProviderTransportError(
        provider=provider,
        operation=operation,
        status=status,
        code=extracted_code,
        retryable=retryable,
        response_bytes=response_bytes,
        request_bytes=request_bytes,
        reason=reason,
        upstream_code=upstream_code,
    )


def _provider_response_details(response_body: str | bytes | None, code: str) -> tuple[str, str, str]:
    """Parse the outer response once. Never expose text from the provider."""
    safe_code = provider_public_code(code)
    if response_body is None or (safe_code and len(response_body) > 64 * 1024):
        return safe_code, "", ""
    raw = response_body.decode("utf-8", errors="replace") if isinstance(response_body, bytes) else response_body
    if len(raw) > 1_000_000:
        return safe_code, "", ""
    messages: list[str] = []
    upstream_code = ""
    try:
        payload = json.loads(raw)
    except ValueError, TypeError, RecursionError:
        payload = None
        messages.append(raw.casefold())
    if not safe_code and isinstance(payload, dict):
        safe_code = _provider_code_from_payload(payload, raw)
    if len(response_body) > 64 * 1024:
        return safe_code, "", ""

    def visit(value: Any, depth: int, *, upstream: bool = False) -> None:
        nonlocal upstream_code
        if depth > 6:
            return
        if isinstance(value, str):
            try:
                nested = json.loads(value)
            except ValueError, TypeError, RecursionError:
                messages.append(value.casefold())
            else:
                if isinstance(nested, dict):
                    visit(nested, depth + 1, upstream=upstream)
            return
        if not isinstance(value, dict):
            return
        if upstream and not upstream_code:
            upstream_code = provider_public_code(value.get("code") or value.get("status") or value.get("type"))
        for key in ("message", "detail", "error"):
            if key in value:
                visit(value[key], depth + 1, upstream=upstream)
        metadata = value.get("metadata")
        if isinstance(metadata, dict) and "raw" in metadata:
            visit(metadata["raw"], depth + 1, upstream=True)

    if isinstance(payload, dict):
        visit(payload, 1)
    combined = " ".join(messages)
    for reason, signals in _PROVIDER_REASON_SIGNALS:
        if any(signal in combined for signal in signals):
            return safe_code, reason, upstream_code
    return safe_code, "", upstream_code


def parse_provider_json_response(
    provider: str,
    operation: str,
    response_body: str,
    *,
    empty_value: Any = None,
) -> Any:
    """Parse provider JSON without allowing ``JSONDecodeError.doc`` to escape.

    ``JSONDecodeError`` retains its complete source document. Provider
    responses may echo transcript or prompt content, so callers must receive a
    sanitized transport error instead of the decoder exception.
    """

    raw = str(response_body or "")
    if not raw:
        return empty_value
    invalid_json = False
    try:
        payload = json.loads(raw)
    except TypeError, ValueError:
        payload = None
        invalid_json = True
    if invalid_json:
        error = provider_transport_error(
            provider,
            operation,
            code="invalid_json",
        )
        raw = ""
        raise error
    return payload


def provider_public_code(value: Any) -> str:
    """Return a public diagnostic code only when it is explicitly allowlisted."""

    candidate = str(value or "").strip()
    return candidate if _is_safe_code(candidate) else ""


def _provider_code_from_payload(payload: dict[str, Any], raw: str) -> str:
    for source in (payload, payload.get("error")):
        if isinstance(source, dict):
            for key in ("code", "error_code", "errorCode", "type", "status"):
                if value := provider_public_code(source.get(key)):
                    return value
    lowered = raw.casefold()
    derived_signals = (
        (
            "model_not_available",
            (
                "model not found",
                "model_not_found",
                "model does not exist",
                "unknown model",
                "model not available",
            ),
        ),
        (
            "quota_exceeded",
            (
                "quota exceeded",
                "quota_exceeded",
                "insufficient quota",
                "insufficient credits",
                "credit balance",
                "payment required",
            ),
        ),
        (
            "rate_limit_error",
            ("rate limit", "rate_limit", "too many requests"),
        ),
        (
            "unsupported_audio",
            (
                "unsupported audio",
                "unsupported format",
                "unsupported codec",
                "corrupt audio",
                "could not decode",
                "cannot decode",
            ),
        ),
        (
            "audio_limit_exceeded",
            (
                "audio duration",
                "duration too long",
                "file too large",
                "file size",
            ),
        ),
        (
            "authentication_error",
            (
                "invalid api key",
                "authentication failed",
                "unauthorized",
            ),
        ),
        (
            "ServiceUnavailable",
            (
                "service unavailable",
                "no healthy upstream",
                "bad gateway",
                "gateway timeout",
            ),
        ),
        (
            "invalid_request_error",
            ("invalid request", "bad request", "validation error"),
        ),
    )
    for safe_code, signals in derived_signals:
        if any(signal in lowered for signal in signals):
            return safe_code
    return ""


def _bounded_identifier(value: str, *, fallback: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(value or "").strip())[:80]
    return normalized or fallback


def _make_error(
    provider: str,
    label: str,
    category: ErrorCategory,
    message: str,
    *,
    code: str = "",
    retryable: bool | None = None,
) -> ProviderUserError:
    clean_code = code if _is_safe_code(code) else ""
    return ProviderUserError(
        provider=provider,
        provider_label=label,
        title=_title_for(label, category),
        message=message,
        category=category,
        code=clean_code,
        retryable=_is_retryable_for_user(category) if retryable is None else bool(retryable),
    )


def _title_for(label: str, category: ErrorCategory) -> str:
    if category is ErrorCategory.AUTH_INVALID:
        return f"{label} API key issue"
    if category is ErrorCategory.AUTH_EXPIRED:
        return f"{label} billing issue"
    if category is ErrorCategory.PROVIDER_LIMIT:
        return f"{label} limit reached"
    if category is ErrorCategory.CONFIG_INVALID:
        return f"{label} configuration error"
    if category is ErrorCategory.AUDIO_INVALID:
        return f"{label} audio error"
    return f"{label} error"


def _generic_provider_message(label: str, category: ErrorCategory) -> str:
    message = user_message_for_category(category)
    if (
        label
        and label != "STT provider"
        and category
        in {
            ErrorCategory.AUTH_INVALID,
            ErrorCategory.AUTH_EXPIRED,
            ErrorCategory.PROVIDER_LIMIT,
            ErrorCategory.TRANSIENT_PROVIDER,
        }
    ):
        return message.replace("STT service", label).replace("Provider", label)
    return message


def _is_retryable_for_user(category: ErrorCategory) -> bool:
    return is_retryable(category) or category is ErrorCategory.PROVIDER_LIMIT


def _error_text(error: Exception | str) -> str:
    return str(error or "").strip()


_PROVIDER_ALIASES = {
    "smallest_ai": "smallest",
    "assembly_ai": "assemblyai",
    "assembly_ai_realtime": "assemblyai_realtime",
    "azure_mai_transcribe": "azure_mai",
}
_PROVIDER_FAMILIES = {
    "soniox_async": "soniox",
    "deepgram_async": "deepgram",
    "openai_async": "openai",
    "mistral_async": "mistral",
    "smallest_async": "smallest",
    "azure_mai": "azure",
    "modulate_async": "modulate",
    "gemini_stt": "gemini",
    "gemini_realtime": "gemini",
}


def _normalize_provider(provider: str | None, raw: str) -> str:
    normalized = str(provider or "").strip().lower().replace(" ", "_").replace("-", "_")
    normalized = _PROVIDER_ALIASES.get(normalized, normalized)
    if normalized == "gemini" or normalized in Config.SERVICE_LABELS:
        return normalized

    text = raw.lower()
    if "soniox" in text:
        return "soniox_async" if "async" in text else "soniox"
    if "azure mai" in text or "mai transcribe" in text:
        return "azure_mai"
    if "assemblyai" in text or "assembly ai" in text:
        return "assemblyai_realtime" if "realtime" in text else "assemblyai"
    if "mistral" in text or "voxtral" in text:
        return "mistral_async" if "async" in text else "mistral"
    if "smallest" in text:
        return "smallest_async" if "async" in text else "smallest"
    if "deepgram" in text:
        return "deepgram"
    if "openai" in text:
        return "openai"
    if "modulate" in text or "velma-2-stt" in text:
        return "modulate_async" if "batch" in text or "async" in text else "modulate"
    if "gemini" in text:
        return "gemini"
    if "onnx_local" in text or "onnx local" in text:
        return "onnx_local"
    return normalized


def _provider_family(provider: str) -> str:
    return _PROVIDER_FAMILIES.get(provider, provider)


def _provider_label(provider: str) -> str:
    if provider:
        label = Config.SERVICE_LABELS.get(provider)
        if label:
            return label
    family = _provider_family(provider)
    if family == "gemini":
        return Config.SERVICE_LABELS.get("gemini_stt", "Gemini 3.5 Transcribe")
    if family and family in Config.SERVICE_LABELS:
        return Config.SERVICE_LABELS[family]
    return "STT provider"


def _parse_payload(raw: str) -> dict[str, Any]:
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    snippet = raw[start : end + 1]
    try:
        payload = json.loads(snippet)
    except Exception:
        try:
            payload = ast.literal_eval(snippet)
        except Exception:
            return {}
    return payload if isinstance(payload, dict) else {}


_STATUS_KEYS = ("status_code", "statuscode", "status", "error_code")
_CODE_KEYS = ("error_type", "err_code", "code", "type")
_ERROR_FIELDS = frozenset(_STATUS_KEYS + _CODE_KEYS)


def _payload_signals(raw: str) -> tuple[dict[str, Any], str]:
    """Preserve outer-field priority and left-to-right values in one traversal."""
    payload = _parse_payload(raw)
    if not payload:
        return {}, raw.lower()
    values = [raw.lower()]

    def visit(node: Any) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if isinstance(node, dict):
            for key, value in node.items():
                name = str(key).lower()
                if name in _ERROR_FIELDS:
                    fields.setdefault(name, value)
            children = node.values()
        else:
            children = node
        for child in children:
            if isinstance(child, (dict, list)):
                for name, value in visit(child).items():
                    if value is not None:
                        fields.setdefault(name, value)
            elif child is not None:
                values.append(str(child).lower())
        return fields

    fields = visit(payload)
    return fields, " ".join(values)


def _status_code(raw: str, payload: dict[str, Any]) -> int | None:
    for key in _STATUS_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        try:
            status = int(value)
        except TypeError, ValueError, OverflowError:
            continue
        if 100 <= status <= 599:
            return status

    match = _HTTP_STATUS_RE.search(raw)
    if match:
        return int(match.group(1))
    return None


def _public_error_code(raw: str, payload: dict[str, Any], *, status: int | None) -> str:
    for key in _CODE_KEYS:
        if code := provider_public_code(payload.get(key)):
            return code

    lowered = raw.lower()
    for code in _KNOWN_CODES:
        if code.lower() in lowered:
            return code
    return str(status) if status is not None else ""


def _is_safe_code(code: str | None) -> bool:
    value = str(code or "").strip()
    if not _SAFE_CODE_RE.fullmatch(value):
        return False
    if value.casefold() in _SAFE_PUBLIC_CODES:
        return True
    return bool(re.fullmatch(r"[1-5]\d{2}", value))


def _transport_error_category(
    error: ProviderTransportError,
    *,
    fallback: ErrorCategory,
) -> ErrorCategory:
    code = error.code.casefold()
    # Protocol statuses are authoritative. Response text can contain echoed
    # user content, so phrases in a provider body must never override the
    # category established by the HTTP response.
    if error.status in {402, 429}:
        return ErrorCategory.PROVIDER_LIMIT
    if error.status in {401, 403}:
        return ErrorCategory.AUTH_INVALID
    if error.status == 408:
        return ErrorCategory.TRANSIENT_NETWORK
    if error.status is not None and 500 <= error.status <= 599:
        return ErrorCategory.TRANSIENT_PROVIDER
    if error.status in {413, 415, 422}:
        return ErrorCategory.AUDIO_INVALID
    if error.status is not None and 400 <= error.status <= 499:
        return ErrorCategory.CONFIG_INVALID
    if code in _AUDIO_ERROR_CODES:
        return ErrorCategory.AUDIO_INVALID
    if code in {"quota_exceeded", "rate_limit_error", "too_many_requests"}:
        return ErrorCategory.PROVIDER_LIMIT
    if code in {"model_not_available", "model_not_found", "invalid_request_error"}:
        return ErrorCategory.CONFIG_INVALID
    if code in {"authentication_error", "invalid_auth", "insufficient_permissions"}:
        return ErrorCategory.AUTH_INVALID
    return fallback


def _has(text: str, *tokens: str) -> bool:
    return any(token in text for token in tokens)


def _is_5xx(status: int | None) -> bool:
    return status is not None and 500 <= status <= 599


def _is_connection_error(text: str) -> bool:
    return _has(
        text,
        "websocket",
        "connection",
        "cannot connect",
        "could not connect",
        "clientconnectorerror",
        "timeout",
        "timed out",
    )


_AUDIO_ERROR_CODES = {
    "data-0000",
    "asr_unprocessable_entity",
    "unsupported_audio",
    "audio_limit_exceeded",
    "audio_error",
}


def _is_audio_error(text: str, status: int | None, code: str) -> bool:
    return (
        status == 422
        or code.lower() in _AUDIO_ERROR_CODES
        or _has(
            text,
            "unsupported audio",
            "unsupported format",
            "unsupported codec",
            "corrupt or unsupported",
            "could not decode",
            "cannot decode",
            "unable to read the entire client request",
            "audio data was incomplete",
            "audio data is incomplete",
        )
    )


def _classify_soniox(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if _has(text, "model_not_available", "invalid model", "model not available"):
        model_hint = "stt-async-v6" if context.provider == "soniox_async" else "stt-rt-v6"
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            f"Soniox rejected the configured model. Use {model_hint} or clear the Soniox model override in Settings.",
            fallback_code="model_not_available",
        )
    if status in {401, 403} or _has(text, "unauthorized", "invalid api key", "authentication"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Soniox rejected the API key. Check the Soniox key in Settings.",
        )
    if status == 429 or _has(text, "quota", "rate limit", "too many requests"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Soniox rate limit or quota reached. Wait briefly or check the Soniox plan.",
            fallback_code="429",
        )
    if _has(text, "cannot continue request") or status == 503:
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Soniox realtime ended the stream early. Start recording again; if it repeats, check Soniox status.",
            fallback_code="503",
        )
    if _is_audio_error(text, status, context.code):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "Soniox could not process the audio. Retry with a clearer or longer recording.",
        )
    if _is_connection_error(text):
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            "Could not keep the Soniox connection open. Check your network and retry.",
        )
    return None


def _classify_azure(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status == 503 and context.code == "diarization_unavailable":
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            f"{context.label} could not complete speaker diarization (HTTP 503). "
            "Azure's speaker diarization service is unavailable for this request. "
            "Retry later or select another transcription provider.",
        )
    if status == 408:
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            f"{context.label} timed out while processing the audio (HTTP 408). "
            "Retry later or select another transcription provider.",
            fallback_code="408",
        )
    if status in {401, 403} or _has(text, "unauthorized", "forbidden", "invalid subscription", "authentication"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            f"{context.label} rejected the key or region. Check the key and region in Settings.",
        )
    if status == 429 or _has(text, "too many requests", "rate limit", "quota"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            f"{context.label} rate limit or quota reached. Wait briefly or check your Azure limits.",
            fallback_code="429",
        )
    if _is_5xx(status) or _has(
        text, "serviceunavailable", "internalservererror", "pipelineerror", "no healthy upstream"
    ):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            f"{context.label} is temporarily unavailable. Retry shortly; if it repeats, check the Azure region and service status.",
        )
    if status in {400, 404, 409} or _has(text, "invalidrequest", "invalidargument", "notfound", "conflict"):
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            f"{context.label} rejected the request. Check the Azure MAI region, model, and Settings.",
        )
    if _is_audio_error(text, status, context.code):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            f"{context.label} could not process this audio. Retry with a clearer or longer recording.",
        )
    return None


def _classify_assemblyai(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status in {401, 403} or _has(text, "unauthorized", "forbidden", "invalid api key"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "AssemblyAI rejected the API key. Check it in Settings.",
        )
    if status == 402 or _has(text, "payment required", "credit", "insufficient funds"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "AssemblyAI credits are exhausted. Check billing or switch provider.",
            fallback_code="402",
            retryable=False,
        )
    if status == 429 or _has(text, "too many requests", "rate limit"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "AssemblyAI rate limit reached. Wait briefly or lower request volume.",
            fallback_code="429",
        )
    if _is_audio_error(text, status, context.code):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "AssemblyAI could not process the recorded audio. Try a clearer or longer recording.",
        )
    if _is_5xx(status):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "AssemblyAI is temporarily unavailable. Please retry shortly.",
        )
    return None


def _classify_gemini(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    del status
    if context.code == "model_not_available" or _has(text, "model_not_available", "model not available"):
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            "Gemini 3.5 Transcribe requires the dedicated gemini-3.5-transcribe model. "
            "Clear SCRIBER_GEMINI_STT_MODEL or set it to that exact value.",
            fallback_code="model_not_available",
            retryable=False,
        )
    return None


def _classify_mistral(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status in {401, 403} or _has(text, "authentication_error", "unauthorized", "forbidden", "invalid api key"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Mistral rejected the API key. Check the Mistral key in Settings.",
        )
    if status == 429 or _has(text, "rate_limit_error", "too many requests", "rate limit"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Mistral rate limit reached. Wait briefly or lower request volume.",
            fallback_code="429",
        )
    if _is_5xx(status) or _has(text, "server_error", "bad gateway", "service unavailable", "gateway timeout"):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Mistral is temporarily unavailable. Please retry shortly.",
        )
    if _has(
        text,
        "model_not_available",
        "model_not_found",
        "model does not exist",
        "model not found",
        "unknown model",
    ) or ("model" in text and "not found" in text):
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            "Mistral does not accept the configured model. Check the Mistral model setting.",
        )
    if _is_audio_error(text, status, context.code) or _has(
        text, "unsupported file", "unsupported format", "duration", "file size"
    ):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "Mistral could not process this audio. Use a supported format and keep recordings under the model limits.",
        )
    if status in {400, 422} or _has(text, "invalid_request_error", "validation error", "bad request"):
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            "Mistral rejected the transcription request. Check the model, language, and settings.",
        )
    return None


def _classify_smallest(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status == 401 or _has(text, "unauthorized", "missing or invalid authorization", "invalid api key"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Smallest AI rejected the API key. Check the Smallest AI key in Settings.",
            fallback_code="401",
        )
    if status == 403 or _has(text, "forbidden", "lacks permission"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Smallest AI key is valid but not allowed for this workspace, product, or trial limit. Check the key in Settings.",
            fallback_code="403",
        )
    if status == 429 or _has(text, "too many requests", "rate limit"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Smallest AI rate limit reached. Wait briefly before retrying.",
            fallback_code="429",
        )
    if _has(text, "nosuchkey"):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Smallest AI could not find the uploaded audio object. Retry the transcription.",
            fallback_code="NoSuchKey",
        )
    if _is_audio_error(text, status, context.code):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "Smallest AI could not process this audio. Use a supported format and retry.",
        )
    if _is_5xx(status):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Smallest AI is temporarily unavailable. Please retry shortly.",
        )
    return None


def _classify_deepgram(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    code_l = context.code.lower()
    if status in {401, 403} or _has(text, "invalid_auth", "insufficient_permissions", "invalid credentials"):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Deepgram rejected the API key or model access. Check the Deepgram key and project permissions in Settings.",
        )
    if status == 402 or _has(text, "asr_payment_required", "not have enough credits", "insufficient credits"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Deepgram credits are exhausted. Check billing or switch provider.",
            fallback_code="402",
            retryable=False,
        )
    if status == 429 or _has(text, "too_many_requests", "too many requests", "rate limit"):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Deepgram rate limit reached. Wait briefly before retrying.",
            fallback_code="429",
        )
    if code_l == "data-0000" or _has(text, "payload cannot be decoded as audio"):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "Deepgram could not decode the streamed audio. Check the audio format and retry.",
            fallback_code="DATA-0000",
        )
    if code_l == "net-0001":
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            "Deepgram stopped because no audio frames arrived for too long. Check mic input and retry.",
        )
    if code_l == "net-0000":
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Deepgram did not return transcript data in time. Please retry shortly.",
        )
    if _is_audio_error(text, status, context.code):
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            "Deepgram could not read the full audio request. Retry; if it repeats, check the connection and audio input.",
        )
    if _is_5xx(status):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Deepgram is temporarily unavailable. Please retry shortly.",
        )
    return None


def _classify_openai(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status in {401, 403} or _has(
        text, "authentication_error", "invalid_api_key", "incorrect api key", "permissiondeniederror"
    ):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "OpenAI rejected the API key or project access. Check the OpenAI key in Settings.",
        )
    if status == 429 or _has(
        text, "ratelimiterror", "rate_limit_error", "too many requests", "rate limit", "insufficient_quota", "quota"
    ):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "OpenAI rate limit or quota reached. Wait briefly or check billing and limits.",
            fallback_code="429",
        )
    if _is_5xx(status) or _has(text, "internalservererror", "server_error", "service unavailable"):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "OpenAI is temporarily unavailable. Please retry shortly.",
        )
    if _has(text, "apiconnectionerror", "apitimerouterror", "timeout", "connection"):
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            "Could not connect to OpenAI. Check your network and retry.",
        )
    if _is_audio_error(text, status, context.code) or _has(text, "unsupported file", "audio", "file format"):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "OpenAI could not process this audio. Use a supported audio format and retry.",
        )
    if status in {400, 422} or _has(text, "badrequesterror", "invalid_request_error"):
        return context.error(
            ErrorCategory.CONFIG_INVALID,
            "OpenAI rejected the transcription request. Check the model and settings.",
        )
    return None


def _classify_modulate(context: _ErrorContext, text: str, status: int | None) -> ProviderUserError | None:
    if status in {401, 403} or _has(
        text,
        "4001",
        "4003",
        "auth failure",
        "invalid api key",
        "missing model access",
        "not permitted",
    ):
        return context.error(
            ErrorCategory.AUTH_INVALID,
            "Modulate rejected the API key or model access. Check the Modulate key in Settings.",
            fallback_code="4001",
        )
    if status in {402, 429} or _has(
        text,
        "4029",
        "insufficient credits",
        "concurrent-connection limit",
        "concurrent connection limit",
        "rate limit",
        "too many requests",
    ):
        return context.error(
            ErrorCategory.PROVIDER_LIMIT,
            "Modulate credits or connection limits were reached. Wait briefly or check the Modulate plan.",
            fallback_code="4029",
        )
    if _is_audio_error(text, status, context.code) or _has(
        text,
        "1003",
        "unsupported audio_format",
        "unsupported format",
        "invalid sample_rate",
        "invalid num_channels",
        "100mb batch upload limit",
    ):
        return context.error(
            ErrorCategory.AUDIO_INVALID,
            "Modulate could not process this audio. Use a supported format and keep batch files at or below 100 MB.",
        )
    if _is_5xx(status) or _has(
        text,
        "internal server error",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
    ):
        return context.error(
            ErrorCategory.TRANSIENT_PROVIDER,
            "Modulate is temporarily unavailable. Please retry shortly.",
        )
    if _is_connection_error(text):
        return context.error(
            ErrorCategory.TRANSIENT_NETWORK,
            "Could not keep the Modulate connection open. Check your network and retry.",
        )
    return None


_PROVIDER_CLASSIFIERS = {
    "soniox": _classify_soniox,
    "azure": _classify_azure,
    "assemblyai": _classify_assemblyai,
    "gemini": _classify_gemini,
    "mistral": _classify_mistral,
    "smallest": _classify_smallest,
    "deepgram": _classify_deepgram,
    "openai": _classify_openai,
    "modulate": _classify_modulate,
}
