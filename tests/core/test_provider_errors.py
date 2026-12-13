import json

import pytest

from src.core.error_taxonomy import ErrorCategory
from src.core.provider_errors import (
    parse_provider_json_response,
    provider_transport_error,
    provider_user_error,
)


@pytest.mark.parametrize("provider", ["gladia_async", "openai_async", "deepgram_async", "speechmatics", "meta_stt"])
def test_explicit_provider_is_not_replaced_by_a_different_name_in_error_text(provider):
    failure = provider_user_error(provider, "API key is missing, consider Soniox instead")
    assert failure.provider == provider
    assert failure.code == "missing_api_key"
    assert "Soniox" not in failure.message


def test_transport_parses_the_response_document_once_and_hides_private_fields(monkeypatch):
    body = json.dumps({"error": {"code": "rate_limit_error", "message": "too many requests, private-dictation"}})
    loads = json.loads
    parsed = []

    def record(raw, *args, **kwargs):
        parsed.append(raw)
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", record)
    failure = provider_transport_error("openrouter_stt", "upload", status=429, response_body=body.encode())
    assert parsed.count(body) == 1
    assert failure.code == "rate_limit_error"
    assert failure.reason == "rate_limited"
    assert "private-dictation" not in repr(failure.diagnostic_metadata())


@pytest.mark.parametrize(
    ("provider", "message", "expected_code", "category"),
    [
        ("soniox", {"status": 401, "details": [{"StatusCode": 429}]}, "429", ErrorCategory.PROVIDER_LIMIT),
        ("assembly_ai", {"status": 401, "nested": {"status": 429}}, "401", ErrorCategory.AUTH_INVALID),
        (
            "Deepgram",
            {"type": "unknown", "items": [{"Err_Code": "DATA-0000"}]},
            "DATA-0000",
            ErrorCategory.AUDIO_INVALID,
        ),
        (
            "azure-mai",
            {"details": {"code": "ServiceUnavailable", "status": "503"}},
            "ServiceUnavailable",
            ErrorCategory.TRANSIENT_PROVIDER,
        ),
    ],
)
def test_nested_provider_fields_keep_priority(provider, message, expected_code, category):
    failure = provider_user_error(provider, json.dumps(message))
    assert failure.code == expected_code
    assert failure.category is category


def test_soniox_realtime_model_error_points_to_v5():
    info = provider_user_error(
        "soniox",
        '{"error_code": 400, "error_type": "model_not_available", "error_message": "Invalid model specified."}',
    )

    assert info.provider == "soniox"
    assert info.provider_label == "Soniox"
    assert info.category is ErrorCategory.CONFIG_INVALID
    assert info.code == "model_not_available"
    assert "stt-rt-v6" in info.message
    assert info.retryable is False


def test_soniox_async_model_error_points_to_async_v5():
    info = provider_user_error("soniox_async", "Soniox async error: model_not_available")

    assert info.category is ErrorCategory.CONFIG_INVALID
    assert "stt-async-v6" in info.message


def test_gemini_model_error_explains_dedicated_transcribe_contract():
    error = provider_transport_error(
        "gemini",
        "transcription",
        code="model_not_available",
        retryable=False,
    )

    info = provider_user_error(None, error)

    assert info.provider == "gemini"
    assert info.provider_label == "Gemini 3.5 Transcribe"
    assert info.category is ErrorCategory.CONFIG_INVALID
    assert info.code == "model_not_available"
    assert "gemini-3.5-transcribe" in info.message
    assert "SCRIBER_GEMINI_STT_MODEL" in info.message
    assert info.retryable is False


def test_azure_mai_service_unavailable_gets_provider_specific_message():
    info = provider_user_error(
        "azure_mai",
        "azure mai error: Azure MAI transcription failed (503): "
        "MAI service returned an error: ServiceUnavailable - no healthy upstream",
    )

    assert info.category is ErrorCategory.TRANSIENT_PROVIDER
    assert info.code == "ServiceUnavailable"
    assert info.title == "Microsoft MAI Transcribe error"
    assert "Microsoft MAI Transcribe is temporarily unavailable" in info.message
    assert info.retryable is True


@pytest.mark.parametrize(
    "error",
    [
        "Rust audio capture did not deliver a first live frame in time",
        "Microphone initialization failed: Rust audio capture did not deliver a first live frame in time",
        "Error processing frame: Microphone initialization failed: "
        "Rust audio capture did not deliver a first live frame in time",
        "rustFirstLiveFrameTimeout",
    ],
)
def test_native_microphone_start_timeout_is_not_attributed_to_selected_provider(error):
    info = provider_user_error("azure_mai", error)

    assert info.provider == "microphone"
    assert info.provider_label == "Microphone"
    assert info.title == "Microphone error"
    assert info.category is ErrorCategory.DEVICE_UNAVAILABLE
    assert info.code == "rustFirstLiveFrameTimeout"
    assert info.retryable is True
    assert "Microphone did not become ready in time" in info.message
    assert "Microsoft" not in info.message


@pytest.mark.parametrize(
    "message",
    [
        "Rust audio capture start failed: PRIVATE_DEVICE_IDENTIFIER",
        "Rust audio capture failed before first frame became live-ready: PRIVATE_DEVICE_IDENTIFIER",
        "Rust mic prewarm adoption could not be committed after native capture started",
    ],
)
def test_native_microphone_start_failure_exposes_only_safe_code_and_message(message):
    info = provider_user_error("soniox", RuntimeError(f"Microphone initialization failed: {message}"))

    assert info.provider == "microphone"
    assert info.title == "Microphone error"
    assert info.category is ErrorCategory.DEVICE_UNAVAILABLE
    assert info.code == "rustAudioCaptureStartFailed"
    assert "PRIVATE" not in repr(info)


def test_provider_response_mentioning_microphone_failure_is_still_provider_error():
    info = provider_user_error(
        "azure_mai",
        "Azure MAI rejected input: Rust audio capture did not deliver a first live frame in time",
    )

    assert info.provider == "azure_mai"
    assert info.title == "Microsoft MAI Transcribe error"


def test_mistral_rate_limit_is_provider_limit():
    info = provider_user_error(
        "mistral_async",
        '{"type": "rate_limit_error", "message": "Too many requests"}',
    )

    assert info.category is ErrorCategory.PROVIDER_LIMIT
    assert info.code == "rate_limit_error"
    assert "Mistral rate limit" in info.message
    assert info.retryable is True


def test_smallest_forbidden_explains_workspace_or_product_scope():
    info = provider_user_error("smallest", "403 Forbidden: key lacks permission for this resource")

    assert info.category is ErrorCategory.AUTH_INVALID
    assert info.code == "403"
    assert "workspace, product, or trial limit" in info.message


def test_deepgram_data_close_code_is_audio_error():
    info = provider_user_error("deepgram", "websocket closed 1008 DATA-0000 payload cannot be decoded as audio")

    assert info.category is ErrorCategory.AUDIO_INVALID
    assert info.code == "DATA-0000"
    assert "could not decode" in info.message


@pytest.mark.parametrize("provider", ["openai", "openai_async"])
def test_openai_quota_or_rate_limit_is_provider_limit(provider):
    info = provider_user_error(provider, "OpenAI RateLimitError: insufficient_quota 429")

    assert info.provider == provider
    assert info.category is ErrorCategory.PROVIDER_LIMIT
    assert info.code == "429"
    assert "OpenAI rate limit or quota reached" in info.message


@pytest.mark.parametrize(
    "error",
    [
        "Deepgram HTTP 402 ASR_PAYMENT_REQUIRED",
        provider_transport_error("deepgram_async", "transcription", status=402),
    ],
)
def test_deepgram_async_payment_required_preserves_service_and_disables_retry(error):
    info = provider_user_error("deepgram_async", error)
    assert info.provider == "deepgram_async"
    assert info.category is ErrorCategory.PROVIDER_LIMIT
    assert "Deepgram credits are exhausted" in info.message
    assert not info.retryable


@pytest.mark.parametrize(("override", "retryable"), [(None, True), (False, False)])
def test_deepgram_async_rate_limit_respects_transport_override(override, retryable):
    failure = provider_transport_error("deepgram_async", "transcription", status=429, retryable=override)
    info = provider_user_error("deepgram_async", failure)
    assert "Deepgram rate limit" in info.message
    assert info.retryable is retryable


def test_missing_api_key_is_provider_specific_configuration_error():
    info = provider_user_error("soniox", "Soniox API Key is missing.")

    assert info.category is ErrorCategory.CONFIG_INVALID
    assert info.code == "missing_api_key"
    assert info.message == "Soniox API key is missing. Add it in Settings."


def test_missing_api_key_uses_provider_specific_labels_for_async_and_optional_providers():
    cases = {
        "assemblyai": "AssemblyAI STT-3.7",
        "assemblyai_realtime": "AssemblyAI STT-3.7 Realtime",
        "mistral": "Mistral (Segmented)",
        "mistral_async": "Mistral (Async)",
        "smallest": "Smallest AI (Realtime)",
        "smallest_async": "Smallest AI (Async)",
        "elevenlabs": "ElevenLabs",
        "gladia": "Gladia (Streaming)",
    }

    for provider, label in cases.items():
        info = provider_user_error(provider, f"{label} API Key is missing.")

        assert info.provider == provider
        assert info.provider_label == label
        assert info.category is ErrorCategory.CONFIG_INVALID
        assert info.code == "missing_api_key"
        assert info.message == f"{label} API key is missing. Add it in Settings."
        assert info.retryable is False


def test_modulate_aiohttp_connect_failure_is_retryable_network_error():
    info = provider_user_error(
        "modulate",
        "modulate realtime error: Cannot connect to host modulate-developer-apis.com:443 ssl:default",
    )

    assert info.provider == "modulate"
    assert info.category is ErrorCategory.TRANSIENT_NETWORK
    assert "Modulate connection" in info.message
    assert info.code == ""
    assert info.retryable is True


def test_provider_transport_error_discards_private_response_body():
    private_marker = "private spoken words from the provider response"
    error = provider_transport_error(
        "openai",
        "transcription",
        status=429,
        response_body=(f'{{"error":{{"code":"rate_limit_error","message":"{private_marker}"}}}}'),
    )

    assert private_marker not in str(error)
    assert private_marker not in repr(error)
    assert error.status == 429
    assert error.code == "rate_limit_error"
    assert error.response_bytes

    info = provider_user_error(None, error)
    assert info.provider == "openai"
    assert info.category is ErrorCategory.PROVIDER_LIMIT
    assert info.code == "rate_limit_error"
    assert private_marker not in info.message


def test_provider_transport_error_rejects_unbounded_or_message_like_codes():
    private_marker = "private response sentence with spaces"
    error = provider_transport_error(
        "deepgram",
        "transcription",
        status=500,
        response_body=f'{{"code":"{private_marker}"}}',
    )

    assert error.code == ""
    assert private_marker not in str(error)


def test_provider_transport_error_rejects_private_identifier_shaped_codes():
    private_markers = (
        "patient_Alice_2026",
        "PRIVATE_TRANSCRIPT_91a5e7",
        "550e8400-e29b-41d4-a716-446655440000",
    )

    for marker in private_markers:
        error = provider_transport_error(
            "mistral",
            "transcription",
            status=500,
            response_body=f'{{"code":"{marker}"}}',
        )
        info = provider_user_error("mistral", error)

        assert error.code == ""
        assert marker not in str(error)
        assert marker not in info.code
        assert marker not in info.message


def test_provider_transport_error_derives_only_bounded_semantic_signals():
    cases = (
        (
            "mistral",
            404,
            '{"message":"model not found for PRIVATE_TRANSCRIPT"}',
            "model_not_available",
            ErrorCategory.CONFIG_INVALID,
        ),
        (
            "mistral",
            400,
            '{"message":"audio duration too long: PRIVATE_TRANSCRIPT"}',
            "audio_limit_exceeded",
            ErrorCategory.CONFIG_INVALID,
        ),
        (
            "gladia",
            403,
            '{"message":"quota exceeded for patient_Alice_2026"}',
            "quota_exceeded",
            ErrorCategory.AUTH_INVALID,
        ),
        (
            "gladia",
            400,
            '{"message":"unsupported audio format PRIVATE_TRANSCRIPT"}',
            "unsupported_audio",
            ErrorCategory.CONFIG_INVALID,
        ),
    )

    for provider, status, body, expected_code, expected_category in cases:
        error = provider_transport_error(
            provider,
            "transcription",
            status=status,
            response_body=body,
        )
        info = provider_user_error(provider, error)

        assert error.code == expected_code
        assert info.category is expected_category
        assert "PRIVATE_TRANSCRIPT" not in str(error)
        assert "patient_Alice_2026" not in str(error)


@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ('{"message":"private transcript says invalid api key"}', "authentication_error"),
        ('{"message":"quota exceeded in private transcript"}', "quota_exceeded"),
    ],
)
def test_http_500_status_wins_over_body_derived_signal(body, expected_code):
    error = provider_transport_error(
        "gladia",
        "transcription",
        status=500,
        response_body=body,
    )

    assert error.code == expected_code
    info = provider_user_error("gladia", error)
    assert info.category is ErrorCategory.TRANSIENT_PROVIDER
    assert info.code == expected_code
    assert info.retryable is True


@pytest.mark.parametrize(
    ("status", "body", "expected_category"),
    [
        (
            400,
            '{"message":"private transcript says invalid api key"}',
            ErrorCategory.CONFIG_INVALID,
        ),
        (
            404,
            '{"message":"quota exceeded in private transcript"}',
            ErrorCategory.CONFIG_INVALID,
        ),
        (
            409,
            '{"message":"unsupported audio in private transcript"}',
            ErrorCategory.CONFIG_INVALID,
        ),
        (
            413,
            '{"message":"invalid api key in private transcript"}',
            ErrorCategory.AUDIO_INVALID,
        ),
        (
            415,
            '{"message":"quota exceeded in private transcript"}',
            ErrorCategory.AUDIO_INVALID,
        ),
        (
            422,
            '{"message":"invalid api key in private transcript"}',
            ErrorCategory.AUDIO_INVALID,
        ),
    ],
)
def test_http_4xx_status_wins_over_body_derived_signal(
    status,
    body,
    expected_category,
):
    error = provider_transport_error(
        "mistral",
        "transcription",
        status=status,
        response_body=body,
    )

    info = provider_user_error("mistral", error)

    assert info.category is expected_category
    assert info.retryable is False


def test_provider_json_parser_drops_invalid_document_and_exception_context():
    private_marker = "PRIVATE_TRANSCRIPT_aa76"

    with pytest.raises(RuntimeError) as caught:
        parse_provider_json_response(
            "assemblyai",
            "upload_response",
            "{invalid " + private_marker,
        )

    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert not hasattr(caught.value, "doc")
    assert private_marker not in str(caught.value)
    assert private_marker not in repr(caught.value)


@pytest.mark.parametrize("status,code", [(413, "413"), (None, "audio_limit_exceeded")])
def test_openrouter_oversize_error_explains_remedy_without_retry(status, code):
    error = provider_transport_error(
        "openrouter_stt",
        "transcription",
        status=status,
        code=code,
        response_body="private transcript and credential",
    )
    info = provider_user_error("openrouter_stt", error)
    assert info.category is ErrorCategory.AUDIO_INVALID
    assert info.retryable is False
    assert "too large" in info.message
    assert "MP3" in info.message
    assert "splits long recordings automatically" in info.message
    assert "split the recording" not in info.message
    assert "private" not in info.message


@pytest.mark.parametrize(
    "response,expected_reason,upstream_code",
    [
        ("<html><h1>413 Request Entity Too Large</h1><p>private words</p></html>", "request_too_large", ""),
        ('{"error":{"code":413,"message":"Payload too large: private words"}}', "request_too_large", ""),
        (
            '{"error":{"code":502,"message":"Provider returned error","metadata":{"raw":"{\\"error\\":{\\"code\\":\\"ServiceUnavailable\\",\\"message\\":\\"Gateway timeout: private words\\"}}"}}}',
            "upstream_timeout",
            "ServiceUnavailable",
        ),
        ('{"error":{"code":400,"message":"No endpoints found for private words"}}', "model_unavailable", ""),
        ('{"error":{"code":500,"message":"private words","transcript":"payload too large"}}', "", ""),
        ("not json: private words", "", ""),
    ],
)
def test_provider_details_accept_router_json_html_and_nested_upstream_without_private_text(
    response, expected_reason, upstream_code
):
    error = provider_transport_error(
        "openrouter_stt", "transcription", status=502, response_body=response, request_bytes=1234
    )
    assert error.reason == expected_reason
    assert error.upstream_code == upstream_code
    assert error.diagnostic_metadata()["request_bytes"] == 1234
    assert error.diagnostic_metadata()["response_bytes"] == len(response.encode())
    assert "private words" not in str(error)
    assert "private words" not in repr(vars(error))
    assert "private words" not in provider_user_error(None, error).message


def test_router_upstream_timeout_has_actionable_message_and_keeps_http_status_authoritative():
    response = '{"error":{"code":502,"message":"Provider returned error","metadata":{"raw":"upstream timed out"}}}'
    error = provider_transport_error("openrouter_stt", "transcription", status=502, response_body=response)
    info = provider_user_error(None, error)
    assert info.category is ErrorCategory.TRANSIENT_PROVIDER
    assert "HTTP 502" in info.message
    assert "upstream transcription provider timed out" in info.message
    contradiction = provider_transport_error("openrouter_stt", "transcription", status=401, response_body=response)
    info = provider_user_error(None, contradiction)
    assert info.category is ErrorCategory.AUTH_INVALID
    assert "timed out" not in info.message


@pytest.mark.parametrize("message", ["Provider returned error", "quota exceeded", "rate limit reached"])
def test_openrouter_429_does_not_claim_insufficient_credits(message):
    error = provider_transport_error(
        "openrouter_stt",
        "transcription",
        status=429,
        response_body=json.dumps({"error": {"code": 429, "message": message}}),
    )
    info = provider_user_error("openrouter_stt", error)
    assert "temporarily rate limited" in info.message
    assert "credit" not in info.message.lower()
    assert info.retryable
    # Live Mic currently carries the safe message through its terminal frame.
    assert provider_user_error("openrouter_stt", RuntimeError(info.message)).message == info.message


@pytest.mark.parametrize("status", [402, 429])
def test_openrouter_explicit_credit_failure_is_not_retryable(status):
    error = provider_transport_error(
        "openrouter_stt",
        "transcription",
        status=status,
        response_body='{"error":{"message":"Insufficient credits"}}',
    )
    info = provider_user_error("openrouter_stt", error)
    assert "insufficient credits" in info.message
    assert not info.retryable
