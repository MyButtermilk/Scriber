import pytest

from src.core.provider_circuit_breaker import ProviderCircuitBreaker
from src.runtime.provider_router import ProviderRouter


def test_provider_router_resets_on_success():
    primary = {"value": "soniox"}
    breaker = ProviderCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    router = ProviderRouter(
        default_provider_getter=lambda: primary["value"],
        fallbacks=["mistral_async"],
        breaker=breaker,
    )
    router.record_failure("soniox", "service unavailable")
    assert router.select() == "mistral_async"
    router.record_success("soniox")
    assert router.select() == "soniox"


def test_native_microphone_timeout_does_not_open_provider_circuit():
    breaker = ProviderCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    router = ProviderRouter(
        default_provider_getter=lambda: "azure_mai",
        fallbacks=["soniox"],
        breaker=breaker,
    )

    router.record_failure("azure_mai", RuntimeError("rustFirstLiveFrameTimeout"))

    assert router.select() == "azure_mai"


def test_local_recognition_never_falls_back_to_a_cloud_upload():
    router = ProviderRouter(
        default_provider_getter=lambda: "onnx_local",
        fallbacks=["soniox", "openai"],
        breaker=ProviderCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0),
    )
    assert router.candidates() == ["onnx_local"]
    assert router.select() == "onnx_local"
    router.record_failure("onnx_local", "service unavailable")
    with pytest.raises(RuntimeError, match="No STT provider"):
        router.select()
