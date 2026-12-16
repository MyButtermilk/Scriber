import json
import os
import zipfile
from contextlib import contextmanager

import pytest

from src.runtime import support_bundle
from src.runtime.log_clear_state import record_clear_state
from src.runtime.support_bundle import create_support_bundle, redact_mapping, redact_text


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-sharing contract")
@pytest.mark.parametrize("reader_name", ["support", "debug"])
def test_log_tail_readers_allow_rotation_and_read_the_open_generation(monkeypatch, tmp_path, reader_name):
    from src.runtime import debug_logs

    reader_module = support_bundle if reader_name == "support" else debug_logs
    active = tmp_path / "latest.log"
    archive = tmp_path / "latest.1.log"
    original = "retained generation with more bytes\n"
    # The production tail preserves bytes; avoid Windows text-mode newline
    # translation when constructing the exact generation being asserted.
    active.write_bytes(original.encode("utf-8"))
    open_reader = support_bundle.open_log_reader

    @contextmanager
    def rotate_while_reading(path):
        with open_reader(path) as handle:
            assert not os.get_inheritable(handle.fileno())
            # A plain Python open on Windows blocks this rename. The reader
            # must retain the old file while a new active generation is made.
            os.replace(active, archive)
            active.write_text("new\n", encoding="utf-8")
            yield handle

    monkeypatch.setattr(reader_module, "open_log_reader", rotate_while_reading)
    result = reader_module._read_tail(active)
    text = result if reader_name == "support" else result[0]
    assert text == original
    assert archive.read_text(encoding="utf-8") == original
    assert active.read_text(encoding="utf-8") == "new\n"


def test_redaction_helpers_hide_sensitive_values():
    assert "plain" in redact_text("mode=plain")
    pipe_name = r"\\.\pipe\scriber-shell-secret"
    escaped_pipe_name = pipe_name.replace("\\", "\\\\")
    endpoint_id = r"SWD\MMDEVAPI\{0.0.1.00000000}.{secret-capture-device}"
    escaped_endpoint_id = endpoint_id.replace("\\", "\\\\")
    groq_key = "gsk_" + "a" * 32
    celeris_key = "ck_" + "c" * 32
    google_key = "AIza" + "b" * 32
    backend_token = "local-backend-session-secret"
    redacted = redact_text(
        f"OPENAI_API_KEY=sk-abcdefghijklmnop Authorization: Bearer token-value "
        f"rawGroq={groq_key} rawCeleris={celeris_key} "
        f"url=https://example.test/v1?key={google_key}&access_token=query-token "
        f"backend=http://127.0.0.1:8765/api/runtime?scriberToken={backend_token} "
        f"pipe={pipe_name} escaped={escaped_pipe_name} "
        f"endpoint={endpoint_id} escapedEndpoint={escaped_endpoint_id}"
    )

    assert "sk-abcdefghijklmnop" not in redacted
    assert groq_key not in redacted
    assert celeris_key not in redacted
    assert google_key not in redacted
    assert backend_token not in redacted
    assert "query-token" not in redacted
    assert "token-value" not in redacted
    assert pipe_name not in redacted
    assert escaped_pipe_name not in redacted
    assert "scriber-shell-secret" not in redacted
    assert endpoint_id not in redacted
    assert escaped_endpoint_id not in redacted
    assert "SWD" not in redacted
    assert "secret-capture-device" not in redacted
    assert "[REDACTED]" in redacted
    assert "[REDACTED_PIPE]" in redacted
    assert "[REDACTED_ENDPOINT_ID]" in redacted

    windows_path = r"C:\Users\Alice\Documents\private-meeting.wav"
    escaped_windows_path = windows_path.replace("\\", "\\\\")
    windows_forward_path = "C:/Users/Alice/Documents/private-forward.wav"
    unc_path = r"\\server\users\Alice\private-unc.wav"
    unix_path = "/home/alice/Documents/private-meeting.wav"
    root_path = "/root/private-root.wav"
    runtime_path = "/run/user/1000/private-runtime.wav"
    opt_path = "/opt/scriber/private/Alice/meeting.wav"
    workspace_path = "/workspace/Alice/private-workspace.wav"
    windows_path_with_spaces = r"C:\Users\Alice\My Private Meeting.wav"
    unix_path_with_spaces = "/home/alice/My Private Meeting.wav"
    redacted_diagnostics = redact_text(
        f"path={windows_path} escaped={escaped_windows_path} "
        f"forward={windows_forward_path} unc={unc_path} "
        f"unix={unix_path} root={root_path} runtime={runtime_path} "
        f"opt={opt_path} workspace={workspace_path} "
        f"windowsSpaced={windows_path_with_spaces} pid=12345 "
        f"unixSpaced={unix_path_with_spaces} workerPid=67890 "
        "url=https://example.test/root/is-not-a-local-path "
        "processId: 98765"
    )
    assert "Alice" not in redacted_diagnostics
    assert "alice" not in redacted_diagnostics
    assert "private-meeting.wav" not in redacted_diagnostics
    assert "private-forward.wav" not in redacted_diagnostics
    assert "private-unc.wav" not in redacted_diagnostics
    assert "private-root.wav" not in redacted_diagnostics
    assert "private-runtime.wav" not in redacted_diagnostics
    assert "private-workspace.wav" not in redacted_diagnostics
    assert "Private Meeting.wav" not in redacted_diagnostics
    assert "https://example.test/root/is-not-a-local-path" in redacted_diagnostics
    assert "12345" not in redacted_diagnostics
    assert "67890" not in redacted_diagnostics
    assert "98765" not in redacted_diagnostics
    assert "[REDACTED_PATH]" in redacted_diagnostics
    assert "[REDACTED_PROCESS_ID]" in redacted_diagnostics

    mapping = redact_mapping(
        {
            "language": "en",
            "openaiApiKey": "secret-value",
            "pid": 12345,
            "workerPid": 23456,
            "shellPid": 34567,
            "workerpid": 45678,
            "rendererprocessid": 56789,
            "dataDir": windows_path,
            "nested": {"sessionToken": "token-value"},
            "pathTuple": (
                r"C:\Users\Alice\private-tuple.wav",
                "/opt/scriber/private/Alice/private-tuple.log",
            ),
        }
    )
    assert mapping["language"] == "en"
    assert mapping["openaiApiKey"] == "[REDACTED]"
    assert mapping["pid"] == "[REDACTED]"
    assert mapping["workerPid"] == "[REDACTED]"
    assert mapping["shellPid"] == "[REDACTED]"
    assert mapping["workerpid"] == "[REDACTED]"
    assert mapping["rendererprocessid"] == "[REDACTED]"
    assert mapping["dataDir"] == "[REDACTED]"
    assert mapping["nested"]["sessionToken"] == "[REDACTED]"
    assert mapping["pathTuple"] == ["[REDACTED_PATH]", "[REDACTED_PATH]"]


def test_redaction_helpers_hide_azure_speech_key_variants():
    assignment_secret = "azure-assignment-secret"
    json_secret = "azure-json-secret"
    bare_secret = "azure-bare-secret"

    redacted = redact_text(
        f'AZURE_MAI_SPEECH_KEY={assignment_secret} {{"azureSpeechKey":"{json_secret}"}} SPEECH_KEY: "{bare_secret}"'
    )

    assert assignment_secret not in redacted
    assert json_secret not in redacted
    assert bare_secret not in redacted
    assert redacted.count("[REDACTED]") == 3

    mapping = redact_mapping(
        {
            "AZURE_MAI_SPEECH_KEY": assignment_secret,
            "azureSpeechKey": json_secret,
            "language": "de",
        }
    )
    assert mapping["AZURE_MAI_SPEECH_KEY"] == "[REDACTED]"
    assert mapping["azureSpeechKey"] == "[REDACTED]"
    assert mapping["language"] == "de"


def test_redaction_handles_very_long_non_secret_token():
    raw = "x" * (support_bundle._MAX_SETTINGS_BYTES + 1)

    assert redact_text(raw) == raw


def test_support_bundle_limits_log_file_count(monkeypatch, tmp_path):
    data = tmp_path / "data"
    logs = data / "logs"
    repo = tmp_path / "repo"
    logs.mkdir(parents=True)
    repo.mkdir()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo)
    for index in range(support_bundle._MAX_LOG_FILES + 5):
        (logs / f"log-{index:03d}.log").write_text("entry\n", encoding="utf-8")

    bundle = create_support_bundle(
        runtime_info={"apiVersion": "1", "runtimeMode": "test"},
        app_state={"listening": False},
    )

    with zipfile.ZipFile(bundle) as zf:
        log_names = [name for name in zf.namelist() if name.startswith("logs/")]
    assert len(log_names) == support_bundle._MAX_LOG_FILES


def test_create_support_bundle_redacts_config_env_and_logs(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    repo_dir = tmp_path / "repo"
    logs_dir.mkdir(parents=True)
    repo_dir.mkdir()
    groq_key = "gsk_" + "b" * 32
    groq_log_key = "gsk_" + "c" * 32
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-abcdefghijklmnop")
    monkeypatch.setenv("GROQ_API_KEY", groq_key)
    monkeypatch.setenv("AZURE_MAI_SPEECH_KEY", "azure-process-secret")
    monkeypatch.setenv("MODEL_API_KEY", "meta-process-secret")
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "session-secret-value")
    shell_pipe = r"\\.\pipe\scriber-shell-bundle"
    raw_endpoint_id = r"SWD\MMDEVAPI\{0.0.1.00000000}.{support-bundle-capture}"
    monkeypatch.setenv("SCRIBER_SHELL_IPC_PIPE", shell_pipe)
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo_dir)

    (data_dir / "settings.json").write_text(
        '{"language":"en","apiKeys":{"openaiApiKey":"settings-secret-value","groq":"settings-groq-secret"}}',
        encoding="utf-8",
    )
    (data_dir / ".env").write_text(
        f"SONIOX_API_KEY=env-secret-value\nGROQ_API_KEY={groq_key}\n"
        f"AZURE_MAI_SPEECH_KEY=azure-env-secret\nMODEL_API_KEY=meta-env-secret\nSCRIBER_MODE=toggle\n"
        f"SCRIBER_SHELL_IPC_PIPE={shell_pipe}\n",
        encoding="utf-8",
    )
    (logs_dir / "latest.log").write_text(
        f"\x00\x00OPENAI_API_KEY=log-secret-value Authorization: Bearer bearer-secret "
        f"AZURE_MAI_SPEECH_KEY=azure-log-secret raw_groq={groq_log_key} "
        f"pipe={shell_pipe} endpoint={raw_endpoint_id} "
        r"unc=\\server\users\Alice\private-unc.wav "
        "root=/root/private-root.wav\n",
        encoding="utf-8",
    )

    bundle = create_support_bundle(
        runtime_info={
            "apiVersion": "1",
            "runtimeMode": "tauri-supervised",
            "launchKind": "sidecar",
            "pid": 123,
            "dataDir": str(data_dir),
        },
        app_state={
            "listening": False,
            "status": "Stopped",
            "recordingState": "idle",
            "transcribing": False,
            "current": {"content": "private transcript text"},
        },
    )

    assert bundle.is_file()
    with zipfile.ZipFile(bundle) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "runtime.json" in names
        assert "state.redacted.json" in names
        assert "environment.redacted.json" in names
        assert "config/settings.redacted.json" in names
        assert "config/env.redacted.txt" in names
        assert "logs/latest.log" in names

        combined = "\n".join(zf.read(name).decode("utf-8", errors="replace") for name in names)

    assert "settings-secret-value" not in combined
    assert "settings-groq-secret" not in combined
    assert "env-secret-value" not in combined
    assert "log-secret-value" not in combined
    assert "azure-process-secret" not in combined
    assert "azure-env-secret" not in combined
    assert "azure-log-secret" not in combined
    assert "meta-process-secret" not in combined
    assert "meta-env-secret" not in combined
    assert groq_key not in combined
    assert groq_log_key not in combined
    assert "session-secret-value" not in combined
    assert "sk-abcdefghijklmnop" not in combined
    assert "bearer-secret" not in combined
    assert shell_pipe not in combined
    assert "scriber-shell-bundle" not in combined
    assert raw_endpoint_id not in combined
    assert "support-bundle-capture" not in combined
    assert "private-unc.wav" not in combined
    assert "private-root.wav" not in combined
    assert "private transcript text" not in combined
    assert "\x00" not in combined
    assert "[REDACTED]" in combined
    assert "[REDACTED_PIPE]" in combined
    assert "[REDACTED_ENDPOINT_ID]" in combined


def test_support_bundle_does_not_load_oversized_settings_as_json(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    repo_dir = tmp_path / "repo"
    data_dir.mkdir()
    repo_dir.mkdir()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo_dir)
    (data_dir / "settings.json").write_text(
        "x" * (support_bundle._MAX_SETTINGS_BYTES + 1),
        encoding="utf-8",
    )

    bundle = create_support_bundle(runtime_info={}, app_state={})

    with zipfile.ZipFile(bundle) as zf:
        assert "config/settings.redacted.txt" in zf.namelist()
        assert len(zf.read("config/settings.redacted.txt")) < support_bundle._MAX_SETTINGS_BYTES


def test_support_bundle_includes_redacted_audio_diagnostics(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    repo_dir = tmp_path / "repo"
    logs_dir.mkdir(parents=True)
    repo_dir.mkdir()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo_dir)

    bundle = create_support_bundle(
        runtime_info={
            "apiVersion": "1",
            "runtimeMode": "tauri-supervised",
            "launchKind": "sidecar",
            "pid": 123,
        },
        app_state={"recordingState": "idle"},
        audio_diagnostics={
            "apiVersion": "1",
            "watchdog": {
                "enabled": True,
                "lastWarning": {
                    "message": "Live microphone watchdog could not verify active capture",
                    "recordedAt": "2026-06-11T12:00:00Z",
                    "recordedAtUptimeSeconds": 42.5,
                    "diagnostics": {
                        "engine": "rust-wasapi",
                        "frameSource": "rust-frame-pipe",
                        "lastHealthFailureReason": "staleCallbacks",
                        "healthRestartThrottleCount": 1,
                        "lastHealthRestartThrottledReason": "watchdog:staleCallbacks",
                        "sessionToken": "watchdog-secret-token",
                    },
                },
            },
            "textInjection": {
                "method": "tauri",
                "shellIpc": {
                    "available": True,
                    "lastCommand": "injectText",
                    "lastSuccess": False,
                    "lastErrorCode": "missingPasteMarker",
                    "lastFallbackReason": "missing paste marker",
                    "lastResponse": {
                        "success": False,
                        "errorCode": "missingPasteMarker",
                        "fallbackReason": "missing paste marker",
                        "payload": {
                            "method": "tauri",
                            "preDelayMode": "auto",
                            "requestedPreDelayMs": 80.0,
                            "deadlineMs": 2000.0,
                            "markers": ["clipboard_set"],
                            "foregroundBefore": {
                                "available": True,
                                "titleHash": "title-hash",
                            },
                            "timingsMs": {"clipboardSet": 2.0},
                        },
                    },
                },
            },
            "microphone": {
                "nativeDeviceEvents": {
                    "source": "tauri",
                    "monitorKind": "wasapi-imm-notification",
                    "available": True,
                    "running": True,
                    "registered": True,
                    "comInitialized": True,
                    "callbackAlive": True,
                    "eventCount": 1,
                    "ignoredRenderCount": 0,
                    "debouncedEventCount": 0,
                    "lastEvent": {
                        "eventKind": "default_device_changed",
                        "flow": "capture",
                        "endpointId": "raw-native-endpoint-id",
                        "endpointIdHash": "event-hash",
                    },
                },
                "rustAudioFallbackCircuit": {
                    "available": True,
                    "open": True,
                    "reason": "pipeClosed",
                    "remainingSeconds": 12.5,
                    "cooldownSeconds": 60.0,
                    "sessionToken": "circuit-secret-token",
                },
                "prewarm": {
                    "engine": "rust-wasapi",
                    "active": True,
                    "prewarmId": "raw-prewarm-id",
                    "prewarmIdHash": "prewarm-hash",
                    "lastActiveCaptureResumeGapMs": 12.0,
                    "lastActiveCaptureStopToReadyMs": 18.0,
                    "maxActiveCaptureStopToReadyMs": 18.0,
                    "lastStatus": {
                        "active": True,
                        "prewarm_id": "raw-prewarm-id-2",
                        "prewarmIdHash": "status-hash",
                    },
                    "recentEvents": [
                        {
                            "event": "started",
                            "reason": "start",
                            "prewarmId": "raw-prewarm-id-3",
                            "prewarmIdHash": "event-hash",
                        }
                    ],
                },
                "activeCapture": {
                    "engine": "python",
                    "requestedEngine": "rust-wasapi",
                    "frameSource": "sounddevice",
                    "engineFallbackReason": "rustWasapiUnavailable",
                    "nativeEndpointIdHash": "abc123",
                    "sampleRate": 16000,
                    "targetChannels": 1,
                    "captureChannels": 2,
                    "blockSize": 512,
                    "prebufferMs": 400,
                    "droppedFrameCount": 3,
                    "lastCallbackAgoSeconds": 0.42,
                    "restartCount": 1,
                    "sessionToken": "audio-secret-token",
                },
            },
        },
    )

    with zipfile.ZipFile(bundle) as zf:
        names = set(zf.namelist())
        payload = json.loads(zf.read("audio-diagnostics.redacted.json"))
        combined = "\n".join(zf.read(name).decode("utf-8", errors="replace") for name in names)

    active = payload["microphone"]["activeCapture"]
    native_events = payload["microphone"]["nativeDeviceEvents"]
    circuit = payload["microphone"]["rustAudioFallbackCircuit"]
    prewarm = payload["microphone"]["prewarm"]
    watchdog = payload["watchdog"]["lastWarning"]
    shell_ipc = payload["textInjection"]["shellIpc"]
    assert "audio-diagnostics.redacted.json" in names
    assert active["engine"] == "python"
    assert active["requestedEngine"] == "rust-wasapi"
    assert active["frameSource"] == "sounddevice"
    assert active["nativeEndpointIdHash"] == "abc123"
    assert active["droppedFrameCount"] == 3
    assert active["sessionToken"] == "[REDACTED]"
    assert "audio-secret-token" not in combined
    assert watchdog["message"] == "Live microphone watchdog could not verify active capture"
    assert watchdog["diagnostics"]["lastHealthFailureReason"] == "staleCallbacks"
    assert watchdog["diagnostics"]["healthRestartThrottleCount"] == 1
    assert watchdog["diagnostics"]["sessionToken"] == "[REDACTED]"
    assert "watchdog-secret-token" not in combined
    assert circuit["open"] is True
    assert circuit["reason"] == "pipeClosed"
    assert circuit["sessionToken"] == "[REDACTED]"
    assert "circuit-secret-token" not in combined
    assert prewarm["active"] is True
    assert prewarm["prewarmId"] == "[REDACTED]"
    assert prewarm["prewarmIdHash"] == "prewarm-hash"
    assert prewarm["lastStatus"]["prewarm_id"] == "[REDACTED]"
    assert prewarm["recentEvents"][0]["prewarmId"] == "[REDACTED]"
    assert prewarm["lastActiveCaptureStopToReadyMs"] == 18.0
    assert "raw-prewarm-id" not in combined
    assert native_events["registered"] is True
    assert native_events["lastEvent"]["endpointId"] == "[REDACTED]"
    assert native_events["lastEvent"]["endpointIdHash"] == "event-hash"
    assert "raw-native-endpoint-id" not in combined
    assert shell_ipc["lastCommand"] == "injectText"
    assert shell_ipc["lastErrorCode"] == "missingPasteMarker"
    assert shell_ipc["lastResponse"]["payload"]["preDelayMode"] == "auto"
    assert shell_ipc["lastResponse"]["payload"]["requestedPreDelayMs"] == 80.0
    assert shell_ipc["lastResponse"]["payload"]["deadlineMs"] == 2000.0
    assert shell_ipc["lastResponse"]["payload"]["foregroundBefore"]["titleHash"] == "title-hash"


def test_support_bundle_includes_post_processing_diagnostics(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    repo_dir = tmp_path / "repo"
    logs_dir.mkdir(parents=True)
    repo_dir.mkdir()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo_dir)

    bundle = create_support_bundle(
        runtime_info={
            "apiVersion": "1",
            "runtimeMode": "tauri-supervised",
            "launchKind": "sidecar",
            "pid": 123,
        },
        app_state={"recordingState": "idle"},
        post_processing_diagnostics={
            "apiVersion": "1",
            "items": [
                {
                    "sessionIdPrefix": "abcdef12",
                    "model": "google/gemini-2.5-flash-lite:nitro",
                    "status": "failure",
                    "rawChars": 123,
                    "promptChars": 1800,
                    "error": "OPENAI_API_KEY=secret-value failed",
                }
            ],
        },
    )

    with zipfile.ZipFile(bundle) as zf:
        names = set(zf.namelist())
        payload = json.loads(zf.read("post-processing-diagnostics.redacted.json"))
        combined = "\n".join(zf.read(name).decode("utf-8", errors="replace") for name in names)

    assert "post-processing-diagnostics.redacted.json" in names
    assert payload["items"][0]["model"] == "google/gemini-2.5-flash-lite:nitro"
    assert payload["items"][0]["error"] == "OPENAI_API_KEY=[REDACTED] failed"
    assert "secret-value" not in combined


def test_support_bundle_respects_runtime_log_clear_marker(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    logs_dir = data_dir / "logs"
    repo_dir = tmp_path / "repo"
    logs_dir.mkdir(parents=True)
    repo_dir.mkdir()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data_dir))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo_dir)

    log_path = logs_dir / "latest.log"
    log_path.write_text("before-clear\n", encoding="utf-8")
    cleared, failed = record_clear_state([log_path])
    assert cleared == ["latest.log"]
    assert failed == []
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("after-clear\n")

    bundle = create_support_bundle(
        runtime_info={"apiVersion": "1", "runtimeMode": "tauri-supervised", "launchKind": "sidecar", "pid": 123},
        app_state={"recordingState": "idle"},
    )

    with zipfile.ZipFile(bundle) as zf:
        log_text = zf.read("logs/latest.log").decode("utf-8", errors="replace")

    assert "before-clear" not in log_text
    assert "after-clear" in log_text


def test_support_bundle_names_are_unique_and_retention_is_bounded(monkeypatch, tmp_path):
    output_dir = tmp_path / "bundles"
    monkeypatch.setattr(support_bundle, "_MAX_SUPPORT_BUNDLES", 3)
    bundles = [
        create_support_bundle(
            runtime_info={"apiVersion": "1"},
            app_state={"recordingState": "idle"},
            output_dir=output_dir,
        )
        for _ in range(5)
    ]

    assert len({path.name for path in bundles}) == 5
    assert bundles[-1].is_file()
    assert len(list(output_dir.glob("scriber-support-*.zip"))) == 3
    assert list(output_dir.glob("*.tmp")) == []


def test_support_bundle_does_not_follow_log_symlink_outside_root(monkeypatch, tmp_path):
    data = tmp_path / "data"
    logs = data / "logs"
    repo = tmp_path / "repo"
    logs.mkdir(parents=True)
    repo.mkdir()
    outside = tmp_path / "outside-secret.log"
    outside.write_text("outside secret\n", encoding="utf-8")
    try:
        (logs / "linked.log").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: repo)
    bundle = create_support_bundle(
        runtime_info={"apiVersion": "1"},
        app_state={"recordingState": "idle"},
    )

    with zipfile.ZipFile(bundle) as zf:
        assert "logs/linked.log" not in zf.namelist()


def test_support_jsonl_projects_decoded_loguru_records_and_preserves_native_crash_fields(tmp_path):
    correlation_id = "0123456789abcdef" * 2
    key = "sk-" + "a" * 12
    structured = tmp_path / "latest.structured.jsonl"
    record = {
        "record": {
            "message": f"File upload failed: {key}",
            "level": {"name": "ERROR"},
            "extra": {
                "trace_id": "tr_" + correlation_id,
                "job_id": "c" * 32,
                "event": "api.job.failed",
                "workflow": "file",
                "meta": {
                    "status": 413,
                    "episode_id": "a" * 32,
                    "subscription_id": "b" * 32,
                    "transcript": "private spoken words",
                    "response_body": "private provider reply",
                    "filename": "private-audio.wav",
                },
            },
        }
    }
    encoded = json.dumps(record).replace(key, "sk-" + "\\u0061" * 12)
    structured.write_text(encoded + '\n{"broken":"private partial record', encoding="utf-8")

    text = support_bundle._read_tail(structured)
    payload = json.loads(text)
    assert payload["message"] == "File upload failed: [REDACTED]"
    assert payload["context"]["correlationId"] == correlation_id
    assert payload["context"]["meta"] == {
        "status": 413,
        "episode_id": "a" * 32,
        "subscription_id": "b" * 32,
        "job_id": "c" * 32,
    }
    assert "private" not in text
    assert key not in text

    crash = tmp_path / "backend-crash-metadata.1.jsonl"
    exit_fields = {
        "timestampMs": 42,
        "event": "managed_backend_exit",
        "launchKind": "sidecar",
        "pidHash": "abc123",
        "status": 1,
    }
    crash.write_text(json.dumps({**exit_fields, "transcript": "private"}) + "\n", encoding="utf-8")
    assert json.loads(support_bundle._read_tail(crash)) == exit_fields


@pytest.mark.parametrize("filename", ["latest.structured.jsonl", "latest.structured.1.JSONL"])
def test_support_jsonl_projects_flat_and_malformed_records(tmp_path, filename):
    path = tmp_path / filename
    private = {"transcript": "PRIVATE_PROBE"}
    records = [
        {"message": "rotation", "meta": {"dropped_bytes": 17, **private}, "extra": private},
        {"record": {"message": private, "extra": {"component": private}}},
        {"record": [private], "text": "PRIVATE_PROBE"},
        {"message": "line\u2028break"},
    ]
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")

    text = support_bundle._read_tail(path)

    assert "PRIVATE_PROBE" not in text
    entries = [json.loads(line) for line in text.split("\n") if line]
    assert entries[0]["context"]["meta"] == {"dropped_bytes": 17}
    assert entries[-1]["message"] == "line\u2028break"


def test_support_zip_keeps_following_record_after_invalid_number_and_unicode(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: tmp_path / "repo")
    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / "latest.structured.jsonl"
    path.write_text(
        '{"value":' + "9" * 5000 + '}\n{"message":"bad \\ud800"}\n{"message":"next","transcript":"private"}\n',
        encoding="utf-8",
    )
    bundle = create_support_bundle(runtime_info={"apiVersion": "1"}, app_state={})
    with zipfile.ZipFile(bundle) as zf:
        text = zf.read("logs/latest.structured.jsonl").decode("utf-8")
    assert "private" not in text
    assert json.loads(text.splitlines()[-1])["message"] == "next"


def test_support_jsonl_tail_discards_partial_record_before_projection(tmp_path):
    path = tmp_path / "latest.structured.jsonl"
    first = json.dumps({"record": {"message": "old " + "x" * 400, "extra": {"transcript": "private"}}}) + "\n"
    final = json.dumps({"record": {"message": "recent complete event"}}) + "\n"
    path.write_text(first + final, encoding="utf-8")

    payload = support_bundle._read_tail(path, max_bytes=len(final) + 20)
    assert json.loads(payload)["message"] == "recent complete event"
    assert "private" not in payload


def test_support_bundle_preserves_clear_boundary_after_rotation(monkeypatch, tmp_path):
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(data))
    monkeypatch.setattr(support_bundle, "repo_root", lambda: tmp_path / "repo")
    current = logs / "tauri-backend.log"
    current.write_text("cleared generation\n", encoding="utf-8")
    record_clear_state([current])
    with current.open("a", encoding="utf-8") as handle:
        handle.write("after clear\n")
    current.rename(logs / "tauri-backend.1.log")
    current.write_text("new active generation\n", encoding="utf-8")

    bundle = create_support_bundle(runtime_info={"apiVersion": "1"}, app_state={})
    with zipfile.ZipFile(bundle) as zf:
        archived = zf.read("logs/tauri-backend.1.log").decode("utf-8")
        active = zf.read("logs/tauri-backend.log").decode("utf-8")
    assert archived.splitlines() == ["after clear"]
    assert active.splitlines() == ["new active generation"]


def test_redact_text_fast_screen_matches_unscreened_patterns_on_all_secret_shapes():
    samples = [
        "ordinary diagnostic line with no sensitive material at all",
        '{"apiKey": "json-secret-value", "ok": true}',
        "Authorization: Bearer super-secret-bearer-token-12345",
        "Authorization: Token super-secret-token-value-12345",
        "api_key=my_secret_key_value",
        "token: abcdefgh12345678",
        "secret_key = 'quoted-secret-value'",
        "https://example.com/path?api_key=abc123&ok=1",
        "sk-abcdefghijklmnop1234",
        "gsk_abcdefghijklmnop1234567890",
        "ck_abcdefghijklmnop1234",
        "AIzaSyA1234567890abcdefghijklmnopq",
        r"\\.\pipe\scriber-shell-secret-123",
        r"SWD#MMDEVAPI#{0.0.1.00000000}.{12345678-1234-1234-1234-123456789abc}",
        r"C:\Users\Alice\Documents\private\recording.wav",
        "/Users/alice/Documents/recording.wav",
        "/home/alice/recordings/meeting.wav",
        r"\\fileserver\share\private-unc.wav",
        "backend_pid=42421 child_process_id: 9912",
        "null\x00byte with no secrets",
    ]

    def unscreened(value: str) -> str:
        redacted = str(value).replace("\x00", "")
        redacted = support_bundle._JSON_SECRET_RE.sub(r'\1"[REDACTED]"', redacted)
        redacted = support_bundle._ASSIGNMENT_SECRET_RE.sub(r"\1=[REDACTED]", redacted)
        redacted = support_bundle._BEARER_RE.sub("Bearer [REDACTED]", redacted)
        redacted = support_bundle._TOKEN_AUTH_RE.sub("Token [REDACTED]", redacted)
        redacted = support_bundle._OPENAI_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
        redacted = support_bundle._GROQ_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
        redacted = support_bundle._CELERIS_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
        redacted = support_bundle._GOOGLE_STYLE_SECRET_RE.sub("[REDACTED]", redacted)
        redacted = support_bundle._URL_SECRET_PARAM_RE.sub(r"\1[REDACTED]", redacted)
        redacted = support_bundle._SHELL_IPC_PIPE_RE.sub("[REDACTED_PIPE]", redacted)
        redacted = support_bundle._NATIVE_AUDIO_ENDPOINT_RE.sub("[REDACTED_ENDPOINT_ID]", redacted)
        redacted = support_bundle._WINDOWS_UNC_PATH_RE.sub("[REDACTED_PATH]", redacted)
        redacted = support_bundle._WINDOWS_ABSOLUTE_PATH_RE.sub("[REDACTED_PATH]", redacted)
        redacted = support_bundle._UNIX_ABSOLUTE_PATH_RE.sub("[REDACTED_PATH]", redacted)
        redacted = support_bundle._PROCESS_ID_ASSIGNMENT_RE.sub(r"\1[REDACTED_PROCESS_ID]", redacted)
        return redacted

    for sample in samples:
        assert support_bundle.redact_text(sample) == unscreened(sample), f"mismatch on: {sample!r}"
