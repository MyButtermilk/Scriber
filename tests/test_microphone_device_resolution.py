import asyncio
import sys
import types

import pytest

import src.pipeline as pipeline
from src.audio_devices import get_default_input_device_index, normalize_device_name
from src.config import Config
from src.pipeline import _resolve_live_mic_capture_device, _resolve_mic_device, invalidate_mic_device_resolution_cache
from src.web_api import ScriberWebController

pytestmark = pytest.mark.usefixtures("controller_database")


@pytest.fixture(autouse=True)
def _disable_background_device_monitor(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")


def _install_fake_sounddevice(
    monkeypatch: pytest.MonkeyPatch,
    *,
    devices: list[dict[str, object]],
    hostapis: list[dict[str, object]],
    default_input: int = 0,
    default_hostapi: int | None = None,
    invalid_check_indices: set[int] | None = None,
) -> types.SimpleNamespace:
    module = types.SimpleNamespace()
    if default_hostapi is None and 0 <= default_input < len(devices):
        try:
            default_hostapi = int(devices[default_input].get("hostapi", 0))
        except TypeError, ValueError:
            default_hostapi = 0
    module.default = types.SimpleNamespace(device=(default_input, None), hostapi=default_hostapi)

    def query_hostapis():
        return hostapis

    def query_devices(device=None, kind=None):
        if device is None and kind is None:
            return devices
        if kind == "input":
            idx = default_input if device is None else int(device)
            if idx < 0 or idx >= len(devices):
                raise ValueError("invalid device index")
            dev = devices[idx]
            if int(dev.get("max_input_channels", 0) or 0) <= 0:
                raise ValueError("device has no input channels")
            return dev
        if device is None:
            return devices
        idx = int(device)
        if idx < 0 or idx >= len(devices):
            raise ValueError("invalid device index")
        return devices[idx]

    module.query_hostapis = query_hostapis
    module.query_devices = query_devices

    def check_input_settings(device=None, samplerate=None, channels=None, dtype=None):
        idx = default_input if device is None else int(device)
        if invalid_check_indices and idx in invalid_check_indices:
            raise ValueError("invalid sample rate")
        if idx < 0 or idx >= len(devices):
            raise ValueError("invalid device index")
        dev = devices[idx]
        max_input = int(dev.get("max_input_channels", 0) or 0)
        if max_input <= 0:
            raise ValueError("device has no input channels")
        ch = 1 if channels is None else int(channels)
        if ch <= 0 or ch > max_input:
            raise ValueError("invalid channel count")
        return None

    module.check_input_settings = check_input_settings
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    invalidate_mic_device_resolution_cache()
    return module


def test_normalize_device_name_ignores_hostapi_and_unstable_index():
    a = "Mikrofon (5- Dock Mic), Windows WASAPI"
    b = "Mikrofon (2- Dock Mic), MME"
    assert normalize_device_name(a) == normalize_device_name(b)


def test_normalize_device_name_matches_mic_wrapper_and_plain_name():
    a = "Mikrofon (5- Dock Mic), Windows WASAPI"
    b = "Dock Mic, MME"
    assert normalize_device_name(a) == normalize_device_name(b)


def test_get_default_input_device_index_supports_pair_like_default_device() -> None:
    class _PairLike:
        def __init__(self, input_idx: int, output_idx: int) -> None:
            self._values = (input_idx, output_idx)

        def __getitem__(self, index: int) -> int:
            return self._values[index]

    fake_sd = types.SimpleNamespace(default=types.SimpleNamespace(device=_PairLike(2, 7)))

    assert get_default_input_device_index(fake_sd) == 2


def test_resolve_mic_device_prefers_favorite_when_available(monkeypatch: pytest.MonkeyPatch):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
            {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Dock Mic, MME", raising=False)

    resolved = _resolve_mic_device("Built-in Mic, MME")

    assert resolved == "1"


def test_resolve_mic_device_matches_favorite_across_hostapi_suffix_change(monkeypatch: pytest.MonkeyPatch):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
            {"name": "Mikrofon (7- Dock Mic), Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Mikrofon (2- Dock Mic), MME", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "1"


def test_resolve_mic_device_prefers_active_hostapi_variant(monkeypatch: pytest.MonkeyPatch):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Dock Mic, MME", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "0"


def test_resolve_mic_device_falls_back_to_next_host_variant_on_invalid_sample_rate(
    monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Mikrofon (4- Insta360 Link), Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            {"name": "Mikrofon (4- Insta360 Link), MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
        invalid_check_indices={0},
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Mikrofon (4- Insta360 Link)", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "1"


def test_resolve_mic_device_skips_unavailable_favorite_and_uses_available_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
        invalid_check_indices={0},
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Dock Mic, Windows WASAPI", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "1"


def test_resolve_mic_device_uses_nondefault_when_system_default_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
        invalid_check_indices={0},
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "1"


def test_resolve_mic_device_fallback_ignores_soundmapper(monkeypatch: pytest.MonkeyPatch):
    _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Microsoft Soundmapper - Input", "max_input_channels": 2, "hostapi": 0},
            {"name": "Microphone Array (Realtek(R) Audio)", "max_input_channels": 4, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(Config, "FAVORITE_MIC", "", raising=False)

    resolved = _resolve_mic_device("default")

    assert resolved == "1"


def test_resolve_mic_device_uses_cache_for_repeated_resolution(monkeypatch: pytest.MonkeyPatch):
    query_count = 0
    module = _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
            {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}],
        default_input=0,
    )
    original_query_devices = module.query_devices

    def counting_query_devices(*args, **kwargs):
        nonlocal query_count
        query_count += 1
        return original_query_devices(*args, **kwargs)

    module.query_devices = counting_query_devices
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Dock Mic, MME", raising=False)

    assert _resolve_mic_device("default") == "1"
    first_query_count = query_count
    assert first_query_count > 0

    assert _resolve_mic_device("default") == "1"
    assert query_count == first_query_count


def test_resolve_mic_device_default_cache_survives_long_idle_interval(
    monkeypatch: pytest.MonkeyPatch,
):
    query_count = 0
    clock = [100.0]
    monkeypatch.delenv("SCRIBER_MIC_DEVICE_CACHE_TTL_SEC", raising=False)
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: clock[0])
    module = _install_fake_sounddevice(
        monkeypatch,
        devices=[
            {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
            {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
        ],
        hostapis=[{"name": "MME"}],
        default_input=0,
    )
    original_query_devices = module.query_devices

    def counting_query_devices(*args, **kwargs):
        nonlocal query_count
        query_count += 1
        return original_query_devices(*args, **kwargs)

    module.query_devices = counting_query_devices
    monkeypatch.setattr(Config, "FAVORITE_MIC", "Dock Mic, MME", raising=False)

    assert pipeline._mic_device_resolution_cache_ttl() == 3600.0
    assert _resolve_mic_device("default") == "1"
    first_query_count = query_count
    assert first_query_count > 0

    # A recording several minutes later must still use the event-invalidated
    # cache instead of re-enumerating PortAudio on the hotkey path.
    clock[0] += 300.0
    assert _resolve_mic_device("default") == "1"
    assert query_count == first_query_count


def test_live_mic_capture_device_reuses_valid_prewarm_route(monkeypatch):
    calls: list[dict] = []

    class Prewarm:
        def leased_capture_device_preference(self, **kwargs):
            calls.append(kwargs)
            return "9"

    monkeypatch.setattr(
        pipeline,
        "_resolve_mic_device",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a valid warm route must skip PortAudio resolution")
        ),
    )

    assert _resolve_live_mic_capture_device(Prewarm()) == ("9", True)
    assert calls == [
        {
            "sample_rate": int(Config.SAMPLE_RATE),
            "target_channels": int(Config.CHANNELS),
            "block_size": int(Config.MIC_BLOCK_SIZE),
        }
    ]


def test_live_mic_capture_device_falls_back_when_warm_route_is_unavailable(
    monkeypatch,
):
    class Prewarm:
        def leased_capture_device_preference(self, **_kwargs):
            return None

    monkeypatch.setattr(pipeline, "_resolve_mic_device", lambda device: f"fresh:{device}")
    monkeypatch.setattr(Config, "MIC_DEVICE", "Dock Mic", raising=False)

    assert _resolve_live_mic_capture_device(Prewarm()) == ("fresh:Dock Mic", False)


@pytest.mark.asyncio
async def test_microphones_snapshot_prefers_favorite_for_ui_when_available(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        monkeypatch.setattr(Config, "MIC_DEVICE", "Built-in Mic, MME", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "Mikrofon (2- Dock Mic), MME", raising=False)
        devices = [
            {"deviceId": "default", "label": "Default"},
            {"deviceId": "Built-in Mic, MME", "label": "Built-in Mic"},
            {"deviceId": "Mikrofon (7- Dock Mic), Windows WASAPI", "label": "Dock Mic"},
        ]
        monkeypatch.setattr(ctl, "list_microphones", lambda: devices)

        resolved = ctl.resolve_microphone_state(devices)
        snapshot = ctl.microphones_snapshot()

        assert resolved == {
            "resolvedMicDevice": "Mikrofon (7- Dock Mic), Windows WASAPI",
            "resolvedFavoriteMic": "Mikrofon (7- Dock Mic), Windows WASAPI",
            "favoriteMicAvailable": True,
        }
        assert snapshot == {"devices": devices, **resolved}
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_get_settings_exposes_effective_soniox_realtime_model(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        monkeypatch.setattr(Config, "SONIOX_RT_MODEL", "stt-rt-v5-effective", raising=False)
        monkeypatch.setattr(
            ctl,
            "list_microphones",
            lambda: [{"deviceId": "default", "label": "Default"}],
        )
        monkeypatch.setattr(ctl, "_schedule_settings_persist", lambda: None)

        settings = ctl.get_settings()
        updated = await ctl.update_settings({"sonioxRealtimeModel": "stt-rt-v3"})

        assert settings["sonioxRealtimeModel"] == "stt-rt-v5-effective"
        assert updated["sonioxRealtimeModel"] == "stt-rt-v5-effective"
        assert settings["transcriptionProviderModels"]["soniox-realtime"] == "stt-rt-v5-effective"
        assert updated["transcriptionProviderModels"]["soniox-realtime"] == "stt-rt-v5-effective"
        assert settings["transcriptionProviderModels"]["modulate-realtime"] == "velma-2-stt-streaming"
        assert Config.SONIOX_RT_MODEL == "stt-rt-v5-effective"
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_soniox_region_settings_are_validated_and_exposed(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        monkeypatch.setattr(Config, "SONIOX_REGION", "us", raising=False)
        monkeypatch.setenv("SCRIBER_SONIOX_REGION", "us")
        monkeypatch.setattr(
            ctl,
            "list_microphones",
            lambda: [{"deviceId": "default", "label": "Default"}],
        )
        monkeypatch.setattr(ctl, "_schedule_settings_persist", lambda: None)

        updated = await ctl.update_settings({"sonioxRegion": "eu"})

        assert updated["sonioxRegion"] == "eu"
        assert ctl.get_settings()["sonioxRegion"] == "eu"
        assert Config.SONIOX_REGION == "eu"

        with pytest.raises(ValueError, match="Invalid Soniox region"):
            await ctl.update_settings({"sonioxRegion": "jp"})
        assert Config.SONIOX_REGION == "eu"
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_microphones_snapshot_falls_back_to_first_available_when_favorite_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        monkeypatch.setattr(Config, "MIC_DEVICE", "Mikrofon (7- Dock Mic), Windows WASAPI", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "Mikrofon (7- Dock Mic), Windows WASAPI", raising=False)
        devices = [
            {"deviceId": "default", "label": "Default"},
            {"deviceId": "Built-in Mic, MME", "label": "Built-in Mic"},
        ]
        monkeypatch.setattr(ctl, "list_microphones", lambda: devices)

        snapshot = ctl.microphones_snapshot()

        assert snapshot["resolvedMicDevice"] == "Built-in Mic, MME"
        assert snapshot["resolvedFavoriteMic"] == ""
        assert snapshot["favoriteMicAvailable"] is False
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_resolve_microphone_state_supports_legacy_index_and_fallback_precedence(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Built-in Mic, MME", "max_input_channels": 1, "hostapi": 0},
                {"name": "Mikrofon (7- Dock Mic), Windows WASAPI", "max_input_channels": 1, "hostapi": 0},
            ],
            hostapis=[{"name": "Windows WASAPI"}],
            default_input=0,
        )
        devices = [
            {"deviceId": "default", "label": "Default"},
            {"deviceId": "Built-in Mic, MME", "label": "Built-in Mic"},
            {"deviceId": "Mikrofon (7- Dock Mic), Windows WASAPI", "label": "Dock Mic"},
        ]

        # Legacy numeric index resolves through sd.query_devices
        monkeypatch.setattr(Config, "MIC_DEVICE", "1", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "", raising=False)
        resolved = ctl.resolve_microphone_state(devices)
        assert resolved == {
            "resolvedMicDevice": "Mikrofon (7- Dock Mic), Windows WASAPI",
            "resolvedFavoriteMic": "",
            "favoriteMicAvailable": False,
        }

        # Selected available wins over first available when favorite is absent
        monkeypatch.setattr(Config, "MIC_DEVICE", "Mikrofon (7- Dock Mic), Windows WASAPI", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "Missing Mic", raising=False)
        resolved = ctl.resolve_microphone_state(devices)
        assert resolved == {
            "resolvedMicDevice": "Mikrofon (7- Dock Mic), Windows WASAPI",
            "resolvedFavoriteMic": "",
            "favoriteMicAvailable": False,
        }

        # Default fallback when only default device exists
        monkeypatch.setattr(Config, "MIC_DEVICE", "Missing Mic", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "Missing Favorite", raising=False)
        resolved = ctl.resolve_microphone_state([{"deviceId": "default", "label": "Default"}])
        assert resolved == {
            "resolvedMicDevice": "default",
            "resolvedFavoriteMic": "",
            "favoriteMicAvailable": False,
        }
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_get_and_put_settings_never_enumerate_microphones_or_acquire_device_lock(
    monkeypatch: pytest.MonkeyPatch,
):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from src.api.device_routes import register_device_routes
    from src.api.settings_routes import register_settings_routes

    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        monkeypatch.setattr(Config, "MIC_DEVICE", "2", raising=False)
        monkeypatch.setattr(Config, "FAVORITE_MIC", "Mikrofon (2- Dock Mic), MME", raising=False)
        monkeypatch.setattr(ctl, "_schedule_settings_persist", lambda: None)

        def fail_list_microphones():
            raise AssertionError("GET/PUT /api/settings must not call list_microphones()")

        def fail_device_guard_lock():
            raise AssertionError("GET/PUT /api/settings must not acquire get_device_guard_lock()")

        monkeypatch.setattr(ctl, "list_microphones", fail_list_microphones)
        monkeypatch.setattr("src.web_api_settings_transcripts.get_device_guard_lock", fail_device_guard_lock)
        _install_fake_sounddevice(
            monkeypatch,
            devices=[],
            hostapis=[{"name": "Windows WASAPI"}],
        )
        fake_sd = sys.modules["sounddevice"]
        monkeypatch.setattr(
            fake_sd,
            "query_devices",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call sd.query_devices")),
        )
        monkeypatch.setattr(
            fake_sd,
            "check_input_settings",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call sd.check_input_settings")),
        )

        app = web.Application()
        register_settings_routes(app, controller=ctl)
        register_device_routes(app, controller=ctl)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            get_resp = await client.get("/api/settings")
            assert get_resp.status == 200
            settings_data = await get_resp.json()
            assert settings_data["micDevice"] == "2"
            assert settings_data["favoriteMic"] == "Mikrofon (2- Dock Mic), MME"
            assert "favoriteMicAvailable" not in settings_data

            put_resp = await client.put("/api/settings", json={"autoSummarize": True})
            assert put_resp.status == 200
            updated_data = await put_resp.json()
            assert updated_data["autoSummarize"] is True
            assert updated_data["micDevice"] == "2"
            assert updated_data["favoriteMic"] == "Mikrofon (2- Dock Mic), MME"
        finally:
            await client.close()
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_dedupes_hostapi_variants(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
                {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Dock Mic, Windows WASAPI" in ids
        assert "Dock Mic, MME" not in ids
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_trusts_default_only_monitor_cache(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        ctl._device_monitor_enabled = True
        monkeypatch.setattr(
            ctl._device_monitor,
            "get_devices",
            lambda: [{"deviceId": "default", "label": "Default"}],
        )
        monkeypatch.setattr(
            "src.web_api.list_unique_input_microphones",
            lambda *_args, **_kwargs: pytest.fail("cached monitor result must avoid PortAudio enumeration"),
        )

        assert ctl.list_microphones() == [{"deviceId": "default", "label": "Default"}]
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_prefers_wasapi_even_if_default_points_to_mme(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
                {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Dock Mic, Windows WASAPI" in ids
        assert "Dock Mic, MME" not in ids
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_uses_single_hostapi_list(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
                {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
                {"name": "USB Mic, MME", "max_input_channels": 1, "hostapi": 0},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Dock Mic, Windows WASAPI" in ids
        assert "Dock Mic, MME" not in ids
        assert "USB Mic, MME" not in ids
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_prefers_directsound_over_mme_when_wasapi_unusable(
    monkeypatch: pytest.MonkeyPatch,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Mic Device, MME", "max_input_channels": 1, "hostapi": 0},
                {"name": "Mic Device, Windows DirectSound", "max_input_channels": 1, "hostapi": 1},
                {"name": "Mic Device, Windows WASAPI", "max_input_channels": 1, "hostapi": 2},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WASAPI"}],
            default_input=0,
            invalid_check_indices={2},
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Mic Device, Windows DirectSound" in ids
        assert "Mic Device, MME" not in ids
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_falls_back_when_only_mme_has_inputs(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Input ()", "max_input_channels": 1, "hostapi": 1},
                {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Input ()" not in ids
        assert "Dock Mic, MME" in ids
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_list_microphones_skips_unavailable_endpoints(monkeypatch: pytest.MonkeyPatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice(
            monkeypatch,
            devices=[
                {"name": "Microphone Array (Realtek) , MME", "max_input_channels": 1, "hostapi": 0},
                {"name": "Mikrofon (5- Insta360 Link), Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
            invalid_check_indices={1},
        )

        devices = ctl.list_microphones()
        ids = [d["deviceId"] for d in devices]

        assert "Microphone Array (Realtek) , MME" in ids
        assert "Mikrofon (5- Insta360 Link), Windows WASAPI" not in ids
    finally:
        ctl.shutdown()
