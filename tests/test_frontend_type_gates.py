from __future__ import annotations

import json
import re
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]

_SOURCE_TOKEN_PATTERN = re.compile(
    r"""
    "(?:\\.|[^"\\])*"
    |'(?:\\.|[^'\\])*'
    |`(?:\\.|[^`\\])*`
    |[A-Za-z_$][A-Za-z0-9_$]*
    |\d(?:_?\d)*(?:\.\d+)?
    |===|!==|==|!=|=>|\?\?|\?\.|&&|\|\||<=|>=|\+\+|--|\+=|-=|\*=|/=|\*\*
    |[^\s]
    """,
    re.VERBOSE,
)


def source_token_sequence_position(source: str, expected: str) -> int:
    """Find an exact token sequence while ignoring formatting-only changes."""
    expected_tokens = _SOURCE_TOKEN_PATTERN.findall(expected)
    assert expected_tokens, "Expected source snippet must contain at least one token."

    pattern_parts: list[str] = []
    for index, token in enumerate(expected_tokens):
        if index:
            previous = expected_tokens[index - 1]
            pattern_parts.append(r"(?:\s*,)?\s*" if token in {")", "]", "}"} and previous != "," else r"\s*")
        escaped = re.escape(token)
        if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", token):
            escaped = rf"(?<![A-Za-z0-9_$]){escaped}(?![A-Za-z0-9_$])"
        elif re.fullmatch(r"\d(?:_?\d)*(?:\.\d+)?", token):
            escaped = rf"(?<![A-Za-z0-9_$.]){escaped}(?![A-Za-z0-9_$.])"
        pattern_parts.append(escaped)

    match = re.search("".join(pattern_parts), source, flags=re.DOTALL)
    assert match, f"Expected token sequence not found: {expected}"
    return match.start()


def assert_source_contains_tokens(source: str, expected: str) -> None:
    source_token_sequence_position(source, expected)


def _settings_sources() -> str:
    client = REPO_ROOT / "Frontend" / "client" / "src"
    files = [client / "pages" / "Settings.tsx", *sorted((client / "components" / "settings").glob("*.ts*"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def _meetings_sources() -> str:
    client = REPO_ROOT / "Frontend" / "client" / "src"
    files = [client / "pages" / "Meetings.tsx", *sorted((client / "components" / "meeting").glob("*.ts*"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_desktop_window_manifest_supports_custom_titlebar() -> None:
    config = json.loads((REPO_ROOT / "Frontend" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    window = config["app"]["windows"][0]
    assert window["decorations"] is False
    assert window["visible"] is False


def test_main_webview_reports_only_bounded_long_task_timings() -> None:
    main_source = (REPO_ROOT / "Frontend" / "client" / "src" / "main.tsx").read_text(encoding="utf-8")
    app_source = (REPO_ROOT / "Frontend" / "client" / "src" / "App.tsx").read_text(encoding="utf-8")
    performance_source = (REPO_ROOT / "Frontend" / "client" / "src" / "lib" / "frontend-performance.ts").read_text(
        encoding="utf-8"
    )

    assert "startFrontendLongTaskObserver()" in main_source
    assert "setFrontendPerformanceReportingEnabled(isOnline)" in app_source
    assert 'supportedEntryTypes.includes("longtask")' in performance_source
    assert "entry.duration <= LONG_TASK_THRESHOLD_MS" in performance_source
    assert "MAX_PENDING_ENTRIES = 64" in performance_source
    assert "MAX_RETRY_ATTEMPTS = 5" in performance_source
    assert "observerSupported = false" in performance_source
    assert 'apiUrl("/api/runtime/frontend-performance")' in performance_source
    assert "observer.takeRecords()" in performance_source
    assert "pendingHeartbeatSequence" in performance_source
    assert 'message.type !== "frontend_performance_flush"' in app_source
    assert "message.heartbeatSequence" in app_source
    for sensitive_field in ("attribution", "entry.name", "location.href", "document."):
        assert sensitive_field not in performance_source


def test_settings_put_commits_the_server_response_to_the_global_query_cache() -> None:
    root = REPO_ROOT / "Frontend" / "client" / "src"
    writer = (root / "lib" / "settings-writer.ts").read_text(encoding="utf-8")
    assert "await writer.update(patch)" in _settings_sources()
    assert "new WeakMap<QueryClient" in writer
    assert "tail.then(perform)" in writer
    assert "tail = next.then(" in writer
    assert "enqueue(() => send(patch, changesRoute))" in writer

    # A confirmed PUT and a reconciliation GET must both update the recorder
    # cache before subscribers see the new provider or cleanup state.
    send = writer[writer.index("async function send(") :]
    commit = source_token_sequence_position(send, "acceptSettings(changesRoute, saved)")
    assert send.index("saved = await fetchJsonWithTimeout") < commit < send.index("return saved;")
    check = writer[writer.index("async function checkRoute(") : writer.index("async function send(")]
    assert_source_contains_tokens(check, "acceptSettings(change, current, expect)")
    accept = writer[writer.index("function acceptSettings(") : writer.index("function checking(")]
    cache = source_token_sequence_position(accept, "remember(settings)")
    assert cache < source_token_sequence_position(accept, "publish(route)")
    assert cache < source_token_sequence_position(accept, 'setSpeech("ready", model)')
    remember = writer[writer.index("function remember(") : writer.index("function acceptSettings(")]
    write = remember.index('client.setQueryData(["/api/settings"], settings)')
    assert remember.index("client.cancelQueries(") < write < remember.index("invalidateSettingsBootstrap();")


def test_history_and_command_requests_are_abortable_and_deadlined() -> None:
    history_source = (
        REPO_ROOT / "Frontend" / "client" / "src" / "hooks" / "use-transcript-history-query.ts"
    ).read_text(encoding="utf-8")
    command_source = (REPO_ROOT / "Frontend" / "client" / "src" / "components" / "CommandPalette.tsx").read_text(
        encoding="utf-8"
    )
    live_mic_control_source = (REPO_ROOT / "Frontend" / "client" / "src" / "lib" / "live-mic-control.ts").read_text(
        encoding="utf-8"
    )
    tray_source = (REPO_ROOT / "Frontend" / "client" / "src" / "components" / "TrayPanel.tsx").read_text(
        encoding="utf-8"
    )

    assert "fetchJsonWithTimeout<TranscriptHistoryPage<TItem>>(" in history_source
    assert "queryFn: ({ pageParam, signal })" in history_source
    assert "offset: pageParam, pageSize, signal" in history_source
    assert "signal?: AbortSignal" in history_source
    assert command_source.count("fetchJsonWithTimeout<") >= 2
    assert "fetchAndReadWithTimeout(" in live_mic_control_source
    assert "queryFn: async ({ signal })" in command_source
    assert "fetchWithTimeout(" in tray_source


def test_windows_taskbar_identity_uses_the_contrast_safe_tray_artwork() -> None:
    tauri_root = REPO_ROOT / "Frontend" / "src-tauri"
    config = json.loads((tauri_root / "tauri.conf.json").read_text(encoding="utf-8"))
    bundle_icon = tauri_root / "icons" / "icon.ico"
    master_svg = (tauri_root / "icons" / "windows-app-icon.svg").read_text(encoding="utf-8")
    dark_app_svg = (REPO_ROOT / "Frontend" / "client" / "public" / "favicon-dark.svg").read_text(encoding="utf-8")

    assert config["bundle"]["icon"] == ["icons/icon.ico"]
    assert bundle_icon.read_bytes().startswith(b"\x00\x00\x01\x00")
    with Image.open(bundle_icon) as icon:
        assert icon.ico.sizes() == {
            (16, 16),
            (24, 24),
            (32, 32),
            (48, 48),
            (64, 64),
            (128, 128),
            (256, 256),
        }
        taskbar_frame = icon.ico.getimage((32, 32)).convert("RGBA")
    with Image.open(tauri_root / "icons" / "tray-normal.png") as tray_icon:
        tray_frame = tray_icon.convert("RGBA")

    assert taskbar_frame.size == tray_frame.size == (32, 32)
    mean_channel_delta = sum(
        abs(taskbar_channel - tray_channel)
        for taskbar_pixel, tray_pixel in zip(
            taskbar_frame.get_flattened_data(), tray_frame.get_flattened_data(), strict=True
        )
        for taskbar_channel, tray_channel in zip(taskbar_pixel, tray_pixel, strict=True)
    ) / (32 * 32 * 4)
    assert mean_channel_delta < 1.0
    assert (
        sum(
            alpha >= 220 and red >= 235 and green >= 235 and blue >= 235
            for red, green, blue, alpha in taskbar_frame.get_flattened_data()
        )
        >= 450
    )
    feather_pixels = [
        (x, y)
        for y in range(taskbar_frame.height)
        for x in range(taskbar_frame.width)
        if taskbar_frame.getpixel((x, y))[3] >= 200 and max(taskbar_frame.getpixel((x, y))[:3]) < 100
    ]
    feather_bounds = (
        min(x for x, _ in feather_pixels),
        min(y for _, y in feather_pixels),
        max(x for x, _ in feather_pixels),
        max(y for _, y in feather_pixels),
    )
    assert len(feather_pixels) >= 90
    assert feather_bounds[0] <= 5
    assert feather_bounds[1] <= 7
    assert feather_bounds[2] >= 26
    assert feather_bounds[2] - feather_bounds[0] + 1 >= 22
    assert taskbar_frame.getpixel((0, 0))[3] == 0
    assert dark_app_svg == master_svg
    assert "generate_windows_app_icon.py" in master_svg
    assert 'fill="#FFFFFF"' in master_svg
    with Image.open(tauri_root / "icons" / "window-icon.png") as window_icon:
        window_frame = window_icon.convert("RGBA")
    assert window_frame.size == (256, 256)
    assert (tauri_root / "icons" / "window-icon.rgba").read_bytes() == window_frame.tobytes()


def test_all_tray_states_preserve_white_disc_identity_and_semantic_badges() -> None:
    icon_dir = REPO_ROOT / "Frontend" / "src-tauri" / "icons"
    icons: dict[str, Image.Image] = {}

    for size in (16, 20, 24, 28, 32, 36, 40, 48):
        for state in ("normal", "update", "recording"):
            rgba = (icon_dir / f"tray-{state}-{size}.rgba").read_bytes()
            assert len(rgba) == size * size * 4
            icon = Image.frombytes("RGBA", (size, size), rgba)
            assert icon.getpixel((0, 0))[3] == 0

        normal = Image.frombytes("RGBA", (size, size), (icon_dir / f"tray-normal-{size}.rgba").read_bytes())
        assert sum(
            alpha >= 200 and red >= 225 and green >= 225 and blue >= 225
            for red, green, blue, alpha in normal.get_flattened_data()
        ) >= round(size * size * 0.40)

    for state in ("normal", "update", "recording"):
        png_path = icon_dir / f"tray-{state}.png"
        rgba_path = icon_dir / f"tray-{state}.rgba"
        assert png_path.read_bytes().startswith(b"\x89PNG")
        with Image.open(png_path) as source:
            icon = source.convert("RGBA")
        assert icon.size == (32, 32)
        assert rgba_path.read_bytes() == icon.tobytes()
        icons[state] = icon

    normal = icons["normal"]
    for state in ("update", "recording"):
        state_icon = icons[state]
        # State is a badge, not a replacement identity: the upper and left
        # portions remain byte-identical to the normal white-disc feather.
        for y in range(32):
            for x in range(32):
                if x < 16 or y < 16:
                    assert state_icon.getpixel((x, y)) == normal.getpixel((x, y))

        white_disc_pixels = sum(
            alpha >= 220 and red >= 235 and green >= 235 and blue >= 235
            for red, green, blue, alpha in state_icon.get_flattened_data()
        )
        assert white_disc_pixels >= 320

        # The identity remains visibly light after Windows scales a tray icon
        # to 16 px and composites it onto a representative dark taskbar.
        small = state_icon.resize((16, 16), Image.Resampling.LANCZOS)
        dark_taskbar = Image.new("RGBA", (16, 16), (32, 34, 37, 255))
        composited = Image.alpha_composite(dark_taskbar, small)
        light_pixels = sum(
            red >= 205 and green >= 205 and blue >= 205 for red, green, blue, _alpha in composited.get_flattened_data()
        )
        assert light_pixels >= 65

    update_blue_pixels = sum(
        alpha >= 180 and blue >= 150 and blue > red * 1.4 and blue > green * 1.1
        for red, green, blue, alpha in icons["update"].get_flattened_data()
    )
    recording_red_pixels = sum(
        alpha >= 180 and red >= 160 and red > green * 1.5 and red > blue * 1.5
        for red, green, blue, alpha in icons["recording"].get_flattened_data()
    )
    assert update_blue_pixels >= 50
    assert recording_red_pixels >= 50


def test_settings_microphones_use_shared_api_types() -> None:
    source = _settings_sources()
    websocket_source = (REPO_ROOT / "Frontend" / "client" / "src" / "contexts" / "WebSocketContext.tsx").read_text(
        encoding="utf-8"
    )
    device_refresh_source = (
        REPO_ROOT / "Frontend" / "client" / "src" / "hooks" / "use-device-change-refresh.ts"
    ).read_text(encoding="utf-8")
    api_types = (REPO_ROOT / "Frontend" / "client" / "src" / "lib" / "api-types.ts").read_text(encoding="utf-8")

    assert "export interface MicrophoneDevice" in api_types
    assert "export interface MicrophonesResponse" in api_types
    assert "export interface MicrophonesRefreshResponse" in api_types
    assert "import type {" in source
    assert "MicrophoneDevice," in source
    assert "MicrophonesResponse," in source
    assert "useState<MicrophoneDevice[] | null>(null)" in source
    assert "(await response.json()) as MicrophonesResponse" in source
    assert "(await res.json()) as MicrophonesResponse" in source
    assert "let microphonePayload = microphones;" in source
    assert "if (!Array.isArray(microphonePayload.devices))" in source
    assert "fetchWithTimeout(" in source
    assert 'apiUrl("/api/microphones")' in source
    assert 't("Select input device")' in source
    assert 'aria-describedby={id + "-selection"}' in source
    assert 't("Select microphone {{microphone}}", { microphone: label })' in source
    assert 't("No microphones available.")' in source
    assert 't("Loading devices...")' in source
    assert "useOptimisticSetting(state, state.selectedDeviceId, state.setSelectedDeviceId)" in source
    assert "saveMicrophone(deviceId, { micDevice: deviceId })" in source
    assert "saved && revision === selection.current" in source
    assert "if (!pending.current) confirmed.current = current;" in source
    assert "select(confirmed.current);" in source
    assert 'favoriteMicRestored && typeof msg.restoredDeviceId === "string"' in source
    assert re.search(r'import type \{[^}]*\bMicrophoneDevice\b[^}]*\} from "@/lib/api-types"', websocket_source)
    assert "devices: MicrophoneDevice[]" in websocket_source
    assert "function closeCurrentSocket()" in websocket_source
    assert "if (wsRef.current !== ws)" in websocket_source
    assert_source_contains_tokens(websocket_source, "closeCurrentSocket(); setIsConnected(false); if (!enabled ||")
    assert "window.clearTimeout(timer)" in websocket_source
    assert "import type { MicrophonesRefreshResponse }" in device_refresh_source
    assert "Promise<MicrophonesRefreshResponse | null>" in device_refresh_source
    assert "as { deviceId: string" not in source


def test_settings_provider_help_links_are_safe_external_links() -> None:
    source = _settings_sources()

    expected_links = [
        'openai: { href: "https://platform.openai.com/api-keys"',
        'deepgram: { href: "https://console.deepgram.com/"',
        'assemblyai: { href: "https://www.assemblyai.com/dashboard"',
        'gemini: { href: "https://aistudio.google.com/app/apikey"',
        'openrouter: { href: "https://openrouter.ai/settings/keys"',
        'youtube: { href: "https://console.cloud.google.com/apis/credentials"',
        'soniox: { href: "https://console.soniox.com/"',
        'smallest: { href: "https://app.smallest.ai/"',
        'mistral: { href: "https://console.mistral.ai/api-keys"',
        'elevenlabs: { href: "https://elevenlabs.io/app/settings/api-keys"',
        'azure: { href: "https://portal.azure.com/#create/Microsoft.CognitiveServicesSpeechServices"',
        'gladia: { href: "https://app.gladia.io/api-keys"',
        'groq: { href: "https://console.groq.com/keys"',
        'speechmatics: { href: "https://portal.speechmatics.com/"',
        'googleCloud: { href: "https://console.cloud.google.com/apis/credentials"',
    ]
    for link in expected_links:
        assert_source_contains_tokens(source, link)

    assert "const API_KEY_HELP_LINKS = {" in source
    assert "type ApiKeyHelpKey = keyof typeof API_KEY_HELP_LINKS;" in source
    assert "const help = API_KEY_HELP_LINKS[helpKey];" in source
    assert "href={help.href}" in source
    assert 'target="_blank"' in source
    assert 'rel="noreferrer"' in source
    assert "title={t(help.label)}" in source
    assert "void openExternalHelpUrl(help.href);" in source
    assert 'const { openUrl } = await import("@tauri-apps/plugin-opener");' in source
    assert "await openUrl(url);" in source
    assert 'value: "minimax/minimax-m3:nitro"' in source
    assert 'value: "z-ai/glm-5.3-flash:nitro"' in source
    assert 'label: "GLM 5.3 Flash Nitro"' in source
    assert "aaLanguageBenchmarkDetail(0.1, 57, localeTag, t)" in source
    assert 'provider: "OpenRouter"' in source
    assert 'apiKeyField: "openrouter"' in source
    assert_source_contains_tokens(
        source, 'const apiKeys: Record<string, string> = { [spec.apiKeyField]: apiKeyValues[provider] || "" }'
    )
    assert "pending.get(provider) !== token" in source


def test_youtube_page_proxies_thumbnails_and_hides_completed_spinners() -> None:
    frontend = REPO_ROOT / "Frontend" / "client" / "src"
    source = (frontend / "pages" / "Youtube.tsx").read_text(encoding="utf-8")
    api_types = (frontend / "lib" / "api-types.ts").read_text(encoding="utf-8")
    processing = (frontend / "lib" / "transcript-processing.ts").read_text(encoding="utf-8")
    actions = (frontend / "hooks" / "use-transcript-history-actions.ts").read_text(encoding="utf-8")
    queue = (frontend / "components" / "media-processing-queue.tsx").read_text(encoding="utf-8")
    urls = (frontend / "lib" / "youtube-source.ts").read_text(encoding="utf-8")
    submission = (frontend / "hooks" / "use-youtube-submission.ts").read_text(encoding="utf-8")

    assert "export interface YouTubeSearchItem" in api_types
    assert "export interface YouTubeSearchResponse" in api_types
    assert "useTranscriptCopy(type)" in actions
    assert "import type { TranscriptHistoryItem, YouTubeSearchItem }" in source
    # Search responses are untrusted until each video and its source agree.
    assert "fetchJsonWithTimeout<unknown>" in source
    assert "youtubeSearchResults(response, videoId)" in source
    assert "function youtubeSearchResults(payload: unknown" in urls
    assert "youtubeVideoId(item.url) !== videoId" in urls
    copy = (frontend / "hooks" / "use-transcript-copy.ts").read_text(encoding="utf-8")
    assert "fetchJsonWithTimeout<TranscriptDetailResponse>" in copy
    assert_source_contains_tokens(copy, "data?.id !== id || data.type !== type")
    assert "type YouTubeSearchItem = {" not in source
    assert "/api/youtube/thumbnail?url=" in source
    assert "/api/youtube/video?url=${encodeURIComponent(link)}" in source
    assert "encodeURIComponent(value)" in source
    assert 'decoding="async"' in source
    assert 'referrerPolicy="no-referrer"' in source
    assert "URL.createObjectURL(blob)" not in source
    assert "historyStatus = transcriptHistoryStatus(item)" in source
    assert "function isCompletedStep" in processing
    assert 'item.type !== "youtube" || !isCompletedStep(item.step)' in processing
    assert 'summaryStatus === "pending"' in processing
    assert 'status === "completed" && item.summaryRunning === false' in processing
    assert (
        'type TranscriptHistoryStatus = "processing" | "failed" | "summary_failed" | "stopped" | "ready";' in processing
    )
    assert "function transcriptHistoryStatus(item: TranscriptHistoryItem): TranscriptHistoryStatus" in processing
    assert 'summaryStatus === "failed" ? "summary_failed"' in processing
    assert 'historyStatus === "summary_failed"' in source
    assert "TranscriptSummaryButton" in source
    assert "onComplete={onTranscriptChange}" in source
    assert "onStop={refreshHistory}" in source
    assert "onStop={() => onStop(item.id)}" in queue
    assert 'historyStatus === "failed"' in source
    assert "onTranscriptionRetry(event, item)" in source
    assert 't("Retry transcription")' in source
    assert "apiUrl(`/api/youtube/transcribe?duplicates=${policy}`)" in submission
    assert 'policy: DuplicatePolicy = "check"' in submission
    assert 'readMediaSubmission<Partial<TranscriptHistoryItem>>(response, "youtube")' in submission
    assert 'stage: "start", error: "Missing video URL"' in submission
    assert "A new transcription attempt for “{{title}}” has been queued." in submission
    assert "isRetryingTranscription={retryingTranscriptId === item.id}" in source
    assert "<TranscriptProgressDisplay item={item}" in source
    assert "<MediaProcessingQueue" in source
    # Both layouts share a single reachable set of state-dependent actions.
    assert queue.count("<TranscriptStopButton") == 1
    assert "<TranscriptStopButton" not in source
    assert source.count("<TranscriptSummaryButton") == 1
    assert 'historyStatus !== "ready"' in source
    assert '<HistoryFailure item={item} summary={historyStatus === "summary_failed"}' in source
    assert "onClick={() => onStart(item)}" in source
    assert "disabled={pending || !link}" in source
    assert "isVisiblyProcessing" not in source
    assert "youtubePreferCaptions" in api_types
    settings_source = _settings_sources()
    assert 'label={t("YouTube captions first")}' in settings_source
    assert "youtubePreferCaptions" in settings_source
    assert settings_source.index('id="settings-summaries"') < settings_source.index(
        'label={t("YouTube captions first")}'
    )
    assert settings_source.index('label={t("Auto-summarize")}') < settings_source.index(
        'label={t("YouTube captions first")}'
    )
    assert "preferCaptions," not in source


def test_history_card_actions_reject_same_render_double_clicks() -> None:
    frontend = REPO_ROOT / "Frontend" / "client" / "src"
    page_sources = {
        page: (frontend / "pages" / page).read_text(encoding="utf-8")
        for page in ("LiveMic.tsx", "Youtube.tsx", "FileTranscribe.tsx")
    }
    for page, kind in (("LiveMic.tsx", "mic"), ("Youtube.tsx", "youtube"), ("FileTranscribe.tsx", "file")):
        assert f'useTranscriptHistoryActions("{kind}", viewMode)' in page_sources[page]
        assert "{...cardProps(item)}" in page_sources[page]
        assert "<TranscriptHistoryActions {...props}" in page_sources[page]

    source = (frontend / "hooks" / "use-transcript-history-actions.ts").read_text(encoding="utf-8")
    # A delete can abort just one card. A late response for that card must
    # never release the lock held by a newer copy on another card.
    assert_source_contains_tokens(source, "if (deletingRef.current !== id) void copy(id);")
    assert "cancelCopy(id);" in source
    copy = (frontend / "hooks" / "use-transcript-copy.ts").read_text(encoding="utf-8")
    assert_source_contains_tokens(copy, "if (copyRequestRef.current) return false;")
    assert_source_contains_tokens(copy, "copyRequestRef.current = { id, controller: request };")
    assert_source_contains_tokens(
        copy, "if (pending?.id === id) { copyRequestRef.current = null; pending.controller.abort();"
    )
    assert_source_contains_tokens(copy, "copyRequestRef.current?.controller.abort()")
    assert_source_contains_tokens(
        copy, "if (copyRequestRef.current?.controller === request) { copyRequestRef.current = null;"
    )
    assert copy.index("if (request.signal.aborted) return false;") < copy.index("await navigator.clipboard.writeText(")
    assert_source_contains_tokens(
        copy, "await navigator.clipboard.writeText(content); if (request.signal.aborted) return false; setCopiedId(id);"
    )
    assert "window.clearTimeout(timer)" in copy
    assert "const deletingRef = useRef<string | null>(null);" in source
    assert "if (deletingRef.current) return;" in source
    assert "deletingRef.current = id;" in source
    assert "deleted?.success === false" in source

    commands = (frontend / "contexts" / "LiveMicContext.tsx").read_text(encoding="utf-8")
    assert "const inFlight = useRef(false);" in commands
    assert "if (inFlight.current) return false;" in commands
    assert "inFlight.current = true;" in commands
    assert "inFlight.current = false;" in commands
    for consumer in ("pages/LiveMic.tsx", "components/CommandPalette.tsx", "components/live-mic/DictationStop.tsx"):
        source = (frontend / consumer).read_text(encoding="utf-8")
        assert "useLiveMicCommand()" in source
        assert "requestLiveMicStop(" not in source

    youtube_source = page_sources["Youtube.tsx"]
    assert "const searchRequestRef = useRef<AbortController | null>(null);" in youtube_source
    assert "if (!q || searchRequestRef.current) return;" in youtube_source
    assert "searchRequestRef.current = request;" in youtube_source
    assert "searchRequestRef.current?.abort()" in youtube_source
    submission = (frontend / "hooks" / "use-youtube-submission.ts").read_text(encoding="utf-8")
    lock = (frontend / "lib" / "youtube-submissions.ts").read_text(encoding="utf-8")
    assert submission.index("if (!submissions.begin()) return;") < submission.index(
        "await submit(item, videoId, policy)"
    )
    assert "submissions.finish();" in submission
    assert_source_contains_tokens(lock, "if (this.busy) return false; this.busy = true;")


def test_youtube_async_start_only_navigates_from_a_mounted_origin() -> None:
    frontend = REPO_ROOT / "Frontend" / "client" / "src"
    submission = (frontend / "hooks" / "use-youtube-submission.ts").read_text(encoding="utf-8")
    # Both the reader and the search page can initiate work. History gets
    # the result even if the submitting component has since unmounted.
    update = submission.index("client.setQueryData")
    owns_request = submission.index("if (signal.aborted) return;", update)
    navigation = submission.index("navigate(`/transcript/")
    assert update < owns_request < navigation
    assert 'window.location.pathname === "/youtube"' in submission[owns_request:navigation]
    assert "!parseBrowserYoutubeImport(window.location.search)" in submission[owns_request:navigation]
    assert "request.current?.controller.abort();" in submission[:update]
    check = submission.index("await readMediaRetryState(")
    send = submission.index("await submit(item, videoId, policy)")
    assert check < submission.index("if (signal.aborted) return;", check) < send < update


def test_settings_and_youtube_mutations_use_authenticated_backend_access() -> None:
    backend_source = (REPO_ROOT / "Frontend" / "client" / "src" / "lib" / "backend.ts").read_text(encoding="utf-8")
    settings_source = _settings_sources()
    visualizer_helper_source = (REPO_ROOT / "Frontend" / "client" / "src" / "lib" / "visualizer-settings.ts").read_text(
        encoding="utf-8"
    )
    youtube_source = (REPO_ROOT / "Frontend" / "client" / "src" / "pages" / "Youtube.tsx").read_text(encoding="utf-8")
    detail_source = (REPO_ROOT / "Frontend" / "client" / "src" / "pages" / "TranscriptDetail.tsx").read_text(
        encoding="utf-8"
    )
    submission = (REPO_ROOT / "Frontend" / "client" / "src" / "hooks" / "use-youtube-submission.ts").read_text(
        encoding="utf-8"
    )
    recovery = (REPO_ROOT / "Frontend" / "client" / "src" / "components" / "youtube-recovery.tsx").read_text(
        encoding="utf-8"
    )

    assert "function appendSessionToken(url: string): string" in backend_source
    assert 'parsed.searchParams.set("scriberToken", backendSessionToken);' in backend_source
    assert 'parsed.pathname === "/ws" || parsed.pathname.startsWith("/api/")' in backend_source

    assert "await updateSettings(patch);" in settings_source
    assert "useOptimisticSetting(state, state.favoriteMic, state.setFavoriteMic)" in settings_source
    assert "await saveFavorite(favoriteMic, { favoriteMic })" in settings_source
    assert "await updateSettings({ [field]: value });" in settings_source
    assert 'saveHotkeySetting("hotkey", hotkey,' in settings_source
    assert 'mode: mode === "press_hold" ? "push_to_talk" : "toggle"' in settings_source
    assert "await saveRecordingMode(mode, patch)" in settings_source
    assert "useOptimisticSetting(state, state.visualizerBarCount, state.setVisualizerBarCount)" in settings_source
    assert "saveBarCount(count, { visualizerBarCount: count })" in settings_source
    assert "saveOverlayStyle(style, { overlayVisualizerStyle: style })" in settings_source
    assert "fetchWithTimeout(" in visualizer_helper_source
    assert '{ credentials: "include", signal }' in visualizer_helper_source

    assert_source_contains_tokens(
        youtube_source,
        'fetchJsonWithTimeout<unknown>(apiUrl(url), { credentials: "include", signal: request.signal }, 30_000)',
    )
    assert "useYoutubeSubmission(" in youtube_source
    assert "<YoutubeTranscriptHelp" in detail_source
    assert "useYoutubeSubmission({ readerId: props.transcript.id })" in recovery
    assert_source_contains_tokens(
        submission,
        'apiUrl(`/api/youtube/transcribe?duplicates=${policy}`), { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "include",',
    )
    for source in (youtube_source, detail_source, recovery):
        assert "/api/youtube/transcribe" not in source


def test_settings_hotkey_recorder_uses_window_capture_listener() -> None:
    source = _settings_sources()

    assert "function hotkeyDisplayFromKeyboardEvent" in source
    assert "const hotkeyCaptureRef = useRef<HTMLDivElement | null>(null);" in source
    assert "setGlobalHotkeyCaptureActive," in source
    assert "void setGlobalHotkeyCaptureActive(true).catch" in source
    assert "void setGlobalHotkeyCaptureActive(false).catch" in source
    assert "await setGlobalHotkeyCaptureActive(false);" in source
    assert "await refreshGlobalHotkey();" in source
    assert "captureRef.current?.focus()" in source
    assert "hotkeyCaptureRef," in source
    assert 'window.addEventListener("keydown", handleWindowKeyDown, true)' in source
    assert 'window.removeEventListener("keydown", handleWindowKeyDown, true)' in source
    assert 'event.key === "Escape"' in source
    assert "aria-label={captureAriaLabel}" in source
    assert 'captureAriaLabel={t("Hotkey capture area")}' in source
    assert 'initialSettings?.hotkey || initialSettings?.hotkeyRaw || "Ctrl + Shift + D"' in source
    assert (
        'initialSettings?.postProcessingHotkey || initialSettings?.postProcessingHotkeyRaw || "Ctrl + Shift + F"'
        in source
    )
    assert 'initialSettings?.meetingHotkey || initialSettings?.meetingHotkeyRaw || "Ctrl + Shift + M"' in source
    assert 'settings.hotkeyRaw || "Ctrl + Shift + D"' in source
    assert 'settings.postProcessingHotkeyRaw || "Ctrl + Shift + F"' in source
    assert 'settings.meetingHotkeyRaw || "Ctrl + Shift + M"' in source
    assert "onKeyDown={handleHotkeyRecord}" not in source


def test_meeting_workspace_scopes_drafts_playback_and_imports_to_durable_state() -> None:
    meetings = _meetings_sources()
    note_autosave = (
        REPO_ROOT / "Frontend" / "client" / "src" / "components" / "meeting" / "useMeetingNotesAutosave.ts"
    ).read_text(encoding="utf-8")
    note_editor = (
        REPO_ROOT / "Frontend" / "client" / "src" / "components" / "meeting" / "MeetingNotesEditor.tsx"
    ).read_text(encoding="utf-8")
    settings = _settings_sources()

    assert "const chatQuestionStore = useTextDraftStore();" in meetings
    assert meetings.count('chatQuestionStore.set("");') == 2
    assert "}, [chatQuestionStore, selectedId]);" in meetings
    assert "variables.id !== selectedId" in meetings
    assert 'setTranscriptSearch("");' in meetings
    assert 'from "@/components/meeting/useMeetingNotesAutosave"' in meetings
    assert 'detail?.notes.find((item) => item.id === "workspace")?.body ?? ""' in meetings
    assert "const noteAutosave = useMeetingNotesAutosave({" in meetings
    assert "initialBody: workspaceNoteBody" in meetings
    assert "meetingId: selectedId" in meetings
    assert "saveNote: saveWorkspaceMeetingNote" in meetings
    assert "applyMeetingNoteEvent(queryClient, meetingId, savedNote);" in meetings
    assert meetings.count("<MeetingNotesEditor autosave={ctrl.noteAutosave}") == 2
    assert "const queues = useRef(new Map<string, MeetingNotesSaveQueue>());" in note_autosave
    assert "const existing = queues.current.get(meetingId);" in note_autosave
    assert "queues.current.set(meetingId, created);" in note_autosave
    assert "queue.hydrate(initialBody);" in note_autosave
    assert "queue.flushForTeardown();" in note_autosave
    assert "queue.flush();" in note_autosave
    assert "value={body}" in note_editor
    assert "onChange={(event) => setBody(event.target.value)}" in note_editor
    assert 'asset.kind === "playback_mix"' in meetings
    assert "src={apiUrl(`/api/meetings/${detail.id}/audio`)}" in meetings
    assert "meetingSpeakerSampleWindow(" in meetings
    assert "canPlaySpeakerSamples" in meetings
    assert "availablePlaybackSources" not in meetings
    assert "mutedSources" not in meetings
    assert "playbackSourceForSegment" not in meetings
    assert "playbackSourceForMuteState" not in meetings
    assert "Playback track controls" not in meetings
    assert "Audio is no longer retained" in meetings
    assert "meetingImportsQuery.data?.items.find" in meetings
    assert "job.meetingId" in meetings
    assert 'queryKey: ["/api/meetings/speaker-profiles"]' in settings
    # The Meeting workspace now intentionally reads the same local Voice
    # Library query as Settings so a matched generic voice can be previewed and
    # renamed in context. Keep it lazy: Meetings without a profile link must
    # not fetch the biometric-library metadata.
    assert "const speakerProfilesQuery" in meetings
    assert "enabled: Boolean(detail?.speakers.some((speaker) => speaker.profileId))" in meetings
    assert "onClick={() => ctrl.setVoiceLibraryDeleteOpen(true)}" in settings
    assert "Delete all saved voice data?" in settings
    assert "Delete this saved speaker?" in settings
    assert "voiceLibraryDeletePending" in settings
    assert "toggleSpeakerPreview" in settings
    assert 'fetchWithTimeout(apiUrl(preview.url), { credentials: "include", signal }' in settings
    assert "previewRequest.current?.abort()" in settings
    assert 't("Play sample")' in settings


def test_outlook_disconnect_and_speaker_assignments_require_explicit_confirmation() -> None:
    client = REPO_ROOT / "Frontend" / "client" / "src"
    settings = _settings_sources()
    meetings = _meetings_sources()
    meeting = client / "components" / "meeting"
    assignments = (meeting / "SpeakerAttendeeAssignments.tsx").read_text(encoding="utf-8")
    speaker = (meeting / "SpeakerAssignmentRow.tsx").read_text(encoding="utf-8")
    confirm = (meeting / "useSpeakerAssignment.ts").read_text(encoding="utf-8")
    editor = (meeting / "SpeakerNameControl.tsx").read_text(encoding="utf-8")

    assert "outlookDisconnectOpen" in settings
    assert "Disconnect Outlook?" in settings
    assert "Keep connected" in settings
    assert 'outlookMutation.mutate("disconnect")' in settings
    assert 'queryKey: ["/api/calendar/outlook/events"]' in settings
    assert 'queryClient.removeQueries({ queryKey: ["/api/calendar/outlook/events"] });' in settings
    assert "credentialStatusAvailable === false" in settings
    assert "Previously synchronized calendar entries stay on this device" in settings

    assert "<SpeakerAttendeeAssignments" in meetings
    assert "speaker-assignments/suggest" in assignments
    assert "useSpeakerAssignment(" in speaker and "useSpeakerAssignment(" in editor
    assert "onBlur" not in editor
    assert "confirmed: true" in confirm
    assert "/speakers/${speakerId}/attendee" in confirm
    assert "participantId" in confirm and "suggestionSource" in confirm
    assert "Save profile name" in editor and "Save name" in editor
    assert 'contact.type === "resource"' in assignments
    assert "declined invitation" in speaker
    assert "Saved voice and account matches run first on this device." in assignments
    assert "Outlook email addresses are not sent." in assignments
    assert "Every suggestion stays unconfirmed until you approve it." in assignments
    assert "Only people from the calendar event can receive an email." in assignments
    assert "provider may charge" in assignments and "Request suggestions" in assignments


def test_meeting_workspace_guards_async_state_and_touch_delete_controls() -> None:
    meetings = _meetings_sources()

    # Deletion is now directly reachable by touch, keyboard and mouse at every width.
    assert 'className="meeting-delete h-11 w-11 ' in meetings
    assert "const openState = OPEN_STATES.has(meeting.state);" in meetings
    assert "disabled={openState}" in meetings
    assert "ctrlRef.current.setMeetingPendingDelete(meeting);" in meetings
    assert "onClick={() => onDelete(meeting)}" in meetings
    assert 'aria-label={t("Delete {{title}}", { title: displayTitle })}' in meetings
    assert 'scope: { id: "meeting-action-item-updates" }' in meetings
    assert "<div key={item.id}" in meetings
    assert "<div key={item.updatedAt}" in meetings
    assert "<AnimatedCheckbox" in meetings
    assert "applyMeetingActionItem(queryClient, variables.id, item);" in meetings
    assert 'queryKey: ["/api/meetings", variables.id, "deliveries"]' in meetings
