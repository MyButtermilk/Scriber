from __future__ import annotations

import hashlib
import logging
import re
import sys
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from importlib.util import find_spec
from typing import Any

from src.runtime.com_apartment import is_apartment_conflict, load_comtypes

_DEVICE_NAME_PREFIX_RE = re.compile(r"\((\d+)\s*-\s*", re.IGNORECASE)
_DEFAULT_SUFFIX_RE = re.compile(r"\s*\(default\)\s*$", re.IGNORECASE)
_HOST_API_SUFFIX_RE = re.compile(
    r"\s*,\s*(mme|windows\s+wasapi|wasapi|wdm-ks|directsound|asio)\s*$",
    re.IGNORECASE,
)
_MIC_WRAPPER_RE = re.compile(
    r"^(mikrofon|microphone|microfono|microfone|mikrofoon)\s*\((.+)\)$",
    re.IGNORECASE,
)
_MULTISPACE_RE = re.compile(r"\s+")

_EXCLUDE_PATTERNS = (
    "soundmapper",
    "stereo mix",
    "stereomix",
    "what u hear",
    "loopback",
    "primary sound",
    "sound capture driver",
    "soundaufnahmetreiber",
)
_OUTPUT_HINTS = ("output", "speaker", "lautsprecher", "headphone")
_GENERIC_INPUT_RE = re.compile(r"^\s*input\s*\(\s*\)\s*$", re.IGNORECASE)
_LOGGER = logging.getLogger(__name__)


def sounddevice_available() -> bool:
    """Probe availability without initializing CFFI or PortAudio during startup."""
    try:
        return find_spec("sounddevice") is not None
    except Exception:
        # Some frozen importers can load modules without providing a spec.
        return True


@dataclass(frozen=True)
class MicrophoneEntry:
    index: int
    name: str
    normalized_name: str
    hostapi_index: int | None
    is_default: bool


@dataclass(frozen=True)
class NativeEndpointEntry:
    endpoint_id_hash: str
    friendly_name: str
    normalized_name: str
    flow: str
    is_default: bool = False


@dataclass(frozen=True)
class InputEndpointMapping:
    portaudio_index: int
    portaudio_name: str
    normalized_name: str
    hostapi_index: int | None
    is_default: bool
    favorite_mic_label: str
    favorite_mic_normalized: str
    native_endpoint_id_hash: str | None
    native_default_input_endpoint_id_hash: str | None
    match_confidence: str
    match_reason: str

    def to_diagnostic_dict(self) -> dict[str, Any]:
        return {
            "portAudioIndex": self.portaudio_index,
            "portAudioName": self.portaudio_name,
            "normalizedName": self.normalized_name,
            "hostapiIndex": self.hostapi_index,
            "isDefault": self.is_default,
            "favoriteMicLabel": self.favorite_mic_label,
            "favoriteMicNormalized": self.favorite_mic_normalized,
            "nativeEndpointIdHash": self.native_endpoint_id_hash,
            "nativeDefaultInputEndpointIdHash": self.native_default_input_endpoint_id_hash,
            "matchConfidence": self.match_confidence,
            "matchReason": self.match_reason,
        }


def normalize_device_name(name: str) -> str:
    """Normalize input-device names for stable matching across reconnects."""
    if not name:
        return ""
    normalized = str(name).strip()
    normalized = _DEFAULT_SUFFIX_RE.sub("", normalized).strip()
    normalized = _HOST_API_SUFFIX_RE.sub("", normalized).strip()
    normalized = _DEVICE_NAME_PREFIX_RE.sub("(", normalized).strip()
    wrapper_match = _MIC_WRAPPER_RE.match(normalized)
    if wrapper_match:
        normalized = wrapper_match.group(2).strip()
    normalized = _MULTISPACE_RE.sub(" ", normalized)
    return normalized.lower()


def hash_native_endpoint_id(endpoint_id: str) -> str:
    """Return a stable, redacted identifier for a native audio endpoint ID."""
    raw = str(endpoint_id or "")
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def normalize_endpoint_flow(flow: Any) -> str:
    raw = str(flow or "").strip().lower()
    if raw in {"0", "render", "output", "speaker", "speakers"}:
        return "render"
    if raw in {"1", "capture", "input", "microphone", "mic"}:
        return "capture"
    if raw in {"2", "all"}:
        return "all"
    return "unknown"


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _is_input_device(device: Mapping[str, Any]) -> bool:
    channels = _to_int(device.get("max_input_channels", 0))
    return bool(channels and channels > 0)


def is_input_device_compatible(
    sd: Any,
    *,
    device_index: int,
    device_info: Mapping[str, Any] | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
) -> bool:
    """Return True when an input endpoint can be opened with current settings."""
    info = device_info
    if info is None:
        try:
            info = sd.query_devices(device=device_index)
        except Exception:
            return False

    if not info:
        return False

    max_channels = _to_int(info.get("max_input_channels", 0)) or 0
    if max_channels <= 0:
        return False

    check_input_settings = getattr(sd, "check_input_settings", None)
    if not callable(check_input_settings):
        return True

    wanted_channels = max(1, int(channels or 1))
    wanted_channels = min(wanted_channels, max_channels)
    wanted_rate = max(8000, int(sample_rate or 16000))

    try:
        check_input_settings(
            device=device_index,
            samplerate=wanted_rate,
            channels=wanted_channels,
            dtype="int16",
        )
    except Exception:
        return False
    return True


def _looks_virtual_or_output(name: str) -> bool:
    if _GENERIC_INPUT_RE.match(name):
        return True
    lowered = name.lower()
    if any(pattern in lowered for pattern in _EXCLUDE_PATTERNS):
        return True
    return any(pattern in lowered for pattern in _OUTPUT_HINTS)


def get_default_input_device_index(sd: Any) -> int | None:
    """Return the current default input index from sounddevice, when available."""
    try:
        default = sd.default.device
        if not isinstance(default, (int, float, str)):
            try:
                default = default[0]
            except Exception:
                default = None
        if default is None:
            return None
        idx = int(default)
    except Exception:
        return None
    return idx if idx >= 0 else None


class InputDeviceInventory:
    """One selection's PortAudio snapshot. Never cache indices across hotplug."""

    def __init__(
        self,
        sd: Any,
        devices: list[Mapping[str, Any]] | None = None,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> None:
        self.sd = sd
        self.sample_rate = max(8000, int(sample_rate or 16000))
        self.channels = max(1, int(channels or 1))
        self._compatible: dict[int, bool] = {}
        if devices is None:
            try:
                devices = list(sd.query_devices())
            except Exception:
                devices = []
        self.devices = devices
        default = self.default_index = get_default_input_device_index(sd)
        self.default_host = None
        default_name = ""
        if default is not None and default < len(devices):
            self.default_host = _to_int(devices[default].get("hostapi"))
            default_name = normalize_device_name(str(devices[default].get("name", "")))

        self.inputs: list[MicrophoneEntry] = []
        for index, device in enumerate(devices):
            if not _is_input_device(device):
                continue
            name = str(device.get("name", f"Device {index}")).strip()
            normalized = normalize_device_name(name)
            self.inputs.append(
                MicrophoneEntry(
                    index,
                    name,
                    normalized,
                    _to_int(device.get("hostapi")),
                    index == default or bool(default_name and normalized == default_name),
                )
            )

    def compatible(self, index: int) -> bool:
        if index not in self._compatible:
            info = self.devices[index] if 0 <= index < len(self.devices) else None
            self._compatible[index] = is_input_device_compatible(
                self.sd, device_index=index, device_info=info, sample_rate=self.sample_rate, channels=self.channels
            )
        return self._compatible[index]

    @cached_property
    def visible_inputs(self) -> list[MicrophoneEntry]:
        return [entry for entry in self.inputs if entry.normalized_name and not _looks_virtual_or_output(entry.name)]

    @cached_property
    def host_priorities(self) -> list[int]:
        try:
            hosts = list(self.sd.query_hostapis())
        except Exception:
            hosts = []
        mme = wasapi = directsound = None
        for index, host in enumerate(hosts):
            name = str(host.get("name", ""))
            if name == "MME":
                mme = index
            elif "WASAPI" in name:
                wasapi = index
            elif "DirectSound" in name:
                directsound = index

        # Prefer verified shared APIs, then the active default and legacy hosts.
        windows_hosts = (wasapi, directsound, mme)
        priorities: list[int | None] = []
        if sys.platform.startswith("win"):
            for host_index in windows_hosts:
                if host_index is not None and any(
                    entry.hostapi_index == host_index and self.compatible(entry.index) for entry in self.visible_inputs
                ):
                    priorities.append(host_index)
        priorities.extend((self.default_host, _to_int(getattr(getattr(self.sd, "default", None), "hostapi", None))))
        priorities.extend(windows_hosts)
        priorities.extend(range(len(hosts)))
        priorities.extend(_to_int(device.get("hostapi")) for device in self.devices)
        return list(dict.fromkeys(host for host in priorities if host is not None and host >= 0))

    @cached_property
    def ranked_inputs(self) -> list[MicrophoneEntry]:
        return sorted(self.inputs, key=lambda entry: rank_hostapi(entry.hostapi_index, self.host_priorities))

    def primary_host(self) -> int | None:
        return next(
            (
                entry.hostapi_index
                for entry in self.ranked_inputs
                if entry.hostapi_index is not None and self.compatible(entry.index)
            ),
            None,
        )

    def microphones(self, *, monitoring: bool = False) -> list[MicrophoneEntry]:
        """Monitor the default host passively. Check formats for actual selection."""
        if monitoring:
            hosts = {entry.hostapi_index for entry in self.visible_inputs if entry.hostapi_index is not None}
            primary = self.default_host
            if primary not in hosts and hosts:
                primary = next((host for host in self.host_priorities if host in hosts), None)
        else:
            primary = self.primary_host()

        def collect(host: int | None) -> dict[str, MicrophoneEntry]:
            entries: dict[str, MicrophoneEntry] = {}
            for entry in self.visible_inputs:
                if host is not None and entry.hostapi_index != host:
                    continue
                if not monitoring and not self.compatible(entry.index):
                    continue
                # PortAudio indices are ascending. Only the exact default may
                # replace an earlier spelling of the same normalized name.
                if entry.normalized_name not in entries or (not monitoring and entry.index == self.default_index):
                    entries[entry.normalized_name] = entry
            return entries

        entries = collect(primary)
        if not entries and primary is not None:
            entries = collect(None)
        return sorted(entries.values(), key=lambda entry: entry.name.lower())


def get_input_hostapi_priorities(
    sd: Any,
    devices: list[Mapping[str, Any]] | None = None,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> list[int]:
    """Build the host API priority order for input devices."""
    return InputDeviceInventory(sd, devices, sample_rate=sample_rate, channels=channels).host_priorities


def get_primary_input_hostapi(
    sd: Any,
    devices: list[Mapping[str, Any]] | None = None,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> int | None:
    """Pick one active host API for microphone listing."""
    return InputDeviceInventory(sd, devices, sample_rate=sample_rate, channels=channels).primary_host()


def rank_hostapi(hostapi_idx: int | None, priorities: list[int]) -> int:
    if hostapi_idx is None:
        return len(priorities) + 1
    try:
        return priorities.index(hostapi_idx)
    except ValueError:
        return len(priorities)


def list_unique_input_microphones(
    sd: Any,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> list[MicrophoneEntry]:
    """List deduplicated input devices from one active host API."""
    return InputDeviceInventory(sd, sample_rate=sample_rate, channels=channels).microphones()


def normalize_native_endpoint_entry(raw: Mapping[str, Any]) -> NativeEndpointEntry | None:
    """Normalize a private native endpoint record without exposing raw endpoint IDs."""
    endpoint_id = str(
        raw.get("endpointId") or raw.get("endpoint_id") or raw.get("id") or raw.get("deviceId") or ""
    ).strip()
    endpoint_hash = str(
        raw.get("endpointIdHash") or raw.get("endpoint_id_hash") or hash_native_endpoint_id(endpoint_id) or ""
    ).strip()
    friendly_name = str(
        raw.get("friendlyName") or raw.get("friendly_name") or raw.get("name") or raw.get("label") or ""
    ).strip()
    flow = normalize_endpoint_flow(raw.get("flow") or raw.get("dataFlow") or raw.get("data_flow"))
    normalized_name = normalize_device_name(friendly_name)
    if not endpoint_hash or not normalized_name or _looks_virtual_or_output(friendly_name):
        return None
    return NativeEndpointEntry(
        endpoint_id_hash=endpoint_hash,
        friendly_name=friendly_name,
        normalized_name=normalized_name,
        flow=flow,
        is_default=bool(raw.get("isDefault") or raw.get("is_default")),
    )


def normalize_native_endpoint_inventory(
    native_endpoints: Sequence[Mapping[str, Any]] | None,
) -> list[NativeEndpointEntry]:
    entries: list[NativeEndpointEntry] = []
    for raw in native_endpoints or []:
        try:
            entry = normalize_native_endpoint_entry(raw)
        except Exception:
            entry = None
        if entry is None:
            continue
        if entry.flow == "render":
            continue
        entries.append(entry)
    return entries


def _read_object_field(obj: Any, *names: str) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj.get(name)
        return None

    for name in names:
        if not hasattr(obj, name):
            continue
        try:
            value = getattr(obj, name)
        except Exception:
            continue
        if callable(value):
            try:
                return value()
            except TypeError:
                continue
            except Exception:
                continue
        return value
    return None


def _native_device_id(device: Any) -> str:
    value = _read_object_field(
        device,
        "endpointId",
        "endpoint_id",
        "id",
        "deviceId",
        "DeviceID",
        "device_id",
        "GetId",
    )
    return str(value or "").strip()


def _native_device_friendly_name(device: Any) -> str:
    value = _read_object_field(
        device,
        "friendlyName",
        "friendly_name",
        "FriendlyName",
        "name",
        "Name",
        "label",
        "Label",
    )
    return str(value or "").strip()


def _native_device_flow(device: Any, audio_utilities: Any | None = None) -> str:
    value = _read_object_field(device, "flow", "dataFlow", "data_flow", "DataFlow")
    if value is not None:
        return normalize_endpoint_flow(value)

    get_data_flow = getattr(audio_utilities, "GetEndpointDataFlow", None) if audio_utilities is not None else None
    if callable(get_data_flow):
        try:
            return normalize_endpoint_flow(get_data_flow(device, outputType=1))
        except Exception:
            pass
        try:
            return normalize_endpoint_flow(get_data_flow(device))
        except Exception:
            pass
    return "unknown"


def _native_endpoint_flow_from_id(endpoint_id: str) -> str:
    """Infer the Windows MMDevice flow without exposing the private endpoint ID."""

    normalized = str(endpoint_id or "").lower()
    if "{0.0.1." in normalized:
        return "capture"
    if "{0.0.0." in normalized:
        return "render"
    return "unknown"


def _native_device_is_active(device: Any) -> bool:
    """Treat missing state as legacy-compatible, but reject known inactive endpoints."""

    value = _read_object_field(device, "state", "State", "deviceState", "DeviceState")
    if value is None:
        return True
    normalized = str(value).strip().lower()
    return normalized in {"1", "active", "audiodevicestate.active"} or normalized.endswith(".active")


def collect_native_capture_endpoint_inventory(audio_utilities: Any | None = None) -> list[dict[str, Any]]:
    """Best-effort native capture endpoint inventory for private diagnostics.

    The function intentionally returns only friendly names, flow hints, and
    hashed endpoint IDs. It never returns raw IMMDevice IDs.
    """
    if audio_utilities is None:
        try:
            comtypes = load_comtypes()
            from pycaw.pycaw import AudioUtilities  # type: ignore
        except Exception:
            return []
        # COM belongs to a thread. Without this, only the thread that happened to
        # import comtypes first would see any endpoint.
        try:
            comtypes.CoInitialize()
        except OSError as exc:
            if not is_apartment_conflict(exc):
                return []
            # Another apartment type is active here, so COM is ready to use.
            return collect_native_capture_endpoint_inventory(AudioUtilities)
        try:
            return collect_native_capture_endpoint_inventory(AudioUtilities)
        finally:
            comtypes.CoUninitialize()

    get_all_devices = getattr(audio_utilities, "GetAllDevices", None)
    if not callable(get_all_devices):
        return []

    # PyCAW enumerates all property-store keys and emits one UserWarning for
    # every vendor-specific property that returns COMError. Those properties
    # are irrelevant to this best-effort inventory and can otherwise flood the
    # supervised backend log on every diagnostics refresh.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"COMError attempting to get property .*",
            category=UserWarning,
        )
        try:
            raw_devices = list(get_all_devices())
        except Exception:
            return []

    default_hash = ""
    get_microphone = getattr(audio_utilities, "GetMicrophone", None)
    if callable(get_microphone):
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"COMError attempting to get property .*",
                category=UserWarning,
            )
            try:
                default_hash = hash_native_endpoint_id(_native_device_id(get_microphone()))
            except Exception:
                default_hash = ""

    inventory: list[dict[str, Any]] = []
    for device in raw_devices:
        endpoint_id = _native_device_id(device)
        endpoint_hash = hash_native_endpoint_id(endpoint_id)
        friendly_name = _native_device_friendly_name(device)
        if not endpoint_hash or not friendly_name or not _native_device_is_active(device):
            continue
        flow = _native_device_flow(device, audio_utilities)
        if flow == "unknown":
            flow = _native_endpoint_flow_from_id(endpoint_id)
        if flow != "capture":
            continue
        inventory.append(
            {
                "endpointIdHash": endpoint_hash,
                "friendlyName": friendly_name,
                "flow": flow,
                "isDefault": bool(default_hash and endpoint_hash == default_hash),
            }
        )
    return inventory


def capture_endpoint_inventory(
    shell_call: Callable[..., Any] | None,
    fallback: Callable[[], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Prefer the shell's native inventory, falling back only when unavailable."""
    if shell_call is not None:
        try:
            response = shell_call("audioEndpointInventory", {}, timeout_seconds=2.0)
        except Exception:
            response = None
        if isinstance(response, dict) and response.get("success"):
            payload = response.get("payload")
            endpoints = payload.get("endpoints") if isinstance(payload, dict) else None
            if isinstance(endpoints, list):
                valid = [item for item in endpoints if isinstance(item, dict)]
                if valid:
                    return valid
    return fallback()


def match_native_endpoint_by_label(
    native_endpoints: Sequence[Mapping[str, Any]], label: str
) -> NativeEndpointEntry | None:
    normalized = normalize_device_name(label)
    return next(
        (item for item in normalize_native_endpoint_inventory(native_endpoints) if item.normalized_name == normalized),
        None,
    )


def match_input_endpoint(mappings: Sequence[InputEndpointMapping], device: str) -> InputEndpointMapping | None:
    """Never substitute the default microphone for an unresolved explicit device."""
    if device in {"", "default", "None"}:
        return next((item for item in mappings if item.is_default), None)
    try:
        index = int(device)
    except ValueError:
        normalized = normalize_device_name(device)
        return next(
            (
                item
                for item in mappings
                if item.portaudio_name == device or (normalized and item.normalized_name == normalized)
            ),
            None,
        )
    return next((item for item in mappings if item.portaudio_index == index), None)


def build_input_endpoint_mappings(
    sd: Any,
    *,
    favorite_name: str = "",
    native_endpoints: Sequence[Mapping[str, Any]] | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
    inventory: InputDeviceInventory | None = None,
) -> list[InputEndpointMapping]:
    """Build private PortAudio-to-native endpoint mappings for diagnostics.

    This does not change the public microphone API. It is intentionally based on
    normalized names and hashed native endpoint IDs so the Rust/WASAPI path can
    reason about candidates without persisting raw IMMDevice IDs.
    """
    inventory = inventory or InputDeviceInventory(sd, sample_rate=sample_rate, channels=channels)
    microphones = inventory.microphones()
    endpoints = normalize_native_endpoint_inventory(native_endpoints)
    favorite_label = str(favorite_name or "").strip()
    favorite_normalized = normalize_device_name(favorite_label)
    native_default_hash = next(
        (
            endpoint.endpoint_id_hash
            for endpoint in endpoints
            if endpoint.is_default and endpoint.flow in {"capture", "all", "unknown"}
        ),
        None,
    )

    by_normalized: dict[str, list[NativeEndpointEntry]] = {}
    for endpoint in endpoints:
        by_normalized.setdefault(endpoint.normalized_name, []).append(endpoint)

    mappings: list[InputEndpointMapping] = []
    for microphone in microphones:
        matched = min(
            by_normalized.get(microphone.normalized_name, ()),
            key=lambda endpoint: (
                endpoint.flow != "capture",
                endpoint.is_default != microphone.is_default,
                endpoint.friendly_name.lower(),
            ),
            default=None,
        )
        if matched is not None:
            confidence = "name"
            reason = "normalizedName"
        else:
            confidence = "none"
            reason = "nativeEndpointNotFound" if endpoints else "nativeInventoryUnavailable"

        mappings.append(
            InputEndpointMapping(
                portaudio_index=microphone.index,
                portaudio_name=microphone.name,
                normalized_name=microphone.normalized_name,
                hostapi_index=microphone.hostapi_index,
                is_default=microphone.is_default,
                favorite_mic_label=favorite_label,
                favorite_mic_normalized=favorite_normalized,
                native_endpoint_id_hash=matched.endpoint_id_hash if matched else None,
                native_default_input_endpoint_id_hash=native_default_hash,
                match_confidence=confidence,
                match_reason=reason,
            )
        )

    return mappings


def input_endpoint_mapping_diagnostics(
    sd: Any,
    *,
    favorite_name: str = "",
    native_endpoints: Sequence[Mapping[str, Any]] | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
) -> dict[str, Any]:
    mappings = build_input_endpoint_mappings(
        sd,
        favorite_name=favorite_name,
        native_endpoints=native_endpoints,
        sample_rate=sample_rate,
        channels=channels,
    )
    return {
        "available": True,
        "nativeInventoryAvailable": bool(native_endpoints),
        "favoriteMicLabel": str(favorite_name or "").strip(),
        "favoriteMicNormalized": normalize_device_name(str(favorite_name or "")),
        "mappings": [mapping.to_diagnostic_dict() for mapping in mappings],
    }


def resolve_input_microphone_device(
    sd: Any,
    *,
    device_name: str,
    favorite_name: str = "",
    sample_rate: int = 16000,
    channels: int = 1,
    logger: Any | None = None,
    inventory: InputDeviceInventory | None = None,
) -> str:
    """Resolve a saved microphone name to a current device index.

    Device names are stable across reconnects while PortAudio indices are not.
    This resolver is intentionally independent from the Pipecat pipeline so
    lightweight runtime helpers such as idle mic prewarming can use the same
    favorite/device fallback policy without importing the transcription stack.
    """
    inventory = inventory or InputDeviceInventory(sd, sample_rate=sample_rate, channels=channels)

    def log(level: str, message: str) -> None:
        write = getattr(logger, level, None)
        if callable(write):
            try:
                write(message)
            except Exception as exc:
                _LOGGER.debug("Microphone resolver logging failed: %s", type(exc).__name__)

    def find_device_by_name(target: str) -> str | None:
        target = target.strip()
        normalized = normalize_device_name(target)
        matched = False
        for entry in inventory.ranked_inputs:
            if entry.name != target and not (normalized and normalized == entry.normalized_name):
                continue
            matched = True
            if inventory.compatible(entry.index):
                if entry.name != target:
                    log("info", f"Matched microphone '{target}' to '{entry.name}' (normalized match)")
                return str(entry.index)
            max_channels = int(inventory.devices[entry.index]["max_input_channels"])
            log(
                "info",
                f"Microphone candidate '{entry.name}' (index {entry.index}) rejected at "
                f"{inventory.sample_rate} Hz/{min(inventory.channels, max_channels)} ch; trying next host variant",
            )
        if matched:
            log("warning", f"All matched variants for microphone '{target}' failed compatibility checks; skipping it")
        return None

    favorite = str(favorite_name or "").strip()
    if favorite and favorite != "default":
        favorite_idx = find_device_by_name(favorite)
        if favorite_idx:
            log("info", f"Using favorite microphone '{favorite}' (device index {favorite_idx})")
            return favorite_idx

    selected = str(device_name or "default")
    if selected not in ("default", "", "None"):
        try:
            index = int(selected)
        except ValueError:
            device_idx = find_device_by_name(selected)
            if device_idx:
                log("info", f"Resolved microphone '{selected}' to device index {device_idx}")
                return device_idx
            log("warning", f"Microphone '{selected}' not available; selecting fallback microphone")
        else:
            if index >= 0 and inventory.compatible(index):
                return str(index)
            log("warning", f"Legacy device index {selected} not valid; selecting fallback microphone")

    chosen: MicrophoneEntry | None
    curated = inventory.microphones()
    if curated:
        chosen = next((entry for entry in curated if entry.is_default), curated[0])
        if chosen.is_default:
            log("info", f"Using system default microphone '{chosen.name}' (device index {chosen.index})")
            return str(chosen.index)
    else:
        # Last resort for machines where only a virtual input is available.
        chosen = next((entry for entry in inventory.ranked_inputs if inventory.compatible(entry.index)), None)
        if chosen is None:
            log("warning", "No compatible microphone found; using unresolved system default")
            return "default"
    log("info", f"Falling back to available microphone '{chosen.name}' (device index {chosen.index})")
    return str(chosen.index)
