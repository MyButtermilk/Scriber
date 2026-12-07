from src.core.error_taxonomy import ErrorCategory, classify_error_message, is_retryable, user_message_for_category


def test_classify_auth_invalid():
    assert classify_error_message("401 unauthorized: invalid api key") is ErrorCategory.AUTH_INVALID


def test_classify_provider_limit():
    assert classify_error_message("429 rate limit exceeded") is ErrorCategory.PROVIDER_LIMIT


def test_classify_network_timeout():
    assert classify_error_message("websocket timeout while connecting") is ErrorCategory.TRANSIENT_NETWORK


def test_classify_pipeline_stop_timeout_as_retryable_network_failure():
    category = classify_error_message("Transcription did not finish within 12 seconds.")

    assert category is ErrorCategory.TRANSIENT_NETWORK
    assert is_retryable(category) is True


def test_classify_aiohttp_cannot_connect_as_retryable_network_failure():
    category = classify_error_message("Cannot connect to host modulate-developer-apis.com:443 ssl:default")

    assert category is ErrorCategory.TRANSIENT_NETWORK
    assert is_retryable(category) is True


def test_classify_incomplete_youtube_download_as_retryable_network_failure():
    category = classify_error_message("Downloaded YouTube media is incomplete or corrupted")

    assert category is ErrorCategory.TRANSIENT_NETWORK
    assert is_retryable(category) is True


def test_classify_device_permission():
    assert classify_error_message("microphone access denied by OS") is ErrorCategory.DEVICE_PERMISSION


def test_native_microphone_start_errors_remain_local_through_pipeline_wrappers():
    for message in (
        "rustFirstLiveFrameTimeout",
        "Error processing frame: Microphone initialization failed: "
        "Rust audio capture did not deliver a first live frame in time",
    ):
        assert classify_error_message(message) is ErrorCategory.DEVICE_UNAVAILABLE


def test_retryable_categories():
    assert is_retryable(ErrorCategory.TRANSIENT_NETWORK) is True
    assert is_retryable(ErrorCategory.TRANSIENT_PROVIDER) is True
    assert is_retryable(ErrorCategory.AUTH_INVALID) is False


def test_user_message_exists_for_all_categories():
    for category in ErrorCategory:
        message = user_message_for_category(category)
        assert isinstance(message, str)
        assert message
